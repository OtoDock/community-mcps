"""Compiler features: keyframes (zoompan / overlay motion),
keying effects, rotation, image masks — and the colour-management chain
order (head tags, conversion point, convert, LUT chain, strength mix, pins)."""

import pytest

import color as color_mod
import composition as comp_mod
import transitions
from compiler import compile_render
from edit.keyframes import piecewise
from fftools import render_threads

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


def test_piecewise_expression_shape():
    expr = piecewise([(0.0, 1.0), (2.0, 1.2)], "T")
    assert expr == "if(lt(T,0),1,if(lt(T,2),1+(1.2-1)*(T-0)/(2),1.2))"
    assert piecewise([(1.0, 5.0)], "T") == "5"


def test_base_keyframes_use_zoompan():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 5,
         "transform": {"keyframes": [
             {"t": 0, "scale": 1.0, "pos": [0, 0]},
             {"t": 5, "scale": 1.2, "pos": [40, -20]},
         ]}},
    ]), MEDIA)
    g = plan.graph
    assert "zoompan=z='" in g
    assert "(on/30)" in g                      # time variable
    assert ":d=1:s=640x360:fps=30" in g
    assert "(iw-iw/zoom)/2-(" in g             # pan offset in x
    # No static zoom path when keyframed.
    assert "crop=640:360:(iw-640)/2" not in g


def test_overlay_pos_keyframes_animate_overlay_xy():
    plan = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"image": "logo.png", "duration": 3, "start": 1,
             "transform": {"keyframes": [
                 {"t": 0, "pos": [-200, 0]},
                 {"t": 3, "pos": [200, 0]},
             ]}},
        ]}]), MEDIA)
    g = plan.graph
    assert "overlay=x='(W-w)/2+(if(lt((t-1)," in g
    assert "y='(H-h)/2+(" in g


def test_overlay_effects_and_rotate():
    plan = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"src": "b.mp4", "in": 0, "out": 2, "start": 1,
             "effects": [{"type": "chromakey", "color": "#00FF00",
                          "similarity": 0.12, "blend": 0.08},
                         {"type": "despill", "channel": "green"}],
             "transform": {"rotate": -8}},
        ]}]), MEDIA)
    g = plan.graph
    assert "chromakey=color=0x00FF00:similarity=0.12:blend=0.08" in g
    assert "despill=type=green" in g
    assert "rotate=a=-8*PI/180:c=black@0:ow='hypot(iw,ih)':oh=ow" in g


def test_overlay_mask_uses_scale2ref_alphamerge():
    plan = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"image": "logo.png", "duration": 2, "start": 0,
             "mask": {"image": "mask.png"}},
        ]}]), MEDIA)
    g = plan.graph
    assert "scale2ref" in g
    assert "alphamerge" in g
    assert "format=gray" in g
    # Mask image becomes its own looped still input.
    assert any(p == "mask.png" for _, p in plan.inputs)


def test_keyframed_zoompan_scales_with_preview_canvas():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 5,
         "transform": {"keyframes": [
             {"t": 0, "pos": [100, 0]}, {"t": 5, "pos": [0, 0]}]}},
    ]), MEDIA, canvas_scale=0.5)
    # pos values halve with the canvas.
    assert "s=320x180" in plan.graph
    assert "50" in plan.graph


def test_stab_transform_sits_between_setpts_and_fps():
    """The renderer injects `_stab` after its detect pre-pass; the compiler
    must place vidstabtransform on SOURCE frames — after the trim/setpts,
    before the fps resample (the .trf indexes frames by order)."""
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0.5, "out": 5.5,
         "_stab": {"trf": "/tmp/r/stab0.trf", "smoothing": 25, "zoom": 0.0}},
    ]), MEDIA)
    g = plan.graph
    # The colour declaration (untagged HD source → 709 defaults) sits right
    # after setpts; the stabilizer follows on the same source frames.
    assert ("setpts=PTS-STARTPTS,"
            "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv,"
            "vidstabtransform=input=/tmp/r/stab0.trf:smoothing=25"
            ":optzoom=1:interpol=bicubic,"
            "unsharp=5:5:0.8:3:3:0.4,"
            "fps=30") in g


def test_stab_on_overlay_chain_and_absent_without_injection():
    plan = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"src": "b.mp4", "in": 0, "out": 2, "start": 1,
             "_stab": {"trf": "/tmp/r/stab1.trf", "smoothing": 15, "zoom": 0.0}},
        ]}]), MEDIA)
    g = plan.graph
    assert "vidstabtransform=input=/tmp/r/stab1.trf" in g
    assert g.count("vidstabtransform") == 1   # base clip untouched

    plain = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6, "stabilize": True}]), MEDIA)
    # `stabilize` alone does nothing in the pure compiler — only the
    # renderer-injected `_stab` (with a staged trf) activates the filter.
    assert "vidstabtransform" not in plain.graph


