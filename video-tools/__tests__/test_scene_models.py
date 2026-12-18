"""Model files and the mannequin: each format is read, measured and split
into its parts, and the mannequin's poses put its joints where a body has
them.

The fixtures are written here, by code, so no model file sits in git: a box
in each format, and a model of two parts where the format has parts.
"""

import asyncio
import base64
import json
import math
import struct
import time
import zipfile
from pathlib import Path

import numpy as np
import pytest

from conftest import same_path

import motion
from motion_engine import models as models_mod
from motion_engine import page as page_mod
from motion_engine import scene as scene_mod
from motion_engine import scene_render
from test_motion_contract import needs_browser


def box_tris(lo, hi):
    """The twelve triangles of a box, wound outwards."""
    x0, y0, z0 = lo
    x1, y1, z1 = hi
    v = [(x, y, z) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)]
    quads = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    out = []
    for a, b, c, d in quads:
        out += [(v[a], v[b], v[c]), (v[a], v[c], v[d])]
    return out


def write_stl(path: Path, tris) -> Path:
    with open(path, "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", len(tris)))
        for a, b, c in tris:
            n = np.cross(np.subtract(b, a), np.subtract(c, a))
            n = n / (np.linalg.norm(n) or 1)
            fh.write(struct.pack("<12fH", *n, *a, *b, *c, 0))
    return path


def write_obj(path: Path, groups: dict) -> Path:
    lines, base = [], 1
    for name, tris in groups.items():
        lines.append(f"o {name}")
        for tri in tris:
            for p in tri:
                lines.append("v {:g} {:g} {:g}".format(*p))
        for k in range(len(tris)):
            i = base + 3 * k
            lines.append(f"f {i} {i + 1} {i + 2}")
        base += 3 * len(tris)
    path.write_text("\n".join(lines) + "\n")
    return path


def write_ply(path: Path, tris) -> Path:
    verts = [p for tri in tris for p in tri]
    head = ["ply", "format ascii 1.0", f"element vertex {len(verts)}", "property float x", "property float y",
            "property float z", f"element face {len(tris)}", "property list uchar int vertex_indices", "end_header"]
    body = ["{:g} {:g} {:g}".format(*p) for p in verts] + [f"3 {3 * k} {3 * k + 1} {3 * k + 2}"
                                                         for k in range(len(tris))]
    path.write_text("\n".join(head + body) + "\n")
    return path


def write_3mf(path: Path, objects: dict) -> Path:
    """A 3MF in millimetres with one build item per object."""
    res, build = [], []
    for k, (name, tris) in enumerate(objects.items(), start=1):
        verts = [p for tri in tris for p in tri]
        vx = "".join(f'<vertex x="{x:g}" y="{y:g}" z="{z:g}"/>' for x, y, z in verts)
        tx = "".join(f'<triangle v1="{3 * i}" v2="{3 * i + 1}" v3="{3 * i + 2}"/>' for i in range(len(tris)))
        res.append(f'<object id="{k}" name="{name}" type="model"><mesh><vertices>{vx}</vertices>'
                   f"<triangles>{tx}</triangles></mesh></object>")
        build.append(f'<item objectid="{k}"/>')
    model = ('<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
             f"<resources>{''.join(res)}</resources><build>{''.join(build)}</build></model>")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="'
                   'application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" '
                   'ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" '
                   'Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
                   "</Relationships>")
        z.writestr("3D/3dmodel.model", model)
    return path


def write_glb(path: Path, parts: dict, colours: dict | None = None) -> Path:
    """A glTF binary in metres: one node and mesh per part. ``colours``
    gives a part a material of its own, ``[r, g, b, a]`` (a below 1 blends)."""
    bin_ = bytearray()
    views, accessors, meshes, nodes, materials = [], [], [], [], []
    for k, (name, tris) in enumerate(parts.items()):
        verts = np.array([p for tri in tris for p in tri], dtype="<f4")
        idx = np.arange(len(verts), dtype="<u2")
        for data, target in ((verts.tobytes(), 34962), (idx.tobytes(), 34963)):
            while len(bin_) % 4:
                bin_.append(0)
            views.append({"buffer": 0, "byteOffset": len(bin_), "byteLength": len(data), "target": target})
            bin_ += data
        accessors.append({"bufferView": 2 * k, "componentType": 5126, "count": len(verts), "type": "VEC3",
                          "min": verts.min(axis=0).tolist(), "max": verts.max(axis=0).tolist()})
        accessors.append({"bufferView": 2 * k + 1, "componentType": 5123, "count": len(idx), "type": "SCALAR"})
        primitive = {"attributes": {"POSITION": 2 * k}, "indices": 2 * k + 1}
        if colours and name in colours:
            rgba = colours[name]
            primitive["material"] = len(materials)
            materials.append({"pbrMetallicRoughness": {"baseColorFactor": rgba, "metallicFactor": 0},
                              **({"alphaMode": "BLEND"} if rgba[3] < 1 else {})})
        meshes.append({"primitives": [primitive]})
        nodes.append({"mesh": k, "name": name})
    gltf = {"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": list(range(len(nodes)))}],
            "nodes": nodes, "meshes": meshes, "accessors": accessors, "bufferViews": views,
            "buffers": [{"byteLength": len(bin_)}], **({"materials": materials} if materials else {})}
    js = json.dumps(gltf).encode()
    js += b" " * (-len(js) % 4)
    bin_ += b"\0" * (-len(bin_) % 4)
    body = struct.pack("<I4s", len(js), b"JSON") + js + struct.pack("<I4s", len(bin_), b"BIN\0") + bytes(bin_)
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body)
    return path


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch):
    for mod in (motion, models_mod, scene_render):
        monkeypatch.setattr(mod, "_resolve_path", same_path)


def measured(scene: dict) -> dict:
    """The page's measures of a scene, and the scene checked and resolved."""
    async def main():
        normal = scene_mod.normalize(scene)
        hdri, _ = await scene_render.sources(normal, None)
        found, _ = await scene_render.measure(normal, hdri, time.monotonic() + 120)
        return found
    return asyncio.run(main())


