"""The software GPU is off unless a page's document asks for WebGL.

Chromium gives WebGL on SwiftShader to every page by itself, also on an
offscreen canvas and in a worker, and SwiftShader compiles a page's shaders
to machine code inside a browser that runs with no sandbox. A page gets it
only when its document says so, since the browser starts before the page
loads.
"""

import asyncio

import pytest

from conftest import same_path

import motion
from motion_engine import page as page_mod
from test_motion_contract import ORANGE, box_left, capture, needs_browser

ASKS = '<meta name="vt-needs" content="webgl">'
# A probe of every way a page reaches WebGL, shown as a 20 px box: at 100 px
# when a way gave a context, at 0 when none did.
PROBE = """<!doctype html><html><head>{head}<style>html,body{{margin:0;background:#000}}
#b{{position:absolute;left:0;top:20px;width:20px;height:20px;background:rgb(255,128,0)}}</style></head>
<body><div id=b></div><script>
vt.ready(async () => {{
  const ways = [];
  for (const kind of ['webgl2', 'webgl', 'experimental-webgl']) {{
    ways.push(!!document.createElement('canvas').getContext(kind));
  }}
  for (const kind of ['webgl2', 'webgl']) ways.push(!!new OffscreenCanvas(8, 8).getContext(kind));
  const source = "self.onmessage = () => self.postMessage(['webgl2', 'webgl'].map("
    + "(kind) => !!new OffscreenCanvas(8, 8).getContext(kind)));";
  const worker = new Worker(URL.createObjectURL(new Blob([source], {{type: 'text/javascript'}})));
  ways.push(...await new Promise((done) => {{ worker.onmessage = (e) => done(e.data); worker.postMessage(1); }}));
  document.getElementById('b').style.left = (ways.some(Boolean) ? 100 : 0) + 'px';
  window.allWays = ways.every(Boolean);
}});
</script></body></html>"""
# A triangle drawn with WebGL2 from the frame's time: the canvas is orange
# from 300 px times t to its right edge.
DRAWS = """<!doctype html><html><head>{head}<style>html,body{{margin:0;background:#000}}</style></head>
<body><canvas id=c width=340 height=60></canvas><script>
const gl = document.getElementById('c').getContext('webgl2');
window.vtRender = (t) => {{
  gl.enable(gl.SCISSOR_TEST);
  gl.scissor(0, 0, 340, 60); gl.clearColor(0, 0, 0, 1); gl.clear(gl.COLOR_BUFFER_BIT);
  gl.scissor(Math.round(300 * t), 0, 340, 60); gl.clearColor(1, 128 / 255, 0, 1); gl.clear(gl.COLOR_BUFFER_BIT);
}};
</script></body></html>"""


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch):
    monkeypatch.setattr(motion, "_resolve_path", same_path)


def test_the_software_gpu_is_off_in_every_launch_but_the_one_a_page_asks_for():
    assert "--disable-software-rasterizer" in motion._CHROMIUM_ARGS
    assert not [a for a in motion._CHROMIUM_ARGS if "swiftshader" in a or "angle" in a]
    assert "--disable-software-rasterizer" not in motion._WEBGL_ARGS
    assert {"--use-angle=swiftshader", "--enable-unsafe-swiftshader"} <= set(motion._WEBGL_ARGS)
    # Everything else is the same browser: no network of its own, no sandbox to lose.
    extra = {"--use-angle=swiftshader", "--enable-unsafe-swiftshader"}
    assert [a for a in motion._WEBGL_ARGS if a not in extra] == [
        a for a in motion._CHROMIUM_ARGS if a != "--disable-software-rasterizer"]


@pytest.mark.parametrize(("html", "found"), [
    (b'<meta name="vt-needs" content="webgl">', {"webgl"}),
    (b"<META CONTENT='WebGL' NAME='vt-needs'>", {"webgl"}),
    (b"<meta name=vt-needs content=webgl>", {"webgl"}),
    (b'<meta name="viewport" content="webgl">', set()),
    (b"<p>vt-needs webgl</p>", set()),
    (b"", set()),
])
def test_a_document_says_what_it_needs(html, found):
    assert page_mod.needs(html) == found


def test_a_need_the_tool_does_not_know_stops_the_render_before_any_browser(monkeypatch):
    async def no_browser(*args, **kwargs):
        raise AssertionError("a browser started")
    monkeypatch.setattr(motion, "_launch", no_browser)
    text = asyncio.run(motion.handle_render_still({
        "html": '<meta name="vt-needs" content="webgl webgpu">', "output_path": "/tmp/never.png"}))
    assert text == ("Error: the page asks for webgpu in its vt-needs line, which the tool does not know. "
                    "It knows: webgl.")


@needs_browser
def test_a_page_that_does_not_ask_gets_no_webgl_by_any_way(tmp_path):
    """Not on a canvas, not on an offscreen canvas, not in a worker. The
    answer says how a page asks."""
    frames, failed, doc = capture(tmp_path, PROBE.format(head=""))
    assert [box_left(f) for f in frames] == [0, 0, 0]
    assert failed == [] and doc.refused == [page_mod.WEBGL_NOT_ASKED]


@needs_browser
def test_a_page_that_asks_gets_webgl2_and_draws_each_frame_from_its_time(tmp_path):
    frames, failed, doc = capture(tmp_path, PROBE.format(head=ASKS), name="probe")
    assert [box_left(f) for f in frames] == [100, 100, 100]
    assert failed == [] and doc.refused == []
    frames, failed, doc = capture(tmp_path, DRAWS.format(head=ASKS), name="draws")
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert failed == [] and doc.refused == []


@needs_browser
def test_a_still_of_a_page_that_asks_draws_with_webgl(tmp_path):
    out = tmp_path / "gl.png"
    text = asyncio.run(motion.handle_render_still({
        "html": DRAWS.format(head=ASKS), "width": 340, "height": 60, "at": 0.5, "output_path": str(out)}))
    assert not text.startswith("Error"), text
    assert box_left(out) == 150
    from PIL import Image
    assert Image.open(out).convert("RGB").getpixel((330, 30)) == ORANGE


@needs_browser
def test_a_page_that_asks_and_gets_none_is_refused_not_blank(tmp_path, monkeypatch):
    """The page asks, the browser gives no context: the render says so and
    writes nothing."""
    monkeypatch.setattr(motion, "_WEBGL_ARGS", motion._CHROMIUM_ARGS)
    out = tmp_path / "none.png"
    text = asyncio.run(motion.handle_render_still({
        "html": DRAWS.format(head=ASKS), "width": 64, "height": 64, "output_path": str(out)}))
    assert text == "Error: " + page_mod.NO_WEBGL
    assert not out.exists()
