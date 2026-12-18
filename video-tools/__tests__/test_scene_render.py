"""render_scene and validate_scene in a real browser: each pass, the
materials, WebGL refused, labels on their parts, the .glb, both styles end
to end, the contact sheet, and one memory claim at a time.

Scenes are tiny (160 by 90 pixels, a few frames) so each test is a few
seconds.
"""

import asyncio
import contextlib
import json
import os
import struct
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest

from conftest import HAVE_FFMPEG

import fftools
import motion
from motion_engine import camera as cam_mod
from motion_engine import models as models_mod
from motion_engine import page as page_mod
from motion_engine import scene as scene_mod
from motion_engine import scene_render
from test_motion_contract import needs_browser
from test_scene_models import box_tris, write_glb, write_stl

pytestmark = [needs_browser, pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")]

W, H = 160, 90


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch, tmp_path):
    """Absolute paths as given; a relative one in a workspace of its own,
    where no brand.json is, as the platform answers the session's."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def resolve(path, writing=False):
        return path if str(path).startswith("/") else str(workspace / path)
    for mod in (motion, models_mod, scene_render):
        monkeypatch.setattr(mod, "_resolve_path", resolve)


def frames_of(path: Path, w: int = W, h: int = H) -> np.ndarray:
    """Every frame of a clip as RGB, ``[n, h, w, 3]``."""
    raw = subprocess.run([os.environ["FFMPEG_PATH"], "-v", "error", "-i", str(path), "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w, 3)


def render(tmp_path, scene, name="clip", **kw) -> str:
    return asyncio.run(scene_render.handle_render_scene(
        {"scene": scene, "output_path": str(tmp_path / f"{name}.mp4"), **kw}))


def green_brand(tmp_path) -> str:
    """A brand file whose accent is pure green, for the labels' dot and bar."""
    path = tmp_path / "green.brand.json"
    path.write_text(json.dumps({"colors": {"accent": "#00ff00"}}))
    return str(path)


def two_boxes(**extra) -> dict:
    scene = {"duration": 0.5, "fps": 4, "size": [W, H], "objects": [
        {"id": "near", "kind": "box", "size": [0.6, 0.6, 0.6], "at": [-0.6, 0.8]},
        {"id": "far", "kind": "sphere", "size": 0.8, "at": [0.8, -1.2]}],
        "camera": {"target": [0, 0.3, 0], "start": {"distance": 4, "elevation": 12}}}
    scene.update(extra)
    return scene


def test_each_pass_draws_its_own_picture_of_the_same_frame(tmp_path):
    text = render(tmp_path, two_boxes(), passes=["clay", "depth", "normal", "id"], camera_json=True)
    assert text.startswith("Rendered scene (reference)"), text
    clay, depth, normal, ident = (frames_of(tmp_path / f"clip.{p}.mp4") for p in ("clay", "depth", "normal", "id"))
    assert len(clay) == len(depth) == len(ident) == 2
    ids = json.loads((tmp_path / "clip.ids.json").read_text())["objects"]
    hexes = {k: tuple(int(v[i:i + 2], 16) for i in (1, 3, 5)) for k, v in ids.items()}
    colours = {tuple(c) for c in ident[0].reshape(-1, 3)}
    # Lossless: each object is exactly its colour, on black.
    assert hexes["near"] in colours and hexes["far"] in colours and (0, 0, 0) in colours
    assert colours <= {*hexes.values(), (0, 0, 0)}
    near = np.all(ident[0] == hexes["near"], axis=2)
    far = np.all(ident[0] == hexes["far"], axis=2)
    # Near is white: the nearer object is brighter in the depth pass.
    assert depth[0][near].mean() > depth[0][far].mean() + 30
    # The normal pass's background is the flat normal, its objects are not.
    assert np.abs(normal[0][0, 0].astype(int) - [128, 128, 255]).max() <= 3
    assert normal[0][near].std(axis=0).max() > 10
    cams = json.loads((tmp_path / "clip.camera.json").read_text())
    assert len(cams["frames"]) == 2 and cams["width"] == W


@pytest.mark.parametrize("style", ["reference", "showcase"])
def test_a_scene_renders_the_same_twice(tmp_path, style):
    render(tmp_path, two_boxes(style=style), name="one")
    render(tmp_path, two_boxes(style=style), name="two")
    assert np.array_equal(frames_of(tmp_path / "one.mp4"), frames_of(tmp_path / "two.mp4"))


# The centre of a sphere of each preset in the studio light, and how far a
# render may drift from it.
GOLDEN = {
    "clay": (207, 197, 188), "plastic-matte": (229, 119, 51), "plastic-glossy": (221, 110, 34),
    "rubber": (28, 26, 26), "metal": (99, 99, 101), "metal-brushed": (225, 219, 216), "gold": (208, 156, 62),
    "glass": (168, 166, 163), "half-mirror": (44, 46, 49), "board": (30, 40, 32), "screen": (78, 73, 70),
    "light": (249, 245, 240), "xray": (167, 163, 159),
}
GOLDEN_TOLERANCE = 14


