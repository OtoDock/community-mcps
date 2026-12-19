"""``cut_out``: the matte's frames are the source's frames, the files it
writes and what it says of them, the smoothing, the kept matte, the memory
claim, the stop, the call's hour, and the model that is the tool's own
checked file.

Most tests stand a plain function in for the model, so they run anywhere.
The ones that need the real model read a local copy named by
``VIDEO_TOOLS_TEST_MODNET`` and skip without it, saying why."""

import asyncio
import contextlib
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import pytest
from conftest import HAVE_FFMPEG, same_path

import cutout
import fftools
import quickops
import reframe
import shared
import slowmo

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")

W, H, RATE = 320, 192, 30
REAL_MODEL = os.environ.get("VIDEO_TOOLS_TEST_MODNET", "")
PERSON_CLIP = os.environ.get("VIDEO_TOOLS_TEST_PERSON_CLIP", "")
needs_model = pytest.mark.skipif(
    not REAL_MODEL, reason="the MODNet file is not in git: name a local copy in VIDEO_TOOLS_TEST_MODNET")


def _run(coro):
    return asyncio.run(coro)


def _make(path, frames, rate=RATE, audio=False, extra=()):
    """A clip of ``frames`` (gray planes) at ``rate``, with a tone when asked."""
    sound = (["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"] if audio else [])
    proc = subprocess.Popen(
        [fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray",
         "-s", f"{frames[0].shape[1]}x{frames[0].shape[0]}", "-r", str(rate), "-i", "pipe:0", *sound,
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-pix_fmt", "yuv420p", "-g", "10",
         *(["-c:a", "aac", "-shortest"] if audio else []), *extra, str(path)],
        stdin=subprocess.PIPE)
    for frame in frames:
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0
    return path


def _counting(count=45):
    """Frames that say their own number: frame k is one gray, 5 levels
    brighter than the frame before."""
    return [np.full((H, W), 16 + 5 * k, np.uint8) for k in range(count)]


def _levels(path, pix_fmt="gray", size=None):
    """Every frame of a video as planes of ``pix_fmt``."""
    width, height = size or (W, H)
    channels = {"gray": 1, "rgba": 4}[pix_fmt]
    raw = subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", *(
        ["-c:v", "libvpx-vp9"] if str(path).endswith(".webm") else []), "-i", str(path), "-f", "rawvideo",
        "-pix_fmt", pix_fmt, "pipe:1"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, height, width, channels)


def _seen_by_the_model(path):
    """What the stand-in model answers for each frame of ``path``, as the
    gray level the matte carries: the frame's own brightness."""
    import cv2
    cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    out = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        out.append(float(frame[..., 1].mean()))
    cap.release()
    return out


@pytest.fixture
def stand_in(monkeypatch):
    """A model that answers each frame's own brightness as its matte, and
    counts its passes. The kept mattes go to a folder of this test's own."""
    calls = {"passes": 0, "loads": 0}

    def load():
        calls["loads"] += 1
        return object()

    def matte(net, small):
        calls["passes"] += 1
        return small[..., 1].astype(np.float32) / 255.0

    cache = Path(tempfile.mkdtemp(prefix="vt-test-mattes-"))
    monkeypatch.setattr(cutout, "load_model", load)
    monkeypatch.setattr(cutout, "matte_of", matte)
    monkeypatch.setattr(cutout, "model_there", lambda: True)
    monkeypatch.setattr(slowmo, "CACHE_DIR", cache)
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    yield calls
    shutil.rmtree(cache, ignore_errors=True)


def _cut(src, out, **op):
    return _run(quickops.handle_edit_video({"path": str(src), "output_path": str(out),
                                           "operations": [{"type": "cut_out", **op}]}))


# --- the matte's frames are the source's frames -----------------------------------


