"""The scene format: what it takes, every fault said at once, and the frames
computed from it: keyframes at sampled times, an exploded view's offsets,
groups, labels pinned to parts, and the checks.

The page's measures are given here directly, as the page would answer.
"""

import json
import math
import re

import numpy as np
import pytest

from motion_engine import materials as mat_mod
from motion_engine import scene as scene_mod
from motion_engine import scene_checks
from motion_engine import timeline


def scene(*objects, **extra) -> dict:
    base = {"duration": 2, "fps": 10, "size": [320, 180], "objects": list(objects),
            "camera": {"target": objects[0]["id"], "start": {"distance": 4, "elevation": 10}}}
    base.update(extra)
    return base


def box(oid="a", **kw) -> dict:
    return {"id": oid, "kind": "box", "size": [1, 1, 1], **kw}


def measures_of(sc: dict) -> dict:
    """What the page measures for the scene's primitives, and given parts."""
    out = {}
    for obj in sc["objects"]:
        if obj["kind"] in scene_mod.PRIMITIVES:
            s = obj["size"] + [obj["size"][0]] * (3 - len(obj["size"]))
            w, h, d = (s[0], s[1], s[2]) if obj["kind"] in ("box", "rounded_box") else (s[0], s[1] if len(
                obj["size"]) > 1 else s[0], s[0])
            out[obj["id"]] = {"box": [[-w / 2, 0, -d / 2], [w / 2, h, d / 2]], "parts": []}
    return out


def built(raw: dict, measures: dict | None = None, style=None) -> scene_mod.Built:
    sc = scene_mod.normalize(raw, style)
    m = measures_of(sc)
    m.update(measures or {})
    return scene_mod.Built(sc, m)


def test_a_style_sets_the_frame_the_rate_the_light_and_the_world():
    ref = scene_mod.normalize({"duration": 1, "objects": [box()], "camera": {"target": "a", "start": {
        "distance": 3}}})
    assert ref["style"] == "reference" and ref["size"] == [1280, 720] and ref["fps"] == 24
    assert ref["light"]["name"] == "clay" and ref["world"]["floor"]["kind"] == "checker"
    assert ref["objects"][0]["look"]["name"] == "clay"
    show = scene_mod.normalize({"duration": 1, "objects": [box()], "camera": {"target": "a", "start": {
        "distance": 3}}}, "showcase")
    assert show["size"] == [1920, 1080] and show["fps"] == 30 and show["light"]["name"] == "studio"
    assert show["world"]["floor"]["kind"] == "studio" and show["objects"][0]["look"]["name"] == "plastic-matte"


def test_every_fault_of_a_scene_is_said_at_once():
    raw = scene(box(), box(), {"id": "b", "kind": "teapot"}, {"id": "c", "kind": "box", "size": [1, 2]},
                {"id": "d", "kind": "sphere", "size": 1, "parent": "a"},
                {"id": "e", "kind": "box", "size": [1, 1, 1], "color": "red"},
                animate=[{"target": "zz", "prop": "opacity", "keys": [[0, 1]]}],
                labels=[{"target": "a/lid", "text": "Lid"}], size=[321, 180])
    with pytest.raises(scene_mod.SceneError) as err:
        scene_mod.normalize(raw)
    text = "\n".join(err.value.faults)
    for said in ("size: whole, even numbers", "'a' is used twice", "kind: one of box", "[width, height, depth]",
                 "'a' is a box; only a group holds objects", "a colour is written #rrggbb",
                 "animate[0].target: no object 'zz'", "only a model has parts"):
        assert said in text, said


def test_groups_cannot_hold_each_other_in_a_ring():
    raw = scene({"id": "g", "kind": "group", "parent": "h"}, {"id": "h", "kind": "group", "parent": "g"})
    with pytest.raises(scene_mod.SceneError, match="in a ring"):
        scene_mod.normalize(raw)


def test_a_material_key_that_names_the_objects_own_preset_keeps_its_colour():
    sc = scene_mod.normalize(scene(box(material="plastic-matte", color="#202020"), animate=[
        {"target": "a", "prop": "material", "keys": [[0, "plastic-matte"], [1, "xray"]]}]), "showcase")
    keys = sc["animate"][0]["keys"]
    assert keys[0][1]["color"] == "#202020" and keys[1][1]["name"] == "xray"
    custom = scene_mod.normalize(scene(box(), animate=[{"target": "a", "prop": "material", "keys": [
        [0, {"material": "metal", "color": "#ff0000"}]]}]))
    assert custom["animate"][0]["keys"][0][1]["color"] == "#ff0000"


def test_a_material_takes_finish_overrides_within_their_range():
    look = mat_mod.material("glass", {"roughness": 0.3, "color": "#abc"}, "x")
    assert look["roughness"] == 0.3 and look["color"] == "#aabbcc" and look["opacity"] == 0.16
    with pytest.raises(ValueError, match="outside 0 to 1"):
        mat_mod.material("glass", {"opacity": 3}, "x")
    with pytest.raises(ValueError, match="a material has no 'shine'"):
        mat_mod.material("glass", {"shine": 1}, "x")


def test_id_colours_of_neighbours_are_far_apart():
    colours = [np.array([int(mat_mod.id_colour(i)[k:k + 2], 16) for k in (1, 3, 5)]) for i in range(12)]
    assert len({tuple(c) for c in colours}) == 12
    assert min(np.abs(a - b).sum() for a, b in zip(colours, colours[1:])) > 120


def test_eases_start_at_zero_end_at_one_and_keyframes_hold_outside_their_keys():
    for name, fn in timeline.EASES.items():
        if name == "hold":
            continue
        assert fn(0.0) == pytest.approx(0, abs=1e-9) and fn(1.0) == pytest.approx(1, abs=1e-9), name
    keys = [(1.0, 0.0), (2.0, 10.0)]
    lin = timeline.EASES["linear"]
    assert [timeline.at(keys, t, lin) for t in (0, 1, 1.5, 2, 3)] == [0, 0, 5, 10, 10]
    assert timeline.at([(0, "clay"), (1, "xray")], 0.25, lin) == ("clay", "xray", 0.25)


