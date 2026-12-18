"""The showcase look in a real browser (kit/vt-look.js): the light's two
sides, the floor's pool and soft shadow, what a preset's own share of the
reflections does, the frosted shell, a part's real edges and smooth normals;
and the callout's line."""

import asyncio
import io
import json
import os
import time
from pathlib import Path

import numpy as np
import pytest

from conftest import HAVE_FFMPEG

import motion
from motion_engine import materials as mat_mod
from motion_engine import scene as scene_mod
from motion_engine import scene_render
from test_motion_contract import needs_browser
from test_scene_models import box_tris, write_stl
from test_scene_render import _paths_as_given, frames_of, render  # noqa: F401  # the paths' fixture

pytestmark = [needs_browser, pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")]

W, H = 320, 180


def shot(tmp_path, *objects, name="look", size=(W, H), **extra) -> np.ndarray:
    """The one frame of a showcase of these objects."""
    scene = {"style": "showcase", "duration": 0.25, "fps": 4, "size": list(size), "objects": list(objects),
             "camera": {"target": [0, 0.25, 0], "start": {"distance": 3.2, "elevation": 12}}, **extra}
    text = render(tmp_path, scene, name=name, passes=["beauty"])
    assert text.startswith("Rendered"), text
    return frames_of(tmp_path / f"{name}.mp4", *size)[0].astype(int)


def asked(script: str, webgl: bool = False):
    """What a page that imports the look's script answers; ``webgl`` gives
    it a WebGL context to draw in."""
    needs = '<meta name="vt-needs" content="webgl">' if webgl else ""
    page = (f"<!doctype html><html><head>{needs}<script type='module'>import * as THREE from 'three';"
            f"import * as look from '/__kit__/vt-look.js';\n{script}</script></head><body></body></html>")

    async def main():
        doc = motion._page_doc(page.encode(), None)
        return await scene_render._with_page(doc, 64, 64, time.monotonic() + 60,
                                             lambda opened: opened.evaluate("() => window.answer"))
    return asyncio.run(main())


# ------------------------------------------------------------ the light


def test_a_parts_lit_side_is_far_brighter_than_its_shaded_side(tmp_path):
    """A box turned corner on: its right face looks to the key, its left
    away from it."""
    frame = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.7, 0.7, 0.7], "rotation": [0, 45, 0],
                            "material": "plastic-matte", "color": "#b0b0b0"})
    light = frame.mean(axis=2)
    right, left = light[85:100, 178:190].mean(), light[85:100, 130:142].mean()
    # The softboxes alone light the right face to about 110: the key takes it past 140.
    assert right > 2.5 * left and right > 140, (right, left)


def test_the_floor_is_a_pool_of_light_that_falls_to_the_backdrop(tmp_path):
    frame = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.4, 0.4, 0.4], "material": "plastic-matte"},
                 size=(180, 320), camera={"target": [0, 0.25, 0], "start": {"distance": 4, "elevation": 14}})
    light = frame.mean(axis=2)
    pool = light[195:210, 80:100].mean()
    assert pool > 55 and light[300:, 80:100].mean() < 0.7 * pool
    assert light[:40].mean() < 12


def test_a_shadow_is_darkest_where_the_part_touches_and_fades_away(tmp_path):
    """Away from the key, to the box's left: dark beside it, then lighter
    with no hard step, and the lit side has none."""
    box = {"id": "b", "kind": "box", "size": [0.5, 0.5, 0.5], "material": "plastic-matte"}
    light = shot(tmp_path, box, camera={"target": [0, 0.1, 0], "start": {"distance": 4, "elevation": 35}}).mean(axis=2)
    row = light[78:86].mean(axis=0)
    touch = row[124:134].mean()
    assert touch < 0.6 * row[60:75].mean() and touch < 0.6 * row[195:215].mean()
    assert row[95:100].mean() > touch + 5
    assert np.abs(np.diff(row[40:132])).max() < 6, "the shadow has a hard edge"


def test_a_shadow_follows_the_part_that_casts_it(tmp_path):
    lit = []
    for k, x in enumerate((-0.7, 0.7)):
        light = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.4, 0.4, 0.4], "at": [x, 0]}, name=f"s{k}",
                     camera={"target": [0, 0.1, 0], "start": {"distance": 4, "elevation": 35}}).mean(axis=2)
        lit.append(light[78:90].mean(axis=0))
    left, right = lit
    assert left[66:80].mean() < 0.8 * left[30:45].mean() and right[180:194].mean() < 0.8 * right[130:150].mean()
    assert left[180:194].mean() > 1.3 * right[180:194].mean()


def test_a_presets_share_of_the_reflections_is_the_materials_own(tmp_path):
    """``env`` is set on each material: from the scene's environment alone
    three reads none of it."""
    ball = {"id": "b", "kind": "sphere", "size": 1, "material": "metal"}
    dull, bright = (shot(tmp_path, dict(ball, finish={"env": env}), name=f"e{i}", floor=False)
                    for i, env in enumerate((0.1, 2.0)))
    assert bright[60:100, 140:180].mean() > 2 * dull[60:100, 140:180].mean()


def test_a_mirror_shows_bright_and_black_in_one_face(tmp_path):
    face = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.8, 0.8, 0.8], "material": "half-mirror"},
                camera={"target": [0, 0.4, 0], "start": {"distance": 3, "elevation": 10}}).mean(axis=2)[60:120, 130:190]
    assert np.percentile(face, 95) > 120 and np.percentile(face, 20) < 60


def test_a_heavy_scene_draws_its_shadow_from_fewer_points():
    assert asked("window.answer = [100, 100000, 1000000].map(look.skyPoints);") == [8, 8, 2]


# ------------------------------------------------------------ the shell


