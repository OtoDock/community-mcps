"""The kit: the libraries a page finds in the image, with no network.

The kit is built from ``kit/package.json`` (``npm ci --ignore-scripts``
then ``node build.mjs`` in ``kit/``, as the image's build stage does). Each
library is loaded by a page of its own through the page's route, moves a box
from the frame's time, and asks for nothing the route refuses.
"""

import asyncio
import hashlib
import json
import mimetypes
import os
import re

import pytest

from conftest import HAVE_FFMPEG

import motion
from motion_engine import page as page_mod
from test_motion_contract import BOX_STYLE, ORANGE, box_left, capture, digest, needs_browser

KIT = page_mod.KIT_DIR
LIB = page_mod.kit_lib()
needs_kit = pytest.mark.skipif(
    LIB is None, reason="the kit is not built: cd kit && npm ci --ignore-scripts && node build.mjs")
needs_modules = pytest.mark.skipif(not (KIT / "node_modules" / "three").is_dir(),
                                   reason="the kit's packages are not installed: cd kit && npm ci --ignore-scripts")
CONF = json.loads((KIT / "package.json").read_text(encoding="utf-8"))["vtKit"]
INDEX = json.loads((LIB / "index.json").read_text(encoding="utf-8")) if LIB else {"files": {}}

# A Lottie file made here: a 20 px box that moves 300 px in one second.
LOTTIE = {"v": "5.7.0", "fr": 30, "ip": 0, "op": 30, "w": 340, "h": 60, "nm": "box", "ddd": 0, "assets": [], "layers": [{
    "ddd": 0, "ind": 1, "ty": 4, "nm": "box", "sr": 1, "ao": 0, "ip": 0, "op": 30, "st": 0, "bm": 0,
    "ks": {"o": {"a": 0, "k": 100}, "r": {"a": 0, "k": 0}, "a": {"a": 0, "k": [0, 0, 0]},
           "s": {"a": 0, "k": [100, 100, 100]},
           "p": {"a": 1, "k": [{"i": {"x": [1], "y": [1]}, "o": {"x": [0], "y": [0]}, "t": 0, "s": [10, 30, 0]},
                               {"t": 30, "s": [310, 30, 0]}]}},
    "shapes": [{"ty": "gr", "it": [
        {"ty": "rc", "d": 1, "s": {"a": 0, "k": [20, 20]}, "p": {"a": 0, "k": [0, 0]}, "r": {"a": 0, "k": 0}},
        {"ty": "fl", "c": {"a": 0, "k": [1, 0.502, 0, 1]}, "o": {"a": 0, "k": 100}, "r": 1},
        {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]},
         "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}}]}]}]}

_PLAIN = "<style>html,body{margin:0;background:#000;color:#fff}</style>"
_GL = '<meta name="vt-needs" content="webgl">' + _PLAIN
_THREE = """import * as THREE from 'three';
const renderer = new THREE.WebGLRenderer({ antialias: false });
renderer.setPixelRatio(1); renderer.setSize(340, 60);
document.body.appendChild(renderer.domElement);
const scene = new THREE.Scene();
const camera = new THREE.OrthographicCamera(0, 340, 60, 0, -100, 100);
const orange = new THREE.MeshBasicMaterial({ color: new THREE.Color().setRGB(1, 128 / 255, 0, THREE.SRGBColorSpace) });
const box = new THREE.Mesh(new THREE.BoxGeometry(20, 20, 20), orange);
scene.add(box);
"""


def _page(head: str, body: str) -> str:
    return f"<!doctype html><html><head>{head}</head><body>{body}</body></html>"


# One page a library. Each moves the box to 300 px times t, by the way a
# page uses that library: the bare name its import map gives, or a script tag.
PAGES = {
    "anime.js by its name": _page(BOX_STYLE, """<div id=b></div><script type=module>
        import { createTimeline } from 'animejs';
        const timeline = createTimeline({ autoplay: false });
        timeline.add('#b', { left: '300px', duration: 1000, ease: 'linear' });
        vt.anime(timeline);
    </script>"""),
    "anime.js by a script tag": _page(BOX_STYLE, """<div id=b></div>
        <script src="/__kit__/animejs/dist/bundles/anime.umd.min.js"></script><script>
        vt.anime(anime.animate('#b', { translateX: 300, duration: 1000, ease: 'linear', autoplay: false }));
    </script>"""),
    "d3's transitions on the faked clock": _page(BOX_STYLE, """<div id=b></div><script type=module>
        import * as d3 from 'd3';
        vt.d3(d3);
        vt.start(() => { d3.select('#b').transition().duration(1000).ease(d3.easeLinear).style('left', '300px'); });
    </script>"""),
    "d3 by a script tag, drawn from t": _page(BOX_STYLE, """<div id=b></div>
        <script src="/__kit__/d3/dist/d3.min.js"></script><script>
        const x = d3.scaleLinear().domain([0, 1]).range([0, 300]);
        window.vtRender = (t) => { d3.select('#b').style('left', x(t) + 'px'); };
    </script>"""),
    "dotLottie": _page(_PLAIN, """<canvas id=c width=340 height=60 style="width:340px;height:60px"></canvas>
        <script type=module>
        import { DotLottie } from '@lottiefiles/dotlottie-web';
        vt.lottie(new DotLottie({ canvas: document.getElementById('c'), data: %s, autoplay: false,
                                  renderConfig: { devicePixelRatio: 1, autoResize: false } }));
    </script>""" % json.dumps(json.dumps(LOTTIE))),
    # The scene's shaders are compiled once before the first frame, and a
    # frame waits for an update that is asynchronous.
    "three.js with its addons": _page(_GL, """<script type=module>
        %s
        import { RoundedBoxGeometry } from 'three/addons/geometries/RoundedBoxGeometry.js';
        import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
        import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
        const loaded = [RoundedBoxGeometry, GLTFLoader, OrbitControls].every((kind) => typeof kind === 'function');
        let compiled = 0;
        const compile = renderer.compileAsync.bind(renderer);
        renderer.compileAsync = (...given) => { compiled += 1; return compile(...given); };
        vt.three({ renderer, scene, camera, update: async (t) => {
          const before = compiled;
          await (await fetch('/__kit__/vt-runtime.js')).text();
          box.position.set(loaded && before === 1 ? 10 + 300 * t : 320, 30, 0);
        } });
    </script>""" % _THREE),
    "troika's text, Latin and Greek": _page(_GL, """<script type=module>
        %s
        import { Text } from 'troika-three-text';
        const text = new Text();
        Object.assign(text, { text: 'Τίτλος Title ■', fontSize: 20, color: 0xffffff });
        text.position.set(0, -200, 0);
        scene.add(text);
        let glyphs = 0;
        vt.ready(new Promise((done) => text.sync(() => { glyphs = text.textRenderInfo.glyphBounds.length / 4; done(); })));
        vt.three({ renderer, scene, camera, update: (t) => { box.position.set(glyphs === 12 ? 10 + 300 * t : 320, 30, 0); } });
    </script>""" % _THREE),
    "KaTeX with its fonts": _page(BOX_STYLE + '<link rel="stylesheet" href="/__kit__/katex/dist/katex.min.css">',
                                  """<div id=m style="color:#fff"></div><div id=b></div><script type=module>
        import katex from 'katex';
        katex.render('E = mc^2', document.getElementById('m'));
        vt.ready(document.fonts.ready);
        window.vtRender = (t) => {
          const set = document.querySelector('.katex')
            && [...document.fonts].some((face) => face.family.includes('KaTeX') && face.status === 'loaded');
          document.getElementById('b').style.left = (set ? 300 * t : 310) + 'px';
        };
    </script>"""),
    "the fonts, Greek included": _page(
        BOX_STYLE + '<link rel="stylesheet" href="/__kit__/fonts/inter/wght.css">'
        '<link rel="stylesheet" href="/__kit__/fonts/fraunces/wght.css">',
        """<p style="font:700 10px 'Inter Variable';margin:0;color:#fff">Τίτλος Title
        <i style="font:400 10px 'Fraunces Variable'">serif</i></p><div id=b></div><script>
        vt.ready(Promise.all([document.fonts.load("700 10px 'Inter Variable'", 'Τίτλος Title'),
                              document.fonts.load("400 10px 'Fraunces Variable'", 'serif')]));
        window.vtRender = (t) => {
          const loaded = [...document.fonts].filter((face) => face.status === 'loaded')
            .map((face) => face.family.replace(/['"]/g, ''));
          const set = loaded.includes('Inter Variable') && loaded.includes('Fraunces Variable');
          document.getElementById('b').style.left = (set ? 300 * t : 310) + 'px';
        };
    </script>"""),
}
# A bar that grows to 300 px in one second by the chart's own animation.
ECHARTS = _page(_PLAIN, """<div id=chart style="width:340px;height:60px"></div><script type=module>
    import * as echarts from 'echarts';
    const chart = echarts.init(document.getElementById('chart'), null, { renderer: 'canvas', devicePixelRatio: 1 });
    vt.echarts(chart, {
      backgroundColor: '#000', grid: { left: 0, right: 40, top: 20, bottom: 20 },
      xAxis: { type: 'value', min: 0, max: 300, show: false }, yAxis: { type: 'category', data: ['a'], show: false },
      animationDuration: 1000, animationEasing: 'linear',
      series: [{ type: 'bar', data: [300], barWidth: 20, itemStyle: { color: 'rgb(255,128,0)' } }],
    });
</script>""")


@pytest.fixture(autouse=True)
def _session_files_are_counted(monkeypatch):
    """Paths resolve as given, and every name the tool resolves is kept: a
    page of the kit alone asks the platform about nothing."""
    asked: list[str] = []

    async def resolve(path, writing=False):
        asked.append(path)
        return path
    monkeypatch.setattr(motion, "_resolve_path", resolve)
    return asked


def _bar_right(png) -> int | None:
    from PIL import Image
    image = Image.open(png).convert("RGB")
    columns = [x for x in range(image.width)
               if all(abs(a - b) <= 24 for a, b in zip(image.getpixel((x, 30)), ORANGE))]
    return max(columns) + 1 if columns else None


# --- the record -------------------------------------------------------------------


@needs_kit
def test_every_file_of_the_kit_is_recorded_with_its_source_and_a_license_on_the_list():
    allowed = set(CONF["licenses"])
    # The licenses the kit takes, and the two public-domain grants that sit
    # inside the bundles of d3 (robust-predicates) and ECharts (tslib).
    assert allowed == {"CC0-1.0", "MIT", "ISC", "BSD-2-Clause", "BSD-3-Clause", "Zlib", "Apache-2.0", "OFL-1.1",
                       "Unlicense", "0BSD"}
    assert len(INDEX["files"]) > 100
    for name, record in INDEX["files"].items():
        assert set(record["license"].split(" AND ")) <= allowed, (name, record["license"])
        assert record["source"].startswith(("npm:", "git:https://", "generated from npm:")), name
        body = (LIB / name).read_bytes()
        assert (len(body), hashlib.sha256(body).hexdigest()) == (record["bytes"], record["sha256"]), name
    # fontconfig before 2.14 writes a .uuid into each font folder it scans.
    on_disk = {p.relative_to(LIB).as_posix() for p in (LIB).rglob("*") if p.is_file() and p.name != ".uuid"}
    assert on_disk == set(INDEX["files"]) | {"index.json", "THIRD_PARTY_NOTICES.txt"}


@needs_kit
def test_the_versions_served_are_the_ones_the_lock_pins():
    lock = json.loads((KIT / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    wanted = json.loads((KIT / "package.json").read_text(encoding="utf-8"))["dependencies"]
    for source in INDEX["packages"]:
        if source["source"].startswith("npm:"):
            locked = lock[f"node_modules/{source['name']}"]
            assert locked["version"] == source["version"] and locked["integrity"].startswith("sha512-")
            assert wanted.get(source["name"], source["version"]) == source["version"]
    # Exact versions only: the lock and the image move when someone moves them.
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", version) for version in wanted.values())
    assert re.fullmatch(r"[0-9a-f]{40}", CONF["git"][0]["commit"])


@needs_kit
def test_the_notices_carry_every_source_and_the_texts_a_license_asks_for():
    notices = (LIB / "THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
    for source in INDEX["packages"]:
        assert source["name"] in notices, source["name"]
    for text in ("Apache ECharts\nCopyright 2017-", "The Apache Software Foundation",   # ECharts' NOTICE
                 "Copyright 2010-2016 Mike Bostock",                                    # the d3 in its bundle
                 "Copyright (c) 2017, Baidu Inc.",                                      # zrender
                 "Copyright (c) Microsoft Corporation.",                                # tslib, in ECharts
                 "Copyright 2001 Robert Penner",                                        # d3-ease, in d3
                 "released into the public domain",                                     # robust-predicates, in d3
                 "Copyright 2002 Cynthia Brewer, Mark Harrower",                        # ColorBrewer, in d3
                 "Copyright 2008-2012 Charles Karney",                                  # GeographicLib, in d3
                 "Observable, Inc.",                                                    # d3-delaunay, in d3
                 "Copyright (c) 2009-2010 Design Science, Inc.",                        # KaTeX's fonts
                 "Reserved Font Names KaTeX_AMS",
                 "Copyright (c) 2016 Photopea", "Steffen Hanikel",                      # inside troika's bundle
                 "SIL OPEN FONT LICENSE Version 1.1", "The Noto Project Authors",
                 "Draco, Copyright Google Inc.", "Basis Universal, Copyright Binomial LLC"):
        assert text in notices, text


@needs_kit
def test_code_and_fonts_inside_a_package_are_recorded_under_their_own_license():
    """KaTeX's fonts are OFL, as their own name tables say. d3's bundle is
    every d3 module, three of which carry another party's notice."""
    fonts = {name: record["license"] for name, record in INDEX["files"].items() if name.startswith("katex/dist/fonts/")}
    assert len(fonts) == 20 and set(fonts.values()) == {"OFL-1.1"}
    assert INDEX["files"]["katex/dist/katex.min.js"]["license"] == "MIT"
    assert INDEX["files"]["d3/dist/d3.min.js"]["license"] == "ISC AND BSD-3-Clause AND Apache-2.0 AND MIT AND Unlicense"
    named = {path.split("/")[1] for path in CONF["packages"]["d3"]["license_files"]}
    assert {"d3-scale-chromatic", "d3-geo", "d3-delaunay", "d3-ease", "delaunator", "internmap",
            "robust-predicates"} <= named


@needs_modules
def test_every_module_inside_d3s_bundle_has_its_license_in_the_notices():
    inside = json.loads((KIT / "node_modules" / "d3" / "package.json").read_text(encoding="utf-8"))["dependencies"]
    named = {path.split("/")[1] for path in CONF["packages"]["d3"]["license_files"]}
    assert set(inside) <= named and len(inside) == 30


@needs_kit
def test_the_import_map_names_files_the_kit_has():
    kit = page_mod.kit()
    assert {"animejs", "three", "three/addons/", "troika-three-text", "d3", "echarts",
            "@lottiefiles/dotlottie-web", "katex"} <= set(kit.imports)
    for name, address in kit.imports.items():
        assert address.startswith(page_mod.KIT_PREFIX)
        inside = address[len(page_mod.KIT_PREFIX):]
        if name.endswith("/"):
            assert any(known.startswith(inside) for known in kit.files), name
        else:
            assert inside in kit.files, name


@needs_kit
def test_every_address_of_another_host_a_library_names_is_answered_from_the_kit():
    """A library falls back to a CDN by itself: its wasm, its font data.
    Each such address in the kit's files is one the route answers."""
    cdn = re.compile(rb"https?://(?:cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com|esm\.sh|cdn\.skypack\.dev|"
                     rb"[a-z.]*googleapis\.com|[a-z.]*gstatic\.com)/[^\s\"'`)<>]*")
    # Loaded only by a debug switch of troika's that no page of ours sets.
    known = {"https://cdn.jsdelivr.net/gh/KhronosGroup/WebGLDeveloperTools@b42e702/src/debug/webgl-debug.js"}
    named = set()
    for name in INDEX["files"]:
        if name.endswith((".js", ".mjs", ".css")):
            named.update(m.decode() for m in cdn.findall((LIB / name).read_bytes()))
    named = {url for url in named - known if "${" not in url}
    assert len(named) >= 3
    for url in sorted(named):
        probe = url if url.rsplit("/", 1)[-1].count(".") else url + "/font-meta/latin.json"
        answer = page_mod.kit_file(probe, motion.ORIGIN)
        assert answer is not None and answer.path is not None, url


@needs_kit
def test_a_kit_address_is_a_name_on_the_list_never_a_path_that_is_walked():
    origin = motion.ORIGIN
    wasm = page_mod.kit_file(f"{origin}/__kit__/dotlottie-web/dist/dotlottie-player.wasm", origin)
    assert wasm.path.is_file() and wasm.mime == "application/wasm"
    assert page_mod.kit_file(f"{origin}/__kit__/three/build/three.module.js?v=1", origin).mime == "text/javascript"
    assert page_mod.kit_file(f"{origin}/__kit__/bidi-js/dist/bidi.mjs", origin).mime == "text/javascript"
    for name in ("../motion.py", "three/../../motion.py", "%2e%2e/motion.py", "index.json", "lib/index.json",
                 "THIRD_PARTY_NOTICES.txt", "three/build/", "nothing.js", "/etc/passwd"):
        refused = page_mod.kit_file(f"{origin}/__kit__/{name}", origin)
        assert refused is not None and refused.path is None, name
    # Not the kit's: the session's own names and the hosts no library names.
    assert page_mod.kit_file(f"{origin}/workspace/a.png", origin) is None
    assert page_mod.kit_file(f"{origin}/__page__/index.html", origin) is None
    assert page_mod.kit_file("https://cdn.jsdelivr.net/npm/three@0.187.0/build/three.module.js", origin) is None
    assert page_mod.kit_file("https://evil.example/__kit__/vt-runtime.js", origin) is None


def test_the_tools_own_scripts_are_served_without_a_built_kit():
    for name in ("vt-runtime.js", "vt-motion.js"):
        answer = page_mod.kit_file(f"{motion.ORIGIN}/__kit__/{name}", motion.ORIGIN)
        assert answer.path == KIT / name and answer.mime == "text/javascript"


# --- the import map ---------------------------------------------------------------


@needs_kit
def test_a_document_with_a_module_gets_the_import_map_first_in_its_head():
    module = b'<script type="module">import "three";</script>'
    with_head = page_mod.with_import_map(b"<!DOCTYPE html><html lang=en><head><title>t</title></head>" + module)
    assert with_head.startswith(b'<!DOCTYPE html><html lang=en><head><script type="importmap">{"imports": {')
    assert with_head.endswith(b"</script><title>t</title></head>" + module)
    assert page_mod.with_import_map(b"<!doctype html><html>" + module).startswith(
        b'<!doctype html><html><script type="importmap">')
    assert page_mod.with_import_map(b"<!doctype html>" + module).startswith(b'<!doctype html><script type="importmap">')
    assert page_mod.with_import_map(module).startswith(b'<script type="importmap">')
    assert b"importmap" in page_mod.with_import_map(b"<script>import('d3').then(run)</script>")
    assert json.loads(with_head.split(b'<script type="importmap">')[1].split(b"</script>")[0])["imports"]["three"] \
        == "/__kit__/three/build/three.module.js"


@needs_kit
def test_the_import_map_goes_into_the_documents_real_head():
    """A comment or a script that names a head is not the head, and neither
    is an element whose name only starts like it."""
    module = b'<script type="module">import "three";</script>'
    for before in (b"<!-- the <head> holds the styles -->", b"<head-line>News</head-line>",
                   b"<script>var s = '<head>';</script>"):
        got = page_mod.with_import_map(b"<!doctype html><html>" + before + b"<head><title>t</title></head>" + module)
        assert got == (b"<!doctype html><html>" + before + b"<head>" + got[got.index(b'<script type="importmap">'):
                                                                         got.index(b"<title>")]
                       + b"<title>t</title></head>" + module), before
        assert got.count(b'type="importmap"') == 1


@needs_kit
def test_a_documents_own_import_map_comes_first_so_its_rules_win():
    """The browser keeps the first rule for a name. The kit's map goes right
    after the page's own, the last of them when it has several."""
    own = b'<script type="importmap">{"imports": {"three": "/workspace/vendor/three.module.js"}}</script>'
    second = b"<script type='importmap'>{\"imports\": {\"mine\": \"/workspace/mine.mjs\"}}</script>"
    module = b'<script type="module">import "three";</script>'
    got = page_mod.with_import_map(b"<!doctype html><html><head>" + own + b"</head>" + module)
    assert got.startswith(b"<!doctype html><html><head>" + own + b'<script type="importmap">{"imports": {"animejs"')
    both = page_mod.with_import_map(b"<!doctype html><html><head>" + own + b"<title>t</title>" + second + b"</head>" + module)
    assert both.index(second) < both.index(b'{"imports": {"animejs"') and both.count(b"importmap") == 3
    # A map written inside a comment is not the page's.
    commented = page_mod.with_import_map(b"<!doctype html><html><head><!-- " + own + b" --></head>" + module)
    assert commented.startswith(b'<!doctype html><html><head><script type="importmap">{"imports": {"animejs"')


def test_a_document_with_no_module_is_served_as_it_was_written():
    for html in (b"<!doctype html><html><head></head><body><script>var important = 1;</script></body></html>",
                 b"<p>plain</p>", b""):
        assert page_mod.with_import_map(html) == html


def test_every_file_gets_its_kind_from_one_table_fonts_included(monkeypatch):
    """Python's own table has no font kinds, and the image has no system
    table beside it: the tool adds them, for a session's fonts and the kit's."""
    monkeypatch.setattr(mimetypes, "_db", mimetypes.MimeTypes())
    assert mimetypes.guess_type("a.woff2")[0] is None
    kinds = {suffix: page_mod.kit_file(f"{motion.ORIGIN}/__kit__/x{suffix}", motion.ORIGIN).mime
             for suffix in (".js", ".mjs", ".json", ".css", ".wasm", ".woff2", ".woff", ".ttf", ".otf", ".bin")}
    assert kinds == {".js": "text/javascript", ".mjs": "text/javascript", ".json": "application/json",
                     ".css": "text/css", ".wasm": "application/wasm", ".woff2": "font/woff2",
                     ".woff": "font/woff", ".ttf": "font/ttf", ".otf": "font/otf",
                     ".bin": "application/octet-stream"}
    # The route serves a session's own file by the same table.
    assert page_mod.kind_of("/agents/a/workspace/brand/Title.WOFF2") == "font/woff2"
    assert page_mod.kind_of("/agents/a/workspace/clip.mp4") == "video/mp4"


# --- each library, in a page -------------------------------------------------------


@needs_kit
@needs_browser
@pytest.mark.parametrize("name", list(PAGES))
def test_a_library_loads_with_no_network_and_follows_the_frames_time(tmp_path, _session_files_are_counted, name):
    """The box is at 300 px times 0, 1/3 and 2/3. Nothing the page asked for
    was refused, and the platform was asked about no file."""
    frames, failed, doc = capture(tmp_path, PAGES[name])
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert failed == [] and doc.refused == [] and doc.late == []
    assert doc.served == 0 and _session_files_are_counted == []


@needs_kit
@needs_browser
def test_a_lottie_file_is_set_between_its_own_frames(tmp_path):
    """Eight pictures a second of a file with thirty frames a second: every
    picture but the first falls between two of the file's frames, and the
    box is where the time says, not where the nearest whole frame has it."""
    frames, failed, _ = capture(tmp_path, PAGES["dotLottie"], fps=8.0)
    lefts = [box_left(f) for f in frames]
    assert [abs(left - 300 * n / 8) <= 1.5 for n, left in enumerate(lefts)] == [True] * 8, lefts
    assert failed == []


@needs_kit
@needs_browser
def test_an_anime_timeline_starts_at_its_second_of_the_clip(tmp_path):
    html = _page(BOX_STYLE, """<div id=b></div><script type=module>
        import { createTimeline } from 'animejs';
        const timeline = createTimeline({ autoplay: false });
        timeline.add('#b', { left: '300px', duration: 500, ease: 'linear' });
        vt.anime(timeline, { at: 0.5 });
    </script>""")
    frames, failed, _ = capture(tmp_path, html, fps=4.0)
    assert [box_left(f) for f in frames] == [0, 0, 0, 150]
    assert failed == []


@needs_kit
@needs_browser
def test_a_charts_own_animation_runs_at_the_frames_time_the_same_twice(tmp_path, _session_files_are_counted):
    """ECharts animates on the faked clock from the moment capture starts:
    its bar is as long as the frame's own time says, to the pixel, not as
    long as at the clock's last tick. Two runs give the same frames."""
    frames, failed, doc = capture(tmp_path, ECHARTS, fps=4.0, name="one")
    rights = [_bar_right(f) for f in frames]
    assert rights[0] is None
    assert [abs(right - 300 * n / 4) <= 1 for n, right in enumerate(rights) if n] == [True, True, True], rights
    assert failed == [] and doc.refused == [] and _session_files_are_counted == []
    again, _, _ = capture(tmp_path, ECHARTS, fps=4.0, name="two")
    assert digest(frames) == digest(again)


@needs_kit
@needs_browser
def test_text_in_a_script_the_kit_has_no_font_for_is_said_not_drawn_wrong(tmp_path):
    """troika asks its font data for a face of each script. The kit ships a
    few scripts: a face of another is refused, and named in what failed."""
    html = _page(_GL, """<script type=module>
        %s
        import { Text } from 'troika-three-text';
        const text = new Text();
        Object.assign(text, { text: 'สวัสดี', fontSize: 20, color: 0xffffff });
        scene.add(text);
        text.sync();
        vt.ready(new Promise((done) => setTimeout(done, 1500)));
        vt.three({ renderer, scene, camera });
    </script>""" % _THREE)
    _, failed, _ = capture(tmp_path, html)
    assert len(failed) == 1 and failed[0].endswith("/font-files/thai/sans-serif.normal.400.woff"), failed


@needs_kit
@needs_browser
def test_the_kits_files_count_toward_neither_limit_of_a_page(tmp_path, monkeypatch):
    """One name and one byte are all this page may be served of the
    session's files. It loads a library of several files and megabytes."""
    monkeypatch.setattr(motion, "_PAGE_MAX_NAMES", 1)
    monkeypatch.setattr(motion, "_PAGE_MAX_BYTES", 1)
    frames, failed, doc = capture(tmp_path, PAGES["three.js with its addons"])
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert failed == [] and doc.refused == [] and doc.served == 0


@needs_kit
@needs_browser
def test_a_pages_own_module_and_import_map_work_beside_the_kits(tmp_path):
    """A module of the session's own, named ``.mjs`` and found through the
    page's own import map, imports a library of the kit by its bare name."""
    (tmp_path / "moves.mjs").write_text(
        "import * as d3 from 'd3';\nexport const x = d3.scaleLinear().domain([0, 1]).range([0, 300]);\n")
    html = _page(BOX_STYLE + '<script type="importmap">{"imports": {"moves": "%s"}}</script>' % (tmp_path / "moves.mjs"),
                 """<div id=b></div><script type=module>
        import { x } from 'moves';
        window.vtRender = (t) => { document.getElementById('b').style.left = x(t) + 'px'; };
    </script>""")
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert failed == [] and doc.refused == []


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_library_asked_for_at_a_cdn_is_refused_and_said(tmp_path):
    """The page reaches no network: a script tag that names a CDN fails, and
    the answer names it and says where the tool's own libraries are."""
    html = _page(BOX_STYLE, '<div id=b></div><script src="https://cdn.jsdelivr.net/npm/gsap@3/dist/gsap.min.js"></script>')
    text = asyncio.run(motion.handle_render_motion_clip({
        "html": html, "width": 64, "height": 64, "fps": 5, "duration": 0.4,
        "output_path": str(tmp_path / "cdn.mp4")}))
    assert not text.startswith("Error"), text
    assert "WARNING: 1 sub-resource(s) failed to load: https://cdn.jsdelivr.net/npm/gsap@3/dist/gsap.min.js." in text
    assert "under /__kit__/" in text


# --- the kit at the route ----------------------------------------------------------


@needs_kit
def test_two_hundred_requests_for_a_kit_file_are_answered_one_body_at_a_time(monkeypatch):
    """A page asks for one kit file 200 times at once. The route answers
    them in turn: the tool never holds two bodies."""
    doc = motion.PageDoc(b"<p>page</p>", None)
    route_of = motion._page_route(doc)
    state = {"now": 0, "most": 0, "served": 0}
    real = motion._serve_kit

    async def counted(route, kit_file, doc):
        state["now"] += 1
        state["most"] = max(state["most"], state["now"])
        try:
            await real(route, kit_file, doc)
        finally:
            state["now"] -= 1
    monkeypatch.setattr(motion, "_serve_kit", counted)

    class Request:
        def __init__(self, url):
            self.url = url

    class Route:
        def __init__(self, n):
            self.request = Request(f"{motion.ORIGIN}/__kit__/three/build/three.core.js?{n}")

        async def fulfill(self, **kwargs):
            await asyncio.sleep(0)
            state["served"] += 1

    async def main():
        await asyncio.gather(*(route_of(Route(n)) for n in range(200)))
    monkeypatch.setattr(motion, "_KIT_MAX_BYTES", 10**12)
    asyncio.run(main())
    assert state == {"now": 0, "most": 1, "served": 200}
    assert doc.inflight == 0 and doc.served == 0 and doc.kit_served == 200 * INDEX["files"]["three/build/three.core.js"]["bytes"]


@needs_kit
@needs_browser
def test_a_page_that_asks_for_the_kit_in_a_loop_is_stopped_at_the_kits_ceiling(tmp_path, monkeypatch):
    """The kit's files count toward neither limit of the page and have a
    ceiling of their own. Past it a kit file is refused, the answer says so,
    and the clip is still rendered."""
    monkeypatch.setattr(motion, "_KIT_MAX_BYTES", 4 * 1024 * 1024)
    html = _page(BOX_STYLE, """<div id=b></div><script>
        let served = 0;
        vt.ready(Promise.all(Array.from({ length: 6 }, (_, n) =>
          fetch('/__kit__/three/build/three.core.js?' + n).then(() => { served += 1; }, () => {}))));
        window.vtRender = (t) => { document.getElementById('b').style.left = (served === 2 ? 300 * t : 310) + 'px'; };
    </script>""")
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert doc.refused == [motion.KIT_REFUSED] and len(failed) == 4
    assert doc.kit_served == 2 * INDEX["files"]["three/build/three.core.js"]["bytes"] and doc.served == 0
    assert motion.KIT_REFUSED == ("The page asked for more than 128 MB of the tool's own libraries, so the rest "
                                  "were not served.")


@needs_kit
@needs_browser
def test_a_pages_own_copy_of_a_library_wins_over_the_kits(tmp_path):
    """A page with its own import map for a name the kit has too keeps its
    own copy, and the kit fills in the names the page did not map."""
    (tmp_path / "own-three.mjs").write_text("export const REVISION = 'own copy';\n")
    html = _page(BOX_STYLE + '<script type="importmap">{"imports": {"three": "%s"}}</script>'
                 % (tmp_path / "own-three.mjs"), """<div id=b></div><script type=module>
        import { REVISION } from 'three';
        import * as d3 from 'd3';
        const x = d3.scaleLinear().domain([0, 1]).range([0, 300]);
        window.vtRender = (t) => {
          document.getElementById('b').style.left = (REVISION === 'own copy' ? x(t) : 310) + 'px';
        };
    </script>""")
    frames, failed, doc = capture(tmp_path, html)
    assert [box_left(f) for f in frames] == [0, 100, 200]
    assert failed == [] and doc.refused == []


# --- the build's own refusals ------------------------------------------------------


def _build_with(tmp_path, change) -> tuple[int, str]:
    """Run ``kit/build.mjs`` on a copy of ``package.json`` that ``change``
    edited, with Playwright's own Node, into a scratch folder."""
    import shutil
    import subprocess

    from playwright._impl._driver import compute_driver_executable
    work = tmp_path / "kit"
    work.mkdir()
    conf = json.loads((KIT / "package.json").read_text(encoding="utf-8"))
    change(conf["vtKit"])
    (work / "package.json").write_text(json.dumps(conf), encoding="utf-8")
    shutil.copy(KIT / "build.mjs", work / "build.mjs")
    (work / "node_modules").symlink_to(KIT / "node_modules")
    node = compute_driver_executable()[0]
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    run = subprocess.run([node, "build.mjs", "--out", str(tmp_path / "out")], cwd=work, capture_output=True,
                         text=True, timeout=120, env={**os.environ, "TMPDIR": str(scratch)})
    # A refused build removes its own scratch folder on the way out.
    assert list(scratch.iterdir()) == []
    return run.returncode, run.stderr.strip()


@needs_modules
def test_the_build_refuses_a_package_whose_license_is_off_the_list(tmp_path):
    code, said = _build_with(tmp_path, lambda kit: kit["licenses"].remove("ISC"))
    assert code == 1 and said == 'kit build: d3@7.9.2 is under "ISC", which is not in the allowed list'
    assert not (tmp_path / "out" / "index.json").exists()


@needs_modules
def test_the_build_refuses_code_inside_a_bundle_whose_license_is_off_the_list(tmp_path):
    code, said = _build_with(tmp_path, lambda kit: kit["licenses"].remove("0BSD"))
    assert code == 1 and said == ('kit build: echarts/dist/ is under "Apache-2.0 AND BSD-3-Clause AND 0BSD", '
                                  "which is not in the allowed list")


@needs_modules
def test_the_build_refuses_a_module_that_imports_what_the_kit_does_not_serve(tmp_path):
    """An addon written for WebGPU imports 'three/tsl', which no page of the
    kit could resolve: named by mistake, it stops the build."""
    def add(kit):
        kit["packages"]["three"]["modules"].append("examples/jsm/tsl/display/BloomNode.js")
    code, said = _build_with(tmp_path, add)
    assert code == 1 and said.startswith("kit build: npm:three@0.187.0/examples/jsm/tsl/display/BloomNode.js imports ")
    assert "which the kit's import map does not name" in said


@needs_modules
def test_the_build_refuses_a_file_the_package_does_not_have(tmp_path):
    def add(kit):
        kit["packages"]["animejs"]["files"].append("dist/bundles/anime.gone.js")
    code, said = _build_with(tmp_path, add)
    assert code == 1 and said == "kit build: npm:animejs@5.0.0/dist/bundles/anime.gone.js is not a file"


# --- the asset archive --------------------------------------------------------------


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """A small archive as the image unpacks it: an index, two files it lists
    in the assets folder, one it lists elsewhere, and one it does not list."""
    folder = tmp_path / "assets"
    (folder / "hdri").mkdir(parents=True)
    (folder / "LICENSES").mkdir()
    (folder / "hdri" / "studio.hdr").write_bytes(b"#?RADIANCE" + bytes(4000))
    (folder / "LICENSES" / "CC0-1.0.txt").write_text("CC0")
    (folder / "secret.txt").write_text("not listed")
    (folder / "index.json").write_text(json.dumps({
        "assets": [{"name": "hdri/studio.hdr", "kind": "hdri"},
                   {"name": "modnet.onnx", "lands_at": "/app/models/modnet.onnx"},
                   {"name": "../outside.txt"}],
        "licenses": [{"name": "LICENSES/CC0-1.0.txt", "lands_at": "/app/assets/LICENSES/CC0-1.0.txt"}]}))
    monkeypatch.setenv("VIDEO_TOOLS_ASSETS_DIR", str(folder))
    return folder


def test_the_archive_serves_the_names_of_its_index_and_nothing_else(archive):
    origin = motion.ORIGIN
    found = page_mod.kit_file(f"{origin}/__kit__/assets/hdri/studio.hdr", origin)
    assert found.path == archive / "hdri" / "studio.hdr"
    assert page_mod.kit_file(f"{origin}/__kit__/assets/LICENSES/CC0-1.0.txt", origin).path is not None
    for name in ("secret.txt", "modnet.onnx", "../outside.txt", "hdri/../secret.txt", "index.json"):
        assert page_mod.kit_file(f"{origin}/__kit__/assets/{name}", origin).path is None, name


def test_an_image_with_no_archive_serves_no_asset(tmp_path, monkeypatch):
    monkeypatch.setenv("VIDEO_TOOLS_ASSETS_DIR", str(tmp_path / "none"))
    assert page_mod.assets() == {}
    origin = motion.ORIGIN
    answer = page_mod.kit_file(f"{origin}/__kit__/assets/hdri/studio.hdr", origin)
    assert answer is not None and answer.path is None


@needs_browser
def test_a_page_loads_an_asset_of_the_archive_under_the_kits_ceiling(archive, tmp_path):
    """The page fetches an asset and an unlisted file: the first is served
    and counted as the kit's, the second refused."""
    page = ("<!doctype html><html><body><script>"
            "vt.ready(Promise.all([fetch('/__kit__/assets/hdri/studio.hdr').then(r => r.arrayBuffer()),"
            " fetch('/__kit__/assets/secret.txt').catch(() => null)]).then(([b]) => { window.got = b.byteLength; }));"
            "window.vtRender = () => {};</script></body></html>")

    async def main():
        doc = await motion._prepare_page_doc(page, None)
        await motion._capture_still(doc, 64, 64, 0.0, False, 1.0, deadline=asyncio.get_running_loop().time() + 60)
        return doc
    doc = asyncio.run(main())
    assert doc.kit_served == 4010