def test_object_keyframes_are_the_value_at_each_frames_time():
    b = built(scene(box(), animate=[
        {"target": "a", "prop": "position.y", "ease": "linear", "keys": [[0.5, 0], [1.5, 2]]},
        {"target": "a", "prop": "rotation.y", "ease": "linear", "keys": [[0, 0], [1.9, 90]]},
        {"target": "a", "prop": "opacity", "ease": "linear", "keys": [[1, 1], [1.9, 0]]}]))
    loc = b.local["a"]
    assert [loc["p"][n][1] for n in (0, 5, 10, 15, 19)] == pytest.approx([0, 0, 1, 2, 2])
    assert loc["r"][19][1] == pytest.approx(90) and loc["o"][19] == pytest.approx(0)
    payload = b.payload("beauty")["objects"][0]
    assert "f" in payload["p"] and "f" in payload["q"] and payload["s"] == {"v": [1.0, 1.0, 1.0]}
    assert payload["transparent"] is True


def test_a_path_moves_an_object_at_its_pace_and_turns_it_along_the_way():
    b = built(scene({"id": "w", "kind": "mannequin", "action": "walk",
                     "path": {"points": [[0, 0], [4, 0]], "from": 0, "to": 1.9}}))
    xs = [b.local["w"]["p"][n][0] for n in range(20)]
    assert xs[0] == 0 and xs[-1] == pytest.approx(4) and xs[10] == pytest.approx(4 * 10 / 19)
    assert b.local["w"]["r"][5][1] == pytest.approx(90)
    # The walk's cycle follows the ground covered: a stride of 0.82 the height.
    phase = b.local["w"]["dist"][19] / (0.82 * 1.75)
    assert phase == pytest.approx(4 / 1.435)


def test_facing_turns_an_object_to_another():
    sc = scene_mod.normalize(scene({"id": "a", "kind": "mannequin", "at": [0, 0], "facing": "b"},
                                   box("b", at=[3, 3])))
    assert sc["objects"][0]["rotation"][1] == pytest.approx(45)


PARTS = {"m": {"box": [[-0.02, 0, -0.02], [0.02, 0.07, 0.02]], "parts": [
    {"key": "0", "name": "base", "box": [[-0.02, 0, -0.02], [0.02, 0.02, 0.02]]},
    {"key": "1", "name": "board", "box": [[-0.015, 0.02, -0.015], [0.015, 0.025, 0.015]]},
    {"key": "2", "name": "head", "box": [[-0.02, 0.04, -0.02], [0.02, 0.07, 0.02]]}]}}


def exploded(**spec) -> scene_mod.Built:
    raw = scene({"id": "m", "kind": "model", "src": "m.glb"},
                explode={"target": "m", "distance": 0.06, "from": 0.2, "to": 1.0, "ease": "linear", **spec})
    return built(raw, PARTS)


def test_an_exploded_view_moves_each_part_by_its_rank_and_the_first_stays():
    b = exploded(stagger=0)
    off = b.offsets["m"]
    assert "0" not in off
    assert off["1"][-1] == pytest.approx([0, 0.03, 0]) and off["2"][-1] == pytest.approx([0, 0.06, 0])
    assert off["2"][2] == pytest.approx([0, 0, 0]) and off["2"][6] == pytest.approx([0, 0.03, 0])


def test_the_farthest_part_starts_first_and_each_next_one_a_stagger_later():
    b = exploded(stagger=0.2)
    off = b.offsets["m"]
    head = [v[1] for v in off["2"]]
    board = [v[1] for v in off["1"]]
    first_head = next(n for n, v in enumerate(head) if v > 0)
    first_board = next(n for n, v in enumerate(board) if v > 0)
    assert first_board - first_head == 2


def test_an_exploded_view_comes_back_when_it_is_asked_to():
    b = exploded(stagger=0, back=[1.2, 1.8])
    assert b.offsets["m"]["2"][11] == pytest.approx([0, 0.06, 0])
    assert b.offsets["m"]["2"][19] == pytest.approx([0, 0, 0], abs=1e-9)


def test_parts_of_an_assembly_keep_their_files_places_and_the_group_stands_on_its_base():
    """Separate files of one assembly, placed by their files, make a group
    whose base sits at its origin; a fit scales the whole group."""
    raw = scene({"id": "dev", "kind": "group", "at": [1, 0], "fit": {"height": 0.14}},
                {"id": "lo", "kind": "model", "src": "lo.stl", "parent": "dev", "place": "file"},
                {"id": "hi", "kind": "model", "src": "hi.stl", "parent": "dev", "place": "file"},
                explode={"target": "dev", "distance": 0.02, "from": 0, "to": 0.5, "stagger": 0})
    m = {"lo": {"box": [[0.10, 0.20, 0.30], [0.14, 0.22, 0.34]], "parts": []},
         "hi": {"box": [[0.10, 0.23, 0.30], [0.14, 0.27, 0.34]], "parts": []}}
    b = built(raw, m)
    lo, hi = b.rest_box["dev"]
    assert lo == pytest.approx([-0.02, 0, -0.02]) and hi == pytest.approx([0.02, 0.07, 0.02])
    assert b.local["dev"]["s"][0] == pytest.approx([2, 2, 2])
    world_lo = b.boxes(0)["lo"]
    assert world_lo.min(axis=0) == pytest.approx([0.96, 0, -0.04])
    # The upper part moves 0.02 in the group's frame: 0.04 in the world.
    up = b.boxes(19)["hi"].min(axis=0)[1] - b.boxes(0)["hi"].min(axis=0)[1]
    assert up == pytest.approx(0.04)


def test_a_label_is_pinned_beside_its_part_and_follows_it_across_a_move():
    raw = scene({"id": "m", "kind": "model", "src": "m.glb"},
                explode={"target": "m", "distance": 0.06, "from": 0, "to": 1.5, "stagger": 0},
                labels=[{"target": "m/head", "text": "Head", "from": 0.5}],
                camera={"rig": "orbit", "target": "m", "start": {"distance": 0.3, "azimuth": -30}, "end": {
                    "azimuth": 30}})
    b = built(raw, PARTS, style="showcase")
    pins = b.labels[0]["pins"]
    # Shown from its first frame (0.5 s at 10 fps), as the step label.
    assert pins[:5] == [None] * 5 and pins[5] is not None
    assert b.labels[0]["start"] == 0.5 and b.labels[0]["end"] is None
    from motion_engine import camera as cam
    for n in range(8, 20):
        lo, hi, m = b.part_box("m", "head", n)
        centre = (m[:3, :3] @ ((lo + hi) / 2)) + m[:3, 3]
        xy, _ = cam.project(b.camera[n], centre, 320, 180)
        assert pins[n][1] == pytest.approx(xy[0][1], abs=0.01)
        assert pins[n][0] > xy[0][0]
    assert pins[6][1] > pins[19][1]


