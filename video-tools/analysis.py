"""Analysis tools: the model's eyes and ears.

Everything here converts real-time media into structured, timestamped data +
sparse images the model can reason over: shot lists with contact sheets,
beat grids / energy / loudness / silence maps with a waveform render, and
frame sampling. Results are cached as sidecars next to the source
(`<stem>.analysis.json`, `<stem>.shots.png`, `<stem>.waveform.png`) so a
later session — or another agent — reuses them without re-analysis.
"""

import asyncio
import base64
import io
import json
import math
import re
import tempfile
from pathlib import Path

from mcp.types import ImageContent, TextContent

import color as color_mod
from fftools import audio_stream, colr_box, media_duration, probe, refuse_interlaced, run_ffmpeg, stream_color, stream_fps, stream_rotation, timecode, video_start, video_stream
import shared
from shared import (
    Stop,
    _notify_file_written,
    _resolve_path,
    _to_agents_relative,
    in_thread_until_cancelled,
    open_capture,
    opened_name,
    safe_kind,
    safe_read_bytes,
    safe_write_bytes,
)

_MAX_SHOT_THUMBS = 60


def _sidecar_path(media_path: str, suffix: str) -> Path:
    p = Path(media_path)
    return p.parent / (p.stem + suffix)


# An analysis sidecar is a small JSON file; one past this is read as empty.
_SIDECAR_MAX_BYTES = 8 * 1024 * 1024


