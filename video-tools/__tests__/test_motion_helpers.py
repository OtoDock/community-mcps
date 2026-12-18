"""The tool's motion helpers (``kit/vt-motion.js``): every one a function of
the frame's time, with the numbers a careful motion designer uses.

The helpers run in a page the tool's own browser loads, served by the page's
route, and are stepped by the runtime as a capture steps them.
"""

import asyncio
import math

import pytest

from conftest import same_path

import motion
from motion_engine import page as page_mod
from test_motion_contract import BOX_STYLE, box_left, capture, needs_browser

pytestmark = needs_browser

PAGE = """<!doctype html><html><head><style>html,body{margin:0}</style>
<script src="/__kit__/vt-motion.js"></script></head><body>
<p id=line style="width:120px;font:16px sans-serif">Screen in. Peel the film. Head on.</p>
<div id=stage style="position:absolute;width:400px;height:300px"></div><b id=n></b><i id=typed></i>
</body></html>"""


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch):
    monkeypatch.setattr(motion, "_resolve_path", same_path)


def in_page(script: str):
    """The value of ``script`` (an async function's source) in a page that
    loaded the helpers. ``step(t)`` inside it runs one frame at t."""
    from playwright.async_api import async_playwright

    async def main():
        doc = await motion._prepare_page_doc(PAGE, None)
        async with async_playwright() as p:
            browser = await motion._launch_for(p, doc)
            try:
                context = await motion._page_context(browser, doc, viewport={"width": 400, "height": 300})
                page = await context.new_page()
                await page_mod.install(page, {"width": 400, "height": 300, "fps": 30, "duration": 4, "frames": 120})
                await page.add_init_script("window.step = (t) => window.__vtEngine.step(t, t * 1000);")
                await page.goto(motion.PAGE_URL, wait_until="load")
                return await page.evaluate(script)
            finally:
                await browser.close()
    return asyncio.run(main())


def test_eases_by_role_and_springs_by_their_damping():
    got = in_page("""async () => {
      const { ease, spring, seg } = vtMotion;
      const xs = Array.from({ length: 101 }, (_, i) => i / 100);
      const run = (curve) => xs.map(curve);
      return {
        ends: [ease.linear, ease.arrive, ease.move, ease.exit, ease.overshoot(), spring(1), spring(0.8), spring(0.5)]
          .map((curve) => [curve(0), curve(1)]),
        arriveHalf: ease.arrive(0.5), moveHalf: ease.move(0.5), exitHalf: ease.exit(0.5),
        arriveRises: run(ease.arrive).every((y, i, all) => i === 0 || y >= all[i - 1]),
        overshootTop: Math.max(...run(ease.overshoot(1.4))),
        critical: Math.max(...run(spring(1))), restrained: Math.max(...run(spring(0.8))),
        playful: Math.max(...run(spring(0.5))), nearEnd: [spring(1)(0.999), spring(0.8)(0.999), spring(0.5)(0.999)],
        segs: [seg(0.9, 1, 2), seg(2, 1, 2), seg(5, 1, 2), seg(2, 1, 2, ease.exit), seg(1, 1, 0), seg(0.9, 1, 0)],
      };
    }""")
    for start, end in got["ends"]:
        assert abs(start) < 1e-9 and end == 1
    # Arrivals are nearly there at half time, exits have barely left.
    assert got["arriveHalf"] > 0.95 and got["moveHalf"] == 0.5 and got["exitHalf"] == 0.0625
    assert got["arriveRises"]
    assert 1.05 < got["overshootTop"] < 1.2
    assert got["critical"] <= 1.0 and 1.0 < got["restrained"] < 1.03 and 1.1 < got["playful"] < 1.2
    assert all(abs(value - 1) < 0.002 for value in got["nearEnd"])
    assert got["segs"] == [0, 0.5, 1, 0.0625, 1, 0]


