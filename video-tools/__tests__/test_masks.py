"""An overlay's mask (edit/masks.py): a picture, a mask video, or a keyed
shape drawn before the render; the rules, the compile and real renders."""

import asyncio
import subprocess

import pytest

from conftest import FFMPEG_VERSION, HAVE_FFMPEG, same_path

import composition as comp_mod
import renderer
from compiler import compile_render
from edit import masks

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
MEDIA = {"a.mp4": {"duration": 4.0, "has_video": True, "has_audio": False, "width": 320,
                   "height": 180},
         "o.mp4": {"duration": 4.0, "has_video": True, "has_audio": False, "width": 320,
                   "height": 180},
         "m.mp4": {"duration": 2.0, "has_video": True, "has_audio": False}}


def _comp(mask, on="overlay"):
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 4,
                                   **({"mask": mask} if on == "base" else {})}]
    comp["tracks"].append({"kind": "overlay", "clips": [{"src": "o.mp4", "in": 0, "out": 3,
                                                         "start": 0.5, "mask": mask}]})
    return comp


RECT = {"shape": "rect", "keys": [{"t": 0, "box": [0, 0, 160, 180]}]}


@pytest.mark.parametrize(("mask", "on", "message"), [
    ({"image": "m.png"}, "base", "mask applies to overlay clips only"),
    ({"image": "m.png", "video": "m.mp4"}, "overlay", 'mask is {"image": path}'),
    ({"video": "gone.mp4"}, "overlay", "mask video not found: gone.mp4"),
    ({"video": "m.mp4", "in": -1}, "overlay", "in must be ≥ 0"),
    ({"shape": "star", "keys": RECT["keys"]}, "overlay", "shape must be one of rect, ellipse"),
    ({"shape": "rect", "keys": []}, "overlay", "keys needs 1 to 240 keys"),
    ({"shape": "rect", "keys": [{"t": 1, "box": [0, 0, 9, 9]}, {"t": 1, "box": [0, 0, 9, 9]}]},
     "overlay", "rising"),
    ({"shape": "rect", "keys": [{"t": 0, "box": [0, 0, 0, 9]}]}, "overlay", "box must be"),
    ({"shape": "ellipse", "keys": [{"t": 0, "box": [0, 0, 9, 9], "feather": 500}]}, "overlay",
     "feather must be 0–200"),
    ({**RECT, "invert": "yes"}, "overlay", "invert is true or false"),
])
def test_bad_masks_are_said(mask, on, message):
    issues = comp_mod.validate(_comp(mask, on), media_info=MEDIA, exists=lambda p: p != "gone.mp4")
    assert any(message in i["message"] and i["level"] == "error" for i in issues), issues


@pytest.mark.parametrize("mask", [{"image": "m.png"}, {"video": "m.mp4", "in": 0.5}, RECT])
def test_good_masks_pass(mask):
    issues = comp_mod.validate(_comp(mask), media_info=MEDIA, exists=lambda p: True)
    assert not [i for i in issues if i["level"] == "error"], issues
    assert ("m.png" in comp_mod.media_paths(_comp(mask))) == ("image" in mask)


def test_a_shape_moves_in_straight_lines_and_holds_outside_its_keys():
    keys = [{"t": 1, "box": [0, 0, 100, 50], "feather": 0},
            {"t": 3, "box": [100, 20, 50, 50], "feather": 20}]
    assert masks.shape_at(keys, 0.0) == ([0, 0, 100, 50], 0.0)
    assert masks.shape_at(keys, 2.0) == ([50, 10, 75, 50], 10.0)
    assert masks.shape_at(keys, 9.0) == ([100, 20, 50, 50], 20.0)


def test_a_mask_video_and_a_drawn_shape_are_trimmed_to_the_clip():
    plan = compile_render(_comp({"video": "m.mp4", "in": 0.5}), MEDIA, mode="preview", streams="v")
    assert "m.mp4" in [p for _, p in plan.inputs]
    assert "trim=start=0.5,setpts=PTS-STARTPTS,fps=30,tpad=stop_mode=clone" in plan.graph
    assert "alphamerge" in plan.graph
    comp = _comp(RECT)
    comp["tracks"][1]["clips"][0]["_mask"] = {"src": "/tmp/r/mask0.mkv"}
    plan = compile_render(comp, MEDIA, mode="preview", streams="v")
    assert "/tmp/r/mask0.mkv" in [p for _, p in plan.inputs] and "trim=start=0," in plan.graph


