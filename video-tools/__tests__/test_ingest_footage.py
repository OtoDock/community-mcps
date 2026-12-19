"""log_footage: the guess of where speech is (on sounds made here), and the
tool on a folder of three synthesized clips with the image's ffmpeg: the
log's files, the sidecars a second run reads back, one memory claim per
ffmpeg run, and the files written late."""

import asyncio
import json
import subprocess

import numpy as np
import pytest

import shared
from conftest import HAVE_FFMPEG, same_path
from ingest import footage

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
SR = footage.SPEECH_SR


def _ff(*args):
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=120)  # noqa: S603


# --- sounds made here -----------------------------------------------------------


def _talk(seconds: float, seed: int = 1) -> np.ndarray:
    """A stand-in for a voice: syllables of uneven length with pauses, most
    of them a pitched buzz (harmonics of about 120 Hz, stronger around two
    formants), some a hiss as a consonant is, over a low room noise."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * SR)) / SR
    pitch = 120 + 15 * np.sin(2 * np.pi * 0.7 * t)
    phase = 2 * np.pi * np.cumsum(pitch) / SR
    vowel = np.zeros_like(t)
    for k in range(1, 28):
        freq = 120 * k
        vowel += (np.exp(-((freq - 600) / 300) ** 2) + 0.5 * np.exp(-((freq - 1700) / 400) ** 2)) * np.sin(k * phase)
    vowel /= np.max(np.abs(vowel))
    hiss = rng.standard_normal(len(t)) * 0.35
    sound = np.zeros_like(t)
    at = 0.0
    while at < seconds:
        on = rng.uniform(0.12, 0.26)
        a, b = int(at * SR), int(min(seconds, at + on) * SR)
        source = hiss if rng.random() < 0.3 else vowel
        sound[a:b] = source[a:b] * np.hanning(max(2, b - a))[: b - a] * rng.uniform(0.6, 1.0)
        at += on + (rng.uniform(0.25, 0.45) if rng.random() < 0.15 else rng.uniform(0.03, 0.09))
    return 0.3 * sound + 0.002 * rng.standard_normal(len(t))


def _tone(seconds: float) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return 0.3 * (np.sin(2 * np.pi * 220 * t) + 0.5 * np.sin(2 * np.pi * 440 * t) + 0.3 * np.sin(2 * np.pi * 660 * t))


def _noise(seconds: float, level: float = 0.2, seed: int = 2) -> np.ndarray:
    return level * np.random.default_rng(seed).standard_normal(int(seconds * SR))


def _quiet(seconds: float) -> np.ndarray:
    return 0.0005 * np.random.default_rng(3).standard_normal(int(seconds * SR))


def _covered(spans, start, end) -> float:
    return sum(max(0.0, min(b, end) - max(a, start)) for a, b in spans) / (end - start)


def test_talk_is_found_where_it_is():
    sound = np.concatenate([_quiet(3), _talk(6), _quiet(3)])
    spans = footage.speech_spans(sound)
    assert spans, "talk was not found"
    assert _covered(spans, 3.3, 8.7) > 0.8
    assert _covered(spans, 0, 2.5) == 0 and _covered(spans, 9.5, 12) == 0


@pytest.mark.parametrize("make", [_tone, _noise, _quiet])
def test_a_held_note_wind_and_silence_are_not_talk(make):
    assert footage.speech_spans(make(8)) == []


def test_a_beat_of_noise_bursts_is_not_talk():
    """Level that rises and falls is not enough: the sound must be tonal."""
    t = np.arange(8 * SR) / SR
    bursts = _noise(8) * (np.sin(2 * np.pi * 3 * t) > 0)
    assert footage.speech_spans(bursts) == []


def test_talk_over_a_quiet_bed_is_still_found():
    sound = _talk(6) + 0.03 * _tone(6)
    assert _covered(footage.speech_spans(sound), 0.3, 5.7) > 0.7


def test_a_blip_is_dropped_and_a_long_pause_splits():
    sound = np.concatenate([_quiet(2), _talk(0.3), _quiet(4)])
    assert footage.speech_spans(sound) == []
    spans = footage.speech_spans(np.concatenate([_talk(4, 4), _quiet(3), _talk(4, 5)]))
    assert len(spans) == 2 and spans[0][1] < 4.6 and spans[1][0] > 6.4


def test_too_little_sound_is_no_answer():
    assert footage.speech_spans(np.zeros(100)) == []
    assert footage.speech_spans([]) == []


def test_times_read_as_minutes_and_hours():
    assert footage.clock(0) == "0:00.0" and footage.clock(75.25) == "1:15.2"
    assert footage.clock(59.96) == "1:00.0" and footage.clock(3600) == "1:00:00.0"


def test_thumbnails_sit_in_each_shot_when_there_are_few():
    shots = [{"start": 0, "end": 2}, {"start": 2, "end": 6}]
    assert footage._thumb_times(shots, 6) == [1.0, 4.0]
    assert footage._thumb_times([{"start": 0, "end": 10}], 10) == [1.0, 3.0, 5.0, 7.0, 9.0]
    assert len(footage._thumb_times([{"start": i, "end": i + 1} for i in range(30)], 30)) == footage.THUMBS


def test_a_sidecar_entry_is_reused_only_for_the_same_file():
    source = {"size": 10, "mtime_ns": 5}
    assert footage._kept({"source": source, "duration": 1}, source, 99)
    assert not footage._kept({"source": {"size": 11, "mtime_ns": 5}, "duration": 2.0}, source, 2.0)
    assert footage._kept({"duration": 2.0}, source, 2.03), "analyze_video's own entry, by its duration"
    assert not footage._kept({"duration": 2.0}, source, 2.5)
    assert not footage._kept(None, source, 2.0) and not footage._kept({"duration": "x"}, source, 2.0)


def test_a_measure_ffmpeg_prints_as_infinity_is_none():
    assert footage.finite("-inf") is None and footage.finite("-23.5") == -23.5 and footage.finite(None) is None
    assert footage.finite(10 ** 400) is None


# --- a folder of three clips -------------------------------------------------------


def _wav(path, samples):
    import soundfile as sf
    sf.write(str(path), samples.astype("float32"), SR)


@pytest.fixture(scope="module")
def shoot(tmp_path_factory):
    """Three clips: two shots with talk, one shot with a held note, one
    silent vertical clip. Beside them: a sound file, a text file, a hidden
    file and a subfolder."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not available")
    folder = tmp_path_factory.mktemp("shoot")
    talk, note = folder / "_talk.wav", folder / "_note.wav"
    _wav(talk, np.concatenate([_quiet(1), _talk(4), _quiet(1)]))
    _wav(note, _tone(4))
    enc = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    _ff("-f", "lavfi", "-i", "color=c=red:size=320x180:rate=24:duration=3",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=3", "-i", str(talk),
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1[v]", "-map", "[v]", "-map", "2:a", *enc, "-c:a", "aac",
        "-shortest", str(folder / "a-interview.mp4"))
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=4", "-i", str(note), *enc, "-c:a", "aac",
        "-shortest", str(folder / "b-broll.mp4"))
    _ff("-f", "lavfi", "-i", "smptebars=size=180x320:rate=30:duration=2", *enc, str(folder / "c-vertical.mov"))
    _ff("-i", str(talk), "-c:a", "libmp3lame", str(folder / "d-voice.mp3"))
    talk.unlink()
    note.unlink()
    (folder / "notes.txt").write_text("shot list")
    (folder / ".hidden.mp4").write_bytes(b"x")
    (folder / "broken.mp4").write_bytes(b"this is not a video")
    (folder / "sub").mkdir()
    (folder / "sub" / "deep.mp4").write_bytes(b"x")
    return folder


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.setattr(footage, "_resolve_path", same_path)

    def call(**args):
        return asyncio.run(footage.handle_log_footage(args))
    return call


