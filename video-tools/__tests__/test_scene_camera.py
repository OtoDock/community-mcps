"""The camera: every rig at sampled times, the lens in millimetres, a seeded
shake, and the numbers other tools read.

A scene's camera is computed here for every frame. A target's centre is
given by the scene; these tests give it directly.
"""

import math

import numpy as np
import pytest

from motion_engine import camera as cam


def centre(_oid, _frame):
    return np.array([0.0, 1.0, 0.0])


def moving(_oid, frame):
    return np.array([frame * 0.1, 1.0, 0.0])


def size(_oid):
    return np.array([1.0, 2.0, 1.0])


def run(shot: dict, frames: int = 25, fps: float = 24.0, aspect: float = 16 / 9, anchor=centre,
        objects=("subject",)):
    shots = cam.normalize({"target": "subject", **shot}, frames / fps, set(objects))
    return cam.track(shots, frames, fps, aspect, anchor, size)


def offset(frame: dict) -> np.ndarray:
    return np.array(frame["eye"]) - np.array([0.0, 1.0, 0.0])


def test_a_35_mm_lens_frames_as_blenders_default_camera():
    """36 mm along the longer side: 54.43 degrees across a 16:9 frame, and
    the same across the height of a 9:16 one."""
    v = cam.vfov_deg(35, 16 / 9)
    h = 2 * math.degrees(math.atan(math.tan(math.radians(v) / 2) * 16 / 9))
    assert h == pytest.approx(54.432, abs=0.01)
    assert cam.vfov_deg(35, 9 / 16) == pytest.approx(54.432, abs=0.01)
    assert cam.vfov_deg(50, 1.0) == pytest.approx(39.598, abs=0.01)


def test_a_static_shot_sits_at_its_distance_azimuth_and_elevation():
    track = run({"rig": "static", "start": {"distance": 4, "azimuth": 90, "elevation": 30}})
    eye = offset(track[0])
    assert np.linalg.norm(eye) == pytest.approx(4)
    assert eye[0] == pytest.approx(4 * math.cos(math.radians(30)))
    assert eye[1] == pytest.approx(2.0) and eye[2] == pytest.approx(0, abs=1e-9)
    assert track[0]["look"] == pytest.approx([0, 1, 0])
    assert all(f["eye"] == track[0]["eye"] for f in track)


def test_an_orbit_sweeps_the_azimuth_at_a_constant_distance_with_its_ease():
    track = run({"rig": "orbit", "ease": "linear", "start": {"distance": 3, "azimuth": 0, "elevation": 0},
                 "end": {"azimuth": 90}})
    for n, f in enumerate(track):
        eye = offset(f)
        assert np.linalg.norm(eye) == pytest.approx(3)
        assert math.degrees(math.atan2(eye[0], eye[2])) == pytest.approx(90 * n / 24 if n < 24 else 90)
    eased = run({"rig": "orbit", "start": {"distance": 3, "azimuth": 0, "elevation": 0}, "end": {"azimuth": 90}})
    az = [math.degrees(math.atan2(offset(f)[0], offset(f)[2])) for f in eased]
    assert az[3] < 90 * 3 / 24 and az[12] == pytest.approx(45, abs=0.1)


def test_a_dolly_moves_along_the_view_and_a_zoom_changes_only_the_lens():
    dolly = run({"rig": "dolly", "start": {"distance": 6}, "end": {"distance": 2}})
    assert np.linalg.norm(offset(dolly[0])) == pytest.approx(6)
    assert np.linalg.norm(offset(dolly[-1])) == pytest.approx(2)
    zoom = run({"rig": "zoom", "start": {"distance": 5, "mm": 24}, "end": {"mm": 85}})
    assert zoom[0]["eye"] == zoom[-1]["eye"] and zoom[0]["mm"] == 24 and zoom[-1]["mm"] == 85
    assert zoom[-1]["vfov"] < zoom[0]["vfov"]


def test_a_dolly_zoom_keeps_the_subjects_size_in_the_frame():
    track = run({"rig": "dolly_zoom", "start": {"distance": 3, "mm": 35, "elevation": 0}, "end": {"distance": 9}})
    point = np.array([0.0, 2.0, 0.0])
    heights = [abs(cam.project(f, point, 1920, 1080)[0][0][1] - 540) for f in track]
    assert max(heights) == pytest.approx(min(heights), rel=1e-6)
    assert track[-1]["mm"] == pytest.approx(105)


