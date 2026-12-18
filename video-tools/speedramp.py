"""Speed ramps: ``speed_ramp: {from, to, curve}`` or ``{points: [[t, speed],
...]}`` (t in source seconds from the clip's in-point, speeds joined in
straight lines) compiled as segments.

ffmpeg has no variable-rate retiming that stays CFR without judder
(a time-varying setpts expression lands frames at irregular PTS and the
fps filter then drops/duplicates unpredictably), so a ramp is compiled the
honest way: N (=6) constant-speed sub-clips over equal SOURCE-time slices,
each retimed exactly like a plain ``speed`` clip. Slow segments route
through the same native-first / blend / flow-mezzanine machinery as
ordinary slow motion. Six steps over a typical 2–6 s ramp means a step
every few output frames — monotone and effectively invisible; motion blur
on the clip smooths the steps further.

The clip keeps its single ``speed_ramp`` field in the .vproj.json; the
expansion below happens on the renderer's RESOLVED copy (and idempotently
inside compile_render, keeping the pure compiler self-sufficient).
"""

import copy
import math

from edit.rules import in_range, issue

RAMP_CURVES = ("linear", "ease_in", "ease_out")
SEGMENTS = 6
# A ramp of points is cut at its points: a stretch that keeps one speed is one
# segment of exactly that speed, a stretch that changes speed is STEPS
# segments (fewer when the ramp would pass MAX_SEGMENTS).
STEPS = 3
MAX_SEGMENTS = 24

# Segmentation breaks clip-local output-time state: keyframed motion would
# restart per segment, a match ramp would re-run its 0→1 dissolve in every
# slice. Validation rejects these combinations (composition._validate_clip).
# The fades belong to the clip's ends: on the first segment or the last one
# only, or the sound and the picture would dip at every join between them.
# A gain envelope runs on: each segment takes it shifted by where it starts.
_FIRST_ONLY = ("transition_in", "fade_in", "audio_fade_in")
_LAST_ONLY = ("fade_out", "audio_fade_out")


def _curve(u: float, curve: str) -> float:
    if curve == "ease_in":
        return u * u
    if curve == "ease_out":
        return 1 - (1 - u) * (1 - u)
    return u


def _at(points: list, t: float) -> float:
    """The speed at source second ``t`` on the points' straight lines, held
    before the first point and after the last."""
    pts = sorted((float(a), float(b)) for a, b in points)
    if t <= pts[0][0]:
        return pts[0][1]
    for (t0, s0), (t1, s1) in zip(pts, pts[1:]):
        if t <= t1:
            return s0 + (s1 - s0) * (t - t0) / (t1 - t0) if t1 > t0 else s1
    return pts[-1][1]


def _stretches(points: list, span: float) -> list[tuple[float, float, float, float]]:
    """(t0, t1, speed at t0, speed at t1) for each stretch of a clip of
    ``span`` source seconds: between two points, and the held speed before
    the first point and after the last."""
    pts = sorted((float(a), float(b)) for a, b in points)
    edges = sorted({0.0, span, *(t for t, _ in pts if 0.0 < t < span)})
    return [(a, b, _at(pts, a), _at(pts, b)) for a, b in zip(edges, edges[1:]) if b - a > 1e-9]


def segments(ramp: dict, span: float = 0.0, n: int | None = None) -> list[tuple[float, float]]:
    """(source seconds, speed) for each constant-speed segment. ``from``/``to``
    ramps: ``n`` (=SEGMENTS) equal source slices, each at the curve's speed at
    its midpoint. Ramps of points: cut at the points (``_stretches``), a flat
    stretch one segment, a sloped one STEPS equal slices at their midpoints.
    Speeds are rounded so graph text and downstream cache keys (mezzanine,
    .trf) stay stable across runs."""
    if not ramp.get("points"):
        n = n or SEGMENTS
        lo, hi = float(ramp["from"]), float(ramp["to"])
        curve = ramp.get("curve", "linear")
        return [(span / n, round(lo + (hi - lo) * _curve((i + 0.5) / n, curve), 4))
                for i in range(n)]
    stretches = _stretches(ramp["points"], span) if span > 0 else []
    sloped = sum(1 for _, _, a, b in stretches if a != b)
    flat = len(stretches) - sloped
    steps = STEPS
    while steps > 1 and flat + steps * sloped > MAX_SEGMENTS:
        steps -= 1
    out: list[tuple[float, float]] = []
    for t0, t1, s0, s1 in stretches:
        k = 1 if s0 == s1 else steps
        out += [((t1 - t0) / k, round(s0 + (s1 - s0) * (i + 0.5) / k, 4)) for i in range(k)]
    return out