@pytest.mark.parametrize(("start", "first_frame", "said"), [(0.0, 0, "0"), (0.5, 15, "0.5"), (0.51, 16, "0.533")])
def test_the_matte_starts_with_the_first_frame_at_or_after_start(stand_in, tmp_path, start, first_frame, said):
    src = _make(tmp_path / "count.mp4", _counting())
    seen = _seen_by_the_model(src)
    text = _cut(src, tmp_path / "matte.mp4", start=start, end=1.2, smoothing=0)
    assert "ok: cut_out: this call's output is the matte: gray, white is the person" in text, text
    assert f"It starts at second {said} of the source: put it on an overlay clip of that source with in: {said}, " \
           'as mask {"video": <the matte>}' in text
    matte = _levels(tmp_path / "matte.mp4")
    count = round((1.2 - first_frame / RATE) * RATE)
    assert len(matte) == count and f"{count} frames" in text
    for n in (0, 1, 2, count // 2, count - 1):
        assert abs(float(matte[n].mean()) - seen[first_frame + n]) < 1.5, (
            f"matte frame {n} is not source frame {first_frame + n}")


def _coded(count):
    """Frame k carries k in two halves: left 16 + 5 * (k % 40), right
    16 + 5 * (k // 40), so frames past 48 still say their number."""
    frames = []
    for k in range(count):
        frame = np.empty((H, W), np.uint8)
        frame[:, :W // 2] = 16 + 5 * (k % 40)
        frame[:, W // 2:] = 16 + 5 * (k // 40)
        frames.append(frame)
    return frames


def _which(plane) -> int:
    left = float(plane[:, 20:W // 2 - 20].mean())
    right = float(plane[:, W // 2 + 20:W - 20].mean())
    return round((right - 16) / 5) * 40 + round((left - 16) / 5)


@pytest.mark.parametrize("start", [2.5, 4.0, 6.1])
def test_a_start_past_two_seconds_seeks_and_starts_on_its_frame(stand_in, tmp_path, start):
    """Past 2 s the op seeks before it walks: the matte still starts with
    the first frame at or after start, and the answer names its second."""
    src = _make(tmp_path / "coded.mp4", _coded(240))
    text = _cut(src, tmp_path / "matte.mp4", start=start, end=start + 0.5, smoothing=0)
    first = round(start * RATE + 0.4999)
    matte = _levels(tmp_path / "matte.mp4")
    assert [_which(m[..., 0]) for m in matte[:3]] == [first, first + 1, first + 2], text
    said = math.floor(first / RATE * 1000 + 1e-6) / 1000
    assert f"It starts at second {said:g} of the source" in text


def test_a_seek_that_lands_past_start_is_read_again_from_the_beginning(stand_in, tmp_path, monkeypatch):
    """A container whose seek lands three seconds past the place asked, so
    past start itself: the op reads the file from its beginning instead,
    and the matte still starts on its frame."""
    import cv2

    import shared
    src = _make(tmp_path / "coded.mp4", _coded(240))
    real_open = shared.open_capture
    seeks = []

    class Late:
        def __init__(self, cap):
            self.cap = cap

        def set(self, prop, value):
            if prop == cv2.CAP_PROP_POS_MSEC:
                seeks.append(value)
                value += 3000
            return self.cap.set(prop, value)

        def __getattr__(self, name):
            return getattr(self.cap, name)
    monkeypatch.setattr(shared, "open_capture", lambda path, **kw: Late(real_open(path, **kw)))
    _cut(src, tmp_path / "matte.mp4", start=4.0, end=4.5, smoothing=0)
    assert seeks == [2000.0], "one seek, two seconds early, then the file from its beginning"
    assert [_which(m[..., 0]) for m in _levels(tmp_path / "matte.mp4")[:2]] == [120, 121]


def test_a_file_with_rounded_frame_times_keeps_every_frame(stand_in, tmp_path):
    """Matroska keeps a frame's time in whole milliseconds (33, 67, 100):
    no frame of the matte is a repeat and none is left out."""
    src = _make(tmp_path / "count.mkv", _counting(40))
    seen = _seen_by_the_model(src)
    text = _cut(src, tmp_path / "matte.mp4", start=0.2, smoothing=0)
    assert "ok: cut_out" in text, text
    matte = _levels(tmp_path / "matte.mp4")
    assert len(matte) == 34
    assert [round(float(m.mean()) - s) for m, s in zip(matte, seen[6:])] == [0] * 34


def test_a_slower_clip_than_its_file_says_ends_where_its_frames_end(stand_in, tmp_path):
    """An end past the last frame adds no frame: the mask holds its last one."""
    src = _make(tmp_path / "count.mp4", _counting(20))
    text = _cut(src, tmp_path / "matte.mp4", start=0.3, end=40, smoothing=0)
    assert "11 frames (0.37 s at 30 fps, 320x192)" in text, text
    assert len(_levels(tmp_path / "matte.mp4")) == 11


def test_a_file_whose_sound_runs_past_its_picture_gets_a_matte_as_long_as_its_picture(stand_in, tmp_path):
    """The container says 2 s and the picture ends at 20 frames: the matte
    stops at the last frame, it does not repeat it to the container's end."""
    src = tmp_path / "long-sound.mp4"
    proc = subprocess.Popen(
        [fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray",
         "-s", f"{W}x{H}", "-r", str(RATE), "-i", "pipe:0", "-f", "lavfi", "-i",
         "sine=frequency=440:sample_rate=48000:duration=2", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], stdin=subprocess.PIPE)
    for frame in _counting(20):
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0
    assert fftools.media_duration(_run(fftools.probe(str(src)))) > 1.9
    text = _cut(src, tmp_path / "matte.mp4", smoothing=0)
    assert "20 frames (0.67 s at 30 fps, 320x192)" in text, text
    assert len(_levels(tmp_path / "matte.mp4")) == 20


def test_a_turned_source_gets_a_matte_of_the_size_it_shows_at(stand_in, tmp_path):
    flat = _make(tmp_path / "flat.mp4", _counting(12))
    turned = tmp_path / "turned.mp4"
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-display_rotation", "90",
                    "-i", str(flat), "-c", "copy", str(turned)], check=True)
    text = _cut(turned, tmp_path / "matte.mp4", smoothing=0)
    assert f"{H}x{W})" in text, text
    assert len(_levels(tmp_path / "matte.mp4", size=(H, W))) == 12


# --- the files it writes ----------------------------------------------------------


def test_the_matte_is_lossless_gray_video_at_the_sources_rate(stand_in, tmp_path, monkeypatch):
    ramp = np.tile(np.linspace(0.0, 1.0, 640, dtype=np.float32), (384, 1))
    monkeypatch.setattr(cutout, "matte_of", lambda net, small: ramp)
    src = _make(tmp_path / "count.mp4", _counting(12), rate=25)
    assert "12 frames (0.48 s at 25 fps" in _cut(src, tmp_path / "matte.mp4", smoothing=0)
    info = _run(fftools.probe(str(tmp_path / "matte.mp4")))
    stream = fftools.video_stream(info)
    assert (stream["codec_name"], stream["width"], stream["height"], stream["avg_frame_rate"]) == ("h264", W, H, "25/1")
    assert fftools.audio_stream(info) is None
    import cv2
    wanted = np.clip(cv2.resize(ramp, (W, H), interpolation=cv2.INTER_LINEAR) * 255.0 + 0.5, 0, 255).astype(np.uint8)
    for frame in _levels(tmp_path / "matte.mp4"):
        assert np.array_equal(frame[..., 0], wanted), "the matte's own bytes come back: nothing is lost"


def test_alpha_saves_the_picture_with_the_matte_as_its_alpha_and_says_which_is_which(stand_in, tmp_path, monkeypatch):
    half = np.zeros((384, 640), np.float32)
    half[:, 320:] = 1.0
    monkeypatch.setattr(cutout, "matte_of", lambda net, small: half)
    src = _make(tmp_path / "count.mp4", [np.full((H, W), 180, np.uint8)] * 30, audio=True)
    text = _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"), smoothing=0)
    assert "this call's output is the matte" in text and f"saved: {tmp_path}/matte.mp4" in text, text
    assert ("The cut-out with alpha (VP9 WebM, the picture with the matte as its alpha, with its sound) is "
            f"{tmp_path}/cut.webm") in text
    info = _run(fftools.probe(str(tmp_path / "cut.webm")))
    stream = fftools.video_stream(info)
    assert stream["codec_name"] == "vp9" and (stream.get("tags") or {}).get("alpha_mode") == "1"
    assert fftools.audio_stream(info)["codec_name"] == "opus"
    frames = _levels(tmp_path / "cut.webm", "rgba")
    assert len(frames) == 30
    assert frames[10][:, :150, 3].max() < 8 and frames[10][:, 170:, 3].min() > 247, "the matte is its alpha"
    shown = frames[10][:, 170:, :3].astype(float)
    assert abs(shown.mean() - _levels(src, "rgba")[10][..., :3].mean()) < 4, "the picture keeps its brightness"
    assert not list(tmp_path.glob("*.partial")) and not list(tmp_path.glob(".*"))


def test_a_source_without_sound_gets_an_alpha_file_without_sound(stand_in, tmp_path):
    src = _make(tmp_path / "count.mp4", _counting(10))
    text = _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"))
    assert "as its alpha) is" in text, text
    assert fftools.audio_stream(_run(fftools.probe(str(tmp_path / "cut.webm")))) is None


# --- the smoothing ---------------------------------------------------------------


def test_steady_holds_a_still_pixel_and_lets_a_moving_one_go():
    still = np.full((48, 64), 90, np.float32)
    steady = cutout.Steady(0.7)
    a, b = np.full((48, 64), 0.2, np.float32), np.full((48, 64), 0.8, np.float32)
    assert np.array_equal(steady(still, a), a), "the first matte is the model's"
    held = steady(still, b)
    assert held == pytest.approx(0.7 * 0.2 + 0.3 * 0.8), "a still pixel keeps 0.7 of its last matte"
    moved = still.copy()
    moved[:, 32:] = 200
    out = steady(moved, a)
    assert out[:, 40:] == pytest.approx(0.2), "where the picture moved the new matte takes over at once"
    assert out[:, :24] == pytest.approx(0.7 * float(held[0, 0]) + 0.3 * 0.2)


def test_steady_halves_the_shimmer_of_a_matte_on_a_still_picture():
    rng = np.random.default_rng(3)
    still = np.full((48, 64), 90, np.float32)
    steady = cutout.Steady()
    raw = [np.clip(0.5 + rng.normal(0, 0.1, (48, 64)), 0, 1).astype(np.float32) for _ in range(30)]
    held = [steady(still, m) for m in raw]

    def shimmer(frames):
        return float(np.mean([np.abs(x - y).mean() for x, y in zip(frames[5:], frames[4:])]))
    assert shimmer(held) < 0.5 * shimmer(raw)


def test_the_brightness_the_smoothing_reads_is_each_pixels_mean():
    """One bright pixel in a block of nine does not look like movement: the
    brightness at the model's size is the block's mean, not one sample."""
    frame = np.zeros((96, 96, 3), np.uint8)
    frame[1::3, 1::3] = 255
    gray = cutout.still_gray(frame, (32, 32))
    assert gray.shape == (32, 32) and gray.dtype == np.float32
    assert gray == pytest.approx(255 / 9, abs=1.0)


def test_smoothing_zero_gives_the_models_own_matte():
    steady = cutout.Steady(0.0)
    still = np.full((48, 64), 90, np.float32)
    steady(still, np.zeros((48, 64), np.float32))
    assert steady(still, np.ones((48, 64), np.float32)).min() == 1.0


# --- what it refuses -------------------------------------------------------------


def _error(text):
    assert text.endswith("Pipeline stopped — no output written."), text
    return text.splitlines()[0]


def _call(src, out, operations):
    return _run(quickops.handle_edit_video({"path": str(src), "output_path": str(out), "operations": operations}))


@pytest.mark.parametrize("operations", [
    [{"type": "trim", "start": 0.5, "end": 1.2}, {"type": "cut_out"}],
    [{"type": "cut_out", "alpha": "ALPHA"}, {"type": "resize", "short_side": 96}],
], ids=["a trim before it", "a resize after it"])
def test_cut_out_beside_another_op_is_refused_and_writes_nothing(stand_in, tmp_path, operations):
    """A matte made after a trim names a second of a file nobody keeps: the
    call is refused before any op runs."""
    src = _make(tmp_path / "count.mp4", _counting(45))
    for op in operations:
        if op.get("alpha") == "ALPHA":
            op["alpha"] = str(tmp_path / "cut.webm")
    text = _call(src, tmp_path / "out.mp4", operations)
    assert text == ("error: cut_out: cut_out reads the video as it is in the workspace: give it start and end, "
                    "in an edit_video call of its own\nPipeline stopped — no output written.")
    assert stand_in["loads"] == stand_in["passes"] == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["count.mp4"], "nothing is written"
    assert not list(slowmo.CACHE_DIR.iterdir())


def test_cut_out_refuses_a_steps_own_file(stand_in, tmp_path):
    """The op itself refuses a file a step before it made, whatever the call
    around it: its matte would name a second of a file nobody keeps."""
    src = _make(tmp_path / "count.mp4", _counting(20))
    step = tmp_path / "work" / "step0.mp4"
    step.parent.mkdir()
    shutil.copyfile(src, step)
    with pytest.raises(ValueError, match="in an edit_video call of its own"):
        _run(cutout.op_cut_out(str(step), step.parent / "step1", {"type": "cut_out"}))
    assert stand_in["loads"] == 0


@pytest.mark.parametrize("key", shared.OP_TYPE_KEYS)
def test_the_op_goes_by_any_name_edit_video_takes(stand_in, tmp_path, key):
    """``edit_video`` finds an operation's name under any of these keys, so
    the op's own check of its keys lets each of them through."""
    src, out = _make(tmp_path / "count.mp4", _counting(10)), tmp_path / "matte.mp4"
    text = _run(quickops.handle_edit_video({"path": str(src), "output_path": str(out),
                                            "operations": [{key: "cut_out"}]}))
    assert "ok: cut_out" in text and out.exists(), text


def test_what_a_call_may_ask(stand_in, tmp_path, monkeypatch):
    src = _make(tmp_path / "count.mp4", _counting(20))
    out = tmp_path / "matte.mp4"
    assert _error(_cut(src, out, feather=3)) == (
        "error: cut_out: unknown keys ['feather'] (known: start, end, alpha, smoothing)")
    assert "start (0.5 s) must come before end (0.5 s)" in _cut(src, out, start=0.5, end=0.5)
    assert "start is a second of the video, 0 or later" in _cut(src, out, start=-1)
    assert "smoothing is 0 (off) to 0.9" in _cut(src, out, smoothing=1.5)
    assert "alpha is a workspace path ending in .webm" in _cut(src, out, alpha="cut.mov")
    assert "alpha is a workspace path ending in .webm" in _cut(src, out, alpha=True)
    monkeypatch.setattr(cutout, "MAX_FRAMES", 10)
    assert _error(_cut(src, out)) == (
        "error: cut_out: cut_out reads every frame: 10 frames a call at most (0 s of this video), and this span "
        "has 20. Cut it in parts with start and end")
    assert stand_in["passes"] == 0 and not out.exists()


def test_a_file_with_no_video_is_refused(stand_in, tmp_path):
    sound = tmp_path / "tone.wav"
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=1", str(sound)], check=True)
    assert "cut_out needs a video, and this file has none" in _cut(sound, tmp_path / "matte.mp4")


def test_an_hdr_source_gets_its_matte_but_no_alpha_file(stand_in, tmp_path):
    # Tagged in the stream (BT.2020, PQ): ffmpeg 7.1 drops two of the three
    # tags given as output options.
    src = _make(tmp_path / "hdr.mp4", _counting(10), extra=(
        "-bsf:v", "h264_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9"))
    text = _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"))
    assert "the cut-out with alpha is 8-bit video, and this source is HDR or BT.2020" in text, text
    assert stand_in["passes"] == 0 and not (tmp_path / "cut.webm").exists()
    assert "ok: cut_out" in _cut(src, tmp_path / "matte.mp4")


def test_an_alpha_file_one_jobs_memory_cannot_hold_is_refused_and_the_matte_is_not(stand_in, tmp_path, monkeypatch):
    """The matte is written at every size. The alpha file is refused when its
    claim passes what one job has, with both numbers."""
    src = _make(tmp_path / "count.mp4", _counting(10))
    need = cutout.claim_bytes((W, H), True)
    monkeypatch.setattr(fftools, "render_budget_bytes", lambda: 400e6)
    text = _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"))
    assert _error(text) == (
        f"error: cut_out: the cut-out with alpha of a 320x192 video needs about {need / 1e6:,.0f} MB of memory, "
        "and one job of Video Tools has 400 MB here. Leave alpha out: the matte works at "
        "every size. Or ask an admin to give Video Tools more memory")
    assert stand_in["loads"] == 0 and not (tmp_path / "cut.webm").exists()
    assert "ok: cut_out" in _cut(src, tmp_path / "matte.mp4"), "the matte alone still runs"
    monkeypatch.setattr(fftools, "render_budget_bytes", lambda: need - 1)
    assert "Leave alpha out" in _cut(src, tmp_path / "other.mp4", start=0.1, alpha=str(tmp_path / "cut.webm"))
    monkeypatch.setattr(fftools, "render_budget_bytes", lambda: need)
    assert "The cut-out with alpha" in _cut(src, tmp_path / "other.mp4", start=0.1, alpha=str(tmp_path / "cut.webm"))


def test_the_default_container_holds_a_4k_alpha_file_and_not_a_6k_one(monkeypatch):
    """The compose file's 4g is 4 GiB: one job's budget there, as the tool
    computes it, holds an alpha file up to 4K."""
    monkeypatch.delenv("VIDEO_TOOLS_RENDER_BUDGET_MB", raising=False)
    monkeypatch.setattr(fftools, "_cgroup_memory_limit_bytes", lambda: 4 * 2 ** 30)
    room = fftools.render_budget_bytes()
    assert round(room / 1e6) == 3399, "about 3.4 GB"
    assert cutout.claim_bytes((3840, 2160), True) <= room < cutout.claim_bytes((6144, 3456), True)


def test_the_alpha_files_place_is_judged_before_any_work(stand_in, tmp_path, monkeypatch):
    async def judge(path, writing=False):
        if path.endswith(".webm"):
            assert writing
            raise ValueError("Cannot write 'cut.webm': not this session's place")
        return path
    # edit_video judges every file of its ops before the first one runs.
    monkeypatch.setattr(quickops, "_resolve_path", judge)
    src = _make(tmp_path / "count.mp4", _counting(10))
    text = _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"))
    assert _error(text) == "error: cut_out: Cannot write 'cut.webm': not this session's place"
    assert stand_in["loads"] == 0 and not list(slowmo.CACHE_DIR.iterdir())


# --- the model is the tool's own checked file -------------------------------------


def test_without_the_model_the_op_answers_one_plain_sentence(tmp_path, monkeypatch):
    monkeypatch.setattr(reframe, "MODELS_DIR", str(tmp_path / "no-models"))
    monkeypatch.setattr(slowmo, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    src = _make(tmp_path / "count.mp4", _counting(10))
    assert _error(_cut(src, tmp_path / "matte.mp4")) == (
        "error: cut_out: cut_out needs its model, and this install does not have it yet. Footage shot on a "
        "green screen needs none: key it in a composition with chromakey and despill")
    assert not (tmp_path / "matte.mp4").exists()
    with pytest.raises(ValueError, match="needs its model"):
        cutout.load_model()


def test_a_model_file_that_is_not_the_recorded_one_is_not_loaded(tmp_path, monkeypatch):
    monkeypatch.setattr(reframe, "MODELS_DIR", str(tmp_path))
    right = b"the model the tool was built for"
    monkeypatch.setattr(cutout, "MODEL_BYTES", len(right))
    monkeypatch.setattr(cutout, "MODEL_SHA256", hashlib.sha256(right).hexdigest())
    loaded = []
    import cv2
    monkeypatch.setattr(cv2.dnn, "readNetFromONNX", lambda data: loaded.append(bytes(data)) or "net")
    (tmp_path / cutout.MODEL_FILE).write_bytes(b"the model the tool was built foR")
    assert cutout.model_there(), "the size alone does not tell"
    with pytest.raises(ValueError, match="is not the file the tool was built for"):
        cutout.load_model()
    (tmp_path / cutout.MODEL_FILE).write_bytes(right + b"!")
    assert not cutout.model_there()
    with pytest.raises(ValueError, match="is not the file the tool was built for"):
        cutout.load_model()
    assert loaded == []
    (tmp_path / cutout.MODEL_FILE).write_bytes(right)
    assert cutout.load_model() == "net" and loaded == [right], "the bytes that were hashed are the bytes loaded"


# --- one claim, the stop, the hour ------------------------------------------------


def test_one_claim_at_the_gate_and_it_grows_with_the_frame_and_the_alpha(stand_in, tmp_path, monkeypatch):
    claims = []

    @contextlib.asynccontextmanager
    async def gate(claim=None):
        claims.append(claim)
        yield
    monkeypatch.setattr(fftools, "heavy_run", gate)
    src = _make(tmp_path / "count.mp4", _counting(10))
    assert "ok: cut_out" in _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"))
    assert claims == [cutout.claim_bytes((W, H), True)]
    hd, uhd = cutout.claim_bytes((1920, 1080), False), cutout.claim_bytes((3840, 2160), False)
    assert cutout.MODEL_CLAIM < hd < uhd
    assert hd < cutout.claim_bytes((1920, 1080), True) and uhd < cutout.claim_bytes((3840, 2160), True)
    assert cutout.claim_bytes((1920, 1080), True, reuse=True) == cutout.claim_bytes((1920, 1080), True) - cutout.MODEL_CLAIM, (
        "a kept matte needs no model")
    # The measured runs, in MB above the server: each claim covers its run.
    for size, alpha, held in (((1280, 720), False, 365), ((1920, 1080), False, 425), ((3840, 2160), False, 840),
                              ((1920, 1080), True, 903), ((3840, 2160), True, 2375)):
        assert held * 2 ** 20 * 1.15 < cutout.claim_bytes(size, alpha) < held * 2 ** 20 * 1.3, (size, alpha)


def test_the_stop_is_checked_before_every_frame(stand_in, tmp_path):
    src = _make(tmp_path / "count.mp4", _counting(30))
    stop = shared.Stop()
    real = cutout.matte_of

    def matte(net, small):
        if stand_in["passes"] == 8:      # four passes time the model, then four frames
            stop.set()
        return real(net, small)
    cutout.matte_of = matte
    partial = slowmo.CACHE_DIR / ".mezz-matte-test.mp4"
    with pytest.raises(shared.Stopped):
        cutout._cut(str(src), 0.0, 1.0, RATE, 0.0, str(partial), None, None, cutout._now(), stop=stop)
    assert stand_in["passes"] == 9, "the frame that saw the stop is the last one read"


def test_a_cancelled_call_leaves_no_partial_and_no_kept_matte(stand_in, tmp_path, monkeypatch):
    src = _make(tmp_path / "count.mp4", _counting(30))

    async def cancelled():
        task = asyncio.ensure_future(quickops.handle_edit_video({
            "path": str(src), "output_path": str(tmp_path / "matte.mp4"),
            "operations": [{"type": "cut_out", "alpha": str(tmp_path / "cut.webm")}]}))
        while stand_in["passes"] < 5:
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    real = cutout.matte_of

    def slow(net, small):
        import time
        time.sleep(0.02)
        return real(net, small)
    monkeypatch.setattr(cutout, "matte_of", slow)
    _run(cancelled())
    assert stand_in["passes"] < 34, "the work ended with the call"
    assert not list(slowmo.CACHE_DIR.iterdir()), "no partial and no kept matte"
    assert not (tmp_path / "matte.mp4").exists() and not (tmp_path / "cut.webm").exists()


def _clock(monkeypatch, per_pass):
    """A clock that only the model moves: ``per_pass`` seconds a pass."""
    now = {"t": 1000.0}
    real = cutout.matte_of

    def matte(net, small):
        now["t"] += per_pass
        return real(net, small)
    monkeypatch.setattr(cutout, "matte_of", matte)
    monkeypatch.setattr(cutout, "_now", lambda: now["t"])
    return now


def test_a_span_the_calls_hour_cannot_hold_is_refused_with_the_numbers(stand_in, tmp_path, monkeypatch):
    _clock(monkeypatch, 60.0)
    monkeypatch.setattr(cutout, "OVERHEAD", 0.5)
    src = _make(tmp_path / "count.mp4", _counting(30))
    text = _cut(src, tmp_path / "matte.mp4")
    assert _error(text) == (
        "error: cut_out: cut_out reads every frame, and this span would take about 45 min here "
        "(90.00 s a frame at 320x192, 30 frames). One call holds about 1 s of this video: "
        "cut the span in parts with start and end"), text
    assert stand_in["passes"] == 4, "four passes time the model, then the call ends"
    assert not list(slowmo.CACHE_DIR.iterdir()) and not (tmp_path / "matte.mp4").exists()


def test_the_alpha_file_counts_in_the_expected_time(stand_in, tmp_path, monkeypatch):
    _clock(monkeypatch, 60.0)
    monkeypatch.setattr(cutout, "OVERHEAD", 0.4)
    src = _make(tmp_path / "count.mp4", _counting(30))
    assert "ok: cut_out" in _cut(src, tmp_path / "matte.mp4", end=0.9)
    monkeypatch.setattr(cutout, "ALPHA_PER_MP", 30.0)
    text = _cut(src, tmp_path / "other.mp4", end=0.8, alpha=str(tmp_path / "cut.webm"))
    assert "this span would take about" in text and "One call holds about" in text, text


def test_a_run_that_passes_55_minutes_stops_with_a_sentence_and_leaves_nothing(stand_in, tmp_path, monkeypatch):
    now = _clock(monkeypatch, 1.0)
    real = cutout.matte_of

    def stalls(net, small):
        if stand_in["passes"] == 8:
            now["t"] += 4000.0           # the machine stood still for an hour
        return real(net, small)
    monkeypatch.setattr(cutout, "matte_of", stalls)
    src = _make(tmp_path / "count.mp4", _counting(30))
    text = _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"))
    assert _error(text) == (
        "error: cut_out: cut_out was stopped after 55 minutes, before the call's hour ended: the machine was "
        "slower than at its start. Nothing was written. Cut the span in parts with start and end")
    assert not list(slowmo.CACHE_DIR.iterdir())
    assert not (tmp_path / "matte.mp4").exists() and not (tmp_path / "cut.webm").exists()


def test_the_answer_says_what_the_work_took(stand_in, tmp_path, monkeypatch):
    _clock(monkeypatch, 4.0)
    src = _make(tmp_path / "count.mp4", _counting(30))
    text = _cut(src, tmp_path / "matte.mp4")
    assert "Took 2 min (4.00 s a frame in the model)" in text, text


# --- the kept matte ---------------------------------------------------------------


def test_a_second_call_for_the_span_does_not_run_the_model_again(stand_in, tmp_path):
    src = _make(tmp_path / "count.mp4", _counting(30))
    first = _cut(src, tmp_path / "matte.mp4", start=0.2, end=0.8)
    passes = stand_in["passes"]
    assert passes == 22 and "Took" in first
    again = _cut(src, tmp_path / "again.mp4", start=0.2, end=0.8)
    assert stand_in["passes"] == passes and stand_in["loads"] == 1
    assert "It starts at second 0.2 of the source" in again and "18 frames" in again
    assert "The matte was kept from an earlier call, so the model did not run again" in again
    assert (tmp_path / "again.mp4").read_bytes() == (tmp_path / "matte.mp4").read_bytes()
    kept = [p.name for p in slowmo.CACHE_DIR.iterdir()]
    assert len(kept) == 1 and kept[0].startswith("mezz-matte-") and kept[0].endswith(".mp4")


def test_the_alpha_file_of_a_kept_matte_needs_no_model(stand_in, tmp_path):
    src = _make(tmp_path / "count.mp4", _counting(30))
    seen = _seen_by_the_model(src)
    _cut(src, tmp_path / "matte.mp4", start=0.2, end=0.8, smoothing=0)
    passes = stand_in["passes"]
    text = _cut(src, tmp_path / "again.mp4", start=0.2, end=0.8, smoothing=0, alpha=str(tmp_path / "cut.webm"))
    assert stand_in["passes"] == passes
    assert "The matte was kept from an earlier call, and the alpha file took" in text, text
    frames = _levels(tmp_path / "cut.webm", "rgba")
    assert len(frames) == 18
    for n in (0, 9, 17):
        assert abs(float(frames[n][..., 3].mean()) - seen[6 + n]) < 4, "frame n's alpha is matte frame n"


def test_another_span_smoothing_agent_or_file_gets_its_own_matte(stand_in, tmp_path):
    src = _make(tmp_path / "count.mp4", _counting(30))
    key = cutout._key(str(src), 0.2, 0.8, 30.0, 0.7)
    assert key == cutout._key(str(src), 0.2, 0.8, 30.0, 0.7)
    others = {cutout._key(str(src), 0.3, 0.8, 30.0, 0.7), cutout._key(str(src), 0.2, 0.9, 30.0, 0.7),
              cutout._key(str(src), 0.2, 0.8, 25.0, 0.7), cutout._key(str(src), 0.2, 0.8, 30.0, 0.5)}
    token = shared._agent_var.set("another-agent")
    try:
        others.add(cutout._key(str(src), 0.2, 0.8, 30.0, 0.7))
    finally:
        shared._agent_var.reset(token)
    _make(src, _counting(31))
    others.add(cutout._key(str(src), 0.2, 0.8, 30.0, 0.7))
    assert len(others) == 6 and key not in others


def test_a_kept_matte_that_is_not_whole_is_removed_and_said(stand_in, tmp_path):
    src = _make(tmp_path / "count.mp4", _counting(30))
    _cut(src, tmp_path / "matte.mp4", start=0.2, end=0.8)
    kept = next(slowmo.CACHE_DIR.iterdir())
    short = _make(tmp_path / "short.mp4", _counting(3))
    shutil.copyfile(short, kept)
    text = _cut(src, tmp_path / "again.mp4", start=0.2, end=0.8, alpha=str(tmp_path / "cut.webm"))
    assert _error(text) == ("error: cut_out: the matte kept from an earlier call was not whole and was removed. "
                            "Run the call again")
    assert not list(slowmo.CACHE_DIR.iterdir()) and not (tmp_path / "cut.webm").exists()


# --- with the real model ----------------------------------------------------------


@pytest.fixture
def real_model(monkeypatch):
    cache = Path(tempfile.mkdtemp(prefix="vt-test-mattes-"))
    monkeypatch.setattr(reframe, "MODELS_DIR", str(Path(REAL_MODEL).parent))
    monkeypatch.setattr(cutout, "MODEL_FILE", Path(REAL_MODEL).name)
    monkeypatch.setattr(slowmo, "CACHE_DIR", cache)
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    yield
    shutil.rmtree(cache, ignore_errors=True)


@needs_model
def test_the_recorded_model_loads_and_answers_a_matte_at_its_size(real_model):
    record = json.loads((Path(__file__).parents[2] / "dev" / "video-tools" / "cutout_model.json").read_text()) \
        if (Path(__file__).parents[2] / "dev" / "video-tools" / "cutout_model.json").exists() else None
    if record is not None:
        assert (record["sha256"], record["bytes"]) == (cutout.MODEL_SHA256, cutout.MODEL_BYTES)
    net = cutout.load_model()
    assert cutout.fit32(1920, 1080) == (672, 384) and cutout.fit32(1080, 1920) == (384, 672)
    frame = np.full((384, 672, 3), 120, np.uint8)
    matte = cutout.matte_of(net, frame)
    assert matte.shape == (384, 672) and matte.dtype == np.float32
    assert 0.0 <= float(matte.min()) and float(matte.max()) <= 1.0
    assert float(matte.mean()) < 0.2, "an empty gray frame holds no person"


@needs_model
def test_the_whole_op_runs_with_the_real_model(real_model, tmp_path):
    src = _make(tmp_path / "count.mp4", _counting(8))
    text = _cut(src, tmp_path / "matte.mp4", alpha=str(tmp_path / "cut.webm"))
    assert "ok: cut_out" in text and "8 frames" in text and "s a frame in the model" in text, text
    assert len(_levels(tmp_path / "matte.mp4")) == 8 and (tmp_path / "cut.webm").stat().st_size > 0


@needs_model
@pytest.mark.skipif(not PERSON_CLIP, reason="no clip of a person is in git: name one in VIDEO_TOOLS_TEST_PERSON_CLIP")
def test_a_person_is_white_and_the_background_black(real_model, tmp_path):
    src = tmp_path / "person.mp4"
    shutil.copyfile(PERSON_CLIP, src)
    text = _cut(src, tmp_path / "matte.mp4", end=0.5)
    assert "ok: cut_out" in text, text
    info = fftools.video_stream(_run(fftools.probe(str(src))))
    matte = _levels(tmp_path / "matte.mp4", size=(info["width"], info["height"]))
    white, black = float((matte > 230).mean()), float((matte < 25).mean())
    assert 0.03 < white < 0.85 and black > 0.1, f"white {white:.2f}, black {black:.2f}"
    assert white + black > 0.85, "most of a matte is plainly the person or plainly not"
