"""Edit sounds: the built-in set read from its folder, the person's own
folder (a file's kind from its name or its sounds.json, its anchor measured,
used where it is), the events of a timeline, where each sound is placed (its
hit on the event), and two real mixes. The sounds are made here: the
recipes of the image's own set have their own file."""

import asyncio
import json
import subprocess

import numpy as np
import pytest

import composition as comp_mod
import project
import shared
from conftest import HAVE_FFMPEG, same_path
from edit import sfx

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
SR = 48000


def _write(path, samples):
    import soundfile as sf
    sf.write(str(path), np.asarray(samples, dtype="float32"), SR)


def _burst(seconds: float, peak_at: float, freq: float = 1500.0) -> np.ndarray:
    """A tone that swells to its loudest at ``peak_at`` and falls away."""
    t = np.arange(int(seconds * SR)) / SR
    return 0.8 * np.exp(-((t - peak_at) / 0.03) ** 2) * np.sin(2 * np.pi * freq * t)


@pytest.fixture
def sounds(tmp_path, monkeypatch):
    """A built-in set of four sounds with its index, in a folder of the
    tool's own."""
    folder = tmp_path / "builtin-sounds"
    folder.mkdir()
    _write(folder / "whoosh-soft.wav", _burst(0.6, 0.25))
    _write(folder / "whoosh-fast.wav", _burst(0.4, 0.15))
    _write(folder / "click-soft.wav", _burst(0.1, 0.0, 3000))
    _write(folder / "pop-round.wav", _burst(0.2, 0.02, 800))
    (folder / "index.json").write_text(json.dumps({"sounds": [
        {"name": "whoosh-soft", "file": "whoosh-soft.wav", "kind": "whoosh", "anchor": 0.25, "duration": 0.6},
        {"name": "whoosh-fast", "file": "whoosh-fast.wav", "kind": "whoosh", "anchor": 0.15, "duration": 0.4},
        {"name": "click-soft", "file": "click-soft.wav", "kind": "click", "anchor": 0.0, "duration": 0.1},
        {"name": "pop-round", "file": "pop-round.wav", "kind": "pop", "anchor": 0.02, "duration": 0.2},
        {"name": "ghost", "file": "not-there.wav", "kind": "hit", "anchor": 0, "duration": 1},
    ]}))
    monkeypatch.setattr(sfx, "SOUNDS_DIR", str(folder))
    monkeypatch.setattr(shared, "_own_folders", [*shared._own_folders, str(folder)])
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    return folder


def _comp():
    """Four base clips of 2 s: a hard cut at 2, a 0.5 s fade into the third
    (it starts at 3.5) and a whip_pan preset at 5.5; two overlay clips."""
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [
        {"fill": "#101010", "duration": 2.0},
        {"fill": "#202020", "duration": 2.0},
        {"fill": "#303030", "duration": 2.0, "transition_in": {"type": "slideleft", "duration": 0.5}},
        {"fill": "#404040", "duration": 2.0, "transition_in": {"type": "whip_pan", "duration": 0.3}},
    ]
    comp["tracks"].append({"kind": "overlay", "clips": [
        {"fill": "#ffffff", "duration": 1.0, "start": 0.01, "label": "title"},
        {"fill": "#ffffff", "duration": 1.0, "start": 6.5, "label": "label"},
    ]})
    return comp


def _apply(comp, **op):
    return asyncio.run(project._apply_operations(comp, [{"type": "add_sound_design", **op}]))[0]


def _sfx_clips(comp):
    return [c for t in comp["tracks"] if t["kind"] == "audio" for c in t["clips"]]


# --- the set --------------------------------------------------------------------


def test_the_set_is_read_from_its_index(sounds):
    names = [(s["name"], s["kind"], s["anchor"]) for s in sfx.library()]
    assert names == [("whoosh-soft", "whoosh", 0.25), ("whoosh-fast", "whoosh", 0.15), ("click-soft", "click", 0.0),
                     ("pop-round", "pop", 0.02)], "an entry whose file is missing is left out"


def test_a_folder_with_no_index_is_read_by_its_file_names(sounds):
    (sounds / "index.json").unlink()
    (sounds / "notes.txt").write_text("x")
    assert [(s["name"], s["kind"], s["anchor"]) for s in sfx.library()] == [
        ("click-soft", "click", 0.0), ("pop-round", "pop", 0.0), ("whoosh-fast", "whoosh", 0.0),
        ("whoosh-soft", "whoosh", 0.0)]
    (sounds / "index.json").write_text("{broken")
    assert len(sfx.library()) == 4


