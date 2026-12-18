"""transitions.py's filter builders (pure strings), and rendered joins
measured by numbers: what a frame or the sound shows across each join."""

import asyncio
import subprocess

import numpy as np
import pytest

import transitions
from conftest import HAVE_FFMPEG, same_path


def test_is_preset():
    assert transitions.is_preset("whip_pan")
    assert not transitions.is_preset("fade")
    assert not transitions.is_preset(None)


def test_flash_cut_dips_black_by_default_white_on_request():
    head = transitions.head_filters("flash_cut", 0.3, 1920, 1080, 30)
    assert head[0].startswith("eq=brightness=-0.9:enable='lt(t,")
    assert "eq=brightness=-0.45" in head[1]
    tail = transitions.tail_filters("flash_cut", 0.3, 1920, 1080, 30, 5.0)
    assert len(tail) == 1 and "brightness=-0.35" in tail[0] \
        and "gte(t,4.95)" in tail[0]

    white = transitions.head_filters("flash_cut", 0.3, 1920, 1080, 30,
                                     {"flash": "white"})
    assert white[0].startswith("eq=brightness=0.9:")
    punch = transitions.head_filters("zoom_punch", 0.4, 1280, 720, 30)
    assert any("brightness=-0.5" in f for f in punch)


def test_xfade_presets_map_to_cores():
    assert transitions.is_xfade_preset("whip_left")
    assert not transitions.is_xfade_preset("whip_pan")
    # The whips and the slides are strip joins the compiler builds; the
    # memory estimate holds them as two pictures in 4:4:4.
    for name in ("whip_left", "whip_right", "slideleft", "slideright", "slideup", "slidedown"):
        assert transitions.is_strip(name) and transitions.needs_rgb(name)
    assert transitions.needs_rgb("luma_wipe") and transitions.needs_rgb("zoomin")
    assert not transitions.needs_rgb("fade") and not transitions.is_strip("wipeleft")
    # Plain xfade names pass through untouched.
    assert transitions.xfade_option("circleopen", 0.5, 2.0) == \
        "xfade=transition=circleopen:duration=0.5:offset=2"
    # dissolve is a crossfade; ffmpeg's random-pixel dissolve is pixel_dissolve.
    assert transitions.xfade_option("dissolve", 0.5, 2.0) == \
        "xfade=transition=fade:duration=0.5:offset=2"
    assert transitions.xfade_option("pixel_dissolve", 0.5, 2.0) == \
        "xfade=transition=dissolve:duration=0.5:offset=2"
    # The dips are ours: an even custom fade through the colour.
    assert transitions.xfade_option("fadeblack", 0.5, 2.0).startswith(
        "xfade=transition=custom:expr='if(lt((1-P),0.5),A+(if(eq(PLANE,0),16,128)-A)*")
    assert "if(eq(PLANE,0),235,128)" in transitions.xfade_option("fadewhite", 0.5, 2.0)
    # luma_wipe is a structural maskedmerge join — only its mask expr
    # lives here. The bias ramp must guarantee completion at Pr=1.
    geq = transitions.luma_wipe_mask_geq(0.8)
    assert geq.startswith("geq='clip((p(X,Y)-255*(1-clip(T/0.8,0,1)))*6")
    assert "+383*clip(T/0.8,0,1)-128" in geq

    # The whips' move and blur are the join's own; luma_wipe has no edge fx.
    assert transitions.head_filters("whip_left", 0.4, 1920, 1080, 30) == []
    assert transitions.tail_filters("whip_right", 0.4, 1920, 1080, 30, 5.0) == []
    assert transitions.head_filters("luma_wipe", 0.8, 1920, 1080, 30) == []
    assert transitions.tail_filters("luma_wipe", 0.8, 1920, 1080, 30, 5.0) == []


