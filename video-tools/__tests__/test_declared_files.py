"""A waiting call of a job tool hands its files to the platform.

The manifest names the tools under ``server.jobs``: a call of one that waits
(no ``background``) may go on as a platform job past its session. These tests
run the server's own dispatch against a stand-in for the platform's hooks
that answers resolve-path for one agent and records every hook asked, with
the moment the call's work began. The rules: every file is judged before the
work and no hook is asked after it; each file the call makes is written under
the platform's temp name beside its place, kept there, and declared in the
answer's ``_meta`` (paths relative to the mount); no file-written hook; a
cancel or an error removes the hidden files (a failed render keeps its
report); a file on a computer is refused at once; a background render names
its own file and tells the platform.
"""

import asyncio
import json
import logging
import os
import subprocess
import textwrap
import types
from pathlib import Path

import httpx
import pytest
from mcp import types as mcp_types

from conftest import HAVE_FFMPEG, REAL_READ_BESIDE, REAL_WRITE_BESIDE
from test_motion_contract import needs_browser

import composition as comp_mod
import fftools
import jobs
import quickops
import renderer
import safe_fs
import server
import shared

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")

AGENT = "ag"
SESSION = "s1"
LATE = "a path was resolved after the call's work began"


class _Reply:
    def __init__(self, status: int, body: dict):
        self.status_code, self._body = status, body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _Platform:
    """The platform's hooks for one session of agent ``ag``: the sandbox
    forms and the agent's own form resolve into its folder, ``/computer/``
    into the session's copy of a computer's file. ``log`` holds each hook
    asked, and ``("work",)`` where the call's work began."""

    def __init__(self, root: Path):
        self.root = root
        self.log: list[tuple] = []

    def answer(self, path: str):
        for head, rel in (("/workspace/", f"{AGENT}/workspace/"), ("/knowledge/", f"{AGENT}/knowledge/"),
                          (f"{AGENT}/", f"{AGENT}/")):
            if path.startswith(head):
                return rel + path[len(head):], AGENT
        if path.startswith("/computer/"):
            return f"{shared.HOST_CACHE_SEGMENT}/{SESSION}/" + path[len("/computer/"):], shared.HOST_CACHE_SEGMENT
        if path and not path.startswith("/"):
            # A bare name is the workspace's, as the platform answers it.
            return f"{AGENT}/workspace/{path}", AGENT
        return None

    def client(self, *args, **kwargs):
        platform = self

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):
                hook = url.rsplit("/v1/hooks/", 1)[1]
                if hook == "resolve-path":
                    platform.log.append(("resolve", json["path"], json["writing"]))
                    found = platform.answer(json["path"])
                    if found is None:
                        return _Reply(403, {"detail": "denied"})
                    return _Reply(200, {"agents_relative": found[0], "agent": found[1]})
                platform.log.append((hook, json.get("path")))
                return _Reply(200, {"ok": True})
        return Client()

    def asked_after_work(self) -> list[tuple]:
        """The hooks asked once the work began. A call that never marked its
        work's start fails here: its rule was never in force."""
        assert ("work",) in self.log, "the call never began its work (shared.work_begins)"
        return self.log[self.log.index(("work",)) + 1:]

    def hooks(self, name: str) -> list[tuple]:
        return [entry for entry in self.log if entry[0] == name]


@pytest.fixture(autouse=True)
def _the_call_state_is_given_back():
    """A test that begins a call itself leaves no call behind: every later
    test of the process would run as a waiting call."""
    checked, handed = shared._checked_var.get(), shared._handed_var.get()
    yield
    shared._checked_var.set(checked)
    shared._handed_var.set(handed)


@pytest.fixture
def platform(monkeypatch, tmp_path):
    root = tmp_path / "agents"
    (root / AGENT / "workspace").mkdir(parents=True)
    (root / AGENT / "knowledge").mkdir()
    (root / shared.HOST_CACHE_SEGMENT / SESSION).mkdir(parents=True)
    fake = _Platform(root)
    monkeypatch.setattr(shared, "MOUNT_AGENTS_DIR", str(root))
    monkeypatch.setenv("VIDEOTOOLS_WRITE_ROOT", str(root))
    monkeypatch.setattr(shared, "PROXY_URL", "http://platform.test")
    monkeypatch.setattr(shared, "httpx", types.SimpleNamespace(
        AsyncClient=fake.client, Timeout=httpx.Timeout, HTTPError=httpx.HTTPError))
    real_begins = shared.work_begins

    def begins():
        if shared.handing() and ("work",) not in fake.log:
            fake.log.append(("work",))
        real_begins()
    monkeypatch.setattr(shared, "work_begins", begins)
    return fake


def _call(name: str, args: dict, *, then=None):
    """The server's dispatch of one call in the session, and ``then`` in the
    same loop (a background job runs in it)."""
    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        answer = await server.call_tool(name, args)
        return answer, (await then(answer) if then else None)
    return asyncio.run(main())[0]


def _clip(path: Path, seconds: float = 1.0, size: str = "320x180"):
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-pix_fmt", "yuv420p",
                    "-shortest", str(path)], check=True, timeout=120)


def _composition(platform: _Platform, name: str = "film", **clip) -> str:
    _clip(platform.root / AGENT / "workspace" / "a.mp4")
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 25})
    comp["tracks"][0]["clips"] = [{"src": "/workspace/a.mp4", "in": 0, "out": 1, **clip}]
    comp_mod.save_composition(str(platform.root / AGENT / "workspace" / f"{name}.vproj.json"), comp)
    return f"/workspace/{name}.vproj.json"


