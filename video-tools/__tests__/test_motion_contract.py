"""The frame contract: a page's frame is a function of its time.

A page that defines ``window.vtRender(t)``, or registers steps with the
runtime, has each frame's work awaited before the picture, at exactly
frame / fps. The tests read the lossless frames the capture writes, so they
see what the encode would.
"""

import asyncio
import hashlib
import time
from pathlib import Path

import pytest

from conftest import HAVE_FFMPEG, same_path

import motion
from motion_engine import page as page_mod


def _have_chromium() -> bool:
    """The browser the tool launches starts here."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception:
        return False


HAVE_CHROMIUM = _have_chromium()
needs_browser = pytest.mark.skipif(not HAVE_CHROMIUM, reason="playwright chromium not available")

ORANGE = (255, 128, 0)
# A 20 px box on black whose left edge is at 300 px times the frame's time.
BOX_STYLE = ("<style>html,body{margin:0;background:#000;overflow:hidden}"
             "#b{position:absolute;left:0;top:20px;width:20px;height:20px;background:rgb(255,128,0)}</style>")


def capture(tmp_path, html, *, fps=3.0, duration=1.0, size=(340, 60), name="frames"):
    """The frames of a page as the capture writes them:
    ``(frames, failed, doc)``."""
    out = tmp_path / name
    out.mkdir()

    async def main():
        doc = await motion._prepare_page_doc(html, None)
        _, _, failed = await motion._capture_frames(
            doc, out, size[0], size[1], fps, duration, False, deadline=time.monotonic() + 240)
        return failed, doc
    failed, doc = asyncio.run(main())
    return sorted(out.glob("f*.png")), failed, doc


def box_left(png: Path, colour=ORANGE, row: int = 30) -> int | None:
    """The first column of ``row`` that shows ``colour``."""
    from PIL import Image
    image = Image.open(png).convert("RGB")
    for x in range(image.width):
        if all(abs(a - b) <= 24 for a, b in zip(image.getpixel((x, row)), colour)):
            return x
    return None


def digest(frames) -> list[str]:
    return [hashlib.sha256(f.read_bytes()).hexdigest() for f in frames]


def page(body: str, head: str = "") -> str:
    return f"<!doctype html><html><head>{BOX_STYLE}{head}</head><body><div id=b></div>{body}</body></html>"


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch):
    monkeypatch.setattr(motion, "_resolve_path", same_path)


@needs_browser
def test_vtrender_gets_each_frames_exact_time_and_is_awaited(tmp_path):
    """Three frames a second: the box sits at 300 px times 0, 1/3 and 2/3.
    The render is asynchronous, and the picture waits for it."""
    html = page("""<script>
      window.vtRender = async (t) => {
        await Promise.resolve();
        await new Promise((done) => queueMicrotask(done));
        document.getElementById('b').style.left = (300 * t) + 'px';
      };
    </script>""")
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert failed == [] and doc.refused == []


@needs_browser
def test_a_page_with_no_contract_is_stepped_by_the_clock_and_the_seek(tmp_path):
    """A CSS animation is seeked, and a script reads the faked clock against
    the anchor."""
    css = page("", "<style>#b{animation:m 1s linear forwards}@keyframes m{to{left:300px}}</style>")
    clock = page("""<script>
      (function loop() {
        document.getElementById('b').style.left = (300 * (Date.now() - window.VT_T0) / 1000) + 'px';
        requestAnimationFrame(loop);
      })();
    </script>""")
    assert [box_left(f) for f in capture(tmp_path, css, name="css")[0]] == [0, 100, 200]
    lefts = [box_left(f) for f in capture(tmp_path, clock, name="clock")[0]]
    # The faked frame callback fires every 16 ms, so a script that draws in
    # it is up to one of them behind the frame's time.
    assert lefts[0] == 0 and 95 <= lefts[1] <= 100 and 195 <= lefts[2] <= 200


@needs_browser
def test_registered_steps_run_in_order_before_vtrender(tmp_path):
    html = page("""<script>
      const seen = [];
      vt.frame((t) => { seen.push('a'); });
      vt.frame(async (t) => { await Promise.resolve(); seen.push('b'); });
      window.vtRender = (t) => {
        const ok = seen.join('') === 'ab'.repeat(seen.length / 2) && seen.length === 2 * (Math.round(t * 3) + 1);
        document.getElementById('b').style.left = (ok ? 300 * t : 310) + 'px';
      };
    </script>""")
    assert [box_left(f) for f in capture(tmp_path, html)[0]] == [0, 100, 200]


@needs_browser
def test_the_page_knows_its_clip(tmp_path):
    html = page("""<script>
      window.vtRender = (t) => {
        const c = vt.clip;
        const ok = c.width === 340 && c.height === 60 && c.fps === 3 && c.duration === 1 && c.frames === 3;
        document.getElementById('b').style.left = (ok ? 300 * t : 310) + 'px';
      };
    </script>""")
    assert [box_left(f) for f in capture(tmp_path, html)[0]] == [0, 100, 200]


@needs_browser
def test_what_the_page_holds_is_waited_for_before_the_first_frame(tmp_path):
    """``vt.ready`` holds the first frame, a function's own promise included,
    and ``vt.start`` runs once as capture starts."""
    html = page("""<script>
      let ready = 0, started = 0;
      vt.ready(new Promise((done) => setTimeout(() => { ready += 1; done(); }, 300)));
      vt.ready(async () => { await new Promise((done) => setTimeout(done, 100)); ready += 1; });
      vt.start(() => { started += 1; });
      window.vtRender = (t) => {
        document.getElementById('b').style.left = (ready === 2 && started === 1 ? 300 * t : 310) + 'px';
      };
    </script>""")
    assert [box_left(f) for f in capture(tmp_path, html)[0]] == [0, 100, 200]


@needs_browser
def test_a_page_slow_to_load_keeps_the_faked_clock(tmp_path):
    """A page that takes longer than the settle second to load: its clock
    is paused where it stands and set to the anchor, so the time since the
    anchor is the frame's time, never the real clock's."""
    html = page("""<script>
      vt.ready(new Promise((done) => setTimeout(done, 1500)));
      (function loop() {
        const t = (Date.now() - window.VT_T0) / 1000;
        document.getElementById('b').style.left = (300 * t) + 'px';
        requestAnimationFrame(loop);
      })();
    </script>""")
    lefts = [box_left(f) for f in capture(tmp_path, html)[0]]
    assert lefts[0] == 0 and 95 <= lefts[1] <= 100 and 195 <= lefts[2] <= 200


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_contract_clip_is_the_same_twice(tmp_path):
    """framemd5 of two renders of one page: a canvas drawn from t."""
    import subprocess

    from fftools import FFMPEG
    html = """<!doctype html><html><body style="margin:0;background:#101014"><canvas id=c width=320 height=180>
    </canvas><script>
      const g = document.getElementById('c').getContext('2d');
      window.vtRender = (t) => {
        g.fillStyle = '#101014'; g.fillRect(0, 0, 320, 180);
        for (let i = 0; i < 24; i++) {
          g.fillStyle = `hsl(${(i * 15 + t * 360) % 360} 80% 60%)`;
          g.beginPath(); g.arc(160 + 120 * Math.cos(t * 6 + i), 90 + 60 * Math.sin(t * 4 + i * 2), 8, 0, 7); g.fill();
        }
      };
    </script></body></html>"""
    sums = []
    for n in range(2):
        out = str(tmp_path / f"twice{n}.mp4")
        text = asyncio.run(motion.handle_render_motion_clip({
            "html": html, "width": 320, "height": 180, "fps": 10, "duration": 1.0, "output_path": out}))
        assert not text.startswith("Error"), text
        sums.append(subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", out, "-map", "0:v",
                                    "-f", "framemd5", "-"], capture_output=True, text=True, timeout=120).stdout)
    assert sums[0] == sums[1] and sums[0].count("\n") > 10


@needs_browser
def test_a_frame_that_fails_is_the_renders_error(tmp_path):
    html = page("""<script>
      window.vtRender = (t) => { if (t > 0.5) throw new Error('no data for this frame'); };
    </script>""")
    text = asyncio.run(motion.handle_render_motion_clip({
        "html": html, "width": 64, "height": 64, "fps": 3, "duration": 1.0,
        "output_path": str(tmp_path / "fails.mp4")}))
    assert text == "Error: the page failed at 0.667 s: Error: no data for this frame"
    assert not (tmp_path / "fails.mp4").exists()


@needs_browser
def test_a_page_that_fails_to_get_ready_is_the_renders_error(tmp_path):
    html = page("<script>vt.ready(Promise.reject(new Error('the model did not load')));</script>")
    text = asyncio.run(motion.handle_render_still({
        "html": html, "width": 64, "height": 64, "output_path": str(tmp_path / "s.png")}))
    assert text == "Error: the page failed while it got ready: Error: the model did not load"


@needs_browser
def test_a_frame_that_waits_for_a_timer_never_ends_and_the_error_says_why(tmp_path, monkeypatch):
    """The clock stands still while a frame is drawn, so a timer inside a
    frame never fires. The render stops and says what a frame may wait for."""
    monkeypatch.setattr(page_mod, "FRAME_WAIT_S", 1.0)
    html = page("""<script>
      window.vtRender = async (t) => { if (t > 0.5) await new Promise((done) => setTimeout(done, 10)); };
    </script>""")
    with pytest.raises(RuntimeError) as failure:
        capture(tmp_path, html)
    assert str(failure.value) == ("the page's frame at 0.667 s did not end within 1 seconds, so the render stopped. "
                                  "A frame waits for loads and promises, never for a timer: the clock stands still "
                                  "while a frame is drawn.")


@needs_browser
def test_work_a_frame_holds_is_waited_for_before_its_picture(tmp_path, monkeypatch):
    """``vt.ready`` inside a frame holds that frame: a load that ends well
    after ``vtRender`` returned still moves the box before the picture. The
    kit answers this one file half a second late."""
    real = motion._serve_kit

    async def slow(route, kit_file, doc):
        if kit_file.path is not None and kit_file.path.name == "vt-motion.js":
            await asyncio.sleep(0.5)
        await real(route, kit_file, doc)
    monkeypatch.setattr(motion, "_serve_kit", slow)
    html = page("""<script>
      window.vtRender = (t) => {
        if (t === 0) return;
        vt.ready(fetch('/__kit__/vt-motion.js').then((answer) => answer.text()).then(() => {
          document.getElementById('b').style.left = (300 * t) + 'px';
        }));
      };
    </script>""")
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert failed == [] and doc.refused == []


@needs_browser
def test_a_page_that_leaves_its_document_stops_the_render(tmp_path):
    """A frame sends the page to another document. The runtime is there
    too, so the next frame would be drawn by it: the render stops."""
    html = page("""<script>
      window.vtRender = (t) => { if (t > 0.2) location.href = 'about:blank'; };
    </script>""")
    with pytest.raises(RuntimeError) as failure:
        capture(tmp_path, html, fps=4.0)
    assert str(failure.value) == ("the page left for another address at 0.500 s, so the render stopped. "
                                  "A page stays on its own document for the whole clip.")


@needs_browser
def test_a_page_that_leaves_in_its_last_frame_stops_the_render_too(tmp_path):
    html = page("""<script>
      window.vtRender = (t) => { if (t > 0.7) location.href = 'about:blank'; };
    </script>""")
    with pytest.raises(RuntimeError, match="the page left for another address at 1.000 s"):
        capture(tmp_path, html, fps=4.0)


@needs_browser
def test_the_pages_own_words_are_cut_in_the_answer(tmp_path):
    """A frame that throws a message of 300,000 characters makes an answer
    of a few hundred."""
    html = page("<script>window.vtRender = () => { throw new Error('x'.repeat(300000)); };</script>")
    text = asyncio.run(motion.handle_render_motion_clip({
        "html": html, "width": 64, "height": 64, "fps": 3, "duration": 1.0,
        "output_path": str(tmp_path / "long.mp4")}))
    assert text.startswith("Error: the page failed at 0.000 s: Error: xxxx") and text.endswith("x…")
    assert len(text) == len("Error: the page failed at 0.000 s: ") + page_mod.SHOWN_MAX


@needs_browser
def test_a_still_draws_its_moment(tmp_path):
    """A still calls vtRender with its ``at``, and runs what waits for
    capture to start."""
    html = page("""<script>
      let started = false;
      vt.start(() => { started = true; });
      window.vtRender = (t) => { document.getElementById('b').style.left = (started ? 300 * t : 310) + 'px'; };
    </script>""")
    out = tmp_path / "still.png"
    text = asyncio.run(motion.handle_render_still({
        "html": html, "width": 340, "height": 60, "at": 0.5, "output_path": str(out)}))
    assert not text.startswith("Error"), text
    assert box_left(out) == 150


# --- every file is named before the first frame ---------------------------------


def _picture(path: Path) -> None:
    from PIL import Image
    Image.new("RGB", (20, 20), ORANGE).save(path)


@needs_browser
def test_a_name_first_asked_for_after_the_first_frame_is_refused_and_said(tmp_path, monkeypatch):
    """The page shows one picture from the start and asks for another at
    0.5 s. The first is served. The second is refused, the answer names it
    and says how a page names its files in time, and the platform was asked
    about no name once the capture ran."""
    early, late = tmp_path / "early.png", tmp_path / "late.png"
    _picture(early)
    _picture(late)
    asked: list[tuple[str, bool]] = []
    state = {"frozen": lambda: False}

    async def resolve(path, writing=False):
        asked.append((path, state["frozen"]()))
        return path
    monkeypatch.setattr(motion, "_resolve_path", resolve)
    real = motion._page_doc

    def spy(html, folder):
        doc = real(html, folder)
        state["frozen"] = lambda: doc.frozen
        return doc
    monkeypatch.setattr(motion, "_page_doc", spy)
    html = f"""<!doctype html><html><body style="margin:0;background:#000">
      <img id=a src="{early}" style="position:absolute;left:0;top:20px">
      <img id=z style="position:absolute;left:100px;top:20px"><script>
      window.vtRender = (t) => {{ if (t > 0.4) document.getElementById('z').src = "{late}"; }};
    </script></body></html>"""
    out = tmp_path / "late.mp4"
    text = asyncio.run(motion.handle_render_motion_clip({
        "html": html, "width": 340, "height": 60, "fps": 4, "duration": 1.0, "output_path": str(out)}))
    assert not text.startswith("Error"), text
    assert page_mod.late_names([str(late)]) in text
    assert "WARNING" not in text
    assert [path for path, _ in asked if path in (str(early), str(late))] == [str(early)]
    assert not any(frozen for path, frozen in asked if path != str(out))


@needs_browser
def test_a_preloaded_name_is_served_at_any_frame(tmp_path):
    """``vt.preload`` asks for the file before the first frame, so the
    frame that shows it is served."""
    late = tmp_path / "shown-later.png"
    _picture(late)
    html = f"""<!doctype html><html><body style="margin:0;background:#000">
      <img id=z style="position:absolute;left:100px;top:20px"><script>
      vt.preload(["{late}"]);
      window.vtRender = async (t) => {{
        const z = document.getElementById('z');
        if (t > 0.4 && !z.src) {{ z.src = "{late}"; await z.decode(); }}
      }};
    </script></body></html>"""
    frames, failed, doc = capture(tmp_path, html, fps=4.0)
    assert [box_left(f) for f in frames] == [None, None, 100, 100]
    assert failed == [] and doc.refused == [] and doc.late == []


@needs_browser
def test_a_file_asked_for_just_after_the_load_is_still_in_time(tmp_path):
    """A script that asks for a file once another arrived, after the load
    event: the capture waits for the page's requests to go quiet."""
    first, second = tmp_path / "first.json", tmp_path / "second.png"
    first.write_text('{"next": "second.png"}')
    _picture(second)
    html = f"""<!doctype html><html><body style="margin:0;background:#000">
      <img id=z style="position:absolute;left:100px;top:20px"><script>
      window.addEventListener('load', async () => {{
        const data = await (await fetch("{first}")).json();
        document.getElementById('z').src = "{second}";
      }});
    </script></body></html>"""
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [100, 100, 100]
    assert failed == [] and doc.late == []


