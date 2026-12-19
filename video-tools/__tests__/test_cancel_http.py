"""Every step of a call stops when its caller hangs up.

The entry's real server runs on a free port. Each test makes one call over
HTTP, waits until the step under test runs, and closes the connection. Within
2 s no ffmpeg is left, the hidden file is gone, the scratch folder is
removed, and the memory gate is free, so the next render starts at once. A
background render is not the call's own: closing its call does not stop it.
The tool keeps its scratch in a temp folder of this module's own, and only
that folder is read: another run's renders in the shared one are not
leftovers of these calls.

The step is told apart by a stand-in for ffmpeg: it writes the step's name to
a log and, for the step under test only, waits before it becomes the real
ffmpeg. It stays one process all along, so the kill a cancel sends ends it.
"""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from conftest import HAVE_FFMPEG, same_path

import composition as comp_mod
import fftools

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")

STEPS = {
    # The first match wins: the args a stand-in sees, the step they are.
    "join": ("-f concat",),
    "delivered": ("audio.m4a -vn", "audio.m4a -af"),
    "loudness": ("graph_loudnorm",),
    "audio": ("graph_audio",),
    "window": ("graph_seg",),
    "stab": ("vidstabdetect",),
    "slowmo": ("minterpolate",),
    "match": ("bgr24",),
}

