"""log_footage: a folder of footage read once, written down for the edit.

Per clip: the probe, the shots, the loudness and where speech is likely.
The shots and the loudness are ``analyze_video``'s and ``analyze_audio``'s
own facts, kept in the same sidecar beside the clip (``<stem>.analysis.json``)
and read back from it when they are already there, so a second run costs
little. Three files are written, late, when every clip is read: one tall
contact sheet, ``footage-log.md`` and ``footage-log.json``. A run also reads
the ``footage-log.json`` an earlier run left in the output folder: each of
its clips carries its file's identity, so a folder nothing may be written
beside (a computer's) is finished by a second run too.

One clip at a time. Each ffmpeg run takes its own memory claim and gives it
back before the next; nothing here holds two. Each part of a clip ends
before the call's time does: a clip cut short is left for the next run,
and a clip a run started with that still does not fit is logged with what
it could read.

Speech is a guess from the sound alone (its level, how tonal it is, and
whether it rises and falls as talk does). The words come from the
Transcribe tool.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import time
from pathlib import Path

from mcp.types import ImageContent, TextContent

import analysis
import color as color_mod
import safe_fs
import shared
from fftools import (
    FFmpegError,
    audio_stream,
    finite,
    heavy_run,
    media_duration,
    probe,
    refuse_interlaced,
    run_ffmpeg,
    stream_color,
    stream_fps,
    stream_rotation,
    video_stream,
)
from shared import (
    _notify_file_written,
    clock,
    _resolve_path,
    _to_agents_relative,
    in_thread_until_cancelled,
    logger,
    safe_read_bytes,
    safe_write_bytes,
)

MEDIA_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mpg", ".mpeg", ".ts", ".mts", ".mxf",
              ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".aif", ".aiff"}
MAX_CLIPS = 200
MAX_ENTRIES = 5000
# The call's own ceiling is an hour: a folder that needs longer is finished
# by a second run, which reads the first run's log and sidecars.
BUDGET_S = 50 * 60
SHOT_THRESHOLD = 27.0
THUMBS = 5
THUMB_BOX = 224
INLINE_ROWS = 12
SHEET_MAX_HEIGHT = 60000
LOG_NAME = "footage-log"
# An earlier footage-log.json past this is not read back.
LOG_MAX_BYTES = 32 << 20
TOO_LONG_SHOTS = "too long to scan for shots in one call"
TOO_LONG = "too long to read in one call"

# --- speech, a guess ----------------------------------------------------------

SPEECH_SR = 8000
_FRAME = 256           # 32 ms at 8 kHz
_WINDOW_S = 1.0
SPEECH_VERSION = 1


def speech_spans(samples, sr: int = SPEECH_SR) -> list[list[float]]:
    """Where speech is likely in mono ``samples``. A second of sound reads
    as talk when three things hold together: enough of it stands clear of
    the clip's own floor, its level rises and falls at the pace of
    syllables (most of the envelope's movement between 2 and 8 Hz), and it
    mixes tonal and noisy moments (a voice alternates vowels and
    consonants: its spectral flatness between 200 Hz and 3.4 kHz spreads
    wide, where a held note, a music bed, wind or a hiss keeps one
    character). ``[[start, end], ...]`` in seconds, short gaps joined,
    short blips dropped. Music with a strong beat can pass: it is a guess."""
    import numpy as np

    count = len(samples) // _FRAME
    per_window = max(4, int(round(_WINDOW_S * sr / _FRAME)))
    if count < per_window:
        return []
    frames = np.asarray(samples[:count * _FRAME], dtype=np.float32).reshape(count, _FRAME)
    energy = np.mean(frames ** 2, axis=1) + 1e-12
    level = 10 * np.log10(energy)
    spectrum = np.abs(np.fft.rfft(frames * np.hanning(_FRAME), axis=1)) + 1e-9
    freqs = np.fft.rfftfreq(_FRAME, 1 / sr)
    band = spectrum[:, (freqs >= 200) & (freqs <= 3400)]
    flatness = np.exp(np.mean(np.log(band), axis=1)) / np.mean(band, axis=1)

    floor = float(np.percentile(level, 10))
    clear = level > max(floor + 8.0, -55.0)
    rate = np.fft.rfftfreq(per_window, _FRAME / sr)
    syllables = (rate >= 2.0) & (rate <= 8.0)
    taper = np.hanning(per_window)

    talk = np.zeros(count, dtype=bool)
    for start in range(0, count - per_window + 1, per_window // 2):
        window = slice(start, start + per_window)
        if float(np.mean(clear[window])) < 0.25:
            continue
        envelope = np.sqrt(energy[window])
        moves = np.abs(np.fft.rfft((envelope - envelope.mean()) * taper)) ** 2
        if moves[syllables].sum() < 0.3 * (moves[1:].sum() + 1e-12):
            continue
        spread = float(np.percentile(flatness[window], 90) - np.percentile(flatness[window], 10))
        if spread < 0.25:
            continue
        talk[window] |= clear[window]

    step = _FRAME / sr
    spans: list[list[float]] = []
    start = None
    for i, on in enumerate(talk):
        if on and start is None:
            start = i
        elif not on and start is not None:
            spans.append([start * step, i * step])
            start = None
    if start is not None:
        spans.append([start * step, count * step])
    joined: list[list[float]] = []
    for span in spans:
        if joined and span[0] - joined[-1][1] < 0.5:
            joined[-1][1] = span[1]
        else:
            joined.append(span)
    return [[round(a, 2), round(b, 2)] for a, b in joined if b - a >= 0.6]


def _speech_of_wav(wav: str) -> list[list[float]]:
    """``speech_spans`` over a mono WAV read block by block: the spans of
    each minute, joined, so an hour of sound is never held at once."""
    import soundfile as sf

    spans: list[list[float]] = []
    with sf.SoundFile(wav) as fh:
        sr = fh.samplerate
        block = 60 * sr
        offset = 0.0
        while True:
            samples = fh.read(block, dtype="float32", always_2d=False)
            if len(samples) == 0:
                break
            for a, b in speech_spans(samples, sr):
                if spans and offset + a - spans[-1][1] < 0.5:
                    spans[-1][1] = round(offset + b, 2)
                else:
                    spans.append([round(offset + a, 2), round(offset + b, 2)])
            offset += len(samples) / sr
    return spans


# --- one clip ----------------------------------------------------------------


def _identity(path: str) -> dict:
    st = shared.read_identity(path)
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _read_sidecar(path: str) -> dict:
    try:
        data = json.loads(safe_read_bytes(path, analysis._SIDECAR_MAX_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _kept(entry, source: dict, duration: float, vs: dict | None = None) -> bool:
    """Whether a sidecar's entry is of this very file: the same size and
    time when the entry names them, else (one ``analyze_video`` wrote) the
    same duration, size and rate."""
    if not isinstance(entry, dict):
        return False
    if isinstance(entry.get("source"), dict):
        return entry["source"] == source
    try:
        if abs(float(entry.get("duration")) - duration) > 0.05:
            return False
        if vs is not None:
            return (entry.get("resolution") == f"{vs.get('width')}x{vs.get('height')}"
                    and abs(float(entry.get("fps")) - stream_fps(vs)) <= 0.01)
        return True
    except (TypeError, ValueError):
        return False


def _numbers(value, keys) -> bool:
    return isinstance(value, dict) and all(
        isinstance(value.get(k), (int, float)) and not isinstance(value.get(k), bool) for k in keys)


def _earlier_shots(old: dict) -> list[dict] | None:
    """The shots an earlier log measured for this file, at this threshold."""
    shots = old.get("shots")
    if old.get("shot_threshold") != SHOT_THRESHOLD or not isinstance(shots, list) or not shots:
        return None
    if not all(_numbers(s, ("index", "start", "end", "duration")) for s in shots):
        return None
    return [{k: s[k] for k in ("index", "start", "end", "duration")} for s in shots]


def _earlier_sound(old: dict) -> tuple[dict, list[list[float]]] | None:
    """The loudness and speech an earlier log measured for this file."""
    if old.get("speech_version") != SPEECH_VERSION or not isinstance(old.get("speech"), list):
        return None
    if not all(_numbers(s, ("start", "end")) for s in old["speech"]):
        return None
    loudness = old.get("loudness") if isinstance(old.get("loudness"), dict) else {}
    loudness = {k: v for k, v in loudness.items()
                if k in ("integrated_lufs", "true_peak_dbtp", "lra")
                and (v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)))}
    return loudness, [[float(s["start"]), float(s["end"])] for s in old["speech"]]


async def _shots(path: str, vs: dict, duration: float, source: dict, sidecar: dict,
                 old: dict) -> tuple[list[dict], bool]:
    kept = sidecar.get("video")
    if (_kept(kept, source, duration, vs) and kept.get("threshold") == SHOT_THRESHOLD
            and isinstance(kept.get("shots"), list)):
        return kept["shots"], True
    earlier = _earlier_shots(old)
    if earlier is not None:
        return earlier, True
    await refuse_interlaced(path, vs)
    found = await in_thread_until_cancelled(analysis._detect_shots, path, SHOT_THRESHOLD)
    found = found or [(0.0, duration)]
    shots = [{"index": i, "start": round(s, 3), "end": round(e, 3), "duration": round(e - s, 3)}
             for i, (s, e) in enumerate(found)]
    payload = {"duration": round(duration, 3), "fps": round(stream_fps(vs), 3),
               "resolution": f"{vs.get('width')}x{vs.get('height')}", "threshold": SHOT_THRESHOLD,
               "shots": shots, "source": source}
    written = await analysis._merge_sidecar(path, "video", payload)
    if written is not None:
        await _notify_file_written(str(written))
    return shots, False


async def _sound(path: str, duration: float, source: dict, sidecar: dict,
                 old: dict) -> tuple[dict, list[list[float]], bool]:
    """The clip's loudness and its likely speech: one ffmpeg run reads the
    sound once, measuring it and writing a small mono copy the guess is made
    from. Both are kept in the sidecar."""
    kept = sidecar.get("speech")
    if _kept(kept, source, duration) and kept.get("version") == SPEECH_VERSION:
        return kept.get("loudness") or {}, kept.get("spans") or [], True
    earlier = _earlier_sound(old)
    if earlier is not None:
        return earlier[0], earlier[1], True
    with tempfile.TemporaryDirectory(prefix="vt-footage-") as tmp:
        wav = os.path.join(tmp, "mono.wav")
        _, stderr = await run_ffmpeg(
            ["-i", path, "-map", "0:a:0", "-vn", "-af", "loudnorm=print_format=json", "-f", "null", "-",
             "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(SPEECH_SR), "-c:a", "pcm_s16le", wav],
            timeout=1800)
        spans = await asyncio.to_thread(_speech_of_wav, wav)
    loudness: dict = {}
    matches = list(analysis._LOUDNORM_JSON.finditer(stderr))
    if matches:
        try:
            meas = json.loads(matches[-1].group(0))
            loudness = {"integrated_lufs": finite(meas.get("input_i")),
                        "true_peak_dbtp": finite(meas.get("input_tp")),
                        "lra": finite(meas.get("input_lra"))}
        except (ValueError, TypeError):
            loudness = {}
    payload = {"version": SPEECH_VERSION, "duration": round(duration, 3), "source": source,
               "loudness": loudness, "spans": spans}
    written = await analysis._merge_sidecar(path, "speech", payload)
    if written is not None:
        await _notify_file_written(str(written))
    return loudness, spans, False


def _thumb_height(width: int, height: int) -> int:
    """Each thumbnail's height: the frame as it shows, fitted in the box,
    an even number of pixels."""
    if width >= height:
        return max(2, round(THUMB_BOX * height / max(width, 1) / 2) * 2)
    return THUMB_BOX


async def _thumbs(path: str, times: list[float], width: int, height: int) -> tuple[bytes, list[float]] | None:
    """The clip's frames at ``times`` as one small JPEG strip, by
    ``analysis.filmstrip``'s one ffmpeg run (its claim, its fast seeks, its
    upright frames): kept as bytes until the sheet is drawn."""
    with tempfile.TemporaryDirectory(prefix="vt-footage-") as tmp:
        out = os.path.join(tmp, "strip.jpg")
        await analysis.filmstrip(path, times, _thumb_height(width, height), out)
        with open(out, "rb") as fh:
            return fh.read(), times


def _thumb_times(shots: list[dict], duration: float) -> list[float]:
    """The middle of each shot when there are few, else evenly spread."""
    if 1 < len(shots) <= THUMBS:
        return [round((s["start"] + s["end"]) / 2, 3) for s in shots]
    return [round(duration * (i + 0.5) / THUMBS, 3) for i in range(THUMBS)]


class _OutOfTime(Exception):
    """A clip's work would not end before the call's time does."""


async def _within(coro, deadline: float):
    """``coro`` run until ``deadline`` (on ``_now``'s clock). A cancel at the
    deadline reaches the work as its stop: the scan ends, ffmpeg is killed."""
    left = deadline - _now()
    if left <= 0:
        coro.close()
        raise _OutOfTime
    try:
        return await asyncio.wait_for(coro, left)
    except TimeoutError:
        raise _OutOfTime from None


def _measured(record: dict) -> bool:
    """Whether reading the clip took this run's time: a part measured, not
    read back. A clip after only read-back ones still has the whole call."""
    reused = record.get("reused") or []
    shots = "shots" in record and record.get("too_long") is None and "shots" not in reused
    sound = "speech_version" in record and "sound" not in reused
    return shots or sound or record.get("too_long") is not None


async def _read_clip(path: str, name: str, deadline: float, first: bool = False,
                     old: dict | None = None) -> tuple[dict, tuple | None]:
    """One clip's record and its thumbnails. A clip the tool cannot read is
    a record with its ``problem``, never a failed call. Each part ends by
    ``deadline``, else ``_OutOfTime``: but the run's ``first`` clip keeps
    what it could read, with a problem line, so the next run moves on.
    ``old`` is this clip's record in an earlier log."""
    record: dict = {"name": name, "path": _to_agents_relative(path)}
    try:
        info = await probe(path)
    except (FFmpegError, OSError) as exc:
        record["problem"] = str(exc)[:200]
        return record, []
    duration = media_duration(info)
    vs, aus = video_stream(info), audio_stream(info)
    record["duration"] = round(duration, 3)
    record["size_mb"] = round(float((info.get("format") or {}).get("size", 0) or 0) / 1e6, 2)
    if vs is None and aus is None:
        record["problem"] = "no video and no sound in it"
        return record, []
    source = await asyncio.to_thread(_identity, path)
    record["source"] = source
    old = old if isinstance(old, dict) and old.get("source") == source else {}
    if old.get("too_long") == "all":
        record["problem"] = TOO_LONG
        record["too_long"] = "all"
        return record, None
    sidecar_path = await shared._read_beside(str(analysis._sidecar_path(path, ".analysis.json")))
    sidecar = await asyncio.to_thread(_read_sidecar, sidecar_path) if sidecar_path else {}
    reused = []
    problems = []
    # The sound first: it is quick beside the shots, so a clip too long to
    # scan in one call still gets its sound.
    if aus is not None:
        record["audio"] = {"codec": aus.get("codec_name"), "sample_rate": int(aus.get("sample_rate") or 0),
                           "channels": aus.get("channels")}
        try:
            loudness, spans, kept = await _within(_sound(path, duration, source, sidecar, old), deadline)
        except _OutOfTime:
            if not first:
                raise
            record.pop("audio")
            record["problem"] = TOO_LONG
            record["too_long"] = "all"
            return record, None
        except FFmpegError as exc:
            problems.append(f"its sound could not be read: {str(exc)[:120]}")
        else:
            if kept:
                reused.append("sound")
            record["loudness"] = loudness
            record["speech"] = [{"start": a, "end": b} for a, b in spans]
            record["speech_seconds"] = round(sum(b - a for a, b in spans), 2)
            record["speech_version"] = SPEECH_VERSION
    strip = None
    if vs is not None:
        rotation = stream_rotation(vs)
        turned = abs(rotation) % 180 == 90
        transfer = stream_color(vs).get("color_transfer")
        record["video"] = {
            "width": vs.get("height") if turned else vs.get("width"),
            "height": vs.get("width") if turned else vs.get("height"),
            "fps": round(stream_fps(vs), 3), "codec": vs.get("codec_name"),
            **({"rotation": rotation} if rotation else {}),
            **({"hdr": color_mod.HDR_TRANSFERS[transfer]} if transfer in color_mod.HDR_TRANSFERS else {}),
        }
        whole = [{"index": 0, "start": 0.0, "end": round(duration, 3), "duration": round(duration, 3)}]
        if old.get("too_long") == "shots":
            record["shots"] = whole
            record["too_long"] = "shots"
            problems.append(TOO_LONG_SHOTS)
        else:
            try:
                record["shots"], kept = await _within(_shots(path, vs, duration, source, sidecar, old), deadline)
                record["shot_threshold"] = SHOT_THRESHOLD
                if kept:
                    reused.insert(0, "shots")
            except _OutOfTime:
                if not first:
                    raise
                record["shots"] = whole
                record["too_long"] = "shots"
                problems.append(TOO_LONG_SHOTS)
            except (shared.Stopped, asyncio.CancelledError):
                raise
            except ValueError as exc:
                record["shots"] = whole
                problems.append(str(exc))
            except Exception as exc:  # a clip the scan cannot decode still gets its line
                logger.info("log_footage: no shots for %s: %s", name, exc)
                record["shots"] = whole
                problems.append(f"its frames could not be read: {str(exc)[:120]}")
        if _now() < deadline:
            try:
                strip = await _within(_thumbs(path, _thumb_times(record["shots"], duration),
                                              record["video"]["width"], record["video"]["height"]), deadline)
            except _OutOfTime:
                if not first:
                    raise
            except FFmpegError as exc:
                logger.info("log_footage: no thumbnails for %s: %s", name, exc)
    if problems:
        record["problem"] = "; ".join(problems)
    if reused:
        record["reused"] = reused
    return record, strip


# --- the three files ------------------------------------------------------------


def _clip_label(record: dict) -> str:
    bits = [record["name"]]
    if "duration" in record:
        bits.append(clock(record["duration"]))
    video = record.get("video")
    if video:
        bits.append(f"{video['width']}x{video['height']} @ {video['fps']:g}")
        bits.append(f"{len(record.get('shots', []))} shot(s)")
    if record.get("loudness", {}).get("integrated_lufs") is not None and record.get("audio"):
        bits.append(f"{record['loudness']['integrated_lufs']:.1f} LUFS")
    if record.get("speech_seconds"):
        bits.append(f"speech likely {record['speech_seconds']:.0f}s")
    if record.get("problem"):
        bits.append(f"PROBLEM: {record['problem']}")
    return " · ".join(bits)


_LABEL_H, _GAP, _TIME_H = 22, 6, 14


def _sheet_size(rows: list[tuple[dict, tuple | None]]) -> tuple[int, int]:
    """The sheet's canvas before it is shrunk: what drawing it holds."""
    width = THUMBS * (THUMB_BOX + _GAP) + _GAP
    height = sum(_LABEL_H + THUMB_BOX + _TIME_H + _GAP for _, strip in rows if strip)
    return width, height


def contact_sheet(rows: list[tuple[dict, tuple | None]]) -> bytes | None:
    """One tall picture: a row per clip, its line of facts over its
    thumbnails, each with its time. Each clip's strip is decoded as its row
    is drawn. JPEG bytes, or None with no row."""
    from PIL import Image, ImageDraw

    strips = []
    for record, strip in rows:
        if not strip:
            continue
        try:
            with Image.open(io.BytesIO(strip[0])) as im:
                im.load()
                strips.append((record, strip[1], im.size))
        except OSError:
            continue
    if not strips:
        return None
    gap = _GAP
    width = THUMBS * (THUMB_BOX + gap) + gap
    heights = [_LABEL_H + size[1] + _TIME_H + gap for _, _, size in strips]
    scale = min(1.0, SHEET_MAX_HEIGHT / sum(heights))
    sheet = Image.new("RGB", (width, sum(heights)), "#101010")
    draw = ImageDraw.Draw(sheet)
    y = 0
    by_record = {id(record): strip for record, strip in rows if strip}
    for (record, times, size), height in zip(strips, heights):
        draw.text((gap, y + 4), _clip_label(record)[:200], fill="#f0f0f0")
        with Image.open(io.BytesIO(by_record[id(record)][0])) as im:
            frame_w = im.width // max(1, len(times))
            x = gap
            for n, t in enumerate(times):
                sheet.paste(im.crop((n * frame_w, 0, (n + 1) * frame_w, im.height)).convert("RGB"), (x, y + _LABEL_H))
                draw.text((x + 2, y + _LABEL_H + im.height + 1), clock(t), fill="#a0a0a0")
                x += THUMB_BOX + gap
        y += height
    if scale < 1.0:
        sheet = sheet.resize((max(1, round(width * scale)), SHEET_MAX_HEIGHT))
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue()


def _loudness_cell(record: dict, loud: float | None, video: dict | None) -> str:
    """The log's loudness: a sound track's, ``silent`` for a track with
    nothing in it, ``no sound`` for a clip that has no sound track at all."""
    if record.get("audio"):
        return f"{loud:.1f} LUFS" if loud is not None else "silent"
    return "no sound" if video else ""


def markdown_log(folder_rel: str, records: list[dict], skipped: list[str], not_reached: list[str]) -> str:
    good = [r for r in records if "duration" in r]
    lines = [f"# Footage log: {folder_rel}", "",
             f"{len(records)} clip(s), {clock(sum(r['duration'] for r in good))} in all, "
             f"{sum(r.get('size_mb', 0) for r in good):.0f} MB.",
             "Speech is a guess from the sound alone. Use the Transcribe tool for the words.", "",
             "| Clip | Length | Picture | Shots | Loudness | Speech likely |", "|---|---|---|---|---|---|"]
    for r in records:
        video = r.get("video")
        picture = (f"{video['width']}x{video['height']} @ {video['fps']:g} {video['codec']}"
                   + (f" {video['hdr']}" if video.get("hdr") else "")) if video else "sound only"
        loud = r.get("loudness", {}).get("integrated_lufs")
        lines.append("| " + " | ".join([
            r["name"], clock(r["duration"]) if "duration" in r else "?",
            picture if "duration" in r else "not read",
            str(len(r["shots"])) if "shots" in r else "",
            _loudness_cell(r, loud, video),
            f"{r['speech_seconds']:.0f}s" if r.get("speech_seconds") else ("none" if r.get("audio") else ""),
        ]) + " |")
    for r in records:
        lines += ["", f"## {r['name']}"]
        if r.get("problem"):
            lines.append(f"Problem: {r['problem']}")
        if len(r.get("shots", [])) > 1:
            lines.append("Shots: " + ", ".join(f"{clock(s['start'])}-{clock(s['end'])}" for s in r["shots"][:60])
                         + (f", and {len(r['shots']) - 60} more" if len(r["shots"]) > 60 else ""))
        if r.get("speech"):
            lines.append("Speech likely: " + ", ".join(f"{clock(s['start'])}-{clock(s['end'])}"
                                                         for s in r["speech"][:60])
                         + (f", and {len(r['speech']) - 60} more" if len(r["speech"]) > 60 else ""))
    if not_reached:
        lines += ["", "## Not read yet", "The call's time ran out before these. Run log_footage again: "
                  "the clips above are read back from this log.", *[f"- {n}" for n in not_reached]]
    if skipped:
        lines += ["", "## Not media", *[f"- {n}" for n in skipped[:50]]]
    return "\n".join(lines) + "\n"


# --- the tool ------------------------------------------------------------------

_now = time.monotonic


async def _earlier_log(out_folder: str) -> dict[str, dict]:
    """The clips of the footage-log.json an earlier run left in the output
    folder, by name; nothing when there is none or it cannot be read. Each
    is used only for the file whose identity it names."""
    try:
        path = await _resolve_path(f"{out_folder.rstrip('/')}/{LOG_NAME}.json")
        raw = await asyncio.to_thread(safe_read_bytes, path, LOG_MAX_BYTES)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return {}
    clips = data.get("clips") if isinstance(data, dict) else None
    if not isinstance(clips, list):
        return {}
    return {c["name"]: c for c in clips
            if isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("source"), dict)}