def test_a_strip_moves_on_an_eased_crop():
    """whip_right and slideleft move the content left (strip [A | B], the
    crop from 0 to the width); whip_left and slideright mirror ([B | A], the
    crop from the width to 0); the slides up and down stack."""
    assert transitions.strip_layout("whip_right") == ("hstack", False)
    assert transitions.strip_layout("whip_left") == ("hstack", True)
    assert transitions.strip_layout("slideup") == ("vstack", False)
    assert transitions.strip_layout("slidedown") == ("vstack", True)
    ease = "if(lt(clip(t/0.4,0,1),0.5),4*pow(clip(t/0.4,0,1),3),1-pow(2-2*clip(t/0.4,0,1),3)/2)"
    assert transitions.strip_crop("whip_right", 0.4, 1920, 1080) == f"crop=w=1920:h=1080:x='1920*{ease}':y=0"
    assert transitions.strip_crop("slideright", 0.4, 1920, 1080) == \
        f"crop=w=1920:h=1080:x='1920-1920*{ease}':y=0"
    assert transitions.strip_crop("slidedown", 0.4, 1080, 1920) == \
        f"crop=w=1080:h=1920:x=0:y='1920-1920*{ease}'"
    # In-out cubic: at rest at both ends, three times the mean speed mid-move.
    assert [transitions.strip_ease(q) for q in (0, 0.25, 0.5, 0.75, 1)] == [0, 0.0625, 0.5, 0.9375, 1]


