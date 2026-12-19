"""render_motion_clip: agent-authored HTML/CSS → video via headless Chromium.

Deterministic frame stepping: Playwright's Clock API fakes Date/timers/rAF
(drives GSAP-style JS animation), and every CSS/WAAPI animation is seeked
explicitly per frame via document.getAnimations() — so frame n is always
exactly t = n/fps regardless of render speed. A page that defines
window.vtRender(t), or registers steps with the runtime the tool runs in
it, has each frame's work awaited before the picture (motion_engine.page).
An opaque clip is drawn the fast way (motion_engine.capture): the page
moves into a canvas and the browser's own encoder makes an H.264 stream in
the page. The rest is pictured with screenshots: JPEG through a CDP
session for opaque frames, PNG for transparent ones. ffmpeg encodes the
stream or the pictures into MP4, alpha WebM (usable directly as a
composition overlay), GIF, or animated WebP. A still (render_still) is one
screenshot: its animations are seeked to its moment, and its clock is not
stepped.

Security posture: a fresh context per render, and the page reaches no
network. Every request the page makes passes its route, which serves the
page, data, blob and about URLs and the files the session may read, and
refuses everything else. Service workers are blocked and every WebSocket is
refused. A request the route never sees finds no network: the browser's
proxy is a loopback port where nothing listens, it resolves no name, and
WebRTC sends nothing outside that proxy. That rests on Chromium's own
settings, with its sandbox off in the container. file:// references are
judged for the session before load, and an unresolvable one is an error
before capture. Frame and size caps bound a runaway render, and one capture
is served at most 64 names and 256 MB. The kit's files come from the image
and count toward neither: they have a ceiling of their own. Every file of
the session a page shows is asked for before its first frame: a name not
resolved by then is refused and said in the answer, so a capture asks the
platform nothing once it runs.
The software GPU is off unless the page's document asks for WebGL.
"""

import asyncio
import base64
import contextlib
import functools
import json
import posixpath
import re
import shutil
import tempfile
import time
import urllib.parse
import weakref
from dataclasses import dataclass, field
from pathlib import Path

import safe_fs
import shared
from fftools import FFmpegError, FFmpegTimeout, ff_color, heavy_run, media_duration, probe, run_ffmpeg
import color as color_mod
from motion_engine import capture as capture_mod
from motion_engine import page as page_mod
from motion_engine import templates as templates_mod
from shared import (
    LANDED_GONE,
    _notify_file_written,
    _resolve_path,
    _to_agents_relative,
    _write_beside,
    landed_size_mb,
    logger,
    safe_kind,
    safe_read_bytes,
    safe_write_bytes,
)

MAX_DURATION = 120.0
MAX_FPS = 60
MAX_DIM = 4096
# The most device pixels a side of the page has: a clip drawn at 2x keeps
# inside it.
PAGE_MAX_PX = 8192

# Virtual-clock settle before frame 0: pause_at() fast-forwards 0→settle
# (timers and rAF fire), so at frame n Date.now() == SETTLE_SECONDS*1000 +
# n·frame_ms. The anchor is exported to the page as window.VT_T0 — scene
# code writes `const t = (Date.now() - (window.VT_T0 ?? 0)) / 1000` and
# never needs to probe rAF timestamps. (Stills run 0-anchored: no settle.)
SETTLE_SECONDS = 1.0

_FILE_REF_RE = re.compile(r"file://[^\s\"'()<>]+")


# A page loads from this origin: every request it makes is answered by its
# route from a file read beneath the mount, or refused, so the browser never
# opens a name of the agents tree itself (a link put on the way after the
# check is never followed). The document is the origin's page; a reference
# relative to it is relative to the html_path's folder, a root-absolute one is
# a path in the session's own form, and both are judged by the proxy.
ORIGIN = "https://motion.invalid"
_PAGE_PREFIX = "/__page__/"
PAGE_URL = ORIGIN + _PAGE_PREFIX + "index.html"
# A page or an asset past this is refused.
_ASSET_MAX_BYTES = 64 * 1024 * 1024
# What one capture is served, so one page cannot take the shared process:
# the guide's pages hold 2 to 4 elements, a still's collage a dozen photos.
# A name past the first 64 is not asked for, and no file is served once the
# capture was served 256 MB. Two captures run at once, each a whole browser.
_PAGE_MAX_NAMES = 64
_PAGE_MAX_BYTES = 256 * 1024 * 1024
_CAPTURES_AT_ONCE = 2
# What one capture is served of the kit: the whole kit about nine times. A
# page that loads its libraries is never near it, and one that asks for a kit
# file in a loop is stopped.
_KIT_MAX_BYTES = 128 * 1024 * 1024
# The names refused as late that an answer keeps, and counts past them.
_LATE_MAX = 32
NAMES_REFUSED = f"The page asked for more than {_PAGE_MAX_NAMES} files, so the rest were not served."
BYTES_REFUSED = (f"The page asked for more than {_PAGE_MAX_BYTES // (1024 * 1024)} MB of files, "
                 "so the rest were not served.")
KIT_REFUSED = (f"The page asked for more than {_KIT_MAX_BYTES // (1024 * 1024)} MB of the tool's own "
               "libraries, so the rest were not served.")
NO_TURN = (f"the tool renders {_CAPTURES_AT_ONCE} pages at a time, and other pages took all the time "
           "this call could wait, so nothing was rendered. Run the call again.")
NO_MEMORY = ("other renders held the tool's memory for all the time this call could wait, so nothing was "
             "rendered. Run the call again when they end.")
# What a clip's browser claims of the shared memory while it captures
# (fftools.heavy_run): a base for the browser, a share for each pixel of the
# page, room for the pictures a page shows, and for the software GPU as much
# again per pixel with a base of its own. The claim is taken before the page
# loads, so it cannot know the page: it is set at or above the highest sum
# of the browser's processes measured over a set of pages on Chromium 159.
# The largest of them is a collage of twelve photos of 12 megapixels, the
# page the limits above call ordinary: its decoded photos are what the room
# for pictures covers.
_CAPTURE_BASE_BYTES = 320e6
_CAPTURE_BYTES_PER_PIXEL = 60.0
_CAPTURE_PICTURES_BYTES = 850e6
_WEBGL_BASE_BYTES = 250e6
# The fast way holds its canvas, the encoder's frames and the page's own
# drawing on top: a canvas drawn from t at 4K held 1,977 MB the fast way
# against 628 MB with screenshots. Claimed per device pixel, with room.
_FAST_BYTES_PER_PIXEL = 120.0


def capture_claim_bytes(width: int, height: int, scale: float = 1.0, webgl: bool = False,
                        fast: bool = False) -> float:
    """What a capture's browser claims at the gate: a clip's, and a still's
    (``scale`` its device pixels a CSS pixel). ``fast`` adds the fast way's
    canvas and encoder."""
    device = width * height * scale * scale
    pixels = _CAPTURE_BYTES_PER_PIXEL * device
    return (_CAPTURE_BASE_BYTES + _CAPTURE_PICTURES_BYTES + pixels
            + ((_WEBGL_BASE_BYTES + pixels) if webgl else 0.0)
            + (_FAST_BYTES_PER_PIXEL * device if fast else 0.0))


