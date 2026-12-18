"""Renders' records, reports and timing.

Background renders: ``render_composition(background=true)`` answers at once
with a job, ``render_status`` says how far it is, ``cancel_render`` stops it.
One job encodes at a time, a few wait; a job's partial file sits beside its
output under a hidden name and lands on the output's name only when its
encode succeeded. From then on the render is done: a cancel no longer stops
it. The tool's ``/busy`` route answers whether a job waits or runs, so the
platform keeps it awake.

Records: each job's record is a file in the tool's state volume
(``RECORDS``), written as the job moves, so a sleep, a restart or an update
of the tool keeps it. A record an earlier process left waiting or running
reads ``stopped``: the tool restarted while it ran.

Reports: a final render, and any background render, writes
``<name>.render.json`` beside its output (``write_report``): its state, times,
steps, warnings, memory, loudness and error. The fast half judges its place;
a file of that name that is not a report is never replaced.

Timing: a render's expected time (``renderer.expected_steps``) is corrected
by the speed of the tool's last renders (``speed_factor``), kept in the
state volume too.

A job is the caller's to read or stop only while the caller's own session
resolves the job's output to the same place: read for its status, write to
cancel it. An unknown id and a job of another session's place answer alike.
"""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import json
import os
import secrets
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

import renderer
from fftools import Peak, memory_now
from shared import (
    PROCESS_START,
    STATE_DIR,
    _notify_file_written,
    _resolve_path,
    _to_agents_relative,
    logger,
    safe_kind,
    safe_read_bytes,
    safe_write_bytes,
)

MAX_WAITING = 4
MAX_KEPT = 32
# A job's own ceiling, at the platform's bound on the tool's busy answer
# (the manifest's tool_timeout_sec): a stuck render ends, and the tool says
# it is free again.
JOB_MAX_S = 3600
KEEP_FINISHED_S = 6 * 3600
HOST_CACHE = ".remote-host-cache/"
RECORDS = Path(STATE_DIR) / "renders"
SPEED = Path(STATE_DIR) / "speed.json"
# Records last a week, and the newest few hundred are kept.
KEEP_RECORDS_S = 7 * 86400
MAX_RECORDS = 300
# A running job's record is written again at most this often.
SAVE_EVERY_S = 5.0
# What a stop of the tool gives its jobs to end and write their records and
# reports (``stop_all``), inside docker's 10 s and the server's own wait for
# its connections (server.py).
STOP_WAIT_S = 5.0
SPEED_RENDERS = 10
REPORT_MARK = "video-tools render report"
REPORT_MAX_BYTES = 1 << 20

LOST = ("No render of this is known: its record is older than a week, or it was "
        "started from another chat's folder.")
FULL = (f"{MAX_WAITING} renders already wait their turn. Ask again when one has "
        "finished.")
ON_A_MACHINE = ("A render in the background writes on the platform, and this output is on "
                "a computer. Render it without background.")
TOO_LONG = "The render ran for an hour and was stopped. Render it in parts, or as a preview."
TOO_LONG_LANDED = ("The render ran for an hour and was stopped after its file was written. "
                   "The file is whole, but the render's report was not finished.")
LANDED = ("The render had already written its file, so it was not stopped. "
          "Ask render_status for its report.")
NOT_SENT = ("The file is in the agent's folder on the platform. The render ended after its "
            "chat did, so it was not sent to a computer that chat ran on.")
RESTARTED = "stopped: the tool restarted while it ran. Render it again."
# How long cancel_render waits for the job's own end before it answers.
CANCEL_WAIT_S = 10.0
REPORT_SKIPPED = ("{name} is a file that is not a render report, so it was kept and this "
                  "render writes no report.")


