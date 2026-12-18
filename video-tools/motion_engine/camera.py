"""The camera of a 3D scene: moves tied to a subject, a seeded shake, the
lens in millimetres, and the numbers of every frame.

A shot names a rig and a target (an object, or a point), and the camera's
state at its start and its end, relative to the target's centre:
``distance`` in metres, ``azimuth`` in degrees (0 in front of the target,
on its +z side, 90 on its +x side), ``elevation`` in degrees above the
centre, or ``height`` in metres above it (then ``distance`` is along the
ground), ``aim`` (where the camera looks, from the centre), ``mm`` (the
lens), ``truck`` and ``pedestal`` (metres sideways and up), ``pan`` and
``tilt`` (degrees the view turns from the target), ``roll``. Every number
moves from start to end with the shot's ease. A rig says which numbers may
move, so a shot makes one move unless its rig is ``free``.

The lens is in millimetres on a 36 mm sensor along the frame's longer side,
as Blender's default camera: a 35 mm shot frames the same in both.
"""

import math
from collections.abc import Callable

import numpy as np

from motion_engine import timeline

SENSOR_MM = 36.0
LENS_MM = (8.0, 300.0)

# What each rig moves. ``free`` moves anything; the rest one thing each.
RIGS: dict[str, frozenset[str]] = {
    "static": frozenset(),
    "dolly": frozenset({"distance"}),
    "push": frozenset({"distance"}),
    "pull": frozenset({"distance"}),
    "truck": frozenset({"truck"}),
    "pedestal": frozenset({"pedestal"}),
    "crane": frozenset({"elevation", "height"}),
    "pan": frozenset({"pan"}),
    "tilt": frozenset({"tilt"}),
    "orbit": frozenset({"azimuth"}),
    # A gimbal arc: around the subject, rising or coming closer as it goes.
    "arc": frozenset({"azimuth", "elevation", "height", "distance"}),
    "zoom": frozenset({"mm"}),
    "dolly_zoom": frozenset({"distance"}),
    "follow": frozenset(),
    "path": frozenset(),
    "keys": frozenset(),
    "free": frozenset({"distance", "azimuth", "elevation", "height", "aim", "mm", "truck", "pedestal",
                       "pan", "tilt", "roll"}),
}
PARAMS = ("distance", "azimuth", "elevation", "height", "aim", "mm", "truck", "pedestal", "pan", "tilt",
          "roll")
DEFAULTS = {"azimuth": 0.0, "elevation": 12.0, "aim": [0.0, 0.0, 0.0], "mm": 35.0, "truck": 0.0,
            "pedestal": 0.0, "pan": 0.0, "tilt": 0.0, "roll": 0.0}

# Shake: degrees of turn, metres of sway, and how often it moves. An impact
# is a burst at the shot's ``at`` second that dies away in ``decay`` seconds.
SHAKES = {
    "handheld": {"rot": 0.6, "pos": 0.012, "hz": 1.2},
    "shoulder": {"rot": 0.35, "pos": 0.008, "hz": 0.9},
    "vehicle": {"rot": 0.25, "pos": 0.02, "hz": 3.5},
    "impact": {"rot": 1.6, "pos": 0.03, "hz": 9.0, "decay": 0.6},
}
# A subject that ``distance: "auto"`` frames fills this share of the frame:
# a reference leaves the video model room, a product fills it.
AUTO_FILL = {"reference": 0.6, "showcase": 0.76}
# No corner of a product it frames is past this share of the frame.
AUTO_HOLD = 0.92

Vec = np.ndarray


def vfov_deg(mm: float, aspect: float) -> float:
    """The vertical field of view of a lens on the 36 mm sensor, which lies
    along the frame's longer side."""
    film_h = SENSOR_MM / aspect if aspect >= 1 else SENSOR_MM
    return math.degrees(2 * math.atan(0.5 * film_h / mm))


_num = timeline.num