def test_an_image_without_the_set_says_so_in_one_sentence(sounds, tmp_path, monkeypatch):
    monkeypatch.setattr(sfx, "SOUNDS_DIR", str(tmp_path / "missing"))
    assert sfx.library() == []
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"))
    assert line == f"error: add_sound_design: {sfx.NO_SOUNDS}"
    assert _sfx_clips(comp) == [] and not (tmp_path / "sfx").exists()


def test_a_sound_is_named_by_its_name_or_its_kind(sounds):
    lib = sfx.library()
    assert [s["name"] for s in sfx.pick(lib, "whoosh")] == ["whoosh-soft", "whoosh-fast"]
    assert [s["name"] for s in sfx.pick(lib, "whoosh-fast")] == ["whoosh-fast"]
    assert [s["name"] for s in sfx.pick(lib, ["pop", "whoosh-fast", "pop-round"])] == ["pop-round", "whoosh-fast"]
    with pytest.raises(ValueError, match="Kinds: click, pop, whoosh; names: whoosh-soft"):
        sfx.pick(lib, "explosion")
    with pytest.raises(ValueError):
        sfx.pick(lib, 5)


# --- the events -------------------------------------------------------------------


def test_the_events_of_a_timeline():
    comp = _comp()
    timeline = comp_mod.compute_timeline(comp)
    assert sfx.events(comp, timeline, list(sfx.EVENTS)) == [
        (0.01, "text"), (2.0, "cuts"), (3.75, "transitions"), (5.5, "transitions"), (6.5, "text")]
    assert sfx.events(comp, timeline, ["cuts"]) == [(2.0, "cuts")]
    assert sfx.events(comp, timeline, ["transitions"]) == [(3.75, "transitions"), (5.5, "transitions")]


# --- the op -----------------------------------------------------------------------


def test_each_sounds_hit_lands_on_its_event(sounds, tmp_path):
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "edit" / "sfx"), on=list(sfx.EVENTS))
    assert line == ("ok: placed 5 sound(s) (1 on cuts, 2 on transitions, 2 on text) on audio track 2; built-in, "
                    f"copied to {tmp_path}/edit/sfx: click-soft, pop-round, whoosh-fast, whoosh-soft")
    folder = f"{tmp_path}/edit/sfx"
    assert _sfx_clips(comp) == [
        {"src": f"{folder}/pop-round.wav", "start": 0.0, "gain_db": -14, "label": "sfx:pop-round", "sfx": "pop-round", "in": 0.01},
        {"src": f"{folder}/click-soft.wav", "start": 2.0, "gain_db": -14, "label": "sfx:click-soft", "sfx": "click-soft"},
        {"src": f"{folder}/whoosh-soft.wav", "start": 3.5, "gain_db": -14, "label": "sfx:whoosh-soft", "sfx": "whoosh-soft"},
        {"src": f"{folder}/whoosh-fast.wav", "start": 5.35, "gain_db": -14, "label": "sfx:whoosh-fast", "sfx": "whoosh-fast"},
        {"src": f"{folder}/pop-round.wav", "start": 6.48, "gain_db": -14, "label": "sfx:pop-round", "sfx": "pop-round"},
    ], "a whoosh starts its anchor before the event; a sound before 0 is cut at its head; whooshes rotate"
    assert sorted(p.name for p in (tmp_path / "edit" / "sfx").iterdir()) == [
        "click-soft.wav", "pop-round.wav", "whoosh-fast.wav", "whoosh-soft.wav"]
    assert (tmp_path / "edit" / "sfx" / "whoosh-soft.wav").read_bytes() == (sounds / "whoosh-soft.wav").read_bytes()


def test_a_plain_cut_is_silent_unless_the_call_names_cuts(sounds, tmp_path):
    """A sound on every cut is the person's choice, never the default."""
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"))
    assert "placed 4 sound(s) (2 on transitions, 2 on text)" in line
    assert not [c for c in _sfx_clips(comp) if c["sfx"].startswith("click")]


@pytest.mark.parametrize("soft", sorted(sfx.SOFT_TRANSITIONS))
def test_a_soft_transition_takes_no_whoosh(sounds, tmp_path, soft):
    known = comp_mod.XFADE_TRANSITIONS | set(comp_mod.XFADE_PRESET_TRANSITIONS) | set(comp_mod.PRESET_TRANSITIONS)
    assert soft in known, "a transition of the tool"
    comp = _comp()
    comp["tracks"][0]["clips"][2]["transition_in"]["type"] = soft
    line = _apply(comp, folder=str(tmp_path / "sfx"), on=["transitions"])
    assert "placed 1 sound(s) (1 on transitions)" in line, "the whip pan's alone"


