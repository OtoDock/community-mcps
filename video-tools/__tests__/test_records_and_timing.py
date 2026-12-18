"""A render's record, its report and its time: records in the tool's state
volume outlive the process, reports sit beside the output, and the expected
time follows the render's steps and the tool's own history."""

import asyncio
import json
import subprocess

import pytest

from conftest import HAVE_FFMPEG, same_path

import composition as comp_mod
import jobs
import project
import renderer

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "RECORDS", tmp_path / "state" / "renders")
    monkeypatch.setattr(jobs, "SPEED", tmp_path / "state" / "speed.json")
    jobs.reset_for_tests()
    yield tmp_path / "state"
    jobs.reset_for_tests()


def _plan(tmp_path, report=None):
    scratch = tmp_path / "plan"
    scratch.mkdir(exist_ok=True)
    return renderer.RenderPlan(
        mode="final", out="/agents/ag/workspace/o.mp4", resolved={}, media_info={}, issues=[],
        tmp=scratch, scale=1.0, time_range=None, crf=None, captions_ass=None,
        captions_fontsdir=None, luts={}, report=report)


@pytest.fixture
def place(monkeypatch):
    answers = {"/workspace/o.mp4": "/agents/ag/workspace/o.mp4"}

    async def resolve(path, writing=False):
        if path not in answers:
            raise ValueError("refused")
        return answers[path]
    monkeypatch.setattr(jobs, "_resolve_path", resolve)
    return answers


def test_a_jobs_record_outlives_the_process(state, place, tmp_path, monkeypatch):
    release = asyncio.Event()

    async def fake_run(plan, *, progress=None, cancelled=None, landing=None, peak=None, factor=1.0):
        progress(30.0, "video, window 1 of 3", 40.0)
        await release.wait()
        return {"output": plan.out, "mode": "final", "seconds": 30.0, "expected_s": 20.0,
                "speed": {"expected_s": 10.0, "seconds": 12.0}}
    monkeypatch.setattr(renderer, "run_render", fake_run)
    monkeypatch.setattr(jobs, "SAVE_EVERY_S", 0.0)

    async def main():
        job = jobs.start(_plan(tmp_path), lambda result: "Rendered (final)")
        await asyncio.sleep(0.01)
        running = json.loads((state / "renders" / f"{job.id}.json").read_text())
        assert running["state"] == "running" and running["step"] == "video, window 1 of 3"
        release.set()
        await job.task
        return job.id
    done_id = asyncio.run(main())
    # A new process: nothing in memory, the record answers.
    jobs.reset_for_tests()
    monkeypatch.setattr(jobs, "PROCESS_START", jobs.PROCESS_START + 60)
    done = asyncio.run(jobs.status(done_id))
    assert done["state"] == "done" and done["report"] == "Rendered (final)"
    assert jobs.speed_factor("final") == 1.2

    # A record an earlier process left running: stopped, never lost.
    record = json.loads((state / "renders" / f"{done_id}.json").read_text())
    record.update(job_id="b" * 32, state="running", process=jobs.PROCESS_START - 120)
    (state / "renders" / f"{'b' * 32}.json").write_text(json.dumps(record))
    stopped = asyncio.run(jobs.status("b" * 32))
    assert stopped["state"] == "stopped" and stopped["error"] == jobs.RESTARTED

    # Another session's place answers lost, as an unknown id does.
    place["/workspace/o.mp4"] = "/agents/other/workspace/o.mp4"
    assert asyncio.run(jobs.status(done_id))["state"] == "lost"


def test_status_by_output_reads_the_newest_record(state, place, tmp_path):
    for n, (state_, started) in enumerate((("failed", 100.0), ("done", 200.0))):
        job = jobs.Job(id=f"{n:032x}", output="/agents/ag/workspace/o.mp4",
                       place="ag/workspace/o.mp4", state=state_, mode="final",
                       started_at=started, finished=1.0)
        jobs._save(job)
    jobs.reset_for_tests()
    answer = asyncio.run(jobs.status_of_output("/workspace/o.mp4"))
    assert answer["job_id"] == f"{1:032x}" and answer["state"] == "done"