@dataclass
class PageDoc:
    """The document a page loads, and the caller's own folder of its
    html_path (None for inline html, whose relative references name
    nothing). ``served`` counts the bytes its capture was served, and
    ``refused`` holds the sentences of the limits it reached. ``needs`` is
    what the document asks of the browser. Once ``frozen`` (the first frame
    is next) a name not yet resolved is refused and kept in ``late``, the
    first ``_LATE_MAX`` of them, with ``late_more`` counting the requests
    for any other.
    ``inflight`` counts the requests being answered, ``kit_served`` the
    bytes of the kit the capture was served, and ``turn`` is held by the one
    request that is being answered. ``places`` keeps the names resolved for
    the call, so a second load of the page (the screenshot path after the
    fast capture) finds them, and ``sink`` takes the fast capture's stream;
    ``fast_done`` is what the page said at its end."""
    html: bytes
    folder: str | None
    served: int = 0
    refused: list[str] = field(default_factory=list)
    needs: frozenset = frozenset()
    frozen: bool = False
    late: list[str] = field(default_factory=list)
    late_more: int = 0
    inflight: int = 0
    kit_served: int = 0
    turn: asyncio.Lock = field(default_factory=asyncio.Lock)
    places: dict = field(default_factory=dict)
    sink: "capture_mod.Sink | None" = None
    fast_done: dict | None = None


_capture_slots: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _capture_slot() -> asyncio.Semaphore:
    """The running loop's share of ``_CAPTURES_AT_ONCE`` browsers."""
    loop = asyncio.get_running_loop()
    slot = _capture_slots.get(loop)
    if slot is None:
        slot = _capture_slots[loop] = asyncio.Semaphore(_CAPTURES_AT_ONCE)
    return slot


@contextlib.asynccontextmanager
async def _capture_turn(deadline: float, claim: float | None = None):
    """A turn among ``_CAPTURES_AT_ONCE`` captures, waited for until
    ``deadline`` (``time.monotonic()``) at most, as the encode's gate is
    waited for within its call's time. A call that gets no turn by then says
    so (``NO_TURN``). A free turn is taken whatever the time.

    With ``claim`` the capture also holds that many bytes of the memory the
    heavy runs share (``fftools.heavy_run``), waited for within the same
    time (``NO_MEMORY``). The memory comes first and the turn second: a
    capture that waits for memory holds no turn, so one that fits starts
    meanwhile. The claim ends with the turn, before a clip's encode makes
    its own: a call never holds two."""
    slot = _capture_slot()
    held = contextlib.AsyncExitStack()
    got_memory = claim is None
    try:
        async with asyncio.timeout(deadline - time.monotonic()):
            if claim is not None:
                await held.enter_async_context(heavy_run(claim))
                got_memory = True
            await slot.acquire()
    except TimeoutError:
        await held.aclose()
        raise RuntimeError(NO_TURN if got_memory else NO_MEMORY) from None
    except BaseException:
        await held.aclose()
        raise
    try:
        yield
    finally:
        slot.release()
        await held.aclose()


def _shown(path: str) -> str:
    """A path of the page's origin as the page wrote it: a name beside the
    document without the origin's folder for it."""
    return path[len(_PAGE_PREFIX):] if path.startswith(_PAGE_PREFIX) else path


def _origin_url(raw_path: str) -> str:
    return ORIGIN + urllib.parse.quote(raw_path if raw_path.startswith("/") else "/" + raw_path)


async def _localize_file_urls(doc: str) -> str:
    """Every file:// reference judged now and pointed at the page's origin,
    where the route serves it. Chromium fails a missing sub-resource
    SILENTLY (fonts fall back, images break, the capture "succeeds"), so an
    unresolvable reference is a loud error naming every offender."""
    bad: list[str] = []
    for url in sorted(set(_FILE_REF_RE.findall(doc))):
        try:
            await _resolve_path(urllib.parse.unquote(urllib.parse.urlparse(url).path))
        except ValueError:
            bad.append(url)
    if bad:
        shown = ", ".join(bad[:8])
        more = f" (+{len(bad) - 8} more)" if len(bad) > 8 else ""
        raise ValueError(
            f"unresolvable file:// reference(s) in the document: {shown}"
            f"{more}. This tool renders platform-side — reference assets by "
            "workspace path, or inline them as data: URIs.")
    return _FILE_REF_RE.sub(
        lambda m: _origin_url(urllib.parse.unquote(urllib.parse.urlparse(m.group(0)).path)), doc)


# A font's stylesheet a page links: a family of the kit by its key, any other
# Google Fonts family by its name (``fonts.slug``), fetched before the capture.
_FONT_SHEET_RE = re.compile(r"/__kit__/(fonts/[a-z0-9][a-z0-9-]{0,80}/(?:wght|wght-italic|wdth)\.css)")
_PAGE_FETCHES = 8


async def _fetch_page_fonts(doc: str) -> None:
    """Each family the document links that the kit does not carry, fetched
    from Google Fonts now: the capture never waits for one. A name Google
    Fonts lacks, or a fetch that fails, is a ValueError naming it."""
    import fonts as fonts_mod
    wanted = []
    for sheet in sorted(set(_FONT_SHEET_RE.findall(doc))):
        name = sheet.split("/")[1]
        family = fonts_mod.find(name)
        if family is None or family.key != name:
            wanted.append(name)
    if len(wanted) > _PAGE_FETCHES:
        raise ValueError(f"the page links {len(wanted)} fonts the tool fetches by name, and a page may link "
                         f"{_PAGE_FETCHES}: {', '.join(wanted)}")
    for name in wanted:
        try:
            fetched = await fonts_mod.fetch(name)
        except fonts_mod.FontError as exc:
            raise ValueError(f"the page links /__kit__/fonts/{name}/wght.css, and {exc}") from None
        if fetched is None:
            raise ValueError(f"the page links /__kit__/fonts/{name}/wght.css, and the tool has no font "
                             f"'{name}', nor has Google Fonts. The tool's library: {fonts_mod.library_line()}.")


async def _prepare_page_doc(html: str | None, html_path: str | None) -> PageDoc:
    """The document a page loads, its file:// references localized and the
    fonts it links by name fetched: an html_path read beneath the mount with
    no link followed. A need the document names that the tool does not know
    is a ValueError."""
    if html_path:
        src_file = await _resolve_path(html_path)
        if (await asyncio.to_thread(safe_kind, src_file)).kind != "file":
            raise ValueError(f"html file not found: {html_path}")
        raw = await asyncio.to_thread(safe_read_bytes, src_file, _ASSET_MAX_BYTES)
        doc = await _localize_file_urls(raw.decode("utf-8", errors="replace"))
        await _fetch_page_fonts(doc)
        return _page_doc(doc.encode("utf-8"), posixpath.dirname(html_path))
    doc = await _localize_file_urls(html or "")
    await _fetch_page_fonts(doc)
    return _page_doc(doc.encode("utf-8"), None)