def test_no_name_is_resolved_once_the_names_freeze(monkeypatch):
    """Requests take turns at the route. At the freeze the one being
    answered ends first. One that still waited its turn is late, like one
    asked for afterwards: neither is resolved."""
    doc = motion.PageDoc(b"<p>page</p>", "/workspace/site")
    route_of = motion._page_route(doc)
    verdicts: list[str] = []
    resolved: list[tuple[str, bool]] = []

    class Request:
        def __init__(self, url):
            self.url = url

    class Route:
        def __init__(self, name):
            self.request = Request(f"{motion.ORIGIN}/__page__/{name}")
            self.name = name

        async def fulfill(self, **kwargs):
            verdicts.append(self.name)

        async def abort(self):
            verdicts.append(f"refused {self.name}")

    monkeypatch.setattr(motion, "safe_read_bytes", lambda path, limit: b"x")

    async def main():
        held = asyncio.Event()

        async def resolve(path, writing=False):
            resolved.append((path, doc.frozen))
            if path.endswith("a.png"):
                await held.wait()
            return path
        monkeypatch.setattr(motion, "_resolve_path", resolve)
        first = asyncio.create_task(route_of(Route("a.png")))
        second = asyncio.create_task(route_of(Route("b.png")))
        await asyncio.sleep(0.05)
        freeze = asyncio.create_task(motion._freeze(doc))
        await asyncio.sleep(0.05)
        # The freeze waits for the request that is being answered.
        assert not freeze.done() and verdicts == []
        held.set()
        await asyncio.gather(first, second, freeze)
        await route_of(Route("c.png"))
        await route_of(Route("a.png"))
    asyncio.run(main())
    assert verdicts == ["a.png", "refused b.png", "refused c.png", "a.png"]
    assert resolved == [("/workspace/site/a.png", False)]
    assert doc.late == ["b.png", "c.png"] and doc.inflight == 0


