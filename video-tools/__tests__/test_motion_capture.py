"""The fast capture of a motion clip, its fallback to screenshots, and the
colours every capture path writes.

The fast way draws the page into a canvas and encodes it in the page; a page
it cannot take, and a transparent clip, keep the screenshot path, and the
answer says so. Nothing the fast way makes differs from the screenshot way.
An MP4 or WebM is BT.709 at limited range; a GIF or WebP is made from RGB.
"""

import asyncio
import json
import math
import subprocess
import time

import pytest

from conftest import HAVE_FFMPEG, same_path

import fftools
import motion
from motion_engine import capture as capture_mod
from test_motion_contract import needs_browser


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch):
    monkeypatch.setattr(motion, "_resolve_path", same_path)


# --- the parts ----------------------------------------------------------------------


@pytest.mark.parametrize(("size", "fps", "codec"), [
    ((640, 360), 30, "avc1.64001E"), ((1280, 720), 30, "avc1.64001F"), ((1920, 1080), 30, "avc1.640028"),
    ((1920, 1080), 60, "avc1.64002A"), ((3840, 2160), 30, "avc1.640033"), ((4096, 4096), 60, "avc1.64003C"),
])
def test_the_codec_names_the_lowest_level_the_clip_fits(size, fps, codec):
    assert capture_mod.codec_for(*size, fps) == codec


def test_only_the_encoders_stated_colour_is_read_as_the_stream():
    assert capture_mod.stream_colour_ok({"fullRange": True, "matrix": "bt709", "primaries": "bt709",
                                         "transfer": "iec61966-2-1"})
    for other in ({"fullRange": False, "matrix": "bt709"}, {"fullRange": True, "matrix": "smpte170m"}, {}, None):
        assert not capture_mod.stream_colour_ok(other), other


def _sink(folder, frame_bytes=1, fps=1):
    sink = capture_mod.Sink(folder, 16, 16, fps)
    sink.frame_bytes = frame_bytes
    return sink


def test_the_sink_writes_batches_in_their_order_up_to_its_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(capture_mod, "STREAM_FLOOR", 0)
    sink = _sink(tmp_path)
    sink.frames = 2
    assert sink.take("0", b"abcd") == 204 and sink.take("1", b"ef") == 204
    assert sink.take("check", b"png") == 204 and sink.take("check", b"again") == 409
    assert sink.take("last", b"end") == 204 and sink.last == b"end"
    assert sink.check == b"png" and sink.received == 6
    assert sink.take("3", b"g") == 409 and sink.error == "the page sent batch 3 where 2 was due"
    assert sink.take("2", b"g") == 409, "a sink that refused once takes nothing more"
    assert (tmp_path / capture_mod.STREAM_NAME).read_bytes() == b"abcdef"


def test_the_streams_cap_grows_with_the_frames_encoded_so_far(tmp_path, monkeypatch):
    """Eight times a frame's bytes for each frame so far, at least a
    second's: a stream far over its rate is stopped early."""
    monkeypatch.setattr(capture_mod, "STREAM_FLOOR", 0)
    sink = _sink(tmp_path, frame_bytes=1, fps=2)
    sink.frames = 1
    assert sink.cap == 16
    assert sink.take("0", b"x" * 17) == 413 and sink.error == "the stream grew past 0 MB in 1 frames"
    later = _sink(tmp_path / "later", frame_bytes=1, fps=2)
    (tmp_path / "later").mkdir()
    later.frames = 4
    assert later.cap == 32 and later.take("0", b"x" * 17) == 204


def test_a_short_stream_is_refused_at_its_end(tmp_path):
    """The page says it sent more than arrived: the clip is not made from
    what came."""
    class Page:
        async def evaluate(self, script, *args):
            return {"bytes": 10, "frames": 1, "colorSpace": capture_mod.STREAM_COLOUR, "queueMax": 0, "page": ""}
    sink = _sink(tmp_path)
    sink.received = 5
    with pytest.raises(capture_mod.FastRefused, match="the stream did not arrive whole") as refused:
        asyncio.run(capture_mod.finish(Page(), sink))
    assert not refused.value.page_fault


