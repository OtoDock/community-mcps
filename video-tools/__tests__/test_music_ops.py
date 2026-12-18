"""Cutting to music: the bar grid, cuts snapped to it, and a bed arranged
from a track's bars (edit/music.py)."""

import asyncio
import json
import subprocess

import pytest

from conftest import HAVE_FFMPEG, same_path

import composition as comp_mod
import project
import shared
from analysis import bars_of
from edit import music


def test_the_downbeat_is_the_phase_with_the_strongest_onsets():
    beats = [0.5 * n for n in range(12)]
    strengths = [1, 1, 5, 1] * 3            # the third beat of every four lands hardest
    assert bars_of(beats, strengths) == [1.0, 3.0, 5.0]
    assert bars_of([0.0, 0.5], [1, 2]) == [0.0, 0.5]


def _fills(*durations):
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"fill": "#000000", "duration": d} for d in durations]
    return comp


def test_cuts_snap_to_the_nearest_beat_within_the_tolerance():
    comp = _fills(1.1, 1.0, 1.3, 1.0)       # cuts at 1.1, 2.1, 3.4
    lines = music.snap_cuts(comp, [0.0, 1.0, 2.0, 3.0, 4.0], 0.12, {})
    starts = [e["start"] for e in comp_mod.compute_timeline(comp, {})["base"]]
    # 1.1 → 1.0; the next cut follows it onto 2.0; 3.3 is 0.3 from any beat
    # and stays.
    assert starts == [0.0, 1.0, 2.0, pytest.approx(3.3)]
    assert lines == ["cut 1: 1.10s → 1.00s (-0.10s)"]


def test_a_media_clip_is_trimmed_only_within_its_footage():
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2.9},
                                  {"fill": "#000000", "duration": 1}]
    lines = music.snap_cuts(comp, [3.0], 0.12, {"a.mp4": {"duration": 2.95}})
    assert comp["tracks"][0]["clips"][0]["out"] == 2.9
    assert lines == ["cut 1 at 2.90s kept: the clip before it has no more footage for +0.10s"]


def _sidecar(path, beats, bars):
    path.with_name(path.stem + ".analysis.json").write_text(json.dumps(
        {"audio": {"beats": beats, "bars": bars, "tempo_bpm": 120}}))


def _edit(monkeypatch, comp_path, ops):
    monkeypatch.setattr(project, "_resolve_path", same_path)
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    return asyncio.run(project.handle_edit_composition({"path": str(comp_path), "operations": ops}))


def test_snap_to_beats_reads_the_musics_grid_and_says_each_move(tmp_path, monkeypatch):
    song = tmp_path / "song.wav"
    song.write_bytes(b"")
    _sidecar(song, [0.5 * n for n in range(20)], [2.0 * n for n in range(5)])
    comp = _fills(1.9, 2.15, 1.0)
    comp["tracks"].append({"kind": "audio", "clips": [{"src": str(song), "start": 0.0}]})
    path = tmp_path / "cut.vproj.json"
    comp_mod.save_composition(str(path), comp)
    answer = _edit(monkeypatch, path, [{"op": "snap_to_beats", "grid": "bar"}])
    # 1.9 → 2.0; the next cut follows to 4.17, 0.17 from the bar at 4.0: it stays.
    assert "ok: snapped 1 cut(s) to the music's bars (within 0.12s)" in answer
    assert "cut 1: 1.90s → 2.00s (+0.10s)" in answer
    saved = comp_mod.load_composition(str(path))
    assert saved["tracks"][0]["clips"][0]["duration"] == 2.0
    missing = tmp_path / "other.wav"
    missing.write_bytes(b"")
    answer = _edit(monkeypatch, path, [{"op": "snap_to_beats", "music": str(missing)}])
    assert "error: snap_to_beats:" in answer          # no analysis, and no sound to track


def _clicks(path, seconds):
    """A click every half second: 120 BPM, a bar line every two seconds."""
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='if(lt(mod(t,0.5),0.004),0.9,0)':s=48000:d={seconds}",
                    str(path)], check=True, timeout=60)


