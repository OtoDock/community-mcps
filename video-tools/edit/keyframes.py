"""Keyframes: a clip's transform over time.

The transform's rules (``validate_transform``, through the clip hook
``validate_clip``) and the ffmpeg expressions keyframes compile to
(``piecewise``, ``zoompan_filter``). Times are clip-local seconds.
"""

import math

from edit.rules import in_range, issue
from fftools import _f

# The clip keys this module owns: composition.validate accepts them and calls
# validate_clip for them.
CLIP_KEYS = frozenset({"transform"})

TRANSFORM_KEYS = {"scale", "pos", "opacity", "rotate", "keyframes"}
# A base clip turns at most this far: it zooms in by the turn's cover factor
# to keep the frame full, about 2x at 45 degrees on a 9:16 frame.
MAX_BASE_TURN = 45


def validate_clip(clip: dict, kind: str, where: str, issues: list, *,
                  exists=None, media_info: dict | None = None, project: dict | None = None) -> None:
    if clip.get("transform") is not None:
        validate_transform(clip["transform"], where + ".transform", issues,
                           is_overlay=(kind == "overlay"))


def _validate_keyframes(kfs, where: str, issues: list, is_overlay: bool) -> None:
    if not isinstance(kfs, list) or len(kfs) < 2:
        issue(issues, "error", where, "keyframes need a list of ≥2 entries")
        return
    animated: set[str] = set()
    for kf in kfs:
        if isinstance(kf, dict):
            animated |= set(kf) & {"scale", "pos", "rotate"}
    if not animated:
        issue(issues, "error", where,
              "keyframes must animate scale, pos and/or rotate: [{t, scale?, pos?, rotate?}, …]")
        return
    if is_overlay and "scale" in animated:
        issue(issues, "error", where,
              "overlay scale keyframes are not supported — animate pos, or "
              "bake the zoom into the overlay media")
        return
    last_t = -1.0
    for i, kf in enumerate(kfs):
        w = f"{where}[{i}]"
        if not isinstance(kf, dict) or not in_range(kf.get("t"), 0, 86400):
            issue(issues, "error", w, "each keyframe needs t ≥ 0 (clip-local seconds)")
            return
        if float(kf["t"]) <= last_t:
            issue(issues, "error", w, "keyframe t values must be increasing")
            return
        last_t = float(kf["t"])
        missing = animated - set(kf)
        if missing:
            issue(issues, "error", w,
                  f"animated properties must appear in EVERY keyframe "
                  f"(missing {sorted(missing)})")
            return
        if "scale" in kf:
            lo = 1.0 if not is_overlay else 0.05
            if not in_range(kf["scale"], lo, 8.0):
                issue(issues, "error", w,
                      f"keyframe scale must be {lo}–8.0"
                      + (" (zoompan cannot zoom below 1 on base clips)"
                         if not is_overlay else ""))
        if "pos" in kf:
            pos = kf["pos"]
            if (not isinstance(pos, (list, tuple)) or len(pos) != 2
                    or not all(in_range(v, -8192, 8192) for v in pos)):
                issue(issues, "error", w, "keyframe pos must be [x, y]")
        if "rotate" in kf:
            limit = 360 if is_overlay else MAX_BASE_TURN
            if not in_range(kf["rotate"], -limit, limit):
                issue(issues, "error", w,
                      f"keyframe rotate must be -{limit}–{limit} degrees"
                      + ("" if is_overlay else " on a base clip (it zooms in to keep the frame full)"))


def validate_transform(tr: dict, where: str, issues: list, is_overlay: bool) -> None:
    if not isinstance(tr, dict):
        issue(issues, "error", where, "transform must be an object")
        return
    unknown = set(tr) - TRANSFORM_KEYS
    if unknown:
        issue(issues, "warning", where,
              f"unknown transform keys ignored: {sorted(unknown)} "
              f"(accepted: {sorted(TRANSFORM_KEYS)})")
    if "keyframes" in tr and tr["keyframes"] is not None:
        _validate_keyframes(tr["keyframes"], where + ".keyframes", issues, is_overlay)
        # A static rotate tilts a clip whose keyframes move it (a tilted
        # label that slides in); it conflicts only with keyframes that turn.
        turns = isinstance(tr["keyframes"], list) and any(
            isinstance(k, dict) and "rotate" in k for k in tr["keyframes"])
        for static in ("scale", "pos", "rotate"):
            if static in tr and (static != "rotate" or turns):
                issue(issues, "error", where,
                      f"static '{static}' conflicts with keyframes — "
                      "put the starting value in the first keyframe instead")
    if "rotate" in tr:
        if not is_overlay:
            issue(issues, "error", where,
                  "a static rotate is for overlay clips; a base clip turns with "
                  "keyframes: [{t, rotate}, …]")
        elif not in_range(tr["rotate"], -360, 360):
            issue(issues, "error", where, "rotate must be -360–360 degrees")
    if "scale" in tr and not in_range(tr["scale"], 0.05, 8.0):
        issue(issues, "error", where, "transform.scale must be 0.05–8.0")
    if not is_overlay and in_range(tr.get("scale", 1.0), 0.05, 8.0) and float(tr.get("scale", 1.0)) < 1.0:
        issue(issues, "warning", where,
              "base-clip scale < 1.0 leaves background bars — intended?")
    pos = tr.get("pos")
    if pos is not None:
        if (not isinstance(pos, (list, tuple)) or len(pos) != 2
                or not all(in_range(v, -8192, 8192) for v in pos)):
            issue(issues, "error", where,
                  "transform.pos must be [x, y] pixel offsets of the clip "
                  "CENTER from the canvas center")
    if "opacity" in tr:
        if not in_range(tr["opacity"], 0.0, 1.0):
            issue(issues, "error", where, "transform.opacity must be 0–1")
        elif not is_overlay:
            issue(issues, "warning", where,
                  "opacity on a base clip blends against the background color")