def test_blend_interp_inserted_only_when_native_frames_run_out():
    media = {
        "slow.mp4": {"duration": 10.0, "has_video": True, "has_audio": True,
                     "fps": 30.0},
        "action60.mp4": {"duration": 10.0, "has_video": True,
                         "has_audio": False, "fps": 60.0},
    }
    plan = compile_render(_comp([
        {"src": "slow.mp4", "in": 0, "out": 2, "speed": 0.25,
         "interpolate": "blend"},
    ]), media)
    assert ("setpts=(PTS-STARTPTS)/0.25,"
            "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv,"
            "minterpolate=fps=30:mi_mode=blend,fps=30") in plan.graph

    # 60 fps at 0.5× covers a 30 fps timeline natively — no synthesis.
    native = compile_render(_comp([
        {"src": "action60.mp4", "in": 0, "out": 2, "speed": 0.5,
         "interpolate": "blend"},
    ]), media)
    assert "minterpolate" not in native.graph


def test_slomo_mezzanine_replaces_trim_speed_and_stab():
    media = dict(MEDIA)
    media["/tmp/cache/mezz-abc.mp4"] = {
        "duration": 8.0, "has_video": True, "has_audio": False, "fps": 30.0}
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 1, "out": 3, "speed": 0.25,
         "interpolate": "flow",
         "_slomo": {"src": "/tmp/cache/mezz-abc.mp4"}},
    ]), media)
    g = plan.graph
    assert any(p == "/tmp/cache/mezz-abc.mp4" for _, p in plan.inputs)
    # Trim/speed/interpolation are baked into the mezzanine (video chain
    # trims nothing — note "]trim", not the audio chain's atrim).
    assert "/0.25" not in g
    assert "minterpolate" not in g
    assert "]trim=start=1" not in g
    # The original source still feeds the AUDIO chain (mezzanine is -an).
    assert any(p == "a.mp4" for _, p in plan.inputs)
    assert "atrim=start=1:end=3" in g
    assert "atempo=0.5,atempo=0.5" in g

    # Flow WITHOUT the renderer pre-pass (no _slomo) must not silently
    # break the pure compiler — it just falls back to duplicate.
    fallback = compile_render(_comp([
        {"src": "a.mp4", "in": 1, "out": 3, "speed": 0.25,
         "interpolate": "flow"},
    ]), MEDIA)
    assert "minterpolate" not in fallback.graph
    assert "setpts=(PTS-STARTPTS)/0.25" in fallback.graph


def test_clip_audio_chain_lands_before_resample_and_fades():
    plan = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6,
          "audio": {"denoise": True, "compress": True}}],
        tracks_extra=[{"kind": "audio", "clips": [
            {"src": "b.mp4", "start": 0, "gain_db": -6, "fade_out": 1,
             "audio": {"eq": {"preset": "music"}}},
        ]}]), {
        "a.mp4": {"duration": 10.0, "has_video": True, "has_audio": True},
        "b.mp4": {"duration": 8.0, "has_video": False, "has_audio": True},
    })
    g = plan.graph
    base_chain = next(c for c in g.split(";\n") if "afftdn" in c)
    assert base_chain.index("afftdn") < base_chain.index("acompressor")
    assert base_chain.index("acompressor") < base_chain.index("aformat")
    # The denoiser's 25 ms delay is cancelled inside the chain: pinned to
    # 48 kHz and padded before it, trimmed after it, before the fades.
    assert base_chain.index("apad=pad_len=1200") < base_chain.index("afftdn")
    assert base_chain.index("acompressor") < base_chain.index("atrim=start_sample=1200")
    track_chain = next(c for c in g.split(";\n") if "bass=" in c)
    # Sweetening processes the raw signal; fades shape the processed one.
    assert track_chain.index("volume=-6dB") < track_chain.index("bass=")
    assert track_chain.index("treble=") < track_chain.index("afade=t=out")


def test_master_chain_precedes_loudnorm_token():
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 4}])
    comp["audio_master"] = {"gain_db": -2, "compress": True, "limiter": True,
                            "loudnorm": True}
    plan = compile_render(comp, MEDIA, mode="final")
    g = plan.graph
    tail = next(c for c in g.split(";\n") if "__LOUDNORM__" in c)
    assert tail.index("volume=-2dB") < tail.index("acompressor")
    assert tail.index("acompressor") < tail.index("alimiter")
    assert tail.index("alimiter") < tail.index("__LOUDNORM__")


def test_match_single_lut_precedes_creative_grade():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4,
         "color": {"match": {"ref": "b.mp4@1.0"}, "saturation": 1.1},
         "_match": {"cube": "/tmp/r/match0.cube"}},
    ]), MEDIA)
    chain = next(c for c in plan.graph.split(";\n") if "lut3d" in c)
    assert "lut3d=file='/tmp/r/match0.cube'" in chain
    # Normalize to the neighbor FIRST, style on top.
    assert chain.index("lut3d") < chain.index("saturation=1.1")