def _merged(path: str, key: str, payload: dict) -> None:
    try:
        data = json.loads(safe_read_bytes(path, _SIDECAR_MAX_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[key] = payload
    safe_write_bytes(path, (json.dumps(data, indent=2) + "\n").encode("utf-8"))


async def _merge_sidecar(media_path: str, key: str, payload: dict) -> Path | None:
    """The analysis kept beside the media, when the session may write there
    (judged by the proxy); None when it may not: the answer still carries it."""
    judged = await shared._write_beside(str(_sidecar_path(media_path, ".analysis.json")))
    if judged is None:
        return None
    await asyncio.to_thread(_merged, judged, key, payload)
    return Path(judged)


def _png_content(png_bytes: bytes) -> ImageContent:
    return ImageContent(
        type="image",
        data=base64.b64encode(png_bytes).decode(),
        mimeType="image/png",
    )


def _grid(cells: list[tuple[str, "object"]], columns: int = 4,
          cell_width: int = 320) -> bytes:
    """Label+image cells → grid PNG bytes."""
    from PIL import Image, ImageDraw

    label_h = 20
    imgs = []
    for label, img in cells:
        ratio = cell_width / img.width
        imgs.append((label, img.resize((cell_width, max(1, int(img.height * ratio))))))
    cell_h = max(i.height for _, i in imgs) + label_h
    cols = max(1, min(columns, len(imgs)))
    rows = (len(imgs) + cols - 1) // cols
    grid = Image.new("RGB", (cols * cell_width, rows * cell_h), "#101010")
    draw = ImageDraw.Draw(grid)
    for i, (label, img) in enumerate(imgs):
        cx, cy = (i % cols) * cell_width, (i // cols) * cell_h
        grid.paste(img, (cx, cy + label_h))
        draw.text((cx + 5, cy + 3), label, fill="#e0e0e0")
    buf = io.BytesIO()
    grid.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# probe_media
# ---------------------------------------------------------------------------


async def handle_probe_media(args: dict):
    path = await _resolve_path(args["path"])
    info = await probe(path)
    fmt = info.get("format", {})
    lines = [f"# {_to_agents_relative(path)}"]
    dur = media_duration(info)
    size = float(fmt.get("size", 0) or 0)
    lines.append(f"container: {fmt.get('format_name', '?')} · "
                 f"duration {dur:.2f}s · {size / 1e6:.1f} MB · "
                 f"bitrate {int(float(fmt.get('bit_rate', 0) or 0) / 1000)} kb/s")
    hdr = None
    for s in info.get("streams", []):
        if s.get("codec_type") == "video":
            lines.append(
                f"video: {s.get('codec_name')} {s.get('width')}x{s.get('height')} "
                f"@ {stream_fps(s):.3g} fps · pix_fmt {s.get('pix_fmt')}")
            if s.get("disposition", {}).get("attached_pic", 0) == 1:
                continue
            picture = video_start(info, s)
            if picture:
                lines.append(
                    f"picture: starts {picture:.2f} s into the file, after its sound (a cut "
                    f"copied without re-encoding): a clip of it starts at 'in' "
                    f"{math.ceil(picture * 100) / 100:g} or later")
            rot = stream_rotation(s)
            if rot:
                w, h = s.get("width"), s.get("height")
                shown = f"{h}x{w}" if abs(rot) % 180 == 90 else f"{w}x{h}"
                lines.append(
                    f"rotation: {rot:+g}° display-matrix tag — players show it "
                    f"as {shown}, and every edit_video op applies the tag on "
                    "decode (rotate bakes it into the pixels and drops the tag)")
            col = stream_color(s)
            trc = col.get("color_transfer")
            kind = color_mod.HDR_TRANSFERS.get(trc) or (
                "SDR" if trc in color_mod.SDR_TRANSFERS else None)
            hdr = hdr or color_mod.HDR_TRANSFERS.get(trc)
            lines.append(
                f"color: matrix={col.get('color_space', 'unknown')} · "
                f"primaries={col.get('color_primaries', 'unknown')} · "
                f"transfer={trc or 'unknown'}{f' ({kind})' if kind else ''} · "
                f"range={col.get('color_range', 'unknown')}")
        elif s.get("codec_type") == "audio":
            lines.append(
                f"audio: {s.get('codec_name')} {s.get('sample_rate')} Hz · "
                f"{s.get('channels')}ch")
    if video_stream(info) is not None:
        lines.append(await asyncio.to_thread(_colr_line, path, fmt.get("format_name", "")))
    tc = timecode(info)
    if tc:
        lines.append(f"timecode: {tc[0]} ({tc[1]})")
    if hdr:
        preset = color_mod.CONVERT_FOR.get(hdr, "hlg->rec709")
        lines.append(
            f"{hdr} source: in a composition set color.convert "
            f"\"{preset}\" on the clip (built-in {hdr}→Rec.709 conversion; "
            "no technical LUT needed), or declare color.input and chain your "
            "own technical LUT — see the video-editing skill, Color section. "
            "edit_video ops keep the file HDR as it is (no tone-mapping).")
    return "\n".join(lines)


def _colr_line(path: str, format_name: str) -> str:
    """Whether the CONTAINER declares colour — ffprobe merges the colr box
    and the bitstream VUI, so only a box walk can tell (Sony XAVC writes
    none; the tags above then come from the VUI or are guesses)."""
    if not any(n in format_name for n in ("mp4", "mov", "3gp", "mj2")):
        return "colr box: n/a (not MP4/MOV)"
    box = colr_box(path)
    if not box:
        return ("colr box: absent — the colour tags above come from the "
                "bitstream (VUI), or are unknown")
    if box["type"] in ("nclx", "nclc"):
        rng = box.get("full_range")
        rng_s = "" if rng is None else f" · full_range={'yes' if rng else 'no'}"
        return (f"colr box: present ({box['type']}: primaries={box['primaries']} "
                f"· transfer={box['transfer']} · matrix={box['matrix']}{rng_s})")
    return f"colr box: present ({box['type']} ICC profile)"


# ---------------------------------------------------------------------------
# analyze_video — shots + contact sheet
# ---------------------------------------------------------------------------


def _detect_shots(path: str, threshold: float, stop: Stop | None = None) -> list[tuple[float, float]]:
    """The shots of a file (scenedetect's content detector). ``stop`` ends
    the detection: the library's own stop, and the video's frames, which end
    once it is set. The library clears its stop as detection starts, so a
    stop set before then is held by the frames alone."""
    from scenedetect import ContentDetector, SceneManager, open_video

    with opened_name(path) as name:
        manager = SceneManager()
        manager.add_detector(ContentDetector(threshold=threshold))
        video = open_video(name)
        if stop is not None:
            stop.on_set(manager.stop)
            read = video.read

            def read_until_stopped(*args, **kwargs):
                return False if stop.is_set() else read(*args, **kwargs)
            video.read = read_until_stopped
        manager.detect_scenes(video)
        if stop is not None:
            stop.check()
        scenes = manager.get_scene_list()
    return [(s.get_seconds(), e.get_seconds()) for s, e in scenes]


def _shot_thumbnails(path: str, midpoints: list[float]) -> list:
    import cv2
    from PIL import Image

    thumbs = []
    cap = open_capture(path)
    try:
        for t in midpoints:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, frame = cap.read()
            if not ok:
                thumbs.append(None)
                continue
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            thumbs.append(Image.fromarray(rgb))
    finally:
        cap.release()
    return thumbs


async def handle_analyze_video(args: dict):
    path = await _resolve_path(args["path"])
    threshold = float(args.get("threshold", 27.0))
    try:
        saved = await shared.picture_output(args["output_path"]) if args.get("output_path") else None
    except ValueError as exc:
        return f"Error: {exc}"
    info = await probe(path)
    vs = video_stream(info)
    if vs is None:
        return f"Error: '{args['path']}' has no video stream"
    duration = media_duration(info)
    try:
        await refuse_interlaced(path, vs)
    except ValueError as exc:
        return f"Error: {exc}"

    shots = await in_thread_until_cancelled(_detect_shots, path, threshold)
    if not shots:
        shots = [(0.0, duration)]

    listed = shots[:_MAX_SHOT_THUMBS]
    midpoints = [(s + e) / 2 for s, e in listed]
    thumbs = await asyncio.to_thread(_shot_thumbnails, path, midpoints)
    cells = [
        (f"#{i} {s:.1f}-{e:.1f}s", img)
        for i, ((s, e), img) in enumerate(zip(listed, thumbs))
        if img is not None
    ]

    payload = {
        "duration": round(duration, 3),
        "fps": round(stream_fps(vs), 3),
        "resolution": f"{vs.get('width')}x{vs.get('height')}",
        "threshold": threshold,
        "shots": [{"index": i, "start": round(s, 3), "end": round(e, 3),
                   "duration": round(e - s, 3)}
                  for i, (s, e) in enumerate(shots)],
    }
    sidecar = await _merge_sidecar(path, "video", payload)
    if sidecar is not None:
        await _notify_file_written(str(sidecar))

    sheet_path = None
    if cells:
        sheet = _grid(cells, columns=int(args.get("columns", 4)))
        sheet_path = saved or await shared._write_beside(str(_sidecar_path(path, ".shots.png")))
        if sheet_path is not None:
            await asyncio.to_thread(shared.write_picture, sheet_path, sheet)
            await _notify_file_written(sheet_path)
    result = [TextContent(type="text", text=_format_video_report(
        path, payload, len(listed), kept=sidecar is not None, sheet=sheet_path))]
    if cells:
        result.insert(0, _png_content(sheet))
    return result


def _format_video_report(path: str, payload: dict, listed: int, kept: bool = True,
                         sheet: str | None = None) -> str:
    shots = payload["shots"]
    lines = [
        f"# Shot analysis — {_to_agents_relative(path)}",
        f"{payload['resolution']} @ {payload['fps']} fps · "
        f"{payload['duration']:.2f}s · {len(shots)} shot(s) "
        f"(threshold {payload['threshold']})",
    ]
    for s in shots[:listed]:
        lines.append(f"  #{s['index']:>3}  {s['start']:>8.2f} → {s['end']:>8.2f}"
                     f"  ({s['duration']:.2f}s)")
    if len(shots) > listed:
        lines.append(f"  … {len(shots) - listed} more shots — full list in the sidecar")
    places = []
    if kept:
        places.append(f"sidecar: {_to_agents_relative(str(_sidecar_path(path, '.analysis.json')))}")
    if sheet:
        places.append(f"contact sheet: {_to_agents_relative(sheet)}")
    if places:
        lines.append(" · ".join(places))
    if not kept:
        lines.append("not kept beside the file: this session may not write there")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# analyze_audio — beats, energy, loudness, silences, waveform
# ---------------------------------------------------------------------------


BEATS_PER_BAR = 4


def bars_of(beats: list[float], strengths: list[float], per_bar: int = BEATS_PER_BAR) -> list[float]:
    """Every ``per_bar``-th beat from the downbeat: the phase whose beats
    carry the strongest onsets on average (the bar's first beat lands
    hardest in most music)."""
    if len(beats) < per_bar:
        return list(beats)
    phase = max(range(per_bar), key=lambda p: sum(strengths[p::per_bar]) / len(strengths[p::per_bar]))
    return list(beats[phase::per_bar])


def _librosa_analysis(wav_path: str) -> dict:
    import librosa
    import numpy as np

    y, sr = librosa.load(wav_path, sr=22050, mono=True)
    duration = float(len(y) / sr)
    tempo, beats = librosa.beat.beat_track(y=y, sr=sr, units="time")
    tempo = float(np.atleast_1d(tempo)[0])
    onset = librosa.onset.onset_strength(y=y, sr=sr)
    frames = librosa.time_to_frames(beats, sr=sr)
    strengths = [float(onset[min(int(f), len(onset) - 1)]) for f in frames] if len(onset) else []
    beats_s = [round(float(b), 3) for b in beats]
    rms = librosa.feature.rms(y=y, hop_length=512)[0]
    times = librosa.frames_to_time(range(len(rms)), sr=sr, hop_length=512)
    peak = float(rms.max()) or 1.0
    step = max(1, len(rms) // max(1, int(duration * 4)))  # ~4 samples/sec
    energy = [[round(float(t), 2), round(float(v) / peak, 3)]
              for t, v in zip(times[::step], rms[::step])]
    return {
        "duration": round(duration, 3),
        "tempo_bpm": round(tempo, 1),
        "beats": beats_s,
        "bars": bars_of(beats_s, strengths) if strengths else beats_s[::BEATS_PER_BAR],
        "beats_per_bar": BEATS_PER_BAR,
        "energy": energy,
        "samples": y[:: max(1, len(y) // 2400)].tolist(),  # waveform envelope
    }


def _draw_waveform(samples: list[float], duration: float,
                   beats: list[float]) -> bytes:
    from PIL import Image, ImageDraw

    W, H = 1200, 260
    img = Image.new("RGB", (W, H), "#101014")
    draw = ImageDraw.Draw(img)
    mid = H // 2
    n = len(samples)
    peak = max(abs(min(samples)), abs(max(samples))) or 1.0
    for x in range(W):
        i0, i1 = int(x / W * n), max(int((x + 1) / W * n), int(x / W * n) + 1)
        seg = samples[i0:i1]
        if not seg:
            continue
        lo = min(seg) / peak
        hi = max(seg) / peak
        draw.line([(x, mid - hi * (mid - 24)), (x, mid - lo * (mid - 24))],
                  fill="#3aa7a0")
    for b in beats:
        x = int(b / duration * W) if duration else 0
        draw.line([(x, H - 18), (x, H - 8)], fill="#ffd400")
    tick = 5 if duration <= 90 else 15
    t = 0.0
    while t <= duration:
        x = int(t / duration * W) if duration else 0
        draw.line([(x, 0), (x, 6)], fill="#555")
        draw.text((x + 2, 6), f"{int(t)}s", fill="#888")
        t += tick
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_SILENCE_RE = re.compile(r"silence_(start|end): ([\d.]+)")
_LOUDNORM_JSON = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.S)


async def handle_analyze_audio(args: dict):
    path = await _resolve_path(args["path"])
    info = await probe(path)
    if audio_stream(info) is None:
        return f"Error: '{args['path']}' has no audio stream"

    with tempfile.TemporaryDirectory(prefix="vt-audio-") as tmp:
        wav = str(Path(tmp) / "mono.wav")
        await run_ffmpeg(["-i", path, "-vn", "-ac", "1", "-ar", "22050", wav],
                         timeout=600, heavy=False)
        lib = await asyncio.to_thread(_librosa_analysis, wav)

    # Silence map + broadcast loudness measured on the original file.
    _, stderr = await run_ffmpeg(
        ["-i", path, "-vn",
         "-af", "silencedetect=noise=-35dB:d=0.4,loudnorm=print_format=json",
         "-f", "null", "-"], timeout=600, heavy=False)
    silences = []
    pending = None
    for kind, value in _SILENCE_RE.findall(stderr):
        if kind == "start":
            pending = float(value)
        elif pending is not None:
            silences.append([round(pending, 2), round(float(value), 2)])
            pending = None
    loudness = {}
    matches = list(_LOUDNORM_JSON.finditer(stderr))
    if matches:
        meas = json.loads(matches[-1].group(0))
        loudness = {
            "integrated_lufs": float(meas.get("input_i", 0)),
            "true_peak_dbtp": float(meas.get("input_tp", 0)),
            "lra": float(meas.get("input_lra", 0)),
        }

    samples = lib.pop("samples")
    payload = {**lib, "silences": silences, "loudness": loudness}
    sidecar = await _merge_sidecar(path, "audio", payload)
    if sidecar is not None:
        await _notify_file_written(str(sidecar))

    wave_png = _draw_waveform(samples, lib["duration"], lib["beats"])
    wave_path = await shared._write_beside(str(_sidecar_path(path, ".waveform.png")))
    if wave_path is not None:
        await asyncio.to_thread(safe_write_bytes, wave_path, wave_png)
        await _notify_file_written(wave_path)

    beats = payload["beats"]
    beat_preview = ", ".join(f"{b:.2f}" for b in beats[:24])
    lines = [
        f"# Audio analysis — {_to_agents_relative(path)}",
        f"duration {payload['duration']:.2f}s · tempo {payload['tempo_bpm']} BPM · "
        f"{len(beats)} beats, {len(payload['bars'])} bars of {BEATS_PER_BAR}",
        f"beat grid starts: {beat_preview}{' …' if len(beats) > 24 else ''}",
    ]
    if loudness:
        lines.append(f"loudness: {loudness['integrated_lufs']:.1f} LUFS · "
                     f"peak {loudness['true_peak_dbtp']:.1f} dBTP · "
                     f"LRA {loudness['lra']:.1f}")
    if silences:
        shown = ", ".join(f"{a:.1f}-{b:.1f}s" for a, b in silences[:15])
        lines.append(f"silences (> 0.4s below -35dB): {shown}"
                     f"{' …' if len(silences) > 15 else ''}")
    else:
        lines.append("silences: none detected")
    if sidecar is not None:
        lines.append(
            "full beat grid + energy curve in sidecar: "
            f"{_to_agents_relative(str(sidecar))} — cut on these timestamps to beat-sync")
    else:
        lines.append("beat grid not kept beside the file: this session may not write there")
    return [_png_content(wave_png), TextContent(type="text", text="\n".join(lines))]


# ---------------------------------------------------------------------------
# align_audio — offset between two recordings of the same event
# ---------------------------------------------------------------------------
#
# GCC-PHAT on the 8 kHz mono waveforms: the cross-power spectrum is
# whitened (phase only), so a stationary ambience — wind, sea, room tone —
# yields a sharp peak at the true lag just like a click does. An
# onset-envelope correlation fails exactly there
# (drone ambience: −0.019 s at a flat 0.46 for a true +1.750 s), which PHAT
# recovers at 85× its runner-up. 8 kHz gives 0.125 ms resolution — far
# below a frame. Sign convention: target_time = ref_time + offset.

_ALIGN_SR = 8000
# Bound the FFT (two 20-min signals → 2^25 points, ~0.5 GB of spectra).
_ALIGN_MAX_SECONDS = 20 * 60.0
# Runner-up search excludes this radius around the peak (side lobes).
_RUNNER_UP_RADIUS = 0.02


def _align_waveforms(wav_ref: str, wav_tgt: str, max_offset: float) -> dict:
    import librosa
    import numpy as np

    sr = _ALIGN_SR
    yr, _ = librosa.load(wav_ref, sr=None, mono=True)
    yt, _ = librosa.load(wav_tgt, sr=None, mono=True)
    if len(yr) < sr or len(yt) < sr:
        raise ValueError("both files need at least 1 s of audio")
    if float(np.abs(yr).max()) < 1e-4 or float(np.abs(yt).max()) < 1e-4:
        raise ValueError("no usable audio energy in one of the files (silent?)")
    cap = int(_ALIGN_MAX_SECONDS * sr)
    truncated = len(yr) > cap or len(yt) > cap
    yr, yt = yr[:cap], yt[:cap]

    size = 1 << (len(yr) + len(yt) - 1).bit_length()
    fr = np.fft.rfft(yr, size)
    ft = np.fft.rfft(yt, size)
    cross = ft * np.conj(fr)
    cross /= (np.abs(cross) + 1e-9)
    # cc[k] peaks where yt[n] ≈ yr[n − k]: the target runs k samples LATE.
    # The valid lags are ASYMMETRIC: the target may start up to its own
    # length after the ref (+) and up to the ref's length before it (−).
    # Inside that range the zero-padded circular correlation is exact;
    # outside it aliases onto real lags of the opposite sign (a +54-frame
    # peak reads back as −1994). A symmetric clamp on the SHORTER file
    # would hide every offset past its length: a 13 s clip against a 50 s
    # recorder file could never find +32.5 s and would return the best
    # in-window lag (+2.7 s, peak 0.01) as if it were the answer.
    cc = np.fft.irfft(cross, size)
    lim = int(round(max_offset * sr))
    neg = max(1, min(lim, len(yr) - 1))
    pos = max(1, min(lim, len(yt) - 1))
    lags = np.arange(-neg, pos + 1)
    vals = cc[lags % size]
    best = int(np.argmax(vals))
    lag = int(lags[best])
    peak = float(vals[best])
    radius = int(_RUNNER_UP_RADIUS * sr)
    away = np.abs(lags - lag) > radius
    second = float(vals[away].max()) if away.any() else 0.0
    candidates: list[tuple[float, float]] = []
    for i in np.argsort(vals)[::-1]:
        if all(abs(int(lags[i]) - int(round(c[0] * sr))) > radius for c in candidates):
            candidates.append((int(lags[i]) / sr, float(vals[i])))
        if len(candidates) >= 3:
            break
    lo = max(0, -lag)
    hi = min(len(yr), len(yt) - lag)
    return {
        "offset": lag / sr, "peak": peak,
        "ratio": peak / max(second, 1e-6),
        "ref_duration": len(yr) / sr, "target_duration": len(yt) / sr,
        "overlap": max(0.0, (hi - lo) / sr), "truncated": truncated,
        "searched": (-neg / sr, pos / sr),
        "at_edge": lag <= -neg + radius or lag >= pos - radius,
        "candidates": candidates,
        "envelope_agreement": _envelope_agreement(yr, yt, lag, sr),
    }


_ENV_HOP = 0.05   # seconds per envelope sample


def _envelope_agreement(yr, yt, lag: int, sr: int) -> float | None:
    """Correlation of the two 50 ms log-RMS envelopes inside the implied
    overlap: an independent, phase-free check of the PHAT peak. Measured
    on a real camera/recorder pair: 0.66–0.77 at the true lag, 0.19–0.30
    at a wrong in-window peak."""
    import numpy as np

    hop = max(1, int(_ENV_HOP * sr))

    def env(y):
        n = len(y) // hop
        if n < 2:
            return None
        frames = y[: n * hop].reshape(n, hop)
        return 20.0 * np.log10(np.sqrt(np.mean(frames ** 2, axis=1)) + 1e-9)

    lo = max(0, -lag)
    hi = min(len(yr), len(yt) - lag)
    if hi - lo < 20 * hop:
        return None
    er, et = env(yr[lo:hi]), env(yt[lo + lag:hi + lag])
    if er is None or et is None:
        return None
    m = min(len(er), len(et))
    er, et = er[:m], et[:m]
    if er.std() < 1e-6 or et.std() < 1e-6:
        return None
    return float(np.corrcoef(er, et)[0, 1])


def _align_grade(ratio: float) -> str:
    if ratio >= 8:
        return "strong"
    if ratio >= 3:
        return "fair"
    return "weak"


_MIN_OVERLAP = 1.0
_MIN_AGREEMENT = 0.35


def align_sanity(res: dict, grade: str) -> tuple[str, list[str]]:
    """→ (grade, problems). A confident-looking peak can still be an
    impossible placement; the checks that catch it downgrade the grade
    and say why."""
    problems = []
    if res["overlap"] < _MIN_OVERLAP:
        problems.append(f"the implied placement leaves only {res['overlap']:.2f} s "
                        "of the two files overlapping — no shared event fits in it")
    if res["at_edge"]:
        problems.append("the peak sits at the edge of the searched range — the "
                        "true offset probably lies beyond it")
    agree = res.get("envelope_agreement")
    if agree is not None and agree < _MIN_AGREEMENT and grade != "strong":
        problems.append(f"the loudness envelopes disagree inside the overlap "
                        f"(agreement {agree:.2f}; a true match reads ≥ 0.5)")
    if problems and grade != "weak":
        grade = "weak"
    return grade, problems


async def handle_align_audio(args: dict):
    ref = await _resolve_path(args["ref"])
    target = await _resolve_path(args["target"])
    for label, raw, p in (("ref", args["ref"], ref), ("target", args["target"], target)):
        if (await asyncio.to_thread(safe_kind, p)).kind == "missing":
            return f"Error: {label} file not found: {raw}"
    try:
        max_offset = float(args.get("max_offset", 60.0))
    except (TypeError, ValueError):
        return "Error: max_offset must be a number of seconds"
    max_offset = min(600.0, max(1.0, max_offset))
    infos = {}
    for label, p in (("ref", ref), ("target", target)):
        infos[label] = await probe(p)
        if audio_stream(infos[label]) is None:
            return f"Error: {label} '{args[label]}' has no audio stream"

    with tempfile.TemporaryDirectory(prefix="vt-align-") as tmp:
        wavs = {}
        for label, p in (("ref", ref), ("target", target)):
            wav = str(Path(tmp) / f"{label}.wav")
            await run_ffmpeg(["-i", p, "-vn", "-ac", "1", "-ar", str(_ALIGN_SR), wav],
                             timeout=900, heavy=False)
            wavs[label] = wav
        try:
            res = await asyncio.to_thread(_align_waveforms, wavs["ref"], wavs["target"],
                                          max_offset)
        except ValueError as exc:
            return f"Error: {exc}"

    off = res["offset"]
    grade, problems = align_sanity(res, _align_grade(res["ratio"]))
    ref_rel, tgt_rel = _to_agents_relative(ref), _to_agents_relative(target)
    lo_s, hi_s = res["searched"]
    agree = res.get("envelope_agreement")
    shorter = min(res["ref_duration"], res["target_duration"])
    lines = [
        "# Audio alignment",
        f"ref:    {ref_rel} ({res['ref_duration']:.2f}s)",
        f"target: {tgt_rel} ({res['target_duration']:.2f}s)",
        f"offset: {off:+.4f} s  — target_time = ref_time + offset "
        f"(the moment at ref@10.000 is at target@{10.0 + off:.4f})",
        f"confidence: {grade} — PHAT peak {res['peak']:.3f}, "
        f"{res['ratio']:.0f}× the runner-up (searched {lo_s:+.2f}…{hi_s:+.2f} s "
        f"of max_offset ±{max_offset:g}"
        + ("; only the first 20 min of each file were compared" if res["truncated"] else "")
        + ")",
        f"placement: target starts at ref {-off:+.3f} s; the files overlap for "
        f"{res['overlap']:.2f} s ({100 * res['overlap'] / max(shorter, 1e-6):.0f}% of "
        f"the shorter one); envelope agreement inside the overlap "
        + (f"{agree:.2f}" if agree is not None else "n/a"),
        "candidates: " + ", ".join(f"{c[0]:+.4f} s ({c[1]:.3f})"
                                   for c in res["candidates"]),
        "To sync in a composition:",
        f"  - same timeline start as the ref clip: target clip in = ref.in {off:+.4f}"
        + (" (a negative result means the target starts later — use the start form)"
           if off < 0 else ""),
        f"  - same in-point: target start = ref.start {-off:+.4f}"
        + (" (audio/overlay clips need start ≥ 0 — trim the ref instead when this "
           "goes negative)" if off > 0 else ""),
    ]
    if problems:
        lines.append("IMPLAUSIBLE placement — do not use this offset as is:")
        lines.extend(f"  - {p}" for p in problems)
    if grade == "weak":
        lines.append("Weak result: the two recordings may not contain the same "
                     "event, or the true offset lies outside the searched "
                     "range — check the files, raise max_offset, align a "
                     "shorter excerpt around the shared event, or cross-check "
                     "the candidates against timecode.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# sample_frames — look at a source file at given timestamps
# ---------------------------------------------------------------------------


async def handle_sample_frames(args: dict):
    from PIL import Image

    path = await _resolve_path(args["path"])
    timestamps = args.get("timestamps") or []
    if not timestamps:
        return "Error: pass timestamps=[…] (seconds) to sample"
    if len(timestamps) > 24:
        return "Error: at most 24 timestamps per call"
    try:
        saved = await shared.picture_output(args["output_path"]) if args.get("output_path") else None
    except ValueError as exc:
        return f"Error: {exc}"
    info = await probe(path)
    if video_stream(info) is None:
        return f"Error: '{args['path']}' has no video stream"
    duration = media_duration(info)

    cells = []
    with tempfile.TemporaryDirectory(prefix="vt-sample-") as tmp:
        for i, t in enumerate(timestamps):
            t = max(0.0, min(float(t), max(0.0, duration - 0.04)))
            out = str(Path(tmp) / f"s{i}.png")
            await run_ffmpeg(
                ["-ss", f"{t:.3f}", "-i", path, "-frames:v", "1",
                 "-vf", "scale=-2:360", out],
                timeout=300, heavy=False)
            cells.append((f"t={t:.2f}s", Image.open(out).convert("RGB")))
        png = _grid(cells, columns=int(args.get("columns", 4)))
    note = f"{len(cells)} frame(s) from {_to_agents_relative(path)}"
    if saved:
        await asyncio.to_thread(shared.write_picture, saved, png)
        await _notify_file_written(saved)
        note += f"\nsaved: {_to_agents_relative(saved)}"
    return [_png_content(png), TextContent(type="text", text=note)]


# ---------------------------------------------------------------------------
# render_filmstrip — one small sprite of a clip's frames for a timeline
# ---------------------------------------------------------------------------

FILMSTRIP_MAX_FRAMES = 60
# Above 1080p each open input decodes a large frame: fewer of them.
FILMSTRIP_MAX_FRAMES_BIG = 20


def _millis(seconds: float) -> str:
    """Seconds with their three decimals, trailing zeros trimmed: 1234.5, 3."""
    return f"{seconds:.3f}".rstrip("0").rstrip(".")


async def filmstrip(path: str, times: list[float], height: int, out: str) -> None:
    """The frames of ``path`` at ``times``, each ``height`` pixels tall, side
    by side in the JPEG ``out``. One ffmpeg run under a claim at the gate,
    with a fast seek per frame, so a long clip is never decoded whole."""
    count = len(times)
    inputs: list[str] = []
    for t in times:
        inputs += ["-threads", "1", "-ss", f"{t:.3f}", "-i", path]
    chains = ";".join(f"[{i}:v:0]scale=-2:{height},setsar=1[f{i}]" for i in range(count))
    graph = chains + ";" + "".join(f"[f{i}]" for i in range(count)) + f"hstack=inputs={count}[strip]"
    await run_ffmpeg(inputs + ["-filter_complex", graph, "-map", "[strip]", "-frames:v", "1",
                               "-q:v", "4", out], timeout=120, heavy=True)


async def handle_render_filmstrip(args: dict):
    """``count`` frames spread over the clip, or over its ``start``..``end``
    span (a timeline clip's in and out), each ``height`` pixels tall, side by
    side in one JPEG: a page draws its timeline thumbnails from one file. One
    ffmpeg run with a fast seek per frame, so a long clip is never decoded
    whole."""
    path = await _resolve_path(args["path"])
    try:
        count = int(args.get("count", 10))
        height = int(args.get("height", 90))
    except (TypeError, ValueError):
        return "Error: count and height must be whole numbers"
    if not 2 <= count <= FILMSTRIP_MAX_FRAMES:
        return f"Error: count must be 2-{FILMSTRIP_MAX_FRAMES}"
    if not 32 <= height <= 240:
        return "Error: height must be 32-240"
    try:
        start = round(float(args.get("start") or 0), 3)
        end = None if args.get("end") is None else round(float(args["end"]), 3)
    except (TypeError, ValueError):
        return "Error: start and end must be seconds in the file"
    info = await probe(path)
    vs = video_stream(info)
    duration = media_duration(info)
    if vs is None or duration <= 0:
        return "Error: no video to take frames from"
    length = round(duration, 3)
    end = length if end is None else min(end, length)
    if start < 0 or end <= start:
        return (f"Error: the span must lie in the file, which is {duration:.2f} s long, "
                "with end after start")
    # Every frame is an input of its own (each decoder keeps one thread
    # below), so a source above 1080p takes fewer frames.
    if int(vs.get("height") or 0) > 1080:
        count = min(count, FILMSTRIP_MAX_FRAMES_BIG)
    # A span names its own file, so the clips of one source never share one:
    # each end in milliseconds, as the span itself is rounded.
    whole = start == 0 and end == length
    span = "" if whole else f"-{_millis(start)}-{_millis(end)}"
    name = f".filmstrip-{count}x{height}{span}.jpg"
    out_arg = args.get("output_path")
    out = (await _resolve_path(out_arg, writing=True) if out_arg
           else await shared._write_beside(str(_sidecar_path(path, name))))
    if out is None:
        return "Error: this session may not write beside the file: pass an output_path it may write"
    times = [round(start + (end - start) * (i + 0.5) / count, 3) for i in range(count)]
    await filmstrip(path, times, height, out)
    await _notify_file_written(out)
    # ffmpeg turns a frame by its rotation tag as it decodes: a quarter turn
    # shows the stored frame on its side.
    w, h = int(vs.get("width") or 16), int(vs.get("height") or 9)
    if round(stream_rotation(vs)) % 180:
        w, h = h, w
    frame_w = int(round(w * height / max(h, 1) / 2) * 2)
    return json.dumps({"output": _to_agents_relative(out), "count": count, "height": height,
                       "frame_width": frame_w, "start": start, "end": end, "times": times})