@pytest.mark.parametrize("ratios", [[], [2.0], [1.0, 3.0, 2.0]])
def test_the_speed_history_keeps_the_last_renders(state, ratios):
    for ratio in ratios:
        jobs.remember_speed("preview", 10.0, 10.0 * ratio)
    assert jobs.speed_factor("preview") == (sorted(ratios)[len(ratios) // 2] if ratios else 1.0)
    for _ in range(15):
        jobs.remember_speed("preview", 10.0, 50.0)
    assert len(json.loads((state / "speed.json").read_text())["preview"]) == jobs.SPEED_RENDERS
    assert jobs.speed_factor("preview") == 5.0 and jobs.speed_factor("final") == 1.0


def test_the_steps_report_a_percent_a_step_and_the_time_left(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(renderer.time, "monotonic", lambda: now[0])
    seen = []
    steps = renderer.Steps({"audio": 10.0, "video": 90.0}, lambda *a: seen.append(a), factor=2.0)
    steps.begin("audio")
    assert seen[-1] == (0.0, "audio", 200.0)            # nothing done yet: expected x history
    now[0] += 8.0
    steps.end()
    steps.begin("video", "video, window 1 of 2")
    now[0] += 12.0
    steps.within(0.5)
    percent, label, left = seen[-1]
    assert percent == pytest.approx(55.0) and label == "video, window 1 of 2"
    assert left == pytest.approx(20.0 * 45 / 55)         # the speed so far
    steps.end()
    assert steps.timings == {"audio": 8.0, "video": 12.0} and steps.seconds == 20.0


def test_the_expected_steps_follow_what_the_render_does():
    comp = comp_mod.new_composition({"width": 1080, "height": 1920, "fps": 30})
    comp["tracks"][0]["clips"] = [
        {"src": "a.mp4", "in": 0, "out": 4, "stabilize": {"strength": "low"}},
        {"src": "b.mp4", "in": 0, "out": 2, "speed": 0.5, "interpolate": "flow"},
        {"src": "a.mp4", "in": 4, "out": 6, "color": {"match": {"ref": "b.mp4@1"}}},
    ]
    media = {"a.mp4": {"duration": 10, "fps": 30.0}, "b.mp4": {"duration": 10, "fps": 30.0}}
    final = renderer.expected_steps(comp, media, mode="final", span=(0.0, 10.0), total=10.0,
                                    canvas=(1080, 1920), windows=3)
    cost = renderer.STEP_COST["final"]
    assert list(final) == ["stabilize", "slow motion", "colour match", "loudness", "audio",
                           "video", "join", "delivered"]
    assert final["stabilize"] == 4 * cost["stabilize"]
    assert final["slow motion"] == 4 * cost["slow motion"]
    assert final["colour match"] == renderer.MATCH_S
    assert final["video"] == pytest.approx(10 * cost["video"] * 1080 * 1920 / 1e6)
    preview = renderer.expected_steps(comp, media, mode="preview", span=(2.0, 4.0), total=10.0,
                                      canvas=(540, 960), windows=1)
    assert "loudness" not in preview and "join" not in preview and "delivered" not in preview


@pytest.fixture(scope="module")
def project_file(tmp_path_factory):
    from fftools import FFMPEG
    root = tmp_path_factory.mktemp("reports")
    src = root / "src.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=30:duration=2", "-f", "lavfi", "-i",
                    "sine=frequency=330:duration=2", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)],
                   check=True, timeout=120)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0, "out": 2}]
    path = root / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    return root, path


@needs_ffmpeg
def test_a_final_writes_its_report_and_keeps_a_file_that_is_not_one(project_file, state,
                                                                      monkeypatch):
    root, path = project_file
    monkeypatch.setattr(project, "_resolve_path", same_path)
    out = root / "cut.mp4"
    answer = asyncio.run(project.handle_render_composition(
        {"path": str(path), "mode": "final", "output_path": str(out)}))
    report = json.loads((root / "cut.render.json").read_text())
    assert report["report"] == jobs.REPORT_MARK and report["state"] == "done"
    assert report["mode"] == "final" and report["steps"]["video"] >= 0 and report["seconds"] > 0
    assert report["audio"]["delivered"] and "memory" in report
    assert f"report: {root / 'cut.render.json'}" in answer and "took " in answer
    # The history learned from the video step alone.
    video = report["steps"]["video"]
    expected = renderer.expected_steps(
        comp_mod.load_composition(str(path)), {str(root / "src.mp4"): {"duration": 2.0, "fps": 30.0}},
        mode="final", span=(0.0, 2.0), total=2.0, canvas=(320, 180), windows=1)["video"]
    assert jobs.speed_factor("final") == pytest.approx(round(video / round(expected, 2), 3))

    # A file of the report's name that is no report is kept; the render goes on.
    other = root / "keep.render.json"
    other.write_text('{"mine": true}')
    answer = asyncio.run(project.handle_render_composition(
        {"path": str(path), "mode": "final", "output_path": str(root / "keep.mp4")}))
    assert other.read_text() == '{"mine": true}' and (root / "keep.mp4").exists()
    assert "keep.render.json is a file that is not a render report" in answer

    # A preview in the call writes none.
    asyncio.run(project.handle_render_composition(
        {"path": str(path), "mode": "preview", "output_path": str(root / "look.mp4")}))
    assert not (root / "look.render.json").exists()