def _text(result) -> str:
    return next(part.text for part in result if getattr(part, "type", "") == "text")


@needs_ffmpeg
def test_a_folder_is_logged_in_three_files(tool, shoot):
    result = tool(folder=str(shoot))
    text = _text(result)
    assert result[0].type == "image" and result[0].mimeType == "image/jpeg", "a small folder's sheet is shown"
    assert "5 clip(s) read" in text
    assert "written: " in text and text.count("footage-log.") == 3

    data = json.loads((shoot / "footage-log.json").read_text())
    clips = {c["name"]: c for c in data["clips"]}
    assert list(clips) == ["a-interview.mp4", "b-broll.mp4", "broken.mp4", "c-vertical.mov", "d-voice.mp3"]
    assert data["not_media"] == ["notes.txt"], "the hidden file, the subfolder and the log's own files are not listed"

    interview = clips["a-interview.mp4"]
    assert interview["video"] == {"width": 320, "height": 180, "fps": 24.0, "codec": "h264"}
    assert [round(s["start"]) for s in interview["shots"]] == [0, 3], "the cut at 3 s"
    assert interview["speech"] and interview["speech_seconds"] > 2.5
    assert 0.5 < interview["speech"][0]["start"] < 1.8 and 4.2 < interview["speech"][-1]["end"] < 5.6
    assert -40 < interview["loudness"]["integrated_lufs"] < -5

    broll = clips["b-broll.mp4"]
    assert len(broll["shots"]) == 1 and broll["speech"] == [] and broll["speech_seconds"] == 0
    vertical = clips["c-vertical.mov"]
    assert (vertical["video"]["width"], vertical["video"]["height"]) == (180, 320)
    assert "audio" not in vertical and "speech" not in vertical
    voice = clips["d-voice.mp3"]
    assert "video" not in voice and "shots" not in voice and voice["speech_seconds"] > 2.5
    assert "problem" in clips["broken.mp4"] and "duration" not in clips["broken.mp4"]

    log = (shoot / "footage-log.md").read_text()
    assert log.startswith("# Footage log: ")
    assert "| a-interview.mp4 | 0:06.0 | 320x180 @ 24 h264 | 2 |" in log
    assert "| c-vertical.mov | 0:02.0 | 180x320 @ 30 h264 | 1 | no sound |  |" in log
    assert "| broken.mp4 | ? | not read |" in log and "| d-voice.mp3 | 0:06" in log
    assert "## Not media\n- notes.txt" in log and "Use the Transcribe tool for the words." in log

    from PIL import Image
    sheet = Image.open(shoot / "footage-log.jpg")
    assert sheet.width == footage.THUMBS * (footage.THUMB_BOX + 6) + 6 and sheet.height > 3 * 100
    side = json.loads((shoot / "a-interview.analysis.json").read_text())
    assert side["video"]["threshold"] == 27.0 and side["speech"]["version"] == footage.SPEECH_VERSION


