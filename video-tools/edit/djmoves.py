"""DJ moves at a join: a base clip's ``audio_transition`` moves the sound
at the cut into it, as a DJ moves from one record to the next.

``{type: filter_swap | rewind | power_down | echo_out, length?: seconds,
beats?: count}`` on the INCOMING clip. The moves themselves are
``djmoves_dsp``. A move works on the two clips' own sound, never on an
audio track's: a music bed keeps playing as it is.

Beats. The grid is the outgoing clip's own (``analyze_audio``'s sidecar
beside its source), else the music bed's under the join. On a grid the
move's start lands on a beat. An echo-out always needs the beat, and so
does a length in ``beats``: with no sidecar the outgoing clip's sound
around the join is tracked for it (``analysis._librosa_analysis``, the grid
``analyze_audio`` keeps).

The pre-pass (``prepare``) writes the whole sound of each clip a move
touches, with its moves in it, once, as a float WAV into the tool's
mezzanine cache (``slowmo.CACHE_DIR``), and that clip's base-track sound
then reads the file (``_join_audio``) instead of its source. A whole clip,
so the clips join as any two clips do: nothing is spliced into a
clip's sound and no place on the timeline is counted. The clip's sound is
made by the compiler's own chain for it (``compiler.base_audio_filters``),
with the source's sound before and after the clip where a move needs it.
The file's key holds both clips' sources (device, inode, size and times),
their sound settings, the moves and the grid they read: a second render
reads the file. At a transition that overlaps the clips the two files sum
as they are (``overlap``: the fold's crossfade keeps each part whole).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from edit.rules import in_range, issue

CLIP_KEYS = frozenset({"audio_transition"})
TYPES = ("filter_swap", "rewind", "power_down", "echo_out")
DEFAULT_SECONDS = {"filter_swap": 0.8, "rewind": 0.6, "power_down": 0.6}
DEFAULT_BEATS = {"echo_out": 4}
LENGTH_S = (0.1, 3.0)
BEATS = (0.5, 8.0)
# A clip a move touches is written whole: one past this is too long a file
# for a join.
MAX_CLIP_S = 600.0
# The tempo a grid is read at: a beat between these, halved or doubled into
# them. With no beat found an echo repeats every half second.
BEAT_S = (0.3, 1.0)
DEFAULT_BEAT_S = 0.5
# How much of the outgoing clip's source is tracked for a beat, before the join.
TRACK_S = 8.0
# The least a clip gives a move: under this the join plays as a cut.
MIN_ROOM_S = 0.1
# In every file's key: a move whose sound differs must never read a file
# made by another version of it.
VERSION = 1
_SIDECAR_MAX_BYTES = 8 << 20
# The pre-pass's expected time: a join's moves and the reads of its two clips.
_JOIN_S = 0.4
_SOUND_S_PER_S = 0.004


def _sr() -> int:
    from edit import djmoves_dsp
    return djmoves_dsp.SR


# --- the composition's rules ------------------------------------------------------


def _spec_problem(spec) -> str | None:
    shape = ('audio_transition is {"type": "filter_swap"|"rewind"|"power_down"|"echo_out"} with '
             '"length": seconds or "beats": a count')
    if not isinstance(spec, dict) or spec.get("type") not in TYPES:
        return shape
    unknown = set(spec) - {"type", "length", "beats"}
    if unknown:
        return f"unknown audio_transition keys {sorted(unknown)} (known: type, length, beats)"
    if "length" in spec and "beats" in spec:
        return "give length (seconds) or beats, not both"
    if "length" in spec and not in_range(spec["length"], *LENGTH_S):
        return f"length must be {LENGTH_S[0]:g}–{LENGTH_S[1]:g} seconds"
    if "beats" in spec and not (in_range(spec["beats"], *BEATS) and float(spec["beats"]) * 2 % 1 == 0):
        return f"beats must be {BEATS[0]:g}–{BEATS[1]:g}, in halves"
    return None


def _span_s(clip: dict, media_info: dict | None) -> float | None:
    mi = (media_info or {}).get(clip.get("src")) or {}
    cout = clip.get("out", mi.get("duration"))
    if cout is None:
        return None
    return (float(cout) - float(clip.get("in", 0.0))) / float(clip.get("speed", 1.0) or 1.0)


def validate_clip(clip: dict, kind: str, where: str, issues: list, *,
                  exists=None, media_info: dict | None = None, project: dict | None = None) -> None:
    spec = clip.get("audio_transition")
    if spec is None:
        return
    where = where + ".audio_transition"
    if kind != "video":
        issue(issues, "error", where, "audio_transition is a base clip's: it moves the sound at the cut "
                                      "into that clip. An audio track's clip keeps its own sound")
        return
    problem = _spec_problem(spec)
    if problem:
        issue(issues, "error", where, problem)
        return
    if not clip.get("src"):
        issue(issues, "error", where, "audio_transition needs a clip with its own sound (a src)")
        return
    span = _span_s(clip, media_info)
    if span is not None and span > MAX_CLIP_S:
        issue(issues, "error", where, f"a clip of {MAX_CLIP_S:.0f} s at most takes a DJ move")
    mi = (media_info or {}).get(clip["src"])
    if clip.get("mute") or (mi is not None and not mi.get("has_audio")):
        issue(issues, "warning", where, "this clip has no sound to move: the cut plays as it is")


def _voice(clip: dict) -> bool:
    """A clip whose sound settings are a voice's."""
    audio = clip.get("audio") if isinstance(clip.get("audio"), dict) else {}
    denoise = audio.get("denoise")
    if denoise == "voice" or (isinstance(denoise, dict) and denoise.get("mode") == "voice"):
        return True
    if isinstance(denoise, (int, float)) and not isinstance(denoise, bool) and denoise:
        return True
    eq = audio.get("eq")
    return bool(audio.get("deess")) or (isinstance(eq, dict) and eq.get("preset") in ("voice", "telephone"))


