"""Composition tool handlers: create / edit / validate / render."""

import asyncio
import base64
import json
import time
from pathlib import Path

from mcp.types import ImageContent, TextContent

import audiofx as audiofx_mod
import composition as comp_mod
import edit
import jobs
import renderer
import shared
from motion_engine import templates as templates_mod
from fftools import memory_now
from shared import (
    _normalize_operations,
    _notify_file_written,
    _op_type,
    _resolve_path,
    _to_agents_relative,
    call_progress,
    picture_output,
    safe_kind,
    say_seconds,
    write_picture,
)


def _clip_label(clip: dict) -> str:
    for key in ("label", "src", "image", "fill"):
        v = clip.get(key)
        if v:
            return Path(str(v)).name if key in ("src", "image") else str(v)
    return "clip"


def _timeline_report(resolved: dict, media_info: dict) -> str:
    try:
        tl = comp_mod.compute_timeline(resolved, media_info)
    except comp_mod.CompositionError as exc:
        return f"timeline: unresolved ({exc})"
    lines = [f"timeline: {tl['duration']:.2f}s total"]
    clips = comp_mod.base_track(resolved)["clips"]
    for entry in tl["base"]:
        clip = clips[entry["index"]]
        label = edit.split.describe(clip, media_info, resolved["project"]) or _clip_label(clip)
        trans = entry.get("transition")
        suffix = (f"  ← {trans['type']} {float(trans.get('duration', 0.5)):.2g}s"
                  if trans else "")
        lines.append(
            f"  [{entry['index']}] {label:<28} "
            f"{entry['start']:>7.2f} → {entry['end']:>7.2f} "
            f"({entry['duration']:.2f}s){suffix}")
    return "\n".join(lines)


async def _validation_block(comp: dict) -> tuple[str, list[dict], dict, dict]:
    resolved, media_info, issues = await renderer.prepare(comp, _resolve_path)
    if not any(i["level"] == "error" for i in issues):
        try:
            timeline = comp_mod.compute_timeline(resolved, media_info)
        except comp_mod.CompositionError:
            timeline = None
        if timeline is not None:
            issues += await asyncio.to_thread(templates_mod.stale_label_tracks, resolved, timeline)
            issues += await edit.split.face_issues(resolved, media_info)
    parts = [comp_mod.format_issues(issues)]
    if not any(i["level"] == "error" for i in issues):
        parts.append(_timeline_report(resolved, media_info))
    return "\n\n".join(parts), issues, resolved, media_info


def _correct_by_default(comp: dict) -> None:
    """A new composition corrects its video clips (``project.color.correct``)
    unless it says otherwise; a file it was made from keeps what it says."""
    proj = comp.get("project")
    if not isinstance(proj, dict):
        return
    col = proj.get("color")
    if col is None:
        proj["color"] = {"correct": True}
    elif isinstance(col, dict) and "correct" not in col:
        proj["color"] = {**col, "correct": True}


async def handle_create_composition(args: dict):
    raw_path = args["path"]
    path = await _resolve_path(raw_path, writing=True)
    if (await asyncio.to_thread(safe_kind, path)).kind != "missing" and not args.get("create_new"):
        return (f"Error: {raw_path} already exists — pass create_new=true to "
                "overwrite, or use edit_composition to modify it")

    full = args.get("composition")
    from_file = args.get("from_file")
    if from_file and full is not None:
        return "Error: pass composition or from_file, not both"
    if from_file:
        source = await _resolve_path(from_file)
        if (await asyncio.to_thread(safe_kind, source)).kind == "missing":
            return (f"Error: {from_file} is not there yet. A file written on a computer "
                    "reaches the platform when its sync runs: try again in a moment.")
        try:
            full = await asyncio.to_thread(comp_mod.load_composition, source)
        except comp_mod.CompositionError as exc:
            return f"Error: {exc}"
    if full is not None:
        if not isinstance(full, dict):
            return "Error: 'composition' must be an object"
        comp = dict(full)
        comp.setdefault("version", comp_mod.SCHEMA_VERSION)
        comp.setdefault("project", comp_mod.new_composition()["project"])
        comp.setdefault("tracks", [{"kind": "video", "clips": []}])
        comp.setdefault("audio_master", {"gain_db": 0, "loudnorm": True})
        comp.setdefault("captions", None)
    else:
        comp = comp_mod.new_composition(args.get("project"))
    if not from_file:
        _correct_by_default(comp)

    await asyncio.to_thread(comp_mod.save_composition, path, comp)
    await _notify_file_written(path)
    report, issues, _, _ = await _validation_block(comp)
    return (f"Created {_to_agents_relative(path)}\n\n{report}\n\n"
            "Next: add clips with edit_composition, then render_composition "
            "(mode=preview) and inspect with render_frames.")