def test_a_label_that_ends_before_the_clip_is_cut_at_its_end_and_says_it():
    raw = scene(box(), labels=[{"target": "a", "text": "Lid", "from": 0.2, "to": 1.0}])
    label = built(raw, style="showcase").labels[0]
    shown = [n for n, pin in enumerate(label["pins"]) if pin is not None]
    assert shown == list(range(2, 10)) and label["end"] == 1.0 and label["start"] == 0.2


def test_an_auto_distance_auto_fills_more_of_the_frame_in_a_showcase():
    """A reference leaves the video model room, a product fills
    its frame."""
    from motion_engine import camera as cam
    raw = scene(box(size=[0.4, 1, 0.4]), size=[180, 320], camera={"target": "a", "start": {"distance": "auto", "elevation": 0}})
    shares = []
    for style in ("reference", "showcase"):
        b = built(raw, style=style)
        xy, _ = cam.project(b.camera[0], np.array([[0, 0, 0], [0, 1, 0]]), 180, 320)
        shares.append(abs(xy[0][1] - xy[1][1]) / 320)
    # The showcase's 0.76 of the frame for what it frames, its sides included: the box's
    # height is about 0.66 of it.
    assert shares[0] < 0.62 and 1.15 * shares[0] < shares[1] < 0.72, shares


@pytest.mark.parametrize("size", [[0.6, 0.3, 0.6], [0.5, 0.5, 0.5], [0.8, 0.04, 0.8], [0.2, 0.9, 0.2],
                                   [1.2, 0.2, 0.3], [0.1, 0.1, 1.0]])
@pytest.mark.parametrize("frame", [[320, 180], [180, 320], [240, 240]])
def test_an_auto_distance_cuts_no_corner_of_a_product(size, frame):
    """Turned, from above, from a height, on an orbit, and with the product
    itself turned or spinning."""
    from motion_engine import camera as cam
    views = [({"azimuth": -28, "elevation": 14}, {}), ({"azimuth": 45, "elevation": 0}, {}),
             ({"azimuth": 45, "elevation": 60}, {}), ({"elevation": 89}, {}), ({"azimuth": 30, "height": 0.6}, {}),
             ({"azimuth": 45, "height": -0.1, "mm": 85}, {}), ({"azimuth": -50, "elevation": 30}, {"azimuth": 50})]
    for start, end in views:
        for turn in ({}, {"rotation": [0, 45, 0]}, {"spin": 180}):
            raw = scene(box(size=size, rotation=turn.get("rotation", [0, 0, 0])), size=frame, duration=1, fps=8,
                        animate=[{"target": "a", "prop": "rotation.y", "keys": [[0, 0], [0.9, turn["spin"]]]}]
                        if "spin" in turn else [],
                        camera={"rig": "orbit" if end else "static", "target": "a",
                                "start": {"distance": "auto", **start}, **({"end": end} if end else {})})
            b = built(raw, style="showcase")
            for n in range(b.frames):
                xy, depth = cam.project(b.camera[n], b.world_box("a", n), *frame)
                off = np.abs(xy / np.array(frame) - 0.5).max()
                assert (depth > 0).all() and off <= 0.465, (start, turn, n, off)


def test_a_scene_holds_no_brand_of_its_own():
    with pytest.raises(scene_mod.SceneError, match="brand: a scene's labels take the brand the templates take"):
        scene_mod.normalize(scene(box(), brand={"accent": "#00ff00"}))


def test_the_page_gets_only_what_moves_per_frame():
    b = built(scene(box(), box("b", at=[2, 0])))
    p = b.payload("clay")
    assert p["camera"][0].keys() >= {"eye", "look", "up", "vfov", "near", "far"}
    assert all("v" in o["p"] for o in p["objects"]) and p["labels"] == []
    assert 0 < p["depth"][0] < p["depth"][1]


def test_the_checks_find_a_lost_subject_a_camera_inside_and_a_float():
    raw = scene(box("a", size=[1, 1, 1]), box("b", at=[0, 2, 6]), box("c", at=[0.2, 0]),
                camera={"rig": "pan", "target": "a", "start": {"distance": 0.3}, "end": {"pan": 170}})
    notes = scene_checks.checks(built(raw))
    text = "\n".join(notes)
    assert "the camera does not see 'a'" in text
    assert "the camera is inside 'a'" in text
    assert "'b' floats 2.00 m above the floor" in text
    assert "'a' and 'c' sink into each other" in text


def test_a_reference_says_what_most_generators_take_and_what_a_generator_follows():
    raw = scene(box(), {"id": "p", "kind": "mannequin", "height": 3.0}, duration=0.5, fps=12,
                labels=[{"target": "a", "text": "A"}],
                camera={"rig": "orbit", "target": "a", "start": {"distance": 4}, "end": {"azimuth": 120}})
    text = "\n".join(scene_checks.checks(built(raw)))
    for said in ("1.8 to 30.2 seconds", "24 to 60 frames", "is 3.00 m tall", "no text", "moves fast"):
        assert said in text, said
    assert "check the generator's own limits" in text
    calm = scene(box(), duration=4, fps=24, size=[1280, 720], camera={"rig": "orbit", "target": "a", "start": {"distance": 4},
                                                    "end": {"azimuth": 30}})
    assert scene_checks.checks(built(calm)) == []
    half = scene(box(), duration=4.5, fps=24, size=[1280, 720], camera={"target": "a", "start": {"distance": 4}})
    assert any("rounded up" in n for n in scene_checks.checks(built(half)))


def test_a_pose_pass_frame_draws_each_figure_where_it_stands():
    b = built(scene({"id": "p", "kind": "mannequin", "at": [0, 0]}, size=[320, 180],
                    camera={"target": "p", "start": {"distance": 4, "elevation": 0}}),
              {"p": {"box": [[-0.25, 0, -0.15], [0.25, 1.75, 0.15]], "parts": []}})
    img = np.array(scene_checks.pose_frame(b, 0))
    ys, xs = np.nonzero(img.sum(axis=2))
    assert 140 < xs.mean() < 180 and ys.min() < 60 and ys.max() > 120
    assert tuple(img[ys[0], xs[0]]) != (0, 0, 0)
    witness = scene_checks.witness(b, 0, 200, 120)
    assert witness.size == (200, 120)


