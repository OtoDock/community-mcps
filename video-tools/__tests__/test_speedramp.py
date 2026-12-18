"""speed_ramp: segment math, expansion rules, validation, and the compiled
graph shape. Execution is covered in test_render_smoke.py."""

import math

import pytest

from conftest import HAVE_FFMPEG, same_path

import composition as comp_mod
import speedramp
from compiler import compile_render

MEDIA = {
    "a.mp4": {"duration": 10.0, "has_video": True, "has_audio": True,
              "fps": 30.0},
    "b.mp4": {"duration": 8.0, "has_video": True, "has_audio": False,
              "fps": 30.0},
}


def _comp(clips):
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = clips
    return comp


# ---------------------------------------------------------------------------
# Segment math
# ---------------------------------------------------------------------------


def test_segment_speeds_linear_sample_midpoints():
    speeds = speedramp.segment_speeds({"from": 1.0, "to": 0.4})
    # Midpoints 1/12, 3/12 … 11/12 of a 0.6 drop.
    assert speeds == [0.95, 0.85, 0.75, 0.65, 0.55, 0.45]
    # Monotone, never reaching the endpoints exactly.
    assert speeds[0] < 1.0 and speeds[-1] > 0.4


def test_segment_speeds_curves_bend_the_ramp():
    ease_in = speedramp.segment_speeds(
        {"from": 1.0, "to": 0.4, "curve": "ease_in"})
    ease_out = speedramp.segment_speeds(
        {"from": 1.0, "to": 0.4, "curve": "ease_out"})
    # ease_in changes slowly first (stays near 'from'), ease_out drops early.
    assert ease_in[0] > 0.95 and ease_out[0] < 0.95
    assert ease_in[-1] > ease_out[-1] - 1e-9
    assert all(a >= b for a, b in zip(ease_in, ease_in[1:]))
    assert all(a >= b for a, b in zip(ease_out, ease_out[1:]))


def test_output_duration_and_edges():
    ramp = {"from": 1.0, "to": 0.4}
    dur = speedramp.output_duration(6.0, ramp)
    # Each of the six 1 s source slices divided by its speed.
    expected = sum(1.0 / s for s in speedramp.segment_speeds(ramp))
    assert dur == pytest.approx(expected)
    assert dur > 6.0  # a slowdown lengthens the clip
    first, last = speedramp.edge_durations(6.0, ramp)
    assert first == pytest.approx(1.0 / 0.95)
    assert last == pytest.approx(1.0 / 0.45)


# ---------------------------------------------------------------------------
# Expansion
# ---------------------------------------------------------------------------


def test_expand_clip_field_routing():
    clip = {"src": "a.mp4", "in": 1.0, "out": 7.0,
            "speed_ramp": {"from": 1.0, "to": 0.4, "curve": "linear"},
            "transition_in": {"type": "whip_pan", "duration": 0.3},
            "fade_in": 0.2, "fade_out": 0.4, "mute": True,
            "stabilize": True, "interpolate": "flow", "motion_blur": 0.4}
    segs = speedramp.expand_clip(clip, 1.0, 7.0)
    assert len(segs) == 6
    assert [s["speed"] for s in segs] == [0.95, 0.85, 0.75, 0.65, 0.55, 0.45]
    assert segs[0]["in"] == 1.0 and segs[-1]["out"] == 7.0
    # Contiguous source coverage.
    for a, b in zip(segs, segs[1:]):
        assert a["out"] == b["in"]
    # Edge-only fields.
    assert "transition_in" in segs[0] and "fade_in" in segs[0]
    assert all("transition_in" not in s and "fade_in" not in s
               for s in segs[1:])
    assert "fade_out" in segs[-1]
    assert all("fade_out" not in s for s in segs[:-1])
    # Copied-everywhere fields; the ramp itself is consumed.
    for s in segs:
        assert s["mute"] and s["stabilize"] and s["interpolate"] == "flow"
        assert s["motion_blur"] == 0.4
        assert "speed_ramp" not in s
        assert s["_ramp"]["of"] == 6


