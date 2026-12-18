"""What a built scene is checked for, and the pictures drawn from its
numbers here rather than by the page: the top-down witness map, the pose
pass and the contact sheet.

The checks are warnings: a render still runs. They catch what a person
would see first in a blockout: the subject lost or tiny in the frame, the
camera inside an object, an object floating or two sunk into each other, a
figure of an odd height, several camera moves fused in one shot or a move
too fast for a video generator to follow, and a reference outside what most
generators take.
"""

import io
import math

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from motion_engine import camera as cam_mod
from motion_engine import models as models_mod

# What most video generators take for a reference clip, and the shots they
# make: a reference is the length of its shot. The agent reads the connected
# generator's own limits.
REF_SECONDS = (1.8, 30.2)
SHOT_SECONDS = (4.0, 30.0)
REF_FPS = (24.0, 60.0)
REF_SIDE = (300, 6000)
REF_RATIO = (0.4, 2.5)
# A video generator follows a slow move: past these the reference warns.
FAST_TURN_DEG_S = 45.0
FAST_DOLLY_SHARE_S = 0.6
# A truck or a pedestal: the camera's own move, as a share of its distance
# to what it looks at, each second.
FAST_SLIDE_SHARE_S = 0.6
# A shot's moves, each measured as a turn in radians or a share of the
# camera's distance: towards the subject, around or across it, up or down,
# and the lens. One move may carry a second, smaller one (an arc that comes
# a little closer); three moves, or two large ones, are fused. A generator
# follows a fused move (a push, a turn and a rise at once, measured on a
# draft): the warning is about how the shot reads.
MOVE_SEEN = 0.15
MOVE_LARGE = 0.5
SAMPLES = 12
# Past this many triangles a 1080p frame takes most of a second on the
# tool's CPU (measured: 338 thousand at 0.5 s).
HEAVY_TRIANGLES = 600_000


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _sampled(frames: int, count: int = SAMPLES) -> list[int]:
    if frames <= count:
        return list(range(frames))
    return sorted({round(k * (frames - 1) / (count - 1)) for k in range(count)})


def checks(built) -> list[str]:
    scene = built.scene
    w, h = scene["size"]
    fps = scene["fps"]
    notes: list[str] = []
    seen: set[str] = set()

    def note(key: str, text: str) -> None:
        if key not in seen:
            seen.add(key)
            notes.append(text)

    for n in _sampled(built.frames):
        cam = built.camera[n]
        t = n / fps
        shot = scene["camera"][cam["shot"]] if "shot" in cam else scene["camera"][0]
        target = shot.get("target")
        boxes = built.boxes(n)
        corners = built.world_box(target, n) if isinstance(target, str) else np.zeros((0, 3))
        if len(corners):
            xy, depth = cam_mod.project(cam, corners, w, h)
            inside = (xy[:, 0] >= 0) & (xy[:, 0] <= w) & (xy[:, 1] >= 0) & (xy[:, 1] <= h) & (depth > 0)
            if not inside.any():
                note(f"lost:{target}", f"At {t:.1f} s the camera does not see '{target}', its target.")
            else:
                ys = xy[depth > 0][:, 1]
                share = (ys.max() - ys.min()) / h if ys.size else 0.0
                if share < 0.05:
                    note(f"small:{target}", f"At {t:.1f} s '{target}' fills {share:.0%} of the frame's height: "
                                            "bring the camera closer, or use a longer lens.")
                if n == built.frames - 1 and not inside.all():
                    note(f"cut:{target}", f"At the end '{target}' is cut by the frame's edge: move the last "
                                          "keyframes back, or the camera out.")
        eye = np.array(cam["eye"])
        for oid, corners in boxes.items():
            lo, hi = corners.min(axis=0), corners.max(axis=0)
            if (eye > lo).all() and (eye < hi).all() and built.by_id[oid]["kind"] != "plane":
                note(f"inside:{oid}", f"At {t:.1f} s the camera is inside '{oid}'.")
    _placement(built, note)
    _people(built, note)
    _sizes(built, note)
    _labels(built, note)
    tris = sum(int(f.get("tris", 0)) for f in built.measured.values())
    if tris > HEAVY_TRIANGLES:
        note("heavy", f"The scene has {tris:,} triangles: about {0.5 * tris / 338_000:.1f} s a frame at 1080p. "
                      "Decimate the models (in Blender, or a .glb with fewer triangles) for a faster render.")
    if scene["style"] == "reference":
        _reference(built, note)
    return notes