def test_each_material_looks_as_its_golden(tmp_path):
    from motion_engine import materials as mat_mod
    assert set(GOLDEN) == set(mat_mod.MATERIALS)
    names = list(GOLDEN)
    objects = [{"id": n.replace("-", "_"), "kind": "sphere", "size": 0.5, "material": n,
                "at": [(i % 5 - 2) * 0.7, (i // 5) * 0.7]} for i, n in enumerate(names)]
    scene = {"style": "showcase", "duration": 0.25, "fps": 4, "size": [320, 180], "objects": objects,
             "camera": {"target": [0, 0.25, 0.7], "start": {"distance": 4.2, "elevation": 35}}}

    async def main():
        built, hdri, _ = await scene_render.built_of({"scene": scene})
        doc = scene_render.page_doc(scene_render.payload(built, "beauty", hdri))
        out = tmp_path / "frames"
        out.mkdir()
        await motion._capture_frames(doc, out, 320, 180, 4.0, 0.25, False, deadline=time.monotonic() + 120)
        return built
    built = asyncio.run(main())
    from PIL import Image
    img = np.array(Image.open(tmp_path / "frames" / "f00000.png").convert("RGB")).astype(int)
    seen = {}
    for name in names:
        oid = name.replace("-", "_")
        centre = built.anchor(oid, 0)
        (x, y), = cam_mod.project(built.camera[0], centre, 320, 180)[0]
        x, y = int(round(x)), int(round(y))
        seen[name] = tuple(int(v) for v in img[y - 1:y + 2, x - 1:x + 2].reshape(-1, 3).mean(axis=0))
    off = {n: seen[n] for n in names if np.abs(np.array(seen[n]) - GOLDEN[n]).max() > GOLDEN_TOLERANCE}
    assert not off, f"drifted from their goldens: {off} (all: {seen})"


def test_a_scene_that_gets_no_webgl_is_refused_never_blank(tmp_path, monkeypatch):
    monkeypatch.setattr(motion, "_WEBGL_ARGS", motion._CHROMIUM_ARGS)
    text = render(tmp_path, two_boxes())
    assert text == "Error: " + page_mod.NO_WEBGL
    assert not list(tmp_path.glob("*.mp4"))


def test_a_label_is_drawn_on_its_part_and_follows_it_across_a_move(tmp_path):
    """The callout's dot sits where the tool pinned it, frame after frame,
    as the part rises and the camera orbits."""
    w, h = 320, 180
    scene = {"style": "showcase", "duration": 1.0, "fps": 8, "size": [w, h], "light": "clay",
             "background": "#000000", "floor": False,
             "objects": [{"id": "dev", "kind": "group"},
                         {"id": "lo", "kind": "box", "size": [0.4, 0.2, 0.4], "parent": "dev",
                          "material": "clay"},
                         {"id": "hi", "kind": "box", "size": [0.4, 0.2, 0.4], "at": [0, 0.22, 0], "parent": "dev",
                          "material": "clay"}],
             "explode": {"target": "dev", "distance": 0.5, "from": 0, "to": 0.9, "stagger": 0},
             "labels": [{"target": "hi", "text": "Top", "from": 0}],
             "camera": {"rig": "orbit", "target": "dev", "start": {"distance": 2.2, "azimuth": -25, "elevation": 10},
                        "end": {"azimuth": 25}}}
    text = render(tmp_path, scene, passes=["beauty"], brand=green_brand(tmp_path))
    assert text.startswith("Rendered scene (showcase)"), text
    assert f"Brand: {tmp_path / 'green.brand.json'}." in text

    async def pins():
        built, _, _ = await scene_render.built_of({"scene": scene})
        return built.labels[0]["pins"]
    expected = asyncio.run(pins())
    clip = frames_of(tmp_path / "clip.mp4", w, h).astype(int)
    for n, frame in enumerate(clip):
        # Its first frame shows it small and faint: whole from the next.
        if expected[n] is None or n == 0:
            continue
        green = (frame[:, :, 1] > 160) & (frame[:, :, 0] < 110) & (frame[:, :, 2] < 110)
        x, y = expected[n][:2]
        ring = green[max(0, int(y) - 6):int(y) + 7, max(0, int(x) - 6):int(x) + 7]
        assert ring.sum() >= 4, f"no dot at frame {n} near {x:.0f},{y:.0f}"
    assert expected[0] is not None and expected[3][1] - expected[-1][1] > 15


def glb_json(path: Path) -> dict:
    data = path.read_bytes()
    length = struct.unpack_from("<I", data, 12)[0]
    return json.loads(data[20:20 + length])


def test_a_glb_carries_the_scene_and_its_moves_and_loads_again(tmp_path):
    scene = two_boxes(duration=1.0, fps=6, camera={"rig": "orbit", "target": [0, 0.3, 0],
                                                    "start": {"distance": 4}, "end": {"azimuth": 40}},
                      animate=[{"target": "near", "prop": "position.y", "keys": [[0, 0], [0.8, 1]]}])
    scene["objects"].append({"id": "walker", "kind": "mannequin", "at": [1.5, 1], "action": "walk"})
    text = render(tmp_path, scene, glb=True)
    assert "- glb:" in text and "the first frame's lens" in text, text
    gltf = glb_json(tmp_path / "clip.scene.glb")
    names = [n.get("name") for n in gltf["nodes"]]
    assert {"near", "far", "camera", "walker__hips", "walker__knee_l"} <= set(names)
    anim = gltf["animations"][0]
    times = gltf["accessors"][anim["samplers"][0]["input"]]
    assert times["count"] == 6 and times["max"][0] == pytest.approx(5 / 6, abs=1e-4)
    moved = {(names[c["target"]["node"]], c["target"]["path"]) for c in anim["channels"]}
    # The figure walks in Blender too: its joints turn, its hips rise and fall.
    assert {("walker__hip_l", "rotation"), ("walker__hips", "translation"), ("near", "translation")} <= moved
    again = {"duration": 0.25, "fps": 4, "size": [W, H], "objects": [
        {"id": "back", "kind": "model", "src": str(tmp_path / "clip.scene.glb"), "place": "file"}],
        "camera": {"target": "back", "start": {"distance": 6}}}

    async def main():
        built, _, _ = await scene_render.built_of({"scene": again})
        return built
    parts = {p["name"]: p for p in asyncio.run(main()).parts["back"]}
    assert {"near", "far"} <= set(parts)
    assert (parts["near"]["hi"] - parts["near"]["lo"]) == pytest.approx([0.6, 0.6, 0.6], abs=1e-4)


def test_a_reference_end_to_end_is_a_generators_clip(tmp_path, monkeypatch):
    """Clay at the scene's frame and rate, and the answer says how to hand
    it to a video model."""
    path = tmp_path / "ref.scene.json"
    path.write_text(json.dumps({"duration": 2, "size": [320, 180], "fps": 24, "objects": [
        {"id": "alma", "kind": "mannequin", "at": [0, 0], "pose": "point"},
        {"id": "bar", "kind": "box", "size": [2, 1.1, 0.6], "at": [0.8, -0.8]}],
        "camera": {"rig": "push", "target": "alma", "start": {"distance": 5, "height": 0.4},
                   "end": {"distance": 3}}}))
    text = asyncio.run(scene_render.handle_render_scene({"scene_path": str(path),
                                                         "output_path": str(tmp_path / "ref.mp4")}))
    assert "- clay:" in text and "its reference video, 2 whole seconds" in text, text
    assert "Shots:" not in text, "one shot needs no list"
    info = asyncio.run(fftools.probe(str(tmp_path / "ref.mp4")))
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["codec_name"], v["width"], v["height"], v["avg_frame_rate"]) == ("h264", 320, 180, "24/1")
    assert float(info["format"]["duration"]) == pytest.approx(2.0, abs=0.05)


def test_a_showcase_of_a_devices_parts_end_to_end(tmp_path):
    """Two STL parts of one assembly, exploded, labelled and turned to
    x-ray, at 9:16."""
    write_stl(tmp_path / "base.stl", box_tris((-20, -20, 0), (20, 20, 18)))
    write_stl(tmp_path / "head.stl", box_tris((-20, -20, 20), (20, 20, 50)))
    scene = {"style": "showcase", "size": [180, 320], "duration": 1, "fps": 6, "objects": [
        {"id": "dev", "kind": "group"},
        {"id": "base", "kind": "model", "src": str(tmp_path / "base.stl"), "parent": "dev", "place": "file",
         "color": "#222222"},
        {"id": "head", "kind": "model", "src": str(tmp_path / "head.stl"), "parent": "dev", "place": "file"}],
        "explode": {"target": "dev", "distance": 0.04, "from": 0, "to": 0.6},
        "animate": [{"target": "head", "prop": "material", "keys": [[0.5, "plastic-matte"], [0.8, "xray"]]}],
        "labels": [{"target": "head", "text": "Head", "from": 0.3}],
        "camera": {"rig": "orbit", "target": "dev", "start": {"distance": "auto", "azimuth": -20, "elevation": 15},
                   "end": {"azimuth": 10}}}
    text = render(tmp_path, scene)
    assert text.startswith("Rendered scene (showcase): 180x320 @ 6 fps"), text
    assert "Check:" not in text, text
    clip = frames_of(tmp_path / "clip.mp4", 180, 320).astype(int)
    assert len(clip) == 6 and clip[0].std() > 10
    # The head's orange pales as it turns to a frosted shell of its colour.
    orange = [((f[:, :, 0] > 150) & (f[:, :, 1] < 140) & (f[:, :, 2] < 70)).sum() for f in clip]
    assert orange[2] > 200 and orange[5] < orange[2] / 2


def test_the_contact_sheet_shows_six_stills_and_the_path_from_above(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(two_boxes(duration=2, fps=12, size=[320, 180])))
    text = asyncio.run(scene_render.handle_validate_scene({"scene_path": str(path)}))
    assert text.startswith("The scene is valid (reference, 2 objects, 2 s)."), text
    assert "near: 0.6 x 0.6 x 0.6 m" in text
    from PIL import Image
    sheet = Image.open(tmp_path / "s.sheet.png")
    # analyze_video's grid: four cells a row, each with a line for its label.
    assert sheet.size == (4 * 320, 2 * (180 + 20))


def test_a_scene_holds_one_memory_claim_at_a_time_and_gives_each_back(tmp_path, monkeypatch):
    held, most, claims = [0], [0], []
    real = fftools.heavy_run

    @contextlib.asynccontextmanager
    async def watched(claim=None):
        async with real(claim):
            held[0] += 1
            most[0] = max(most[0], held[0])
            claims.append(claim)
            try:
                yield
            finally:
                held[0] -= 1
    monkeypatch.setattr(fftools, "heavy_run", watched)
    monkeypatch.setattr(motion, "heavy_run", watched)
    text = render(tmp_path, two_boxes(), passes=["clay", "depth", "camera_path"])
    assert text.startswith("Rendered scene"), text
    assert most[0] == 1 and held[0] == 0
    browser = motion.capture_claim_bytes(W, H, webgl=True)
    # The measure's browser, then each page pass's, each before its encode.
    assert claims == [browser, browser, None, browser, None, None]


def test_more_than_six_files_are_refused_before_any_browser(tmp_path, monkeypatch):
    async def no_browser(*args, **kwargs):
        raise AssertionError("a browser started")
    monkeypatch.setattr(motion, "_launch", no_browser)
    text = render(tmp_path, two_boxes(), passes=["beauty", "clay", "depth", "normal", "id"], camera_json=True)
    assert text == ("Error: the call would write 7 files, and one call writes 6 at most: ask for fewer passes")


def write_hdr(path: Path, w: int = 32, h: int = 16) -> Path:
    """A flat Radiance picture: a sky over a ground."""
    rows = []
    for y in range(h):
        rgbe = bytes([200, 210, 240, 128]) if y < h // 2 else bytes([90, 80, 60, 128])
        rows.append(rgbe * w)
    path.write_bytes(b"#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n" + f"-Y {h} +X {w}\n".encode() + b"".join(rows))
    return path


def test_the_outdoor_light_and_a_named_asset_come_from_the_archive(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    (assets / "hdri").mkdir(parents=True)
    (assets / "models" / "pack").mkdir(parents=True)
    write_hdr(assets / "hdri" / "sky.hdr")
    write_glb(assets / "models" / "pack" / "crate.glb", {"crate": box_tris((-0.5, 0, -0.5), (0.5, 1, 0.5))})
    (assets / "index.json").write_text(json.dumps({"assets": [
        {"name": "hdri/sky.hdr", "kind": "hdri"}, {"name": "models/pack/crate.glb", "kind": "model"}]}))
    monkeypatch.setenv("VIDEO_TOOLS_ASSETS_DIR", str(assets))
    scene = {"style": "showcase", "light": "outdoor", "hdri": "sky", "duration": 0.25, "fps": 4, "size": [W, H],
             "objects": [{"id": "c", "kind": "model", "asset": "pack/crate"}],
             "camera": {"target": "c", "start": {"distance": 4}}}
    text = render(tmp_path, scene)
    assert text.startswith("Rendered scene"), text
    missing = dict(scene, hdri="moon")
    assert "no HDRI 'moon' in this image. The HDRIs: sky" in render(tmp_path, missing, name="m")
    wrong = dict(scene, objects=[{"id": "c", "kind": "model", "asset": "pack/barrel"}])
    assert "no asset 'pack/barrel' in this image. The assets: pack/crate" in render(tmp_path, wrong, name="w")


def test_two_hundred_objects_of_one_prop_ask_for_its_file_once_a_page(tmp_path, monkeypatch):
    """The prop and the HDRI by the route's address: one request for the
    file on each page that shows it, whatever the number of objects."""
    assets = tmp_path / "assets"
    (assets / "hdri").mkdir(parents=True)
    (assets / "models" / "pack").mkdir(parents=True)
    write_hdr(assets / "hdri" / "sky.hdr")
    write_glb(assets / "models" / "pack" / "crate.glb", {"crate": box_tris((-0.2, 0, -0.2), (0.2, 0.4, 0.2))})
    (assets / "index.json").write_text(json.dumps({"assets": [
        {"name": "hdri/sky.hdr", "kind": "hdri"}, {"name": "models/pack/crate.glb", "kind": "model"}]}))
    monkeypatch.setenv("VIDEO_TOOLS_ASSETS_DIR", str(assets))
    served, pages = [], [0]
    real_serve, real_load = motion._serve_kit, motion._load_page

    async def counted(route, kit_file, doc):
        served.append(kit_file.path)
        await real_serve(route, kit_file, doc)

    async def loaded(*args, **kwargs):
        pages[0] += 1
        return await real_load(*args, **kwargs)
    monkeypatch.setattr(motion, "_serve_kit", counted)
    monkeypatch.setattr(motion, "_load_page", loaded)
    objects = [{"id": f"c{i}", "kind": "model", "asset": "pack/crate", "at": [i % 20 * 0.5 - 5, i // 20 * 0.5 - 2.5]}
               for i in range(200)]
    scene = {"style": "showcase", "light": "outdoor", "hdri": "sky", "duration": 0.25, "fps": 4, "size": [W, H],
             "objects": objects, "camera": {"target": [0, 0, 0], "start": {"distance": 9, "elevation": 30}}}
    text = render(tmp_path, scene, passes=["beauty"])
    assert text.startswith("Rendered scene"), text
    crate, sky = assets / "models" / "pack" / "crate.glb", assets / "hdri" / "sky.hdr"
    # The measure's page and the pass's: the crate on each, the sky on the pass's.
    assert pages[0] == 2 and served.count(crate) == 2 and served.count(sky) == 1


def test_the_pose_pass_lands_on_the_mannequin_the_page_draws(tmp_path):
    """The skeleton drawn here from the tool's joints sits on the figure the
    page builds from the same skeleton."""
    w, h = 320, 180
    scene = {"duration": 0.25, "fps": 4, "size": [w, h], "objects": [
        {"id": "p", "kind": "mannequin", "pose": "wave", "rotation": [0, 30, 0]}],
        "camera": {"target": "p", "start": {"distance": 3.2, "elevation": 8, "azimuth": 15}}}
    render(tmp_path, scene, passes=["id", "pose"])
    body = np.any(frames_of(tmp_path / "clip.id.mp4", w, h)[0] > 0, axis=2)

    async def joints():
        built, _, _ = await scene_render.built_of({"scene": scene})
        from motion_engine import scene_checks
        pts = scene_checks.pose_points(built, "p", 0)
        return cam_mod.project(built.camera[0], np.array([pts[k] for k in ("neck", "elbow_r", "wrist_l", "knee_l",
                                                                            "ankle_r", "hip_l")]), w, h)[0]
    for x, y in asyncio.run(joints()):
        x, y = int(round(x)), int(round(y))
        assert body[y - 2:y + 3, x - 2:x + 3].any(), (x, y)


def test_a_cancelled_scene_leaves_no_browser_claim_folder_or_file(tmp_path):
    """Cut while a pass captures: the browser closes, the claim is given
    back, the scratch folder goes, and nothing is written."""
    import tempfile
    scratch = Path(tempfile.gettempdir())
    before = set(scratch.glob("vt-scene-*"))
    scene = two_boxes(duration=20, fps=12, size=[320, 180])

    async def main():
        task = asyncio.ensure_future(scene_render.handle_render_scene(
            {"scene": scene, "output_path": str(tmp_path / "cut.mp4")}))
        for _ in range(600):
            await asyncio.sleep(0.05)
            folders = set(scratch.glob("vt-scene-*")) - before
            if any(len(list(f.glob("*/f*.png"))) >= 2 for f in folders):
                break
        assert fftools._gate.held == 1
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
        return set(scratch.glob("vt-scene-*")) - before
    left = asyncio.run(main())
    assert left == set() and fftools._gate.held == 0 and not fftools._gate.line
    assert not (tmp_path / "cut.mp4").exists()


def test_a_file_with_empty_normals_is_lit_not_black(tmp_path):
    """Many CAD exporters write zero normals: the page makes its own."""
    tris = box_tris((-20, -20, 0), (20, 20, 40))
    with open(tmp_path / "flat.stl", "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", len(tris)))
        for a, b, c in tris:
            fh.write(struct.pack("<12fH", 0, 0, 0, *a, *b, *c, 0))
    scene = {"style": "showcase", "duration": 0.25, "fps": 4, "size": [W, H], "objects": [
        {"id": "m", "kind": "model", "src": str(tmp_path / "flat.stl"), "material": "plastic-matte",
         "color": "#e0e0e0"}], "camera": {"target": "m", "start": {"distance": "auto", "elevation": 20}}}
    render(tmp_path, scene)
    frame = frames_of(tmp_path / "clip.mp4")[0].astype(int)
    assert frame[H // 2 - 3:H // 2 + 3, W // 2 - 3:W // 2 + 3].mean() > 120


# A test brand: an opaque label box, a yellow title, a green accent, the
# kit's Unbounded and Space Grotesk.
TEST_BRAND = {"colors": {"accent": "#00e0a0", "panel": "#20306a", "text": "#ffe000"},
              "fonts": {"display": "unbounded", "text": "space-grotesk"}}


def _box_of(picture: np.ndarray, colour) -> tuple[slice, slice]:
    """Where the label box is: the rows and columns that are mostly its
    colour (the pin's small dot is filled with it too)."""
    mask = np.abs(picture[:, :, :3] - np.array(colour)).max(axis=2) <= 14
    cols = np.nonzero(mask.sum(axis=0) >= 0.5 * mask.sum(axis=0).max())[0]
    rows = np.nonzero(mask[:, cols].sum(axis=1) >= 0.5 * mask[:, cols].sum(axis=1).max())[0]
    return slice(rows.min(), rows.max() + 1), slice(cols.min(), cols.max() + 1)


def test_a_scenes_label_is_the_callout_templates_badge_in_the_brand_it_is_given(tmp_path):
    """Golden: drawn with a test brand, a scene's label is the callout
    template's badge at the same size: its box, its colours and its fonts,
    with no accent bar."""
    from PIL import Image
    brand = tmp_path / "test.brand.json"
    brand.write_text(json.dumps(TEST_BRAND))
    w, h = 1280, 720
    scene = {"style": "showcase", "duration": 0.5, "fps": 4, "size": [w, h], "light": "clay", "floor": False,
             "background": "#000000",
             "objects": [{"id": "b", "kind": "box", "size": [0.5, 0.5, 0.5], "at": [-0.8, 0], "material": "clay"}],
             "labels": [{"target": "b", "text": "Lid", "subtitle": "PETG", "from": 0}],
             "camera": {"target": [0, 0.25, 0], "start": {"distance": 3.2, "elevation": 0}}}
    text = render(tmp_path, scene, passes=["beauty"], brand=str(brand))
    assert f"Brand: {brand}." in text, text
    # The second frame: the label is whole a tenth of a second in. On the
    # first it is already there, small and faint, as the step label is.
    first, whole = frames_of(tmp_path / "clip.mp4", w, h)[:2].astype(int)
    at = _box_of(whole, (32, 48, 106))
    label = whole[at]
    assert first[at].mean() < 0.6 * label.mean()
    # The template's title is 0.046 of its frame's shorter side, a scene's
    # 0.035 of its own: these two frames draw them at the same size.
    asyncio.run(motion.handle_render_still({
        "template": "callout", "brand": str(brand), "at": 1.5,
        "params": {"text": "Lid", "subtitle": "PETG", "target": {"x": 0.3, "y": 0.5}, "box": {"x": 0.6, "y": 0.5}},
        "width": 974, "height": 548, "output_path": str(tmp_path / "callout.png")}))
    still = np.array(Image.open(tmp_path / "callout.png").convert("RGBA")).astype(int)
    badge = still[_box_of(still, (32, 48, 106))][:, :, :3]
    # The video's encode softens a box's outer rows past the crop's reach.
    assert abs(badge.shape[0] - label.shape[0]) <= 5 and abs(badge.shape[1] - label.shape[1]) <= 5
    n, m = min(badge.shape[0], label.shape[0]), min(badge.shape[1], label.shape[1])
    a, b = (c[(c.shape[0] - n) // 2:][:n, (c.shape[1] - m) // 2:][:, :m] for c in (badge, label))
    assert np.abs(a - b).mean() < 20

    def share(crop, kind):
        r, g, b = crop[:, :, 0], crop[:, :, 1], crop[:, :, 2]
        found = {"accent": (g > 120) & (r < 100) & (g >= b), "text": (r > 200) & (g > 180) & (b < 90)}[kind]
        return found.mean()
    for crop in (badge, label):
        assert share(crop, "accent") == 0, "the badge has a bar, or its subtitle is the accent's"
        assert share(crop, "text") > 0.06
        assert np.abs(np.median(crop.reshape(-1, 3), axis=0) - [32, 48, 106]).max() <= 6


def test_the_routes_and_the_pages_notes_reach_validate_scenes_answer(tmp_path, monkeypatch):
    """The sheet's own page: the measure's page (the first) says nothing."""
    real = motion._serve_kit
    docs, pages = [], [0]

    async def noted(route, kit_file, doc):
        if doc not in docs:
            docs.append(doc)
        if len(docs) > 1 and doc is docs[-1] and "The route said this." not in doc.refused:
            doc.refused.append("The route said this.")
        await real(route, kit_file, doc)

    async def page_notes(page, url, t):
        pages[0] += 1
        return ["The page said this."] if pages[0] > 1 else []
    monkeypatch.setattr(motion, "_serve_kit", noted)
    monkeypatch.setattr(page_mod, "notes", page_notes)
    text = asyncio.run(scene_render.handle_validate_scene({"scene": two_boxes(),
                                                           "output_path": str(tmp_path / "s.png")}))
    assert "Check:" in text and "- The route said this." in text and "- The page said this." in text, text


def test_a_brand_file_the_tool_cannot_read_is_said_when_a_scene_has_labels(tmp_path):
    """And a scene with no label reads no brand."""
    (tmp_path / "workspace" / "brand.json").mkdir()
    labelled = two_boxes(style="showcase", labels=[{"target": "near", "text": "Near"}])
    text = render(tmp_path, labelled, passes=["beauty"])
    assert text.startswith("Error: the brand file brand.json could not be read"), text
    assert not (tmp_path / "clip.mp4").exists()
    assert render(tmp_path, two_boxes(style="showcase"), passes=["beauty"]).startswith("Rendered")


def test_a_label_that_does_not_fit_on_its_side_moves_to_the_other(tmp_path):
    w, h = 320, 240
    brand = tmp_path / "test.brand.json"
    brand.write_text(json.dumps(TEST_BRAND))
    scene = {"style": "showcase", "duration": 0.5, "fps": 4, "size": [w, h], "light": "clay", "floor": False,
             "background": "#000000",
             "objects": [{"id": "b", "kind": "box", "size": [1, 1, 1], "at": [0.9, 0], "material": "clay"}],
             "labels": [{"target": "b", "text": "A rather long name", "side": "right"}],
             "camera": {"target": [0, 0.5, 0], "start": {"distance": 3.2, "elevation": 0}}}
    render(tmp_path, scene, passes=["beauty"], brand=str(brand))
    frame = frames_of(tmp_path / "clip.mp4", w, h)[-1].astype(int)
    _, cols = _box_of(frame, (32, 48, 106))
    ring = (frame[:, :, 1] > 130) & (frame[:, :, 0] < 110) & (frame[:, :, 1] > frame[:, :, 2] + 20)
    across = np.nonzero(ring.any(axis=0))[0]
    assert across.size and cols.stop <= across.min() + 1 and across.max() < w * 0.75


def test_a_pose_pass_with_no_mannequin_is_refused(tmp_path):
    text = render(tmp_path, two_boxes(), passes=["pose"])
    assert text == "Error: the pose pass draws the mannequins' skeletons, and the scene has no mannequin"


# ------------------------------------------------------------ refusals, time limits and shadows

from test_scene_models import write_3mf, write_skinned_glb  # noqa: E402


def no_browser(monkeypatch):
    async def refuse(*args, **kwargs):
        raise AssertionError("a browser started")
    monkeypatch.setattr(motion, "_launch", refuse)


def test_an_output_that_would_replace_a_file_the_scene_reads_is_refused_before_any_browser(tmp_path, monkeypatch):
    no_browser(monkeypatch)
    write_glb(tmp_path / "chair.scene.glb", {"seat": box_tris((0, 0, 0), (0.5, 0.5, 0.5))})
    scene = {"duration": 0.5, "fps": 4, "size": [W, H], "objects": [
        {"id": "chair", "kind": "model", "src": str(tmp_path / "chair.scene.glb")}],
        "camera": {"target": "chair", "start": {"distance": 3}}}
    text = render(tmp_path, scene, name="chair", glb=True)
    assert text.startswith("Error: the glb output") and "is a file this scene reads" in text
    path = tmp_path / "x.camera.json"
    path.write_text(json.dumps(two_boxes()))
    text = asyncio.run(scene_render.handle_render_scene({"scene_path": str(path), "camera_json": True,
                                                         "output_path": str(tmp_path / "x.mp4")}))
    assert text.startswith("Error: the camera output") and path.read_text() == json.dumps(two_boxes())


def test_a_refused_output_starts_no_browser(tmp_path, monkeypatch):
    no_browser(monkeypatch)

    async def refuse_writes(path, writing=False):
        if writing:
            raise ValueError(f"Cannot open '{path}': not yours")
        return path
    for mod in (motion, models_mod, scene_render):
        monkeypatch.setattr(mod, "_resolve_path", refuse_writes)
    assert render(tmp_path, two_boxes()).startswith("Error: Cannot open")


def test_the_export_is_named_beside_the_clip_never_as_a_model_named_like_it():
    files = scene_render._outputs("/w/chair.mp4", ["clay"], True, True)
    assert files == {"clay": "/w/chair.mp4", "camera": "/w/chair.camera.json", "glb": "/w/chair.scene.glb"}


def outputs(tmp_path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("cut"))


def test_a_call_cut_in_its_second_pass_leaves_no_file(tmp_path):
    import tempfile
    scratch = Path(tempfile.gettempdir())
    before = set(scratch.glob("vt-scene-*"))
    scene = two_boxes(duration=20, fps=12, size=[320, 180])

    async def main():
        task = asyncio.ensure_future(scene_render.handle_render_scene(
            {"scene": scene, "passes": ["clay", "depth"], "output_path": str(tmp_path / "cut.mp4")}))
        for _ in range(2400):
            await asyncio.sleep(0.05)
            folders = set(scratch.glob("vt-scene-*")) - before
            if any(len(list(f.glob("depth/f*.png"))) >= 2 for f in folders):
                break
        else:
            raise AssertionError("the second pass never started")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    asyncio.run(main())
    assert outputs(tmp_path) == [] and fftools._gate.held == 0


def test_a_call_whose_time_runs_out_after_its_first_pass_leaves_no_file(tmp_path, monkeypatch):
    real = scene_render._encode

    class Later:
        """The call's clock, a day on: its time is spent."""
        @staticmethod
        def monotonic():
            return time.monotonic() + 86400

    async def first_then_out(*args, **kwargs):
        await real(*args, **kwargs)
        monkeypatch.setattr(scene_render, "time", Later)
    monkeypatch.setattr(scene_render, "_encode", first_then_out)
    text = asyncio.run(scene_render.handle_render_scene(
        {"scene": two_boxes(), "passes": ["clay", "depth"], "output_path": str(tmp_path / "cut.mp4")}))
    assert text == scene_render.OUT_OF_TIME and "nothing was written" in text and outputs(tmp_path) == []


def test_a_pass_its_time_cut_short_lands_nothing_and_says_what_to_do(tmp_path, monkeypatch):
    """The first of two passes stops halfway: no pass lands, the cut one
    least of all."""
    real = motion._capture_frames

    async def halfway(*args, **kwargs):
        captured, total, failed = await real(*args, **kwargs)
        return total // 2, total, failed
    monkeypatch.setattr(motion, "_capture_frames", halfway)
    text = render(tmp_path, two_boxes(duration=1.0), name="cut", passes=["clay", "depth"])
    assert text == scene_render.OUT_OF_TIME and outputs(tmp_path) == []
    assert "Render fewer passes, or a shorter or smaller scene." in text


def test_an_export_that_fails_after_the_passes_leaves_no_file_and_says_so(tmp_path, monkeypatch):
    async def fails(*args, **kwargs):
        raise RuntimeError("the export broke")
    monkeypatch.setattr(scene_render, "export_glb", fails)
    text = asyncio.run(scene_render.handle_render_scene(
        {"scene": two_boxes(), "camera_json": True, "glb": True, "output_path": str(tmp_path / "cut.mp4")}))
    assert text == "Error: the export broke. Nothing was written." and outputs(tmp_path) == []


def test_a_glb_past_its_limit_is_refused_in_the_page(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_render, "GLB_MAX_BYTES", 1000)
    text = render(tmp_path, two_boxes(), name="cut", glb=True)
    assert "the .glb would be" in text and text.endswith("Nothing was written.") and outputs(tmp_path) == []


def test_a_skinned_model_shown_twice_draws_two_figures_where_they_stand(tmp_path):
    w, h = 320, 180
    write_skinned_glb(tmp_path / "rig.glb")
    scene = {"duration": 0.25, "fps": 4, "size": [w, h], "objects": [
        {"id": "a", "kind": "model", "src": str(tmp_path / "rig.glb"), "at": [-1.2, 0]},
        {"id": "b", "kind": "model", "src": str(tmp_path / "rig.glb"), "at": [1.2, 0]}],
        "camera": {"target": [0, 0.2, 0], "start": {"distance": 5, "elevation": 0}}}
    assert render(tmp_path, scene, passes=["id"]).startswith("Rendered"), "the render failed"
    drawn = np.any(frames_of(tmp_path / "clip.mp4", w, h)[0] > 0, axis=2)
    columns = np.nonzero(drawn.any(axis=0))[0]
    assert columns.min() < w * 0.35 and columns.max() > w * 0.65
    assert not drawn[:, int(w * 0.45):int(w * 0.55)].any()


def test_a_label_cannot_end_the_pages_script(tmp_path):
    """Its text reaches the page's data, never its markup: the clip is
    drawn."""
    doc = scene_render.document({"size": [W, H], "labels": [{"text": "</script><!--<script>"}]})
    assert b"<!--" not in doc and doc.count(b"</script>") == doc.count(b"<script") == 5
    scene = two_boxes(style="showcase", labels=[{"target": "near", "text": "<!--<script>"}])
    assert render(tmp_path, scene, passes=["beauty"]).startswith("Rendered")
    assert frames_of(tmp_path / "clip.mp4")[0].mean() > 10


def test_a_scene_in_a_relative_folder_renders_its_relative_model_through_the_route(tmp_path, monkeypatch):
    async def beside(path, writing=False):
        return path if path.startswith("/") else str(tmp_path / path)
    for mod in (motion, models_mod, scene_render):
        monkeypatch.setattr(mod, "_resolve_path", beside)
    (tmp_path / "shots" / "parts").mkdir(parents=True)
    write_stl(tmp_path / "shots" / "parts" / "a.stl", box_tris((0, 0, 0), (400, 400, 400)))
    (tmp_path / "shots" / "a.json").write_text(json.dumps({
        "duration": 0.25, "fps": 4, "size": [W, H], "objects": [{"id": "a", "kind": "model", "src": "parts/a.stl"}],
        "camera": {"target": "a", "start": {"distance": "auto"}}}))
    text = asyncio.run(scene_render.handle_render_scene({"scene_path": "shots/a.json", "passes": ["id"],
                                                         "output_path": "shots/a.mp4"}))
    assert text.startswith("Rendered"), text
    assert np.any(frames_of(tmp_path / "shots" / "a.mp4")[0] > 0)


def test_a_scene_that_does_not_load_in_time_says_its_limit(tmp_path, monkeypatch):
    async def slow(page, webgl):
        await asyncio.sleep(10)
    monkeypatch.setattr(scene_render, "_PROBE_MAX_S", 2.4)
    monkeypatch.setattr(page_mod, "ready", slow)
    text = render(tmp_path, two_boxes())
    assert text == ("Error: the scene was not loaded within 2 seconds. Make it lighter, or run the call again.")


def test_a_moving_objects_shadow_moves_with_it(tmp_path):
    """The box glows white, so every dark pixel is its shadow."""
    w, h = 320, 180
    scene = {"style": "showcase", "duration": 1.0, "fps": 4, "size": [w, h], "light": "clay",
             "background": "#e8e8e8", "floor": {"kind": "plain", "color": "#e8e8e8"},
             "objects": [{"id": "b", "kind": "box", "size": [0.4, 0.6, 0.4], "at": [-1, 0], "material": "light"}],
             "animate": [{"target": "b", "prop": "position.x", "ease": "linear", "keys": [[0, -1], [0.75, 1]]}],
             "camera": {"target": [0, 0.3, 0], "start": {"distance": 5, "elevation": 45}}}
    render(tmp_path, scene, passes=["beauty"])
    clip = frames_of(tmp_path / "clip.mp4", w, h).astype(int)
    xs = []
    for frame in (clip[0], clip[-1]):
        light = frame.sum(axis=2)
        dark = light < np.median(light) - 3 * 20
        assert dark.sum() > 50
        xs.append(np.nonzero(dark)[1].mean())
    assert xs[1] - xs[0] > 60


def test_a_turned_models_parts_rise_along_the_worlds_axis(tmp_path):
    """A 3MF is z up and turned to y up: its parts still rise in the
    picture."""
    w, h = 240, 240
    two = {"lid": box_tris((0, 0, 30), (40, 40, 40)), "body": box_tris((0, 0, 0), (40, 40, 28))}
    scene = {"duration": 1.0, "fps": 4, "size": [w, h], "objects": [
        {"id": "m", "kind": "model", "src": str(write_3mf(tmp_path / "two.3mf", two))}],
        "explode": {"target": "m", "distance": 0.06, "from": 0, "to": 0.7, "stagger": 0},
        "camera": {"target": [0, 0.04, 0], "start": {"distance": 0.4, "elevation": 0}}}
    render(tmp_path, scene, passes=["id"])
    clip = frames_of(tmp_path / "clip.mp4", w, h)
    tops = [np.nonzero(np.any(f > 0, axis=2).any(axis=1))[0].min() for f in (clip[0], clip[-1])]
    assert tops[0] - tops[1] > 15


def test_a_page_that_fails_mid_capture_is_the_tools_own_sentence(tmp_path, monkeypatch):
    """A frame the software GPU cannot finish in time ends as an error the
    tool words, and nothing is written."""
    from playwright.async_api import Error as PlaywrightError

    async def fails(*args, **kwargs):
        raise PlaywrightError("Page.screenshot: Timeout 30000ms exceeded.")
    monkeypatch.setattr(motion, "_capture_frames", fails)
    text = render(tmp_path, two_boxes(), name="cut")
    assert text == "Error: the scene's page failed: Timeout 30000ms exceeded. Nothing was written."
    assert outputs(tmp_path) == []


def test_the_page_measures_where_a_file_is_solid_and_validate_scene_finds_a_person_in_it(tmp_path, monkeypatch):
    """A table of one mesh, a top and four legs that run into it, with an
    open shelf of its own under it: one solid where the legs and the top
    overlap, a thin shell for the shelf. A scene with no person asks for
    none of it."""
    legs = [t for x in (-0.6, 0.5) for z in (-0.6, 0.5) for t in box_tris((x, 0, z), (x + 0.1, 0.72, z + 0.1))]
    shelf = [((-0.5, 0.2, -0.3), (-0.5, 0.2, 0.3), (-0.2, 0.2, 0.3)), ((-0.5, 0.2, -0.3), (-0.2, 0.2, 0.3),
                                                                      (-0.2, 0.2, -0.3))]
    write_glb(tmp_path / "table.glb", {"frame": box_tris((-0.7, 0.68, -0.7), (0.7, 0.75, 0.7)) + legs,
                                       "shelf": shelf})
    scene = {"duration": 1, "fps": 4, "size": [W, H], "objects": [
        {"id": "table", "kind": "model", "src": str(tmp_path / "table.glb")},
        {"id": "p", "kind": "mannequin", "pose": "sit", "at": [0.2, 0.1]}],
        "camera": {"target": "table", "start": {"distance": 4, "elevation": 15}}}
    measured = []
    real = scene_render.measure

    async def kept(*args):
        found = await real(*args)
        measured.append(found[0])
        return found
    monkeypatch.setattr(scene_render, "measure", kept)
    text = asyncio.run(scene_render.handle_validate_scene({"scene": scene, "output_path": str(tmp_path / "s.png")}))
    assert "'p' is inside 'table': move 'p'" in text, text
    solid = measured[0]["table"]["solid"]
    assert "solid" not in measured[0]["p"] and solid["count"] == [32, 32]

    def spans_at(x, z):
        i = int((x - solid["from"][0]) / solid["cell"][0])
        j = int((z - solid["from"][1]) / solid["cell"][1])
        found = solid["spans"][i * 32 + j]
        return [tuple(found[k:k + 2]) for k in range(0, len(found), 2)]
    (lo, hi), = spans_at(0.1, 0.1)
    assert abs(lo - 0.68) < 1e-3 and abs(hi - 0.75) < 1e-3
    assert all(any(a < y < b for a, b in spans_at(-0.55, -0.55)) for y in (0.3, 0.7, 0.74))
    shell, top = spans_at(-0.35, 0.0)
    assert shell[0] < 0.2 < shell[1] and shell[1] - shell[0] < 0.03 and abs(top[0] - 0.68) < 1e-3
    no_one = dict(scene, objects=scene["objects"][:1])
    assert scene_render._measure_payload(scene_mod.normalize(no_one), None)["solids"] is False