def test_the_eight_props_of_the_world_and_light_presets_are_complete():
    for name in mat_mod.LIGHTS:
        light = mat_mod.light(name, "light")
        assert {"hemi", "key", "env", "exposure"} <= set(light)
    assert math.isclose(sum(1 for _ in mat_mod.MATERIALS), len(mat_mod.MATERIALS))
    for style in mat_mod.STYLES:
        assert mat_mod.STYLE_LIGHT[style] in mat_mod.LIGHTS and mat_mod.STYLE_MATERIAL[style] in mat_mod.MATERIALS


def test_only_frames_where_something_moves_redraw_the_shadows():
    """A camera move alone keeps the shadows; a move, an opacity or a
    material change of an object draws them again."""
    still = built(scene(box(), camera={"rig": "orbit", "target": "a", "start": {"distance": 4},
                                       "end": {"azimuth": 90}}))
    assert still.payload("beauty")["moved"] == []
    raw = scene(box(), box("b", at=[2, 0]), animate=[
        {"target": "a", "prop": "position.y", "keys": [[0.5, 0], [0.8, 1]]},
        {"target": "b", "prop": "material", "keys": [[1.2, "clay"], [1.5, "xray"]]}])
    moved = built(raw).payload("beauty")["moved"]
    assert moved == [6, 7, 8, 13, 14, 15]


def test_a_rotation_of_one_number_is_the_yaw():
    sc = scene_mod.normalize(scene(box(rotation=90), box("b", yaw=-30)))
    assert sc["objects"][0]["rotation"] == [0, 90, 0] and sc["objects"][1]["rotation"] == [0, -30, 0]


def test_a_walk_that_ends_in_a_seat_steps_its_legs_until_it_sits():
    """A walk named in the pose keys moves with the ground covered, then
    blends into the sitting pose."""
    raw = scene({"id": "w", "kind": "mannequin", "path": {"points": [[0, 0], [3, 0]], "from": 0, "to": 1.2}},
                animate=[{"target": "w", "prop": "pose", "keys": [[0, "walk"], [1.2, "walk"], [1.6, "sit"]]}])
    b = built(raw, {"w": {"box": [[-0.25, 0, -0.15], [0.25, 1.75, 0.15]], "parts": []}})
    hips = [f["q"]["hip_l"] for f in b.joints["w"]["frames"]]
    assert hips[2] != hips[5]
    assert b.joints["w"]["frames"][19]["drop"] == pytest.approx(-0.27)


# ------------------------------------------------------------ parts, sizes and fused moves


def test_a_groups_parts_explode_in_the_order_they_stand_not_the_order_listed():
    """Stacked boxes of different heights, listed out of order: the base
    stays and the lid moves the farthest."""
    raw = scene({"id": "g", "kind": "group"},
                box("lid", size=[0.04, 0.02, 0.04], at=[0, 0.045, 0], parent="g"),
                box("base", size=[0.04, 0.04, 0.04], at=[0, 0], parent="g"),
                box("board", size=[0.03, 0.005, 0.03], at=[0, 0.04, 0], parent="g"),
                explode={"target": "g", "distance": 0.1, "from": 0, "to": 1, "stagger": 0, "ease": "linear"})
    off = built(raw).offsets["g"]
    assert "base" not in off
    assert off["board"][-1] == pytest.approx([0, 0.05, 0]) and off["lid"][-1] == pytest.approx([0, 0.1, 0])


def test_an_exploded_view_comes_back_nearest_part_first_and_no_part_passes_its_neighbour():
    raw = scene({"id": "g", "kind": "group"},
                *[box(f"p{k}", size=[0.1, 0.1, 0.1], at=[0, 0.1 * k, 0], parent="g") for k in range(4)],
                duration=3, explode={"target": "g", "distance": 0.6, "from": 0, "to": 0.6, "stagger": 0.3,
                                     "back": [1.6, 2.2]})
    b = built(raw)
    for n in range(b.frames):
        bottoms = [b.boxes(n)[f"p{k}"][:, 1].min() for k in range(4)]
        tops = [b.boxes(n)[f"p{k}"][:, 1].max() for k in range(4)]
        assert all(bottoms[k + 1] >= tops[k] - 1e-9 for k in range(3)), n


def test_a_turn_after_a_walk_waits_for_its_first_key():
    """A path heading along +x faces 90 degrees until the turn's first key,
    which holds another yaw."""
    raw = scene({"id": "w", "kind": "mannequin", "action": "walk",
                 "path": {"points": [[0, 0], [2, 0]], "from": 0, "to": 1.0}},
                animate=[{"target": "w", "prop": "rotation.y", "ease": "linear", "keys": [[1.2, 0], [1.6, 180]]}])
    yaw = [r[1] for r in built(raw).local["w"]["r"]]
    assert yaw[:12] == pytest.approx([90] * 12) and yaw[16] == pytest.approx(180)


def test_sizes_are_in_the_world_a_fitted_group_included():
    raw = scene({"id": "g", "kind": "group", "fit": {"height": 0.12}},
                box("lo", size=[0.5, 0.4, 0.5], parent="g"), box("lid", size=[0.5, 0.2, 0.5], at=[0, 0.4, 0],
                                                                 parent="g"))
    b = built(raw)
    assert b.size("lid") == pytest.approx([0.1, 0.04, 0.1])


def test_an_object_scaled_from_nothing_has_the_size_it_grows_to():
    """A pop-in: its first frame is no box at all."""
    raw = scene({"id": "t", "kind": "model", "src": "t.glb"}, animate=[
        {"target": "t", "prop": "scale", "keys": [[0, 0], [1, 1]]}])
    b = built(raw, {"t": {"box": [[-0.75, 0, -0.75], [0.75, 0.75, 0.75]], "parts": []}})
    notes = scene_checks.checks(b)
    assert np.allclose(b.size("t"), [1.5, 0.75, 1.5]) and not [n for n in notes if "units" in n], notes


def test_auto_frames_the_width_of_a_wide_low_subject():
    w, h = 320, 180
    raw = scene(box("wide", size=[6, 0.2, 0.5]), size=[w, h],
                camera={"target": "wide", "start": {"distance": "auto", "elevation": 0}})
    b = built(raw)
    from motion_engine import camera as cam
    xy, _ = cam.project(b.camera[0], b.boxes(0)["wide"], w, h)
    assert xy[:, 0].min() >= 0 and xy[:, 0].max() <= w
    assert xy[:, 0].max() - xy[:, 0].min() > 0.4 * w


