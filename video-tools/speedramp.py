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

from edit.rules import in_range, issue

RAMP_CURVES = ("linear", "ease_in", "ease_out")
SEGMENTS = 6
# A ramp of points gets three segments per stretch between two points,
# within these bounds.
MAX_SEGMENTS = 24

# Segmentation breaks clip-local output-time state: keyframed motion would
# restart per segment, a match ramp would re-run its 0→1 dissolve in every
# slice. Validation rejects these combinations (composition._validate_clip).
_FIRST_ONLY = ("transition_in", "fade_in")
_LAST_ONLY = ("fade_out",)


def _curve(u: float, curve: str) -> float:
    if curve == "ease_in":
        return u * u
    if curve == "ease_out":
        return 1 - (1 - u) * (1 - u)
    return u


def segment_count(ramp: dict) -> int:
    """How many constant-speed segments the ramp compiles to."""
    points = ramp.get("points")
    if not points:
        return SEGMENTS
    return min(MAX_SEGMENTS, max(SEGMENTS, 3 * (len(points) - 1)))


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


def segment_speeds(ramp: dict, n: int | None = None, span: float = 0.0) -> list[float]:
    """Constant speed per segment, sampled at the segment's SOURCE-time
    midpoint on the curve (or on the points, over a clip of ``span``
    seconds). Rounded so graph text and downstream cache keys (mezzanine,
    .trf) stay stable across runs."""
    n = n or segment_count(ramp)
    if ramp.get("points"):
        return [round(_at(ramp["points"], span * (i + 0.5) / n), 4) for i in range(n)]
    lo, hi = float(ramp["from"]), float(ramp["to"])
    curve = ramp.get("curve", "linear")
    return [round(lo + (hi - lo) * _curve((i + 0.5) / n, curve), 4)
            for i in range(n)]


def output_duration(span: float, ramp: dict, n: int | None = None) -> float:
    speeds = segment_speeds(ramp, n, span)
    seg = span / len(speeds)
    return sum(seg / s for s in speeds)


def edge_durations(span: float, ramp: dict, n: int | None = None) -> tuple[float, float]:
    """(first_segment, last_segment) OUTPUT durations — the room a preset
    transition's edge styling actually has on a ramped clip."""
    speeds = segment_speeds(ramp, n, span)
    seg = span / len(speeds)
    return seg / speeds[0], seg / speeds[-1]


def describe(ramp: dict, n: int | None = None) -> str:
    n = n or segment_count(ramp)
    if ramp.get("points"):
        speeds = [float(p[1]) for p in ramp["points"]]
        return (f"{len(speeds)} points from {min(speeds):g}x to {max(speeds):g}x "
                f"({n} constant-speed segments)")
    return (f"{float(ramp['from']):g}x -> {float(ramp['to']):g}x "
            f"({ramp.get('curve', 'linear')}, {n} constant-speed segments)")


def expand_clip(clip: dict, cin: float, cout: float,
                n: int | None = None) -> list[dict]:
    speeds = segment_speeds(clip["speed_ramp"], n, cout - cin)
    n = len(speeds)
    seg = (cout - cin) / n
    out: list[dict] = []
    for i, s in enumerate(speeds):
        c = copy.deepcopy(clip)
        c.pop("speed_ramp", None)
        c["in"] = round(cin + i * seg, 6)
        c["out"] = round(cout if i == n - 1 else cin + (i + 1) * seg, 6)
        c["speed"] = s
        if i > 0:
            for k in _FIRST_ONLY:
                c.pop(k, None)
        if i < n - 1:
            for k in _LAST_ONLY:
                c.pop(k, None)
        c["_ramp"] = {"seg": i, "of": n}
        out.append(c)
    return out


def ramp_notes(comp: dict) -> list[str]:
    """Human summaries of every ramped base clip (renderer warnings)."""
    notes = []
    for track in comp.get("tracks", []):
        if track.get("kind") != "video":
            continue
        for clip in track.get("clips", []):
            if isinstance(clip, dict) and isinstance(clip.get("speed_ramp"), dict):
                notes.append(f"'{clip.get('src')}': speed ramp "
                             + describe(clip["speed_ramp"]))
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