def test_late_names_are_kept_short_and_counted_past_the_first_thirty_two():
    """Forty late names of 60,000 characters each: the answer keeps six of
    them, cut, and counts the rest."""
    doc = motion.PageDoc(b"<p>page</p>", "/workspace/site", frozen=True)
    route_of = motion._page_route(doc)

    class Request:
        def __init__(self, url):
            self.url = url

    class Route:
        def __init__(self, name):
            self.request = Request(f"{motion.ORIGIN}/__page__/{name}")

        async def abort(self):
            pass

    async def main():
        for n in range(40):
            await route_of(Route(f"{n:02d}-" + "n" * 60000 + ".png"))
            await route_of(Route(f"{n:02d}-" + "n" * 60000 + ".png"))
    asyncio.run(main())
    assert len(doc.late) == motion._LATE_MAX == 32 and doc.late_more == 16
    assert motion._told(doc, []) == []
    [sentence] = doc.refused
    assert sentence.startswith("The page had not loaded more than 32 files by its first frame, so they were not "
                               "served: 00-nnn")
    assert "… and others. Every file is loaded before the first frame" in sentence
    assert len(sentence) < 6 * page_mod.SHOWN_MAX + 400
    assert page_mod.late_names(["a.png"]).startswith("The page had not loaded 1 file(s) by its first frame")
    assert "a0, a1, a2, a3, a4, a5 and 2 more." in page_mod.late_names([f"a{n}" for n in range(8)])


