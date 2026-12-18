"""A split screen (edit/split.py): its layouts, crops and times by numbers,
its rules, the graph it compiles to, and real renders read back pixel by
pixel and by sound."""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import FFMPEG_VERSION, HAVE_FFMPEG, same_path

import composition as comp_mod
import renderer
import windows
from compiler import compile_render
from edit import split

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
# ffmpeg 7.0 stalls on a looped picture (a round corner's mask) read inside a
# concat's later piece; the image runs 7.1.
needs_71 = pytest.mark.skipif(FFMPEG_VERSION < (7, 1), reason="ffmpeg 7.0 stalls on a looped "
                              "mask picture inside a concat; the image runs 7.1")
GOLDEN = Path(__file__).parent / "golden_split_layouts.json"

TALL = {"width": 1080, "height": 1920}
WIDE = {"width": 1920, "height": 1080}
MEDIA = {
    "p.mp4": {"duration": 10.0, "has_video": True, "has_audio": True, "width": 1080, "height": 1920},
    "q.mp4": {"duration": 10.0, "has_video": True, "has_audio": False, "width": 1080, "height": 1920},
    "l.mp4": {"duration": 10.0, "has_video": True, "has_audio": True, "width": 1920, "height": 1080},
    "r.mov": {"duration": 10.0, "has_video": True, "has_audio": True, "width": 1920, "height": 1080,
              "rotation": -90},
    "s.mp4": {"duration": 10.0, "has_video": True, "has_audio": False, "width": 1080, "height": 1080},
    "short.mp4": {"duration": 1.0, "has_video": True, "has_audio": False, "width": 1080, "height": 1920},
}


def _clip(cells, duration=3.0, **split_keys):
    return {"split": {"cells": [{"src": c} if isinstance(c, str) else c for c in cells],
                      **split_keys}, "duration": duration}


def _comp(clip, project=TALL, on="base", fps=30):
    comp = comp_mod.new_composition({**project, "fps": fps})
    if on == "base":
        comp["tracks"][0]["clips"] = [clip]
    else:
        comp["tracks"][0]["clips"] = [{"src": "l.mp4", "in": 0, "out": 6}]
        comp["tracks"].append({"kind": "overlay", "clips": [{**clip, "start": 1.0}]})
    return comp


def _plan(clip, project=TALL, fps=30.0, scale=1.0):
    w, h = round(project["width"] * scale), round(project["height"] * scale)
    return split.plan(clip, MEDIA, w, h, fps, scale)


def _errors(comp, level="error"):
    return [i["message"] for i in comp_mod.validate(comp, media_info=MEDIA, exists=lambda p: p in MEDIA)
            if i["level"] == level]


# ---------------------------------------------------------------------------
# Boxes, crops, times
# ---------------------------------------------------------------------------


def test_a_quad_gives_up_half_the_gap_where_cells_meet_and_its_border_inside():
    pl = _plan(_clip(["p.mp4"] * 4, layout="grid", gap=8, border={"width": 6, "color": "#ffffff"}))
    assert [c["box"] for c in pl["cells"]] == [[0, 0, 536, 956], [544, 0, 536, 956],
                                               [0, 964, 536, 956], [544, 964, 536, 956]]
    assert [c["inner"] for c in pl["cells"]][0] == [6, 6, 524, 944]
    pl = _plan(_clip(["p.mp4"] * 4, layout="grid", gap=8, margin=20))
    assert pl["cells"][0]["box"] == [20, 20, 516, 936] and pl["cells"][3]["box"] == [544, 964, 516, 936]


def test_the_band_pair_band_keeps_its_bands_16_by_9_on_a_tall_frame_and_turns_on_a_wide_one():
    pl = _plan(_clip(["l.mp4", "p.mp4", "p.mp4", "l.mp4"], layout="band_pair_band", gap=0))
    assert [c["box"] for c in pl["cells"]] == [[0, 0, 1080, 608], [0, 608, 540, 704],
                                               [540, 608, 540, 704], [0, 1312, 1080, 608]]
    pl = _plan(_clip(["p.mp4", "l.mp4", "l.mp4", "p.mp4"], layout="band_pair_band", gap=0), WIDE)
    assert [c["box"] for c in pl["cells"]] == [[0, 0, 608, 1080], [608, 0, 704, 540],
                                               [608, 540, 704, 540], [1312, 0, 608, 1080]]


def test_a_cell_crops_its_clip_round_the_focus_and_reads_a_turned_phone_clip_as_it_shows():
    band = _clip(["p.mp4", "l.mp4", "l.mp4", "p.mp4"], layout="band_pair_band", gap=0)
    assert _plan(band)["cells"][0]["crop"] == [1080, 608, 0, 656]
    band["split"]["cells"][0]["focus"] = [0.5, 0.1]
    assert _plan(band)["cells"][0]["crop"] == [1080, 608, 0, 0]
    band["split"]["cells"][0] = {"src": "r.mov", "focus": [0.5, 0.1]}
    assert split.shown_size("r.mov", MEDIA) == (1080, 1920)
    assert _plan(band)["cells"][0]["crop"] == [1080, 608, 0, 0]
    band["split"]["cells"][0]["zoom"] = 2
    assert _plan(band)["cells"][0]["crop"] == [540, 304, 270, 40]
    side = _clip(["l.mp4", {"src": "l.mp4", "focus": [0.2, 0.5]}], layout="side_by_side", gap=0)
    assert [c["crop"] for c in _plan(side)["cells"]] == [[304, 1080, 808, 0], [304, 1080, 232, 0]]
    band["split"]["cells"][0]["fit"] = "contain"
    assert _plan(band)["cells"][0]["crop"] is None


