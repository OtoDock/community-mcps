"""The 3D scene: a declarative JSON in metres, checked, and turned into the
numbers of every frame.

A scene names its objects (primitives, the mannequin, model files of the
session, named assets of the tool's archive, groups of them), their
keyframes, an exploded view, labels pinned to parts, and its camera. One
mechanism serves two styles (``materials.STYLES``): a **reference** is a
plain blockout an AI video model follows for the camera and the layout, a
**showcase** a detailed scene for explainers and product reels.

The flow: ``normalize`` checks the scene and fills its defaults. The page
then loads every object once and measures it (``kit/vt-scene.js``): its real
size after its fit, and the parts of a model file. ``frames`` turns the
scene and those measures into every frame's numbers: each object's place,
turn, size, opacity and material, each part's offset, the mannequins'
joints, the camera, the labels' pins on the picture. The page draws them
and computes nothing that moves.

Object ``at`` is ``[x, z]`` on the ground or ``[x, y, z]``: an object's
origin is the centre of its base, so ``at: [0, 0]`` stands it on the floor
at the middle. ``rotation`` is ``[x, y, z]`` in degrees, turned about y
first (the yaw), then x, then z.
"""

import math
import re

import numpy as np

from motion_engine import camera as cam_mod
from motion_engine import materials as mat_mod
from motion_engine import models as models_mod
from motion_engine import timeline

MAX_DURATION = 120.0
MAX_FPS = 60
MAX_DIM = 4096
MAX_OBJECTS = 200
DEFAULT_SIZE = {"reference": [1280, 720], "showcase": [1920, 1080]}
DEFAULT_FPS = {"reference": 24, "showcase": 30}

PRIMITIVES = {
    # kind: (the size it takes, what the numbers are)
    "box": (3, "[width, height, depth]"),
    "rounded_box": (3, "[width, height, depth]"),
    "sphere": (1, "[diameter]"),
    "cylinder": (2, "[diameter, height]"),
    "cone": (2, "[diameter, height]"),
    "capsule": (2, "[diameter, height]"),
    "torus": (2, "[diameter, thickness]"),
    "plane": (2, "[width, depth]"),
}
KINDS = (*PRIMITIVES, "model", "group", "mannequin")
PROPS = ("position", "position.x", "position.y", "position.z", "rotation", "rotation.x", "rotation.y",
         "rotation.z", "scale", "opacity", "material", "pose")
PASSES = ("beauty", "clay", "depth", "normal", "id", "pose", "camera_path")
# Passes the page draws; the other two are drawn here from the same numbers.
PAGE_PASSES = ("beauty", "clay", "depth", "normal", "id")
MAX_FILES = 6

_ID = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")


class _Quiet(ValueError):
    """An element that names an object with a fault of its own: left out,
    with no fault of its own."""


class SceneError(ValueError):
    """Every fault of a scene, one a line."""

    def __init__(self, faults: list[str]):
        super().__init__("\n".join(faults))
        self.faults = faults


_num = timeline.num


def _vec(value, n: int, where: str, low=None, high=None) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != n:
        raise ValueError(f"{where}: {n} numbers are expected, got {value!r}")
    return [_num(v, f"{where}[{i}]", low, high) for i, v in enumerate(value)]


def _at(value, where: str) -> list[float]:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        x, z = _vec(value, 2, where)
        return [x, 0.0, z]
    return _vec(value, 3, where)


def _rotation(obj: dict, where: str) -> list[float]:
    """``[x, y, z]`` in degrees. One number, or ``yaw``, is the turn about
    y alone."""
    value = obj.get("rotation")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [0.0, _num(value, f"{where}.rotation"), 0.0]
    if "rotation" in obj:
        return _vec(value, 3, f"{where}.rotation")
    if "yaw" in obj:
        return [0.0, _num(obj["yaw"], f"{where}.yaw"), 0.0]
    return [0.0, 0.0, 0.0]


