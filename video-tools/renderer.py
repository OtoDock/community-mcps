"""Render orchestration: resolve → probe → validate → compile → ffmpeg.

Owns everything the pure compiler must not touch: path resolution (via the
proxy hook), probing, ASS/LUT staging into a per-render tmp dir (safe
filenames — no user-controlled characters ever reach the filtergraph), the
two-pass loudnorm, and frame extraction for visual QC.
"""

import asyncio
import io
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import audiofx as audiofx_mod
import captions as captions_mod
import color as color_mod
import composition as comp_mod
import slowmo as slowmo_mod
import speedramp as speedramp_mod
import stab as stab_mod
from compiler import compile_render
from fftools import (
    FFmpegError,
    Peak,
    _f,
    audio_stream,
    media_duration,
    memory_now,
    probe,
    render_budget_bytes,
    render_threads,
    run_ffmpeg,
    stream_color,
    stream_fps,
    tracking,
    video_stream,
)
from shared import (LANDED_GONE, _notify_file_written, cleanup_partials, landed_size_mb, logger, private_copy,
                    safe_kind, safe_make_folder_of)
from windows import SUBCLIP_PAD, estimate_window_bytes, plan_segments, spans_pruned, window_pruned

PREVIEW_SHORT_SIDE = 540
FRAMES_SHORT_SIDE = 480
# How long one render's encode may run: a preview, a final render. The
# manifest's limit for one call (``server.tool_timeout_sec``) is at least the
# final's, so an engine never ends a call the renderer still runs.
PREVIEW_TIMEOUT_S = 1200
FINAL_TIMEOUT_S = 3600

# Pruning slack at a range's edges: it covers the longest transition overlap
# plus preset edge styling, so a clip that only contributes via a join at
# the edge is never replaced by a fill.
WINDOW_PAD = 3.0
# The claim of an audio-only pass or measure: its decoders hold small frames,
# and it shares the gate with the video passes like any heavy run.
AUDIO_CLAIM_BYTES = 128e6


