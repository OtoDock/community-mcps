"""yt-dlp as a child process, and the copies of it the tool may run.

yt-dlp never runs inside the server: it is a child in its own process
group, with an environment of its own (no variable of the server's), a
scratch folder as its home and its only place to write, no configuration
file, no cookies, no login, no plugin, no program of its own to start but
the Node that solves a site's challenge. It is given no ffmpeg: a file a
site served is first read by the tool's own ffmpeg, under the lists a
person's file is read with (``fftools.READ_GUARD``).

Two copies can exist: the image's (installed with the server's own
packages) and newer ones in the state volume (``ytdlp_update``), each alone
in ``<state>/ytdlp/<version>/``. The newest that passes its self-test runs;
the image's copy is the fallback.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import shared
from shared import logger

MIN_NODE = 22
OK_STAMP = ".ok"
_VERSION_RE = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}(\.\d{1,6})?")


def state_dir() -> Path:
    return Path(shared.STATE_DIR) / "ytdlp"


def version_key(version: str) -> tuple[int, ...] | None:
    """A release's version as numbers (``2026.12.6``, with an optional
    fourth part), or None for anything else: a nightly, a pre-release, a
    name that is no version."""
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        return None
    return tuple(int(part) for part in version.split("."))


@dataclass(frozen=True)
class Copy:
    """A yt-dlp the tool can run: ``path`` is its folder in the state
    volume, or None for the image's own."""
    version: str
    path: str | None = None

    @property
    def where(self) -> str:
        return "the image's copy" if self.path is None else "the updated copy"


def image_copy() -> Copy | None:
    try:
        return Copy(importlib.metadata.version("yt-dlp"))
    except importlib.metadata.PackageNotFoundError:
        return None


def volume_copies() -> list[Copy]:
    """The copies in the state volume that passed their self-test when they
    were installed (``OK_STAMP``), newest first."""
    out = []
    try:
        names = os.listdir(state_dir())
    except OSError:
        return []
    for name in names:
        folder = state_dir() / name
        if version_key(name) and (folder / OK_STAMP).is_file() and (folder / "yt_dlp").is_dir():
            out.append(Copy(name, str(folder)))
    return sorted(out, key=lambda c: version_key(c.version), reverse=True)


def candidates() -> list[Copy]:
    """Every copy worth running, best first: the volume's copies newer than
    the image's, then the image's."""
    image = image_copy()
    floor = version_key(image.version) if image else None
    newer = [c for c in volume_copies() if floor is None or version_key(c.version) > floor]
    return newer + ([image] if image else [])


def node_path() -> str | None:
    """Playwright's own Node, the JavaScript runtime yt-dlp solves a site's
    challenge with. The path is inside Playwright's package, so it is looked
    up, never assumed."""
    spec = importlib.util.find_spec("playwright")
    if spec is None or not spec.submodule_search_locations:
        return None
    node = Path(list(spec.submodule_search_locations)[0]) / "driver" / "node"
    return str(node) if node.is_file() and os.access(node, os.X_OK) else None


def child_env(copy: Copy, home: str) -> dict[str, str]:
    """The child's whole environment: nothing of the server's reaches it. No
    program is on its PATH (yt-dlp finds no ffmpeg, no downloader, no
    browser), and no proxy variable."""
    env = {
        "HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
        "XDG_CACHE_HOME": os.path.join(home, ".cache"), "TMPDIR": home,
        "PATH": os.path.join(home, "bin"), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
    }
    if copy.path is not None:
        env["PYTHONPATH"] = copy.path
    return env


# What every run carries. No option here reads a cookie, a login, a browser
# profile or a configuration file, and ``--ignore-config`` comes first so no
# file can add one. ``--`` ends the options before the link.
SAFE_FLAGS = (
    "--ignore-config", "--no-update", "--no-plugin-dirs", "--no-cache-dir", "--no-exec",
    "--no-cookies", "--no-cookies-from-browser",
    "--no-remote-components", "--no-js-runtimes",
    "--no-batch-file", "--default-search", "error",
    "--no-playlist", "--playlist-items", "1",
    "--socket-timeout", "30", "--retries", "3", "--fragment-retries", "5",
    "--color", "never", "--no-progress",
)
# Options that would hand yt-dlp an identity or a way around the door. The
# call's options never carry one, and the tests hold the argv to it. The one
# the tool adds itself is ``--proxy``, its own hop proxy on the loopback
# (``argv``'s ``proxy``), which judges every hop by the import's rule.
FORBIDDEN_FLAGS = frozenset({
    "--cookies", "--cookies-from-browser", "--username", "-u", "--password", "-p",
    "--twofactor", "-2", "--netrc", "--netrc-location", "--netrc-cmd", "--video-password",
    "--ap-mso", "--ap-username", "--ap-password", "--client-certificate",
    "--client-certificate-key", "--client-certificate-password", "--add-headers",
    "--proxy", "--geo-verification-proxy", "--exec", "--exec-before-download",
    "--plugin-dirs", "--config-locations", "--enable-file-urls", "--load-info-json",
    "--batch-file", "-a", "--downloader", "--external-downloader", "--remote-components",
    "--use-postprocessor", "--ppa", "--postprocessor-args", "--impersonate",
    "--no-check-certificates", "--legacy-server-connect", "--prefer-insecure",
})