def validate_composition(comp: dict, issues: list, *, media_info: dict | None = None) -> None:
    """The rules across clips: a clip before the move, sound on both sides,
    and no move under a voice."""
    import composition as comp_mod

    clips = comp_mod.base_track(comp).get("clips", [])
    try:
        entries = comp_mod.compute_timeline(comp, media_info)["base"]
    except (comp_mod.CompositionError, KeyError, TypeError, ValueError):
        return
    voices = [(float(c.get("start", 0.0)), float(c.get("start", 0.0)) + comp_mod.clip_duration(c, media_info))
              for t in comp.get("tracks", []) if t.get("kind") == "audio"
              for c in t.get("clips", []) if isinstance(c, dict) and _voice(c) and c.get("src")]
    for i, clip in enumerate(clips):
        spec = clip.get("audio_transition") if isinstance(clip, dict) else None
        if spec is None or _spec_problem(spec):
            continue
        where = f"tracks[video].clips[{i}].audio_transition"
        if i == 0:
            issue(issues, "error", where, "the first clip has no clip before it: a DJ move goes on the "
                                          "clip a cut leads into")
            continue
        prev = clips[i - 1]
        mi = (media_info or {}).get(prev.get("src")) or {}
        if not prev.get("src") or prev.get("mute") or (prev.get("src") in (media_info or {})
                                                       and not mi.get("has_audio")):
            issue(issues, "warning", where, "the clip before it has no sound to move: the cut plays "
                                            "as it is")
            continue
        span = _span_s(prev, media_info)
        if span is not None and span > MAX_CLIP_S:
            issue(issues, "error", where, f"the clip before it is longer than {MAX_CLIP_S:.0f} s: a "
                                          "DJ move needs shorter clips on both sides")
        beats = float(spec.get("beats") or DEFAULT_BEATS.get(spec["type"], 0))
        reach = float(spec.get("length") or beats * DEFAULT_BEAT_S or DEFAULT_SECONDS[spec["type"]])
        join = entries[i]["start"] + (entries[i - 1]["end"] - entries[i]["start"]) / 2
        if _voice(clip) or _voice(prev):
            issue(issues, "warning", where, "a DJ move on a voice chops its words: keep a plain cut or "
                                            "a short crossfade where someone speaks")
        elif any(a < join + reach and b > join - reach for a, b in voices):
            issue(issues, "warning", where, "a voice-over plays across this join: a DJ move under "
                                            "speech chops its words. Keep a plain cut here")