def _text(answer) -> str:
    content = answer.content if hasattr(answer, "content") else answer
    return "\n".join(c.text for c in content if getattr(c, "type", "") == "text")


def _outputs(answer) -> list[dict]:
    return ((answer.meta or {}).get(server.OUTPUTS_KEY)) or []


def _hidden(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.endswith(".partial"))


def _assert_declared(platform: _Platform, entry: dict, name: str) -> Path:
    """The declaration of ``name`` keeps the platform's shape rule: both in
    the call's agent, the temp in the file's folder under that file's temp
    name, a regular file there, and nothing yet at the name."""
    folder, _, file_name = entry["path"].rpartition("/")
    staged_folder, _, staged_name = entry["staged"].rpartition("/")
    assert file_name == name and entry["path"].split("/", 1)[0] == AGENT, entry
    assert folder == staged_folder and safe_fs.is_partial_of(staged_name, file_name), entry
    hidden = platform.root / entry["staged"]
    assert hidden.is_file() and hidden.stat().st_nlink == 1
    assert not (platform.root / entry["path"]).exists(), "the platform gives the file its name"
    return hidden


# ── The declaration ──────────────────────────────────────────────────────


@needs_ffmpeg
@pytest.mark.parametrize("place", ["/workspace/films", "/knowledge/films"])
def test_a_waiting_render_declares_its_file_and_report_and_names_neither(platform, caplog, place):
    """A final render that waits declares the video and its report, each
    hidden beside its place; the platform judges either place for whoever it
    saves as (a person who may write in knowledge keeps that working)."""
    caplog.set_level(logging.ERROR)
    comp = _composition(platform)
    answer = _call("render_composition", {"path": comp, "mode": "final", "output_path": f"{place}/cut.mp4"})
    assert not answer.isError, _text(answer)
    outputs = _outputs(answer)
    assert [e["path"].rsplit("/", 1)[1] for e in outputs] == ["cut.mp4", "cut.render.json"]
    video = _assert_declared(platform, outputs[0], "cut.mp4")
    report = _assert_declared(platform, outputs[1], "cut.render.json")
    assert fftools.media_duration(asyncio.run(fftools.probe(str(video)))) > 0.9
    assert json.loads(report.read_text())["state"] == "done"
    assert "Rendered" in _text(answer) and "cut.mp4" in _text(answer)
    assert not platform.hooks("file-written"), "the platform tells the views of a declared file"
    assert platform.hooks("resolve") and not platform.asked_after_work()
    assert LATE not in caplog.text


def test_the_manifest_names_the_tools_whose_calls_wait():
    manifest = json.loads((Path(server.__file__).parent / "manifest.json").read_text())
    assert server.JOB_TOOLS == frozenset(manifest["server"]["jobs"]) == {
        "render_composition", "edit_video", "render_motion_clip", "render_scene", "import_media", "log_footage"}
    assert set(server.JOB_TOOLS) <= set(server.HANDLERS)
    # Each job is named by its tool's title: a short noun phrase in lower case.
    titled = {t.name: t.title for t in server.TOOLS if t.title}
    assert set(titled) == server.JOB_TOOLS
    assert all(len(title.split()) <= 3 and all(w.islower() or w[0].isdigit() for w in title.split())
               for title in titled.values()), titled
    # A probe or a check stays in its call: it opens no job.
    assert not {"probe_media", "validate_composition", "render_status", "check_motion"} & server.JOB_TOOLS


@needs_ffmpeg
def test_a_short_edit_declares_its_file_and_calls_no_hook_after_its_work(platform):
    """An answer inside its call declares its file the same way: the
    platform saves it as the session."""
    _clip(platform.root / AGENT / "workspace" / "clip.mp4")
    answer = _call("edit_video", {"path": "/workspace/clip.mp4", "operations": [{"op": "trim", "start": 0, "end": 0.5}]})
    assert not answer.isError, _text(answer)
    [entry] = _outputs(answer)
    _assert_declared(platform, entry, "clip_edited.mp4")
    assert "saved: " in _text(answer) and not platform.hooks("file-written")
    assert not platform.asked_after_work()


def test_a_call_declares_eight_files_at_most_and_a_file_on_a_computer_never(platform, tmp_path):
    shared.begin_call(handed=True)
    workspace = platform.root / AGENT / "workspace"
    for n in range(shared.DECLARED_MAX):
        shared.declare(str(workspace / f"f{n}.mp4"))
    shared.declare(str(workspace / "f0.mp4"))       # the same file again
    with pytest.raises(ValueError, match="more than 8 files"):
        shared.declare(str(workspace / "ninth.mp4"))
    shared.begin_call(handed=True)
    with pytest.raises(ValueError, match="is a file on a computer"):
        shared.declare(str(platform.root / shared.HOST_CACHE_SEGMENT / SESSION / "out.mp4"))
    # Any other call names its own files: nothing is declared or refused.
    shared.begin_call()
    shared.declare(str(platform.root / shared.HOST_CACHE_SEGMENT / SESSION / "out.mp4"))
    assert shared.declared(failed=False) == [] and not shared.handing()


def test_a_second_write_of_a_declared_file_replaces_its_first_copy(platform):
    shared.begin_call(handed=True)
    target = platform.root / AGENT / "workspace" / "notes.json"
    shared.declare(str(target))
    shared.safe_write_bytes(str(target), b"first")
    shared.safe_write_bytes(str(target), b"second")
    [entry] = shared.declared(failed=False)
    assert _hidden(target.parent) == [entry["staged"].rsplit("/", 1)[1]]
    assert (platform.root / entry["staged"]).read_bytes() == b"second"
    assert shared.landed(str(target)) == str(platform.root / entry["staged"])
    assert not target.exists()