@needs_browser
def test_a_file_asked_for_once_another_arrived_is_in_time_on_a_slow_platform(tmp_path, monkeypatch):
    """The platform takes a third of a second to resolve each name. A file
    asked for at the load and one asked for once it arrived are both
    resolved before the first frame, which shows the second."""
    first, second = tmp_path / "first.json", tmp_path / "second.png"
    first.write_text('{"next": "second.png"}')
    _picture(second)
    asked: list[tuple[str, bool]] = []
    docs: list = []
    real = motion._page_doc
    monkeypatch.setattr(motion, "_page_doc", lambda html, folder: docs.append(real(html, folder)) or docs[-1])

    async def slow(path, writing=False):
        asked.append((Path(path).name, docs[-1].frozen))
        await asyncio.sleep(0.3)
        return path
    monkeypatch.setattr(motion, "_resolve_path", slow)
    html = f"""<!doctype html><html><body style="margin:0;background:#000">
      <img id=z style="position:absolute;left:100px;top:20px"><script>
      window.addEventListener('load', async () => {{
        await (await fetch("{first}")).json();
        document.getElementById('z').src = "{second}";
      }});
    </script></body></html>"""
    frames, failed, doc = capture(tmp_path, html)
    assert asked == [("first.json", False), ("second.png", False)]
    assert [box_left(f) for f in frames] == [100, 100, 100]
    assert failed == [] and doc.late == [] and doc.refused == []