def test_staggers_in_frames_and_beats_land_on_the_frame_grid_and_leaves_end_with_the_split():
    clip = _clip(["p.mp4"] * 4, arrive={"type": "flash", "stagger": 5})
    assert [c["start"] for c in split.times(clip, 30)] == [0.0, 5 / 30, 10 / 30, 15 / 30]
    clip = _clip(["p.mp4"] * 4, bpm=95, arrive={"type": "slide", "stagger_beats": 0.5, "order": "reverse"})
    assert [round(c["start"] * 30) for c in split.times(clip, 30)] == [28, 19, 9, 0]
    clip = _clip(["p.mp4"] * 4, arrive={"type": "fade"}, leave={"type": "fade", "stagger": 5})
    assert [c["end"] for c in split.times(clip, 30)] == [2.5, round(3 - 10 / 30, 6), round(3 - 5 / 30, 6), 3.0]
    assert split.times(clip, 30)[0]["arrive"] == {"type": "fade", "seconds": 0.3}
    clip = _clip(["p.mp4"] * 2, leave={"type": "cut", "stagger": 9})
    assert [c["end"] for c in split.times(clip, 30)] == [3.0, 3.0]


def test_a_preview_lays_out_the_same_split_at_its_scale():
    clip = _clip(["p.mp4"] * 4, layout="grid", gap=8, border=6)
    full, half = _plan(clip), _plan(clip, scale=0.5)
    for a, b in zip(full["cells"], half["cells"]):
        assert all(abs(x / 2 - y) <= 1 for x, y in zip(a["box"], b["box"]))
    assert half["border"] == 3


def test_every_layout_on_both_frames_matches_its_golden():
    """The boxes in pixels of every preset at every count it holds, on a tall
    and a wide frame. VT_WRITE_GOLDENS=1 writes them."""
    drawn = {}
    for name, (counts, _) in split.LAYOUTS.items():
        for frame, project in (("9:16", TALL), ("16:9", WIDE)):
            for n in counts:
                pl = _plan(_clip(["p.mp4"] * n, layout=name, gap=0), project)
                drawn[f"{name} {n} {frame}"] = [c["box"] for c in pl["cells"]]
    if os.environ.get("VT_WRITE_GOLDENS") == "1":
        GOLDEN.write_text(json.dumps(drawn, indent=1) + "\n", encoding="utf-8")
    assert drawn == json.loads(GOLDEN.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("frame", "shapes", "layout"), [
    ("9:16", "PP", "double_box"), ("9:16", "LP", "band_plus_main"), ("9:16", "LLL", "grid"),
    ("9:16", "LPPL", "band_pair_band"), ("9:16", "PPPP", "grid"), ("9:16", "LLPPP", "band_trio_band"),
    ("9:16", "PPPPPP", "l_shape"), ("16:9", "LL", "double_box"), ("16:9", "PPPP", "strips"),
    ("16:9", "PPP", "grid"), ("16:9", "LPPL", "band_pair_band"),
])
def test_left_out_the_layout_is_the_one_that_crops_the_clips_least(frame, shapes, layout):
    names = {"P": "p.mp4", "L": "l.mp4"}
    project = TALL if frame == "9:16" else WIDE
    pl = _plan(_clip([names[s] for s in shapes], gap=0), project)
    assert pl["layout"] == layout
    assert min(c["shown"] for c in pl["cells"]) >= split.KEEP_DEFAULT


def test_the_chooser_moves_cells_to_the_boxes_of_their_shape_and_keeps_them_in_the_list():
    pl = _plan(_clip(["p.mp4", "l.mp4", "l.mp4", "p.mp4"], gap=0))
    assert pl["layout"] == "band_pair_band"
    assert [c["slot"] for c in pl["cells"]] == [1, 0, 3, 2]
    assert [c["index"] for c in pl["cells"]] == [0, 1, 2, 3]
    pl = _plan(_clip(["r.mov", "l.mp4"], gap=0))
    assert pl["layout"] == "band_plus_main" and pl["cells"][0]["box"][3] > pl["cells"][1]["box"][3]


def test_three_portrait_clips_on_a_tall_frame_take_a_quad_with_a_box_left_for_a_title():
    pl = _plan(_clip(["p.mp4", "q.mp4", "p.mp4"], gap=0))
    assert pl["layout"] == "grid" and [c["box"] for c in pl["cells"]] == [
        [0, 0, 540, 960], [540, 0, 540, 960], [0, 960, 540, 960]]


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("cells", "keys", "message"), [
    (["p.mp4"], {}, "a split holds 2 to 6 cells, this one has 1"),
    (["p.mp4"] * 7, {}, "a split holds 2 to 6 cells, this one has 7"),
    (["p.mp4"] * 3, {"layout": "band_pair_band"}, "the layout band_pair_band holds 4 cells, the split has 3"),
    (["p.mp4"] * 3, {"layout": "pip"}, None),
    (["p.mp4"] * 2, {"layout": "hexagons"}, "layout is one of grid, strips"),
    ([{"src": "p.mp4", "out": 3}, "p.mp4"], {}, "a cell has no out"),
    ([{"src": "p.mp4", "image": "a.png"}, "p.mp4"], {}, "a cell needs src (a video) or image"),
    ([{"src": "p.mp4", "focus": [0.5, 2]}, "p.mp4"], {}, "focus is [x, y], each 0 to 1"),
    ([{"src": "p.mp4", "zoom": 0.5}, "p.mp4"], {}, "zoom is 1 to 4"),
    ([{"image": "p.mp4", "in": 2}, "p.mp4"], {}, "in is a video cell's second"),
    (["gone.mp4", "p.mp4"], {}, "file not found: gone.mp4"),
    (["p.mp4"] * 2, {"layout": "boxes"}, "with layout boxes each cell needs box"),
    (["p.mp4"] * 2, {"columns": 2, "layout": "strips"}, "columns is 1 to 2, with layout grid"),
    (["p.mp4"] * 2, {"arrive": {"type": "spin"}}, "type must be one of none, flash, slide, fade"),
    (["p.mp4"] * 2, {"leave": {"type": "cut", "from": "left"}}, "leave names its side with to"),
    (["p.mp4"] * 2, {"arrive": {"stagger_beats": 1}}, "stagger_beats needs the split's bpm"),
    (["p.mp4"] * 2, {"arrive": {"stagger": 5, "stagger_beats": 1}, "bpm": 90}, "not both"),
    (["p.mp4"] * 3, {"arrive": {"order": [0, 0, 1]}}, "order is \"reverse\" or every cell's index once"),
    (["p.mp4"] * 2, {"sound": 2}, "sound is the index of the cell whose sound plays, 0 to 1"),
    ([{"image": "s.png"}, "p.mp4"], {"sound": 0}, "cell 0 is a still: it has no sound"),
    (["p.mp4"] * 2, {"border": {"width": 4, "color": "nope!"}}, "border color must be a colour"),
    (["p.mp4"] * 2, {"border": {"width": "wide"}}, "border is a width in pixels"),
    (["p.mp4"] * 2, {"background": "#12"}, "background must be a colour"),
    (["p.mp4"] * 2, {"box": [0, 0, 500, 500]}, "box places an overlay split"),
    (["p.mp4"] * 2, {"arrive": {"type": "fade", "stagger": 120}}, "cell 1 arrives at 4.00 s, after the split"),
    (["short.mp4", "p.mp4"], {}, "cell 0 plays 3.00 s of its clip, which has 1.00 s: give it a longer clip"),
    ([{"src": "p.mp4", "in": 8}, "p.mp4"], {}, "cell 0 plays 3.00 s of its clip from 8 s, which has 10.00 s: "
     "start it by 7.00 s"),
    (["p.mp4"] * 2, {"arrive": {"type": "slide", "duration": 2}, "leave": {"type": "slide", "duration": 2}},
     "cell 0 shows for 3.00 s, shorter than its arrival and leaving (4.00 s)"),
])
def test_a_wrong_split_is_said(cells, keys, message):
    found = _errors(_comp(_clip(cells, **keys)))
    if message is None:
        assert not found, found
    else:
        assert any(message in m for m in found), found