def test_a_write_that_fails_leaves_no_hidden_copy(platform):
    shared.begin_call(handed=True)
    target = platform.root / AGENT / "workspace" / "half.bin"
    shared.declare(str(target))
    with pytest.raises(RuntimeError):
        with shared.safe_open_write(str(target)) as fh:
            fh.write(b"half")
            raise RuntimeError("the encode broke")
    assert _hidden(target.parent) == [] and shared.declared(failed=False) == []


# ── No hook after the work began ─────────────────────────────────────────


def test_once_the_work_began_the_call_asks_the_platform_nothing(platform, caplog):
    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        shared.begin_call(handed=True)
        judged = str(platform.root / AGENT / "workspace" / "a.analysis.json")
        await shared.judge_beside([judged], writing=False)
        shared.work_begins()
        asked = len(platform.log)
        with pytest.raises(ValueError, match="after the call's work began"):
            await shared._resolve_path("/workspace/late.mp4")
        # A file beside a source: the fast half's answer, else a miss.
        assert await REAL_READ_BESIDE(judged) == judged
        assert await REAL_READ_BESIDE(str(platform.root / AGENT / "workspace" / "b.analysis.json")) is None
        assert await REAL_WRITE_BESIDE(str(platform.root / AGENT / "workspace" / "b.analysis.json")) is None
        assert await shared._notify_file_written(judged) is False
        await shared._push_image_preview(b"png", "image/png")
        assert platform.log[asked:] == [], platform.log[asked:]
    caplog.set_level(logging.ERROR)
    asyncio.run(main())
    assert caplog.text.count(LATE) == 1, "only the one path named late was refused; the rest never asked"


def test_a_background_call_and_a_call_of_another_tool_may_ask_during_the_work(platform):
    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        shared.begin_call()
        shared.work_begins()
        assert await shared._resolve_path("/workspace/x.mp4") == str(platform.root / AGENT / "workspace" / "x.mp4")
        assert await shared._notify_file_written(str(platform.root / AGENT / "workspace" / "x.mp4")) is True
    asyncio.run(main())
    assert platform.hooks("resolve") and platform.hooks("file-written")


@needs_ffmpeg
def test_a_waiting_render_judges_its_stabilize_cache_before_its_work(platform, monkeypatch):
    """The transform cache beside a stabilized clip is read and written
    where the fast half judged it: written by its own name, as a cache, and
    never declared or announced."""
    monkeypatch.setattr(shared, "_write_beside", REAL_WRITE_BESIDE)
    monkeypatch.setattr(shared, "_read_beside", REAL_READ_BESIDE)
    comp = _composition(platform, stabilize={"strength": "low"})
    answer = _call("render_composition", {"path": comp, "output_path": "/workspace/stab.mp4"})
    assert not answer.isError, _text(answer)
    workspace = platform.root / AGENT / "workspace"
    caches = list(workspace.glob("a.stab-*.trf"))
    assert len(caches) == 1
    judged = [e for e in platform.hooks("resolve") if ".stab-" in e[1]]
    assert sorted(w for _, _, w in judged) == [False, True], judged
    assert [e["path"].rsplit("/", 1)[1] for e in _outputs(answer)] == ["stab.mp4"]
    assert not platform.asked_after_work() and not platform.hooks("file-written")


# ── A cancel and an error ────────────────────────────────────────────────


@needs_ffmpeg
def test_a_cancelled_call_removes_the_hidden_file_it_wrote(platform, monkeypatch):
    """Cancelled after its file was written and before its answer: nobody
    reads an answer, so the hidden copy goes."""
    _clip(platform.root / AGENT / "workspace" / "clip.mp4")
    workspace = platform.root / AGENT / "workspace"
    real_probe = quickops.probe
    reached = asyncio.Event()

    async def held(path):
        if path.endswith(".partial"):
            reached.set()
            await asyncio.Event().wait()
        return await real_probe(path)
    monkeypatch.setattr(quickops, "probe", held)

    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        call = asyncio.ensure_future(server.call_tool("edit_video", {
            "path": "/workspace/clip.mp4", "operations": [{"op": "trim", "start": 0, "end": 0.5}]}))
        await asyncio.wait_for(reached.wait(), 60)
        assert _hidden(workspace), "the file was written under its hidden name"
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    asyncio.run(main())
    assert _hidden(workspace) == [] and not (workspace / "clip_edited.mp4").exists()


@needs_ffmpeg
def test_a_render_that_fails_after_its_file_was_written_keeps_only_its_report(platform, monkeypatch):
    """The file is not done: its hidden copy goes, the answer is an error,
    and the failed render's report is declared as its record."""
    monkeypatch.setattr(renderer, "picture_seconds", lambda info: 0.2)
    comp = _composition(platform)
    answer = _call("render_composition", {"path": comp, "mode": "final", "output_path": "/workspace/short.mp4"})
    assert answer.isError and _text(answer).startswith("Error: The video came out"), _text(answer)
    [entry] = _outputs(answer)
    report = _assert_declared(platform, entry, "short.render.json")
    assert json.loads(report.read_text())["state"] == "failed"
    assert _hidden(platform.root / AGENT / "workspace") == [report.name]


@needs_ffmpeg
def test_an_edit_that_fails_after_its_file_was_written_leaves_nothing(platform, monkeypatch):
    def gone(path):
        raise FileNotFoundError(path)
    monkeypatch.setattr(quickops, "landed_size_mb", gone)
    _clip(platform.root / AGENT / "workspace" / "clip.mp4")
    answer = _call("edit_video", {"path": "/workspace/clip.mp4", "operations": [{"op": "trim", "start": 0, "end": 0.5}]})
    assert answer.isError and "was gone before this answer was made" in _text(answer)
    assert answer.meta is None and _hidden(platform.root / AGENT / "workspace") == []