def test_expand_composition_noop_and_idempotent():
    plain = _comp([{"src": "a.mp4", "in": 0, "out": 5}])
    assert speedramp.expand_composition(plain, MEDIA) is plain

    ramped = _comp([
        {"src": "a.mp4", "in": 0, "out": 3},
        {"src": "b.mp4", "in": 0, "out": 6,
         "speed_ramp": {"from": 1.0, "to": 0.4}},
    ])
    once = speedramp.expand_composition(ramped, MEDIA)
    assert ramped["tracks"][0]["clips"][1].get("speed_ramp")  # untouched
    clips = once["tracks"][0]["clips"]
    assert len(clips) == 7 and clips[0]["src"] == "a.mp4"
    assert speedramp.expand_composition(once, MEDIA) is once  # idempotent


def test_expand_resolves_missing_out_from_media_info():
    comp = _comp([{"src": "a.mp4",
                   "speed_ramp": {"from": 2.0, "to": 1.0}}])
    clips = speedramp.expand_composition(comp, MEDIA)["tracks"][0]["clips"]
    assert clips[-1]["out"] == 10.0


# ---------------------------------------------------------------------------
# Timeline + validation
# ---------------------------------------------------------------------------


def test_clip_duration_uses_ramp_math():
    clip = {"src": "a.mp4", "in": 0, "out": 6.0,
            "speed_ramp": {"from": 1.0, "to": 0.4}}
    assert comp_mod.clip_duration(clip, MEDIA) == pytest.approx(
        speedramp.output_duration(6.0, {"from": 1.0, "to": 0.4}))
    tl = comp_mod.compute_timeline(_comp([clip]), MEDIA)
    # compute_timeline quantizes durations to the frame grid.
    exact = speedramp.output_duration(6.0, {"from": 1.0, "to": 0.4})
    assert tl["duration"] == pytest.approx(
        comp_mod.frames_for(exact, 30) / 30, abs=1e-5)


def _errors(comp):
    return [i for i in comp_mod.validate(comp, media_info=MEDIA)
            if i["level"] == "error"]


def test_validation_accepts_a_good_ramp_and_warns_below_half():
    def issues_for(**extra):
        return comp_mod.validate(_comp([
            {"src": "a.mp4", "in": 0, "out": 6,
             "speed_ramp": {"from": 1.0, "to": 0.25, "curve": "ease_out"},
             "interpolate": "flow", **extra},
        ]), media_info=MEDIA)

    loud = issues_for()
    assert not [i for i in loud if i["level"] == "error"]
    assert any("mute the clip" in i["message"] for i in loud)
    # No bogus "interpolate ignored" warning: the ramp reaches 0.25x.
    assert not any("ignored" in i["message"] for i in loud)
    # A muted clip already followed the advice — don't nag.
    assert not any("mute the clip" in i["message"]
                   for i in issues_for(mute=True))


def test_validation_rejects_bad_ramps():
    cases = [
        ({"from": 5.0, "to": 1.0}, "must be 0.1–4.0"),
        ({"from": 1.0, "to": 0.5, "curve": "bounce"}, "curve must be"),
        ({"to": 0.5}, "speed_ramp must be"),
    ]
    for ramp, needle in cases:
        errs = _errors(_comp([{"src": "a.mp4", "in": 0, "out": 6,
                               "speed_ramp": ramp}]))
        assert any(needle in e["message"] for e in errs), (ramp, errs)

    both = _errors(_comp([{"src": "a.mp4", "in": 0, "out": 6, "speed": 0.5,
                           "speed_ramp": {"from": 1.0, "to": 0.5}}]))
    assert any("replaces 'speed'" in e["message"] for e in both)

    kfs = _errors(_comp([
        {"src": "a.mp4", "in": 0, "out": 6,
         "speed_ramp": {"from": 1.0, "to": 0.5},
         "transform": {"keyframes": [{"t": 0, "scale": 1.0},
                                     {"t": 5, "scale": 1.2}]}}]))
    assert any("transform.keyframes" in e["message"] for e in kfs)

    match = _errors(_comp([
        {"src": "a.mp4", "in": 0, "out": 6,
         "speed_ramp": {"from": 1.0, "to": 0.5},
         "color": {"match": {"ref": "b.mp4@1.0"}}}]))
    assert any("color.match" in e["message"] for e in match)

    still = _errors(_comp([{"fill": "#000000", "duration": 3,
                            "speed_ramp": {"from": 1.0, "to": 0.5}}]))
    assert any("media 'src'" in e["message"] for e in still)