def test_an_x_ray_key_keeps_the_parts_own_colour():
    scene = {"style": "showcase", "duration": 1, "fps": 4, "size": [160, 90],
             "objects": [{"id": "a", "kind": "box", "size": [1, 1, 1], "color": "#123456"},
                         {"id": "b", "kind": "model", "src": "b.glb", "material": "own"}],
             "animate": [{"target": t, "prop": "material", "keys": [[0, "xray"]]} for t in ("a", "b")]
             + [{"target": "a", "prop": "material", "keys": [[0, {"material": "xray", "color": "#ff0000"}]]}],
             "camera": {"target": "a", "start": {"distance": 3}}}
    a, b, named = (anim["keys"][0][1] for anim in scene_mod.normalize(scene)["animate"])
    assert a["shell"] == 1.0 and a["color"] == "#123456" and a["own_color"] is False
    assert b["own_color"] is True and named["color"] == "#ff0000"


def test_a_shell_is_solid_to_the_eye_in_its_colour_and_shows_its_inside(tmp_path):
    write_stl(tmp_path / "case.stl", box_tris((-400, -400, 0), (400, 400, 800)))
    case = {"id": "case", "kind": "model", "src": str(tmp_path / "case.stl"), "material": "xray", "color": "#e07020"}
    inside = {"id": "in", "kind": "box", "size": [0.25, 0.25, 0.25], "at": [0, 0.3, 0], "material": "light"}
    camera = {"target": [0, 0.4, 0], "start": {"distance": 3, "elevation": 0}}
    frame = shot(tmp_path, case, inside, camera=camera, floor=False)
    middle, wall = frame[88:96, 156:164].reshape(-1, 3).mean(axis=0), frame[60:70, 120:130].reshape(-1, 3).mean(axis=0)
    # Its own orange, far from see-through, and the lit box shows behind it.
    assert wall[0] > 60 and wall[0] > 1.3 * wall[1] > 1.3 * wall[2] * 0.9
    assert middle.mean() > 1.5 * wall.mean()
    # And it casts a lighter shadow than a solid part.
    floor = {"camera": {"target": [0, 0.1, 0], "start": {"distance": 5, "elevation": 35}}}
    shades = [shot(tmp_path, dict(case, material=m), name=m, **floor).mean(axis=2)[95:110, 95:118].min()
              for m in ("xray", "plastic-matte")]
    assert shades[0] > shades[1] + 8


# ------------------------------------------------------------ the mesh

# A box of loose triangles, as a file has them, and the same box again on
# top of itself: no line may come from a triangle's own side.
_BOX = """
const box = new THREE.BoxGeometry(2, 1, 3).toNonIndexed();
const twice = new THREE.BufferGeometry();
const p = box.attributes.position.array;
twice.setAttribute('position', new THREE.Float32BufferAttribute([...p, ...p], 3));
"""


def test_a_parts_edges_are_its_real_ones_not_its_triangles():
    found = asked(_BOX + """
      const count = (g) => { const e = look.edgesOf(g); return e ? e.attributes.position.count / 2 : 0; };
      const lone = new THREE.BufferGeometry();
      lone.setAttribute('position', new THREE.Float32BufferAttribute([0, 0, 0, 1, 0, 0, 0, 1, 0], 3));
      const convex = look.edgesOf(box).attributes.convex.array;
      window.answer = [count(box), count(twice), count(new THREE.SphereGeometry(1, 48, 24).toNonIndexed()), count(lone),
        count(new THREE.BoxGeometry(1, 1, 1)), Math.min(...convex)];""")
    assert found == [12, 12, 0, 0, 12, 1]


def test_a_round_part_shades_round_and_a_sharp_one_stays_sharp():
    """A file's flat triangles: a tube's sides share their normals, a box's
    faces do not."""
    tube, box = asked(_BOX + """
      const flat = new THREE.CylinderGeometry(1, 1, 2, 24, 1, true).toNonIndexed();
      flat.computeVertexNormals();
      const off = (g, way) => {
        const s = look.smooth(g); let worst = 0;
        for (let i = 0; i < s.attributes.position.count; i++) {
          const p = new THREE.Vector3().fromBufferAttribute(s.attributes.position, i);
          const n = new THREE.Vector3().fromBufferAttribute(s.attributes.normal, i);
          worst = Math.max(worst, way(p, n));
        }
        return worst;
      };
      window.answer = [off(flat, (p, n) => 1 - n.dot(p.setY(0).normalize())),
        off(box, (p, n) => 1 - Math.max(Math.abs(n.x), Math.abs(n.y), Math.abs(n.z)))];""")
    assert tube < 0.005 and box < 1e-6


def test_a_mesh_too_large_to_study_keeps_its_own():
    same, edges = asked("""
      const g = new THREE.PlaneGeometry(1, 1, 400, 400);
      window.answer = [look.smooth(g) === g, look.edgesOf(g)];""")
    assert same is True and edges is None


GOLDEN_REFERENCE = Path(__file__).with_name("golden_scene_reference.json")


def test_a_reference_draws_as_it_did_before_the_look(tmp_path):
    """The clay blockout an AI video model follows, as coarse cells of one
    frame: a figure, a box and a model on the checker floor. The showcase's
    look changes none of them. VT_WRITE_GOLDENS=1 writes them."""
    write_stl(tmp_path / "a.stl", box_tris((-200, -200, 0), (200, 200, 500)))
    scene = {"duration": 0.25, "fps": 4, "size": [W, H], "objects": [
        {"id": "a", "kind": "model", "src": str(tmp_path / "a.stl"), "at": [0.8, 0]},
        {"id": "b", "kind": "box", "size": [0.5, 0.5, 0.5], "at": [-0.8, 0.2], "hero": True},
        {"id": "p", "kind": "mannequin", "pose": "wave"}],
        "camera": {"target": [0, 0.8, 0], "start": {"distance": 5, "elevation": 14, "azimuth": 20}}}
    assert render(tmp_path, scene, passes=["clay"]).startswith("Rendered")
    frame = frames_of(tmp_path / "clip.mp4", W, H)[0].astype(float)
    cells = frame[:180, :320].reshape(9, 20, 16, 20, 3).mean(axis=(1, 3)).round().astype(int).tolist()
    if os.environ.get("VT_WRITE_GOLDENS") == "1":
        GOLDEN_REFERENCE.write_text(json.dumps(cells, separators=(",", ":")) + "\n")
        pytest.skip("the golden was written")
    assert np.abs(np.array(cells) - json.loads(GOLDEN_REFERENCE.read_text())).max() <= 4


