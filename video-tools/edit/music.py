"""Cutting to music: cuts snapped to the beat, and a music bed arranged
from a track's bars.

Both read the music's beat and bar grid from its analysis sidecar
(``analyze_audio`` writes ``<stem>.analysis.json``), so the music is
analyzed once and edited many times.
"""

import asyncio
import json
import math
from pathlib import Path

import composition as comp_mod

# How far a beat may be from a cut by default: about an eighth of a second,
# so a cut already on the picture's action is not dragged off it.
TOLERANCE_S = 0.12
# The crossfade at each bar line of an arranged bed (equal power) and the
# fade at its end.
JOIN_S = 0.04
END_FADE_S = 1.5
MAX_LOOPS = 64

OP_DOCS = {
    "snap_to_beats": (
        "{music?: audio path (default: the first audio-track clip), grid: beat|bar, "
        "tolerance: 0.12} moves each base-track cut to the nearest beat or bar of the "
        "music's analyze_audio grid within the tolerance, by trimming the clip before it, "
        "and lists every move"),
    "arrange_music": (
        "{src: music path, from_bar, to_bar, length: seconds, start: 0, output_path?} "
        "loops bars from_bar..to_bar (to_bar not included, counted from 0) into a bed of "
        "that length, equal-power joins on the bar lines and a fade at the end, saved as "
        "a WAV and added to the audio track"),
}


async def _grid(raw_path: str) -> dict:
    """The music's beats and bars: from its analysis beside it when the
    session may read one there, else tracked now and kept nowhere (music
    the session may not write beside, or on a computer)."""
    import tempfile

    from analysis import _librosa_analysis, _sidecar_path
    from fftools import run_ffmpeg
    from shared import _read_beside, _resolve_path, safe_read_bytes

    path = await _resolve_path(raw_path)
    beside = await _read_beside(str(_sidecar_path(path, ".analysis.json")))
    if beside:
        try:
            audio = json.loads(await asyncio.to_thread(safe_read_bytes, beside, 8 << 20))["audio"]
            if audio["beats"] and audio["bars"]:
                return audio
        except (OSError, ValueError, KeyError, TypeError):
            pass
    with tempfile.TemporaryDirectory(prefix="vt-grid-") as tmp:
        wav = str(Path(tmp) / "mono.wav")
        await run_ffmpeg(["-i", path, "-vn", "-ac", "1", "-ar", "22050", wav],
                         timeout=600, heavy=False)
        audio = await asyncio.to_thread(_librosa_analysis, wav)
    if not audio.get("beats") or not audio.get("bars"):
        raise ValueError(f"no beat was found in {raw_path}")
    return audio


async def _durations(comp: dict) -> dict:
    """Each base clip's source duration, by the path the composition names."""
    from fftools import media_duration, probe
    from shared import _resolve_path

    info = {}
    for clip in comp_mod.base_track(comp).get("clips", []):
        src = clip.get("src")
        if src and src not in info:
            info[src] = {"duration": media_duration(await probe(await _resolve_path(src)))}
    return info


def _nearest(grid: list[float], t: float) -> float | None:
    return min(grid, key=lambda g: abs(g - t)) if grid else None


def snap_cuts(comp: dict, grid: list[float], tolerance: float, media_info: dict) -> list[str]:
    """Move each base-track cut onto the nearest time of ``grid`` (timeline
    seconds) within ``tolerance``, by trimming or extending the clip before
    it; later cuts move with it, then snap in turn. Returns one line per
    move or skip."""
    clips = comp_mod.base_track(comp).get("clips", [])
    fps = float(comp["project"].get("fps", 30))
    lines = []
    for i in range(1, len(clips)):
        entries = comp_mod.compute_timeline(comp, media_info)["base"]
        start = entries[i]["start"]
        target = _nearest(grid, start)
        if target is None or abs(target - start) > tolerance:
            continue
        # On the frame grid, as the timeline places every cut.
        delta = round((target - start) * fps) / fps
        if not delta:
            continue
        target = start + delta
        length = entries[i - 1]["duration"] + delta
        prev = clips[i - 1]
        kind = comp_mod.clip_source_kind(prev)
        if prev.get("speed_ramp"):
            lines.append(f"cut {i} at {start:.2f}s kept: the clip before it ramps its speed")
            continue
        if kind == "media":
            speed = float(prev.get("speed", 1.0))
            src_dur = float((media_info.get(prev["src"]) or {}).get("duration") or 0.0)
            cin = float(prev.get("in", 0.0))
            new_out = cin + length * speed
            if new_out - cin < 1.0 / fps or (src_dur and new_out > src_dur + 1e-6):
                lines.append(f"cut {i} at {start:.2f}s kept: the clip before it has no "
                             f"{'more footage' if delta > 0 else 'room'} for {delta:+.2f}s")
                continue
            prev["out"] = round(new_out, 4)
        else:
            new_dur = length
            if new_dur < 1.0 / fps:
                lines.append(f"cut {i} at {start:.2f}s kept: the clip before it is too short")
                continue
            prev["duration"] = round(new_dur, 4)
        lines.append(f"cut {i}: {start:.2f}s → {target:.2f}s ({delta:+.2f}s)")
    return lines


