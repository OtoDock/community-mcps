"""Windowed rendering: which stretch of the timeline each ffmpeg pass renders.

Pure planning, no filesystem and no subprocesses: the window a render may
take at once (``estimate_window_bytes`` against the memory budget), where the
timeline splits (``plan_segments``), and the sub-composition one window
compiles from (``window_pruned``). The renderer runs the passes and joins
them.
"""

import copy
import math

import composition as comp_mod
import transitions as transitions_mod
from compiler import clip_span
from fftools import frame_bytes_per_pixel, render_threads

# ffmpeg runs the whole composition as ONE filtergraph, and its scheduler
# lets decoded frames pile up in unbounded filtergraph queues at the
# fold/overlay junctions — peak RSS ≈ every decoded SOURCE frame of the
# render window at once (measured: a 70 s 1080p timeline
# buffered ~12.7 GB and OOM-killed a 15 GB host; a 72 s toy comp buffered
# exactly timeline × fps × frame_size, and a 6 s time_range slice cost the
# same as the full render because nothing was pruned). The fix: render the
# timeline in windows split at bare cuts, compiling each window from a
# window-pruned sub-composition so far-away media is never even opened.


# Sub-clip pruning: real footage kept around the window on each side (covers
# transition styling, motion-blur tmix warm-up and boundary rounding), and
# the input -ss preroll before the sub-clip's in-point (input seeking is
# decode-accurate; the preroll only cushions demuxer edge cases).
SUBCLIP_PAD = 0.5
SEEK_PREROLL = 1.0
# A side is only trimmed when it saves a worthwhile stretch of decode —
# sub-second slivers would add fill churn for nothing.
MIN_TRIM = 2.0


def _subclip_eligible(clip: dict) -> bool:
    """Sub-clip trimming must not change output or reset stateful chains:
    only plain real-time media clips qualify. Everything else keeps the
    whole-clip decode (still RAM-safe — a single live branch streams — just
    not decode-pruned): speed/interpolate chains retime from the clip head,
    _slomo mezzanines and _stab .trf files index SOURCE frames from 0,
    _match ramps and transform keyframes run on clip-local time."""
    return (comp_mod.clip_source_kind(clip) == "media"
            and float(clip.get("speed", 1.0)) == 1.0
            and not clip.get("speed_ramp")
            and not clip.get("interpolate")
            and not clip.get("_slomo")
            and not clip.get("_stab")
            and not clip.get("_match")
            and not (clip.get("transform") or {}).get("keyframes"))