# ── Places ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("tool", "args"), [
    ("render_composition", {"output_path": "/computer/out.mp4"}),
    ("edit_video", {"output_path": "/computer/out.mp4"}),
])
@needs_ffmpeg
def test_a_waiting_call_into_a_file_on_a_computer_is_refused_before_its_work(platform, monkeypatch, tool, args):
    ran: list = []
    real_run = fftools.run_ffmpeg

    async def counted(argv, *a, **kw):
        ran.append(argv)
        return await real_run(argv, *a, **kw)
    monkeypatch.setattr(fftools, "run_ffmpeg", counted)
    monkeypatch.setattr(renderer, "run_ffmpeg", counted)
    monkeypatch.setattr(quickops, "run_ffmpeg", counted, raising=False)
    if tool == "render_composition":
        args = {"path": _composition(platform), **args}
    else:
        _clip(platform.root / AGENT / "workspace" / "clip.mp4")
        args = {"path": "/workspace/clip.mp4", "operations": [{"op": "trim", "start": 0, "end": 0.5}], **args}
    answer = _call(tool, args)
    assert answer.isError and "'out.mp4' is a file on a computer" in _text(answer), _text(answer)
    assert "pass a path in the workspace" in _text(answer)
    assert not ran and ("work",) not in platform.log


# ── edit_video resolves first ────────────────────────────────────────────


@needs_ffmpeg
def test_a_real_concat_reads_the_files_it_judged_first(platform, caplog):
    caplog.set_level(logging.ERROR)
    workspace = platform.root / AGENT / "workspace"
    _clip(workspace / "one.mp4", 0.5)
    _clip(workspace / "two.mp4", 0.5)
    answer = _call("edit_video", {"path": "/workspace/one.mp4", "output_path": "/workspace/both.mp4",
                                  "operations": [{"op": "concat", "paths": ["/workspace/two.mp4"]}]})
    assert not answer.isError, _text(answer)
    assert "concatenated 2 files" in _text(answer) and LATE not in caplog.text
    _assert_declared(platform, _outputs(answer)[0], "both.mp4")
    assert not platform.asked_after_work()


def test_edit_video_resolves_every_file_and_its_output_before_its_first_op(platform, monkeypatch):
    workspace = platform.root / AGENT / "workspace"
    (workspace / "clip.mp4").write_bytes(b"x")
    seen: list[dict] = []

    def stub(ext: str):
        async def run(src, base, op):
            platform.log.append(("op", op.get("op")))
            seen.append(op)
            out = str(base) + ext
            Path(out).write_bytes(b"made")
            return out, "done"
        return run
    for name, ext in (("concat", ".mp4"), ("replace_audio", ".mp4"), ("match_color", ".mp4"),
                      ("burn_subtitles", ".mp4"), ("extract_audio", ".mp3")):
        monkeypatch.setitem(quickops._OPS, name, stub(ext))
    monkeypatch.setattr(quickops, "probe", lambda path: asyncio.sleep(0, {"format": {"duration": "1"}}))
    answer = _call("edit_video", {"path": "/workspace/clip.mp4", "operations": [
        {"op": "concat", "paths": ["/workspace/b.mp4", "/workspace/c.mp4"]},
        {"op": "replace_audio", "audio_path": "/workspace/voice.wav"},
        {"op": "match_color", "ref": "/workspace/b.mp4@1.5"},
        {"op": "burn_subtitles", "subtitle_path": "/workspace/s.srt", "font_file": "/workspace/f.ttf"},
        {"op": "extract_audio", "format": "mp3"}]})
    assert not answer.isError, _text(answer)
    first_op = platform.log.index(next(e for e in platform.log if e[0] == "op"))
    asked = [e[1] for e in platform.log[:first_op] if e[0] == "resolve"]
    for name in ("clip.mp4", "b.mp4", "c.mp4", "voice.wav", "s.srt", "f.ttf", "clip_edited.mp3"):
        assert any(p.endswith(name) for p in asked), (name, asked)
    assert not [e for e in platform.log[first_op:] if e[0] != "op"], platform.log[first_op:]
    mount = str(platform.root) + "/"
    assert all(p.startswith(mount) for p in seen[0]["paths"])
    assert seen[1]["audio_path"].startswith(mount) and seen[2]["ref"] == f"{workspace}/b.mp4@1.5"
    assert seen[3]["subtitle_path"].startswith(mount) and seen[3]["font_file"].startswith(mount)
    [entry] = _outputs(answer)
    assert entry["path"] == f"{AGENT}/workspace/clip_edited.mp3"


def test_edit_video_refuses_a_file_it_cannot_read_before_any_op(platform, monkeypatch):
    (platform.root / AGENT / "workspace" / "clip.mp4").write_bytes(b"x")
    ran: list = []

    async def never(src, base, op):
        ran.append(op)
        return src, "done"
    monkeypatch.setitem(quickops._OPS, "trim", never)
    answer = _call("edit_video", {"path": "/workspace/clip.mp4", "operations": [
        {"op": "trim", "start": 0, "end": 1}, {"op": "replace_audio", "audio_path": "/elsewhere/v.wav"}]})
    assert "error: replace_audio: Cannot open '/elsewhere/v.wav'" in _text(answer)
    assert "Pipeline stopped" in _text(answer) and answer.isError and not ran