@needs_ffmpeg
def test_a_reports_expected_time_is_the_one_the_history_corrected(project_file, state, monkeypatch):
    """With the last finals at four times their expected time the start says
    four times as long, and so does the report, never the uncorrected time."""
    root, path = project_file
    monkeypatch.setattr(project, "_resolve_path", same_path)
    jobs.remember_speed("final", 10.0, 40.0)
    asyncio.run(project.handle_render_composition(
        {"path": str(path), "mode": "final", "output_path": str(root / "slow.mp4")}))
    report = json.loads((root / "slow.render.json").read_text())
    own = sum(renderer.expected_steps(
        comp_mod.load_composition(str(path)), {str(root / "src.mp4"): {"duration": 2.0, "fps": 30.0}},
        mode="final", span=(0.0, 2.0), total=2.0, canvas=(320, 180), windows=1).values())
    assert report["expected_s"] == pytest.approx(4.0 * own, abs=0.1)


@needs_ffmpeg
def test_a_render_that_slowed_a_window_to_fit_its_memory_teaches_the_history_nothing(project_file, state,
                                                                                      monkeypatch):
    """A window run on fewer threads by its own choice is slower than its
    expected time: a range's window on one thread takes ten times it. Learned,
    that would announce the next whole render at 877 s for 122."""
    root, path = project_file
    monkeypatch.setattr(project, "_resolve_path", same_path)
    monkeypatch.setattr(renderer, "render_budget_bytes", lambda: 1.0)
    asyncio.run(project.handle_render_composition(
        {"path": str(path), "mode": "final", "output_path": str(root / "tight.mp4")}))
    assert (root / "tight.mp4").exists() and not (state / "speed.json").exists()
    assert jobs.speed_factor("final") == 1.0


@needs_ffmpeg
def test_a_failed_final_reports_its_error_and_status_reads_it(project_file, state, monkeypatch):
    root, path = project_file
    monkeypatch.setattr(project, "_resolve_path", same_path)
    monkeypatch.setattr(jobs, "_resolve_path", same_path)

    async def broken(*a, **kw):
        raise ValueError("the encode broke")
    monkeypatch.setattr(renderer, "_render_audio", broken)
    out = root / "broken.mp4"
    answer = asyncio.run(project.handle_render_composition(
        {"path": str(path), "mode": "final", "output_path": str(out)}))
    assert answer == "Error: the encode broke"
    report = json.loads((root / "broken.render.json").read_text())
    assert report["state"] == "failed" and report["error"] == "the encode broke"
    status = asyncio.run(jobs.status_of_output(str(out)))
    assert status["state"] == "failed" and status["error"] == "the encode broke"


def test_validate_says_the_expected_time(project_file, state, monkeypatch):
    root, path = project_file
    monkeypatch.setattr(project, "_resolve_path", same_path)
    text = asyncio.run(project.handle_validate_composition({"path": str(path)}))
    assert "expected render time: a preview about" in text and ", a final about " in text
    data = json.loads(asyncio.run(project.handle_validate_composition(
        {"path": str(path), "format": "json"})))
    # Two seconds at 320x180 expect well under a second in each mode.
    assert data["expected_s"]["final"] >= data["expected_s"]["preview"] >= 0


def _report(path, *, output, state, started_at, job_id=None):
    plan = _plan(path.parent)
    plan.out = output
    jobs.write_report(str(path), plan, state=state, started_at=started_at, job_id=job_id,
                      error=f"{state} report")