async def _template_call(args: dict):
    """The template a call names, prepared, or None for a call that gives
    its own page. Exactly one of html, html_path and template."""
    given = [key for key in ("html", "html_path", "template") if args.get(key)]
    if len(given) != 1:
        raise ValueError("pass exactly one of html (inline), html_path or template")
    if given[0] != "template":
        if args.get("params") or args.get("composition") or args.get("brand"):
            raise ValueError("params, brand and composition go with a template")
        return None
    return await templates_mod.prepare_call(args, _resolve_path)


def _page_doc(html: bytes, folder: str | None) -> PageDoc:
    """The document as the page loads it: what it asks of the browser read
    from it, and the kit's import map added when it loads a module."""
    return PageDoc(page_mod.with_import_map(html), folder, needs=page_mod.needs(html))


def _page_route(doc: PageDoc):
    """The route every request of a page takes: data, blob and about load;
    the page is the document; a name under the origin is resolved for the
    session (once per name per call) and served from the bytes read beneath
    the mount; everything else is refused. A page's relative and
    root-absolute references, its CSS, fonts, frames, fetches and the URLs
    its scripts build all come through here. What a route cannot see finds
    no network (``_CHROMIUM_ARGS``).

    The kit's files are the image's own: served from it by their name in
    the kit's list, at any time, counted toward neither limit of the page
    and held to a ceiling of their own (``_KIT_MAX_BYTES``). A session's
    file is resolved when its request's turn comes, and only until the
    capture's first frame (``_freeze``): a name not resolved by then is
    refused and kept in ``doc.late``, whether it was asked for later or
    still waited its turn. So no name is resolved once the capture runs.

    Playwright runs the route once for each request, each in a task of its
    own. One request of a capture at a time finds its place, reads its file
    and hands it over (``doc.turn``), a kit file like a session's, so the
    limits are counted before the next request reads them, and the tool
    holds one body at a time.

    While a fast capture runs, its page posts the stream to the sink's
    path, and nothing else is answered there."""
    places = doc.places

    async def place_of(path: str) -> str | None:
        if path not in places:
            if doc.frozen:
                if _shown(path) in doc.late:
                    pass
                elif len(doc.late) < _LATE_MAX:
                    doc.late.append(_shown(path))
                else:
                    doc.late_more += 1
                return None
            if len(places) >= _PAGE_MAX_NAMES:
                if NAMES_REFUSED not in doc.refused:
                    doc.refused.append(NAMES_REFUSED)
                return None
            if path.startswith(_PAGE_PREFIX):
                rel = path[len(_PAGE_PREFIX):]
                target = (posixpath.normpath(posixpath.join(doc.folder or ".", rel))
                          if doc.folder is not None and rel else None)
            else:
                target = path
            container = None
            if target:
                try:
                    container = await _resolve_path(target)
                except ValueError:
                    container = None
            places[path] = container
        return places[path]

    async def route(route):
        url = route.request.url
        if url.startswith(("data:", "about:", "blob:")):
            await route.continue_()
            return
        doc.inflight += 1
        try:
            await answer(route, url)
        finally:
            doc.inflight -= 1

    async def answer(route, url: str):
        if url.startswith(ORIGIN + capture_mod.SINK_PREFIX):
            request = route.request
            if doc.sink is None or request.method != "POST":
                await route.abort()
                return
            status = doc.sink.take(url[len(ORIGIN + capture_mod.SINK_PREFIX):], request.post_data_buffer or b"")
            await route.fulfill(status=status)
            return
        kit_file = page_mod.kit_file(url, ORIGIN)
        if kit_file is not None:
            async with doc.turn:
                await _serve_kit(route, kit_file, doc)
            return
        parts = urllib.parse.urlsplit(url)
        if f"{parts.scheme}://{parts.netloc}" != ORIGIN:
            await route.abort()
            return
        path = urllib.parse.unquote(parts.path)
        if path == _PAGE_PREFIX + "index.html":
            await route.fulfill(status=200, body=doc.html, content_type="text/html; charset=utf-8")
            return
        async with doc.turn:
            container = await place_of(path)
            if container is None:
                await route.abort()
                return
            room = _PAGE_MAX_BYTES - doc.served
            try:
                body = await asyncio.to_thread(safe_read_bytes, container, min(_ASSET_MAX_BYTES, room))
            except safe_fs.FileTooLarge:
                if room < _ASSET_MAX_BYTES and BYTES_REFUSED not in doc.refused:
                    doc.refused.append(BYTES_REFUSED)
                await route.abort()
                return
            except OSError:
                await route.abort()
                return
            doc.served += len(body)
            await route.fulfill(status=200, body=body, content_type=page_mod.kind_of(container))
    return route


async def _serve_kit(route, kit_file, doc: PageDoc) -> None:
    """A file of the kit, read from the image, within the capture's ceiling
    for kit bytes. The caller holds the capture's turn."""
    if kit_file.path is None and kit_file.body is None:
        await route.abort()
        return
    try:
        body = kit_file.body if kit_file.body is not None else await asyncio.to_thread(kit_file.path.read_bytes)
    except OSError:
        await route.abort()
        return
    if doc.kit_served + len(body) > _KIT_MAX_BYTES:
        if KIT_REFUSED not in doc.refused:
            doc.refused.append(KIT_REFUSED)
        await route.abort()
        return
    doc.kit_served += len(body)
    await route.fulfill(status=200, body=body, content_type=kit_file.mime)


async def _freeze(doc: PageDoc) -> None:
    """From here on a name the page has not resolved is refused as late:
    one asked for later, and one that still waits its turn. The request
    being answered at this moment ends first, so no resolve is under way as
    the first frame starts, and none starts after it."""
    doc.frozen = True
    async with doc.turn:
        pass
    # The capture is the work: a call that goes on as a job asks the
    # platform nothing from here.
    shared.work_begins()


# The browser has no network of its own: every connection goes to a proxy on
# a loopback port where nothing listens, loopback addresses included, it
# resolves no name, and WebRTC sends nothing outside that proxy. A request a
# page's route never sees (a worker's socket, a service worker's fetch) fails.
_DEAD_PROXY = "127.0.0.1:9"
# No page reaches the software GPU: without this flag Chromium gives WebGL on
# SwiftShader to every page, offscreen canvases and workers included, and
# SwiftShader compiles the page's shaders to machine code in a browser that
# runs with no sandbox.
_NO_SOFTWARE_GPU = "--disable-software-rasterizer"
_CHROMIUM_ARGS = [
    "--no-sandbox",              # container runs unprivileged; no userns inside
    "--disable-gpu",
    _NO_SOFTWARE_GPU,
    "--disable-dev-shm-usage",   # tiny /dev/shm in containers
    "--force-color-profile=srgb",
    "--hide-scrollbars",
    f"--proxy-server=http://{_DEAD_PROXY}",
    "--proxy-bypass-list=<-loopback>",
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
]
# A page whose document asks for WebGL gets it on the software GPU, named
# outright: Chromium is taking the automatic fallback to it away.
_WEBGL_ARGS = [a for a in _CHROMIUM_ARGS if a != _NO_SOFTWARE_GPU] + [
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
]
# The close code and reason a page's refused WebSocket gets.
SOCKET_REFUSED = (1008, "The page has no network.")