def test_a_cut_outs_alpha_file_is_judged_first_and_declared(platform, monkeypatch):
    workspace = platform.root / AGENT / "workspace"
    (workspace / "talk.mp4").write_bytes(b"x")

    async def cut(src, base, op):
        assert op["alpha"] == str(workspace / "cut.webm")
        Path(str(base) + ".alpha.webm").write_bytes(b"alpha")
        await asyncio.to_thread(shared.place_file, str(base) + ".alpha.webm", op["alpha"])
        Path(str(base) + ".mp4").write_bytes(b"matte")
        return str(base) + ".mp4", "matte"
    monkeypatch.setitem(quickops._OPS, "cut_out", cut)
    monkeypatch.setattr(quickops, "probe", lambda path: asyncio.sleep(0, {"format": {"duration": "1"}}))
    answer = _call("edit_video", {"path": "/workspace/talk.mp4", "output_path": "/workspace/matte.mp4",
                                  "operations": [{"op": "cut_out", "alpha": "/workspace/cut.webm"}]})
    assert not answer.isError, _text(answer)
    assert [e["path"] for e in _outputs(answer)] == [f"{AGENT}/workspace/matte.mp4", f"{AGENT}/workspace/cut.webm"]
    assert ("resolve", "/workspace/cut.webm", True) in platform.log[:platform.log.index(("work",))]


@needs_ffmpeg
@pytest.mark.parametrize(("mode", "seconds"), [("preview", 1200), ("final", 7200)])
def test_a_final_encode_may_run_for_the_jobs_two_hours(platform, monkeypatch, mode, seconds):
    """A waiting final may go on as a job, whose limit is two hours; the
    call's own limit, or the job's, ends it sooner by closing it."""
    limits: list = []
    real_run = renderer.run_ffmpeg

    async def noted(args, timeout=600.0, **kw):
        limits.append(timeout)
        return await real_run(args, timeout=timeout, **kw)
    monkeypatch.setattr(renderer, "run_ffmpeg", noted)
    answer = _call("render_composition", {"path": _composition(platform), "mode": mode,
                                          "output_path": "/workspace/limit.mp4"})
    assert not answer.isError, _text(answer)
    assert seconds in limits and max(limits) == seconds


# ── Background renders keep their own road ───────────────────────────────


@needs_ffmpeg
def test_a_background_render_names_its_own_file_and_tells_the_platform(platform):
    jobs.reset_for_tests()
    comp = _composition(platform)

    async def until_done(answer):
        job_id = json.loads(answer[0].text)["job_id"]
        for _ in range(1200):
            if jobs._jobs[job_id].state in ("done", "failed"):
                return jobs._jobs[job_id]
            await asyncio.sleep(0.05)
        raise AssertionError("the background render did not end")
    try:
        answer = _call("render_composition", {"path": comp, "output_path": "/workspace/bg.mp4", "background": True},
                       then=until_done)
    finally:
        jobs.reset_for_tests()
    assert isinstance(answer, list), "a background call answers with no declaration"
    out = platform.root / AGENT / "workspace" / "bg.mp4"
    assert out.is_file() and _hidden(out.parent) == []
    assert ("file-written", f"{AGENT}/workspace/bg.mp4") in platform.log


# ── The other job tools ──────────────────────────────────────────────────


@needs_ffmpeg
def test_a_footage_log_judges_every_clip_and_its_analysis_before_it_reads_one(platform, monkeypatch):
    monkeypatch.setattr(shared, "_write_beside", REAL_WRITE_BESIDE)
    monkeypatch.setattr(shared, "_read_beside", REAL_READ_BESIDE)
    day = platform.root / AGENT / "workspace" / "day"
    day.mkdir()
    for name in ("a.mp4", "b.mp4"):
        _clip(day / name)
    answer = _call("log_footage", {"folder": "/workspace/day"})
    assert not answer.isError, _text(answer)
    assert [e["path"].rsplit("/", 1)[1] for e in _outputs(answer)] == [
        "footage-log.json", "footage-log.md", "footage-log.jpg"]
    before = platform.log[:platform.log.index(("work",))]
    for name, writing in (("a.mp4", False), ("b.mp4", False), ("a.analysis.json", False),
                          ("a.analysis.json", True), ("b.analysis.json", False), ("b.analysis.json", True)):
        assert any(e[0] == "resolve" and e[1].endswith(name) and e[2] == writing for e in before), (name, writing)
    assert not platform.asked_after_work() and not platform.hooks("file-written")
    # The analyses are caches beside their clips: written by their own names.
    assert (day / "a.analysis.json").is_file() and (day / "b.analysis.json").is_file()
    assert not (day / "footage-log.json").exists()


@needs_ffmpeg
def test_an_import_whose_media_names_another_extension_declares_that_name(platform, monkeypatch, tmp_path):
    """The kind of file is known only once it is downloaded: the platform
    judges the name it gives it, so the call asks nothing more."""
    from ingest import importer, netguard, ytdlp_update
    from ingest.exit_marker import CLOSED, Exit
    monkeypatch.setattr(importer, "read_exit", lambda: Exit(CLOSED))
    monkeypatch.setattr(importer, "platform_endpoints", lambda: frozenset())
    monkeypatch.setattr(netguard, "policy_for", lambda exit_, platform=frozenset(): (lambda address, port: ""))
    monkeypatch.setattr(netguard, "check_link", lambda url, policy: asyncio.sleep(0))

    async def no_check(**kwargs):
        return ""
    monkeypatch.setattr(ytdlp_update, "check", no_check)
    sound = tmp_path / "sound.m4a"
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=1", "-c:a", "aac", str(sound)], check=True, timeout=60)

    async def download(url, policy, home):
        part = os.path.join(home, "download.m4a")
        Path(part).write_bytes(sound.read_bytes())
        return [part]
    monkeypatch.setattr(importer, "_download_direct", download)
    answer = _call("import_media", {"url": "https://example.com/sound.m4a", "output_path": "/workspace/sound.mp4"})
    assert not answer.isError, _text(answer)
    assert "note: the file's extension is .m4a" in _text(answer)
    [entry] = _outputs(answer)
    _assert_declared(platform, entry, "sound.m4a")
    assert not [e for e in platform.hooks("resolve") if e[1].endswith("sound.m4a")]
    assert not platform.asked_after_work() and not platform.hooks("file-written")