def window_pruned(comp: dict, media_info: dict, t0: float, t1: float,
                  pad: float = 0.0) -> dict:
    """Sub-composition that renders [t0, t1] only: base clips that cannot
    contribute frames to the (padded) window become solid-color fills of
    IDENTICAL duration — timeline math, fold structure and every transition
    offset stay bit-identical, the substituted spans are trimmed away —
    and overlays outside the window are dropped. Duration identity holds in
    FRAMES, not just seconds, only because the fill chain pins its frame
    count to the media rounding (see compiler._base_video_chain) — do not relax that
    pin. A plain media clip that
    only PARTIALLY overlaps the window is reduced to fill + sub-clip
    (+ fill) with the same total duration: the sub-clip advances its
    in-point onto the window (input -ss via _seek), so a long continuous
    source never decodes beyond the window it is rendered in. Audio clips
    stay: audio frames are never the memory problem, and pruning them
    would change the loudnorm/duck mix."""
    out = copy.deepcopy(comp)
    entries = comp_mod.compute_timeline(out, media_info)["base"]
    bg = out["project"].get("background", "#000000")
    fps = float(out["project"].get("fps", 30))
    lo, hi = t0 - pad, t1 + pad
    clips = comp_mod.base_track(out)["clips"]
    new_clips: list[dict] = []
    for i, clip in enumerate(clips):
        e = entries[i]
        if not (e["end"] > lo and e["start"] < hi):
            # transition_in rides along: it drives the fold's xfade offsets
            # and the tail styling of the PREVIOUS clip (_preset_fx) —
            # dropping it would change kept clips.
            fill = {"fill": bg, "duration": e["duration"]}
            if clip.get("transition_in") is not None:
                fill["transition_in"] = copy.deepcopy(clip["transition_in"])
            new_clips.append(fill)
            continue
        # Timeline seconds of this clip outside the padded window, snapped
        # DOWN to the frame grid so the kept footage always covers the
        # window. Each side trims independently and only when it saves a
        # worthwhile stretch of decode; durations are computed as exact
        # differences so the pieces always sum to the original entry.
        lead = max(0.0, lo - SUBCLIP_PAD - e["start"])
        lead = math.floor(lead * fps) / fps
        tail = max(0.0, e["end"] - (hi + SUBCLIP_PAD))
        tail = math.floor(tail * fps) / fps
        if lead < MIN_TRIM:
            lead = 0.0
        if tail < MIN_TRIM:
            tail = 0.0
        if (lead == 0.0 and tail == 0.0) or not _subclip_eligible(clip):
            new_clips.append(clip)
            continue
        cin, cout, _ = clip_span(clip, media_info)
        # lead/tail are TIMELINE seconds; in/out are SOURCE seconds. They
        # only coincide because _subclip_eligible pins speed to 1.0 — the
        # explicit factor keeps this correct if that guard is ever relaxed.
        clip_speed = float(clip.get("speed", 1.0))
        sub = copy.deepcopy(clip)
        if lead:
            fill = {"fill": bg, "duration": lead}
            if clip.get("transition_in") is not None:
                fill["transition_in"] = copy.deepcopy(clip["transition_in"])
                sub.pop("transition_in", None)
            new_clips.append(fill)
            sub["in"] = cin + lead * clip_speed
            sub["_seek"] = max(0.0, sub["in"] - SEEK_PREROLL)
        sub["out"] = cout - tail * clip_speed if tail else cout
        new_clips.append(sub)
        if tail:
            new_clips.append({"fill": bg, "duration": tail})
    comp_mod.base_track(out)["clips"] = new_clips
    for track in out.get("tracks", []):
        if track.get("kind") != "overlay":
            continue
        track["clips"] = [
            c for c in track["clips"]
            if float(c.get("start", 0.0)) < hi
            and float(c.get("start", 0.0)) + comp_mod.clip_duration(c, media_info) > lo
        ]
    return out


def spans_pruned(comp: dict, media_info: dict, spans: list[tuple[float, float]]) -> dict:
    """Sub-composition with only the clips some span touches: every other
    base clip becomes a fill of its own length (its ``transition_in`` kept,
    as ``window_pruned`` keeps it) and every other overlay goes. Frames far
    apart need neither the clips between them nor those clips' pre-passes."""
    out = copy.deepcopy(comp)
    entries = comp_mod.compute_timeline(out, media_info)["base"]
    bg = out["project"].get("background", "#000000")

    def touched(start: float, end: float) -> bool:
        return any(end > lo and start < hi for lo, hi in spans)

    clips = comp_mod.base_track(out)["clips"]
    for i, clip in enumerate(clips):
        if not touched(entries[i]["start"], entries[i]["end"]):
            fill = {"fill": bg, "duration": entries[i]["duration"]}
            if clip.get("transition_in") is not None:
                fill["transition_in"] = clip["transition_in"]
            clips[i] = fill
    for track in out.get("tracks", []):
        if track.get("kind") == "overlay":
            track["clips"] = [
                c for c in track["clips"]
                if touched(float(c.get("start", 0.0)),
                           float(c.get("start", 0.0)) + comp_mod.clip_duration(c, media_info))]
    return out


def _splits_at_join(clip: dict) -> bool:
    """Whether a window may end exactly where ``clip`` joins its predecessor:
    a hard cut, or a cut preset (``flash_cut``, ``whip_pan``...). A preset
    has no overlap on the timeline, and each side's styling is its own
    clip's chain: the outgoing tail reads the preset from the next clip,
    which ``window_pruned`` keeps as a fill with its ``transition_in``.
    xfades and wipes overlap the join and never split there."""
    trans = clip.get("transition_in")
    if not trans:
        return True
    kind = trans.get("type", "cut")
    return kind == "cut" or transitions_mod.is_preset(kind)