def test_status_by_output_takes_only_its_own_report_and_the_newest_render(state, place,
                                                                          tmp_path, monkeypatch):
    folder = tmp_path / "ag" / "workspace"
    folder.mkdir(parents=True)
    out = "/agents/ag/workspace/o.mp4"
    monkeypatch.setattr(jobs, "_to_agents_relative", lambda p: p.removeprefix("/agents/"))
    place["/workspace/o.render.json"] = str(folder / "o.render.json")

    # The report beside o.mp4 is o.mov's: not this output's.
    _report(folder / "o.render.json", output="/agents/ag/workspace/o.mov", state="failed",
            started_at=1000.0)
    assert asyncio.run(jobs.status_of_output("/workspace/o.mp4"))["state"] == "lost"

    # A failed record a day old, then a done in-call final today: the report wins.
    jobs._save(jobs.Job(id="a" * 32, output=out, place="ag/workspace/o.mp4", state="failed",
                        mode="final", started_at=1000.0, finished=1.0, error="out of memory"))
    _report(folder / "o.render.json", output=out, state="done", started_at=1000.0 + 86400)
    answer = asyncio.run(jobs.status_of_output("/workspace/o.mp4"))
    assert answer["state"] == "done" and "job_id" not in answer

    # A newer background render answers from its record; its own report too.
    jobs._save(jobs.Job(id="b" * 32, output=out, place="ag/workspace/o.mp4", state="done",
                        mode="final", started_at=1000.0 + 2 * 86400, finished=1.0))
    _report(folder / "o.render.json", output=out, state="done", started_at=1000.0 + 2 * 86400,
            job_id="b" * 32)
    assert asyncio.run(jobs.status_of_output("/workspace/o.mp4"))["job_id"] == "b" * 32


def test_a_report_keeps_a_file_put_at_its_place_while_the_render_ran(tmp_path):
    path = tmp_path / "cut.render.json"
    assert jobs.report_place_free(str(path))
    path.write_text('{"mine": true}')
    assert not jobs.write_report(str(path), _plan(tmp_path), state="done", started_at=1.0)
    assert path.read_text() == '{"mine": true}'


def test_a_background_job_writes_its_report_and_announces_it(state, place, tmp_path,
                                                             monkeypatch):
    announced = []

    async def notify(path):
        announced.append(path)
        return True
    monkeypatch.setattr(jobs, "_notify_file_written", notify)

    async def fake_run(plan, **kw):
        return {"output": plan.out, "mode": "final", "seconds": 3.0, "expected_s": 2.0,
                "steps": {"video": 3.0}, "memory": {"limit_mb": 4096, "peak_mb": 700}}
    monkeypatch.setattr(renderer, "run_render", fake_run)
    report = tmp_path / "o.render.json"

    async def main():
        job = jobs.start(_plan(tmp_path, report=str(report)), lambda result: "Rendered",
                         expected_s=9.0)
        await job.task
    asyncio.run(main())
    data = json.loads(report.read_text())
    assert data["report"] == jobs.REPORT_MARK and data["state"] == "done"
    assert data["steps"] == {"video": 3.0} and data["memory"]["peak_mb"] == 700
    assert data["expected_s"] == 2.0                # the render's own, past the start's
    assert announced == ["/agents/ag/workspace/o.mp4", str(report)]


def test_a_job_cancelled_before_it_runs_leaves_nothing_waiting(state, place, tmp_path,
                                                               monkeypatch):
    saving = __import__("threading").Event()
    real_save = jobs._save

    def slow_save(job):
        saving.wait(1.0)
        real_save(job)
    monkeypatch.setattr(jobs, "_save", slow_save)
    plan = _plan(tmp_path)

    async def main():
        job = jobs.start(plan, str)
        await asyncio.sleep(0.05)
        job.cancelled = True                       # as cancel_render does
        job.task.cancel()
        saving.set()
        await asyncio.gather(job.task, return_exceptions=True)
        return job
    job = asyncio.run(main())
    assert job.state == "cancelled" and not jobs.busy() and not plan.tmp.exists()