def test_match_ramp_splits_and_blends_two_grades():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 6},
        {"src": "b.mp4", "in": 0, "out": 6,
         "color": {"match": {"ramp_from": "a.mp4@5.9", "ramp_to": "a.mp4@0.1"}},
         "_match": {"a": "/tmp/r/m0a.cube", "b": "/tmp/r/m0b.cube",
                    "duration": 6.0}},
    ]), MEDIA)
    g = plan.graph
    assert "split=2" in g
    assert "lut3d=file='/tmp/r/m0a.cube'" in g
    assert "lut3d=file='/tmp/r/m0b.cube'" in g
    assert "blend=all_expr='A+(B-A)*min(T/6,1)'" in g
    # No xfade: the joins stay hard cuts (concat fold).
    assert "xfade" not in g
    # Without renderer injection the pure compiler ignores match cleanly.
    plain = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4,
         "color": {"match": {"ref": "b.mp4@1.0"}}},
    ]), MEDIA)
    assert "lut3d" not in plain.graph and "split" not in plain.graph


def test_the_correction_runs_after_the_convert_and_before_match_and_look():
    """Head tag, HDR conversion, the clip's own correction, the match, then
    the creative grade (hand grade, looks): each technical step normalizes
    the picture the next one is made for."""
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4,
         "color": {"match": {"ref": "b.mp4@1.0"}, "saturation": 1.1, "lut": "filmic", "correct": True},
         "_correct": {"amount": 1.0, "span": [0, 4], "cube": "/tmp/r/correct0.cube"},
         "_match": {"cube": "/tmp/r/match0.cube"}},
        {"src": "b.mp4", "in": 0, "out": 4,
         "color": {"convert": "hlg->rec709", "correct": True},
         "_correct": {"amount": 1.0, "span": [0, 4], "cube": "/tmp/r/correct1.cube"}},
    ]), MEDIA, luts={"filmic": "/tmp/l/filmic.cube"})
    first = next(c for c in plan.graph.split(";\n") if "correct0" in c)
    order = [first.index(k) for k in ("correct0.cube", "match0.cube", "saturation=1.1", "filmic.cube")]
    assert order == sorted(order)
    second = next(c for c in plan.graph.split(";\n") if "correct1" in c)
    assert second.index("tonemap=") < second.index("correct1.cube")


def test_a_ramped_match_and_an_overlay_take_the_correction_too():
    """The ramp splits the corrected picture; an overlay's correction sits
    before its grade, inside the mix's dry branch too."""
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 6},
        {"src": "b.mp4", "in": 0, "out": 6,
         "color": {"match": {"ramp_from": "a.mp4@5.9", "ramp_to": "a.mp4@0.1"}},
         "_correct": {"amount": 1.0, "span": [0, 6], "cube": "/tmp/r/correct1.cube"},
         "_match": {"a": "/tmp/r/m0a.cube", "b": "/tmp/r/m0b.cube", "duration": 6.0}},
    ], [{"kind": "overlay", "clips": [
        {"src": "a.mp4", "in": 0, "out": 2, "start": 1,
         "color": {"lut": "vivid", "strength": 0.5, "correct": True},
         "_correct": {"amount": 1.0, "span": [0, 2], "cube": "/tmp/r/correct2.cube"}}]}]),
        MEDIA, luts={"vivid": "/tmp/l/vivid.cube"})
    g = plan.graph
    ramp = next(c for c in g.split(";\n") if "correct1" in c)
    assert ramp.rsplit("[", 1)[1].startswith("vpre"), ramp     # before the split
    assert g.index("correct1.cube") < g.index("m0a.cube")
    over = next(c for c in g.split(";\n") if "correct2" in c)
    assert "vivid" not in over and g.index("correct2.cube") < g.index("split=2[ovw")


def test_a_composition_without_the_key_compiles_as_before():
    """No ``_correct``, no step: a 0.6.0 composition's graph has no lut3d
    it did not ask for."""
    plan = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 4, "color": {"saturation": 1.1}}]), MEDIA)
    assert "lut3d" not in plan.graph


def test_finish_filters_on_clip_and_project():
    comp = _comp([
        {"src": "a.mp4", "in": 0, "out": 4, "grain": 0.4,
         "vignette": True, "sharpen": {"amount": 0.8}},
    ])
    comp["project"]["grain"] = {"strength": 0.2}
    comp["project"]["letterbox"] = "2.39"
    plan = compile_render(comp, MEDIA)
    g = plan.graph
    clip_chain = next(c for c in g.split(";\n") if "unsharp=5:5:1.1" in c)
    # Order: sharpen → grain → vignette, after the grade position.
    assert clip_chain.index("unsharp") < clip_chain.index("noise=alls=8")
    assert clip_chain.index("noise") < clip_chain.index("vignette=angle=0.525")
    # Project tail: its own grain + letterbox bars; captions would follow.
    tail = next(c for c in g.split(";\n") if "drawbox" in c)
    assert "noise=alls=4" in tail
    # 640x360 @ 2.39 → bar height (360 − 640/2.39)/2 ≈ 46.
    assert "drawbox=x=0:y=0:w=iw:h=46:color=black:t=fill" in tail
    assert "drawbox=x=0:y=ih-46:w=iw:h=46:color=black:t=fill" in tail


