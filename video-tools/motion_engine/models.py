"""What a 3D scene is built from beside its primitives: the person's own
model files, the named assets of the tool's archive, and the tool's own
mannequin.

**Model files** (GLB, STL, OBJ, 3MF, PLY) come from the session's folders.
Each is resolved, looked at and measured before any browser starts: a file
that is missing, of another kind or too large stops the render with its
name. The page then asks for it by the place resolved here, through its
route, like any file a page shows: it never names a path of its own.

**Named assets** are the CC0 models and HDRIs of the tool's asset archive
(``kit/assets.lock.json``), unpacked at ``/app/assets`` in the image. The
page asks for each by its route's address (``page.kit_file``), as the kit's
own files: once for every object that shows it, never as a copy.

**The mannequin** is ours: capsules on a skeleton scaled to a height, with
a visor that shows which way it faces. Its skeleton, poses and the walk and
run cycles live here, so the page draws the joints it is given and the pose
pass is drawn from the same numbers.
"""

import asyncio
import functools
import json
import math
import posixpath
import re
import struct
import zipfile
from pathlib import Path

import numpy as np

from motion_engine import page as page_mod
from shared import _resolve_path, safe_kind, safe_open_read

# What one file may be: the page's route serves at most 64 MB a file and
# 256 MB a capture.
MODEL_MAX_BYTES = 64 * 1024 * 1024
MODELS_MAX_BYTES = 256 * 1024 * 1024
MODELS_MAX = 48
# What a file may become in the page, counted before any browser starts: a
# small file can unpack or fan out far past its size. One OBJ face fanned to
# two million slivers held the browser at 2.7 GB at 1080p, past its claim.
TRIANGLES_MAX = 1_000_000
# What the page draws of each kind it builds itself, with the segments
# kit/vt-scene.js gives it (three.js r187). The bound counts every object,
# so a file or a prop shown twice counts twice; a test holds these numbers
# against the page's own count.
DRAWN_TRIANGLES = {"group": 0, "box": 12, "rounded_box": 972, "sphere": 2208, "cylinder": 192, "cone": 96,
                   "capsule": 816, "torus": 3072, "plane": 2, "mannequin": 8272}
# A 3MF is a zip: what its entries hold unpacked, and how many there are.
ZIP_EXPANDED_MAX = 128 * 1024 * 1024
ZIP_ENTRIES_MAX = 1000
# The pictures a scene's .glb files hold, decoded: the claim keeps room for
# a page's pictures, and a 64 MB file of JPEGs decodes to far more.
PICTURE_PIXELS_MAX = 100_000_000

FORMATS = {".glb": "glb", ".stl": "stl", ".obj": "obj", ".3mf": "3mf", ".ply": "ply"}
# A CAD file is in millimetres with z up; glTF is in metres with y up.
DEFAULT_UNITS = {"glb": "m", "stl": "mm", "obj": "m", "3mf": "mm", "ply": "m"}
DEFAULT_UP = {"glb": "y", "stl": "z", "obj": "y", "3mf": "z", "ply": "y"}
UNITS = {"m": 1.0, "cm": 0.01, "mm": 0.001, "in": 0.0254, "ft": 0.3048}
# A file's own materials are kept by default where the format has them.
OWN_MATERIALS = {"glb": True, "3mf": True, "stl": False, "obj": False, "ply": False}

LOCK = Path(__file__).resolve().parent.parent / "kit" / "assets.lock.json"


def _sniff(head: bytes, size: int, fmt: str) -> bool:
    """Whether the first bytes of a file look like its format."""
    if fmt == "glb":
        return head[:4] == b"glTF"
    if fmt == "3mf":
        return head[:4] == b"PK\x03\x04"
    if fmt == "ply":
        return head[:4] == b"ply\n" or head[:5] == b"ply\r\n"
    if fmt == "stl":
        if len(head) >= 84:
            count = int.from_bytes(head[80:84], "little")
            if 84 + 50 * count == size:
                return True
        return head.lstrip()[:5].lower() == b"solid"
    if fmt == "obj":
        text = head.decode("utf-8", errors="replace")
        return any(line.startswith(("v ", "o ", "g ", "#", "f ", "mtllib")) for line in text.splitlines())
    return False