def scene_of(*objects, **extra) -> dict:
    return {"duration": 1, "fps": 4, "size": [160, 90], "objects": list(objects),
            "camera": {"target": objects[0]["id"], "start": {"distance": 3}}, **extra}


def fixture_of(tmp_path, fmt: str) -> Path:
    """A box 40 by 10 by 20 in each format, its first bytes and its
    structure true to it."""
    tris = box_tris((0, 0, 0), (40, 10, 20))
    return {"glb": lambda: write_glb(tmp_path / "box.glb", {"box": tris}),
            "3mf": lambda: write_3mf(tmp_path / "box.3mf", {"box": tris}),
            "ply": lambda: write_ply(tmp_path / "box.ply", tris),
            "obj": lambda: write_obj(tmp_path / "box.obj", {"box": tris}),
            "stl": lambda: write_stl(tmp_path / "box.stl", tris)}[fmt]()


@pytest.mark.parametrize("fmt", ["glb", "3mf", "ply", "obj", "stl"])
def test_each_format_is_known_by_its_bytes_and_counted(tmp_path, fmt):
    path = fixture_of(tmp_path, fmt)
    found = asyncio.run(models_mod.resolve_file(str(path), None, "objects[0]"))
    assert found["format"] == fmt and found["container"] == str(path) and found["triangles"] == 12


@pytest.mark.parametrize(("suffix", "head"), [(".glb", b"glTF\x02\0\0\0"), (".3mf", b"PK\x03\x04")])
def test_a_file_that_is_only_its_first_bytes_is_refused(tmp_path, suffix, head):
    path = tmp_path / ("box" + suffix)
    path.write_bytes(head + b"\0" * 40)
    with pytest.raises(ValueError, match="does not read as a"):
        asyncio.run(models_mod.resolve_file(str(path), None, "objects[0]"))


def test_a_file_that_is_not_its_format_is_refused_by_its_name(tmp_path):
    path = tmp_path / "fake.glb"
    path.write_bytes(b"<html>not a model</html>")
    with pytest.raises(ValueError, match=r"fake\.glb does not read as a \.glb file"):
        asyncio.run(models_mod.resolve_file(str(path), None, "objects[0]"))


def test_a_missing_file_a_gltf_and_an_unknown_kind_are_refused(tmp_path):
    with pytest.raises(ValueError, match="no model file at"):
        asyncio.run(models_mod.resolve_file(str(tmp_path / "gone.stl"), None, "o"))
    with pytest.raises(ValueError, match="Export it as one .glb"):
        asyncio.run(models_mod.resolve_file("a.gltf", None, "o"))
    with pytest.raises(ValueError, match="not a model file the tool reads"):
        asyncio.run(models_mod.resolve_file("a.fbx", None, "o"))


def test_a_relative_model_path_is_beside_the_scene_file(tmp_path):
    write_stl(tmp_path / "part.stl", box_tris((0, 0, 0), (1, 1, 1)))
    found = asyncio.run(models_mod.resolve_file("part.stl", str(tmp_path), "o"))
    assert found["container"] == str(tmp_path / "part.stl")


def test_a_file_past_the_limit_is_refused_before_any_browser(tmp_path, monkeypatch):
    write_stl(tmp_path / "big.stl", box_tris((0, 0, 0), (1, 1, 1)))
    monkeypatch.setattr(models_mod, "MODEL_MAX_BYTES", 100)
    with pytest.raises(ValueError, match="a model file is"):
        asyncio.run(models_mod.resolve_file(str(tmp_path / "big.stl"), None, "o"))


def test_every_file_of_a_scene_is_resolved_before_the_page_loads(tmp_path, monkeypatch):
    """Every fault of the scene's files is said at once, and no browser
    starts."""
    async def no_browser(*args, **kwargs):
        raise AssertionError("a browser started")
    monkeypatch.setattr(motion, "_launch", no_browser)
    write_stl(tmp_path / "ok.stl", box_tris((0, 0, 0), (1, 1, 1)))
    text = asyncio.run(scene_render.handle_render_scene({"scene": scene_of(
        {"id": "a", "kind": "model", "src": str(tmp_path / "ok.stl")},
        {"id": "b", "kind": "model", "src": str(tmp_path / "gone.stl")},
        {"id": "c", "kind": "model", "src": str(tmp_path / "gone.obj")}), "output_path": str(tmp_path / "x.mp4")}))
    assert text.startswith("Error: the scene has 2 faults:")
    assert "objects[1] 'b'.src: no model file at" in text and "objects[2] 'c'.src" in text


# ------------------------------------------------------------- mannequin


def test_every_pose_and_action_turns_each_joint_by_a_unit_quaternion():
    for name in [*models_mod.POSES, *models_mod.ACTIONS]:
        for phase in (0.0, 0.25, 0.6):
            quats = models_mod.joint_quats(models_mod.pose_angles(name, phase))
            assert set(quats) == set(models_mod.JOINT_NAMES)
            for q in quats.values():
                assert abs(np.linalg.norm(q) - 1) < 1e-6


def test_a_standing_figure_has_its_head_at_its_height_and_its_feet_on_the_ground():
    angles = models_mod.pose_angles("stand")
    pts = models_mod.joint_points(1.8, models_mod.joint_quats(angles), angles.get("drop", 0.0))
    top = pts["head_centre"][1] + models_mod.HEAD_RADIUS * 1.8
    assert top == pytest.approx(1.8, abs=0.01)
    assert 0.0 < pts["ankle_l"][1] < 0.08 and abs(pts["ankle_l"][1] - pts["ankle_r"][1]) < 1e-9
    assert pts["shoulder_l"][0] > 0 > pts["shoulder_r"][0]
    assert pts["nose"][2] > pts["head_centre"][2]