def test_a_strips_blur_is_as_long_as_its_travel():
    """One blur a frame, centred on it: none at rest, the longest mid-move,
    a whip's twice a slide's; vertical for the slides up and down."""
    whip = transitions.strip_blur("whip_right", 0.5, 1920, 1080, 30)
    radii = [float(f.split("radius=")[1].split(":")[0]) for f in whip]
    assert radii == radii[::-1] and max(radii) == radii[len(radii) // 2]
    # Frame 7 of 15 travels 1920·(e(7.5/15) - e(6.5/15)) px; a radius of 0.245 a pixel.
    travel = 1920 * (transitions.strip_ease(7.5 / 15) - transitions.strip_ease(6.5 / 15))
    assert max(radii) == pytest.approx(0.245 * travel, abs=0.25)
    assert "between(t,0.216667,0.25)" in whip[radii.index(max(radii))]
    assert all("angle=0:" in f for f in whip) and len(whip) < 15
    slide = transitions.strip_blur("slideleft", 0.5, 1920, 1080, 30)
    assert max(float(f.split("radius=")[1].split(":")[0]) for f in slide) == pytest.approx(max(radii) / 2, abs=0.5)
    assert all("angle=90:" in f for f in transitions.strip_blur("slideup", 0.5, 1920, 1080, 30))


def test_whip_pan_moves_through_mirrored_surroundings():
    """Around the cut the picture travels half its width on each side, the
    content moving left: leaving from rest (q²), arriving at the same speed
    and slowing to rest (1-(1-q)²). The blur grows with the speed, one a
    frame on the clip's own frames."""
    tail = transitions.tail_filters("whip_pan", 0.4, 1920, 1080, 30, 4.0)
    assert tail[:2] == ["pad=3840:1080:960:0:color=black",
                        "fillborders=left=960:right=960:mode=mirror:enable='between(t,3.8,4)'"]
    assert tail[2] == ("crop=1920:1080:x='if(between(t,3.8,4),960+960*clip((t-3.8)/0.2,0,1)"
                       "*clip((t-3.8)/0.2,0,1),960)':y=0")
    radii = [float(f.split("radius=")[1].split(":")[0]) for f in tail[3:]]
    assert radii == sorted(radii) and radii[-1] == pytest.approx(0.245 * 2 * 960 / 0.2 / 30, abs=0.25)
    head = transitions.head_filters("whip_pan", 0.4, 1920, 1080, 30)
    assert "960-960*(1-clip((t-0)/0.2,0,1))*(1-clip((t-0)/0.2,0,1))" in head[2]
    first = [float(f.split("radius=")[1].split(":")[0]) for f in head[3:]]
    assert first == sorted(first, reverse=True) and first[0] == radii[-1]
    assert "between(t,-0.016667,0.016667)" in head[3]


def test_zoom_punch_uses_zoompan_with_flash():
    head = transitions.head_filters("zoom_punch", 0.4, 1280, 720, 30)
    assert head[0].startswith("zoompan=z='if(lt((on/30),0.2),1+0.25*")
    assert ":s=1280x720" in head[0]
    assert head[1].startswith("eq=brightness=-0.5")
    tail = transitions.tail_filters("zoom_punch", 0.4, 1280, 720, 30, 3.0)
    assert "1+0.18*pow(((on/30)-2.8)/0.2,2)" in tail[0]


def test_shake_decays_and_has_no_tail():
    [zp] = transitions.head_filters("shake", 0.5, 1920, 1080, 30)
    assert "exp(-(on/30)*24)" in zp        # k = 6/(0.5/2)
    assert "sin(on*2.9)" in zp and "cos(on*3.7)" in zp
    assert transitions.tail_filters("shake", 0.5, 1920, 1080, 30, 5.0) == []


def test_glitch_windows_cover_the_duration():
    head = transitions.head_filters("glitch", 0.3, 1920, 1080, 30)
    assert sum(1 for f in head if f.startswith("rgbashift")) == 3
    assert head[-1].startswith("noise=alls=30")
    assert "lt(t,0.3)" in head[-1]


def test_spin_rotates_opposite_directions_on_mirrored_surroundings():
    head = transitions.head_filters("spin", 0.4, 1920, 1080, 30)
    tail = transitions.tail_filters("spin", 0.4, 1920, 1080, 30, 4.0)
    assert head[2].startswith("rotate=a='if(lt(t,0.2),pow(") and "enable='lte(t,0.2)'" in head[2]
    assert tail[2].startswith("rotate=a='if(gte(t,3.8),-pow(") and "enable='gte(t,3.8)'" in tail[2]
    # The margin a turn of 0.6 rad needs: 1920·cos + 1080·sin is 2194 wide,
    # 1920·sin + 1080·cos is 1976 high; mirrored, then the frame cropped back.
    assert head[0] == "pad=2200:1980:140:450:color=black"
    assert head[1].startswith("fillborders=left=140:right=140:top=450:bottom=450:mode=mirror")
    assert head[3] == "crop=1920:1080:140:450"


def test_kolder_zoom_mirror_tile_and_eased_ramp():
    tail = transitions.tail_filters("zoom_out", 0.4, 1920, 1080, 30, 4.0)
    # Mirror tile: pad to 2x + fillborders mirror, then eased zoompan.
    assert tail[0] == "pad=3840:2160:960:540:color=black"
    assert tail[1] == ("fillborders=left=960:right=960:top=540:bottom=540"
                       ":mode=mirror")
    # zoom_out mirrors on the OUTGOING side → tail gets the SHORT window
    # (40% of 0.4s = 0.16s, tz=3.84), ease-IN: max speed lands on the cut.
    assert "zoompan=z='st(0,clip(((on/30)-3.84)/0.16,0,1));" in tail[2]
    assert "st(0,ld(0)*ld(0));2-ld(0)" in tail[2]               # 2 → 1
    # Blur ramp builds INTO the cut.
    assert "gblur=sigma=2" in tail[3] and "gblur=sigma=12" in tail[5]

    # ONE CONTINUOUS MOTION across the cut: the incoming side continues,
    # DECELERATING (ease-out) over the LONG window — a single speed bell,
    # no mid-transition bump.
    head = transitions.head_filters("zoom_out", 0.4, 1920, 1080, 30)
    assert "clip((on/30)/0.24,0,1)" in head[2]
    assert "st(0,1-(1-ld(0))*(1-ld(0)));6-4*ld(0)" in head[2]   # 6 → 2 pull
    assert "gblur=sigma=12" in head[3] and "gblur=sigma=2" in head[5]

    # zoom_in mirrors on the INCOMING side → tail long, head short.
    tail_in = transitions.tail_filters("zoom_in", 0.4, 1920, 1080, 30, 4.0)
    assert "clip(((on/30)-3.76)/0.24,0,1)" in tail_in[2]
    assert ";2+4*ld(0)" in tail_in[2]                           # 2 → 6 punch
    head_in = transitions.head_filters("zoom_in", 0.4, 1920, 1080, 30)
    assert "clip((on/30)/0.16,0,1)" in head_in[2]
    assert ";1+ld(0)" in head_in[2]                             # 1 → 2 push


def test_unknown_preset_raises():
    with pytest.raises(ValueError):
        transitions.head_filters("swoosh", 0.3, 1920, 1080, 30)


def test_defocus_is_a_crossfade_with_a_blur_out_and_in():
    """The outgoing clip blurs out and the incoming one comes into focus over
    the whole overlap, under an xfade fade."""
    assert transitions.is_xfade_preset("defocus") and not transitions.is_preset("defocus")
    assert transitions.xfade_option("defocus", 1.0, 4.0) == "xfade=transition=fade:duration=1:offset=4"
    tail = transitions.tail_filters("defocus", 1.0, 1920, 1080, 30, clip_dur=5.0)
    head = transitions.head_filters("defocus", 1.0, 1920, 1080, 30)
    assert len(tail) == len(head) == transitions.DEFOCUS_STEPS
    sigma = [float(f.split("sigma=")[1].split(":")[0]) for f in tail]
    assert sigma == sorted(sigma) and sigma[-1] == pytest.approx(0.02 * 1080)
    assert "between(t,4,4.166667)" in tail[0] and "between(t,4.833333,5)" in tail[-1]
    falling = [float(f.split("sigma=")[1].split(":")[0]) for f in head]
    assert falling == sorted(falling, reverse=True) and "between(t,0,0.166667)" in head[0]


def test_defocus_overlaps_like_an_xfade_and_is_no_split_point():
    import composition as comp_mod
    from windows import bare_cut_points
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 3},
                                  {"src": "a.mp4", "in": 0, "out": 3,
                                   "transition_in": {"type": "defocus", "duration": 1.0}}]
    media = {"a.mp4": {"duration": 3.0, "has_video": True, "has_audio": False}}
    assert comp_mod.compute_timeline(comp, media)["duration"] == 5.0
    assert not [i for i in comp_mod.validate(comp, media_info=media) if i["level"] == "error"]
    assert bare_cut_points(comp, media) == []