def _labels(built, note) -> None:
    """A label whose dot leaves the frame. One that lies on another is the
    page's to say: it places them (``validate_scene``)."""
    w, h = built.scene["size"]
    for k, label in enumerate(built.labels):
        for n, pin in enumerate(label["pins"]):
            if pin is None:
                continue
            x, y = pin[0], pin[1]
            if not (0 <= x <= w and 0 <= y <= h):
                note(f"label-out:{k}", f"At {n / built.fps:.1f} s the label \"{label['text']}\" is pinned outside "
                                       "the frame: frame its part, or start the label later.")
                break


def _placement(built, note) -> None:
    boxes = built.boxes(0)
    top = [o for o in built.scene["objects"] if o["parent"] is None and o["kind"] != "group" and o["id"] in boxes]
    span = {o["id"]: (boxes[o["id"]].min(axis=0), boxes[o["id"]].max(axis=0)) for o in top}
    for obj in top:
        lo, hi = span[obj["id"]]
        if obj["kind"] == "plane" or lo[1] <= 0.01 + 0.02 * (hi[1] - lo[1]):
            continue
        under = [o for o, (l2, h2) in span.items() if o != obj["id"] and abs(h2[1] - lo[1]) < 0.02 + 0.05 * (hi[1] - lo[1])
                 and l2[0] < hi[0] and h2[0] > lo[0] and l2[2] < hi[2] and h2[2] > lo[2]]
        if not under:
            note(f"floats:{obj['id']}", f"'{obj['id']}' floats {lo[1]:.2f} m above the floor at the start.")
    # A person's box holds the seat under it: people are checked by their
    # bodies (_people).
    ids = [o["id"] for o in top if o["kind"] not in ("plane", "mannequin")]
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            (la, ha), (lb, hb) = span[a], span[b]
            overlap = np.clip(np.minimum(ha, hb) - np.maximum(la, lb), 0, None)
            vol = float(np.prod(overlap))
            small = min(float(np.prod(ha - la)), float(np.prod(hb - lb)))
            if small > 0 and vol > 0.2 * small:
                note(f"overlap:{a}:{b}", f"'{a}' and '{b}' sink into each other at the start.")


def _people(built, note) -> None:
    """A person inside an object or inside another person, at every key's
    time and every half second. The middle of the body is checked (the
    trunk, the head and the thighs) against where the page measured each
    object solid: legs under a table and arms on it are a person at a
    table, a trunk through its top is not, and hips resting on a seat sit
    on it."""
    if not built.joints:
        return
    frames = _body_frames(built)
    bodies = {oid: {n: _body(built, oid, n) for n in frames} for oid in built.joints}
    solids = {oid: _Solid(built.measured[oid]["solid"]) for oid in built.order
              if "solid" in built.measured.get(oid, {}) and built.by_id[oid]["kind"] not in ("group", "mannequin")
              and not (built.by_id[oid]["kind"] == "model" and built.offsets.get(oid))}
    for person, at_frame in bodies.items():
        seat_of: dict[int, str | None] = {}
        for oid, shape in solids.items():
            depth = {n: _inside(shape, built.world[oid][n], at_frame[n]) for n in frames if _shown(built, oid, n)}
            hit = [n for n, k in depth.items() if k]
            if not hit:
                continue
            for n in hit:
                if n not in seat_of:
                    seat_of[n] = _seat(built, solids, at_frame[n], n)
            # The seat it takes in any of those frames moves with it.
            seat = next((seat_of[n] for n in reversed(hit) if seat_of[n] not in (None, oid)), None)
            # The move is found where the body goes in, where it is deepest
            # in, and where it is last in.
            worst = {hit[0], max(hit, key=depth.get), hit[-1]}
            move = max((_move_out(shape, built.world[oid][n], at_frame[n], lift=seat is None) for n in worst),
                       key=lambda f: f[0])
            note(f"inside:{person}:{oid}", f"{_when(hit, built.fps)} '{person}' is inside '{oid}': "
                                           f"{_move_said(person, seat, oid, move)}.")
    people = list(bodies)
    for i, a in enumerate(people):
        for b in people[i + 1:]:
            hit, apart = [], 0.0
            for n in frames:
                gap = _overlap(bodies[a][n], bodies[b][n])
                if gap > 0:
                    hit.append(n)
                    apart = max(apart, gap)
            if hit:
                note(f"inside:{a}:{b}", f"{_when(hit, built.fps)} '{a}' and '{b}' are inside each other: move them "
                                        f"{_metres(apart)} apart.")