def point(value, where: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{where}: a point is [x, y, z] in metres")
    return [_num(v, where) for v in value]


def _state(raw, where: str, faults: list[str]) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        faults.append(f"{where}: an object of camera numbers is expected")
        return {}
    out = {}
    for key, value in raw.items():
        try:
            if key not in PARAMS:
                raise ValueError(f"{where}: the camera has no '{key}'. It takes: {', '.join(PARAMS)}")
            if key == "aim":
                out[key] = point(value, f"{where}.aim")
            elif key == "distance" and value == "auto":
                out[key] = "auto"
            elif key == "distance":
                out[key] = _num(value, f"{where}.distance", 0.01, 5000)
            elif key == "mm":
                out[key] = _num(value, f"{where}.mm", *LENS_MM)
            elif key == "elevation":
                out[key] = _num(value, f"{where}.elevation", -89.0, 89.0)
            else:
                out[key] = _num(value, f"{where}.{key}")
        except ValueError as exc:
            faults.append(str(exc))
    return out


def normalize(raw, duration: float, objects: set[str], where: str = "camera") -> list[dict]:
    """The scene's camera as a list of shots that cover the clip, each
    checked. ``objects`` are the ids a shot may target. Every fault of every
    shot is one line of the ValueError."""
    if raw is None:
        raise ValueError(f"{where}: a scene needs a camera")
    shots_raw = raw.get("shots") if isinstance(raw, dict) and "shots" in raw else [raw]
    if not isinstance(shots_raw, list) or not shots_raw:
        raise ValueError(f"{where}.shots: a list of shots is expected")
    faults: list[str] = []
    shots = []
    for i, shot in enumerate(shots_raw):
        w = f"{where}.shots[{i}]" if len(shots_raw) > 1 else where
        if not isinstance(shot, dict):
            faults.append(f"{w}: a shot is an object")
            continue
        out = _shot(shot, i, w, duration, objects, shots, faults)
        if out is not None:
            shots.append(out)
    if not faults:
        for i, shot in enumerate(shots):
            nxt = shots[i + 1]["from"] if i + 1 < len(shots) else duration
            end = shot["to"] if shot["to"] is not None else nxt
            try:
                shot["to"] = _num(end, f"{shot['where']}.to", shot["from"], duration)
            except ValueError as exc:
                faults.append(str(exc))
            if i + 1 < len(shots) and shots[i + 1]["from"] < shot["from"]:
                faults.append(f"{shots[i + 1]['where']}.from: the shots are in order of time")
        if shots and shots[0]["from"] > 0:
            faults.append(f"{shots[0]['where']}.from: the first shot starts at 0")
    if faults:
        raise ValueError("\n".join(faults))
    return shots


def _shot(shot: dict, i: int, w: str, duration: float, objects: set[str], before: list[dict],
          faults: list[str]) -> dict | None:
    """One shot checked, each of its faults added to ``faults``. None when
    it has one."""
    count = len(faults)

    def grab(fn, *args, default=None):
        try:
            return fn(*args)
        except ValueError as exc:
            faults.extend(str(exc).splitlines())
            return default

    rig = shot.get("rig", "static")
    if rig not in RIGS:
        faults.append(f"{w}.rig: no rig '{rig}'. The rigs: {', '.join(RIGS)}")
        rig = "free"
    start = _state(shot.get("start"), f"{w}.start", faults)
    end = _state(shot.get("end"), f"{w}.end", faults)
    moved = {k for k in end if end[k] != start.get(k, DEFAULTS.get(k))}
    if rig == "dolly_zoom":
        moved.discard("mm")
    extra = moved - RIGS[rig]
    if extra:
        faults.append(
            f"{w}: the '{rig}' rig moves {', '.join(sorted(RIGS[rig])) or 'nothing'}, and the shot also "
            f"moves {', '.join(sorted(extra))}. One move a shot reads best: split it into shots, or use "
            "the 'free' rig to combine them.")
    if (("elevation" in start and "height" in end) or ("height" in start and "elevation" in end)
            or (("height" in start) != ("height" in end) and "height" in end)):
        faults.append(f"{w}: say the camera's height the same way at both ends: elevation (degrees) or "
                      "height (metres)")
    target = shot.get("target")
    if rig not in ("path", "keys") or target is not None:
        if isinstance(target, str):
            if target not in objects:
                faults.append(f"{w}.target: no object '{target}'")
        elif target is not None:
            target = grab(point, target, f"{w}.target")
            if "auto" in (start.get("distance"), end.get("distance")):
                faults.append(f"{w}: \"auto\" frames an object, and this shot's target is a point: give the "
                              "distance in metres")
        else:
            faults.append(f"{w}.target: name the object the camera looks at, or a point [x, y, z]")
    if rig not in ("path", "keys") and "distance" not in start:
        faults.append(f"{w}.start.distance: say how far the camera is from the target, in metres "
                      "(or \"auto\" to frame it)")
    out = {"rig": rig, "target": target, "start": start, "end": end,
           "ease": shot.get("ease", "inOutSine"), "where": w}
    grab(timeline.ease, out["ease"], f"{w}.ease")
    start_t = shot.get("from", 0.0 if i == 0 else before[-1]["to"] if before else None)
    if start_t is None:
        faults.append(f"{w}.from: say when the shot starts, or give the shot before it a 'to'")
        start_t = 0.0
    out["from"] = grab(_num, start_t, f"{w}.from", 0, duration, default=0.0)
    out["to"] = shot.get("to")
    if rig == "follow":
        out["lag"] = grab(_num, shot.get("lag", 0.4), f"{w}.lag", 0, 5, default=0.4)
    if rig == "path":
        points = shot.get("points")
        if not isinstance(points, list) or len(points) < 2:
            faults.append(f"{w}.points: a path is two or more points [x, y, z] the camera passes")
        else:
            out["points"] = [grab(point, p, f"{w}.points[{k}]", default=[0.0, 0.0, 0.0])
                             for k, p in enumerate(points)]
    if rig == "keys":
        keys = shot.get("keys")
        if not isinstance(keys, list) or len(keys) < 2 or not all(isinstance(k, dict) for k in keys):
            faults.append(f"{w}.keys: two or more keys {{t, eye, look, mm}}")
        else:
            out["keys"] = [{"t": grab(_num, k.get("t"), f"{w}.keys[{n}].t", 0, duration, default=0.0),
                            "eye": grab(point, k.get("eye"), f"{w}.keys[{n}].eye", default=[0.0, 0.0, 0.0]),
                            "look": grab(point, k.get("look"), f"{w}.keys[{n}].look", default=[0.0, 0.0, 0.0]),
                            "mm": grab(_num, k.get("mm", 35.0), f"{w}.keys[{n}].mm", *LENS_MM, default=35.0),
                            "roll": grab(_num, k.get("roll", 0.0), f"{w}.keys[{n}].roll", default=0.0)}
                           for n, k in enumerate(keys)]
    shake = shot.get("shake")
    if shake is not None:
        if isinstance(shake, str):
            shake = {"preset": shake}
        if not isinstance(shake, dict) or shake.get("preset", "handheld") not in SHAKES:
            faults.append(f"{w}.shake: a preset of {', '.join(SHAKES)}, with amount and seed")
        else:
            out["shake"] = {"preset": shake.get("preset", "handheld"),
                            "amount": grab(_num, shake.get("amount", 1.0), f"{w}.shake.amount", 0, 10,
                                           default=1.0),
                            "seed": int(grab(_num, shake.get("seed", 1), f"{w}.shake.seed", default=1)),
                            "at": grab(_num, shake.get("at", out["from"]), f"{w}.shake.at", 0, duration,
                                       default=0.0)}
    return out if len(faults) == count else None


def _rotate(v: Vec, axis: Vec, deg: float) -> Vec:
    """``v`` turned ``deg`` degrees about ``axis`` (Rodrigues)."""
    a = math.radians(deg)
    k = axis / (np.linalg.norm(axis) or 1.0)
    return v * math.cos(a) + np.cross(k, v) * math.sin(a) + k * np.dot(k, v) * (1 - math.cos(a))


_UP = np.array([0.0, 1.0, 0.0])


def basis(eye: Vec, look: Vec, roll: float = 0.0) -> tuple[Vec, Vec, Vec]:
    """``(right, up, back)`` of a camera at ``eye`` looking at ``look``, as
    three.js builds it with ``lookAt``: back points away from the view."""
    back = eye - look
    n = np.linalg.norm(back)
    back = back / n if n > 1e-12 else np.array([0.0, 0.0, 1.0])
    up_ref = _UP if abs(back[1]) < 0.9999 else np.array([0.0, 0.0, -1.0])
    right = np.cross(up_ref, back)
    right /= np.linalg.norm(right)
    up = np.cross(back, right)
    if roll:
        right = _rotate(right, back, -roll)
        up = _rotate(up, back, -roll)
    return right, up, back


def _anchor(shot: dict, anchor: Callable[[str, int], Vec], frame: int) -> Vec:
    target = shot["target"]
    if isinstance(target, str):
        return anchor(target, frame)
    return np.array(target if target is not None else [0.0, 0.0, 0.0])


def _auto_distance(size: Vec, mm: float, aspect: float, fill: float) -> float:
    """The distance at which a subject of ``size`` (its bounding box)
    fills the share ``fill`` of the frame's height or width, whichever is
    tighter."""
    half_v = math.tan(math.radians(vfov_deg(mm, aspect)) / 2)
    half_h = half_v * aspect
    radius_side = 0.5 * float(max(size[0], size[2]))
    need_v = (0.5 * float(size[1]) / fill) / half_v
    need_h = (radius_side / fill) / half_h
    return max(need_v, need_h) + radius_side


def _held(points: Vec, distance: float, mm: float, aspect: float, views: list[tuple]) -> float:
    """``distance``, or the least one past it at which every point (from the
    target's centre) is within ``AUTO_HOLD`` of the frame in each view: an
    azimuth, and an elevation or a height (then the distance is along the
    ground). A turned box is wider than its sides, one seen from above is
    taller, and the near side of both is larger."""
    half_v = math.tan(math.radians(vfov_deg(mm, aspect)) / 2)
    half_h = half_v * aspect
    for azimuth, elevation, height in views:
        for _ in range(24):
            el = math.radians(elevation) if height is None else math.atan2(height, distance)
            az = math.radians(azimuth)
            back = np.array([math.sin(az) * math.cos(el), math.sin(el), math.cos(az) * math.cos(el)])
            right, up, back = basis(back, np.zeros(3))
            aside = np.maximum(np.abs(points @ right) / half_h, np.abs(points @ up) / half_v)
            need = float((points @ back + aside / AUTO_HOLD).max())
            if height is None:
                distance = max(distance, need)
                break
            # Farther along the ground also looks down less: step until it fits.
            if math.hypot(distance, height) >= need:
                break
            distance = max(distance * 1.02, math.sqrt(max(0.0, need * need - height * height)))
    return distance


def _placed(shot: dict, aspect: float, size, fill: float, corners) -> dict:
    """The shot with its "auto" distances in metres, each end with its own
    lens: the two ends are then numbers like any other. With ``corners``
    (``track``) neither cuts the subject anywhere on the shot's turn."""
    ends = {"start": dict(shot.get("start") or {}), "end": dict(shot.get("end") or {})}
    if "auto" not in (ends["start"].get("distance"), ends["end"].get("distance")):
        return shot

    def at(key, share):
        a = ends["start"].get(key, DEFAULTS.get(key))
        b = ends["end"].get(key, a)
        return None if a is None else timeline.lerp(a, b, share)
    views = [(at("azimuth", k / 12), at("elevation", k / 12), at("height", k / 12)) for k in range(13)]
    mm0 = ends["start"].get("mm", DEFAULTS["mm"])
    for side, lens in (("start", mm0), ("end", ends["end"].get("mm", mm0))):
        if ends[side].get("distance") == "auto":
            far = _auto_distance(size(shot["target"]), lens, aspect, fill)
            ends[side]["distance"] = far if corners is None else _held(corners(shot["target"]), far, lens, aspect, views)
    return {**shot, **ends}


def track(shots: list[dict], frames: int, fps: float, aspect: float,
          anchor: Callable[[str, int], Vec], size: Callable[[str], Vec], stop=None,
          fill: float = AUTO_FILL["reference"], corners: Callable[[str], Vec] | None = None) -> list[dict]:
    """The camera of every frame: ``eye``, ``look`` and ``up`` in world
    metres, the lens ``mm`` and its vertical field of view ``vfov``, and
    ``cut`` on the first frame of each shot. ``anchor(id, frame)`` is an
    object's centre at a frame and ``size(id)`` its bounding box, of which
    an ``"auto"`` distance fills the share ``fill``; with ``corners(id)``,
    all of its corners over the clip from its centre, no corner is cut.
    ``stop`` (a ``shared.Stop``) is checked as it goes."""
    out = []
    shots = [_placed(shot, aspect, size, fill, corners) for shot in shots]
    ends = _ends(shots, frames, fps)
    lagged: dict[int, tuple[int, Vec]] = {}
    for n in range(frames):
        if stop is not None and n % 64 == 0:
            stop.check()
        t = n / fps
        index = max(i for i, s in enumerate(shots) if s["from"] <= t + 1e-9)
        shot = shots[index]
        cut = n == 0 or (index > 0 and round(shot["from"] * fps) == n)
        centre = _lagged(shot, anchor, n, fps, lagged, index) if shot["rig"] == "follow" else None
        eye, look, mm, roll = _shot_at(shot, ends[index], t, n, anchor, centre)
        if "shake" in shot:
            eye, look, roll = _shaken(shot["shake"], t, eye, look, roll)
        right, up, back = basis(eye, look, roll)
        out.append({"eye": eye.tolist(), "look": look.tolist(), "up": up.tolist(), "mm": mm,
                    "vfov": vfov_deg(mm, aspect), "roll": roll, "cut": cut, "shot": index})
    return out


def _ends(shots: list[dict], frames: int, fps: float) -> list[float]:
    """When each shot's move ends. A move that runs to a cut or to the end
    of the clip ends on the shot's last frame, one frame before the cut, so
    the frames show where it arrives."""
    out = []
    for i, shot in enumerate(shots):
        boundary = shots[i + 1]["from"] if i + 1 < len(shots) else frames / fps
        out.append(max(shot["from"], boundary - 1 / fps) if shot["to"] >= boundary - 1e-6 else shot["to"])
    return out


def _shot_at(shot: dict, end: float, t: float, frame: int, anchor, centre=None):
    fn = timeline.ease(shot["ease"], shot["where"])
    u = timeline.progress(t, shot["from"], end, fn)
    rig = shot["rig"]
    if rig == "keys":
        keys = shot["keys"]
        eye = np.array(timeline.at([(k["t"], k["eye"]) for k in keys], t, fn))
        look = np.array(timeline.at([(k["t"], k["look"]) for k in keys], t, fn))
        mm = timeline.at([(k["t"], k["mm"]) for k in keys], t, fn)
        roll = timeline.at([(k["t"], k["roll"]) for k in keys], t, fn)
        return eye, look, mm, roll
    ends = {"start": shot["start"], "end": shot["end"]}
    mm0 = ends["start"].get("mm", DEFAULTS["mm"])
    state = {}
    for key in PARAMS:
        a = ends["start"].get(key, DEFAULTS.get(key))
        b = ends["end"].get(key, a)
        state[key] = a if a is None else timeline.lerp(a, b, u)
    if centre is None:
        centre = _anchor(shot, anchor, frame)
    if rig == "dolly_zoom":
        state["mm"] = mm0 * state["distance"] / ends["start"]["distance"]
    look = centre + np.array(state["aim"])
    if rig == "path":
        eye = _spline(shot["points"], u)
    else:
        az = math.radians(state["azimuth"])
        d = state["distance"]
        if state.get("height") is not None:
            offset = np.array([d * math.sin(az), state["height"], d * math.cos(az)])
        else:
            el = math.radians(state["elevation"])
            offset = d * np.array([math.sin(az) * math.cos(el), math.sin(el), math.cos(az) * math.cos(el)])
        eye = centre + offset
    right, _, _ = basis(eye, look)
    shift = right * state["truck"] + _UP * state["pedestal"]
    eye, look = eye + shift, look + shift
    if state["pan"] or state["tilt"]:
        view = look - eye
        view = _rotate(view, _UP, -state["pan"])
        side = np.cross(view, _UP)
        if np.linalg.norm(side) > 1e-9:
            view = _rotate(view, side, state["tilt"])
        look = eye + view
    return eye, look, float(state["mm"]), float(state["roll"])


def _lagged(shot: dict, anchor, frame: int, fps: float, cache: dict, index: int) -> Vec:
    """The target's centre followed with a lag: each frame closes the gap
    by a share set by ``lag`` seconds, from the shot's first frame. The
    frames come in order, so each is one step from the one before
    (``cache`` holds the shot's last)."""
    if shot["lag"] <= 0:
        return anchor(shot["target"], frame)
    first = int(round(shot["from"] * fps))
    last, pos = cache.get(index, (first, anchor(shot["target"], first)))
    if last > frame:
        last, pos = first, anchor(shot["target"], first)
    k = 1.0 - math.exp(-1.0 / (shot["lag"] * fps))
    for n in range(last + 1, frame + 1):
        pos = pos + (anchor(shot["target"], n) - pos) * k
    cache[index] = (frame, pos)
    return pos


def _spline(points: list[list[float]], u: float) -> Vec:
    """A point at the share ``u`` of the length of a Catmull-Rom curve
    through ``points``."""
    pts = [np.array(p) for p in points]
    ext = [pts[0] * 2 - pts[1], *pts, pts[-1] * 2 - pts[-2]]
    samples = []
    for i in range(1, len(ext) - 2):
        p0, p1, p2, p3 = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]
        for s in range(32):
            x = s / 32
            samples.append(0.5 * ((2 * p1) + (-p0 + p2) * x + (2 * p0 - 5 * p1 + 4 * p2 - p3) * x * x
                                  + (-p0 + 3 * p1 - 3 * p2 + p3) * x ** 3))
    samples.append(pts[-1])
    lengths = [0.0]
    for a, b in zip(samples, samples[1:]):
        lengths.append(lengths[-1] + float(np.linalg.norm(b - a)))
    goal = u * lengths[-1]
    for i in range(1, len(lengths)):
        if lengths[i] >= goal:
            span = lengths[i] - lengths[i - 1]
            k = (goal - lengths[i - 1]) / span if span > 0 else 0.0
            return samples[i - 1] + (samples[i] - samples[i - 1]) * k
    return samples[-1]


