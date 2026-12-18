"""Edit sounds: small sounds placed on a timeline's events.

``add_sound_design`` reads the timeline and writes one ordinary audio clip
per event: on hard cuts, on transitions and where a text or a picture comes
in on an overlay track. Each clip can be moved, turned down or removed like
any clip. Its key ``sfx`` (the sound's name) marks it as the op's, and a
music clip with ``duck`` does not dip under it.

Two sets of sounds:

- **The built-in set**, made by recipe when the image is built
  (``edit/sfx_recipes.py``) and served from a folder as the looks are
  (``SOUNDS_DIR``). A composition names files of the workspace, so the op
  copies the built-in sounds it uses into the folder the call gives.
- **The person's own folder** (``library``): sounds they hold a license for,
  anywhere in the workspace. They are used where they are, never copied. A
  file's kind comes from a word in its name or from a ``sounds.json`` in the
  folder. Where the folder has a kind, it wins over the built-in one.

A sound's anchor is the moment of its hit inside the file: a clip starts
that much before its event, so a whoosh peaks on the cut. The built-in
index names each anchor; one of the person's files is measured.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

import composition as comp_mod
import safe_fs
import shared

SOUNDS_DIR = os.environ.get("VIDEO_TOOLS_SOUNDS_DIR", "/app/sounds")
shared.own_folder(SOUNDS_DIR)

EVENTS = ("cuts", "transitions", "text")
KINDS = ("whoosh", "riser", "swish", "hit", "click", "pop", "shutter")
# The kind of sound each event takes when the call names none.
DEFAULT_KIND = {"cuts": "click", "transitions": "whoosh", "text": "pop"}
# The events a call means when it names none: a plain cut stays silent
# unless the person wants a sound on every cut.
DEFAULT_ON = ("transitions", "text")
# Transitions with no movement in the picture: a whoosh on one is out of
# place, so they take no sound of their own.
SOFT_TRANSITIONS = frozenset({"fade", "dissolve", "pixel_dissolve", "fadeblack", "fadewhite", "fadegrays",
                              "distance", "hblur", "pixelize", "defocus", "luma_wipe"})
# A word in a file's name that tells its kind.
KIND_WORDS = {"whoosh": "whoosh", "swoosh": "whoosh", "riser": "riser", "rise": "riser", "swish": "swish",
              "hit": "hit", "impact": "hit", "boom": "hit", "click": "click", "pop": "pop",
              "shutter": "shutter", "camera": "shutter"}
LABEL = "sfx:"
# The op marks the clips it places with this key (the sound's name): a clip
# a person labelled "sfx:..." is theirs.
CLIP_KEYS = frozenset({"sfx"})
NO_SOUNDS = ("The built-in sounds are not in this image. Give your own sounds with library, or make the "
             "sound another way (the sound_effect tool of Music Generation, when the agent has it) and add "
             "it as an audio clip.")
_INDEX_MAX_BYTES = 256 * 1024
_AUDIO_EXTS = (".wav", ".ogg", ".mp3", ".flac", ".m4a", ".aif", ".aiff")
LIBRARY_MAX_FILES = 500
# A folder listing past this many entries is not read at all.
LIBRARY_MAX_ENTRIES = LIBRARY_MAX_FILES * 4
# A sound is measured over this much at most: a longer file is no edit sound.
_MEASURE_S = 30
_MEASURE_SR = 48000

OP_DOCS = {
    "add_sound_design": (
        "{folder?: a workspace folder the built-in sounds are copied into, library?: a workspace folder "
        "of the person's own sounds, on?: ['transitions','text'] by default (text = each overlay clip's "
        "start); a plain cut stays silent unless 'cuts' is named too, and a soft transition such as a "
        "fade stays silent, sounds?: {cuts|transitions|text: a "
        "sound's name or a kind, or a list to rotate through}, moments?: [{t: seconds, sound: a name or a "
        "kind}] one sound at a second of the timeline (a riser ends there; with moments and no on, only "
        "those are placed), gain_db?: -14, min_gap?: 0.4 seconds between two sounds, max?: 60, replace?: "
        "true} gives an edit its sound effects where they fit (see the video-editing skill). Places small "
        "sounds as ORDINARY audio clips labelled "
        "'sfx:<name>' and marked sfx: <name>, on their own audio track, each timed so its hit lands on "
        "its moment. Kinds: "
        "whoosh, riser, swish, hit, click, pop, shutter. Built-in: whoosh-a, riser-a, riser-d, swish-b, "
        "hit-a, hit-b (a boom) and hit-d (a ringing metal hit), both by name only, click-a, pop-a, pop-b, "
        "shutter-a. With library, the person's own files are used where they are: a "
        "file's kind is a word in its name (whoosh/swoosh, riser/rise, swish, hit/impact/boom, click, "
        "pop, shutter/camera) or comes from a sounds.json in that folder ({file: {kind, anchor?}}), "
        "and a kind the folder has wins over the built-in one. folder is needed only when a built-in "
        "sound is placed. Move, turn down or remove a sound with update_clip / remove_clip; run it "
        "again after the cut changed (replace: true swaps the old ones: the clips marked sfx). A music "
        "clip with duck: true dips under a voice, not under these sounds"
    ),
}


# --- the two sets ---------------------------------------------------------------


def library() -> list[dict]:
    """The built-in sounds: ``{name, file, kind, anchor, duration}`` each,
    from the folder's ``index.json``, else every sound file in it by its
    name. An empty list when the image has none. Blocking."""
    folder = Path(SOUNDS_DIR)
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    files = {n for n in names if n.lower().endswith(_AUDIO_EXTS)}
    entries: list[dict] = []
    try:
        if (folder / "index.json").stat().st_size <= _INDEX_MAX_BYTES:
            raw = json.loads((folder / "index.json").read_text(encoding="utf-8"))
            entries = raw.get("sounds", []) if isinstance(raw, dict) else []
    except (OSError, ValueError):
        entries = []
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("file") not in files:
            continue
        name = str(entry.get("name") or Path(entry["file"]).stem)
        out.append({"name": name, "file": entry["file"], "kind": str(entry.get("kind") or name.split("-")[0]),
                    "anchor": max(0.0, float(entry.get("anchor") or 0.0)),
                    "duration": max(0.0, float(entry.get("duration") or 0.0)),
                    "by_name": entry.get("by_name") is True})
    if not out:
        out = [{"name": Path(f).stem, "file": f, "kind": Path(f).stem.split("-")[0], "anchor": 0.0, "duration": 0.0}
               for f in sorted(files)]
    return out


def kind_of_name(filename: str) -> str | None:
    """The kind a file's name tells: its first whole word that is one of
    ``KIND_WORDS`` (a plural counts), or None. "white-noise" tells nothing:
    "hit" must be a word of its own. "camera" names a shutter only when no
    other kind word is in the name: "camera move whoosh" is a whoosh."""
    found = []
    for word in re.findall(r"[a-z]+", Path(filename).stem.lower()):
        for form in (word, word[:-1] if word.endswith("s") else "", word[:-2] if word.endswith("es") else ""):
            if form in KIND_WORDS:
                found.append(form)
                break
    return next((KIND_WORDS[w] for w in found if w != "camera"), KIND_WORDS["camera"] if found else None)


def _named_in_json(raw) -> dict[str, dict]:
    """A folder's ``sounds.json`` as ``{file: {kind?, anchor?}}``. Both
    shapes are read: ``{"sounds": [{"file": ...}]}`` and ``{file: {...}}``.
    Anything else in it is left out."""
    if isinstance(raw, dict) and isinstance(raw.get("sounds"), list):
        pairs = [(e.get("file"), e) for e in raw["sounds"] if isinstance(e, dict)]
    elif isinstance(raw, dict):
        pairs = [(name, e) for name, e in raw.items() if isinstance(e, dict)]
    else:
        pairs = []
    out: dict[str, dict] = {}
    for name, entry in pairs:
        if not isinstance(name, str):
            continue
        kept: dict = {}
        if entry.get("kind") in KINDS:
            kept["kind"] = entry["kind"]
        anchor = entry.get("anchor")
        if isinstance(anchor, (int, float)) and not isinstance(anchor, bool) and 0 <= anchor <= 3600:
            kept["anchor"] = float(anchor)
        out[name] = kept
    return out


def _list_sounds(container: str) -> tuple[list[str], bool, int, bool]:
    """The sound files of a folder beneath the mount (the first
    ``LIBRARY_MAX_FILES`` by name), whether it holds a ``sounds.json``, how
    many sound files were left out, and whether it has subfolders. No link
    is followed and no subfolder is entered."""
    root = shared._write_root()
    step = next(safe_fs.walk_beneath(root, safe_fs.rel_under(container, root), max_entries=LIBRARY_MAX_ENTRIES))
    files = sorted(n for n in step.files if n.lower().endswith(_AUDIO_EXTS) and not n.startswith("."))
    return (files[:LIBRARY_MAX_FILES], "sounds.json" in step.files, max(0, len(files) - LIBRARY_MAX_FILES),
            bool(step.dirs))


async def own_sounds(folder: str) -> tuple[list[dict], list[str], list[str]]:
    """The person's own sounds in ``folder`` (as the call wrote it): the
    ones whose kind is known, the names of the files whose kind is not, and
    what the answer must say about the rest of the folder. The folder and
    its ``sounds.json`` are judged for the session like any source."""
    container = await shared._resolve_path(folder)
    try:
        files, has_json, left_out, subfolders = await asyncio.to_thread(_list_sounds, container)
    except safe_fs.TooManyEntries:
        raise ValueError(f"library '{folder}' holds more than {LIBRARY_MAX_ENTRIES} entries: put the sounds "
                         "for this edit in a folder of their own") from None
    except (OSError, StopIteration):
        raise ValueError(f"library '{folder}' is not a folder the tool can list") from None
    notes = []
    if left_out:
        notes.append(f"the first {LIBRARY_MAX_FILES} sound files of {folder} by name were read, {left_out} "
                     "were left out")
    if subfolders:
        notes.append(f"the subfolders of {folder} are not read")
    named: dict[str, dict] = {}
    if has_json:
        try:
            path = await shared._resolve_path(f"{folder}/sounds.json")
            named = _named_in_json(json.loads(
                (await asyncio.to_thread(shared.safe_read_bytes, path, _INDEX_MAX_BYTES)).decode("utf-8")))
        except (OSError, ValueError):
            named = {}
    known, unknown = [], []
    for file in files:
        entry = named.get(file, {})
        kind = entry.get("kind") or kind_of_name(file)
        if kind is None:
            unknown.append(file)
            continue
        known.append({"name": Path(file).stem, "file": file, "kind": kind, "anchor": entry.get("anchor"),
                      "duration": 0.0, "own": True})
    return known, unknown, notes


# A riser ends where its last 5 ms this far under its loudest end: a tail of
# silence or reverb after it does not count.
RISER_END_DB = -30.0


def measured_anchor(kind: str, samples, sr: int) -> tuple[float, float]:
    """``(anchor, duration)`` of a sound read as mono samples: a riser's
    anchor is the end of its last loud 5 ms (within ``RISER_END_DB`` of its
    loudest), any other kind's the middle of its loudest 5 ms."""
    import numpy as np

    duration = len(samples) / sr
    if len(samples) == 0:
        return round(duration, 3), round(duration, 3)
    window = max(1, int(0.005 * sr))
    count = max(1, len(samples) // window)
    frames = np.asarray(samples[:count * window], dtype=np.float64).reshape(count, -1)
    power = (frames ** 2).mean(axis=1)
    if kind == "riser":
        loud = np.nonzero(power >= power.max() * 10 ** (RISER_END_DB / 10))[0]
        return round(min(duration, (int(loud[-1]) + 1) * window / sr), 3), round(duration, 3)
    loudest = int(np.argmax(power))
    return round((loudest + 0.5) * window / sr, 3), round(duration, 3)


async def _measure(sound: dict, container_path: str) -> None:
    """Give one of the person's sounds its length, and its anchor when
    ``sounds.json`` named none: the file is read once, through the door."""
    import numpy as np

    import fftools

    raw, _ = await fftools.run_ffmpeg(
        ["-i", container_path, "-vn", "-ac", "1", "-ar", str(_MEASURE_SR), "-t", str(_MEASURE_S),
         "-f", "f32le", "pipe:1"], timeout=120, heavy=False, capture_stdout=True)
    anchor, duration = measured_anchor(sound["kind"], np.frombuffer(raw, dtype="<f4"), _MEASURE_SR)
    sound["duration"] = duration
    if sound["anchor"] is None:
        sound["anchor"] = anchor
    sound["anchor"] = min(float(sound["anchor"]), duration)


def pick(sounds: list[dict], wanted) -> list[dict]:
    """The sounds a call's word names: a sound's own name, or a kind (every
    sound of it but those for a special moment, to rotate through), or a
    list of either. The person's own
    sounds come before the built-in ones in ``sounds``: for a name or a
    kind both sets have, theirs are taken."""
    words = wanted if isinstance(wanted, list) else [wanted]
    found: list[dict] = []
    for word in words:
        if not isinstance(word, str) or not word:
            raise ValueError("a sound is named by its name or its kind, such as 'whoosh' or 'click-a'")
        match = ([s for s in sounds if s["name"] == word]
                 or [s for s in sounds if s["kind"] == word and not s.get("by_name")])
        if not match:
            kinds = sorted({s["kind"] for s in sounds})
            raise ValueError(f"no sound is named or is of kind '{word}'. Kinds: {', '.join(kinds)}; "
                             f"names: {', '.join(s['name'] for s in sounds)}")
        if any(s.get("own") for s in match):
            match = [s for s in match if s.get("own")]
        found += [s for s in match if not any(s is f for f in found)]
    return found


# --- the timeline's events --------------------------------------------------------


def events(resolved: dict, timeline: dict, on: list[str]) -> list[tuple[float, str]]:
    """``(time, event)`` for every place a sound belongs, in time order: a
    hard cut at the join, a transition that moves at its middle (an
    overlapping one) or at its cut (a preset styled around a hard cut), and
    an overlay clip at its start."""
    out: list[tuple[float, str]] = []
    base = comp_mod.base_track(resolved).get("clips", [])
    for entry in timeline["base"][1:]:
        clip = base[entry["index"]]
        trans = clip.get("transition_in") if isinstance(clip.get("transition_in"), dict) else None
        kind = (trans or {}).get("type", "cut")
        if kind == "cut":
            if "cuts" in on:
                out.append((entry["start"], "cuts"))
        elif "transitions" in on and kind not in SOFT_TRANSITIONS:
            overlap = entry["transition"] is not None
            out.append((entry["start"] + (comp_mod.transition_seconds(trans) / 2 if overlap else 0.0), "transitions"))
    if "text" in on:
        for track in resolved.get("tracks", []):
            if isinstance(track, dict) and track.get("kind") == "overlay":
                for clip in track.get("clips", []):
                    if isinstance(clip, dict) and isinstance(clip.get("start", 0), (int, float)):
                        out.append((float(clip.get("start", 0) or 0), "text"))
    return sorted(out)


def validate_clip(clip: dict, kind: str, where: str, issues: list, **ctx) -> None:
    from edit.rules import issue

    if "sfx" in clip and (kind != "audio" or not isinstance(clip["sfx"], str) or not clip["sfx"]):
        issue(issues, "error", where + ".sfx", "sfx marks an audio clip add_sound_design placed: the sound's name")


def _own_clips(track: dict) -> list[dict]:
    return [c for c in track.get("clips", []) if isinstance(c, dict) and c.get("sfx")]


def _sound_track(comp: dict) -> tuple[dict | None, int]:
    """The audio track that holds this op's earlier clips and its index, or
    ``(None, the index a new track would take)``."""
    tracks = comp.get("tracks") or []
    for index, track in enumerate(tracks):
        if isinstance(track, dict) and track.get("kind") == "audio" and _own_clips(track):
            return track, index
    return None, len(tracks)


def _number(op: dict, key: str, default, lo, hi, said: str, whole: bool = False):
    value = op.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)) or not lo <= value <= hi:
        raise ValueError(said)
    return value