def test_a_split_refuses_a_media_clips_keys_and_an_overlay_split_the_base_ones():
    clip = _clip(["p.mp4"] * 2)
    clip.update({"in": 2, "transform": {"scale": 2}})
    assert any("in, transform do not apply to a split" in m for m in _errors(_comp(clip)))
    clip = _clip(["p.mp4"] * 2)
    clip["transition_in"] = {"type": "fade", "duration": 0.5}
    assert any("on an overlay track a split takes no transition_in" in m
               for m in _errors(_comp(clip, on="overlay")))
    assert any("audio-track clips need a media 'src'" in i["message"]
               for i in comp_mod.validate({**_comp(_clip(["p.mp4"] * 2)), "tracks": [
                   {"kind": "video", "clips": [{"src": "p.mp4"}]},
                   {"kind": "audio", "clips": [{**_clip(["p.mp4"] * 2), "start": 0}]}]}, media_info=MEDIA))


def test_a_cell_too_small_or_a_clip_cropped_hard_is_warned_with_its_fix():
    warned = _errors(_comp(_clip(["l.mp4"] * 6, layout="side_by_side")), "warning")
    assert any("cell 0 shows 5% of its landscape clip in a tall 176x1920 cell: put it in a cell of its "
               "shape, give it fit: contain, or leave layout out" in m for m in warned), warned
    small = _clip([{"src": "p.mp4", "box": [0, 0, 1080, 1800]}, {"src": "s.mp4", "box": [40, 1810, 100, 100]}],
                  layout="boxes")
    warned = _errors(_comp(small), "warning")
    assert any("cell 1 is 100x100 pixels: too small to read on a phone" in m for m in warned), warned
    assert not _errors(_comp(_clip(["l.mp4", "p.mp4", "p.mp4", "l.mp4"], layout="band_pair_band")), "warning")


def test_a_good_split_passes_on_either_track_and_names_its_files():
    for on in ("base", "overlay"):
        comp = _comp(_clip(["p.mp4", {"src": "l.mp4", "in": 2, "speed": 0.5, "focus": [0.4, 0.3],
                                      "color": {"lut": "filmic"}}, {"image": "s.mp4"}],
                           arrive={"type": "slide", "stagger": 4, "from": "auto"},
                           leave={"type": "fade", "stagger": 2, "order": [2, 0, 1]},
                           border={"width": 6, "color": "white"}, radius=24, sound=0), on=on)
        assert not _errors(comp), _errors(comp)
    assert {"p.mp4", "l.mp4", "s.mp4"} <= set(comp_mod.media_paths(comp))


# ---------------------------------------------------------------------------
# The graph
# ---------------------------------------------------------------------------


def _graph(comp, **kw):
    return compile_render(comp, MEDIA, mode="final", streams=kw.pop("streams", "v"), **kw)


def test_a_base_split_is_a_fill_with_each_cell_its_own_seeked_input_cropped_and_padded():
    comp = _comp(_clip(["p.mp4", {"src": "l.mp4", "in": 3}, "p.mp4", "l.mp4"], layout="band_pair_band",
                       gap=0, border={"width": 4, "color": "#00ff00"},
                       arrive={"type": "flash", "stagger": 5}))
    comp["tracks"][0]["clips"].insert(0, {"src": "p.mp4", "in": 0, "out": 2})
    plan = _graph(comp)
    paths = [p for _, p in plan.inputs]
    assert paths.count("p.mp4") == 3 and paths.count("l.mp4") == 2
    assert ["-ss", "2"] == [o for o in plan.inputs[paths.index("l.mp4")][0] if o in ("-ss", "2")]
    assert "color=c=0x0f1115:s=1080x1920" in plan.graph
    assert "crop=1080:604:0:658,scale=1072:600:flags=lanczos,setsar=1" in plan.graph
    assert "pad=1080:608:4:4:color=0x00ff00" in plan.graph
    assert plan.graph.count("eq=brightness=0.9:enable='lt(t,0.05)'") == 4
    # The timeline's one overlay rule (compiler.overlay_window): the cell's
    # stream a quarter frame early in microseconds, its window half a frame
    # either side of its frames.
    assert "setpts=PTS+491666" in plan.graph and "enable='between(t,0.483333,2.983333)'" in plan.graph
    assert "concat=n=2" in plan.graph


