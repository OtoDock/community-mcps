"""Removing a logo or a burned-in mark: ``delogo``, ffmpeg's own filter,
which paints the box from the pixels around it.

``{box: [x, y, w, h]}`` for a mark that stays put, or ``{track: [{t, box},
...]}`` for one that moves, t in source seconds as ``track_object`` reports
them, the box joined in straight lines between points. Boxes are in the
source's pixels as it shows (its rotation tag applied). It runs on the
source's pixels, before stabilizing and the fit.
"""

from edit.keyframes import piecewise
from edit.rules import in_range, issue

CLIP_KEYS = frozenset({"delogo"})
# delogo paints from the pixels around the box: one row and column must lie
# outside it on every side.
MARGIN = 1


def _box_ok(box, where: str, issues: list, size: tuple[int, int] | None) -> bool:
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or not all(in_range(v, 0, 16384) for v in box)):
        issue(issues, "error", where, "box must be [x, y, width, height] in source pixels")
        return False
    x, y, w, h = (float(v) for v in box)
    if w < 4 or h < 4:
        issue(issues, "error", where, "box must be at least 4x4 pixels")
        return False
    if size and (x < MARGIN or y < MARGIN or x + w > size[0] - MARGIN or y + h > size[1] - MARGIN):
        issue(issues, "error", where,
              f"box {list(box)} must lie inside the {size[0]}x{size[1]} frame with a pixel to "
              "spare on every side: delogo paints from the pixels around it")
        return False
    return True


def _shown_size(clip: dict, media_info: dict | None) -> tuple[int, int] | None:
    mi = (media_info or {}).get(clip.get("src")) or {}
    if not mi.get("width") or not mi.get("height"):
        return None
    w, h = int(mi["width"]), int(mi["height"])
    return (h, w) if round(float(mi.get("rotation") or 0)) % 180 else (w, h)


def validate_clip(clip: dict, kind: str, where: str, issues: list, *,
                  exists=None, media_info: dict | None = None, project: dict | None = None) -> None:
    spec = clip.get("delogo")
    if spec is None:
        return
    where = where + ".delogo"
    if kind == "audio" or clip.get("src") is None:
        issue(issues, "error", where, "delogo applies to a video clip with a src")
        return
    if not isinstance(spec, dict) or ("box" in spec) == ("track" in spec):
        issue(issues, "error", where,
              'delogo is {"box": [x, y, w, h]} or {"track": [{"t": 1.0, "box": [x, y, w, h]}, ...]}')
        return
    size = _shown_size(clip, media_info)
    if "box" in spec:
        _box_ok(spec["box"], where + ".box", issues, size)
        return
    track = spec["track"]
    if not isinstance(track, list) or len(track) < 2 or not all(isinstance(p, dict) for p in track):
        issue(issues, "error", where, "track needs two or more {t, box} points")
        return
    last = -1.0
    for i, point in enumerate(track):
        w = f"{where}.track[{i}]"
        if not in_range(point.get("t"), 0, 86400) or float(point["t"]) <= last:
            issue(issues, "error", w, "each point needs t ≥ 0 source seconds, rising")
            return
        last = float(point["t"])
        if not _box_ok(point.get("box"), w + ".box", issues, size):
            return


def video_filters(stage: str, clip: dict, **ctx) -> list[str]:
    """The box painted out, at the ``source`` stage (t clip-local)."""
    spec = clip.get("delogo")
    if stage != "source" or not spec:
        return []
    if "box" in spec:
        x, y, w, h = (round(float(v)) for v in spec["box"])
        return [f"delogo=x={x}:y={y}:w={w}:h={h}"]
    # Source seconds to the chain's clip-local time. Points before the
    # clip's in keep their place before 0: the box at the head lies between
    # the two points around it.
    cin, speed = float(clip.get("in", 0.0)), float(clip.get("speed", 1.0))
    track = [((float(p["t"]) - cin) / speed, [float(v) for v in p["box"]]) for p in spec["track"]]
    parts = []
    for n, name in enumerate("xywh"):
        expr = piecewise([(t, box[n]) for t, box in track], "t")
        parts.append(f"{name}='trunc({expr})'")
    return ["delogo=" + ":".join(parts)]