def test_validation_judder_warning_uses_ramp_floor():
    issues = comp_mod.validate(_comp([
        {"src": "a.mp4", "in": 0, "out": 6, "mute": True,
         "speed_ramp": {"from": 1.0, "to": 0.25}},
    ]), media_info=MEDIA)
    assert any("frames will" in i["message"] and "duplicate" in i["message"]
               for i in issues)


def test_transition_room_uses_edge_segment():
    # 6 s source ramp starting near 1x: first segment ≈ 1.05 s of output.
    # A 2 s xfade fits the WHOLE ramp but not the edge segment → error.
    errs = _errors(_comp([
        {"src": "a.mp4", "in": 0, "out": 6},
        {"src": "b.mp4", "in": 0, "out": 6,
         "speed_ramp": {"from": 1.0, "to": 0.4},
         "transition_in": {"type": "fade", "duration": 2.0}},
    ]))
    assert any("edge segment" in e["message"] for e in errs)
    ok = _errors(_comp([
        {"src": "a.mp4", "in": 0, "out": 6},
        {"src": "b.mp4", "in": 0, "out": 6,
         "speed_ramp": {"from": 1.0, "to": 0.4},
         "transition_in": {"type": "fade", "duration": 0.4}},
    ]))
    assert not ok


# ---------------------------------------------------------------------------
# Compiled graph
# ---------------------------------------------------------------------------


def test_compile_expands_ramp_into_segments():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 3},
        {"src": "b.mp4", "in": 0, "out": 6, "mute": True,
         "speed_ramp": {"from": 1.0, "to": 0.4}},
    ]), MEDIA)
    g = plan.graph
    for s in (0.95, 0.85, 0.75, 0.65, 0.55, 0.45):
        assert f"setpts=(PTS-STARTPTS)/{s:g}" in g
    # 7 chains → 6 pairwise concat folds, source span sliced contiguously.
    assert g.count("concat=n=2:v=1:a=0") == 6
    assert "trim=start=1:end=2" in g and "trim=start=5:end=6" in g
    # Each expanded segment quantizes to the frame grid independently,
    # so the total is the sum of per-segment frame counts.
    seg_frames = sum(comp_mod.frames_for(1.0 / s, 30)
                     for s in (0.95, 0.85, 0.75, 0.65, 0.55, 0.45))
    assert plan.duration == pytest.approx((90 + seg_frames) / 30, abs=1e-5)


def test_compile_preset_tail_lands_on_last_segment():
    # A wow preset INTO the clip after the ramp must style the tail of the
    # ramp's LAST segment (slowest one), not the whole ramp.
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 6, "mute": True,
         "speed_ramp": {"from": 1.0, "to": 0.4}},
        {"src": "b.mp4", "in": 0, "out": 3,
         "transition_in": {"type": "flash_cut", "duration": 0.2}},
    ]), MEDIA)
    g = plan.graph
    # flash_cut tail = eq dip enabled at clip_dur - max(1.5/fps, 0.03);
    # clip_dur here is the LAST SEGMENT's duration (1 s source at 0.45x).
    last_seg_dur = comp_mod.frames_for(1.0 / 0.45, 30) / 30
    assert f"gte(t,{last_seg_dur - 0.05:.6g}" in g


def test_a_ramp_of_points_is_cut_at_its_points():
    ramp = {"points": [[0, 1.0], [1.2, 0.25], [2.0, 0.25], [3.0, 2.0]]}
    segs = speedramp.segments(ramp, 3.0)
    # Each sloped stretch in three steps at their midpoints; the flat one is a
    # single segment at exactly its speed, its whole length.
    assert [s for _, s in segs] == [0.875, 0.625, 0.375, 0.25, 0.5417, 1.125, 1.7083]
    assert [round(n, 4) for n, _ in segs] == [0.4, 0.4, 0.4, 0.8, 0.3333, 0.3333, 0.3333]
    assert speedramp.segment_count(ramp, 3.0) == 7
    # The output length is the sum of each source slice at its own speed.
    assert speedramp.output_duration(3.0, ramp) == pytest.approx(sum(n / s for n, s in segs))
    seg = speedramp.expand_clip({"src": "a.mp4", "in": 1.0, "out": 4.0, "speed_ramp": ramp}, 1.0, 4.0)
    assert [c["speed"] for c in seg] == [s for _, s in segs] and seg[-1]["out"] == 4.0
    assert [c["in"] for c in seg][3:5] == [2.2, 3.0]   # the flat stretch: source 1.2 to 2.0
    assert speedramp.describe(ramp, span=3.0) == "4 points from 0.25x to 2x (7 constant-speed segments)"