def default_output_path(comp_path: str, mode: str) -> str:
    """myvideo.vproj.json → myvideo.mp4 / myvideo.preview.mp4 (sibling)."""
    p = Path(comp_path)
    stem = p.name
    for suffix in (".json", ".vproj"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    suffix = ".preview.mp4" if mode == "preview" else ".mp4"
    return str(p.parent / (stem + suffix))


async def probe_media_paths(paths: list[str]) -> dict:
    """path → {duration, has_audio, has_video, width, height, fps}."""
    info: dict[str, dict] = {}
    for path in paths:
        ext = Path(path).suffix.lower()
        if ext in (".json", ".srt", ".ass", ".cube"):
            continue
        try:
            raw = await probe(path)
        except FFmpegError as exc:
            info[path] = {"error": str(exc)}
            continue
        vs, austream = video_stream(raw), audio_stream(raw)
        entry = {
            "duration": media_duration(raw),
            "has_video": vs is not None,
            "has_audio": austream is not None,
        }
        if vs:
            entry.update({
                "width": vs.get("width"),
                "height": vs.get("height"),
                "fps": round(stream_fps(vs), 3),
                # The decoded frame's format: a 10-bit or 4:2:2 source's
                # frames are bigger, and the memory estimate counts them so.
                "pix_fmt": vs.get("pix_fmt"),
                # Stream colour tags (VUI/colr) drive the compiler's head
                # tag: only fields the probe leaves unknown get a default.
                "color": stream_color(vs),
            })
            # Alpha WebM (motion clips): the native vp9/vp8 decoder ignores
            # the alpha side-plane — the compiler must force libvpx to keep
            # transparency when compositing.
            codec = vs.get("codec_name")
            if (codec in ("vp9", "vp8")
                    and str(vs.get("tags", {}).get("alpha_mode", "")) == "1"):
                entry["alpha_codec"] = "libvpx-vp9" if codec == "vp9" else "libvpx"
            # Still images probe with tiny/zero durations.
            if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                entry["duration"] = 0.0
                entry["still"] = True
        info[path] = entry
    return info


async def prepare(comp: dict, resolve) -> tuple[dict, dict, list[dict]]:
    """Resolve every referenced path, probe media, validate.

    Returns ``(resolved_comp, media_info, issues)`` — the resolved copy is
    for compiling only; the user's composition file keeps original paths.
    """
    import copy

    resolved = copy.deepcopy(comp)
    mapping: dict[str, str] = {}
    problems: list[dict] = []
    # The renderer's own keys (``_slomo``, ``_stab``, ``_match``, set below
    # for the files it staged) never come from a stored composition: each
    # names a file no session judged. Dropped from the copy and refused.
    for ti, track in enumerate(resolved.get("tracks", [])):
        for ci, clip in enumerate(track.get("clips", []) if isinstance(track, dict) else []):
            own = sorted(k for k in clip if isinstance(k, str) and k.startswith("_")) \
                if isinstance(clip, dict) else []
            for key in own:
                del clip[key]
            if own:
                problems.append({"level": "error", "where": f"tracks[{ti}].clips[{ci}]",
                                 "message": f"keys that start with an underscore are not allowed: {own}"})
    for original in comp_mod.media_paths(comp):
        try:
            mapping[original] = await resolve(original)
        except ValueError as exc:
            problems.append({"level": "error", "where": "paths", "message": str(exc)})
    # A caption font is a file the session names too: judged like the media,
    # and asked to exist only once resolved.
    caps_in = comp.get("captions")
    font_file = caps_in.get("font_file") if isinstance(caps_in, dict) else None
    font_resolved = None
    if isinstance(font_file, str) and font_file:
        try:
            font_resolved = await resolve(font_file)
        except ValueError as exc:
            problems.append({"level": "error", "where": "captions", "message": str(exc)})

    def rewrite(clip: dict):
        for key in ("src", "image"):
            if clip.get(key) in mapping:
                clip[key] = mapping[clip[key]]
        mask = clip.get("mask")
        if isinstance(mask, dict) and mask.get("image") in mapping:
            mask["image"] = mapping[mask["image"]]
        col = clip.get("color")
        if isinstance(col, dict):
            color_mod.rewrite_lut_refs(col, mapping)
        if isinstance(col, dict) and isinstance(col.get("match"), dict):
            for key in ("ref", "ramp_from", "ramp_to"):
                ref = col["match"].get(key)
                if isinstance(ref, str) and "@" in ref:
                    path, _, t = ref.rpartition("@")
                    if path in mapping:
                        col["match"][key] = f"{mapping[path]}@{t}"

    for track in resolved.get("tracks", []):
        for clip in track.get("clips", []) if isinstance(track, dict) else []:
            if isinstance(clip, dict):
                rewrite(clip)
    proj_color = resolved.get("project", {}).get("color")
    if isinstance(proj_color, dict):
        color_mod.rewrite_lut_refs(proj_color, mapping)
    caps = resolved.get("captions")
    if isinstance(caps, dict) and caps.get("source") in mapping:
        caps["source"] = mapping[caps["source"]]
    if isinstance(caps, dict) and font_resolved:
        caps["font_file"] = font_resolved

    media_info = await probe_media_paths(sorted(set(mapping.values())))
    for path, entry in media_info.items():
        if "error" in entry:
            problems.append({"level": "error", "where": "media",
                             "message": f"unreadable media '{path}': {entry['error']}"})

    # A path the platform refused keeps its raw text, and the container sees
    # every agent's folder: only a judged place is asked whether it exists.
    judged = set(mapping.values()) | ({font_resolved} if font_resolved else set())
    present = {p for p in judged if (await asyncio.to_thread(safe_kind, p)).kind != "missing"}
    issues = problems + comp_mod.validate(
        resolved,
        exists=lambda p: p in present,
        media_info=media_info,
    )
    return resolved, media_info, issues


# A .cube LUT of 65 points a side is about 7 MB of text; one past this is no LUT.
LUT_MAX_BYTES = 64 * 1024 * 1024


def _stage_luts(resolved: dict, tmp: Path) -> dict[str, str]:
    """Stage every referenced LUT under a safe tmp name → {lut_key: tmp
    path}, read from the judged path ``prepare`` put in the copy (a built-in
    look from the image). A chain entry with strength < 1 stages a copy
    blended with identity (color.blend_cube) — the mix costs nothing at
    render time. Blocking: a thread runs it."""
    entries: set[tuple[str, float]] = set()

    def collect(spec):
        if isinstance(spec, dict) and spec.get("lut") is not None:
            entries.update(color_mod.lut_entries(spec))

    for track in resolved.get("tracks", []):
        for clip in track.get("clips", []):
            collect(clip.get("color"))
    collect(resolved.get("project", {}).get("color"))
    luts: dict[str, str] = {}
    for i, (ref, strength) in enumerate(sorted(entries)):
        src = color_mod.resolve_lut(ref, lambda p: p)
        if safe_kind(src).kind != "file":
            raise ValueError(f"LUT not found: {ref} → {src}")
        staged = tmp / f"lut{i}"
        staged.mkdir()
        copy = private_copy(src, str(staged), LUT_MAX_BYTES)
        dst = tmp / f"lut{i}.cube"
        if strength >= 1.0:
            os.replace(copy, dst)
        else:
            color_mod.blend_cube(copy, str(dst), strength)
        luts[color_mod.lut_key(ref, strength)] = str(dst)
    return luts


# A caption font past this is no font.
FONT_MAX_BYTES = 64 * 1024 * 1024


def _stage_captions(resolved: dict, tmp: Path, canvas: tuple[int, int],
                    issues: list | None = None
                    ) -> tuple[str | None, str | None]:
    """→ (ASS path, fontsdir). A `font_file` (the judged path ``prepare``
    put in the copy) is copied under a safe name into the render tmp
    (user-controlled names never reach the filtergraph) and the Style line
    carries the family the FILE declares — libass matches fontsdir faces by
    that name, not by path. Blocking: a thread runs it."""
    caps = resolved.get("captions")
    if not caps:
        return None, None
    fonts_dir = None
    family = caps.get("font")
    font_file = caps.get("font_file")
    if font_file:
        fonts_dir = tmp / "fonts"
        fonts_dir.mkdir(exist_ok=True)
        landed = tmp / "font-in"
        landed.mkdir(exist_ok=True)
        staged = fonts_dir / ("caption" + Path(font_file).suffix.lower())
        os.replace(private_copy(font_file, str(landed), FONT_MAX_BYTES), staged)
        declared = captions_mod.font_file_family(str(staged))
        if family and family.strip().lower() != declared.lower() and issues is not None:
            issues.append({
                "level": "warning", "where": "captions",
                "message": (f"font_file declares family '{declared}' — used "
                            f"instead of font '{family}'"),
            })
        family = declared
    ass_text = captions_mod.build_ass(
        caps["source"],
        play_w=canvas[0],
        play_h=canvas[1],
        preset=caps.get("preset", captions_mod.DEFAULT_PRESET),
        position=caps.get("position", "lower_third"),
        font_size=caps.get("font_size"),
        highlight_color=caps.get("highlight_color"),
        uppercase=caps.get("uppercase"),
        max_words_per_cue=caps.get("max_words_per_cue"),
        offset=float(caps.get("offset", 0.0)),
        font=family,
        bold=caps.get("bold"),
        italic=bool(caps.get("italic", False)),
    )
    path = tmp / "captions.ass"
    path.write_text(ass_text, encoding="utf-8")
    return str(path), (str(fonts_dir) if fonts_dir else None)


async def _prepare_stabilization(resolved: dict, media_info: dict, tmp: Path) -> None:
    """Vidstab pass 1 for every stabilized clip: reuse or create the .trf
    sidecar cache next to the source, stage a safe-named copy in the render
    tmp dir (user-controlled source names must never reach the filtergraph),
    and inject the transform params for the compiler (``_stab``)."""
    n = 0
    for track in resolved.get("tracks", []):
        if track.get("kind") not in ("video", "overlay"):
            continue
        for clip in track.get("clips", []):
            spec = clip.get("stabilize")
            if not spec or not clip.get("src"):
                continue
            params = stab_mod.spec_params(spec)
            cin = float(clip.get("in", 0.0))
            cout = clip.get("out")
            if cout is None:
                cout = float(media_info[clip["src"]]["duration"])
            staged = tmp / f"stab{n}.trf"
            n += 1
            hit, sidecar = await stab_mod.ensure_trf(
                clip["src"], (cin, float(cout)), params["shakiness"], str(staged))
            if not hit and sidecar:
                await _notify_file_written(sidecar)
            # shakiness rides along for downstream cache keys (the flow
            # mezzanine bakes the transform in — its identity includes it).
            clip["_stab"] = {"trf": str(staged),
                             "shakiness": params["shakiness"],
                             "smoothing": params["smoothing"],
                             "zoom": params["zoom"]}


async def _prepare_slowmo(resolved: dict, media_info: dict,
                          issues: list[dict]) -> None:
    """Flow slow-mo pre-pass. Must run AFTER ``_prepare_stabilization``:
    when a clip has both, the stabilization transform is baked INTO the
    mezzanine (stabilize first, then interpolate — synthesizing frames
    from shaky footage warps them) and ``_stab`` is consumed here so the
    graph doesn't apply it twice."""
    fps_t = float(resolved["project"].get("fps", 30))
    built = reused = 0
    for track in resolved.get("tracks", []):
        if track.get("kind") not in ("video", "overlay"):
            continue
        for clip in track.get("clips", []):
            if not clip.get("src"):
                continue
            speed = float(clip.get("speed", 1.0))
            interp = clip.get("interpolate")
            if speed >= 1.0 or interp not in ("flow", "blend"):
                continue
            mi = media_info.get(clip["src"]) or {}
            src_fps = float(mi.get("fps") or 0)
            if slowmo_mod.native_sufficient(src_fps, speed, fps_t):
                issues.append({
                    "level": "warning", "where": "slowmo",
                    "message": (f"'{clip['src']}' at {speed}x: {src_fps:.0f} fps "
                                "source covers the slow motion natively — no "
                                "interpolation needed (best quality)")})
                continue
            if interp != "flow":
                continue  # blend is inlined by the compiler
            cin = float(clip.get("in", 0.0))
            cout = clip.get("out")
            if cout is None:
                cout = float(mi.get("duration", 0.0))
            st = clip.pop("_stab", None)
            stab_filters = stab_mod.transform_filters(st["trf"], st) if st else None
            mezz, hit = await slowmo_mod.ensure_mezzanine(
                clip["src"], (cin, float(cout)), speed, fps_t,
                stab_filters=stab_filters, stab_params=st)
            built += 0 if hit else 1
            reused += 1 if hit else 0
            clip["_slomo"] = {"src": mezz}
    if built or reused:
        issues.append({
            "level": "warning", "where": "slowmo",
            "message": (f"flow slow-motion mezzanine: {built} built, "
                        f"{reused} reused from cache")})


async def _prepare_match(resolved: dict, media_info: dict) -> None:
    """match_color pre-pass: sample target + reference frames (ffmpeg, in
    the RGB the chain's head tag implies), bake the quantile-curve .cube
    LUT(s) into the tool's match cache (``colormatch.match_lut``, reused
    across calls), inject `_match` for the compiler. Ramp
    mode bakes TWO LUTs (clip start matched to ramp_from's frame, clip end
    to ramp_to's) that the compiler dissolves between. Sampling reads the
    ORIGINAL source (stab/slow-mo don't move color), so ordering vs the
    other pre-passes doesn't matter."""
    import colormatch

    def head(path: str, spec=None) -> str:
        mi = media_info.get(path) or {}
        return color_mod.tag_filter(
            color_mod.head_tags(spec, mi.get("color"), mi.get("height")))

    for track in resolved.get("tracks", []):
        if track.get("kind") != "video":
            continue
        for clip in track.get("clips", []):
            col = clip.get("color")
            match = col.get("match") if isinstance(col, dict) else None
            if not match or not clip.get("src"):
                continue
            src = clip["src"]
            cin = float(clip.get("in", 0.0))
            cout = clip.get("out")
            if cout is None:
                cout = float(media_info[src].get("duration", 0.0))
            cout = float(cout)
            strength = float(match.get("strength", 1.0))
            hi = max(cin, cout - 0.05)
            src_head = head(src, col)
            if match.get("ref") is not None:
                rp, rt = colormatch.parse_ref(match["ref"])
                tt = match.get("target_time")
                tt = (cin + cout) / 2 if tt is None else float(tt)
                cube = await colormatch.match_lut(
                    src, colormatch.sample_window(tt, cin, hi),
                    rp, colormatch.sample_window(rt, 0.0, rt + 0.15), strength,
                    target_head=src_head, ref_head=head(rp))
                clip["_match"] = {"cube": cube}
            else:
                pa, ta = colormatch.parse_ref(match["ramp_from"])
                pb, tb = colormatch.parse_ref(match["ramp_to"])
                ca = await colormatch.match_lut(
                    src, colormatch.sample_window(cin + 0.05, cin, hi),
                    pa, colormatch.sample_window(ta, 0.0, ta + 0.15), strength,
                    target_head=src_head, ref_head=head(pa))
                cb = await colormatch.match_lut(
                    src, colormatch.sample_window(cout - 0.05, cin, hi),
                    pb, colormatch.sample_window(tb, 0.0, tb + 0.15), strength,
                    target_head=src_head, ref_head=head(pb))
                duration = (cout - cin) / float(clip.get("speed", 1.0))
                clip["_match"] = {"a": ca, "b": cb, "duration": duration}


def _input_args(inputs: list) -> list[str]:
    args: list[str] = []
    for opts, path in inputs:
        args.extend(opts)
        args.extend(["-i", path])
    return args


async def _measure_loudnorm(resolved: dict, media_info: dict, cfg: dict,
                            tmp: Path) -> tuple[str | None, dict | None]:
    """Pass 1: run the audio-only graph through loudnorm print_format=json,
    return the mode's pass-2 chain (audiofx.loudnorm_pass2) and its report.

    Returns ``(None, None)`` when the mix measures silent (``input_i`` =
    -inf or below the -70 LUFS floor): loudnorm rejects non-finite measured
    values outright (``Value -inf for parameter 'measured_I' out of range``
    — ffmpeg exit 222, killing the whole render), and "normalizing" silence
    would only amplify the noise floor. Silent sources are normal — drone
    and phone footage often has no audio track at all."""
    plan = compile_render(resolved, media_info, mode="final", streams="a")
    graph = plan.graph.replace("__LOUDNORM__",
                               audiofx_mod.loudnorm_measure_filter(cfg))
    graph_file = tmp / "graph_loudnorm.txt"
    graph_file.write_text(graph, encoding="utf-8")
    args = _input_args(plan.inputs) + [
        "-filter_complex_script", str(graph_file),
        "-map", f"[{plan.audio_label}]", "-f", "null", "-",
    ]
    _, stderr = await run_ffmpeg(args, timeout=900, claim=AUDIO_CLAIM_BYTES)
    meas = audiofx_mod.parse_loudnorm_json(stderr)
    if not meas:
        logger.warning("loudnorm pass 1 produced no measurement — falling back to single-pass")
        return (f"loudnorm=I={cfg['i']}:TP={cfg['tp']}:LRA={cfg['lra']}"
                f",aresample={audiofx_mod.CHAIN_RATE}"), None
    if audiofx_mod.measured_is_silent(meas):
        return None, None
    return audiofx_mod.loudnorm_pass2(cfg, meas)


def _apply_loudnorm(graph: str, ln: str | None, report: dict | None,
                    issues: list[dict]) -> str:
    """Substitute the pass-2 chain into a graph and record what it does."""
    if ln is None:
        issues.append({
            "level": "warning", "where": "audio",
            "message": "mix is silent — loudness normalization skipped",
        })
        return graph.replace("__LOUDNORM__", "anull")
    warning = audiofx_mod.loudnorm_warning(report) if report else None
    if warning:
        issues.append({"level": "warning", "where": "audio", "message": warning})
    return graph.replace("__LOUDNORM__", ln)


async def _measure_delivered(path: str) -> dict | None:
    """R128 numbers of an encoded file's audio, as a platform will measure
    them: the AAC codec adds 1 to 1.5 dB of true-peak overshoot above the
    PCM ceiling, so the report carries what is delivered, not the target."""
    try:
        _, stderr = await run_ffmpeg(
            ["-i", path, "-vn", "-af",
             audiofx_mod.loudnorm_measure_filter(audiofx_mod.loudnorm_config(True)),
             "-f", "null", "-"], timeout=600, claim=AUDIO_CLAIM_BYTES)
    except FFmpegError:
        return None
    meas = audiofx_mod.parse_loudnorm_json(stderr)
    if not meas or audiofx_mod.measured_is_silent(meas):
        return None
    try:
        return {"integrated_lufs": float(meas["input_i"]),
                "true_peak_dbtp": float(meas["input_tp"]),
                "lra": float(meas["input_lra"])}
    except (KeyError, TypeError, ValueError):
        return None


def _video_encode_args(encode_args: list[str]) -> list[str]:
    """The video-only slice of a plan's encode args — segment renders carry
    no audio; the final concat mux adds the separately-rendered track."""
    out: list[str] = []
    skip = False
    for a in encode_args:
        if skip:
            skip = False
            continue
        if a in ("-c:a", "-b:a"):
            skip = True
            continue
        out.append(a)
    return out


async def _render_audio(comp: dict, resolved: dict, media_info: dict, *, mode: str,
                        span: tuple[float, float] | None, tmp: Path, issues: list[dict],
                        steps: "Steps | None" = None) -> tuple[Path, dict | None, dict | None]:
    """The render's audio, in one pass of its own over the span: audio frames
    are never the memory problem, and splitting the mix would break amix,
    ducking and two-pass loudness. Loudness is measured over the whole
    timeline (``resolved``), so a range sounds as it does in the full render.
    A final's AAC is measured as it will be delivered; with loudness, past
    the true-peak ceiling (the codec's overshoot), the pass runs once more
    with the excess taken off. Returns the file, the loudness report and the
    delivered numbers (a final only)."""
    steps = steps or Steps({})
    aplan = compile_render(comp, media_info, mode=mode, streams="a", time_range=span)
    ln = ln_report = None
    if aplan.loudnorm:
        steps.begin("loudness")
        ln, ln_report = await _measure_loudnorm(resolved, media_info, aplan.loudnorm, tmp)
        steps.end()
    graph = _apply_loudnorm(aplan.graph, ln, ln_report, issues) if aplan.loudnorm else aplan.graph
    audio_path = tmp / "audio.m4a"

    async def encode(text: str) -> None:
        graph_file = tmp / "graph_audio.txt"
        graph_file.write_text(text, encoding="utf-8")
        await run_ffmpeg(_input_args(aplan.inputs) + [
            "-filter_complex_script", str(graph_file),
            "-map", f"[{aplan.audio_label}]",
            "-c:a", "aac", "-b:a", "192k" if mode == "final" else "128k",
            str(audio_path)], timeout=900, claim=AUDIO_CLAIM_BYTES)

    steps.begin("audio")
    await encode(graph)
    steps.end()
    delivered = None
    if mode == "final":
        steps.begin("delivered")
        delivered = await _measure_delivered(str(audio_path))
        ceiling = float(aplan.loudnorm["tp"]) if ln else None
        if ceiling is not None and delivered and delivered["true_peak_dbtp"] > ceiling + 0.05:
            cut = delivered["true_peak_dbtp"] - ceiling + 0.1
            await encode(aplan.graph.replace("__LOUDNORM__", f"{ln},volume=-{_f(cut)}dB"))
            delivered = await _measure_delivered(str(audio_path))
            note = (f"the encoded audio passed the {_f(ceiling)} dBTP ceiling: turned down "
                    f"{_f(round(cut, 2))} dB")
            if delivered:
                note += (f", now {_f(delivered['integrated_lufs'])} LUFS at "
                         f"{_f(delivered['true_peak_dbtp'])} dBTP")
                if delivered["true_peak_dbtp"] > ceiling + 0.05:
                    note += ", still over: lower true_peak in audio_master"
            issues.append({"level": "warning", "where": "audio", "message": note})
        steps.end()
    return audio_path, ln_report, delivered


def frame_span(time_range: tuple[float, float], fps: float,
               total: float) -> tuple[float, float]:
    """A range in whole frames, half-open: its start's frame is in, its
    end's is not. Both ends snap to the frame grid, the end at most the
    timeline's end."""
    start = max(0, comp_mod.frames_for(float(time_range[0]), fps)) / fps
    end = min(comp_mod.frames_for(float(time_range[1]), fps), comp_mod.frames_for(total, fps)) / fps
    if end <= start:
        raise ValueError(f"the range holds no frame of the {total:.2f} s timeline at {fps:g} fps")
    return start, end


def _window_plan(comp: dict, media_info: dict, t0: float, t1: float,
                 range_span: tuple[float, float] | None, total: float):
    """A window's sub-composition, the bytes it claims and its decoders'
    threads. A window at a range's edge keeps ``WINDOW_PAD`` of clips beyond
    it: a range may start or end inside a transition. A window that splits a
    render or a range lies on a cut or away from every blend
    (``plan_segments``) and keeps none. The claim covers what the pass
    opens, the pad included. A window still over the budget (one that could
    not split further) runs its decoders on fewer threads, the most that
    fit, at least one: slower, but each thread holds frames of every input."""
    pad = WINDOW_PAD if range_span and (t0 == range_span[0] or t1 == range_span[1]) else 0.0
    pruned = window_pruned(comp, media_info, t0, t1, pad=pad)
    a, b = max(0.0, t0 - pad), min(total, t1 + pad)
    claim = estimate_window_bytes(comp, media_info, a, b)
    budget, threads = render_budget_bytes(), None
    if claim > budget:
        for threads in range(render_threads() - 1, 0, -1):
            claim = estimate_window_bytes(comp, media_info, a, b, decoder_threads=threads)
            if claim <= budget:
                break
    return pruned, claim, threads


@dataclass
class RenderPlan:
    """A render's fast half, done in the call: the composition loaded and
    judged, every path it names resolved for the session, the output judged
    as a write, captions and looks staged. ``run_render`` does the rest."""
    mode: str
    out: str
    resolved: dict
    media_info: dict
    issues: list
    tmp: Path
    scale: float
    time_range: tuple[float, float] | None
    crf: int | None
    captions_ass: str | None
    captions_fontsdir: str | None
    luts: dict
    # The report beside the output (jobs.write_report), when the render
    # writes one and its place is free; else why it writes none.
    report: str | None = None
    report_note: str = ""


async def plan_render(
    comp_path: str,
    resolve,
    mode: str = "preview",
    output_path: str | None = None,
    time_range: tuple[float, float] | None = None,
    crf: int | None = None,
    report: bool = False,
) -> RenderPlan:
    """The fast half: raises ValueError (validation, a path the session may
    not use) before anything heavy starts."""
    comp = await asyncio.to_thread(comp_mod.load_composition, await resolve(comp_path))
    resolved, media_info, issues = await prepare(comp, resolve)
    errors = [i for i in issues if i["level"] == "error"]
    if errors:
        raise ValueError("Composition has errors — fix them first:\n"
                         + comp_mod.format_issues(issues))

    # Ramp expansion BEFORE the pre-passes: stabilization and slow-mo must
    # see the constant-speed segments (slow ones route through the
    # mezzanine like any flow clip).
    for note in speedramp_mod.ramp_notes(resolved):
        issues.append({"level": "warning", "where": "speed_ramp",
                       "message": note})
    resolved = speedramp_mod.expand_composition(resolved, media_info)
    proj = resolved["project"]
    total = comp_mod.compute_timeline(resolved, media_info)["duration"]
    if time_range is not None:
        time_range = frame_span(time_range, float(proj.get("fps", 30)), total)

    raw_out = output_path or default_output_path(comp_path, mode)
    out = await resolve(raw_out, writing=True)
    await asyncio.to_thread(safe_make_folder_of, out)
    report_path, report_note = None, ""
    if report:
        import jobs
        report_path = await resolve(jobs.report_name(raw_out), writing=True)
        if not await asyncio.to_thread(jobs.report_place_free, report_path):
            report_note = jobs.REPORT_SKIPPED.format(name=Path(report_path).name)
            report_path = None

    scale = 1.0
    if mode == "preview":
        short = min(int(proj["width"]), int(proj["height"]))
        scale = min(1.0, PREVIEW_SHORT_SIDE / short)

    tmp = Path(tempfile.mkdtemp(prefix="vt-render-"))
    try:
        # Canvas must be known before ASS generation → compute like compiler.
        w = int(round(int(proj["width"]) * scale / 2) * 2)
        h = int(round(int(proj["height"]) * scale / 2) * 2)
        captions_ass, captions_fontsdir = await asyncio.to_thread(
            _stage_captions, resolved, tmp, (w, h), issues)
        luts = await asyncio.to_thread(_stage_luts, resolved, tmp)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return RenderPlan(mode=mode, out=out, resolved=resolved, media_info=media_info,
                      issues=issues, tmp=tmp, scale=scale, time_range=time_range, crf=crf,
                      captions_ass=captions_ass, captions_fontsdir=captions_fontsdir,
                      luts=luts, report=report_path,
                      report_note=report_note)


# Seconds of work per second of the render's span, by step and mode: the
# start of the expected time, which the tool's own history corrects
# (jobs.speed_factor). The video's cost is per megapixel of the output; the
# loudness measure reads the whole timeline.
STEP_COST = {
    "preview": {"stabilize": 0.5, "slow motion": 6.0, "loudness": 0.0, "audio": 0.02,
                "video": 0.5, "join": 0.005, "delivered": 0.0},
    "final": {"stabilize": 0.5, "slow motion": 6.0, "loudness": 0.05, "audio": 0.03,
              "video": 1.6, "join": 0.01, "delivered": 0.01},
}
MATCH_S = 3.0  # one colour match's sampling, whatever its clip's length


def expected_steps(comp: dict, media_info: dict, *, mode: str, span: tuple[float, float],
                   total: float, canvas: tuple[int, int], windows: int) -> dict[str, float]:
    """The render's steps in order with their expected seconds (a step it
    does not have is left out)."""
    cost = STEP_COST[mode]
    fps = float(comp["project"].get("fps", 30))
    stab = slow = 0.0
    matches = 0
    for track in comp.get("tracks", []):
        for clip in track.get("clips", []) if track.get("kind") in ("video", "overlay") else []:
            if not clip.get("src"):
                continue
            mi = media_info.get(clip["src"]) or {}
            cin = float(clip.get("in", 0.0))
            cout = float(clip["out"]) if clip.get("out") is not None else float(mi.get("duration") or 0.0)
            length = max(0.0, cout - cin)
            speed = float(clip.get("speed", 1.0))
            if clip.get("stabilize"):
                stab += length
            if (speed < 1.0 and clip.get("interpolate") == "flow"
                    and not slowmo_mod.native_sufficient(float(mi.get("fps") or 0), speed, fps)):
                slow += length / speed
            if isinstance(clip.get("color"), dict) and clip["color"].get("match"):
                matches += 1 if clip["color"]["match"].get("ref") is not None else 2
    length = span[1] - span[0]
    # As the compiler decides: a final normalizes unless the master says no.
    loudness = mode == "final" and bool((comp.get("audio_master") or {}).get("loudnorm", True))
    steps = {
        "stabilize": stab * cost["stabilize"],
        "slow motion": slow * cost["slow motion"],
        "colour match": matches * MATCH_S,
        "loudness": total * cost["loudness"] if loudness else 0.0,
        "audio": length * cost["audio"],
        "video": length * cost["video"] * canvas[0] * canvas[1] / 1e6,
        "join": length * cost["join"] if windows > 1 else 0.0,
        "delivered": length * cost["delivered"],
    }
    return {name: secs for name, secs in steps.items() if secs > 0}


def expected_seconds(resolved: dict, media_info: dict, mode: str,
                     time_range: tuple[float, float] | None = None) -> float:
    """A render's expected time before the history corrects it: its steps'
    seconds over the whole timeline or the range, at the mode's canvas."""
    total = comp_mod.compute_timeline(resolved, media_info)["duration"]
    span = time_range or (0.0, total)
    comp = resolved
    if time_range is not None:
        comp = window_pruned(resolved, media_info, *span, pad=WINDOW_PAD)
    proj = comp["project"]
    w, h = int(proj["width"]), int(proj["height"])
    scale = min(1.0, PREVIEW_SHORT_SIDE / min(w, h)) if mode == "preview" else 1.0
    windows = len(plan_segments(comp, media_info, render_budget_bytes(), span=span) or [span])
    return sum(expected_steps(comp, media_info, mode=mode, span=span, total=total,
                              canvas=(round(w * scale), round(h * scale)), windows=windows).values())


class Steps:
    """A render's steps in order with their expected seconds. ``progress``
    hears the whole's percent, the step's name and the seconds left: from
    the speed so far once a twentieth is done, before that from the expected
    time corrected by ``factor`` (the tool's own history)."""

    def __init__(self, expected: dict[str, float], progress=None, factor: float = 1.0) -> None:
        self.expected, self.progress, self.factor = expected, progress, factor
        self.total = sum(expected.values()) or 1e-9
        self.done = 0.0
        self.timings: dict[str, float] = {}
        self.started = time.monotonic()
        self.name: str | None = None
        self.label = ""
        self._began = 0.0

    def begin(self, name: str, label: str = "") -> None:
        self.name, self.label, self._began = name, label or name, time.monotonic()
        self.within(0.0)

    def within(self, fraction: float, label: str = "") -> None:
        if label:
            self.label = label
        if self.progress is None or self.name is None:
            return
        f = (self.done + self.expected.get(self.name, 0.0) * min(1.0, max(0.0, fraction))) / self.total
        elapsed = time.monotonic() - self.started
        left = (elapsed * (1 - f) / f if f > 0.05
                else max(0.0, self.total * self.factor - elapsed))
        self.progress(min(99.0, 100.0 * f), self.label, left)

    def end(self) -> None:
        if self.name is not None:
            self.timings[self.name] = round(self.timings.get(self.name, 0.0)
                                            + time.monotonic() - self._began, 2)
            self.done += self.expected.get(self.name, 0.0)
            self.name = None

    @property
    def seconds(self) -> float:
        return round(time.monotonic() - self.started, 2)


async def run_render(plan: RenderPlan, *, progress=None, cancelled=None,
                     landing=None, peak: Peak | None = None, factor: float = 1.0) -> dict:
    """The heavy half: the pre-passes, the audio, the video in windows, and
    the probe of what it wrote. The last step writes through ffmpeg's door:
    a temp beside the output that lands on its name only when it succeeds.
    ``progress(percent, step, seconds_left)`` follows its steps (``Steps``,
    ``factor`` the history's correction); ``cancelled()`` is read between
    steps until the output lands (a step in a thread runs to its end).
    ``landing()`` is called as the output lands: the render is done then,
    and the probe that follows is its report. ``peak`` gathers the highest
    memory its ffmpeg children reach (a job reads it while it runs). Removes
    the scratch folder whatever happens."""
    peak = peak or Peak()
    with tracking(peak):
        return await _run_render(plan, progress, cancelled, landing, peak, factor)


async def _run_render(plan: RenderPlan, progress, cancelled, landing, peak: Peak,
                      factor: float) -> dict:
    resolved, media_info, issues, tmp = plan.resolved, plan.media_info, plan.issues, plan.tmp
    mode, scale, crf = plan.mode, plan.scale, plan.crf
    out = plan.out
    total = comp_mod.compute_timeline(resolved, media_info)["duration"]
    span = plan.time_range or (0.0, total)

    def checkpoint():
        if cancelled is not None and cancelled():
            raise asyncio.CancelledError()

    # A render the container's end stopped left its temp beside the output,
    # maybe gigabytes: it goes before the next render of that output. A temp
    # a live writer may hold stays (``cleanup_partials``).
    try:
        await asyncio.to_thread(cleanup_partials, out)
        # A range opens only what it shows: the clips far from it become
        # fills before the pre-passes, so none is stabilized or slowed for it.
        comp = resolved
        if plan.time_range is not None:
            comp = window_pruned(resolved, media_info, *span, pad=WINDOW_PAD)
        proj = comp["project"]
        canvas = (round(int(proj["width"]) * scale), round(int(proj["height"]) * scale))
        # Planned against the whole budget: a render shares it only while
        # another heavy run goes beside it (fftools.heavy_run). No memory
        # warning: after a render that succeeded nothing is left to do, and
        # one the container's limit ends fails with fftools.OUT_OF_MEMORY.
        windows = plan_segments(comp, media_info, render_budget_bytes(), span=span) or [span]
        steps = Steps(expected_steps(comp, media_info, mode=mode, span=span, total=total,
                                     canvas=canvas, windows=len(windows)), progress, factor)
        for name, prepare in (("stabilize", lambda: _prepare_stabilization(comp, media_info, tmp)),
                              ("slow motion", lambda: _prepare_slowmo(comp, media_info, issues)),
                              ("colour match", lambda: _prepare_match(comp, media_info))):
            steps.begin(name)
            await prepare()
            steps.end()
            checkpoint()

        audio_path, ln_report, delivered = await _render_audio(
            comp, resolved, media_info, mode=mode, span=plan.time_range, tmp=tmp, issues=issues,
            steps=steps)
        checkpoint()

        length = span[1] - span[0]
        steps.begin("video")

        def at(t0: float, n: int):
            label = f"video, window {n + 1} of {len(windows)}" if len(windows) > 1 else "video"
            steps.within((t0 - span[0]) / length, label)
            return lambda seconds: steps.within((t0 - span[0] + seconds) / length)
        timeout = PREVIEW_TIMEOUT_S if mode == "preview" else FINAL_TIMEOUT_S
        sliced = plan.time_range is not None or len(windows) > 1
        seg_files: list[Path] = []
        render_plan = None
        for n, (t0, t1) in enumerate(windows):
            if len(windows) > 1:
                logger.info("windowed render: window %d/%d (%.2f–%.2fs)", n + 1, len(windows), t0, t1)
            wcomp, claim, threads = _window_plan(comp, media_info, t0, t1, plan.time_range, total)
            if threads is not None:
                logger.info("window %d runs its decoders on %d threads to fit its memory",
                            n + 1, threads)
            render_plan = compile_render(
                wcomp, media_info, mode=mode, canvas_scale=scale,
                time_range=(t0, t1) if sliced else None, captions_ass=plan.captions_ass,
                luts=plan.luts, crf=crf, streams="v", captions_fontsdir=plan.captions_fontsdir,
                decoder_threads=threads)
            graph_file = tmp / f"graph_seg{n}.txt"
            graph_file.write_text(render_plan.graph, encoding="utf-8")
            video = ["-filter_complex_script", str(graph_file), "-map", f"[{render_plan.video_label}]",
                     *_video_encode_args(render_plan.encode_args)]
            if len(windows) == 1:
                # One window: its pass muxes the audio and writes the output.
                args = (_input_args(render_plan.inputs) + ["-i", str(audio_path)] + video
                        + ["-map", f"{len(render_plan.inputs)}:a:0", "-c:a", "copy", out])
                await run_ffmpeg(args, timeout=timeout, progress=at(t0, n), claim=claim,
                                 landing=landing)
            else:
                seg_out = tmp / f"seg{n}.mp4"
                await run_ffmpeg(_input_args(render_plan.inputs) + video + [str(seg_out)],
                                 timeout=timeout, progress=at(t0, n), claim=claim)
                seg_files.append(seg_out)
                checkpoint()
        steps.end()
        if len(windows) > 1:
            steps.begin("join")
            # The windows join losslessly (-c copy) with the audio: frame pts
            # partition exactly at the window edges because fills are
            # frame-count pinned to the media rounding and compute_timeline
            # quantizes durations to the frame grid.
            concat_list = tmp / "segments.txt"
            concat_list.write_text("".join(f"file '{p}'\n" for p in seg_files), encoding="utf-8")
            await run_ffmpeg([
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0",
                "-c", "copy", "-movflags", "+faststart", out],
                timeout=600, heavy=False, landing=landing)
            steps.end()

        # The output has landed: no cancel point from here on.
        try:
            size_mb = await asyncio.to_thread(landed_size_mb, out)
            out_info = await probe(out)
        except FileNotFoundError:
            raise ValueError(LANDED_GONE.format(name=Path(out).name)) from None
        result = {
            "output": plan.out,
            "mode": mode,
            "duration": round(media_duration(out_info), 2),
            "canvas": f"{render_plan.canvas[0]}x{render_plan.canvas[1]}",
            "fps": render_plan.fps,
            "size_mb": round(size_mb, 2),
            "warnings": [i for i in issues if i["level"] == "warning"],
            "memory": {"limit_mb": memory_now()["limit_mb"], "peak_mb": peak.mb},
            "steps": steps.timings,
            "seconds": steps.seconds,
            "expected_s": round(steps.total, 1),
            # The history learns from the video step alone: a pre-pass whose
            # cache answered runs far under its expected time.
            "speed": {"expected_s": round(steps.expected.get("video", 0.0), 2),
                      "seconds": steps.timings.get("video")},
        }
        if mode == "final" and audio_stream(out_info) is not None:
            result["audio"] = {"loudnorm": ln_report, "delivered": delivered}
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def discard(plan: RenderPlan) -> None:
    """A planned render that will not run: its scratch folder goes."""
    shutil.rmtree(plan.tmp, ignore_errors=True)


async def render_composition(
    comp_path: str,
    resolve,
    mode: str = "preview",
    output_path: str | None = None,
    time_range: tuple[float, float] | None = None,
    crf: int | None = None,
) -> dict:
    """Full render pipeline for a composition file, in the call. Returns a
    result summary dict; raises ValueError (validation) or FFmpegError
    (render)."""
    plan = await plan_render(comp_path, resolve, mode=mode, output_path=output_path,
                             time_range=time_range, crf=crf)
    return await run_render(plan)


async def render_frames(
    comp_path: str,
    resolve,
    timestamps: list[float],
    columns: int = 3,
) -> tuple[bytes, str]:
    """Render single frames from the composition at the given timestamps and
    assemble a labeled grid PNG (for the model's visual QC)."""
    from PIL import Image, ImageDraw

    comp = await asyncio.to_thread(comp_mod.load_composition, await resolve(comp_path))
    resolved, media_info, issues = await prepare(comp, resolve)
    errors = [i for i in issues if i["level"] == "error"]
    if errors:
        raise ValueError("Composition has errors — fix them first:\n"
                         + comp_mod.format_issues(issues))
    resolved = speedramp_mod.expand_composition(resolved, media_info)

    proj = resolved["project"]
    short = min(int(proj["width"]), int(proj["height"]))
    scale = min(1.0, FRAMES_SHORT_SIDE / short)

    tmp = Path(tempfile.mkdtemp(prefix="vt-frames-"))
    try:
        w = int(round(int(proj["width"]) * scale / 2) * 2)
        h = int(round(int(proj["height"]) * scale / 2) * 2)
        captions_ass, captions_fontsdir = await asyncio.to_thread(
            _stage_captions, resolved, tmp, (w, h))
        luts = await asyncio.to_thread(_stage_luts, resolved, tmp)
        total = comp_mod.compute_timeline(resolved, media_info)["duration"]
        eps = 1.0 / float(resolved["project"].get("fps", 30))
        times = [max(0.0, min(float(t), max(0.0, total - eps))) for t in timestamps]
        # A frame shows [t, t + one frame); SUBCLIP_PAD before it warms a
        # motion blur up. Only the clips those stretches touch are opened,
        # and only they get their pre-passes.
        reach = [(max(0.0, t - SUBCLIP_PAD), min(total, t + eps + SUBCLIP_PAD)) for t in times]
        touched = spans_pruned(resolved, media_info, reach)
        await _prepare_stabilization(touched, media_info, tmp)
        await _prepare_slowmo(touched, media_info, issues)
        await _prepare_match(touched, media_info)
        frames: list[tuple[float, Path]] = []
        for i, t in enumerate(times):
            plan = compile_render(
                window_pruned(touched, media_info, t, t + eps, pad=SUBCLIP_PAD),
                media_info, mode="preview", canvas_scale=scale,
                captions_ass=captions_ass, luts=luts, streams="v",
                captions_fontsdir=captions_fontsdir,
            )
            graph_t = (plan.graph
                       + f";\n[{plan.video_label}]trim=start={_f(t)},"
                         f"setpts=PTS-STARTPTS[vframe]")
            graph_file = tmp / f"graph_frame{i}.txt"
            graph_file.write_text(graph_t, encoding="utf-8")
            out_png = tmp / f"frame{i}.png"
            args = _input_args(plan.inputs) + [
                "-filter_complex_script", str(graph_file),
                "-map", "[vframe]", "-frames:v", "1", str(out_png),
            ]
            await run_ffmpeg(args, timeout=600,
                             claim=estimate_window_bytes(touched, media_info, *reach[i]))
            frames.append((t, out_png))

        cols = max(1, min(columns, len(frames)))
        rows = (len(frames) + cols - 1) // cols
        label_h = 22
        cell_w, cell_h = w, h + label_h
        grid = Image.new("RGB", (cols * cell_w, rows * cell_h), "#101010")
        draw = ImageDraw.Draw(grid)
        for i, (t, png) in enumerate(frames):
            img = Image.open(png).convert("RGB")
            cx, cy = (i % cols) * cell_w, (i // cols) * cell_h
            grid.paste(img, (cx, cy + label_h))
            draw.text((cx + 6, cy + 4), f"t={t:.2f}s", fill="#e0e0e0")
        buf = io.BytesIO()
        grid.save(buf, format="PNG")
        note = (f"{len(frames)} frame(s) at {w}x{h} "
                f"(timeline {total:.2f}s)")
        return buf.getvalue(), note
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
