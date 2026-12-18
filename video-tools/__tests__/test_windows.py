"""Windowed rendering: the estimate of a window's memory, where the timeline
splits, and the sub-composition each window compiles from."""

import copy
import json
from pathlib import Path

import pytest

import compiler
import composition as comp_mod
import windows
from compiler import compile_render
from windows import MIN_WINDOW, bare_cut_points, estimate_window_bytes, plan_segments, window_pruned

MEDIA = {
    "a.mp4": {"duration": 10.0, "has_video": True, "has_audio": True},
    "b.mp4": {"duration": 8.0, "has_video": True, "has_audio": False},
}


def _comp(clips, tracks_extra=None):
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = clips
    if tracks_extra:
        comp["tracks"].extend(tracks_extra)
    return comp


@pytest.fixture(autouse=True)
def _three_cores(monkeypatch):
    """The estimate counts a frame per encoder and decoder thread, and the
    threads follow the cores: three cores here (threads = 3 + 1), so its
    numbers are the same on every machine."""
    monkeypatch.setattr(windows, "render_threads", lambda: 3 + 1)
    monkeypatch.setattr(compiler, "render_threads", lambda: 3 + 1)


_THREADS = 3 + 1                      # render_threads() under _three_cores
_FRAME = 640 * 360 * 1.5              # one yuv420 frame at the 640x360 project size


def _x264(frames: int) -> float:
    """x264's frames for a window of ``frames``, to its lookahead and threads."""
    return windows.X264_PLANES * min(frames + windows.X264_RAMP, 58 + 2 * _THREADS) * _FRAME


def _input(frame: float = _FRAME, scaled: float = _FRAME) -> float:
    """An input the window opens, whatever clips read it: its decoder at its
    source size, its frames scaled to the canvas, its frames at the canvas."""
    return (windows.DECODER_FRAMES_PER_THREAD * _THREADS * frame + windows.SCALED_FRAMES * scaled
            + windows.INPUT_FRAMES * _FRAME)


def _clip(frame: float = _FRAME, scaled: float = _FRAME) -> float:
    """A base clip on an input of its own: the input and its chain."""
    return _input(frame, scaled) + windows.CHAIN_FRAMES * _FRAME


def _overlay(frame: float) -> float:
    """An overlay on an input of its own, at its own scale."""
    return _input(frame, frame) + windows.CHAIN_FRAMES * _FRAME


def test_window_pruned_replaces_far_clips_and_keeps_timeline():
    comp = _comp([
        {"src": "a.mp4", "in": 0, "out": 4},
        {"src": "b.mp4", "in": 0, "out": 4},
        {"src": "a.mp4", "in": 4, "out": 8,
         "transition_in": {"type": "fade", "duration": 0.5}},
    ], tracks_extra=[{"kind": "overlay", "clips": [
        {"image": "logo.png", "duration": 2, "start": 1},
        {"image": "logo2.png", "duration": 2, "start": 9},
    ]}])
    pruned = window_pruned(comp, MEDIA, 0.0, 3.0)

    clips = comp_mod.base_track(pruned)["clips"]
    assert clips[0]["src"] == "a.mp4"                     # inside the window
    # The two clips after it, faded into each other, are one fill of their
    # whole span: each fill's chain keeps its frames to the window's end.
    assert clips[1:] == [{"fill": "#000000", "duration": 7.5}]
    assert (comp_mod.compute_timeline(pruned, MEDIA)["duration"]
            == comp_mod.compute_timeline(comp, MEDIA)["duration"])

    # A window on the last clip: the first two make one fill, and the last
    # keeps its fade and its place to the frame.
    late = window_pruned(comp, MEDIA, 8.5, 11.0)
    assert comp_mod.base_track(late)["clips"][0] == {"fill": "#000000", "duration": 8.0}
    assert comp_mod.base_track(late)["clips"][1]["transition_in"]["type"] == "fade"
    last = {k: v for k, v in comp_mod.compute_timeline(late, MEDIA)["base"][-1].items() if k != "index"}
    assert last == {k: v for k, v in comp_mod.compute_timeline(comp, MEDIA)["base"][-1].items() if k != "index"}

    # A run that opens with a blend keeps it, so the fold's offsets stay.
    faded = _comp([{"src": "a.mp4", "in": 0, "out": 4},
                   {"src": "b.mp4", "in": 0, "out": 4, "transition_in": {"type": "fade", "duration": 0.5}},
                   {"src": "a.mp4", "in": 4, "out": 8}])
    assert comp_mod.base_track(window_pruned(faded, MEDIA, 0.0, 3.0))["clips"][1:] == [
        {"fill": "#000000", "duration": 8.0, "transition_in": {"type": "fade", "duration": 0.5}}]

    # Overlays outside the window are dropped entirely.
    ovl = [t for t in pruned["tracks"] if t.get("kind") == "overlay"][0]
    assert [c["image"] for c in ovl["clips"]] == ["logo.png"]

    # The point of it all: far media is never opened.
    plan = compile_render(pruned, MEDIA, streams="v")
    paths = [p for _, p in plan.inputs]
    assert "b.mp4" not in paths
    assert paths == ["a.mp4", "logo.png"]