# How far into a solid a point of the body must be to count, up or down
# and to each side: hips that rest on a seat sit on it, hips sunk into it do
# not, and a thigh that grazes a chair's back as its person turns to sit
# does not count.
SINK = 0.015
SIDE = 0.03
# How thick the body is around its middle, in shares of the height: the
# trunk and the thighs (the head is models.HEAD_RADIUS). The check looks
# half that far around the trunk and the head, and a move clears all of it.
TRUNK, THIGH = 0.085, 0.05
# Two people are inside each other when their middles come closer than
# this share of their two thicknesses.
CLOSE = 0.6
# A seat is under the hips, at most this share of the height below them.
SEAT = 0.1


def _body_frames(built) -> list[int]:
    """The frames the people are checked at: every key's time, where each
    path starts and ends, and every half second."""
    scene = built.scene
    times = {k * 0.5 for k in range(int(scene["duration"] / 0.5) + 1)}
    for a in scene["animate"]:
        times.update(float(t) for t, _ in a["keys"])
    for obj in scene["objects"]:
        if obj.get("path"):
            times.update((obj["path"]["from"], obj["path"]["to"]))
    return sorted({min(built.frames - 1, max(0, round(t * built.fps))) for t in times})


def _body(built, oid: str, n: int) -> dict:
    """A person's middle at frame ``n``, in the world: points 1 cm apart
    along the trunk and the thighs and the head's centre, each with how
    thick the body is there, and whether the check looks around it."""
    frame = built.joints[oid]["frames"][n]
    height = built.joints[oid]["height"]
    j = models_mod.joint_points(height, frame["q"], frame["drop"])
    m = built.world[oid][n]
    grow = float(np.mean(np.linalg.norm(m[:3, :3], axis=0)))
    pts, radius, around = [], [], []
    for a, b, r, look in (("hips", "chest", TRUNK, True), ("chest", "neck", TRUNK, True),
                          ("hip_l", "knee_l", THIGH, False), ("hip_r", "knee_r", THIGH, False)):
        k = max(2, int(np.linalg.norm(j[b] - j[a]) * grow / 0.01) + 1)
        for u in np.linspace(0.0, 1.0, k):
            pts.append(j[a] + (j[b] - j[a]) * u)
            radius.append(r * height * grow)
            around.append(look)
    pts.append(j["head_centre"])
    radius.append(models_mod.HEAD_RADIUS * height * grow)
    around.append(True)
    world = np.array(pts) @ m[:3, :3].T + m[:3, 3]
    return {"pts": world, "r": np.array(radius), "around": np.array(around), "hips": world[0],
            "height": height * grow}


def _shown(built, oid: str, n: int) -> bool:
    """Whether an object shows at frame ``n``: one faded out or scaled to
    nothing holds no one."""
    if abs(np.linalg.det(built.world[oid][n][:3, :3])) < 1e-12:
        return False
    node = oid
    while node is not None:
        if built.local[node]["o"][n] < 0.1:
            return False
        node = built.by_id[node]["parent"]
    return True


