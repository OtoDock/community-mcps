"""edit_video: one-shot operations on a single file, no composition needed.

Operations run sequentially through tmp intermediates; the pipeline stops at
the first failed op (later ops depend on earlier output — unlike document
edits, partial application would silently produce the wrong video).

Colour: every op that re-encodes video carries the timeline's contract
(color.edit_contract) — the source's colorimetry declared at the chain
head, matrix/range converted where the op scales (or by a no-size-change
scale where it does not), `format=yuv420p`, the Rec.709 pin — so outputs
are tagged truthfully and RGB ops (LUTs, GIF palettes, subtitles) decode
with the right matrix. HDR / BT.2020 sources pass through with their tags
and bit depth: a one-shot op never tone-maps. `-c:v copy` ops are untouched.
"""

import asyncio
import re
import shutil
import tempfile
from pathlib import Path

import audiofx as audiofx_mod
import captions as captions_mod
import color as color_mod
import fonts as fonts_mod
import shared
import slowmo as slowmo_mod
import stab as stab_mod
from fftools import (
    FFmpegError,
    _f,
    atempo_chain,
    audio_stream,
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
    LANDED_GONE,
    Stop,
    _normalize_operations,
    _notify_file_written,
    _on_a_computer,
    _op_type,
    _resolve_path,
    _to_agents_relative,
    in_thread_until_cancelled,
    landed_size_mb,
    place_file,
    safe_kind,
)

# A subtitle font past this is no font.
_FONT_MAX_BYTES = 64 * 1024 * 1024


async def _missing(path: str) -> bool:
    return (await asyncio.to_thread(safe_kind, path)).kind == "missing"