@needs_browser
def test_many_files_asked_for_at_the_load_are_all_resolved_before_the_first_frame(tmp_path, monkeypatch):
    """Twenty files asked for at the load event, each a tenth of a second
    at the platform: the first frame waits for all of them."""
    names = []
    for n in range(20):
        _picture(tmp_path / f"p{n:02d}.png")
        names.append(str(tmp_path / f"p{n:02d}.png"))
    asked: list[bool] = []
    docs: list = []
    real = motion._page_doc
    monkeypatch.setattr(motion, "_page_doc", lambda html, folder: docs.append(real(html, folder)) or docs[-1])

    async def slow(path, writing=False):
        asked.append(docs[-1].frozen)
        await asyncio.sleep(0.1)
        return path
    monkeypatch.setattr(motion, "_resolve_path", slow)
    html = f"""<!doctype html><html><body style="margin:0;background:#000"><script>
      window.addEventListener('load', () => {{
        {names!r}.forEach((name, n) => {{
          const img = new Image();
          img.style.cssText = 'position:absolute;top:20px;left:' + (n * 16) + 'px;width:16px;height:20px';
          img.src = name;
          document.body.appendChild(img);
        }});
      }});
    </script></body></html>"""
    frames, failed, doc = capture(tmp_path, html)
    assert asked == [False] * 20
    assert failed == [] and doc.late == [] and doc.refused == []
    from PIL import Image
    row = Image.open(frames[0]).convert("RGB")
    assert all(row.getpixel((n * 16 + 8, 30)) == ORANGE for n in range(20))