def test_every_page_of_a_scene_finds_the_names_its_first_page_resolved():
    from motion_engine import scene_render
    places: dict = {"/__page__/robot.glb": "/agents/ag/workspace/robot.glb"}
    first = scene_render.page_doc({"objects": []}, places)
    second = scene_render.page_doc({"objects": []}, places)
    assert first.places is second.places is places
    assert scene_render.page_doc({"objects": []}).places == {}


# ── Pages: every name is resolved before the first frame ────────────────


@needs_browser
@needs_ffmpeg
def test_a_motion_clips_page_resolves_its_files_before_its_first_frame(platform, caplog):
    caplog.set_level(logging.ERROR)
    workspace = platform.root / AGENT / "workspace"
    from PIL import Image
    Image.new("RGB", (16, 16), (255, 128, 0)).save(workspace / "logo.png")
    (workspace / "page.html").write_text(
        '<html><body style="margin:0;background:#000"><img src="logo.png" width="64"></body></html>')
    # A motion clip's ``background`` is its colour, never the job flag.
    answer = _call("render_motion_clip", {"html_path": "/workspace/page.html", "width": 160, "height": 90,
                                          "fps": 4, "duration": 0.5, "background": "#101820",
                                          "output_path": "/workspace/clip.mp4"})
    assert not answer.isError, _text(answer)
    assert "WARNING" not in _text(answer) and LATE not in caplog.text
    before = platform.log[:platform.log.index(("work",))]
    assert any(e[0] == "resolve" and e[1].endswith("logo.png") for e in before)
    _assert_declared(platform, _outputs(answer)[0], "clip.mp4")
    assert not platform.asked_after_work() and not platform.hooks("file-written")


@needs_browser
@needs_ffmpeg
def test_every_pass_of_a_scene_finds_its_model_file_without_asking(platform, caplog):
    from test_scene_models import box_tris, write_glb
    caplog.set_level(logging.ERROR)
    write_glb(platform.root / AGENT / "workspace" / "box.glb", {"box": box_tris((0, 0, 0), (0.5, 0.5, 0.5))})
    scene = {"duration": 0.5, "fps": 4, "size": [160, 90],
             "objects": [{"id": "box", "kind": "model", "src": "/workspace/box.glb"}],
             "camera": {"target": [0, 0.25, 0], "start": {"distance": 3, "elevation": 12}}}
    answer = _call("render_scene", {"scene": scene, "passes": ["clay", "depth"],
                                    "output_path": "/workspace/shot.mp4"})
    assert not answer.isError, _text(answer)
    assert "could not load" not in _text(answer) and LATE not in caplog.text
    assert len(_outputs(answer)) == 2
    for entry in _outputs(answer):
        assert safe_fs.is_partial_of(entry["staged"].rsplit("/", 1)[1], entry["path"].rsplit("/", 1)[1])
    assert ("work",) in platform.log and not platform.asked_after_work()


# ── Edge cases: the job flag, cancels, names, files the work reads ───────


def _with_handler(monkeypatch, handler):
    monkeypatch.setattr(server, "tool_handler", lambda name: handler)


def test_a_motion_clip_on_a_colour_hands_its_files(platform, monkeypatch):
    seen = []

    async def handler(args):
        seen.append(shared.handing())
        return "Rendered motion clip: x.mp4"
    _with_handler(monkeypatch, handler)
    _call("render_motion_clip", {"html": "<p>hi</p>", "background": "#101820", "output_path": "/workspace/x.mp4"})
    _call("render_composition", {"path": "/workspace/c.vproj.json", "background": True})
    _call("render_composition", {"path": "/workspace/c.vproj.json", "background": False})
    assert seen == [True, False, True], "only a render's background=true is the tool's own road"


def test_the_dj_moves_judge_every_sidecar_their_grids_read(monkeypatch):
    from edit import djmoves
    a = djmoves._Clip(index=0, clip={"src": "/agents/ag/workspace/a.mp4", "in": 0.0}, length=48000)
    b = djmoves._Clip(index=1, clip={"src": "/agents/ag/workspace/b.mp4", "in": 0.0}, length=48000)
    join = djmoves._JoinPlan(kind="echo_out", spec={}, a=a, b=b, overlap=0, at_s=1.0)
    monkeypatch.setattr(djmoves, "_plan", lambda comp, media_info: [join])
    read: list[str] = []

    async def sidecar(src):
        read.append(src)
        return None, []
    monkeypatch.setattr(djmoves, "_sidecar", sidecar)
    comp = {"tracks": [{"kind": "video", "clips": [a.clip, b.clip]},
                       {"kind": "audio", "clips": [{"src": "/agents/ag/workspace/bed.mp3", "start": 0}]}]}
    asyncio.run(djmoves._grids(comp, {"/agents/ag/workspace/bed.mp3": {"duration": 9.0}}, [join]))
    judged = set(djmoves.beside(comp, {}))
    assert sorted(Path(p).name for p in judged) == ["a.analysis.json", "b.analysis.json", "bed.analysis.json"]
    missed = [src for src in read if str(Path(src).with_name(Path(src).stem + ".analysis.json")) not in judged]
    assert read and not missed, f"read during the work but never judged in the fast half: {missed}"