def segment_count(ramp: dict, span: float = 0.0) -> int:
    """How many constant-speed segments the ramp compiles to."""
    if not ramp.get("points"):
        return SEGMENTS
    return len(segments(ramp, span)) if span > 0 else min(MAX_SEGMENTS, STEPS * (len(ramp["points"]) - 1))


def segment_speeds(ramp: dict, n: int | None = None, span: float = 0.0) -> list[float]:
    """Constant speed per segment (``segments``)."""
    return [s for _, s in segments(ramp, span, n)]


def output_duration(span: float, ramp: dict, n: int | None = None) -> float:
    return sum(length / s for length, s in segments(ramp, span, n))


def edge_durations(span: float, ramp: dict, n: int | None = None) -> tuple[float, float]:
    """(first_segment, last_segment) OUTPUT durations — the room a
    transition at the clip's edge has on a ramped clip."""
    segs = segments(ramp, span, n)
    return segs[0][0] / segs[0][1], segs[-1][0] / segs[-1][1]


def describe(ramp: dict, n: int | None = None, span: float = 0.0) -> str:
    n = n or segment_count(ramp, span)
    if ramp.get("points"):
        speeds = [float(p[1]) for p in ramp["points"]]
        return (f"{len(speeds)} points from {min(speeds):g}x to {max(speeds):g}x "
                f"({n} constant-speed segments)")
    return (f"{float(ramp['from']):g}x -> {float(ramp['to']):g}x "
            f"({ramp.get('curve', 'linear')}, {n} constant-speed segments)")


def expand_clip(clip: dict, cin: float, cout: float,
                n: int | None = None) -> list[dict]:
    segs = segments(clip["speed_ramp"], cout - cin, n)
    n = len(segs)
    out: list[dict] = []
    at = cin
    shown = 0.0         # output seconds the segments before this one last
    for i, (length, s) in enumerate(segs):
        c = copy.deepcopy(clip)
        c.pop("speed_ramp", None)
        c["in"] = round(at, 6)
        at += length
        c["out"] = round(cout if i == n - 1 else at, 6)
        c["speed"] = s
        if isinstance(c.get("gain_keyframes"), list) and i > 0:
            c["gain_keyframes"] = [{**kf, "t": round(float(kf["t"]) - shown, 6)}
                                   for kf in c["gain_keyframes"]]
        shown += length / s
        if i > 0:
            for k in _FIRST_ONLY:
                c.pop(k, None)
        if i < n - 1:
            for k in _LAST_ONLY:
                c.pop(k, None)
        c["_ramp"] = {"seg": i, "of": n}
        out.append(c)
    return out


# A ramp through a join (``set_transition``'s ``ramp``): the outgoing clip
# speeds up into the join ("in"), the incoming one slows down out of it
# ("out"), or both ("through"). Each side holds the peak across the join and
# changes speed over about JOIN_RAMP_SECONDS of the output before or after it.
JOIN_RAMPS = ("in", "out", "through")
JOIN_RAMP_SECONDS = 0.4


def _ramp_source(base: float, peak: float, seconds: float) -> float:
    """Source seconds a straight change of speed from ``base`` to ``peak``
    takes to last ``seconds`` of output: the integral of 1/speed over a line
    from base to peak is L·ln(peak/base)/(peak-base)."""
    if abs(peak - base) < 1e-9:
        return seconds * base
    return seconds * (peak - base) / math.log(peak / base)


def _edge_base(clip: dict, at: float) -> tuple[float, list]:
    """The clip's own speed at source second ``at`` and its ramp's points, if
    any (a ramp a join made before, or the agent's)."""
    ramp = clip.get("speed_ramp")
    if isinstance(ramp, dict) and ramp.get("points"):
        pts = sorted([float(a), float(b)] for a, b in ramp["points"])
        return _at(pts, at), pts
    if isinstance(ramp, dict):
        raise ValueError("it has a from/to speed_ramp: write that ramp as points first")
    return float(clip.get("speed", 1.0)), []