def test_spans_pruned_keeps_the_touched_clips_in_place_between_one_fill_a_run():
    clips = [{"src": "a.mp4", "in": 0, "out": 2}, {"src": "b.mp4", "in": 0, "out": 2},
             {"src": "a.mp4", "in": 2, "out": 4.5}, {"src": "b.mp4", "in": 2, "out": 4},
             {"src": "a.mp4", "in": 4, "out": 6}]
    comp = _comp(clips)
    pruned = windows.spans_pruned(comp, MEDIA, [(0.5, 0.6), (8.6, 8.7)])
    kept = comp_mod.base_track(pruned)["clips"]
    assert kept == [clips[0], {"fill": "#000000", "duration": 6.5}, clips[4]]
    before, after = (comp_mod.compute_timeline(c, MEDIA)["base"] for c in (comp, pruned))
    assert (after[0], after[-1]["start"], after[-1]["end"]) == (before[0], before[-1]["start"], before[-1]["end"])


def test_window_pruned_pad_keeps_edge_clips():
    comp = _comp([
        {"src": "a.mp4", "in": 0, "out": 4},
        {"src": "b.mp4", "in": 0, "out": 4},
    ])
    # Window ends exactly at the cut: without pad the second clip is
    # replaced, with pad it survives (transitions/styling reach past edges).
    assert comp_mod.base_track(
        window_pruned(comp, MEDIA, 0.0, 4.0))["clips"][1].get("fill")
    assert window_pruned(
        comp, MEDIA, 0.0, 4.0, pad=1.0)["tracks"][0]["clips"][1]["src"] == "b.mp4"


def test_bare_cut_points_take_cuts_and_cut_presets_not_blends():
    comp = _comp([
        {"src": "a.mp4", "in": 0, "out": 2},
        {"src": "a.mp4", "in": 2, "out": 4},
        {"src": "a.mp4", "in": 4, "out": 6,
         "transition_in": {"type": "fade", "duration": 0.5}},
        {"src": "a.mp4", "in": 6, "out": 8,
         "transition_in": {"type": "glitch", "duration": 0.3}},
        {"src": "a.mp4", "in": 0, "out": 2,
         "transition_in": {"type": "cut"}},
    ])
    # The hard cuts and the glitch preset's cut: only the fade overlaps its
    # join (it starts 0.5 s into the clip before, at 3.5 s).
    assert bare_cut_points(comp, MEDIA) == [2.0, 5.5, 7.5]


def test_a_burst_of_cut_presets_splits_within_the_budget():
    """Twenty-four 0.2 s shots joined by cut presets, a reel's burst: every
    join is a split point, so each window fits a budget of four shots."""
    from composition import PRESET_TRANSITIONS
    clips = [{"src": "a.mp4", "in": 0, "out": 0.2,
              **({"transition_in": {"type": PRESET_TRANSITIONS[i % len(PRESET_TRANSITIONS)],
                                    "duration": 0.25}} if i else {})}
             for i in range(24)]
    comp = _comp(clips)
    budget = estimate_window_bytes(comp, MEDIA, 0.0, 0.8)
    segs = plan_segments(comp, MEDIA, budget)
    assert segs[0][0] == 0.0 and segs[-1][1] == pytest.approx(4.8)
    assert len(segs) >= 6
    cuts = set(bare_cut_points(comp, MEDIA))
    for a, b in segs:
        assert estimate_window_bytes(comp, MEDIA, a, b) <= budget
        assert a == 0.0 or a in cuts