def test_a_moment_takes_the_sound_it_names(sounds, tmp_path):
    """One sound at a second the call gives, alone or beside the events; an
    event near an asked moment gives way to it."""
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"), moments=[{"t": 3, "sound": "whoosh-fast"}])
    assert "placed 1 sound(s) (1 on moments)" in line
    assert [(c["sfx"], c["start"]) for c in _sfx_clips(comp)] == [("whoosh-fast", 2.85)], "its anchor, 0.15, lands on 3"
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"), on=["transitions"],
                  moments=[{"t": 3.6, "sound": "pop"}, {"t": 1.0, "sound": "click"}])
    assert "placed 3 sound(s) (2 on moments, 1 on transitions)" in line and "1 event(s) left silent" in line
    assert [c["sfx"] for c in _sfx_clips(comp)] == ["click-soft", "pop-round", "whoosh-soft"], "3.75 gave way to 3.6"


def test_a_sound_for_a_special_moment_is_taken_by_its_name_only(sounds):
    index = json.loads((sounds / "index.json").read_text())
    index["sounds"][0]["by_name"] = True
    (sounds / "index.json").write_text(json.dumps(index))
    lib = sfx.library()
    assert [s["name"] for s in sfx.pick(lib, "whoosh")] == ["whoosh-fast"]
    assert [s["name"] for s in sfx.pick(lib, "whoosh-soft")] == ["whoosh-soft"]


def test_the_clips_are_ordinary_and_the_composition_stays_valid(sounds, tmp_path):
    comp = _comp()
    _apply(comp, folder=str(tmp_path / "sfx"), on=list(sfx.EVENTS))
    present = {str(p) for p in (tmp_path / "sfx").iterdir()}
    issues = comp_mod.validate(comp, exists=lambda p: p in present)
    assert not [i for i in issues if i["level"] == "error"], issues
    assert not [i for i in issues if "unknown clip keys" in i["message"]]
    _, results = comp_mod.apply_operations(comp, [
        {"type": "update_clip", "track": 2, "index": 1, "patch": {"gain_db": -20, "start": 2.1}},
        {"type": "remove_clip", "track": 2, "index": 0}])
    assert all(r.startswith("ok:") for r in results), "each one is moved, turned down and removed like any clip"
    assert len(_sfx_clips(comp)) == 4


def test_a_sound_that_would_run_past_the_end_is_cut_there(sounds, tmp_path):
    comp = _comp()
    comp["tracks"][1]["clips"].append({"fill": "#ffffff", "duration": 0.1, "start": 7.4})
    _apply(comp, folder=str(tmp_path / "sfx"), on=["text"], min_gap=0)
    last = _sfx_clips(comp)[-1]
    assert last["start"] == 7.38 and last["out"] == pytest.approx(0.12, abs=0.011), "7.38 + 0.12 is the end, 7.5"


def test_the_call_chooses_the_events_and_the_sounds(sounds, tmp_path):
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"), on=["transitions"], sounds={"transitions": "whoosh-fast"},
                  gain_db=-9.5)
    assert "placed 2 sound(s) (2 on transitions)" in line
    assert [(c["label"], c["gain_db"]) for c in _sfx_clips(comp)] == [("sfx:whoosh-fast", -9.5)] * 2
    assert [p.name for p in (tmp_path / "sfx").iterdir()] == ["whoosh-fast.wav"], "only the sounds used are copied"


def test_sounds_closer_than_the_gap_and_past_the_most_are_left_out(sounds, tmp_path):
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"), on=list(sfx.EVENTS), min_gap=2.0)
    assert "placed 3 sound(s)" in line and "2 event(s) left silent (closer than 2s to another, or past max)" in line
    assert [c["start"] for c in _sfx_clips(comp)] == [0.0, 3.5, 6.48], "the events at 0.01, 3.75 and 6.5"
    comp = _comp()
    assert "placed 2 sound(s)" in _apply(comp, folder=str(tmp_path / "sfx"), max=2)


def test_a_second_run_replaces_the_first_on_the_same_track(sounds, tmp_path):
    comp = _comp()
    music = tmp_path / "music.wav"
    _write(music, _burst(8.0, 4.0, 220))
    bed = {"src": str(music), "start": 0, "duck": True}
    comp["tracks"].append({"kind": "audio", "clips": [dict(bed)]})
    _apply(comp, folder=str(tmp_path / "sfx"), on=list(sfx.EVENTS))
    comp["tracks"][0]["clips"].pop(1)
    line = _apply(comp, folder=str(tmp_path / "sfx"), on=["cuts", "transitions"])
    assert "on audio track 3" in line and "5 earlier sound clip(s) replaced" in line
    assert [t["kind"] for t in comp["tracks"]] == ["video", "overlay", "audio", "audio"], "no third audio track"
    assert comp["tracks"][2]["clips"] == [bed], "the music's own track is not touched"
    assert [c["label"] for c in comp["tracks"][3]["clips"]] == ["sfx:whoosh-soft", "sfx:whoosh-fast"]