def _shaken(shake: dict, t: float, eye: Vec, look: Vec, roll: float):
    preset = SHAKES[shake["preset"]]
    amount = shake["amount"]
    if "decay" in preset:
        since = t - shake["at"]
        amount *= math.exp(-since / preset["decay"]) if since >= 0 else 0.0
    if not amount:
        return eye, look, roll
    seed, hz = shake["seed"], preset["hz"]
    yaw, pitch, turn = (timeline.Noise(seed, c, hz)(t) * preset["rot"] * amount for c in range(3))
    sway = np.array([timeline.Noise(seed, 3 + c, hz)(t) for c in range(3)]) * preset["pos"] * amount
    view = look - eye
    view = _rotate(view, _UP, yaw)
    side = np.cross(view, _UP)
    if np.linalg.norm(side) > 1e-9:
        view = _rotate(view, side, pitch)
    return eye + sway, eye + sway + view, roll + turn * 0.5


def view_matrix(cam: dict) -> Vec:
    """World to camera, 4x4, in the OpenGL sense three.js uses: the camera
    looks down its -z."""
    eye = np.array(cam["eye"])
    right, up, back = basis(eye, np.array(cam["look"]), cam.get("roll", 0.0))
    m = np.eye(4)
    m[0, :3], m[1, :3], m[2, :3] = right, up, back
    m[:3, 3] = -m[:3, :3] @ eye
    return m


