"""Windowed rendering: the estimate of a window's memory, where the timeline
splits, and the sub-composition each window compiles from."""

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
# What every window holds besides its source frames: x264's 58 frames plus
# one per thread at the canvas, and for each open input its decoder (three
# frames per thread plus 4 references) at its source size and a plain
# chain's 14 frames at the canvas.
_X264 = (58 + _THREADS) * _FRAME      # 62 frames
_DECODER = (3 * _THREADS + 4) * _FRAME + 14 * _FRAME    # a 640x360 input
_LOGO_DECODER = (3 * _THREADS + 4) * 200 * 100 * 1.5 + 14 * _FRAME
_ONE_INPUT = _X264 + _DECODER         # a window that opens one 640x360 input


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
    assert clips[1] == {"fill": "#000000", "duration": 4.0}
    assert clips[2]["fill"] and clips[2]["duration"] == 4.0
    assert clips[2]["transition_in"]["type"] == "fade"    # fold math preserved

    # The pruned timeline is bit-identical to the original.
    assert (comp_mod.compute_timeline(pruned, MEDIA)
            == comp_mod.compute_timeline(comp, MEDIA))

    # Overlays outside the window are dropped entirely.
    ovl = [t for t in pruned["tracks"] if t.get("kind") == "overlay"][0]
    assert [c["image"] for c in ovl["clips"]] == ["logo.png"]

    # The point of it all: far media is never opened.
    plan = compile_render(pruned, MEDIA, streams="v")
    paths = [p for _, p in plan.inputs]
    assert "b.mp4" not in paths
    assert paths == ["a.mp4", "logo.png"]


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
    """Twenty-four 0.2 s shots joined by flash cuts, the DMC reel's burst:
    every join is a split point, so each window fits a budget of four shots."""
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


def test_plan_segments_split_at_bare_cuts_within_budget():
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 2} for _ in range(6)])
    full = estimate_window_bytes(comp, MEDIA, 0.0, 12.0)
    # 12 s x 30 fps of source frames, six open inputs, the encoder:
    # (360 + 6 x 8 + 62) frames = 470 frames.
    assert full == 12 * 30 * _FRAME + 6 * _DECODER + _X264

    assert plan_segments(comp, MEDIA, full + 1) == []      # fits → single pass

    # A budget of one 4 s window, two open inputs: (120 + 2 x 8 + 62) = 198
    # frames; a 6 s window (180 + 3 x 8 + 62 = 266) does not fit.
    four = 4 * 30 * _FRAME + 2 * _DECODER + _X264
    assert estimate_window_bytes(comp, MEDIA, 0.0, 4.0) == four
    segs = plan_segments(comp, MEDIA, four)
    assert [round(b - a, 6) for a, b in segs] == [4.0, 4.0, 4.0]
    assert segs[0][0] == 0.0 and segs[-1][1] == 12.0
    assert all(segs[i][1] == segs[i + 1][0] for i in range(len(segs) - 1))

    # A span between adjacent bare cuts that alone busts the budget stays
    # one segment — there is nowhere safe to split it.
    segs = plan_segments(comp, MEDIA, full / 12)
    assert [round(b - a, 6) for a, b in segs] == [2.0] * 6


def test_estimate_counts_overlays_rgba_and_skips_fills():
    comp = _comp(
        [{"src": "a.mp4", "in": 0, "out": 4},
         {"fill": "#101010", "duration": 4}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"image": "logo.png", "duration": 2, "start": 1}]}])
    media = dict(MEDIA)
    media["logo.png"] = {"duration": 0.0, "still": True, "has_video": True,
                         "has_audio": False, "width": 200, "height": 100}
    est = estimate_window_bytes(comp, media, 0.0, 8.0)
    # 4 s of source frames (project-size fallback) + the overlay in rgba;
    # the fill costs nothing — generated on demand, never buffered. Two
    # inputs open (the clip and the logo, each its decoder's 16 frames at its
    # own size) and the encoder's 62 frames at the canvas.
    assert est == (4 * 30 * 640 * 360 * 1.5 + 2 * 30 * 200 * 100 * 4
                   + _DECODER + _LOGO_DECODER + _X264)