@needs_browser
def test_files_the_wait_ran_out_on_are_refused_and_named_and_none_is_resolved_later(tmp_path, monkeypatch):
    """The page's requests get half a second here, and the platform takes
    0.4 s a name. Of six files the ones resolved in that time are served. The
    rest are refused as late and named, and no name is resolved once the
    first frame is next."""
    monkeypatch.setattr(page_mod, "READY_WAIT_S", 0.5)
    names = []
    for n in range(6):
        _picture(tmp_path / f"q{n}.png")
        names.append(str(tmp_path / f"q{n}.png"))
    asked: list[tuple[str, bool]] = []
    docs: list = []
    real = motion._page_doc
    monkeypatch.setattr(motion, "_page_doc", lambda html, folder: docs.append(real(html, folder)) or docs[-1])

    async def slow(path, writing=False):
        asked.append((Path(path).name, docs[-1].frozen))
        await asyncio.sleep(0.4)
        return path
    monkeypatch.setattr(motion, "_resolve_path", slow)
    html = f"""<!doctype html><html><body style="margin:0;background:#000"><script>
      window.addEventListener('load', () => {{
        {names!r}.forEach((name) => {{ const img = new Image(); img.src = name; document.body.appendChild(img); }});
      }});
    </script></body></html>"""
    frames, failed, doc = capture(tmp_path, html)
    assert 1 <= len(asked) <= 4 and not any(frozen for _, frozen in asked)
    served = [name for name, _ in asked]
    assert doc.late == [name for name in names if Path(name).name not in served]
    assert doc.refused == [page_mod.late_names(doc.late)] and failed == []
    assert len(frames) == 3


