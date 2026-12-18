"""DJ moves at a join (edit/djmoves.py): the rules, the clips' sound
written with the moves in it, the file a render reads in place of each
clip's source sound, its cache, the beat it lands on and the overlap of a
transition."""

import asyncio
import copy
import json
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from conftest import HAVE_FFMPEG, same_path

import compiler
import composition as comp_mod
import renderer
import slowmo
from edit import djmoves
from edit import djmoves_dsp as dsp

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
SR = dsp.SR
MEDIA = {"a.mp4": {"duration": 6.0, "has_video": True, "has_audio": True},
         "b.mp4": {"duration": 6.0, "has_video": True, "has_audio": True},
         "quiet.mp4": {"duration": 6.0, "has_video": True, "has_audio": False}}


def _comp(spec=None, *, b=None, a=None, more=()):
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    clip_b = {"src": "b.mp4", "in": 1.0, "out": 4.0, **(b or {})}
    if spec is not None:
        clip_b["audio_transition"] = spec
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 1.0, "out": 4.0, **(a or {})}, clip_b, *more]
    return comp


def _issues(comp, level=None):
    found = comp_mod.validate(comp, media_info=MEDIA, exists=lambda p: True)
    return [i for i in found if level is None or i["level"] == level]


@pytest.mark.parametrize(("spec", "message"), [
    ("rewind", 'audio_transition is {"type"'),
    ({"type": "scratch"}, 'audio_transition is {"type"'),
    ({"type": "rewind", "speed": 2}, "unknown audio_transition keys ['speed']"),
    ({"type": "rewind", "length": 0.5, "beats": 2}, "give length (seconds) or beats, not both"),
    ({"type": "rewind", "length": 5}, "length must be 0.1–3 seconds"),
    ({"type": "echo_out", "beats": 1.25}, "beats must be 0.5–8, in halves"),
])
def test_a_bad_move_is_said(spec, message):
    assert any(message in i["message"] for i in _issues(_comp(spec), "error")), _issues(_comp(spec))


def test_a_good_move_says_nothing():
    for kind in djmoves.TYPES:
        assert not _issues(_comp({"type": kind})), kind
    assert not _issues(_comp({"type": "echo_out", "beats": 2.5}))


def test_a_move_belongs_on_a_base_clip_after_another():
    comp = _comp()
    comp["tracks"].append({"kind": "audio", "clips": [
        {"src": "a.mp4", "start": 0, "audio_transition": {"type": "rewind"}}]})
    assert any("audio_transition is a base clip's" in i["message"] for i in _issues(comp, "error"))
    first = _comp()
    first["tracks"][0]["clips"][0]["audio_transition"] = {"type": "rewind"}
    assert any("the first clip has no clip before it" in i["message"] for i in _issues(first, "error"))
    filled = _comp({"type": "rewind"})
    filled["tracks"][0]["clips"][0] = {"fill": "#000000", "duration": 2}
    assert any("the clip before it has no sound" in i["message"] for i in _issues(filled, "warning"))
    assert any("this clip has no sound" in i["message"]
               for i in _issues(_comp({"type": "rewind"}, b={"src": "quiet.mp4"}), "warning"))


def test_a_move_under_a_voice_is_warned():
    voiced = _comp({"type": "filter_swap"}, b={"audio": {"denoise": "voice"}})
    assert any("chops its words" in i["message"] for i in _issues(voiced, "warning"))
    comp = _comp({"type": "filter_swap"})
    comp["tracks"].append({"kind": "audio", "clips": [
        {"src": "a.mp4", "start": 2.5, "in": 0, "out": 1, "audio": {"eq": {"preset": "voice"}}}]})
    assert any("a voice-over plays across this join" in i["message"] for i in _issues(comp, "warning"))
    comp["tracks"][-1]["clips"][0]["start"] = 4.5
    assert not _issues(comp)


# --- the sound -----------------------------------------------------------------