LONG = dict(MEDIA)
LONG["long.mp4"] = {"duration": 60.0, "has_video": True, "has_audio": True}
_PER_S = 30 * 640 * 360 * 1.5   # estimate bytes per timeline second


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
    # must not mark every window over-budget. Plus the two open inputs'
    # decoders (8 frames each at its own size) and the encoder's 62 frames.
    assert est == (2 * _PER_S + 2 * 30 * 200 * 100 * 4
                   + _DECODER + _LOGO_DECODER + _X264)


def test_plan_segments_synthetic_points_in_cutless_span():
    comp = _comp([{"src": "long.mp4"}])
    budget = 12 * _PER_S + _ONE_INPUT       # 12 s windows of one input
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
    comp = _comp([
        {"src": "long.mp4", "in": 0, "out": 30},
        {"src": "long.mp4", "in": 30, "out": 60,
         "transition_in": {"type": "fade", "duration": 1.0}},
    ])
    # 59 s timeline (1 s xfade overlap), join at t=29 — no bare cuts at
    # all. A 6 s budget forces a point right at the join, which must jump
    # the zone rather than cut through the blend.
    budget = 6 * _PER_S + _ONE_INPUT        # 6 s windows of one input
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
    budget (16.5 s) leaves a tail under a window, which used to give up and
    warn though two windows fit. It splits at the last grid point that
    leaves a window, both pieces inside the budget."""
    comp = _comp([{"src": "long.mp4", "in": 0, "out": 17}])
    budget = 16.5 * _PER_S + _ONE_INPUT     # 16.5 s of one input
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
    rendered final in one pass: the encode's children peaked at 2,308 to
    2,444 MB with ffmpeg's own thread counts, and at 2,319 MB with the
    render's (11 for each decoder and x264). Each peak is getrusage of the
    children, a final render of this very composition inside the
    video-tools image, ffmpeg 7.1.5, ten cores. The estimate for the whole
    span must hold the highest of them."""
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
    # Source frames: 4 clips x 6 s x 30 fps = 720 frames  = 2,239,488,000
    # Dissolves:     3 x 2 inputs x 1 s x 30 fps = 180    =   559,872,000
    # Decoders:      4 inputs x (3 x 11 threads + 4 refs) = 148 =  460,339,200
    # Plain chains:  4 inputs x 14 frames = 56               =   174,182,400
    # x264:          58 + 11 threads = 69 frames             =   214,617,600
    #                                                   total 3,648,499,200
    assert est == pytest.approx(3_648_499_200)
    assert est >= 2_444_000_000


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
    held = 4 * 30 + 3 * _THREADS + 4                  # source frames and decoder frames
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


# The reel's burst windows as the measure saw them (``dev/video-tools``'s
# measure_window.py, the 0.5.0 image, six cores so seven threads, ffmpeg's
# children's high-water mark): the sources' sizes, the window's length, each
# decoder's threads and the peak in MB. Every clip carries the reel's look.
REEL_WINDOWS = [
    ({(2160, 3840): 2, (1080, 1920): 7, (1920, 1080): 3}, 3.6, 7, 4190.5),
    ({(1920, 1080): 8, (1080, 1920): 7}, 4.4, 7, 4289.5),
    ({(1920, 1080): 8, (1080, 1920): 7}, 4.4, 4, 3921.0),
    ({(1920, 1080): 8, (1080, 1920): 7}, 4.4, 2, 3626.1),
    ({(1920, 1080): 8, (1080, 1920): 7}, 4.4, 1, 3441.8),
    ({(1080, 1920): 12, (1920, 1080): 8}, 5.0, 7, 4924.4),
]


LOOKS = {"plain": {}, "lut": {"color": {"lut": "teal-orange"}},
         "finish": {"vignette": 0.35, "grain": 0.34}, "zoom": {"transform": {"scale": 1.3}},
         "reel": {"color": {"lut": "teal-orange"}, "vignette": 0.35, "grain": 0.34,
                  "transform": {"scale": 1.3}}}
