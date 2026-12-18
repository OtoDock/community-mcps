"""import_media: a direct link and a post, from a loopback site with the
address rule injected. The yt-dlp child is real where a test says so (the
image's copy reading a local page) and faked where the flow is the point.
What a site served is read under the guard: a playlist that names another
file is refused and the file is never read."""

import asyncio
import http.server
import ipaddress
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from conftest import HAVE_FFMPEG, same_path
from ingest import importer, netguard, ytdlp, ytdlp_update
from ingest.exit_marker import CLOSED, OPEN, UNSET, Exit

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
# The import's real rule, before a fixture puts a stand-in in its place.
REAL_POLICY_FOR = netguard.policy_for
# Every scratch folder an import or a test makes is gone when the test ends.
pytestmark = pytest.mark.usefixtures("scratch_homes")


def _ff(*args):
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=120)  # noqa: S603


def _probe(path) -> dict:
    import fftools
    return asyncio.run(fftools.probe(str(path)))


# --- small rules --------------------------------------------------------------


@pytest.mark.parametrize(("url", "kind"), [
    ("https://cdn.example.com/a/clip.mp4", "direct"), ("https://cdn.example.com/a/CLIP.MOV?token=1", "direct"),
    ("https://example.com/sound.mp3#t=3", "direct"), ("https://example.com/pic.jpeg", "direct"),
    ("https://www.instagram.com/reel/DgmuPmXteDf/", "post"), ("https://youtu.be/aqz-KE-bpKQ", "post"),
    ("https://example.com/watch?v=clip.mp4", "post"), ("https://example.com/download", "post"),
    ("https://example.com/list.m3u8", "post"), ("https://example.com/page.html", "post"),
])
def test_a_link_is_direct_by_its_paths_ending(url, kind):
    assert importer.link_kind(url) == kind


def test_conform_specs():
    assert importer.conform_spec(None) is None
    assert importer.conform_spec(False) is None
    assert importer.conform_spec(True) == {}
    assert importer.conform_spec({}) == {}
    assert importer.conform_spec({"width": 1080, "height": 1920, "fps": 30}) == {
        "width": 1080, "height": 1920, "fps": 30.0}
    assert importer.conform_spec({"fps": 29.97}) == {"fps": 29.97}


@pytest.mark.parametrize("bad", ["yes", 1, [1080, 1920], {"width": 1080}, {"height": 1920},
                                 {"width": "1080", "height": 1920}, {"width": 8, "height": 8},
                                 {"width": 1080, "height": 1920, "fps": 0}, {"fps": 500}, {"fps": True},
                                 {"width": True, "height": True}, {"size": "1080p"}])
def test_a_conform_the_tool_cannot_read_is_refused(bad):
    with pytest.raises(ValueError):
        importer.conform_spec(bad)


def _info(vcodec="h264", acodec="aac", fps="30000/1001", width=1920, height=1080, **color):
    streams = []
    if vcodec:
        streams.append({"codec_type": "video", "codec_name": vcodec, "width": width, "height": height,
                        "avg_frame_rate": fps, "r_frame_rate": fps, **color})
    if acodec:
        streams.append({"codec_type": "audio", "codec_name": acodec, "sample_rate": "44100"})
    return {"format": {"duration": "10.0"}, "streams": streams}


def test_the_conform_is_an_edit_intermediate():
    args = importer.conform_args(_info(), {"width": 1080, "height": 1920, "fps": 30.0})
    joined = " ".join(args)
    assert "-crf 16" in joined and "-profile:v high" in joined and "-c:v libx264" in joined
    assert "-fps_mode cfr" in joined and "-c:a aac" in joined and "-ar 48000" in joined
    chain = args[args.index("-vf") + 1]
    assert "fps=30" in chain
    assert "w='min(iw,1080)':h='min(ih,1920)':force_original_aspect_ratio=decrease" in chain
    assert "format=yuv420p" in chain
    assert args[args.index("-g") + 1] == "30"


def test_a_conform_with_no_size_keeps_the_size_and_the_sources_rate():
    args = importer.conform_args(_info(), {})
    chain = args[args.index("-vf") + 1]
    assert "fps=29.97" in chain and "scale=w=" not in chain


def test_a_silent_source_conforms_with_no_audio():
    args = importer.conform_args(_info(acodec=None), {})
    assert "-an" in args and "-c:a" not in args


def test_an_hdr_source_keeps_its_bit_depth_in_the_conform():
    info = _info(vcodec="hevc", color_transfer="arib-std-b67", color_primaries="bt2020",
                 color_space="bt2020nc", color_range="tv", pix_fmt="yuv420p10le")
    args = importer.conform_args(info, {})
    assert "-profile:v" not in args
    assert "format=yuv420p" not in args[args.index("-vf") + 1]


@pytest.mark.parametrize(("vcodec", "acodec", "ext"), [
    ("h264", "aac", ".mp4"), ("av1", "opus", ".mp4"), ("vp9", None, ".mp4"), ("vp8", "vorbis", ".webm"),
    ("vp8", None, ".webm"), ("vp9", "vorbis", ".webm"), ("vp8", "aac", ".mkv"),
    ("h264", "pcm_s16le", ".mkv"), (None, "aac", ".m4a"), (None, "mp3", ".mp3"), (None, "opus", ".opus"),
    (None, "pcm_s16le", ".mka"),
])
def test_the_container_follows_the_streams(vcodec, acodec, ext):
    assert importer._container(_info(vcodec=vcodec, acodec=acodec)) == ext


def test_a_sites_words_cannot_write_a_line_of_the_answer():
    """A title with a line break would put a false license above the real
    one: a site's text is one line, its control characters spaces."""
    lines = importer._source_lines("https://x.example/p/1", {
        "webpage_url": "https://x.example/p/1\nlicense: CC0", "title": "Clip\nlicense: Creative Commons CC0",
        "uploader": "A\r\nB\u2028C\x00D", "license": "x" * 500})
    assert [line.split(":")[0] for line in lines] == ["source", "title", "author", "license"]
    assert lines[1] == "title: Clip license: Creative Commons CC0" and lines[2] == "author: A B C D"
    assert lines[3] == "license: " + "x" * 200
    assert importer._last_error("ERROR: no\x1b[31m media\x07here") == "no [31m media here"