# ------------------------------------------------------------ other people's scenes


def clip(tmp_path, scene, name="clip") -> np.ndarray:
    size = scene.get("size", [W, H])
    text = render(tmp_path, {"style": "showcase", "size": size, **scene}, name=name, passes=["beauty"])
    assert text.startswith("Rendered"), text
    return frames_of(tmp_path / f"{name}.mp4", *size).astype(float)


def pictures(scene: dict, order: list[int], read=None) -> list:
    """A showcase's frames as the page draws them, in this order, and with
    ``read`` what its script answers after each."""
    from PIL import Image

    async def main():
        built, hdri, _ = await scene_render.built_of({"scene": {"style": "showcase", **scene}})
        w, h = built.scene["size"]
        out = []

        async def work(page):
            for n in order:
                t = n / built.fps
                await scene_render.page_mod.step(page, t, t * 1000.0, motion.PAGE_URL)
                if read:
                    out.append(await page.evaluate(read))
                else:
                    out.append(np.array(Image.open(io.BytesIO(await page.screenshot(type="png"))).convert("RGB")))
        doc = scene_render.page_doc(scene_render.payload(built, "beauty", hdri))
        await scene_render._with_page(doc, w, h, time.monotonic() + 100, work)
        return out
    return asyncio.run(main())


def changes(frames) -> tuple[float, float]:
    """The usual and the worst mean change of the picture a frame."""
    steps = [np.abs(b - a).mean() for a, b in zip(frames, frames[1:])]
    return float(np.median(steps)), max(steps)


@pytest.mark.parametrize("floor", [True, {"kind": "plain", "color": "#666666"}])
def test_a_see_through_part_on_the_floor_does_not_fight_it(tmp_path, floor):
    """Its underside lies at the floor's own height: the same picture as a
    millimetre above it."""
    camera = {"target": [0, 0.2, 0], "start": {"distance": 2.4, "elevation": 35, "azimuth": 25}}
    on, above = (shot(tmp_path, {"id": "b", "kind": "cylinder", "size": [0.8, 0.4], "at": [0, y, 0], "material": "xray"},
                      name=f"f{k}", floor=floor, camera=camera) for k, y in enumerate((0, 0.001)))
    assert np.abs(on - above).mean() < 0.6 and (np.abs(on - above).max(axis=2) > 24).mean() < 0.003


def test_a_models_part_is_see_through_by_its_own_material(tmp_path):
    """The same as the object's: not a solid part, nor one that what stands
    behind it is painted over."""
    from test_scene_models import write_glb
    write_glb(tmp_path / "m.glb", {"lid": box_tris((-0.4, 0, -0.4), (0.4, 0.8, 0.4)),
                                   "foot": box_tris((-0.4, -0.1, -0.4), (0.4, 0, 0.4))})
    model = {"id": "m", "kind": "model", "src": str(tmp_path / "m.glb"), "color": "#e07020"}
    behind = {"id": "w", "kind": "box", "size": [0.3, 0.3, 0.1], "at": [0, 0.35, -0.8], "material": "light"}
    view = {"floor": False, "camera": {"target": [0, 0.4, 0], "start": {"distance": 3, "elevation": 0}}}
    part = shot(tmp_path, {**model, "material": "plastic-matte", "parts": {"lid": {"material": "xray", "color": "#e07020"}}},
                behind, name="part", **view)
    whole = shot(tmp_path, {**model, "material": "xray"}, behind, name="whole", **view)
    lid = (slice(60, 100), slice(130, 190))
    assert np.abs(part[lid] - whole[lid]).mean() < 4


@pytest.mark.parametrize("azimuth", [0, 30])
def test_a_flat_metal_face_turned_to_the_camera_is_not_black(tmp_path, azimuth):
    plate = {"id": "p", "kind": "rounded_box", "size": [0.9, 0.5, 0.06], "radius": 0.02}
    view = {"camera": {"target": [0, 0.25, 0], "start": {"distance": 2, "elevation": 4, "azimuth": azimuth}}}
    for name in ("metal", "gold"):
        face = shot(tmp_path, dict(plate, material=name), name=name, **view)[80:100, 150:170]
        assert face.max(axis=2).mean() > 60, name


@pytest.mark.parametrize(("a", "b"), [("plastic-matte", "glass"), ("metal", "glass"), ("half-mirror", "plastic-matte")])
def test_a_material_key_moves_evenly_from_its_first_frame_to_its_last(a, b):
    frames = pictures({"size": [W, H], "duration": 1.5, "fps": 12, "objects": [
        {"id": "b", "kind": "rounded_box", "size": [0.7, 0.7, 0.7], "rotation": [0, 30, 0], "material": a}],
        "animate": [{"target": "b", "prop": "material", "keys": [[0.25, a], [1.25, b]], "ease": "linear"}],
        "camera": {"target": [0, 0.35, 0], "start": {"distance": 2.6, "elevation": 15}}}, list(range(18)))
    frames = [f.astype(float) for f in frames]
    usual, worst = changes(frames[3:16])
    assert worst < 3 * usual, (usual, worst)


def test_a_shadow_fades_evenly_with_the_part_that_casts_it():
    frames = pictures({"size": [W, H], "duration": 1.5, "fps": 12, "objects": [
        {"id": "b", "kind": "box", "size": [0.5, 0.5, 0.5], "material": "plastic-matte"}],
        "animate": [{"target": "b", "prop": "opacity", "keys": [[0.25, 1], [1.25, 0]], "ease": "linear"}],
        "camera": {"target": [0, 0.1, 0], "start": {"distance": 4, "elevation": 35}}}, list(range(18)))
    grey = [f[78:86, 122:128].mean() for f in frames[3:17]]
    steps = np.diff(grey)
    assert grey[-1] - grey[0] > 20 and steps.max() < 9 and steps.min() > -1, grey