@pytest.fixture
def cache(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("cache")
    monkeypatch.setattr(slowmo, "CACHE_DIR", folder)
    from shared import own_folder
    own_folder(folder)
    return folder


@pytest.fixture
def sources(tmp_path):
    """Two 6 s clips of pink noise, each its own, with a picture."""
    from fftools import FFMPEG

    out = {}
    for name, seed in (("a", 1), ("b", 2)):
        path = tmp_path / f"{name}.mkv"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=gray:s=160x90:r=30:d=6", "-f", "lavfi", "-i",
                        f"anoisesrc=color=pink:seed={seed}:duration=6:sample_rate=48000:amplitude=0.3",
                        "-f", "lavfi", "-i",
                        f"anoisesrc=color=pink:seed={seed + 10}:duration=6:sample_rate=48000:amplitude=0.3",
                        "-filter_complex", "[1:a][2:a]amerge=inputs=2[s]", "-map", "0:v", "-map", "[s]",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le", "-shortest",
                        str(path)], check=True, timeout=60)
        out[name] = str(path)
    return out


def _real(sources, spec=None, **kw):
    comp = _comp(spec, **kw)
    for clip in comp["tracks"][0]["clips"]:
        if clip.get("src") in ("a.mp4", "b.mp4"):
            clip["src"] = sources[clip["src"][0]]
    return comp


async def _prepared(comp):
    resolved, media_info, issues = await renderer.prepare(comp, same_path)
    assert not [i for i in issues if i["level"] == "error"], issues
    resolved = renderer.speedramp_mod.expand_composition(resolved, media_info)
    notes: list = []
    await djmoves.prepare(resolved, media_info, issues=notes)
    return resolved, media_info, notes


def _plain_sound(clip, media_info, timeline_dur=None):
    """The clip's sound as the live chain plays it."""
    from fftools import FFMPEG

    filters = compiler.base_audio_filters(clip, media_info, timeline_dur=timeline_dur) + [compiler._AUDIO_NORM]
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", clip["src"], "-map", "0:a:0", "-af", ",".join(filters),
                          "-f", "f32le", "-"], capture_output=True, check=True, timeout=60).stdout
    return np.frombuffer(raw, np.float32).reshape(-1, 2)


def _written(clip):
    data, rate = sf.read(clip["_join_audio"]["src"], dtype="float32", always_2d=True)
    assert rate == SR
    return data


@needs_ffmpeg
@pytest.mark.parametrize("kind", djmoves.TYPES)
def test_each_clip_is_written_whole_and_plays_as_it_is_outside_the_move(sources, cache, kind):
    beats = None if kind != "echo_out" else {"beats": [1.0 + 0.5 * k for k in range(10)],
                                              "bars": [1.0 + 2 * k for k in range(3)]}
    if beats:
        _sidecar(sources["a"], beats)
    resolved, media_info, notes = asyncio.run(_prepared(_real(sources, {"type": kind})))
    a, b = comp_mod.base_track(resolved)["clips"]
    # The join into b is the move's own: the render leaves its cut unfaded.
    assert b["_join_audio"].get("head") and not a["_join_audio"].get("head")
    wa, wb = _written(a), _written(b)
    assert len(wa) == len(wb) == 3 * SR
    pa, pb = _plain_sound(a, media_info), _plain_sound(b, media_info)
    reach = {"filter_swap": (0.4, 0.4), "rewind": (0.6, 0.03), "power_down": (0.6, 0.03),
             "echo_out": (0.75, 2.0)}[kind]
    before, after = int(reach[0] * SR), int(reach[1] * SR)
    assert np.array_equal(wa[:3 * SR - before], pa[:3 * SR - before])
    assert np.array_equal(wb[after:], pb[after:3 * SR])
    assert not np.allclose(wa[3 * SR - before:], pa[3 * SR - before:3 * SR], atol=1e-3)
    assert "2 clip sound(s) made, 0 reused" in notes[0]["message"]


def _sidecar(src, audio):
    from analysis import _sidecar_path

    _sidecar_path(src, ".analysis.json").write_text(json.dumps({"audio": audio}))