def test_replace_false_keeps_the_earlier_sounds(sounds, tmp_path):
    comp = _comp()
    _apply(comp, folder=str(tmp_path / "sfx"), on=["cuts"])
    _apply(comp, folder=str(tmp_path / "sfx"), on=["text"], replace=False)
    assert [c["label"] for c in _sfx_clips(comp)] == ["sfx:pop-round", "sfx:click-soft", "sfx:pop-round"]


def test_the_ops_clips_are_known_by_their_key_not_their_label(sounds, tmp_path):
    """A clip of the person's own labelled "sfx:..." stays, and so does one
    of the op's whose key they removed: a second run replaces only the
    clips still marked sfx."""
    comp = _comp()
    _apply(comp, folder=str(tmp_path / "sfx"), on=["cuts", "text"])
    track = next(t for t in comp["tracks"] if t.get("kind") == "audio")
    del _sfx_clips(comp)[1]["sfx"]
    track["clips"].append({"src": str(tmp_path / "sfx" / "click-soft.wav"), "start": 7.0, "label": "sfx:mine"})
    line = _apply(comp, folder=str(tmp_path / "sfx"), on=["cuts"])
    assert "2 earlier sound clip(s) replaced" in line, line
    labels = sorted(c.get("label") for c in track["clips"])
    assert labels == ["sfx:click-soft", "sfx:click-soft", "sfx:mine"], "their click and the new one, no pop"
    assert [c["sfx"] for c in track["clips"] if "sfx" in c] == ["click-soft"]


def test_the_sfx_key_is_an_audio_clips_sound_name():
    comp = _comp()
    comp["tracks"].append({"kind": "audio", "clips": [{"src": "a.wav", "start": 0, "sfx": ""}]})
    comp["tracks"][1]["clips"][0]["sfx"] = "click-a"
    issues = comp_mod.validate(comp)
    assert sum("sfx marks an audio clip" in i["message"] for i in issues) == 2, issues
    assert len({t["kind"] for t in comp["tracks"]}) == 3 and len(comp["tracks"]) == 3


@pytest.mark.parametrize(("op", "said"), [
    ({}, "folder is needed"), ({"folder": " "}, "folder is a workspace folder"),
    ({"folder": "f", "library": 5}, "library is a workspace folder"),
    ({"folder": "f", "on": ["beats"]}, "on is a list of cuts, transitions, text"),
    ({"folder": "f", "on": []}, "on is a list of"),
    ({"folder": "f", "gain_db": 40}, "gain_db is a number from -60 to 12"),
    ({"folder": "f", "gain_db": True}, "gain_db is a number"),
    ({"folder": "f", "min_gap": -1}, "min_gap is a number of seconds"),
    ({"folder": "f", "max": 0}, "max is a whole number from 1 to 500"),
    ({"folder": "f", "sounds": {"beats": "click"}}, "sounds is an object with keys from"),
    ({"folder": "f", "on": "cuts", "sounds": {"cuts": "kaboom"}}, "no sound is named or is of kind 'kaboom'"),
    ({"folder": "f", "moments": {"t": 1, "sound": "pop"}}, "moments is a list of"),
    ({"folder": "f", "moments": [{"t": 1}]}, "moments is a list of"),
    ({"folder": "f", "moments": [{"t": -1, "sound": "pop"}]}, "moments is a list of"),
    ({"folder": "f", "moments": [{"t": 1, "sound": "kaboom"}]}, "no sound is named or is of kind 'kaboom'"),
    ({"folder": "f", "moments": [{"t": 99, "sound": "pop"}]}, "a moment at 99 s is past the end of the timeline (7.5 s)"),
])
def test_a_call_the_op_cannot_read_fails_with_the_reason_and_changes_nothing(sounds, op, said):
    comp = _comp()
    before = json.dumps(comp)
    line = _apply(comp, **op)
    assert line.startswith("error: add_sound_design: ") and said in line
    assert json.dumps(comp) == before


def test_a_timeline_with_nothing_to_mark_says_so(sounds, tmp_path):
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"fill": "#101010", "duration": 2.0}]
    before = json.dumps(comp)
    line = _apply(comp, folder=str(tmp_path / "sfx"))
    assert line == ("error: add_sound_design: the timeline has no place for a sound on transitions or text "
                    "(a plain cut takes one only when on names cuts, and a soft transition takes none)")
    assert json.dumps(comp) == before and not (tmp_path / "sfx").exists()