# --- planning --------------------------------------------------------------------


@dataclass
class _Clip:
    """A base clip a move touches, in samples of its own sound."""
    index: int
    clip: dict
    length: int
    head: _JoinPlan | None = None
    tail: _JoinPlan | None = None
    pre: float = 0.0
    post: float = 0.0
    key: str = ""
    path: Path | None = None
    hit: bool = False


@dataclass
class _JoinPlan:
    """A move at the join into base clip ``b``'s ``index``."""
    kind: str
    spec: dict
    a: _Clip
    b: _Clip
    overlap: int
    at_s: float
    grid: dict = field(default_factory=dict)
    note: str = ""


def _speed(clip: dict) -> float:
    return float(clip.get("speed", 1.0) or 1.0)


def _plain(clip: dict, media_info: dict) -> bool:
    mi = media_info.get(clip.get("src")) or {}
    return bool(clip.get("src")) and bool(mi.get("has_audio")) and not clip.get("mute")


def _plan(comp: dict, media_info: dict) -> list[_JoinPlan]:
    import composition as comp_mod

    sr = _sr()
    clips = comp_mod.base_track(comp).get("clips", [])
    entries = comp_mod.compute_timeline(comp, media_info)["base"]
    touched: dict[int, _Clip] = {}

    def node(i: int) -> _Clip:
        if i not in touched:
            # The clip's sound lasts its whole frames on the timeline, as the
            # compiler plays it (``composition.clip_frames``).
            touched[i] = _Clip(i, clips[i], int(round(entries[i]["duration"] * sr)))
        return touched[i]

    joins = []
    for i in range(1, len(clips)):
        spec = clips[i].get("audio_transition")
        if not isinstance(spec, dict) or _spec_problem(spec) is not None:
            continue
        if (clips[i].get("_ramp") or {}).get("seg", 0) > 0:
            continue
        if not (_plain(clips[i], media_info) and _plain(clips[i - 1], media_info)):
            continue
        if any((_span_s(clips[k], media_info) or 0.0) > MAX_CLIP_S for k in (i - 1, i)):
            continue
        overlap_s = max(0.0, entries[i - 1]["end"] - entries[i]["start"])
        plan = _JoinPlan(spec["type"], spec, node(i - 1), node(i), int(round(overlap_s * sr)),
                         entries[i]["start"] + overlap_s / 2)
        plan.a.tail, plan.b.head = plan, plan
        joins.append(plan)
    return joins