def test_a_flat_end_of_a_ramp_is_the_whole_room_of_a_transition():
    """The room a join has on a ramped clip is its flat end stretch, not a
    sixth of the clip: a whip at 3x fits in a 0.96 s stretch at 3x."""
    ramp = {"points": [[0, 1.0], [1.5, 1.0], [2.04, 3.0], [3.0, 3.0]]}
    first, last = speedramp.edge_durations(3.0, ramp)
    assert first == pytest.approx(1.5) and last == pytest.approx(0.32)
    # Held speeds before the first point and after the last are stretches too.
    held = speedramp.segments({"points": [[0.5, 1.0], [1.0, 2.0]]}, 2.0)
    assert held[0] == (0.5, 1.0) and held[-1] == (1.0, 2.0) and len(held) == 5


def test_a_ramp_of_many_points_keeps_to_the_segment_limit():
    points = [[i * 0.25, 1.0 + (i % 2)] for i in range(13)]   # twelve sloped stretches
    segs = speedramp.segments({"points": points}, 3.0)
    assert len(segs) == 24 and sum(n for n, _ in segs) == pytest.approx(3.0)


@pytest.mark.parametrize(("ramp", "message"), [
    ({"points": [[0, 1.0]]}, "two or more [t, speed] pairs"),
    ({"points": [[0, 1.0], [1, 9.0]]}, "speed 0.1–4.0"),
    ({"points": [[0, 1.0], [2, 0.5], [1, 1.0]]}, "point times must rise"),
    ({"points": [[0, 1.0], [5, 0.5]]}, "past the clip's 3 s"),
    ({"points": [[0, 1.0], [1, 0.5]], "from": 1, "to": 2}, "not both"),
])
def test_a_ramps_points_are_checked(ramp, message):
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 1.0, "out": 4.0, "mute": True,
                                   "speed_ramp": ramp}]
    issues = comp_mod.validate(comp)
    assert any(message in i["message"] and i["level"] == "error" for i in issues), issues


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_ramp_of_points_renders_its_computed_length(tmp_path):
    import asyncio
    import subprocess

    import renderer
    from fftools import FFMPEG
    src = tmp_path / "src.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=30:duration=4", "-c:v", "libx264", "-preset",
                    "ultrafast", "-pix_fmt", "yuv420p", str(src)], check=True, timeout=120)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0.5, "out": 3.5, "mute": True,
                                   "speed_ramp": {"points": [[0, 1.0], [1.0, 0.5], [3.0, 2.0]]}}]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    path = tmp_path / "ramp.vproj.json"
    comp_mod.save_composition(str(path), comp)
    expected = comp_mod.compute_timeline(comp, {})["duration"]
    result = asyncio.run(renderer.render_composition(str(path), same_path, mode="preview",
                                                     output_path=str(tmp_path / "ramp.mp4")))
    assert result["duration"] == pytest.approx(expected, abs=0.07)


# ---------------------------------------------------------------------------
# A ramp through a join (set_transition's ramp)
# ---------------------------------------------------------------------------


def _two(prev=None, nxt=None):
    a = {"src": "a.mp4", "in": 1.0, "out": 5.0, "mute": True, **(prev or {})}
    b = {"src": "b.mp4", "in": 0.0, "out": 4.0, "mute": True, **(nxt or {})}
    return _comp([a, b])


def _set(comp, **op):
    return comp_mod.apply_operations(comp, [{"op": "set_transition", "index": 1, **op}])[1][0]