async def _refuse_socket(ws) -> None:
    await ws.close(code=SOCKET_REFUSED[0], reason=SOCKET_REFUSED[1])


async def _launch(p, *, webgl: bool = False):
    """Chromium with no network of its own (``_CHROMIUM_ARGS``), and with
    WebGL on the software GPU only for a page that asks (``_WEBGL_ARGS``)."""
    return await p.chromium.launch(headless=True, args=_WEBGL_ARGS if webgl else _CHROMIUM_ARGS)


async def _launch_for(p, doc: PageDoc):
    return await (_launch(p, webgl=True) if "webgl" in doc.needs else _launch(p))


def _told(doc: PageDoc, failed: list[str]) -> list[str]:
    """The sub-resources that failed without the names refused as late,
    which get their own sentence in ``doc.refused``."""
    if not doc.late:
        return failed
    doc.refused.append(page_mod.late_names(doc.late, doc.late_more))
    late = set(doc.late)
    return [url for url in failed
            if _shown(urllib.parse.unquote(urllib.parse.urlsplit(url).path)) not in late]


async def _page_context(browser, doc: PageDoc, **options):
    """A context whose pages reach nothing but their route: service workers
    blocked, every request through ``_page_route``, every WebSocket refused."""
    context = await browser.new_context(service_workers="block", **options)
    await context.route("**/*", _page_route(doc))
    await context.route_web_socket(lambda _url: True, _refuse_socket)
    return context


async def _load_page(context, doc: PageDoc, clip: dict, *, still: bool = False,
                     failed: list[str] | None = None):
    """``(page, clock_ok)``: a new page of ``context`` loaded as a capture
    loads it. The faked clock is installed before any script, the runtime
    gets ``clip`` (width, height, fps, duration, frames), and the document,
    its fonts and what it held with ``vt.ready`` are waited for.

    A clip's page (``still`` false) is then made ready for frame 0: the
    anchor and ``VT_T0`` (``SETTLE_SECONDS``), the wait for its requests,
    what ``vt.start`` runs, and the freeze of the names it may load. A
    still's page stops after ``vt.ready``, its clock at 0. The caller holds
    the capture's turn and claim, and reads the route's notes at its end
    (``page_mod.notes``). ``failed`` collects the requests that failed."""
    page = await context.new_page()
    if failed is not None:
        sink_url = ORIGIN + capture_mod.SINK_PREFIX
        page.on("requestfailed",
                lambda r: failed.append(r.url)
                if len(failed) < 32 and not r.url.startswith(sink_url) else None)
    # Fake clock BEFORE any page script runs, so Date/timers/rAF are
    # deterministic from the first line.
    clock_ok = True
    try:
        await page.clock.install(time=0)
    except Exception as exc:
        clock_ok = False
        logger.warning(f"clock install failed ({exc}) — JS-driven "
                       "animation will not be stepped; CSS/WAAPI still is")
    if not still:
        # Export the capture anchor before any page script runs, so
        # load-time scene code can already read it (see SETTLE_SECONDS).
        await page.add_init_script(f"window.VT_T0 = {SETTLE_SECONDS * 1000:.0f};")
    await page_mod.install(page, clip)
    await page.goto(PAGE_URL, wait_until="load")
    try:
        await asyncio.wait_for(page.evaluate(_FONTS_READY_JS), _FONTS_WAIT_S)
    except Exception:
        pass
    await page_mod.ready(page, webgl="webgl" in doc.needs)
    if still:
        return page, clock_ok
    await page_mod.quiet(doc)
    if clock_ok:
        try:
            await page_mod.anchor(page, SETTLE_SECONDS)
        except Exception:
            clock_ok = False
    if not clock_ok:
        # Real clock: Date.now() is epoch-scale, so the constant
        # anchor would be garbage — re-anchor at capture start.
        try:
            await page.evaluate("window.VT_T0 = Date.now()")
        except Exception:
            pass
    # What runs as capture starts may load a file (a chart's option
    # with a picture): it is waited for like the load's own. From
    # the freeze on the page is served the names it has resolved,
    # and the kit: the capture asks the platform nothing more.
    await page_mod.start(page)
    await page_mod.quiet(doc)
    await _freeze(doc)
    return page, clock_ok