def _read_head(container: str, count: int) -> bytes:
    with safe_open_read(container) as fh:
        return fh.read(count)


def _too_many(where: str, src: str, count: int) -> str:
    return (f"{where}.src: {src} holds more than {count:,} triangles, and a scene draws {TRIANGLES_MAX:,} at "
            "most on the tool's CPU. Decimate it (in Blender, or a .glb with fewer triangles).")


def _fanned(lines, where: str, src: str, obj: bool) -> int:
    """Triangles of a text file's faces once each polygon is fanned: a face
    of ``k`` corners is ``k - 2``. An OBJ's face is a line ``f a b c ...``,
    an ASCII PLY's a line that starts with its corner count."""
    total = 0
    for line in lines:
        words = line.split()
        if obj:
            if not words or words[0] != b"f":
                continue
            corners = len(words) - 1
        else:
            if not words or not words[0].isdigit():
                continue
            corners = int(words[0])
        total += max(0, corners - 2)
        if total > TRIANGLES_MAX:
            raise ValueError(_too_many(where, src, TRIANGLES_MAX))
    return total


_URI = re.compile(rb'"uri"\s*:\s*"([^"]*)"')


def triangles(container: str, fmt: str, size: int, where: str, src: str) -> tuple[int, int]:
    """``(triangles, picture pixels)`` the file makes in the page, read
    before any browser. Triangles: from a binary STL's header, by counting an OBJ's or a PLY's
    faces after the fan, from a 3MF's triangles and its zip's directory,
    from a GLB's accessors. A file past the limits is a ValueError. A
    ``.glb`` that names files outside it is refused as a ``.gltf`` is.
    Blocking: a thread runs it."""
    if fmt == "stl":
        head = _read_head(container, 84)
        count = int.from_bytes(head[80:84], "little") if len(head) >= 84 else 0
        if 84 + 50 * count != size:
            with safe_open_read(container) as fh:
                count = sum(line.lstrip().startswith(b"facet") for line in fh)
    elif fmt == "obj":
        with safe_open_read(container) as fh:
            count = _fanned(fh, where, src, obj=True)
    elif fmt == "ply":
        with safe_open_read(container) as fh:
            header = []
            for line in fh:
                header.append(line)
                if line.strip() == b"end_header" or len(header) > 200:
                    break
            text = b"".join(header)
            if b"format ascii" in text:
                vertices = re.search(rb"element vertex (\d+)", text)
                for _ in range(int(vertices.group(1)) if vertices else 0):
                    if not fh.readline():
                        break
                count = _fanned(fh, where, src, obj=False)
            else:
                # A binary face lists its corners: at least one triangle each.
                faces = re.search(rb"element face (\d+)", text)
                count = int(faces.group(1)) if faces else 0
    elif fmt == "3mf":
        count = _zip_triangles(container, where, src)
    else:
        count, pixels = _glb_triangles(container, where, src)
    if count > TRIANGLES_MAX:
        raise ValueError(_too_many(where, src, count))
    return count, pixels if fmt == "glb" else 0


_TRIANGLE = (b"<triangle ", b"<m:triangle ")