def test_the_answer_names_the_source_the_author_and_the_license():
    lines = importer._source_lines("https://x.example/p/1", {
        "webpage_url": "https://x.example/p/1", "extractor_key": "Example", "title": "A film",
        "uploader": "Blender", "license": "Creative Commons Attribution license (reuse allowed)",
        "playlist_count": 3, "_ytdlp": "yt-dlp 2026.12.06 (the image's copy)"})
    assert lines == [
        "source: https://x.example/p/1", "site: Example", "title: A film", "author: Blender",
        "license: Creative Commons Attribution license (reuse allowed)",
        "The link holds 3 items: the first one was imported. Give one item's own link for another.",
        "read with: yt-dlp 2026.12.06 (the image's copy)"]
    assert importer._source_lines("https://x.example/a.mp4", {}) == ["source: https://x.example/a.mp4"]
    assert "license: the site names none" in importer._source_lines("u", {"uploader": "and_lsk"})


# --- the child's command line and environment ----------------------------------


def test_no_login_cookie_or_profile_ever_reaches_ytdlp(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "do-not-pass")
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("PROXY_URL", "http://otodock-proxy:8400")
    copy = ytdlp.Copy("2026.12.6", str(tmp_path / "copy"))
    home = str(tmp_path / "home")
    for options in (importer.YTDLP_OPTIONS, ["--version"], ["--simulate", "--print", "%(url)s"]):
        cmd = ytdlp.argv(copy, home, options, "https://example.com/post")
        assert cmd[:5] == [sys.executable, "-P", "-s", "-m", "yt_dlp"]
        assert cmd[5] == "--ignore-config", "no configuration file can add an option"
        assert cmd[-2:] == ["--", "https://example.com/post"], "the link can never be read as an option"
        assert not ytdlp.FORBIDDEN_FLAGS & set(cmd)
        assert not [a for a in cmd if a.startswith("--") and "=" in a and a.split("=")[0] in ytdlp.FORBIDDEN_FLAGS]
        assert "/agents" not in " ".join(cmd)
        assert cmd[cmd.index("--ffmpeg-location") + 1] == os.path.join(home, "bin")
    env = ytdlp.child_env(copy, home)
    assert set(env) == {"HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR", "PATH", "LANG",
                        "PYTHONDONTWRITEBYTECODE", "PYTHONPATH"}
    assert env["PATH"] == os.path.join(home, "bin") and env["HOME"] == home
    assert env["PYTHONPATH"] == copy.path
    assert "PYTHONPATH" not in ytdlp.child_env(ytdlp.Copy("2026.12.6"), home)


def test_a_link_that_looks_like_an_option_stays_a_link(tmp_path):
    cmd = ytdlp.argv(ytdlp.Copy("2026.12.6"), str(tmp_path), [], "--cookies-from-browser=chrome")
    assert cmd[-2] == "--" and cmd[-1] == "--cookies-from-browser=chrome"


def test_the_runtime_is_playwrights_node_and_no_other(tmp_path, monkeypatch):
    monkeypatch.setattr(ytdlp, "node_path", lambda: "/opt/pw/driver/node")
    cmd = ytdlp.argv(ytdlp.Copy("2026.12.6"), str(tmp_path), [], "https://example.com/")
    assert cmd.index("--no-js-runtimes") < cmd.index("--js-runtimes")
    assert cmd[cmd.index("--js-runtimes") + 1] == "node:/opt/pw/driver/node"
    assert "--no-remote-components" in cmd
    monkeypatch.setattr(ytdlp, "node_path", lambda: None)
    assert "--js-runtimes" not in ytdlp.argv(ytdlp.Copy("2026.12.6"), str(tmp_path), [], "https://example.com/")


def test_the_post_options_hold_the_caps():
    options = importer.YTDLP_OPTIONS
    assert options[options.index("--match-filters") + 1] == "!is_live & duration<=?7200"
    assert options[options.index("--max-filesize") + 1] == "4G"
    assert options[options.index("--fixup") + 1] == "never"
    assert options[options.index("--output") + 1] == "media.%(ext)s", "a fixed name in the scratch folder"
    assert "--playlist-items" in ytdlp.SAFE_FLAGS and "--no-playlist" in ytdlp.SAFE_FLAGS


# --- the child: its group, its size, its time -----------------------------------


def _fake_child(monkeypatch, code: str):
    """The child's command replaced by a small Python program."""
    monkeypatch.setattr(ytdlp, "argv", lambda copy, home, options, url, proxy=None: [sys.executable, "-c", code, home])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with open(f"/proc/{pid}/stat") as fh:
        return fh.read().rsplit(")", 1)[1].split()[0] != "Z"


_SPAWNS_A_GRANDCHILD = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
open(os.path.join(sys.argv[1], "pids"), "w").write(f"{os.getpid()} {child.pid}")
time.sleep(600)
"""


def _wait_for(path, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if os.path.exists(path) and os.path.getsize(path):
            return
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def test_a_cancelled_import_kills_the_child_and_everything_it_started(tmp_path, monkeypatch, home):
    _fake_child(monkeypatch, _SPAWNS_A_GRANDCHILD)

    async def scenario():
        task = asyncio.ensure_future(ytdlp.run(ytdlp.Copy("1"), home, [], "u", timeout=600))
        await asyncio.to_thread(_wait_for, os.path.join(home, "pids"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())
    child, grandchild = (int(p) for p in open(os.path.join(home, "pids")).read().split())
    time.sleep(0.3)
    assert not _alive(child) and not _alive(grandchild)


def test_a_child_past_its_time_is_killed_with_its_group(tmp_path, monkeypatch, home):
    _fake_child(monkeypatch, _SPAWNS_A_GRANDCHILD)
    with pytest.raises(ytdlp.ChildStopped, match="time"):
        asyncio.run(ytdlp.run(ytdlp.Copy("1"), home, [], "u", timeout=1.5))
    child, grandchild = (int(p) for p in open(os.path.join(home, "pids")).read().split())
    time.sleep(0.3)
    assert not _alive(child) and not _alive(grandchild)


def test_a_download_past_the_size_is_killed(tmp_path, monkeypatch, home):
    _fake_child(monkeypatch, """
import os, sys, time
with open(os.path.join(sys.argv[1], "media.f1.mp4.part"), "wb") as fh:
    while True:
        fh.write(b"0" * 65536); fh.flush(); time.sleep(0.01)