def bare_cut_points(comp: dict, media_info: dict) -> list[float]:
    """Timeline times where the base track can split without touching a
    blend: hard cuts and cut presets (``_splits_at_join``)."""
    clips = comp_mod.base_track(comp).get("clips", [])
    entries = comp_mod.compute_timeline(comp, media_info)["base"]
    return [entries[i]["start"] for i in range(1, len(clips))
            if _splits_at_join(clips[i])]


# The frames a decoder keeps besides its threads' (references in flight),
# and x264's own at the final preset (lookahead 50, B-frames 3, references 5).
_DECODER_REFS = 4
_X264_FRAMES = 58
# Measured (``dev/video-tools``'s measure): a decoder holds about three
# frames of its source per thread. Beyond the pile, a clip with a look (a
# LUT, a vignette, grain, a zoom or moving keys) holds about fifty frames at
# the larger of its source and canvas frames on real phone footage (the
# reel's burst windows), and a plain clip about fourteen of the canvas
# (synthetic 1080p bursts of 8 to 24 short clips: 10 to 13).
DECODER_FRAMES_PER_THREAD = 3
LOOK_FRAMES = 50
PLAIN_FRAMES = 14


def _has_look(clip: dict) -> bool:
    """Whether a clip's chain carries filters that hold frames of their own."""
    transform = clip.get("transform") or {}
    color = clip.get("color") if isinstance(clip.get("color"), dict) else {}
    return bool(color.get("lut") or color.get("match") or clip.get("vignette")
                or clip.get("grain") or clip.get("color_keys") or transform.get("keyframes")
                or float(transform.get("scale", 1.0) or 1.0) != 1.0)