def test_a_stream_in_another_colour_is_refused_as_the_browsers_doing(tmp_path):
    class Page:
        async def evaluate(self, script, *args):
            return {"bytes": 5, "frames": 1, "colorSpace": {"fullRange": False, "matrix": "bt709"}, "queueMax": 0,
                    "page": ""}
    sink = _sink(tmp_path)
    sink.received = 5
    with pytest.raises(capture_mod.FastRefused, match="the browser's encoder wrote colours the tool does not read"
                       ) as refused:
        asyncio.run(capture_mod.finish(Page(), sink))
    assert not refused.value.page_fault


def test_psnr_is_infinite_for_one_picture_and_falls_with_the_difference():
    from io import BytesIO
    from PIL import Image

    def png(value):
        out = BytesIO()
        Image.new("RGB", (8, 8), (value, value, value)).save(out, "PNG")
        return out.getvalue()
    assert capture_mod.psnr(png(100), png(100)) == math.inf
    assert capture_mod.psnr(png(100), png(101)) == pytest.approx(48.13, abs=0.01)
    assert capture_mod.psnr(png(0), png(255)) == 0.0


def test_a_frames_folder_says_what_the_capture_left(tmp_path):
    assert capture_mod.source_of(tmp_path) == "png"
    (tmp_path / "f00000.jpg").write_bytes(b"")
    assert capture_mod.source_of(tmp_path) == "jpeg"
    (tmp_path / capture_mod.STREAM_NAME).write_bytes(b"")
    assert capture_mod.source_of(tmp_path) == "stream"


# --- clips --------------------------------------------------------------------------

_MOVING = ("<!doctype html><html><head><style>body{margin:0;background:#101820}"
           ".b{position:absolute;left:40px;top:120px;width:120px;height:80px;background:#ff7a1a;border-radius:12px}"
           "</style></head><body><div class=b id=b></div><script>"
           "window.vtRender = (t) => { document.getElementById('b').style.transform = `translateX(${t * 300}px)`; };"
           "</script></body></html>")
# A page the canvas cannot draw the same: its rule for the box names the
# body as the box's parent.
_CHILD_RULE = ("<!doctype html><html><head><style>body{margin:0;background:#000}"
               "body > .b{position:absolute;inset:40px;background:#fff}</style></head>"
               "<body><div class=b></div><script>window.vtRender = () => {};</script></body></html>")
# A page whose rule asks the body for a child: no rule the fast way reads
# names it, and the canvas's first frame is held against the page's.
_HAS_RULE = ("<!doctype html><html><head><style>body{margin:0;background:#000}"
             ".b{position:absolute;inset:40px;background:#888}body:has(> .b) .b{background:#f00}</style></head>"
             "<body><div class=b></div><script>window.vtRender = () => {};</script></body></html>")
_FRAME = ("<!doctype html><html><body style='margin:0;background:#222'><iframe srcdoc='<p>x</p>'></iframe>"
          "<script>window.vtRender = () => {};</script></body></html>")
# A page that rewrites its body halfway: the canvas goes with it, and the
# fast way stops there.
_REWRITES = ("<!doctype html><html><body style='margin:0;background:#123'><div id=b></div><script>"
             "window.vtRender = (t) => { if (t >= 0.5 && !window.done) { window.done = true;"
             " document.body.innerHTML = '<div style=\"width:50px;height:50px;background:#f80\"></div>'; } };"
             "</script></body></html>")
# Solid patches of known colours, for the colour each path writes: near
# black and near white show a range read wrong.
_COLOURS = ["#ff0000", "#00ff00", "#0000ff", "#ff7a1a", "#808080", "#ffffff", "#1a73e8", "#0f1115", "#101010",
            "#f0f0f0"]
_PATCHES = "".join(
    f"<div style='position:absolute;left:{(i % 5) * 64}px;top:{(i // 5) * 90}px;width:64px;height:90px;"
    f"background:{c}'></div>" for i, c in enumerate(_COLOURS))
_PATCH_PAGE = f"<!doctype html><html><body style='margin:0'>{_PATCHES}<script>window.vtRender = () => {{}};</script></body></html>"


def _render(tmp_path, name, **args):
    out = tmp_path / name
    text = asyncio.run(motion.handle_render_motion_clip({"output_path": str(out), **args}))
    assert text.startswith("Rendered motion clip:"), text
    return out, text


def _stream_info(path):
    raw = subprocess.run([fftools.FFPROBE, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,nb_read_frames,duration,color_range,color_space,color_primaries,"
                          "color_transfer", "-of", "json", str(path)], capture_output=True, text=True, check=True)
    return json.loads(raw.stdout)["streams"][0]