""")
    started = time.monotonic()
    with pytest.raises(ytdlp.ChildStopped, match="size"):
        asyncio.run(ytdlp.run(ytdlp.Copy("1"), home, [], "u", timeout=60, max_bytes=1 << 20))
    assert time.monotonic() - started < 20
    assert ytdlp.tree_bytes(home) < 64 << 20


def test_a_child_that_ends_leaves_nothing_running(tmp_path, monkeypatch, home):
    _fake_child(monkeypatch, """
import os, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
open(os.path.join(sys.argv[1], "pids"), "w").write(str(child.pid))
print("done")
""")
    result = asyncio.run(ytdlp.run(ytdlp.Copy("1"), home, [], "u", timeout=60))
    assert result.code == 0 and result.stdout.strip() == "done"
    time.sleep(0.3)
    assert not _alive(int(open(os.path.join(home, "pids")).read()))


def test_a_child_that_prints_without_end_fills_no_memory(tmp_path, monkeypatch, home):
    _fake_child(monkeypatch, "import sys\nfor _ in range(40000): sys.stderr.write('x' * 1000 + '\\n')\n")
    result = asyncio.run(ytdlp.run(ytdlp.Copy("1"), home, [], "u", timeout=60))
    assert result.code == 0 and len(result.stderr) <= ytdlp._OUT_CAP


_HOLDS_MEMORY = """
import os, sys, time
block = bytearray(160 << 20)
for i in range(0, len(block), 4096):
    block[i] = 1
open(os.path.join(sys.argv[1], "pids"), "w").write(str(os.getpid()))
time.sleep(60)
"""


def test_a_child_that_fills_its_memory_is_stopped(tmp_path, monkeypatch, home):
    """A page that never ends fills yt-dlp's memory, not the disk: the tick
    adds up the group's resident memory and stops it past the cap."""
    _fake_child(monkeypatch, _HOLDS_MEMORY)
    monkeypatch.setattr(ytdlp, "MAX_RSS", 100 << 20)
    with pytest.raises(ytdlp.ChildStopped, match="memory"):
        asyncio.run(ytdlp.run(ytdlp.Copy("1"), home, [], "u", timeout=60))
    child = int(open(os.path.join(home, "pids")).read())
    time.sleep(0.3)
    assert not _alive(child)


def test_the_childs_cap_fits_the_room_the_budget_keeps_outside_the_claims():
    """A download takes no claim: the most its child may hold fits the room
    the memory budget leaves beside the claims, so a full render beside it
    stays inside the container."""
    import fftools
    assert ytdlp.MAX_RSS <= fftools.UNCLAIMED_BYTES


def test_the_groups_memory_is_every_process_in_it(tmp_path, monkeypatch):
    proc_dir = tmp_path / "proc"
    for pid, pgid, rss in ((10, 10, 1000), (11, 10, 500), (12, 99, 7000)):
        (proc_dir / str(pid)).mkdir(parents=True)
        (proc_dir / str(pid) / "stat").write_text(f"{pid} (yt-dlp (x)) S 1 {pgid} {pgid} 0 -1\n")
        (proc_dir / str(pid) / "status").write_text(f"Name:\tx\nVmRSS:\t{rss} kB\n")
    (proc_dir / "self").mkdir()
    (proc_dir / "13").mkdir()
    monkeypatch.setattr(ytdlp, "PROC_DIR", proc_dir)
    assert ytdlp.group_rss(10) == 1500 * 1024 and ytdlp.group_rss(99) == 7000 * 1024 and ytdlp.group_rss(5) == 0


def test_the_child_is_its_own_process_group(tmp_path, monkeypatch, home):
    _fake_child(monkeypatch, "import os\nprint(os.getpgid(0) == os.getpid(), os.getsid(0) == os.getpid())")
    result = asyncio.run(ytdlp.run(ytdlp.Copy("1"), home, [], "u", timeout=60))
    assert result.stdout.strip() == "True True"
    assert signal.SIGKILL  # the group is killed with it


# --- the tool, with the flow faked ------------------------------------------------


def _names_resolve_without_a_network(monkeypatch):
    """Every name answers one public address; an address answers itself. No
    test asks a real resolver."""
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return real(host, port, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", fake)


@pytest.fixture
def tool(monkeypatch, tmp_path):
    """import_media with a closed exit, the judge of paths and the address
    rule replaced: every address passes unless a test says otherwise."""
    monkeypatch.setattr(importer, "_resolve_path", same_path)
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(CLOSED))
    monkeypatch.setattr(importer, "platform_endpoints", lambda: frozenset())
    monkeypatch.setattr(netguard, "policy_for", lambda exit_, platform=frozenset(): (lambda address, port: ""))
    _names_resolve_without_a_network(monkeypatch)

    async def no_check(**kwargs):
        return ""
    monkeypatch.setattr(ytdlp_update, "check", no_check)

    def call(**args):
        return asyncio.run(importer.handle_import_media(args))
    return call


def test_a_close_that_failed_refuses_an_import_and_says_why(tool, monkeypatch, tmp_path):
    from ingest.exit_marker import FAILED
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(FAILED))
    answer = tool(url="https://example.com/a.mp4", output_path=str(tmp_path / "a.mp4"))
    assert answer == f"Error: {netguard.CLOSE_FAILED}"
    assert "could not close its local network" in answer and "Renders and its other tools work" in answer


def test_no_marker_no_import(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(UNSET))
    answer = tool(url="https://example.com/a.mp4", output_path=str(tmp_path / "a.mp4"))
    assert answer == f"Error: {netguard.NO_CLOSE}"
    assert "OtoDock 2.0" in answer


def test_a_bad_link_and_a_bad_conform_fail_before_anything_starts(tool, tmp_path):
    out = str(tmp_path / "a.mp4")
    assert tool(url="file:///etc/passwd", output_path=out).startswith("Error: This is not a link")
    assert "signs in nowhere" in tool(url="https://me:pw@example.com/a.mp4", output_path=out)
    assert tool(url="https://example.com/a.mp4", output_path=out, conform={"width": 5}).startswith("Error: conform")
    assert tool(url="https://example.com/a.mp4").startswith("Error: output_path is needed")


