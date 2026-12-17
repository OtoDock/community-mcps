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