def test_an_overlay_split_lays_its_cells_on_the_timeline_from_its_start():
    plan = _graph(_comp(_clip(["p.mp4", "q.mp4"], layout="double_box", gap=0,
                              arrive={"type": "slide", "stagger": 6, "from": "left"}), on="overlay"))
    assert ("enable='between(t,0.983333,3.983333)'" in plan.graph
            and "enable='between(t,1.183333,3.983333)'" in plan.graph)
    assert "setpts=PTS+991666" in plan.graph and "setpts=PTS+1191666" in plan.graph
    assert "x='(W-w)/2+(" in plan.graph
    assert "color=c=" not in plan.graph


@pytest.mark.parametrize(("last", "edges"), [
    ({"transition_in": {"type": "fade", "duration": 0.5}}, ("afade=t=in:d=0.006",)),
    ({}, ("afade=t=in:d=0.006", "afade=t=out:st=1.994:d=0.006")),
])
def test_a_base_splits_sound_lasts_its_whole_frames_and_fades_at_a_hard_cut(last, edges):
    """As any base clip's sound (the whole-frame rule): 2.01 s at 30 fps is
    60 frames, so 96000 samples, and a cut on either side fades it 6 ms. A
    crossfade does not."""
    comp = _comp(_clip(["p.mp4", "l.mp4"], arrive={"type": "none", "stagger": 15}, sound=1, duration=2.01))
    comp["tracks"][0]["clips"].insert(0, {"src": "p.mp4", "in": 0, "out": 1})
    comp["tracks"][0]["clips"].append({"src": "p.mp4", "in": 0, "out": 1.2, **last})
    g = _graph(comp, streams="av").graph
    chain = next(c for c in g.split(";\n") if "whole_len=96000" in c)
    # The delay in samples (0.5 s at 48 kHz), not whole milliseconds.
    assert "atrim=end_sample=96000" in chain and "adelay=24000S" in chain
    assert tuple(f for f in ("afade=t=in:d=0.006", "afade=t=out:st=1.994:d=0.006") if f in chain) == edges
    assert "afade=t=out" not in chain or "afade=t=out:st=1.994" in chain


def test_a_base_splits_sound_keys_pass_the_validation_and_reach_its_chosen_cell():
    """Gain keys and an audio chain on a base split move its chosen cell's
    sound (edit.split.audio): the validation takes both, as it does not on a
    fill."""
    clip = {**_clip(["p.mp4", "l.mp4"], sound=1), "gain_keyframes": [{"t": 0, "gain_db": -6}],
            "audio": {"compress": True}}
    issues = comp_mod.validate(_comp(clip), media_info=MEDIA)
    assert [i["message"] for i in issues if i["level"] == "error"] == []
    chain = next(c for c in _graph(_comp(clip), streams="av").graph.split(";\n") if "acompressor" in c)
    assert "volume=" in chain and "atrim=end_sample=144000" in chain


def test_the_memory_estimate_counts_every_cell_as_an_overlay(monkeypatch):
    monkeypatch.setattr(windows, "X264_PLANES", 0)     # the encoder has its own test
    comp = _comp(_clip(["p.mp4"] * 6, layout="grid"))
    plain = comp_mod.new_composition({**TALL, "fps": 30})
    plain["tracks"][0]["clips"] = [{"fill": "black", "duration": 3}]
    one = windows.estimate_window_bytes(_comp(_clip(["p.mp4"] * 2, layout="grid")), MEDIA, 0, 3)
    six = windows.estimate_window_bytes(comp, MEDIA, 0, 3)
    none = windows.estimate_window_bytes(plain, MEDIA, 0, 3)
    assert none < one < six
    # Each cell opens its own input (its seek), as the compiler does.
    cell = (3 * 30 * 1080 * 1920 * 4
            + (windows.DECODER_FRAMES_PER_THREAD * windows.render_threads() + windows.SCALED_FRAMES
               + windows.INPUT_FRAMES + windows.CHAIN_FRAMES) * 1080 * 1920 * 1.5)
    assert six - none == pytest.approx(6 * cell, rel=1e-6)
    assert len(split.as_overlays(comp, MEDIA)) == 6


def test_the_memory_estimate_counts_a_base_splits_cells_where_the_split_plays(monkeypatch):
    monkeypatch.setattr(windows, "X264_PLANES", 0)
    """A clip before the split: a window that holds only the split counts its
    two cells, one that holds only the clip counts none."""
    def comp_with(second):
        comp = _comp(second)
        comp["tracks"][0]["clips"].insert(0, {"src": "l.mp4", "in": 0, "out": 2})
        return comp
    cells = comp_with(_clip(["p.mp4"] * 2, layout="grid"))
    filled = comp_with({"fill": "black", "duration": 3})
    assert [c["start"] for c in split.as_overlays(cells, MEDIA)] == [2.0, 2.0]
    assert windows.estimate_window_bytes(cells, MEDIA, 0, 2) == pytest.approx(
        windows.estimate_window_bytes(filled, MEDIA, 0, 2))
    # Each cell opens its own input (its seek), as the compiler does.
    cell = (3 * 30 * 1080 * 1920 * 4
            + (windows.DECODER_FRAMES_PER_THREAD * windows.render_threads() + windows.SCALED_FRAMES
               + windows.INPUT_FRAMES + windows.CHAIN_FRAMES) * 1080 * 1920 * 1.5)
    assert windows.estimate_window_bytes(cells, MEDIA, 2, 5) - windows.estimate_window_bytes(
        filled, MEDIA, 2, 5) == pytest.approx(2 * cell, rel=1e-6)


def test_an_overlay_split_puts_its_chosen_sound_on_an_audio_track():
    comp = _comp({**_clip(["p.mp4", {"src": "l.mp4", "in": 2}], arrive={"type": "none", "stagger": 15},
                          sound=1), "gain_db": -6}, on="overlay")
    asyncio.run(split.resolve(comp, same_path, []))
    audio = [t for t in comp["tracks"] if t["kind"] == "audio"]
    assert audio and audio[0]["clips"] == [{"src": "l.mp4", "in": 2.0, "out": 4.5, "speed": 1.0,
                                            "start": 1.5, "fade_in": 0.006, "fade_out": 0.006,
                                            "gain_db": -6}]