def test_a_ramp_through_a_whip_holds_the_peak_across_the_overlap():
    comp = _two()
    line = _set(comp, transition="whip_right", duration=0.3, ramp="through", peak=3)
    assert line.startswith("ok: clip 1 transition_in → whip_right (0.3s); ramp through:")
    a, b = comp["tracks"][0]["clips"]
    # The overlap's 9 frames and one more at 3x: (0.3 + 1/30) * 3 = 1.0 s of source.
    held = 1.0
    change = speedramp._ramp_source(1.0, 3.0, speedramp.JOIN_RAMP_SECONDS)
    assert a["speed_ramp"]["points"] == [[0.0, 1.0], [round(4.0 - held - change, 4), 1.0],
                                         [3.0, 3.0], [4.0, 3.0]]
    assert b["speed_ramp"]["points"] == [[0.0, 3.0], [1.0, 3.0],
                                         [round(held + change, 4), 1.0], [4.0, 1.0]]
    # The change of speed lasts JOIN_RAMP_SECONDS of the output (a line in
    # source time from 1x to 3x: L·ln 3 / 2).
    assert change * math.log(3.0) / 2.0 == pytest.approx(0.4)
    # The join fits its flat stretch on both sides: valid, the whole move at 3x.
    assert not [i for i in comp_mod.validate(comp, media_info=MEDIA) if i["level"] == "error"]
    first, last = speedramp.edge_durations(4.0, a["speed_ramp"])
    assert last == pytest.approx(1 / 3) and last > 0.3


def test_a_ramp_in_or_out_keys_one_side_and_keeps_its_own_speed():
    comp = _two(nxt={"speed": 0.5})
    _set(comp, transition="dissolve", duration=0.5, ramp="in", peak=2.5)
    a, b = comp["tracks"][0]["clips"]
    assert a["speed_ramp"]["points"][-1] == [4.0, 2.5] and b == {
        "src": "b.mp4", "in": 0.0, "out": 4.0, "mute": True, "speed": 0.5,
        "transition_in": {"type": "dissolve", "duration": 0.5}}
    comp = _two(nxt={"speed": 0.5})
    _set(comp, transition="cut", ramp="out", peak=3)
    a, b = comp["tracks"][0]["clips"]
    # A plain cut holds two frames and one more: 0.1 s at 3x; the clip slows to its own 0.5x.
    assert "speed_ramp" not in a and "speed" not in b
    assert b["speed_ramp"]["points"][:2] == [[0.0, 3.0], [0.3, 3.0]]
    assert b["speed_ramp"]["points"][2][1] == 0.5 and b["speed_ramp"]["points"][-1] == [4.0, 0.5]
    assert "transition_in" not in b


def test_a_cut_preset_holds_half_its_styling():
    comp = _two()
    _set(comp, transition="whip_pan", duration=0.4, ramp="through", peak=2)
    a, b = comp["tracks"][0]["clips"]
    held = round((0.2 + 1 / 30) * 2, 4)
    assert a["speed_ramp"]["points"][-2] == [round(4.0 - held, 4), 2.0]
    assert b["speed_ramp"]["points"][1] == [held, 2.0]
    assert not [i for i in comp_mod.validate(comp, media_info=MEDIA) if i["level"] == "error"]


def test_ramps_on_both_ends_of_one_clip_merge():
    comp = _comp([{"src": "a.mp4", "in": 0.0, "out": 4.0, "mute": True},
                  {"src": "a.mp4", "in": 4.0, "out": 9.0, "mute": True},
                  {"src": "b.mp4", "in": 0.0, "out": 4.0, "mute": True}])
    ops = [{"op": "set_transition", "index": 1, "transition": "fade", "duration": 0.3,
            "ramp": "through", "peak": 2},
           {"op": "set_transition", "index": 2, "transition": "whip_left", "duration": 0.3,
            "ramp": "through", "peak": 3}]
    _, results = comp_mod.apply_operations(comp, ops)
    assert all(r.startswith("ok:") for r in results), results
    pts = comp["tracks"][0]["clips"][1]["speed_ramp"]["points"]
    # Its head from the first join (2x, back to 1x), its tail from the second (up to 3x).
    assert pts[0] == [0.0, 2.0] and pts[-1] == [5.0, 3.0]
    assert [p[1] for p in pts] == [2.0, 2.0, 1.0, 1.0, 3.0, 3.0]
    assert not [i for i in comp_mod.validate(comp, media_info=MEDIA) if i["level"] == "error"]