@dataclass
class Job:
    id: str
    output: str          # the container path the render ends at
    place: str           # its agents-relative answer, the job's identity
    state: str = "waiting"
    percent: float = 0.0
    result: dict | None = None
    error: str = ""
    started: float = field(default_factory=time.monotonic)
    finished: float = 0.0
    cancelled: bool = False
    task: asyncio.Task | None = None
    # The highest memory its ffmpeg children reached so far.
    peak: Peak = field(default_factory=Peak)
    # Whether the platform took the finished file's notice (it sends the file
    # to the computer a chat runs on): the call's session may have ended.
    sent: bool = False
    # The render's file has landed on its output: the render is done, and a
    # cancel no longer stops it.
    landed: bool = False
    step: str = ""
    seconds_left: float | None = None
    mode: str = ""
    report: str | None = None          # the report's container path, when it writes one
    # The time the start answered: a render that ends before its steps
    # finish reports it still.
    expected_s: float | None = None
    started_at: float = field(default_factory=time.time)
    saved: float = 0.0


_jobs: dict[str, Job] = {}
_turn = asyncio.Lock()


def busy() -> bool:
    """A job waits or runs."""
    return any(j.state in ("waiting", "running") for j in _jobs.values())


def _forget_old(now: float) -> None:
    done = sorted((j for j in _jobs.values() if j.finished), key=lambda j: j.finished)
    for j in done:
        if now - j.finished > KEEP_FINISHED_S or len(_jobs) > MAX_KEPT:
            _jobs.pop(j.id, None)


def _sandbox_form(place: str) -> str:
    """The job's place as a session names it: the agents-relative answer
    without its agent's segment."""
    return "/" + place.split("/", 1)[1] if "/" in place else place


async def _owned(job: Job, *, writing: bool) -> bool:
    """The caller's own session resolves the job's output to the job's place."""
    try:
        answer = await _resolve_path(_sandbox_form(job.place), writing=writing)
    except ValueError:
        return False
    return _to_agents_relative(answer) == job.place


def start(plan: renderer.RenderPlan, report, expected_s: float | None = None) -> Job:
    """Queue the heavy half of a planned render. ``report(result)`` turns the
    finished result into the answer ``render_status`` gives; ``expected_s``
    is the time the start answered. Refuses a fifth
    waiting job and an output on a machine (it would never be pushed back
    once the call's session ended). Nothing here awaits: a cancel of the
    call cannot leave a job that has no task."""
    now = time.monotonic()
    _forget_old(now)
    place = _to_agents_relative(plan.out)
    if place.startswith(HOST_CACHE):
        renderer.discard(plan)
        raise ValueError(ON_A_MACHINE)
    if sum(1 for j in _jobs.values() if j.state == "waiting") >= MAX_WAITING:
        renderer.discard(plan)
        raise ValueError(FULL)
    job = Job(id=secrets.token_hex(16), output=plan.out, place=place, mode=plan.mode,
              report=plan.report, expected_s=expected_s)
    _jobs[job.id] = job

    def on_progress(percent: float, step: str, left: float) -> None:
        job.percent, job.step, job.seconds_left = round(percent, 1), step, round(left)
        if time.monotonic() - job.saved >= SAVE_EVERY_S:
            _save(job)

    def on_landing() -> None:
        job.landed = True

    async def run() -> None:
        try:
            await asyncio.to_thread(_save, job)
            async with _turn:
                if job.cancelled:
                    raise asyncio.CancelledError()
                job.state = "running"
                _save(job)
                result = await asyncio.wait_for(renderer.run_render(
                    plan, progress=on_progress, cancelled=lambda: job.cancelled,
                    landing=on_landing, peak=job.peak, factor=speed_factor(plan.mode)), JOB_MAX_S)
            job.result = {**result, "report": report(result)}
            job.state, job.percent, job.step, job.seconds_left = "done", 100.0, "", 0
            speed = result.get("speed") or {}
            await asyncio.to_thread(remember_speed, plan.mode, speed.get("expected_s"),
                                    speed.get("seconds"))
            with contextlib.suppress(Exception):
                job.sent = await _notify_file_written(result["output"])
        except asyncio.CancelledError:
            # Not asked by cancel_render: the tool is stopping (a restart,
            # an update, docker stop), and the render must be asked again.
            job.state, job.error = ("cancelled", "") if job.cancelled else ("stopped", RESTARTED)
            renderer.discard(plan)
        except asyncio.TimeoutError:
            job.state, job.error = "failed", TOO_LONG_LANDED if job.landed else TOO_LONG
            renderer.discard(plan)
        except Exception as exc:  # noqa: BLE001  # the job's answer carries every failure
            logger.warning("background render %s failed: %s", job.id[:8], exc)
            job.state, job.error = "failed", str(exc)
            renderer.discard(plan)
        finally:
            job.finished = time.monotonic()
            job.seconds_left = 0
            wrote = await asyncio.shield(asyncio.to_thread(_finish, job, plan))
            if wrote:
                with contextlib.suppress(Exception):
                    await _notify_file_written(job.report)

    # The task copies this request's context: its session answers the
    # judge for every file the render writes on its own.
    job.task = asyncio.get_running_loop().create_task(run())
    return job