def test_left_out_colours_come_from_the_brand_and_a_named_brand_that_fails_is_an_error(tmp_path):
    brand = tmp_path / "brand.json"
    brand.write_text(json.dumps({"colors": {"background": "#112233", "accent": "#abcdef"}}))
    comp = _comp(_clip(["p.mp4"] * 2, brand=str(brand), border=6))
    problems = []
    asyncio.run(split.resolve(comp, same_path, problems))
    got = comp["tracks"][0]["clips"][0]["split"]
    assert not problems and got["background"] == "#112233" and got["border"] == {"width": 6.0, "color": "#abcdef"}
    comp = _comp(_clip(["p.mp4"] * 2, brand=str(tmp_path / "none.json")))
    asyncio.run(split.resolve(comp, same_path, problems))
    assert problems and problems[0]["level"] == "error"
    comp = _comp(_clip(["p.mp4"] * 2, border="thick"))
    asyncio.run(split.resolve(comp, same_path, []))
    assert any("border is a width in pixels" in m for m in _errors(comp))


def test_a_cut_face_is_found_through_the_crop_and_named_with_the_focus_that_keeps_it(monkeypatch):
    import numpy as np

    import colormatch
    import reframe

    assert split.cut_faces([(500, 100, 200, 200)], [1080, 608, 0, 656], (1080, 1920)) == []
    assert split.missed_face([(500, 100, 200, 200), (10, 10, 50, 50)], [1080, 608, 0, 656],
                             (1080, 1920)) == (600 / 1080, 200 / 1920)
    assert split.missed_face([(400, 700, 200, 200)], [1080, 608, 0, 656], (1080, 1920)) is None
    cut = split.cut_faces([(400, 600, 200, 200)], [1080, 608, 0, 656], (1080, 1920))
    assert cut == [(500 / 1080, 700 / 1920, 0.28)]

    async def grab(path, times):
        return [np.zeros((854, 480, 3), np.uint8)]
    monkeypatch.setattr(colormatch, "_grab_frames", grab)
    monkeypatch.setattr(reframe, "detect_face_boxes_bgr", lambda frame: [(400 / 2.25, 600 / 2.25,
                                                                          200 / 2.25, 200 / 2.25)])
    split._FACES.clear()
    comp = _comp(_clip(["l.mp4", "p.mp4", "q.mp4", "l.mp4"], layout="band_pair_band", gap=0))
    comp["tracks"][0]["clips"][0]["split"]["cells"][0] = {"src": "p.mp4"}
    found = asyncio.run(split.face_issues(comp, MEDIA))
    assert [f["where"] for f in found] == ["tracks[0].clips[0].split.cells[0]",
                                           "tracks[0].clips[0].split.cells[3]"][:len(found)]
    assert "cell 0 cuts a face (28% of it outside the cell): focus [0.46, 0.36] keeps it in" == found[0]["message"]
    split._FACES.clear()


# ---------------------------------------------------------------------------
# Renders
# ---------------------------------------------------------------------------

COLOURS = {"red": (255, 0, 0), "lime": (0, 255, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0)}