def test_poses_move_the_limbs_the_way_their_names_say():
    def points(name):
        a = models_mod.pose_angles(name)
        return models_mod.joint_points(1.75, models_mod.joint_quats(a), a.get("drop", 0.0))
    stand, t_pose, sit, point, wave = (points(n) for n in ("stand", "t_pose", "sit", "point", "wave"))
    # Arms straight out to the sides.
    assert t_pose["wrist_l"][0] > 0.6 and t_pose["wrist_r"][0] < -0.6
    assert abs(t_pose["wrist_l"][1] - t_pose["shoulder_l"][1]) < 0.02
    # Sitting lowers the hips and brings the knees forward.
    assert sit["hips"][1] < stand["hips"][1] - 0.35 and sit["knee_l"][2] > 0.3
    # Pointing puts the right hand in front at shoulder height.
    assert point["wrist_r"][2] > 0.45 and abs(point["wrist_r"][1] - point["shoulder_r"][1]) < 0.1
    # Waving raises the right hand above the head.
    assert wave["wrist_r"][1] > wave["head_centre"][1]


def test_a_walk_swings_the_legs_in_turn_and_its_cycle_repeats():
    def ankle_z(phase):
        a = models_mod.pose_angles("walk", phase)
        p = models_mod.joint_points(1.75, models_mod.joint_quats(a), a["drop"])
        return p["ankle_l"][2], p["ankle_r"][2]
    l0, r0 = ankle_z(0.25)
    l1, r1 = ankle_z(0.75)
    assert l0 > 0.1 > -0.1 > r0 and r1 > 0.1 > -0.1 > l1
    assert ankle_z(0.1) == pytest.approx(ankle_z(1.1))


def test_an_unknown_pose_names_the_poses():
    with pytest.raises(ValueError, match="no pose 'dance'. The poses: stand"):
        models_mod.pose_angles("dance")


# ------------------------------------------------------------ in the page


@needs_browser
def test_each_format_is_read_measured_and_fitted(tmp_path):
    """A box 40 mm along x, 10 along y and 20 along z in each format
    stands on its origin at its real size; a file whose up is z is turned
    so its z is up."""
    tris = box_tris((5, 5, 5), (45, 15, 25))
    scene = scene_of(
        {"id": "stl", "kind": "model", "src": str(write_stl(tmp_path / "b.stl", tris)), "up": "y"},
        {"id": "stlz", "kind": "model", "src": str(write_stl(tmp_path / "z.stl", tris))},
        {"id": "obj", "kind": "model", "src": str(write_obj(tmp_path / "b.obj", {"b": tris})), "units": "mm"},
        {"id": "ply", "kind": "model", "src": str(write_ply(tmp_path / "b.ply", tris)), "units": "mm"},
        {"id": "3mf", "kind": "model", "src": str(write_3mf(tmp_path / "b.3mf", {"b": tris}))},
        {"id": "glb", "kind": "model", "src": str(write_glb(tmp_path / "b.glb", {"b": [
            tuple(tuple(v / 1000 for v in p) for p in tri) for tri in tris]}))},
        {"id": "fit", "kind": "model", "src": str(tmp_path / "b.stl"), "up": "y", "fit": {"height": 1.0}},
    )
    facts = measured(scene)
    def size(oid):
        lo, hi = (np.array(v) for v in facts[oid]["box"])
        return hi - lo, lo
    for oid in ("stl", "obj", "ply", "glb"):
        dims, lo = size(oid)
        assert dims == pytest.approx([0.04, 0.01, 0.02], abs=1e-6), oid
        assert lo[1] == pytest.approx(0, abs=1e-6) and (lo[0] + dims[0] / 2) == pytest.approx(0, abs=1e-6)
    for oid in ("stlz", "3mf"):
        dims, _ = size(oid)
        assert dims == pytest.approx([0.04, 0.02, 0.01], abs=1e-6), oid
    dims, _ = size("fit")
    assert dims == pytest.approx([4.0, 1.0, 2.0], abs=1e-6)
    assert facts["fit"]["fitted"]["scale"] == pytest.approx(0.1)


@needs_browser
def test_the_parts_of_a_file_are_named_and_measured(tmp_path):
    two = {"lid": box_tris((0, 0, 30), (40, 40, 40)), "body": box_tris((0, 0, 0), (40, 40, 28))}
    scene = scene_of(
        {"id": "m3", "kind": "model", "src": str(write_3mf(tmp_path / "two.3mf", two))},
        {"id": "obj", "kind": "model", "src": str(write_obj(tmp_path / "two.obj", two)), "units": "mm",
         "up": "z"},
        {"id": "glb", "kind": "model", "src": str(write_glb(tmp_path / "two.glb", {
            k: [tuple(tuple(v / 1000 for v in p) for p in tri) for tri in t] for k, t in two.items()})),
         "up": "z"},
    )
    facts = measured(scene)
    for oid in ("obj", "glb"):
        parts = {p["name"]: p for p in facts[oid]["parts"]}
        assert set(parts) == {"lid", "body"}, oid
        assert parts["lid"]["box"][0][1] == pytest.approx(0.030, abs=1e-6)
        assert parts["body"]["box"][1][1] == pytest.approx(0.028, abs=1e-6)
    assert len(facts["m3"]["parts"]) == 2


@needs_browser
def test_a_file_the_loader_cannot_read_is_the_renders_error_with_its_name(tmp_path):
    """A .glb whose description is sound and whose data is cut short: it
    passes the checks before the browser, and the loader's failure names
    it."""
    good = write_glb(tmp_path / "good.glb", {"box": box_tris((0, 0, 0), (1, 1, 1))}).read_bytes()
    length = struct.unpack_from("<I", good, 12)[0]
    bad = tmp_path / "bad.glb"
    bad.write_bytes(good[:20 + length + 8 + 16])
    text = asyncio.run(scene_render.handle_render_scene({"scene": scene_of(
        {"id": "m", "kind": "model", "src": str(bad)}), "output_path": str(tmp_path / "x.mp4")}))
    assert text.startswith("Error: the page failed while it got ready: ") and "bad.glb could not be read" in text
    assert not (tmp_path / "x.mp4").exists()