def project(cam: dict, points: Vec, width: int, height: int) -> tuple[Vec, Vec]:
    """Pixels ``(x, y)`` of world points in a frame of ``width`` by
    ``height``, and each point's distance in front of the camera (negative
    behind it)."""
    pts = np.atleast_2d(points)
    view = view_matrix(cam)
    cam_pts = (view[:3, :3] @ pts.T).T + view[:3, 3]
    depth = -cam_pts[:, 2]
    f = 0.5 * height / math.tan(math.radians(cam["vfov"]) / 2)
    safe = np.where(np.abs(depth) < 1e-9, 1e-9, depth)
    x = width / 2 + f * cam_pts[:, 0] / safe
    y = height / 2 - f * cam_pts[:, 1] / safe
    return np.stack([x, y], axis=1), depth


def camera_file(track_: list[dict], width: int, height: int, fps: float) -> dict:
    """The camera of every frame for other tools: the lens, the intrinsics
    in pixels, and world to camera as a 3x4 in the OpenCV sense (x right,
    y down, z forward), in metres."""
    flip = np.diag([1.0, -1.0, -1.0])
    frames = []
    for n, cam in enumerate(track_):
        f = 0.5 * height / math.tan(math.radians(cam["vfov"]) / 2)
        view = view_matrix(cam)
        rot = flip @ view[:3, :3]
        trans = flip @ view[:3, 3]
        frames.append({
            "frame": n, "t": round(n / fps, 6), "mm": round(cam["mm"], 4),
            "fx": round(f, 4), "fy": round(f, 4), "cx": width / 2 - 0.5, "cy": height / 2 - 0.5,
            "eye": [round(v, 6) for v in cam["eye"]], "look": [round(v, 6) for v in cam["look"]],
            "world_to_camera": [[round(float(v), 8) for v in [*rot[r], trans[r]]] for r in range(3)],
        })
    return {"width": width, "height": height, "fps": fps, "sensor_mm": SENSOR_MM,
            "sensor_fit": "the longer side", "units": "metres, y up",
            "world_to_camera": "OpenCV: x right, y down, z forward", "frames": frames}