async def _capture_frames(doc: PageDoc, out_dir: Path, width: int,
                          height: int, fps: float, duration: float,
                          transparent: bool, *, deadline: float,
                          report=None, fast: bool = False,
                          scale: int = 1, inspect=None, fill: str | None = None) -> tuple[int, int, list[str]]:
    """``(captured, total, failed)``: the frames written to ``out_dir``, how
    many the clip has, and the sub-resources that failed. The turn and the
    browser's memory are waited for until ``deadline``
    (``time.monotonic()``), and capture stops there with the frames it has;
    ``report(n, total)`` is awaited every few frames. A frame of the page
    that fails is a RuntimeError with the page's words. The memory is given
    back when the browser is closed, before the caller encodes.

    With ``fast`` an opaque clip is captured the fast way (``capture_mod``)
    and ``out_dir`` holds its stream. A page the fast way refuses before it
    moved goes on in the same page with JPEG screenshots; one it refuses
    later is loaded again, in a new page of the same browser, and captured
    with JPEG screenshots. A transparent clip, a WebGL page and a page past
    ``capture_mod.FAST_MAX_PX`` device pixels go to screenshots at once. The
    answer says why (``doc.refused``). ``scale`` draws the page at that many
    device pixels a CSS pixel: the screenshots are that much larger, and the
    stream is encoded at the clip's size. ``fill`` is a CSS colour under the
    page's own root background (an MP4 asked as transparent).
    ``inspect(page, n)`` is awaited as each frame is drawn (check_motion
    reads the page with it)."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("playwright is not installed in this image")

    total = int(round(duration * fps))
    failed: list[str] = []
    kept = None
    if fast and transparent:
        kept = capture_mod.ALPHA_KEPT
    elif fast and "webgl" in doc.needs:
        kept = capture_mod.WEBGL_KEPT
    elif fast and max(width, height) * scale > capture_mod.FAST_MAX_PX:
        kept = capture_mod.TOO_BIG
    claim = capture_claim_bytes(width, height, scale, webgl="webgl" in doc.needs, fast=fast and not kept)
    async with _capture_turn(deadline, claim=claim), async_playwright() as p:
        try:
            browser = await _launch_for(p, doc)
        except Exception as exc:
            raise RuntimeError(
                f"Chromium is not available for motion rendering: {exc}")
        take = functools.partial(_take_frames, browser, doc, out_dir, width, height, fps, duration,
                                 transparent, scale=scale, deadline=deadline, report=report, failed=failed,
                                 inspect=inspect, fill=fill)
        try:
            if kept:
                doc.refused.append(capture_mod.fell_back(kept, page_fault=False))
            if not fast or kept:
                captured = await take(mode="png" if transparent or not fast else "jpeg")
            else:
                try:
                    captured = await take(mode="fast")
                except capture_mod.FastRefused as exc:
                    for leftover in out_dir.iterdir():
                        leftover.unlink()
                    doc.refused.append(capture_mod.fell_back(str(exc), exc.page_fault))
                    # The second load is a load of its own: its names are
                    # resolved and counted again until its own freeze.
                    doc.served = doc.kit_served = 0
                    doc.frozen = False
                    captured = await take(mode="jpeg")
        finally:
            await browser.close()
    return captured, total, _told(doc, failed)


async def _take_frames(browser, doc: PageDoc, out_dir: Path, width: int, height: int, fps: float,
                       duration: float, transparent: bool, *, mode: str, scale: int, deadline: float,
                       report, failed: list[str], inspect=None, fill: str | None = None) -> int:
    """One load of the page in a context of its own, and its frames:
    ``mode`` 'fast' (the stream), 'jpeg' or 'png' screenshots. The frames
    written. FastRefused when the fast way stops after the page moved into
    its canvas; a refusal before that goes on with JPEG screenshots."""
    total = int(round(duration * fps))
    frame_ms = 1000.0 / fps
    context = await _page_context(
        browser, doc,
        viewport={"width": width, "height": height},
        device_scale_factor=scale,
    )
    try:
        page, clock_ok = await _load_page(context, doc, {"width": width, "height": height, "fps": fps,
                                                         "duration": duration, "frames": total}, failed=failed)
        if fill:
            # Under the page's own root background, whatever it sets.
            await page.add_style_tag(content=f":where(html){{background-color:{fill}}}")
        sink = cdp = None
        moved = False
        if mode == "fast":
            sink = doc.sink = capture_mod.Sink(out_dir, width * scale, height * scale, fps)
        elif mode == "jpeg":
            cdp = await context.new_cdp_session(page)
        # run_for takes integer milliseconds — accumulate against the
        # exact frame time so rounding never drifts more than 1ms. Exact
        # sub-ms timing comes from the getAnimations() seek anyway.
        ticks_done = 0
        captured = 0
        for n in range(total):
            if time.monotonic() > deadline:
                break
            if report is not None and n % _REPORT_EVERY == 0:
                await report(n, total)
            t_ms = n * frame_ms
            if clock_ok and n > 0:
                target = round(t_ms)
                if target > ticks_done:
                    await page.clock.run_for(int(target - ticks_done))
                    ticks_done = target
            try:
                await page_mod.step(page, n / fps, t_ms, PAGE_URL)
                if inspect is not None:
                    await inspect(page, n)
            except Exception as exc:
                # A page that reads its own body (body > x, body.children)
                # finds the canvas there: the screenshot path draws it.
                if moved:
                    raise capture_mod.FastRefused(
                        f"the page failed once it was drawn into a canvas ({capture_mod._said(exc)})") from None
                raise
            if sink is not None and n == 0:
                before = await page.screenshot(type="png")
                try:
                    await capture_mod.begin(page, width, height, fps, fill=fill)
                except capture_mod.FastRefused as exc:
                    if exc.moved:
                        raise
                    # Nothing moved: this page goes on with screenshots.
                    doc.refused.append(capture_mod.fell_back(str(exc), exc.page_fault))
                    sink = doc.sink = None
                    cdp = await context.new_cdp_session(page)
                else:
                    moved = True
                    # A node moved starts its CSS animations again: frame 0
                    # is drawn once more in the canvas before its check.
                    try:
                        await page_mod.step(page, 0.0, 0.0, PAGE_URL)
                    except Exception as exc:
                        raise capture_mod.FastRefused(
                            f"the page failed once it was drawn into a canvas ({capture_mod._said(exc)})") from None
                    await capture_mod.check(page, sink, before)
            if sink is not None:
                await capture_mod.frame(page, n, sink)
            elif cdp is not None:
                # CDP pictures the page at CSS pixels unless the clip names
                # the scale: at 2x the frame would be drawn at 1x. The clip
                # is in the document's coordinates: a scrolled page is
                # pictured where it shows.
                x, y = await page.evaluate("[scrollX, scrollY]")
                shot = await cdp.send("Page.captureScreenshot", {
                    "format": "jpeg", "quality": _JPEG_QUALITY, "optimizeForSpeed": True,
                    "clip": {"x": x, "y": y, "width": width, "height": height, "scale": scale}})
                await asyncio.to_thread((out_dir / f"f{n:05d}.jpg").write_bytes, base64.b64decode(shot["data"]))
            else:
                await page.screenshot(
                    path=str(out_dir / f"f{n:05d}.png"),
                    omit_background=transparent,
                )
            captured = n + 1
        if sink is not None and captured:
            doc.fast_done = await capture_mod.finish(page, sink)
            last_t = (captured - 1) / fps
            await capture_mod.last(page, sink, lambda: page_mod.step(page, last_t, last_t * 1000.0, PAGE_URL))
        doc.refused += await page_mod.notes(page, PAGE_URL, captured / fps)
        return captured
    finally:
        doc.sink = None
        await context.close()


def _css_colour(value: str) -> str | None:
    """A colour ffmpeg reads, as CSS: None when it has no CSS form (then the
    clip is captured transparent and flattened by ffmpeg)."""
    from PIL import ImageColor
    try:
        r, g, b = ImageColor.getrgb(value)[:3]
    except ValueError:
        return None
    return f"#{r:02x}{g:02x}{b:02x}"


try:
    from playwright.async_api import Error as _PlaywrightError
    _PLAYWRIGHT_ERRORS: tuple = (_PlaywrightError,)
except ImportError:  # pragma: no cover - the image always has it
    _PLAYWRIGHT_ERRORS = ()
# The browser's driver itself failed (a page that posts a body of about 100
# MB crashes it): the answer says so, never a traceback.
BROWSER_STOPPED = "Error: the browser stopped while it drew the page ({said}). Try again, or simplify the page."


# swscale's quick conversion between two YUV matrices rounds the chroma one
# level low (a JPEG frame's white came out 251, 253, 250): these flags make
# it exact.
_SCALE_FLAGS = "lanczos+accurate_rnd+full_chroma_int"
# x264 for the fast stream, which every format is encoded from like
# pictures: a second generation at a high quality. Measured at 1080p:
# veryfast at crf 16 takes about 10 ms a frame, ffmpeg's start in.
# Every clip the tool makes says so in its container: the project's grade
# passes a graphic by (color.is_footage).
MADE = ["-metadata", f"comment={color_mod.MADE_COMMENT}"]
_STREAM_X264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16"]
_FRAMES_X264 = ["-c:v", "libx264", "-preset", "slow", "-crf", "18"]


def _premultiplied(source: str, scale: int) -> bool:
    """PNG frames drawn at 2x come down premultiplied: Chromium's frames are
    straight alpha with black under every clear pixel, which lanczos would
    mix into the edges (a white edge came out 185 at 2x, against 254)."""
    return source == "png" and scale > 1


def _to_yuv(source: str, width: int, height: int, pix: str, scale: int = 1) -> str:
    """Frames to the encoder's planes: at the clip's size (frames drawn at
    2x come down with lanczos), in BT.709 at limited range, tagged so."""
    tail = f"{color_mod.OUTPUT_MATRIX_OPTS},format={pix},{color_mod.OUTPUT_PIN}"
    if _premultiplied(source, scale):
        return (f"format=rgba,premultiply=inplace=1,scale={width}:{height}:flags={_SCALE_FLAGS},"
                f"unpremultiply=inplace=1,scale=flags={_SCALE_FLAGS}:{tail}")
    return f"scale={width}:{height}:flags={_SCALE_FLAGS}{capture_mod.SOURCE_RANGE[source]}:{tail}"


def _to_rgb(source: str, width: int, height: int, scale: int = 1) -> str:
    """Frames to RGB at the clip's size, for GIF and WebP."""
    if _premultiplied(source, scale):
        return (f"format=rgba,premultiply=inplace=1,scale={width}:{height}:flags={_SCALE_FLAGS},"
                f"unpremultiply=inplace=1")
    return f"scale={width}:{height}:flags={_SCALE_FLAGS}{capture_mod.SOURCE_RANGE[source]},format=rgba"


