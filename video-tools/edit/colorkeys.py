"""Colour keyframes inside a clip: ``color_keys``, a grade that moves.

``[{t, exposure?, contrast?, saturation?, brightness?, gamma?, temperature?},
...]``, t in clip-local seconds: black and white easing into colour, a flash
that settles, a shot warming as the sun comes out. It sits on top of the
clip's own grade, under its vignette and grain.

brightness, contrast, saturation and gamma compile to one ``eq`` that
follows ``t`` frame by frame. exposure and temperature have no expression
in ffmpeg: they step once a frame where they change (``enable`` windows),
at most ``MAX_STEPS`` steps in all.
"""

from edit.keyframes import piecewise
from edit.rules import in_range, issue
from fftools import _f

CLIP_KEYS = frozenset({"color_keys"})

# Each key's range and the value that changes nothing.
RANGES = {
    "exposure": (-3.0, 3.0, 0.0), "contrast": (0.0, 3.0, 1.0),
    "saturation": (0.0, 3.0, 1.0), "brightness": (-1.0, 1.0, 0.0),
    "gamma": (0.1, 10.0, 1.0), "temperature": (1000.0, 40000.0, 6500.0),
}
EQ_KEYS = ("brightness", "contrast", "saturation", "gamma")
MAX_STEPS = 240


def validate_clip(clip: dict, kind: str, where: str, issues: list, *,
                  exists=None, media_info: dict | None = None, project: dict | None = None) -> None:
    keys = clip.get("color_keys")
    if keys is None:
        return
    where = where + ".color_keys"
    if kind == "audio":
        issue(issues, "error", where, "color_keys applies to video and overlay clips only")
        return
    if clip.get("speed_ramp") is not None:
        issue(issues, "error", where,
              "color_keys cannot combine with speed_ramp: the ramp's segments would restart "
              "the keys in each one")
        return
    if not isinstance(keys, list) or len(keys) < 2 or not all(isinstance(k, dict) for k in keys):
        issue(issues, "error", where,
              'color_keys needs two or more keyframes: [{"t": 0, "saturation": 0}, '
              '{"t": 1.5, "saturation": 1}]')
        return
    animated = set().union(*(set(k) for k in keys)) - {"t"}
    unknown = animated - set(RANGES)
    if unknown:
        issue(issues, "error", where, f"unknown color_keys properties {sorted(unknown)} "
              f"(known: {', '.join(RANGES)})")
        return
    if not animated:
        issue(issues, "error", where, "color_keys must animate something: " + ", ".join(RANGES))
        return
    last = -1.0
    for i, key in enumerate(keys):
        w = f"{where}[{i}]"
        if not in_range(key.get("t"), 0, 86400) or float(key["t"]) <= last:
            issue(issues, "error", w, "each key needs t ≥ 0 seconds, rising (clip-local)")
            return
        last = float(key["t"])
        missing = animated - set(key)
        if missing:
            issue(issues, "error", w, f"animated properties must appear in every key "
                  f"(missing {sorted(missing)})")
            return
        for prop in animated:
            lo, hi, _ = RANGES[prop]
            if not in_range(key[prop], lo, hi):
                issue(issues, "error", w, f"{prop} must be {lo:g}–{hi:g}")


def _points(keys: list, prop: str) -> list[tuple[float, float]]:
    return [(float(k["t"]), float(k[prop])) for k in keys]


def _steps(points: list, fps: float, budget: int) -> list[tuple[float, float, float]]:
    """``(start, end, value)`` spans of a stepped property: one span per
    frame where it changes (fewer when ``budget`` runs short), one per hold."""
    spans = [(0.0, points[0][0], points[0][1])] if points[0][0] > 0 else []
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        if v0 == v1:
            spans.append((t0, t1, v0))
            continue
        n = max(1, min(budget, round((t1 - t0) * fps)))
        for i in range(n):
            a, b = t0 + (t1 - t0) * i / n, t0 + (t1 - t0) * (i + 1) / n
            spans.append((a, b, v0 + (v1 - v0) * (i + 0.5) / n))
    spans.append((points[-1][0], 1e9, points[-1][1]))
    return spans


def video_filters(stage: str, clip: dict, *, fps: float, **ctx) -> list[str]:
    """The clip's moving grade, at the ``graded`` stage of its chain."""
    keys = clip.get("color_keys")
    if stage != "graded" or not keys:
        return []
    animated = [p for p in RANGES if p in keys[0]]
    out = []
    eq = [f"{p}='{piecewise(_points(keys, p), 't')}'" for p in EQ_KEYS if p in animated]
    if eq:
        out.append("eq=" + ":".join(eq) + ":eval=frame")
    stepped = [p for p in ("exposure", "temperature") if p in animated]
    budget = MAX_STEPS // max(1, len(stepped) * (len(keys) - 1))
    for prop in stepped:
        neutral = RANGES[prop][2]
        for a, b, value in _steps(_points(keys, prop), fps, budget):
            if round(value, 4) == neutral:
                continue
            setting = (f"exposure=exposure={_f(round(value, 4))}" if prop == "exposure"
                       else f"colortemperature=temperature={round(value)}")
            # Half-open, so no frame takes two steps.
            out.append(f"{setting}:enable='gte(t,{_f(a)})*lt(t,{_f(b)})'")
    return out