def _ff(*args):
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=120)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    """Solid clips with a tone each: two tall, two wide, one wide stored
    turned (it shows tall)."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not available")
    folder = tmp_path_factory.mktemp("split-clips")
    out = {}
    for name, size, hz in (("red", "180x320", 300), ("lime", "180x320", 500), ("blue", "320x180", 700),
                           ("yellow", "320x180", 900)):
        path = folder / f"{name}.mp4"
        _ff("-f", "lavfi", "-i", f"color=c={name}:s={size}:r=30:d=6", "-f", "lavfi", "-i",
            f"sine=f={hz}:d=6:sample_rate=48000", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path))
        out[name] = str(path)
    stored = folder / "stored.mp4"
    _ff("-f", "lavfi", "-i", "color=c=red:s=320x180:r=30:d=4", "-vf",
        "drawbox=x=0:y=0:w=160:h=180:color=blue:t=fill", "-pix_fmt", "yuv420p", str(stored))
    _ff("-display_rotation", "-90", "-i", str(stored), "-c", "copy", str(folder / "turned.mp4"))
    out["turned"] = str(folder / "turned.mp4")
    return out


def _render(tmp_path, comp, name="out.mp4", mode="preview"):
    path = tmp_path / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / name
    asyncio.run(renderer.render_composition(str(path), same_path, mode=mode, output_path=str(out)))
    return out


def _frame(path, n):
    from PIL import Image

    from fftools import FFMPEG
    png = Path(str(path) + f".{n}.png")
    # Read as the render tags it, BT.709 limited (a conversion left to
    # ffmpeg reads it as BT.601).
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path), "-vf",
                    f"select=eq(n\\,{n}),scale=in_color_matrix=bt709:in_range=tv,format=rgb24", "-frames:v", "1",
                    str(png)], check=True, timeout=60)
    return Image.open(png).convert("RGB")


def _near(px, rgb, tol=40):
    return all(abs(a - b) <= tol for a, b in zip(px, rgb))


def _frames(path) -> int:
    from fftools import FFPROBE
    return int(subprocess.run([FFPROBE, "-v", "error", "-count_frames", "-show_entries", "stream=nb_read_frames",
                               "-select_streams", "v", "-of", "csv=p=0", str(path)],
                              capture_output=True, text=True, check=True, timeout=60).stdout.split()[0])


@needs_ffmpeg
def test_a_base_split_between_two_shots_shows_each_cell_from_its_stagger_on_its_background(tmp_path, clips):
    project = {"width": 180, "height": 320, "fps": 30}
    comp = comp_mod.new_composition(project)
    cells = [clips["blue"], clips["red"], clips["lime"], clips["yellow"]]
    comp["tracks"][0]["clips"] = [
        {"src": clips["red"], "in": 0, "out": 1},
        _clip(cells, layout="band_pair_band", gap=4, background="#000080",
              border={"width": 2, "color": "#ffffff"}, arrive={"type": "none", "stagger": 5}, duration=2),
        {"src": clips["lime"], "in": 0, "out": 1},
    ]
    out = _render(tmp_path, comp)
    assert _frames(out) == 120
    pl = split.plan(comp["tracks"][0]["clips"][1], {c: {"width": 320 if c in (clips["blue"], clips["yellow"])
                                                         else 180, "height": 180 if c in (clips["blue"], clips["yellow"])
                                                         else 320} for c in cells}, 180, 320, 30)
    want = ["blue", "red", "lime", "yellow"]
    for k, cell in enumerate(pl["cells"]):
        x, y, w, h = cell["inner"]
        first = 30 + 5 * k
        assert _near(_frame(out, first).getpixel((x + w // 2, y + h // 2)), COLOURS[want[k]]), k
        if k:
            assert _near(_frame(out, first - 1).getpixel((x + w // 2, y + h // 2)), (0, 0, 128)), k
    frame = _frame(out, 59)
    x, y, w, h = pl["cells"][0]["box"]
    assert _near(frame.getpixel((x + w // 2, y)), (255, 255, 255), 50)
    assert _near(frame.getpixel((x + w // 2, y + h + 1)), (0, 0, 128))
    assert _near(_frame(out, 29).getpixel((90, 160)), COLOURS["red"])
    assert _near(_frame(out, 90).getpixel((90, 160)), COLOURS["lime"])


def _yuv(path, n, xy, size=(180, 320)):
    """The raw Y, U and V of a pixel of frame ``n``."""
    from fftools import FFMPEG
    w, h = size
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-vf", f"select=eq(n\\,{n})", "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"], capture_output=True, check=True,
                         timeout=60).stdout
    x, y = xy
    return (raw[y * w + x], raw[w * h + (y // 2) * (w // 2) + x // 2],
            raw[w * h + w * h // 4 + (y // 2) * (w // 2) + x // 2])


@needs_ffmpeg
def test_a_cell_keeps_the_colours_its_clip_has_on_the_base_track(tmp_path, clips):
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": clips["lime"], "in": 0, "out": 1},
                                  _clip([clips["lime"], clips["red"]], layout="grid", gap=0,
                                        background="#000000", duration=1)]
    out = _render(tmp_path, comp)
    base, cell = _yuv(out, 10, (90, 160)), _yuv(out, 40, (90, 80))
    assert all(abs(a - b) <= 2 for a, b in zip(base, cell)), (base, cell)
    assert abs(base[0] - 172) <= 2, base


@pytest.mark.parametrize(("on", "blend"), [("base", "format=yuv444"), ("overlay", "format=yuv444")])
def test_a_cell_keeps_the_colours_by_blending_in_the_timelines_yuv(on, blend):
    """ffmpeg 7.1's own format choice sends the frame through RGB by BT.601
    (pure green 172 came back 144): every cell names its blend, 4:4:4 on the
    split's own fill as over the timeline's footage (4:2:0 rounded a cell's
    place down to even pixels)."""
    graph = _graph(_comp(_clip(["p.mp4", "l.mp4"], layout="grid"), on=on)).graph
    cells = [c for c in graph.split(";\n") if "overlay=" in c and "enable=" in c]
    assert len(cells) == 2 and all(f"eof_action=pass:{blend}[" in c for c in cells), cells
    assert "format=auto" not in graph


@needs_ffmpeg
def test_a_base_split_puts_its_cells_on_the_pixels_an_overlay_split_does(tmp_path, clips):
    """A grid with an odd gap: on the base track and as an overlay over
    black, each cell's edges land on the same columns and rows (blended at
    4:2:0, a cell at an odd place moves by a pixel)."""
    import numpy as np
    edges = {}
    for on in ("base", "overlay"):
        comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
        split = _clip([clips["blue"], clips["blue"]], layout="grid", gap=7, background="#000000",
                      duration=1)
        if on == "base":
            comp["tracks"][0]["clips"] = [split]
        else:
            comp["tracks"][0]["clips"] = [{"fill": "#000000", "duration": 1}]
            comp["tracks"].append({"kind": "overlay", "clips": [{**split, "start": 0}]})
        frame = np.asarray(_frame(_render(tmp_path, comp, f"{on}.mp4", mode="final"), 10)).astype(int)
        blue = frame[:, :, 2] > 128
        edges[on] = (np.flatnonzero(blue.any(axis=1)).tolist(), np.flatnonzero(blue.any(axis=0)).tolist())
    assert edges["base"] == edges["overlay"]


@needs_ffmpeg
def test_a_flash_brightens_each_cell_as_it_arrives_and_settles(tmp_path, clips):
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [_clip([clips["blue"], clips["blue"]], layout="grid", gap=0,
                                        arrive={"type": "flash", "stagger": 6}, duration=1)]
    out = _render(tmp_path, comp)
    lum = [sum(_frame(out, n).getpixel((90, 240))) for n in (6, 7, 8, 9, 10)]
    assert lum[0] > lum[2] > lum[4] and _near(_frame(out, 10).getpixel((90, 240)), COLOURS["blue"])


@needs_ffmpeg
def test_the_split_plays_the_chosen_cells_sound_from_its_arrival(tmp_path, clips):
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [_clip([clips["red"], clips["lime"]], layout="grid", gap=0,
                                        arrive={"type": "none", "stagger": 15}, sound=1, duration=2)]
    out = _render(tmp_path, comp)
    assert _tone(out, 0.1, 0.4) is None
    assert _tone(out, 0.7, 1.8) == pytest.approx(500, abs=15)


def _tone(path, start, end):
    """The loudest frequency of the stretch, or None when it is silent."""
    import numpy as np

    from fftools import FFMPEG
    raw = subprocess.run([FFMPEG, "-v", "error", "-ss", str(start), "-t", str(end - start), "-i", str(path),
                          "-ac", "1", "-ar", "48000", "-f", "f32le", "-"], capture_output=True, check=True,
                         timeout=60).stdout
    samples = np.frombuffer(raw, np.float32)
    if not len(samples) or np.abs(samples).max() < 0.01:
        return None
    spectrum = np.abs(np.fft.rfft(samples))
    return float(np.fft.rfftfreq(len(samples), 1 / 48000)[spectrum.argmax()])


@needs_ffmpeg
def test_an_overlay_split_shows_the_footage_in_its_gaps_and_slides_in_eased(tmp_path, clips):
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": clips["yellow"], "in": 0, "out": 3}]
    comp["tracks"].append({"kind": "overlay", "clips": [{
        **_clip([clips["red"], clips["lime"]], layout="double_box", gap=10,
                arrive={"type": "slide", "duration": 0.3, "from": "left", "stagger": 15},
                duration=1.5), "start": 1.0}]})
    out = _render(tmp_path, comp)
    assert _near(_frame(out, 45).getpixel((45, 160)), COLOURS["red"])
    assert _near(_frame(out, 45).getpixel((90, 160)), COLOURS["yellow"])
    assert _near(_frame(out, 45).getpixel((90, 20)), COLOURS["yellow"])
    pl = split.plan(comp["tracks"][1]["clips"][0], {clips["red"]: {"width": 180, "height": 320},
                                                    clips["lime"]: {"width": 180, "height": 320}}, 180, 320, 30)
    x, y, w, h = pl["cells"][0]["box"]
    frame = _frame(out, 31)
    lit = [px for px in range(180) if _near(frame.getpixel((px, y + h // 2)), COLOURS["red"])]
    eased = 1 - (1 - 1 / 9) ** 3
    assert lit and abs(max(lit) - round(-w - 2 + (x + w + 2) * eased + w - 1)) <= 2


@needs_ffmpeg
def test_a_turned_phone_clip_shows_upright_in_its_cell(tmp_path, clips):
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [_clip([clips["turned"], clips["lime"]], layout="side_by_side", gap=0,
                                        duration=1)]
    out = _render(tmp_path, comp)
    frame = _frame(out, 15)
    assert _near(frame.getpixel((45, 20)), COLOURS["blue"]) != _near(frame.getpixel((45, 300)), COLOURS["blue"])


@needs_ffmpeg
@needs_71
def test_round_corners_and_a_ring_draw_over_the_cell_and_a_transition_takes_the_whole_split(tmp_path, clips):
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [
        {"src": clips["yellow"], "in": 0, "out": 1},
        {**_clip([clips["red"], clips["blue"]], layout="grid", gap=0, radius=30, background="#000000",
                 border={"width": 6, "color": "#ffffff"}, duration=2),
         "transition_in": {"type": "fade", "duration": 0.5}}]
    out = _render(tmp_path, comp)
    assert _frames(out) == 75
    frame = _frame(out, 60)
    assert _near(frame.getpixel((1, 1)), (0, 0, 0)) and _near(frame.getpixel((90, 3)), (255, 255, 255), 60)
    assert _near(frame.getpixel((90, 80)), COLOURS["red"])
    middle = _frame(out, 22).getpixel((90, 80))
    assert not _near(middle, COLOURS["red"]) and not _near(middle, COLOURS["yellow"])


def test_the_timeline_names_a_splits_layout_and_says_when_it_was_chosen():
    import project

    comp = _comp(_clip(["l.mp4", "p.mp4", "p.mp4", "l.mp4"]))
    comp["tracks"][0]["clips"].append(_clip(["p.mp4"] * 2, layout="grid"))
    comp["tracks"][0]["clips"].append(_clip(["p.mp4", "q.mp4", "p.mp4"]))
    report = project._timeline_report(comp, MEDIA)
    assert "[0] split: band_pair_band of 4, chosen for the clips" in report
    assert "[2] split: grid of 3, chosen for the clips, a box left empty for a title" in report
    assert "[1] split: grid of 2 " in report


@needs_ffmpeg
def test_a_transition_into_and_out_of_a_split_blends_the_whole_split(tmp_path, clips):
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [
        {"src": clips["yellow"], "in": 0, "out": 1},
        {**_clip([clips["red"], clips["blue"]], layout="grid", gap=0, duration=2),
         "transition_in": {"type": "fade", "duration": 0.5}},
        {"src": clips["lime"], "in": 0, "out": 1, "transition_in": {"type": "fadeblack", "duration": 0.5}}]
    out = _render(tmp_path, comp)
    assert _frames(out) == 90
    into, out_of = _frame(out, 22), _frame(out, 66)
    for frame in (into, out_of):
        top, bottom = frame.getpixel((90, 80)), frame.getpixel((90, 240))
        assert not _near(top, COLOURS["red"]) and not _near(bottom, COLOURS["blue"]), (top, bottom)
    assert _near(_frame(out, 40).getpixel((90, 80)), COLOURS["red"])
    assert _near(_frame(out, 40).getpixel((90, 240)), COLOURS["blue"])


@pytest.mark.parametrize("on", ["base", "overlay"])
def test_the_project_look_grades_every_cell_and_passes_the_split_background_by(on):
    """The project's look goes on footage: each cell of a
    split takes it, on the base track or over footage; the split's own fill
    does not. Over footage the cells blend in the timeline's 4:4:4."""
    comp = _comp(_clip(["p.mp4", "q.mp4"], layout="side_by_side", background="#123456"), on=on)
    comp["project"]["color"] = {"lut": "filmic"}
    g = _graph(comp, luts={"filmic": "/tmp/l/lut0.cube"}).graph
    chains = g.split(";\n")
    cells = [c for c in chains if "lut3d=file='/tmp/l/lut0.cube'" in c and "crop=" in c]
    assert len(cells) == 2, g
    if on == "base":
        fill = next(c for c in chains if "color=c=0x123456" in c)
        assert "lut3d" not in fill
    else:
        blends = [c for c in chains if "overlay=" in c and c.endswith(("]",)) and "[sp" in c]
        assert blends and all("format=yuv444" in c for c in blends)