async def _encode(frames_dir: Path, fps: float, fmt: str, transparent: bool,
                  background: str, width: int, height: int, out: str,
                  timeout: float, landing=None, scale: int = 1) -> None:
    """The clip from what the capture left in ``frames_dir``: the fast
    capture's stream or numbered pictures, drawn at ``scale``. MP4 and WebM
    are encoded from them in BT.709 at limited range, tagged so, and an MP4
    has a key frame every two seconds; GIF and WebP are made from RGB and
    carry no colour tags."""
    source = capture_mod.source_of(frames_dir)
    base = ["-framerate", f"{fps:.6g}", "-i", capture_mod.pattern_of(frames_dir, source)]
    if fmt == "mp4":
        if transparent:
            # Flatten alpha over the background color.
            graph = (f"[0:v]{_to_rgb('png', width, height, scale)}[fg];"
                     f"color=c={ff_color(background)}:s={width}x{height}:r={fps:.6g}[bg];"
                     f"[bg][fg]overlay=shortest=1:format=rgb,"
                     f"{_to_yuv('png', width, height, 'yuv420p')}[v]")
            args = base + ["-filter_complex", graph, "-map", "[v]"]
        else:
            args = base + ["-vf", _to_yuv(source, width, height, "yuv420p", scale)]
        args += (_STREAM_X264 if source == "stream" else _FRAMES_X264)
        args += ["-g", str(max(1, round(fps * 2))), "-movflags", "+faststart", *MADE, out]
    elif fmt == "webm":
        pix = "yuva420p" if transparent else "yuv420p"
        args = base + ["-vf", _to_yuv(source, width, height, pix, scale), "-c:v", "libvpx-vp9",
                       "-b:v", "0", "-crf", "24", "-row-mt", "1", *MADE, out]
    elif fmt == "gif":
        args = base + [
            "-filter_complex",
            f"[0:v]{_to_rgb(source, width, height, scale)},split[a][b];[a]palettegen=stats_mode=diff[p];"
            "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle[v]",
            "-map", "[v]", out]
    elif fmt == "webp":
        args = base + ["-vf", _to_rgb(source, width, height, scale), "-c:v", "libwebp", "-q:v", "85",
                       "-loop", "0", out]
    else:
        raise ValueError(f"unknown format '{fmt}'")
    await run_ffmpeg(args, timeout=timeout, landing=landing)


async def _capture_still(doc: PageDoc, width: int, height: int, at: float,
                         transparent: bool, scale_factor: float, *, deadline: float) -> bytes:
    """The page pictured at ``at`` seconds. The turn and the picture end by
    ``deadline`` (``time.monotonic()``): ``NO_TURN`` when no turn came by
    then, ``STILL_TOO_LONG`` when the page was not pictured by then."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("playwright is not installed in this image")

    # A still claims at the gate like a clip: a collage of large photos held
    # 1,139 MB at 1080p, past the room the budget keeps outside the claims.
    claim = capture_claim_bytes(width, height, scale_factor, webgl="webgl" in doc.needs)
    async with _capture_turn(deadline, claim=claim), async_playwright() as p:
        try:
            browser = await _launch_for(p, doc)
        except Exception as exc:
            raise RuntimeError(f"Chromium is not available: {exc}")
        try:
            async with asyncio.timeout(deadline - time.monotonic()):
                context = await _page_context(
                    browser, doc,
                    viewport={"width": width, "height": height},
                    device_scale_factor=scale_factor,
                )
                page, _ = await _load_page(context, doc, {"width": width, "height": height, "fps": 0,
                                                          "duration": 0, "frames": 1}, still=True)
                # Seek the CSS and WAAPI animations to the requested moment
                # and let the page's steps draw it. The clock is not stepped:
                # timers, Date and rAF run on in real time from the load.
                await page_mod.step(page, at, at * 1000.0, PAGE_URL)
                png = await page.screenshot(omit_background=transparent, type="png")
                doc.refused += await page_mod.notes(page, PAGE_URL, at)
                return png
        except TimeoutError:
            raise RuntimeError(STILL_TOO_LONG) from None
        finally:
            await browser.close()


# The share of a call's time a motion clip keeps for its encode: capture
# stops when the rest is spent, and the frames it has are encoded.
_ENCODE_SHARE = 0.2
# What a motion clip keeps of its call after the encode, for its answer: the
# probe of the file (30 s at most), the platform's notice of it (30 s) and
# room to spare. The encode ends before this margin starts.
_ANSWER_MARGIN_S = 90.0
OUT_OF_TIME = ("Error: the call's time ran out while the clip was encoded, so nothing was "
               "written. Render a shorter or smaller clip, or one with fewer frames a second.")
# A still's turn and picture end within this, well inside its call's ceiling.
_STILL_MAX_S = 300.0
STILL_TOO_LONG = (f"the page was not pictured within {int(_STILL_MAX_S // 60)} minutes, so nothing was "
                  "written. Make the page lighter, or run the call again.")
# The page's own promise of its fonts is waited for this long at most.
_FONTS_READY_JS = "document.fonts && document.fonts.ready"
_FONTS_WAIT_S = 10.0
# A progress note every this many frames, when the call asks for progress.
_REPORT_EVERY = 30
# The screenshot path's opaque frames: JPEG at this quality is drawn about
# twice as fast as PNG at 1080p, and its loss sits under the encode's.
_JPEG_QUALITY = 95
_DEFAULT_CALL_S = 3600.0


def call_budget_s() -> float:
    """The call's ceiling: the manifest's ``server.tool_timeout_sec``, which
    the platform gives the engine (the image carries the manifest)."""
    try:
        manifest = json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8"))
        return float(manifest["server"]["tool_timeout_sec"])
    except (OSError, ValueError, KeyError, TypeError):
        return _DEFAULT_CALL_S


def _progress():
    """A progress reporter for this call, or None when it asked for none:
    MCP progress notifications on the request's own stream."""
    try:
        from mcp.server.lowlevel.server import request_ctx

        ctx = request_ctx.get()
    except LookupError:
        return None
    token = getattr(ctx.meta, "progressToken", None) if ctx.meta is not None else None
    if token is None:
        return None

    async def report(done: int, total: int) -> None:
        try:
            await ctx.session.send_progress_notification(
                token, done, total, message=f"captured {done} of {total} frames",
                related_request_id=ctx.request_id)
        except Exception:  # noqa: BLE001  # progress is a courtesy; the capture goes on
            logger.debug("progress note not sent", exc_info=True)
    return report