# ---------------------------------------------------------------------------
# Rendered: each join measured on its frames and its sound
# ---------------------------------------------------------------------------

rendered = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


def _source(root, name, video, seconds=3.0, sine=None, size="320x180", fps=30):
    from fftools import FFMPEG
    path = root / f"{name}.mp4"
    # A source with its own size (a drawn picture) names it; any other gets ours.
    head, _, rest = video.partition(",")
    if "size=" not in head:
        head += f"{':' if '=' in head else '='}size={size}:rate={fps}:duration={seconds}"
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
            head + (f",{rest}" if rest else "")]
    if sine:
        args += ["-f", "lavfi", "-i", f"sine=frequency={sine}:sample_rate=48000:duration={seconds}",
                 "-c:a", "pcm_s16le"]
    path = path.with_suffix(".mov" if sine else ".mp4")
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(args, check=True, timeout=120)
    return str(path)


def _render(root, clips, *, size=(320, 180), fps=30, name="join"):
    import composition as comp_mod
    import renderer
    comp = comp_mod.new_composition({"width": size[0], "height": size[1], "fps": fps})
    comp["tracks"][0]["clips"] = clips
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    path = root / f"{name}.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = root / f"{name}.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="final",
                                            output_path=str(out)))
    return out, comp_mod.compute_timeline(comp, {})["base"]


def _luma(path):
    from fftools import FFMPEG, FFPROBE
    w, h = (int(x) for x in subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout.split(","))
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w).astype(np.float32)


def _sound(path):
    from fftools import FFMPEG
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                          "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def _durations(path):
    from fftools import FFPROBE
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True).stdout
    return {kind: float(d) for kind, d in (line.split(",") for line in out.split())}


@rendered
@pytest.mark.parametrize(("name", "edge"), [("whip_right", -1), ("whip_left", 0),
                                            ("slideleft", -1), ("slideright", 0)])
def test_a_strip_starts_on_the_outgoing_frame_whole(tmp_path, name, edge):
    """The first frame of the overlap is the outgoing shot alone: no stripe of
    the next shot at the edge it comes in from."""
    white = _source(tmp_path, "white", "color=c=white")
    black = _source(tmp_path, "black", "color=c=black")
    out, base = _render(tmp_path, [{"src": white, "in": 0, "out": 2, "mute": True},
                                   {"src": black, "in": 0, "out": 2, "mute": True,
                                    "transition_in": {"type": name, "duration": 0.5}}])
    frames = _luma(out)
    first = round(base[1]["start"] * 30)
    assert frames[first][:, edge].mean() > 250 and frames[first].mean() > 250
    # It does move: four frames in, 10 px of the next shot (the ease starts
    # slowly), the last frame all but a sliver of the outgoing one.
    assert frames[first + 1][:, edge].mean() > 250 and frames[first + 3][:, edge].mean() < 60
    assert frames[first + 14].mean() < 60 and frames[first + 15].mean() < 5