def test_a_cancel_during_a_threaded_write_leaves_no_hidden_copy(platform, monkeypatch):
    workspace = platform.root / AGENT / "workspace"
    out = str(workspace / "big.mp4")
    started = asyncio.Event()

    def slow_write(loop):
        import time
        with shared.safe_open_write(out) as fh:
            loop.call_soon_threadsafe(started.set)
            fh.write(b"x" * 1024)
            time.sleep(0.6)

    async def handler(args):
        shared.declare(out)
        shared.work_begins()
        await asyncio.to_thread(slow_write, asyncio.get_running_loop())
        return "saved"
    _with_handler(monkeypatch, handler)

    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        call = asyncio.ensure_future(server.call_tool("edit_video", {"path": "/workspace/a.mp4"}))
        await asyncio.wait_for(started.wait(), 10)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await asyncio.sleep(1.2)      # the thread ends its write after the cancel
    asyncio.run(main())
    assert _hidden(workspace) == [], "the hidden copy outlived the cancel: nobody owns it"


@needs_ffmpeg
def test_a_cancelled_waiting_render_writes_no_report(platform, monkeypatch):
    """Its file is removed with the cancel: a report saying done would lie."""
    workspace = platform.root / AGENT / "workspace"
    real_probe = renderer.probe
    reached = asyncio.Event()

    async def held(path):
        if str(path).endswith(".partial"):
            reached.set()
            await asyncio.Event().wait()
        return await real_probe(path)
    monkeypatch.setattr(renderer, "probe", held)
    reports: list = []
    real_report = jobs.write_report

    def noted(*args, **kwargs):
        reports.append(kwargs.get("state"))
        return real_report(*args, **kwargs)
    monkeypatch.setattr(jobs, "write_report", noted)
    comp = _composition(platform)

    async def main():
        shared.set_request_context(SESSION, "Bearer t")
        call = asyncio.ensure_future(server.call_tool("render_composition", {
            "path": comp, "mode": "final", "output_path": "/workspace/gone.mp4"}))
        await asyncio.wait_for(reached.wait(), 120)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    asyncio.run(main())
    # The SDK cancels its handler again inside a shield, so a report written
    # after the cancel could outlive it: none is written.
    assert reports == [] and _hidden(workspace) == []
    assert not (workspace / "gone.mp4").exists() and not (workspace / "gone.render.json").exists()


def test_a_success_that_quotes_the_stop_words_is_no_error(platform, monkeypatch):
    workspace = platform.root / AGENT / "workspace"
    out = str(workspace / "news.mp4")

    async def handler(args):
        shared.declare(out)
        shared.work_begins()
        shared.safe_write_bytes(out, b"video")
        # The site's own title, the answer's last line: the edit's stop line word for word.
        return f"imported: {out}\nPipeline stopped — no output written."
    _with_handler(monkeypatch, handler)
    answer = _call("import_media", {"url": "https://example.com/v", "output_path": "/workspace/news.mp4"})
    assert not answer.isError and _outputs(answer), "a site's title made the import an error and removed it"


def test_a_long_name_of_letters_is_handed_and_its_answer_travels(platform, monkeypatch):
    workspace = platform.root / AGENT / "workspace"
    long = "影" * 70 + ".mp4"                    # 214 bytes: 200 end inside a letter
    out = str(workspace / long)

    async def handler(args):
        shared.declare(out)
        shared.work_begins()
        shared.safe_write_bytes(out, b"video")
        return f"edited: {out}"
    _with_handler(monkeypatch, handler)
    answer = _call("edit_video", {"path": "/workspace/clip.mp4", "output_path": f"/workspace/{long}",
                                  "operations": [{"op": "trim", "start": 0, "end": 1}]})
    assert not answer.isError, _text(answer)
    _assert_declared(platform, _outputs(answer)[0], long)
    message = mcp_types.JSONRPCResponse(jsonrpc="2.0", id=1, result=answer.model_dump(by_alias=True,
                                                                                       exclude_none=True))
    json.loads(message.model_dump_json(by_alias=True, exclude_none=True))


def test_a_folder_or_a_link_at_the_name_is_refused_before_the_work(platform):
    workspace = platform.root / AGENT / "workspace"
    (workspace / "clip.mp4").write_bytes(b"x")
    (workspace / "taken.mp4").mkdir()
    (workspace / "linked.mp4").symlink_to(workspace / "clip.mp4")
    for name in ("taken.mp4", "linked.mp4"):
        answer = _call("edit_video", {"path": "/workspace/clip.mp4", "output_path": f"/workspace/{name}",
                                      "operations": [{"op": "trim", "start": 0, "end": 1}]})
        assert answer.isError and _text(answer) == f"Error: '{name}' is a folder or a link: name a file"
    assert ("work",) not in platform.log


def test_no_op_of_edit_video_resolves_a_file_itself():
    """Every file an op names is resolved before the first op
    (``quickops._with_files``): an op that resolves one asks the platform
    during the work."""
    import ast
    import inspect

    import cutout

    def asks(fn) -> list[str]:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        return [n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(tree)
                if (isinstance(n, ast.Name) and n.id in ("_resolve_path", "_resolve_via_proxy"))
                or (isinstance(n, ast.Attribute) and n.attr in ("_resolve_path", "_resolve_via_proxy"))]
    ops = {fn.__name__: fn for fn in quickops._OPS.values()}
    assert len(ops) == 25 and all(name.startswith("_op_") for name in ops)
    for name, fn in [*ops.items(), ("cutout.op_cut_out", cutout.op_cut_out)]:
        assert not asks(fn), f"{name} resolves a file inside the work"