@needs_browser
def test_a_mannequin_measures_its_height():
    facts = measured(scene_of({"id": "p", "kind": "mannequin", "height": 1.7}))
    lo, hi = (np.array(v) for v in facts["p"]["box"])
    assert hi[1] == pytest.approx(1.7, abs=0.012) and lo[1] == pytest.approx(0.0, abs=0.005)
    assert math.isclose(lo[0] + hi[0], 0, abs_tol=0.01)


def test_an_hdri_or_an_asset_is_a_name_of_the_archives_list_never_a_path(tmp_path, monkeypatch):
    (tmp_path / "hdri").mkdir()
    (tmp_path / "secret.hdr").write_bytes(b"#?RADIANCE\n")
    (tmp_path / "models").mkdir()
    (tmp_path / "x.glb").write_bytes(b"glTF")
    (tmp_path / "index.json").write_text(json.dumps({"assets": []}))
    monkeypatch.setenv("VIDEO_TOOLS_ASSETS_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="no HDRI '../secret'"):
        models_mod.hdri("../secret", "hdri")
    with pytest.raises(ValueError, match="no asset '../x'"):
        models_mod.model_asset("../x", "o")
    with pytest.raises(scene_mod.SceneError, match="the name of an HDRI"):
        scene_mod.normalize(scene_of({"id": "a", "kind": "box", "size": [1, 1, 1]}, hdri="../secret"))


# ------------------------------------------------------------ compressed files and the limits

# The two-part box above (a lid of 0.04 x 0.01 x 0.04 m over a body of
# 0.04 x 0.028 x 0.04 m) compressed by gltf-transform 4 ("draco" and
# "meshopt"), kept as text: the loaders' decoders are the kit's.
DRACO_GLB = (
    "Z2xURgIAAABIBQAAXAQAAEpTT057ImFzc2V0Ijp7ImdlbmVyYXRvciI6ImdsVEYtVHJhbnNmb3JtIHY0LjUuMSIsInZlcnNpb24iOiIyLjAifS"
    "wiYWNjZXNzb3JzIjpbeyJ0eXBlIjoiU0NBTEFSIiwiY29tcG9uZW50VHlwZSI6NTEyMywiY291bnQiOjM2fSx7InR5cGUiOiJWRUMzIiwiY29t"
    "cG9uZW50VHlwZSI6NTEyNiwiY291bnQiOjgsIm1heCI6WzAuMDM5OTk5OTk5MTA1OTMwMzMsMC4wMzk5OTk5OTkxMDU5MzAzMywwLjAzOTk5OT"
    "k5OTEwNTkzMDMzXSwibWluIjpbMCwwLjAyOTk5OTk5OTMyOTQ0Nzc0NiwwXX0seyJ0eXBlIjoiU0NBTEFSIiwiY29tcG9uZW50VHlwZSI6NTEy"
    "MywiY291bnQiOjM2fSx7InR5cGUiOiJWRUMzIiwiY29tcG9uZW50VHlwZSI6NTEyNiwiY291bnQiOjgsIm1heCI6WzAuMDM5OTk5OTk5MTA1OT"
    "MwMzMsMC4wMjgwMDAwMDA4NjQyNjczNSwwLjAzOTk5OTk5OTEwNTkzMDMzXSwibWluIjpbMCwwLDBdfV0sImJ1ZmZlclZpZXdzIjpbeyJidWZm"
    "ZXIiOjAsImJ5dGVPZmZzZXQiOjAsImJ5dGVMZW5ndGgiOjEwM30seyJidWZmZXIiOjAsImJ5dGVPZmZzZXQiOjEwMywiYnl0ZUxlbmd0aCI6MT"
    "AyfV0sImJ1ZmZlcnMiOlt7ImJ5dGVMZW5ndGgiOjIwNX1dLCJtZXNoZXMiOlt7InByaW1pdGl2ZXMiOlt7ImF0dHJpYnV0ZXMiOnsiUE9TSVRJ"
    "T04iOjF9LCJtb2RlIjo0LCJpbmRpY2VzIjowLCJleHRlbnNpb25zIjp7IktIUl9kcmFjb19tZXNoX2NvbXByZXNzaW9uIjp7ImJ1ZmZlclZpZX"
    "ciOjAsImF0dHJpYnV0ZXMiOnsiUE9TSVRJT04iOjB9fX19XX0seyJwcmltaXRpdmVzIjpbeyJhdHRyaWJ1dGVzIjp7IlBPU0lUSU9OIjozfSwi"
    "bW9kZSI6NCwiaW5kaWNlcyI6MiwiZXh0ZW5zaW9ucyI6eyJLSFJfZHJhY29fbWVzaF9jb21wcmVzc2lvbiI6eyJidWZmZXJWaWV3IjoxLCJhdH"
    "RyaWJ1dGVzIjp7IlBPU0lUSU9OIjowfX19fV19XSwibm9kZXMiOlt7Im5hbWUiOiJsaWQiLCJtZXNoIjowfSx7Im5hbWUiOiJib2R5IiwibWVz"
    "aCI6MX1dLCJzY2VuZXMiOlt7Im5vZGVzIjpbMCwxXX1dLCJzY2VuZSI6MCwiZXh0ZW5zaW9uc1VzZWQiOlsiS0hSX2RyYWNvX21lc2hfY29tcH"
    "Jlc3Npb24iXSwiZXh0ZW5zaW9uc1JlcXVpcmVkIjpbIktIUl9kcmFjb19tZXNoX2NvbXByZXNzaW9uIl19ICDQAAAAQklOAERSQUNPAgIBAQAA"
    "AAgMAAsAAANfSxUBARAB/wAAAQAJAwAAAgEBAQAPAwEYAQgnARgBCAQARJCXAQAAwAAAAPx/ACAA/j8AgAD4/wIAAgAAAAD/PwAAAAAAAI/C9T"
    "wAAAAACtcjPQ5EUkFDTwICAQEAAAAIDAALAAADX0sVAQEQAf8AAAEACQMAAAIBAQEADwMBGAEIKwEgBACKU4IBAM7MAAAAQDMBAAEAzQQAIACU"
    "mQIABAAAAAD/PwAAAAAAAAAAAAAAAAAACtcjPQ4AAAA="
)
MESHOPT_GLB = (
    "Z2xURgIAAADgCAAAbAcAAEpTT057ImFzc2V0Ijp7ImdlbmVyYXRvciI6ImdsVEYtVHJhbnNmb3JtIHY0LjUuMSIsInZlcnNpb24iOiIyLjAifS"
    "wiYWNjZXNzb3JzIjpbeyJ0eXBlIjoiU0NBTEFSIiwiY29tcG9uZW50VHlwZSI6NTEyMywiY291bnQiOjM2LCJub3JtYWxpemVkIjpmYWxzZSwi"
    "Ynl0ZU9mZnNldCI6MCwiYnVmZmVyVmlldyI6MH0seyJ0eXBlIjoiVkVDMyIsImNvbXBvbmVudFR5cGUiOjUxMjIsImNvdW50IjozNiwibWF4Ij"
    "pbMzI3NjcsODE5MywzMjc2N10sIm1pbiI6Wy0zMjc2NywtODE5MywtMzI3NjddLCJub3JtYWxpemVkIjp0cnVlLCJieXRlT2Zmc2V0IjowLCJi"
    "dWZmZXJWaWV3IjoxfSx7InR5cGUiOiJWRUMzIiwiY29tcG9uZW50VHlwZSI6NTEyMiwiY291bnQiOjM2LCJtYXgiOlszMjc2NywyMjkzOCwzMj"
    "c2N10sIm1pbiI6Wy0zMjc2NywtMjI5MzgsLTMyNzY3XSwibm9ybWFsaXplZCI6dHJ1ZSwiYnl0ZU9mZnNldCI6MCwiYnVmZmVyVmlldyI6Mn1d"
    "LCJidWZmZXJWaWV3cyI6W3siYnVmZmVyIjoxLCJieXRlT2Zmc2V0IjowLCJieXRlTGVuZ3RoIjo3MiwidGFyZ2V0IjozNDk2MywiZXh0ZW5zaW"
    "9ucyI6eyJFWFRfbWVzaG9wdF9jb21wcmVzc2lvbiI6eyJidWZmZXIiOjAsImJ5dGVPZmZzZXQiOjAsImJ5dGVMZW5ndGgiOjI5LCJtb2RlIjoi"
    "VFJJQU5HTEVTIiwiYnl0ZVN0cmlkZSI6MiwiY291bnQiOjM2fX19LHsiYnVmZmVyIjoxLCJieXRlT2Zmc2V0Ijo3MiwiYnl0ZUxlbmd0aCI6Mj"
    "g4LCJ0YXJnZXQiOjM0OTYyLCJieXRlU3RyaWRlIjo4LCJleHRlbnNpb25zIjp7IkVYVF9tZXNob3B0X2NvbXByZXNzaW9uIjp7ImJ1ZmZlciI6"
    "MCwiYnl0ZU9mZnNldCI6MzIsImJ5dGVMZW5ndGgiOjE1MiwibW9kZSI6IkFUVFJJQlVURVMiLCJieXRlU3RyaWRlIjo4LCJjb3VudCI6MzZ9fX"
    "0seyJidWZmZXIiOjEsImJ5dGVPZmZzZXQiOjM2MCwiYnl0ZUxlbmd0aCI6Mjg4LCJ0YXJnZXQiOjM0OTYyLCJieXRlU3RyaWRlIjo4LCJleHRl"
    "bnNpb25zIjp7IkVYVF9tZXNob3B0X2NvbXByZXNzaW9uIjp7ImJ1ZmZlciI6MCwiYnl0ZU9mZnNldCI6MTg0LCJieXRlTGVuZ3RoIjoxNTgsIm"
    "1vZGUiOiJBVFRSSUJVVEVTIiwiYnl0ZVN0cmlkZSI6OCwiY291bnQiOjM2fX19XSwiYnVmZmVycyI6W3siYnl0ZUxlbmd0aCI6MzQ0fSx7ImJ5"
    "dGVMZW5ndGgiOjY0OCwiZXh0ZW5zaW9ucyI6eyJFWFRfbWVzaG9wdF9jb21wcmVzc2lvbiI6eyJmYWxsYmFjayI6dHJ1ZX19fV0sIm1lc2hlcy"
    "I6W3sicHJpbWl0aXZlcyI6W3siYXR0cmlidXRlcyI6eyJQT1NJVElPTiI6MX0sIm1vZGUiOjQsImluZGljZXMiOjB9XX0seyJwcmltaXRpdmVz"
    "IjpbeyJhdHRyaWJ1dGVzIjp7IlBPU0lUSU9OIjoyfSwibW9kZSI6NCwiaW5kaWNlcyI6MH1dfV0sIm5vZGVzIjpbeyJuYW1lIjoibGlkIiwidH"
    "JhbnNsYXRpb24iOlswLjAxOTk5OTk5OTU1Mjk2NTE2NCwwLjAzNDk5OTk5OTIxNzY4OTA0LDAuMDE5OTk5OTk5NTUyOTY1MTY0XSwic2NhbGUi"
    "OlswLjAxOTk5OTk5OTU1Mjk2NTE2NCwwLjAxOTk5OTk5OTU1Mjk2NTE2NCwwLjAxOTk5OTk5OTU1Mjk2NTE2NF0sIm1lc2giOjB9LHsibmFtZS"
    "I6ImJvZHkiLCJ0cmFuc2xhdGlvbiI6WzAuMDE5OTk5OTk5NTUyOTY1MTY0LDAuMDE0MDAwMDAwNDMyMTMzNjc1LDAuMDE5OTk5OTk5NTUyOTY1"
    "MTY0XSwic2NhbGUiOlswLjAxOTk5OTk5OTU1Mjk2NTE2NCwwLjAxOTk5OTk5OTU1Mjk2NTE2NCwwLjAxOTk5OTk5OTU1Mjk2NTE2NF0sIm1lc2"
    "giOjF9XSwic2NlbmVzIjpbeyJub2RlcyI6WzAsMV19XSwic2NlbmUiOjAsImV4dGVuc2lvbnNVc2VkIjpbIkVYVF9tZXNob3B0X2NvbXByZXNz"
    "aW9uIiwiS0hSX21lc2hfcXVhbnRpemF0aW9uIl0sImV4dGVuc2lvbnNSZXF1aXJlZCI6WyJFWFRfbWVzaG9wdF9jb21wcmVzc2lvbiIsIktIUl"
    "9tZXNoX3F1YW50aXphdGlvbiJdfSAgWAEAAEJJTgDh8PDw8PDw8PDw8PDwAHaHVmd4qYZliWiYAWkAAAAAAKAZAAwA8wMEAwQ0ADQwQDQwQz8A"
    "AAAEAwQVAAQAkmBkhkkmAAAAGgBDQDQDQwAAAEAAADQDQwD8AAAABAMEFQ/PPwCCgYKBgoGCgQwA8/CCgYKBgoH8AAAAgoGCCgMENAA0MEA0ME"
    "MENAAAADAFEmBkhkkmAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGA/98BgAAAoBkADADzAwQDBDQANDBANDBDPwAAAAQDBBUABACSYGSG"
    "SSYAAAAVD88/AGhnaGdoZ2hnDADz8GhnaGdoZ/wAAABoZ2gVD88/AJmamZqZmpmaDADz8JmamZqZmvwAAACZmpkKAwQ0ADQwQDQwQwQ0AAAAMA"
    "USYGSGSSYABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAYBmpgGAAAAAAA=="
)


def write_skinned_glb(path: Path) -> Path:
    """A box 0.2 m wide and 0.4 m high, skinned to one bone at the file's
    origin: drawn where its own skeleton stands."""
    verts = np.array([p for tri in box_tris((-0.1, 0, -0.1), (0.1, 0.4, 0.1)) for p in tri], dtype="<f4")
    joints = np.zeros((len(verts), 4), dtype="<u2")
    weights = np.zeros((len(verts), 4), dtype="<f4")
    weights[:, 0] = 1.0
    ibm = np.eye(4, dtype="<f4").reshape(-1)
    bin_ = bytearray()
    views = []
    for data, target in ((verts.tobytes(), 34962), (joints.tobytes(), 34962), (weights.tobytes(), 34962),
                         (ibm.tobytes(), None)):
        view = {"buffer": 0, "byteOffset": len(bin_), "byteLength": len(data)}
        if target:
            view["target"] = target
        views.append(view)
        bin_ += data
    gltf = {"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1]}],
            "nodes": [{"name": "body", "mesh": 0, "skin": 0}, {"name": "bone"}],
            "skins": [{"joints": [1], "inverseBindMatrices": 3}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": len(verts), "type": "VEC3",
                 "min": verts.min(axis=0).tolist(), "max": verts.max(axis=0).tolist()},
                {"bufferView": 1, "componentType": 5123, "count": len(verts), "type": "VEC4"},
                {"bufferView": 2, "componentType": 5126, "count": len(verts), "type": "VEC4"},
                {"bufferView": 3, "componentType": 5126, "count": 1, "type": "MAT4"}],
            "bufferViews": views, "buffers": [{"byteLength": len(bin_)}]}
    js = json.dumps(gltf).encode()
    js += b" " * (-len(js) % 4)
    bin_ += b"\0" * (-len(bin_) % 4)
    body = struct.pack("<I4s", len(js), b"JSON") + js + struct.pack("<I4s", len(bin_), b"BIN\0") + bytes(bin_)
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body)
    return path