def _ff(*args):
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True,
                   timeout=60)


def _pixel(path, t, xy):
    from PIL import Image

    from fftools import FFMPEG
    png = path.with_suffix(f".{t}.png")
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", str(t), "-i",
                    str(path), "-frames:v", "1", str(png)], check=True, timeout=60)
    return Image.open(png).convert("RGB").getpixel(xy)


@needs_ffmpeg
@pytest.mark.skipif(FFMPEG_VERSION < (7, 1), reason="ffmpeg 7.0 aborts on a mask video beside "
                    "scale2ref (best_input >= 0); the image runs 7.1")
@pytest.mark.parametrize("form", ["shape", "video", "long video"])
def test_a_masked_overlay_shows_only_where_its_mask_is_white(tmp_path, form):
    blue, red = tmp_path / "blue.mp4", tmp_path / "red.mp4"
    _ff("-f", "lavfi", "-i", "color=c=blue:s=320x180:r=30:d=3", "-pix_fmt", "yuv420p", str(blue))
    _ff("-f", "lavfi", "-i", "color=c=red:s=320x180:r=30:d=3", "-pix_fmt", "yuv420p", str(red))
    if form == "shape":
        # The left half, sliding to the right half over two seconds.
        mask = {"shape": "rect", "keys": [{"t": 0, "box": [0, 0, 160, 180]},
                                          {"t": 2, "box": [160, 0, 160, 180]}]}
    else:
        # One second (its last frame held), or eight from their second 0.5.
        length = 1 if form == "video" else 8
        video = tmp_path / "half.mp4"
        _ff("-f", "lavfi", "-i", f"color=c=black:s=320x180:r=30:d={length}", "-vf",
            "drawbox=x=0:y=0:w=160:h=180:color=white:t=fill", "-pix_fmt", "yuv420p", str(video))
        mask = {"video": str(video), **({"in": 0.5} if length == 8 else {})}
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(blue), "in": 0, "out": 3}]
    comp["tracks"].append({"kind": "overlay", "clips": [
        {"src": str(red), "in": 0, "out": 3, "start": 0, "mask": mask}]})
    path = tmp_path / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / "out.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="final", output_path=str(out)))

    def is_red(px):
        return px[0] > 150 and px[2] < 100

    assert is_red(_pixel(out, 0.1, (60, 90))) and not is_red(_pixel(out, 0.1, (260, 90)))
    from fftools import FFPROBE
    frames = subprocess.run([FFPROBE, "-v", "error", "-count_frames", "-show_entries",
                             "stream=nb_read_frames", "-of", "csv=p=0", str(out)],
                            capture_output=True, text=True, check=True, timeout=60).stdout
    assert int(frames.split()[0]) == 90
    late = (_pixel(out, 2.5, (60, 90)), _pixel(out, 2.5, (260, 90)))
    if form == "shape":
        assert not is_red(late[0]) and is_red(late[1])
    else:
        assert is_red(late[0]) and not is_red(late[1])


def test_a_mask_turns_with_its_overlay():
    """The mask merges before the overlay turns: it is in the overlay's own
    pixels whatever the turn."""
    for transform in ({"rotate": 30}, {"keyframes": [{"t": 0, "rotate": 0}, {"t": 2, "rotate": 90}]}):
        comp = _comp({"image": "m.png"})
        comp["tracks"][1]["clips"][0]["transform"] = transform
        graph = compile_render(comp, MEDIA, mode="preview", streams="v").graph
        chain = graph[graph.index("alphamerge"):]
        assert "rotate=" in chain, graph