def test_truck_pedestal_and_crane_move_as_their_names_say():
    truck = run({"rig": "truck", "start": {"distance": 4, "elevation": 0}, "end": {"truck": 2}})
    d = np.array(truck[-1]["eye"]) - np.array(truck[0]["eye"])
    assert d == pytest.approx([2, 0, 0], abs=1e-9)
    assert np.array(truck[-1]["look"]) - np.array(truck[0]["look"]) == pytest.approx([2, 0, 0], abs=1e-9)
    ped = run({"rig": "pedestal", "start": {"distance": 4}, "end": {"pedestal": 1.5}})
    assert np.array(ped[-1]["eye"]) - np.array(ped[0]["eye"]) == pytest.approx([0, 1.5, 0], abs=1e-9)
    crane = run({"rig": "crane", "start": {"distance": 4, "elevation": 0}, "end": {"elevation": 60}})
    assert offset(crane[-1])[1] == pytest.approx(4 * math.sin(math.radians(60)))
    assert crane[-1]["look"] == pytest.approx([0, 1, 0])


def test_pan_and_tilt_turn_the_view_from_a_camera_that_stays():
    pan = run({"rig": "pan", "start": {"distance": 4, "elevation": 0}, "end": {"pan": 30}})
    assert pan[0]["eye"] == pytest.approx(pan[-1]["eye"])
    a = np.array(pan[0]["look"]) - np.array(pan[0]["eye"])
    b = np.array(pan[-1]["look"]) - np.array(pan[-1]["eye"])
    assert math.degrees(math.acos(np.dot(a, b) / np.linalg.norm(a) / np.linalg.norm(b))) == pytest.approx(30)
    # A pan to the right turns the view towards the camera's right.
    right, _, _ = cam.basis(np.array(pan[0]["eye"]), np.array(pan[0]["look"]))
    assert np.dot(b, right) > 0
    tilt = run({"rig": "tilt", "start": {"distance": 4, "elevation": 0}, "end": {"tilt": 20}})
    view = np.array(tilt[-1]["look"]) - np.array(tilt[-1]["eye"])
    assert math.degrees(math.asin(view[1] / np.linalg.norm(view))) == pytest.approx(20)


def test_height_puts_the_camera_that_high_above_the_centre_at_its_distance_along_the_ground():
    track = run({"rig": "static", "start": {"distance": 5, "height": 0.6, "azimuth": 0}})
    assert offset(track[0]) == pytest.approx([0, 0.6, 5])


def test_follow_lags_behind_a_moving_target_and_catches_up():
    track = run({"rig": "follow", "lag": 0.5, "start": {"distance": 3, "elevation": 0}}, frames=48, anchor=moving)
    behind = [moving("subject", n)[0] - f["look"][0] for n, f in enumerate(track)]
    assert behind[0] == pytest.approx(0)
    assert all(b > 0 for b in behind[1:])
    assert behind[-1] == pytest.approx(0.1 * 24 * 0.5 * (1 - math.exp(-47 / 12)), rel=0.2)
    still = run({"rig": "follow", "lag": 0, "start": {"distance": 3}}, anchor=moving)
    assert [f["look"][0] for f in still] == pytest.approx([0.1 * n for n in range(25)])


def test_a_path_passes_through_its_points_and_looks_at_the_target():
    pts = [[-4, 1, 4], [0, 2, 5], [4, 1, 4]]
    track = run({"rig": "path", "ease": "linear", "points": pts}, frames=49)
    assert track[0]["eye"] == pytest.approx(pts[0], abs=1e-6)
    assert track[-1]["eye"] == pytest.approx(pts[-1], abs=1e-6)
    assert min(np.linalg.norm(np.array(f["eye"]) - pts[1]) for f in track) < 0.15
    assert all(f["look"] == pytest.approx([0, 1, 0]) for f in track)


def test_keys_interpolate_the_eye_the_look_and_the_lens():
    track = run({"rig": "keys", "ease": "linear", "keys": [
        {"t": 0, "eye": [0, 1, 5], "look": [0, 1, 0], "mm": 30},
        {"t": 1, "eye": [5, 1, 0], "look": [0, 2, 0], "mm": 60}]})
    assert track[12]["eye"] == pytest.approx([2.5, 1, 2.5]) and track[12]["mm"] == pytest.approx(45)
    assert track[-1]["look"] == pytest.approx([0, 2, 0])