@needs_browser
def test_a_file_loaded_as_capture_starts_is_in_time(tmp_path):
    """What ``vt.start`` runs may load a file, as a chart's option with a
    picture does: it is waited for before the names freeze."""
    shown = tmp_path / "at-start.png"
    _picture(shown)
    html = f"""<!doctype html><html><body style="margin:0;background:#000">
      <img id=z style="position:absolute;left:100px;top:20px"><script>
      vt.start(() => {{ document.getElementById('z').src = "{shown}"; }});
      window.vtRender = async () => {{ await document.getElementById('z').decode(); }};
    </script></body></html>"""
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [100, 100, 100]
    assert failed == [] and doc.late == [] and doc.refused == []


@needs_browser
def test_a_preloaded_file_that_is_not_served_stops_the_render(tmp_path, monkeypatch):
    """``vt.preload`` holds the first frame for its files. One the session
    may not read is the render's error, by its name."""
    async def refuse(path, writing=False):
        if path.endswith("secret.png"):
            raise ValueError("Cannot open")
        return path
    monkeypatch.setattr(motion, "_resolve_path", refuse)
    html = page("<script>vt.preload(['/workspace/secret.png']);</script>")
    text = asyncio.run(motion.handle_render_still({
        "html": html, "width": 64, "height": 64, "output_path": str(tmp_path / "s.png")}))
    assert text == ("Error: the page failed while it got ready: Error: vt.preload: /workspace/secret.png "
                    "was not served")


# --- the browser's memory ----------------------------------------------------------


def test_a_clip_claims_more_memory_the_larger_its_page():
    small, hd, uhd = (motion.capture_claim_bytes(w, h) for w, h in ((320, 180), (1920, 1080), (3840, 2160)))
    fixed = motion._CAPTURE_BASE_BYTES + motion._CAPTURE_PICTURES_BYTES
    assert fixed < small < hd < uhd
    assert uhd - fixed == pytest.approx(4 * (hd - fixed))
    # A dozen photos of 12 megapixels held 1,161 MB at 1080p when measured: the claim covers them.
    assert hd >= 1.2e9
    assert motion.capture_claim_bytes(1920, 1080, scale=2) == pytest.approx(uhd)
    # A page that draws with WebGL holds the software GPU's memory too.
    assert motion.capture_claim_bytes(1920, 1080, webgl=True) > hd + motion._WEBGL_BASE_BYTES


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_clips_browser_holds_one_claim_and_gives_it_back_before_the_encode(tmp_path, monkeypatch):
    """One heavy run at a time is all the gate lets in here. A capture that
    kept its claim into its encode would wait for itself for ever: two clips
    at once both end, and each encode starts with the capture's claim gone."""
    import fftools
    monkeypatch.setattr(fftools, "MAX_RENDERS", 1)
    seen: list[tuple[str, int]] = []
    real_capture, real_encode = motion._capture_frames, motion._encode

    async def capture_spy(*args, **kwargs):
        result = await real_capture(*args, **kwargs)
        seen.append(("captured", fftools._gate.held))
        return result

    async def encode_spy(*args, **kwargs):
        seen.append(("encode", fftools._gate.held))
        return await real_encode(*args, **kwargs)
    monkeypatch.setattr(motion, "_capture_frames", capture_spy)
    monkeypatch.setattr(motion, "_encode", encode_spy)
    html = page("<script>window.vtRender = (t) => { document.getElementById('b').style.left = (300 * t) + 'px'; };</script>")

    def clip(name: str):
        return motion.handle_render_motion_clip({
            "html": html, "width": 340, "height": 60, "fps": 3, "duration": 1.0,
            "output_path": str(tmp_path / name)})

    # One clip: the gate is free the moment its capture returns, and still
    # when its encode begins.
    text = asyncio.run(clip("alone.mp4"))
    assert not text.startswith("Error"), text
    assert seen == [("captured", 0), ("encode", 0)]

    async def both():
        return await asyncio.wait_for(asyncio.gather(clip("one.mp4"), clip("two.mp4")), 240)
    texts = asyncio.run(both())
    assert all(not text.startswith("Error") for text in texts), texts
    assert fftools._gate.held == 0 and not fftools._gate.line