def _rgb_frames(path, width, height):
    """Every frame of a clip as RGB rows, decoded by its tags."""
    raw = subprocess.run([fftools.FFMPEG, "-loglevel", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24",
                          "-"], capture_output=True, check=True).stdout
    size = width * height * 3
    return [raw[i:i + size] for i in range(0, len(raw), size)]


needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


@needs_browser
@needs_ffmpeg
def test_an_opaque_clip_takes_the_fast_way_and_lands_whole_tagged_and_seekable(tmp_path):
    """Limited range like every clip, and a key frame every two seconds."""
    out, text = _render(tmp_path, "fast.mp4", html=_MOVING, width=320, height=240, fps=10, duration=5)
    assert "Captured with screenshots" not in text
    info = _stream_info(out)
    assert (info["width"], info["height"], info["nb_read_frames"]) == (320, 240, "50")
    assert float(info["duration"]) == pytest.approx(5.0, abs=1e-3)
    assert (info["color_space"], info["color_primaries"], info["color_transfer"], info["color_range"]) == \
        ("bt709", "bt709", "bt709", "tv")
    flags = subprocess.run([fftools.FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=flags",
                            "-of", "csv=p=0", str(out)], capture_output=True, text=True, check=True).stdout.split()
    assert [i for i, flag in enumerate(flags) if flag.startswith("K")] == [0, 20, 40]