def test_auto_distance_frames_the_subject_and_shots_cut():
    shots = {"shots": [
        {"rig": "static", "target": "subject", "start": {"distance": "auto", "elevation": 0}, "to": 0.5},
        {"rig": "static", "target": "subject", "from": 0.5, "start": {"distance": 10, "azimuth": 90}}]}
    track = cam.track(cam.normalize(shots, 1.0, {"subject"}), 24, 24.0, 16 / 9, centre, size)
    top = cam.project(track[0], np.array([0, 2.0, 0]), 1920, 1080)[0][0][1]
    bottom = cam.project(track[0], np.array([0, 0.0, 0]), 1920, 1080)[0][0][1]
    assert (bottom - top) / 1080 == pytest.approx(cam.AUTO_FILL["reference"], abs=0.08)
    assert [n for n, f in enumerate(track) if f["cut"]] == [0, 12]
    assert track[11]["shot"] == 0 and track[12]["shot"] == 1


@pytest.mark.parametrize(("shot", "said"), [
    ({"rig": "orbit", "start": {"distance": 3}, "end": {"azimuth": 40, "distance": 2}},
     "the 'orbit' rig moves azimuth, and the shot also moves distance"),
    ({"rig": "spin", "start": {"distance": 3}}, "no rig 'spin'"),
    ({"rig": "static"}, "say how far the camera is"),
    ({"rig": "static", "start": {"distance": 3, "mm": 4}}, "outside 8 to 300"),
    ({"rig": "static", "target": "nobody", "start": {"distance": 3}}, "no object 'nobody'"),
    ({"rig": "static", "start": {"distance": 3, "zoom": 2}}, "the camera has no 'zoom'"),
    ({"rig": "path", "points": [[0, 0, 0]]}, "two or more points"),
])
def test_a_shot_that_is_wrong_says_why(shot, said):
    with pytest.raises(ValueError, match=said):
        cam.normalize({"target": "subject", **shot}, 1.0, {"subject"})


def test_a_gimbal_arc_goes_around_and_comes_closer_and_an_arc_still_refuses_a_lens():
    """The standard gimbal move: 45 degrees around the subject, 15%
    closer, aimed at it all the way."""
    track = run({"rig": "arc", "start": {"distance": 3.6, "azimuth": -45, "elevation": 6},
                 "end": {"azimuth": 0, "distance": 3.0}})
    first, last = offset(track[0]), offset(track[-1])
    assert np.linalg.norm(first) == pytest.approx(3.6) and np.linalg.norm(last) == pytest.approx(3.0)
    assert math.degrees(math.atan2(first[0], first[2])) == pytest.approx(-45)
    assert math.degrees(math.atan2(last[0], last[2])) == pytest.approx(0, abs=1e-6)
    assert all(f["look"] == pytest.approx([0.0, 1.0, 0.0]) for f in track)
    with pytest.raises(ValueError, match="the 'arc' rig moves azimuth, distance, elevation, height, and the "
                                         "shot also moves mm"):
        cam.normalize({"target": "subject", "rig": "arc", "start": {"distance": 3}, "end": {"mm": 50}}, 1.0,
                      {"subject"})


def test_the_free_rig_combines_moves():
    track = run({"rig": "free", "start": {"distance": 3, "azimuth": 0}, "end": {"distance": 2, "azimuth": 30}})
    assert np.linalg.norm(offset(track[-1])) == pytest.approx(2)


def test_a_shake_is_the_same_for_its_seed_and_another_for_another():
    base = {"rig": "static", "start": {"distance": 4}}
    a = run({**base, "shake": {"preset": "handheld", "seed": 7}})
    b = run({**base, "shake": {"preset": "handheld", "seed": 7}})
    c = run({**base, "shake": {"preset": "handheld", "seed": 8}})
    still = run(base)
    assert [f["look"] for f in a] == [f["look"] for f in b]
    assert [f["look"] for f in a] != [f["look"] for f in c]
    turns = []
    for f, s in zip(a, still):
        u = np.array(f["look"]) - np.array(f["eye"])
        v = np.array(s["look"]) - np.array(s["eye"])
        turns.append(math.degrees(math.acos(min(1, np.dot(u, v) / np.linalg.norm(u) / np.linalg.norm(v)))))
    assert 0.05 < max(turns) < 1.5


