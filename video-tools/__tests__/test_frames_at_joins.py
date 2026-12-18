"""render_frames opens only the clips a frame's own stretch touches. A frame
exactly on a join shows the clips of that join, never the background. And
the whole-frame rule: a clip, its sound and an overlay start and last whole
frames, the same for the picture, the sound and the timeline."""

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


def test_a_turned_base_clip_keeps_its_corners_full(solids):
    """At its largest turn a base clip still covers the canvas: no corner
    shows the background."""
    from PIL import Image
    root, paths = solids
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30, "background": BACKGROUND})
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    comp["tracks"][0]["clips"] = [{"src": paths["green"], "in": 0, "out": 3, "mute": True,
                                   "transform": {"keyframes": [{"t": 0, "rotate": 0},
                                                               {"t": 2, "rotate": 30}]}}]
    path = root / "turn.vproj.json"
    comp_mod.save_composition(str(path), comp)
    png, _ = asyncio.run(renderer.render_frames(str(path), same_path, [2.5], columns=1))
    grid = Image.open(io.BytesIO(png)).convert("RGB")
    corners = [grid.getpixel((x, 22 + y)) for x in (1, 158) for y in (1, 88)]
    assert not any(_near(p, (255, 0, 255), 60) for p in corners), corners


# ---------------------------------------------------------------------------
# The whole-frame rule
# ---------------------------------------------------------------------------


def _ff(*args):
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=120)


def _render(path, comp):
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    comp_mod.save_composition(str(path.with_suffix(".vproj.json")), comp)
    asyncio.run(renderer.render_composition(str(path.with_suffix(".vproj.json")), same_path,
                                            mode="final", output_path=str(path)))


def _gray(path, w, h):
    import numpy as np

    from fftools import FFMPEG
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w)


def _streams(path):
    from fftools import FFPROBE
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,duration", "-of", "csv=p=0",
                          str(path)], capture_output=True, text=True, check=True).stdout
    return {kind: float(d) for kind, d in (line.split(",") for line in out.split())}


def test_a_length_in_floating_point_counts_its_frames_as_written():
    """2.15 - 0.6 is 1.5499999999999998: 46.5 frames at 30 fps, rounded half
    away to 47 as ffmpeg reads the duration written out, not 46."""
    assert 2.15 - 0.6 < 1.55
    assert comp_mod.frames_for(2.15 - 0.6, 30) == 47 == comp_mod.frames_for(1.55, 30)
    assert comp_mod.frames_for(1.5333333, 30) == 46 and comp_mod.frames_for(0.5, 25) == 13
    assert comp_mod.clip_frames({"src": "a.mp4", "in": 0.6, "out": 2.15}, None, 30) == 47
    assert comp_mod.clip_frames({"image": "a.png", "duration": 0.01}, None, 30) == 1