def test_a_local_address_is_refused_by_the_real_rule(tool, monkeypatch, tmp_path):
    monkeypatch.undo()
    _names_resolve_without_a_network(monkeypatch)
    monkeypatch.setattr(importer, "_resolve_path", same_path)
    monkeypatch.setattr(importer, "platform_endpoints", lambda: frozenset())
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(CLOSED))
    answer = asyncio.run(importer.handle_import_media(
        {"url": "http://127.0.0.1:9/a.mp4", "output_path": str(tmp_path / "a.mp4")}))
    assert answer.startswith("Error: The link was not opened: 127.0.0.1 is refused")
    assert "\"Local network\" on Video Tools' row in Admin, MCP Servers" in answer
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(OPEN))
    answer = asyncio.run(importer.handle_import_media(
        {"url": "http://169.254.169.254/latest/meta-data/a.mp4", "output_path": str(tmp_path / "a.mp4")}))
    assert "is refused: it is an address of this machine or of no machine" in answer


def test_one_import_at_a_time(tool, tmp_path):
    async def scenario():
        async with importer._lock:
            return await importer.handle_import_media(
                {"url": "https://example.com/a.mp4", "output_path": str(tmp_path / "a.mp4")})
    assert asyncio.run(scenario()) == f"Error: {importer.BUSY}"


def _fake_run(monkeypatch, results):
    """yt-dlp's runs replaced: each call takes the next result, a
    ``(code, stderr, files)`` or an exception."""
    calls = []
    feed = iter(results)

    async def run(copy, home, options, url, *, timeout, max_bytes=None, proxy=None):
        calls.append({"copy": copy, "options": options, "url": url, "timeout": timeout, "max_bytes": max_bytes,
                      "proxy": proxy,
                      "left": sorted(os.listdir(home))})
        result = next(feed)
        if isinstance(result, Exception):
            raise result
        code, stderr, files = result
        for name, data in files.items():
            with open(os.path.join(home, name), "wb") as fh:
                fh.write(data)
        return ytdlp.Result(code, "", stderr)

    async def usable():
        return ytdlp.Copy("2026.12.6")
    monkeypatch.setattr(ytdlp, "run", run)
    monkeypatch.setattr(ytdlp, "usable", usable)
    return calls


def test_a_post_runs_with_the_caps(tool, monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch, [(1, "ERROR: [generic] nothing here", {})])
    answer = tool(url="https://example.com/post/1", output_path=str(tmp_path / "a.mp4"))
    assert 30 * 60 - 5 < calls[0]["timeout"] <= 30 * 60 and calls[0]["max_bytes"] == 4 * 1000 ** 3
    assert calls[0]["options"] == importer.YTDLP_OPTIONS
    assert answer == ("Error: The site gave no media for this link. yt-dlp 2026.12.6 said: "
                      "[generic] nothing here")


def test_a_second_run_after_an_update_gets_what_is_left_of_the_time(tool, monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch, [(1, "ERROR: [x] broken", {}), (1, "ERROR: [x] still", {})])
    clock = iter([0.0, 0.0, 1500.0])
    monkeypatch.setattr(importer, "_now", lambda: next(clock, 1500.0))

    async def check(**kwargs):
        return "yt-dlp 2026.12.20 was installed in the state volume" if kwargs.get("forced") else ""
    monkeypatch.setattr(ytdlp_update, "check", check)
    tool(url="https://example.com/post/1", output_path=str(tmp_path / "a.mp4"))
    assert [c["timeout"] for c in calls] == [30 * 60, 30 * 60 - 1500]


def test_a_post_past_the_size_or_the_time_says_which(tool, monkeypatch, tmp_path):
    out = str(tmp_path / "a.mp4")
    _fake_run(monkeypatch, [ytdlp.ChildStopped("size")])
    assert tool(url="https://example.com/post/1", output_path=out) == f"Error: {importer.TOO_BIG}"
    _fake_run(monkeypatch, [ytdlp.ChildStopped("time")])
    assert tool(url="https://example.com/post/1", output_path=out) == f"Error: {importer.TOO_SLOW}"
    _fake_run(monkeypatch, [ytdlp.ChildStopped("memory")])
    assert tool(url="https://example.com/post/1", output_path=out) == f"Error: {importer.TOO_HEAVY}"
    assert not os.path.exists(out)


def test_a_live_stream_or_a_long_post_is_refused_in_plain_words(tool, monkeypatch, tmp_path):
    _fake_run(monkeypatch, [(0, "[download] x does not pass filter (!is_live & duration<=?7200), skipping ..", {})])
    assert tool(url="https://example.com/live", output_path=str(tmp_path / "a.mp4")) == (
        f"Error: {importer.LIVE_OR_LONG}")
    _fake_run(monkeypatch, [(0, "[download] File is larger than max-filesize (5 bytes > 4 bytes). Aborting.", {})])
    assert tool(url="https://example.com/big", output_path=str(tmp_path / "a.mp4")) == f"Error: {importer.TOO_BIG}"


def test_a_post_that_asks_to_sign_in_says_the_tool_does_not(tool, monkeypatch, tmp_path):
    _fake_run(monkeypatch, [(1, "ERROR: [youtube] abc: Sign in to confirm you're not a bot.", {})])
    answer = tool(url="https://example.com/post/1", output_path=str(tmp_path / "a.mp4"))
    assert answer.startswith(f"Error: {importer.SIGN_IN} The site said: [youtube] abc: Sign in")


def test_a_failed_read_asks_for_a_newer_ytdlp_at_once_and_runs_again(tool, monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch, [
        (1, "ERROR: [instagram] Unable to extract data", {"leftover.part": b"x", "media.info.json": b"{}"}),
        (1, "ERROR: [instagram] still nothing", {}),
    ])
    asked = []

    async def check(**kwargs):
        asked.append(kwargs)
        return "yt-dlp 2026.12.20 was installed in the state volume" if kwargs.get("forced") else ""
    monkeypatch.setattr(ytdlp_update, "check", check)
    answer = tool(url="https://example.com/post/1", output_path=str(tmp_path / "a.mp4"))
    assert asked == [{}, {"forced": True}], "the daily look first, then the forced one after the failure"
    assert len(calls) == 2 and calls[1]["left"] == ["bin"], "the second run starts in an empty folder"
    assert "still nothing" in answer


