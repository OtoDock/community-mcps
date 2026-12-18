"""A composition from a JSON file a script wrote (create_composition's
from_file), read through the same path judge and checked the same way."""

import asyncio
import json

import composition as comp_mod
import project
from conftest import same_path


def _create(monkeypatch, args):
    monkeypatch.setattr(project, "_resolve_path", same_path)
    return asyncio.run(project.handle_create_composition(args))


def test_a_composition_from_a_file_is_saved_and_checked(tmp_path, monkeypatch):
    script = tmp_path / "timeline.json"
    script.write_text(json.dumps({"project": {"width": 640, "height": 360, "fps": 25},
                                  "tracks": [{"kind": "video", "clips": [
                                      {"fill": "#102030", "duration": 2.0}]}]}))
    target = tmp_path / "cut.vproj.json"
    answer = _create(monkeypatch, {"path": str(target), "from_file": str(script)})
    assert answer.startswith(f"Created {target}")
    comp = comp_mod.load_composition(str(target))
    assert comp["project"]["fps"] == 25 and comp["version"] == comp_mod.SCHEMA_VERSION
    assert comp["audio_master"] == {"gain_db": 0, "loudnorm": True} and comp["captions"] is None
    assert "timeline: 2.00s total" in answer


def test_a_file_not_there_yet_and_a_broken_one_are_said_plainly(tmp_path, monkeypatch):
    missing = _create(monkeypatch, {"path": str(tmp_path / "a.vproj.json"),
                                    "from_file": str(tmp_path / "late.json")})
    assert "is not there yet" in missing and "try again in a moment" in missing
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    answer = _create(monkeypatch, {"path": str(tmp_path / "b.vproj.json"), "from_file": str(broken)})
    assert answer.startswith("Error: Composition is not valid JSON")
    both = _create(monkeypatch, {"path": str(tmp_path / "c.vproj.json"), "from_file": str(broken),
                                 "composition": {}})
    assert both == "Error: pass composition or from_file, not both"
    assert not (tmp_path / "b.vproj.json").exists() and not (tmp_path / "c.vproj.json").exists()


def test_a_new_composition_corrects_its_clips_and_one_from_a_file_keeps_what_it_says(tmp_path, monkeypatch):
    """create_composition turns the correction on in a new composition,
    keeps an explicit off and a grade already there, and leaves a
    composition made from a file as the file says (a 0.6.0 one renders as
    before)."""
    fresh = tmp_path / "new.vproj.json"
    _create(monkeypatch, {"path": str(fresh)})
    assert comp_mod.load_composition(str(fresh))["project"]["color"] == {"correct": True}
    given = tmp_path / "given.vproj.json"
    _create(monkeypatch, {"path": str(given), "composition": {"project": {
        "width": 640, "height": 360, "fps": 30, "color": {"lut": "filmic"}}}})
    assert comp_mod.load_composition(str(given))["project"]["color"] == {"lut": "filmic", "correct": True}
    off = tmp_path / "off.vproj.json"
    _create(monkeypatch, {"path": str(off), "composition": {"project": {
        "width": 640, "height": 360, "fps": 30, "color": {"correct": False}}}})
    assert comp_mod.load_composition(str(off))["project"]["color"] == {"correct": False}
    script = tmp_path / "old.json"
    script.write_text(json.dumps({"project": {"width": 640, "height": 360, "fps": 25},
                                  "tracks": [{"kind": "video", "clips": []}]}))
    copied = tmp_path / "copied.vproj.json"
    _create(monkeypatch, {"path": str(copied), "from_file": str(script)})
    assert "color" not in comp_mod.load_composition(str(copied))["project"]


def test_correct_on_a_fill_is_said_and_a_bad_value_refused(tmp_path):
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"image": str(tmp_path / "p.jpg"), "duration": 1.0,
                                   "color": {"correct": True}},
                                  {"fill": "#000000", "duration": 1.0, "color": {"correct": True}},
                                  {"fill": "#000000", "duration": 1.0, "color": {"correct": 2}}]
    issues = comp_mod.validate(comp, exists=lambda p: True, media_info={})
    said = [i["where"] for i in issues if i["level"] == "warning" and "a fill is shown as it is" in i["message"]]
    assert not any("clips[0]" in w for w in said) and any("clips[1]" in w for w in said)
    assert any(i["level"] == "error" and "color.correct" in i["message"] for i in issues)


def test_footage_is_a_clips_switch_never_the_projects():
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["project"]["color"] = {"lut": "filmic", "footage": True}
    comp["tracks"][0]["clips"] = [{"fill": "#000000", "duration": 1.0, "color": {"footage": "yes"}}]
    issues = comp_mod.validate(comp, exists=lambda p: True, media_info={})
    assert any(i["where"] == "project.color" and "set it on the clip" in i["message"] for i in issues)
    assert any("color.footage must be true or false" in i["message"] for i in issues)