def _list_folder(folder: str) -> tuple[list[str], list[str]]:
    """The folder's own files: ``(media names, other names)``, hidden files
    and the log's own files left out. No link is followed and no subfolder
    is entered."""
    root = shared._write_root()
    rel = safe_fs.rel_under(folder, root)
    step = next(safe_fs.walk_beneath(root, rel, max_entries=MAX_ENTRIES))
    media, other = [], []
    for name in step.files:
        if name.startswith(".") or name.startswith(LOG_NAME + "."):
            continue
        (media if Path(name).suffix.lower() in MEDIA_EXTS else other).append(name)
    side = (".analysis.json", ".shots.png", ".waveform.png")
    return media, [n for n in other if not n.endswith(side)]


async def handle_log_footage(args: dict):
    started = _now()
    if not args.get("folder"):
        return "Error: folder is needed: the folder of footage to log."
    folder = await _resolve_path(args["folder"])
    try:
        media, other = await asyncio.to_thread(_list_folder, folder)
    except StopIteration:
        return f"Error: '{args['folder']}' could not be listed."
    except safe_fs.TooManyEntries:
        return f"Error: '{args['folder']}' holds more than {MAX_ENTRIES} files. Log a smaller folder."
    except OSError as exc:
        return f"Error: '{args['folder']}' is not a folder the tool can list ({exc.strerror or exc})."
    if not media:
        return f"Error: '{args['folder']}' holds no video or sound file of its own (subfolders are not read)."
    over = media[MAX_CLIPS:]
    media = media[:MAX_CLIPS]

    out_folder = args.get("output_folder") or args["folder"]
    if not args.get("output_folder") and shared._on_a_computer(folder):
        return ("Error: this folder is on a computer, so the log cannot be written in it. "
                "Pass output_folder, such as a folder in the workspace.")
    targets = {}
    for ext in ("md", "json", "jpg"):
        targets[ext] = await _resolve_path(f"{out_folder.rstrip('/')}/{LOG_NAME}.{ext}", writing=True)
    try:
        for ext in ("json", "md", "jpg"):
            shared.declare(targets[ext])
    except ValueError as exc:
        return f"Error: {exc}"

    earlier = await _earlier_log(out_folder)
    deadline = started + BUDGET_S
    # Every clip, and the analysis kept beside it, is judged before the first
    # is read: a call that goes on as a job asks the platform nothing later.
    places: dict[str, str | ValueError] = {}
    for name in media:
        if _now() >= deadline:
            break
        try:
            places[name] = await _resolve_path(f"{folder}/{name}")
        except ValueError as exc:
            places[name] = exc
    beside = [str(analysis._sidecar_path(p, ".analysis.json")) for p in places.values() if isinstance(p, str)]
    await shared.judge_beside(beside, writing=False)
    await shared.judge_beside(beside, writing=True)
    shared.work_begins()

    rows: list[tuple[dict, tuple | None]] = []
    not_reached: list[str] = []
    first = True
    for index, name in enumerate(media):
        if _now() >= deadline or name not in places:
            not_reached = media[index:]
            break
        path = places[name]
        if isinstance(path, ValueError):
            rows.append(({"name": name, "path": name, "problem": str(path)[:200]}, None))
            continue
        try:
            row = await _read_clip(path, name, deadline, first, earlier.get(name))
        except _OutOfTime:
            not_reached = media[index:]
            break
        rows.append(row)
        if _measured(row[0]):
            first = False

    records = [record for record, _ in rows]
    folder_rel = _to_agents_relative(folder)
    width, height = _sheet_size(rows)
    # Drawing holds the canvas and its shrunk copy.
    async with heavy_run(width * height * 3 * 2):
        sheet = await asyncio.to_thread(contact_sheet, rows)
    data = {"folder": folder_rel, "clips": records, "not_read_yet": not_reached + over,
            "not_media": other[:200], "speech_note": "a guess from the sound alone"}
    await asyncio.to_thread(safe_write_bytes, targets["json"], (json.dumps(data, indent=1) + "\n").encode("utf-8"))
    await asyncio.to_thread(safe_write_bytes, targets["md"],
                            markdown_log(folder_rel, records, other, not_reached + over).encode("utf-8"))
    written = [targets["md"], targets["json"]]
    if sheet is not None:
        await asyncio.to_thread(safe_write_bytes, targets["jpg"], sheet)
        written.append(targets["jpg"])
    for path in written:
        await _notify_file_written(path)

    lines = [f"# Footage log: {folder_rel}",
             f"{len(records)} clip(s) read" + (f", {len(not_reached) + len(over)} not read yet" if not_reached or over else "")
             + f", in {_now() - started:.0f}s"]
    lines += [f"  {_clip_label(r)}" for r in records[:40]]
    if len(records) > 40:
        lines.append(f"  and {len(records) - 40} more, in the log")
    if not_reached:
        lines.append(f"The call's time ran out before {len(not_reached)} clip(s). Run log_footage again: "
                     "the clips already read come back from this log.")
    if over:
        lines.append(f"The folder holds {len(media) + len(over)} clips: the first {MAX_CLIPS} were read. "
                     "Move the rest to a second folder and log that.")
    lines.append("written: " + " · ".join(_to_agents_relative(p) for p in written))
    lines.append("Speech is a guess from the sound alone: transcribe a clip for its words.")
    result: list = [TextContent(type="text", text="\n".join(lines))]
    if sheet is not None and len([1 for _, strip in rows if strip]) <= INLINE_ROWS:
        import base64
        result.insert(0, ImageContent(type="image", data=base64.b64encode(sheet).decode(), mimeType="image/jpeg"))
    return result