def test_only_blends_keep_a_zone_and_a_preset_styles_less_than_a_trim():
    from windows import MIN_TRIM, SUBCLIP_PAD, _no_split_zones
    comp = _comp([
        {"src": "a.mp4", "in": 0, "out": 2},
        {"src": "a.mp4", "in": 2, "out": 4, "transition_in": {"type": "flash_cut", "duration": 0.3}},
        {"src": "a.mp4", "in": 4, "out": 6, "transition_in": {"type": "fade", "duration": 0.5}},
    ])
    assert _no_split_zones(comp, MEDIA) == [(3.5 - 0.5 - 0.5, 3.5 + 0.5 + 0.5)]
    # The longest preset composition.validate allows styles half of it on
    # each side of its join: a window ending nearer keeps the clip whole.
    issues = comp_mod.validate(_comp([
        {"src": "a.mp4", "in": 0, "out": 2},
        {"src": "a.mp4", "in": 2, "out": 4, "transition_in": {"type": "glitch", "duration": 2.6}}]))
    assert any("duration must be 0.05–2.5 s" in i["message"] for i in issues)
    assert 2.5 / 2 < MIN_TRIM + SUBCLIP_PAD


def test_a_clip_the_window_trims_opens_its_own_input():
    """``window_pruned`` seeks into a long clip the window cuts: that clip's
    input is its own, while another clip of the same file shares one."""
    comp = _comp([{"src": "long.mp4", "in": 0, "out": 30}, {"src": "long.mp4", "in": 40, "out": 42}])
    own = estimate_window_bytes(comp, LONG, 26.0, 32.0)
    whole = estimate_window_bytes(comp, LONG, 0.0, 32.0)
    assert own - whole == pytest.approx(_input(), rel=1e-6)          # the encoder is full in both


def test_plan_segments_split_at_bare_cuts_within_budget():
    media = {f"c{i}.mp4": MEDIA["a.mp4"] for i in range(6)}
    comp = _comp([{"src": f"c{i}.mp4", "in": 0, "out": 2} for i in range(6)])
    full = estimate_window_bytes(comp, media, 0.0, 12.0)
    # Six open clips, each on its own file, and the encoder.
    assert full == pytest.approx(6 * _clip() + _x264(360))
    # Clips of one file share its input: six of them open one.
    shared = _comp([{"src": "a.mp4", "in": 0, "out": 2} for _ in range(6)])
    assert estimate_window_bytes(shared, MEDIA, 0.0, 12.0) == pytest.approx(
        _input() + 6 * windows.CHAIN_FRAMES * _FRAME + _x264(360))

    assert plan_segments(comp, media, full + 1) == []      # fits → single pass

    # A budget of one 4 s window, two open clips (the window after the first
    # also holds the clips before it, one fill); a 6 s window (three) does not fit.
    assert estimate_window_bytes(comp, media, 0.0, 4.0) == pytest.approx(2 * _clip() + _x264(120))
    four = estimate_window_bytes(comp, media, 4.0, 8.0)
    assert four == pytest.approx(2 * _clip() + _x264(120) + windows.FILL_FRAMES_MAX * _FRAME)
    segs = plan_segments(comp, media, four)
    assert [round(b - a, 6) for a, b in segs] == [4.0, 4.0, 4.0]
    assert segs[0][0] == 0.0 and segs[-1][1] == 12.0
    assert all(segs[i][1] == segs[i + 1][0] for i in range(len(segs) - 1))

    # A span between adjacent bare cuts that alone busts the budget stays
    # one segment — there is nowhere safe to split it.
    segs = plan_segments(comp, media, full / 12)
    assert [round(b - a, 6) for a, b in segs] == [2.0] * 6


