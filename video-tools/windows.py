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
from edit import split as split_mod
from fftools import frame_bytes_per_pixel, render_threads

# ffmpeg runs the whole composition as ONE filtergraph, and its scheduler
# lets decoded frames pile up in unbounded filtergraph queues at the
# fold/overlay junctions — peak RSS ≈ every decoded SOURCE frame of the
# render window at once (measured: a 70 s 1080p timeline buffers ~12.7 GB,
# a 72 s test composition exactly timeline × fps × frame_size, and a 6 s
# slice costs the same as the full render when nothing is pruned). So the
# timeline renders in windows split at bare cuts, each compiled from a
# window-pruned sub-composition: far-away media is never even opened.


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
            and not (clip.get("transform") or {}).get("keyframes")
            and not clip.get("color_keys"))


def _outside_fill(run: list[tuple[dict, dict]], bg: str, fps: float) -> list[dict]:
    """One fill for a run of base clips next to each other that a window
    does not show, of their whole span on the timeline. Every fill's chain
    keeps its frames to the window's end: a window late in a reel of a
    hundred clips held 2.3 GB for one clip of its own. The span is whole
    frames, so the clips after it start where they did. The first clip's
    ``transition_in`` rides along: it drives the fold's xfade offset and
    the tail styling of the clip before it (``_preset_fx``)."""
    if not run:
        return []
    first, e0 = run[0]
    e1 = run[-1][1]
    duration = (e0["duration"] if len(run) == 1
                else (comp_mod.frames_for(e1["end"], fps) - comp_mod.frames_for(e0["start"], fps)) / fps)
    fill = {"fill": bg, "duration": duration}
    if first.get("transition_in") is not None:
        fill["transition_in"] = copy.deepcopy(first["transition_in"])
    return [fill]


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
    outside: list[tuple[dict, dict]] = []
    for i, clip in enumerate(clips):
        e = entries[i]
        if not (e["end"] > lo and e["start"] < hi):
            outside.append((clip, e))
            continue
        new_clips += _outside_fill(outside, bg, fps)
        outside = []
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
    new_clips += _outside_fill(outside, bg, fps)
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
    """Sub-composition with only the clips some span touches: every run of
    other base clips becomes one fill of its span (``_outside_fill``, as in
    ``window_pruned``) and every other overlay goes. Frames far apart need
    neither the clips between them nor those clips' pre-passes."""
    out = copy.deepcopy(comp)
    entries = comp_mod.compute_timeline(out, media_info)["base"]
    bg = out["project"].get("background", "#000000")

    def touched(start: float, end: float) -> bool:
        return any(end > lo and start < hi for lo, hi in spans)

    fps = float(out["project"].get("fps", 30))
    kept: list[dict] = []
    outside: list[tuple[dict, dict]] = []
    for clip, e in zip(comp_mod.base_track(out)["clips"], entries):
        if not touched(e["start"], e["end"]):
            outside.append((clip, e))
            continue
        kept += _outside_fill(outside, bg, fps) + [clip]
        outside = []
    comp_mod.base_track(out)["clips"] = kept + _outside_fill(outside, bg, fps)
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


# x264's own frames at the final preset (lookahead 50, B-frames 3,
# references 5), and the frames it holds before it is full.
_X264_FRAMES = 58
X264_RAMP = 17
# Measured in the tool's image (final mode, 4 to 11 threads, 230 windows:
# single clips from 720p to 4K 10-bit with and without a look, bursts of 1 to
# 24 clips, clips joined by blends, label overlays, fills, the windows of a
# reel; the table is
# ``__tests__/measured_windows.json``). Each input a window opens holds to the
# window's end its decoder's frames of its source, about three and a half a
# thread, about seven of its frames scaled to cover the canvas, and nine
# canvas frames. Clips that share an input share all of that: 24 clips on
# three files held half what 24 clips on twelve did. Each clip's chain holds
# about five canvas frames, and eleven more when it carries a look (a LUT,
# grain, a vignette, a zoom). A solid fill makes no decoder, but its chain's
# frames stay too: about seven canvas frames and one more for every three of
# its own, sixteen at most. A cut preset styles both sides of its cut: about
# nine more. x264's frames are larger than a canvas frame (its half-pixel
# planes): alone it held 600 to 750 MB at 1080x1920.
DECODER_FRAMES_PER_THREAD = 3.7
SCALED_FRAMES = 7
INPUT_FRAMES = 9.2
CHAIN_FRAMES = 4.7
LOOK_FRAMES = 11.5
FILL_FRAMES, FILL_FRAMES_MAX = 7, 16
STYLED_FRAMES = 9
X264_PLANES = 3