def test_an_impact_shakes_at_its_second_and_dies_away():
    track = run({"rig": "static", "start": {"distance": 4}, "shake": {"preset": "impact", "at": 0.25}},
                frames=48)
    still = run({"rig": "static", "start": {"distance": 4}}, frames=48)
    moved = [float(np.linalg.norm(np.array(f["eye"]) - np.array(s["eye"]))) for f, s in zip(track, still)]
    assert max(moved[:6]) == 0
    assert max(moved[6:12]) > 10 * max(moved[40:])


def test_the_camera_file_projects_as_the_tool_does():
    """Its intrinsics and its world to camera (OpenCV's axes) put a point on
    the same pixel as the frames, its principal point at the frame's centre
    in OpenCV's pixel coordinates."""
    track = run({"rig": "orbit", "start": {"distance": 4, "azimuth": -20, "elevation": 15}, "end": {"azimuth": 30},
                 "shake": "handheld"})
    data = cam.camera_file(track, 1280, 720, 24.0)
    assert data["sensor_mm"] == 36 and len(data["frames"]) == 25
    point = np.array([0.3, 1.4, -0.2])
    for f, frame in zip(track, data["frames"]):
        m = np.array(frame["world_to_camera"])
        p = m[:, :3] @ point + m[:, 3]
        assert p[2] > 0
        u = frame["fx"] * p[0] / p[2] + frame["cx"]
        v = frame["fy"] * p[1] / p[2] + frame["cy"]
        # OpenCV's pixel centres are on whole numbers, the tool's pixels on
        # half ones: the same point is half a pixel apart in the two.
        assert [u + 0.5, v + 0.5] == pytest.approx(cam.project(f, point, 1280, 720)[0][0].tolist(), abs=1e-3)


def test_a_push_from_auto_to_metres_moves_and_back():
    a = run({"rig": "push", "ease": "linear", "start": {"distance": "auto", "elevation": 0}, "end": {"distance": 1.5}})
    assert np.linalg.norm(offset(a[0])) > 2 and np.linalg.norm(offset(a[-1])) == pytest.approx(1.5)
    b = run({"rig": "pull", "start": {"distance": 1.5, "elevation": 0}, "end": {"distance": "auto"}})
    assert np.linalg.norm(offset(b[0])) == pytest.approx(1.5) and np.linalg.norm(offset(b[-1])) > 2


@pytest.mark.parametrize(("shot", "said"), [
    ({"rig": "crane", "start": {"distance": 3, "elevation": 10}, "end": {"height": 2}},
     "say the camera's height the same way at both ends"),
    ({"rig": "crane", "start": {"distance": 3}, "end": {"height": 2}},
     "say the camera's height the same way at both ends"),
    ({"rig": "static", "target": [0, 1, 0], "start": {"distance": "auto"}}, "this shot's target is a point"),
    ({"rig": "static", "start": {"distance": 3, "azimuth": float("nan")}}, "a number is expected"),
])
def test_a_camera_number_in_two_forms_or_not_a_number_is_refused(shot, said):
    with pytest.raises(ValueError, match=said):
        cam.normalize({"target": "subject", **shot}, 1.0, {"subject"})


def test_every_fault_of_every_shot_is_said_at_once():
    shots = {"shots": [{"rig": "spin", "target": "subject", "start": {"distance": 3, "mm": 2}},
                       {"rig": "static", "target": "nobody", "from": 0.5, "start": {"distance": 3}}]}
    with pytest.raises(ValueError) as err:
        cam.normalize(shots, 1.0, {"subject"})
    text = str(err.value)
    assert "shots[0].rig" in text and "shots[0].start.mm" in text and "shots[1].target: no object" in text


def test_a_long_follow_is_computed_once_a_frame():
    """Each frame is one step from the one before: a minute at 30 fps takes
    well under a second."""
    import time
    started = time.monotonic()
    track = run({"rig": "follow", "lag": 0.5, "start": {"distance": 3}}, frames=1800, fps=30.0, anchor=moving)
    assert time.monotonic() - started < 2.0 and len(track) == 1800