def argv(copy: Copy, home: str, options: list[str], url: str, proxy: str | None = None) -> list[str]:
    """The child's command line: this Python, the copy's ``yt_dlp``, the safe
    flags, the tool's own hop proxy when the import runs one
    (``hop_proxy``), the Node runtime when the image has one, an ffmpeg
    location that holds none, the call's own options, then ``--`` and the
    link."""
    node = node_path()
    runtime = ["--js-runtimes", f"node:{node}"] if node else []
    hops = ["--proxy", proxy] if proxy else []
    return [sys.executable, "-P", "-s", "-m", "yt_dlp", *SAFE_FLAGS, *hops, *runtime,
            "--ffmpeg-location", os.path.join(home, "bin"), *options, "--", url]


def make_home(prefix: str = "vt-import-") -> str:
    """A scratch folder of the tool's own with the empty ``bin`` the child's
    PATH and ffmpeg location name."""
    home = tempfile.mkdtemp(prefix=prefix)
    os.mkdir(os.path.join(home, "bin"))
    return home


def tree_bytes(folder: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


class ChildStopped(RuntimeError):
    """The child was stopped by the tool: over its time, its size on disk
    or its memory (``str()`` says which)."""


# yt-dlp reads a whole page into memory before it looks at it: a page that
# never ends would fill the container. Past this the group is stopped. A
# download holds no claim, so the cap stays inside the room the budget keeps
# outside the claims (fftools.UNCLAIMED_BYTES); a real post's page is far smaller.
MAX_RSS = 512 << 20
PROC_DIR = Path("/proc")


def group_rss(pgid: int) -> int:
    """The resident memory of every process in group ``pgid``, in bytes:
    the child, the Node it started, anything else it left. Blocking."""
    total = 0
    try:
        entries = os.listdir(PROC_DIR)
    except OSError:
        return 0
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            stat_line = (PROC_DIR / entry / "stat").read_text()
            if int(stat_line.rsplit(")", 1)[1].split()[2]) != pgid:
                continue
            for line in (PROC_DIR / entry / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1]) * 1024
                    break
        except (OSError, ValueError, IndexError):
            continue
    return total


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str


def _kill_group(proc) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


TICK_S = 0.5
_OUT_CAP = 256 * 1024


async def _read_capped(stream) -> str:
    """A pipe read to its end, the first ``_OUT_CAP`` bytes kept: a child
    that prints forever fills no memory and never blocks on a full pipe."""
    kept = bytearray()
    while chunk := await stream.read(65536):
        if len(kept) < _OUT_CAP:
            kept += chunk[:_OUT_CAP - len(kept)]
    return kept.decode("utf-8", "replace")


async def run(copy: Copy, home: str, options: list[str], url: str, *,
              timeout: float, max_bytes: int | None = None, proxy: str | None = None) -> Result:
    """Run yt-dlp for one link as a child in its own process group, in
    ``home``. Past ``timeout`` seconds, once ``home`` holds more than
    ``max_bytes``, or once the group holds more than ``MAX_RSS`` of memory,
    the whole group is killed and ``ChildStopped`` says which. A cancelled
    caller kills the group before the cancel goes on."""
    cmd = argv(copy, home, options, url, proxy)
    logger.info("yt-dlp %s (%s): %s", copy.version, copy.where, " ".join(options))
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=home, env=child_env(copy, home), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True, close_fds=True,
    )
    out = asyncio.ensure_future(_read_capped(proc.stdout))
    err = asyncio.ensure_future(_read_capped(proc.stderr))
    ended = asyncio.ensure_future(proc.wait())
    deadline = time.monotonic() + timeout
    try:
        while True:
            done, _ = await asyncio.wait({ended}, timeout=TICK_S)
            if done:
                break
            if time.monotonic() >= deadline:
                raise ChildStopped("time")
            if max_bytes is not None and await asyncio.to_thread(tree_bytes, home) > max_bytes:
                raise ChildStopped("size")
            if await asyncio.to_thread(group_rss, proc.pid) > MAX_RSS:
                raise ChildStopped("memory")
    except BaseException:
        _kill_group(proc)
        with contextlib.suppress(BaseException):
            await asyncio.shield(ended)
        out.cancel()
        err.cancel()
        raise
    # Anything the child left running goes with it.
    _kill_group(proc)
    return Result(proc.returncode, await out, await err)