@pytest.mark.parametrize("fps", [30, 25, 29.97])
def test_twenty_cuts_keep_the_sound_on_its_picture(tmp_path, fps):
    """21 clips of 1.55 s: the picture, the sound and the timeline are one
    length, and the beep each clip starts with sits on its flash at the last
    cut as at the first. A clip's own length is not whole frames (46.5 at 30
    fps): with 47 in the picture, 46 on the timeline (1.5499999…) and 1.55 s
    of sound, the sound would be 0.35 s late after 20 cuts."""
    import numpy as np

    from fftools import FFMPEG
    src = tmp_path / "marks.mov"
    _ff("-f", "lavfi", "-i", "color=c=black:s=160x90:r=30:d=4,drawbox=x=0:y=0:w=160:h=90:color=white:t=fill"
        ":enable='between(t,0.59,0.62)'", "-f", "lavfi", "-i",
        "aevalsrc='0.5*sin(2*PI*1000*t)*between(t,0.6,0.62)':s=48000:d=4", "-c:v", "libx264",
        "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(src))
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": fps})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0.6, "out": 2.15} for _ in range(21)]
    out = tmp_path / "cuts.mp4"
    _render(out, comp)
    timeline = comp_mod.compute_timeline(comp, {})["duration"]
    assert timeline == pytest.approx(21 * comp_mod.frames_for(1.55, fps) / fps, abs=1e-6)
    lengths = _streams(out)
    assert lengths["video"] == pytest.approx(timeline, abs=0.5 / fps)
    # The sound's container rounds up to its last 1024-sample packet.
    assert -1 / fps < lengths["audio"] - timeline < 1024 / 48000 + 1 / fps
    frames = _gray(out, 160, 90)
    flashes = [k / fps for k in range(len(frames)) if frames[k].mean() > 128]
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", str(out), "-ac", "1", "-ar", "48000", "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    loud = np.abs(np.frombuffer(raw, np.float32)) > 0.1
    beeps = [i / 48000 for i in np.flatnonzero(loud) if not loud[max(0, i - 480):i].any()]
    assert len(flashes) == len(beeps) == 21
    assert abs(beeps[0] - flashes[0]) < 1 / fps and abs(beeps[-1] - flashes[-1]) < 1 / fps


@pytest.mark.parametrize("fps", [30, 25, 29.97])
def test_an_overlay_shows_on_the_frames_its_times_name(tmp_path, fps):
    """Overlays from starts on a frame and between frames, and labels at the
    cuts the timeline reports: each first shows on frames_for(start) and last
    on the frame before frames_for(start + length). At 30 fps one from 0.2 s
    first shows on frame 6, not 7, and an end on a frame shows no frame more."""
    from PIL import Image
    Image.new("RGBA", (10, 90), (255, 255, 255, 255)).save(tmp_path / "bar.png")
    black = tmp_path / "black.mp4"
    _ff("-f", "lavfi", "-i", "color=c=black:s=160x90:r=30:d=6", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(black))
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": fps})
    comp["tracks"][0]["clips"] = [{"src": str(black), "in": 0.6, "out": 2.15, "mute": True} for _ in range(3)]
    cuts = [e["start"] for e in comp_mod.compute_timeline(comp, {})["base"][1:]]
    starts = [0.2, 0.21, 0.233333, 0.5, 1.333333, *cuts]
    comp["tracks"].append({"kind": "overlay", "clips": [
        {"image": str(tmp_path / "bar.png"), "start": start, "duration": 0.5,
         "transform": {"pos": [-75 + 20 * k, 0]}} for k, start in enumerate(starts)]})
    out = tmp_path / "overlays.mp4"
    _render(out, comp)
    frames = _gray(out, 160, 90)
    for k, start in enumerate(starts):
        column = 5 + 20 * k
        lit = [n for n in range(len(frames)) if frames[n][:, column].mean() > 128]
        first = comp_mod.frames_for(start, fps)
        assert (lit[0], lit[-1]) == (first, first + comp_mod.frames_for(0.5, fps) - 1), (start, lit[0], lit[-1])
    # The labels on the cuts land on the cuts' frames.
    assert [comp_mod.frames_for(c, fps) for c in cuts] == [comp_mod.frames_for(1.55, fps) * n for n in (1, 2)]


def _late_picture(tmp_path):
    """A file whose sound starts at 0 and its picture 1 s later, as a cut
    copied without re-encoding leaves it (4.5 s on a real clip)."""
    src = tmp_path / "late.mkv"
    _ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4", "-itsoffset", "1",
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=3", "-map", "1:v", "-map", "0:a",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(src))
    return src


def test_a_clip_before_the_files_picture_is_refused_with_its_start(tmp_path):
    """The probe reads where the picture starts; a clip from before it is an
    error that names the start and the fix, and one from after it renders
    whole."""
    src = _late_picture(tmp_path)
    media = asyncio.run(renderer.probe_media_paths([str(src)]))
    assert media[str(src)]["video_start"] == pytest.approx(1.0, abs=0.01)
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0.2, "out": 1.4}]
    errors = [i["message"] for i in comp_mod.validate(comp, media_info=media) if i["level"] == "error"]
    assert errors == ["the picture of late.mkv starts 1.00 s into the file, after its sound: a clip from "
                      "0.2 s has no picture there. Set 'in' to 1 or later"]
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 1.2, "out": 2.4}]
    out = tmp_path / "after.mp4"
    _render(out, comp)
    assert _streams(out)["video"] == pytest.approx(1.2, abs=0.02)


def test_a_short_picture_is_never_done(tmp_path, monkeypatch):
    """Should a clip without picture get past the check, the render answers
    an error with the lengths, never done."""
    import fftools
    src = _late_picture(tmp_path)
    monkeypatch.setattr(renderer, "video_start", lambda raw, vs: 0.0)
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0.2, "out": 0.8},
                                  {"src": str(src), "in": 1.2, "out": 2.4}]
    with pytest.raises(ValueError, match=r"came out 1\.20 s long, 0\.60 s short of the 1\.80 s"):
        _render(tmp_path / "short.mp4", comp)
    assert fftools.picture_seconds({"streams": [{"codec_type": "video", "duration": "N/A"}]}) is None