# ---------------------------------------------------------------------------
# A split between clips: its frames and its sound
# ---------------------------------------------------------------------------


def _sound_of(path):
    import numpy as np

    from fftools import FFMPEG
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                          "-f", "f32le", "-"], capture_output=True, check=True, timeout=60).stdout
    return np.frombuffer(raw, np.float32).astype(float)


@needs_ffmpeg
@pytest.mark.parametrize("mode", ["preview", "final"])
def test_a_split_between_clips_whose_sound_arrives_late_renders(tmp_path, clips, mode):
    """A clip with no sound before the split and a chosen cell arriving 10
    frames in: an asetpts that takes adelay's broken start time makes the
    muxer refuse the file (exit 183, non-monotonic DTS)."""
    quiet = tmp_path / "quiet.mp4"
    _ff("-f", "lavfi", "-i", "color=c=black:s=180x320:r=30:d=2", "-pix_fmt", "yuv420p", str(quiet))
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["audio_master"] = {"gain_db": 0, "loudnorm": mode == "final"}
    comp["tracks"][0]["clips"] = [
        {"src": str(quiet), "in": 0, "out": 1},
        _clip([str(quiet), {"src": clips["red"], "in": 0.37}], layout="grid", duration=2,
              arrive={"type": "fade", "stagger": 10}, sound=1),
        {"src": str(quiet), "in": 0, "out": 1}]
    out = _render(tmp_path, comp, mode=mode)
    assert _frames(out) == 120