def test_two_figures_walking_the_same_ground_take_the_same_steps():
    raw = scene({"id": "slow", "kind": "mannequin", "action": "walk",
                 "path": {"points": [[0, 0], [3, 0]], "from": 0, "to": 1.9}},
                {"id": "fast", "kind": "mannequin", "action": "walk", "at": [0, 2],
                 "path": {"points": [[0, 2], [3, 2]], "from": 0, "to": 0.9}}, duration=2)
    j = built(raw).joints
    assert j["slow"]["frames"][19]["q"]["hip_l"] == pytest.approx(j["fast"]["frames"][19]["q"]["hip_l"])
    assert j["slow"]["frames"][9]["q"]["hip_l"] != pytest.approx(j["fast"]["frames"][9]["q"]["hip_l"])


def test_every_fault_of_an_object_is_said_and_what_names_it_stays_quiet():
    raw = scene(box("a", at="here", scale=-1, opacity=4), box("b"),
                animate=[{"target": "a", "prop": "opacity", "keys": [[0, 1]]}],
                labels=[{"target": "a", "text": "A"}],
                camera={"rig": "spin", "target": "a", "start": {"distance": 3, "mm": 2}})
    with pytest.raises(scene_mod.SceneError) as err:
        scene_mod.normalize(raw)
    text = "\n".join(err.value.faults)
    for said in ("'a'.at", "'a'.scale", "'a'.opacity", "camera.rig: no rig 'spin'", "camera.start.mm"):
        assert said in text, said
    assert "no object 'a'" not in text


def test_a_short_reference_names_the_shots_most_generators_make():
    raw = scene(box(), duration=3, fps=24, size=[1280, 720], camera={"target": "a", "start": {"distance": 4}})
    assert any("make shots of 4 s or more" in n for n in scene_checks.checks(built(raw)))


def _ref(camera, duration=4) -> dict:
    return scene(box(size=[0.5, 1.7, 0.4]), duration=duration, fps=24, size=[1280, 720], camera=camera)


def _fused(raw) -> list[str]:
    return [n for n in scene_checks.checks(built(raw)) if "at once" in n]


@pytest.mark.parametrize("camera", [
    {"rig": "push", "start": {"distance": 5, "height": 0.75}, "end": {"distance": 3.75}},
    {"rig": "pull", "start": {"distance": 3.5, "height": 0.75}, "end": {"distance": 5.25}},
    {"rig": "crane", "start": {"distance": 3.8, "height": -0.4}, "end": {"height": 2.0}},
    {"rig": "pedestal", "start": {"distance": 4.5, "height": -0.25}, "end": {"pedestal": 1.0}},
    {"rig": "arc", "start": {"distance": 4.2, "elevation": 6, "azimuth": -45}, "end": {"azimuth": 0, "distance": 3.6}},
    {"rig": "truck", "start": {"distance": 6.5, "height": -0.3, "truck": -1.5}, "end": {"truck": 1.5}},
    {"rig": "orbit", "start": {"distance": 3.8, "elevation": 10, "azimuth": -45}, "end": {"azimuth": 45}},
    {"rig": "dolly_zoom", "start": {"distance": 3, "mm": 50}, "end": {"distance": 6}},
    {"rig": "push", "start": {"distance": 4}, "end": {"distance": 3}, "shake": "handheld"},
], ids=["push", "pull", "crane", "pedestal", "gimbal-arc", "truck", "orbit", "dolly-zoom", "handheld"])
def test_each_standard_move_is_one_move(camera):
    """The skill's standard moves, at an ad's numbers: none is fused or
    fast, a shake adds next to nothing, and a dolly zoom's lens is its
    push."""
    notes = scene_checks.checks(built(_ref({"target": "a", **camera}, duration=5)))
    assert not [n for n in notes if "at once" in n or "moves fast" in n], notes


def test_a_push_a_turn_and_a_rise_at_once_are_fused_and_named():
    raw = _ref({"rig": "free", "target": "a", "start": {"distance": 10, "elevation": 3, "azimuth": -75},
                "end": {"distance": 3.3, "elevation": 34, "azimuth": 35}}, duration=10)
    found, = _fused(raw)
    assert found.startswith("The shot makes a push or a pull, a turn or a slide and a rise or a fall at once")
    assert "A generator follows it, but one move a shot reads as filmed" in found
    assert "split it into shots with hard cuts" in found


def test_three_middling_moves_at_once_are_fused_though_none_is_large():
    raw = _ref({"rig": "free", "target": "a", "start": {"distance": 4, "elevation": 5, "azimuth": 0},
                "end": {"distance": 3, "elevation": 20, "azimuth": 20}})
    assert _fused(raw), "a quarter closer, 20 degrees around and 15 degrees up, all at once"


def test_two_large_moves_are_fused_and_a_small_second_one_is_not():
    two = _ref({"rig": "free", "target": "a", "start": {"distance": 6, "azimuth": -60},
                "end": {"distance": 3, "azimuth": 30}})
    assert _fused(two), "a push to half the distance while turning 90 degrees"
    small = _ref({"rig": "free", "target": "a", "start": {"distance": 4, "azimuth": -45},
                  "end": {"distance": 3.4, "azimuth": 0}})
    assert _fused(small) == [], "an arc that comes a little closer"


def test_keys_that_wander_through_several_moves_are_fused():
    """A keys shot is judged by what its camera does, as a rig's is."""
    raw = _ref({"rig": "keys", "keys": [{"t": 0, "eye": [0, 1.6, 8], "look": [0, 0.85, 0]},
                                        {"t": 2, "eye": [4, 1.6, 4], "look": [0, 0.85, 0]},
                                        {"t": 4, "eye": [2, 4.0, 2], "look": [0, 0.85, 0]}]})
    assert _fused(raw)