async def handle_render_still(args: dict):
    """Single-frame HTML/CSS → PNG/JPEG: the thumbnail / social-card /
    collage engine (same deterministic renderer as motion clips)."""
    html = args.get("html")
    html_path = args.get("html_path")
    out_arg = args.get("output_path")
    if not out_arg:
        return "Error: output_path is required"
    try:
        call = await _template_call(args)
    except ValueError as exc:
        return f"Error: {exc}"

    width = int(call.width if call else args.get("width", 1920))
    height = int(call.height if call else args.get("height", 1080))
    at = float(args["at"] if args.get("at") is not None else (call.still_at if call else 0.0))
    transparent = bool(call.transparent if call else args.get("transparent", False))
    fmt = str(args.get("format", "png")).lower()
    quality = int(args.get("quality", 92))
    scale_factor = float(args.get("scale", 1.0))
    if fmt not in ("png", "jpeg", "jpg"):
        return "Error: format must be png or jpeg"
    fmt = "jpeg" if fmt in ("jpeg", "jpg") else "png"
    if not (16 <= width <= MAX_DIM and 16 <= height <= MAX_DIM):
        return f"Error: width/height must be 16–{MAX_DIM}"
    if not 1.0 <= scale_factor <= 3.0:
        return "Error: scale must be 1–3 (device pixel ratio for crisp output)"
    if not 0.0 <= at <= 300.0:
        return "Error: 'at' must be 0–300 seconds"
    if transparent and fmt == "jpeg":
        return "Error: jpeg cannot carry transparency — use png"

    started = time.monotonic()
    out = await _resolve_path(out_arg, writing=True)
    ext = ".png" if fmt == "png" else ".jpg"
    if Path(out).suffix.lower() not in (ext, ".jpeg" if fmt == "jpeg" else ext):
        # Another name is another place: judged again.
        out = await _resolve_path(str(Path(out).with_suffix(ext)), writing=True)

    try:
        doc = _page_doc(call.html, None) if call else await _prepare_page_doc(html, html_path)
        png = await _capture_still(doc, width, height, at, transparent, scale_factor,
                                   deadline=started + _STILL_MAX_S)
    except (RuntimeError, ValueError) as exc:
        return f"Error: {exc}"
    except _PLAYWRIGHT_ERRORS as exc:
        return BROWSER_STOPPED.format(said=capture_mod._said(exc))

    if fmt == "jpeg":
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.open(io.BytesIO(png)).convert("RGB").save(buf, format="JPEG", quality=quality, subsampling=0)
        push_bytes, push_mime = buf.getvalue(), "image/jpeg"
    else:
        push_bytes, push_mime = png, "image/png"
    await asyncio.to_thread(safe_write_bytes, out, push_bytes)

    await _notify_file_written(out)
    from shared import _push_image_preview
    await _push_image_preview(push_bytes, push_mime,
                              f"Rendered: {Path(out).name}")

    px_w, px_h = int(width * scale_factor), int(height * scale_factor)
    size = len(push_bytes) / 1e6
    return "\n".join([f"Rendered still: {_to_agents_relative(out)}",
                      f"{px_w}x{px_h}px ({width}x{height} @ {scale_factor:g}x) · "
                      f"{fmt} · {size:.2f} MB — shown inline to the user already.", *doc.refused,
                      *([call.brand_said] if call else [])])


async def _cuts_place(out: str) -> str | None:
    """Where a label track's cuts are kept, beside the clip, when the
    session may write there: judged with the clip, before the capture."""
    import analysis
    side = await _write_beside(str(analysis._sidecar_path(out, templates_mod.LABELS_SUFFIX)))
    if side is not None:
        shared.declare(side)
    return side


async def _keep_cuts(side: str, cuts: list, composition: str, given_range) -> None:
    """A label track's cuts in its sidecar, announced as the clip is: a
    session on a paired computer gets it with the clip."""
    await asyncio.to_thread(safe_write_bytes, side, templates_mod.labels_sidecar(cuts, composition, given_range))
    await _notify_file_written(side)