@rendered
def test_a_whip_is_sharp_at_rest_and_blurred_where_it_moves_fastest(tmp_path):
    """Sharpness (the mean step between neighbouring columns) across the
    overlap: whole at both ends, the least mid-move."""
    bars = _source(tmp_path, "bars", "testsrc2")
    out, base = _render(tmp_path, [{"src": bars, "in": 0, "out": 2, "mute": True},
                                   {"src": bars, "in": 1, "out": 3, "mute": True,
                                    "transition_in": {"type": "whip_right", "duration": 0.5}}])
    frames = _luma(out)
    first = round(base[1]["start"] * 30)
    sharp = [float(np.abs(np.diff(f, axis=1)).mean()) for f in frames[first - 1:first + 16]]
    rest = sharp[0]
    assert sharp[1] > 0.9 * rest and sharp[-1] > 0.9 * rest
    assert min(sharp) == min(sharp[7:10]) and min(sharp) < 0.6 * rest


@rendered
def test_a_slide_eases_in_and_out(tmp_path):
    """slideleft's seam over the overlap follows the in-out cubic: a sixteenth
    of the way a quarter in, half way at the middle (ffmpeg's own moved at one
    speed: a quarter of the way a quarter in)."""
    white = _source(tmp_path, "white", "color=c=white")
    black = _source(tmp_path, "black", "color=c=black")
    out, base = _render(tmp_path, [{"src": white, "in": 0, "out": 2, "mute": True},
                                   {"src": black, "in": 0, "out": 2, "mute": True,
                                    "transition_in": {"type": "slideleft", "duration": 0.4}}])
    frames = _luma(out)
    first = round(base[1]["start"] * 30)
    # Share of the frame the next shot covers, from the dark columns (12 frames).
    covered = [float((f.mean(axis=0) < 128).mean()) for f in frames[first:first + 12]]
    assert covered[3] == pytest.approx(transitions.strip_ease(3 / 12), abs=0.03)
    assert covered[6] == pytest.approx(0.5, abs=0.03)
    assert covered[9] == pytest.approx(transitions.strip_ease(9 / 12), abs=0.03)


@rendered
@pytest.mark.parametrize(("name", "source", "far"), [("fadeblack", "white", 0), ("fadewhite", "black", 255)])
def test_a_dip_through_a_colour_is_even(tmp_path, name, source, far):
    """Outgoing and incoming shots of one level: the dip is symmetric, at the
    colour in the middle, and two frames in still most of the shot (ffmpeg's
    own fadeblack was 13 levels of 122 by then: a cut to black)."""
    src = _source(tmp_path, source, f"color=c={source}")
    out, base = _render(tmp_path, [{"src": src, "in": 0, "out": 2, "mute": True},
                                   {"src": src, "in": 0, "out": 2, "mute": True,
                                    "transition_in": {"type": name, "duration": 0.5}}])
    level = [float(f.mean()) for f in _luma(out)]
    first = round(base[1]["start"] * 30)
    shot = level[first - 1]
    # Frame k shows progress k/15: k and 15-k are the same distance from
    # the middle (frame 15 is the next shot alone).
    assert abs(level[first + 2] - shot) < 0.25 * abs(far - shot)
    assert abs(level[first + 7] - far) < 8
    assert all(abs(level[first + k] - level[first + 15 - k]) < 0.06 * 255 for k in range(1, 8))


@rendered
def test_spin_shows_no_black_corners(tmp_path):
    """Every frame of a spin on mid grey keeps its corners grey: the turned
    frame shows mirrored surroundings, never black."""
    grey = _source(tmp_path, "grey", "color=c=0x808080", size="180x320")
    out, base = _render(tmp_path, [{"src": grey, "in": 0, "out": 2, "mute": True},
                                   {"src": grey, "in": 0, "out": 2, "mute": True,
                                    "transition_in": {"type": "spin", "duration": 0.4}}],
                        size=(180, 320))
    frames = _luma(out)
    cut = round(base[1]["start"] * 30)
    corners = [min(f[:6, :6].mean(), f[:6, -6:].mean(), f[-6:, :6].mean(), f[-6:, -6:].mean())
               for f in frames[cut - 6:cut + 6]]
    assert min(corners) > 100