def test_random_numbers_and_noise_are_the_same_on_every_run():
    script = """async () => {
      const a = vtMotion.rng(7), b = vtMotion.rng(7), c = vtMotion.rng(8);
      const wave = vtMotion.noise(3);
      return { a: [a(), a(), a(), a()], b: [b(), b(), b(), b()], c: [c(), c()],
               wave: Array.from({ length: 200 }, (_, i) => wave(i / 20)) };
    }"""
    got, again = in_page(script), in_page(script)
    assert got == again
    assert got["a"] == got["b"] and got["a"][:2] != got["c"] and len(set(got["a"])) == 4
    assert all(0 <= value < 1 for value in got["a"] + got["c"])
    assert all(-1 <= value <= 1 for value in got["wave"]) and len({round(v, 3) for v in got["wave"]}) > 50
    assert max(abs(a - b) for a, b in zip(got["wave"], got["wave"][1:])) < 0.2


def test_text_is_split_into_words_lines_and_letters_and_still_read_whole():
    got = in_page("""async () => {
      await document.fonts.ready;
      const line = document.getElementById('line');
      const text = line.textContent;
      const words = vtMotion.split(line, 'words').map((span) => span.textContent);
      const afterWords = [line.textContent, line.getAttribute('aria-label')];
      line.textContent = text;
      const lines = vtMotion.split(line, 'lines').map((spans) => spans.map((span) => span.textContent).join(' '));
      line.textContent = text;
      const letters = vtMotion.split(line, 'chars').length;
      return { words, afterWords, lines, letters, hold: vtMotion.times.hold(text) };
    }""")
    assert got["words"] == ["Screen", "in.", "Peel", "the", "film.", "Head", "on."]
    assert got["afterWords"] == ["Screen in. Peel the film. Head on."] * 2
    assert len(got["lines"]) >= 2 and " ".join(got["lines"]) == "Screen in. Peel the film. Head on."
    assert got["letters"] == len("Screenin.Peelthefilm.Headon.")
    assert math.isclose(got["hold"], 0.5 + 0.3 * 7)


def test_words_arrive_one_after_the_other_and_leave_sooner_than_they_came():
    got = in_page("""async () => {
      const spans = vtMotion.split(document.getElementById('line'), 'words');
      const arrived = vtMotion.enter(spans, { at: 0.2 });
      const left = vtMotion.exit(spans, { at: 3 });
      const read = () => spans.map((span) => [Number(span.style.opacity), span.style.transform]);
      const at = {};
      for (const t of [0, 0.2, 0.31, 0.45, arrived, 3, 3.1, left]) { await step(t); at[t.toFixed(3)] = read(); }
      return { arrived, left, at, arrive: vtMotion.ease.arrive(0.25 / 0.5), exit: vtMotion.ease.exit(0.1 / 0.275) };
    }""")
    # Seven words, 110 ms apart, half a second each; the exit takes 55% of that, all together.
    assert math.isclose(got["arrived"], 0.2 + 6 * 0.11 + 0.5) and math.isclose(got["left"], 3 + 0.275)
    at = got["at"]
    assert all(opacity == 0 for opacity, _ in at["0.000"]) and at["0.000"][0][1] == "translate(0px, 28px)"
    # At 0.45 s the first word is a quarter second in, the fourth has not started.
    assert math.isclose(at["0.450"][0][0], got["arrive"], abs_tol=1e-5) and at["0.450"][3][0] == 0
    assert [opacity for opacity, _ in at["0.310"]][:3] == sorted([o for o, _ in at["0.310"]][:3], reverse=True)
    assert all(opacity == 1 and transform in ("", "translate(0px, 0px)") for opacity, transform in at["1.360"])
    assert all(math.isclose(opacity, 1 - got["exit"], abs_tol=1e-5) for opacity, _ in at["3.100"])
    assert all(opacity == 0 for opacity, _ in at["3.275"])


def test_a_label_comes_out_of_a_blur_a_little_smaller_in_a_third_of_a_second():
    got = in_page("""async () => {
      const label = document.getElementById('n');
      const end = vtMotion.blurIn(label, { at: 1 });
      const at = [];
      for (const t of [0.9, 1, 1.15, end]) {
        await step(t);
        at.push([Number(label.style.opacity), label.style.transform, label.style.filter]);
      }
      return { end, at };
    }""")
    assert math.isclose(got["end"], 1.3)
    assert got["at"][0] == got["at"][1] == [0, "scale(0.94)", "blur(14px)"]
    opacity, transform, blur = got["at"][2]
    assert 0.9 < opacity < 1 and transform.startswith("scale(0.99") and blur.startswith("blur(0.")
    assert got["at"][3] == [1, "scale(1)", ""]