@pytest.mark.parametrize("fmt", ["obj", "ply", "stl", "3mf", "glb"])
def test_a_file_that_would_draw_past_the_triangle_budget_is_refused_before_any_browser(tmp_path, monkeypatch, fmt):
    """Counted from the file itself: an OBJ's and a PLY's faces after the
    fan, an STL's header, a 3MF's triangles, a GLB's accessors."""
    monkeypatch.setattr(models_mod, "TRIANGLES_MAX", 10)
    path = fixture_of(tmp_path, fmt)
    with pytest.raises(ValueError, match="holds more than .* triangles, and a scene draws 10 at most"):
        asyncio.run(models_mod.resolve_file(str(path), None, "objects[0]"))


def test_one_obj_face_fanned_far_is_counted_as_its_triangles(tmp_path, monkeypatch):
    monkeypatch.setattr(models_mod, "TRIANGLES_MAX", 1000)
    corners = 1500
    lines = [f"v {math.cos(k)} {math.sin(k)} 0" for k in range(corners)] + ["f " + " ".join(map(str, range(1, corners + 1)))]
    (tmp_path / "fan.obj").write_text("\n".join(lines) + "\n")
    with pytest.raises(ValueError, match="triangles"):
        asyncio.run(models_mod.resolve_file(str(tmp_path / "fan.obj"), None, "o"))


