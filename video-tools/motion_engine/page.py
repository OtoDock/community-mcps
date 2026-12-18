"""What a motion page gets beside its own files, and how its frames are stepped.

The kit: the libraries the image carries for pages (``kit/lib``, built from
``kit/package.json`` in the image's build stage; ``kit/node_modules/.kit`` in
a checkout, where ``kit/build.mjs`` puts it), the tool's own scripts,
the templates' scripts and styles (``kit/templates/``) and the asset
archive (``assets/``, by the names its index lists). A page asks for them
under ``/__kit__/`` on its own origin, by a
bare name through the import map its document is given, or at the address
of another host a library falls back to by itself: the page's route answers
all three from the image, and the page still reaches no network.

The contract: ``kit/vt-runtime.js`` runs in every page before its scripts.
A frame is the faked clock at the frame's time, every CSS and Web
Animations animation seeked to it, the steps the page registered, and
``window.vtRender(t)`` when the page defines it, all awaited before the
picture. A page that registers nothing is stepped by the clock and the seek
alone.

A page says what it needs of the browser in its document, since the
browser starts before the page loads:
``<meta name="vt-needs" content="webgl">``.
"""

import asyncio
import functools
import json
import mimetypes
import os
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

KIT_DIR = Path(__file__).resolve().parent.parent / "kit"
KIT_PREFIX = "/__kit__/"
RUNTIME = KIT_DIR / "vt-runtime.js"
# The kit's files that are the tool's own, served beside the built ones.
_OWN_FILES = ("vt-runtime.js", "vt-motion.js", "vt-look.js")
# The font kinds Python's own table lacks. The image has no system table
# beside it, so there a font would be served with no kind at all.
_FONT_KINDS = {".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".otf": "font/otf"}


def kind_of(name: str) -> str:
    """The kind a file is served to a page with, a session's file and a
    kit's alike: what ``mimetypes`` says, and for a font it does not know
    the font's kind."""
    kind = mimetypes.guess_type(name)[0]
    return kind or _FONT_KINDS.get(Path(name).suffix.lower()) or "application/octet-stream"

NEEDS = frozenset({"webgl"})
_META = re.compile(rb"<meta(?=[\s>/])[^>]*>", re.IGNORECASE)
_ATTR = re.compile(rb"""\b(name|content)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.IGNORECASE)
# A document that loads a module, or imports one from a classic script.
_USES_MODULES = re.compile(rb"""type\s*=\s*["']?module\b|\bimport\s*\(""", re.IGNORECASE)
# A tag's name ends at a space, a slash or the bracket: <head-line> is no head.
_HEAD = re.compile(rb"<head(?=[\s>/])[^>]*>", re.IGNORECASE)
_HTML = re.compile(rb"<html(?=[\s>/])[^>]*>", re.IGNORECASE)
_DOCTYPE = re.compile(rb"<!doctype\b[^>]*>", re.IGNORECASE)
_COMMENT = re.compile(rb"<!--.*?-->", re.DOTALL)
_SCRIPT_BODY = re.compile(rb"(<(script|style)(?=[\s>/])[^>]*>)(.*?)(</\2\s*>)", re.DOTALL | re.IGNORECASE)
_OWN_MAP = re.compile(rb"""<script(?=[\s>/])[^>]*\btype\s*=\s*["']?importmap["']?[^>]*>.*?</script\s*>""",
                      re.DOTALL | re.IGNORECASE)

# The page's own promises (vt.ready) are waited for this long before the
# first frame, its requests this long to be answered, and one frame's work
# this long.
READY_WAIT_S = 120.0
FRAME_WAIT_S = 120.0
_QUIET_STEP_S = 0.05
# A name of the page's own, or its own words, in an answer: cut at this.
SHOWN_MAX = 200

NOT_READY = ("the page was not ready within {seconds:.0f} seconds: a promise it gave vt.ready did not "
             "settle. Nothing was rendered.")
NO_WEBGL = ("the page asks for WebGL and the browser gave it none, so nothing was rendered. "
            "Run the call again, and report it if it happens twice.")
WEBGL_NOT_ASKED = ('The page tried to draw with WebGL, which a page gets only when it asks: add '
                   '<meta name="vt-needs" content="webgl"> to its head.')
LATE_NAMES = ("The page had not loaded {count} by its first frame, so they were not served: "
              "{names}. Every file is loaded before the first frame: load it as the page loads, or list "
              "it with vt.preload([...]).")
PAGE_LEFT = ("the page left for another address at {t:.3f} s, so the render stopped. A page stays on "
             "its own document for the whole clip.")
NO_TIMERS = ("A frame waits for loads and promises, never for a timer: the clock stands still while a "
             "frame is drawn.")


@dataclass(frozen=True)
class KitFile:
    """The kit's answer to an address: ``path`` is None when the address is
    the kit's and the kit has no such file. A font's stylesheet is made by
    the tool (``fonts.stylesheet``): its ``body``, with no file."""
    path: Path | None
    mime: str
    body: bytes | None = None


@dataclass(frozen=True)
class Kit:
    files: dict[str, Path]
    imports: dict[str, str]
    hosts: tuple[tuple[str, str], ...]


def kit_lib() -> Path | None:
    """The folder of the built kit: the image's, or a checkout's. None when
    the kit was never built here."""
    for folder in (KIT_DIR / "lib", KIT_DIR / "node_modules" / ".kit"):
        if (folder / "index.json").is_file():
            return folder
    return None


def _own_files() -> dict[str, Path]:
    """The tool's own scripts, and the templates' scripts and styles."""
    files = {name: KIT_DIR / name for name in _OWN_FILES if (KIT_DIR / name).is_file()}
    templates = KIT_DIR / "templates"
    if templates.is_dir():
        files.update({f"templates/{path.name}": path for path in sorted(templates.iterdir())
                      if path.suffix in (".js", ".css") and path.is_file()})
    return files


@functools.lru_cache(maxsize=2)
def _load_kit(lib: Path | None, stamp: float | None) -> Kit:
    files = _own_files()
    imports: dict[str, str] = {}
    hosts: tuple[tuple[str, str], ...] = ()
    if lib is not None:
        index = json.loads((lib / "index.json").read_text(encoding="utf-8"))
        files.update({name: lib / name for name in index["files"]})
        imports = {name: KIT_PREFIX + to for name, to in index["imports"].items()}
        hosts = tuple((host["prefix"], host["to"]) for host in index["hosts"])
    return Kit(files, imports, hosts)


# The asset archive the image carries (scene models, HDRIs and their
# licenses), served under /__kit__/assets/ by the names its index lists.
ASSETS_PREFIX = "assets/"
_ASSETS_LANDS = "/app/assets"


def assets_dir() -> Path:
    return Path(os.environ.get("VIDEO_TOOLS_ASSETS_DIR") or _ASSETS_LANDS)


@functools.lru_cache(maxsize=2)
def _load_assets(folder: Path, stamp: float | None) -> dict[str, Path]:
    """The archive's files by name: each entry of its index that lands in
    the assets folder. A name is never a path that is walked."""
    if stamp is None:
        return {}
    try:
        index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    files = {}
    for entry in [*index.get("assets", []), *index.get("licenses", [])]:
        name = entry.get("name") if isinstance(entry, dict) else None
        lands = str(entry.get("lands_at") or f"{_ASSETS_LANDS}/{name}") if name else ""
        if not isinstance(name, str) or not lands.startswith(_ASSETS_LANDS + "/") or ".." in name.split("/"):
            continue
        files[name] = folder / name
    return files


def assets() -> dict[str, Path]:
    """The asset archive's files by name; none where the image has no archive."""
    folder = assets_dir()
    try:
        stamp = (folder / "index.json").stat().st_mtime
    except OSError:
        stamp = None
    return _load_assets(folder, stamp)


def kit() -> Kit:
    """The kit this image carries. Where it was never built it is the
    tool's own scripts alone."""
    lib = kit_lib()
    return _load_kit(lib, (lib / "index.json").stat().st_mtime if lib else None)


def kit_file(url: str, origin: str) -> KitFile | None:
    """The kit's file for an address, or None when the address is not the
    kit's: a path under ``/__kit__/`` of the page's origin, or an address of
    another host that a library of the kit asks by itself."""
    carried = kit()
    if url.startswith(origin + KIT_PREFIX):
        name = urllib.parse.unquote(urllib.parse.urlsplit(url).path)[len(KIT_PREFIX):]
    else:
        bare = url.split("?", 1)[0].split("#", 1)[0]
        for prefix, to in carried.hosts:
            if bare.startswith(prefix):
                name = to + urllib.parse.unquote(bare[len(prefix):])
                break
        else:
            return None
    # A name is a key of the kit's own list or the archive's index, never a
    # path that is walked.
    if name.startswith(ASSETS_PREFIX):
        return KitFile(assets().get(name[len(ASSETS_PREFIX):]), kind_of(name))
    if name.startswith("fonts/"):
        import fonts
        if name.endswith(".css"):
            return KitFile(None, kind_of(name), fonts.stylesheet(name))
        if name.startswith(fonts.FETCHED):
            return KitFile(fonts.fetched_file(name[len(fonts.FETCHED):]), kind_of(name))
    return KitFile(carried.files.get(name), kind_of(name))


def _blanked(html: bytes, *, scripts: bool) -> bytes:
    """The document with its comments, and with ``scripts`` the bodies of
    its scripts and styles, turned to spaces: a tag found in it is a tag of
    the document, at the same place."""
    seen = _COMMENT.sub(lambda m: b" " * len(m.group(0)), html)
    if scripts:
        seen = _SCRIPT_BODY.sub(lambda m: m.group(1) + b" " * len(m.group(3)) + m.group(4), seen)
    return seen


def with_import_map(html: bytes) -> bytes:
    """The document with the kit's import map, so ``import ... from
    'three'`` finds the kit. A document that loads no module is returned as
    it is.

    The browser merges import maps and the first rule for a name wins. So a
    document with a map of its own gets the kit's right after it: the page's
    rules hold and the kit fills in the rest. Any other document gets it as
    the first thing in its head."""
    imports = kit().imports
    if not imports or not _USES_MODULES.search(html):
        return html
    tag = (b'<script type="importmap">' + json.dumps({"imports": imports}).encode("utf-8")
           + b"</script>")
    own = list(_OWN_MAP.finditer(_blanked(html, scripts=False)))
    if own:
        at = own[-1].end()
        return html[:at] + tag + html[at:]
    # After the head's own tag when there is one, so the document keeps its
    # doctype first and its mode.
    seen = _blanked(html, scripts=True)
    for mark in (_HEAD, _HTML, _DOCTYPE):
        found = mark.search(seen)
        if found:
            return html[:found.end()] + tag + html[found.end():]
    return tag + html


def needs(html: bytes) -> frozenset[str]:
    """What the document says it needs of the browser
    (``<meta name="vt-needs" content="webgl">``). A line inside a comment or
    a script is not the document's. A need the tool does not know is an
    error before any browser starts."""
    found: set[str] = set()
    for meta in _META.findall(_blanked(html, scripts=True)):
        attrs = {m[0].lower(): (m[1] or m[2] or m[3]) for m in _ATTR.findall(meta)}
        if attrs.get(b"name", b"").lower() == b"vt-needs":
            found.update(attrs.get(b"content", b"").decode("utf-8", errors="replace").lower()
                         .replace(",", " ").split())
    unknown = sorted(found - NEEDS)
    if unknown:
        raise ValueError(f"the page asks for {', '.join(unknown)} in its vt-needs line, which the tool "
                         f"does not know. It knows: {', '.join(sorted(NEEDS))}.")
    return frozenset(found)


def cut(text: str) -> str:
    """A name or the page's own words, short enough for an answer."""
    return text if len(text) <= SHOWN_MAX else text[:SHOWN_MAX - 1] + "…"


def late_names(names: list[str], more: int = 0) -> str:
    """The sentence for the names refused as late: six of them, each cut,
    and a count of the rest. ``more`` says the list is full and other names
    were refused too: how many is then not known."""
    shown = ", ".join(cut(name) for name in names[:6])
    if more:
        return LATE_NAMES.format(count=f"more than {len(names)} files", names=shown + " and others")
    if len(names) > 6:
        shown += f" and {len(names) - 6} more"
    return LATE_NAMES.format(count=f"{len(names)} file(s)", names=shown)


def _page_error(exc: Exception) -> str:
    """The page's own message out of a Playwright error."""
    text = str(exc).strip()
    first = text.splitlines()[0] if text else type(exc).__name__
    return cut(first.split(": ", 1)[1] if first.startswith("Page.evaluate: ") else first)


async def install(page, clip: dict) -> None:
    """The runtime in the page, before any script of its own."""
    await page.add_init_script(path=str(RUNTIME))
    await page.add_init_script(f"window.__vtEngine.clip({json.dumps(clip)});")


async def ready(page, *, webgl: bool) -> None:
    """Everything the first frame waits for: what the page held with
    ``vt.ready``, and a WebGL context when the page asked for one."""
    try:
        await asyncio.wait_for(page.evaluate("() => window.__vtEngine.ready()"), READY_WAIT_S)
    except TimeoutError:
        raise RuntimeError(NOT_READY.format(seconds=READY_WAIT_S)) from None
    except Exception as exc:  # noqa: BLE001  # the page's own failure, told as the page said it
        raise RuntimeError(f"the page failed while it got ready: {_page_error(exc)}") from None
    if webgl and not await page.evaluate(
            "() => { const c = document.createElement('canvas'); return !!c.getContext('webgl2'); }"):
        raise RuntimeError(NO_WEBGL)


async def quiet(doc) -> bool:
    """Wait until every request of the page is answered, ``READY_WAIT_S``
    at most: a file asked for at the load, or once another arrived, is
    resolved and served before the names freeze. True when the page went
    quiet. When it did not, the freeze refuses what still waits and the
    answer names it."""
    still = 0
    for _ in range(int(READY_WAIT_S / _QUIET_STEP_S)):
        still = still + 1 if doc.inflight == 0 else 0
        if still >= 2:
            return True
        await asyncio.sleep(_QUIET_STEP_S)
    return False


# The faked clock calls a page's frame callbacks every 16 ms.
_CLOCK_FRAME_MS = 16


async def anchor(page, settle_s: float) -> None:
    """Pause the faked clock at ``settle_s``. A page that took longer than
    that to load is paused where its clock stands, and its time is set to
    one frame callback before ``settle_s`` and run up to it: Date.now() is
    the anchor at frame 0 either way, no timer is lost, and a script that
    draws in a frame callback has drawn with the new time."""
    try:
        await page.clock.pause_at(settle_s)
    except Exception:  # noqa: BLE001  # the clock is past the anchor
        now_ms = await page.evaluate("Date.now()")
        await page.clock.pause_at((now_ms + 1) / 1000.0)
        await page.clock.set_system_time(settle_s - _CLOCK_FRAME_MS / 1000.0)
        await page.clock.run_for(_CLOCK_FRAME_MS)


async def start(page) -> None:
    """Capture starts: the page's ``vt-capture`` class, its
    ``vt:capture-start`` event with the anchor, and what it registered with
    ``vt.start``."""
    try:
        await page.evaluate("() => window.__vtEngine.start(window.VT_T0)")
    except Exception as exc:  # noqa: BLE001  # the page's own failure, told as the page said it
        raise RuntimeError(f"the page failed as capture started: {_page_error(exc)}") from None


def _same_document(address: str, url: str) -> bool:
    return address.split("#", 1)[0] == url


async def step(page, t: float, t_ms: float, url: str) -> bool:
    """One frame at ``t`` seconds (``t_ms`` is the same moment as the
    animations are seeked to it). True when the page follows the contract.
    A frame that fails or never ends is the render's error, with the page's
    own words, and so is a frame drawn by another document than ``url``:
    the page left."""
    try:
        told = await asyncio.wait_for(
            page.evaluate("([t, ms]) => window.__vtEngine.step(t, ms)", [t, t_ms]), FRAME_WAIT_S)
        if not _same_document(told["address"], url):
            raise RuntimeError(PAGE_LEFT.format(t=t))
        return bool(told["follows"])
    except RuntimeError:
        raise
    except TimeoutError:
        raise RuntimeError(f"the page's frame at {t:.3f} s did not end within {FRAME_WAIT_S:.0f} seconds, "
                           f"so the render stopped. {NO_TIMERS}") from None
    except Exception as exc:  # noqa: BLE001  # the page's own failure, told as the page said it
        raise RuntimeError(f"the page failed at {t:.3f} s: {_page_error(exc)}") from None


async def notes(page, url: str, t: float) -> list[str]:
    """What the page's run leaves for the answer. A page whose last frame
    sent it to another document than ``url`` is the render's error."""
    try:
        told = await page.evaluate("() => window.__vtEngine.notes()")
    except Exception:  # noqa: BLE001  # a page that is gone has nothing to add
        return []
    if not _same_document(told.get("address", url), url):
        raise RuntimeError(PAGE_LEFT.format(t=t))
    return [WEBGL_NOT_ASKED] if told.get("webglRefused") else []