@needs_ffmpeg
def test_a_second_run_reads_the_sidecars_back(tool, shoot, monkeypatch):
    import analysis
    import fftools
    tool(folder=str(shoot))
    detected, ran = [], []
    real_detect, real_run = analysis._detect_shots, fftools.run_ffmpeg

    def detect(path, threshold, stop=None):
        detected.append(path)
        return real_detect(path, threshold, stop)

    async def run(args, **kwargs):
        ran.append(args)
        return await real_run(args, **kwargs)
    monkeypatch.setattr(analysis, "_detect_shots", detect)
    monkeypatch.setattr(footage, "run_ffmpeg", run)
    before = json.loads((shoot / "footage-log.json").read_text())
    tool(folder=str(shoot))
    assert detected == [] and ran == [], "nothing was measured again"
    after = json.loads((shoot / "footage-log.json").read_text())
    assert [c.pop("reused") for c in after["clips"] if "reused" in c] == [
        ["shots", "sound"], ["shots", "sound"], ["shots"], ["sound"]]
    for clip in before["clips"]:
        clip.pop("reused", None)
    assert after == before


@needs_ffmpeg
def test_a_changed_clip_is_measured_again(tool, shoot, tmp_path, monkeypatch):
    import shutil
    folder = tmp_path / "day"
    folder.mkdir()
    shutil.copy(shoot / "b-broll.mp4", folder / "clip.mp4")
    tool(folder=str(folder))
    shutil.copy(shoot / "a-interview.mp4", folder / "clip.mp4")
    data = json.loads(_reread(tool, folder))
    assert "reused" not in data["clips"][0] and len(data["clips"][0]["shots"]) == 2


def _reread(tool, folder) -> str:
    tool(folder=str(folder))
    return (folder / "footage-log.json").read_text()


@needs_ffmpeg
def test_each_ffmpeg_run_takes_its_own_claim_and_none_is_nested(tool, shoot, tmp_path, monkeypatch):
    import shutil

    import fftools
    folder = tmp_path / "day"
    folder.mkdir()
    for name in ("a-interview.mp4", "b-broll.mp4", "d-voice.mp3", "c-vertical.mov"):
        shutil.copy(shoot / name, folder / name)
    held, claims = [], []
    real = fftools._gate.acquire

    async def counting(claim):
        held.append(fftools._gate.held)
        claims.append(claim)
        await real(claim)
    monkeypatch.setattr(fftools._gate, "acquire", counting)
    tool(folder=str(folder))
    # The sound of three clips, the thumbnails of three, the sheet: seven
    # claims, each asked for while holding none.
    assert held == [0] * 7
    assert fftools._gate.held == 0
    width = footage.THUMBS * (footage.THUMB_BOX + 6) + 6
    assert claims[-1] == width * 3 * (22 + footage.THUMB_BOX + 14 + 6) * 3 * 2, "the sheet claims its canvas"