async def stop_all(wait_s: float = STOP_WAIT_S) -> None:
    """The tool is stopping (a restart, an update, ``docker stop``): every job
    still waiting or running ends now as ``stopped``, its record and its
    report written while the process is here. A job that takes longer reads
    as stopped from its record at the next start."""
    tasks = [job.task for job in _jobs.values() if job.task is not None and not job.task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=wait_s)


async def status(job_id: str) -> dict:
    """``{job_id, state, percent, step, seconds_left, output, memory, report |
    error}``, from the running tool or from the job's record; ``lost`` for an
    unknown id and for a job the caller's session does not reach."""
    job = _jobs.get(job_id)
    if job is None:
        record = await asyncio.to_thread(_load, job_id)
        if record is None or not await _owns_place(record["place"], writing=False):
            return {"job_id": job_id, "state": "lost", "message": LOST}
        return _record_answer(record)
    if not await _owned(job, writing=False):
        return {"job_id": job_id, "state": "lost", "message": LOST}
    out: dict = {"job_id": job.id, "state": job.state, "percent": job.percent,
                 "step": job.step, "seconds_left": job.seconds_left, "output": job.place,
                 "memory": {**memory_now(), "peak_mb": job.peak.mb}}
    if job.report:
        out["report_file"] = _to_agents_relative(job.report)
    if job.state == "done" and job.result:
        out["report"] = job.result["report"]
        if not job.sent:
            out["note"] = NOT_SENT
    if job.state in ("failed", "stopped"):
        out["error"] = job.error
    return out


async def status_of_output(output_path: str) -> dict:
    """How the newest render of an output went: a job's answer (running, or
    from its record) or the report beside the output, whichever started
    last; else ``lost``. A report is taken only when it is this output's."""
    try:
        place = _to_agents_relative(await _resolve_path(output_path))
    except ValueError:
        return {"output": output_path, "state": "lost", "message": LOST}
    newest: tuple[float, str] | None = None
    live = [j for j in _jobs.values() if j.place == place]
    if live:
        job = max(live, key=lambda j: j.started_at)
        newest = (job.started_at, job.id)
    record = await asyncio.to_thread(_newest_record, place)
    if record is not None and (newest is None or record.get("started_at", 0) > newest[0]):
        newest = (record.get("started_at", 0), record["job_id"])
    try:
        path = await _resolve_path(report_name(output_path))
        report = await asyncio.to_thread(_read_report, path)
    except ValueError:
        report = None
    if report is not None and report.get("output") != place:
        report = None
    # The report's start is in whole seconds: a tie goes to the job.
    if report is not None and newest is not None and (
            report.get("job_id") == newest[1] or _epoch(report.get("started_at")) <= int(newest[0])):
        report = None
    if report is None:
        if newest is not None:
            return await status(newest[1])
        return {"output": place, "state": "lost", "message": LOST}
    return {"output": place, "state": report.get("state"), "report_file": _to_agents_relative(path),
            **{k: report[k] for k in ("seconds", "steps", "memory", "audio", "warnings", "error")
               if report.get(k)}}