def test_estimate_counts_overlays_rgba_and_a_fills_held_frames():
    comp = _comp(
        [{"src": "a.mp4", "in": 0, "out": 4},
         {"fill": "#101010", "duration": 4}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"image": "logo.png", "duration": 2, "start": 1}]}])
    media = dict(MEDIA)
    media["logo.png"] = {"duration": 0.0, "still": True, "has_video": True,
                         "has_audio": False, "width": 200, "height": 100}
    est = estimate_window_bytes(comp, media, 0.0, 8.0)
    # The clip (project-size fallback) and the logo, each with its decoder
    # and chain; the logo's 2 s in rgba; the fill's chain keeps 16 canvas
    # frames to the window's end (it has 120 of its own); the encoder.
    assert est == pytest.approx(_clip() + _overlay(200 * 100 * 1.5) + 2 * 30 * 200 * 100 * 4
                                + 16 * _FRAME + _x264(240))


LONG = dict(MEDIA)
LONG["long.mp4"] = {"duration": 60.0, "has_video": True, "has_audio": True}
LONG["over.mp4"] = {"duration": 60.0, "has_video": True, "has_audio": False}
_PER_S = 30 * 640 * 360 * 4     # an overlay's bytes per second in the window, in rgba


def _long(clips):
    """A cutless long timeline under a 60 s overlay of the canvas's size:
    the overlay's in-window frames make the estimate grow with a window."""
    return _comp(clips, tracks_extra=[{"kind": "overlay", "clips": [
        {"src": "over.mp4", "in": 0, "out": 60, "start": 0}]}])


def _fixed(comp, a, b) -> float:
    """What a window of ``comp`` holds besides the overlay's frames."""
    return estimate_window_bytes(comp, LONG, a, b) - (b - a) * _PER_S


def test_estimate_overlay_clamped_to_window_overlap():
    comp = _comp(
        [{"src": "long.mp4"}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"image": "logo.png", "duration": 60, "start": 0}]}])
    media = dict(LONG)
    media["logo.png"] = {"duration": 0.0, "still": True, "has_video": True,
                         "has_audio": False, "width": 200, "height": 100}
    est = estimate_window_bytes(comp, media, 10.0, 12.0)
    # Only the overlay's 2 s inside the window count — a long watermark
    # must not mark every window over-budget. Plus each input's decoder and
    # chain, and the encoder.
    assert est == pytest.approx(2 * 30 * 200 * 100 * 4 + _clip() + _overlay(200 * 100 * 1.5) + _x264(60))


def test_plan_segments_synthetic_points_in_cutless_span():
    comp = _long([{"src": "long.mp4"}])
    budget = 12 * _PER_S + _fixed(comp, 0.0, 12.0)    # 12 s windows
    segs = plan_segments(comp, LONG, budget)
    assert len(segs) >= 4
    assert segs[0][0] == 0.0 and segs[-1][1] == 60.0
    assert all(segs[i][1] == segs[i + 1][0] for i in range(len(segs) - 1))
    one_frame = _PER_S / 30
    for a, b in segs:
        assert b - a >= MIN_WINDOW - 1e-6
        # Grid ceil may overshoot by at most one frame per window.
        assert estimate_window_bytes(comp, LONG, a, b) <= budget + one_frame
        # Synthetic points sit on the frame grid.
        assert abs(a * 30 - round(a * 30)) < 1e-6


def test_plan_segments_synthetic_points_avoid_transition_zones():
    comp = _long([
        {"src": "long.mp4", "in": 0, "out": 30},
        {"src": "long.mp4", "in": 30, "out": 60,
         "transition_in": {"type": "fade", "duration": 1.0}},
    ])
    # 59 s timeline (1 s xfade overlap), join at t=29 — no bare cuts at
    # all. A 6 s budget forces a point right at the join, which must jump
    # the zone rather than cut through the blend.
    budget = 6 * _PER_S + _fixed(comp, 0.0, 6.0)     # 6 s windows of one clip
    segs = plan_segments(comp, LONG, budget)
    assert len(segs) >= 6
    zone = (29.0 - 1.0 - 0.5, 29.0 + 1.0 + 0.5)
    boundaries = [a for a, _ in segs[1:]]
    assert all(not (zone[0] < p < zone[1]) for p in boundaries)
    # The zone jump actually happened: some boundary sits at/after the
    # zone end and before the next natural 6 s step.
    assert any(zone[1] <= p < zone[1] + 6 for p in boundaries)