def test_see_through_parts_inside_each_other_keep_their_order_as_the_camera_turns():
    frames = pictures({"size": [W, H], "duration": 2, "fps": 12, "floor": False, "objects": [
        {"id": "out", "kind": "box", "size": [0.9, 0.9, 0.9], "material": "xray", "color": "#e07020"},
        {"id": "in", "kind": "box", "size": [0.4, 0.4, 0.4], "at": [0.1, 0.2, 0.05], "material": "xray",
         "color": "#2050e0"}],
        "camera": {"rig": "orbit", "target": "out", "start": {"distance": 3, "azimuth": -60, "elevation": 12},
                   "end": {"azimuth": 60}}}, list(range(24)))
    # The camera eases, so each frame's change is close to its neighbours'.
    steps = [np.abs(b.astype(float) - a).mean() for a, b in zip(frames, frames[1:])]
    jumps = [m / ((a + b) / 2) for a, m, b in zip(steps, steps[1:], steps[2:])]
    assert max(jumps) < 1.5, steps
    # The inside is drawn first, so it shows through the shell: bluer than
    # the shell beside it, and still under its orange.
    middle, wall = (frames[12][85:100, x:x + 15].reshape(-1, 3).mean(axis=0) for x in (155, 110))
    assert middle[2] - middle[0] > wall[2] - wall[0] + 15 and middle[0] > 60


@pytest.mark.parametrize("material", ["glass", "xray"])
def test_a_part_nearer_the_camera_than_its_cases_middle_stays_under_the_case(material):
    """Three's own order draws what is nearer last: a blue part inside an
    orange case, towards the camera, would stand in front of it."""
    scene = {"size": [W, H], "duration": 0.25, "fps": 4, "floor": False, "objects": [
        {"id": "case", "kind": "box", "size": [0.8, 0.8, 0.8], "material": material, "color": "#e07020"},
        {"id": "in", "kind": "box", "size": [0.3, 0.3, 0.3], "at": [0, 0.25, 0.2], "material": material,
         "color": "#2050e0"}],
        "camera": {"target": [0, 0.4, 0], "start": {"distance": 3, "elevation": 12}}}
    r, _, b = pictures(scene, [0])[0][75:105, 145:175].reshape(-1, 3).astype(float).mean(axis=0)
    assert r > b + 20, (r, b)


@pytest.mark.parametrize("inside", ["half-mirror", "glass", "xray"])
def test_a_case_turns_see_through_over_a_see_through_part_with_no_jump(inside):
    """The inside does not stand in front of its case the moment the case
    is not quite solid."""
    scene = {"size": [W, H], "duration": 1.5, "fps": 12, "objects": [
        {"id": "case", "kind": "rounded_box", "size": [0.8, 0.8, 0.8], "rotation": [0, 30, 0], "color": "#e07020"},
        {"id": "in", "kind": "box", "size": [0.35, 0.35, 0.35], "at": [0, 0.2, 0], "material": inside}],
        "animate": [{"target": "case", "prop": "material", "keys": [[0.25, "plastic-matte"], [1.25, "xray"]],
                     "ease": "linear"}],
        "camera": {"target": [0, 0.4, 0], "start": {"distance": 3, "elevation": 12}}}
    frames = pictures(scene, list(range(18)))
    usual, worst = changes([f.astype(float) for f in frames[3:16]])
    assert worst < 2.5 * usual, (usual, worst)
    # And at the end it shows through the case.
    empty = pictures({**scene, "objects": scene["objects"][:1]}, [17])[0]
    seen = np.abs(frames[17].astype(float) - empty).max(axis=2)
    assert (seen > 10).sum() > 300


def test_a_white_part_reads_as_white_and_black_rubber_as_black(tmp_path):
    """Neither beige nor navy nor brown: each side of them is near grey, and
    the floor is."""
    for name, look in (("white", {"material": "plastic-matte", "color": "#f2f2f2"}), ("rubber", {"material": "rubber"})):
        frame = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.7, 0.7, 0.7], "rotation": [0, 45, 0], **look}, name=name)
        for side in (frame[85:100, 178:190], frame[85:100, 130:142], frame[160:172, 150:170]):
            r, g, b = side.reshape(-1, 3).mean(axis=0)
            assert max(r, g, b) - min(r, g, b) < 12 + 0.06 * max(r, g, b), (name, r, g, b)
        if name == "white":
            assert frame[85:100, 178:190].mean() > 190


@pytest.mark.parametrize(("colour", "most"), [("#5a4e44", 0.42), ("#3e4450", 0.18)])
def test_a_showcase_keeps_a_dark_warm_or_cool_grey_near_grey(tmp_path, colour, most):
    """Its lit face: Neutral's curve would make the warm one brown (0.53 of
    colour) and the cool one navy (0.24)."""
    frame = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.7, 0.7, 0.7], "rotation": [0, 45, 0],
                            "material": "plastic-matte", "color": colour})
    face = frame[85:100, 178:190].reshape(-1, 3).mean(axis=0)
    assert (face.max() - face.min()) / face.max() < most, face


def test_an_orange_part_stays_vivid(tmp_path):
    frame = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.7, 0.7, 0.7], "rotation": [0, 45, 0],
                            "material": "plastic-matte", "color": "#e2702a"})
    r, g, b = frame[85:100, 178:190].reshape(-1, 3).mean(axis=0)
    assert r > 185 and r > 1.7 * g and g > 1.8 * b