def estimate_window_bytes(comp: dict, media_info: dict, t0: float, t1: float, *,
                          decoder_threads: int | None = None) -> float:
    """Worst-case decoded-frame bytes ffmpeg buffers while rendering
    [t0, t1): the window's base frames at SOURCE resolution and rate (the
    pile sits before the canvas scale; a speeded or non-prunable clip
    decodes its source span, not its timeline overlap) plus every
    overlapping overlay's in-window overlap in rgba. A deliberate
    over-estimate — the cost of an extra segment split is a few seconds of
    re-opened inputs, the cost of an under-estimate is an OOM-killed
    host. ``decoder_threads`` is each input's decoder threads when a window
    runs them below ``render_threads``."""
    proj = comp["project"]
    fps = float(proj.get("fps", 30))

    def src_pixels(clip: dict) -> int:
        mi = media_info.get(clip.get("src") or clip.get("image")) or {}
        return (int(mi.get("width") or proj["width"])
                * int(mi.get("height") or proj["height"]))

    def src_bpp(clip: dict) -> float:
        mi = media_info.get(clip.get("src") or clip.get("image")) or {}
        return frame_bytes_per_pixel(mi.get("pix_fmt"))

    def src_frame(clip: dict) -> float:
        """One decoded frame of the clip's source, at its real size."""
        return src_pixels(clip) * src_bpp(clip)

    canvas = int(proj["width"]) * int(proj["height"])
    total = 0.0
    opened: list[dict] = []
    entries = comp_mod.compute_timeline(comp, media_info)["base"]
    clips = comp_mod.base_track(comp).get("clips", [])
    for e, clip in zip(entries, clips):
        overlap = min(e["end"], t1) - max(e["start"], t0)
        if overlap <= 0 or comp_mod.clip_source_kind(clip) == "fill":
            continue
        opened.append(clip)
        # Count SOURCE frames decoded, not timeline frames shown: the
        # source's own fps (60fps footage on a 30fps timeline decodes 2×),
        # and a speeded clip consumes `speed` source seconds per timeline
        # second. Non-sub-clip-eligible clips decode their FULL source span
        # in any window that touches them (frames drop only at the final
        # tail trim), so their cost is span-shaped, not overlap-shaped.
        mi = media_info.get(clip.get("src") or clip.get("image")) or {}
        src_fps = float(mi.get("fps") or 0) or fps
        if _subclip_eligible(clip):
            decoded = overlap
        else:
            decoded = e["duration"] * float(clip.get("speed", 1.0))
        total += decoded * src_fps * src_frame(clip)
        # A transition holds both its inputs across its overlap, at the
        # canvas size in the format it blends in (planar RGB for a whip).
        trans = e.get("transition")
        if trans:
            tdur = float(trans.get("duration", 0.5))
            held = min(e["start"] + tdur, t1) - max(e["start"], t0)
            if held > 0:
                blend = 3.0 if transitions_mod.needs_rgb(trans.get("type", "fade")) else 1.5
                total += 2 * held * fps * canvas * blend
    for track in comp.get("tracks", []):
        if track.get("kind") != "overlay":
            continue
        for clip in track["clips"]:
            start = float(clip.get("start", 0.0))
            dur = comp_mod.clip_duration(clip, media_info)
            overlap = min(start + dur, t1) - max(start, t0)
            if overlap > 0:
                # Deliberately the in-window OVERLAP, not the full clip:
                # overlay frames stream through the compositor and drop at
                # the window trim (FIFO footprint), and charging a long
                # watermark's full span would mark every window over-budget
                # (see test_estimate_overlay_clamped_to_window_overlap).
                # The decode-from-0 cost of unpruned overlays is CPU, not
                # buffered RAM.
                total += overlap * fps * src_pixels(clip) * max(4.0, src_bpp(clip))
                opened.append(clip)
    # What the frames above leave out: each open input's decoder and chain
    # (DECODER_FRAMES_PER_THREAD, LOOK_FRAMES or PLAIN_FRAMES), and x264 at
    # the final preset,
    # which holds its lookahead (50), its B-frames (3), its references (5)
    # and a frame per thread, all yuv420. The render passes these thread
    # counts to each decoder and to x264.
    threads = render_threads()
    per_decoder = DECODER_FRAMES_PER_THREAD * (decoder_threads or threads) + _DECODER_REFS
    canvas_frame = canvas * 1.5
    for clip in opened:
        total += per_decoder * src_frame(clip)
        if _has_look(clip):
            total += LOOK_FRAMES * max(src_frame(clip), canvas_frame)
        else:
            total += PLAIN_FRAMES * canvas_frame
    total += (_X264_FRAMES + threads) * canvas_frame
    return total


# Synthetic split placement: windows never shrink below MIN_WINDOW (the
# per-window ffmpeg spawn has fixed cost), a render never explodes past
# MAX_SEGMENTS (backstop far above any real timeline), and no split lands
# within GUARD of a transition's overlap (the blend needs real footage on
# both sides — see _no_split_zones).
MIN_WINDOW = 4.0
MAX_SEGMENTS = 512
SPLIT_GUARD = 0.5


def _no_split_zones(comp: dict, media_info: dict) -> list[tuple[float, float]]:
    """Timeline spans a window boundary must not land in: around every join
    that blends (xfades and wipes overlap it). A cut preset needs none: it
    styles at most half its 2.5 s on each side, and ``window_pruned`` trims
    a clip only 2.5 s past the window (``MIN_TRIM`` + ``SUBCLIP_PAD``), so a
    window that ends near it keeps the styled frames whole."""
    clips = comp_mod.base_track(comp).get("clips", [])
    entries = comp_mod.compute_timeline(comp, media_info)["base"]
    zones = []
    for i in range(1, len(clips)):
        if _splits_at_join(clips[i]):
            continue
        d = float(clips[i]["transition_in"].get("duration", 0.3))
        s = entries[i]["start"]
        zones.append((s - d - SPLIT_GUARD, s + d + SPLIT_GUARD))
    return zones