def _room(join: _JoinPlan) -> tuple[int, int]:
    """``(lo, hi)``: how far the move may reach into each clip from the
    join. A clip with a move at both ends gives each half of itself."""
    a, b = join.a, join.b
    a_before = a.length - (join.overlap - join.overlap // 2)
    b_after = b.length - join.overlap // 2
    lo = a_before // 2 if a.head is not None else a_before
    hi = b_after // 2 if b.tail is not None else b_after
    return -max(0, lo), max(0, hi)


def _runs(join: _JoinPlan) -> bool:
    """Whether the move runs: each clip gives it MIN_ROOM_S at least. The
    same answer on a cache hit, where ``_compute`` does not run."""
    lo, hi = _room(join)
    least = int(MIN_ROOM_S * _sr())
    return -lo >= least and hi >= least


def _length_s(join: _JoinPlan) -> float:
    """The move's length as asked, in seconds, before it lands on a beat."""
    spec = join.spec
    if "length" in spec:
        return float(spec["length"])
    beats = float(spec.get("beats", DEFAULT_BEATS.get(join.kind, 0)) or 0)
    if beats:
        return beats * float(join.grid.get("period_s") or DEFAULT_BEAT_S)
    return DEFAULT_SECONDS[join.kind]


def _rolls(joins: list[_JoinPlan]) -> None:
    """The source's sound each clip needs before and after itself, in
    seconds of the timeline: past the cut for a filter swap's two sides, and
    before the outgoing clip where a rewind reads back."""
    sr = _sr()
    for join in joins:
        length = _length_s(join) + float(join.grid.get("period_s") or 0.0) / 2
        if join.kind == "filter_swap":
            join.a.post = max(join.a.post, length + 0.2)
            join.b.pre = max(join.b.pre, length + 0.2)
        elif join.kind == "rewind":
            back = 4 * length + 0.1 - join.a.length / sr
            join.a.pre = max(join.a.pre, back)


# --- the grid ----------------------------------------------------------------------


async def _sidecar(src: str) -> tuple[dict | None, list]:
    """The audio analysis beside a source, and the identity it was read
    by, or ``(None, [])``."""
    from analysis import _sidecar_path
    from shared import _read_beside, read_identity, safe_read_bytes

    beside = await _read_beside(str(_sidecar_path(src, ".analysis.json")))
    if not beside:
        return None, []
    try:
        st = await asyncio.to_thread(read_identity, beside)
        raw = await asyncio.to_thread(safe_read_bytes, beside, _SIDECAR_MAX_BYTES)
        audio = json.loads(raw)["audio"]
        if not isinstance(audio.get("beats"), list) or len(audio["beats"]) < 2:
            return None, []
        return audio, [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, []


def _period(times: list[float]) -> float | None:
    """The beat of a grid's times, in seconds, folded into ``BEAT_S``."""
    if len(times) < 3:
        return None
    gaps = sorted(b - a for a, b in zip(times, times[1:]) if b > a)
    if not gaps:
        return None
    beat = gaps[len(gaps) // 2]
    while beat < BEAT_S[0]:
        beat *= 2
    while beat > BEAT_S[1]:
        beat /= 2
    return beat


def _near(times: list, at: float, reach: float = 8.0) -> list[float]:
    return [float(t) for t in times if isinstance(t, (int, float)) and abs(float(t) - at) <= reach]


def _clip_times(clip: dict, at: float) -> float:
    """The source second ``at`` of a clip's source, in timeline seconds from
    the clip's own start."""
    return (at - float(clip.get("in", 0.0))) / _speed(clip)


async def _grids(comp: dict, media_info: dict, joins: list[_JoinPlan]) -> None:
    """Each join's grid as timeline seconds from the join, with where it
    came from (for the key): the outgoing clip's sidecar, else the bed's;
    the incoming clip's own bars."""
    import composition as comp_mod

    beds = [c for t in comp.get("tracks", []) if t.get("kind") == "audio"
            for c in t.get("clips", []) if isinstance(c, dict) and c.get("src") and not c.get("sfx")]
    for join in joins:
        a, b = join.a.clip, join.b.clip
        a_end = (join.a.length - (join.overlap - join.overlap // 2)) / _sr()
        own, ident = await _sidecar(a["src"])
        grid: dict = {}
        if own:
            spot = float(a.get("in", 0.0)) + a_end * _speed(a)
            beats = [_clip_times(a, t) - a_end for t in _near(own["beats"], spot)]
            bars = [_clip_times(a, t) - a_end for t in _near(own.get("bars") or [], spot)]
            grid = {"from": ["own", ident], "beats": beats, "bars": bars}
        else:
            for bed in beds:
                start = float(bed.get("start", 0.0))
                if not start <= join.at_s < start + comp_mod.clip_duration(bed, media_info):
                    continue
                music, ident = await _sidecar(bed["src"])
                if not music:
                    continue
                spot = float(bed.get("in", 0.0)) + (join.at_s - start) * _speed(bed)
                times = [start + _clip_times(bed, t) - join.at_s for t in _near(music["beats"], spot)]
                bars = [start + _clip_times(bed, t) - join.at_s for t in _near(music.get("bars") or [], spot)]
                grid = {"from": ["bed", ident, bed["src"], start, bed.get("in", 0.0), _speed(bed)],
                        "beats": times, "bars": bars}
                break
        incoming, b_ident = await _sidecar(b["src"])
        if incoming:
            b_start = (join.overlap // 2) / _sr()
            spot = float(b.get("in", 0.0))
            grid["b_bars"] = [_clip_times(b, t) - b_start for t in _near(incoming.get("bars") or [], spot)]
            grid["b_from"] = b_ident
        if grid.get("beats"):
            grid["period_s"] = _period(sorted(grid["beats"]))
        join.grid = grid


async def _tracked(join: _JoinPlan, tmp: Path) -> None:
    """A beat for a join that needs one and has no grid: the outgoing
    clip's source tracked over ``TRACK_S`` before the join, kept in the
    cache by the source and the stretch, so a second render tracks nothing."""
    import slowmo
    from analysis import _librosa_analysis
    from fftools import _f, run_ffmpeg
    from shared import _agent_var

    a = join.a.clip
    a_end = (join.a.length - (join.overlap - join.overlap // 2)) / _sr()
    end = float(a.get("in", 0.0)) + a_end * _speed(a)
    begin = max(0.0, end - TRACK_S * _speed(a))
    ident = await asyncio.to_thread(_identity, a["src"])
    raw = json.dumps([VERSION, _agent_var.get(), ident, round(begin, 4), round(end, 4)])
    kept = slowmo.CACHE_DIR / f"mezz-beat-{hashlib.sha256(raw.encode()).hexdigest()[:24]}.json"
    found = None
    with contextlib.suppress(OSError, ValueError):
        found = json.loads(kept.read_text(encoding="utf-8"))
    if not isinstance(found, dict):
        wav = tmp / f"track-{secrets.token_hex(4)}.wav"
        try:
            await run_ffmpeg(["-ss", _f(begin), "-t", _f(end - begin), "-i", a["src"], "-map", "0:a:0",
                              "-vn", "-ac", "1", "-ar", "22050", str(wav)], timeout=120, heavy=False)
            found = await asyncio.to_thread(_librosa_analysis, str(wav))
        finally:
            with contextlib.suppress(OSError):
                wav.unlink()
        found = {"beats": found.get("beats", []), "bars": found.get("bars", [])}
        slowmo.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        part = kept.with_name(f".{kept.stem}.{secrets.token_hex(8)}.json")
        part.write_text(json.dumps(found), encoding="utf-8")
        os.replace(part, kept)
    beats = [(begin + t - float(a.get("in", 0.0))) / _speed(a) - a_end for t in found.get("beats", [])]
    bars = [(begin + t - float(a.get("in", 0.0))) / _speed(a) - a_end for t in found.get("bars", [])]
    period = _period(sorted(beats))
    if period:
        join.grid.update({"beats": beats, "bars": bars, "period_s": period})
    else:
        join.note = "no beat was found in the outgoing sound: the echoes repeat every half second"


def _needs_beat(join: _JoinPlan) -> bool:
    return join.kind == "echo_out" or "beats" in join.spec


# --- the key and the files ---------------------------------------------------------


def _sound_settings(clip: dict) -> dict:
    keys = ("in", "out", "speed", "volume_db", "gain_keyframes", "audio", "audio_fade_in", "audio_fade_out")
    return {k: clip.get(k) for k in keys}


def _identity(path: str) -> list:
    from shared import read_identity

    try:
        st = read_identity(path)
    except FileNotFoundError:
        raise ValueError(f"file not found: {path}") from None
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _keys(joins: list[_JoinPlan], clips: list[_Clip]) -> None:
    """Each touched clip's file key: what its sound and its moves read.
    Blocking: a thread runs it."""
    from shared import _agent_var

    ids = {c.index: [_identity(c.clip["src"]), _sound_settings(c.clip), round(c.pre, 4), round(c.post, 4)]
           for c in clips}

    def side(join: _JoinPlan | None):
        if join is None:
            return None
        return [join.kind, join.spec, join.overlap, _room(join), ids[join.a.index], ids[join.b.index],
                json.dumps(join.grid, sort_keys=True, default=str)]

    for c in clips:
        raw = json.dumps([VERSION, _sr(), _agent_var.get(), ids[c.index], side(c.head), side(c.tail)],
                         sort_keys=True, default=str)
        c.key = hashlib.sha256(raw.encode()).hexdigest()[:24]


def _cache_path(key: str) -> Path:
    import slowmo

    return slowmo.CACHE_DIR / f"mezz-join-{key}.wav"


# --- the clips' sound ---------------------------------------------------------------


async def _render(c: _Clip, media_info: dict, tmp: Path) -> tuple:
    """The clip's sound as its chain plays it, with ``pre`` and ``post``
    seconds of its source around it: ``(samples, the clip's first sample
    in them)``, a float32 array mapped from a file of the render's."""
    import numpy as np

    import compiler
    from fftools import audio_stream, probe, run_ffmpeg

    clip, sr, speed = c.clip, _sr(), _speed(c.clip)
    cin = float(clip.get("in", 0.0))
    duration = float((media_info.get(clip["src"]) or {}).get("duration") or 0.0)
    # The end the timeline plays: the clip's whole frames at its speed.
    cout = cin + c.length / sr * speed
    first = 0.0
    if c.pre > 0:
        stream = audio_stream(await probe(clip["src"])) or {}
        with contextlib.suppress(TypeError, ValueError):
            first = max(0.0, float(stream.get("start_time") or 0.0))
    ext_in = max(first, cin - c.pre * speed)
    ext_out = min(duration, cout + c.post * speed) if duration else cout
    ext_out = max(ext_out, cout)
    shifted = [{**kf, "t": float(kf["t"]) + (cin - ext_in) / speed} for kf in clip.get("gain_keyframes") or []]
    wide = {**clip, "in": ext_in, "out": ext_out, "audio_fade_in": 0, "audio_fade_out": 0,
            "gain_keyframes": shifted or None}
    filters = compiler.base_audio_filters(wide, media_info) + [compiler._AUDIO_NORM]
    raw = tmp / f"join-{c.index}-{secrets.token_hex(4)}.f32"
    await run_ffmpeg(["-i", clip["src"], "-map", "0:a:0", "-vn", "-af", ",".join(filters),
                      "-f", "f32le", str(raw)], timeout=600, heavy=False)
    size = raw.stat().st_size // 8
    data = np.memmap(raw, dtype=np.float32, mode="r", shape=(size, 2)) if size else np.zeros((0, 2), np.float32)
    return data, int(round((cin - ext_in) / speed * sr))


def _fades(c: _Clip, sr: int) -> list[tuple[int, object]]:
    """The clip's own sound fades, as ``(start, gain)`` over its sound, on
    the sides no move takes."""
    import numpy as np

    out = []
    fin, fout = float(c.clip.get("audio_fade_in") or 0.0), float(c.clip.get("audio_fade_out") or 0.0)
    if fin > 0 and c.head is None:
        n = max(1, min(c.length, int(round(fin * sr))))
        out.append((0, np.arange(n) / n))
    if fout > 0 and c.tail is None:
        n = max(1, min(c.length, int(round(fout * sr))))
        out.append((c.length - n, 1 - (np.arange(n) + 1) / n))
    return out


def _write(c: _Clip, sound, at: int, edits: list[tuple[int, object]], fades, path: Path) -> None:
    """The clip's whole sound to ``path``: its own, its fades, then each
    move's region over it, in blocks so a long clip is never held whole."""
    import numpy as np
    import soundfile as sf

    block = 4 * _sr()
    with sf.SoundFile(str(path), "w", samplerate=_sr(), channels=2, subtype="FLOAT", format="WAV") as fh:
        for start in range(0, max(c.length, 1), block):
            end = min(c.length, start + block)
            out = np.zeros((end - start, 2))
            i0, i1 = at + start, at + end
            j0, j1 = max(i0, 0), min(i1, len(sound))
            if j1 > j0:
                out[j0 - i0:j1 - i0] = sound[j0:j1]
            for f0, gain in fades:
                lo, hi = max(start, f0), min(end, f0 + len(gain))
                if hi > lo:
                    out[lo - start:hi - start] *= np.asarray(gain)[lo - f0:hi - f0, None]
            for e0, part in edits:
                lo, hi = max(start, e0), min(end, e0 + len(part))
                if hi > lo:
                    out[lo - start:hi - start] = part[lo - e0:hi - e0]
            fh.write(out.astype(np.float32))


def _compute(joins: list[_JoinPlan], sounds: dict, *, stop=None) -> dict[int, list]:
    """Every join's move, as edits over each clip's sound: ``{clip index:
    [(start, samples), ...]}``. Blocking: a thread runs it, and a cancel
    stops it between two joins."""
    import numpy as np

    from edit import djmoves_dsp as dsp

    sr = _sr()
    edits: dict[int, list] = {}
    for join in joins:
        if stop is not None:
            stop.check()
        a_sound, a_first = sounds[join.a.index]
        b_sound, b_first = sounds[join.b.index]
        a_until = join.overlap - join.overlap // 2
        b_from = -(join.overlap // 2)
        a_join = join.a.length - a_until
        lo, hi = _room(join)
        period = join.grid.get("period_s")
        if join.kind == "echo_out" and not period:
            period = DEFAULT_BEAT_S
        # The stretch of each clip's sound a move can read: a rewind reads
        # back about four times its length.
        reach = int(round((4 * (_length_s(join) + 0.5) + 1.0) * sr))
        lo, hi = max(lo, -reach), min(hi, reach)
        a_at, b_at = a_first + a_join, b_first - b_from
        a0, b0 = max(0, a_at - reach), max(0, b_at - reach)
        j = dsp.Join(a=np.asarray(a_sound[a0:a_at + reach], dtype=np.float64), a_at=a_at - a0,
                     b=np.asarray(b_sound[b0:b_at + reach], dtype=np.float64), b_at=b_at - b0,
                     lo=lo, hi=hi, overlap=join.overlap,
                     beats=sorted(int(round(t * sr)) for t in join.grid.get("beats", [])),
                     bars=sorted(int(round(t * sr)) for t in join.grid.get("bars", [])),
                     period=int(round(period * sr)) if period else None,
                     b_bars=sorted(int(round(t * sr)) for t in join.grid.get("b_bars", [])))
        if not _runs(join):
            join.note = "the clips are too short for a move: the cut plays as it is"
            continue
        move = dsp.run(join.kind, j, int(round(_length_s(join) * sr)))
        join.note = join.note or move.note
        r = np.arange(move.start, move.end)
        own_a = r < a_until
        own_b = r >= b_from
        to_a = move.a_part + np.where((r < b_from)[:, None], move.b_part, 0.0)
        to_b = move.b_part + np.where((r >= a_until)[:, None], move.a_part, 0.0)
        if own_a.any():
            edits.setdefault(join.a.index, []).append((a_join + move.start, to_a[own_a]))
        if own_b.any():
            first_b = int(np.argmax(own_b))
            edits.setdefault(join.b.index, []).append((move.start + first_b - b_from, to_b[own_b]))
    return edits


def _summary(joins: list[_JoinPlan], built: int, reused: int) -> list[dict]:
    lines = [{"level": "warning", "where": "audio_transition",
              "message": f"DJ moves at {len(joins)} join(s): {built} clip sound(s) made, {reused} "
                         "reused from cache"}]
    for join in joins:
        if join.note:
            lines.append({"level": "warning", "where": f"audio_transition at {join.at_s:.2f}s",
                          "message": f"{join.kind}: {join.note}"})
    return lines


def beside(comp: dict, media_info: dict) -> list[str]:
    """The analysis sidecars a grid may read (``_grids``): each join's
    outgoing and incoming clips' and every music bed's."""
    from analysis import _sidecar_path

    joins = _plan(comp, media_info)
    if not joins:
        return []
    beds = [c["src"] for t in comp.get("tracks", []) if t.get("kind") == "audio"
            for c in t.get("clips", []) if isinstance(c, dict) and c.get("src") and not c.get("sfx")]
    sources = dict.fromkeys([c.clip["src"] for j in joins for c in (j.a, j.b) if c.clip.get("src")] + beds)
    return [str(_sidecar_path(src, ".analysis.json")) for src in sources]


async def prepare(comp: dict, media_info: dict, *, issues: list, tmp=None, **ctx) -> None:
    """Every move's clips written with their moves in them, and each such
    clip's base-track sound pointed at its file."""
    import slowmo
    from shared import in_thread_until_cancelled

    joins = _plan(comp, media_info)
    if not joins:
        return
    owned = tempfile.TemporaryDirectory(prefix="vt-djmoves-") if tmp is None else None
    scratch = Path(owned.name if owned else tmp)
    try:
        await _grids(comp, media_info, joins)
        for join in joins:
            if _needs_beat(join) and not join.grid.get("period_s"):
                await _tracked(join, scratch)
        _rolls(joins)
        clips = sorted({id(c): c for j in joins for c in (j.a, j.b)}.values(), key=lambda c: c.index)
        await asyncio.to_thread(_keys, joins, clips)
        for c in clips:
            c.path = _cache_path(c.key)
            c.hit = c.path.exists()
        building = [j for j in joins if not (j.a.hit and j.b.hit)]
        need = {c.index: c for j in building for c in (j.a, j.b)}
        for c in clips:
            if not c.hit:
                for j in (c.head, c.tail):
                    if j is not None and j not in building:
                        building.append(j)
                        need.update({j.a.index: j.a, j.b.index: j.b})
        if building:
            slowmo.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            sounds = {i: await _render(c, media_info, scratch) for i, c in sorted(need.items())}
            edits = await in_thread_until_cancelled(_compute, building, sounds)
            for c in clips:
                if c.hit:
                    continue
                part = slowmo.CACHE_DIR / f".mezz-join-{c.key}.{secrets.token_hex(8)}.wav"
                try:
                    await asyncio.to_thread(_write, c, *sounds[c.index], edits.get(c.index, []),
                                            _fades(c, _sr()), part)
                    os.replace(part, c.path)
                except BaseException:
                    with contextlib.suppress(OSError):
                        part.unlink()
                    raise
            slowmo._prune_cache()
        for c in clips:
            if not c.hit:
                continue
            with contextlib.suppress(OSError):
                os.utime(c.path)
        for c in clips:
            c.clip["_join_audio"] = {"src": str(c.path)}
            if c.head is not None and _runs(c.head):
                # The join into this clip is the move's: both sides are written
                # for it. A move too short to run leaves a plain cut (faded)
                # or a plain crossfade.
                c.clip["_join_audio"]["head"] = True
                if c.head.overlap:
                    c.clip["_join_audio"]["overlap"] = c.head.overlap
        issues.extend(_summary(joins, sum(not c.hit for c in clips), sum(c.hit for c in clips)))
    finally:
        if owned:
            owned.cleanup()


def expected_seconds(comp: dict, media_info: dict) -> float:
    import composition as comp_mod

    total = 0.0
    clips = comp_mod.base_track(comp).get("clips", [])
    for i, clip in enumerate(clips):
        if i and isinstance(clip, dict) and clip.get("audio_transition"):
            sound = sum(_span_s(c, media_info) or 0.0 for c in (clips[i - 1], clip))
            total += _JOIN_S + sound * _SOUND_S_PER_S
    return total