@rendered
def test_whip_pan_travels_with_the_cut(tmp_path):
    """The picture moves left: the frame before the cut is the shot moved
    most of half its width, the frame on the cut the next one still half its
    width to the right: it travels, and is not only blurred in place. A slow
    pan (2 s) keeps the blur small enough to match the pictures."""
    bars = _source(tmp_path, "bars", "testsrc2", seconds=4)
    out, base = _render(tmp_path, [{"src": bars, "in": 0, "out": 3, "mute": True},
                                   {"src": bars, "in": 0, "out": 3, "mute": True,
                                    "transition_in": {"type": "whip_pan", "duration": 2.0}}])
    frames = _luma(out)
    cut = round(base[1]["start"] * 30)

    def shift(frame, rest, cols):
        """The s for which frame[x] best matches rest[x + s] over ``cols``."""
        tries = range(-200, 201)
        cost = [np.abs(frame[:, cols] - rest[:, [c + s for c in cols]]).mean()
                if all(0 <= c + s < 320 for c in cols) else np.inf for s in tries]
        return list(tries)[int(np.argmin(cost))]
    # The leaving shot at frame cut-1 has travelled 160·q², q = 29/30.
    assert shift(frames[cut - 1], frames[0], list(range(20, 140))) == pytest.approx(160 * (29 / 30) ** 2, abs=4)
    # The arriving shot starts 160 px to the right of its rest.
    assert shift(frames[cut], frames[cut + 45], list(range(180, 300))) == pytest.approx(-160, abs=4)


@rendered
@pytest.mark.parametrize("join", [None, {"type": "whip_pan", "duration": 0.3}])
def test_a_hard_cut_in_the_sound_does_not_click(tmp_path, join):
    """One tone ends at zero, the next starts at its peak: the wave would jump
    half the scale in one sample. Around the cut no step is larger than the
    tones' own steepest (a few milliseconds of fade either side)."""
    low = _source(tmp_path, "low", "color=c=black", sine=300)    # 300 whole cycles end at 0
    high = _source(tmp_path, "high", "color=c=black", sine=500)  # in 0.0005 s: its peak
    clip = {"src": high, "in": 0.0005, "out": 1.0005}
    if join:
        clip["transition_in"] = join
    out, base = _render(tmp_path, [{"src": low, "in": 0, "out": 1}, clip])
    wave = _sound(out)
    steps = np.abs(np.diff(wave))
    cut = round(base[1]["start"] * 48000)
    # The steepest step of the 500 Hz tone (ffmpeg's sine is at 1/8 scale):
    # 2π·500/48000/8, 0.0082; the jump at the cut would be 0.125.
    steepest = float(np.abs(np.diff(_sound(high))).max())
    assert steepest == pytest.approx(2 * np.pi * 500 / 48000 / 8, rel=0.05)
    assert float(steps[cut - 480:cut + 480].max()) < 1.2 * steepest


@rendered
def test_crossfades_keep_the_sound_in_sync_at_25_fps(tmp_path):
    """At 25 fps a 0.5 s dissolve is 12.5 frames: the picture overlaps 13
    (0.52 s), and the sound must overlap the same, or it runs 20 ms later at
    every join."""
    src = _source(tmp_path, "tone", "color=c=gray:size=320x180:rate=25:duration=3", sine=440)
    clips = [{"src": src, "in": 0, "out": 1}] + [
        {"src": src, "in": 0, "out": 1, "transition_in": {"type": "dissolve"}} for _ in range(4)]
    out, base = _render(tmp_path, clips, fps=25)
    d = _durations(out)
    assert d["video"] == pytest.approx(5 - 4 * 0.52, abs=0.005)
    assert abs(d["audio"] - d["video"]) < 0.01