def test_a_broken_composition_is_fixed_first(sounds, tmp_path):
    comp = _comp()
    comp["tracks"][0]["clips"].append({"src": str(tmp_path / "missing.mp4"), "in": 0, "out": 1})
    line = _apply(comp, folder=str(tmp_path / "sfx"))
    assert line == ("error: add_sound_design: the composition has an error to fix first: a file it names is "
                    "not there (missing.mp4)")
    assert _sfx_clips(comp) == [] and len(comp["tracks"]) == 2


def test_the_copies_are_judged_as_writes_for_the_session(sounds, tmp_path, monkeypatch):
    asked = []

    async def judge(path, writing=False):
        asked.append((path.rsplit("/", 1)[-1], writing))
        if writing and "forbidden" in path:
            raise ValueError("Cannot open 'forbidden': not this session's folder")
        return path
    monkeypatch.setattr(shared, "_resolve_path", judge)
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "forbidden"), on=["cuts"])
    assert line == "error: add_sound_design: Cannot open 'forbidden': not this session's folder"
    assert _sfx_clips(comp) == [] and ("click-soft.wav", True) in asked
    assert not (tmp_path / "forbidden").exists()


def test_the_op_is_in_edit_compositions_description():
    import server
    described = next(t for t in server.TOOLS if t.name == "edit_composition").description
    assert "add_sound_design {folder?:" in described and "sfx:<name>" in described
    assert "library?: a workspace folder of the person's own sounds" in described
    assert all(kind in described for kind in sfx.KINDS)


# --- one real mix -------------------------------------------------------------------


def _loudness_around(path, when: float, band: tuple[int, int]) -> float:
    """The level of ``band`` Hz in the 80 ms around ``when``, in dB."""
    from fftools import FFMPEG
    raw = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1",  # noqa: S603
                          "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, check=True, timeout=120).stdout
    samples = np.frombuffer(raw, dtype="<f4")
    piece = samples[int((when - 0.04) * SR): int((when + 0.04) * SR)]
    spectrum = np.abs(np.fft.rfft(piece * np.hanning(len(piece))))
    freqs = np.fft.rfftfreq(len(piece), 1 / SR)
    return float(20 * np.log10(spectrum[(freqs >= band[0]) & (freqs <= band[1])].max() + 1e-9))


@needs_ffmpeg
def test_one_real_mix_carries_each_sound_at_its_event(sounds, tmp_path):
    """A silent timeline with the sounds placed renders with a click on the
    cut at 2 s and the whoosh's peak on the fade's middle at 3.75 s."""
    import renderer
    comp = _comp()
    comp["tracks"].pop(1)
    comp["tracks"][0]["clips"].pop()
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    _apply(comp, folder=str(tmp_path / "sfx"), on=["cuts", "transitions"], gain_db=0)
    path = tmp_path / "mix.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / "mix.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="preview", output_path=str(out)))
    assert _loudness_around(out, 2.02, (2800, 3200)) > _loudness_around(out, 1.0, (2800, 3200)) + 30
    peak, before = _loudness_around(out, 3.75, (1400, 1600)), _loudness_around(out, 3.5, (1400, 1600))
    assert peak > before + 20, "the whoosh peaks on the event, not where its file starts"
    assert peak > _loudness_around(out, 4.5, (1400, 1600)) + 30


# --- the person's own sounds ------------------------------------------------------


@pytest.mark.parametrize(("name", "kind"), [
    ("Whoosh 01.wav", "whoosh"), ("big_swoosh.wav", "whoosh"), ("cinematic-riser-long.wav", "riser"),
    ("Rise 3.mp3", "riser"), ("swish.wav", "swish"), ("HIT_heavy.wav", "hit"), ("impact02.flac", "hit"),
    ("sub boom.wav", "hit"), ("ui-click.wav", "click"), ("clicks.wav", "click"), ("pop.wav", "pop"),
    ("camera shutter.wav", "shutter"), ("Camera.wav", "shutter"), ("whooshes.wav", "whoosh"),
    ("white-noise.wav", None), ("popular.wav", None), ("architect.wav", None), ("track07.wav", None),
    ("sunrise.wav", None), ("clickbait.wav", None),
])
def test_a_files_kind_is_a_whole_word_of_its_name(name, kind):
    assert sfx.kind_of_name(name) == kind


def test_camera_names_a_shutter_only_when_no_other_kind_does():
    assert sfx.kind_of_name("camera-move-whoosh.wav") == "whoosh"
    assert sfx.kind_of_name("Camera Click.wav") == "click"
    assert sfx.kind_of_name("camera.wav") == sfx.kind_of_name("camera shutter 2.wav") == "shutter"