def test_a_3mf_that_unpacks_far_past_its_size_or_holds_too_many_files_is_refused(tmp_path, monkeypatch):
    bomb = tmp_path / "bomb.3mf"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", b"\0" * (8 * 1024 * 1024))
    assert bomb.stat().st_size < 100_000
    monkeypatch.setattr(models_mod, "ZIP_EXPANDED_MAX", 4 * 1024 * 1024)
    with pytest.raises(ValueError, match="unpacks to 8 MB, and a 3MF unpacks to 4 MB at most"):
        asyncio.run(models_mod.resolve_file(str(bomb), None, "o"))
    monkeypatch.setattr(models_mod, "ZIP_EXPANDED_MAX", 64 * 1024 * 1024)
    monkeypatch.setattr(models_mod, "ZIP_ENTRIES_MAX", 0)
    with pytest.raises(ValueError, match="holds 1 files, and a 3MF holds 0 at most"):
        asyncio.run(models_mod.resolve_file(str(bomb), None, "o"))


def test_a_glb_that_names_files_outside_it_is_refused_as_a_gltf_is(tmp_path):
    good = write_glb(tmp_path / "in.glb", {"b": box_tris((0, 0, 0), (1, 1, 1))}).read_bytes()
    length = struct.unpack_from("<I", good, 12)[0]
    gltf = json.loads(good[20:20 + length])
    gltf["buffers"][0]["uri"] = "side.bin"
    js = json.dumps(gltf).encode()
    js += b" " * (-len(js) % 4)
    rest = good[20 + length:]
    body = struct.pack("<I4s", len(js), b"JSON") + js + rest
    (tmp_path / "refs.glb").write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body)
    with pytest.raises(ValueError, match=r"names files outside it \(side.bin\)"):
        asyncio.run(models_mod.resolve_file(str(tmp_path / "refs.glb"), None, "o"))


