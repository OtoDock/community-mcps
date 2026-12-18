"""Painting out a mark from a mask picture (edit/inpaint.py): the rules, the
painted copy a render reads in place of the source's video, its cache, and
its stop."""

import asyncio
import io
import subprocess

import pytest

from conftest import HAVE_FFMPEG, same_path

import composition as comp_mod
import renderer
import slowmo
from edit import inpaint

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
MEDIA = {"a.mp4": {"duration": 4.0, "has_video": True, "has_audio": True}}


def _comp(clip, kind="video"):
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    if kind == "video":
        comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 4, **clip}]
    else:
        comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 4}]
        comp["tracks"].append({"kind": "audio", "clips": [{"src": "a.mp4", "start": 0, **clip}]})
    return comp


@pytest.mark.parametrize(("clip", "kind", "message"), [
    ({"inpaint": "mask.png"}, "video", 'inpaint is {"mask": "mask.png"'),
    ({"inpaint": {"mask": "m.png", "feather": 2}}, "video", "unknown inpaint keys ['feather']"),
    ({"inpaint": {"mask": "m.png", "radius": 40}}, "video", "radius must be 1–20"),
    ({"inpaint": {"mask": "gone.png"}}, "video", "mask not found: gone.png"),
    ({"inpaint": {"mask": "m.png"}}, "audio", "inpaint applies to a video clip"),
    ({"inpaint": {"mask": "m.png"}, "out": 700}, "video", "a clip of 600 s at most"),
])
def test_bad_inpaint_is_said(clip, kind, message):
    media = {"a.mp4": {**MEDIA["a.mp4"], "duration": 900.0}}
    issues = comp_mod.validate(_comp(clip, kind), media_info=media,
                               exists=lambda p: p != "gone.png")
    assert any(message in i["message"] and i["level"] == "error" for i in issues), issues


@pytest.mark.parametrize("transfer", ["arib-std-b67", "smpte2084"])
def test_an_hdr_source_may_be_painted(transfer):
    """The copy has the source's colours (test_framepass.py)."""
    media = {"a.mp4": {**MEDIA["a.mp4"], "width": 1920, "height": 1080, "pix_fmt": "yuv420p10le", "color": {
        "color_space": "bt2020nc", "color_transfer": transfer, "color_primaries": "bt2020"}}}
    issues = comp_mod.validate(_comp({"inpaint": {"mask": "m.png"}}), media_info=media, exists=lambda p: True)
    assert not [i for i in issues if i["level"] == "error"], issues


def test_the_mask_is_a_path_the_composition_names():
    comp = _comp({"inpaint": {"mask": "masks/logo.png"}})
    assert "masks/logo.png" in comp_mod.media_paths(comp)
    clip = comp["tracks"][0]["clips"][0]
    inpaint.rewrite_paths(clip, {"masks/logo.png": "/agents/ag/workspace/masks/logo.png"})
    assert clip["inpaint"]["mask"] == "/agents/ag/workspace/masks/logo.png"


@pytest.fixture
def cache(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("cache")
    monkeypatch.setattr(slowmo, "CACHE_DIR", folder)
    from shared import own_folder
    own_folder(folder)
    return folder


@pytest.fixture
def marked(tmp_path):
    """A grey clip with a white square at 100,100 (40x40) and a tone, and
    the mask of the square."""
    from PIL import Image

    from fftools import FFMPEG
    src = tmp_path / "mark.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=gray:s=320x180:r=30:d=2", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=2", "-vf",
                    "drawbox=x=100:y=100:w=40:h=40:color=white:t=fill", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(src)], check=True, timeout=60)
    mask = Image.new("L", (160, 90))                 # half size: stretched to the frame
    mask.paste(255, (48, 48, 72, 72))
    mask.save(tmp_path / "mask.png")
    return src, tmp_path / "mask.png"


@needs_ffmpeg
def test_a_painted_clip_loses_its_mark_and_keeps_its_sound(marked, cache, tmp_path):
    from PIL import Image

    from fftools import FFMPEG, audio_stream, probe
    src, mask = marked
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0.5, "out": 2.0,
                                   "inpaint": {"mask": str(mask)}}]
    path = tmp_path / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / "out.mp4"
    result = asyncio.run(renderer.render_composition(str(path), same_path, mode="preview",
                                                     output_path=str(out)))
    assert abs(result["duration"] - 1.5) < 0.1
    assert any("inpaint: 1 painted" in w["message"] for w in result["warnings"])
    assert audio_stream(asyncio.run(probe(str(out)))) is not None
    frame = tmp_path / "f.png"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", "0.5", "-i", str(out),
                    "-frames:v", "1", str(frame)], check=True, timeout=60)
    r, g, b = Image.open(frame).convert("RGB").getpixel((120, 120))
    assert max(r, g, b) < 170                         # grey, no longer the white mark

    # The second render reads the painted copy from the cache.
    again = asyncio.run(renderer.render_composition(str(path), same_path, mode="preview",
                                                    output_path=str(tmp_path / "again.mp4")))
    assert any("0 painted, 1 reused" in w["message"] for w in again["warnings"])
    assert len(list(cache.glob("mezz-paint-*.mp4"))) == 1