_ENCODE = ["-c:v", "libx264", "-preset", "medium", "-crf", "18",
           "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]

_AUDIO_EXTS = {"wav": ".wav", "mp3": ".mp3", "aac": ".m4a", "flac": ".flac"}


async def _step(args: list[str], timeout: float = 1800) -> None:
    await run_ffmpeg(args, timeout=timeout)


async def _contract(src: str, info: dict | None = None):
    """The op's colour atoms from the source's probe — None when the file
    has no video stream (audio-only sources keep working where they did)."""
    info = info if info is not None else await probe(src)
    vs = video_stream(info)
    if vs is None:
        return None
    return color_mod.edit_contract(stream_color(vs), vs.get("height"))


def _vf(c, filters: list[str], has_scale: bool = False) -> str:
    """head → op filters → tail (or the bare filters without a contract)."""
    atoms = filters if c is None else [c.head, *filters, *c.tail(has_scale)]
    return ",".join(f for f in atoms if f)


def _hdr_note(c) -> str:
    if c is None or not c.keep:
        return ""
    kind = color_mod.HDR_TRANSFERS.get(c.source.get("transfer"), "BT.2020")
    return (f"; source kept {kind} as it is (edit_video never tone-maps — "
            "for an SDR deliverable build a composition with color.convert)")


class Unsure(str):
    """The note of an op that wrote its file and cannot vouch for all of it:
    the answer says to check it, never that it is ok."""


async def handle_edit_video(args: dict):
    src = await _resolve_path(args["path"])
    if await _missing(src):
        return f"Error: file not found: {args['path']}"
    if not args.get("output_path") and _on_a_computer(src):
        return ("Error: this video is on a computer, so its folder is not a place to write. "
                "Pass output_path, such as a path in the workspace.")
    operations = _normalize_operations(args.get("operations"))
    if not operations:
        return ("Error: no operations given. Supported: "
                + ", ".join(sorted(_OPS)))

    if len(operations) > 1 and any(_op_type(op) == "cut_out" for op in operations):
        return _fail([], "cut_out", _cut_out_alone())
    # A subtitle font named by name that the tool lacks is fetched before the
    # first op runs: a failed fetch stops nothing halfway.
    for op in operations:
        if _op_type(op) == "burn_subtitles" and not op.get("font_file"):
            try:
                await captions_mod.font_for(op.get("font"))
            except fonts_mod.FontError as exc:
                return _fail([], "burn_subtitles", str(exc))

    # Every file the ops read or write, and the output, is judged before the
    # first op runs: a call that goes on as a job asks the platform nothing
    # once its work began.
    for op in operations:
        kind = _op_type(op)
        if kind not in _OPS:
            return _fail([], kind or "(missing type)", f"unknown operation — valid: {', '.join(sorted(_OPS))}")
    out_ext = _output_ext(operations)
    default_name = Path(src).stem + "_edited" + out_ext
    out_arg = args.get("output_path")
    out = await _resolve_path(out_arg or str(Path(src).parent / default_name), writing=True)
    adjusted = Path(out).suffix.lower() != out_ext.lower()
    if adjusted:
        # Another name is another place: judged again.
        out = await _resolve_path(str(Path(out).with_suffix(out_ext)), writing=True)
    try:
        shared.declare(out)
    except ValueError as exc:
        return f"Error: {exc}"
    judged = []
    for op in operations:
        try:
            judged.append(await _with_files(op))
        except ValueError as exc:
            return _fail([], _op_type(op), str(exc))
    operations = judged
    if _op_type(operations[0]) == "stabilize" and shared.handing():
        # A first stabilize reads and writes its analysis beside the source.
        try:
            shakiness = stab_mod.spec_params(operations[0])["shakiness"]
        except ValueError as exc:
            return _fail([], "stabilize", str(exc))
        cache = [str(await asyncio.to_thread(stab_mod.sidecar_path, src, None, shakiness))]
        await shared.judge_beside(cache, writing=False)
        await shared.judge_beside(cache, writing=True)
    shared.work_begins()

    notes: list[str] = []
    unsure = False
    tmp = Path(tempfile.mkdtemp(prefix="vt-edit-"))
    try:
        current = src
        for i, op in enumerate(operations):
            kind = _op_type(op)
            try:
                current, note = await _OPS[kind](current, tmp / f"step{i}", op)
                if isinstance(note, Unsure):
                    unsure = True
                    notes.append(f"check this: {kind}: {note.rstrip('.')}. Look at it with sample_frames first.")
                else:
                    notes.append(f"ok: {kind}: {note}")
            except (FFmpegError, ValueError) as exc:
                return _fail(notes, kind, str(exc))

        if adjusted:
            notes.append(f"note: output extension adjusted to {out_ext}")
        if current == src or Path(current).suffix.lower() != out_ext.lower():
            return _fail(notes, "pipeline", "nothing was produced")
        # The step's own file lands on the output beneath the mount, whole or
        # not at all, never through a link put on the way.
        await asyncio.to_thread(place_file, current, out)
        await _notify_file_written(out)

        try:
            size = await asyncio.to_thread(landed_size_mb, shared.landed(out))
            info = await probe(shared.landed(out))
            dur = media_duration(info)
            summary = f"{dur:.2f}s · {size:.1f} MB"
        except FileNotFoundError:
            return "Error: " + LANDED_GONE.format(name=Path(out).name)
        except FFmpegError:
            summary = "written"
        notes.append(f"saved: {_to_agents_relative(out)} ({summary})")
        if not unsure:
            notes.append("Show it to the user with display_video when appropriate.")
        return "\n".join(notes)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _with_files(op: dict) -> dict:
    """A copy of ``op`` with every file it names resolved for the session:
    the files it reads, and the cut-out's alpha file, which it writes."""
    import colormatch

    kind = _op_type(op)
    op = dict(op)
    if kind == "concat":
        op["paths"] = [await _resolve_path(p) for p in op.get("paths", [])]
    elif kind == "replace_audio":
        op["audio_path"] = await _resolve_path(op.get("audio_path", ""))
    elif kind == "match_color" and op.get("ref"):
        ref_path, _ = colormatch.parse_ref(op["ref"])
        op["ref"] = f"{await _resolve_path(ref_path)}@{str(op['ref']).rpartition('@')[2]}"
    elif kind == "burn_subtitles":
        op["subtitle_path"] = await _resolve_path(op.get("subtitle_path", ""))
        if op.get("font_file"):
            op["font_file"] = await _resolve_path(op["font_file"])
    elif kind == "cut_out" and isinstance(op.get("alpha"), str) and op["alpha"].lower().endswith(".webm"):
        op["alpha"] = await _resolve_path(op["alpha"], writing=True)
        shared.declare(op["alpha"])
    return op


def _output_ext(operations: list[dict]) -> str:
    """The kind of file the last op makes, as its name ends."""
    last = operations[-1]
    kind = _op_type(last)
    if kind == "extract_audio":
        return _AUDIO_EXTS.get(str(last.get("format", "wav")).lower(), ".wav")
    return {"to_gif": ".gif", "to_webp": ".webp"}.get(kind, ".mp4")


#: The last line of an edit that stopped: the answer of a failed edit.
STOPPED = "Pipeline stopped — no output written."


def _fail(notes: list[str], kind: str, message: str) -> str:
    notes.append(f"error: {kind}: {message}")
    notes.append(STOPPED)
    return "\n".join(notes)


# ---------------------------------------------------------------------------
# Individual ops — each returns (output_path, note)
# ---------------------------------------------------------------------------


async def _op_trim(src: str, base, op: dict):
    start = float(op.get("start", 0))
    end = op.get("end")
    if end is None or float(end) <= start:
        raise ValueError("trim needs start < end (seconds)")
    c = await _contract(src)
    colour = ["-vf", _vf(c, [])] if c is not None else []
    out = str(base) + ".mp4"
    await _step(["-ss", _f(start), "-to", _f(end), "-i", src, *colour,
                 *_ENCODE, out])
    return out, f"kept {start}-{end}s" + _hdr_note(c)


async def _op_remove(src: str, base, op: dict):
    start, end = float(op.get("start", -1)), float(op.get("end", -1))
    if not 0 <= start < end:
        raise ValueError("remove needs 0 ≤ start < end")
    info = await probe(src)
    has_audio = audio_stream(info) is not None
    c = await _contract(src, info)
    out = str(base) + ".mp4"
    graph = "[0:v]" + _vf(c, [f"select='not(between(t,{_f(start)},{_f(end)}))'",
                             "setpts=N/FRAME_RATE/TB"]) + "[v]"
    maps = ["-map", "[v]"]
    if has_audio:
        graph += (f";[0:a]aselect='not(between(t,{_f(start)},{_f(end)}))',"
                  f"asetpts=N/SR/TB[a]")
        maps += ["-map", "[a]"]
    await _step(["-i", src, "-filter_complex", graph, *maps, *_ENCODE, out])
    return out, f"cut out {start}-{end}s" + _hdr_note(c)


async def _op_crop(src: str, base, op: dict):
    info = await probe(src)
    vs = video_stream(info)
    if vs is None:
        raise ValueError("no video stream to crop")
    W, H = int(vs["width"]), int(vs["height"])
    aspect = op.get("aspect")
    if aspect:
        m = re.fullmatch(r"(\d+):(\d+)", str(aspect))
        if not m:
            raise ValueError("aspect must look like '9:16'")
        aw, ah = int(m.group(1)), int(m.group(2))
        w = min(W, int(H * aw / ah) // 2 * 2)
        h = min(H, int(W * ah / aw) // 2 * 2)
        x, y = (W - w) // 2, (H - h) // 2
        note = f"center-cropped to {aspect} ({w}x{h})"
    else:
        try:
            w, h = int(op["width"]), int(op["height"])
        except KeyError:
            raise ValueError("crop needs width+height or aspect")
        x = int(op.get("x", (W - w) // 2))
        y = int(op.get("y", (H - h) // 2))
        note = f"cropped {w}x{h}+{x}+{y}"
    c = await _contract(src, info)
    out = str(base) + ".mp4"
    await _step(["-i", src, "-vf", _vf(c, [f"crop={w}:{h}:{x}:{y}"]),
                 *_ENCODE, out])
    return out, note + _hdr_note(c)


async def _op_resize(src: str, base, op: dict):
    if op.get("short_side"):
        s = int(op["short_side"])
        expr = (f"if(gt(iw\\,ih)\\,-2\\,{s}):if(gt(iw\\,ih)\\,{s}\\,-2)"
                f":flags=lanczos")
        note = f"short side → {s}px"
    else:
        w, h = op.get("width", -2), op.get("height", -2)
        if w == -2 and h == -2:
            raise ValueError("resize needs width, height, or short_side")
        expr = f"{int(w)}:{int(h)}:flags=lanczos"
        note = f"scaled to {w}x{h}"
    c = await _contract(src)
    scale = c.scale(expr) if c is not None else f"scale={expr}"
    out = str(base) + ".mp4"
    await _step(["-i", src, "-vf", _vf(c, [scale], has_scale=True),
                 *_ENCODE, out])
    return out, note + _hdr_note(c)


async def _op_speed(src: str, base, op: dict):
    factor = float(op.get("factor", 0))
    if not 0.1 <= factor <= 4:
        raise ValueError("speed factor must be 0.1–4")
    interp = op.get("interpolate", "duplicate")
    if interp not in slowmo_mod.INTERP_MODES:
        raise ValueError(f"interpolate must be one of {slowmo_mod.INTERP_MODES}")
    info = await probe(src)
    has_audio = audio_stream(info) is not None
    c = await _contract(src, info)
    vchain = [f"setpts=PTS/{_f(factor)}"]
    note = f"speed ×{factor}"
    if factor < 1 and interp != "duplicate":
        # No timeline here — retimed native frames ARE the output. If they
        # still play smoothly (≥24 fps effective, e.g. 60 fps shot at 0.5×)
        # nothing needs synthesizing; below that, interpolate back up to a
        # standard rate.
        fps = stream_fps(video_stream(info) or {}) or 30.0
        effective = fps * factor
        if effective >= 24.0:
            note += f" (native frames, {effective:.3g} fps — no interpolation needed)"
        else:
            target = min(fps, 30.0)
            chain = (slowmo_mod.FLOW_CHAIN if interp == "flow"
                     else slowmo_mod.BLEND_CHAIN)
            vchain.append(chain.format(fps=f"{target:.6g}"))
            note += f" ({interp}-interpolated to {target:.3g} fps)"
    graph = f"[0:v]{_vf(c, vchain)}[v]"
    maps = ["-map", "[v]"]
    if has_audio:
        chain = ",".join(atempo_chain(factor)) or "anull"
        graph += f";[0:a]{chain}[a]"
        maps += ["-map", "[a]"]
    out = str(base) + ".mp4"
    await _step(["-i", src, "-filter_complex", graph, *maps, *_ENCODE, out],
                timeout=3600)
    return out, note + _hdr_note(c)


async def _op_speed_ramp(src: str, base, op: dict):
    """Segmented speed ramp over the whole file (the composition clip field
    of the same name is the full-featured path — mezzanine slow-mo,
    transitions on the edges). Slow segments here duplicate frames; for
    flow-interpolated ramps, build a composition."""
    import speedramp as speedramp_mod

    ramp = {"from": op.get("from", 0), "to": op.get("to", 0),
            "curve": op.get("curve", "linear")}
    for k in ("from", "to"):
        if not 0.1 <= float(ramp[k]) <= 4:
            raise ValueError(f"speed_ramp '{k}' must be 0.1–4")
    if ramp["curve"] not in speedramp_mod.RAMP_CURVES:
        raise ValueError(f"curve must be one of {speedramp_mod.RAMP_CURVES}")

    info = await probe(src)
    dur = media_duration(info)
    if dur <= 0.2:
        raise ValueError("source too short to ramp")
    has_audio = audio_stream(info) is not None
    fps = stream_fps(video_stream(info) or {}) or 30.0
    c = await _contract(src, info)
    head = [c.head] if c is not None and c.head else []
    tail = c.tail() if c is not None else []

    speeds = speedramp_mod.segment_speeds(ramp)
    n = len(speeds)
    seg = dur / n
    parts, vlabels, alabels = [], [], []
    for i, s in enumerate(speeds):
        a, b = i * seg, (dur if i == n - 1 else (i + 1) * seg)
        parts.append("[0:v]" + ",".join(
            [f"trim=start={_f(a)}:end={_f(b)}", *head,
             f"setpts=(PTS-STARTPTS)/{_f(s)}"]) + f"[v{i}]")
        vlabels.append(f"[v{i}]")
        if has_audio:
            achain = ",".join(["asetpts=PTS-STARTPTS"] + atempo_chain(s))
            parts.append(f"[0:a]atrim=start={_f(a)}:end={_f(b)},{achain}[a{i}]")
            alabels.append(f"[a{i}]")
    # fps= after concat: the trim/setpts segments lose CFR metadata and the
    # variable frame spacing of slow segments plays back unevenly without it.
    parts.append("".join(vlabels) + ",".join(
        [f"concat=n={n}:v=1:a=0", f"fps={_f(min(fps, 60.0))}", *tail]) + "[v]")
    maps = ["-map", "[v]"]
    if has_audio:
        parts.append("".join(alabels) + f"concat=n={n}:v=0:a=1[a]")
        maps += ["-map", "[a]"]
    out = str(base) + ".mp4"
    await _step(["-i", src, "-filter_complex", ";".join(parts), *maps,
                 *_ENCODE, out], timeout=3600)
    return out, ("speed ramp " + speedramp_mod.describe(ramp)
                 + ("" if min(speeds) >= 1.0 or stream_fps(video_stream(info) or {}) == 0
                    else "; slow segments duplicate frames — use a "
                         "composition with interpolate: flow for synthesis")
                 + _hdr_note(c))


async def _op_fps(src: str, base, op: dict):
    fps = float(op.get("fps", 0))
    if not 1 <= fps <= 120:
        raise ValueError("fps must be 1–120")
    c = await _contract(src)
    out = str(base) + ".mp4"
    await _step(["-i", src, "-vf", _vf(c, [f"fps={_f(fps)}"]), *_ENCODE, out])
    return out, f"resampled to {fps} fps" + _hdr_note(c)


async def _op_concat(src: str, base, op: dict):
    others = list(op.get("paths", []))
    if not others:
        raise ValueError("concat needs paths=[…] to append")
    paths = [src] + others
    first = await probe(src)
    vs = video_stream(first)
    if vs is None:
        raise ValueError("no video stream")
    W, H = int(vs["width"]), int(vs["height"])
    fps = stream_fps(vs) or 30.0

    # Every input joins the Rec.709 space (a mixed list has one target);
    # HDR inputs are matrix-converted but not tone-mapped — say so.
    chains, pairs, hdr_inputs = [], [], []
    for i, p in enumerate(paths):
        info = await probe(p) if i else first
        c = await _contract(p, info)
        if c is not None and c.keep:
            hdr_inputs.append(Path(p).name)
        chains.append(f"[{i}:v]" + ",".join(f for f in [
            c.head if c is not None else "",
            f"fps={_f(fps)}",
            f"scale={W}:{H}:force_original_aspect_ratio=decrease"
            f":flags=lanczos:{color_mod.OUTPUT_MATRIX_OPTS}",
            f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black",
            "setsar=1", "format=yuv420p"] if f) + f"[v{i}]")
        if audio_stream(info) is not None:
            chains.append(f"[{i}:a]aresample=48000,"
                          f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
        else:
            dur = media_duration(info)
            chains.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{_f(dur)}[a{i}]")
        pairs.append(f"[v{i}][a{i}]")
    chains.append("".join(pairs) + f"concat=n={len(paths)}:v=1:a=1[vc][a]")
    chains.append(f"[vc]{color_mod.OUTPUT_PIN}[v]")
    out = str(base) + ".mp4"
    args = []
    for p in paths:
        args += ["-i", p]
    args += ["-filter_complex", ";".join(chains), "-map", "[v]", "-map", "[a]",
             *_ENCODE, out]
    await _step(args, timeout=3600)
    note = f"concatenated {len(paths)} files at {W}x{H}"
    if hdr_inputs:
        note += (f"; HDR input(s) {', '.join(hdr_inputs)} were joined without "
                 "tone-mapping (they will look flat) — convert them in a "
                 "composition with color.convert first")
    return out, note


async def _op_smart_reframe(src: str, base, op: dict):
    aspect = op.get("aspect", "9:16")
    m = re.fullmatch(r"(\d+):(\d+)", str(aspect))
    if not m:
        raise ValueError("aspect must look like '9:16'")
    info = await probe(src)
    vs = video_stream(info)
    if vs is None:
        raise ValueError("no video stream")
    W, H = int(vs["width"]), int(vs["height"])
    aw, ah = int(m.group(1)), int(m.group(2))
    w = min(W, int(H * aw / ah) // 2 * 2)
    h = min(H, int(W * ah / aw) // 2 * 2)
    if (w, h) == (W, H):
        raise ValueError(f"source is already {aspect} — nothing to reframe")
    await refuse_interlaced(src, vs)
    c = await _contract(src, info)

    track_box = op.get("track_box")
    if track_box:
        # Follow mode: a tracked subject box drives the crop — the answer
        # for FACELESS subjects (boats/cars/products) that the face-based
        # per-shot plan center-crops. Bidirectional tracking covers the
        # WHOLE clip regardless of where the box was drawn, and a deadzone
        # controller keeps the window still near center, gliding after the
        # subject and hard-pulling if it nears the frame edge. Track
        # within one shot — a cut in the span loses the target.
        import framepass
        import track as track_mod
        from edit.keyframes import piecewise
        smoothness = min(1.0, max(0.0, float(op.get("smoothness", 0.7))))
        result = await framepass.look(
            vs, track_mod.track_span_full, src, track_box,
            float(op.get("track_start", 0.0)), None,
            transfer=stream_color(vs).get("color_transfer"))
        smoothed = track_mod.smooth_path(result["points"],
                                         0.35 + 0.5 * smoothness)
        xs, ys = track_mod.follow_crop_keypoints(smoothed, w, h, W, H,
                                                 smoothness=smoothness)
        out = str(base) + ".mp4"
        await _step(["-i", src, "-vf",
                     _vf(c, [f"crop={w}:{h}:x='{piecewise(xs, 't')}'"
                             f":y='{piecewise(ys, 't')}'"]), *_ENCODE, out],
                    timeout=3600)
        note = (f"reframed to {aspect} ({w}x{h}) — subject-FOLLOW crop, "
                f"whole clip, smoothness {smoothness:g} "
                f"({result['engine']} tracker, {len(xs)} keypoints)"
                + _hdr_note(c))
        warn = track_mod.distinct_warning(result["distinctiveness"])
        if warn:
            note += "; " + warn
        if result["covered_from"] > 0.1:
            note += (f"; backward tracking reached {result['covered_from']:.2f}s "
                     "— before that the crop holds its earliest position")
        if result["lost_at"] is not None:
            note += (f"; target lost at {result['lost_at']:.2f}s — the crop "
                     "holds its last position after that")
        return out, note

    import analysis
    import reframe
    # More sensitive than analyze_video's default 27: a missed cut blends two
    # framings into one averaged crop (bad), while an extra split just yields
    # another static segment (harmless).
    threshold = float(op.get("threshold", 15.0))
    shots = await in_thread_until_cancelled(analysis._detect_shots, src, threshold)
    if not shots:
        shots = [(0.0, media_duration(info))]
    segments = await in_thread_until_cancelled(
        reframe.plan_segments, src, shots, w, h, W, H)
    x_expr = reframe.step_expr(segments, "x")
    y_expr = reframe.step_expr(segments, "y")
    out = str(base) + ".mp4"
    await _step(["-i", src, "-vf",
                 _vf(c, [f"crop={w}:{h}:x='{x_expr}':y='{y_expr}'"]),
                 *_ENCODE, out], timeout=3600)
    tracked = sum(1 for s in segments if s["faces"])
    return out, (f"reframed to {aspect} ({w}x{h}) — {len(segments)} shot(s), "
                 f"{tracked} subject-tracked, others center-cropped"
                 + _hdr_note(c))


def _op_box(op: dict, key: str = "box") -> list[float]:
    box = op.get(key)
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or not all(isinstance(v, (int, float)) for v in box)):
        raise ValueError(f"{key} must be [x, y, width, height] in source "
                         "pixels (probe_media for dimensions)")
    return [float(v) for v in box]


def _blur_span(op: dict) -> tuple[float, float | None]:
    start = float(op.get("start", 0.0))
    end = float(op["end"]) if op.get("end") is not None else None
    if end is not None and end <= start:
        raise ValueError("end must be after start (seconds)")
    return start, end


def _unvouched(searched: int | None, passed) -> str:
    """Why a blur cannot vouch for every frame it wrote, '' when it can:
    the pass that drew it saw other frames than the search (``searched`` of
    them), or its decoder met damage."""
    why = ""
    if searched is not None and (passed.more or passed.written != searched):
        other = "more frames followed, which are left out" if passed.more else (
            f"the second time it gave {passed.written}")
        why = f"; the video was read twice and the first time gave {searched} frames, but {other}"
    if passed.damaged:
        why += "; parts of the video could not be read, and the blur may have lost its place there"
    return why


async def _op_blur_faces(src: str, base, op: dict):
    """YuNet per frame + ±3-frame union smoothing → gaussian/pixelate.
    Privacy op: single-frame detector dropouts stay covered."""
    import contextlib

    import framepass
    import reframe
    import track as track_mod

    start, end = _blur_span(op)
    info = await probe(src)
    vs = video_stream(info)
    if vs is None:
        raise ValueError("no video stream")

    def detect_all(stop: Stop) -> list[list]:
        det = None
        per_frame: list[list] = []
        hidden = track_mod.still_hidden(end)
        with contextlib.closing(framepass.pictures(
                src, transfer=stream_color(vs).get("color_transfer"), stop=stop)) as pictures:
            for _, t, picture in pictures:
                if det is None:
                    det = reframe._detector(picture.shape[1], picture.shape[0])
                wanted = hidden(t) and t >= start - track_mod.MARGIN_S
                per_frame.append(reframe.detect_face_boxes_bgr(picture, det) if wanted else [])
        return per_frame

    per_frame = await framepass.look(vs, detect_all)
    hits = sum(1 for boxes in per_frame if boxes)
    if not hits:
        raise ValueError("no faces detected in the range — nothing to blur")
    smoothed = track_mod.union_window(per_frame, radius=3)
    c = await _contract(src, info)
    out = str(base) + ".mp4"
    # No frame past the last one that was searched for faces.
    passed = await track_mod.render_blurred(
        src, out, lambda n, t: smoothed[n], info, bool(op.get("pixelate")), frames=len(smoothed))
    unsure = _unvouched(len(smoothed), passed)
    note = (f"faces blurred on {sum(1 for b in smoothed[:passed.written] if b)}/{passed.written} "
            f"frames ({'pixelate' if op.get('pixelate') else 'gaussian'}, "
            "±3-frame smoothing)" + _hdr_note(c) + unsure)
    return out, Unsure(note) if unsure else note


async def _op_blur_region(src: str, base, op: dict):
    """Tracked blur patch (plates/logos/bystanders): follow the given box
    and blur what it covers."""
    import framepass
    import track as track_mod

    box = _op_box(op)
    start, end = _blur_span(op)
    info = await probe(src)
    vs = video_stream(info)
    if vs is None:
        raise ValueError("no video stream")
    most = track_mod.MAX_SPAN_S
    too_long = (f"blur_region follows a box for {most:.0f} s at most, and this span is longer: what it hides "
                f"would show after that. Hide it in steps of {most:.0f} s at most, each a blur_region with its "
                "own start, end and a fresh box")
    length = media_duration(info)
    if min(end or length, length or float("inf")) - start > most:
        raise ValueError(too_long)
    result = await framepass.look(
        vs, track_mod.track_span, src, box, start, end, numbered=True, margin=track_mod.MARGIN_S,
        transfer=stream_color(vs).get("color_transfer"))
    if result["capped"]:
        raise ValueError(too_long)
    lost = result["lost_at"]
    points = result["points"]
    first, last = points[0], points[-1]
    smoothed = track_mod.smooth_path(points, 0.3)
    hidden = track_mod.still_hidden(end)

    def boxes_at(n: int, t: float) -> list:
        i = n - first["n"]
        if n < result["lead"] or (i >= len(smoothed) and not hidden(t)):
            return []
        # The first box before the span, the last after it: a box that was
        # lost stays where it was last seen.
        p = smoothed[max(0, min(i, len(smoothed) - 1))]
        return [(p["cx"] - p["w"] / 2, p["cy"] - p["h"] / 2, p["w"], p["h"])]

    c = await _contract(src, info)
    out = str(base) + ".mp4"
    passed = await track_mod.render_blurred(src, out, boxes_at, info, bool(op.get("pixelate")),
                                            frames=result["frames"])
    unsure = _unvouched(result["frames"], passed)
    warn = track_mod.distinct_warning(result["distinctiveness"])
    if warn:
        unsure += "; " + warn
    if lost is not None:
        unsure += (f"; target lost at {lost:.2f}s: the blur stays where it last saw it, and what moved away "
                   "from there shows (re-run with a fresh box to continue)")
    note = (f"blur followed the region {first['t']:.2f}-{last['t']:.2f}s "
            f"({result['engine']} tracker)" + _hdr_note(c) + unsure)
    return out, Unsure(note) if unsure else note


async def _op_stabilize(src: str, base, op: dict):
    params = stab_mod.spec_params(op)
    trf = str(base) + ".trf"
    hit, _ = await stab_mod.ensure_trf(src, None, params["shakiness"], trf)
    c = await _contract(src)
    out = str(base) + ".mp4"
    vf = _vf(c, stab_mod.transform_filters(trf, params))
    await _step(["-i", src, "-vf", vf, *_ENCODE, out], timeout=3600)
    return out, (f"stabilized ({op.get('strength', 'medium')}, "
                 f"smoothing {params['smoothing']}"
                 + (", reused cached analysis" if hit else "")
                 + ") — border compensation zooms in slightly" + _hdr_note(c))


async def _op_extract_audio(src: str, base, op: dict):
    fmt = str(op.get("format", "wav")).lower()
    if fmt not in _AUDIO_EXTS:
        raise ValueError(f"format must be one of {sorted(_AUDIO_EXTS)}")
    codec = {"wav": ["-c:a", "pcm_s16le"], "mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
             "aac": ["-c:a", "aac", "-b:a", "192k"], "flac": ["-c:a", "flac"]}[fmt]
    out = str(base) + _AUDIO_EXTS[fmt]
    await _step(["-i", src, "-vn", *codec, out])
    return out, f"audio extracted as {fmt}"


async def _op_replace_audio(src: str, base, op: dict):
    audio = op.get("audio_path", "")
    if await _missing(audio):
        raise ValueError(f"audio file not found: {op.get('audio_path')}")
    out = str(base) + ".mp4"
    mix_db = op.get("mix_original_db")
    if mix_db is None:
        await _step(["-i", src, "-i", audio, "-map", "0:v", "-map", "1:a",
                     "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                     "-shortest", "-movflags", "+faststart", out])
        return out, "audio replaced"
    graph = (f"[0:a]volume={_f(mix_db)}dB[orig];"
             f"[1:a][orig]amix=inputs=2:duration=first:normalize=0[a]")
    await _step(["-i", src, "-i", audio, "-filter_complex", graph,
                 "-map", "0:v", "-map", "[a]", "-c:v", "copy",
                 "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out])
    return out, f"new audio mixed over original ({mix_db} dB)"


async def _op_match_color(src: str, base, op: dict):
    import colormatch

    ref = op.get("ref")
    if not ref:
        raise ValueError('match_color needs ref: "path@seconds" '
                         "(the frame to match this video to)")
    ref_path, ref_time = colormatch.parse_ref(ref)
    if await _missing(ref_path):
        raise ValueError(f"reference file not found: {ref}")
    info = await probe(src)
    dur = media_duration(info)
    tt = op.get("target_time")
    tt = dur / 2 if tt is None else float(tt)
    strength = float(op.get("strength", 1.0))
    # Both sides are sampled in the RGB the LUT is applied in: the target
    # with this chain's head tag, the reference with its own declaration.
    c = await _contract(src, info)
    rc = await _contract(ref_path)
    cube = str(base) + ".cube"
    await colormatch.generate_match_lut(
        src, colormatch.sample_window(tt, 0.0, max(0.0, dur - 0.05)),
        ref_path, colormatch.sample_window(ref_time, 0.0, ref_time + 0.15),
        cube, strength,
        target_head=c.head if c is not None else "",
        ref_head=rc.head if rc is not None else "")
    out = str(base) + ".mp4"
    await _step(["-i", src, "-vf", _vf(c, [f"lut3d=file='{cube}'"]),
                 *_ENCODE, out], timeout=3600)
    return out, (f"color-matched to {Path(ref_path).name}@{ref_time:g} "
                 f"(strength {strength:g})" + _hdr_note(c))


async def _op_motion_blur(src: str, base, op: dict):
    strength = float(op.get("strength", 0.5))
    if not 0 <= strength <= 1:
        raise ValueError("strength must be 0–1")
    frames = 2 + round(strength * 4)
    c = await _contract(src)
    out = str(base) + ".mp4"
    await _step(["-i", src, "-vf", _vf(c, [f"tmix=frames={frames}"]),
                 *_ENCODE, out])
    return out, (f"motion blur ({frames} stacked frames) — strongest on "
                 "high-fps or flow-interpolated footage" + _hdr_note(c))


async def _op_enhance_audio(src: str, base, op: dict):
    preset = op.get("preset", "voice")
    spec = audiofx_mod.enhance_spec(preset, op)
    chain = audiofx_mod.enhance_chain(preset, op)
    info = await probe(src)
    if audio_stream(info) is None:
        raise ValueError("no audio stream to enhance")
    vcodec = ["-c:v", "copy"] if video_stream(info) is not None else []
    out = str(base) + ".mp4"
    # The chain is latency-neutral (audiofx) and pinned to 48 kHz, so the
    # output lines up with the input sample-exact.
    await _step(["-i", src, *vcodec, "-af", ",".join(chain),
                 "-c:a", "aac", "-b:a", "192k", "-ar", str(audiofx_mod.CHAIN_RATE),
                 "-movflags", "+faststart", out])
    stages = [k for k in audiofx_mod.AUDIO_KEYS if spec.get(k)]
    delay = audiofx_mod.stage_latency_ms(spec)
    note = f"enhanced ({preset}: {' → '.join(stages)} → limiter; 48 kHz"
    if delay:
        note += f"; the stages' {delay:g} ms processing delay is compensated — output stays in sync"
    return out, note + ")"


_ROTATE_FILTERS = {90: ["transpose=1"], 180: ["transpose=1", "transpose=1"],
                   270: ["transpose=2"]}
_FLIP_FILTERS = {"h": "hflip", "v": "vflip"}


async def _op_rotate(src: str, base, op: dict):
    """Bake a quarter-turn rotation and/or a flip into the pixels. The
    source's rotation metadata is RESPECTED first (ffmpeg autorotates on
    decode, so `degrees` is relative to how players show the file) and the
    output carries none. HDR sources keep their tags and bit depth through
    the contract."""
    degrees = op.get("degrees", 0)
    flip = op.get("flip")
    try:
        degrees = int(round(float(degrees))) % 360
    except (TypeError, ValueError):
        raise ValueError("degrees must be 90, 180, 270 or -90")
    if degrees not in (0, 90, 180, 270):
        raise ValueError("rotate bakes quarter turns only (90, 180, 270, -90); "
                         "for arbitrary angles rotate an overlay clip in a "
                         "composition (transform.rotate)")
    if flip is not None and flip not in _FLIP_FILTERS:
        raise ValueError('flip must be "h" (mirror left-right) or "v" (upside down)')
    filters = list(_ROTATE_FILTERS.get(degrees, []))
    if flip:
        filters.append(_FLIP_FILTERS[flip])
    if not filters:
        raise ValueError("nothing to do: give degrees (90/180/270/-90) and/or flip")
    info = await probe(src)
    vs = video_stream(info)
    if vs is None:
        raise ValueError("no video stream to rotate")
    c = await _contract(src, info)
    out = str(base) + ".mp4"
    await _step(["-i", src, "-vf", _vf(c, filters), "-metadata:s:v:0", "rotate=0",
                 *_ENCODE, out])
    tagged = stream_rotation(vs)
    w, h = int(vs.get("width", 0)), int(vs.get("height", 0))
    if abs(tagged) % 180 == 90:
        w, h = h, w      # what autorotate hands the filter
    if degrees in (90, 270):
        w, h = h, w
    parts = []
    if degrees:
        parts.append(f"rotated {degrees}° clockwise")
    if flip:
        parts.append("mirrored left-right" if flip == "h" else "flipped upside down")
    pre = (f" (the source's {tagged:+g}° display-matrix tag was applied first "
           "and dropped)" if tagged else "")
    return out, (f"{', '.join(parts)} → {w}x{h}, no rotation metadata{pre}"
                 + _hdr_note(c))


async def _op_mute(src: str, base, op: dict):
    out = str(base) + ".mp4"
    await _step(["-i", src, "-an", "-c:v", "copy", "-movflags", "+faststart", out])
    return out, "audio removed"


async def _op_volume(src: str, base, op: dict):
    db = float(op.get("db", 0))
    if not -60 <= db <= 12:
        raise ValueError("db must be -60–+12")
    out = str(base) + ".mp4"
    await _step(["-i", src, "-c:v", "copy", "-af", f"volume={_f(db)}dB",
                 "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out])
    return out, f"volume {db:+} dB"


async def _op_loudnorm(src: str, base, op: dict):
    try:
        cfg = audiofx_mod.loudnorm_config(op)
    except ValueError as exc:
        raise ValueError(str(exc))
    _, stderr = await run_ffmpeg(
        ["-i", src, "-vn", "-af", audiofx_mod.loudnorm_measure_filter(cfg),
         "-f", "null", "-"], timeout=900, heavy=False)
    meas = audiofx_mod.parse_loudnorm_json(stderr)
    if not meas:
        raise ValueError("loudness measurement failed")
    if audiofx_mod.measured_is_silent(meas):
        raise ValueError("the file measures silent — nothing to normalize")
    ln, report = audiofx_mod.loudnorm_pass2(cfg, meas)
    out = str(base) + ".mp4"
    # Every mode's chain ends at 48 kHz (loudnorm emits 192 kHz; without the
    # resample AAC lands on 96 kHz).
    await _step(["-i", src, "-c:v", "copy", "-af", ln,
                 "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out])
    note = audiofx_mod.loudnorm_summary(report)
    warning = audiofx_mod.loudnorm_warning(report)
    if warning:
        note += f"\n  WARNING: {warning}"
    _, stderr = await run_ffmpeg(
        ["-i", out, "-vn", "-af", audiofx_mod.loudnorm_measure_filter(cfg),
         "-f", "null", "-"], timeout=900, heavy=False)
    got = audiofx_mod.parse_loudnorm_json(stderr)
    if got:
        note += (f"\n  delivered: {float(got['input_i']):.1f} LUFS · "
                 f"{float(got['input_tp']):+.1f} dBTP · LRA {float(got['input_lra']):.1f} LU "
                 "(measured on the encoded 48 kHz AAC; the codec can add 1 to 1.5 dB "
                 "of true-peak overshoot)")
    return out, note


async def _op_burn_subtitles(src: str, base, op: dict):
    sub = op.get("subtitle_path", "")
    if await _missing(sub):
        raise ValueError(f"subtitle file not found: {op.get('subtitle_path')}")
    info = await probe(src)
    vs = video_stream(info)
    if vs is None:
        raise ValueError("no video stream")
    # Rotated sources decode upright (autorotate), so the ASS canvas is the
    # DISPLAY size or the captions would be laid out on the wrong axis.
    w, h = int(vs["width"]), int(vs["height"])
    if abs(stream_rotation(vs)) % 180 == 90:
        w, h = h, w
    family = op.get("font")
    fonts_dir = None
    font_file = op.get("font_file")
    fetched = None
    if font_file:
        font_src = font_file
        if await _missing(font_src):
            raise ValueError(f"font file not found: {font_file}")
        fonts_dir = Path(str(base) + "-fonts")
        family = await asyncio.to_thread(captions_mod.stage_fonts, [font_src], fonts_dir,
                                         Path(str(base) + "-font-in"), _FONT_MAX_BYTES)
    else:
        # Found in the cache: the call fetched it before its first op.
        fetched = await captions_mod.font_for(family)
    ass_text = await asyncio.to_thread(
        captions_mod.build_ass,
        sub, play_w=w, play_h=h,
        preset=op.get("preset", captions_mod.DEFAULT_PRESET),
        position=op.get("position", "lower_third"),
        font_size=op.get("font_size"),
        highlight_color=op.get("highlight_color"),
        uppercase=op.get("uppercase"),
        font=family,
        bold=op.get("bold"),
        italic=bool(op.get("italic", False)),
    )
    ass_path = str(base) + ".ass"
    Path(ass_path).write_text(ass_text, encoding="utf-8")
    c = await _contract(src, info)
    out = str(base) + ".mp4"
    burn = captions_mod.ass_filter(ass_path, str(fonts_dir) if fonts_dir else None)
    await _step(["-i", src, "-vf", _vf(c, [burn]),
                 "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                 "-c:a", "copy", "-movflags", "+faststart", out])
    font_note = f", font {family}" if family else ""
    notes = [fetched.said()] if fetched else []
    notes += [i["message"] for i in await asyncio.to_thread(captions_mod.greek_issues, {
        "source": sub, "preset": op.get("preset", captions_mod.DEFAULT_PRESET), "font": op.get("font"),
        **({"font_file": font_src} if font_file else {}),
        **({"_font_files": [str(p) for p in fetched.paths], "_font_category": fetched.category}
           if fetched else {})})]
    return out, (f"burned {Path(sub).name} ({op.get('preset', 'karaoke')}{font_note})"
                 + _hdr_note(c) + "".join(f"; {note}" for note in notes))


async def _op_to_gif(src: str, base, op: dict):
    fps = int(op.get("fps", 12))
    width = int(op.get("width", 480))
    pre = ""
    if op.get("start") is not None or op.get("end") is not None:
        s, e = float(op.get("start", 0)), op.get("end")
        pre = f"trim=start={_f(s)}" + (f":end={_f(float(e))}" if e else "")
        pre += ",setpts=PTS-STARTPTS,"
    # The head tag steers the RGB conversion the palette path makes (an
    # untagged HD source otherwise reads through the 601 matrix — measured).
    c = await _contract(src)
    head = f"{c.head}," if c is not None and c.head else ""
    graph = (f"[0:v]{head}{pre}fps={fps},scale={width}:-2:flags=lanczos,split[a][b];"
             f"[a]palettegen=stats_mode=diff[p];"
             f"[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle[v]")
    out = str(base) + ".gif"
    await _step(["-i", src, "-filter_complex", graph, "-map", "[v]", out])
    return out, f"GIF {width}px @ {fps}fps" + _hdr_note(c)


async def _op_to_webp(src: str, base, op: dict):
    fps = int(op.get("fps", 15))
    width = int(op.get("width", 720))
    quality = int(op.get("quality", 80))
    pre = ""
    if op.get("start") is not None or op.get("end") is not None:
        s, e = float(op.get("start", 0)), op.get("end")
        pre = f"trim=start={_f(s)}" + (f":end={_f(float(e))}" if e else "")
        pre += ",setpts=PTS-STARTPTS,"
    # WebP decoders apply the 601 matrix by spec, so libwebp must not be
    # fed our YUV: convert to RGB here (with the head tag) and let it do
    # its own — a 709-tagged source came out desaturated otherwise.
    c = await _contract(src)
    head = f"{c.head}," if c is not None and c.head else ""
    out = str(base) + ".webp"
    await _step(["-i", src, "-vf",
                 f"{head}{pre}fps={fps},scale={width}:-2:flags=lanczos,format=bgra",
                 "-c:v", "libwebp", "-q:v", str(quality), "-loop", "0", "-an", out])
    return out, f"animated WebP {width}px @ {fps}fps q{quality}" + _hdr_note(c)


def _cut_out_alone() -> str:
    import cutout

    return cutout.ALONE


async def _op_cut_out(src: str, base, op: dict):
    import cutout

    return await cutout.op_cut_out(src, base, op)


_OPS = {
    "trim": _op_trim,
    "remove": _op_remove,
    "crop": _op_crop,
    "smart_reframe": _op_smart_reframe,
    "blur_faces": _op_blur_faces,
    "blur_region": _op_blur_region,
    "stabilize": _op_stabilize,
    "resize": _op_resize,
    "speed": _op_speed,
    "speed_ramp": _op_speed_ramp,
    "fps": _op_fps,
    "concat": _op_concat,
    "extract_audio": _op_extract_audio,
    "replace_audio": _op_replace_audio,
    "enhance_audio": _op_enhance_audio,
    "rotate": _op_rotate,
    "match_color": _op_match_color,
    "motion_blur": _op_motion_blur,
    "mute": _op_mute,
    "volume": _op_volume,
    "loudness_normalize": _op_loudnorm,
    "burn_subtitles": _op_burn_subtitles,
    "to_gif": _op_to_gif,
    "to_webp": _op_to_webp,
    "cut_out": _op_cut_out,
}