@needs_ffmpeg
def test_the_files_are_written_late(tool, shoot, tmp_path, monkeypatch):
    import shutil
    folder = tmp_path / "day"
    folder.mkdir()
    for name in ("a-interview.mp4", "b-broll.mp4"):
        shutil.copy(shoot / name, folder / name)
    real = footage._read_clip

    async def failing(path, name, *args):
        if name == "b-broll.mp4":
            raise RuntimeError("the second clip broke the run")
        return await real(path, name, *args)
    monkeypatch.setattr(footage, "_read_clip", failing)
    with pytest.raises(RuntimeError):
        tool(folder=str(folder))
    assert not list(folder.glob("footage-log.*")), "no half-written log"
    assert (folder / "a-interview.analysis.json").exists(), "the first clip's work is kept for the next run"


def _time_runs_out_after(monkeypatch, name: str) -> dict:
    """A clock that stands still until ``name`` has been read the first
    time, then is past the call's budget."""
    clock = {"t": 0.0, "fired": False}
    monkeypatch.setattr(footage, "_now", lambda: clock["t"])
    real = footage._read_clip

    async def read(path, clip, *args):
        out = await real(path, clip, *args)
        if clip == name and not clock["fired"]:
            clock["t"], clock["fired"] = footage.BUDGET_S + 1, True
        return out
    monkeypatch.setattr(footage, "_read_clip", read)
    return clock


@needs_ffmpeg
def test_the_time_that_ran_out_is_said_and_the_rest_listed(tool, shoot, tmp_path, monkeypatch):
    import shutil
    folder = tmp_path / "day"
    folder.mkdir()
    for name in ("a-interview.mp4", "b-broll.mp4", "c-vertical.mov"):
        shutil.copy(shoot / name, folder / name)
    _time_runs_out_after(monkeypatch, "a-interview.mp4")
    text = _text(tool(folder=str(folder)))
    assert "1 clip(s) read, 2 not read yet" in text and "Run log_footage again" in text
    data = json.loads((folder / "footage-log.json").read_text())
    assert data["not_read_yet"] == ["b-broll.mp4", "c-vertical.mov"]
    assert "problem" not in data["clips"][0] and len(data["clips"][0]["shots"]) == 2, "a was read whole"
    assert "## Not read yet" in (folder / "footage-log.md").read_text()


@needs_ffmpeg
def test_the_log_can_go_to_another_folder(tool, shoot, tmp_path, monkeypatch):
    import shutil
    folder, out = tmp_path / "card", tmp_path / "logs" / "day-1"
    folder.mkdir()
    shutil.copy(shoot / "c-vertical.mov", folder / "c.mov")
    monkeypatch.setattr(shared, "_on_a_computer", lambda path: str(path).startswith(str(folder)))
    assert tool(folder=str(folder)).startswith("Error: this folder is on a computer")

    async def nowhere(path):
        return None
    monkeypatch.setattr(shared, "_write_beside", nowhere)
    monkeypatch.setattr(shared, "_read_beside", nowhere)
    text = _text(tool(folder=str(folder), output_folder=str(out)))
    assert sorted(p.name for p in out.iterdir()) == ["footage-log.jpg", "footage-log.json", "footage-log.md"]
    assert not list(folder.glob("*.json")), "nothing is written beside a clip on a computer"
    assert "1 clip(s) read" in text


def test_a_folder_with_no_media_says_so(tool, tmp_path):
    (tmp_path / "notes.txt").write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.mp4").write_bytes(b"x")
    answer = tool(folder=str(tmp_path))
    assert answer == f"Error: '{tmp_path}' holds no video or sound file of its own (subfolders are not read)."
    assert tool().startswith("Error: folder is needed")
    assert "is not a folder the tool can list" in tool(folder=str(tmp_path / "notes.txt"))