def _sound(path: Path, seconds: float = 1.0) -> None:
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency=660:duration={seconds}", str(path)], check=True, timeout=60)


@needs_ffmpeg
@pytest.mark.parametrize("op", ["replace_audio", "match_color", "burn_subtitles"])
def test_each_op_that_names_a_file_reads_it_as_judged_in_a_waiting_call(platform, caplog, op):
    caplog.set_level(logging.ERROR)
    workspace = platform.root / AGENT / "workspace"
    _clip(workspace / "clip.mp4", 0.5)
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if op == "replace_audio":
        _sound(workspace / "voice.wav")
        spec = {"op": op, "audio_path": "/workspace/voice.wav"}
    elif op == "match_color":
        _clip(workspace / "ref.mp4", 0.5, size="160x90")
        spec = {"op": op, "ref": "/workspace/ref.mp4@0.2"}
    else:
        if not font.exists():
            pytest.skip("no DejaVuSans.ttf on this machine")
        (workspace / "f.ttf").write_bytes(font.read_bytes())
        (workspace / "s.srt").write_text("1\n00:00:00,000 --> 00:00:00,400\nHello there\n", encoding="utf-8")
        spec = {"op": op, "subtitle_path": "/workspace/s.srt", "font_file": "/workspace/f.ttf", "preset": "clean"}
    answer = _call("edit_video", {"path": "/workspace/clip.mp4", "output_path": f"/workspace/{op}.mp4",
                                  "operations": [spec]})
    assert not answer.isError and f"ok: {op}" in _text(answer), _text(answer)
    _assert_declared(platform, _outputs(answer)[0], f"{op}.mp4")
    assert not platform.asked_after_work() and LATE not in caplog.text


@needs_ffmpeg
def test_a_first_stabilize_judges_its_cache_before_the_work(platform, monkeypatch):
    monkeypatch.setattr(shared, "_write_beside", REAL_WRITE_BESIDE)
    monkeypatch.setattr(shared, "_read_beside", REAL_READ_BESIDE)
    workspace = platform.root / AGENT / "workspace"
    _clip(workspace / "shaky.mp4", 1.0)
    answer = _call("edit_video", {"path": "/workspace/shaky.mp4", "output_path": "/workspace/steady.mp4",
                                  "operations": [{"op": "stabilize", "strength": "low"}]})
    assert not answer.isError, _text(answer)
    before = platform.log[:platform.log.index(("work",))]
    judged = sorted(w for kind, path, w in (e for e in before if e[0] == "resolve") if ".stab-" in path)
    assert judged == [False, True] and list(workspace.glob("shaky.stab-*.trf"))
    assert not platform.asked_after_work()


@needs_ffmpeg
def test_a_label_tracks_cuts_file_is_declared_with_its_clip(platform, monkeypatch):
    from test_motion_templates import _three_shots

    import motion
    from motion_engine import templates as templates_mod
    workspace = platform.root / AGENT / "workspace"
    edit = _three_shots(workspace)

    async def captured(doc, out_dir, *a, **kw):
        motion.shared.work_begins()
        return 36, 36, []
    monkeypatch.setattr(motion, "_capture_frames", captured)

    async def encode(frames_dir, fps, fmt, transparent, background, width, height, out, **kw):
        shared.safe_write_bytes(out, b"clip")
    monkeypatch.setattr(motion, "_encode", encode)

    async def unread(path):
        raise fftools.FFmpegError("not probed in this test")
    monkeypatch.setattr(motion, "probe", unread)
    answer = _call("render_motion_clip", {"template": "step_label", "composition": str(edit),
                                          "output_path": "/workspace/labels.webm",
                                          "params": {"cues": [{"shot": 0, "title": "Screen in."}]}})
    assert not answer.isError, _text(answer)
    assert [e["path"].rsplit("/", 1)[1] for e in _outputs(answer)] == [
        "labels.webm", f"labels{templates_mod.LABELS_SUFFIX}"]
    assert not platform.asked_after_work() and not platform.hooks("file-written")


@needs_browser
@needs_ffmpeg
def test_a_scenes_label_finds_the_brands_font_file_without_asking(platform, caplog):
    caplog.set_level(logging.ERROR)
    workspace = platform.root / AGENT / "workspace"
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not font.exists():
        pytest.skip("no DejaVuSans.ttf on this machine")
    (workspace / "fonts").mkdir()
    (workspace / "fonts" / "ours.ttf").write_bytes(font.read_bytes())
    (workspace / "brand.json").write_text('{"fonts": {"display": "fonts/ours.ttf", "text": "inter"}}')
    scene = {"duration": 0.5, "fps": 4, "size": [160, 90], "style": "showcase",
             "objects": [{"id": "near", "kind": "box", "size": [0.6, 0.6, 0.6]}],
             "labels": [{"target": "near", "text": "Near", "from": 0}],
             "camera": {"target": [0, 0.3, 0], "start": {"distance": 4, "elevation": 12}}}
    answer = _call("render_scene", {"scene": scene, "brand": "/workspace/brand.json",
                                    "output_path": "/workspace/labelled.mp4"})
    assert not answer.isError, _text(answer)
    assert "could not load" not in _text(answer) and LATE not in caplog.text
    asked = [e[1] for e in platform.hooks("resolve")]
    assert sum(p.endswith("ours.ttf") for p in asked) == 1, asked
    assert not platform.asked_after_work()