def test_plan_segments_split_a_span_whose_furthest_window_leaves_a_short_tail():
    """A cutless 17 s timeline just over the budget: the furthest end in
    budget (16.5 s) leaves a tail under a window, though two windows fit. It
    splits at the last grid point that leaves a window, both pieces inside
    the budget."""
    comp = _long([{"src": "long.mp4", "in": 0, "out": 17}])
    budget = 16.5 * _PER_S + _fixed(comp, 0.0, 16.5)  # 16.5 s of one clip
    segs = plan_segments(comp, LONG, budget)
    assert segs == [(0.0, 17.0 - MIN_WINDOW), (17.0 - MIN_WINDOW, 17.0)]
    assert all(estimate_window_bytes(comp, LONG, a, b) <= budget for a, b in segs)


def test_plan_segments_pathological_span_stays_single():
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 6}])
    # Even MIN_WINDOW-sized pieces bust this budget: nothing to gain from
    # splitting — single-pass render with the renderer's warning.
    assert plan_segments(comp, MEDIA, _PER_S) == []


def test_the_estimate_holds_the_peak_measured_on_a_1080p_render(monkeypatch):
    """Four 6 s clips of 1080p30, the last three joined by a 1 s dissolve,
    rendered final in one pass in the 0.7.0 image at 11 threads, peaked at
    1,639 MB (the table's "long 4 1080l-30 6s plain dissolve 1s"). The
    estimate for the whole span holds it."""
    monkeypatch.setattr(windows, "render_threads", lambda: 10 + 1)
    comp = comp_mod.new_composition({"width": 1920, "height": 1080, "fps": 30})
    comp["tracks"][0]["clips"] = [
        {"src": f"c{i}.mp4", "in": 0, "out": 6,
         **({"transition_in": {"type": "dissolve", "duration": 1.0}} if i else {})}
        for i in range(4)]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    # What the probe answers for those clips (no 1080p file is encoded).
    media = {f"c{i}.mp4": {"duration": 6.0, "has_video": True, "has_audio": True,
                           "width": 1920, "height": 1080, "fps": 30.0, "color": {},
                           "pix_fmt": "yuv420p"}
             for i in range(4)}
    duration = comp_mod.compute_timeline(comp, media)["duration"]
    assert duration == pytest.approx(21.0)            # 4 x 6 s less three 1 s overlaps
    est = estimate_window_bytes(comp, media, 0.0, duration)
    # 1080p yuv420 frame = 1920 x 1080 x 1.5 = 3,110,400 bytes; threads = 10 + 1.
    frame = 1920 * 1080 * 1.5
    inputs = 4 * (windows.DECODER_FRAMES_PER_THREAD * 11 + windows.SCALED_FRAMES + windows.INPUT_FRAMES) * frame
    chains = 4 * windows.CHAIN_FRAMES * frame
    dissolves = 3 * 2 * 30 * frame                        # both inputs over 1 s each
    x264 = windows.X264_PLANES * (58 + 2 * 11) * frame   # past its lookahead and threads
    assert est == pytest.approx(inputs + chains + dissolves + x264)
    assert est >= 1_638_800_000


def test_a_render_passes_the_estimates_thread_count_to_ffmpeg(monkeypatch):
    """The thread count the estimate counts frames by reaches every input's
    decoder (a clip, a seeked sub-clip, a picture) and the x264 encoder, in
    a final and in a preview."""
    monkeypatch.setattr(compiler, "render_threads", lambda: 7)
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 4}, {"image": "logo.png", "duration": 2}],
                 tracks_extra=[{"kind": "overlay", "clips": [
                     {"image": "logo.png", "duration": 2, "start": 1}]}])
    media = {**MEDIA, "logo.png": {"duration": 0.0, "has_video": True, "has_audio": False,
                                   "width": 200, "height": 100, "still": True}}
    for mode in ("final", "preview"):
        plan = compile_render(comp, media, mode=mode)
        assert plan.inputs and all(opts[:2] == ["-threads", "7"] for opts, _ in plan.inputs)
        at = plan.encode_args.index("-threads")
        assert plan.encode_args[at + 1] == "7" and plan.encode_args.index("libx264") < at
    sub = window_pruned(_comp([{"src": "long.mp4"}]), LONG, 24.0, 36.0)
    opts = dict((p, o) for o, p in compile_render(sub, LONG, streams="v").inputs)["long.mp4"]
    assert opts[:2] == ["-threads", "7"] and "-ss" in opts