def test_a_big_library_says_what_it_left_out(sounds, tmp_path, monkeypatch):
    """Past 500 sound files the rest are named as a count, a subfolder is
    said not to be read, and a folder past the entry cap gets a sentence of
    its own."""
    monkeypatch.setattr(sfx, "LIBRARY_MAX_FILES", 3)
    monkeypatch.setattr(sfx, "LIBRARY_MAX_ENTRIES", 12)
    lib = tmp_path / "lib"
    (lib / "more").mkdir(parents=True)
    for name in ("a-click.wav", "b-click.wav", "c-click.wav", "z-whoosh.wav", "zz-pop.wav"):
        _write(lib / name, _burst(0.2, 0.05))
    known, unknown, notes = asyncio.run(sfx.own_sounds(str(lib)))
    assert [k["file"] for k in known] == ["a-click.wav", "b-click.wav", "c-click.wav"]
    assert notes == [f"the first 3 sound files of {lib} by name were read, 2 were left out",
                     f"the subfolders of {lib} are not read"]
    line = _apply(_comp(), folder=str(tmp_path / "sfx"), library=str(lib), on=["cuts"])
    assert line.endswith(f"; the first 3 sound files of {lib} by name were read, 2 were left out; "
                         f"the subfolders of {lib} are not read"), line
    for i in range(12):
        (lib / f"n{i}.txt").write_text("x")
    with pytest.raises(ValueError, match=f"library '{lib}' holds more than 12 entries: put the sounds for this "
                                         "edit in a folder of their own"):
        asyncio.run(sfx.own_sounds(str(lib)))


def test_the_first_kind_word_in_a_name_decides():
    assert sfx.kind_of_name("riser into hit.wav") == "riser"
    assert sfx.kind_of_name("hit after riser.wav") == "hit"


def test_a_sounds_json_is_read_in_both_shapes_and_only_what_is_sound():
    listed = sfx._named_in_json({"sounds": [{"file": "a.wav", "kind": "hit", "anchor": 0.01},
                                            {"file": "b.wav", "kind": "laser"}, {"file": 7, "kind": "pop"}, "x"]})
    assert listed == {"a.wav": {"kind": "hit", "anchor": 0.01}, "b.wav": {}}
    mapped = sfx._named_in_json({"c.wav": {"kind": "riser"}, "d.wav": {"anchor": -1}, "e.wav": {"anchor": True},
                                 "f.wav": "pop"})
    assert mapped == {"c.wav": {"kind": "riser"}, "d.wav": {}, "e.wav": {}}
    assert sfx._named_in_json([1, 2]) == {} and sfx._named_in_json("x") == {}


@pytest.mark.parametrize(("kind", "anchor"), [("hit", 0.3), ("click", 0.3), ("pop", 0.3), ("shutter", 0.3),
                                              ("whoosh", 0.3), ("swish", 0.3), ("riser", 0.355)])
def test_a_measured_anchor_is_the_loudest_moment_and_a_risers_is_its_end(kind, anchor):
    """A riser's anchor is the end of its last loud part: the burst at 0.3 s
    falls 30 dB under its peak 55 ms later."""
    got, duration = sfx.measured_anchor(kind, _burst(1.0, 0.3), SR)
    assert got == pytest.approx(anchor, abs=0.006) and duration == 1.0


def test_a_riser_lands_where_it_ends_not_where_its_file_does():
    t = np.arange(SR * 2) / SR
    build = np.where(t < 1.5, np.sin(2 * np.pi * 300 * t) * (t / 1.5) ** 2, 0.0)
    reverb = build + np.where(t >= 1.5, 0.002 * np.sin(2 * np.pi * 300 * t), 0.0)
    assert sfx.measured_anchor("riser", build, SR)[0] == pytest.approx(1.5, abs=0.006), "a tail of silence"
    assert sfx.measured_anchor("riser", reverb, SR)[0] == pytest.approx(1.5, abs=0.006), "a quiet tail, 54 dB down"
    loud_to_the_end = np.sin(2 * np.pi * 300 * t) * (t / 2.0) ** 2
    assert sfx.measured_anchor("riser", loud_to_the_end, SR) == (2.0, 2.0)


def test_an_empty_sound_measures_to_nothing():
    assert sfx.measured_anchor("hit", [], SR) == (0.0, 0.0)


@pytest.fixture
def studio(tmp_path):
    """A folder of the person's own sounds: two whooshes and a hit by their
    names, a riser named in sounds.json, and two files whose kind nothing
    tells."""
    folder = tmp_path / "studio sounds"
    folder.mkdir()
    _write(folder / "Whoosh big.wav", _burst(0.8, 0.5, 700))
    _write(folder / "whoosh-small.wav", _burst(0.4, 0.1, 900))
    _write(folder / "IMPACT 01.wav", _burst(0.5, 0.02, 200))
    _write(folder / "tension_04.wav", _burst(1.5, 1.4, 400))
    _write(folder / "ambience.wav", _burst(1.0, 0.5, 300))
    _write(folder / "take 12.wav", _burst(0.2, 0.1, 300))
    (folder / "notes.txt").write_text("licensed")
    (folder / "sounds.json").write_text(json.dumps({"tension_04.wav": {"kind": "riser"},
                                                    "IMPACT 01.wav": {"anchor": 0.25}}))
    return folder