def test_letterbox_noop_when_canvas_already_wide():
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 4}])
    comp["project"]["letterbox"] = 1.7  # 640x360 is already 1.78
    plan = compile_render(comp, MEDIA)
    assert "drawbox" not in plan.graph


def test_preset_transition_keeps_hard_cut_and_styles_both_edges():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4},
        {"src": "b.mp4", "in": 0, "out": 3,
         "transition_in": {"type": "whip_pan", "duration": 0.4}},
    ]), MEDIA)
    g = plan.graph
    # The cut stays a cut: concat fold, no xfade, full duration.
    assert "xfade" not in g
    assert "concat=n=2:v=1:a=0" in g
    assert plan.duration == 7.0
    chains = g.split(";\n")
    out_chain = next(c for c in chains if "trim=start=0:end=4" in c and c.startswith("[0:v]"))
    in_chain = next(c for c in chains if "trim=start=0:end=3" in c)
    # Outgoing tail: the pan and its blur build into the cut (t→4); the
    # incoming head arrives at speed and settles.
    assert "dblur" in out_chain and "between(t,3.8,4)" in out_chain
    assert "dblur" in in_chain and "between(t,-0.016667,0.016667)" in in_chain


def test_whip_left_is_a_strip_join_with_its_own_blur():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4},
        {"src": "b.mp4", "in": 0, "out": 3,
         "transition_in": {"type": "whip_left", "duration": 0.4}},
    ]), MEDIA)
    g = plan.graph
    # The accumulator split at the overlap (3.6 to 4), the incoming piece
    # first in the strip (whip_left: the next shot comes in from the left), a
    # crop sliding over it, one blur a moving frame, reassembled by concat.
    assert "xfade" not in g and "trim=start=3.6:end=4" in g and "trim=end=0.4" in g
    assert "hstack=inputs=2" in g and "crop=w=640:h=360:x='640-640*" in g
    assert g.count("dblur=angle=0") == len(transitions.strip_blur("whip_left", 0.4, 640, 360, 30))
    assert g.count("format=yuv444p") == 2 and "concat=n=3:v=1:a=0,fps=30,settb=AVTB" in g
    assert plan.duration == 6.6                     # overlap shortens
    # No edge blur on either clip's own chain: the move's blur is the join's.
    assert g.count("dblur") == g.count("dblur=angle=0:radius=") and "enable='between(t,3." not in g


def test_overlaps_are_whole_frames_for_the_picture_and_the_sound():
    """At 25 fps a 0.5 s dissolve overlaps 13 frames: the xfade and the
    acrossfade both take 0.52 s, as the timeline placed it."""
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 2},
                  {"src": "a.mp4", "in": 2, "out": 4, "transition_in": {"type": "dissolve"}}])
    comp["project"]["fps"] = 25
    g = compile_render(comp, MEDIA).graph
    assert "xfade=transition=fade:duration=0.52:offset=1.48" in g
    assert "acrossfade=d=0.52:" in g


def test_an_overlapping_presets_styling_covers_its_default_overlap():
    """defocus with no duration overlaps 0.5 s, and its blur steps span all
    of it, not the cut presets' 0.3 s."""
    g = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 3},
                              {"src": "a.mp4", "in": 3, "out": 6, "transition_in": {"type": "defocus"}}]),
                       MEDIA).graph
    assert "between(t,2.916667,3)" in g and "between(t,0,0.083333)" in g


def test_an_overlapping_presets_styling_covers_its_overlaps_frames():
    """defocus of 0.31 s at 25 fps overlaps 8 whole frames, 0.32 s, and its
    blur steps span the 0.32 s the blend runs, not the 0.31 s asked."""
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 3},
                  {"src": "a.mp4", "in": 3, "out": 6, "transition_in": {"type": "defocus", "duration": 0.31}}])
    comp["project"]["fps"] = 25
    g = compile_render(comp, MEDIA).graph
    assert "xfade=transition=fade:duration=0.32:offset=2.68" in g
    assert "between(t,2.68,2.733333)" in g and "between(t,0.266667,0.32)" in g