def _zip_triangles(container: str, where: str, src: str) -> int:
    """A 3MF's triangles, read from its zip after its directory is checked:
    the loader unpacks every entry before it looks for its parts."""
    with safe_open_read(container) as fh:
        try:
            with zipfile.ZipFile(fh) as z:
                infos = z.infolist()
                if len(infos) > ZIP_ENTRIES_MAX:
                    raise ValueError(f"{where}.src: {src} holds {len(infos)} files, and a 3MF holds "
                                     f"{ZIP_ENTRIES_MAX} at most")
                expanded = sum(i.file_size for i in infos)
                if expanded > ZIP_EXPANDED_MAX:
                    raise ValueError(f"{where}.src: {src} unpacks to {expanded / 1e6:.0f} MB, and a 3MF unpacks "
                                     f"to {ZIP_EXPANDED_MAX // (1024 * 1024)} MB at most")
                count = 0
                for info in infos:
                    if not info.filename.lower().endswith(".model"):
                        continue
                    with z.open(info) as part:
                        tail = b""
                        while chunk := part.read(1 << 20):
                            block = tail + chunk
                            cut = len(block) - 16
                            count += sum(block[:cut].count(t) for t in _TRIANGLE)
                            tail = block[cut:]
                        count += sum(tail.count(t) for t in _TRIANGLE)
                    if count > TRIANGLES_MAX:
                        raise ValueError(_too_many(where, src, count))
                return count
        except zipfile.BadZipFile:
            raise ValueError(f"{where}.src: {src} does not read as a .3mf file") from None