# --- the self-test -------------------------------------------------------

_PAGE = (b"<!doctype html><html><head><title>Self test</title></head><body>"
         b'<video src="/clip.mp4"></video></body></html>')
_CLIP = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64


class _TestPage(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _answer(self) -> None:
        body, kind = {"/watch": (_PAGE, "text/html; charset=utf-8"),
                      "/clip.mp4": (_CLIP, "video/mp4")}.get(self.path, (None, ""))
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    do_GET = do_HEAD = _answer


@contextlib.contextmanager
def test_page():
    """A page with one video on the loopback, for a copy's dry run: the
    address of the page."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TestPage)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/watch"
    finally:
        server.shutdown()
        server.server_close()


SELF_TEST_TIMEOUT_S = 60.0


async def self_test(copy: Copy) -> str:
    """Why ``copy`` cannot be trusted to run, or "" when it can: it says its
    own version, and it reads a local test page down to the video's address
    without downloading anything."""
    home = make_home("vt-ytdlp-test-")
    try:
        said = await run(copy, home, ["--version"], "http://127.0.0.1/", timeout=SELF_TEST_TIMEOUT_S)
        # PyPI's name for a release drops the zeros yt-dlp prints (2026.12.6
        # and 2026.12.06 are one version): compared as numbers.
        if said.code != 0 or version_key(said.stdout.strip()) != version_key(copy.version):
            return f"it says version {said.stdout.strip()[:40]!r}, not {copy.version} (exit {said.code})"
        with test_page() as page:
            dry = await run(copy, home, ["--simulate", "--print", "%(extractor)s %(url)s"], page,
                            timeout=SELF_TEST_TIMEOUT_S)
        expected = "html5 " + page.rsplit("/", 1)[0] + "/clip.mp4"
        if dry.code != 0 or dry.stdout.strip() != expected:
            return f"its dry run of the test page failed (exit {dry.code}): {dry.stderr.strip()[-200:]}"
        return ""
    except ChildStopped:
        return "its self-test did not end in time"
    except OSError as exc:
        return f"it did not start: {exc}"
    finally:
        shutil.rmtree(home, ignore_errors=True)


# Each copy's self-test, once per process: a copy that passed when it was
# installed can stop working when the image under it changes.
_tested: dict[tuple[str, str | None], str] = {}


async def usable() -> Copy:
    """The copy to run: the best candidate that passes its check (a copy of
    the volume: ``ytdlp_update.verified``) and its self-test. The image's
    copy is the last one tried and is used as it is."""
    from ingest import ytdlp_update

    order = candidates()
    if not order:
        raise RuntimeError("yt-dlp is not installed in this image.")
    for copy in order[:-1]:
        if not await ytdlp_update.verified(copy):
            continue
        key = (copy.version, copy.path)
        if key not in _tested:
            _tested[key] = await self_test(copy)
            if _tested[key]:
                logger.warning("yt-dlp %s in the state volume is not used: %s", copy.version, _tested[key])
        if not _tested[key]:
            return copy
    return order[-1]


def forget_tests() -> None:
    from ingest import ytdlp_update

    _tested.clear()
    ytdlp_update.forget_checks()


def read_info(home: str, max_bytes: int = 8 << 20) -> dict:
    """The post's facts yt-dlp wrote beside the download (``.info.json``),
    or {} when it wrote none a JSON object can be read from."""
    for name in sorted(os.listdir(home)):
        if name.endswith(".info.json"):
            path = os.path.join(home, name)
            try:
                if os.lstat(path).st_size > max_bytes:
                    return {}
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                return {}
            return data if isinstance(data, dict) else {}
    return {}


async def image_check() -> str:
    """Why this image cannot import from a site, or "": its own yt-dlp
    passes its self-test, and Playwright's Node is there, runs and is new
    enough for yt-dlp. The image's build runs it."""
    copy = image_copy()
    if copy is None:
        return "yt-dlp is not installed"
    node = node_path()
    if node is None:
        return "Playwright's Node is not where the tool looks for it"
    try:
        proc = await asyncio.create_subprocess_exec(
            node, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), 30)
    except (OSError, asyncio.TimeoutError) as exc:
        return f"Playwright's Node did not start: {exc}"
    match = re.match(r"v(\d+)\.", out.decode("ascii", "replace"))
    if proc.returncode != 0 or not match:
        return f"Playwright's Node did not start: {err.decode('utf-8', 'replace').strip()[:200]}"
    if int(match[1]) < MIN_NODE:
        return f"Playwright's Node is {out.decode().strip()}, older than yt-dlp needs ({MIN_NODE})"
    return await self_test(copy)


if __name__ == "__main__":
    problem = asyncio.run(image_check())
    print(f"video-tools: {problem}" if problem else "video-tools: yt-dlp and its Node are ready")
    sys.exit(1 if problem else 0)