class _Solid:
    """Where the page measured an object solid, in its own frame: columns
    across its floor plan, each with the heights it is solid between."""

    def __init__(self, facts: dict):
        self.x0, self.z0 = facts["from"]
        self.sx, self.sz = facts["cell"]
        self.nx, self.nz = facts["count"]
        deep = max([len(s) // 2 for s in facts["spans"]] + [1])
        self.spans = np.full((self.nx * self.nz, deep, 2), np.nan)
        for k, s in enumerate(facts["spans"]):
            if s:
                self.spans[k, :len(s) // 2] = np.array(s, float).reshape(-1, 2)

    def holds(self, pts: np.ndarray, sink: float, side: float = 0.0) -> np.ndarray:
        """Which points (in the object's frame) are inside it, ``sink`` or
        more from its top and bottom and ``side`` or more from its sides."""
        out = self._held(pts, sink)
        for dx, dz in ((side, 0.0), (-side, 0.0), (0.0, side), (0.0, -side)) if side > 0 else ():
            out &= self._held(pts + np.array([dx, 0.0, dz]), sink)
        return out

    def _held(self, pts: np.ndarray, sink: float) -> np.ndarray:
        i = np.floor((pts[:, 0] - self.x0) / self.sx).astype(int)
        j = np.floor((pts[:, 2] - self.z0) / self.sz).astype(int)
        ok = (i >= 0) & (i < self.nx) & (j >= 0) & (j < self.nz)
        out = np.zeros(len(pts), bool)
        if not ok.any():
            return out
        spans = self.spans[i[ok] * self.nz + j[ok]]
        lo, hi = spans[..., 0], spans[..., 1]
        edge = np.minimum(sink, (hi - lo) / 4)
        y = pts[ok, 1][:, None]
        with np.errstate(invalid="ignore"):
            out[ok] = ((y > lo + edge) & (y < hi - edge)).any(axis=1)
        return out


_RING = np.array([[math.cos(a), 0.0, math.sin(a)] for a in np.linspace(0, 2 * math.pi, 8, endpoint=False)])


def _probes(body: dict, share: float, shift=np.zeros(3)) -> np.ndarray:
    """The body's middle and, around the trunk and the head, eight points
    ``share`` of its thickness out to the sides."""
    pts = body["pts"] + shift
    ring = pts[body["around"]][:, None, :] + share * body["r"][body["around"]][:, None, None] * _RING[None]
    return np.vstack([pts, ring.reshape(-1, 3)])


def _local(m: np.ndarray, pts: np.ndarray) -> tuple[np.ndarray, float]:
    """World points in an object's own frame, and how many of its units a
    metre is upright."""
    inv = np.linalg.inv(m)
    return pts @ inv[:3, :3].T + inv[:3, 3], 1.0 / max(float(np.linalg.norm(m[:3, 1])), 1e-9)


def _inside(shape: _Solid, m: np.ndarray, body: dict) -> int:
    """How many of the body's points are inside the object."""
    pts, unit = _local(m, _probes(body, 0.5))
    return int(shape.holds(pts, SINK * unit, SIDE * unit).sum())


# The ways a person may move out of an object: along the floor's axes
# first, then the diagonals between them; and up, a little, out of a seat.
_WAYS = [np.array([math.cos(a), 0.0, math.sin(a)]) for a in np.radians([0, 180, 90, 270, 45, 135, 225, 315])]


def _move_out(shape: _Solid, m: np.ndarray, body: dict, lift: bool) -> tuple[float, np.ndarray]:
    """The shortest move that takes the whole body clear of the object:
    ``(metres, direction)``, or ``(inf, 0)`` when none within the object's
    size does. ``lift``: a person with no other seat may also be raised a
    little out of this one."""
    unit = _local(m, np.zeros((1, 3)))[1]
    reach = float(np.hypot(shape.nx * shape.sx, shape.nz * shape.sz)) / unit + 2 * float(body["r"].max()) + 0.5
    pts = np.vstack([_probes(body, 0.5), _probes(body, 1.0)])
    best = (math.inf, np.zeros(3))
    for way in [np.array([0.0, 1.0, 0.0])] * lift + _WAYS:
        top = min(SEAT * body["height"] if way[1] else reach, best[0] - 1e-9)
        steps = np.arange(0.05, top, 0.05)
        if not len(steps):
            continue
        moved = (pts[None] + steps[:, None, None] * way).reshape(-1, 3)
        local, unit = _local(m, moved)
        free = ~shape.holds(local, SINK * unit, SIDE * unit).reshape(len(steps), -1).any(axis=1)
        if free.any():
            best = (float(steps[free.argmax()]), way)
    return best


def _seat(built, solids: dict, body: dict, n: int) -> str | None:
    """The object a person sits on: the nearest one solid under the hips,
    at most SEAT of the height down."""
    found, near = None, math.inf
    down = np.linspace(0.0, SEAT * body["height"], 12)
    line = body["hips"][None] - down[:, None] * np.array([0.0, 1.0, 0.0])
    for oid, shape in solids.items():
        if not _shown(built, oid, n):
            continue
        local, _ = _local(built.world[oid][n], line)
        held = shape.holds(local, 0.0)
        if held.any() and down[held.argmax()] < near:
            found, near = oid, float(down[held.argmax()])
    return found


def _overlap(a: dict, b: dict) -> float:
    """How far two people must move apart, when their middles come closer
    than CLOSE of their thicknesses; 0 when they do not."""
    d = np.linalg.norm(a["pts"][:, None, :] - b["pts"][None, :, :], axis=2)
    both = a["r"][:, None] + b["r"][None, :]
    if not (d < CLOSE * both).any():
        return 0.0
    return float((both - d).max())


def _metres(value: float) -> str:
    """A distance to move, up to the next 5 cm."""
    return f"{math.ceil(value / 0.05 - 1e-9) * 0.05:.2f} m"


def _when(hit: list[int], fps: float) -> str:
    first, last = hit[0] / fps, hit[-1] / fps
    return f"At {first:.1f} s" if len(hit) == 1 else f"From {first:.1f} to {last:.1f} s"


def _move_said(person: str, seat: str | None, oid: str, move: tuple[float, np.ndarray]) -> str:
    who = f"'{person}' and '{seat}', its seat," if seat else f"'{person}'"
    far, way = move
    if not math.isfinite(far):
        return f"move {who} out of it"
    if way[1]:
        return f"raise {who} {_metres(far)}, or make '{oid}' lower"
    if abs(way[2]) < 0.1:
        where = f"along {'+' if way[0] > 0 else '-'}x"
    elif abs(way[0]) < 0.1:
        where = f"along {'+' if way[2] > 0 else '-'}z"
    else:
        where = f"along x {way[0]:+.2f}, z {way[2]:+.2f}"
    return f"move {who} {_metres(far)} {where}, or move '{oid}' the other way"


def _sizes(built, note) -> None:
    for obj in built.scene["objects"]:
        if obj["kind"] == "mannequin" and not 0.9 <= obj["height"] <= 2.3:
            note(f"height:{obj['id']}", f"'{obj['id']}' is {obj['height']:.2f} m tall: a grown person is 1.5 to "
                                        "2 m, a child 0.9 to 1.5.")
        if obj["kind"] == "model":
            size = built.size(obj["id"])
            big = float(size.max())
            if big > 200 or big < 0.001:
                note(f"units:{obj['id']}", f"'{obj['id']}' is {big:g} m across: check its units or give it a fit.")


def _reference(built, note) -> None:
    scene = built.scene
    w, h = scene["size"]
    if scene["labels"]:
        note("labels", "A reference carries no text: its labels are drawn in the beauty pass only.")
    if any(o["look"].get("name") not in ("clay", None) for o in scene["objects"] if o["kind"] != "group"):
        note("look", "A reference reads best in clay: textures and shine come back from the generator as CG.")
    if len(scene["camera"]) > 1:
        note("shots", "The reference has several shots: name each shot in the prompt, in order, with its seconds "
                      "and its move (the list of shots), so the generator cuts where the reference cuts.")
    duration, fps = scene["duration"], scene["fps"]
    if not REF_SECONDS[0] <= duration <= REF_SECONDS[1]:
        note("seconds", f"Most generators take a reference clip of about {REF_SECONDS[0]:g} to "
                        f"{REF_SECONDS[1]:g} seconds: check the generator's own limits.")
    elif duration < SHOT_SECONDS[0]:
        note("short", f"The clip is {duration:g} s, and most generators make shots of {SHOT_SECONDS[0]:g} s or "
                      "more: a reference is as long as its shot.")
    elif abs(duration - round(duration)) > 1e-6:
        note("whole", f"The clip is {duration:g} s: a generator's shot is whole seconds, and some count a "
                      "reference's seconds rounded up, so a whole number of seconds wastes nothing.")
    if not REF_FPS[0] <= fps <= REF_FPS[1]:
        note("fps", "Most generators take a reference clip of 24 to 60 frames a second.")
    if not (REF_SIDE[0] <= min(w, h) and max(w, h) <= REF_SIDE[1] and REF_RATIO[0] <= w / h <= REF_RATIO[1]):
        note("frame", "Most generators take a reference clip 300 to 6000 pixels a side, 0.4 to 2.5 wide for its "
                      "height: check the generator's own limits.")
    for k, shot in enumerate(scene["camera"]):
        moves = _moves(built, k)
        seen = [name for name, size in moves.items() if size >= MOVE_SEEN]
        if len(seen) >= 3 or sum(size >= MOVE_LARGE for size in moves.values()) >= 2:
            note(f"fused:{k}", f"{_shot_name(scene, k)} makes {_said(seen)} at once. A generator follows it, "
                               "but one move a shot reads as filmed: split it into shots with hard cuts, one move "
                               "each, or keep one move and make the others small.")
    cams = built.camera
    for n in range(1, len(cams)):
        if cams[n]["cut"]:
            continue
        a = np.array(cams[n - 1]["look"]) - np.array(cams[n - 1]["eye"])
        b = np.array(cams[n]["look"]) - np.array(cams[n]["eye"])
        cos = float(np.dot(a, b) / ((np.linalg.norm(a) * np.linalg.norm(b)) or 1))
        turn = math.degrees(math.acos(max(-1.0, min(1.0, cos)))) * scene["fps"]
        da, db = float(np.linalg.norm(a)), float(np.linalg.norm(b))
        dolly = abs(db - da) / (da or 1) * scene["fps"]
        slide = float(np.linalg.norm(np.array(cams[n]["eye"]) - np.array(cams[n - 1]["eye"]))) / (da or 1) * \
            scene["fps"]
        if turn > FAST_TURN_DEG_S or dolly > FAST_DOLLY_SHARE_S or slide > FAST_SLIDE_SHARE_S:
            note("fast", f"At {n / fps:.1f} s the camera moves fast: a generator follows a slow, eased move "
                         "better. Slow it, or make the fast part a cut (a whip between two shots is the edit's "
                         "transition).")
            break


# The moves a shot can make, in the order they are named.
MOVES = ("a push or a pull", "a turn or a slide", "a rise or a fall", "a zoom")


def _moves(built, k: int) -> dict[str, float]:
    """How far shot ``k``'s camera goes in each of ``MOVES``: a push as the
    log of its distance to what it looks at, a turn or a slide and a rise
    as the larger of the turn of its view and its travel over that distance
    (across its first frame, or up), and a zoom as the log of its lens. Each
    is the range over the shot, so a seeded shake adds next to nothing and
    a move there and back counts once."""
    frames = [c for c in built.camera if c["shot"] == k]
    if len(frames) < 2:
        return dict.fromkeys(MOVES, 0.0)
    eye = np.array([c["eye"] for c in frames])
    look = np.array([c["look"] for c in frames])
    view = look - eye
    dist = np.linalg.norm(view, axis=1)
    right, _, _ = cam_mod.basis(eye[0], look[0])
    away = (eye - eye[0]) / max(float(dist[0]), 1e-9)
    heading = np.unwrap(np.arctan2(view[:, 0], view[:, 2]))
    pitch = np.arcsin(np.clip(view[:, 1] / np.maximum(dist, 1e-9), -1.0, 1.0))
    lens = np.log([c["mm"] for c in frames])

    def span(values) -> float:
        return float(np.max(values) - np.min(values))
    moved = dict(zip(MOVES, (span(np.log(np.maximum(dist, 1e-9))), max(span(heading), span(away @ right)),
                             max(span(pitch), span(away[:, 1])), span(lens))))
    if built.scene["camera"][k]["rig"] == "dolly_zoom":
        moved["a zoom"] = 0.0
    return moved


def _shot_name(scene, k: int) -> str:
    shot = scene["camera"][k]
    if len(scene["camera"]) == 1:
        return "The shot"
    return f"Shot {k + 1} ({shot['from']:g} to {shot['to']:g} s)"


def _said(names: list[str]) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else (names[0] if names else "no move")


def shot_lines(built) -> list[str]:
    """The shots of a scene, one line each: its number, its seconds, its rig
    and what it looks at. The beat list a prompt names in order."""
    lines = []
    for k, shot in enumerate(built.scene["camera"]):
        target = shot["target"]
        on = f"'{target}'" if isinstance(target, str) else ("a path" if target is None else
                                                             "[" + ", ".join(f"{v:g}" for v in target) + "]")
        lines.append(f"{k + 1}. {shot['from']:g} to {shot['to']:g} s: {shot['rig']} on {on}")
    return lines


# ------------------------------------------------------------- pictures

ACCENT = (255, 122, 26)


def witness(built, n: int, width: int, height: int) -> Image.Image:
    """The scene from above at frame ``n``: each object's footprint, the
    camera's whole path, and the camera with its view at this frame."""
    img = Image.new("RGB", (width, height), (22, 24, 28))
    g = ImageDraw.Draw(img)
    boxes_now = built.boxes(n)
    path = np.array([c["eye"] for c in built.camera])
    pts = [path[:, [0, 2]]]
    for corners in built.boxes(0).values():
        pts.append(corners[:, [0, 2]])
    allp = np.vstack(pts)
    lo, hi = allp.min(axis=0), allp.max(axis=0)
    span = max(float((hi - lo).max()), 0.05) * 1.2
    centre = (lo + hi) / 2
    scale = min(width, height) / span

    def to_px(x, z):
        return (width / 2 + (x - centre[0]) * scale, height / 2 + (z - centre[1]) * scale)

    step = 10 ** math.floor(math.log10(span / 2))
    k0 = math.floor((centre[0] - span) / step)
    for k in range(k0, k0 + int(2 * span / step) + 2):
        x = width / 2 + (k * step - centre[0]) * scale
        g.line([(x, 0), (x, height)], fill=(36, 39, 45))
    k0 = math.floor((centre[1] - span) / step)
    for k in range(k0, k0 + int(2 * span / step) + 2):
        y = height / 2 + (k * step - centre[1]) * scale
        g.line([(0, y), (width, y)], fill=(36, 39, 45))
    font = _font(max(10, min(width, height) // 30))
    names: dict[str, list[np.ndarray]] = {}
    for oid, corners in boxes_now.items():
        foot = corners[:, [0, 2]]
        (x0, z0), (x1, z1) = foot.min(axis=0), foot.max(axis=0)
        g.rectangle([to_px(x0, z0), to_px(x1, z1)], fill=(78, 82, 90), outline=(150, 154, 162))
        top = oid
        while built.by_id[top]["parent"] is not None:
            top = built.by_id[top]["parent"]
        names.setdefault(top, []).append(foot)
    for oid, feet in names.items():
        foot = np.vstack(feet)
        x0, z0 = foot.min(axis=0)
        a = to_px(x0, z0)
        g.text((a[0] + 3, a[1] + 2), oid, fill=(210, 212, 216), font=font)
    g.line([to_px(x, z) for x, z in path[:, [0, 2]]], fill=ACCENT, width=max(1, height // 180))
    cam = built.camera[n]
    eye = np.array(cam["eye"])
    look = np.array(cam["look"])
    ex, ey = to_px(eye[0], eye[2])
    view = look - eye
    reach = float(np.linalg.norm(view[[0, 2]])) or 1.0
    heading = math.atan2(view[0], view[2])
    half = math.radians(cam["vfov"]) / 2 * built.scene["size"][0] / built.scene["size"][1]
    for side in (-1, 1):
        ang = heading + side * half
        g.line([(ex, ey), to_px(eye[0] + math.sin(ang) * reach, eye[2] + math.cos(ang) * reach)],
               fill=(235, 235, 235), width=1)
    r = max(3, height // 70)
    g.ellipse([ex - r, ey - r, ex + r, ey + r], fill=(255, 255, 255))
    lx, ly = to_px(look[0], look[2])
    g.ellipse([lx - r / 2, ly - r / 2, lx + r / 2, ly + r / 2], outline=ACCENT, width=2)
    return img


# OpenPose's 18 body points, its limbs (1-based pairs) and their colours.
COCO = ("nose", "neck", "shoulder_r", "elbow_r", "wrist_r", "shoulder_l", "elbow_l", "wrist_l", "hip_r", "knee_r",
        "ankle_r", "hip_l", "knee_l", "ankle_l", "eye_r", "eye_l", "ear_r", "ear_l")
LIMBS = ((2, 3), (2, 6), (3, 4), (4, 5), (6, 7), (7, 8), (2, 9), (9, 10), (10, 11), (2, 12), (12, 13), (13, 14),
         (2, 1), (1, 15), (15, 17), (1, 16), (16, 18))
COLOURS = ((255, 0, 0), (255, 85, 0), (255, 170, 0), (255, 255, 0), (170, 255, 0), (85, 255, 0), (0, 255, 0),
           (0, 255, 85), (0, 255, 170), (0, 255, 255), (0, 170, 255), (0, 85, 255), (0, 0, 255), (85, 0, 255),
           (170, 0, 255), (255, 0, 255), (255, 0, 170), (255, 0, 85))


def pose_points(built, oid: str, n: int) -> dict[str, np.ndarray]:
    """A mannequin's OpenPose points in the world at frame ``n``."""
    frame = built.joints[oid]["frames"][n]
    height = built.joints[oid]["height"]
    local = models_mod.joint_points(height, frame["q"], frame["drop"])
    m = built.world[oid][n]
    out = {}
    for name in (*COCO, "head_centre"):
        out[name] = (m[:3, :3] @ local[name]) + m[:3, 3]
    return out


# The face's points, drawn as OpenPose draws them: only those that face the
# camera. A pose model reads a missing face as a back.
_FACE = ("nose", "eye_r", "eye_l", "ear_r", "ear_l")


def _seen(pts: dict, eye: np.ndarray) -> set[str]:
    """The face's points a camera at ``eye`` sees: the nose and the eyes
    when the face turns towards it, each ear when its side does."""
    centre = pts["head_centre"]
    to_cam = eye - centre
    seen = set()
    if np.dot(pts["nose"] - centre, to_cam) > 0:
        seen.update({"nose", "eye_r", "eye_l"})
    for ear in ("ear_r", "ear_l"):
        if np.dot(pts[ear] - centre, to_cam) > 0:
            seen.add(ear)
    return seen


def pose_frame(built, n: int) -> Image.Image:
    """The pose pass at frame ``n``: every mannequin's skeleton in
    OpenPose's colours on black."""
    w, h = built.scene["size"]
    img = Image.new("RGB", (w, h), (0, 0, 0))
    g = ImageDraw.Draw(img)
    cam = built.camera[n]
    width = max(2, round(h / 160))
    eye = np.array(cam["eye"])
    for oid in built.joints:
        pts = pose_points(built, oid, n)
        seen = _seen(pts, eye)
        xy, depth = cam_mod.project(cam, np.array([pts[k] for k in COCO]), w, h)
        depth = np.array([d if name not in _FACE or name in seen else -1.0 for name, d in zip(COCO, depth)])
        for (a, b), colour in zip(LIMBS, COLOURS):
            if depth[a - 1] > 0 and depth[b - 1] > 0:
                g.line([tuple(xy[a - 1]), tuple(xy[b - 1])], fill=tuple(int(c * 0.6) for c in colour), width=width)
        r = width + 1
        for k, colour in enumerate(COLOURS):
            if depth[k] > 0:
                x, y = xy[k]
                g.ellipse([x - r, y - r, x + r, y + r], fill=colour)
    return img


def sheet(stills: list[tuple[float, bytes]], built, tile_w: int) -> bytes:
    """The contact sheet: the stills at their times and the witness map at
    the middle of the clip, as ``analyze_video``'s and ``sample_frames``'
    grids are made."""
    from analysis import _grid

    w, h = built.scene["size"]
    tile_h = max(1, round(tile_w * h / w))
    cells = [(f"{t:.2f} s", Image.open(io.BytesIO(png)).convert("RGB")) for t, png in stills]
    cells.append(("the camera from above", witness(built, built.frames // 2, tile_w, tile_h)))
    return _grid(cells, columns=4, cell_width=tile_w)