async def handle_render_motion_clip(args: dict):
    html = args.get("html")
    html_path = args.get("html_path")
    try:
        call = await _template_call(args)
    except ValueError as exc:
        return f"Error: {exc}"

    width = int(call.width if call else args.get("width", 1920))
    height = int(call.height if call else args.get("height", 1080))
    fps = float(call.fps if call else args.get("fps", 30))
    duration = float(call.duration if call else args.get("duration", 0))
    transparent = bool(call.transparent if call else args.get("transparent", False))
    background = args.get("background", "#000000")
    try:
        ff_color(background)
    except ValueError:
        return "Error: background must be a colour, such as #000000 or black"
    out_arg = args.get("output_path")
    if not out_arg:
        return "Error: output_path is required"
    fmt = args.get("format") or ("webm" if transparent else "mp4")
    if fmt not in ("mp4", "webm", "gif", "webp"):
        return "Error: format must be mp4, webm, gif, or webp"

    if not 0.2 <= duration <= MAX_DURATION:
        return f"Error: duration must be 0.2–{MAX_DURATION:.0f}s"
    if not (16 <= width <= MAX_DIM and 16 <= height <= MAX_DIM):
        return f"Error: width/height must be 16–{MAX_DIM}"
    if not 1 <= fps <= MAX_FPS:
        return f"Error: fps must be 1–{MAX_FPS}"
    if width % 2 or height % 2:
        return "Error: width/height must be even"
    supersample = args.get("supersample", 1)
    if supersample not in (1, 2) or isinstance(supersample, bool):
        return "Error: supersample is 1 or 2"
    if max(width, height) * supersample > PAGE_MAX_PX:
        return f"Error: at {supersample}x the page is {max(width, height) * supersample} px, over {PAGE_MAX_PX}"

    started = time.monotonic()
    # The time the call may use: its encode ends with this, and the answer
    # follows within the margin.
    usable = call_budget_s() - _ANSWER_MARGIN_S
    out = await _resolve_path(out_arg, writing=True)
    ext = {"mp4": ".mp4", "webm": ".webm", "gif": ".gif", "webp": ".webp"}[fmt]
    if Path(out).suffix.lower() != ext:
        # Another name is another place: judged again.
        out = await _resolve_path(str(Path(out).with_suffix(ext)), writing=True)
    try:
        shared.declare(out)
        side = await _cuts_place(out) if call and call.cuts is not None else None
    except ValueError as exc:
        return f"Error: {exc}"

    tmp = Path(tempfile.mkdtemp(prefix="vt-motion-"))
    try:
        doc = _page_doc(call.html, None) if call else await _prepare_page_doc(html, html_path)
        frames_dir = tmp / "frames"
        frames_dir.mkdir()
        # An MP4 asked as transparent is flattened anyway: it is drawn over
        # its background and takes the fast way like an opaque clip.
        fill = _css_colour(background) if transparent and fmt == "mp4" else None
        captured, total, failed = await _capture_frames(
            doc, frames_dir, width, height, fps, duration, transparent and not fill,
            deadline=started + usable * (1.0 - _ENCODE_SHARE), report=_progress(),
            fast=True, scale=supersample, fill=fill)
        if captured == 0:
            return "Error: the call's time ran out before the first frame was captured"
        left = started + usable - time.monotonic()
        if left <= 0:
            return OUT_OF_TIME
        # One limit over the wait at the gate and the run: a cancelled
        # encode ends its child, and its output is not written. The file
        # lands in the step that lifts the limit, so a call whose file
        # landed goes on to its answer.
        async with asyncio.timeout(left) as limit:
            await _encode(frames_dir, fps, fmt, transparent and not fill, background, width, height, out,
                          timeout=left, landing=lambda: limit.reschedule(None), scale=supersample)
    except (FFmpegTimeout, asyncio.TimeoutError):
        return OUT_OF_TIME
    except (RuntimeError, ValueError, FFmpegError) as exc:
        return f"Error: {exc}"
    except _PLAYWRIGHT_ERRORS as exc:
        return BROWSER_STOPPED.format(said=capture_mod._said(exc))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    await _notify_file_written(out)
    if side is not None:
        await _keep_cuts(side, call.cuts, str(args.get("composition")), args.get("range"))
    try:
        size = await asyncio.to_thread(landed_size_mb, shared.landed(out))
        info = await probe(shared.landed(out))
        dur_note = f"{media_duration(info):.2f}s"
    except FileNotFoundError:
        return "Error: " + LANDED_GONE.format(name=Path(out).name)
    except FFmpegError:
        dur_note = f"~{duration:.2f}s"
    lines = [
        f"Rendered motion clip: {_to_agents_relative(out)}",
        f"{width}x{height} @ {fps:.3g} fps · {dur_note} · {captured} frames · "
        f"{size:.2f} MB · {fmt}"
        + (" (alpha)" if transparent and fmt == "webm" else ""),
    ]
    if captured < total:
        lines.append(f"The clip covers 0 to {captured / fps:.2f} s of {duration:.2f} s: the call's time "
                     "ran out. Render the rest as a second clip, or a shorter or slower one.")
    if transparent and fmt == "webm":
        lines.append("Use it as a composition overlay clip (src) — alpha is "
                     "preserved when compositing.")
    elif fmt == "mp4":
        lines.append("Usable as a base/overlay clip or standalone — show the "
                     "user with display_video.")
    if failed:
        shown = ", ".join(page_mod.cut(url) for url in failed[:6])
        more = f" (+{len(failed) - 6} more)" if len(failed) > 6 else ""
        lines.append(
            f"WARNING: {len(failed)} sub-resource(s) failed to load: {shown}"
            f"{more}. The page reaches no network, so inline anything from the web. "
            "A file the page names loads only when the session may read it. "
            "The tool's own libraries and fonts are under /__kit__/.")
    lines += doc.refused
    if call:
        lines.append(call.brand_said)
    return "\n".join(lines)


# The last sheets list_motion_templates has drawn, by what they show, the
# oldest dropped first.
_SHEETS: dict[str, bytes] = {}
_SHEETS_KEPT = 4
# One template's first moment on its sheet: inside its entrance, which the
# step label ends at a tenth of a second.
_ENTRANCE_MOMENT = 0.05
_SHEET_CELL = (480, 270)


async def _template_picture(name: str, params: dict | None, brand: str | None, at: float | None) -> bytes:
    """One template drawn at the sheet's cell size, with its sample values
    when no params are given, a transparent one over the dark backdrop."""
    import io

    from PIL import Image
    call = await templates_mod.prepare_call(
        {"template": name, "params": params or templates_mod.template(name).sample, "brand": brand,
         "width": _SHEET_CELL[0], "height": _SHEET_CELL[1]}, _resolve_path)
    png = await _capture_still(_page_doc(call.html, None), call.width, call.height,
                               call.still_at if at is None else at, call.transparent, 1.0,
                               deadline=time.monotonic() + 60)
    picture = Image.open(io.BytesIO(png)).convert("RGBA")
    backdrop = Image.new("RGBA", picture.size, templates_mod.OVERLAY_BACKDROP)
    return Image.alpha_composite(backdrop, picture)


async def handle_list_motion_templates(args: dict):
    """Each template's parameters, and one sheet of the templates drawn with
    their sample values (one template: four moments of it, the first inside
    its entrance). The last few sheets are kept, by brand and kit. When the
    sheet cannot be drawn the parameters still come back."""
    import analysis
    from mcp.types import TextContent

    name = args.get("template")
    brand = args.get("brand")
    try:
        listed = [templates_mod.template(name).schema()] if name else templates_mod.schemas()
        looks, brand_said = await templates_mod._load_brand(brand, _resolve_path)
    except ValueError as exc:
        return f"Error: {exc}"
    text = {"templates": listed, "brand": brand_said,
            "use": "render_motion_clip or render_still with template and params"}
    key = json.dumps([name, args.get("params"), looks, templates_mod.kit_stamp()], sort_keys=True)
    if key not in _SHEETS:
        try:
            if name:
                found = templates_mod.template(name)
                moments = [_ENTRANCE_MOMENT] + [round(found.duration * share, 2) for share in (0.35, 0.65, 0.9)]
                cells = [(f"{name} at {at:.2f} s",
                          await _template_picture(name, args.get("params") or found.sample, brand, at))
                         for at in moments]
            else:
                cells = [(entry["template"], await _template_picture(entry["template"], None, brand, None))
                         for entry in listed]
        except (ValueError, RuntimeError) as exc:
            text["sheet"] = f"The picture of the templates could not be drawn: {exc}"
            return TextContent(type="text", text=json.dumps(text, indent=1))
        _SHEETS[key] = await asyncio.to_thread(analysis._grid, cells, 2 if name else 4, 320)
        while len(_SHEETS) > _SHEETS_KEPT:
            _SHEETS.pop(next(iter(_SHEETS)))
    return [analysis._png_content(_SHEETS[key]), TextContent(type="text", text=json.dumps(text, indent=1))]