def test_what_050_rendered_still_validates():
    # A picture mask with a key the tool does not read: a warning, not an error.
    issues = comp_mod.validate(_comp({"image": "m.png", "feather": 4}), media_info=MEDIA,
                               exists=lambda p: True)
    assert not [i for i in issues if i["level"] == "error"], issues
    assert any("unknown image mask keys ignored: ['feather']" in i["message"] for i in issues)
    # A tilted label that slides: a static rotate beside pos keyframes.
    comp = _comp(RECT)
    comp["tracks"][1]["clips"][0].pop("mask")
    comp["tracks"][1]["clips"][0]["transform"] = {"rotate": 15, "keyframes": [
        {"t": 0, "pos": [0, 0]}, {"t": 1, "pos": [100, 0]}]}
    assert not [i for i in comp_mod.validate(comp, media_info=MEDIA) if i["level"] == "error"]
    comp["tracks"][1]["clips"][0]["transform"]["keyframes"][1]["rotate"] = 45
    comp["tracks"][1]["clips"][0]["transform"]["keyframes"][0]["rotate"] = 0
    assert any("static 'rotate' conflicts" in i["message"]
               for i in comp_mod.validate(comp, media_info=MEDIA))


@needs_ffmpeg
def test_a_drawn_mask_from_a_stored_composition_is_refused(tmp_path):
    comp = _comp(RECT)
    for name in ("a.mp4", "o.mp4"):
        _ff("-f", "lavfi", "-i", "color=c=gray:s=320x180:r=30:d=4", "-pix_fmt", "yuv420p",
            str(tmp_path / name))
    for track in comp["tracks"]:
        for clip in track["clips"]:
            clip["src"] = str(tmp_path / clip["src"])
    comp["tracks"][1]["clips"][0]["_mask"] = {"src": "/etc/passwd"}
    resolved, _, issues = asyncio.run(renderer.prepare(comp, same_path))
    assert any("underscore" in i["message"] and i["level"] == "error" for i in issues)
    assert "_mask" not in resolved["tracks"][1]["clips"][0]


def test_a_shape_pre_pass_claims_its_memory_and_stops(tmp_path, monkeypatch):
    import fftools
    from shared import Stop, Stopped
    claims, drawn = [], []
    real = fftools.heavy_run

    def recording(claim=None):
        claims.append(claim)
        return real(claim)
    monkeypatch.setattr(fftools, "heavy_run", recording)
    monkeypatch.setattr(masks, "_draw", lambda *a, stop: drawn.append(a))
    comp = _comp(RECT)
    asyncio.run(masks.prepare(comp, MEDIA, issues=[], tmp=tmp_path))
    assert claims == [320 * 180 * masks.CLAIM_BYTES_PER_PIXEL] and len(drawn) == 1
    assert comp["tracks"][1]["clips"][0]["_mask"]["src"].endswith("mask0.mp4")
    stop = Stop()
    stop.set()
    monkeypatch.undo()
    with pytest.raises(Stopped):
        masks._draw(RECT, (320, 180), 30, 30.0, str(tmp_path / "m.mp4"), stop=stop)
    assert not (tmp_path / "m.mp4").exists()


@needs_ffmpeg
@pytest.mark.skipif(FFMPEG_VERSION < (7, 1), reason="ffmpeg 7.0 aborts on a mask video beside "
                    "scale2ref (best_input >= 0); the image runs 7.1")
def test_a_turned_overlay_shows_its_mask_where_the_turn_puts_it(tmp_path):
    """A 60x60 box of a 320x180 overlay turned 90°: the box shows turned with
    the overlay, as a frame of the overlay's own pixels would."""
    blue, red = tmp_path / "blue.mp4", tmp_path / "red.mp4"
    _ff("-f", "lavfi", "-i", "color=c=blue:s=640x360:r=30:d=1", "-pix_fmt", "yuv420p", str(blue))
    _ff("-f", "lavfi", "-i", "color=c=red:s=320x180:r=30:d=1", "-pix_fmt", "yuv420p", str(red))
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(blue), "in": 0, "out": 1}]
    comp["tracks"].append({"kind": "overlay", "clips": [
        {"src": str(red), "in": 0, "out": 1, "start": 0, "transform": {"rotate": 90},
         "mask": {"shape": "rect", "keys": [{"t": 0, "box": [0, 0, 60, 60]}]}}]})
    path = tmp_path / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / "out.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="final", output_path=str(out)))
    # The turned overlay is 180x320 at the frame's centre (230..410 x 20..340).
    # Its top-left 60x60 box turns 90° clockwise to its top-right corner.
    red_px = [(x, y) for x in range(200, 440, 10) for y in range(10, 350, 10)
              if (lambda p: p[0] > 150 and p[2] < 100)(_pixel(out, 0.5, (x, y)))]
    assert red_px and all(350 <= x <= 410 and 20 <= y <= 80 for x, y in red_px), red_px