def test_a_hard_cut_fades_the_sound_a_few_milliseconds_either_side():
    """A plain cut and a cut preset fade each side's sound for DECLICK_S;
    a crossfade does not, nor do the pieces of one speed ramp."""
    from compiler import DECLICK_S
    g = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 2},
        {"src": "a.mp4", "in": 2, "out": 4},
        {"src": "a.mp4", "in": 4, "out": 6, "transition_in": {"type": "whip_pan", "duration": 0.3}},
        {"src": "a.mp4", "in": 6, "out": 8, "transition_in": {"type": "dissolve", "duration": 0.5}},
    ]), MEDIA).graph
    d = f"{DECLICK_S:g}"
    assert g.count(f"afade=t=in:d={d}") == 2 and g.count(f":d={d}") == 4
    assert f"afade=t=out:st={2 - DECLICK_S:g}:d={d}" in g
    ramp = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 3,
                                  "speed_ramp": {"points": [[0, 1], [3, 2]]}}]), MEDIA).graph
    assert f"d={d}" not in ramp


def test_zoom_out_preset_builds_mirror_tile_on_both_clips():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4},
        {"src": "b.mp4", "in": 0, "out": 3,
         "transition_in": {"type": "zoom_out", "duration": 0.4}},
    ]), MEDIA)
    g = plan.graph
    assert plan.duration == 7.0                     # cut preset: no overlap
    assert "xfade" not in g and "concat=n=2:v=1:a=0" in g
    assert g.count("fillborders") == 2              # tile on tail AND head
    assert g.count("pad=1280:720:320:180") == 2     # 2× the 640x360 canvas


def test_luma_wipe_builds_maskedmerge_join_no_edge_fx():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4},
        {"src": "b.mp4", "in": 0, "out": 3,
         "transition_in": {"type": "luma_wipe", "duration": 0.8}},
    ]), MEDIA)
    g = plan.graph
    assert "maskedmerge" in g and "xfade" not in g
    # Accumulator split at the overlap (offset 3.2, end 4.0); the mask
    # taps luma via extractplanes (format=gray would back-propagate its
    # constraint and grayscale the timeline); every segment ends pinned.
    assert "trim=end=3.2" in g
    assert "trim=start=3.2:end=4" in g
    assert "extractplanes=y,geq='clip((p(X,Y)-255*(1-clip(T/0.8,0,1)))" in g
    assert g.count("format=gbrp") == 3
    assert g.count("settb=AVTB,format=yuv420p") == 4   # pinned segments
    assert "concat=n=3:v=1:a=0,fps=30" in g
    assert "dblur" not in g and "rgbashift" not in g
    assert plan.duration == 6.2                     # 4 + 3 − 0.8 overlap


def test_motion_blur_tmix_after_fps():
    plan = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 4, "motion_blur": 0.75},
    ]), MEDIA)
    assert "fps=30,tmix=frames=5" in plan.graph
    none = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 4}]), MEDIA)
    assert "tmix" not in none.graph


def test_preset_on_image_and_fill_clips_compiles():
    plan = compile_render(_comp([
        {"fill": "#101010", "duration": 2},
        {"image": "logo.png", "duration": 2,
         "transition_in": {"type": "flash_cut", "duration": 0.2}},
    ]), MEDIA)
    g = plan.graph
    assert "eq=brightness=-0.9" in g      # head dip-to-black on the image clip
    assert "eq=brightness=-0.35" in g     # pre-cut dip on the fill clip
    assert plan.duration == 4.0


def _base_chain(graph: str, input_idx: int) -> str:
    return next(c for c in graph.split(";\n") if c.startswith(f"[{input_idx}:v]"))


def test_head_tag_defaults_and_probe_driven():
    media = {
        "hd.mp4": {"duration": 5.0, "has_video": True, "has_audio": False,
                   "height": 1080, "color": {}},
        "sd.mp4": {"duration": 5.0, "has_video": True, "has_audio": False,
                   "height": 576, "color": {}},
        "tagged.mp4": {"duration": 5.0, "has_video": True, "has_audio": False,
                       "height": 1080, "color": {
                           "color_space": "bt709", "color_transfer": "bt709",
                           "color_primaries": "bt709", "color_range": "tv"}},
    }
    g = compile_render(_comp([
        {"src": "hd.mp4", "in": 0, "out": 2},
        {"src": "sd.mp4", "in": 0, "out": 2},
        {"src": "tagged.mp4", "in": 0, "out": 2},
    ]), media, streams="v").graph
    hd, sd, tagged = (_base_chain(g, i) for i in range(3))
    assert ("setpts=PTS-STARTPTS,setparams=colorspace=bt709:color_primaries=bt709"
            ":color_trc=bt709:range=tv,fps=30") in hd
    assert ("setparams=colorspace=bt470bg:color_primaries=bt470bg"
            ":color_trc=smpte170m:range=tv,fps=30") in sd
    # A fully tagged source declares nothing at the head — the decoder's
    # tags are the truth; only the end pin remains.
    head = tagged.split("fps=30")[0]
    assert "setparams" not in head
    for chain in (hd, sd, tagged):
        assert chain.rstrip("]0123456789vb[").endswith(
            "format=yuv420p," + color_mod.OUTPUT_PIN + ",setsar=1,settb=AVTB")
        assert "flags=lanczos:out_color_matrix=bt709:out_range=tv,crop=640:360" in chain