def picture_size(head: bytes) -> tuple[int, int] | None:
    """A PNG's, a JPEG's, a WebP's or a KTX2's width and height from its
    first bytes, or None."""
    if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    if head[:12] == b"\xabKTX 20\xbb\r\n\x1a\n" and len(head) >= 28:
        return int.from_bytes(head[20:24], "little"), int.from_bytes(head[24:28], "little")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
        kind = head[12:16]
        if kind == b"VP8X":
            return 1 + int.from_bytes(head[24:27], "little"), 1 + int.from_bytes(head[27:30], "little")
        if kind == b"VP8 ":
            return int.from_bytes(head[26:28], "little") & 0x3FFF, int.from_bytes(head[28:30], "little") & 0x3FFF
        if kind == b"VP8L":
            bits = int.from_bytes(head[21:25], "little")
            return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
    if head[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(head) and head[i] == 0xFF:
            marker = head[i + 1]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(head[i + 7:i + 9], "big"), int.from_bytes(head[i + 5:i + 7], "big")
            i += 2 + int.from_bytes(head[i + 2:i + 4], "big")
    return None


# A picture whose size its first bytes do not say counts as a 4K one.
_UNKNOWN_PICTURE = 4096 * 4096


def _glb_pictures(fh, gltf: dict, bin_start: int) -> int:
    """The pixels of a .glb's pictures held in its binary chunk."""
    views = gltf.get("bufferViews") or []
    total = 0
    for image in gltf.get("images") or []:
        view = image.get("bufferView")
        if not isinstance(view, int) or not 0 <= view < len(views):
            continue
        fh.seek(bin_start + int(views[view].get("byteOffset", 0)))
        size = picture_size(fh.read(256 * 1024))
        total += size[0] * size[1] if size else _UNKNOWN_PICTURE
    return total


def _glb_triangles(container: str, where: str, src: str, opener=safe_open_read) -> tuple[int, int]:
    """A .glb's triangles and its pictures' pixels. ``opener`` reads a file
    of the image's own (the archive) with ``open``."""
    with opener(container) as fh:
        head = fh.read(20)
        if len(head) < 20 or head[16:20] != b"JSON":
            raise ValueError(f"{where}.src: {src} does not read as a .glb file")
        length = struct.unpack_from("<I", head, 12)[0]
        if length > 32 * 1024 * 1024:
            raise ValueError(f"{where}.src: {src} has a description of {length / 1e6:.0f} MB")
        raw = fh.read(length)
        try:
            gltf = json.loads(raw)
        except ValueError:
            raise ValueError(f"{where}.src: {src} does not read as a .glb file") from None
        pixels = _glb_pictures(fh, gltf, 20 + length + 8)
    named = [u.decode("utf-8", "replace") for u in _URI.findall(raw) if not u.startswith(b"data:")]
    if named:
        raise ValueError(f"{where}.src: {src} names files outside it ({', '.join(named[:3])}). Export it as one "
                         ".glb that holds its buffers and pictures.")
    accessors = gltf.get("accessors") or []
    count = 0
    for mesh in gltf.get("meshes") or []:
        for prim in mesh.get("primitives") or []:
            index = prim.get("indices")
            if not isinstance(index, int):
                index = (prim.get("attributes") or {}).get("POSITION")
            if isinstance(index, int) and 0 <= index < len(accessors):
                count += int(accessors[index].get("count", 0)) // 3
    return count, pixels


async def resolve_file(src: str, scene_dir: str | None, where: str) -> dict:
    """A model file of the session, resolved now: its place, its format,
    its size and what it becomes in the page. ``path`` is the session's own
    path of it (beside the scene file for a relative ``src``), which the
    page asks its route for."""
    if not isinstance(src, str) or not src.strip():
        raise ValueError(f"{where}.src: the path of a model file")
    suffix = posixpath.splitext(src.lower())[1]
    if suffix == ".gltf":
        raise ValueError(f"{where}.src: {src} is a .gltf with its files beside it. Export it as one .glb "
                         "file, which carries its buffers and pictures.")
    fmt = FORMATS.get(suffix)
    if fmt is None:
        raise ValueError(f"{where}.src: {src} is not a model file the tool reads. It reads "
                         f"{', '.join(sorted(FORMATS))}.")
    path = posixpath.normpath(src if src.startswith("/") or scene_dir is None else posixpath.join(scene_dir, src))
    if path == ".." or path.startswith("../"):
        raise ValueError(f"{where}.src: {src} leaves the folders the session names")
    try:
        container = await _resolve_path(path)
    except ValueError as exc:
        raise ValueError(f"{where}.src: {exc}") from None
    kind = await asyncio.to_thread(safe_kind, container)
    if kind.kind != "file":
        raise ValueError(f"{where}.src: no model file at {src}")
    size = kind.st.st_size if kind.st else 0
    if size > MODEL_MAX_BYTES:
        raise ValueError(f"{where}.src: {src} is {size / 1e6:.0f} MB, and a model file is "
                         f"{MODEL_MAX_BYTES // (1024 * 1024)} MB at most. Decimate it, or compress it "
                         "(a .glb with Draco or meshopt).")
    head = await asyncio.to_thread(_read_head, container, 4096)
    if not _sniff(head, size, fmt):
        raise ValueError(f"{where}.src: {src} does not read as a .{fmt} file")
    tris, pixels = await asyncio.to_thread(triangles, container, fmt, size, where, src)
    return {"container": container, "format": fmt, "bytes": size, "src": src, "path": path, "triangles": tris,
            "pixels": pixels}


def lock() -> dict:
    """The archive's list: its own index where it is unpacked (the image
    carries no lock), else the lock, which names what a build would bring."""
    for path in (page_mod.assets_dir() / "index.json", LOCK):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {"assets": []}


def _asset_entry(name: str, kind: str) -> dict | None:
    for entry in lock().get("assets", []):
        if entry.get("kind") == kind and entry.get("name") == name:
            return entry
    return None


def asset_names(kind: str) -> list[str]:
    return [e["name"] for e in lock().get("assets", []) if e.get("kind") == kind]


def _served(full: str, kind: str) -> str | None:
    """The address the page asks for an asset of the archive by, when the
    route serves it: a name of the archive's list of that kind, whose file
    is in the image."""
    path = page_mod.assets().get(full)
    if _asset_entry(full, kind) is None or path is None or not path.is_file():
        return None
    return page_mod.KIT_PREFIX + page_mod.ASSETS_PREFIX + full


def model_asset(name: str, where: str) -> tuple[str, int]:
    """``(address, triangles)`` of a named model of the archive:
    ``kaykit/chair`` is ``models/kaykit/chair.glb`` of its list."""
    full = name if name.startswith("models/") else f"models/{name}"
    full = full if full.endswith(".glb") else full + ".glb"
    url = _served(full, "model")
    if url is None:
        known = [n[len("models/"):-len(".glb")] for n in asset_names("model")]
        listed = ", ".join(known[:40]) + (" ..." if len(known) > 40 else "") if known else "none"
        raise ValueError(f"{where}.asset: no asset '{name}' in this image. The assets: {listed}")
    path = page_mod.assets()[full]
    return url, _asset_triangles(str(path), path.stat().st_mtime, where, name)


@functools.lru_cache(maxsize=64)
def _asset_triangles(path: str, stamp: float, where: str, name: str) -> int:
    return _glb_triangles(path, where, name, opener=lambda p: open(p, "rb"))[0]


def hdri(name: str, where: str) -> str:
    """The address of an HDRI of the archive by its name: one its list
    holds, never a path."""
    url = _served(f"hdri/{name}.hdr", "hdri")
    if url is None:
        known = [n[len("hdri/"):-len(".hdr")] for n in asset_names("hdri")]
        raise ValueError(f"{where}: no HDRI '{name}' in this image"
                         + (f". The HDRIs: {', '.join(known)}" if known else
                            ": the image carries no asset archive, so the outdoor light is not there."))
    return url


# The mannequin, in shares of its height, facing +z, its feet at y = 0.
# A joint: its parent, where it sits from the parent, and the bone drawn
# from it (length along the bone's direction, radius). A bone points down
# (-y) for the limbs and up (+y) for the trunk.
JOINTS: tuple[tuple[str, str | None, tuple[float, float, float], float, float, int], ...] = (
    ("hips", None, (0.0, 0.53, 0.0), 0.0, 0.0, 1),
    ("spine", "hips", (0.0, 0.0, 0.0), 0.16, 0.075, 1),
    ("chest", "spine", (0.0, 0.17, 0.0), 0.12, 0.09, 1),
    ("neck", "chest", (0.0, 0.115, 0.0), 0.05, 0.028, 1),
    ("head", "neck", (0.0, 0.05, 0.0), 0.0, 0.0, 1),
    ("shoulder_l", "chest", (0.12, 0.11, 0.0), 0.175, 0.034, -1),
    ("elbow_l", "shoulder_l", (0.0, -0.185, 0.0), 0.15, 0.028, -1),
    ("wrist_l", "elbow_l", (0.0, -0.16, 0.0), 0.06, 0.026, -1),
    ("shoulder_r", "chest", (-0.12, 0.11, 0.0), 0.175, 0.034, -1),
    ("elbow_r", "shoulder_r", (0.0, -0.185, 0.0), 0.15, 0.028, -1),
    ("wrist_r", "elbow_r", (0.0, -0.16, 0.0), 0.06, 0.026, -1),
    ("hip_l", "hips", (0.062, -0.01, 0.0), 0.235, 0.05, -1),
    ("knee_l", "hip_l", (0.0, -0.245, 0.0), 0.225, 0.038, -1),
    ("ankle_l", "knee_l", (0.0, -0.245, 0.0), 0.0, 0.0, -1),
    ("hip_r", "hips", (-0.062, -0.01, 0.0), 0.235, 0.05, -1),
    ("knee_r", "hip_r", (0.0, -0.245, 0.0), 0.225, 0.038, -1),
    ("ankle_r", "knee_r", (0.0, -0.245, 0.0), 0.0, 0.0, -1),
)
JOINT_NAMES = tuple(j[0] for j in JOINTS)
HEAD_RADIUS = 0.066
HEIGHT_RANGE = (0.3, 3.0)

# A pose: per joint (pitch, yaw, roll) in degrees. Pitch swings a bone
# forward (to +z), roll swings it out from the body (a trunk bone: to the
# figure's left, +x), yaw twists it. ``drop`` lowers the hips (a share of
# the height).
POSES: dict[str, dict] = {
    "stand": {"shoulder_l": (0, 0, 6), "shoulder_r": (0, 0, 6), "elbow_l": (8, 0, 0), "elbow_r": (8, 0, 0)},
    "relax": {"shoulder_l": (4, 0, 9), "shoulder_r": (-2, 0, 7), "elbow_l": (14, 0, 0), "elbow_r": (10, 0, 0),
              "hip_l": (0, 0, 3), "hip_r": (2, 0, 2), "head": (4, 6, 0)},
    "t_pose": {"shoulder_l": (0, 0, 90), "shoulder_r": (0, 0, 90)},
    "sit": {"hip_l": (90, 0, 4), "hip_r": (90, 0, 4), "knee_l": (-90, 0, 0), "knee_r": (-90, 0, 0),
            "shoulder_l": (12, 0, 6), "shoulder_r": (12, 0, 6), "elbow_l": (45, 0, 0), "elbow_r": (45, 0, 0),
            "drop": -0.27},
    "crouch": {"hip_l": (75, 0, 8), "hip_r": (75, 0, 8), "knee_l": (-125, 0, 0), "knee_r": (-125, 0, 0),
               "spine": (25, 0, 0), "shoulder_l": (35, 0, 8), "shoulder_r": (35, 0, 8),
               "elbow_l": (40, 0, 0), "elbow_r": (40, 0, 0), "drop": -0.2},
    "point": {"shoulder_r": (88, 0, 4), "elbow_r": (4, 0, 0), "shoulder_l": (0, 0, 6), "elbow_l": (8, 0, 0),
              "head": (0, -8, 0)},
    "wave": {"shoulder_r": (0, 0, 100), "elbow_r": (10, 0, 70), "shoulder_l": (0, 0, 6), "elbow_l": (8, 0, 0),
             "head": (0, -6, 0)},
    "think": {"shoulder_r": (35, 0, 12), "elbow_r": (135, 0, 0), "shoulder_l": (20, 0, 10),
              "elbow_l": (85, 0, 0), "head": (10, 0, 4)},
    "talk": {"shoulder_l": (22, 0, 10), "shoulder_r": (26, 0, 10), "elbow_l": (65, 0, 0),
             "elbow_r": (55, 0, 0), "head": (2, 4, 0)},
    "reach": {"shoulder_l": (90, 0, 4), "shoulder_r": (90, 0, 4), "elbow_l": (8, 0, 0), "elbow_r": (8, 0, 0),
              "spine": (10, 0, 0)},
}
# Cycles: a full cycle is two steps. ``stride`` is the ground a cycle covers
# (a share of the height), ``rate`` cycles a second in place.
ACTIONS = {"walk": {"stride": 0.82, "rate": 0.95}, "run": {"stride": 1.5, "rate": 1.45}}


def _cycle(name: str, phase: float) -> dict:
    s = math.sin(2 * math.pi * phase)
    c = math.cos(2 * math.pi * phase)
    if name == "walk":
        return {
            "hip_l": (24 * s, 0, 2), "hip_r": (-24 * s, 0, 2),
            "knee_l": (-max(0.0, 52 * math.sin(2 * math.pi * phase - 1.2)) - 4, 0, 0),
            "knee_r": (-max(0.0, -52 * math.sin(2 * math.pi * phase - 1.2)) - 4, 0, 0),
            "ankle_l": (6 * c, 0, 0), "ankle_r": (-6 * c, 0, 0),
            "shoulder_l": (-18 * s, 0, 6), "shoulder_r": (18 * s, 0, 6),
            "elbow_l": (14 + 8 * max(0.0, -s), 0, 0), "elbow_r": (14 + 8 * max(0.0, s), 0, 0),
            "spine": (3, 4 * s, 0), "chest": (0, -6 * s, 0),
            "drop": -0.012 * abs(c),
        }
    return {
        "hip_l": (42 * s, 0, 3), "hip_r": (-42 * s, 0, 3),
        "knee_l": (-max(0.0, 95 * math.sin(2 * math.pi * phase - 1.0)) - 15, 0, 0),
        "knee_r": (-max(0.0, -95 * math.sin(2 * math.pi * phase - 1.0)) - 15, 0, 0),
        "ankle_l": (12 * c, 0, 0), "ankle_r": (-12 * c, 0, 0),
        "shoulder_l": (-40 * s, 0, 10), "shoulder_r": (40 * s, 0, 10),
        "elbow_l": (85, 0, 0), "elbow_r": (85, 0, 0),
        "spine": (12, 6 * s, 0), "chest": (0, -10 * s, 0),
        "drop": -0.03 * abs(c) - 0.02,
    }


def pose_angles(name: str, phase: float = 0.0) -> dict:
    """The angles of a pose or of an action at ``phase`` (cycles)."""
    if name in ACTIONS:
        return _cycle(name, phase)
    if name not in POSES:
        raise ValueError(f"no pose '{name}'. The poses: {', '.join([*POSES, *ACTIONS])}")
    return POSES[name]


def blend(a: dict, b: dict, u: float) -> dict:
    out = {}
    for joint in (*JOINT_NAMES, "drop"):
        if joint == "drop":
            out["drop"] = a.get("drop", 0.0) + (b.get("drop", 0.0) - a.get("drop", 0.0)) * u
            continue
        va, vb = a.get(joint, (0, 0, 0)), b.get(joint, (0, 0, 0))
        out[joint] = tuple(x + (y - x) * u for x, y in zip(va, vb))
    return out


def _side(joint: str) -> int:
    return 1 if joint.endswith("_l") else -1 if joint.endswith("_r") else 0


def _quat(axis: tuple[float, float, float], deg: float) -> np.ndarray:
    a = math.radians(deg) / 2
    return np.array([axis[0] * math.sin(a), axis[1] * math.sin(a), axis[2] * math.sin(a), math.cos(a)])


def _qmul(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return np.array([aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
                     aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz])


def _qrot(q: np.ndarray, v: np.ndarray) -> np.ndarray:
    u = q[:3]
    return v + 2 * np.cross(u, np.cross(u, v) + q[3] * v)


_DIRECTION = {j[0]: j[5] for j in JOINTS}


def joint_quats(angles: dict) -> dict[str, list[float]]:
    """Each joint's local turn as a quaternion ``[x, y, z, w]``."""
    out = {}
    for joint in JOINT_NAMES:
        pitch, yaw, roll = angles.get(joint, (0, 0, 0))
        down = _DIRECTION[joint] < 0
        side = _side(joint)
        q_pitch = _quat((1, 0, 0), -pitch if down else pitch)
        q_roll = _quat((0, 0, 1), roll * side if down and side else -roll)
        q_yaw = _quat((0, 1, 0), yaw)
        out[joint] = [round(float(v), 7) for v in _qmul(_qmul(q_roll, q_pitch), q_yaw)]
    return out


def skeleton(height: float) -> list[dict]:
    """The joints the page builds, in metres."""
    return [{"name": name, "parent": parent, "offset": [v * height for v in offset],
             "bone": length * height, "radius": radius * height, "dir": direction}
            for name, parent, offset, length, radius, direction in JOINTS]


def joint_points(height: float, quats: dict, drop: float) -> dict[str, np.ndarray]:
    """Where each joint is in the mannequin's own frame, and the head's
    centre, nose, eyes and ears for the pose pass."""
    world_q: dict[str, np.ndarray] = {}
    world_p: dict[str, np.ndarray] = {}
    for name, parent, offset, _length, _radius, _direction in JOINTS:
        q = np.array(quats[name])
        off = np.array(offset) * height
        if parent is None:
            world_p[name] = off + np.array([0.0, drop * height, 0.0])
            world_q[name] = q
        else:
            world_p[name] = world_p[parent] + _qrot(world_q[parent], off)
            world_q[name] = _qmul(world_q[parent], q)
    head_q = world_q["head"]
    centre = world_p["head"] + _qrot(head_q, np.array([0.0, HEAD_RADIUS * height, 0.0]))
    r = HEAD_RADIUS * height
    world_p["head_centre"] = centre
    world_p["nose"] = centre + _qrot(head_q, np.array([0.0, 0.0, r]))
    world_p["eye_l"] = centre + _qrot(head_q, np.array([0.35 * r, 0.25 * r, 0.85 * r]))
    world_p["eye_r"] = centre + _qrot(head_q, np.array([-0.35 * r, 0.25 * r, 0.85 * r]))
    world_p["ear_l"] = centre + _qrot(head_q, np.array([r, 0.0, 0.0]))
    world_p["ear_r"] = centre + _qrot(head_q, np.array([-r, 0.0, 0.0]))
    return world_p