@needs_ffmpeg
def test_a_stop_ends_the_painting_and_leaves_no_copy(marked, cache, monkeypatch):
    from shared import Stop, Stopped
    src, mask = marked
    stop = Stop()
    stop.set()
    with pytest.raises(Stopped):
        inpaint._paint(str(src), (0.0, 2.0), str(mask), 3, 30.0, {"width": 320, "height": 180},
                       str(cache / "x.mp4"), stop=stop)
    assert not list(cache.iterdir())

    def stopped(src, span, mask, radius, rate, mi, out, *, stop):
        with open(out, "wb") as fh:              # half a copy written, then the stop
            fh.write(b"partial")
        raise Stopped
    monkeypatch.setattr(inpaint, "_paint", stopped)
    mi = {"width": 320, "height": 180, "fps": 30.0}
    with pytest.raises(Stopped):
        asyncio.run(inpaint.ensure_inpainted(str(src), (0.0, 2.0), str(mask), 3, mi, 30.0))
    assert not list(cache.glob("*mezz-paint-*"))


@needs_ffmpeg
def test_a_paint_claims_its_measured_memory(marked, cache, monkeypatch):
    import fftools
    src, mask = marked
    claims = []
    real = fftools.heavy_run

    def recording(claim=None):
        claims.append(claim)
        return real(claim)
    monkeypatch.setattr(fftools, "heavy_run", recording)
    mi = {"width": 320, "height": 180, "fps": 30.0, "rotation": -90}
    asyncio.run(inpaint.ensure_inpainted(str(src), (0.0, 1.0), str(mask), 3, mi, 30.0))
    frame = 180 * 320 * 1.5
    assert claims == [inpaint.claim_bytes(mi)] == [200e6 + inpaint.CLAIM_FRAMES * frame]
    # An HDR source's frames hold 10 bits, two bytes a sample.
    hlg = {**mi, "pix_fmt": "yuv420p10le", "color": {"color_transfer": "arib-std-b67"}}
    assert inpaint.claim_bytes(hlg) == 200e6 + inpaint.CLAIM_FRAMES * frame * 2


def test_a_mask_bigger_than_any_frame_is_refused_before_it_decodes(tmp_path):
    from PIL import Image
    huge = tmp_path / "huge.png"
    Image.new("L", (9000, 9000)).save(huge)          # a few kB on disk, 81 MB decoded
    with pytest.raises(ValueError, match="make it the frame's size"):
        inpaint._read_mask(str(huge))


@needs_ffmpeg
def test_render_frames_shows_the_painted_clip(marked, cache, tmp_path):
    from PIL import Image
    src, mask = marked
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0, "out": 2,
                                   "inpaint": {"mask": str(mask)}}]
    path = tmp_path / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    png, _ = asyncio.run(renderer.render_frames(str(path), same_path, [1.0], columns=1))
    picture = Image.open(io.BytesIO(png)).convert("RGB")
    # One frame, scaled to the grid's cell: the mark's middle is still grey.
    w, h = picture.size
    r, g, b = picture.getpixel((round(w * 120 / 320), round(h * 120 / 180)))
    assert max(r, g, b) < 170


@needs_ffmpeg
def test_a_variable_rate_clip_keeps_its_timing_when_painted(cache, tmp_path):
    """Two seconds at 30 fps then two at 15, a square moving 100 px a
    second: the painted copy shows the square where the source does."""
    from PIL import Image

    from fftools import FFMPEG
    parts = []
    for n, rate in enumerate((30, 15)):
        part = tmp_path / f"part{n}.mp4"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c=gray:s=640x180:r={rate}:d=2", "-f", "lavfi", "-i",
                        f"color=c=white:s=40x40:r={rate}:d=2", "-filter_complex",
                        f"[0][1]overlay=x='10+100*(t+{2 * n})':y=70", "-c:v", "libx264",
                        "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(part)],
                       check=True, timeout=60)
        parts.append(part)
    listing = tmp_path / "parts.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts))
    vfr = tmp_path / "vfr.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                    "-i", str(listing), "-c", "copy", str(vfr)], check=True, timeout=60)
    corner = Image.new("L", (640, 180))
    corner.paste(255, (600, 150, 630, 175))           # far from the square
    corner.save(tmp_path / "corner.png")

    def square_at(path, t):
        png = tmp_path / f"at{t}.png"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", str(t), "-i",
                        str(path), "-frames:v", "1", str(png)], check=True, timeout=60)
        row = Image.open(png).convert("L")
        white = [x for x in range(640) if row.getpixel((x, 90)) > 200]
        return white[0] if white else None
    comp = comp_mod.new_composition({"width": 640, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(vfr), "in": 0, "out": 4,
                                   "inpaint": {"mask": str(tmp_path / "corner.png")}}]
    path = tmp_path / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / "painted.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="preview", output_path=str(out)))
    for t in (0.5, 2.5, 3.5):
        assert abs(square_at(out, t) - (10 + 100 * t)) <= 8, t


def test_the_compiler_reads_the_painted_copy_from_its_start():
    from compiler import compile_render
    comp = _comp({"in": 1.5, "out": 3.5})
    comp["tracks"][0]["clips"][0]["_inpaint"] = {"src": "/cache/mezz-paint-x.mp4", "start": 1.5}
    plan = compile_render(comp, MEDIA, mode="preview", streams="v")
    assert [p for _, p in plan.inputs] == ["/cache/mezz-paint-x.mp4"]
    assert "trim=start=0:end=2" in plan.graph