def test_explicit_input_and_convert_chain_order():
    luts = {"filmic": "/tmp/l/lut0.cube"}
    g = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 2, "color": {
            "convert": "hlg->rec709", "input": {"range": "pc"},
            "lut": "filmic", "sharpness": 0.5, "clarity": 0.3}},
    ]), MEDIA, luts=luts, streams="v").graph
    chain = _base_chain(g, 0)
    head = ("setparams=colorspace=bt2020nc:color_primaries=bt2020"
            ":color_trc=arib-std-b67:range=pc")
    assert chain.index(head) < chain.index("fps=30")
    order = [chain.index(s) for s in (
        "scale=640:360:force_original_aspect_ratio=increase:flags=lanczos"
        ":out_color_matrix=bt709:out_range=tv",
        "zscale=t=linear:npl=1000",
        "tonemap=tonemap=mobius",
        "lut3d=file='/tmp/l/lut0.cube'",
        "cas=strength=0.3",
        "unsharp=5:5:0.75:5:5:0",
        "format=yuv420p," + color_mod.OUTPUT_PIN + ",setsar=1",
    )]
    assert order == sorted(order), order
    assert "blend=all_mode" not in g   # strength 1 → flat chain


def test_pq_convert_chain_order():
    g = compile_render(_comp([
        {"src": "a.mp4", "in": 0, "out": 2,
         "color": {"convert": "pq->rec709", "exposure": 0.2}},
    ]), MEDIA, streams="v").graph
    chain = _base_chain(g, 0)
    head = ("setparams=colorspace=bt2020nc:color_primaries=bt2020"
            ":color_trc=smpte2084:range=tv")
    assert chain.index(head) < chain.index("fps=30")
    order = [chain.index(s) for s in (
        "out_color_matrix=bt709:out_range=tv",
        "zscale=t=linear:npl=203",
        "tonemap=tonemap=mobius:param=0.5:peak=49.26",
        "zscale=t=bt709:m=bt709:r=tv",
        "exposure=exposure=0.2",
        "format=yuv420p," + color_mod.OUTPUT_PIN,
    )]
    assert order == sorted(order), order
    assert chain.count("exposure=exposure=") == 1   # the preset needs no exposure step


def test_lut_chain_and_strength_mix():
    import re

    luts = {"tech.cube": "/tmp/l/lut0.cube", "filmic#0.6": "/tmp/l/lut1.cube"}
    spec = {"lut": ["tech.cube", {"lut": "filmic", "strength": 0.6}],
            "exposure": 0.5, "strength": 0.5, "sharpness": 0.4}
    g = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 2, "color": spec}]),
                       MEDIA, luts=luts, streams="v").graph
    assert "lut3d=file='/tmp/l/lut0.cube',lut3d=file='/tmp/l/lut1.cube'" in g
    m = re.search(r"\[(vgw\d+)\]\[(vgd\d+)\]blend=all_mode=normal:all_opacity=0.5\[(vgm\d+)\]", g)
    assert m, g
    wet = next(c for c in g.split(";\n") if c.endswith(f"[{m.group(1)}]"))
    dry = next(c for c in g.split(";\n") if c.endswith(f"[{m.group(2)}]"))
    after = next(c for c in g.split(";\n") if c.startswith(f"[{m.group(3)}]"))
    # The creative grade lives on the wet branch only; sharpening and the
    # end pin come after the mix; both branches are pinned to one format.
    assert "exposure=exposure=0.5" in wet and "lut3d" in wet and wet.endswith("format=yuv420p" + wet[wet.rindex("["):])
    assert dry.endswith("format=yuv420p" + dry[dry.rindex("["):]) and "exposure" not in dry
    assert "unsharp=5:5:0.6:5:5:0" in after and color_mod.OUTPUT_PIN in after
    assert "unsharp" not in wet
    # strength 0 → an all-dry mix (still a valid graph), not a skipped grade.
    spec0 = dict(spec, strength=0.0)
    g0 = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 2, "color": spec0}]),
                        MEDIA, luts=luts, streams="v").graph
    assert "blend=all_mode=normal:all_opacity=0" in g0
    with pytest.raises(comp_mod.CompositionError):
        compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 2,
                               "color": {"lut": [{"lut": "filmic", "strength": 0.6}]}}]),
                       MEDIA, luts={"filmic": "/tmp/l/x.cube"}, streams="v")