def ramp_join(prev: dict, clip: dict, mode: str, peak: float, hold: float,
              fps: float) -> str:
    """Key the clip ends around a join for a speed ramp through it: the peak
    held for ``hold`` output seconds plus a frame on each side that ramps (so
    the join fits in that flat stretch), the change of speed before or after
    it. The clips get ``speed_ramp`` points (in source seconds from each
    clip's in), merged with points they already have away from that edge.
    Returns the result line's detail; raises ValueError with the reason."""
    if mode not in JOIN_RAMPS:
        raise ValueError(f"ramp must be one of {', '.join(JOIN_RAMPS)}")
    if not in_range(peak, 0.1, 4.0):
        raise ValueError("peak must be a speed of 0.1 to 4.0")
    sides = []
    if mode in ("in", "through"):
        sides.append(("tail", prev))
    if mode in ("out", "through"):
        sides.append(("head", clip))
    plans = []
    for side, c in sides:
        who = "the clip before the join" if side == "tail" else "the clip after the join"
        if not c.get("src") or c.get("image") or c.get("fill"):
            raise ValueError(f"{who} is not a video clip of a file: only footage ramps")
        if not (in_range(c.get("in", 0.0), 0, 86400) and in_range(c.get("out"), 0, 86400)):
            raise ValueError(f"{who} needs its 'in' and 'out' set: the ramp is keyed "
                             "in source seconds from them")
        if (c.get("transform") or {}).get("keyframes"):
            raise ValueError(f"{who} has transform.keyframes, which a speed ramp cannot combine with")
        if isinstance(c.get("color"), dict) and c["color"].get("match") is not None:
            raise ValueError(f"{who} has color.match, which a speed ramp cannot combine with")
        span = float(c["out"]) - float(c.get("in", 0.0))
        held = (hold + 1.0 / fps) * peak
        base, pts = _edge_base(c, span - held if side == "tail" else held)
        change = _ramp_source(base, peak, JOIN_RAMP_SECONDS)
        if held + change > span:
            change = span - held
            if change < 0.05 * max(base, peak):
                raise ValueError(
                    f"{who} is too short for this ramp: it needs about "
                    f"{held + _ramp_source(base, peak, JOIN_RAMP_SECONDS):.2f} s of source "
                    f"({held:.2f} s at {peak:g}x across the join, the rest to change speed)")
        if side == "tail":
            cut = span - held - change
            keep = [p for p in pts if p[0] < cut - 1e-6] or [[0.0, base]]
            new = keep + [[round(cut, 4), round(base, 4)], [round(span - held, 4), peak],
                          [round(span, 4), peak]]
        else:
            cut = held + change
            keep = [p for p in pts if p[0] > cut + 1e-6] or [[round(span, 4), round(base, 4)]]
            new = [[0.0, peak], [round(held, 4), peak], [round(cut, 4), round(base, 4)]] + keep
        dedup = []
        for p in new:
            if dedup and abs(p[0] - dedup[-1][0]) < 1e-6:
                dedup[-1] = p
            else:
                dedup.append(p)
        plans.append((side, c, dedup, base, held))
    lines = []
    for side, c, points, base, held in plans:
        c.pop("speed", None)
        c["speed_ramp"] = {"points": points}
        if side == "tail":
            lines.append(f"the clip before speeds up from {base:g}x to {peak:g}x and holds it "
                         f"for its last {held:.2f} s of source")
        else:
            lines.append(f"the clip after holds {peak:g}x for its first {held:.2f} s of source "
                         f"and slows to {base:g}x")
    return "; ".join(lines)


def ramp_notes(comp: dict) -> list[str]:
    """Human summaries of every ramped base clip (renderer warnings)."""
    notes = []
    for track in comp.get("tracks", []):
        if track.get("kind") != "video":
            continue
        for clip in track.get("clips", []):
            if isinstance(clip, dict) and isinstance(clip.get("speed_ramp"), dict):
                cout = clip.get("out")
                span = (float(cout) - float(clip.get("in", 0.0))
                        if isinstance(cout, (int, float)) else 0.0)
                notes.append(f"'{clip.get('src')}': speed ramp "
                             + describe(clip["speed_ramp"], span=span))
    return notes


def expand_composition(comp: dict, media_info: dict | None = None,
                       n: int | None = None) -> dict:
    """Replace every base-track ``speed_ramp`` clip with its segments.

    Returns the SAME object untouched when nothing is ramped (the common
    case — and what makes the double expansion renderer→compiler a no-op),
    otherwise a deep copy with segments in place.
    """
    track = next((t for t in comp.get("tracks", [])
                  if isinstance(t, dict) and t.get("kind") == "video"), None)
    clips = track.get("clips", []) if track else []
    if not any(isinstance(c, dict) and c.get("speed_ramp") for c in clips):
        return comp
    comp = copy.deepcopy(comp)
    track = next(t for t in comp["tracks"]
                 if isinstance(t, dict) and t.get("kind") == "video")
    expanded: list[dict] = []
    for clip in track.get("clips", []):
        if not (isinstance(clip, dict) and clip.get("speed_ramp")):
            expanded.append(clip)
            continue
        cin = float(clip.get("in", 0.0))
        cout = clip.get("out")
        if cout is None:
            cout = float((media_info or {}).get(clip["src"], {}).get("duration", 0.0))
        expanded.extend(expand_clip(clip, cin, float(cout), n))
    track["clips"] = expanded
    return comp