@pytest.fixture(scope="module")
def black_white(tmp_path_factory):
    root = tmp_path_factory.mktemp("bw")
    for name in ("black", "white"):
        _ff("-f", "lavfi", "-i", f"color=c={name}:s=160x90:r=30:d=4", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", str(root / f"{name}.mp4"))
    return str(root / "black.mp4"), str(root / "white.mp4")


def _first_change(frames, at):
    means = [float(f.mean()) for f in frames]
    base = means[max(0, at - 3)]
    return next(k for k in range(max(0, at - 3), len(means)) if abs(means[k] - base) > 3)


@pytest.mark.parametrize(("ttype", "fps"), [
    *((kind, 30) for kind in ("fade", "whip_left", "slideleft", "luma_wipe", "zoomin", "wipeleft", "fadeblack")),
    *((kind, rate) for kind in ("fade", "whip_left") for rate in (25, 29.97, 50, 60))])
def test_an_overlap_after_twelve_cuts_starts_on_its_frame(tmp_path, black_white, ttype, fps):
    """The same join after twelve cuts of 1.55 s and after none: it starts on
    the frame the timeline names and the picture is as long. Each cut's
    concat truncates a 1/30 s frame to whole microseconds: left so, after a few
    the overlap's first frame goes to the clip before it, a frame late."""
    black, white = black_white
    found = {}
    for cuts in (0, 12):
        comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": fps})
        comp["tracks"][0]["clips"] = [{"src": black, "in": 0.6, "out": 2.15, "mute": True}
                                      for _ in range(cuts + 1)] + [
            {"src": white, "in": 0.0, "out": 2.0, "mute": True, "transition_in": {"type": ttype, "duration": 0.5}}]
        timeline = comp_mod.compute_timeline(comp, {})
        out = tmp_path / f"after{cuts}.mp4"
        _render(out, comp)
        frames = _gray(out, 160, 90)
        start = comp_mod.frames_for(timeline["base"][-1]["start"], fps)
        found[cuts] = (_first_change(frames, start) - start,
                       len(frames) - comp_mod.frames_for(timeline["duration"], fps))
    assert found[12] == found[0] and found[0][1] == 0, found


@pytest.mark.parametrize(("fps", "kind"), [(30, "mp4"), (29.97, "mp4"), (60, "mp4"), (30, "webm"), (60, "webm")])
def test_a_video_overlay_from_zero_shows_its_own_frame_after_cuts(tmp_path, black_white, fps, kind):
    """A counter clip (frame n lights column n) overlaid from 0 over eight
    cuts: every frame shows the counter's own frame. With its times left as
    they come, at 30 fps it shows the frame before on 238 of 300. A WebM (a
    motion clip with alpha, a label track) keeps its times in whole
    milliseconds: with no lead at 0 a frame rounded up comes a frame late, and
    a shot's label misses its cut frame."""
    import numpy as np
    counter = tmp_path / f"counter.{kind}"
    codec = (["-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", "-pix_fmt", "yuv444p"] if kind == "mp4"
             else ["-c:v", "libvpx-vp9", "-lossless", "1", "-deadline", "realtime", "-pix_fmt", "yuv444p"])
    _ff("-f", "lavfi", "-i", f"color=c=black:s=160x90:r={fps}:d=12,format=gray,"
        "geq=lum='if(eq(X,mod(N,160)),255,0)'", *codec, str(counter))
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": fps})
    comp["tracks"][0]["clips"] = [{"src": black_white[0], "in": 0.6, "out": 2.15, "mute": True}
                                  for _ in range(8)]
    comp["tracks"].append({"kind": "overlay", "clips": [{"src": str(counter), "in": 0, "out": 10, "start": 0}]})
    out = tmp_path / "counter-over.mp4"
    _render(out, comp)
    frames = _gray(out, 160, 90)
    off = [k for k in range(min(len(frames), 300)) if int(np.argmax(frames[k][45])) != k % 160]
    assert off == []


@pytest.mark.parametrize("fps", [60, 29.97])
def test_a_video_overlay_shows_its_own_frames_across_dissolves(tmp_path, black_white, fps):
    """A counter clip from 3.1 s over five dissolves of 0.31 s: every frame
    shows the counter's own frame. Out of an xfade at 60 fps one frame in
    three sits a microsecond short of the grid: with no quarter-frame lead
    the counter showed its previous frame there."""
    import numpy as np
    counter = tmp_path / "counter.mp4"
    _ff("-f", "lavfi", "-i", f"color=c=black:s=160x90:r={fps}:d=4,format=gray,"
        "geq=lum='if(eq(X,mod(N,160)),255,0)'", "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast",
        "-pix_fmt", "yuv444p", str(counter))
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": fps})
    comp["tracks"][0]["clips"] = [{"src": black_white[0], "in": 0.6, "out": 2.15, "mute": True}
                                  for _ in range(6)]
    for clip in comp["tracks"][0]["clips"][1:]:
        clip["transition_in"] = {"type": "dissolve", "duration": 0.31}
    comp["tracks"].append({"kind": "overlay", "clips": [{"src": str(counter), "in": 0, "out": 1.5,
                                                         "start": 3.1}]})
    out = tmp_path / "counter-dissolves.mp4"
    _render(out, comp)
    frames = _gray(out, 160, 90)
    first = comp_mod.frames_for(3.1, fps)
    off = [k for k in range(first, first + comp_mod.frames_for(1.5, fps))
           if int(np.argmax(frames[k][45])) != k - first]
    assert off == []