@pytest.mark.parametrize(("pix_fmt", "per_pixel"), [
    (None, 1.5), ("yuv420p", 1.5), ("yuvj420p", 1.5), ("nv12", 1.5),
    ("yuv420p10le", 3.0), ("p010le", 3.0), ("yuv422p", 2.0), ("yuv422p10le", 4.0),
    ("yuv444p", 3.0), ("yuv444p12le", 6.0), ("yuva444p10le", 8.0), ("gbrp", 3.0),
    ("rgb24", 3.0), ("rgba", 4.0), ("rgb48le", 6.0), ("rgbaf32le", 16.0), ("gray10le", 2.0),
    ("some_future_format", 8.0),
])
def test_a_frame_is_counted_at_its_pixel_formats_real_size(pix_fmt, per_pixel):
    from fftools import frame_bytes_per_pixel
    assert frame_bytes_per_pixel(pix_fmt) == per_pixel


def test_a_wider_source_and_a_transition_raise_the_estimate():
    """A 10-bit 4:2:2 source's frames, and its decoder's, count at 4 bytes a
    pixel instead of 1.5. A transition holds both its inputs across its
    overlap at the canvas size: 4:2:0 for a dissolve, planar RGB (twice
    that) for a whip; a cut holds nothing more."""
    one = _comp([{"src": "a.mp4", "in": 0, "out": 4}])
    wide = {**MEDIA, "a.mp4": {**MEDIA["a.mp4"], "width": 640, "height": 360, "fps": 30.0,
                               "pix_fmt": "yuv422p10le"}}
    plain = {**MEDIA, "a.mp4": {**wide["a.mp4"], "pix_fmt": "yuv420p"}}
    # Its decoder's frames and its scaled frames (the source is the canvas's size).
    held = windows.DECODER_FRAMES_PER_THREAD * _THREADS + windows.SCALED_FRAMES
    assert (estimate_window_bytes(one, wide, 0.0, 4.0)
            - estimate_window_bytes(one, plain, 0.0, 4.0)) == pytest.approx(
                held * 640 * 360 * (4.0 - 1.5))

    def joined(kind):
        return _comp([{"src": "a.mp4", "in": 0, "out": 4},
                      {"src": "a.mp4", "in": 4, "out": 8, **kind}])
    # Each window is its whole timeline: the dissolve and the whip overlap
    # the clips by 0.5 s, the cut does not.
    cut = estimate_window_bytes(joined({}), plain, 0.0, 8.0)
    fade = estimate_window_bytes(joined({"transition_in": {"type": "fade", "duration": 0.5}}),
                                 plain, 0.0, 7.5)
    whip = estimate_window_bytes(joined({"transition_in": {"type": "whip_left", "duration": 0.5}}),
                                 plain, 0.0, 7.5)
    overlap = 2 * 0.5 * 30 * 640 * 360               # two inputs' pixels across 0.5 s
    assert fade - cut == pytest.approx(overlap * 1.5)
    assert whip - cut == pytest.approx(overlap * 3.0)


def test_window_pruned_subclips_long_clip_with_seek():
    comp = _comp([{"src": "long.mp4"}])
    pruned = window_pruned(comp, LONG, 24.0, 36.0)
    clips = comp_mod.base_track(pruned)["clips"]
    assert [comp_mod.clip_source_kind(c) for c in clips] == \
        ["fill", "media", "fill"]
    lead, sub, tail = clips
    # Pieces sum exactly to the original clip; the sub-clip covers the
    # window plus the pad on each side (snapped down to the frame grid).
    assert lead["duration"] + (sub["out"] - sub["in"]) + tail["duration"] == 60.0
    assert sub["in"] <= 24.0 - 0.5 < sub["in"] + 1 / 30 + 1e-9
    assert sub["out"] >= 36.0 + 0.5
    assert sub["_seek"] == sub["in"] - 1.0
    assert comp_mod.compute_timeline(pruned, LONG)["duration"] == 60.0
    # Compiled: the input opens with -ss and the trim is rebased.
    plan = compile_render(pruned, LONG, streams="v")
    opts = dict((p, o) for o, p in plan.inputs)["long.mp4"]
    assert opts[:4] == ["-threads", str(_THREADS), "-ss", f"{sub['_seek']:.6g}"]
    assert f"trim=start={sub['in'] - sub['_seek']:.6g}" in plan.graph