def test_no_newer_ytdlp_means_no_second_run(tool, monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch, [(1, "ERROR: [instagram] Unable to extract data", {})])

    async def check(**kwargs):
        return "yt-dlp is up to date: PyPI has no newer release that is two days old"
    monkeypatch.setattr(ytdlp_update, "check", check)
    tool(url="https://example.com/post/1", output_path=str(tmp_path / "a.mp4"))
    assert len(calls) == 1


# --- real media: a loopback site, the tool's own ffmpeg -----------------------------


class _Media(http.server.BaseHTTPRequestHandler):
    files: dict = {}
    hits: list = []

    def log_message(self, *args):
        pass

    def _answer(self):
        type(self).hits.append(self.path)
        entry = type(self).files.get(self.path.split("?")[0])
        if entry is None:
            self.send_error(404)
            return
        kind, body = entry
        if kind == "redirect":
            self.send_response(302)
            self.send_header("Location", body)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    do_GET = do_HEAD = _answer


@pytest.fixture
def site():
    _Media.files, _Media.hits = {}, []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Media)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    """A 2 s clip with sound at a changing frame rate's stand-in (24 fps),
    its video alone and its sound alone."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not available")
    folder = tmp_path_factory.mktemp("clips")
    full = folder / "full.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(full))
    video, audio, ts = folder / "video.mp4", folder / "audio.m4a", folder / "secret.ts"
    _ff("-i", str(full), "-an", "-c", "copy", str(video))
    _ff("-i", str(full), "-vn", "-c", "copy", str(audio))
    _ff("-i", str(full), "-c", "copy", "-f", "mpegts", str(ts))
    return {"full": full.read_bytes(), "video": video.read_bytes(), "audio": audio.read_bytes(),
            "secret_ts": ts, "secret_mp4": full}


@needs_ffmpeg
def test_a_direct_link_lands_in_the_workspace(tool, site, clips, tmp_path):
    _Media.files["/clip.mp4"] = ("video/mp4", clips["full"])
    out = tmp_path / "in" / "clip.mp4"
    answer = tool(url=f"{site}/clip.mp4", output_path=str(out))
    assert answer.splitlines()[0].startswith("imported: ") and "640x360 h264 @ 24 fps" in answer
    assert f"source: {site}/clip.mp4" in answer and answer.splitlines()[-1] == importer.RIGHTS
    info = _probe(out)
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
    assert not [p for p in os.listdir(tmp_path / "in") if p != "clip.mp4"], "no temp left beside it"


@needs_ffmpeg
def test_a_webm_link_lands_as_webm(tool, site, tmp_path):
    """VP8 and Vorbis (a Wikimedia Commons clip) land as WebM: Matroska holds
    the same streams, and no browser plays it."""
    webm = tmp_path / "talk-src.webm"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=1", "-c:v", "libvpx", "-b:v", "300k", "-c:a", "libvorbis", "-shortest",
        str(webm))
    _Media.files["/talk.webm"] = ("video/webm", webm.read_bytes())
    out = tmp_path / "in" / "talk.webm"
    answer = tool(url=f"{site}/talk.webm", output_path=str(out))
    assert answer.splitlines()[0].startswith("imported: ") and "note: the file's extension" not in answer
    info = _probe(out)
    assert "webm" in info["format"]["format_name"]
    assert sorted(s["codec_name"] for s in info["streams"]) == ["vorbis", "vp8"]
    assert os.listdir(tmp_path / "in") == ["talk.webm"]


@needs_ffmpeg
def test_a_redirect_to_a_refused_address_is_not_followed(tool, site, clips, tmp_path, monkeypatch):
    _Media.files["/clip.mp4"] = ("redirect", "http://127.0.0.2:9/secret.mp4")
    monkeypatch.setattr(netguard, "policy_for", lambda exit_, platform=frozenset(): (
        lambda address, port: "" if address == "127.0.0.1" else "refused by the test's rule"))
    answer = tool(url=f"{site}/clip.mp4", output_path=str(tmp_path / "clip.mp4"))
    assert answer.startswith("Error: The link could not be read") and "refused by the test's rule" in answer
    assert not (tmp_path / "clip.mp4").exists()


@needs_ffmpeg
def test_a_web_page_or_an_error_is_no_media(tool, site, tmp_path):
    _Media.files["/page.mp4"] = ("text/html; charset=utf-8", b"<html>sign in</html>")
    out = str(tmp_path / "x.mp4")
    assert tool(url=f"{site}/page.mp4", output_path=out).startswith("Error: The link gave a web page")
    assert tool(url=f"{site}/gone.mp4", output_path=out) == "Error: The link answered 404, not a file."
    _Media.files["/noise.mp4"] = ("video/mp4", b"this is not a video at all" * 100)
    assert tool(url=f"{site}/noise.mp4", output_path=out) == (
        "Error: The link gave a file the tool does not read as video or sound.")
    assert not os.path.exists(out)


@needs_ffmpeg
def test_a_direct_download_past_the_size_stops(tool, site, clips, tmp_path, monkeypatch):
    _Media.files["/clip.mp4"] = ("video/mp4", clips["full"])
    monkeypatch.setattr(importer, "MAX_BYTES", 1000)
    assert tool(url=f"{site}/clip.mp4", output_path=str(tmp_path / "c.mp4")) == f"Error: {importer.TOO_BIG}"
    assert not (tmp_path / "c.mp4").exists()


def _hls(secret) -> bytes:
    return ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:3\n#EXT-X-MEDIA-SEQUENCE:0\n"
            f"#EXTINF:2.0,\n{secret}\n#EXT-X-ENDLIST\n").encode()


def _dash(secret) -> bytes:
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT2S" '
            'minBufferTime="PT1S" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period>'
            '<AdaptationSet mimeType="video/mp4" contentType="video">'
            '<Representation id="v" bandwidth="100000" width="640" height="360" codecs="avc1.42c00d">'
            f'<BaseURL>{secret}</BaseURL></Representation></AdaptationSet></Period></MPD>\n').encode()


@needs_ffmpeg
@pytest.mark.parametrize(("make", "secret"), [(_dash, "secret_mp4"), (_hls, "secret_ts")])
def test_a_list_served_as_a_video_reads_no_other_file(tool, site, clips, tmp_path, make, secret):
    """A site serves a manifest under a video's name. Read without the
    guard, ffmpeg opens the file the manifest names (another agent's media,
    by its path) and copies it into the import: a DASH manifest does it on
    ffmpeg 7. Under the guard the manifest is no media at all."""
    _Media.files["/clip.mp4"] = ("video/mp4", make(clips[secret]))
    out = tmp_path / "stolen.mp4"
    answer = tool(url=f"{site}/clip.mp4", output_path=str(out))
    assert answer == "Error: The link gave a file the tool does not read as video or sound."
    assert not out.exists() and not out.with_suffix(".mkv").exists()


@needs_ffmpeg
@pytest.mark.parametrize(("make", "secret"), [(_dash, "secret_mp4"), (_hls, "secret_ts")])
def test_a_list_among_the_parts_ytdlp_leaves_reads_no_other_file(tool, clips, monkeypatch, tmp_path, make, secret):
    _fake_run(monkeypatch, [(0, "", {"media.f1.mp4": make(clips[secret]), "media.f2.m4a": clips["audio"]})])
    out = tmp_path / "stolen.mp4"
    answer = tool(url="https://video.example/w/1", output_path=str(out))
    assert answer == "Error: The link gave a file the tool does not read as video or sound."
    assert not out.exists() and not out.with_suffix(".mkv").exists() and not out.with_suffix(".m4a").exists()


@needs_ffmpeg
def test_the_parts_ytdlp_leaves_become_one_file(tool, clips, monkeypatch, tmp_path):
    info = (b'{"webpage_url": "https://video.example/w/1", "extractor_key": "Example", "title": "Two parts",'
            b' "uploader": "someone", "license": null}')
    _fake_run(monkeypatch, [(0, "", {"media.f399.mp4": clips["video"], "media.f140.m4a": clips["audio"],
                                     "media.info.json": info})])
    out = tmp_path / "merged.mp4"
    answer = tool(url="https://video.example/w/1", output_path=str(out))
    assert "site: Example" in answer and "author: someone" in answer and "license: the site names none" in answer
    assert "read with: yt-dlp 2026.12.6 (the image's copy)" in answer
    streams = {s["codec_type"]: s for s in _probe(out)["streams"]}
    assert streams["video"]["codec_name"] == "h264" and streams["audio"]["codec_name"] == "aac"


@needs_ffmpeg
def test_the_extension_follows_the_media(tool, site, clips, tmp_path):
    _Media.files["/sound.m4a"] = ("audio/mp4", clips["audio"])
    answer = tool(url=f"{site}/sound.m4a", output_path=str(tmp_path / "sound.mp4"))
    assert "note: the file's extension is .m4a, what the media is" in answer
    assert (tmp_path / "sound.m4a").exists() and not (tmp_path / "sound.mp4").exists()


@needs_ffmpeg
def test_conform_makes_a_constant_rate_intermediate_inside_the_projects_size(tool, site, clips, tmp_path):
    _Media.files["/clip.mp4"] = ("video/mp4", clips["full"])
    out = tmp_path / "conformed.mp4"
    answer = tool(url=f"{site}/clip.mp4", output_path=str(out), conform={"width": 320, "height": 320, "fps": 30})
    assert "conform: constant frame rate, inside 320x320, H.264 CRF 16, AAC 48 kHz" in answer
    streams = {s["codec_type"]: s for s in _probe(out)["streams"]}
    assert (streams["video"]["width"], streams["video"]["height"]) == (320, 180), "fitted inside, not cropped"
    assert streams["video"]["avg_frame_rate"] == "30/1" and streams["video"]["profile"] == "High"
    assert streams["audio"]["sample_rate"] == "48000"


@needs_ffmpeg
def test_conform_never_enlarges(tool, site, clips, tmp_path):
    _Media.files["/clip.mp4"] = ("video/mp4", clips["full"])
    out = tmp_path / "same.mp4"
    tool(url=f"{site}/clip.mp4", output_path=str(out), conform={"width": 1920, "height": 1080})
    video = next(s for s in _probe(out)["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (640, 360)


@needs_ffmpeg
def test_a_conform_takes_one_memory_claim_and_the_download_none(tool, site, clips, tmp_path, monkeypatch):
    import fftools
    _Media.files["/clip.mp4"] = ("video/mp4", clips["full"])
    held = []
    real = fftools._gate.acquire

    async def counting(claim):
        held.append(fftools._gate.held)
        await real(claim)
    monkeypatch.setattr(fftools._gate, "acquire", counting)
    tool(url=f"{site}/clip.mp4", output_path=str(tmp_path / "a.mp4"))
    assert held == [], "a plain import claims nothing"
    tool(url=f"{site}/clip.mp4", output_path=str(tmp_path / "b.mp4"), conform=True)
    assert held == [0], "the conform claims once, holding nothing when it asks"


@needs_ffmpeg
def test_a_video_behind_a_pictures_name_is_a_video(tool, site, clips, tmp_path):
    """A direct link named cat.gif that serves an mp4 lands as what it is."""
    _Media.files["/cat.gif"] = ("image/gif", clips["full"])
    answer = tool(url=f"{site}/cat.gif", output_path=str(tmp_path / "in" / "cat.gif"))
    assert answer.startswith("imported: ") and "a picture" not in answer, answer
    assert "note: the file's extension is .mp4, what the media is" in answer
    assert (tmp_path / "in" / "cat.mp4").exists() and not (tmp_path / "in" / "cat.gif").exists()


def test_a_picture_is_imported_as_it_is(tool, site, tmp_path):
    png = tmp_path / "src.png"
    _ff("-f", "lavfi", "-i", "testsrc2=size=64x64:rate=1:duration=1", "-frames:v", "1", str(png))
    _Media.files["/pic.png"] = ("image/png", png.read_bytes())
    out = tmp_path / "in" / "pic.png"
    answer = tool(url=f"{site}/pic.png", output_path=str(out), conform=True)
    assert "a picture" in answer and "conform: not applied, the media is a picture" in answer
    assert out.read_bytes() == png.read_bytes()
    _Media.files["/fake.png"] = ("image/png", b"not a picture")
    assert tool(url=f"{site}/fake.png", output_path=str(tmp_path / "f.png")) == (
        "Error: The link gave a file the tool does not read as a picture.")


@needs_ffmpeg
def test_media_longer_than_two_hours_is_refused(tool, site, clips, tmp_path, monkeypatch):
    _Media.files["/clip.mp4"] = ("video/mp4", clips["full"])
    monkeypatch.setattr(importer, "MAX_MEDIA_S", 1)
    assert tool(url=f"{site}/clip.mp4", output_path=str(tmp_path / "a.mp4")) == f"Error: {importer.TOO_LONG}"


@needs_ffmpeg
def test_the_real_ytdlp_child_reads_a_page_with_a_video(tool, site, clips, tmp_path):
    """The image's own yt-dlp, started as the tool starts it, reads a local
    page down to its video and the tool lands it."""
    if ytdlp.image_copy() is None:
        pytest.skip("yt-dlp is not installed")
    page = (b'<!doctype html><html><head><title>A local post</title></head><body>'
            b'<video src="/media/clip.mp4"></video></body></html>')
    _Media.files["/watch"] = ("text/html; charset=utf-8", page)
    _Media.files["/media/clip.mp4"] = ("video/mp4", clips["full"])
    out = tmp_path / "post.mp4"
    answer = tool(url=f"{site}/watch", output_path=str(out))
    assert answer.splitlines()[0].startswith("imported: "), answer
    assert "title: A local post" in answer and "license: the site names none" in answer
    assert f"read with: yt-dlp {ytdlp.image_copy().version} (the image's copy)" in answer
    assert {s["codec_type"] for s in _probe(out)["streams"]} == {"video", "audio"}
    assert "/media/clip.mp4" in _Media.hits


# --- yt-dlp's own hops through the import's proxy -------------------------------------


class _Seen(http.server.BaseHTTPRequestHandler):
    """A second server a hop must never reach: it counts what reaches it."""
    hits: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        type(self).hits.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", "4")
        self.end_headers()
        self.wfile.write(b"\x00\x00\x00\x00")


@pytest.fixture
def forbidden():
    _Seen.hits = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Seen)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@needs_ffmpeg
def test_a_hop_ytdlp_is_sent_to_is_judged_by_the_imports_rule(tool, site, forbidden, clips, tmp_path, monkeypatch):
    """A post's page redirects yt-dlp to an address the import's rule refuses
    (here, another port of the loopback). yt-dlp's hop goes through the
    tool's proxy, is refused, and nothing reaches it."""
    if ytdlp.image_copy() is None:
        pytest.skip("yt-dlp is not installed")
    monkeypatch.setattr(netguard, "policy_for", lambda exit_, platform=frozenset(): (
        lambda address, port: "it is an address of this machine" if port == forbidden else ""))
    page = (b'<!doctype html><html><head><title>A post</title></head><body>'
            b'<video src="/media/clip.mp4"></video></body></html>')
    _Media.files["/watch"] = ("text/html; charset=utf-8", page)
    _Media.files["/media/clip.mp4"] = ("redirect", f"http://127.0.0.1:{forbidden}/x.mp4")
    answer = tool(url=f"{site}/watch", output_path=str(tmp_path / "post.mp4"))
    assert _Seen.hits == [], "the refused address was never reached"
    assert answer.startswith("Error: The post sent yt-dlp to an address the tool does not reach: 127.0.0.1 is "
                             "refused: it is an address of this machine"), answer
    assert not (tmp_path / "post.mp4").exists()