def test_the_curve_keeps_a_dark_grey_grey_and_takes_no_step_on_the_way_to_orange():
    """Flat colours through the curve: a dark warm grey keeps its own share
    of colour (Neutral's curve would more than double it), an orange takes
    Neutral's own, which adds to it, and on even steps from a light warm grey
    to that orange the colour grows with no jump."""
    series = [[round(a + (b - a) * k / 16) for a, b in zip((120, 110, 100), (200, 120, 60))] for k in range(17)]
    out = np.array(asked(f"""
      const colours = {json.dumps([[74, 68, 64], *series])};
      const renderer = new THREE.WebGLRenderer({{ preserveDrawingBuffer: true }});
      renderer.setSize(colours.length * 10, 10);
      look.toneCurve(renderer);
      const scene = new THREE.Scene();
      const camera = new THREE.OrthographicCamera(0, colours.length, 1, 0, -1, 1);
      colours.forEach((rgb, k) => {{
        const quad = new THREE.Mesh(new THREE.PlaneGeometry(1, 1),
          new THREE.MeshBasicMaterial({{ color: new THREE.Color(`rgb(${{rgb.join(',')}})`) }}));
        quad.position.set(k + 0.5, 0.5, 0);
        scene.add(quad);
      }});
      renderer.render(scene, camera);
      const gl = renderer.getContext();
      const px = new Uint8Array(4);
      window.answer = colours.map((_, k) => {{
        gl.readPixels(k * 10 + 5, 5, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);
        return [px[0], px[1], px[2]];
      }});""", webgl=True), float)
    share = (out.max(axis=1) - out.min(axis=1)) / out.max(axis=1)
    assert share[0] < 0.2 and share[-1] > 0.78, (out[0], out[-1])
    steps = np.diff(share[1:])
    assert (steps > 0).all() and steps.max() <= 2 * np.median(steps), steps.round(3)


def test_a_backdrop_of_a_persons_colour_gives_the_floor_its_colour():
    def floor(**world):
        made = scene_mod.normalize({"style": "showcase", "duration": 1, "size": [160, 90], "objects": [
            {"id": "a", "kind": "box", "size": [1, 1, 1]}], "camera": {"target": "a", "start": {"distance": 3}}, **world})
        return made["world"]["floor"]["color"]
    own = mat_mod.WORLDS["showcase"]["floor"]["color"]
    assert floor() == own and floor(background="#ff7a1a") == "#ff7a1a" and floor(background="#ffffff") == "#ffffff"
    # A dark one is lit as bright as the floor's own, in its colour.
    r, g, b = (int(floor(background="#101a30")[k:k + 2], 16) for k in (1, 3, 5))
    assert b > g > r and g > 60 and floor(background="#000000") == own
    assert floor(background="#ff7a1a", floor={"color": "#123456"}) == "#123456"
    assert floor(style="reference", background="#ff7a1a") == mat_mod.WORLDS["reference"]["floor"]["color"]


def test_the_pool_of_light_is_where_the_scene_is_and_the_camera_sees_all_of_a_large_floor(tmp_path):
    here, far = (shot(tmp_path, {"id": "b", "kind": "box", "size": [0.4, 0.4, 0.4], "at": [x, 0]}, name=f"x{x}",
                      camera={"target": [x, 0.2, 0], "start": {"distance": 4, "elevation": 20}})[130:150].mean()
                 for x in (0, 40))
    assert far == pytest.approx(here, rel=0.1)
    from test_scene_format import box, built, scene
    large = built(scene(box(size=[60, 30, 60]), camera={"target": "a", "start": {"distance": 120, "elevation": 10}}),
                  style="showcase")
    assert large.camera[0]["far"] > large.floor_size


def test_a_fan_of_triangles_round_one_point_is_studied_in_a_moment():
    started = time.monotonic()
    count, up = asked("""
      const place = [];
      for (let i = 0; i < 20000; i++) {
        const [a, b] = [i, i + 1].map((k) => (k / 20000) * 2 * Math.PI);
        place.push(0, 0, 0, Math.cos(a), Math.sin(a), 0, Math.cos(b), Math.sin(b), 0);
      }
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(place, 3));
      const n = look.smooth(g).attributes.normal;
      window.answer = [n.count, n.getZ(0)];""")
    assert (count, up) == (60000, 1) and time.monotonic() - started < 20


def test_a_fan_keeps_its_own_slope_at_its_hub():
    """1,000 triangles of a shallow cone share its tip: each keeps its own
    slope there, never the average of all of them, which is straight up."""
    tilt = asked("""
      const place = [];
      for (let i = 0; i < 1000; i++) {
        const [a, b] = [i, i + 1].map((k) => (k / 1000) * 2 * Math.PI);
        place.push(0, 0, 0.3, Math.cos(a), Math.sin(a), 0, Math.cos(b), Math.sin(b), 0);
      }
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(place, 3));
      window.answer = look.smooth(g).attributes.normal.getZ(0);""")
    assert 0.94 < tilt < 0.97


# ------------------------------------------------------------ the reference


def reference(tmp_path, *objects, name="ref", **extra) -> np.ndarray:
    """The one clay frame of a reference of these objects."""
    scene = {"style": "reference", "duration": 0.25, "fps": 4, "size": [W, H], "objects": list(objects),
             "camera": {"target": [0, 0.25, 0], "start": {"distance": 3.2, "elevation": 12}}, **extra}
    text = render(tmp_path, scene, name=name)
    assert text.startswith("Rendered"), text
    return frames_of(tmp_path / f"{name}.mp4", W, H)[0].astype(int)


def test_a_reference_keeps_its_own_curve_on_a_dark_warm_grey(tmp_path):
    """Its lit face: the reference's curve makes a dark warm grey browner, the
    showcase's keeps it grey."""
    frame = reference(tmp_path, {"id": "b", "kind": "box", "size": [0.7, 0.7, 0.7], "rotation": [0, 45, 0],
                                 "color": "#5a4e44"})
    face = frame[85:100, 178:190].reshape(-1, 3).mean(axis=0)
    assert np.abs(face - [53, 38, 24]).max() <= 4, face