needs_ffmpeg_here = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


@needs_ffmpeg_here
def test_the_persons_own_sounds_are_used_where_they_are_and_win_their_kind(sounds, studio, tmp_path):
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"), library=str(studio), on=list(sfx.EVENTS))
    assert line == (
        "ok: placed 5 sound(s) (1 on cuts, 2 on transitions, 2 on text) on audio track 2; "
        f"from {studio}, used where they are: Whoosh big, whoosh-small; "
        f"built-in, copied to {tmp_path}/sfx: click-soft, pop-round; "
        f"not used from {studio}, their kind is not in their name: ambience.wav, take 12.wav "
        "(put the kind in the file's name, or name it in a sounds.json there)")
    clips = _sfx_clips(comp)
    theirs = [c for c in clips if "hoosh" in c["src"]]
    assert [c["src"] for c in theirs] == [f"{studio}/Whoosh big.wav", f"{studio}/whoosh-small.wav"]
    assert [c["start"] for c in theirs] == pytest.approx([3.25, 5.4], abs=0.006), "their anchors were measured"
    assert sorted(p.name for p in (tmp_path / "sfx").iterdir()) == ["click-soft.wav", "pop-round.wav"]
    assert not list(studio.glob("*.partial")) and len(list(studio.iterdir())) == 8, "nothing is written in their folder"
    present = {str(p) for p in (tmp_path / "sfx").iterdir()} | {str(p) for p in studio.iterdir()}
    assert not [i for i in comp_mod.validate(comp, exists=lambda p: p in present) if i["level"] == "error"]


def test_one_sound_of_theirs_takes_its_whole_kind():
    """Their one whoosh is every whoosh: no built-in variant rotates in
    behind it. A name both sets have is theirs too."""
    theirs = {"name": "Whoosh big", "file": "Whoosh big.wav", "kind": "whoosh", "own": True}
    same_name = {"name": "click-soft", "file": "click-soft.wav", "kind": "pop", "own": True}
    built_in = [{"name": "whoosh-soft", "file": "whoosh-soft.wav", "kind": "whoosh"},
                {"name": "click-soft", "file": "click-soft.wav", "kind": "click"}]
    everything = [theirs, same_name, *built_in]
    assert sfx.pick(everything, "whoosh") == [theirs]
    assert sfx.pick(everything, "click-soft") == [same_name]
    assert sfx.pick(everything, "click") == [built_in[1]], "a kind they do not have stays the built-in one"
    assert sfx.pick(everything, "whoosh-soft") == [built_in[0]], "a built-in sound can still be named"


@needs_ffmpeg_here
def test_both_transitions_get_their_one_whoosh(sounds, tmp_path):
    folder = tmp_path / "lib"
    folder.mkdir()
    _write(folder / "whoosh.wav", _burst(0.4, 0.1, 900))
    comp = _comp()
    line = _apply(comp, library=str(folder), on=["transitions"])
    assert line == f"ok: placed 2 sound(s) (2 on transitions) on audio track 2; from {folder}, used where they are: whoosh"
    assert [c["src"] for c in _sfx_clips(comp)] == [f"{folder}/whoosh.wav"] * 2


@needs_ffmpeg_here
def test_an_anchor_past_the_end_of_their_file_is_its_end(sounds, tmp_path):
    """A sounds.json that names an anchor of 9 s for a file of 0.4 s: the
    sound ends on its event, it does not start 9 s before it."""
    folder = tmp_path / "lib"
    folder.mkdir()
    _write(folder / "whoosh.wav", _burst(0.4, 0.1, 900))
    (folder / "sounds.json").write_text(json.dumps({"whoosh.wav": {"anchor": 9.0}}))
    comp = _comp()
    assert _apply(comp, library=str(folder), on=["transitions"]).startswith("ok: placed 2")
    assert [(c["start"], c.get("in")) for c in _sfx_clips(comp)] == [(3.35, None), (5.1, None)]