STAND_IN = '''#!{python}
import os, sys, time
args = sys.argv[1:]
text = " ".join(args)
kind = next((k for k, marks in {steps!r}.items() if any(m in text for m in marks)), "other")
with open({log!r}, "a") as f:
    f.write(kind + "\\n")
if kind == os.environ.get("VT_SLOW_STEP"):
    time.sleep(60)
os.execv({ffmpeg!r}, [{ffmpeg!r}, *args])
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _processes() -> dict[int, tuple[int, str]]:
    """Every live process: its parent and its command line."""
    found = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            state, ppid = (entry / "stat").read_text().rsplit(")", 1)[1].split()[:2]
            if state != "Z":
                found[int(entry.name)] = (int(ppid), (entry / "cmdline").read_bytes()
                                          .replace(b"\0", b" ").decode())
        except (OSError, IndexError, ValueError):
            continue
    return found


def _descendants() -> dict[int, str]:
    """The live processes this one started, and theirs, by command line."""
    procs = _processes()
    tree, todo = {}, [os.getpid()]
    while todo:
        parent = todo.pop()
        for pid, (ppid, cmd) in procs.items():
            if ppid == parent and pid not in tree:
                tree[pid] = cmd
                todo.append(pid)
    return tree


def _children() -> list[str]:
    return list(_descendants().values())


def _alive(pids) -> list[str]:
    """Which of ``pids`` still live, wherever they went (an orphan leaves
    this process's tree)."""
    procs = _processes()
    return [procs[pid][1] for pid in pids if pid in procs]


@pytest.fixture(scope="module")
def tool(tmp_path_factory):
    """The real server on a free port, in a thread of its own, with the
    stand-in for ffmpeg and paths judged as given."""
    import jobs
    import motion
    import project
    import quickops
    import server
    import uvicorn

    # The stand-in is the test's own program, outside the mount the tool
    # writes in: a file of the mount never reaches a run as its program.
    outside = tmp_path_factory.mktemp("cancel")
    work = outside / "mount"
    work.mkdir()
    temp = outside / "tmp"
    temp.mkdir()
    log = outside / "steps.log"
    stand_in = outside / "ffmpeg"
    stand_in.write_text(STAND_IN.format(python=sys.executable, steps=STEPS, log=str(log),
                                        ffmpeg=fftools.FFMPEG))
    stand_in.chmod(0o755)
    src = work / "base.mp4"
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=30:duration=20", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=20", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)],
                   check=True, timeout=120)
    # Long enough that edit_video's frame loops still run when the caller hangs up.
    long = outside / "long.mp4"
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=1280x720:rate=30:duration=60", "-c:v", "libx264", "-preset",
                    "ultrafast", "-pix_fmt", "yuv420p", str(long)], check=True, timeout=300)
    patch = pytest.MonkeyPatch()
    for module in (project, quickops, jobs, motion):
        patch.setattr(module, "_resolve_path", same_path)
    patch.setattr(fftools, "FFMPEG", str(stand_in))
    patch.setenv("VIDEOTOOLS_WRITE_ROOT", str(work))
    patch.setattr(tempfile, "tempdir", str(temp))
    patch.setenv("TMPDIR", str(temp))
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(server.make_app(), host="127.0.0.1", port=port,
                                        log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.05)
    yield {"url": f"http://127.0.0.1:{port}/mcp/", "log": log, "work": work, "src": src, "long": long,
           "temp": temp}
    srv.should_exit = True
    thread.join(10)
    patch.undo()


def _fresh(tool, name: str, source: str = "src") -> str:
    """A copy of a source of its own: a pre-pass's cache never answers for it."""
    path = tool["work"] / name
    shutil.copy(tool[source], path)
    return str(path)


def _cpu() -> float:
    times = os.times()
    return times.user + times.system


def _composition(tool, tag: str) -> Path:
    """Every step a render has: a stabilized clip, a flow slow motion, a
    colour match, loudness, and windows split at its cuts."""
    a, b, c = (_fresh(tool, f"{tag}-{n}.mp4") for n in "abc")
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [
        {"src": a, "in": 0, "out": 2, "stabilize": {"strength": "low"}},
        {"src": b, "in": 0, "out": 1, "speed": 0.5, "interpolate": "flow"},
        {"src": c, "in": 2, "out": 4, "color": {"match": {"ref": f"{a}@0.5"}}},
    ]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": True}
    path = tool["work"] / f"{tag}.vproj.json"
    comp_mod.save_composition(str(path), comp)
    return path


def _call(name: str, arguments: dict, rid: int = 1) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}}).encode()


HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


async def _hang_up_at(tool, step: str, name: str, arguments: dict) -> dict[int, str]:
    """Call ``name``, wait until ``step`` runs, then close the connection.
    Returns the processes the call had running at the close."""
    import httpx
    tool["log"].write_text("")
    os.environ["VT_SLOW_STEP"] = step
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await client.send(client.build_request("POST", tool["url"], headers=HEADERS,
                                                          content=_call(name, arguments)),
                                     stream=True)
            for _ in range(600):
                if step in tool["log"].read_text().split():
                    break
                await asyncio.sleep(0.05)
            else:
                await resp.aclose()
                pytest.fail(f"{step} never ran: {tool['log'].read_text().split()}")
            running = _descendants()
            await resp.aclose()
            return running
    finally:
        os.environ.pop("VT_SLOW_STEP", None)


def _settled(temp: Path, out: Path, scratch_before: set) -> tuple[list, list, list, int]:
    scratch = sorted(set(temp.glob("vt-render-*")) - scratch_before)
    partials = sorted(out.parent.glob(f".{out.name}.*.partial"))
    return _children(), partials, scratch, fftools._gate.held


def _assert_all_stopped(temp: Path, out: Path, scratch_before: set, running: dict[int, str]) -> None:
    assert running, "nothing ran when the caller hung up"
    deadline = time.monotonic() + 2.0
    while True:
        children, partials, scratch, held = _settled(temp, out, scratch_before)
        children += _alive(running)
        if not (children or partials or scratch or held) or time.monotonic() > deadline:
            break
        time.sleep(0.05)
    assert not children, children
    assert not partials, partials
    assert not scratch, scratch
    assert held == 0
    assert not out.exists()


RENDER_STEPS = ["stab", "slowmo", "match", "loudness", "audio", "window", "join", "delivered"]


@pytest.mark.parametrize("step", RENDER_STEPS)
def test_a_render_stops_at_each_step_when_its_caller_hangs_up(tool, monkeypatch, step):
    path = _composition(tool, f"render-{step}")
    out = tool["work"] / f"out-{step}.mp4"
    before = set(tool["temp"].glob("vt-render-*"))
    # A small budget: the render splits into windows at its cuts, and joins them.
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", "1")
    running = asyncio.run(_hang_up_at(tool, step, "render_composition",
                                      {"path": str(path), "mode": "final", "output_path": str(out)}))
    _assert_all_stopped(tool["temp"], out, before, running)


def test_a_render_waiting_at_the_gate_leaves_it_when_its_caller_hangs_up(tool):
    """The gate is full: the render waits its turn, its caller hangs up, and
    it leaves the line without a trace."""
    path = _composition(tool, "queued")
    out = tool["work"] / "out-queued.mp4"
    before = set(tool["temp"].glob("vt-render-*"))
    gate = fftools._gate
    held, claimed = gate.held, gate.claimed
    gate.held, gate.claimed = fftools.MAX_RENDERS, fftools.render_budget_bytes()
    try:
        asyncio.run(_hang_up_waiting(tool, path, out))
        assert not gate.line
    finally:
        gate.held, gate.claimed = held, claimed
    assert not _children() and not out.exists()
    assert not set(tool["temp"].glob("vt-render-*")) - before


async def _hang_up_waiting(tool, path: Path, out: Path) -> None:
    import httpx
    async with httpx.AsyncClient(timeout=None) as client:
        resp = await client.send(client.build_request(
            "POST", tool["url"], headers=HEADERS,
            content=_call("render_composition", {"path": str(path), "mode": "final",
                                                 "output_path": str(out)})), stream=True)
        for _ in range(600):
            if fftools._gate.line:
                break
            await asyncio.sleep(0.05)
        assert fftools._gate.line, "the render never queued at the gate"
        await resp.aclose()
    for _ in range(40):
        if not fftools._gate.line:
            return
        await asyncio.sleep(0.05)


@pytest.mark.parametrize(("op", "extra"), [
    ("blur_faces", {}),
    ("smart_reframe", {"aspect": "9:16"}),
    ("blur_region", {"box": [40, 40, 80, 60]}),
])
def test_edit_videos_opencv_passes_stop_when_the_caller_hangs_up(tool, op, extra):
    """The frame loops run in threads: a cancel sets their stop, and the call
    waits for them to see it. The process works while the pass runs and
    stops working once its caller hung up."""
    import httpx
    src = _fresh(tool, f"edit-{op}.mp4", "long")
    out = tool["work"] / f"edit-{op}-out.mp4"

    async def main() -> float:
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await client.send(client.build_request(
                "POST", tool["url"], headers=HEADERS,
                content=_call("edit_video", {"path": src, "output_path": str(out),
                                             "operations": [{"op": op, **extra}]})), stream=True)
            await asyncio.sleep(1.5)
            before = _cpu()
            await asyncio.sleep(0.5)
            busy = _cpu() - before
            await resp.aclose()
            return busy
    busy = asyncio.run(main())
    time.sleep(2.0)
    before = _cpu()
    time.sleep(1.0)
    idle = _cpu() - before
    assert busy > 0.2, f"the pass was not working when its caller hung up ({busy:.2f} s of CPU)"
    assert idle < 0.15, f"the pass kept working after its caller hung up ({idle:.2f} s of CPU)"
    assert not _children()
    assert not out.exists()


def test_a_background_render_is_not_stopped_by_its_call_ending(tool, monkeypatch):
    import jobs
    path = _composition(tool, "background")
    out = tool["work"] / "out-background.mp4"
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", "100000")

    async def main():
        import httpx
        async with httpx.AsyncClient(timeout=None) as client:
            answer = await client.post(tool["url"], headers=HEADERS, content=_call(
                "render_composition", {"path": str(path), "mode": "preview",
                                       "output_path": str(out), "background": True}))
        data = [line[5:].strip() for line in answer.text.splitlines() if line.startswith("data:")]
        return json.loads(json.loads(data[-1])["result"]["content"][0]["text"])
    started = asyncio.run(main())
    job_id = started["job_id"]
    # The job keeps the time its start answered, for a report that ends early.
    assert started["expected_s"] and jobs._jobs[job_id].expected_s == started["expected_s"]
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and jobs._jobs[job_id].state in ("waiting", "running"):
        time.sleep(0.2)
    assert jobs._jobs[job_id].state == "done", jobs._jobs[job_id].error
    assert out.exists()


def test_a_motion_clip_stops_when_its_caller_hangs_up(tool):
    """A capture's browser and its encode end with the call, on every
    capture path."""
    import httpx
    out = tool["work"] / "motion.mp4"
    page = ("<html><body style='margin:0;background:#123'><div id=b style='width:200px;height:200px;"
            "background:#f80;animation:m 2s linear infinite'></div><style>@keyframes m{to{"
            "transform:translateX(600px) rotate(360deg)}}</style></body></html>")

    async def main():
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await client.send(client.build_request(
                "POST", tool["url"], headers=HEADERS,
                content=_call("render_motion_clip", {"html": page, "width": 1280, "height": 720,
                                                     "duration": 60, "output_path": str(out)})),
                stream=True)
            await asyncio.sleep(3.0)
            running = _descendants()
            await resp.aclose()
            return running
    running = asyncio.run(main())
    assert any("chrom" in c for c in running.values()), f"no capture ran: {running}"
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _alive(running):
        time.sleep(0.05)
    assert not _alive(running)
    assert not list(out.parent.glob(f".{out.name}.*.partial")) and not out.exists()


# A page for each capture path: a frame drawn by the page's vtRender
# (the fast way when opaque, PNG screenshots when transparent), one the fast
# way cannot take (JPEG screenshots), and one drawn with WebGL on the
# software GPU.
_CONTRACT_PAGE = ("<html><body style='margin:0;background:#123'><canvas id=c width=1280 height=720></canvas><script>"
                  "const g = document.getElementById('c').getContext('2d');"
                  "window.vtRender = async (t) => { await Promise.resolve(); g.fillStyle = `hsl(${t * 90} 80% 50%)`;"
                  " g.fillRect(0, 0, 1280, 720); };</script></body></html>")
_WEBGL_PAGE = ("<html><head><meta name='vt-needs' content='webgl'></head><body style='margin:0'>"
               "<canvas id=c width=1280 height=720></canvas><script>"
               "const gl = document.getElementById('c').getContext('webgl2');"
               "window.vtRender = (t) => { gl.clearColor(t % 1, 0.5, 0.2, 1); gl.clear(gl.COLOR_BUFFER_BIT); };"
               "</script></body></html>")
_FRAMED_PAGE = _CONTRACT_PAGE.replace("<canvas", "<iframe hidden></iframe><canvas")


@pytest.mark.parametrize(("page", "transparent", "made"), [
    (_CONTRACT_PAGE, False, "frames/stream.h264"),
    (_CONTRACT_PAGE, True, "frames/f*.png"),
    (_FRAMED_PAGE, False, "frames/f*.jpg"),
    (_WEBGL_PAGE, False, "frames/*"),
], ids=["fast", "png", "jpeg", "webgl"])
def test_a_motion_clip_of_each_capture_path_leaves_nothing_when_its_caller_hangs_up(tool, page, transparent, made):
    """The browser, Playwright's driver, the frames' scratch folder and the
    memory the capture claimed all go with the call. The fast way is cut
    once its stream has reached the tool, the screenshot paths once their
    first frame is written."""
    import httpx
    out = tool["work"] / ("motion-path.webm" if transparent else "motion-path.mp4")
    temp = tool["temp"]
    before = set(temp.glob("vt-motion-*"))

    async def main():
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await client.send(client.build_request(
                "POST", tool["url"], headers=HEADERS,
                content=_call("render_motion_clip", {"html": page, "width": 1280, "height": 720,
                                                     "duration": 60, "transparent": transparent,
                                                     "output_path": str(out)})),
                stream=True)
            # The call is cut while it captures: what its path makes is
            # written. What it holds is read before the cut, which removes it.
            frames = 0
            for _ in range(1200):
                scratch = set(temp.glob("vt-motion-*")) - before
                frames = sum(len(list(folder.glob(made))) for folder in scratch)
                if frames:
                    break
                await asyncio.sleep(0.05)
            running, held = _descendants(), fftools._gate.held
            await resp.aclose()
            return running, held, len(scratch), frames
    running, held, folders, frames = asyncio.run(main())
    assert any("chrom" in c for c in running.values()), f"no capture ran: {running}"
    assert any("playwright" in c and "node" in c for c in running.values()), f"no driver ran: {running}"
    assert held == 1 and folders == 1 and frames >= 1
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and (_alive(running) or fftools._gate.held
                                           or set(temp.glob("vt-motion-*")) - before):
        time.sleep(0.05)
    assert not _alive(running)
    assert fftools._gate.held == 0 and not fftools._gate.line
    assert not set(temp.glob("vt-motion-*")) - before
    assert not list(out.parent.glob(f".{out.name}.*.partial")) and not out.exists()


def test_a_motion_clip_waiting_for_memory_leaves_the_line_when_its_caller_hangs_up(tool):
    """The gate is full: the clip waits with no browser started, its caller
    hangs up, and it leaves the line and its turn among the captures."""
    import httpx
    import motion
    out = tool["work"] / "motion-queued.mp4"
    gate = fftools._gate
    held, claimed = gate.held, gate.claimed
    gate.held, gate.claimed = fftools.MAX_RENDERS, fftools.render_budget_bytes()

    async def main():
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await client.send(client.build_request(
                "POST", tool["url"], headers=HEADERS,
                content=_call("render_motion_clip", {"html": _CONTRACT_PAGE, "width": 1280, "height": 720,
                                                     "duration": 60, "output_path": str(out)})),
                stream=True)
            for _ in range(600):
                if gate.line:
                    break
                await asyncio.sleep(0.05)
            assert gate.line, "the clip never queued at the gate"
            running = _descendants()
            await resp.aclose()
        for _ in range(40):
            if not gate.line and _turns_free(motion):
                break
            await asyncio.sleep(0.05)
        return running
    try:
        running = asyncio.run(main())
        assert not gate.line
    finally:
        gate.held, gate.claimed = held, claimed
    assert not any("chrom" in c for c in running.values()), running
    assert not out.exists()
    # Every turn among the server's captures is free: the next clip starts at once.
    assert _turns_free(motion)


def _turns_free(motion) -> bool:
    """Whether every capture turn of a loop that still runs is free. A loop
    an earlier test closed keeps what that test left in it."""
    return all(slot._value == motion._CAPTURES_AT_ONCE
               for loop, slot in list(motion._capture_slots.items()) if not loop.is_closed())


def test_a_waiting_render_sends_its_progress_by_step(tool, monkeypatch):
    """A call that asks for progress hears the render's steps: the percent,
    the step's name and the time left, on its own stream."""
    import httpx
    path = _composition(tool, "progress")
    out = tool["work"] / "out-progress.mp4"
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", "1")
    body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {
        "name": "render_composition", "_meta": {"progressToken": 77},
        "arguments": {"path": str(path), "mode": "preview", "output_path": str(out)}}}).encode()

    async def main() -> str:
        async with httpx.AsyncClient(timeout=None) as client:
            answer = await client.post(tool["url"], headers=HEADERS, content=body)
            return answer.text
    events = [json.loads(line[5:]) for line in asyncio.run(main()).splitlines()
              if line.startswith("data:")]
    notes = [e["params"] for e in events if e.get("method") == "notifications/progress"]
    assert notes and all(n["progressToken"] == 77 and n["total"] == 100.0 for n in notes)
    messages = " | ".join(n["message"] for n in notes)
    assert "audio, " in messages and "video, window " in messages and "left" in messages
    result = events[-1]["result"]
    assert "Rendered (preview)" in result["content"][0]["text"]
    # A waiting call hands its file to the platform: hidden beside its name.
    [entry] = result["_meta"]["otodock/outputs"]
    assert entry["path"] == out.name and (tool["work"] / entry["staged"]).is_file() and not out.exists()