def prism(path: Path, sides: int = 16) -> Path:
    """An upright prism of flat faces, 600 mm round and 600 mm high."""
    ring = [(300 * np.cos(2 * np.pi * k / sides), 300 * np.sin(2 * np.pi * k / sides)) for k in range(sides)]
    tris = []
    for k in range(sides):
        (x0, y0), (x1, y1) = ring[k], ring[(k + 1) % sides]
        tris += [((x0, y0, 0), (x1, y1, 0), (x1, y1, 600)), ((x0, y0, 0), (x1, y1, 600), (x0, y0, 600)),
                 ((0, 0, 600), (x0, y0, 600), (x1, y1, 600)), ((0, 0, 0), (x1, y1, 0), (x0, y0, 0))]
    return write_stl(path, tris)


def test_a_reference_shows_a_files_flat_faces_as_they_are(tmp_path):
    """Only a showcase shades a file's flat triangles round: across the
    reference's prism the light steps from face to face."""
    frame = reference(tmp_path, {"id": "p", "kind": "model", "src": str(prism(tmp_path / "p.stl"))},
                      camera={"target": [0, 0.3, 0], "start": {"distance": 2.2, "elevation": 0}})
    row = frame[88:93].mean(axis=(0, 2))
    solid = np.nonzero(np.abs(row - row[5]) > 12)[0]
    steps = np.abs(np.diff(row[solid.min() + 6:solid.max() - 5]))
    assert steps.max() > 3 * np.median(steps) + 4, steps.round(1)


# ------------------------------------------------------------ the passes and the backdrop


def test_a_showcases_data_passes_keep_the_plain_floor(tmp_path):
    """The pool of light is the beauty pass's: in the id pass the floor is
    the black of no object."""
    scene = {"style": "showcase", "duration": 0.25, "fps": 4, "size": [W, H],
             "objects": [{"id": "b", "kind": "box", "size": [0.5, 0.5, 0.5]}],
             "camera": {"target": [0, 0.25, 0], "start": {"distance": 3.2, "elevation": 20}}}
    text = render(tmp_path, scene, passes=["id"])
    assert text.startswith("Rendered"), text
    floor = frames_of(tmp_path / "clip.mp4", W, H)[0][150:175].astype(int)
    assert floor.max() <= 6, floor.max()


def test_the_backdrop_stays_after_the_shadow_is_drawn(tmp_path):
    frame = shot(tmp_path, {"id": "b", "kind": "box", "size": [0.5, 0.5, 0.5]}, background="#ff7a1a",
                 camera={"target": [0, 0.25, 0], "start": {"distance": 3.2, "elevation": 0}})
    sky = frame[2:20, 2:40].reshape(-1, 3).mean(axis=0)
    assert np.abs(sky - [255, 122, 26]).max() < 30, sky


def test_a_shadow_drawn_out_of_order_is_the_frames_own():
    """A part that rose and came back: its frame drawn after a later one
    has the shadow of its own frame."""
    scene = {"size": [W, H], "duration": 1, "fps": 6, "objects": [
        {"id": "g", "kind": "group"}, {"id": "low", "kind": "box", "size": [0.5, 0.2, 0.5], "parent": "g"},
        {"id": "top", "kind": "box", "size": [0.5, 0.2, 0.5], "at": [0, 0.2, 0], "parent": "g"}],
        "explode": {"target": "g", "distance": 0.6, "from": 0.3, "to": 0.6},
        "camera": {"target": [0, 0.3, 0], "start": {"distance": 3, "elevation": 25}}}
    alone, after = pictures(scene, [1]), pictures(scene, [5, 1])
    assert np.array_equal(alone[0], after[1])
    assert not np.array_equal(after[0], after[1])


# ------------------------------------------------------------ a file's own look


def test_a_files_own_see_through_material_shows_what_stands_behind_it(tmp_path):
    from test_scene_models import write_glb
    write_glb(tmp_path / "pane.glb", {"pane": box_tris((-0.4, 0, -0.01), (0.4, 0.8, 0.01))},
              colours={"pane": [0.9, 0.9, 0.95, 0.3]})
    frame = shot(tmp_path, {"id": "pane", "kind": "model", "src": str(tmp_path / "pane.glb"), "at": [0, 0.4]},
                 {"id": "red", "kind": "box", "size": [0.4, 0.4, 0.4], "at": [0, -0.4], "color": "#e01010"},
                 floor=False, camera={"target": [0, 0.4, 0], "start": {"distance": 3, "elevation": 0}})
    middle = frame[80:110, 145:175].reshape(-1, 3)
    assert (middle[:, 0] > middle[:, 1] + 40).mean() > 0.5, middle.mean(axis=0)


def test_an_x_ray_key_on_a_file_is_its_own_colour(tmp_path):
    from test_scene_models import write_glb
    write_glb(tmp_path / "case.glb", {"case": box_tris((-0.4, 0, -0.4), (0.4, 0.8, 0.4))},
              colours={"case": [0.05, 0.6, 0.1, 1]})
    frame = shot(tmp_path, {"id": "case", "kind": "model", "src": str(tmp_path / "case.glb")},
                 animate=[{"target": "case", "prop": "material", "keys": [[0, "xray"]]}], floor=False,
                 camera={"target": [0, 0.4, 0], "start": {"distance": 3, "elevation": 0}})
    r, g, b = frame[70:110, 140:180].reshape(-1, 3).mean(axis=0)
    assert g > r + 20 and g > b + 20, (r, g, b)


# ------------------------------------------------------------ the callout


def callout(tmp_path, target, box, size=(640, 360), brand=None) -> np.ndarray:
    from PIL import Image
    path = tmp_path / "b.json"
    path.write_text(json.dumps(brand or {"colors": {"accent": "#00e0a0", "panel": "#20306a"}}))
    out = tmp_path / "callout.png"
    text = asyncio.run(motion.handle_render_still({
        "template": "callout", "brand": str(path), "at": 1.5, "width": size[0], "height": size[1],
        "params": {"text": "Printed head", "subtitle": "PETG", "target": dict(zip("xy", target)),
                   "box": dict(zip("xy", box))}, "output_path": str(out)}))
    assert text.startswith("Rendered"), text
    still = Image.open(io.BytesIO(out.read_bytes())).convert("RGBA")
    back = Image.new("RGBA", still.size, (0, 0, 0, 255))
    back.alpha_composite(still)
    return np.array(back.convert("RGB")).astype(int)