@needs_ffmpeg
def test_an_interlaced_clip_is_named_on_its_line_and_the_folder_goes_on(tool, tmp_path):
    """OpenCV sees black in one: its shots are not searched, and the line
    says what to do."""
    import fftools

    enc = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x192:rate=30:duration=2", *enc, "-vf", "setfield=tff",
        "-flags", "+ildct+ilme", "-x264-params", "tff=1", str(tmp_path / "a-tape.mp4"))
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x192:rate=30:duration=2", *enc, str(tmp_path / "b-phone.mp4"))
    assert "2 clip(s) read" in _text(tool(folder=str(tmp_path)))
    clips = {c["name"]: c for c in json.loads((tmp_path / "footage-log.json").read_text())["clips"]}
    assert clips["a-tape.mp4"]["problem"] == fftools.INTERLACED
    assert len(clips["a-tape.mp4"]["shots"]) == 1 and "problem" not in clips["b-phone.mp4"]
    assert f"Problem: {fftools.INTERLACED}" in (tmp_path / "footage-log.md").read_text()


def test_more_clips_than_the_cap_are_named_not_dropped_in_silence(tool, tmp_path, monkeypatch):
    monkeypatch.setattr(footage, "MAX_CLIPS", 2)
    for i in range(4):
        (tmp_path / f"clip{i}.mp4").write_bytes(b"not media")
    text = _text(tool(folder=str(tmp_path)))
    assert "The folder holds 4 clips: the first 2 were read." in text
    data = json.loads((tmp_path / "footage-log.json").read_text())
    assert [c["name"] for c in data["clips"]] == ["clip0.mp4", "clip1.mp4"]
    assert data["not_read_yet"] == ["clip2.mp4", "clip3.mp4"]


def test_a_link_in_the_folder_is_not_followed(tool, tmp_path):
    outside = tmp_path.parent / "outside.mp4"
    outside.write_bytes(b"x")
    folder = tmp_path / "day"
    folder.mkdir()
    (folder / "link.mp4").symlink_to(outside)
    (folder / "real.mp4").write_bytes(b"not media")
    tool(folder=str(folder))
    data = json.loads((folder / "footage-log.json").read_text())
    assert [c["name"] for c in data["clips"]] == ["real.mp4"]


def test_each_clip_is_judged_for_the_session(tmp_path, monkeypatch):
    """The folder was judged, and so is each file in it: one the session may
    not read becomes a line with the reason, and is never opened."""
    for name in ("mine.mp4", "theirs.mp4"):
        (tmp_path / name).write_bytes(b"not media")
    asked = []

    async def judge(path, writing=False):
        asked.append((path.rsplit("/", 1)[-1], writing))
        if path.endswith("theirs.mp4"):
            raise ValueError("Cannot open 'theirs.mp4': not this session's file")
        return path
    monkeypatch.setattr(footage, "_resolve_path", judge)
    asyncio.run(footage.handle_log_footage({"folder": str(tmp_path)}))
    assert ("mine.mp4", False) in asked and ("theirs.mp4", False) in asked
    assert [name for name, writing in asked if writing] == ["footage-log.md", "footage-log.json", "footage-log.jpg"]
    data = json.loads((tmp_path / "footage-log.json").read_text())
    theirs = next(c for c in data["clips"] if c["name"] == "theirs.mp4")
    assert theirs["problem"] == "Cannot open 'theirs.mp4': not this session's file"


# --- the call's time, a log read back, and the stop -------------------------------


def _day(shoot, tmp_path, *names, to=None):
    import shutil
    folder = tmp_path / "day"
    folder.mkdir(exist_ok=True)
    for name in names:
        shutil.copy(shoot / name, folder / (to or {}).get(name, name))
    return folder


def _blocking_scan(monkeypatch, seen: dict, wait: float = 20.0):
    """A shot scan that runs until its stop is set (or ``wait`` passes) and
    says whether it saw the stop."""
    import threading

    import analysis
    started = threading.Event()

    def scan(path, threshold, stop=None):
        started.set()
        seen["scanned"] = seen.get("scanned", 0) + 1
        for _ in range(int(wait * 100)):
            if stop is not None and stop.is_set():
                seen["stopped"] = True
                raise shared.Stopped
            threading.Event().wait(0.01)
        return [(0.0, 1.0)]
    monkeypatch.setattr(analysis, "_detect_shots", scan)
    return started