def test_window_pruned_subclip_moves_transition_to_lead_fill():
    comp = _comp([
        {"src": "a.mp4", "in": 0, "out": 4},
        {"src": "long.mp4",
         "transition_in": {"type": "fade", "duration": 0.5}},
    ])
    pruned = window_pruned(comp, LONG, 30.0, 40.0)
    clips = comp_mod.base_track(pruned)["clips"]
    # a.mp4 is far → fill; long.mp4 head → fill CARRYING the transition
    # (it drives the fold offset), then the seekable sub-clip.
    assert clips[0]["fill"] and clips[1]["fill"]
    assert clips[1]["transition_in"]["type"] == "fade"
    assert clips[2]["src"] == "long.mp4" and "transition_in" not in clips[2]
    assert comp_mod.compute_timeline(pruned, LONG)["duration"] == \
        comp_mod.compute_timeline(comp, LONG)["duration"]


def test_window_pruned_keeps_stateful_clips_whole():
    for extra in ({"speed": 0.5},
                  {"interpolate": "blend", "speed": 0.5},
                  {"_stab": {"trf": "x.trf"}},
                  {"_slomo": {"src": "mezz.mp4"}},
                  {"transform": {"keyframes": [{"t": 0, "scale": 1}]}}):
        clip = {"src": "long.mp4", **extra}
        pruned = window_pruned(_comp([clip]), LONG, 24.0, 36.0)
        clips = comp_mod.base_track(pruned)["clips"]
        assert len(clips) == 1 and clips[0].get("src") == "long.mp4"
        assert "_seek" not in clips[0]


def test_window_pruned_skips_subsecond_trims():
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 4},
                  {"src": "b.mp4", "in": 0, "out": 4}])
    # 1.5 s of tail is under MIN_TRIM — not worth the fill churn, and the
    # pruned timeline stays entry-for-entry identical.
    pruned = window_pruned(comp, MEDIA, 0.0, 6.0)
    assert (comp_mod.compute_timeline(pruned, MEDIA)
            == comp_mod.compute_timeline(comp, MEDIA))


# Every window measured in the 0.7.0 image (final mode, ffmpeg's children's
# high-water mark) at 4, 7 and 11 threads: single clips from 720p to 4K 10-bit
# with and without a look, bursts of 1 to 24 clips, windows of fills, and a
# whole reel's windows.
# A row's clips are shots [source, in, out, look, its join?] on its canvas
# or clips as written, its overlays [source, start, seconds, scale]; a
# reel's row names its composition in the table.
MEASURED = json.loads((Path(__file__).parent / "measured_windows.json").read_text(encoding="utf-8"))
# A reel's windows read within a third of their peak. Synthetic windows
# read within 8/5: no shape of the terms that holds every peak reads them
# closer (bursts of short 720p and 4K shots, clips sharing a file), and none
# of them reads under.
SYNTHETIC_ABOVE = 8 / 5


def _measured_comp(table: dict, row: dict) -> tuple[dict, dict]:
    if "comp" in row:
        return table["comps"][row["comp"]], table["media"]
    width, height = (int(x) for x in row["canvas"].split("x"))
    comp = comp_mod.new_composition({"width": width, "height": height, "fps": row.get("fps", 30)})
    comp["tracks"][0]["clips"] = [
        {"src": c[0], "in": c[1], "out": c[2], "mute": True, **copy.deepcopy(table["looks"][c[3]]),
         **({"transition_in": c[4]} if len(c) > 4 else {})}
        if isinstance(c, list) else c for c in row["clips"]]
    if row.get("overlays"):
        comp["tracks"].append({"kind": "overlay", "clips": [
            {"src": src, "start": start, "in": 0, "out": seconds, "mute": True,
             **({"transform": {"scale": scale}} if scale != 1 else {})}
            for src, start, seconds, scale in row["overlays"]]})
    return comp, table["media"]