def test_several_shots_are_advice_that_names_each_shot_and_a_fused_one_by_its_seconds():
    raw = _ref({"shots": [
        {"rig": "push", "target": "a", "from": 0, "to": 3, "start": {"distance": 5}, "end": {"distance": 4}},
        {"rig": "free", "target": "a", "from": 3, "to": 8,
         "start": {"distance": 8, "elevation": 3, "azimuth": -60}, "end": {"distance": 3, "elevation": 35,
                                                                          "azimuth": 40}},
        {"rig": "truck", "target": [0, 1, 0], "from": 8, "start": {"distance": 6, "truck": -1},
         "end": {"truck": 1}}]}, duration=10)
    b = built(raw)
    notes = scene_checks.checks(b)
    assert any(n.startswith("The reference has several shots: name each shot in the prompt, in order") for n in notes)
    assert [n for n in notes if "at once" in n][0].startswith("Shot 2 (3 to 8 s) makes")
    assert not any("render one reference a shot" in n for n in notes)
    assert scene_checks.shot_lines(b) == ["1. 0 to 3 s: push on 'a'", "2. 3 to 8 s: free on 'a'",
                                          "3. 8 to 10 s: truck on [0, 1, 0]"]


def test_a_fast_truck_is_seen_as_fast():
    raw = scene(box(), duration=2, fps=24, size=[1280, 720],
                camera={"rig": "truck", "target": "a", "start": {"distance": 3}, "end": {"truck": 8}})
    assert any("moves fast" in n for n in scene_checks.checks(built(raw)))


def test_a_very_heavy_scene_is_told_to_decimate():
    b = built(scene(box()), {"a": {"box": [[-0.5, 0, -0.5], [0.5, 1, 0.5]], "parts": [], "tris": 3_000_000}})
    assert any("3,000,000 triangles" in n and "Decimate" in n for n in scene_checks.checks(b))


def test_a_label_pinned_outside_the_frame_is_named():
    raw = scene(box(), box("far", at=[40, 0]), style="showcase", labels=[{"target": "far", "text": "Away"}],
                camera={"target": "a", "start": {"distance": 3, "elevation": 0}})
    b = built(raw, style="showcase")
    assert any("\"Away\" is pinned outside the frame" in n for n in scene_checks.checks(b))


def test_the_depth_range_holds_the_floor_the_camera_sees():
    b = built(scene(box(), camera={"target": "a", "start": {"distance": 4, "elevation": 20}}))
    floor = scene_mod._floor_near(b.camera[0], 320 / 180)
    assert floor is not None and b.depth_range[0] <= floor
    assert b.depth_range[0] < 3.0


def test_centre_with_an_even_count_keeps_a_middle_part_still():
    raw = scene({"id": "g", "kind": "group"},
                *[box(f"p{k}", size=[0.1, 0.1, 0.1], at=[0, 0.1 * k, 0], parent="g") for k in range(4)],
                explode={"target": "g", "distance": 0.2, "from": 0, "to": 1, "fixed": "centre"})
    off = built(raw).offsets["g"]
    assert "p1" not in off and off["p0"][-1][1] < 0 < off["p2"][-1][1]


def test_keys_take_the_same_forms_as_an_objects_place_and_turn():
    raw = scene(box(), animate=[{"target": "a", "prop": "position", "ease": "linear", "keys": [[0, [0, 0]],
                                                                                                 [1.9, [2, 1]]]},
                                {"target": "a", "prop": "rotation", "keys": [[0, 0], [1, 45]]}])
    loc = built(raw).local["a"]
    assert loc["p"][19] == pytest.approx([2, 0, 1]) and loc["r"][19] == pytest.approx([0, 45, 0])


def test_the_last_frame_is_sampled_where_an_exploded_view_peaks():
    raw = scene({"id": "g", "kind": "group"}, box("lo", parent="g"), box("hi", at=[0, 1, 0], parent="g"),
                duration=2.5, fps=10,
                explode={"target": "g", "distance": 1, "from": 2.0, "to": 2.4, "stagger": 0, "ease": "linear"})
    b = built(raw)
    assert b.sampled()[-1] == b.frames - 1
    assert b.extent("g")[1][1] == pytest.approx(3.0)


def test_the_shadow_box_holds_what_casts_and_leaves_out_a_ground_plane():
    b = built(scene(box(), {"id": "ground", "kind": "plane", "size": [60, 60]}))
    assert b.shadow_box["radius"] < 2


def _figure(yaw: float):
    return built(scene({"id": "p", "kind": "mannequin", "at": [0, 0], "rotation": yaw, "pose": "t_pose"},
                       size=[320, 180], camera={"target": "p", "start": {"distance": 4, "elevation": 0}}),
                 {"p": {"box": [[-0.9, 0, -0.15], [0.9, 1.75, 0.15]], "parts": []}})


def test_a_figure_seen_from_behind_has_no_face_in_the_pose_pass():
    colours = {tuple(c) for c in np.array(scene_checks.pose_frame(_figure(180), 0)).reshape(-1, 3)}
    face = [scene_checks.COLOURS[scene_checks.COCO.index(k)] for k in ("nose", "eye_r", "eye_l")]
    assert not any(c in colours for c in face)
    front = {tuple(c) for c in np.array(scene_checks.pose_frame(_figure(0), 0)).reshape(-1, 3)}
    assert all(c in front for c in face)


def test_the_right_wrists_colour_is_on_the_figures_right_arm():
    """Facing the camera, the figure's right hand is on the picture's left."""
    b = _figure(0)
    img = np.array(scene_checks.pose_frame(b, 0))
    from motion_engine import camera as cam
    pts = scene_checks.pose_points(b, "p", 0)
    (xr, yr), (xl, _) = cam.project(b.camera[0], np.array([pts["wrist_r"], pts["wrist_l"]]), 320, 180)[0]
    assert xr < 160 < xl
    # OpenPose's right wrist is its fifth point, drawn in this colour.
    colour = (170, 255, 0)
    assert tuple(img[int(round(yr)), int(round(xr))]) == colour


# ------------------------------------------------------------- a person inside an object

def solid_of(box: list, blocks: list) -> dict:
    """What the page answers of where an object is solid, for one made of
    solid blocks ``(lo, hi)``: columns across the box's floor plan, 32 along
    its longer side, each with the heights its blocks cover."""
    lo, hi = np.array(box[0], float), np.array(box[1], float)
    size = hi - lo
    nx = max(1, math.ceil(32 * size[0] / max(size[0], size[2])))
    nz = max(1, math.ceil(32 * size[2] / max(size[0], size[2])))
    sx, sz = size[0] / nx, size[2] / nz
    spans = []
    for i in range(nx):
        for j in range(nz):
            x, z = lo[0] + (i + 0.5173) * sx, lo[2] + (j + 0.4829) * sz
            ys = sorted((b[0][1], b[1][1]) for b in blocks if b[0][0] <= x <= b[1][0] and b[0][2] <= z <= b[1][2])
            merged: list[list[float]] = []
            for a, b in ys:
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            spans.append([y for pair in merged for y in pair])
    return {"from": [lo[0], lo[2]], "cell": [sx, sz], "count": [nx, nz], "spans": spans}