def _scale(value, where: str) -> list[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        s = _num(value, where, 0.0, 1000.0)
        return [s, s, s]
    return _vec(value, 3, where, 0.0, 1000.0)


def normalize(raw: dict, style: str | None = None) -> dict:
    """The scene checked and complete. Every fault found is raised at once
    (``SceneError``)."""
    if not isinstance(raw, dict):
        raise SceneError(["the scene is a JSON object"])
    faults: list[str] = []

    def attempt(fn, *args):
        try:
            return fn(*args)
        except _Quiet:
            return None
        except ValueError as exc:
            faults.extend(str(exc).splitlines())
            return None

    style = style or raw.get("style", "reference")
    if style not in mat_mod.STYLES:
        raise SceneError([f"style: '{style}' is not a style. The styles: {', '.join(mat_mod.STYLES)}"])
    scene: dict = {"style": style}
    size = attempt(_vec, raw.get("size", DEFAULT_SIZE[style]), 2, "size", 16, MAX_DIM)
    if size and (int(size[0]) % 2 or int(size[1]) % 2 or size != [int(v) for v in size]):
        faults.append("size: whole, even numbers of pixels")
    scene["size"] = [int(v) for v in size] if size else DEFAULT_SIZE[style]
    scene["fps"] = attempt(_num, raw.get("fps", DEFAULT_FPS[style]), "fps", 1, MAX_FPS) or 24.0
    scene["duration"] = attempt(_num, raw.get("duration"), "duration", 0.2, MAX_DURATION) or 1.0
    scene["frames"] = max(1, int(round(scene["duration"] * scene["fps"])))
    light_name = raw.get("light", mat_mod.STYLE_LIGHT[style])
    scene["light"] = attempt(mat_mod.light, light_name, "light") or mat_mod.light("clay", "light")
    scene["hdri"] = raw.get("hdri", mat_mod.DEFAULT_HDRI if scene["light"].get("env") == "hdri" else None)
    if scene["hdri"] is not None and not (isinstance(scene["hdri"], str) and _ID.match(scene["hdri"].replace(".", "_"))):
        faults.append("hdri: the name of an HDRI of the archive, such as studio_small_09")
        scene["hdri"] = None
    world = dict(mat_mod.WORLDS[style])
    if "background" in raw:
        world["background"] = attempt(mat_mod.colour, raw["background"], "background") or world["background"]
        # A studio floor is its backdrop's colour where a person gave one.
        if world["floor"]["kind"] == "studio":
            world["floor"] = dict(world["floor"], color=mat_mod.floor_under(world["background"],
                                                                            world["floor"]["color"]))
    floor = raw.get("floor", True)
    if floor is False:
        world["floor"] = None
    elif isinstance(floor, dict):
        merged = dict(world["floor"])
        for key, value in floor.items():
            if key in ("color", "color2"):
                merged[key] = attempt(mat_mod.colour, value, f"floor.{key}") or merged.get(key)
            elif key == "kind" and value in ("checker", "studio", "plain"):
                merged[key] = value
            elif key in ("size", "tile", "fade"):
                merged[key] = attempt(_num, value, f"floor.{key}", 0, 1000)
            else:
                faults.append(f"floor.{key}: a floor takes kind (checker, studio, plain), color, color2, "
                              "size, tile and fade")
        world["floor"] = merged
    elif floor is not True:
        faults.append("floor: true, false, or an object of its settings")
    scene["world"] = world
    if "brand" in raw:
        faults.append("brand: a scene's labels take the brand the templates take, the workspace's brand.json "
                      "or the call's brand file, so a scene holds none")

    objects_raw = raw.get("objects")
    if not isinstance(objects_raw, list) or not objects_raw:
        faults.append("objects: a scene needs a list of objects")
        objects_raw = []
    if len(objects_raw) > MAX_OBJECTS:
        faults.append(f"objects: {len(objects_raw)} objects, and a scene holds {MAX_OBJECTS} at most")
        objects_raw = objects_raw[:MAX_OBJECTS]
    objects: list[dict] = []
    seen: set[str] = set()
    # An object with a fault is left out, its id kept: what names it is not
    # told the object is missing.
    faulty: set[str] = set()
    for i, obj in enumerate(objects_raw):
        result, oid = _object(obj, i, style, faults)
        if oid is not None and oid in seen | faulty:
            faults.append(f"objects[{i}].id: '{oid}' is used twice")
            continue
        if result is None:
            if oid is not None:
                faulty.add(oid)
            continue
        seen.add(oid)
        objects.append(result)
    by_id = {o["id"]: o for o in objects}
    for obj in objects:
        parent = obj["parent"]
        if parent in faulty:
            obj["parent"] = None
        elif parent is not None and parent not in by_id:
            faults.append(f"{obj['where']}.parent: no object '{parent}'")
            obj["parent"] = None
        elif parent is not None and by_id[parent]["kind"] != "group":
            faults.append(f"{obj['where']}.parent: '{parent}' is a {by_id[parent]['kind']}; only a group holds "
                          "objects")
            obj["parent"] = None
    for obj in objects:
        seen_chain, node = set(), obj
        while node["parent"] is not None:
            if node["id"] in seen_chain:
                faults.append(f"{obj['where']}.parent: the groups hold each other in a ring")
                obj["parent"] = None
                break
            seen_chain.add(node["id"])
            node = by_id[node["parent"]]
    _facing(objects, by_id, faults, faulty)
    _clay_colours(objects, style)
    scene["objects"] = objects

    anims = raw.get("animate") or []
    if not isinstance(anims, list):
        faults.append("animate: a list of keyframed properties")
        anims = []
    scene["animate"] = [a for a in (attempt(_anim, a, i, by_id, faulty) for i, a in enumerate(anims)) if a]
    explodes = raw.get("explode") or []
    if isinstance(explodes, dict):
        explodes = [explodes]
    scene["explode"] = [e for e in (attempt(_explode, e, i, by_id, scene["duration"], faulty)
                                    for i, e in enumerate(explodes)) if e]
    labels = raw.get("labels") or []
    scene["labels"] = [lb for lb in (attempt(_label, lb, i, by_id, scene["duration"], faulty)
                                     for i, lb in enumerate(labels)) if lb]
    shots = attempt(cam_mod.normalize, raw.get("camera"), scene["duration"], set(by_id) | faulty)
    scene["camera"] = shots or []
    if faults:
        raise SceneError(faults)
    return scene


def _object(obj, i: int, style: str, faults: list[str]) -> tuple[dict | None, str | None]:
    """An object checked, each of its faults added to ``faults``: ``(the
    object, its id)``, the object None when it has a fault, so whatever
    names its id is not told the object is missing."""
    where = f"objects[{i}]"
    if not isinstance(obj, dict):
        faults.append(f"{where}: an object is a JSON object")
        return None, None
    oid = obj.get("id")
    if not isinstance(oid, str) or not _ID.match(oid):
        faults.append(f"{where}.id: a short name of letters, digits, - and _")
        return None, None
    where = f"objects[{i}] '{oid}'"
    count = len(faults)

    def grab(fn, *args, default=None):
        try:
            return fn(*args)
        except ValueError as exc:
            faults.extend(str(exc).splitlines())
            return default

    kind = obj.get("kind")
    if kind not in KINDS:
        faults.append(f"{where}.kind: one of {', '.join(KINDS)}")
        return None, oid
    out = {"id": oid, "kind": kind, "where": where, "parent": obj.get("parent"),
           "at": grab(_at, obj.get("at", [0, 0]), f"{where}.at", default=[0.0, 0.0, 0.0]),
           "rotation": grab(_rotation, obj, where, default=[0.0, 0.0, 0.0]),
           "scale": grab(_scale, obj.get("scale", 1), f"{where}.scale", default=[1.0, 1.0, 1.0]),
           "opacity": grab(_num, obj.get("opacity", 1.0), f"{where}.opacity", 0, 1, default=1.0),
           "hero": bool(obj.get("hero", False)), "facing": obj.get("facing")}
    if out["facing"] is not None and not isinstance(out["facing"], str):
        faults.append(f"{where}.facing: the id of the object it turns to")
    fmt = None
    if kind in PRIMITIVES:
        count_, words = PRIMITIVES[kind]
        size = obj.get("size")
        if count_ == 1 and isinstance(size, (int, float)):
            size = [size]
        out["size"] = grab(_vec, size, count_, f"{where}.size {words}", 0.0001, 1000, default=[1.0] * count_)
        if kind == "rounded_box":
            out["radius"] = grab(_num, obj.get("radius", min(out["size"]) * 0.12), f"{where}.radius", 0,
                                 min(out["size"]) / 2, default=0.0)
    elif kind == "model":
        has_src, has_asset = "src" in obj, "asset" in obj
        if has_src == has_asset:
            faults.append(f"{where}: a model has a src (a file of the session) or an asset (a name of the "
                          "archive)")
        if has_src:
            out["src"] = obj["src"]
            suffix = str(obj["src"]).lower().rsplit(".", 1)[-1]
            fmt = models_mod.FORMATS.get("." + suffix, "glb")
        else:
            out["asset"] = str(obj.get("asset"))
            fmt = "glb"
        out["format"] = fmt
        units = obj.get("units", models_mod.DEFAULT_UNITS[fmt])
        if units not in models_mod.UNITS:
            faults.append(f"{where}.units: one of {', '.join(models_mod.UNITS)}")
        out["units"] = units
        up = obj.get("up", models_mod.DEFAULT_UP[fmt])
        if up not in ("y", "z"):
            faults.append(f"{where}.up: y or z, the axis that points up in the file")
        out["up"] = up
        out["fit"] = grab(_fit, obj.get("fit"), where)
        out["place"] = obj.get("place", "base")
        if out["place"] not in ("base", "file"):
            faults.append(f"{where}.place: base (the model stands at its at) or file (it keeps the place the "
                          "file gives it, for the parts of one assembly)")
        parts = obj.get("parts") or {}
        if not isinstance(parts, dict):
            faults.append(f"{where}.parts: an object of part names, each with its material")
            parts = {}
        out["parts"] = {str(name): grab(_look, spec or {}, f"{where}.parts.{name}", style, None,
                                        default={"name": "clay"})
                        for name, spec in parts.items()}
    elif kind == "group":
        out["fit"] = grab(_fit, obj.get("fit"), where)
    elif kind == "mannequin":
        out["height"] = grab(_num, obj.get("height", 1.75), f"{where}.height", *models_mod.HEIGHT_RANGE,
                             default=1.75)
        pose = obj.get("pose", "stand")
        if pose not in models_mod.ACTIONS:
            grab(models_mod.pose_angles, pose)
        out["pose"] = pose
        action = obj.get("action")
        if action is not None and action not in models_mod.ACTIONS:
            faults.append(f"{where}.action: one of {', '.join(models_mod.ACTIONS)}")
        out["action"] = action
    if "path" in obj:
        out["path"] = grab(_path, obj["path"], where)
    # A showcase keeps a model file's own materials; a reference is clay.
    default_mat = "own" if fmt and style == "showcase" and models_mod.OWN_MATERIALS[fmt] else None
    out["look"] = grab(_look, obj, where, style, default_mat, default={"name": "clay"})
    return (out if len(faults) == count else None), oid


def _fit(value, where: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or len(value) != 1:
        raise ValueError(f"{where}.fit: one size in metres, such as {{\"height\": 0.12}}: height, width, "
                         "length or max")
    (key, size), = value.items()
    if key not in ("height", "width", "length", "max"):
        raise ValueError(f"{where}.fit: height, width, length or max")
    return {key: _num(size, f"{where}.fit.{key}", 0.0001, 10000)}


def _look(spec: dict, where: str, style: str, default: str | None) -> dict:
    """An object's material: a preset (``own`` keeps a model file's), its
    colour, and ``finish`` overrides of the preset's numbers."""
    name = spec.get("material", default or mat_mod.STYLE_MATERIAL[style])
    overrides = dict(spec.get("finish") or {})
    if "color" in spec:
        overrides["color"] = spec["color"]
    if name == "own":
        if overrides:
            raise ValueError(f"{where}: a model keeps its own material, or takes a preset with a colour")
        return {"name": "own"}
    return mat_mod.material(name, overrides, f"{where}.material")


def _path(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where}.path: {{points, from, to}}")
    points = value.get("points")
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError(f"{where}.path.points: two or more points [x, z] or [x, y, z]")
    pts = [_at(p, f"{where}.path.points[{k}]") for k, p in enumerate(points)]
    start = _num(value.get("from", 0.0), f"{where}.path.from", 0)
    end = _num(value.get("to", start + 1.0), f"{where}.path.to", start)
    ease = value.get("ease", "linear")
    timeline.ease(ease, f"{where}.path.ease")
    return {"points": pts, "from": start, "to": end, "ease": ease, "face": bool(value.get("face", True))}


def _facing(objects: list[dict], by_id: dict, faults: list[str], faulty: set[str]) -> None:
    for obj in objects:
        if obj["facing"] is None:
            continue
        other = by_id.get(obj["facing"])
        if other is None and obj["facing"] in faulty:
            continue
        if other is None:
            faults.append(f"{obj['where']}.facing: no object '{obj['facing']}'")
            continue
        dx, dz = other["at"][0] - obj["at"][0], other["at"][2] - obj["at"][2]
        if dx or dz:
            obj["rotation"][1] = math.degrees(math.atan2(dx, dz))


def _clay_colours(objects: list[dict], style: str) -> None:
    """The flat colour of each object in a clay look: a figure or a hero
    object gets a colour of its own, the set stays grey."""
    k = 0
    for obj in objects:
        own = obj.get("look", {}).get("color") if style == "reference" else None
        if obj["kind"] == "mannequin" or obj["hero"]:
            obj["clay"] = own if own and own != mat_mod.MATERIALS["clay"]["color"] else \
                mat_mod.REFERENCE_COLOURS[k % len(mat_mod.REFERENCE_COLOURS)]
            k += 1
        else:
            obj["clay"] = own or mat_mod.MATERIALS["clay"]["color"]


def _anim(raw, i: int, by_id: dict, faulty: set[str]) -> dict | None:
    where = f"animate[{i}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: {{target, prop, keys, ease}}")
    target = raw.get("target")
    if target in faulty:
        return None
    if target not in by_id:
        raise ValueError(f"{where}.target: no object '{target}'")
    prop = raw.get("prop")
    if prop not in PROPS:
        raise ValueError(f"{where}.prop: one of {', '.join(PROPS)}")
    keys = raw.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ValueError(f"{where}.keys: a list of [time, value]")
    out_keys = []
    for k, pair in enumerate(keys):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(f"{where}.keys[{k}]: [time, value]")
        t = _num(pair[0], f"{where}.keys[{k}][0]", 0)
        value = pair[1]
        w = f"{where}.keys[{k}][1]"
        if prop == "position":
            value = _at(value, w)
        elif prop == "rotation":
            value = _rotation({"rotation": value}, w)
        elif prop == "scale":
            value = _scale(value, w)
        elif prop == "opacity":
            value = _num(value, w, 0, 1)
        elif prop == "material":
            value = _key_look(value, by_id[target], w)
        elif prop == "pose":
            if by_id[target]["kind"] != "mannequin":
                raise ValueError(f"{where}.target: a pose is a mannequin's")
            models_mod.pose_angles(value) if value not in models_mod.ACTIONS else None
        else:
            value = _num(value, w)
        out_keys.append((t, value))
    out_keys.sort(key=lambda kv: kv[0])
    ease = raw.get("ease", "inOutSine")
    timeline.ease(ease, f"{where}.ease")
    return {"target": target, "prop": prop, "keys": out_keys, "ease": ease}


def _key_look(value, obj: dict, where: str) -> dict:
    """A material keyframe's look: a preset's name (the object's own
    material when it names that, with its colour), ``own``, or an object
    ``{material, color, finish}``."""
    if isinstance(value, dict):
        return _look(value, where, "showcase", None)
    if value == "own":
        if obj["kind"] != "model":
            raise ValueError(f"{where}: only a model has its own material")
        return {"name": "own"}
    if isinstance(value, str) and value == obj["look"].get("name"):
        return obj["look"]
    if not isinstance(value, str):
        raise ValueError(f"{where}: a material's name, or {{material, color, finish}}")
    look = mat_mod.material(value, None, where)
    if look["shell"]:
        # A shell is the part seen through, in the colour it has.
        look["own_color"] = obj["look"]["name"] == "own"
        look["color"] = obj["look"].get("color", look["color"])
    return look


def _split_target(value, by_id: dict, where: str, faulty: set[str] = frozenset()) -> tuple[str, str | None]:
    if not isinstance(value, str):
        raise ValueError(f"{where}: an object's id, or 'id/part' for a part of a model")
    oid, _, part = value.partition("/")
    if oid in faulty:
        raise _Quiet()
    if oid not in by_id:
        raise ValueError(f"{where}: no object '{oid}'")
    if part and by_id[oid]["kind"] != "model":
        raise ValueError(f"{where}: '{oid}' is a {by_id[oid]['kind']}, and only a model has parts")
    return oid, part or None


def _explode(raw, i: int, by_id: dict, duration: float, faulty: set[str] = frozenset()) -> dict:
    where = f"explode[{i}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: {{target, distance, from, to}}")
    oid, part = _split_target(raw.get("target"), by_id, f"{where}.target", faulty)
    if part or by_id[oid]["kind"] not in ("group", "model"):
        raise ValueError(f"{where}.target: a group or a model, whose parts move apart")
    axis = raw.get("axis", "y")
    if isinstance(axis, str):
        if axis not in ("x", "y", "z"):
            raise ValueError(f"{where}.axis: x, y, z or [x, y, z]")
        axis = {"x": [1.0, 0, 0], "y": [0, 1.0, 0], "z": [0, 0, 1.0]}[axis]
    axis = np.array(_vec(axis, 3, f"{where}.axis"))
    if np.linalg.norm(axis) < 1e-9:
        raise ValueError(f"{where}.axis: a direction, not zero")
    start = _num(raw.get("from", 0.0), f"{where}.from", 0, duration)
    end = _num(raw.get("to", start + 1.0), f"{where}.to", start, duration)
    back = raw.get("back")
    if back is not None:
        back = _vec(back, 2, f"{where}.back [from, to]", end, duration)
        if back[1] < back[0]:
            raise ValueError(f"{where}.back: [from, to] in order")
    ease = raw.get("ease", "inOutCubic")
    timeline.ease(ease, f"{where}.ease")
    fixed = raw.get("fixed", "first")
    if fixed not in ("first", "last", "centre", "center"):
        raise ValueError(f"{where}.fixed: first, last or centre, the part that stays")
    order = raw.get("order", "far_first")
    if order not in ("far_first", "near_first", "together"):
        raise ValueError(f"{where}.order: far_first, near_first or together")
    return {"target": oid, "axis": (axis / np.linalg.norm(axis)).tolist(),
            "distance": _num(raw.get("distance"), f"{where}.distance (metres the farthest part moves)",
                             0, 1000),
            "from": start, "to": end, "back": back, "ease": ease,
            "stagger": _num(raw.get("stagger", 0.12), f"{where}.stagger", 0, 10),
            "fixed": "centre" if fixed == "center" else fixed, "order": order}