async def snap_to_beats(comp: dict, op: dict) -> str:
    audio_track = [c for t in comp.get("tracks", []) if t.get("kind") == "audio"
                   for c in t.get("clips", [])]
    music = op.get("music") or next((c.get("src") for c in audio_track if c.get("src")), None)
    if not music:
        raise ValueError("snap_to_beats needs music: an audio-track clip, or music: its path")
    placed = next((c for c in audio_track if c.get("src") == music), {})
    grid_kind = op.get("grid", "beat")
    if grid_kind not in ("beat", "bar"):
        raise ValueError("grid must be beat or bar")
    tolerance = float(op.get("tolerance", TOLERANCE_S))
    analysis = await _grid(music)
    start, cin = float(placed.get("start", 0.0)), float(placed.get("in", 0.0))
    cout = float(placed["out"]) if placed.get("out") is not None else float("inf")
    times = analysis["beats" if grid_kind == "beat" else "bars"]
    grid = [start + t - cin for t in times if cin <= t < cout]
    lines = snap_cuts(comp, grid, tolerance, await _durations(comp))
    moved = sum(1 for line in lines if "→" in line)
    head = f"snapped {moved} cut(s) to the music's {grid_kind}s (within {tolerance:g}s)"
    return head + "".join(f"\n    {line}" for line in lines)


async def arrange_music(comp: dict, op: dict) -> str:
    from fftools import _f, run_ffmpeg
    from shared import _notify_file_written, _resolve_path, _to_agents_relative

    src = op.get("src")
    if not src:
        raise ValueError("arrange_music needs src: the music's path")
    bars = (await _grid(src))["bars"]
    first, last = int(op.get("from_bar", 0)), int(op.get("to_bar", len(bars) - 1))
    if not 0 <= first < last < len(bars):
        raise ValueError(f"from_bar and to_bar must be 0 ≤ from_bar < to_bar ≤ {len(bars) - 1} "
                         f"(this track has {len(bars)} bar lines)")
    length = float(op.get("length", 0))
    if not 1.0 <= length <= 3600:
        raise ValueError("length must be 1–3600 seconds")
    a, b = bars[first], bars[last]
    loop = b - a
    count = max(1, math.ceil(length / loop))
    out_raw = op.get("output_path") or str(Path(src).with_name(
        f"{Path(src).stem}.bed-{first}-{last}-{_f(length)}s.wav"))
    music, out = await _resolve_path(src), await _resolve_path(out_raw, writing=True)
    if count > MAX_LOOPS:
        raise ValueError(f"{length:g}s of {loop:.2f}s bars is {count} loops: pick more bars "
                         f"(at most {MAX_LOOPS} loops)")
    # One input per loop, each the same bars and JOIN_S past them, joined on
    # the bar line with an equal-power crossfade over that tail: each loop
    # then starts a whole loop after the one before, on the music's own grid.
    # (acrossfade on split copies of one stream stalls and ends the bed after
    # its first loop.)
    args, chain = [], []
    for _ in range(count):
        args += ["-ss", _f(a), "-t", _f(loop + JOIN_S), "-i", music]
    label = "[0:a]"
    for n in range(1, count):
        chain.append(f"{label}[{n}:a]acrossfade=d={_f(JOIN_S)}:c1=qsin:c2=qsin[j{n}]")
        label = f"[j{n}]"
    fade = min(END_FADE_S, length / 4)
    chain.append(f"{label}atrim=duration={_f(length)},afade=t=out:st={_f(length - fade)}:d={_f(fade)},"
                 f"aresample=48000[bed]")
    await run_ffmpeg([*args, "-filter_complex", ";".join(chain), "-map", "[bed]",
                      "-c:a", "pcm_s16le", out], timeout=600, heavy=False)
    await _notify_file_written(out)
    clip = {"src": out_raw, "start": float(op.get("start", 0.0))}
    track = next((t for t in comp.setdefault("tracks", []) if t.get("kind") == "audio"), None)
    if track is None:
        track = {"kind": "audio", "clips": []}
        comp["tracks"].append(track)
    track["clips"].append(clip)
    return (f"music bed {_to_agents_relative(out)}: bars {first}–{last} "
            f"({loop:.2f}s) looped {count}× to {length:g}s, added to the audio track "
            f"at {clip['start']:g}s")


OPS = {"snap_to_beats": snap_to_beats, "arrange_music": arrange_music}