def validate(clip: dict, kind: str, skind: str, where: str, issues: list,
             eff_slow: float) -> float:
    """The clip's ``speed_ramp`` rules (composition.validate). Returns the
    slowest speed the clip reaches: a ramp's slowest point drives the
    interpolate and judder checks as a constant slow speed does."""
    ramp = clip["speed_ramp"]
    if kind != "video":
        issue(issues, "error", where,
              "speed_ramp applies to base-track clips only")
    elif skind != "media":
        issue(issues, "error", where,
              "speed_ramp needs a media 'src' clip")
    elif (not isinstance(ramp, dict)
          or ({"from", "to"} <= set(ramp)) == ("points" in ramp)):
        issue(issues, "error", where,
              'speed_ramp must be {"from": 1.0, "to": 0.25, "curve": '
              '"linear|ease_in|ease_out"} or {"points": [[0, 1.0], '
              "[1.2, 0.25], [2.0, 1.0]]} (source seconds from the clip's in, "
              "speed), not both — compiled as constant-speed segments")
    else:
        ok = True
        if "points" in ramp:
            ok = _valid_points(ramp["points"], clip, where, issues)
        else:
            for k in ("from", "to"):
                if not in_range(ramp.get(k), 0.1, 4.0):
                    issue(issues, "error", where, f"'{k}' must be 0.1–4.0")
                    ok = False
            if ramp.get("curve", "linear") not in RAMP_CURVES:
                issue(issues, "error", where,
                      f"curve must be one of {RAMP_CURVES}")
        unknown = set(ramp) - ({"points"} if "points" in ramp else {"from", "to", "curve"})
        if unknown:
            issue(issues, "warning", where,
                  f"unknown speed_ramp keys ignored: {sorted(unknown)}")
        if "speed" in clip:
            issue(issues, "error", where,
                  "speed_ramp replaces 'speed' — remove one of the two")
        tr_kfs = (clip.get("transform") or {})
        if isinstance(tr_kfs, dict) and tr_kfs.get("keyframes"):
            issue(issues, "error", where,
                  "speed_ramp cannot combine with transform.keyframes — "
                  "keyframes are clip-local output time and the "
                  "segmentation would restart the motion in every "
                  "segment")
        col_m = clip.get("color")
        if isinstance(col_m, dict) and col_m.get("match") is not None:
            issue(issues, "error", where,
                  "speed_ramp cannot combine with color.match — match "
                  "the shot first (edit_video op match_color), then "
                  "ramp the matched file")
        if ok:
            speeds = ([float(pt[1]) for pt in ramp["points"]] if "points" in ramp
                      else [float(ramp["from"]), float(ramp["to"])])
            lo = min(speeds)
            eff_slow = min(eff_slow, lo)
            if len(set(speeds)) == 1:
                issue(issues, "warning", where,
                      "the ramp keeps one speed — use 'speed'")
            if lo < 0.5 and not clip.get("mute"):
                issue(issues, "warning", where,
                      "ramping below 0.5x — the audio steps through "
                      "tempo changes at each segment; mute the clip and "
                      "lay music over the ramp")
    return eff_slow


def _valid_points(points, clip: dict, where: str, issues: list) -> bool:
    """A ramp's points: two or more [t, speed], t rising from 0 within the
    clip, each speed 0.1–4.0."""
    if (not isinstance(points, list) or len(points) < 2
            or not all(isinstance(pt, (list, tuple)) and len(pt) == 2 for pt in points)):
        issue(issues, "error", where, "points must be two or more [t, speed] pairs")
        return False
    if not all(in_range(pt[0], 0, 86400) and in_range(pt[1], 0.1, 4.0) for pt in points):
        issue(issues, "error", where, "each point is [t ≥ 0 seconds, speed 0.1–4.0]")
        return False
    times = [float(pt[0]) for pt in points]
    if any(b <= a for a, b in zip(times, times[1:])):
        issue(issues, "error", where, "point times must rise")
        return False
    if in_range(clip.get("in", 0), 0, 86400) and in_range(clip.get("out"), 0, 86400):
        span = float(clip["out"]) - float(clip.get("in", 0))
        if times[-1] > span + 1e-6:
            issue(issues, "error", where,
                  f"a point at {times[-1]:g} s is past the clip's {span:g} s "
                  "(t counts source seconds from the clip's in)")
            return False
    return True