@needs_ffmpeg
def test_a_clip_whose_scan_runs_past_the_time_is_left_for_the_next_run(tool, shoot, tmp_path, monkeypatch):
    """The second clip's scan is cut at the call's time: it is not read yet,
    the log is written, and the scan saw its stop."""
    folder = _day(shoot, tmp_path, "c-vertical.mov", "b-broll.mp4", to={"c-vertical.mov": "a.mov"})
    clock = {"t": 0.0}
    monkeypatch.setattr(footage, "_now", lambda: clock["t"])
    seen: dict = {}
    real_scan = __import__("analysis")._detect_shots
    blocking = {}
    _blocking_scan(monkeypatch, blocking)
    scan = __import__("analysis")._detect_shots

    def first_real_then_blocking(path, threshold, stop=None):
        if path.endswith("a.mov"):
            out = real_scan(path, threshold, stop)
            clock["t"] = footage.BUDGET_S - 0.4
            return out
        return scan(path, threshold, stop)
    monkeypatch.setattr(__import__("analysis"), "_detect_shots", first_real_then_blocking)
    text = _text(tool(folder=str(folder)))
    assert "1 clip(s) read, 1 not read yet" in text and "Run log_footage again" in text, text
    data = json.loads((folder / "footage-log.json").read_text())
    assert [c["name"] for c in data["clips"]] == ["a.mov"] and data["not_read_yet"] == ["b-broll.mp4"]
    assert blocking.get("stopped") is True, "the cut scan saw its stop"
    assert seen == {}


@needs_ffmpeg
def test_a_clip_the_run_started_with_that_still_does_not_fit_keeps_its_sound(tool, shoot, tmp_path, monkeypatch):
    """The run's first clip: its sound is read, its scan is cut with a
    problem line, and the next run moves on without scanning it again."""
    import analysis
    folder = _day(shoot, tmp_path, "b-broll.mp4", "c-vertical.mov")
    clock = {"t": 0.0}
    monkeypatch.setattr(footage, "_now", lambda: clock["t"])
    real_sound, real_scan = footage._sound, analysis._detect_shots

    async def sound(*args):
        out = await real_sound(*args)
        clock["t"] = footage.BUDGET_S - 0.4
        return out
    monkeypatch.setattr(footage, "_sound", sound)
    seen: dict = {}
    _blocking_scan(monkeypatch, seen)
    text = _text(tool(folder=str(folder)))
    data = json.loads((folder / "footage-log.json").read_text())
    broll = data["clips"][0]
    assert broll["name"] == "b-broll.mp4" and broll["problem"] == footage.TOO_LONG_SHOTS
    assert broll["too_long"] == "shots" and len(broll["shots"]) == 1 and broll["loudness"]
    assert data["not_read_yet"] == ["c-vertical.mov"] and "Run log_footage again" in text
    assert seen.get("stopped") is True

    clock["t"] = 0.0
    seen.clear()
    monkeypatch.setattr(footage, "_sound", real_sound)

    def counted(path, threshold, stop=None):
        seen["scanned"] = seen.get("scanned", 0) + 1
        return real_scan(path, threshold, stop)
    monkeypatch.setattr(analysis, "_detect_shots", counted)
    text = _text(tool(folder=str(folder)))
    data = json.loads((folder / "footage-log.json").read_text())
    assert [c["name"] for c in data["clips"]] == ["b-broll.mp4", "c-vertical.mov"] and data["not_read_yet"] == []
    assert data["clips"][0]["problem"] == footage.TOO_LONG_SHOTS
    assert seen.get("scanned") == 1, "only c was scanned: b was not tried again"


@needs_ffmpeg
def test_a_clip_after_clips_read_back_has_the_whole_call(tool, shoot, tmp_path, monkeypatch):
    """Clips read back from a first run take no time, so the first clip this
    run measures is the run's first: when it does not fit it keeps its
    sound, it is not left for a next run that would cut it again."""
    import shutil
    folder = _day(shoot, tmp_path, "a-interview.mp4")
    tool(folder=str(folder))
    shutil.copy(shoot / "b-broll.mp4", folder / "b-broll.mp4")
    clock = {"t": 0.0}
    monkeypatch.setattr(footage, "_now", lambda: clock["t"])
    real_sound = footage._sound

    async def sound(path, *args):
        out = await real_sound(path, *args)
        if path.endswith("b-broll.mp4"):
            clock["t"] = footage.BUDGET_S - 0.4
        return out
    monkeypatch.setattr(footage, "_sound", sound)
    _blocking_scan(monkeypatch, {})
    data = json.loads(_reread(tool, folder))
    a, b = data["clips"]
    assert a["reused"] == ["shots", "sound"] and data["not_read_yet"] == []
    assert b["too_long"] == "shots" and b["problem"] == footage.TOO_LONG_SHOTS and b["loudness"]