@rendered
def test_zoomin_never_shows_a_flat_frame(tmp_path):
    """ffmpeg's own zoomin pushes into the outgoing shot's centre pixel, so
    the middle frames are one flat colour. Ours pushes in to 1.6x while the
    next shot fades in: every frame keeps its detail."""
    a = _source(tmp_path, "a", "testsrc2")
    b = _source(tmp_path, "b", "smptebars")
    out, base = _render(tmp_path, [{"src": a, "in": 0, "out": 2, "mute": True},
                                   {"src": b, "in": 0, "out": 2, "mute": True,
                                    "transition_in": {"type": "zoomin", "duration": 0.5}}])
    frames = _luma(out)
    first = round(base[1]["start"] * 30)
    assert min(float(f.std()) for f in frames[first:first + 15]) > 25


def test_a_whip_with_no_length_is_a_third_of_a_second():
    """The default length: a whip or a cut preset that names
    no length lasts 0.3 s, any other overlap 0.5 s, on the timeline, in the
    graph, in set_transition and where a sound is placed on the join."""
    import composition as comp_mod
    from compiler import compile_render
    media = {"a.mp4": {"duration": 10.0, "has_video": True, "has_audio": False}}
    for name, want in (("whip_right", 0.3), ("whip_left", 0.3), ("whip_pan", 0.3), ("dissolve", 0.5),
                       ("slideleft", 0.5), ("wipeleft", 0.5)):
        comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
        comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2},
                                      {"src": "a.mp4", "in": 2, "out": 4, "transition_in": {"type": name}}]
        overlap = 2 - comp_mod.compute_timeline(comp, media)["base"][1]["start"]
        assert overlap == pytest.approx(0 if name == "whip_pan" else want), name
        assert comp_mod.transition_seconds({"type": name}) == want
        comp_mod.apply_operations(comp, [{"op": "set_transition", "index": 1, "transition": name}])
        assert comp["tracks"][0]["clips"][1]["transition_in"]["duration"] == want
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2},
                                  {"src": "a.mp4", "in": 2, "out": 4, "transition_in": {"type": "whip_right"}}]
    g = compile_render(comp, media).graph
    assert "trim=start=1.7:end=2" in g and "clip(t/0.3,0,1)" in g


@rendered
@pytest.mark.parametrize(("name", "axis", "far"), [("wipeleft", 1, True), ("wiperight", 1, False),
                                                   ("wipeup", 0, True), ("wipedown", 0, False)])
def test_a_wipe_has_a_soft_eased_edge(tmp_path, name, axis, far):
    """White to black: the first and last frames of the overlap are one shot
    each, the edge's 10 to 90% ramp spans 0.8 of its 6% of the frame, and
    its middle sits where the in-out cubic puts it (ffmpeg's own: a hard edge
    at one speed)."""
    white = _source(tmp_path, "white", "color=c=white")
    black = _source(tmp_path, "black", "color=c=black")
    out, base = _render(tmp_path, [{"src": white, "in": 0, "out": 2, "mute": True},
                                   {"src": black, "in": 0, "out": 2, "mute": True,
                                    "transition_in": {"type": name, "duration": 0.5}}])
    frames = _luma(out)
    first = round(base[1]["start"] * 30)
    size = frames.shape[1 + axis]
    assert frames[first].min() > 250 and frames[first + 15].max() < 5
    band = 0.06 * size      # the soft edge: 6% of the frame along the wipe
    for k in (3, 7, 11):
        profile = frames[first + k].mean(axis=1 - axis) / 255   # luma along the wipe's axis
        e = transitions.strip_ease(k / 15)
        edge = (size + band) * ((1 - e) if far else e) - band / 2
        middle = float(np.argmin(np.abs(profile - 0.5)))
        assert middle == pytest.approx(edge, abs=2), (k, middle, edge)
        if 2 * band < edge < size - 2 * band:
            ramp = int(((profile > 0.1) & (profile < 0.9)).sum())
            assert ramp == pytest.approx(0.8 * band, abs=2.5), (k, ramp)


def test_a_wipe_runs_in_full_size_planes():
    import composition as comp_mod
    from compiler import compile_render
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2},
                                  {"src": "a.mp4", "in": 2, "out": 4,
                                   "transition_in": {"type": "wipeup", "duration": 0.5}}]
    g = compile_render(comp, {"a.mp4": {"duration": 10.0, "has_video": True, "has_audio": False}}).graph
    assert g.count("format=yuv444p") == 2 and "xfade=transition=custom:expr='A*(1-clip(" in g
    assert transitions.needs_rgb("wipeup") and not transitions.needs_rgb("smoothup")
