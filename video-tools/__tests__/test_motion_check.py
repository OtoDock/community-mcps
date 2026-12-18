"""check_motion: the rules on frames made here, and the tool on a page and a
rendered clip."""

import asyncio

import pytest
from PIL import Image, ImageDraw

from conftest import HAVE_FFMPEG

import analysis
import motion
import shared
from motion_engine import check as C
from test_motion_contract import needs_browser


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch, tmp_path):
    """As the platform answers: an absolute path beneath the test's folder
    as given, one outside it refused, a relative one in the workspace."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def resolve(path, writing=False):
        path = str(path)
        if not path.startswith("/"):
            return str(workspace / path)
        if not path.startswith(str(tmp_path)):
            raise ValueError(f"Cannot open '{path}': proxy resolve-path 403: outside the agent tree")
        return path
    monkeypatch.setattr(motion, "_resolve_path", resolve)
    monkeypatch.setattr(analysis, "_resolve_path", resolve)
    monkeypatch.setattr(shared, "_resolve_path", resolve)


def _frame(colour="#202020", dot=None):
    picture = Image.new("RGB", (64, 36), colour)
    if dot is not None:
        ImageDraw.Draw(picture).rectangle((dot, 10, dot + 3, 13), fill="#ffffff")
    return picture


def _samples(pictures, step=0.25):
    return [C.Sample(round(i * step, 3), p) for i, p in enumerate(pictures)]


# --- the rules ----------------------------------------------------------------------


def test_a_stretch_where_nothing_moves_for_long_enough_is_frozen():
    moving = [_frame(dot=i * 4) for i in range(4)]
    still = [_frame(dot=12)] * 8
    samples = _samples(moving + still + [_frame(dot=40)])
    assert C.frozen_stretches(samples) == [(0.75, 2.75)]
    # 1.25 s still is under the rule's 1.5 s.
    assert C.frozen_stretches(_samples(moving + [_frame(dot=12)] * 5 + [_frame(dot=40)])) == []
    # A still end counts up to the last frame.
    assert C.frozen_stretches(_samples(moving + still)) == [(0.75, 2.75)]
    # Noise under STILL_LEVELS is no movement.
    noisy = [_frame("#202020"), _frame("#303030")] * 4
    assert C.frozen_stretches(_samples(noisy)) == [(0.0, 1.75)]


def test_a_plain_frame_0_is_named_by_its_colour():
    assert C.plain_colour(_frame("#0f1115")) == "#0f1115"
    assert C.plain_colour(_frame("#0f1115", dot=4)) is None


def test_scenes_start_where_a_frame_changes_whole():
    samples = _samples([_frame("#000000")] * 3 + [_frame("#ffffff")] * 3 + [_frame("#ffffff", dot=5)])
    assert C.scene_starts(samples) == [0.0, 0.75]


def _text(key, text, opacity=1.0, x=200, y=200, w=100, h=30, color="rgb(255, 255, 255)", family="Inter", size=40):
    return {"key": key, "text": text, "x": x, "y": y, "w": w, "h": h, "opacity": opacity, "color": color,
            "family": family, "size": size}


def test_text_shown_for_less_than_its_reading_time_is_found():
    """Five words need 2.0 s; a word needs 0.8 s; shown 1.0 s and 1.0 s."""
    samples = [C.Sample(i / 10, None, [_text(1, "one two three four five"), _text(2, "Hi")] if i < 10 else
                        [_text(2, "Hi", opacity=0.3)]) for i in range(30)]
    assert C.short_texts(samples, 0.1, 3.0) == [("one two three four five", pytest.approx(1.0), 2.0)]
    # A clip shorter than the reading time asks no more than the clip.
    short_clip = [C.Sample(i / 10, None, [_text(1, "one two three four five")]) for i in range(10)]
    assert C.short_texts(short_clip, 0.1, 1.0) == []


def test_elements_outside_their_safe_area_are_named_once():
    samples = [C.Sample(0.0, None, [_text(1, "Edge title", x=40, y=500)],
                        [{"key": 9, "name": "img.logo", "x": 1880, "y": 40, "w": 30, "h": 30, "opacity": 1.0}]),
               C.Sample(0.1, None, [_text(1, "Edge title", x=40, y=500), _text(2, "Inside", x=400, y=400),
                                    _text(3, "Off frame", x=-400, y=400)])]
    found = C.outside_safe(samples, 1920, 1080)
    assert found == [("\"Edge title\"", "80%", 0.0, "left 2%"), ("img.logo", "90%", 0.0, "right 99%, top 4%")]


def test_contrast_is_wcags_ratio():
    assert C.contrast((255, 255, 255), (0, 0, 0)) == pytest.approx(21.0)
    assert C.contrast((119, 119, 119), (255, 255, 255)) == pytest.approx(4.48, abs=0.01)


def test_text_that_stands_out_too_little_is_found_with_its_ratio():
    """What is behind a text is measured from its frame as it is read, and
    kept on the text; the frame is not kept."""
    frame = Image.new("RGB", (640, 360), "#333333")
    texts = [_text(1, "Dim", x=10, y=10, color="rgb(68, 68, 68)", size=30),
             _text(2, "Bright", x=10, y=100, color="rgb(255, 255, 255)", size=30),
             _text(3, "Faint", x=10, y=200, opacity=0.5)]
    C.measure_behind(frame, texts)
    assert texts[0]["behind"] == [51, 51, 51] and "behind" not in texts[2]
    found = C.low_contrast([C.Sample(0.0, None, texts)], 360)
    assert [(text, round(ratio, 2), least) for text, ratio, least, _ in found] == [("Dim", 1.3, 3.0)]
    small = [_text(1, "Grey", x=10, y=10, color="rgb(150, 150, 150)", size=10)]
    C.measure_behind(frame, small)
    assert [least for _, _, least, _ in C.low_contrast([C.Sample(0.0, None, small)], 360)] == [4.5]


def test_the_first_family_of_each_text_is_asked_for_and_generic_ones_are_not():
    samples = [C.Sample(0.0, None, [_text(1, "a", family="\"Playfair Display\", serif"),
                                    _text(2, "b", family="sans-serif"), _text(3, "c", family="Inter, sans-serif"),
                                    _text(4, "d", family="'Playfair Display'")])]
    assert C.first_families(samples) == ["Playfair Display", "Inter"]


# --- the tool -----------------------------------------------------------------------

_TROUBLED = """<!doctype html><html><head><style>
body{margin:0;background:#101418;color:#fff;font:700 40px/1.2 sans-serif}
#flash{position:absolute;left:400px;top:200px;opacity:0}
#edge{position:absolute;left:8px;top:300px;font-size:30px}
#dim{position:absolute;left:400px;top:400px;color:#2a2e33;font-size:30px}
#odd{position:absolute;left:400px;top:520px;font-family:"No Such Font Anywhere",monospace;font-size:30px}
</style></head><body><div id=flash>Read this sentence of seven words</div><div id=edge>Edge</div>
<div id=dim>Dim words</div><div id=odd>Odd font</div><script>
window.vtRender = (t) => {
  document.getElementById('flash').style.opacity = t >= 0.5 && t < 0.9 ? '1' : '0';
};
</script></body></html>"""

_CLEAN = """<!doctype html><html><head><style>
body{margin:0;background:#101418;color:#fff;font:700 48px/1.2 sans-serif}
#t{position:absolute;left:200px;top:150px}</style></head><body><div id=t>Hello</div><script>
window.vtRender = (t) => { document.getElementById('t').style.transform = `translateX(${t * 80}px)`; };
</script></body></html>"""


@needs_browser
def test_a_page_is_checked_for_each_rule_and_its_sheet_is_written(tmp_path):
    sheet = tmp_path / "sheet.png"
    text = asyncio.run(C.handle_check_motion({"html": _TROUBLED, "width": 1280, "height": 720, "duration": 2.5,
                                              "output_path": str(sheet)}))
    assert text.startswith("Checked the page: 1280x720, 2.50 s, 25 frames read."), text
    assert "Frozen: nothing moves from 0.90 to 2.40 s (1.5 s)." in text
    assert "Frozen: nothing moves from 0.00 to 0.40 s" not in text
    assert 'Text shown too briefly: "Read this sentence of seven words" is on screen 0.4 s, and its 6 words ' \
           'need 2.3 s.' in text
    assert 'Outside the title-safe area (80% of the frame): "Edge" at 0.00 s reaches left 1%.' in text
    assert 'Low contrast: "Dim words" at 0.00 s is 1.' in text and "3.0:1 is the least." in text
    assert 'Font fell back: the page names "No Such Font Anywhere"' in text
    assert "Frame 0 is one plain colour" not in text
    assert Image.open(sheet).size[0] > 0 and f"Sheet of frames: {sheet}" in text


@needs_browser
def test_a_page_with_nothing_wrong_says_so(tmp_path):
    text = asyncio.run(C.handle_check_motion({"html": _CLEAN, "width": 640, "height": 360, "duration": 1,
                                              "output_path": str(tmp_path / "s.png")}))
    assert text.splitlines()[1] == "No problems found.", text


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_rendered_clip_is_read_through_its_frames(tmp_path):
    """Plain grey until 0.4 s, then a box that moves until 1.0 s, then
    nothing moves until 3 s: frame 0 is plain, a stretch is frozen, and the
    sheet is written beside the clip."""
    page = ("<!doctype html><html><body style='margin:0;background:#777'><div id=b style='position:absolute;"
            "left:20px;top:20px;width:60px;height:60px;background:#f80;display:none'></div><script>"
            "window.vtRender = (t) => { const b = document.getElementById('b'); b.style.display = t >= 0.4 ? 'block' : 'none';"
            " b.style.transform = `translateX(${Math.min(t, 1) * 200}px)`; };</script></body></html>")
    clip = tmp_path / "clip.mp4"
    rendered = asyncio.run(motion.handle_render_motion_clip({"html": page, "width": 320, "height": 180, "fps": 10,
                                                             "duration": 3, "output_path": str(clip)}))
    assert rendered.startswith("Rendered motion clip"), rendered
    text = asyncio.run(C.handle_check_motion({"path": str(clip)}))
    assert text.startswith(f"Checked {clip}: 320x180, 3.00 s,"), text
    assert "Frame 0 is one plain colour (#7" in text
    frozen = [line for line in text.splitlines() if line.startswith("Frozen: nothing moves from")]
    assert len(frozen) == 1 and frozen[0].startswith("Frozen: nothing moves from 1.1"), frozen
    assert "Text, safe areas, contrast and fonts are read from a page" in text
    assert (tmp_path / "clip.check-motion.png").exists()


def test_a_check_takes_a_clip_or_a_page(tmp_path):
    both = asyncio.run(C.handle_check_motion({"path": "x.mp4", "html": "<p>x</p>"}))
    none = asyncio.run(C.handle_check_motion({}))
    assert both == none == "Error: pass a rendered clip (path), or a page (html, html_path or template), not both"
    inline = asyncio.run(C.handle_check_motion({"html": "<p>x</p>", "duration": 0.1}))
    assert inline == "Error: duration must be 0.2–120s"


_OVERLAY = """<!doctype html><html><head><style>
html,body{margin:0;background:transparent}
#l{position:absolute;left:200px;top:400px;padding:12px 24px;background:rgba(16,16,18,0.86);color:#fff;
font:700 40px/1.2 sans-serif}
</style></head><body><div id=l>Screen in.</div><script>window.vtRender = () => {};</script></body></html>"""


@needs_browser
def test_a_transparent_page_is_checked_as_an_overlay_over_the_dark_backdrop(tmp_path):
    """It stands still and its corners are clear: neither is a problem for an
    overlay. Its white text on its dark box is read over the backdrop."""
    text = asyncio.run(C.handle_check_motion({"html": _OVERLAY, "width": 1280, "height": 720, "duration": 2.5,
                                              "transparent": True, "output_path": str(tmp_path / "s.png")}))
    lines = text.splitlines()
    assert lines[1:] == ["No problems found.", C.OVERLAY_SAID], text
    plain = asyncio.run(C.handle_check_motion({"html": _OVERLAY, "width": 1280, "height": 720, "duration": 2.5,
                                               "output_path": str(tmp_path / "t.png")}))
    assert "Frozen: nothing moves from 0.00 to 2.40 s" in plain and C.OVERLAY_SAID not in plain


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_webm_that_keeps_alpha_is_checked_as_an_overlay(tmp_path):
    clip = tmp_path / "label.webm"
    rendered = asyncio.run(motion.handle_render_motion_clip({
        "template": "step_label", "params": {"title": "Screen in."}, "width": 320, "height": 180, "fps": 10,
        "duration": 2.5, "output_path": str(clip)}))
    assert "(alpha)" in rendered, rendered
    text = asyncio.run(C.handle_check_motion({"path": str(clip)}))
    assert "Frozen" not in text and "Frame 0 is one plain colour" not in text, text
    assert text.endswith(C.OVERLAY_SAID)


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_rendered_clip_is_checked_where_the_platform_refuses_every_path_outside_the_session(tmp_path):
    """The resolver refuses a path outside the test's folder, as the proxy
    refuses one outside the agent tree: the clip's frames are the tool's
    own, never sent to the platform."""
    clip = tmp_path / "counter.mp4"
    rendered = asyncio.run(motion.handle_render_motion_clip({
        "template": "counter", "params": {"value": 42}, "width": 320, "height": 180, "fps": 10, "duration": 2,
        "output_path": str(clip)}))
    assert rendered.startswith("Rendered motion clip"), rendered
    text = asyncio.run(C.handle_check_motion({"path": str(clip)}))
    assert text.startswith(f"Checked {clip}: 320x180, 2.00 s,"), text
    assert "vt-check-" not in text and (tmp_path / "counter.check-motion.png").exists()


@needs_browser
def test_the_sheet_replaces_a_link_put_at_its_place_and_never_writes_through_it(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("keep me")
    sheet = tmp_path / "sheet.png"
    sheet.symlink_to(outside)
    try:
        text = asyncio.run(C.handle_check_motion({"html": _CLEAN, "width": 320, "height": 180, "duration": 0.5,
                                                  "output_path": str(sheet)}))
        assert "Sheet of frames" in text, text
        assert outside.read_text() == "keep me"
        assert not sheet.is_symlink() and sheet.read_bytes().startswith(b"\x89PNG")
    finally:
        outside.unlink()


def test_the_sheet_ends_on_the_last_frame(monkeypatch):
    shown = []
    monkeypatch.setattr(analysis, "_grid", lambda cells, columns, cell_width: shown.extend(cells) or b"png")
    samples = [C.Sample(round(i * 0.25, 2), _frame()) for i in range(20)]
    C.sheet(samples, [0.0, 1.0])
    assert [label for label, _ in shown] == ["0.00 s", "1.00 s", "4.75 s"]
    shown.clear()
    C.sheet(samples, [0.0])
    assert shown[-1][0] == "4.75 s"


def _rss() -> int:
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return 0


@needs_browser
def test_a_long_page_is_checked_without_holding_its_frames(tmp_path):
    """60 s at 1080p is 600 frames read: the check keeps each at
    STRIP_HEIGHT only, so it holds far less than the frames' own 4.9 GB."""
    import threading
    page = ("<!doctype html><html><body style='margin:0;background:#123'><div id=t style='position:absolute;"
            "left:400px;top:400px;color:#fff;font:700 60px sans-serif'>Long</div><script>window.vtRender = (t) => {"
            " document.getElementById('t').style.transform = `translateX(${t * 10}px)`; };</script></body></html>")
    start, peak, done = _rss(), [0], threading.Event()

    def watch():
        while not done.wait(0.2):
            peak[0] = max(peak[0], _rss())
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        text = asyncio.run(C.handle_check_motion({"html": page, "width": 1920, "height": 1080, "duration": 60,
                                                  "output_path": str(tmp_path / "s.png")}))
    finally:
        done.set()
        watcher.join()
    assert "600 frames read" in text, text
    assert peak[0] - start < 600e6, f"the check held {(peak[0] - start) / 1e6:.0f} MB"