def _has_look(clip: dict, proj: dict | None = None, media_info: dict | None = None,
              kind: str = "video") -> bool:
    """Whether a clip's chain carries filters that hold frames of their own:
    its own grade's, or a cube the render puts in every footage clip's chain
    (the project's look, the clip's correction)."""
    import color as color_mod

    transform = clip.get("transform") or {}
    color = clip.get("color") if isinstance(clip.get("color"), dict) else {}
    if (color.get("lut") or color.get("match") or clip.get("vignette")
            or clip.get("grain") or clip.get("color_keys") or transform.get("keyframes")
            or float(transform.get("scale", 1.0) or 1.0) != 1.0):
        return True
    if not proj:
        return False
    footage = color_mod.is_footage(clip, media_info or {})
    look = color_mod.project_grade((proj or {}).get("color"))
    if footage and look and color_mod.lut_entries(look):
        return True
    try:
        return color_mod.clip_correction(clip, proj, kind, footage) > 0.0
    except ValueError:
        return False



def estimate_window_bytes(comp: dict, media_info: dict, t0: float, t1: float, *,
                          decoder_threads: int | None = None) -> float:
    """The bytes ffmpeg holds at its peak while rendering [t0, t1), by the
    terms measured in the image (see the constants above). Each input the
    window opens: its decoder's frames at its source size, its frames scaled
    to cover the canvas, frames at the canvas. Each clip: its chain's frames,
    more with a look.
    The encoder by the frames the window gives it. Fills, cut presets and
    blends by what they hold. Overlays besides: their in-window frames in
    rgba. At or above the measured peak, the cost of an extra window is a
    few seconds of re-opened inputs, the cost of a low one a render killed.
    ``decoder_threads`` is each input's decoder threads when a window runs
    them below ``render_threads``."""
    proj = comp["project"]
    fps = float(proj.get("fps", 30))
    width, height = int(proj["width"]), int(proj["height"])
    canvas_frame = width * height * 1.5
    threads = render_threads()
    dthreads = decoder_threads or threads

    def media(clip: dict) -> dict:
        return media_info.get(clip.get("src") or clip.get("image")) or {}

    def src_frame(clip: dict) -> float:
        """One decoded frame of the clip's source, at its real size."""
        mi = media(clip)
        return (int(mi.get("width") or width) * int(mi.get("height") or height)
                * frame_bytes_per_pixel(mi.get("pix_fmt")))

    def scaled_frame(clip: dict, base: bool) -> float:
        """The clip's frame scaled to cover the canvas (a base clip) or at
        its own size (an overlay): a landscape clip on a portrait canvas
        scales to three times the canvas before its crop. A zoom held no
        more: a clip at twice its size peaked as one at 1.3."""
        mi = media(clip)
        w, h = int(mi.get("width") or width), int(mi.get("height") or height)
        if abs(float(mi.get("rotation") or 0.0)) % 180 == 90:
            w, h = h, w
        fit = (max(width / w, height / h) if clip.get("fit", "cover") != "contain" else min(width / w, height / h)) \
            if base else 1.0
        return w * h * fit ** 2 * frame_bytes_per_pixel(mi.get("pix_fmt"))

    total = 0.0
    opened: list[tuple[dict, bool]] = []
    # Base clips ``window_pruned`` trims to the window: each opens its own input.
    seeking: set[int] = set()
    entries = comp_mod.compute_timeline(comp, media_info)["base"]
    clips = comp_mod.base_track(comp).get("clips", [])
    if entries and entries[0]["end"] <= t0:
        # The clips before the window are one fill (``window_pruned``).
        total += FILL_FRAMES_MAX * canvas_frame
    for e, clip in zip(entries, clips):
        overlap = min(e["end"], t1) - max(e["start"], t0)
        if overlap <= 0:
            continue
        if transitions_mod.is_preset((clip.get("transition_in") or {}).get("type")):
            total += STYLED_FRAMES * canvas_frame
        # A transition holds both its inputs across its overlap, at the
        # canvas size in the format it blends in (planar RGB for a whip).
        trans = e.get("transition")
        if trans:
            blended = min(e["start"] + comp_mod.transition_seconds(trans), t1) - max(e["start"], t0)
            if blended > 0:
                blend = 3.0 if transitions_mod.needs_rgb(trans.get("type", "fade")) else 1.5
                total += 2 * blended * fps * width * height * blend
        if comp_mod.clip_source_kind(clip) == "fill":
            frames = comp_mod.frames_for(e["duration"], fps)
            total += min(FILL_FRAMES_MAX, FILL_FRAMES + frames / 3) * canvas_frame
            continue
        opened.append((clip, True))
        if _subclip_eligible(clip) and (e["start"] < t0 - SUBCLIP_PAD - MIN_TRIM
                                        or e["end"] > t1 + SUBCLIP_PAD + MIN_TRIM):
            seeking.add(id(clip))
    # A split screen's cells are overlays: each is counted as one.
    for clip in split_mod.as_overlays(comp, media_info):
        start = float(clip.get("start", 0.0))
        dur = comp_mod.clip_duration(clip, media_info)
        overlap = min(start + dur, t1) - max(start, t0)
        if overlap > 0:
            # The in-window OVERLAP, not the full clip: a long watermark
            # must not mark every window over the budget
            # (test_estimate_overlay_clamped_to_window_overlap).
            mi = media(clip)
            total += (overlap * fps * int(mi.get("width") or width) * int(mi.get("height") or height)
                      * max(4.0, frame_bytes_per_pixel(mi.get("pix_fmt"))))
            opened.append((clip, False))
    # The compiler opens one input a source (``media_input``), so clips of one
    # file share its decoder and its scaled frames: a clip the window seeks
    # into, or an overlay with its own seek, opens its own.
    inputs: dict[tuple, tuple[float, float]] = {}
    for clip, base in opened:
        path = (clip.get("_slomo") or {}).get("src") or clip.get("src") or clip.get("image")
        own = clip.get("_seek") is not None or id(clip) in seeking
        key = (path, id(clip) if own else None)
        frame, scaled = inputs.get(key, (0.0, 0.0))
        inputs[key] = (max(frame, src_frame(clip)), max(scaled, scaled_frame(clip, base)))
        total += CHAIN_FRAMES * canvas_frame
        if _has_look(clip, proj, media_info, "video" if base or clip.get("_base_cell") else "overlay"):
            total += LOOK_FRAMES * canvas_frame
    for frame, scaled in inputs.values():
        total += DECODER_FRAMES_PER_THREAD * dthreads * frame + SCALED_FRAMES * scaled + INPUT_FRAMES * canvas_frame
    # x264 holds the frames it is given up to its lookahead and threads, each
    # larger than a canvas frame (its half-pixel planes and padding).
    frames = comp_mod.frames_for(max(0.0, t1 - t0), fps)
    total += X264_PLANES * min(frames + X264_RAMP, _X264_FRAMES + 2 * threads) * canvas_frame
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
        d = comp_mod.transition_seconds(clips[i]["transition_in"])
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
            # smallest a window may be. Giving up here would warn on
            # timelines that fit in two windows.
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