async def _apply_operations(comp: dict, operations: list[dict]) -> list[str]:
    """The schema's own ops and the edit modules' (``edit.OPS``), in the
    order given; an op that fails writes its error line and the rest run."""
    results: list[str] = []
    for op in operations:
        kind = _op_type(op)
        package_op = edit.OPS.get(kind) if isinstance(kind, str) else None
        if package_op is None:
            results += comp_mod.apply_operations(comp, [op])[1]
            continue
        try:
            results.append(f"ok: {await package_op(comp, op)}")
        except Exception as exc:  # never let one op kill the batch
            results.append(f"error: {kind}: {exc}")
    return results


async def handle_edit_composition(args: dict):
    raw_path = args["path"]
    path = await _resolve_path(raw_path, writing=True)
    comp = await asyncio.to_thread(comp_mod.load_composition, path)
    operations = _normalize_operations(args.get("operations"))
    if not operations:
        return "Error: no operations given"
    results = await _apply_operations(comp, operations)
    await asyncio.to_thread(comp_mod.save_composition, path, comp)
    await _notify_file_written(path)
    report, issues, _, _ = await _validation_block(comp)
    return ("\n".join(results)
            + f"\n\nSaved {_to_agents_relative(path)}\n\n{report}")


async def handle_validate_composition(args: dict):
    path = await _resolve_path(args["path"])
    comp = await asyncio.to_thread(comp_mod.load_composition, path)
    report, issues, resolved, media_info = await _validation_block(comp)
    memory = memory_now()
    expected = await _expected_times(resolved, media_info, issues)
    if args.get("format") == "json":
        return json.dumps({**_timeline_json(comp, resolved, media_info, issues), "memory": memory,
                           "expected_s": expected})
    lines = [report, _memory_line(memory)]
    if expected:
        lines.append(f"expected render time: a preview about {say_seconds(expected['preview'])}, "
                     f"a final about {say_seconds(expected['final'])}")
    return "\n".join(lines)


async def _expected_times(resolved: dict, media_info: dict, issues: list) -> dict | None:
    """Each mode's expected time, corrected by the tool's last renders; None
    for a composition with errors."""
    if any(i["level"] == "error" for i in issues):
        return None
    try:
        return {mode: round(jobs.speed_factor(mode) * await asyncio.to_thread(
                    renderer.expected_seconds, resolved, media_info, mode))
                for mode in ("preview", "final")}
    except (comp_mod.CompositionError, KeyError, ValueError):
        return None