def test_a_typist_a_counter_a_drift_a_camera_and_a_cursor_follow_the_time():
    got = in_page("""async () => {
      const typed = document.getElementById('typed'), number = document.getElementById('n');
      const stage = document.getElementById('stage');
      const keys = vtMotion.typist(typed, 'Head on.', { at: 0.5, rate: 10, seed: 4, caret: '|' });
      const same = vtMotion.typist(document.createElement('i'), 'Head on.', { at: 0.5, rate: 10, seed: 4 });
      const counted = vtMotion.counter(number, { to: 1250, at: 1, duration: 1.4, curve: vtMotion.ease.linear });
      const view = vtMotion.camera(stage, [{ t: 0, x: 200, y: 150, zoom: 1 }, { t: 2, x: 100, y: 50, zoom: 4 }], { move: 1 });
      const pointer = vtMotion.cursor([{ t: 0, x: 10, y: 10 }, { t: 1, x: 110, y: 10, click: true }], { move: 1 });
      const at = {};
      for (const t of [0, 0.5, keys.keys[3] + 0.001, keys.end, 1.7, 2, 2.4]) {
        await step(t);
        at[t.toFixed(2)] = [typed.textContent, number.textContent, stage.style.transform, pointer.style.transform];
      }
      return { keys, same: same.keys, counted, at, mid: view(1.5), tabular: number.style.fontVariantNumeric,
               ring: [...document.body.children].filter((el) => el.style.borderRadius === '50%')[0].style.opacity };
    }""")
    keys = got["keys"]["keys"]
    assert len(keys) == 8 and keys == got["same"] and keys == sorted(keys)
    # Ten keys a second, each up to 35% early or late.
    gaps = [b - a for a, b in zip([0.5, *keys], keys)]
    assert all(0.065 - 1e-9 <= gap <= 0.135 + 1e-9 for gap in gaps) and len({round(g, 4) for g in gaps}) > 4
    values = list(got["at"].values())
    assert values[0][0] == "|" and values[2][0] == "Head|" and values[3][0] == "Head on."
    assert math.isclose(got["counted"], 2.4) and got["tabular"] == "tabular-nums"
    assert [v[1] for v in values][-3:] == ["625", "893", "1,250"] and values[0][1] == "0"
    # The camera: the stage's point in the middle of the 400 by 300 frame, zoom through its logarithm.
    assert values[0][2] == "translate(0px, 0px) scale(1)" and values[5][2] == "translate(-200px, -50px) scale(4)"
    assert got["mid"] == {"x": 150, "y": 100, "zoom": 2}
    # The cursor arcs between its points and rings where it clicked.
    assert values[0][3] == "translate(10px, 10px)" and values[5][3] == "translate(110px, 10px)"
    assert 0 < float(got["ring"]) < 1e-3 or got["ring"] == "0"


def test_the_safe_areas_are_the_middle_of_the_clip():
    got = in_page("async () => [vtMotion.safe('title'), vtMotion.safe('action')]")
    assert got == [{"left": 40, "top": 30, "width": 320, "height": 240},
                   {"left": 20, "top": 15, "width": 360, "height": 270}]


def test_a_helper_moves_what_the_capture_pictures(tmp_path):
    """Through the capture itself: the box comes in from 300 px to its place."""
    html = (f"<!doctype html><html><head>{BOX_STYLE}<script src='/__kit__/vt-motion.js'></script></head>"
            "<body><div id=b></div><script>"
            "vtMotion.enter('#b', { duration: 1, from: { x: 300, opacity: 1 }, curve: vtMotion.ease.linear });"
            "</script></body></html>")
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [300, 200, 100]
    assert failed == [] and doc.refused == []