def _label(raw, i: int, by_id: dict, duration: float, faulty: set[str] = frozenset()) -> dict:
    where = f"labels[{i}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: {{target, text, from, to}}")
    oid, part = _split_target(raw.get("target"), by_id, f"{where}.target", faulty)
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{where}.text: the words of the label")
    side = raw.get("side", "right")
    if side not in ("right", "left"):
        raise ValueError(f"{where}.side: right or left")
    start = _num(raw.get("from", 0.0), f"{where}.from", 0, duration)
    out = {"target": oid, "part": part, "text": text.strip()[:60],
           "subtitle": str(raw.get("subtitle", ""))[:80], "side": side,
           "from": start, "to": _num(raw.get("to", duration), f"{where}.to", start, duration),
           "leader": _num(raw.get("leader", 0.06), f"{where}.leader (a share of the frame's width)", 0, 0.5),
           "at": _vec(raw["at"], 3, f"{where}.at [u, v, w] in the part's box", 0, 1) if "at" in raw else None}
    return out


# ---------------------------------------------------------------- frames


def _quat_yxz(deg: list[float]) -> np.ndarray:
    """The quaternion of a turn about y, then x, then z (three.js's 'YXZ')."""
    x, y, z = (math.radians(v) / 2 for v in deg)
    cx, sx, cy, sy, cz, sz = math.cos(x), math.sin(x), math.cos(y), math.sin(y), math.cos(z), math.sin(z)
    return np.array([sx * cy * cz + cx * sy * sz, cx * sy * cz - sx * cy * sz,
                     cx * cy * sz - sx * sy * cz, cx * cy * cz + sx * sy * sz])