def _moments(asked, sounds: list[dict]) -> list[tuple[float, dict]]:
    """A call's ``moments`` as ``(second, sound)``: several of one kind
    rotate through it."""
    said = "moments is a list of {t: a second of the timeline, sound: a sound's name or kind}"
    if not isinstance(asked, list) or len(asked) > 500:
        raise ValueError(said)
    out: list[tuple[float, dict]] = []
    taken: dict[str, int] = {}
    for m in asked:
        if (not isinstance(m, dict) or set(m) != {"t", "sound"} or not isinstance(m["sound"], str)
                or isinstance(m["t"], bool) or not isinstance(m["t"], (int, float)) or not 0 <= m["t"] < 1e6):
            raise ValueError(said)
        found = pick(sounds, m["sound"])
        out.append((float(m["t"]), found[taken.get(m["sound"], 0) % len(found)]))
        taken[m["sound"]] = taken.get(m["sound"], 0) + 1
    return out


async def add_sound_design(comp: dict, op: dict) -> str:
    import renderer

    folder = op.get("folder")
    if folder is not None and (not isinstance(folder, str) or not folder.strip()):
        raise ValueError("folder is a workspace folder the built-in sounds are copied into")
    folder = folder.rstrip("/") if folder else None
    own_folder = op.get("library")
    if own_folder is not None and (not isinstance(own_folder, str) or not own_folder.strip()):
        raise ValueError("library is a workspace folder of the person's own sounds")
    own_folder = own_folder.rstrip("/") if own_folder else None
    asked = op.get("moments") or []
    on = op.get("on", [] if asked else list(DEFAULT_ON))
    on = [on] if isinstance(on, str) else on
    if not isinstance(on, list) or not (on or asked) or any(e not in EVENTS for e in on):
        raise ValueError(f"on is a list of {', '.join(EVENTS)}")
    gain = _number(op, "gain_db", -14, -60, 12, "gain_db is a number from -60 to 12")
    min_gap = _number(op, "min_gap", 0.4, 0, 60, "min_gap is a number of seconds from 0 to 60")
    most = _number(op, "max", 60, 1, 500, "max is a whole number from 1 to 500", whole=True)
    wanted = op.get("sounds") or {}
    if not isinstance(wanted, dict) or set(wanted) - set(EVENTS):
        raise ValueError(f"sounds is an object with keys from {', '.join(EVENTS)}")

    theirs, unknown, notes = await own_sounds(own_folder) if own_folder else ([], [], [])
    builtin = await asyncio.to_thread(library)
    if not theirs and not builtin:
        raise ValueError(NO_SOUNDS if not own_folder else
                         f"library '{own_folder}' holds no sound whose kind is known, and the built-in "
                         "sounds are not in this image")
    choice = {event: pick(theirs + builtin, wanted.get(event, DEFAULT_KIND[event])) for event in on}
    moments = _moments(asked, theirs + builtin)

    try:
        resolved, media_info, issues = await renderer.prepare(comp, shared._resolve_path)
    except FileNotFoundError as exc:
        raise ValueError("the composition has an error to fix first: a file it names is not there "
                         f"({Path(str(exc.filename or exc)).name})") from None
    errors = [i["message"] for i in issues if i["level"] == "error"]
    if errors:
        raise ValueError(f"the composition has an error to fix first: {errors[0]}")
    timeline = comp_mod.compute_timeline(resolved, media_info)
    end = timeline["duration"]

    # Which sound goes where, before anything is read or written.
    late = [when for when, _ in moments if when > end]
    if late:
        raise ValueError(f"a moment at {late[0]:g} s is past the end of the timeline ({end:g} s)")
    plan: list[tuple[float, str, dict]] = [(when, "moments", sound) for when, sound in moments]
    counts = {"moments": len(moments), **{event: 0 for event in on}}
    skipped = 0
    # An event gives way to a sound already near it, an asked moment's first.
    for when, event in events(resolved, timeline, on) if on else []:
        if when >= end or len(plan) >= most or any(abs(when - taken) < min_gap for taken, _, _ in plan):
            skipped += 1
            continue
        plan.append((when, event, choice[event][counts[event] % len(choice[event])]))
        counts[event] += 1
    plan.sort(key=lambda p: p[0])
    if not plan:
        raise ValueError("every event is closer to another than min_gap, or past max" if skipped else
                         f"the timeline has no place for a sound on {' or '.join(on)}"
                         + ("" if "cuts" in on else " (a plain cut takes one only when on names cuts, "
                                                    "and a soft transition takes none)"))
    used = list({id(s): s for _, _, s in plan}.values())
    copied = sorted({s["file"] for s in used if not s.get("own")})
    if copied and not folder:
        raise ValueError("folder is needed: a workspace folder the built-in sounds are copied into, "
                         "such as the composition's own folder with /sfx")

    # Every file is judged before the first is read or written, and the
    # composition changes only once the copies landed: a refused call
    # changes nothing.
    own_paths = {s["file"]: await shared._resolve_path(f"{own_folder}/{s['file']}") for s in used if s.get("own")}
    targets = {file: await shared._resolve_path(f"{folder}/{file}", writing=True) for file in copied}
    for sound in used:
        if sound.get("own"):
            await _measure(sound, own_paths[sound["file"]])
    placed: list[dict] = []
    for when, _event, sound in plan:
        start = when - sound["anchor"]
        place = own_folder if sound.get("own") else folder
        clip = {"src": f"{place}/{sound['file']}", "start": round(max(0.0, start), 3),
                "gain_db": gain, "label": LABEL + sound["name"], "sfx": sound["name"]}
        if start < 0:
            clip["in"] = round(-start, 3)
        if sound["duration"] and clip["start"] + sound["duration"] - clip.get("in", 0.0) > end:
            clip["out"] = round(max(clip.get("in", 0.0) + 0.05, end - clip["start"] + clip.get("in", 0.0)), 3)
        placed.append(clip)
    for file, target in targets.items():
        await asyncio.to_thread(shared.place_copy, os.path.join(SOUNDS_DIR, file), target)
        await shared._notify_file_written(target)
    track, track_index = _sound_track(comp)
    removed = 0
    if track is None:
        track = {"kind": "audio", "clips": []}
        comp.setdefault("tracks", []).append(track)
    elif op.get("replace", True):
        mine = _own_clips(track)
        removed = len(mine)
        track["clips"] = [c for c in track.get("clips", []) if not any(c is m for m in mine)]
    track.setdefault("clips", []).extend(placed)
    track["clips"].sort(key=lambda c: float(c.get("start", 0) or 0))

    parts = ", ".join(f"{n} on {e}" for e, n in counts.items() if n)
    line = f"placed {len(placed)} sound(s) ({parts}) on audio track {track_index}"
    if own_paths:
        line += f"; from {own_folder}, used where they are: {', '.join(sorted(s['name'] for s in used if s.get('own')))}"
    if copied:
        line += f"; built-in, copied to {folder}: {', '.join(sorted(s['name'] for s in used if not s.get('own')))}"
    if removed:
        line += f"; {removed} earlier sound clip(s) replaced"
    if skipped:
        line += f"; {skipped} event(s) left silent (closer than {min_gap:g}s to another, or past max)"
    if unknown:
        shown = ", ".join(unknown[:12]) + (f" and {len(unknown) - 12} more" if len(unknown) > 12 else "")
        line += (f"; not used from {own_folder}, their kind is not in their name: {shown} (put the kind in "
                 "the file's name, or name it in a sounds.json there)")
    for note in notes:
        line += f"; {note}"
    return line


OPS = {"add_sound_design": add_sound_design}