def _timeline_json(comp: dict, resolved: dict, media_info: dict, issues: list) -> dict:
    """The computed timeline as data, for a page that draws it: every base
    clip with its place after the transitions, the other tracks' clips, the
    composition's own paths (never the container's)."""
    out: dict = {"ok": not any(i["level"] == "error" for i in issues), "issues": issues}
    try:
        tl = comp_mod.compute_timeline(resolved, media_info)
    except comp_mod.CompositionError as exc:
        out["timeline_error"] = str(exc)
        return out
    clips = comp_mod.base_track(comp).get("clips", [])
    base = []
    for entry in tl["base"]:
        clip = clips[entry["index"]] if entry["index"] < len(clips) else {}
        base.append({**entry, "label": _clip_label(clip),
                     "src": clip.get("src") or clip.get("image") or "",
                     **{k: clip[k] for k in ("in", "out", "speed", "volume_db", "mute") if k in clip}})
    tracks = []
    # Durations are read off the resolved copy (its paths key the probes),
    # the paths shown off the composition.
    for track, rtrack in zip(comp.get("tracks", []), resolved.get("tracks", [])):
        if not isinstance(track, dict) or track.get("kind") == "video":
            continue
        rows = []
        for i, (c, rc) in enumerate(zip(track.get("clips", []), rtrack.get("clips", []))):
            if not isinstance(c, dict):
                continue
            try:
                duration = round(comp_mod.clip_duration(rc, media_info), 6)
            except (comp_mod.CompositionError, KeyError, TypeError, ValueError):
                duration = None
            rows.append({"index": i, "label": _clip_label(c), "src": c.get("src") or c.get("image") or "",
                         "start": float(c.get("start", 0.0)), "duration": duration})
        tracks.append({"kind": track.get("kind"), "clips": rows})
    out.update({"duration": tl["duration"], "base": base, "tracks": tracks})
    return out


async def handle_render_composition(args: dict):
    raw_path = args["path"]
    mode = args.get("mode", "preview")
    if mode not in ("preview", "final"):
        return "Error: mode must be 'preview' or 'final'"
    time_range = None
    rng = args.get("range")
    if rng:
        if isinstance(rng, dict):
            rng = [rng.get("start", 0), rng.get("end")]
        if (not isinstance(rng, (list, tuple)) or len(rng) != 2
                or rng[1] is None or float(rng[1]) <= float(rng[0])):
            return "Error: range must be [start, end] seconds with end > start"
        time_range = (float(rng[0]), float(rng[1]))

    crf = args.get("crf")
    if crf is not None:
        try:
            crf = int(crf)
        except (TypeError, ValueError):
            return "Error: crf must be an integer (x264 range 0-51; web ≈ 23-30)"
        if not 0 <= crf <= 51:
            return "Error: crf must be within the x264 range 0-51"

    background = bool(args.get("background"))
    try:
        plan = await renderer.plan_render(
            raw_path, _resolve_path, mode=mode,
            output_path=args.get("output_path"), time_range=time_range,
            crf=crf, report=mode == "final" or background)
    except ValueError as exc:
        return f"Error: {exc}"

    if background:
        try:
            expected = round(jobs.speed_factor(mode) * await asyncio.to_thread(
                renderer.expected_seconds, plan.resolved, plan.media_info, mode, plan.time_range))
        except BaseException:
            renderer.discard(plan)
            raise
        try:
            job = jobs.start(plan, lambda result: _render_report(result, mode, plan),
                             expected_s=expected)
        except ValueError as exc:
            return f"Error: {exc}"
        answer = {"job_id": job.id, "state": job.state, "output": _to_agents_relative(plan.out),
                  "expected_s": expected, "report_file": (_to_agents_relative(plan.report)
                                                          if plan.report else None)}
        if plan.report_note:
            answer["note"] = plan.report_note
        return json.dumps(answer)

    started = time.time()
    landed = False
    shared.work_begins()

    def on_landing() -> None:
        nonlocal landed
        landed = True
    try:
        result = await renderer.run_render(plan, progress=call_progress(), landing=on_landing,
                                           factor=jobs.speed_factor(mode))
    except asyncio.CancelledError:
        # The caller left. A file that landed is whole: its report says
        # so. Before that the output keeps what it had, and so does its
        # report. A waiting call's cancel removes its file: no report.
        if landed and not shared.handing():
            await asyncio.shield(_report_end(plan, "done", started))
        raise
    except Exception as exc:
        await asyncio.shield(_report_end(plan, "failed", started, error=str(exc)))
        if isinstance(exc, ValueError):
            return f"Error: {exc}"
        raise
    speed = result.get("speed") or {}
    await asyncio.to_thread(jobs.remember_speed, mode, speed.get("expected_s"), speed.get("seconds"))
    await _report_end(plan, "done", started, result=result)

    # A session on a paired computer gets the render through this call:
    # without it the file never reaches that computer, and display_video,
    # which the answer names, finds no file.
    await _notify_file_written(result["output"])
    return _render_report(result, mode, plan)


