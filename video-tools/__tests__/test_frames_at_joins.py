"""render_frames opens only the clips a frame's own stretch touches. A frame
exactly on a join shows the clips of that join, never the background."""

import asyncio
import io
import subprocess

import pytest

from conftest import HAVE_FFMPEG, same_path

import composition as comp_mod
import renderer

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")

COLOURS = {"red": (255, 0, 0), "green": (0, 128, 0), "blue": (0, 0, 255), "white": (255, 255, 255)}
BACKGROUND = "#ff00ff"


@pytest.fixture(scope="module")
def solids(tmp_path_factory):
    from fftools import FFMPEG
    root = tmp_path_factory.mktemp("solids")
    paths = {}
    for name in COLOURS:
        path = root / f"{name}.mp4"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c={name}:s=160x90:r=30:d=3", "-c:v", "libx264", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", str(path)], check=True, timeout=120)
        paths[name] = str(path)
    return root, paths


def _frames(root, comp, times):
    from PIL import Image
    path = root / "joins.vproj.json"
    comp_mod.save_composition(str(path), comp)
    png, _ = asyncio.run(renderer.render_frames(str(path), same_path, times, columns=len(times)))
    grid = Image.open(io.BytesIO(png)).convert("RGB")
    # Each cell is 160 wide, a 22 px label above its frame.
    return [grid.getpixel((i * 160 + 80, 22 + 45)) for i in range(len(times))]


def _near(pixel, colour, tolerance=40):
    return all(abs(a - b) <= tolerance for a, b in zip(pixel, colour))


def test_a_frame_on_each_kind_of_join_shows_its_clips(solids):
    root, paths = solids
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30, "background": BACKGROUND})
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    comp["tracks"][0]["clips"] = [
        {"src": paths["red"], "in": 0, "out": 2, "mute": True},
        {"src": paths["green"], "in": 0, "out": 2, "mute": True},                    # cut at 2
        {"src": paths["blue"], "in": 0, "out": 2, "mute": True,
         "transition_in": {"type": "zoom_punch", "duration": 0.3, "flash": "white"}},  # preset at 4
        {"src": paths["white"], "in": 0, "out": 2, "mute": True,
         "transition_in": {"type": "fade", "duration": 1.0}},                         # 5 to 6
        {"src": paths["red"], "in": 0, "out": 2, "mute": True,
         "transition_in": {"type": "luma_wipe", "duration": 0.6}},                    # 6.4 to 7
    ]
    times = [2.0 - 1 / 30, 2.0, 4.0, 5.5, 6.7, 8.0 - 1 / 30]
    pixels = _frames(root, comp, times)
    background = (255, 0, 255)
    assert not any(_near(p, background) for p in pixels), pixels
    assert _near(pixels[0], COLOURS["red"]) and _near(pixels[1], COLOURS["green"])
    # Half way through the fade, blue and white are mixed.
    assert 90 < pixels[3][0] < 220 and pixels[3][2] > 200
    assert _near(pixels[5], COLOURS["red"])


def test_only_the_clips_the_frames_touch_get_their_pre_passes(solids, monkeypatch):
    root, paths = solids
    seen = []

    async def stabilize(comp, media_info, tmp):
        seen.extend(c.get("src") for c in comp_mod.base_track(comp)["clips"] if c.get("src"))
    monkeypatch.setattr(renderer, "_prepare_stabilization", stabilize)
    claims = []
    import fftools
    real_run = fftools.heavy_run

    def recording_run(claim=None):
        claims.append(claim)
        return real_run(claim)
    monkeypatch.setattr(fftools, "heavy_run", recording_run)
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    comp["tracks"][0]["clips"] = [{"src": paths[name], "in": 0, "out": 3, "mute": True}
                                  for name in ("red", "green", "blue", "white")]
    pixels = _frames(root, comp, [1.0, 10.0])
    assert seen == [paths["red"], paths["white"]]
    assert _near(pixels[0], COLOURS["red"]) and _near(pixels[1], COLOURS["white"])
    # Each frame claims what it opens, one clip each.
    assert len(claims) == 2 and all(c and c > 0 for c in claims)
