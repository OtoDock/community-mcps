"""The seams a feature module plugs into: the server's table of tools, the
clip rules composition.validate calls, and the edit ops edit_composition
runs in order with the schema's own."""

import asyncio
import inspect
import subprocess
import sys
from pathlib import Path

import pytest

import composition as comp_mod
import edit
import project
import server


def test_every_tool_has_one_handler_and_each_handler_loads():
    names = [tool.name for tool in server.TOOLS]
    assert len(names) == len(set(names))
    assert set(names) == set(server.HANDLERS)
    for name in names:
        assert inspect.iscoroutinefunction(server.tool_handler(name)), name


def test_a_name_no_tool_has_gets_no_handler():
    assert server.tool_handler("no_such_tool") is None


def _comp():
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"fill": "#000000", "duration": 2.0}]
    comp["tracks"].append({"kind": "overlay", "clips": [
        {"fill": "#ffffff", "duration": 1.0, "start": 0.5, "sparkle": 3}]})
    return comp


def test_a_modules_clip_rule_runs_once_per_clip_and_its_key_is_known(monkeypatch):
    seen = []

    def sparkle_rule(clip, kind, where, issues, *, exists=None, media_info=None, project=None):
        seen.append((kind, where, project["width"]))
        if clip.get("sparkle", 0) > 2:
            issues.append({"level": "error", "where": where + ".sparkle",
                           "message": "sparkle must be 0-2"})

    monkeypatch.setattr(edit, "CLIP_KEYS", edit.CLIP_KEYS | {"sparkle"})
    monkeypatch.setattr(edit, "CLIP_VALIDATORS", (*edit.CLIP_VALIDATORS, sparkle_rule))
    issues = comp_mod.validate(_comp())
    assert seen == [("video", "tracks[0].clips[0]", 640), ("overlay", "tracks[1].clips[0]", 640)]
    messages = [i["message"] for i in issues]
    assert "sparkle must be 0-2" in messages
    assert not any("unknown clip keys" in m for m in messages)


def test_a_key_no_module_owns_is_still_reported_unknown():
    issues = comp_mod.validate(_comp())
    assert any("unknown clip keys ignored: ['sparkle']" in i["message"] for i in issues)


def test_the_transform_rules_reach_validate_through_the_keyframes_module():
    comp = _comp()
    comp["tracks"][0]["clips"][0]["transform"] = {"rotate": 10}
    issues = comp_mod.validate(comp)
    assert {"level": "error", "where": "tracks[0].clips[0].transform",
            "message": "a static rotate is for overlay clips; a base clip turns with "
                       "keyframes: [{t, rotate}, …]"} in issues


def test_a_modules_op_runs_in_its_place_and_a_failing_one_does_not_stop_the_rest(monkeypatch):
    async def count_clips(comp, op):
        await asyncio.sleep(0)
        return f"{len(comp_mod.base_track(comp)['clips'])} clips"

    async def refuse(comp, op):
        raise ValueError("not today")

    monkeypatch.setattr(edit, "OPS", {"count_clips": count_clips, "refuse": refuse})
    comp = _comp()
    results = asyncio.run(project._apply_operations(comp, [
        {"type": "count_clips"},
        {"type": "add_clip", "clip": {"fill": "#ff0000", "duration": 1.0}},
        {"type": "count_clips"},
        {"type": "refuse"},
        {"type": "remove_clip", "index": 0},
        {"type": "count_clips"},
        {"type": "no_such_op"},
    ]))
    assert results[:6] == [
        "ok: 1 clips",
        "ok: added clip '#ff0000' at video[1]",
        "ok: 2 clips",
        "error: refuse: not today",
        "ok: removed video[0]",
        "ok: 1 clips",
    ]
    assert results[6].startswith("error: no_such_op: unknown operation 'no_such_op'")
    assert results[6].endswith("set_audio_master, count_clips, refuse")


def test_an_op_whose_type_is_no_string_fails_alone():
    comp = _comp()
    results = asyncio.run(project._apply_operations(comp, [
        {"type": ["add_clip"]},
        {"type": "add_clip", "clip": {"fill": "#ff0000", "duration": 1.0}},
    ]))
    assert results[0].startswith("error: ")
    assert results[1] == "ok: added clip '#ff0000' at video[1]"


def test_a_modules_key_passes_in_update_clips_flat_form(monkeypatch):
    monkeypatch.setattr(edit, "CLIP_KEYS", edit.CLIP_KEYS | {"sparkle"})
    comp = _comp()
    _, results = comp_mod.apply_operations(comp, [
        {"type": "update_clip", "track": "overlay", "index": 0, "sparkle": 1, "nonsense": 2}])
    assert results == ["ok: updated overlay[0] (sparkle)"]
    assert comp["tracks"][1]["clips"][0]["sparkle"] == 1


def test_no_module_takes_a_name_the_schema_has():
    assert not set(edit.OPS) & set(comp_mod.OPERATIONS)
    assert not edit.CLIP_KEYS & comp_mod._CLIP_KEYS


def test_two_modules_naming_one_op_are_refused(monkeypatch):
    class One:
        OPS = {"twice": object()}
    monkeypatch.setattr(edit, "MODULES", (One, One))
    with pytest.raises(ValueError, match="'twice' is named by two modules"):
        edit._ops("OPS")


def test_each_modules_op_is_described_to_the_agent():
    tool = next(t for t in server.TOOLS if t.name == "edit_composition")
    for name, doc in edit.OP_DOCS.items():
        assert f" · {name} {doc}" in tool.description


@pytest.mark.parametrize("module", ["edit", "composition", "compiler", "windows", "renderer",
                                    "project", "server"])
def test_each_module_imports_first_in_a_fresh_interpreter(module):
    """A module of edit/ that reads composition's names while it is imported
    breaks the import of whichever comes first; the suite imports them in its
    own order, so each is imported alone."""
    entry = Path(__file__).parent.parent
    subprocess.run([sys.executable, "-c", f"import {module}"], cwd=entry, check=True,
                   timeout=120, capture_output=True)


def test_the_estimate_counts_the_threads_ffmpeg_is_given():
    import compiler
    import fftools
    import windows
    assert windows.render_threads is compiler.render_threads is fftools.render_threads