def _synthetic_points(comp: dict, media_info: dict, a: float, b: float,
                      budget_bytes: float, fps: float,
                      zones: list[tuple[float, float]]) -> list[float]:
    """Frame-grid split points inside the cut-less span [a, b] so each piece
    fits the budget. Greedy forward walk with a bisection for the furthest
    in-budget end; points that land in a no-split zone shift before it, or
    past it when that would violate MIN_WINDOW (that window runs slightly
    over budget — bounded by the zone width — rather than cutting through
    a blend)."""
    pts: list[float] = []
    cur = a
    while b - cur > 2 * MIN_WINDOW and len(pts) < MAX_SEGMENTS:
        if estimate_window_bytes(comp, media_info, cur, b) <= budget_bytes:
            break
        lo_e, hi_e = cur + MIN_WINDOW, b
        for _ in range(20):
            mid = (lo_e + hi_e) / 2
            if estimate_window_bytes(comp, media_info, cur, mid) <= budget_bytes:
                lo_e = mid
            else:
                hi_e = mid
        # Snap UP to the frame grid: ceil overshoots the budget by at most
        # one frame per window (well inside the estimate's safety margin),
        # while floor would shed a frame per window and drift every later
        # boundary off the natural step.
        p = math.ceil(lo_e * fps - 1e-6) / fps
        for zs, ze in zones:
            if zs < p < ze:
                before = math.floor(zs * fps) / fps
                p = before if before >= cur + MIN_WINDOW \
                    else math.ceil(ze * fps) / fps
                break
        if p >= b - MIN_WINDOW:
            # The furthest end in budget leaves a tail shorter than a
            # window: split at the last grid point that still leaves one, so
            # the head stays in budget (it ends before p) and the tail is the
            # smallest a window may be. Giving up here warned on timelines
            # that fit in two windows.
            q = math.floor((b - MIN_WINDOW) * fps + 1e-6) / fps
            for zs, ze in zones:
                if zs < q < ze:
                    q = math.floor(zs * fps) / fps
                    break
            if q >= cur + MIN_WINDOW - 1e-6:
                pts.append(q)
            break
        if p <= cur + MIN_WINDOW - 1e-6:
            break
        pts.append(p)
        cur = p
    return pts


def plan_segments(comp: dict, media_info: dict, budget_bytes: float,
                  span: tuple[float, float] | None = None) -> list[tuple[float, float]]:
    """Split the timeline, or ``span`` of it (a range render), so no window's
    estimate exceeds the budget. Returns [] when it fits in one. Bare cuts
    are the preferred (free) split points; a span between adjacent bare
    cuts that alone exceeds the budget gains synthetic frame-grid points
    inside it — window_pruned reduces the spanning clips to seekable
    sub-clips, so any continuous source can window. Only a span whose
    MIN_WINDOW-sized pieces still bust the budget stays over (pathological
    resolutions — the renderer warns)."""
    start, end = span or (0.0, comp_mod.compute_timeline(comp, media_info)["duration"])
    if end <= start:
        return []
    if estimate_window_bytes(comp, media_info, start, end) <= budget_bytes:
        return []
    fps = float(comp["project"].get("fps", 30))
    zones = _no_split_zones(comp, media_info)
    cuts = [c for c in bare_cut_points(comp, media_info)
            if start + 1e-6 < c < end - 1e-6]
    points: list[float] = []
    prev_cut = start
    for c in [*cuts, end]:
        if (c - prev_cut > 2 * MIN_WINDOW
                and estimate_window_bytes(comp, media_info, prev_cut, c)
                > budget_bytes):
            points.extend(_synthetic_points(
                comp, media_info, prev_cut, c, budget_bytes, fps, zones))
        if c < end:
            points.append(c)
        prev_cut = c
    segs: list[tuple[float, float]] = []
    seg_start, prev = start, None
    for b in [*points, end]:
        if b <= seg_start + 1e-6:
            continue
        if (prev is not None
                and estimate_window_bytes(comp, media_info, seg_start, b)
                > budget_bytes):
            segs.append((seg_start, prev))
            seg_start = prev
        prev = b
    segs.append((seg_start, end))
    return segs if len(segs) > 1 else []