@needs_ffmpeg
def test_a_second_render_reads_the_files_and_a_change_writes_them_again(sources, cache, monkeypatch):
    comp = _real(sources, {"type": "rewind"})
    asyncio.run(_prepared(comp))
    made = sorted(p.name for p in cache.iterdir())
    assert len([m for m in made if m.startswith("mezz-join-")]) == 2

    async def refused(*args, **kwargs):
        raise AssertionError("a clip was rendered again")
    real = djmoves._render
    monkeypatch.setattr(djmoves, "_render", refused)
    resolved, _, notes = asyncio.run(_prepared(copy.deepcopy(comp)))
    assert "0 clip sound(s) made, 2 reused" in notes[0]["message"]
    assert sorted(p.name for p in cache.iterdir()) == made
    monkeypatch.setattr(djmoves, "_render", real)
    louder = copy.deepcopy(comp)
    louder["tracks"][0]["clips"][1]["volume_db"] = -3
    _, _, notes = asyncio.run(_prepared(louder))
    assert "2 clip sound(s) made, 0 reused" in notes[0]["message"]


@needs_ffmpeg
def test_a_rewind_starts_on_the_outgoing_clips_beat(sources, cache):
    _sidecar(sources["a"], {"beats": [1.1 + 0.5 * k for k in range(10)], "bars": [1.1, 3.1]})
    resolved, media_info, _ = asyncio.run(_prepared(_real(sources, {"type": "rewind"})))
    a = comp_mod.base_track(resolved)["clips"][0]
    written, plain = _written(a), _plain_sound(a, media_info)
    beat = int(round(2.6 * SR))
    assert np.array_equal(written[:beat], plain[:beat])
    assert np.max(np.abs(written[beat:beat + SR // 10] - plain[beat:beat + SR // 10])) > 1e-2


@needs_ffmpeg
def test_an_echo_with_no_grid_tracks_the_beat_once(sources, cache, monkeypatch):
    import analysis

    calls = []

    def tracked(wav):
        calls.append(wav)
        return {"beats": [0.25 + 0.4 * k for k in range(20)], "bars": [0.25 + 1.6 * k for k in range(5)]}
    monkeypatch.setattr(analysis, "_librosa_analysis", tracked)
    comp = _real(sources, {"type": "echo_out", "beats": 2})
    asyncio.run(_prepared(comp))
    for name in list(cache.iterdir()):
        if name.name.startswith("mezz-join-"):
            name.unlink()
    asyncio.run(_prepared(copy.deepcopy(comp)))
    assert len(calls) == 1


@needs_ffmpeg
def test_the_render_sounds_the_same_outside_the_moves(sources, cache):
    """The audio graph with the files against the plain one: the same
    length to the sample, the same sound outside the regions."""
    from fftools import FFMPEG

    def mix(comp_):
        resolved, media_info, _ = asyncio.run(_prepared(comp_))
        plan = compiler.compile_render(resolved, media_info, mode="preview", streams="a")
        args = [FFMPEG, "-v", "error"]
        for opts, path in plan.inputs:
            args += [*opts, "-i", path]
        args += ["-filter_complex", plan.graph, "-map", f"[{plan.audio_label}]", "-f", "f32le", "-"]
        raw = subprocess.run(args, capture_output=True, check=True, timeout=120).stdout
        return np.frombuffer(raw, np.float32).reshape(-1, 2), [path for _, path in plan.inputs]

    plain, _ = mix(_real(sources))
    moved, inputs = mix(_real(sources, {"type": "power_down"}))
    assert [p.split("/")[-1][:10] for p in inputs] == ["mezz-join-", "mezz-join-"]
    assert len(moved) == len(plain)
    join = 3 * SR
    assert np.allclose(moved[:join - int(0.6 * SR)], plain[:join - int(0.6 * SR)], atol=1e-6)
    assert np.allclose(moved[join + int(0.03 * SR):], plain[join + int(0.03 * SR):], atol=1e-6)


@needs_ffmpeg
def test_under_an_overlapping_transition_the_two_files_sum_whole(sources, cache):
    comp = _real(sources, {"type": "filter_swap"}, b={"transition_in": {"type": "fade", "duration": 0.5}})
    resolved, media_info, _ = asyncio.run(_prepared(comp))
    a, b = comp_mod.base_track(resolved)["clips"]
    assert b["_join_audio"]["overlap"] == SR // 2 and "overlap" not in a["_join_audio"]
    plan = compiler.compile_render(resolved, media_info, mode="preview", streams="a")
    assert f"acrossfade=ns={SR // 2}:c1=nofade:c2=nofade" in plan.graph
    assert "c1=tri" not in plan.graph


@needs_ffmpeg
def test_a_clip_with_moves_at_both_ends_carries_both(sources, cache):
    third = {"src": sources["a"], "in": 2.0, "out": 3.0, "audio_transition": {"type": "rewind", "length": 0.3}}
    comp = _real(sources, {"type": "power_down", "length": 0.3}, more=(third,))
    resolved, media_info, notes = asyncio.run(_prepared(comp))
    middle = comp_mod.base_track(resolved)["clips"][1]
    written, plain = _written(middle), _plain_sound(middle, media_info)
    assert len(written) == 3 * SR
    assert not np.allclose(written[:SR // 100], plain[:SR // 100], atol=1e-3)
    assert not np.allclose(written[-SR // 10:], plain[-SR // 10:3 * SR], atol=1e-3)
    assert np.array_equal(written[SR:2 * SR], plain[SR:2 * SR])
    assert "3 clip sound(s) made" in notes[0]["message"]


@needs_ffmpeg
def test_a_fast_clip_is_written_at_its_own_length(sources, cache):
    resolved, _, _ = asyncio.run(_prepared(_real(sources, {"type": "rewind"}, b={"speed": 2.0})))
    assert len(_written(comp_mod.base_track(resolved)["clips"][1])) == int(1.5 * SR)


@needs_ffmpeg
def test_no_move_where_a_side_has_no_sound_or_inside_a_speed_ramp(sources, cache):
    resolved, _, notes = asyncio.run(_prepared(_real(sources, {"type": "rewind"}, a={"mute": True})))
    assert not any("_join_audio" in c for c in comp_mod.base_track(resolved)["clips"]) and not notes
    ramp = {"speed_ramp": {"from": 1.0, "to": 2.0}}
    resolved, _, notes = asyncio.run(_prepared(_real(sources, {"type": "rewind"}, b=ramp)))
    clips = comp_mod.base_track(resolved)["clips"]
    assert "_join_audio" in clips[0] and "_join_audio" in clips[1]
    assert not any("_join_audio" in c for c in clips[2:])
    assert "DJ moves at 1 join(s)" in notes[0]["message"]


def test_a_clip_with_moves_plays_its_file_for_its_whole_frames_and_its_join_unfaded():
    """The files a move was written to play as any base clip's sound, padded
    or cut to the clip's whole frames on the timeline (0.6 to 2.15 s is 47
    frames at 30 fps, 75200 samples). The move's own join gets no 6 ms cut
    fade, since its sound crosses the cut; a plain cut after it does."""
    comp = _comp(a={"in": 0.6, "out": 2.15}, more=[{"src": "a.mp4", "in": 4.0, "out": 5.0}])
    a, b, _ = comp["tracks"][0]["clips"]
    a["_join_audio"], b["_join_audio"] = {"src": "ja.wav"}, {"src": "jb.wav", "head": True}
    media = {**MEDIA, "ja.wav": {"duration": 2.0, "has_audio": True}, "jb.wav": {"duration": 3.0, "has_audio": True}}
    plan = compiler.compile_render(comp, media)
    chains = plan.graph.split(";\n")
    first, second, third = (next(c for c in chains if f"whole_len={n}," in c) for n in (75200, 144000, 48000))
    paths = [path for _, path in plan.inputs]
    assert first.startswith(f"[{paths.index('ja.wav')}:a]") and "atrim=end_sample=75200" in first
    assert second.startswith(f"[{paths.index('jb.wav')}:a]")
    assert "afade" not in first and "afade=t=in" not in second
    assert "afade=t=out:st=2.994:d=0.006" in second and "afade=t=in:d=0.006" in third


@needs_ffmpeg
def test_a_clip_off_the_frame_grid_is_written_for_its_whole_frames(sources, cache):
    """0.6 to 2.15 s is 1.5499999… s in floating point and 47 frames on the
    timeline: the file holds 47 frames of sound, read from the source, so
    the clip after it starts on its frame."""
    resolved, media_info, _ = asyncio.run(_prepared(_real(sources, {"type": "rewind"}, a={"in": 0.6, "out": 2.15})))
    a = comp_mod.base_track(resolved)["clips"][0]
    assert len(_written(a)) == 75200
    with tempfile.TemporaryDirectory(prefix="vt-djmoves-") as scratch:
        sound, at = asyncio.run(djmoves._render(djmoves._Clip(0, a, 75200), media_info, Path(scratch)))
        sound = np.array(sound)
    plain = _plain_sound(a, media_info, 47 / 30)
    assert at == 0 and len(sound) >= 75200 and len(plain) >= 75200
    assert np.array_equal(sound[:75200], plain[:75200])


def test_the_prepass_expects_time_for_each_join():
    assert djmoves.expected_seconds(_comp(), MEDIA) == 0
    assert djmoves.expected_seconds(_comp({"type": "rewind"}), MEDIA) == pytest.approx(
        djmoves._JOIN_S + 6 * djmoves._SOUND_S_PER_S)


@needs_ffmpeg
def test_a_long_clip_is_never_held_whole(tmp_path, cache):
    import tracemalloc

    from fftools import FFMPEG

    long = tmp_path / "long.mkv"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=gray:s=64x36:r=10:d=200", "-f", "lavfi", "-i",
                    "anoisesrc=color=pink:seed=3:duration=200:sample_rate=48000:amplitude=0.3",
                    "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le", "-shortest",
                    str(long)], check=True, timeout=120)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(long), "in": 0, "out": 190},
                                  {"src": str(long), "in": 5, "out": 195, "audio_transition": {"type": "rewind"}}]
    resolved, media_info, _ = asyncio.run(renderer.prepare(comp, same_path))
    tracemalloc.start()
    asyncio.run(djmoves.prepare(resolved, media_info, issues=[]))
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 64e6, peak
    assert len(_written(comp_mod.base_track(resolved)["clips"][1])) == 190 * SR


@needs_ffmpeg
def test_a_move_takes_the_clips_fade_on_its_side_and_the_other_side_keeps_its_own(sources, cache):
    comp = _real(sources, {"type": "rewind"}, b={"audio_fade_in": 1.0, "audio_fade_out": 1.0})
    resolved, media_info, _ = asyncio.run(_prepared(comp))
    b = comp_mod.base_track(resolved)["clips"][1]
    unfaded = _plain_sound({**b, "audio_fade_in": 0}, media_info)
    written = _written(b)
    hand = dsp.samples(dsp.HANDOVER_S)
    assert np.array_equal(written[hand:2 * SR], unfaded[hand:2 * SR])
    tail = _plain_sound(b, media_info)
    assert np.allclose(written[-SR // 2:], tail[-SR // 2:3 * SR], atol=2e-3)
    assert np.max(np.abs(written[-SR // 100:])) < 0.02


@needs_ffmpeg
def test_under_an_overlap_each_clip_is_heard_once(sources, cache):
    from fftools import FFMPEG

    comp = _real(sources, {"type": "filter_swap"}, b={"transition_in": {"type": "fade", "duration": 0.5}})
    resolved, media_info, _ = asyncio.run(_prepared(comp))
    plan = compiler.compile_render(resolved, media_info, mode="preview", streams="a")
    args = [FFMPEG, "-v", "error"]
    for opts, path in plan.inputs:
        args += [*opts, "-i", path]
    args += ["-filter_complex", plan.graph, "-map", f"[{plan.audio_label}]", "-f", "f32le", "-"]
    out = np.frombuffer(subprocess.run(args, capture_output=True, check=True, timeout=120).stdout,
                        np.float32).reshape(-1, 2).astype(np.float64)
    level = dsp._k_level(out)
    join = int(2.75 * SR)
    steady = 10 * np.log10(np.mean(level[SR:2 * SR]))
    for start in range(join - int(0.4 * SR), join + int(0.4 * SR), SR // 20):
        assert abs(10 * np.log10(np.mean(level[start:start + SR // 20])) - steady) <= 1.5, start - join


def _tones(folder):
    from fftools import FFMPEG
    out = {}
    for name, hz in (("a", 220), ("b", 330)):
        path = folder / f"{name}.mkv"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=gray:s=160x90:r=30:d=6", "-f", "lavfi", "-i",
                        f"sine=frequency={hz}:sample_rate=48000:duration=6", "-ac", "2", "-c:v", "libx264",
                        "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-shortest",
                        str(path)], check=True, timeout=120)
        out[name] = str(path)
    return out


def _mix(resolved, media_info):
    from fftools import FFMPEG
    plan = compiler.compile_render(resolved, media_info, mode="preview", streams="a")
    args = [FFMPEG, "-v", "error"]
    for opts, path in plan.inputs:
        args += [*opts, "-i", path]
    args += ["-filter_complex", plan.graph, "-map", f"[{plan.audio_label}]", "-f", "f32le", "-"]
    raw = subprocess.run(args, capture_output=True, check=True, timeout=120).stdout
    return np.frombuffer(raw, np.float32).reshape(-1, 2)[:, 0].astype(float), plan.graph


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_move_too_short_to_run_leaves_a_plain_faded_cut(tmp_path, cache):
    """A 2-frame clip before a rewind: the move does not run ("the cut plays
    as it is"), so the cut keeps its fades and does not click (unfaded it
    jumps 19.6 times the sound's own step), while a move that runs keeps its
    join unfaded."""
    tones = _tones(tmp_path)
    jumps = {}
    for out in (4.0, 1.0667):
        comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
        comp["tracks"][0]["clips"] = [{"src": tones["a"], "in": 1.0, "out": out},
                                      {"src": tones["b"], "in": 1.0, "out": 4.0,
                                       "audio_transition": {"type": "rewind"}}]
        resolved, media_info, notes = asyncio.run(_prepared(comp))
        at = round(comp_mod.compute_timeline(resolved, media_info)["base"][1]["start"] * 48000)
        sound, graph = _mix(resolved, media_info)
        steps = np.abs(np.diff(sound))
        jumps[out] = (float(steps[at - 24:at + 24].max() / np.percentile(steps[1000:-1000], 99.9)),
                      graph.count("afade=t="), any("too short" in n["message"] for n in notes))
    assert jumps[4.0][1] == 0 and not jumps[4.0][2]
    assert jumps[1.0667][1] == 2 and jumps[1.0667][2] and jumps[1.0667][0] < 2.0


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_move_too_short_to_run_under_an_overlap_is_a_plain_crossfade(tmp_path, cache):
    """Under a 0.1 s fade a move that cannot run sums nothing whole: the
    sounds crossfade, no nofade in the graph (summed whole they come out 3 dB
    up and jump 12 times the sound's step at the overlap's end)."""
    tones = _tones(tmp_path)
    comp = comp_mod.new_composition({"width": 160, "height": 90, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": tones["a"], "in": 1.0, "out": 1.1333},
                                  {"src": tones["b"], "in": 1.0, "out": 4.0,
                                   "audio_transition": {"type": "rewind"},
                                   "transition_in": {"type": "fade", "duration": 0.1}}]
    resolved, media_info, _ = asyncio.run(_prepared(comp))
    entries = comp_mod.compute_timeline(resolved, media_info)["base"]
    end = round(entries[0]["end"] * 48000)
    sound, graph = _mix(resolved, media_info)
    steps = np.abs(np.diff(sound))
    assert "nofade" not in graph
    assert steps[end - 24:end + 24].max() / np.percentile(steps, 99.9) < 2.0