def _epoch(stamp) -> float:
    """A report's UTC stamp in seconds since the epoch, 0 when unreadable."""
    try:
        return float(calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return 0.0


async def cancel(job_id: str) -> dict:
    """Stop a waiting or running job: its encode is killed and its temp file
    removed, so the output keeps the file it had. A job whose file has landed
    is done: it is not stopped, it finishes its report, and the answer says
    so (``LANDED``). Needs the caller's session to write the job's output."""
    job = _jobs.get(job_id)
    if job is None or not await _owned(job, writing=True):
        return {"job_id": job_id, "state": "lost", "message": LOST}
    if job.state in ("waiting", "running") and job.landed:
        return {"job_id": job.id, "state": job.state, "output": job.place, "message": LANDED}
    if job.state in ("waiting", "running"):
        job.cancelled = True
        job.state = "cancelled"
        if job.task is not None:
            job.task.cancel()
            # The answer comes once the encode is killed and its temp file
            # gone, as it says; a job slower than that still ends on its own.
            await asyncio.wait({job.task}, timeout=CANCEL_WAIT_S)
    return {"job_id": job.id, "state": job.state, "output": job.place}


async def _owns_place(place: str, *, writing: bool) -> bool:
    try:
        answer = await _resolve_path(_sandbox_form(place), writing=writing)
    except ValueError:
        return False
    return _to_agents_relative(answer) == place


# ---------------------------------------------------------------------------
# Records in the state volume
# ---------------------------------------------------------------------------


def _record(job: Job) -> dict:
    return {"job_id": job.id, "place": job.place, "output": job.output, "mode": job.mode,
            "state": job.state, "percent": job.percent, "step": job.step,
            "seconds_left": job.seconds_left, "error": job.error, "started_at": job.started_at,
            "finished_at": time.time() if job.finished else None, "process": PROCESS_START,
            "report_file": _to_agents_relative(job.report) if job.report else None,
            "answer": (job.result or {}).get("report"), "sent": job.sent,
            "peak_mb": job.peak.mb}


def _write_json(path: Path, data: dict) -> None:
    """``data`` at ``path`` whole or not at all, in the tool's own folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _save(job: Job) -> None:
    """The job's record, now. A failed write is logged: the job goes on."""
    job.saved = time.monotonic()
    try:
        _write_json(RECORDS / f"{job.id}.json", _record(job))
    except OSError as exc:
        logger.warning("render record %s not saved: %s", job.id[:8], exc)


def _finish(job: Job, plan) -> bool:
    """The ended job's record and report; whether the report was written.
    Blocking: a thread runs it."""
    _save(job)
    wrote = bool(job.report) and write_report(
        job.report, plan, state=job.state, started_at=job.started_at, result=job.result,
        error=job.error, job_id=job.id, peak_mb=job.peak.mb, expected_s=job.expected_s)
    _prune_records()
    return wrote


def _load(job_id: str) -> dict | None:
    """A job's record by its id, as this process reads it: one an earlier
    process left waiting or running stopped with it."""
    if not job_id or not job_id.isalnum():
        return None
    try:
        record = json.loads((RECORDS / f"{job_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if record.get("state") in ("waiting", "running") and record.get("process") != PROCESS_START:
        record.update(state="stopped", error=RESTARTED, seconds_left=0)
    return record


def _newest_record(place: str) -> dict | None:
    """The newest record of a render of ``place``. Blocking."""
    best = None
    for path in RECORDS.glob("*.json") if RECORDS.is_dir() else []:
        record = _load(path.stem)
        if record and record.get("place") == place and (
                best is None or record.get("started_at", 0) > best.get("started_at", 0)):
            best = record
    return best


def _record_answer(record: dict) -> dict:
    out = {k: record.get(k) for k in ("job_id", "state", "percent", "step", "seconds_left")}
    out["output"] = record["place"]
    out["memory"] = {**memory_now(), "peak_mb": record.get("peak_mb") or 0}
    if record.get("report_file"):
        out["report_file"] = record["report_file"]
    if record.get("state") == "done" and record.get("answer"):
        out["report"] = record["answer"]
        if not record.get("sent"):
            out["note"] = NOT_SENT
    if record.get("state") in ("failed", "stopped"):
        out["error"] = record.get("error")
    return out


def _prune_records() -> None:
    try:
        records = sorted(RECORDS.glob("*.json"), key=lambda p: p.stat().st_mtime)
        now = time.time()
        for i, path in enumerate(records):
            if len(records) - i > MAX_RECORDS or now - path.stat().st_mtime > KEEP_RECORDS_S:
                path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Reports beside the output
# ---------------------------------------------------------------------------


def report_name(output: str) -> str:
    """``cut.mp4`` → ``cut.render.json``, beside it."""
    path = Path(output)
    return str(path.with_name(path.stem + ".render.json"))


def _read_report(path: str) -> dict | None:
    """The report at ``path``, or None when nothing there is one."""
    try:
        data = json.loads(safe_read_bytes(path, REPORT_MAX_BYTES))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("report") == REPORT_MARK else None


def report_place_free(path: str) -> bool:
    """Whether a report may be written at ``path``: nothing is there, or a
    report is. Blocking: a thread runs it."""
    kind = safe_kind(path).kind
    return kind == "missing" or (kind == "file" and _read_report(path) is not None)


def write_report(path: str, plan, *, state: str, started_at: float, result: dict | None = None,
                 error: str = "", job_id: str | None = None, peak_mb: int = 0,
                 expected_s: float | None = None) -> bool:
    """The render's report beside its output; whether it was written. A
    file that is not a report, put there while the render ran, is kept. A
    failed write is logged. ``expected_s`` is the start's, for a render with
    no result. Blocking: a thread runs it."""
    result = result or {}
    report = {
        "report": REPORT_MARK, "version": 1, "job_id": job_id, "state": state,
        "mode": plan.mode, "output": _to_agents_relative(plan.out),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_at)),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "seconds": result.get("seconds", round(time.time() - started_at, 2)),
        "expected_s": result.get("expected_s", expected_s), "steps": result.get("steps"),
        "warnings": [f"{w['where']}: {w['message']}" for w in plan.issues if w["level"] == "warning"],
        "memory": result.get("memory") or {"limit_mb": memory_now()["limit_mb"], "peak_mb": peak_mb},
        "audio": result.get("audio"), "error": error or None,
    }
    try:
        if not report_place_free(path):
            logger.warning("render report %s not written: a file that is not a report is there",
                           path)
            return False
        safe_write_bytes(path, json.dumps(report, indent=2).encode())
    except (OSError, ValueError) as exc:
        logger.warning("render report %s not written: %s", path, exc)
        return False
    return True


# ---------------------------------------------------------------------------
# The speed history
# ---------------------------------------------------------------------------


def _speeds() -> dict:
    try:
        data = json.loads(SPEED.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def speed_factor(mode: str) -> float:
    """How the tool's last renders of ``mode`` ran against their expected
    time: the median of their ratios, 1.0 with none."""
    ratios = [r for r in _speeds().get(mode, []) if isinstance(r, (int, float)) and r > 0]
    return statistics.median(ratios) if ratios else 1.0


def remember_speed(mode: str, expected_s: float | None, seconds: float | None) -> None:
    """Keep this render's ratio among the last ``SPEED_RENDERS``. Blocking."""
    if not expected_s or expected_s <= 0 or not seconds:
        return
    data = _speeds()
    data[mode] = [*data.get(mode, []), round(seconds / expected_s, 3)][-SPEED_RENDERS:]
    try:
        _write_json(SPEED, data)
    except OSError as exc:
        logger.warning("speed history not saved: %s", exc)


def reset_for_tests() -> None:
    _jobs.clear()
