"""Painting out a logo (edit/delogo.py): a fixed box and one that follows
a track, on the source's pixels as they show."""

import subprocess

import pytest

from conftest import HAVE_FFMPEG

import composition as comp_mod
from compiler import compile_render
from edit import delogo

MEDIA = {"a.mp4": {"duration": 4.0, "has_video": True, "has_audio": False, "width": 640,
                   "height": 360}}


def _comp(spec, **clip):
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 1.0, "out": 4.0, "delogo": spec, **clip}]
    return comp


@pytest.mark.parametrize(("spec", "message"), [
    ({"box": [10, 10, 2, 40]}, "at least 4x4"),
    ({"box": [600, 10, 40, 40]}, "inside the 640x360 frame"),
    ({"box": [10, 10, 40, 40], "track": []}, 'delogo is {"box"'),
    ({"track": [{"t": 1, "box": [10, 10, 40, 40]}]}, "two or more"),
    ({"track": [{"t": 2, "box": [10, 10, 40, 40]}, {"t": 1, "box": [10, 10, 40, 40]}]}, "rising"),
])
def test_a_bad_box_is_said(spec, message):
    issues = comp_mod.validate(_comp(spec), media_info=MEDIA)
    assert any(message in i["message"] and i["level"] == "error" for i in issues), issues


def test_a_turned_phone_clip_is_judged_as_it_shows():
    turned = {"a.mp4": {**MEDIA["a.mp4"], "rotation": -90.0}}
    # 360 wide as it shows: a box at x 400 is outside it.
    issues = comp_mod.validate(_comp({"box": [400, 10, 40, 40]}), media_info=turned)
    assert any("inside the 360x640 frame" in i["message"] for i in issues)


def test_the_box_runs_on_the_source_before_the_fit_and_follows_its_track():
    graph = compile_render(_comp({"box": [20, 30, 100, 40]}, stabilize={"strength": "low"}),
                           MEDIA).graph
    chain = next(c for c in graph.split(";\n") if "delogo" in c)
    assert "delogo=x=20:y=30:w=100:h=40" in chain
    assert chain.index("setparams") < chain.index("delogo") < chain.index("scale=")
    moving = delogo.video_filters("source", {"in": 1.0, "delogo": {"track": [
        {"t": 1.0, "box": [10, 10, 50, 50]}, {"t": 3.0, "box": [110, 10, 50, 50]}]}})[0]
    # Source seconds 1 to 3 are clip-local 0 to 2.
    assert "x='trunc(if(lt(t,0),10,if(lt(t,2),10+(110-10)*(t-0)/(2),110)))'" in moving
    assert "w='trunc(if(lt(t,0),50," in moving


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_painted_box_takes_the_colour_around_it(tmp_path):
    from PIL import Image

    from fftools import FFMPEG
    src = tmp_path / "mark.mp4"
    # A grey frame with a white square at 100,100 (40x40).
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=gray:s=320x180:r=30:d=1", "-vf",
                    "drawbox=x=100:y=100:w=40:h=40:color=white:t=fill", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0, "out": 1,
                                   "delogo": {"box": [96, 96, 48, 48]}}]
    media = {str(src): {"duration": 1.0, "has_video": True, "has_audio": False, "width": 320,
                        "height": 180, "fps": 30.0, "pix_fmt": "yuv420p", "color": {}}}
    plan = compile_render(comp, media, mode="final", streams="v")
    graph = tmp_path / "g.txt"
    graph.write_text(plan.graph)
    args = []
    for opts, path in plan.inputs:
        args += [*opts, "-i", path]
    out = tmp_path / "f.png"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args, "-filter_complex_script",
                    str(graph), "-map", f"[{plan.video_label}]", "-frames:v", "1", str(out)],
                   check=True, timeout=60)
    r, g, b = Image.open(out).convert("RGB").getpixel((120, 120))
    assert max(r, g, b) < 170                     # grey, no longer the white mark


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_tracked_box_covers_the_mark_from_the_clips_first_frame(tmp_path):
    """A white square moving 100 px a second, tracked every second from the
    source's 0, and the clip starting at 1.5 s: its first frame's box lies
    between the points at 1 and 2 s, not at the point of 1 s."""
    from PIL import Image

    from fftools import FFMPEG
    src = tmp_path / "moving.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=gray:s=640x180:r=30:d=4", "-f", "lavfi", "-i",
                    "color=c=white:s=40x40:r=30:d=4", "-filter_complex",
                    "[0][1]overlay=x='10+100*t':y=70", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    track = [{"t": float(t), "box": [4 + 100 * t, 64, 52, 52]} for t in range(4)]
    for speed in (1.0, 1.5):
        comp = comp_mod.new_composition({"width": 640, "height": 180, "fps": 30})
        comp["tracks"][0]["clips"] = [{"src": str(src), "in": 1.5, "out": 3.5, "speed": speed,
                                       "delogo": {"track": track}}]
        media = {str(src): {"duration": 4.0, "has_video": True, "has_audio": False, "width": 640,
                            "height": 180, "fps": 30.0, "pix_fmt": "yuv420p", "color": {}}}
        plan = compile_render(comp, media, mode="final", streams="v")
        graph = tmp_path / "g.txt"
        graph.write_text(plan.graph)
        args = []
        for opts, path in plan.inputs:
            args += [*opts, "-i", path]
        out = tmp_path / "f.png"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args,
                        "-filter_complex_script", str(graph), "-map", f"[{plan.video_label}]",
                        "-frames:v", "1", str(out)], check=True, timeout=60)
        frame = Image.open(out).convert("L")
        # At 1.5 s the square spans x 160 to 200: no white left there.
        assert max(frame.getpixel((x, 90)) for x in range(160, 200, 4)) < 200, speed
