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
import edit
import fonts as fonts_mod
import slowmo as slowmo_mod
import speedramp as speedramp_mod
import stab as stab_mod
from compiler import clip_span, compile_render
from edit import split as split_mod
from fftools import (
    FFmpegError,
    Peak,
    _f,
    audio_stream,
    media_duration,
    memory_now,
    picture_seconds,
    probe,
    render_budget_bytes,
    render_threads,
    run_ffmpeg,
    stream_color,
    stream_fps,
    stream_rotation,
    tracking,
    video_start,
    video_stream,
)
import shared
from shared import (LANDED_GONE, _notify_file_written, beneath_mount, cleanup_partials, landed_size_mb, logger,
                    private_copy, safe_kind, safe_make_folder_of)
from windows import SUBCLIP_PAD, estimate_window_bytes, plan_segments, spans_pruned, window_pruned

PREVIEW_SHORT_SIDE = 540
FRAMES_SHORT_SIDE = 480
# How long one render's encode may run: a preview, a final render. A final
# render that waits may go on as a platform job, whose limit is two hours; a
# call that stays in its call ends at the manifest's limit
# (``server.tool_timeout_sec``), which closes it and stops the encode, and a
# background render at its job's (``jobs.JOB_MAX_S``).
PREVIEW_TIMEOUT_S = 1200
FINAL_TIMEOUT_S = 7200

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
            # A clip the tool made (motion graphics, a 3D render), a GIF or
            # an animated WebP: a graphic the project's grade passes by
            # (color.is_footage, which also reads a still's codec and alpha
            # below). ffmpeg 7 decodes no animated WebP and probes it with no
            # pixel format, where a still WebP has one.
            "made": (color_mod.made_by_tool((raw.get("format") or {}).get("tags"))
                     or (vs or {}).get("codec_name") == "gif"
                     or ((vs or {}).get("codec_name") == "webp"
                         and (vs or {}).get("pix_fmt") in (None, "", "unknown"))),
        }
        picture = video_start(raw, vs)
        if picture:
            entry["video_start"] = picture
        if vs:
            entry.update({
                "width": vs.get("width"),
                "height": vs.get("height"),
                "fps": round(stream_fps(vs), 3),
                # The decoded frame's format: a 10-bit or 4:2:2 source's
                # frames are bigger, and the memory estimate counts them so.
                "pix_fmt": vs.get("pix_fmt"),
                "codec": vs.get("codec_name"),
                # The turn players show (a phone's -90): a box in the frame
                # as it shows swaps the stored width and height.
                "rotation": stream_rotation(vs),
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
    caps_own = resolved.get("captions")
    own = sorted(k for k in caps_own if isinstance(k, str) and k.startswith("_")) \
        if isinstance(caps_own, dict) else []
    for key in own:
        del caps_own[key]
    if own:
        problems.append({"level": "error", "where": "captions",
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
    # A family named by name that the tool lacks is fetched now, before
    # anything renders: libass then finds it by its name (``fonts``).
    fetched = None
    if isinstance(caps_in, dict) and not font_file:
        try:
            fetched = await captions_mod.font_for(caps_in.get("font"))
        except fonts_mod.FontError as exc:
            problems.append({"level": "error", "where": "captions", "message": str(exc)})
            fetched = False

    def rewrite(clip: dict):
        for key in ("src", "image"):
            if clip.get(key) in mapping:
                clip[key] = mapping[clip[key]]
        edit.rewrite_paths(clip, mapping)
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
    if isinstance(caps, dict) and fetched is False:
        caps["_font_files"] = []
    elif isinstance(caps, dict) and fetched is not None:
        caps["_font_files"] = [str(path) for path in fetched.paths]
        caps["_font_category"] = fetched.category
        problems.append({"level": "warning", "where": "captions", "message": fetched.said()})
    await edit.split.resolve(resolved, resolve, problems)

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
    if isinstance(caps, dict) and caps.get("source") in present:
        issues += await asyncio.to_thread(captions_mod.greek_issues, caps)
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
        declared = captions_mod.stage_fonts([font_file], fonts_dir, tmp / "font-in", FONT_MAX_BYTES)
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


def _stabilized(resolved: dict, media_info: dict):
    """``(clip, span, params)`` of every stabilized clip, in order."""
    for track in resolved.get("tracks", []):
        if track.get("kind") not in ("video", "overlay"):
            continue
        for clip in track.get("clips", []):
            spec = clip.get("stabilize")
            if not spec or not clip.get("src"):
                continue
            cin = float(clip.get("in", 0.0))
            cout = clip.get("out")
            if cout is None:
                cout = float(media_info[clip["src"]]["duration"])
            yield clip, (cin, float(cout)), stab_mod.spec_params(spec)


def _beside_files(resolved: dict, media_info: dict) -> list[str]:
    """The files beside a source the work reads and writes: each stabilized
    clip's transform cache. Blocking: a thread runs it."""
    return [str(stab_mod.sidecar_path(clip["src"], span, params["shakiness"]))
            for clip, span, params in _stabilized(resolved, media_info) if beneath_mount(clip["src"])]


async def _prepare_stabilization(resolved: dict, media_info: dict, tmp: Path) -> None:
    """Vidstab pass 1 for every stabilized clip: reuse or create the .trf
    sidecar cache next to the source, stage a safe-named copy in the render
    tmp dir (user-controlled source names must never reach the filtergraph),
    and inject the transform params for the compiler (``_stab``)."""
    for n, (clip, span, params) in enumerate(_stabilized(resolved, media_info)):
        staged = tmp / f"stab{n}.trf"
        hit, sidecar = await stab_mod.ensure_trf(clip["src"], span, params["shakiness"], str(staged))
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
            # A painted clip slows its painted copy, which starts at its in.
            paint = clip.pop("_inpaint", None)
            src, shift = (paint["src"], float(paint["start"])) if paint else (clip["src"], 0.0)
            mezz, hit = await slowmo_mod.ensure_mezzanine(
                src, (cin - shift, float(cout) - shift), speed, fps_t,
                stab_filters=stab_filters, stab_params=st)
            built += 0 if hit else 1
            reused += 1 if hit else 0
            clip["_slomo"] = {"src": mezz}
    if built or reused:
        issues.append({
            "level": "warning", "where": "slowmo",
            "message": (f"flow slow-motion mezzanine: {built} built, "
                        f"{reused} reused from cache")})


def _mark_correction(resolved: dict, media_info: dict) -> None:
    """Note which clips get their own correction and how they are measured,
    before a speed ramp splits a clip or a window or a range trims it. A
    source is measured once over every stretch of it the composition
    corrects alike (one group: its path, amount, head tag and HDR
    conversion), so every piece of every cut of one take reads one cube,
    and a range shows the colours of the full render. The table goes to
    ``resolved["_correct"]``: the groups, and every video clip's and still's
    stretch with its amount, which a match reads its reference by."""
    proj = resolved.get("project") or {}
    groups: dict[str, dict] = {}
    stretches: list[list] = []
    for track in resolved.get("tracks", []):
        kind = track.get("kind")
        if kind not in ("video", "overlay"):
            continue
        for clip in track.get("clips", []):
            # A split's cells are the clips they open: each marked on its own
            # spec (split_mod.cell_clips carries the mark to the cell's clip).
            for one, mark_on in _correctable(clip, proj, media_info):
                path = one.get("src") or one.get("image")
                spec = one.get("color") if isinstance(one.get("color"), dict) else None
                amount = color_mod.clip_correction(one, proj, kind, color_mod.is_footage(one, media_info))
                still = not one.get("src")
                cin, cout = (0.0, 0.0) if still else clip_span(one, media_info)[:2]
                key = None
                if amount > 0.0:
                    head = _head_for(path, media_info, spec)
                    convert = (spec or {}).get("convert") or ""
                    key = f"{path}|{amount:.4f}|{convert}|{head}"
                    group = groups.setdefault(key, {"src": path, "amount": amount, "convert": convert,
                                                    "head": head, "still": still, "spans": []})
                    group["spans"].append([cin, cout])
                    mark_on["_correct"] = {"key": key}
                stretches.append([path, cin, cout, key])
    resolved["_correct"] = {"groups": groups, "stretches": stretches}


def _correctable(clip: dict, proj: dict, media_info: dict) -> list[tuple[dict, dict]]:
    """``(the clip as the correction reads it, the dict to mark)``: the clip
    itself when it shows a file, a split's cells as the clips they open (their
    stretch on the split's clock), nothing for a fill."""
    if clip.get("src") or clip.get("image"):
        return [(clip, clip)]
    if not isinstance(clip.get("split"), dict):
        return []
    try:
        whens = split_mod.times(clip, float(proj.get("fps", 30) or 30))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return []
    out = []
    for spec, when in zip(clip["split"].get("cells") or [], whens):
        if not isinstance(spec, dict) or not (spec.get("src") or spec.get("image")):
            continue
        if spec.get("image"):
            one = {"image": spec["image"], "duration": when["life"]}
        else:
            cin, speed = float(spec.get("in", 0.0)), float(spec.get("speed", 1.0))
            one = {"src": spec["src"], "in": cin, "out": round(cin + when["life"] * speed, 6),
                   "speed": speed}
        if spec.get("color") is not None:
            one["color"] = spec["color"]
        out.append((one, spec))
    return out


def _head_for(path: str, media_info: dict, spec=None) -> str:
    mi = media_info.get(path) or {}
    return color_mod.tag_filter(color_mod.head_tags(spec, mi.get("color"), mi.get("height")))


def correction_filters(cube: str | None) -> list[str]:
    return [f"lut3d=file='{cube}'"] if cube else []


def _staged(cache_path: str, tmp: Path, name: str) -> str | None:
    """A copy of a cached cube in the render's own folder: the cache keeps
    its newest files only, and another render's prune must never take a
    cube this one is about to read. None when the cache lost it first."""
    dst = tmp / name
    try:
        shutil.copyfile(cache_path, dst)
    except FileNotFoundError:
        return None
    return str(dst)


async def _measure_group(group: dict, media_info: dict, tmp: Path, n: int) -> str | None:
    """One group's correction, staged: a source's key frames inside its
    stretches when at least three fall there, else exact seeks spread over
    them; a still's one frame."""
    import colormatch

    src = group["src"]
    if group["still"]:
        times, keys = [0.0], False
    else:
        spans = colormatch._merged(group["spans"])
        found = colormatch.key_samples(await colormatch.key_times(src, spans))
        times, keys = (found, True) if found else (colormatch.correction_times_over(spans), False)
    pre = color_mod.convert_filters({"convert": group["convert"]} if group["convert"] else None)
    for _ in range(2):
        cube = await colormatch.correction_lut(src, times, head=group["head"], pre=pre,
                                               amount=float(group["amount"]), keys=keys)
        if cube is None:
            return None
        staged = _staged(cube, tmp, f"correct{n}.cube")
        if staged:
            return staged
    raise ValueError(f"the colour correction of '{src}' could not be kept: render again")


async def _prepare_correction(resolved: dict, media_info: dict, tmp: Path) -> None:
    """Measure each group of ``_mark_correction`` once
    (``colormatch.correction_lut``, cached by the source's identity and the
    sampling), stage its cube in the render's folder and hand it to every
    clip of the group; a group whose frames need nothing gets none. Sampled
    on the original source through the chain's head tag and HDR conversion,
    as the chain shows it before the correction."""
    table = resolved.get("_correct") or {}
    cubes = table.setdefault("cubes", {})
    for track in resolved.get("tracks", []):
        for clip in track.get("clips", []) if track.get("kind") in ("video", "overlay") else []:
            cells = (clip.get("split") or {}).get("cells") if isinstance(clip.get("split"), dict) else None
            for marked in [clip, *(c for c in cells or [] if isinstance(c, dict))]:
                mark = marked.get("_correct")
                if not mark or "cube" in mark:
                    continue
                key = mark["key"]
                if key not in cubes:
                    cubes[key] = await _measure_group(table["groups"][key], media_info, tmp, len(cubes))
                mark["cube"] = cubes[key]


async def _prepare_match(resolved: dict, media_info: dict, tmp: Path) -> None:
    """match_color pre-pass: sample target + reference frames (ffmpeg, in
    the RGB the chain's head tag implies), bake the quantile-curve .cube
    LUT(s) into the tool's match cache (``colormatch.match_lut``, reused
    across calls), stage them in the render's folder and inject `_match` for
    the compiler. Ramp mode bakes TWO LUTs (clip start matched to
    ramp_from's frame, clip end to ramp_to's) that the compiler dissolves
    between. Both sides are sampled as the timeline shows them: the target
    through its own correction, the reference through the correction of the
    clip that shows that second of it (none when that clip is not
    corrected), or, when no clip does, the one a clip of it would get from
    the project. Sampling reads the ORIGINAL source (stab/slow-mo don't move
    color), so ordering vs the other pre-passes doesn't matter."""
    import colormatch

    table = resolved.setdefault("_correct", {"groups": {}, "stretches": []})
    cubes = table.setdefault("cubes", {})
    proj = resolved.get("project") or {}
    staged_n = [0]

    def head(path: str, spec=None) -> str:
        return _head_for(path, media_info, spec)

    async def group_cube(key: str, group: dict) -> str | None:
        if key not in cubes:
            table["groups"].setdefault(key, group)
            cubes[key] = await _measure_group(group, media_info, tmp, len(cubes))
        return cubes[key]

    async def ref_pre(path: str, t: float) -> list[str]:
        """The reference as the timeline shows it."""
        for spath, a, b, key in table.get("stretches", []):
            if spath == path and a <= t <= b:
                return correction_filters(await group_cube(key, table["groups"][key])) if key else []
        amount = color_mod.correct_amount((proj.get("color") or {}).get("correct")) \
            if isinstance(proj.get("color"), dict) else 0.0
        if amount <= 0.0:
            return []
        dur = float((media_info.get(path) or {}).get("duration") or t + 1.0)
        h = head(path)
        key = f"{path}|{amount:.4f}||{h}|ref@{t:.3f}"
        group = {"src": path, "amount": amount, "convert": "", "head": h, "still": False,
                 "spans": [[max(0.0, t - 1.0), min(dur, t + 1.0)]]}
        return correction_filters(await group_cube(key, group))

    async def staged(cube: str) -> str:
        for _ in range(2):
            copy = _staged(cube, tmp, f"match{staged_n[0]}.cube")
            if copy:
                staged_n[0] += 1
                return copy
        raise ValueError("a colour match could not be kept: render again")

    for track in resolved.get("tracks", []):
        if track.get("kind") != "video":
            continue
        for clip in track.get("clips", []):
            col = clip.get("color")
            match = col.get("match") if isinstance(col, dict) else None
            if not match or not clip.get("src"):
                continue
            mark = clip.get("_correct")
            target_pre = correction_filters(mark.get("cube")) if mark else []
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
                    target_head=src_head, ref_head=head(rp), target_pre=target_pre,
                    ref_pre=await ref_pre(rp, rt))
                clip["_match"] = {"cube": await staged(cube)}
            else:
                pa, ta = colormatch.parse_ref(match["ramp_from"])
                pb, tb = colormatch.parse_ref(match["ramp_to"])
                ca = await colormatch.match_lut(
                    src, colormatch.sample_window(cin + 0.05, cin, hi),
                    pa, colormatch.sample_window(ta, 0.0, ta + 0.15), strength,
                    target_head=src_head, ref_head=head(pa), target_pre=target_pre,
                    ref_pre=await ref_pre(pa, ta))
                cb = await colormatch.match_lut(
                    src, colormatch.sample_window(cout - 0.05, cin, hi),
                    pb, colormatch.sample_window(tb, 0.0, tb + 0.15), strength,
                    target_head=src_head, ref_head=head(pb), target_pre=target_pre,
                    ref_pre=await ref_pre(pb, tb))
                duration = (cout - cin) / float(clip.get("speed", 1.0))
                clip["_match"] = {"a": await staged(ca), "b": await staged(cb), "duration": duration}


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


# The most times a final's audio is encoded again to bring its delivered
# true peak under the ceiling.
PEAK_PASSES = 4


async def _render_audio(comp: dict, resolved: dict, media_info: dict, *, mode: str,
                        span: tuple[float, float] | None, tmp: Path, issues: list[dict],
                        steps: "Steps | None" = None) -> tuple[Path, dict | None, dict | None]:
    """The render's audio, in one pass of its own over the span: audio frames
    are never the memory problem, and splitting the mix would break amix,
    ducking and two-pass loudness. Loudness is measured over the whole
    timeline (``resolved``), so a range sounds as it does in the full render.
    A final's AAC is measured as it will be delivered; with loudness, past
    the true-peak ceiling (the codec's overshoot), the pass runs again with
    its peaks held the excess lower until it is under, ``PEAK_PASSES`` times
    at most.
    Returns the file, the loudness report and the delivered numbers (a final
    only)."""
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
        # The codec's overshoot moves with the signal: a pass still over
        # holds the peaks its new excess lower too, and a little more each
        # time. Only the peaks: turning the mix down lost up to 3.8 dB of
        # loudness on a hot mix (measured).
        cut, passes = 0.0, 0
        while (ceiling is not None and delivered and delivered["true_peak_dbtp"] > ceiling
               and passes < PEAK_PASSES):
            passes += 1
            cut = round(cut + delivered["true_peak_dbtp"] - ceiling + 0.1 * passes, 2)
            await encode(aplan.graph.replace("__LOUDNORM__", f"{ln}," + audiofx_mod.peak_cut(ceiling, cut)))
            delivered = await _measure_delivered(str(audio_path))
        if passes:
            note = (f"the encoded audio passed the {_f(ceiling)} dBTP ceiling: its peaks were held "
                    f"{_f(cut)} dB lower")
            if delivered:
                note += (f", now {_f(delivered['integrated_lufs'])} LUFS at "
                         f"{_f(delivered['true_peak_dbtp'])} dBTP")
                if delivered["true_peak_dbtp"] > ceiling:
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
    threads. A window's side on a range's edge keeps ``WINDOW_PAD`` of clips
    beyond it: a range may start or end inside a transition. A side that
    splits a render or a range lies on a cut or away from every blend
    (``plan_segments``) and keeps none. The claim covers what the pass
    opens, the pad included. A window still over the budget (one that could
    not split further) runs its decoders on fewer threads, the most that
    fit, at least one: slower, but each thread holds frames of every input."""
    before = WINDOW_PAD if range_span and t0 == range_span[0] else 0.0
    after = WINDOW_PAD if range_span and t1 == range_span[1] else 0.0
    a, b = max(0.0, t0 - before), min(total, t1 + after)
    pruned = window_pruned(comp, media_info, a, b)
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
    _mark_correction(resolved, media_info)
    resolved = speedramp_mod.expand_composition(resolved, media_info)
    proj = resolved["project"]
    total = comp_mod.compute_timeline(resolved, media_info)["duration"]
    if time_range is not None:
        time_range = frame_span(time_range, float(proj.get("fps", 30)), total)

    raw_out = output_path or default_output_path(comp_path, mode)
    out = await resolve(raw_out, writing=True)
    shared.declare(out)
    await asyncio.to_thread(safe_make_folder_of, out)
    report_path, report_note = None, ""
    if report:
        import jobs
        report_path = await resolve(jobs.report_name(raw_out), writing=True)
        if not await asyncio.to_thread(jobs.report_place_free, report_path):
            report_note = jobs.REPORT_SKIPPED.format(name=Path(report_path).name)
            report_path = None
        else:
            # A failed render's report is its record: it is kept.
            shared.declare(report_path, kept_on_error=True)
    if shared.handing():
        # The files the work reads or writes beside a source, judged now:
        # a call that goes on as a job asks the platform nothing later.
        caches = await asyncio.to_thread(_beside_files, resolved, media_info)
        await shared.judge_beside(caches + edit.beside(resolved, media_info), writing=False)
        await shared.judge_beside(caches, writing=True)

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
# One source's correction, per megapixel: five frames read on one decoder
# thread, key frames where they fall inside its stretches, else one pass
# (measured on a busy machine: 1.3 to 2.1 s a 1080p take, 5.4 s a 4K 10-bit
# HEVC clip, 10 s a 4K VP9 one). A source measured once is free after.
CORRECT_S_PER_MP = 1.0


def expected_steps(comp: dict, media_info: dict, *, mode: str, span: tuple[float, float],
                   total: float, canvas: tuple[int, int], windows: int) -> dict[str, float]:
    """The render's steps in order with their expected seconds (a step it
    does not have is left out)."""
    cost = STEP_COST[mode]
    fps = float(comp["project"].get("fps", 30))
    stab = slow = 0.0
    matches = 0
    corrections = 0.0
    measured: set[str] = set()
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
            mark = clip.get("_correct")
            if mark and "cube" not in mark and mark["key"] not in measured:
                measured.add(mark["key"])
                corrections += max(1.0, int(mi.get("width") or 0) * int(mi.get("height") or 0) / 1e6)
    length = span[1] - span[0]
    # As the compiler decides: a final normalizes unless the master says no.
    loudness = mode == "final" and bool((comp.get("audio_master") or {}).get("loudnorm", True))
    steps = {
        "edits": edit.expected_seconds(comp, media_info),
        "stabilize": stab * cost["stabilize"],
        "slow motion": slow * cost["slow motion"],
        "colour correction": corrections * CORRECT_S_PER_MP,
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
        for name, prepare in (("edits", lambda: edit.prepare(comp, media_info, issues=issues,
                                                              tmp=tmp)),
                              ("stabilize", lambda: _prepare_stabilization(comp, media_info, tmp)),
                              ("slow motion", lambda: _prepare_slowmo(comp, media_info, issues)),
                              ("colour correction", lambda: _prepare_correction(comp, media_info, tmp)),
                              ("colour match", lambda: _prepare_match(comp, media_info, tmp))):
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
        # A window run on fewer threads to fit its memory is slower than
        # its expected time by its own choice, not the tool's speed.
        slowed = False
        render_plan = None
        for n, (t0, t1) in enumerate(windows):
            if len(windows) > 1:
                logger.info("windowed render: window %d/%d (%.2f–%.2fs)", n + 1, len(windows), t0, t1)
            wcomp, claim, threads = _window_plan(comp, media_info, t0, t1, plan.time_range, total)
            slowed = slowed or threads is not None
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
                "-c", "copy", "-movflags", "+faststart", "-metadata", "comment=", out],
                timeout=600, heavy=False, landing=landing)
            steps.end()

        # The output has landed: no cancel point from here on.
        try:
            size_mb = await asyncio.to_thread(landed_size_mb, shared.landed(out))
            out_info = await probe(shared.landed(out))
        except FileNotFoundError:
            raise ValueError(LANDED_GONE.format(name=Path(out).name)) from None
        shown = picture_seconds(out_info)
        want = span[1] - span[0]
        if shown is not None and shown < want - 1.5 / float(render_plan.fps):
            raise ValueError(SHORT_PICTURE.format(shown=shown, short=want - shown, want=want,
                                                  name=Path(plan.out).name))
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
            # The time the start answered: corrected by the tool's history.
            "expected_s": round(steps.total * steps.factor, 1),
            # The history learns from the video step alone: a pre-pass whose
            # cache answered runs far under its expected time. A render that
            # slowed a window to fit its memory teaches it nothing.
            "speed": {} if slowed else {"expected_s": round(steps.expected.get("video", 0.0), 2),
                                        "seconds": steps.timings.get("video")},
        }
        if mode == "final" and audio_stream(out_info) is not None:
            result["audio"] = {"loudnorm": ln_report, "delivered": delivered}
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# A render whose picture came out shorter than the composition places is
# never done: a source had less picture than its clips asked for.
SHORT_PICTURE = ("The video came out {shown:.2f} s long, {short:.2f} s short of the {want:.2f} s the "
                 "composition places, so the render is not done. A source has less picture than its "
                 "clips ask for: probe_media shows where each file's picture starts. The short file "
                 "is {name}.")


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
    _mark_correction(resolved, media_info)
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
        await edit.prepare(touched, media_info, issues=issues, tmp=tmp)
        await _prepare_stabilization(touched, media_info, tmp)
        await _prepare_slowmo(touched, media_info, issues)
        await _prepare_correction(touched, media_info, tmp)
        await _prepare_match(touched, media_info, tmp)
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