@needs_ffmpeg_here
def test_a_kind_from_sounds_json_and_an_anchor_given_there(sounds, studio, tmp_path):
    comp = _comp()
    line = _apply(comp, library=str(studio), on=["transitions", "cuts"],
                  sounds={"transitions": "riser", "cuts": "IMPACT 01"})
    assert "used where they are: IMPACT 01, tension_04" in line and "built-in" not in line
    starts = [(c["label"], c["start"]) for c in _sfx_clips(comp)]
    assert starts == [("sfx:IMPACT 01", 1.75), ("sfx:tension_04", 2.295), ("sfx:tension_04", 4.045)], (
        "the json's anchor of 0.25 for the hit, not the measured 0.02; a riser's loud part ends on its "
        "event (3.75 and 5.5, less the 1.455 s it takes to fade)")
    assert not (tmp_path / "sfx").exists(), "no folder is needed when every sound is their own"


@needs_ffmpeg_here
def test_with_only_their_sounds_no_folder_and_no_built_in_set_are_needed(sounds, studio, tmp_path, monkeypatch):
    monkeypatch.setattr(sfx, "SOUNDS_DIR", str(tmp_path / "no-built-in-set"))
    comp = _comp()
    line = _apply(comp, library=str(studio), on=["transitions"])
    assert line.startswith("ok: placed 2 sound(s) (2 on transitions)")
    comp = _comp()
    assert "no sound is named or is of kind 'click'. Kinds: hit, riser, whoosh" in _apply(
        comp, library=str(studio), on=["cuts"])


def test_a_built_in_sound_needs_the_folder_only_when_one_is_placed(sounds, studio):
    comp = _comp()
    before = json.dumps(comp)
    line = _apply(comp, library=str(studio))
    assert line.startswith("error: add_sound_design: folder is needed: a workspace folder the built-in sounds")
    assert json.dumps(comp) == before


def test_a_library_with_nothing_usable_says_so(sounds, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    _write(empty / "ambience.wav", _burst(0.2, 0.1))
    comp = _comp()
    line = _apply(comp, folder=str(tmp_path / "sfx"), library=str(empty))
    assert line.startswith("ok: placed 4") and "not used from" in line and "ambience.wav" in line
    monkeypatch.setattr(sfx, "SOUNDS_DIR", str(tmp_path / "none"))
    assert _apply(_comp(), library=str(empty)) == (
        f"error: add_sound_design: library '{empty}' holds no sound whose kind is known, and the built-in "
        "sounds are not in this image")
    assert "is not a folder the tool can list" in _apply(_comp(), library=str(tmp_path / "missing"))


def test_their_folder_and_each_file_used_are_judged_for_the_session(sounds, studio, tmp_path, monkeypatch):
    asked = []

    async def judge(path, writing=False):
        asked.append((path.rsplit("/", 1)[-1], writing))
        if path.endswith("whoosh-small.wav"):
            raise ValueError("Cannot open 'whoosh-small.wav': not this session's file")
        return path
    monkeypatch.setattr(shared, "_resolve_path", judge)
    comp = _comp()
    before = json.dumps(comp)
    line = _apply(comp, library=str(studio), on=["transitions"])
    assert line == "error: add_sound_design: Cannot open 'whoosh-small.wav': not this session's file"
    assert json.dumps(comp) == before
    assert ("studio sounds", False) in asked and ("sounds.json", False) in asked and ("Whoosh big.wav", False) in asked
    assert not [name for name, writing in asked if writing], "none of their files is ever opened to write"


def test_a_link_in_their_folder_is_not_followed(sounds, tmp_path):
    outside = tmp_path / "elsewhere-whoosh.wav"
    _write(outside, _burst(0.3, 0.1))
    folder = tmp_path / "lib"
    folder.mkdir()
    (folder / "whoosh-link.wav").symlink_to(outside)
    known, unknown, notes = asyncio.run(sfx.own_sounds(str(folder)))
    assert known == [] and unknown == [] and notes == []


@needs_ffmpeg
def test_one_real_mix_with_the_persons_own_folder(sounds, studio, tmp_path):
    """Their whoosh, whose loudest moment is half a second into its file,
    peaks on the fade's middle at 3.75 s: its anchor was measured."""
    import renderer
    comp = _comp()
    comp["tracks"].pop(1)
    comp["tracks"][0]["clips"].pop()
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    line = _apply(comp, library=str(studio), on=["transitions"], sounds={"transitions": "Whoosh big"}, gain_db=0)
    assert line.startswith("ok: placed 1 sound(s)")
    path = tmp_path / "mix.vproj.json"
    comp_mod.save_composition(str(path), comp)
    out = tmp_path / "mix.mp4"
    asyncio.run(renderer.render_composition(str(path), same_path, mode="preview", output_path=str(out)))
    peak = _loudness_around(out, 3.75, (600, 800))
    assert peak > _loudness_around(out, 3.3, (600, 800)) + 20 and peak > _loudness_around(out, 4.2, (600, 800)) + 20