@pytest.mark.parametrize(("prev", "nxt", "op", "message"), [
    ({"out": 1.6}, None, {}, "the clip before the join is too short for this ramp: it needs about"),
    ({"out": None}, None, {}, "the clip before the join needs its 'in' and 'out' set"),
    (None, {"speed_ramp": {"from": 1, "to": 2}}, {}, "write that ramp as points first"),
    (None, {"transform": {"keyframes": [{"t": 0, "scale": 1}]}}, {}, "transform.keyframes"),
    (None, None, {"ramp": "sideways"}, "ramp must be one of in, out, through"),
    (None, None, {"peak": 9}, "peak must be a speed of 0.1 to 4.0"),
])
def test_a_ramp_that_cannot_fit_is_refused_and_changes_nothing(prev, nxt, op, message):
    comp = _two(prev, nxt)
    before = comp_mod.copy.deepcopy(comp)
    line = _set(comp, **{"transition": "whip_right", "duration": 0.3, "ramp": "through",
                         "peak": 3, **op})
    assert line.startswith("error: set_transition: ramp: ") and message in line, line
    assert comp == before


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_ramp_through_a_whip_renders_its_computed_length(tmp_path):
    import asyncio
    import subprocess

    import renderer
    from fftools import FFMPEG
    paths = []
    for name, pattern in (("a", "testsrc2"), ("b", "smptehdbars")):
        paths.append(tmp_path / f"{name}.mp4")
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"{pattern}=size=320x180:rate=30:duration=5", "-c:v", "libx264", "-preset",
                        "ultrafast", "-pix_fmt", "yuv420p", str(paths[-1])], check=True, timeout=120)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(paths[0]), "in": 0.0, "out": 4.0, "mute": True},
                                  {"src": str(paths[1]), "in": 0.0, "out": 4.0, "mute": True}]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    _set(comp, transition="whip_right", duration=0.3, ramp="through", peak=3)
    path = tmp_path / "ramp.vproj.json"
    comp_mod.save_composition(str(path), comp)
    expected = comp_mod.compute_timeline(comp, {})["duration"]
    result = asyncio.run(renderer.render_composition(str(path), same_path, mode="preview",
                                                     output_path=str(tmp_path / "ramp.mp4")))
    assert result["duration"] == pytest.approx(expected, abs=0.07)


# ---------------------------------------------------------------------------
# The sound of a ramped clip across its segments
# ---------------------------------------------------------------------------


def _ramped_sound(tmp_path, clip_keys):
    """A steady 440 Hz tone, ramped from 1x to 1.5x in six segments, with the
    clip keys given; returns (the sound at 48 kHz mono, the output second of
    each join between two segments)."""
    import asyncio
    import subprocess

    import numpy as np

    import renderer
    from fftools import FFMPEG
    src = tmp_path / "tone.mov"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=gray:size=160x90:rate=30:duration=5", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000:duration=5", "-c:v", "libx264", "-preset",
                    "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(src)], check=True, timeout=120)
    ramp = {"from": 1.0, "to": 1.5}
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0.0, "out": 4.5, "speed_ramp": ramp, **clip_keys}]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    path = tmp_path / "ramp.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / "ramp.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="final", output_path=str(out)))
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(out), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                          "-f", "f32le", "-"], capture_output=True, check=True).stdout
    joins, at = [], 0.0
    for length, speed in speedramp.segments(ramp, 4.5)[:-1]:
        at += length / speed
        joins.append(at)
    return np.frombuffer(raw, np.float32), joins