@needs_browser
@needs_ffmpeg
def test_the_fast_clip_stays_near_the_screenshots_of_the_same_page(tmp_path):
    """The stream against the page's own screenshots, frame by frame."""
    out, _ = _render(tmp_path, "fast.mp4", html=_MOVING, width=320, height=240, fps=10, duration=1)
    shots = tmp_path / "shots"
    shots.mkdir()

    async def screenshots():
        doc = await motion._prepare_page_doc(_MOVING, None)
        await motion._capture_frames(doc, shots, 320, 240, 10, 1.0, False, deadline=time.monotonic() + 120)
    asyncio.run(screenshots())
    log = subprocess.run([fftools.FFMPEG, "-hide_banner", "-i", str(out), "-framerate", "10", "-i",
                          str(shots / "f%05d.png"), "-lavfi", "[0:v]format=rgb24[a];[1:v]format=rgb24[b];[a][b]psnr",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    least = float(next(line for line in log.splitlines() if "PSNR" in line).split("min:")[1].split()[0])
    assert least >= 36.0, log


_ADVICE = "A page drawn from t that leaves its root, its body and the scroll alone, with no frames, takes the fast way."


@needs_browser
@needs_ffmpeg
@pytest.mark.parametrize(("page", "said", "loads"), [
    (_FRAME, "Captured with screenshots, the slower way: the page holds a frame.", 1),
    (_CHILD_RULE, "Captured with screenshots, the slower way: a style rule names the body or the root as a parent "
                  "(body > .b).", 1),
    (_REWRITES, "Captured with screenshots, the slower way: the page took the canvas out of its body at frame 15, "
                "which the canvas does not draw.", 2),
    (_HAS_RULE, "Captured with screenshots, the slower way: the canvas drew the page's first frame differently (",
     2),
], ids=["frame", "child-rule", "stopped-halfway", "drawn-differently"])
def test_a_page_the_fast_way_cannot_take_is_captured_with_screenshots_and_the_answer_says_why(tmp_path, monkeypatch,
                                                                                            page, said, loads):
    """A refusal before the page moved goes on in the same page; one after
    it loads the page again."""
    contexts = []
    real = motion._page_context

    async def counted(*args, **kwargs):
        contexts.append(1)
        return await real(*args, **kwargs)
    monkeypatch.setattr(motion, "_page_context", counted)
    out, text = _render(tmp_path, "back.mp4", html=page, width=320, height=180, fps=30, duration=1)
    assert said in text and _ADVICE in text, text
    assert len(contexts) == loads
    info = _stream_info(out)
    assert info["nb_read_frames"] == "30" and (info["color_space"], info["color_range"]) == ("bt709", "tv")


# Pages that each touch what the canvas does not draw after frame 0. Their
# fast clips must be the screenshot way's, frame by frame.
_BODY_PAGES = {
    "scroll-js": "<!doctype html><html><body style='margin:0;background:#000'><div style='height:180px;background:#f00'>"
                 "</div><div style='height:180px;background:#0f0'></div><div style='height:180px;background:#00f'></div>"
                 "<script>window.vtRender = (t) => { window.scrollTo(0, Math.round(300*t)); };</script></body></html>",
    "body-class-js": "<!doctype html><html><head><style>body{margin:0;background:#000}body.two{background:#fff}"
                     ".b{width:40px;height:40px;background:#888}</style></head><body><div class=b></div><script>"
                     "window.vtRender = (t) => { document.body.classList.toggle('two', t >= 0.5); };</script></body></html>",
    "body-bg-js": "<!doctype html><html><body style='margin:0;background:#000'><div style='width:40px;height:40px;"
                  "background:#fff'></div><script>window.vtRender = (t) => { document.body.style.background = "
                  "`rgb(${Math.round(255*t)},0,0)`; };</script></body></html>",
    "root-bg-js": "<!doctype html><html style='background:#000'><body style='margin:0'><div style='width:40px;"
                  "height:40px;background:#fff'></div><script>window.vtRender = (t) => { "
                  "document.documentElement.style.background = `rgb(0,${Math.round(255*t)},0)`; };</script></body></html>",
    "body-bg-css": "<!doctype html><html><head><style>body{margin:0;background:#000;animation:g 1s linear forwards}"
                   "@keyframes g{to{background:#0000ff}}</style></head><body><div style='width:40px;height:40px;"
                   "background:#fff'></div></body></html>",
    "late-child-rule": "<!doctype html><html><head><style>body{margin:0;background:#000}.card{position:absolute;"
                       "inset:40px;background:#00f;opacity:0}body > .card{background:#f00}</style></head><body>"
                       "<div class=card id=c></div><script>window.vtRender = (t) => { "
                       "document.getElementById('c').style.opacity = t >= 0.5 ? 1 : 0; };</script></body></html>",
    "body-padding-js": "<!doctype html><html><body style='margin:0;background:#000'><div style='width:40px;height:40px;"
                       "background:#fff'></div><script>window.vtRender = (t) => { document.body.style.paddingLeft = "
                       "`${Math.round(200*t)}px`; };</script></body></html>",
    "first-child-js": "<!doctype html><html><body style='margin:0;background:#000'><div style='width:40px;height:40px;"
                      "background:#fff'></div><script>window.vtRender = (t) => { document.body.firstElementChild"
                      ".style.transform = `translateX(${Math.round(200*t)}px)`; };</script></body></html>",
    # A child's class turns a rule of the body on: caught by the last frame.
    "late-has-rule": "<!doctype html><html><head><style>body{margin:0;background:#000}body:has(> .on)"
                     "{background:#fff}.b{width:40px;height:40px;background:#888}</style></head><body><div class=b id=b>"
                     "</div><script>window.vtRender = (t) => { document.getElementById('b').classList.toggle('on', "
                     "t >= 0.5); };</script></body></html>",
    "child-selector-js": "<!doctype html><html><body style='margin:0;background:#000'><div class=b style='width:40px;"
                         "height:40px;background:#fff'></div><script>window.vtRender = (t) => { "
                         "document.querySelector('body > .b').style.transform = `translateX(${Math.round(200*t)}px)`; };"
                         "</script></body></html>",
}


@needs_browser
@needs_ffmpeg
@pytest.mark.parametrize("name", list(_BODY_PAGES))
def test_a_page_that_touches_its_body_root_or_scroll_comes_out_as_its_screenshots(tmp_path, name):
    """No frame of the clip is far from the screenshot way's: the fast way
    stopped and said so, or drew the same."""
    page = _BODY_PAGES[name]
    out, text = _render(tmp_path, "clip.mp4", html=page, width=320, height=180, fps=10, duration=1)
    assert "Captured with screenshots" in text, text
    shots = tmp_path / "shots"
    shots.mkdir()

    async def screenshots():
        doc = await motion._prepare_page_doc(page, None)
        await motion._capture_frames(doc, shots, 320, 180, 10, 1.0, False, deadline=time.monotonic() + 120)
    asyncio.run(screenshots())
    log = subprocess.run([fftools.FFMPEG, "-hide_banner", "-i", str(out), "-framerate", "10", "-i",
                          str(shots / "f%05d.png"), "-lavfi", "[0:v]format=rgb24[a];[1:v]format=rgb24[b];[a][b]psnr",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    least = float(next(line for line in log.splitlines() if "PSNR" in line).split("min:")[1].split()[0])
    assert least >= 30.0, (name, text, log[-300:])


@needs_browser
@needs_ffmpeg
def test_a_page_that_fails_once_in_the_canvas_is_rendered_by_screenshots(tmp_path):
    """Its frame finds no box as the body's child once the box is in the
    canvas: the screenshot way renders it, and the answer names why."""
    _, text = _render(tmp_path, "clip.mp4", html=_BODY_PAGES["child-selector-js"], width=320, height=180, fps=10,
                      duration=0.5)
    assert "Captured with screenshots, the slower way: the page failed once it was drawn into a canvas (" in text


@needs_browser
@needs_ffmpeg
def test_the_screenshot_path_after_a_stop_halfway_draws_the_whole_clip_again(tmp_path):
    """Frame 20 is after the rewrite: the box the page put in its body."""
    out, _ = _render(tmp_path, "back.mp4", html=_REWRITES, width=320, height=180, fps=30, duration=1)
    frames = _rgb_frames(out, 320, 180)
    assert len(frames) == 30
    first, late = frames[0], frames[20]
    assert abs(first[0] - 0x11) < 6 and abs(first[2] - 0x33) < 6
    assert late[0] > 220 and 100 < late[1] < 160, late[:3]


@needs_browser
@needs_ffmpeg
def test_a_fallback_after_part_of_the_stream_arrived_encodes_the_screenshots_alone(tmp_path, monkeypatch):
    """The fast way stops at frame 5 once a batch of its stream is on disk:
    the clip is the screenshots', whole, not the stream's start."""
    real = capture_mod.frame

    async def stops(page, n, sink):
        if n == 5:
            sink.path.write_bytes(sink.path.read_bytes() if sink.path.exists() else b"\x00\x00\x00\x01" * 64)
            raise capture_mod.FastRefused("the page's encoder stopped at frame 5")
        await real(page, n, sink)
    monkeypatch.setattr(capture_mod, "frame", stops)
    out, text = _render(tmp_path, "back.mp4", html=_MOVING, width=320, height=240, fps=10, duration=1)
    assert "the page's encoder stopped at frame 5" in text
    info = _stream_info(out)
    assert info["nb_read_frames"] == "10" and info["color_range"] == "tv"


@needs_browser
@needs_ffmpeg
def test_a_transparent_clip_keeps_the_screenshot_path_and_says_so(tmp_path):
    """The box is opaque and the rest of the frame clear, in the clip."""
    out, text = _render(tmp_path, "alpha.webm", html=_MOVING.replace("background:#101820", ""),
                        width=320, height=240, fps=10, duration=0.5, transparent=True)
    assert "Captured with screenshots, the slower way: a transparent clip keeps its alpha only so." in text
    assert "takes the fast way" not in text
    assert "(alpha)" in text
    raw = subprocess.run([fftools.FFMPEG, "-loglevel", "error", "-c:v", "libvpx-vp9", "-i", str(out), "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "rgba", "-"], capture_output=True, check=True).stdout
    alpha = lambda x, y: raw[(y * 320 + x) * 4 + 3]  # noqa: E731
    assert alpha(5, 5) == 0 and alpha(100, 160) == 255


_FRAMED_PATCHES = _PATCH_PAGE.replace("<script>", "<iframe hidden></iframe><script>")


@needs_browser
@needs_ffmpeg
@pytest.mark.parametrize(("page", "fmt", "args", "tags"), [
    (_PATCH_PAGE, "mp4", {}, "tv"),
    (_FRAMED_PATCHES, "mp4", {}, "tv"),
    (_PATCH_PAGE, "webm", {}, "tv"),
    (_PATCH_PAGE, "gif", {}, None),
    (_PATCH_PAGE, "webm", {"transparent": True}, "tv"),
    (_FRAMED_PATCHES, "mp4", {"transparent": True, "background": "#000000"}, "tv"),
    (_PATCH_PAGE, "mp4", {"supersample": 2}, "tv"),
], ids=["fast", "jpeg", "fast-webm", "fast-gif", "png-webm", "jpeg-flattened", "fast-2x"])
def test_every_path_shows_the_colours_the_page_drew(tmp_path, page, fmt, args, tags):
    """The clip decoded by its own tags gives back each patch's colour, and
    every video says BT.709 at limited range."""
    out, _ = _render(tmp_path, f"colours.{fmt}", html=page, width=320, height=180, fps=10, duration=0.3,
                     format=fmt, **args)
    if tags:
        info = _stream_info(out)
        assert (info["color_space"], info["color_range"]) == ("bt709", tags)
    frame = _rgb_frames(out, 320, 180)[0]
    for i, colour in enumerate(_COLOURS):
        x, y = (i % 5) * 64 + 32, (i // 5) * 90 + 45
        got = frame[(y * 320 + x) * 3:(y * 320 + x) * 3 + 3]
        want = bytes.fromhex(colour[1:])
        assert max(abs(a - b) for a, b in zip(got, want)) <= 4, (colour, tuple(got))


@needs_browser
@needs_ffmpeg
def test_a_clip_drawn_at_2x_comes_out_at_its_own_size(tmp_path):
    out, text = _render(tmp_path, "twice.mp4", html=_MOVING, width=320, height=240, fps=10, duration=0.5,
                        supersample=2)
    assert "Captured with screenshots" not in text
    info = _stream_info(out)
    assert (info["width"], info["height"], info["nb_read_frames"]) == (320, 240, "5")


@needs_browser
def test_the_screenshot_path_draws_a_2x_clip_at_twice_its_size(tmp_path):
    """A page the fast way cannot take, at 2x: its JPEG frames are drawn at
    the page's device size, as the PNG path's are."""
    from PIL import Image

    async def main():
        doc = await motion._prepare_page_doc(_FRAME, None)
        await motion._capture_frames(doc, tmp_path, 320, 180, 10, 0.2, False, deadline=time.monotonic() + 60,
                                     fast=True, scale=2)
        return doc.refused
    refused = asyncio.run(main())
    assert refused and "the page holds a frame" in refused[0]
    assert Image.open(tmp_path / "f00000.jpg").size == (640, 360)


@needs_browser
@needs_ffmpeg
def test_a_webgl_page_goes_to_screenshots_at_once_and_says_so(tmp_path):
    page = ("<!doctype html><html><head><meta name='vt-needs' content='webgl'></head><body style='margin:0'>"
            "<canvas id=c width=160 height=90></canvas><script>"
            "const gl = document.getElementById('c').getContext('webgl2');"
            "window.vtRender = (t) => { gl.clearColor(t, 0.5, 0.2, 1); gl.clear(gl.COLOR_BUFFER_BIT); };"
            "</script></body></html>")
    _, text = _render(tmp_path, "gl.mp4", html=page, width=160, height=90, fps=10, duration=0.3)
    assert "Captured with screenshots, the slower way: a page that draws with WebGL is pictured only so." in text
    assert "takes the fast way" not in text and "draws this page differently" not in text


def test_supersample_is_one_or_two(tmp_path):
    for bad in (3, 1.5, True, "2"):
        text = asyncio.run(motion.handle_render_motion_clip({
            "html": _MOVING, "duration": 1, "supersample": bad, "output_path": str(tmp_path / "x.mp4")}))
        assert text == "Error: supersample is 1 or 2", bad


@needs_browser
@needs_ffmpeg
def test_a_transparent_clip_at_2x_keeps_its_edges_bright(tmp_path):
    """White shapes and text on a clear page: their edges come down
    premultiplied, so the black under the clear pixels does not darken
    them (straight alpha gave an edge mean of 185 at 2x)."""
    page = ("<!doctype html><html><body style='margin:0'><div style='position:absolute;left:30px;top:30px;width:80px;"
            "height:60px;border-radius:30px;background:#fff'></div><p style='position:absolute;left:140px;top:40px;"
            "margin:0;color:#fff;font:700 28px sans-serif'>Edge</p><script>window.vtRender = () => {};</script>"
            "</body></html>")
    means = {}
    for scale in (1, 2):
        out, _ = _render(tmp_path, f"edges{scale}.webm", html=page, width=320, height=180, fps=10, duration=0.2,
                         transparent=True, supersample=scale)
        raw = subprocess.run([fftools.FFMPEG, "-loglevel", "error", "-c:v", "libvpx-vp9", "-i", str(out), "-frames:v",
                              "1", "-f", "rawvideo", "-pix_fmt", "rgba", "-"], capture_output=True, check=True).stdout
        edges = [raw[i] for i in range(0, len(raw), 4) if 20 <= raw[i + 3] <= 235]
        assert len(edges) > 50
        means[scale] = sum(edges) / len(edges)
    assert means[2] >= 245 and abs(means[2] - means[1]) <= 6, means


def _count_contexts(monkeypatch) -> list:
    contexts = []
    real = motion._page_context

    async def counted(*args, **kwargs):
        contexts.append(1)
        return await real(*args, **kwargs)
    monkeypatch.setattr(motion, "_page_context", counted)
    return contexts


@needs_browser
@needs_ffmpeg
def test_a_browser_that_cannot_encode_the_clip_goes_on_with_screenshots_and_blames_no_page(tmp_path, monkeypatch):
    monkeypatch.setattr(capture_mod, "codec_for", lambda *args: "avc1.FFFFFF")
    contexts = _count_contexts(monkeypatch)
    _, text = _render(tmp_path, "clip.mp4", html=_MOVING, width=320, height=240, fps=10, duration=0.3)
    assert "Captured with screenshots, the slower way: this browser cannot encode avc1.FFFFFF at 320x240 in the page." \
        in text
    assert _ADVICE not in text and len(contexts) == 1


@needs_browser
@needs_ffmpeg
def test_a_page_past_4096_device_pixels_takes_screenshots_before_it_loads(tmp_path, monkeypatch):
    contexts = _count_contexts(monkeypatch)
    _, text = _render(tmp_path, "wide.mp4", html=_MOVING, width=2200, height=200, fps=10, duration=0.2, supersample=2)
    assert "Captured with screenshots, the slower way: the fast way draws at most 4096 device pixels a side." in text
    assert _ADVICE not in text and len(contexts) == 1


def test_the_second_load_after_a_refusal_resolves_its_own_names(tmp_path, monkeypatch):
    """A page the fast way refuses after it moved is loaded again, and that
    load is not frozen: a file only it asks for is served."""
    seen = []

    async def take(browser, doc, out_dir, *args, mode, **kwargs):
        seen.append((mode, doc.frozen))
        doc.frozen = True
        if mode == "fast":
            raise capture_mod.FastRefused("the page scrolls at frame 3, which the canvas does not draw")
        return 3

    class Browser:
        async def close(self):
            pass

    async def launch(p, doc):
        return Browser()
    monkeypatch.setattr(motion, "_take_frames", take)
    monkeypatch.setattr(motion, "_launch_for", launch)

    async def main():
        doc = await motion._prepare_page_doc(_MOVING, None)
        await motion._capture_frames(doc, tmp_path, 320, 240, 10, 0.3, False, deadline=time.monotonic() + 30,
                                     fast=True)
        return doc
    doc = asyncio.run(main())
    assert seen == [("fast", False), ("jpeg", False)]
    assert doc.refused == [capture_mod.fell_back("the page scrolls at frame 3, which the canvas does not draw")]


@needs_browser
@needs_ffmpeg
def test_an_mp4_asked_as_transparent_takes_the_fast_way_over_its_background(tmp_path):
    page = _MOVING.replace("background:#101820", "")
    out, text = _render(tmp_path, "flat.mp4", html=page, width=320, height=240, fps=10, duration=0.3,
                        transparent=True, background="#ff0000", format="mp4")
    assert "Captured with screenshots" not in text
    corner = _rgb_frames(out, 320, 240)[0][(10 * 320 + 10) * 3:(10 * 320 + 10) * 3 + 3]
    assert corner[0] > 245 and corner[1] < 10 and corner[2] < 10, tuple(corner)


@needs_browser
def test_the_fast_way_keeps_the_encoders_backlog_short_and_reads_its_colour(tmp_path):
    async def main():
        doc = await motion._prepare_page_doc(_MOVING, None)
        await motion._capture_frames(doc, tmp_path, 640, 360, 30, 2.0, False, deadline=time.monotonic() + 120,
                                     fast=True)
        return doc
    doc = asyncio.run(main())
    assert not doc.refused, doc.refused
    assert doc.fast_done["queueMax"] <= 3 and doc.fast_done["frames"] == 60
    assert capture_mod.stream_colour_ok(doc.fast_done["colorSpace"])


@needs_browser
def test_a_clip_drawn_at_2x_claims_the_memory_of_its_device_pixels(tmp_path, monkeypatch):
    claims: list[float] = []
    real = motion.heavy_run

    def spy(claim=None):
        claims.append(claim)
        return real(claim)
    monkeypatch.setattr(motion, "heavy_run", spy)
    _render(tmp_path, "twice.mp4", html=_MOVING, width=320, height=240, fps=10, duration=0.2, supersample=2)
    assert claims[0] == motion.capture_claim_bytes(320, 240, 2, fast=True) > motion.capture_claim_bytes(320, 240, 2)
    assert motion.capture_claim_bytes(320, 240, 2) > motion.capture_claim_bytes(320, 240)


@needs_browser
def test_a_still_claims_its_pages_memory_at_the_gate(tmp_path, monkeypatch):
    claims: list[float] = []
    real = motion.heavy_run

    def spy(claim=None):
        claims.append(claim)
        return real(claim)
    monkeypatch.setattr(motion, "heavy_run", spy)
    text = asyncio.run(motion.handle_render_still({"html": _MOVING, "width": 320, "height": 240, "scale": 2,
                                                   "output_path": str(tmp_path / "s.png")}))
    assert text.startswith("Rendered still:"), text
    assert claims == [motion.capture_claim_bytes(320, 240, 2)]


def test_a_browser_that_stops_is_an_answer_not_a_traceback(tmp_path, monkeypatch):
    from playwright.async_api import Error

    async def crashes(*args, **kwargs):
        raise Error("Target page, context or browser has been closed")
    monkeypatch.setattr(motion, "_capture_frames", crashes)
    monkeypatch.setattr(motion, "_capture_still", crashes)
    clip = asyncio.run(motion.handle_render_motion_clip({"html": _MOVING, "duration": 1,
                                                         "output_path": str(tmp_path / "x.mp4")}))
    still = asyncio.run(motion.handle_render_still({"html": _MOVING, "output_path": str(tmp_path / "x.png")}))
    said = motion.BROWSER_STOPPED.format(said="Target page, context or browser has been closed")
    assert clip == still == said


@needs_browser
@needs_ffmpeg
def test_a_page_that_animates_its_body_is_refused_before_it_moves(tmp_path, monkeypatch):
    """The first check, not the last-frame net: one load, and the answer says
    the body is animated."""
    contexts = _count_contexts(monkeypatch)
    _, text = _render(tmp_path, "anim.mp4", html=_BODY_PAGES["body-bg-css"], width=320, height=180, fps=10,
                      duration=0.5)
    assert "Captured with screenshots, the slower way: the page animates its root or its body." in text
    assert len(contexts) == 1


@needs_browser
@needs_ffmpeg
def test_a_page_animated_by_css_keeps_the_fast_way_to_its_last_frame(tmp_path):
    """Putting the page's nodes back starts their CSS animations again: the
    last frame is drawn once more before it is held against the canvas."""
    page = ("<!doctype html><html><head><style>body{margin:0;background:#101820}.b{position:absolute;left:20px;"
            "top:60px;width:60px;height:60px;background:#ff7a1a;animation:go 1s linear both}"
            "@keyframes go{to{transform:translateX(220px)}}</style></head><body><div class=b></div></body></html>")
    _, text = _render(tmp_path, "css.mp4", html=page, width=320, height=180, fps=10, duration=1)
    assert "Captured with screenshots" not in text, text


@needs_browser
@needs_ffmpeg
@pytest.mark.parametrize(("name", "said"), [
    ("body-class-js", "the page changed its <body> at frame 5, which the canvas does not draw."),
    ("root-bg-js", "the page changed its <html> at frame 1, which the canvas does not draw."),
    ("scroll-js", "the page scrolls at frame 0, which the canvas does not draw."),
    ("late-child-js", "the page failed once it was drawn into a canvas ("),
], ids=["body-attribute", "root-attribute", "scroll", "fails-later"])
def test_each_watch_names_what_the_page_did(tmp_path, name, said):
    """Each refusal while the clip runs is the watch's own, not the
    last-frame net's: the answer names what the page did and when."""
    pages = {**_BODY_PAGES, "late-child-js": (
        "<!doctype html><html><body style='margin:0;background:#000'><div class=b style='width:40px;height:40px;"
        "background:#fff'></div><script>window.vtRender = (t) => { if (t >= 0.5) document.querySelector("
        "'body > .b').style.transform = 'translateX(100px)'; };</script></body></html>")}
    _, text = _render(tmp_path, "watched.mp4", html=pages[name], width=320, height=180, fps=10, duration=1)
    assert f"Captured with screenshots, the slower way: {said}" in text, text