async def _report_end(plan: renderer.RenderPlan, state: str, started: float, *,
                      result: dict | None = None, error: str = "") -> None:
    """The report of a render in the call, when it writes one."""
    if plan.report and await asyncio.to_thread(jobs.write_report, plan.report, plan, state=state,
                                               started_at=started, result=result, error=error):
        await _notify_file_written(plan.report)


def _memory_line(memory: dict) -> str:
    """Video Tools' memory as one line: what a render reached, what is in use
    now, and the most it may use."""
    parts = []
    if memory.get("peak_mb"):
        parts.append(f"this render reached {memory['peak_mb']:,} MB")
    if memory.get("used_mb") is not None:
        parts.append(f"{memory['used_mb']:,} MB in use now")
    if memory.get("limit_mb"):
        parts.append(f"Video Tools may use {memory['limit_mb']:,} MB")
    return "memory: " + ", ".join(parts) if parts else "memory: not known here"


def _render_report(result: dict, mode: str, plan: renderer.RenderPlan | None = None) -> str:
    """The answer of a finished render, in the call or for its job."""
    lines = [
        f"Rendered ({result['mode']}): {_to_agents_relative(result['output'])}",
        f"{result['canvas']} @ {result['fps']:.3g} fps · "
        f"{result['duration']:.2f}s · {result['size_mb']} MB",
    ]
    if result.get("seconds"):
        lines.append(f"took {say_seconds(result['seconds'])}")
    if plan is not None and plan.report:
        lines.append(f"report: {_to_agents_relative(plan.report)}")
    elif plan is not None and plan.report_note:
        lines.append(f"report: {plan.report_note}")
    audio = result.get("audio")
    if audio:
        if audio.get("loudnorm"):
            lines.append("audio: " + audiofx_mod.loudnorm_summary(audio["loudnorm"]))
        d = audio.get("delivered")
        if d:
            lines.append(f"delivered: {d['integrated_lufs']:.1f} LUFS · "
                         f"{d['true_peak_dbtp']:+.1f} dBTP · LRA {d['lra']:.1f} LU "
                         "(measured on the encoded file)")
    memory = result.get("memory")
    if memory:
        lines.append(_memory_line(memory))
    if result["warnings"]:
        lines.append("warnings:")
        lines.extend(f"  - {w['where']}: {w['message']}" for w in result["warnings"])
    if mode == "preview":
        lines.append("Verify with render_frames (cut points, captions, framing), "
                     "then render mode=final.")
    else:
        lines.append("Web-safe H.264/AAC with faststart — show the user with "
                     "display_video.")
    return "\n".join(lines)


async def handle_render_frames(args: dict):
    timestamps = args.get("timestamps") or []
    if not timestamps:
        return "Error: pass timestamps=[…] (seconds on the composition timeline)"
    if len(timestamps) > 16:
        return "Error: at most 16 timestamps per call"
    try:
        saved = await picture_output(args["output_path"]) if args.get("output_path") else None
        png, note = await renderer.render_frames(
            args["path"], _resolve_path,
            [float(t) for t in timestamps],
            columns=int(args.get("columns", 3)))
    except ValueError as exc:
        return f"Error: {exc}"
    if saved:
        await asyncio.to_thread(write_picture, saved, png)
        await _notify_file_written(saved)
        note += f"\nsaved: {_to_agents_relative(saved)}"
    return [
        ImageContent(type="image", data=base64.b64encode(png).decode(),
                     mimeType="image/png"),
        TextContent(type="text", text=note),
    ]


async def handle_render_status(args: dict):
    if args.get("output_path") and not args.get("job_id"):
        return json.dumps(await jobs.status_of_output(str(args["output_path"])))
    return json.dumps(await jobs.status(str(args.get("job_id") or "")))


async def handle_cancel_render(args: dict):
    return json.dumps(await jobs.cancel(str(args.get("job_id") or "")))