@pytest.mark.parametrize(("target", "box"), [((0.2, 0.75), (0.65, 0.3)), ((0.85, 0.2), (0.35, 0.7)),
                                              ((0.2, 0.5), (0.65, 0.5)), ((0.5, 0.85), (0.5, 0.3))])
def test_the_callouts_line_enters_its_badge_level_at_the_middle_of_its_near_side(tmp_path, target, box):
    frame = callout(tmp_path, target, box)
    panel = np.abs(frame - [32, 48, 106]).max(axis=2) <= 8
    rows, cols = np.nonzero(panel.sum(axis=1) > 20)[0], np.nonzero(panel.sum(axis=0) > 10)[0]
    top, bottom, left, right = rows.min(), rows.max(), cols.min(), cols.max()
    side = 1 if target[0] <= box[0] else -1
    reach = slice(left - 7, left - 2) if side > 0 else slice(right + 3, right + 8)
    light = (frame[:, reach].min(axis=2) > 60).all(axis=1)
    at = np.nonzero(light)[0]
    assert at.size and abs(at.mean() - (top + bottom) / 2) <= 1.5 and at.size <= 3
    # The line is light, not the accent, and the ring on the point is.
    assert np.ptp(frame[at[0], reach].mean(axis=0)) < 12
    x, y = int(target[0] * 640), int(target[1] * 360)
    ring = frame[y - 8:y + 9, x - 8:x + 9]
    assert ((ring[:, :, 1] > 110) & (ring[:, :, 0] < 90)).sum() >= 8


def test_a_callouts_line_is_light_in_a_brand_whose_label_is_a_light_box(tmp_path):
    frame = callout(tmp_path, (0.2, 0.5), (0.65, 0.5), brand={"colors": {"accent": "#00e0a0"}, "label": {
        "background": "#ffffff", "text": "#101010"}})
    white = (frame.min(axis=2) > 240)
    cols = np.nonzero(white.sum(axis=0) > 20)[0]
    beside = frame[:, cols.min() - 7:cols.min() - 2].min(axis=2)
    assert (beside > 120).all(axis=1).sum() in (1, 2, 3)


def test_a_callout_makes_a_long_word_smaller_before_it_cuts_it():
    from motion_engine import templates

    async def lines():
        async def none(path, writing=False):
            raise ValueError(f"Cannot open '{path}': proxy resolve-path 404: not found")
        call = await templates.prepare_call({"template": "callout", "width": 1080, "height": 1080, "params": {
            "text": "Επαναφορτιζόμενη μπαταρία", "subtitle": "Χωρητικότητα 3.000 mAh"}}, none)
        doc = motion._page_doc(call.html, None)
        return await scene_render._with_page(doc, 1080, 1080, time.monotonic() + 60, lambda page: page.evaluate("""() => {
          const text = [...document.querySelectorAll('.vt-step-label div')].map((d) => d.firstChild).find((n) => n && n.data);
          const word = document.createRange();
          word.setStart(text, 0);
          word.setEnd(text, text.data.indexOf(' '));
          return word.getClientRects().length;
        }"""))
    assert asyncio.run(lines()) == 1


# ------------------------------------------------------------ a scene's labels

MARKED = {"colors": {"accent": "#00ff40", "panel": "#20306a"}, "label": {"background": "#20306a"}}


def labelled(tmp_path, scene, n=-1) -> np.ndarray:
    brand = tmp_path / "marked.json"
    brand.write_text(json.dumps(MARKED))
    text = render(tmp_path, {"style": "showcase", "duration": 0.5, "fps": 4, "floor": False, "background": "#000000",
                             **scene}, passes=["beauty"], brand=str(brand))
    assert text.startswith("Rendered"), text
    return frames_of(tmp_path / "clip.mp4", *scene["size"])[n].astype(int)


def test_no_labels_ring_or_line_lies_over_another_labels_words(tmp_path):
    """Three labelled parts in a row: each badge covers the next part's
    point."""
    frame = labelled(tmp_path, {"size": [640, 360], "objects": [
        {"id": f"p{k}", "kind": "box", "size": [0.5, 0.5, 0.5], "at": [k * 0.75 - 0.75, 0], "material": "rubber"}
        for k in range(3)],
        "labels": [{"target": f"p{k}", "text": f"Part {k} of three", "subtitle": "a subtitle"} for k in range(3)],
        "camera": {"target": [0, 0.25, 0], "start": {"distance": 3, "elevation": 8}}})
    ring = (frame[:, :, 1] > 130) & (frame[:, :, 0] < 110) & (frame[:, :, 2] < 130)
    panel = np.abs(frame - [32, 48, 106]).max(axis=2) <= 14
    rows, cols = np.nonzero(panel)
    assert rows.size > 2000
    # Every ring that shows stands clear of every badge's inside.
    for y, x in zip(*np.nonzero(ring)):
        around = panel[max(0, y - 3):y + 4, max(0, x - 8):x + 9]
        assert around.mean() < 0.5, (x, y)


def test_a_badge_over_its_own_point_has_no_line_out_of_it(tmp_path):
    """Wide parts at 9:16: the badge is held inside the frame, on the point
    it names."""
    frame = labelled(tmp_path, {"size": [360, 640], "objects": [
        {"id": "p", "kind": "box", "size": [2.6, 0.5, 0.5], "color": "#101010", "finish": {"edges": 0}}],
        "labels": [{"target": "p", "text": "Circuit board", "subtitle": "ESP32-C6"}],
        "camera": {"target": [0, 0.25, 0], "start": {"distance": 4, "elevation": 8}}})
    panel = np.abs(frame - [32, 48, 106]).max(axis=2) <= 14
    rows, cols = np.nonzero(panel.sum(axis=1) > 20)[0], np.nonzero(panel.sum(axis=0) > 10)[0]
    light = frame.min(axis=2) > 120
    light[:, cols.min() - 2:cols.max() + 3] = False
    assert not light[rows.min() - 8:rows.max() + 9].any()