def _db(wave, t, half=0.025):
    import numpy as np
    piece = wave[int((t - half) * 48000):int((t + half) * 48000)]
    return 20 * np.log10(float(np.sqrt(np.mean(piece ** 2))) + 1e-9)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_ramped_clips_sound_fades_at_its_ends_only(tmp_path):
    """With both sound fades on each segment the sound would fall to nothing at
    every join (five dips in six segments). Across each join the level holds
    within 1 dB of the tone's, and the fades sit at the clip's ends."""
    wave, joins = _ramped_sound(tmp_path, {"audio_fade_in": 0.3, "audio_fade_out": 0.3})
    steady = _db(wave, 1.5, half=0.2)
    assert len(joins) == 5
    assert all(abs(_db(wave, t) - steady) < 1.0 for t in joins), [round(_db(wave, t) - steady, 1) for t in joins]
    assert _db(wave, 0.03, half=0.02) < steady - 6 and _db(wave, len(wave) / 48000 - 0.03, half=0.02) < steady - 6
    # The ramp's pieces play one sound chain, which reads the first piece's
    # fade in and the last one's fade out; a piece outside it plays its own
    # keys, so only the clip's end pieces carry a fade.
    pieces = speedramp.expand_composition(_comp([{"src": "a.mp4", "in": 0.0, "out": 4.5,
                                                  "speed_ramp": {"from": 1.0, "to": 1.5},
                                                  "audio_fade_in": 0.3, "audio_fade_out": 0.3}]))["tracks"][0]["clips"]
    assert [("audio_fade_in" in c, "audio_fade_out" in c) for c in pieces] == (
        [(True, False)] + [(False, False)] * (len(pieces) - 2) + [(False, True)])


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_ramped_clips_gain_envelope_runs_on_across_its_segments(tmp_path):
    """A rise from -24 dB to 0 dB over the clip's output: each segment takes
    the envelope from where it starts, so the level climbs through every
    join and never restarts at -24 dB."""
    wave, joins = _ramped_sound(tmp_path, {"gain_keyframes": [{"t": 0, "gain_db": -24},
                                                              {"t": 3.6, "gain_db": 0}]})
    for t in joins:
        assert _db(wave, t + 0.06) > _db(wave, t - 0.06) - 0.5
    assert _db(wave, joins[-1] + 0.1) - _db(wave, joins[0] - 0.1) > 12
    # The second segment's envelope starts as far in as the first one lasts.
    first, _ = speedramp.edge_durations(4.5, {"from": 1.0, "to": 1.5})
    seg = speedramp.expand_composition(_comp([{"src": "a.mp4", "in": 0.0, "out": 4.5, "mute": True,
                                               "speed_ramp": {"from": 1.0, "to": 1.5},
                                               "gain_keyframes": [{"t": 0, "gain_db": -24}]}]))
    assert seg["tracks"][0]["clips"][1]["gain_keyframes"][0]["t"] == pytest.approx(-first, abs=1e-5)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
@pytest.mark.parametrize("ramp", [{"from": 1.0, "to": 0.6}, {"points": [[0, 1.0], [1.0, 1.7], [2.2, 0.8]]},
                                  {"points": [[0, 1.0], [1.5, 0.3], [3.0, 0.3]]}])
def test_a_ramps_sound_joins_its_pieces_without_a_click(tmp_path, ramp):
    """A 220 Hz tone ramped: at every inner join the sound's step stays
    within 1.5 times the tone's own (a piece padded or cut to its frames
    jumps 27 to 30 times), and the sound has the ramp's samples exactly.
    The last ramp goes below half speed: atempo in two stages."""
    import asyncio
    import subprocess

    import numpy as np

    import compiler
    import renderer
    from fftools import FFMPEG
    tone = tmp_path / "tone.mkv"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=gray:s=160x90:r=30:d=8", "-f", "lavfi", "-i",
                    "sine=frequency=220:sample_rate=48000:duration=8", "-ac", "2", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-shortest", str(tone)],
                   check=True, timeout=120)
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(tone), "in": 0.5, "out": 3.5, "speed_ramp": ramp}]
    comp["audio_master"] = {"loudnorm": False}
    resolved, media_info, _ = asyncio.run(renderer.prepare(comp, same_path))
    resolved = speedramp.expand_composition(resolved, media_info)
    plan = compiler.compile_render(resolved, media_info, mode="preview", streams="a")
    args = [FFMPEG, "-v", "error"]
    for opts, path in plan.inputs:
        args += [*opts, "-i", path]
    args += ["-filter_complex", plan.graph, "-map", f"[{plan.audio_label}]", "-f", "f32le", "-"]
    sound = np.frombuffer(subprocess.run(args, capture_output=True, check=True, timeout=120).stdout,
                          np.float32).reshape(-1, 2)[:, 0].astype(float)
    timeline = comp_mod.compute_timeline(resolved, media_info)
    assert len(sound) == round(timeline["duration"] * 48000)
    steps = np.abs(np.diff(sound))
    normal = np.percentile(steps[2000:-2000], 99.9)
    joins = [round(e["start"] * 48000) for e in timeline["base"][1:]]
    assert joins and max(steps[j - 24:j + 24].max() / normal for j in joins) < 1.5
    assert ("atempo@ramp1" in plan.graph) == (min(s for _, s in speedramp.segments(ramp, 3.0)) < 0.5)
