"""What the answers and the tools' descriptions say: a filmstrip's frame
width, a camera's 59.94 fps, where an output may go and the size cap."""

import asyncio
import json
import subprocess

import pytest

from conftest import HAVE_FFMPEG, same_path

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


def _ff(*args):
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=120)


@needs_ffmpeg
@pytest.mark.parametrize("rotation", [0, 90, -90, 180])
def test_a_filmstrips_frame_width_is_the_width_it_shows(tmp_path, monkeypatch, rotation):
    """A phone clip stored 160x90 with a quarter-turn tag shows 90x160: the
    answer's frame_width is the width of each frame in the picture."""
    import analysis
    from PIL import Image
    flat = tmp_path / "flat.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=2", "-c:v", "libx264",
        "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(flat))
    clip = tmp_path / "turned.mp4"
    _ff("-display_rotation", str(rotation), "-i", str(flat), "-c", "copy", str(clip))
    monkeypatch.setattr(analysis, "_resolve_path", same_path)
    answer = json.loads(asyncio.run(analysis.handle_render_filmstrip(
        {"path": str(clip), "count": 2, "height": 90})))
    width, height = Image.open(tmp_path / "turned.filmstrip-2x90.jpg").size
    assert height == 90 and answer["frame_width"] * 2 == width
    assert answer["frame_width"] == (50 if rotation in (90, -90) else 160)


@pytest.mark.parametrize(("src_fps", "warned"), [(59.94, False), (60.0, False), (50.0, True),
                                                 (29.97, True)])
def test_slow_motion_takes_a_cameras_1000_1001_rate_as_its_round_one(src_fps, warned):
    """Half speed on a 30 fps timeline needs 60 fps of source motion: 59.94
    gives it. The warning that remains prints one decimal."""
    import composition as comp_mod
    import slowmo
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2, "speed": 0.5}]
    media = {"a.mp4": {"duration": 4.0, "has_video": True, "has_audio": False, "fps": src_fps}}
    found = [i["message"] for i in comp_mod.validate(comp, media_info=media)
             if "fps of source motion" in i["message"]]
    assert bool(found) == warned
    if warned:
        assert f"needs 60.0 fps of source motion but 'a.mp4' has {src_fps:.1f}" in found[0]
    assert slowmo.native_sufficient(src_fps, 0.5, 30) is not warned


def test_every_output_path_says_where_an_output_may_go():
    import server
    # render_status's output_path names a render to look up, not a file it writes.
    with_output = [t for t in server.TOOLS if "output_path" in t.inputSchema["properties"]
                   and t.name != "render_status"]
    assert len(with_output) >= 5
    for tool in with_output:
        assert server._OUTPUT_PLACE in tool.inputSchema["properties"]["output_path"]["description"], tool.name


def test_the_motion_tools_say_their_size_cap():
    import motion
    import server
    for name in ("render_motion_clip", "render_still"):
        props = next(t for t in server.TOOLS if t.name == name).inputSchema["properties"]
        for key in ("width", "height"):
            assert props[key]["description"] == f"Pixels, 16–{motion.MAX_DIM}", (name, key)