# The synthetic matrix of the same measure: 8 or 24 shots of 0.2 s from
# synthetic 59.94 fps sources, at seven decoder threads unless named.
MATRIX = [
    ((1080, 1920), "plain", 8, 7, 1447.6), ((1080, 1920), "plain", 24, 7, 3698.0),
    ((1080, 1920), "lut", 24, 7, 4283.3), ((1080, 1920), "finish", 24, 7, 4189.0),
    ((1080, 1920), "zoom", 24, 7, 4307.3), ((1080, 1920), "reel", 24, 7, 4666.4),
    ((1920, 1080), "plain", 24, 7, 3485.7), ((1920, 1080), "reel", 24, 7, 4153.1),
    ((1920, 1080), "plain", 24, 3, 2446.5), ((1920, 1080), "plain", 24, 11, 4070.6),
    ((1920, 1080), "reel", 24, 11, 4681.6), ((3840, 2160), "reel", 8, 7, 5984.3),
]


@pytest.mark.parametrize(("size", "look", "shots", "threads", "peak_mb"), MATRIX)
def test_the_estimate_holds_every_measured_synthetic_burst(monkeypatch, size, look, shots,
                                                          threads, peak_mb):
    monkeypatch.setattr(windows, "render_threads", lambda: threads)
    comp = comp_mod.new_composition({"width": 1080, "height": 1920, "fps": 30})
    pix = "yuv420p10le" if size[0] == 3840 else "yuv420p"
    media = {f"s{i}.mp4": {"duration": 10.0, "has_video": True, "has_audio": False,
                           "width": size[0], "height": size[1], "fps": 59.94, "pix_fmt": pix}
             for i in range(shots)}
    comp["tracks"][0]["clips"] = [{"src": f"s{i}.mp4", "in": 1.0, "out": 1.2, "mute": True,
                                   **LOOKS[look]} for i in range(shots)]
    end = comp_mod.compute_timeline(comp, media)["duration"]
    assert estimate_window_bytes(comp, media, 0.0, end) >= peak_mb * 1e6


def _reel_window(sizes: dict, length: float):
    comp = comp_mod.new_composition({"width": 1080, "height": 1920, "fps": 30})
    media, clips = {}, []
    count = sum(sizes.values())
    for (w, h), n in sizes.items():
        for i in range(n):
            name = f"{w}x{h}-{i}.mov"
            media[name] = {"duration": 10.0, "has_video": True, "has_audio": True, "width": w,
                           "height": h, "fps": 59.94, "pix_fmt": "yuv420p"}
            clips.append({"src": name, "in": 0, "out": length / count, "mute": True,
                          "color": {"lut": "teal-orange"}, "vignette": 0.35, "grain": 0.34,
                          "transform": {"scale": 1.5, "pos": [130, 0]}})
    comp["tracks"][0]["clips"] = clips
    return comp, media


@pytest.mark.parametrize(("sizes", "length", "threads", "peak_mb"), REEL_WINDOWS)
def test_the_estimate_holds_every_measured_burst_window(monkeypatch, sizes, length, threads,
                                                        peak_mb):
    monkeypatch.setattr(windows, "render_threads", lambda: 7)
    comp, media = _reel_window(sizes, length)
    end = comp_mod.compute_timeline(comp, media)["duration"]
    est = estimate_window_bytes(comp, media, 0.0, end, decoder_threads=threads)
    assert est >= peak_mb * 1e6
    # An over-estimate costs windows: it stays within a third of the peak.
    assert est <= peak_mb * 1e6 * 4 / 3


def test_a_window_that_cannot_split_runs_its_decoders_on_fewer_threads(monkeypatch):
    import renderer
    monkeypatch.setattr(windows, "render_threads", lambda: 7)
    monkeypatch.setattr(renderer, "render_threads", lambda: 7)
    comp, media = _reel_window({(1920, 1080): 8, (1080, 1920): 7}, 4.4)
    end = comp_mod.compute_timeline(comp, media)["duration"]
    full = estimate_window_bytes(comp, media, 0.0, end)
    at = {t: estimate_window_bytes(comp, media, 0.0, end, decoder_threads=t) for t in range(1, 8)}
    assert at[7] == full and all(at[t] < at[t + 1] for t in range(1, 7))
    for budget, threads in ((full, None), ((at[4] + at[5]) / 2, 4), (at[1] / 2, 1)):
        monkeypatch.setattr(renderer, "render_budget_bytes", lambda b=budget: b)
        _, claim, got = renderer._window_plan(comp, media, 0.0, end, None, end)
        assert got == threads and claim == at[threads or 7]