def legs(w: float, d: float, top: float, side: float) -> list:
    return [((x - side / 2, 0, z - side / 2), (x + side / 2, top, z + side / 2))
            for x in (-w / 2 + side, w / 2 - side) for z in (-d / 2 + side, d / 2 - side)]


# The archive's table_medium fitted to 0.75 m (a top and four legs) and its
# chair_A fitted to 0.9 m (a seat at 0.37 m, a back on its -z side, four
# legs), as the page measures them.
TABLE_BOX = [[-0.75, 0, -0.75], [0.75, 0.75, 0.75]]
TABLE = {"box": TABLE_BOX, "parts": [], "solid": solid_of(TABLE_BOX, [
    ((-0.75, 0.68, -0.75), (0.75, 0.75, 0.75)), *legs(1.5, 1.5, 0.68, 0.1)])}
CHAIR_BOX = [[-0.268, 0, -0.302], [0.268, 0.9, 0.302]]
CHAIR = {"box": CHAIR_BOX, "parts": [], "solid": solid_of(CHAIR_BOX, [
    ((-0.268, 0.32, -0.302), (0.268, 0.37, 0.302)), ((-0.24, 0.37, -0.302), (0.24, 0.9, -0.12)),
    *legs(0.536, 0.604, 0.32, 0.04)])}

# A reference that went wrong: the table is 1.5 m wide, so both chairs
# and the people on them are under its top.
CAFE = {
    "style": "reference", "size": [1280, 720], "fps": 24, "duration": 6,
    "objects": [
        {"id": "wall_left", "kind": "box", "size": [3.5, 3.0, 0.15], "at": [-1.75, -2.6]},
        {"id": "counter", "kind": "box", "size": [1.6, 1.05, 0.6], "at": [3.4, -1.9]},
        {"id": "table", "kind": "model", "asset": "kaykit-furniture-bits/table_medium", "fit": {"height": 0.75},
         "at": [1.1, -1.6], "hero": True},
        {"id": "chair_woman", "kind": "model", "asset": "kaykit-furniture-bits/chair_A", "fit": {"height": 0.9},
         "at": [0.4, -1.6], "rotation": 90},
        {"id": "chair_man", "kind": "model", "asset": "kaykit-furniture-bits/chair_A", "fit": {"height": 0.9},
         "at": [1.8, -1.6], "rotation": -90},
        {"id": "man", "kind": "mannequin", "height": 1.8, "pose": "sit", "at": [1.8, -1.6], "rotation": -150},
        {"id": "woman", "kind": "mannequin", "height": 1.68, "pose": "stand", "action": "walk", "at": [-3.8, 0.3],
         "path": {"points": [[-3.8, 0.3], [-1.5, -0.2], [-0.2, -1.0], [0.1, -1.55], [0.4, -1.6]],
                  "from": 0.2, "to": 3.9}}],
    "animate": [
        {"target": "man", "prop": "rotation.y", "keys": [[2.4, -150], [3.3, -90]], "ease": "inOutSine"},
        {"target": "woman", "prop": "pose", "keys": [[4.0, "stand"], [4.8, "sit"]], "ease": "inOutSine"}],
    "camera": {"rig": "push", "target": [0.6, 0.9, -1.4], "ease": "inOutSine",
               "start": {"distance": 6.0, "azimuth": 0, "elevation": 8, "mm": 28}, "end": {"distance": 4.6}}}
CAFE_MEASURES = {"table": TABLE, "chair_woman": CHAIR, "chair_man": CHAIR}


def cafe(*changes) -> dict:
    """The cafe with objects changed by id, and animations replaced by
    target and property."""
    raw = json.loads(json.dumps(CAFE))
    for change in changes:
        if "id" in change:
            obj = next(o for o in raw["objects"] if o["id"] == change["id"])
            obj.update(change)
        else:
            raw["animate"] = [a for a in raw["animate"] if (a["target"], a["prop"]) != (change["target"], change["prop"])]
            raw["animate"].append(change)
    return raw


def with_solids(raw: dict, measures: dict) -> scene_mod.Built:
    """A scene built with the measures given, and each primitive solid
    through its box, as the page measures it."""
    sc = scene_mod.normalize(raw)
    m = measures_of(sc)
    for facts in m.values():
        facts["solid"] = solid_of(facts["box"], [facts["box"]])
    m.update(measures)
    return scene_mod.Built(sc, m)


def inside(notes: list[str], person: str, what: str) -> list[str]:
    return [n for n in notes if f"'{person}' is inside '{what}'" in n]


def seconds(said: str) -> tuple[float, float]:
    found = re.match(r"(?:From ([\d.]+) to ([\d.]+)|At ([\d.]+)) s", said)
    assert found, said
    first = float(found.group(1) or found.group(3))
    return first, float(found.group(2) or found.group(3))


def test_a_person_sitting_inside_a_table_is_found_at_the_seconds_it_sits():
    """The man sits from the start, the woman from 4.8 s: neither is told
    to leave the chair under it, and the box of either is in no sentence."""
    notes = scene_checks.checks(with_solids(CAFE, CAFE_MEASURES))
    man, = inside(notes, "man", "table")
    assert seconds(man) == (0.0, 6.0) and "'man' and 'chair_man', its seat," in man, man
    woman, = inside(notes, "woman", "table")
    first, last = seconds(woman)
    assert 3.5 <= first <= 4.8 and last == 6.0 and "'woman' and 'chair_woman', its seat," in woman, woman
    assert not inside(notes, "man", "chair_man") and not inside(notes, "woman", "chair_woman"), notes
    assert not [n for n in notes if "sink into" in n and ("'man'" in n or "'woman'" in n)], notes


def test_the_move_it_names_takes_the_person_and_the_seat_out():
    notes = scene_checks.checks(with_solids(CAFE, CAFE_MEASURES))
    man, = inside(notes, "man", "table")
    found = re.search(r"([\d.]+) m along ([+-])x", man)
    assert found, man
    x = 1.8 + float(found.group(1)) * (1 if found.group(2) == "+" else -1)
    moved = cafe({"id": "man", "at": [x, -1.6]}, {"id": "chair_man", "at": [x, -1.6]})
    assert not inside(scene_checks.checks(with_solids(moved, CAFE_MEASURES)), "man", "table")