def _onsets(path) -> list[float]:
    import wave

    import numpy as np
    with wave.open(str(path)) as w:
        rate = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).reshape(-1, w.getnchannels())
    loud = np.abs(x[:, 0].astype(float)) > 0.4 * 32767
    starts = np.flatnonzero(loud[1:] & ~loud[:-1]) + 1
    return [round(i / rate, 3) for i in starts]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_an_arranged_bed_keeps_the_musics_beat_across_its_joins(tmp_path, monkeypatch):
    song = tmp_path / "clicks.wav"
    _clicks(song, 8)
    _sidecar(song, [0.5 * n for n in range(16)], [0.0, 2.0, 4.0, 6.0])
    path = tmp_path / "cut.vproj.json"
    comp_mod.save_composition(str(path), _fills(12.0))
    _edit(monkeypatch, path, [{"op": "arrange_music", "src": str(song), "from_bar": 1,
                               "to_bar": 3, "length": 12}])
    onsets = [t for t in _onsets(tmp_path / "clicks.bed-1-3-12s.wav") if t < 12 - music.END_FADE_S]
    # Three loops of bars 1 to 3 (2.0 to 6.0 s): a click every half second,
    # across the joins at 4 and 8 s too.
    assert len(onsets) >= 20
    assert all(abs(b - a - 0.5) < 0.004 for a, b in zip(onsets, onsets[1:])), onsets


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_music_with_no_analysis_beside_it_is_tracked_in_the_call(tmp_path, monkeypatch):
    song = tmp_path / "clicks.wav"
    _clicks(song, 12)
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    monkeypatch.setattr(shared, "_read_beside", lambda path: asyncio.sleep(0, None))
    audio = asyncio.run(music._grid(str(song)))
    beats = audio["beats"]
    assert len(beats) > 10 and all(abs(b - a - 0.5) < 0.06 for a, b in zip(beats, beats[1:]))
    assert audio["bars"] and not list(tmp_path.glob("*.analysis.json"))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_snap_never_runs_a_clip_with_an_out_past_its_footage(tmp_path, monkeypatch):
    from fftools import FFMPEG
    clip = tmp_path / "three.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=30:duration=3", "-pix_fmt", "yuv420p", str(clip)],
                   check=True, timeout=60)
    song = tmp_path / "song.wav"
    song.write_bytes(b"")
    _sidecar(song, [0.5 * n for n in range(6)] + [3.1], [0.0, 2.0])
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(clip), "in": 0, "out": 2.95},
                                  {"fill": "#000000", "duration": 1.0}]
    comp["tracks"].append({"kind": "audio", "clips": [{"src": str(song), "start": 0.0}]})
    path = tmp_path / "cut.vproj.json"
    comp_mod.save_composition(str(path), comp)
    answer = _edit(monkeypatch, path, [{"op": "snap_to_beats", "tolerance": 0.2}])
    assert comp_mod.load_composition(str(path))["tracks"][0]["clips"][0]["out"] == 2.95, answer


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_arrange_music_loops_bars_into_a_bed_of_the_length_asked(tmp_path, monkeypatch):
    from fftools import FFMPEG, FFPROBE
    song = tmp_path / "song.wav"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=220:duration=8", "-ar", "48000", str(song)], check=True, timeout=60)
    _sidecar(song, [0.5 * n for n in range(16)], [0.0, 2.0, 4.0, 6.0])
    path = tmp_path / "cut.vproj.json"
    comp_mod.save_composition(str(path), _fills(10.0))
    answer = _edit(monkeypatch, path, [{"op": "arrange_music", "src": str(song), "from_bar": 1,
                                        "to_bar": 3, "length": 10}])
    bed = tmp_path / "song.bed-1-3-10s.wav"
    assert f"ok: music bed {bed}: bars 1–3 (4.00s) looped 3× to 10s" in answer
    seconds = float(subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                                    "-of", "csv=p=0", str(bed)], capture_output=True, text=True,
                                   check=True).stdout)
    assert seconds == pytest.approx(10.0, abs=0.02)
    audio = [t for t in comp_mod.load_composition(str(path))["tracks"] if t["kind"] == "audio"]
    assert audio[0]["clips"] == [{"src": str(bed), "start": 0.0}]
    refused = _edit(monkeypatch, path, [{"op": "arrange_music", "src": str(song), "from_bar": 3,
                                         "to_bar": 1, "length": 10}])
    assert "from_bar and to_bar must be" in refused