def piecewise(points: list[tuple[float, float]], var: str) -> str:
    """Clamped piecewise-linear ffmpeg expression over ``var``.

    [(0, 1.0), (4, 1.2)] → holds 1.0 before t=0, lerps to 1.2 at t=4,
    holds after. Single point → constant. The result contains commas, so
    the CALLER must embed it inside a single-quoted option value
    (x='…') — quoted values need no comma escaping.
    """
    if not points:
        raise ValueError("piecewise needs at least one point")
    if len(points) == 1:
        return _f(points[0][1])
    expr = _f(points[-1][1])
    for i in range(len(points) - 2, -1, -1):
        t0, v0 = points[i]
        t1, v1 = points[i + 1]
        seg = (f"{_f(v0)}+({_f(v1)}-{_f(v0)})*"
               f"({var}-{_f(t0)})/({_f(t1 - t0)})")
        expr = f"if(lt({var},{_f(t1)}),{seg},{expr})"
    return f"if(lt({var},{_f(points[0][0])}),{_f(points[0][1])},{expr})"


def keyframe_points(kfs: list[dict], prop: str) -> list[tuple[float, float]] | None:
    if not any(prop in kf for kf in kfs):
        return None
    return [(float(kf["t"]), float(kf[prop])) for kf in kfs]


def keyframe_pos_points(kfs: list[dict]) -> tuple[list, list] | None:
    if not any("pos" in kf for kf in kfs):
        return None
    xs = [(float(kf["t"]), float(kf["pos"][0])) for kf in kfs]
    ys = [(float(kf["t"]), float(kf["pos"][1])) for kf in kfs]
    return xs, ys


def zoompan_filter(kfs: list[dict], w: int, h: int, fps: float) -> str:
    """Ken Burns on a base clip: animated zoom/pan via zoompan, applied to
    the already-fitted canvas. Positions are output-pixel offsets of the
    content center from the canvas center (divided by zoom → input space)."""
    t_var = f"(on/{_f(fps)})"
    scale_pts = keyframe_points(kfs, "scale")
    z_expr = piecewise(scale_pts, t_var) if scale_pts else "1"
    pos_pts = keyframe_pos_points(kfs)
    if pos_pts:
        px = piecewise(pos_pts[0], t_var)
        py = piecewise(pos_pts[1], t_var)
    else:
        px = py = "0"
    x_expr = f"(iw-iw/zoom)/2-({px})/zoom"
    y_expr = f"(ih-ih/zoom)/2-({py})/zoom"
    return (f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}'"
            f":d=1:s={w}x{h}:fps={_f(fps)}")


def moves(kfs: list[dict]) -> bool:
    """Whether the keyframes move or zoom the frame (zoompan's work)."""
    return any("scale" in kf or "pos" in kf for kf in kfs)


def turn_filters(kfs: list[dict], w: int, h: int, bg: str, *, fill: bool) -> list[str]:
    """A clip turning by its ``rotate`` keyframes, t clip-local. ``fill``
    (a base clip): scaled once by the cover factor of its largest turn, so
    no corner shows, then cropped back to the canvas. Else (an overlay) the
    frame grows to hold every angle, transparent around it."""
    points = keyframe_points(kfs, "rotate")
    if not points:
        return []
    angle = f"a='({piecewise(points, 't')})*PI/180'"
    if not fill:
        return [f"rotate={angle}:c=black@0:ow='hypot(iw,ih)':oh=ow"]
    worst = math.radians(max(abs(v) for _, v in points))
    cover = math.cos(worst) + max(w / h, h / w) * math.sin(worst)
    return [f"scale=trunc(iw*{_f(cover)}/2)*2:trunc(ih*{_f(cover)}/2)*2",
            f"rotate={angle}:ow={w}:oh={h}:c={bg}"]