@needs_browser
@pytest.mark.parametrize("name", ["DRACO_GLB", "MESHOPT_GLB"])
def test_a_compressed_glb_is_read_with_the_kits_decoders(tmp_path, name):
    path = tmp_path / f"{name.lower()}.glb"
    path.write_bytes(base64.b64decode(globals()[name]))
    facts = measured(scene_of({"id": "m", "kind": "model", "src": str(path)}))
    parts = {p["name"]: p for p in facts["m"]["parts"]}
    assert set(parts) == {"lid", "body"}
    assert parts["lid"]["box"][1][1] - parts["lid"]["box"][0][1] == pytest.approx(0.01, abs=1e-3)


def caps_scene(tmp_path, count: int) -> dict:
    files = [str(write_stl(tmp_path / f"p{k}.stl", box_tris((0, 0, 0), (10, 10, 10)))) for k in range(count)]
    return scene_of(*[{"id": f"p{k}", "kind": "model", "src": f} for k, f in enumerate(files)])


@pytest.mark.parametrize(("name", "value", "count", "said"), [
    ("MODELS_MAX", 1, 2, "the scene names 2 model files, and a scene shows 1 at most"),
    ("MODELS_MAX_BYTES", 1000, 2, "a scene shows 0 MB at most"),
    ("TRIANGLES_MAX", 20, 2, "the scene draws 24 triangles"),
])
def test_each_limit_of_a_scenes_files_is_refused_before_any_browser(tmp_path, monkeypatch, name, value, count, said):
    async def no_browser(*args, **kwargs):
        raise AssertionError("a browser started")
    monkeypatch.setattr(motion, "_launch", no_browser)
    monkeypatch.setattr(models_mod, name, value)
    text = asyncio.run(scene_render.handle_render_scene({"scene": caps_scene(tmp_path, count),
                                                         "output_path": str(tmp_path / "x.mp4")}))
    assert said in text, text


def prop_archive(tmp_path, monkeypatch, triangles: int) -> None:
    """An archive of one prop, ``pack/crate``, of so many triangles."""
    assets = tmp_path / "assets"
    (assets / "models" / "pack").mkdir(parents=True)
    tris = [((x * 0.001, 0, 0), (x * 0.001 + 0.001, 0, 0), (x * 0.001, 0.001, 0)) for x in range(triangles)]
    write_glb(assets / "models" / "pack" / "crate.glb", {"crate": tris})
    (assets / "index.json").write_text(json.dumps({"assets": [{"name": "models/pack/crate.glb", "kind": "model"}]}))
    monkeypatch.setenv("VIDEO_TOOLS_ASSETS_DIR", str(assets))