@needs_ffmpeg
def test_a_split_keeps_its_last_frame_at_a_join_and_a_range_end(tmp_path, clips):
    """A whip into a split that ends the timeline gives every frame, and a
    range that ends at the split's end gives its 15: left alone, the overlay
    filter ends with the last main frame's time and loses the split's last
    frame."""
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [
        {"src": clips["red"], "in": 0, "out": 1.5, "mute": True},
        {**_clip([clips["lime"], clips["blue"]], layout="grid", duration=2),
         "transition_in": {"type": "whip_left", "duration": 0.3}}]
    out = _render(tmp_path, comp, mode="final")
    total = comp_mod.frames_for(comp_mod.compute_timeline(comp, {})["duration"], 30)
    assert _frames(out) == total == 96
    path = tmp_path / "range.vproj.json"
    comp_mod.save_composition(str(path), comp)
    part = tmp_path / "range.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="preview", output_path=str(part),
                                            time_range=(2.7, 3.2)))
    assert _frames(part) == 15


@needs_ffmpeg
def test_a_cells_sound_fades_in_at_its_arrival_on_its_frame(tmp_path, clips):
    """The chosen cell arrives 40 frames in: its sound starts within a few
    samples of 40/30 s, softly (with no fade it starts with a step of 0.084
    on a 0.125 tone), and an early leave ends it softly too."""
    import numpy as np
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [_clip([clips["red"], clips["lime"]], layout="grid", duration=3,
                                        arrive={"type": "none", "stagger": 40},
                                        leave={"type": "fade", "stagger": 20}, sound=1)]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    sound = _sound_of(_render(tmp_path, comp, mode="final"))
    loud = np.flatnonzero(np.abs(sound) > 0.002)
    assert abs(loud[0] - 64000) < 48
    assert np.abs(sound[64000:64000 + 24]).max() < 0.05


def test_an_overlay_splits_sound_starts_on_its_frames_and_fades():
    comp = _comp({**_clip(["p.mp4", {"src": "l.mp4", "in": 2}], arrive={"type": "none", "stagger": 15},
                          sound=1)}, on="overlay")
    comp["tracks"][1]["clips"][0]["start"] = 1.013
    comp["project"]["fps"] = 30
    asyncio.run(split.resolve(comp, same_path, []))
    sound = [t for t in comp["tracks"] if t["kind"] == "audio"][0]["clips"][0]
    # Frame 30 (1.013 s names it), then the cell's 15 frames of stagger.
    assert sound["start"] == pytest.approx(30 / 30 + 0.5) and sound["fade_in"] == sound["fade_out"] == 0.006


@needs_ffmpeg
def test_a_cells_gain_keys_start_from_their_value_at_its_arrival(tmp_path, clips):
    """Keys on the split's clock at 0.2 s (-10 dB) and 1 s (0 dB), the
    chosen cell arriving at 0.5 s: its sound starts near -6.25 dB against
    its level after 1 s, not -10 (keys clamped to the arrival, or read on
    the cell's own clock)."""
    import numpy as np
    keys = split._keys_from([{"t": 0.2, "gain_db": -10}, {"t": 1.0, "gain_db": 0}], 0.5)
    assert keys == [{"t": 0.0, "gain_db": -6.25}, {"t": 0.5, "gain_db": 0.0}]
    comp = comp_mod.new_composition({"width": 180, "height": 320, "fps": 30})
    comp["tracks"][0]["clips"] = [{**_clip([clips["red"], clips["lime"]], layout="grid", duration=2.5,
                                           arrive={"type": "none", "stagger": 15}, sound=1),
                                   "gain_keyframes": [{"t": 0.2, "gain_db": -10}, {"t": 1.0, "gain_db": 0}]}]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    sound = _sound_of(_render(tmp_path, comp, mode="final"))

    def rms(a, b):
        return float(np.sqrt(np.mean(sound[round(a * 48000):round(b * 48000)] ** 2)))
    # 10 to 20 ms after the arrival: past its 6 ms fade, the envelope near -6.1 dB.
    level = 20 * np.log10(rms(0.51, 0.52) / rms(1.5, 1.7))
    assert -6.8 < level < -5.4, level


def test_a_splits_cells_take_the_correction_as_the_clips_they_open():
    """With the project's correction a base split's cells are marked as the
    base track's footage is, an overlay split's only by their own correct;
    the mark reaches each cell's clip."""
    media = {p: {"duration": 10.0, "has_video": True, "has_audio": True, "width": 1080, "height": 1920,
                 "fps": 30.0} for p in ("p.mp4", "l.mp4")}
    for on, marked in (("base", 2), ("overlay", 1)):
        comp = _comp(_clip(["p.mp4", {"src": "l.mp4", "color": {"correct": True}}], layout="grid"), on=on)
        comp["project"]["fps"] = 30
        comp["project"]["color"] = {"correct": True}
        renderer._mark_correction(comp, media)
        track = comp["tracks"][0 if on == "base" else 1]
        cells = track["clips"][0]["split"]["cells"]
        assert sum("_correct" in c for c in cells) == marked, on
        pl = split.plan(track["clips"][0], media, 1080, 1920, 30)
        opened = split.cell_clips(track["clips"][0], pl, 1080, 1920, 30)
        assert [bool(c.get("_correct")) for c in opened] == ["_correct" in c for c in cells]