def test_project_grade_strength_and_sharpness_on_each_footage_clip():
    """The project's look, its strength and its sharpening go on the
    footage clip's own chain, before the clip's pin; the composite's tail
    keeps the pin and the trim, with no grade of its own."""
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 2}])
    comp["project"]["color"] = {"lut": "filmic", "strength": 0.3, "sharpness": 1}
    g = compile_render(comp, MEDIA, luts={"filmic": "/tmp/l/lut0.cube"},
                       streams="v", time_range=(0.5, 1.5)).graph
    assert "blend=all_mode=normal:all_opacity=0.3" in g
    clip = next(c for c in g.split(";\n") if "unsharp=5:5:1.5:5:5:0" in c)
    assert clip.index("unsharp") < clip.index("format=yuv420p," + color_mod.OUTPUT_PIN) < clip.index("settb=AVTB")
    tail = next(c for c in g.split(";\n") if "[vout" in c)
    assert "lut3d" not in tail and "unsharp" not in tail and "blend" not in tail
    assert tail.index(color_mod.OUTPUT_PIN) < tail.index("trim=start_frame=15:end_frame=45")


def _chain_of(g, *marks):
    return next(c for c in g.split(";\n") if all(m in c for m in marks))


def _next_stage(g, chain):
    """The chain that reads ``chain``'s output label."""
    label = chain[chain.rindex("["):]
    return next(c for c in g.split(";\n") if c.startswith(label))


def test_the_project_grade_reaches_footage_and_passes_graphics_by():
    """The project's look grades the base clip and a picture-in-picture,
    never a still, a logo, a fill or a clip the tool made; a clip's own
    ``footage`` turns it either way."""
    media = {**MEDIA, "made.mp4": {"duration": 5.0, "has_video": True, "has_audio": False, "made": True},
             "slide.png": {"pix_fmt": "rgba", "codec": "png"}, "logo.png": {"pix_fmt": "rgba", "codec": "png"},
             "photo.jpg": {"pix_fmt": "yuvj420p", "codec": "mjpeg"}}
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 6},
                  {"fill": "#102030", "duration": 1.0},
                  {"image": "slide.png", "duration": 1.0},
                  {"image": "photo.jpg", "duration": 1.0}],
                 [{"kind": "overlay", "clips": [
                     {"src": "b.mp4", "in": 0, "out": 2, "start": 1},
                     {"image": "logo.png", "duration": 2, "start": 0},
                     {"src": "made.mp4", "in": 0, "out": 2, "start": 2},
                     {"src": "made.mp4", "in": 0, "out": 2, "start": 3, "color": {"footage": True}},
                     {"src": "b.mp4", "in": 0, "out": 2, "start": 4, "color": {"footage": False}}]}])
    comp["project"]["color"] = {"lut": "moody"}
    g = compile_render(comp, media, luts={"moody": "/tmp/l/moody.cube"}, streams="v").graph
    # a.mp4, the photo, the PiP, the made clip asked in.
    assert g.count("lut3d=file='/tmp/l/moody.cube'") == 4
    base = _chain_of(g, "[0:v]")
    assert "moody" in _next_stage(g, base)
    fill = _chain_of(g, "color=c=0x102030")
    label = fill[fill.rindex("["):]
    assert "moody" not in fill and not any(c.startswith(label) and "moody" in c for c in g.split(";\n"))
    graded = [c for c in g.split(";\n") if "moody" in c]
    assert not any("slide.png" in c or "logo.png" in c for c in graded)
    tail = _chain_of(g, "[vout")
    assert "lut3d" not in tail
    # Without a grade on the project, nothing is added anywhere.
    comp["project"]["color"] = {"correct": True}
    assert "lut3d" not in compile_render(comp, media, streams="v").graph


def test_an_overlay_is_blended_in_the_timelines_yuv():
    """Each overlay is converted to YUV 4:4:4 with its alpha through the
    709 matrix at limited range, and the composite blends in YUV 4:4:4: the
    picture under it never goes through RGB, and an overlay keeps its 1 px
    positions."""
    g = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 6}], [{"kind": "overlay", "clips": [
        {"image": "logo.png", "duration": 2, "start": 1},
        {"src": "b.mp4", "in": 0, "out": 2, "start": 2, "transform": {"opacity": 0.5}}]}]), MEDIA).graph
    # Converted first, then moved onto the timeline (the whole-frame rule's shift).
    tail = (f"scale={color_mod.OUTPUT_MATRIX_OPTS}:flags=accurate_rnd+full_chroma_int,format=yuva444p,"
            f"{color_mod.OUTPUT_PIN},tpad=stop=1:stop_mode=clone,settb=AVTB,setpts=PTS+")
    assert g.count(tail) == 2
    assert g.count("overlay=") == 2
    assert g.count("eof_action=pass:format=yuv444") == 2 and "format=auto" not in g
    # The main picture doubles its chroma before the overlays and averages it
    # back after them: an exact round trip.
    assert g.count("scale=flags=neighbor,format=yuv444p") == 1
    assert _chain_of(g, "[vout").count("scale=flags=area,format=yuv420p") == 1
    plain = compile_render(_comp([{"src": "a.mp4", "in": 0, "out": 6}]), MEDIA).graph
    assert "yuv444" not in plain