def _matrix(p, q, s) -> np.ndarray:
    x, y, z, w = q
    rot = np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                    [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                    [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])
    m = np.eye(4)
    m[:3, :3] = rot * np.array(s)
    m[:3, 3] = p
    return m


def _box_corners(lo, hi) -> np.ndarray:
    lo, hi = np.array(lo), np.array(hi)
    return np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])


def _transform(m: np.ndarray, pts: np.ndarray) -> np.ndarray:
    return (m[:3, :3] @ np.atleast_2d(pts).T).T + m[:3, 3]


class Built:
    """A scene's frames: what the page is given, and what the checks and
    the passes drawn here read."""

    def __init__(self, scene: dict, measured: dict, stop=None):
        """``stop`` (a ``shared.Stop``) is checked between the steps, so a
        cancelled call's thread ends early."""
        check = stop.check if stop is not None else (lambda: None)
        self.scene = scene
        self.measured = measured
        self.frames = scene["frames"]
        self.fps = scene["fps"]
        self.by_id = {o["id"]: o for o in scene["objects"]}
        self.order = self._order()
        self._extents: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self.rest_box: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self.parts: dict[str, list[dict]] = {}
        self._rest()
        self.local = {}
        for oid in self.order:
            check()
            self.local[oid] = self._local_track(self.by_id[oid])
        self.offsets: dict[str, dict[str, np.ndarray]] = {}
        self._explode()
        check()
        self.world = self._world()
        check()
        self.joints = self._joints()
        self.materials: list[dict] = []
        self.material_track = self._materials()
        check()
        self.camera = cam_mod.track(scene["camera"], self.frames, self.fps, scene["size"][0] / scene["size"][1],
                                    self.anchor, self.size, stop, cam_mod.AUTO_FILL[scene["style"]],
                                    self.corners if scene["style"] == "showcase" else None)
        check()
        self._ranges()
        self.labels = self._labels()

    # The objects with each group before what it holds.
    def _order(self) -> list[str]:
        done: list[str] = []

        def visit(oid):
            if oid in done:
                return
            parent = self.by_id[oid]["parent"]
            if parent is not None:
                visit(parent)
            done.append(oid)
        for obj in self.scene["objects"]:
            visit(obj["id"])
        return done

    def _rest(self) -> None:
        """Each object's box at rest in its own frame: measured by the page,
        a group's from what it holds. A group fitted to a size is scaled,
        and its parts placed by their files keep their assembly."""
        for oid in reversed(self.order):
            obj = self.by_id[oid]
            facts = self.measured.get(oid, {})
            if obj["kind"] != "group":
                box = facts.get("box") or [[-0.05, 0, -0.05], [0.05, 0.1, 0.05]]
                self.rest_box[oid] = (np.array(box[0], float), np.array(box[1], float))
                self.parts[oid] = [dict(p, lo=np.array(p["box"][0]), hi=np.array(p["box"][1]))
                                   for p in facts.get("parts", [])]
                continue
            kids = [o for o in self.scene["objects"] if o["parent"] == oid]
            corners = []
            for kid in kids:
                m = _matrix(kid["at"], _quat_yxz(kid["rotation"]), kid["scale"])
                corners.append(_transform(m, _box_corners(*self.rest_box[kid["id"]])))
            if corners:
                pts = np.vstack(corners)
                lo, hi = pts.min(axis=0), pts.max(axis=0)
            else:
                lo, hi = np.zeros(3), np.zeros(3)
            if any(k.get("place") == "file" for k in kids):
                shift = -np.array([(lo[0] + hi[0]) / 2, lo[1], (lo[2] + hi[2]) / 2])
                for kid in kids:
                    kid["at"] = (np.array(kid["at"]) + shift).tolist()
                lo, hi = lo + shift, hi + shift
                corners = [c + shift for c in corners]
            if obj["fit"]:
                (key, want), = obj["fit"].items()
                dims = hi - lo
                have = {"height": dims[1], "width": dims[0], "length": dims[2], "max": dims.max()}[key]
                if have > 0:
                    k = want / have
                    obj["scale"] = [s * k for s in obj["scale"]]
            self.rest_box[oid] = (lo, hi)
            # A group's parts are where they stand in it: an exploded view
            # ranks them by that.
            self.parts[oid] = [{"key": k["id"], "name": k["id"], "lo": c.min(axis=0), "hi": c.max(axis=0),
                                "object": True} for k, c in zip(kids, corners)]

    def _local_track(self, obj: dict) -> dict:
        """Place, turn, size and opacity of an object in its parent's frame,
        for every frame: a list when it moves, one value when it does not."""
        anims = [a for a in self.scene["animate"] if a["target"] == obj["id"]]
        times = timeline.frame_times(self.frames, self.fps)
        pos = [list(obj["at"]) for _ in times]
        rot = [list(obj["rotation"]) for _ in times]
        scale = [list(obj["scale"]) for _ in times]
        opacity = [obj["opacity"] for _ in times]
        path = obj.get("path")
        self_dist = [0.0 for _ in times]
        if path:
            fn = timeline.ease(path["ease"], "path")
            pts = [np.array(p) for p in path["points"]]
            seg = [float(np.linalg.norm(b - a)) for a, b in zip(pts, pts[1:])]
            total = sum(seg) or 1e-9
            for n, t in enumerate(times):
                d = timeline.progress(t, path["from"], path["to"], fn) * total
                self_dist[n] = d
                k, left = 0, d
                while k < len(seg) - 1 and left > seg[k]:
                    left -= seg[k]
                    k += 1
                u = left / seg[k] if seg[k] else 0.0
                p = pts[k] + (pts[k + 1] - pts[k]) * min(1.0, u)
                pos[n] = [float(p[0]), float(p[1]) + obj["at"][1], float(p[2])]
                if path["face"]:
                    dx, dz = pts[k + 1][0] - pts[k][0], pts[k + 1][2] - pts[k][2]
                    if dx or dz:
                        rot[n][1] = math.degrees(math.atan2(dx, dz))
        for a in anims:
            fn = timeline.ease(a["ease"], "animate")
            prop = a["prop"]
            if prop in ("material", "pose"):
                continue
            for n, t in enumerate(times):
                # On an object that follows a path, a key track takes over
                # from its first key, not before it.
                if path and t < a["keys"][0][0]:
                    continue
                v = timeline.at(a["keys"], t, fn)
                if prop == "position":
                    pos[n] = list(v)
                elif prop.startswith("position."):
                    pos[n]["xyz".index(prop[-1])] = v
                elif prop == "rotation":
                    rot[n] = list(v)
                elif prop.startswith("rotation."):
                    rot[n]["xyz".index(prop[-1])] = v
                elif prop == "scale":
                    scale[n] = list(v)
                elif prop == "opacity":
                    opacity[n] = v
        return {"p": pos, "r": rot, "s": scale, "o": opacity, "dist": self_dist}

    def _explode(self) -> None:
        """Each part's offset at every frame: the parts are ranked along the
        axis by their centres at rest, the one ``fixed`` stays, the farthest
        moves ``distance`` and the rest by their rank, each starting a
        ``stagger`` after the one before it."""
        times = timeline.frame_times(self.frames, self.fps)
        for spec in self.scene["explode"]:
            oid = spec["target"]
            parts = self.parts.get(oid, [])
            if len(parts) < 2:
                continue
            axis = np.array(spec["axis"])
            ranked = sorted(parts, key=lambda p: float(np.dot((p["lo"] + p["hi"]) / 2, axis)))
            n = len(ranked)
            if spec["fixed"] == "first":
                shares = [k / (n - 1) for k in range(n)]
            elif spec["fixed"] == "last":
                shares = [(k - (n - 1)) / (n - 1) for k in range(n)]
            else:
                # The middle part stays, the lower of the two middle ones
                # with an even count.
                c = (n - 1) // 2
                shares = [(k - c) / max(c, n - 1 - c) for k in range(n)]
            moving = sorted(range(n), key=lambda k: -abs(shares[k]))
            if spec["order"] == "near_first":
                moving.reverse()
            fn = timeline.ease(spec["ease"], "explode")
            span = spec["to"] - spec["from"]
            out = self.offsets.setdefault(oid, {})
            rank = 0
            count = sum(1 for k in moving if shares[k] != 0)
            for k in moving:
                if shares[k] == 0:
                    continue
                delay = 0.0 if spec["order"] == "together" else rank * spec["stagger"]
                rank += 1
                track = []
                for t in times:
                    u = timeline.progress(t, spec["from"] + delay, spec["from"] + delay + span, fn)
                    if spec["back"]:
                        b0, b1 = spec["back"]
                        back_span = b1 - b0
                        # The return brings the nearest part first, so no
                        # part passes through its neighbour.
                        bd = 0.0 if spec["order"] == "together" else (count - rank) * spec["stagger"]
                        u *= 1.0 - timeline.progress(t, b0 + bd, b0 + bd + back_span, fn)
                    track.append(axis * spec["distance"] * shares[k] * u)
                key = ranked[k]["key"]
                prev = out.get(key)
                out[key] = np.array(track) if prev is None else prev + np.array(track)

    def _world(self) -> dict[str, list[np.ndarray]]:
        world: dict[str, list[np.ndarray]] = {}
        for oid in self.order:
            obj = self.by_id[oid]
            loc = self.local[oid]
            parent = obj["parent"]
            kid_offsets = self.offsets.get(parent, {}) if parent else {}
            mats = []
            for n in range(self.frames):
                p = np.array(loc["p"][n], float)
                if oid in kid_offsets:
                    p = p + kid_offsets[oid][n]
                m = _matrix(p, _quat_yxz(loc["r"][n]), loc["s"][n])
                mats.append(world[parent][n] @ m if parent else m)
            world[oid] = mats
        return world

    def _joints(self) -> dict[str, dict]:
        out = {}
        times = timeline.frame_times(self.frames, self.fps)
        for obj in self.scene["objects"]:
            if obj["kind"] != "mannequin":
                continue
            keys = [a for a in self.scene["animate"] if a["target"] == obj["id"] and a["prop"] == "pose"]
            fn = timeline.ease(keys[0]["ease"], "pose") if keys else None
            # A walk named only in the pose keys steps as an action does.
            action = obj["action"] or next((v for k in keys for _, v in k["keys"] if v in models_mod.ACTIONS), None)
            stride = models_mod.ACTIONS[action]["stride"] * obj["height"] if action else 1.0
            frames = []
            for n, t in enumerate(times):
                if action and obj.get("path"):
                    phase = self.local[obj["id"]]["dist"][n] / stride
                elif action:
                    phase = models_mod.ACTIONS[action]["rate"] * t
                else:
                    phase = 0.0
                base = models_mod.pose_angles(obj["action"] or obj["pose"], phase)
                if keys:
                    a, b, u = timeline.at(keys[0]["keys"], t, fn)
                    angles = models_mod.blend(models_mod.pose_angles(a, phase), models_mod.pose_angles(b, phase),
                                              u)
                else:
                    angles = base
                frames.append({"q": models_mod.joint_quats(angles), "drop": angles.get("drop", 0.0)})
            out[obj["id"]] = {"height": obj["height"], "frames": frames}
        return out

    def _materials(self) -> dict[str, list]:
        """Each object's material at every frame as ``[a, b, share]``, two
        indexes into ``self.materials`` and how far from a to b."""
        index: dict[str, int] = {}

        def idx(look: dict) -> int:
            key = repr(sorted(look.items()))
            if key not in index:
                index[key] = len(self.materials)
                self.materials.append(look)
            return index[key]
        out = {}
        times = timeline.frame_times(self.frames, self.fps)
        for obj in self.scene["objects"]:
            if obj["kind"] == "group":
                continue
            base = idx(obj["look"])
            keys = [a for a in self.scene["animate"] if a["target"] == obj["id"] and a["prop"] == "material"]
            if not keys:
                out[obj["id"]] = [base, base, 0.0]
                continue
            fn = timeline.ease(keys[0]["ease"], "material")
            out[obj["id"]] = [[idx(a), idx(b), round(u, 5)] for a, b, u in
                              (timeline.at(keys[0]["keys"], t, fn) for t in times)]
        for obj in self.scene["objects"]:
            for name, look in obj.get("parts", {}).items():
                out[f"{obj['id']}/{name}"] = [idx(look), idx(look), 0.0]
        return out

    # The camera's view of an object: the centre and the size of what it
    # covers over the clip, its parts' and its exploded view's moves
    # included, so a camera that frames it keeps all of it in the frame.
    def extent(self, oid: str) -> tuple[np.ndarray, np.ndarray]:
        """The box an object and what it holds cover over the clip, in the
        object's own frame."""
        cached = self._extents.get(oid)
        if cached is not None:
            return cached
        pts = []
        for n in self.sampled():
            # A frame that scales it to nothing says nothing of its box.
            if abs(np.linalg.det(self.world[oid][n][:3, :3])) < 1e-12:
                continue
            inv = np.linalg.inv(self.world[oid][n])
            corners = self.world_box(oid, n)
            if len(corners):
                pts.append(_transform(inv, corners))
        if pts:
            stacked = np.vstack(pts)
            found = (stacked.min(axis=0), stacked.max(axis=0))
        else:
            found = self.rest_box[oid]
        self._extents[oid] = found
        return found

    def anchor(self, oid: str, frame: int) -> np.ndarray:
        lo, hi = self.extent(oid)
        return _transform(self.world[oid][frame], (lo + hi) / 2)[0]

    def size(self, oid: str) -> np.ndarray:
        """What an object covers, in world metres: its parents' scale too,
        on the frame it is largest (one that pops in starts at nothing)."""
        lo, hi = self.extent(oid)
        full = max(self.sampled(), key=lambda n: abs(np.linalg.det(self.world[oid][n][:3, :3])))
        return (hi - lo) * np.linalg.norm(self.world[oid][full][:3, :3], axis=0)

    def corners(self, oid: str) -> np.ndarray:
        """The corners of what an object covers, from its centre, as it
        turns over the clip."""
        box = _box_corners(*self.extent(oid))
        return np.vstack([_transform(self.world[oid][n], box) - self.anchor(oid, n) for n in self.sampled()])

    def sampled(self) -> list[int]:
        """About two dozen frames over the clip, its last one included."""
        frames = list(range(0, self.frames, max(1, self.frames // 24)))
        return frames if frames[-1] == self.frames - 1 else [*frames, self.frames - 1]

    def world_box(self, oid: str, frame: int) -> np.ndarray:
        """The corners, in the world at a frame, of an object and of every
        object a group holds."""
        boxes = self.boxes(frame)
        todo, corners = [oid], []
        while todo:
            node = todo.pop()
            if node in boxes:
                corners.append(boxes[node])
            todo += [o["id"] for o in self.scene["objects"] if o["parent"] == node]
        return np.vstack(corners) if corners else np.zeros((0, 3))

    def boxes(self, frame: int) -> dict[str, np.ndarray]:
        """Every drawn object's corners in the world at a frame, with its
        parts' offsets."""
        out = {}
        for oid in self.order:
            obj = self.by_id[oid]
            if obj["kind"] == "group":
                continue
            m = self.world[oid][frame]
            parts = self.parts.get(oid) or []
            offs = self.offsets.get(oid, {})
            if parts and offs:
                pts = [_box_corners(p["lo"] + offs.get(p["key"], np.zeros((self.frames, 3)))[frame],
                                    p["hi"] + offs.get(p["key"], np.zeros((self.frames, 3)))[frame])
                       for p in parts]
                out[oid] = _transform(m, np.vstack(pts))
            else:
                out[oid] = _transform(m, _box_corners(*self.rest_box[oid]))
        return out

    def _ranges(self) -> None:
        """The camera's near and far planes, the depth pass's range, the
        sun's shadow box and the floor's fog, from where everything is over
        the clip."""
        sampled = [self.boxes(n) for n in self.sampled()]
        everything = np.vstack([np.vstack(list(b.values())) for b in sampled])
        lo, hi = everything.min(axis=0), everything.max(axis=0)
        self.bounds = (lo, hi)
        # The sun's shadow box holds what casts: a ground plane would spread
        # its map over the whole floor.
        casters = [c for b in sampled for oid, c in b.items() if self.by_id[oid]["kind"] != "plane"]
        cast = np.vstack(casters) if casters else everything
        floor = self.scene["world"]["floor"]
        w, h = self.scene["size"]
        clo, chi = cast.min(axis=0), cast.max(axis=0)
        centre = (clo + chi) / 2
        self.shadow_box = {"centre": centre.tolist(), "radius": float(np.linalg.norm(chi - clo)) / 2 + 0.05}
        # A showcase's floor fades into its backdrop a little behind the
        # subject, at the scale of the scene, and reaches past the fade.
        dist = max(float(np.linalg.norm(np.array(c["eye"]) - centre)) for c in self.camera)
        r = self.shadow_box["radius"]
        self.fog = [dist + r, dist + max(10 * r, 2.5 * dist)]
        self.floor_size = max(2.2 * self.fog[1], 8 * r)
        drawn = 0.0
        if floor:
            drawn = max(floor["size"], self.floor_size) if floor["kind"] == "studio" else floor["size"]
        near_all, far_all = [], []
        for n, cam in enumerate(self.camera):
            _, depth = cam_mod.project(cam, everything, 4, 4)
            front = depth[depth > 0]
            near_all.append(float(front.min()) if front.size else 0.1)
            far_all.append(float(depth.max()) if depth.size else 10.0)
            if floor:
                ground = _floor_near(cam, w / h)
                if ground is not None:
                    near_all[-1] = min(near_all[-1], ground)
            radius = float(np.linalg.norm(hi - lo)) / 2 + 1.0
            cam["near"] = max(0.005, min(1.0, (float(front.min()) if front.size else 1.0) * 0.4))
            reach = float(np.linalg.norm(np.array(cam["eye"]))) + (drawn if floor else radius * 4)
            cam["far"] = max(cam["near"] * 10, reach + radius)
        self.depth_range = [max(0.001, min(near_all) * 0.95), max(far_all) * 1.05]

    def part_box(self, oid: str, part: str | None, frame: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """``(lo, hi, matrix)`` of an object or one of its parts at a frame,
        the box in the object's own frame."""
        m = self.world[oid][frame]
        if part is None:
            lo, hi = self.rest_box[oid]
            return lo, hi, m
        for p in self.parts.get(oid, []):
            if p["key"] == part or p["name"] == part:
                off = self.offsets.get(oid, {}).get(p["key"])
                d = off[frame] if off is not None else np.zeros(3)
                return p["lo"] + d, p["hi"] + d, m
        raise ValueError(part)

    def _labels(self) -> list[dict]:
        w, h = self.scene["size"]
        out = []
        for spec in self.scene["labels"]:
            # Shown from its first frame to its end, as the step label: a
            # label that ends before the clip fades in its last 0.15 s.
            end = spec["to"] if spec["to"] < self.scene["duration"] - 1e-6 else None
            pins = []
            for n in range(self.frames):
                t = n / self.fps
                if t < spec["from"] - 1e-9 or (end is not None and t >= end - 1e-9):
                    pins.append(None)
                    continue
                lo, hi, m = self.part_box(spec["target"], spec["part"], n)
                cam = self.camera[n]
                if spec["at"] is not None:
                    anchor = lo + (hi - lo) * np.array(spec["at"])
                    xy, depth = cam_mod.project(cam, _transform(m, anchor), w, h)
                    x, y = xy[0]
                    other = x
                else:
                    corners = _transform(m, _box_corners(lo, hi))
                    xy, depth = cam_mod.project(cam, corners, w, h)
                    centre, _ = cam_mod.project(cam, _transform(m, (lo + hi) / 2), w, h)
                    xs = xy[:, 0]
                    right, left = (xs.max(), xs.min()) if spec["side"] == "right" else (xs.min(), xs.max())
                    x = centre[0][0] + (right - centre[0][0]) * 0.82
                    other = centre[0][0] + (left - centre[0][0]) * 0.82
                    y = centre[0][1]
                if not (depth > 0).all():
                    pins.append(None)
                    continue
                # The pin on the label's side, and the pin on the other
                # side for a label that does not fit.
                pins.append([round(float(x), 2), round(float(y), 2), round(float(other), 2)])
            out.append({"text": spec["text"], "subtitle": spec["subtitle"], "side": spec["side"],
                        "leader": spec["leader"] * w, "start": spec["from"], "end": end, "pins": pins})
        return out

    # ------------------------------------------------------------ the page

    def payload(self, pass_name: str) -> dict:
        """What the page is given to draw one pass of every frame."""
        objects_out = []
        for idx, oid in enumerate(self.order):
            obj = self.by_id[oid]
            entry = {k: obj[k] for k in ("id", "kind", "parent") if k in obj}
            for key in ("size", "radius", "format", "units", "up", "fit", "place", "url", "height", "clay"):
                if key in obj:
                    entry[key] = obj[key]
            entry["idc"] = mat_mod.id_colour(idx)
            facts = self.measured.get(oid, {})
            if "fitted" in facts:
                entry["fitted"] = facts["fitted"]
            if obj["kind"] == "mannequin":
                entry["skeleton"] = models_mod.skeleton(obj["height"])
            mats = self.material_track.get(oid)
            if mats is not None:
                entry["m"] = mats
                entry["parts_m"] = {name: self.material_track[f"{oid}/{name}"] for name in obj.get("parts", {})}
            loc = self.local[oid]
            entry["p"] = _channel([list(v) for v in (np.array(loc["p"]) + self._kid_offset(oid)).tolist()])
            entry["q"] = _channel([[round(float(c), 7) for c in _quat_yxz(r)] for r in loc["r"]])
            entry["s"] = _channel(loc["s"])
            entry["o"] = _channel(loc["o"])
            offs = self.offsets.get(oid)
            if offs and obj["kind"] == "model":
                entry["offsets"] = {k: [[round(float(c), 6) for c in v] for v in arr] for k, arr in offs.items()}
            if oid in self.joints:
                j = self.joints[oid]["frames"]
                entry["joints"] = _channel([f["q"] for f in j])
                entry["drop"] = _channel([f["drop"] * obj["height"] for f in j])
            entry["transparent"] = self._transparent(oid)
            objects_out.append(entry)
        light = dict(self.scene["light"])
        light["shadow_box"] = self.shadow_box
        world = self.scene["world"]
        if world["floor"] and world["floor"]["kind"] == "studio":
            world = {**world, "floor": {**world["floor"], "size": self.floor_size}}
        return {
            "pass": pass_name, "size": self.scene["size"], "fps": self.fps, "frames": self.frames,
            "style": self.scene["style"], "world": world, "light": light,
            "fog": self.fog, "materials": self.materials, "objects": objects_out,
            "camera": [{k: c[k] for k in ("eye", "look", "up", "vfov", "near", "far")} for c in self.camera],
            "depth": self.depth_range, "moved": self._moved(objects_out),
            "labels": self.labels if pass_name == "beauty" else [],
        }

    def _moved(self, objects_out: list[dict]) -> list[int]:
        """The frames where an object, a part or a joint is not where it was
        the frame before, or casts its shadow otherwise (its opacity or its
        material changed): only those redraw the shadows."""
        moved = set()
        for entry in objects_out:
            for key in ("p", "q", "s", "o", "joints", "drop"):
                channel = entry.get(key)
                if channel and "f" in channel:
                    values = channel["f"]
                    moved.update(n for n in range(1, len(values)) if values[n] != values[n - 1])
            for track in [entry.get("m"), *(entry.get("parts_m") or {}).values()]:
                if track and isinstance(track[0], list):
                    moved.update(n for n in range(1, len(track)) if track[n] != track[n - 1])
            for track in (entry.get("offsets") or {}).values():
                moved.update(n for n in range(1, len(track)) if track[n] != track[n - 1])
        return sorted(moved)

    def _kid_offset(self, oid: str) -> np.ndarray:
        parent = self.by_id[oid]["parent"]
        offs = self.offsets.get(parent, {}) if parent else {}
        return offs.get(oid, np.zeros((self.frames, 3)))

    def _transparent(self, oid: str) -> bool:
        if any(o < 1 for o in self.local[oid]["o"]):
            return True
        track = self.material_track.get(oid)
        if track is None:
            return False
        rows = [track] if not isinstance(track[0], list) else track
        used = {i for row in rows for i in row[:2]}
        return any(self.materials[i].get("opacity", 1.0) < 1 for i in used)


def _floor_near(cam: dict, aspect: float) -> float | None:
    """How far in front of the camera the nearest floor it sees is: where
    the frame's lower edge meets the ground. The depth pass's range holds
    it, so the floor's slope shows."""
    eye = np.array(cam["eye"])
    if eye[1] <= 0:
        return None
    right, up, back = cam_mod.basis(eye, np.array(cam["look"]), cam.get("roll", 0.0))
    half_v = math.tan(math.radians(cam["vfov"]) / 2)
    nearest = None
    for sx in (-1.0, 0.0, 1.0):
        ray = -back - up * half_v + right * half_v * aspect * sx
        if ray[1] >= -1e-9:
            continue
        along = eye[1] / -ray[1]
        depth = along * float(np.dot(ray, -back))
        nearest = depth if nearest is None else min(nearest, depth)
    return nearest


def _channel(values: list) -> dict:
    """One value when every frame has it, else the list."""
    first = values[0]
    if all(v == first for v in values):
        return {"v": first}
    return {"f": values}