def test_the_servers_shutdown_ends_its_renders_with_their_records_and_reports(state, place, tmp_path,
                                                                               monkeypatch):
    """Under the entrypoint the server is not the container's first process,
    and uvicorn passes the stop signal on after its shutdown, which ends the
    process at once. So the shutdown ends every job first: otherwise, after a
    docker stop, the record says running and the report beside the output is
    an earlier render's."""
    import server

    async def slow_run(plan, *, progress=None, cancelled=None, landing=None, peak=None, factor=1.0):
        await asyncio.sleep(30)
    monkeypatch.setattr(renderer, "run_render", slow_run)
    report = tmp_path / "o.render.json"
    report.write_text(json.dumps({"report": jobs.REPORT_MARK, "state": "cancelled", "job_id": "before"}))
    app = server.make_app()

    async def main():
        async with app.router.lifespan_context(app):
            job = jobs.start(_plan(tmp_path, report=str(report)), str, expected_s=60.0)
            await asyncio.sleep(0.05)
        # Read as the shutdown ends: the loop's own end would cancel the job
        # later, which the passed-on signal never lets happen.
        record = json.loads((state / "renders" / f"{job.id}.json").read_text())
        return job, record, json.loads(report.read_text())
    job, record, data = asyncio.run(main())
    assert job.state == record["state"] == data["state"] == "stopped" and data["job_id"] == job.id


def test_a_render_the_tool_stopped_reads_stopped_not_cancelled(state, place, tmp_path,
                                                               monkeypatch):
    """A docker stop or an update cancels a running job with no
    cancel_render: its live answer, its record and its report say the tool
    stopped and to render it again, with no time left. The report keeps the
    time the start answered."""
    async def slow_run(plan, *, progress=None, cancelled=None, landing=None, peak=None, factor=1.0):
        progress(18.0, "video, window 1 of 6", 156.0)
        await asyncio.sleep(30)
    monkeypatch.setattr(renderer, "run_render", slow_run)
    report = tmp_path / "o.render.json"

    async def main():
        job = jobs.start(_plan(tmp_path, report=str(report)), str, expected_s=190.0)
        await asyncio.sleep(0.05)
        job.task.cancel()                          # the server's loop ends
        await asyncio.gather(job.task, return_exceptions=True)
        return job, await jobs.status(job.id)
    job, live = asyncio.run(main())
    assert live["state"] == "stopped" and live["error"] == jobs.RESTARTED
    assert live["seconds_left"] == 0 and live["percent"] == 18.0
    jobs.reset_for_tests()
    monkeypatch.setattr(jobs, "PROCESS_START", jobs.PROCESS_START + 60)
    later = asyncio.run(jobs.status(job.id))
    assert later["state"] == "stopped" and later["error"] == jobs.RESTARTED
    assert later["seconds_left"] == 0
    data = json.loads(report.read_text())
    assert data["state"] == "stopped" and data["error"] == jobs.RESTARTED
    assert data["expected_s"] == 190.0 and data["steps"] is None


def test_a_background_call_cancelled_while_it_plans_keeps_no_scratch(state, tmp_path,
                                                                    monkeypatch):
    plan = _plan(tmp_path)

    async def plan_render(*a, **kw):
        return plan

    def slow_expected(*a):
        __import__("time").sleep(0.5)
        return 1.0
    monkeypatch.setattr(renderer, "plan_render", plan_render)
    monkeypatch.setattr(renderer, "expected_seconds", slow_expected)

    async def main():
        call = asyncio.ensure_future(project.handle_render_composition(
            {"path": "/workspace/p.vproj.json", "background": True}))
        await asyncio.sleep(0.1)
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
    asyncio.run(main())
    assert not plan.tmp.exists() and not jobs._jobs


@pytest.mark.parametrize("landed", [False, True], ids=["before", "after-landing"])
def test_a_render_in_the_call_its_caller_left_reports_only_a_whole_file(state, tmp_path,
                                                                        monkeypatch, landed):
    report = tmp_path / "o.render.json"
    report.write_text(json.dumps({"report": jobs.REPORT_MARK, "state": "done", "seconds": 9}))
    plan = _plan(tmp_path, report=str(report))
    monkeypatch.setattr(project, "_notify_file_written", lambda path: asyncio.sleep(0))

    async def plan_render(*a, **kw):
        return plan

    async def fake_run(plan, *, landing=None, **kw):
        if landed:
            landing()
        await asyncio.sleep(30)
    monkeypatch.setattr(renderer, "plan_render", plan_render)
    monkeypatch.setattr(renderer, "run_render", fake_run)

    async def main():
        call = asyncio.ensure_future(project.handle_render_composition(
            {"path": "/workspace/p.vproj.json", "mode": "final"}))
        await asyncio.sleep(0.1)
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
    asyncio.run(main())
    data = json.loads(report.read_text())
    # Before the file landed, the earlier render's report stays as it was.
    assert data["state"] == "done" and (("version" in data) == landed)