def test_chairs_beyond_the_tables_edge_seat_their_people_with_no_warning():
    """The fixed cafe: each chair's front a hand beyond the table's edge,
    and the woman walks to her seat and turns to the table as the skill
    says."""
    fixed = cafe({"id": "chair_woman", "at": [0.0, -1.6]}, {"id": "chair_man", "at": [2.2, -1.6]},
                 {"id": "man", "at": [2.2, -1.6]},
                 {"id": "woman", "pose": "stand", "path": {
                     "points": [[-3.8, 0.3], [-1.6, -0.1], [-0.45, -0.55], [0.0, -0.95], [0.0, -1.6]],
                     "from": 0.2, "to": 3.9}},
                 {"target": "woman", "prop": "pose", "keys": [[0, "walk"], [3.9, "walk"], [4.7, "sit"]],
                  "ease": "inOutSine"},
                 {"target": "woman", "prop": "rotation.y", "keys": [[3.9, 180], [4.4, 90]], "ease": "inOutSine"})
    notes = scene_checks.checks(with_solids(fixed, CAFE_MEASURES))
    assert not [n for n in notes if "is inside" in n or "inside each other" in n], notes


def alone(*objects, duration=2) -> dict:
    return {"duration": duration, "fps": 24, "size": [1280, 720], "objects": list(objects),
            "camera": {"target": [0, 0.8, 0], "start": {"distance": 5}}}


def test_a_person_beside_a_table_or_with_legs_under_it_is_not_inside_it():
    """Standing a step from its edge, and seated on a chair whose front is
    under the top, the knees under it too."""
    raw = alone({"id": "table", "kind": "model", "src": "t.glb"},
                {"id": "standing", "kind": "mannequin", "at": [0.98, 0.5], "rotation": -90},
                {"id": "chair", "kind": "model", "src": "c.glb", "at": [1.0, -0.3], "rotation": -90},
                {"id": "seated", "kind": "mannequin", "pose": "sit", "at": [1.0, -0.3], "rotation": -90})
    notes = scene_checks.checks(with_solids(raw, {"table": TABLE, "chair": CHAIR}))
    assert not [n for n in notes if "is inside" in n], notes


def test_a_person_standing_in_a_table_or_sunk_into_a_seat_is_found():
    """Its thighs through the top, hips under a seat's top, and a chest a
    hand deep in the table's edge with the middle of the body outside it."""
    stool_box = [[-0.2, 0, -0.2], [0.2, 0.52, 0.2]]
    stool = {"box": stool_box, "parts": [], "solid": solid_of(stool_box, [
        ((-0.2, 0.4, -0.2), (0.2, 0.52, 0.2)), *legs(0.4, 0.4, 0.4, 0.04)])}
    raw = alone({"id": "table", "kind": "model", "src": "t.glb"},
                {"id": "standing", "kind": "mannequin", "at": [0.5, 0.2]},
                {"id": "stool", "kind": "model", "src": "s.glb", "at": [3, 0]},
                {"id": "sunk", "kind": "mannequin", "pose": "sit", "at": [3, 0]},
                {"id": "close", "kind": "mannequin", "pose": "sit", "at": [0.77, -0.4], "rotation": -90})
    notes = scene_checks.checks(with_solids(raw, {"table": TABLE, "stool": stool}))
    standing, = inside(notes, "standing", "table")
    assert seconds(standing) == (0.0, 2.0), standing
    sunk, = inside(notes, "sunk", "stool")
    assert "raise 'sunk'" in sunk and "make 'stool' lower" in sunk, sunk
    close, = inside(notes, "close", "table")
    assert "along +x" in close, close


def test_two_people_inside_each_other_are_found_and_two_side_by_side_are_not():
    raw = alone({"id": "a", "kind": "mannequin"}, {"id": "b", "kind": "mannequin", "at": [0.1, 0]},
                {"id": "c", "kind": "mannequin", "at": [2, 0]}, {"id": "d", "kind": "mannequin", "at": [2.5, 0]})
    notes = [n for n in scene_checks.checks(with_solids(raw, {})) if "inside each other" in n]
    assert len(notes) == 1 and "'a' and 'b' are inside each other: move them" in notes[0], notes


def test_a_person_is_checked_at_every_keys_time_between_the_half_seconds():
    """A table that shows for a moment only, over a seated person: found at
    its key's time."""
    raw = alone({"id": "table", "kind": "model", "src": "t.glb", "opacity": 0},
                {"id": "p", "kind": "mannequin", "pose": "sit"}, duration=3)
    raw["animate"] = [{"target": "table", "prop": "opacity", "keys": [[1.2, 0], [1.25, 1], [1.3, 0]]}]
    notes = scene_checks.checks(with_solids(raw, {"table": TABLE}))
    found, = inside(notes, "p", "table")
    first, last = seconds(found)
    assert 1.2 <= first <= last <= 1.3, found


def test_an_object_scaled_from_nothing_holds_no_one_until_it_grows():
    raw = alone({"id": "table", "kind": "model", "src": "t.glb"}, {"id": "p", "kind": "mannequin", "pose": "sit"})
    raw["animate"] = [{"target": "table", "prop": "scale", "keys": [[0, 0], [1, 1]]}]
    found, = inside(scene_checks.checks(with_solids(raw, {"table": TABLE})), "p", "table")
    assert seconds(found)[0] > 0, found


def test_the_frames_where_a_models_parts_move_apart_redraw_the_shadow():
    """A file's parts move by their offsets, not by their object's place."""
    raw = scene({"id": "m", "kind": "model", "src": "m.glb"}, duration=1, fps=10,
                explode={"target": "m", "distance": 0.3, "from": 0.3, "to": 0.6})
    parts = [{"key": "lid", "name": "lid", "box": [[-0.5, 0.5, -0.5], [0.5, 1, 0.5]]},
             {"key": "base", "name": "base", "box": [[-0.5, 0, -0.5], [0.5, 0.5, 0.5]]}]
    moved = built(raw, {"m": {"box": [[-0.5, 0, -0.5], [0.5, 1, 0.5]], "parts": parts}}).payload("beauty")["moved"]
    assert moved and min(moved) >= 3 and max(moved) <= 6 and 5 in moved, moved