def test_a_clips_sound_is_read_for_its_whole_frames():
    """0.6 to 2.15 s is 47 frames at 30 fps (1.566667 s): the sound is read
    from the source for those frames, not for the clip's own span, so its
    last half frame is the source's sound and not padded silence."""
    g = compile_render(_comp([{"src": "a.mp4", "in": 0.6, "out": 2.15},
                              {"src": "a.mp4", "in": 3, "out": 4}]), MEDIA).graph
    assert "atrim=start=0.6:end=2.166667," in g and "atrim=start=0.6:end=2.15," not in g
    assert "apad=whole_len=75200,atrim=end_sample=75200" in g


def test_the_project_look_comes_after_a_clips_keys_finishing_and_transition():
    """A clip's colour keys, its vignette and grain and a transition's effect
    come before the project's look, on each footage clip, base track and
    overlay."""
    comp = _comp([{"src": "a.mp4", "in": 0, "out": 3,
                   "color_keys": [{"t": 0, "exposure": 0.5}, {"t": 2, "exposure": 0}],
                   "vignette": 0.5, "grain": 0.3},
                  {"src": "b.mp4", "in": 0, "out": 3, "transition_in": {"type": "flash_cut", "duration": 0.3}}],
                 [{"kind": "overlay", "clips": [
                     {"src": "b.mp4", "in": 0, "out": 2, "start": 0,
                      "color_keys": [{"t": 0, "exposure": 0.5}, {"t": 1, "exposure": 0}]}]}])
    comp["project"]["color"] = {"lut": "faded-retro"}
    g = compile_render(comp, MEDIA, luts={"faded-retro": "/tmp/l/faded.cube"}).graph
    first = _chain_of(g, "[0:v]")
    look = _next_stage(g, first)
    assert "exposure=" in first and "vignette=" in first and "noise=" in first and "faded" not in first
    assert look.index("faded.cube") < look.index("settb=AVTB")
    over = _chain_of(g, "faded.cube", "format=rgba")
    assert over.index("exposure=") < over.index("faded.cube") < over.index("format=rgba")


def test_overlay_strength_uses_gbrap_and_head_tag():
    g = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"src": "b.mp4", "in": 0, "out": 2, "start": 1,
             "color": {"exposure": 0.3, "strength": 0.5, "clarity": 0.2}},
        ]}]), MEDIA, streams="v").graph
    ov = next(c for c in g.split(";\n") if c.startswith("[1:v]"))
    # An untagged overlay source gets the same head tag as a base clip.
    assert ("setpts=PTS-STARTPTS,setparams=colorspace=bt709:color_primaries=bt709"
            ":color_trc=bt709:range=tv,fps=30") in ov
    assert g.count("format=gbrap") == 2
    mixed = next(c for c in g.split(";\n") if "blend=all_mode=normal:all_opacity=0.5" in c)
    out_label = mixed[mixed.rindex("["):]
    after = next(c for c in g.split(";\n") if c.startswith(out_label))
    assert after.index("cas=strength=0.2") < after.index("format=rgba")


def test_fill_and_image_convert_through_709_matrix():
    g = compile_render(_comp([
        {"fill": "#00ff00", "duration": 1.0, "color": {"lut": "filmic"}},
        {"image": "logo.png", "duration": 1.0},
    ]), dict(MEDIA, **{"logo.png": {"duration": 0.0, "has_video": True,
                                    "has_audio": False, "still": True}}),
        luts={"filmic": "/tmp/l/lut0.cube"}, streams="v").graph
    fill = next(c for c in g.split(";\n") if c.startswith("color=c=0x00ff00"))
    assert ("format=gbrp,scale=out_color_matrix=bt709:out_range=tv,"
            "trim=end_frame=30,fps=30,format=yuv420p,lut3d") in fill
    assert color_mod.OUTPUT_PIN in fill
    image = next(c for c in g.split(";\n") if c.startswith("[0:v]"))
    assert "flags=lanczos:out_color_matrix=bt709:out_range=tv" in image
    assert color_mod.OUTPUT_PIN in image


def test_alpha_webm_forces_libvpx_decoder():
    media = dict(MEDIA)
    media["sting.webm"] = {"duration": 3.0, "has_video": True,
                           "has_audio": False, "alpha_codec": "libvpx-vp9"}
    plan = compile_render(_comp(
        [{"src": "a.mp4", "in": 0, "out": 6}],
        tracks_extra=[{"kind": "overlay", "clips": [
            {"src": "sting.webm", "start": 0.5}]}]), media)
    assert (["-threads", str(render_threads()), "-c:v", "libvpx-vp9"], "sting.webm") in plan.inputs
    assert (["-c:v", "libvpx-vp9"], "a.mp4") not in plan.inputs