CLOSE = {"size": [480, 270], "duration": 0.5, "fps": 4, "objects": [
    {"id": f"p{k}", "kind": "box", "size": [1, 0.03, 0.3], "at": [0, k * 0.04, 0]} for k in range(7)],
    "camera": {"target": [0, 0.15, 0], "start": {"distance": 3, "elevation": 10}}}


def test_labels_of_parts_close_together_find_places_of_their_own():
    scene = {**CLOSE, "labels": [{"target": f"p{k}", "text": f"Part {k}"} for k in range(7)]}
    boxes, covered = pictures(scene, [1], read="""() => [[...document.querySelectorAll('.vt-labels .vt-step-label')]
      .map((b) => { const r = b.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; }),
      window.vtScene.covered()]""")[0]
    assert covered == [] and len(boxes) == 7
    for i, a in enumerate(boxes):
        assert a[0] >= 3 and a[1] >= 3 and a[2] <= 477 and a[3] <= 267
        for b in boxes[:i]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (a, b)


def test_validate_scene_says_a_label_found_no_place(tmp_path):
    many = [{"target": f"p{k % 7}", "text": f"Part number {k}", "subtitle": "in two lines"} for k in range(16)]
    text = asyncio.run(scene_render.handle_validate_scene({"scene": {"style": "showcase", **CLOSE, "labels": many},
                                                           "output_path": str(tmp_path / "s.png")}))
    assert "lies on another one, with no free place beside it" in text, text
    few = asyncio.run(scene_render.handle_validate_scene({"scene": {"style": "showcase", **CLOSE, "labels": many[:2]},
                                                          "output_path": str(tmp_path / "t.png")}))
    assert "lies on another" not in few


def test_a_frame_with_a_label_is_the_same_bytes_drawn_alone():
    scene = {"size": [W, H], "duration": 1, "fps": 6, "objects": [{"id": "b", "kind": "box", "size": [0.4, 0.4, 0.4]}],
             "labels": [{"target": "b", "text": "Printed base", "subtitle": "in PETG", "from": 0.3}],
             "camera": {"target": [0, 0.2, 0], "start": {"distance": 3}}}
    in_order, alone, back = pictures(scene, list(range(6))), pictures(scene, [5]), pictures(scene, [5, 2, 4])
    assert np.array_equal(in_order[5], alone[0]) and np.array_equal(in_order[4], back[2])
    assert np.array_equal(in_order[2], back[1])


def marks_and_badges(scene: dict, order: list[int]) -> list:
    """For each frame drawn: each label's ring-and-line opacity and its
    badge's rectangle and words."""
    return pictures(scene, order, read="""() => [
      [...document.querySelectorAll('.vt-labels svg')].map((m) => Number(m.style.opacity)),
      [...document.querySelectorAll('.vt-labels .vt-step-label')].map((b) => {
        const r = b.getBoundingClientRect();
        return [r.left, r.top, r.right, r.bottom, Number(b.style.opacity), b.textContent];
      })]""")


ROW = {"size": [640, 360], "duration": 1, "fps": 4, "objects": [
    {"id": f"p{k}", "kind": "box", "size": [0.5, 0.5, 0.5], "at": [k * 0.75 - 0.75, 0], "material": "rubber"}
    for k in range(3)], "camera": {"target": [0, 0.25, 0], "start": {"distance": 3, "elevation": 8}}}


def test_a_point_another_badge_covers_has_no_ring_or_line():
    """The row of the clash test: each badge covers the next part's point."""
    scene = {**ROW, "labels": [{"target": f"p{k}", "text": f"Part {k} of three", "subtitle": "a subtitle"}
                               for k in range(3)]}
    (marks, badges), = marks_and_badges(scene, [2])
    assert all(b[4] == 1 for b in badges) and 0 in marks and max(marks) == 1, (marks, badges)


def test_a_label_after_its_end_leaves_no_ring_or_line():
    scene = {**ROW, "labels": [{"target": "p1", "text": "Lid", "to": 0.4}]}
    seen = [marks[0] for marks, _ in marks_and_badges(scene, [0, 1, 2, 3])]
    assert seen[1] > 0 and seen[2] == 0 and seen[3] == 0, seen


def test_a_second_badge_in_the_way_of_the_first_goes_just_below_it():
    """Two parts side by side, both named on the right: the second badge
    takes the nearest free place in its column, below before above."""
    scene = {**ROW, "objects": [{"id": f"p{k}", "kind": "box", "size": [0.15, 0.5, 0.15], "at": [k * 0.2 - 0.1, 0]}
                                for k in range(2)],
             "labels": [{"target": f"p{k}", "text": f"The {('first', 'second')[k]} part of two", "side": "right"}
                        for k in range(2)]}
    (_, (first, second)), = marks_and_badges(scene, [2])
    assert second[1] >= first[3] and second[1] - first[3] < 10, (first, second)


def test_a_labels_words_are_words_never_markup():
    scene = {**ROW, "labels": [{"target": "p1", "text": "Lid <b>A</b> & base", "subtitle": "<i>PETG</i>"}]}
    (_, (badge,)), = marks_and_badges(scene, [2])
    assert "Lid <b>A</b> & base" in badge[5] and "<i>PETG</i>" in badge[5], badge


def test_every_badge_lies_over_every_labels_ring_and_line():
    scene = {**ROW, "labels": [{"target": f"p{k}", "text": f"Part {k}"} for k in range(3)]}
    order, = pictures(scene, [2], read="""() => [...document.querySelector('.vt-labels').children]
      .map((node) => (node.tagName.toLowerCase() === 'svg' ? 'marks' : 'badge'))""")
    assert order.count("badge") == 3 and "marks" not in order[order.index("badge"):], order