@needs_ffmpeg
def test_a_second_run_without_sidecars_reads_the_first_runs_log(tool, shoot, tmp_path, monkeypatch):
    """A folder nothing is written beside (a computer's): the first run's
    time runs out after a, and the second run reads a from the log and goes
    on to b."""
    folder = _day(shoot, tmp_path, "a-interview.mp4", "b-broll.mp4")
    out = tmp_path / "logs"

    async def nowhere(path):
        return None
    monkeypatch.setattr(shared, "_write_beside", nowhere)
    monkeypatch.setattr(shared, "_read_beside", nowhere)
    measured = []
    real_sound = footage._sound

    async def sound(path, *args):
        out_ = await real_sound(path, *args)
        if not out_[2]:
            measured.append(path.rsplit("/", 1)[-1])
        return out_
    monkeypatch.setattr(footage, "_sound", sound)
    clock = _time_runs_out_after(monkeypatch, "a-interview.mp4")
    first = _text(tool(folder=str(folder), output_folder=str(out)))
    assert "1 clip(s) read, 1 not read yet" in first and "come back from this log" in first
    clock["t"] = 0.0
    second = _text(tool(folder=str(folder), output_folder=str(out)))
    assert measured == ["a-interview.mp4", "b-broll.mp4"], "a was read once, b on the second run"
    assert "2 clip(s) read" in second and "not read yet" not in second
    data = json.loads((out / "footage-log.json").read_text())
    a, b = data["clips"]
    assert a["reused"] == ["shots", "sound"] and "reused" not in b
    assert len(a["shots"]) == 2 and a["speech_seconds"] > 2.5
    assert not list(folder.glob("*.json")), "nothing beside the clips"


@needs_ffmpeg
def test_an_earlier_log_is_used_only_for_the_same_file_and_only_what_it_holds(tool, shoot, tmp_path, monkeypatch):
    import shutil
    folder = _day(shoot, tmp_path, "b-broll.mp4")

    async def nowhere(path):
        return None
    monkeypatch.setattr(shared, "_write_beside", nowhere)
    monkeypatch.setattr(shared, "_read_beside", nowhere)
    tool(folder=str(folder))
    data = json.loads((folder / "footage-log.json").read_text())
    data["clips"][0]["shots"] = [{"index": 0, "start": "x", "end": 1, "duration": 1}]
    data["clips"][0]["speech"] = "nonsense"
    (folder / "footage-log.json").write_text(json.dumps(data))
    redone = json.loads(_reread(tool, folder))["clips"][0]
    assert "reused" not in redone and redone["shots"][0]["start"] == 0.0, "a malformed record is measured again"
    shutil.copy(shoot / "a-interview.mp4", folder / "b-broll.mp4")
    changed = json.loads(_reread(tool, folder))["clips"][0]
    assert "reused" not in changed and len(changed["shots"]) == 2, "another file under the same name"
    (folder / "footage-log.json").write_text("{not json")
    assert "1 clip(s) read" in _text(tool(folder=str(folder)))


@needs_ffmpeg
def test_a_cancel_during_the_scan_stops_it_and_writes_nothing(shoot, tmp_path, monkeypatch):
    monkeypatch.setattr(footage, "_resolve_path", same_path)
    folder = _day(shoot, tmp_path, "c-vertical.mov")
    seen: dict = {}
    started = _blocking_scan(monkeypatch, seen)

    async def run():
        task = asyncio.ensure_future(footage.handle_log_footage({"folder": str(folder)}))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert seen.get("stopped") is True, "the scan saw its stop"
    assert not list(folder.glob("footage-log.*"))


@needs_ffmpeg
def test_a_cancel_during_the_thumbnails_ends_the_call_and_writes_nothing(shoot, tmp_path, monkeypatch):
    import analysis
    monkeypatch.setattr(footage, "_resolve_path", same_path)
    folder = _day(shoot, tmp_path, "c-vertical.mov")
    state = {"started": False, "cancelled": False}

    async def strip(*args):
        state["started"] = True
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
    monkeypatch.setattr(analysis, "filmstrip", strip)

    async def run():
        task = asyncio.ensure_future(footage.handle_log_footage({"folder": str(folder)}))
        while not state["started"]:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state["cancelled"], "the thumbnails' run ended with the call, not after it"
    asyncio.run(run())
    assert not list(folder.glob("footage-log.*"))