@pytest.mark.parametrize("row", MEASURED["rows"], ids=lambda r: f"{r['name']} at {r['threads']}")
def test_the_estimate_holds_every_measured_window(monkeypatch, row):
    """At or above the peak, since a low estimate is a render killed, and
    within a third of it, since a high one costs windows. A killed window's
    peak is only where it was stopped: the estimate stays above it."""
    monkeypatch.setattr(windows, "render_threads", lambda: row["threads"])
    comp, media = _measured_comp(MEASURED, row)
    est = estimate_window_bytes(comp, media, row["t0"], row["t1"]) / 1e6
    assert est >= row["peak_mb"]
    if not row["killed"]:
        assert est <= row["peak_mb"] * (4 / 3 if row.get("comp") else SYNTHETIC_ABOVE)


def test_a_window_that_cannot_split_runs_its_decoders_on_fewer_threads(monkeypatch):
    import renderer
    monkeypatch.setattr(windows, "render_threads", lambda: 7)
    monkeypatch.setattr(renderer, "render_threads", lambda: 7)
    comp, media = _measured_comp(MEASURED, next(r for r in MEASURED["rows"] if r["name"] == "mix 12 reel 0.4s"))
    end = comp_mod.compute_timeline(comp, media)["duration"]
    full = estimate_window_bytes(comp, media, 0.0, end)
    at = {t: estimate_window_bytes(comp, media, 0.0, end, decoder_threads=t) for t in range(1, 8)}
    assert at[7] == full and all(at[t] < at[t + 1] for t in range(1, 7))
    for budget, threads in ((full, None), ((at[4] + at[5]) / 2, 4), (at[1] / 2, 1)):
        monkeypatch.setattr(renderer, "render_budget_bytes", lambda b=budget: b)
        _, claim, got = renderer._window_plan(comp, media, 0.0, end, None, end)
        assert got == threads and claim == at[threads or 7]


def test_a_range_window_keeps_its_pad_on_the_ranges_own_edge_only(monkeypatch):
    """A range from 5 s whose first window ends at 10 s, on the cut before a
    dense stretch of 4K: the window keeps 3 s of clips before 5 s, where the
    range starts, and none past 10 s. Padded on both sides it would claim the
    4K shots of the next window and run its decoders on one thread (64 s for
    3.8 s of a 1080p reel)."""
    import renderer
    media = {"light.mp4": {"duration": 30.0, "has_video": True, "has_audio": False, "width": 640,
                           "height": 360, "fps": 30.0, "pix_fmt": "yuv420p"},
             **{f"4k-{i}.mov": {"duration": 10.0, "has_video": True, "has_audio": False, "width": 3840,
                                "height": 2160, "fps": 59.94, "pix_fmt": "yuv420p"} for i in range(10)}}
    comp = comp_mod.new_composition({"width": 1080, "height": 1920, "fps": 30})
    comp["tracks"][0]["clips"] = ([{"src": "light.mp4", "in": i, "out": i + 1, "mute": True} for i in range(10)]
                                  + [{"src": f"4k-{i}.mov", "in": 0, "out": 1, "mute": True,
                                      "color": {"lut": "teal-orange"}} for i in range(10)])
    total = comp_mod.compute_timeline(comp, media)["duration"]
    own = estimate_window_bytes(comp, media, 2.0, 10.0)
    assert estimate_window_bytes(comp, media, 2.0, 13.0) > own
    monkeypatch.setattr(renderer, "render_budget_bytes", lambda: own)
    _, claim, threads = renderer._window_plan(comp, media, 5.0, 10.0, (5.0, 20.0), total)
    assert (claim, threads) == (own, None)
    # The range's last window keeps its pad after the range's end, none before its own start.
    monkeypatch.setattr(renderer, "render_budget_bytes", lambda: float("inf"))
    _, claim, _ = renderer._window_plan(comp, media, 15.0, 17.0, (5.0, 17.0), total)
    assert claim == estimate_window_bytes(comp, media, 15.0, 20.0)