def test_a_clip_that_gets_no_memory_in_its_time_says_so_and_frees_its_turn(tmp_path):
    """Other renders hold the gate for all the time the call may wait: the
    clip starts no browser, says why, and leaves the line and its turn."""
    import fftools
    gate = fftools._gate
    held, claimed = gate.held, gate.claimed
    gate.held, gate.claimed = fftools.MAX_RENDERS, fftools.render_budget_bytes()

    async def main():
        doc = motion.PageDoc(b"<p>page</p>", None)
        with pytest.raises(RuntimeError) as failure:
            await motion._capture_frames(doc, tmp_path, 64, 64, 10.0, 0.3, False,
                                         deadline=time.monotonic() + 0.3)
        return str(failure.value), motion._capture_slot()._value
    try:
        said, turns = asyncio.run(main())
        assert not gate.line
    finally:
        gate.held, gate.claimed = held, claimed
    assert said == motion.NO_MEMORY and turns == motion._CAPTURES_AT_ONCE


@needs_browser
def test_a_capture_takes_the_claim_of_its_page_at_the_gate(tmp_path, monkeypatch):
    """What the capture holds at the gate is its page's claim: a page that
    draws with WebGL holds the software GPU's memory too."""
    claims: list[float] = []
    real = motion.heavy_run

    def spy(claim=None):
        claims.append(claim)
        return real(claim)
    monkeypatch.setattr(motion, "heavy_run", spy)
    plain = page("<script>window.vtRender = () => {};</script>")
    webgl = plain.replace("<head>", '<head><meta name="vt-needs" content="webgl">')
    capture(tmp_path, plain, name="plain")
    capture(tmp_path, webgl, name="webgl")
    assert claims == [motion.capture_claim_bytes(340, 60), motion.capture_claim_bytes(340, 60, webgl=True)]
    assert claims[1] > claims[0] + motion._WEBGL_BASE_BYTES


def test_a_capture_waiting_for_memory_holds_no_turn_and_a_still_claims_its_own(tmp_path, monkeypatch):
    """The gate is full and two clips wait for memory. They hold no turn
    among the captures. A still claims its page's memory at the gate like a
    clip (a collage of large photos held 1.1 GB), so it waits in the line
    too, and starts as soon as the gate has room."""
    import fftools
    import playwright.async_api

    class Driver:
        async def __aenter__(self):
            return "driver"

        async def __aexit__(self, *exc):
            return False
    monkeypatch.setattr(playwright.async_api, "async_playwright", Driver)
    launched: list[str] = []

    async def launch(p):
        launched.append(p)
        raise RuntimeError("no browser in this test")
    monkeypatch.setattr(motion, "_launch", launch)
    gate = fftools._gate
    held, claimed = gate.held, gate.claimed
    gate.held, gate.claimed = fftools.MAX_RENDERS, fftools.render_budget_bytes()

    async def main():
        doc = motion.PageDoc(b"<p>page</p>", None)
        clips = [asyncio.create_task(motion._capture_frames(
            motion.PageDoc(b"<p>page</p>", None), tmp_path, 64, 64, 10.0, 0.3, False,
            deadline=time.monotonic() + 30.0)) for _ in range(motion._CAPTURES_AT_ONCE)]
        await asyncio.sleep(0.2)
        assert len(gate.line) == motion._CAPTURES_AT_ONCE and launched == []
        assert motion._capture_slot()._value == motion._CAPTURES_AT_ONCE
        still = asyncio.create_task(motion._capture_still(doc, 64, 64, 0.0, False, 1.0,
                                                          deadline=time.monotonic() + 30.0))
        await asyncio.sleep(0.2)
        assert len(gate.line) == motion._CAPTURES_AT_ONCE + 1 and launched == []
        for clip in clips:
            clip.cancel()
        await asyncio.gather(*clips, return_exceptions=True)
        gate.held, gate.claimed = held, claimed
        gate._wake()
        with pytest.raises(RuntimeError, match="no browser in this test"):
            await asyncio.wait_for(still, 10.0)
    try:
        asyncio.run(main())
        assert not gate.line
    finally:
        gate.held, gate.claimed = held, claimed
    assert launched == ["driver"]