@needs_ffmpeg
def test_a_stop_from_the_scan_ends_the_call_and_is_never_a_problem_line(tool, shoot, tmp_path, monkeypatch):
    import analysis
    folder = _day(shoot, tmp_path, "c-vertical.mov")

    def stopped(path, threshold, stop=None):
        raise shared.Stopped
    monkeypatch.setattr(analysis, "_detect_shots", stopped)
    with pytest.raises(shared.Stopped):
        tool(folder=str(folder))
    assert not list(folder.glob("footage-log.*"))


@needs_ffmpeg
@pytest.mark.parametrize(("part", "changed"), [("video", {"threshold": 30.0}), ("speech", {"version": 0})])
def test_a_sidecar_measured_another_way_is_measured_again(tool, shoot, tmp_path, monkeypatch, part, changed):
    folder = _day(shoot, tmp_path, "b-broll.mp4")
    tool(folder=str(folder))
    (folder / "footage-log.json").unlink()
    side = folder / "b-broll.analysis.json"
    data = json.loads(side.read_text())
    data[part].update(changed)
    side.write_text(json.dumps(data))
    clip = json.loads(_reread(tool, folder))["clips"][0]
    assert clip["reused"] == (["sound"] if part == "video" else ["shots"])


@needs_ffmpeg
def test_analyze_videos_entry_is_used_only_for_the_same_size_and_rate(tool, shoot, tmp_path, monkeypatch):
    folder = _day(shoot, tmp_path, "c-vertical.mov")
    side = folder / "c-vertical.analysis.json"
    entry = {"duration": 2.0, "fps": 30.0, "resolution": "180x320", "threshold": 27.0,
             "shots": [{"index": 0, "start": 0.0, "end": 1.0, "duration": 1.0},
                       {"index": 1, "start": 1.0, "end": 2.0, "duration": 1.0}]}
    side.write_text(json.dumps({"video": entry}))
    assert json.loads(_reread(tool, folder))["clips"][0]["reused"] == ["shots"]
    for changed in ({"resolution": "1920x1080"}, {"fps": 25.0}):
        (folder / "footage-log.json").unlink()
        side.write_text(json.dumps({"video": {**entry, **changed}}))
        clip = json.loads(_reread(tool, folder))["clips"][0]
        assert "reused" not in clip and len(clip["shots"]) == 1, f"{changed}: measured again"


@needs_ffmpeg
def test_the_sidecars_of_a_first_run_are_not_media_on_the_second(tool, shoot, tmp_path):
    folder = _day(shoot, tmp_path, "b-broll.mp4")
    (folder / "notes.txt").write_text("x")
    tool(folder=str(folder))
    assert (folder / "b-broll.analysis.json").exists()
    assert json.loads(_reread(tool, folder))["not_media"] == ["notes.txt"]


@needs_ffmpeg
def test_a_turned_clips_thumbnails_are_upright(shoot):
    from PIL import Image
    folder = shoot
    strip, times = asyncio.run(footage._thumbs(str(folder / "c-vertical.mov"), [0.5, 1.5], 180, 320))
    im = Image.open(__import__("io").BytesIO(strip))
    assert times == [0.5, 1.5] and im.height == footage.THUMB_BOX and im.width // 2 < im.height, "two upright frames"
    assert footage._thumb_height(1920, 1080) == 126 and footage._thumb_height(1080, 1920) == footage.THUMB_BOX


def test_the_log_tells_a_silent_track_from_a_clip_with_no_sound_track():
    """Only a track of digital silence is logged as "silent": a clip with no
    sound track says "no sound"."""
    video = {"width": 320, "height": 180, "fps": 30, "codec": "h264"}
    records = [{"name": "mute.mp4", "duration": 2.0, "video": video},
               {"name": "quiet.mp4", "duration": 2.0, "video": video, "audio": {"codec": "aac"},
                "loudness": {"integrated_lufs": None}},
               {"name": "talk.mp4", "duration": 2.0, "video": video, "audio": {"codec": "aac"},
                "loudness": {"integrated_lufs": -18.3}}]
    rows = footage.markdown_log("shoot", records, [], []).splitlines()
    assert "| mute.mp4 | 0:02.0 | 320x180 @ 30 h264 |  | no sound |  |" in rows
    assert "| quiet.mp4 | 0:02.0 | 320x180 @ 30 h264 |  | silent | none |" in rows
    assert "| talk.mp4 | 0:02.0 | 320x180 @ 30 h264 |  | -18.3 LUFS | none |" in rows