def test_the_proxy_tunnels_an_allowed_host_and_refuses_the_rest(forbidden):
    """CONNECT to an allowed address is a tunnel of bytes; to a refused one
    a 403, and the address is never dialled. A plain request is sent on in
    origin form, its proxy headers gone, one request a connection."""
    from ingest import hop_proxy
    _Seen.hits = []
    seen_heads = []

    async def scenario():
        async def echo(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            seen_heads.append(head)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()
        target = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = target.sockets[0].getsockname()[1]

        def rule(address, p):
            return "" if p == port else "it is an address of this machine"
        async with hop_proxy.HopProxy(rule) as proxy:
            host, pport = proxy.url.rsplit(":", 1)[0][len("http://"):], int(proxy.url.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection(host, pport)
            writer.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
            writer.write(b"GET /tunnel HTTP/1.1\r\nHost: x\r\n\r\n")
            assert (await reader.read()).endswith(b"ok")
            writer.close()

            reader, writer = await asyncio.open_connection(host, pport)
            writer.write(f"CONNECT 127.0.0.1:{forbidden} HTTP/1.1\r\n\r\n".encode())
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 403")
            writer.close()

            reader, writer = await asyncio.open_connection(host, pport)
            writer.write(f"GET http://127.0.0.1:{port}/a/b?c=1 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                         "Proxy-Connection: keep-alive\r\nProxy-Authorization: Basic eA==\r\n"
                         "Connection: keep-alive\r\nUser-Agent: t\r\n\r\n".encode())
            assert (await reader.read()).endswith(b"ok")
            writer.close()

            reader, writer = await asyncio.open_connection(host, pport)
            writer.write(f"GET https://127.0.0.1:{port}/ HTTP/1.1\r\n\r\n".encode())
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 400")
            writer.close()
            refused = list(proxy.refused)
        target.close()
        return refused
    refused = asyncio.run(scenario())
    assert _Seen.hits == [] and len(refused) == 2 and "127.0.0.1 is refused" in refused[0]
    assert seen_heads[0].startswith(b"GET /tunnel HTTP/1.1")
    plain = seen_heads[1].decode()
    assert plain.startswith("GET /a/b?c=1 HTTP/1.1\r\n") and "User-Agent: t" in plain
    assert "Proxy-" not in plain and "keep-alive" not in plain and plain.endswith("Connection: close\r\n\r\n")


def test_every_post_run_goes_through_the_proxy(tool, monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch, [(1, "ERROR: [x] nothing", {})])
    tool(url="https://example.com/post/1", output_path=str(tmp_path / "a.mp4"))
    assert calls[0]["proxy"].startswith("http://127.0.0.1:")
    argv = ytdlp.argv(ytdlp.Copy("1"), str(tmp_path), [], "https://example.com/p", "http://127.0.0.1:9")
    assert argv[argv.index("--proxy") + 1] == "http://127.0.0.1:9" and argv.index("--proxy") < argv.index("--")


@pytest.mark.skipif(os.environ.get("VT_NETWORK_TESTS") != "1", reason="set VT_NETWORK_TESTS=1 to import from a real site")
@needs_ffmpeg
def test_a_real_public_clip_still_imports(tmp_path, monkeypatch):
    """One real clip with a free license through the real rule of a closed
    exit: the Sintel trailer (Blender Foundation, CC BY 3.0, 52 s, 4.4 MB),
    on Blender's own server since 2010. A release learns here that the
    import stopped working against a real host."""
    monkeypatch.setattr(importer, "_resolve_path", same_path)
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(CLOSED))
    out = tmp_path / "sintel.mp4"
    answer = asyncio.run(importer.handle_import_media({
        "url": "https://download.blender.org/durian/trailer/sintel_trailer-480p.mp4", "output_path": str(out)}))
    assert answer.startswith("imported: "), answer
    assert "source: https://download.blender.org/durian/trailer/sintel_trailer-480p.mp4" in answer
    assert 50 < float(_probe(out)["format"]["duration"]) < 54


@pytest.mark.skipif(os.environ.get("VT_NETWORK_TESTS") != "1", reason="set VT_NETWORK_TESTS=1 to import from a real site")
@needs_ffmpeg
def test_a_real_public_post_still_imports(tmp_path, monkeypatch):
    """One real post through the real child, the real rule of a closed exit
    and the tool's proxy: a release learns here that a site moved, which the
    direct link above cannot tell. The post is YouTube's first video, 19
    seconds long."""
    if ytdlp.image_copy() is None:
        pytest.skip("yt-dlp is not installed")
    monkeypatch.setattr(importer, "_resolve_path", same_path)
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(CLOSED))

    async def no_check(**kwargs):
        return ""
    monkeypatch.setattr(ytdlp_update, "check", no_check)
    out = tmp_path / "zoo.mp4"
    answer = asyncio.run(importer.handle_import_media({"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                                                       "output_path": str(out)}))
    assert answer.startswith("imported: "), answer
    assert "site: Youtube" in answer and "license: " in answer
    assert 18 < float(_probe(next(tmp_path.glob("zoo.*")))["format"]["duration"]) < 21



def _lan_address() -> str | None:
    """This machine's own address on its network, or None (no packet is sent)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return None if address.startswith("127.") else address


@needs_ffmpeg
def test_an_open_exit_lets_no_hop_reach_this_machine(tool, clips, forbidden, tmp_path, monkeypatch):
    """Under the import's real rule of an open exit, a page on the LAN
    redirects yt-dlp to this machine's loopback. The hop is refused at the
    proxy, and the loopback server never sees it."""
    if ytdlp.image_copy() is None:
        pytest.skip("yt-dlp is not installed")
    lan = _lan_address()
    if lan is None:
        pytest.skip("this machine has no address on a network")
    monkeypatch.setattr(netguard, "policy_for", REAL_POLICY_FOR)
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(OPEN))
    _Media.files, _Media.hits = {}, []
    server = http.server.ThreadingHTTPServer((lan, 0), _Media)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        page = b'<!doctype html><html><body><video src="/media/clip.mp4"></video></body></html>'
        _Media.files["/watch"] = ("text/html; charset=utf-8", page)
        _Media.files["/media/clip.mp4"] = ("redirect", f"http://127.0.0.1:{forbidden}/x.mp4")
        answer = tool(url=f"http://{lan}:{server.server_address[1]}/watch", output_path=str(tmp_path / "p.mp4"))
    finally:
        server.shutdown()
        server.server_close()
    assert _Seen.hits == [], "the loopback was never reached"
    assert "/watch" in _Media.hits, "the LAN page itself was read: the exit is open"
    assert "an address the tool does not reach: 127.0.0.1 is refused" in answer, answer


def _through(proxy_url: str, request: bytes) -> bytes:
    async def go():
        host, port = proxy_url[len("http://"):].rsplit(":", 1)
        reader, writer = await asyncio.open_connection(host, int(port))
        writer.write(request)
        head = await reader.readuntil(b"\r\n\r\n")
        writer.close()
        return head
    return asyncio.run(go())


@pytest.mark.parametrize("state", [CLOSED, OPEN])
def test_the_metadata_address_and_this_machine_are_refused_in_both_states(state, monkeypatch):
    from ingest import hop_proxy
    dialled = []

    async def no_dial(address, port):
        dialled.append((address, port))
        raise OSError("not in a test")
    monkeypatch.setattr(hop_proxy, "_open", no_dial)
    policy = REAL_POLICY_FOR(Exit(state), frozenset({("172.18.0.2", 8400)}))

    async def scenario():
        async with hop_proxy.HopProxy(policy) as proxy:
            heads = []
            for target in ("169.254.169.254:80", "127.0.0.1:8933", "172.18.0.2:8400"):
                host, port = proxy.url[len("http://"):].rsplit(":", 1)
                reader, writer = await asyncio.open_connection(host, int(port))
                writer.write(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                heads.append(await reader.readuntil(b"\r\n\r\n"))
                writer.close()
            return heads, list(proxy.refused)
    heads, refused = asyncio.run(scenario())
    assert all(h.startswith(b"HTTP/1.1 403") for h in heads) and dialled == []
    assert "it is the platform's own address" in refused[2]


def test_a_public_hop_is_dialled_at_its_checked_address(monkeypatch):
    """A name that resolves to a public address passes the closed exit's
    rule, and that checked address is the one dialled, whatever the name
    answers later."""
    from ingest import hop_proxy
    _names_resolve_without_a_network(monkeypatch)
    dialled = []

    async def scenario():
        async def answer(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()
        target = await asyncio.start_server(answer, "127.0.0.1", 0)
        port = target.sockets[0].getsockname()[1]

        async def to_the_stand_in(address, p):
            dialled.append((address, p))
            return await asyncio.open_connection("127.0.0.1", port)
        monkeypatch.setattr(hop_proxy, "_open", to_the_stand_in)
        async with hop_proxy.HopProxy(REAL_POLICY_FOR(Exit(CLOSED))) as proxy:
            host, pport = proxy.url[len("http://"):].rsplit(":", 1)
            reader, writer = await asyncio.open_connection(host, int(pport))
            writer.write(b"GET http://media.example.org/clip.mp4 HTTP/1.1\r\nHost: media.example.org\r\n\r\n")
            body = await reader.read()
            writer.close()
        target.close()
        return body
    body = asyncio.run(scenario())
    assert body.endswith(b"ok") and dialled == [("93.184.216.34", 80)]