def test_two_hundred_copies_of_one_prop_past_the_bound_are_refused_before_any_browser(tmp_path, monkeypatch):
    """The bound counts what the page draws: each object, a prop shown
    200 times 200 times."""
    async def no_browser(*args, **kwargs):
        raise AssertionError("a browser started")
    monkeypatch.setattr(motion, "_launch", no_browser)
    prop_archive(tmp_path, monkeypatch, 5_100)
    crates = [{"id": f"c{i}", "kind": "model", "asset": "pack/crate", "at": [i % 20, i // 20]} for i in range(200)]
    text = asyncio.run(scene_render.handle_render_scene({"scene": scene_of(*crates),
                                                         "output_path": str(tmp_path / "x.mp4")}))
    assert text.startswith("Error: the scene draws 1,020,000 triangles, each object counted"), text
    assert "a scene draws 1,000,000 at most" in text
    fewer = scene_mod.normalize(scene_of(*crates[:190]))
    asyncio.run(scene_render.sources(fewer, None))


def test_a_file_shown_twice_and_every_primitive_count_toward_the_bound(tmp_path, monkeypatch):
    stl = str(write_stl(tmp_path / "p.stl", box_tris((0, 0, 0), (10, 10, 10))))
    monkeypatch.setattr(models_mod, "TRIANGLES_MAX", 20)
    once = scene_mod.normalize(scene_of({"id": "a", "kind": "model", "src": stl}))
    asyncio.run(scene_render.sources(once, None))
    twice = scene_mod.normalize(scene_of({"id": "a", "kind": "model", "src": stl},
                                         {"id": "b", "kind": "model", "src": stl, "at": [1, 0]}))
    with pytest.raises(scene_mod.SceneError, match="the scene draws 24 triangles"):
        asyncio.run(scene_render.sources(twice, None))
    monkeypatch.setattr(models_mod, "TRIANGLES_MAX", 10_000)
    shapes = scene_mod.normalize(scene_of({"id": "s", "kind": "sphere", "size": [1]},
                                          {"id": "m", "kind": "mannequin", "at": [2, 0]}))
    with pytest.raises(scene_mod.SceneError, match="the scene draws 10,480 triangles"):
        asyncio.run(scene_render.sources(shapes, None))


@needs_browser
def test_the_counts_of_what_the_page_draws_are_the_pages_own(tmp_path, monkeypatch):
    """Each kind the page builds draws the triangles the bound counts for it,
    and an archive prop the triangles of its file."""
    prop_archive(tmp_path, monkeypatch, 300)
    sizes = {"box": [1, 1, 1], "rounded_box": [1, 1, 1], "sphere": [1], "cylinder": [1, 1], "cone": [1, 1],
             "capsule": [0.5, 1], "torus": [1, 0.2], "plane": [1, 1]}
    kinds = [k for k in models_mod.DRAWN_TRIANGLES if k != "group"]
    objects = [{"id": k, "kind": k, "at": [2 * i, 0], **({"size": sizes[k]} if k in sizes else {})}
               for i, k in enumerate(kinds)]
    objects.append({"id": "crate", "kind": "model", "asset": "pack/crate", "at": [-2, 0]})
    facts = measured(scene_of(*objects))
    assert {k: facts[k]["tris"] for k in kinds} == {k: models_mod.DRAWN_TRIANGLES[k] for k in kinds}
    assert facts["crate"]["tris"] == 300 == models_mod.model_asset("pack/crate", "o")[1]


def test_an_asset_and_an_hdri_are_given_by_the_routes_address_never_as_data(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    (assets / "models" / "pack").mkdir(parents=True)
    (assets / "hdri").mkdir()
    write_glb(assets / "models" / "pack" / "crate.glb", {"crate": box_tris((0, 0, 0), (1, 1, 1))})
    (assets / "hdri" / "sky.hdr").write_bytes(b"#?RADIANCE\n")
    (assets / "index.json").write_text(json.dumps({"assets": [{"name": "models/pack/crate.glb", "kind": "model"},
                                                              {"name": "hdri/sky.hdr", "kind": "hdri"}]}))
    monkeypatch.setenv("VIDEO_TOOLS_ASSETS_DIR", str(assets))
    scene = scene_mod.normalize(scene_of({"id": "c", "kind": "model", "asset": "pack/crate"},
                                         light="outdoor", hdri="sky", style="showcase"))
    hdri, inputs = asyncio.run(scene_render.sources(scene, None))
    assert scene["objects"][0]["url"] == "/__kit__/assets/models/pack/crate.glb"
    assert hdri == "/__kit__/assets/hdri/sky.hdr" and inputs == set()
    origin = motion.ORIGIN
    assert page_mod.kit_file(origin + scene["objects"][0]["url"], origin).path == assets / "models/pack/crate.glb"
    assert page_mod.kit_file(origin + hdri, origin).path == assets / "hdri/sky.hdr"
    # A file the list names that the image does not carry is no asset.
    (assets / "hdri" / "sky.hdr").unlink()
    with pytest.raises(ValueError, match="no HDRI 'sky' in this image"):
        models_mod.hdri("sky", "hdri")


def test_a_scene_file_past_its_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_render, "SCENE_MAX_BYTES", 50)
    path = tmp_path / "big.json"
    path.write_text(json.dumps(scene_of({"id": "a", "kind": "box", "size": [1, 1, 1]})))
    text = asyncio.run(scene_render.handle_validate_scene({"scene_path": str(path)}))
    assert text.startswith("Error: ") and "the most a scene file holds" in text


def test_a_relative_model_is_asked_for_by_the_path_the_scene_named(tmp_path, monkeypatch):
    """Not the file's place in the tool: the route resolves the session's
    own path, as for any page, and that works for a paired computer's file."""
    async def beside(path, writing=False):
        return path if path.startswith("/") else str(tmp_path / path)
    for mod in (motion, models_mod, scene_render):
        monkeypatch.setattr(mod, "_resolve_path", beside)
    (tmp_path / "shots" / "parts").mkdir(parents=True)
    write_stl(tmp_path / "shots" / "parts" / "a.stl", box_tris((0, 0, 0), (10, 10, 10)))
    scene = scene_mod.normalize(scene_of({"id": "a", "kind": "model", "src": "parts/a.stl"}))
    _, inputs = asyncio.run(scene_render.sources(scene, "shots"))
    assert scene["objects"][0]["url"] == motion.ORIGIN + "/__page__/shots/parts/a.stl"
    assert inputs == {str(tmp_path / "shots" / "parts" / "a.stl")}
    with pytest.raises(scene_mod.SceneError, match="leaves the folders"):
        asyncio.run(scene_render.sources(scene_mod.normalize(scene_of(
            {"id": "a", "kind": "model", "src": "../../a.stl"})), "shots"))


def test_picture_sizes_are_read_from_their_first_bytes():
    from PIL import Image
    import io
    for fmt in ("PNG", "JPEG", "WEBP"):
        buf = io.BytesIO()
        Image.new("RGB", (123, 45)).save(buf, format=fmt)
        assert models_mod.picture_size(buf.getvalue()[:65536]) == (123, 45), fmt
    assert models_mod.picture_size(b"not a picture") is None


def test_a_glbs_pictures_are_counted_and_too_many_pixels_are_refused(tmp_path, monkeypatch):
    from PIL import Image
    import io
    buf = io.BytesIO()
    Image.new("RGB", (2000, 1000)).save(buf, format="PNG")
    png = buf.getvalue()
    good = write_glb(tmp_path / "plain.glb", {"b": box_tris((0, 0, 0), (1, 1, 1))}).read_bytes()
    length = struct.unpack_from("<I", good, 12)[0]
    gltf = json.loads(good[20:20 + length])
    bin_ = bytearray(good[20 + length + 8:])
    gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(bin_), "byteLength": len(png)})
    gltf["images"] = [{"bufferView": len(gltf["bufferViews"]) - 1, "mimeType": "image/png"}]
    bin_ += png + b"\0" * (-len(png) % 4)
    gltf["buffers"][0]["byteLength"] = len(bin_)
    js = json.dumps(gltf).encode()
    js += b" " * (-len(js) % 4)
    body = struct.pack("<I4s", len(js), b"JSON") + js + struct.pack("<I4s", len(bin_), b"BIN\0") + bytes(bin_)
    (tmp_path / "pic.glb").write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body)
    found = asyncio.run(models_mod.resolve_file(str(tmp_path / "pic.glb"), None, "o"))
    assert found["pixels"] == 2_000_000
    monkeypatch.setattr(models_mod, "PICTURE_PIXELS_MAX", 1_000_000)
    scene = scene_mod.normalize(scene_of({"id": "m", "kind": "model", "src": str(tmp_path / "pic.glb")}))
    with pytest.raises(scene_mod.SceneError, match="pictures of 2 megapixels, and a scene shows 1 at most"):
        asyncio.run(scene_render.sources(scene, None))
