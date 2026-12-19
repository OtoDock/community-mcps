"""``cut_out``: a person cut out of footage that has no green screen.

A matting model (MODNet, Apache-2.0) reads every frame of a span through
OpenCV's own DNN, at 384 pixels on the frame's short side, and answers how
much of each pixel is the person. The op writes that as a gray matte video
(white is the person), lossless, in the form an overlay's
``mask: {"video": ...}`` reads. On request it also writes the picture
itself with the matte as its alpha (VP9 WebM), for other tools.

- One frame loop feeds both files, so a matte frame and its picture are the
  same frame. Frame n is the source frame showing at the span's first frame
  plus n / rate, as the timeline's ``fps`` filter picks it.
- The matte is held steady over time: where the picture is still the last
  matte keeps most of its weight, where it moves the new one takes over.
- The matte is kept in the tool's mezzanine cache, so a second call for the
  same span (for the alpha file, or after a later step failed) does not run
  the model again.
- The model is the tool's own file, checked against its recorded hash
  before it is loaded. Without it the op answers one plain sentence.

Like the other frame-by-frame passes: one measured claim at the memory gate,
the call's stop checked every frame, partial files under hidden names that
land only when the whole span succeeded, and a span the call's hour cannot
hold refused before the work, with the numbers.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path

MODEL_FILE = "modnet.onnx"
MODEL_SHA256 = "07c308cf0fc7e6e8b2065a12ed7fc07e1de8febb7dc7839d7b7f15dd66584df9"
MODEL_BYTES = 25_888_640
# The frame's short side as the model reads it. 288 loses hair, 512 costs
# 1.7 to 1.8 times the time and flickers more on two of three 1080p clips
# (a little less on a talking head).
SHORT_SIDE = 384
# The last matte's weight where the picture is still (``smoothing``).
HOLD = 0.7
MAX_HOLD = 0.9
# The matte's rate is the source's, at most this.
MAX_RATE = 60.0
MAX_FRAMES = 36_000
# A call is one hour long at most (the manifest's tool_timeout_sec). A span
# is refused when its expected work passes PLAN_S, and a run that is still
# going at STOP_S ends with a sentence instead of being cut off without one.
PLAN_S = 2700.0
STOP_S = 3300.0
# What a frame costs beside the model's own pass, as a share of that pass:
# decoding, the smoothing and the matte's encode (0.08 to 0.41 measured in
# the image, from 720p to 4K), and the alpha file's encode for each
# megapixel (0.06 to 0.14).
OVERHEAD = 0.4
ALPHA_PER_MP = 0.15
# The alpha file's encode alone, in seconds a megapixel, when the matte
# comes from the cache and the model's speed is not measured (0.03 to 0.04
# measured on a CPU with no AVX).
ALPHA_ALONE_PER_MP = 0.05
# Memory at the gate, measured in the image above what the server holds: a
# matte run held 365 MB at 720p, 425 MB at 1080p and 840 MB at 4K (about
# 290 MB and 67 bytes a pixel), and the alpha file's encoder 480 MB more at
# 1080p and 1,535 MB more at 4K (about 130 MB and 180 bytes a pixel). Each
# claim keeps a fifth more.
MODEL_CLAIM = 360 << 20
CLAIM_PER_PIXEL = 80
ALPHA_CLAIM = 150 << 20
ALPHA_CLAIM_PER_PIXEL = 215
# The alpha file's encoder, and the options of the pipe its frames come in
# by. No lookahead: with it the encoder held 220 MB more at 1080p and 710 MB
# more at 4K for a file of the same size. A shorter frame queue and fewer
# encoder threads changed nothing (measured).
ALPHA_ENCODE = ("-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "0", "-crf", "30",
                "-deadline", "good", "-cpu-used", "5", "-row-mt", "1", "-auto-alt-ref", "0",
                "-lag-in-frames", "0")
ALPHA_PIPE: tuple[str, ...] = ()

NO_MODEL = ("cut_out needs its model, and this install does not have it yet. Footage shot on a green "
            "screen needs none: key it in a composition with chromakey and despill")
WRONG_MODEL = ("the cut-out model in this install is not the file the tool was built for, so cut_out "
               "did not run")
ALONE = ("cut_out reads the video as it is in the workspace: give it start and end, in an edit_video call "
         "of its own")
RAN_OUT = ("cut_out was stopped after 55 minutes, before the call's hour ended: the machine was slower "
           "than at its start. Nothing was written. Cut the span in parts with start and end")
KEYS = ("start", "end", "alpha", "smoothing")


_now = time.monotonic


def model_path() -> Path:
    import reframe
    return Path(reframe.MODELS_DIR) / MODEL_FILE


def model_there() -> bool:
    try:
        return model_path().stat().st_size == MODEL_BYTES
    except OSError:
        return False


def load_model():
    """The matting net, from the tool's own file. The bytes that are hashed
    are the bytes that are loaded."""
    import cv2
    import numpy as np

    path = model_path()
    try:
        if path.stat().st_size != MODEL_BYTES:
            raise ValueError(WRONG_MODEL)
        data = path.read_bytes()
    except OSError:
        raise ValueError(NO_MODEL) from None
    if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
        raise ValueError(WRONG_MODEL)
    return cv2.dnn.readNetFromONNX(np.frombuffer(data, np.uint8))


def fit32(width: int, height: int, short: int = SHORT_SIDE) -> tuple[int, int]:
    """The size the model reads a frame at: ``short`` on its short side, the
    frame's shape, both sides a multiple of 32."""
    scale = short / min(width, height)
    return max(32, round(width * scale / 32) * 32), max(32, round(height * scale / 32) * 32)


def matte_of(net, small):
    """The model's matte of ``small`` (BGR, already at the model's size):
    one float plane, 0 to 1."""
    import cv2
    import numpy as np

    size = (small.shape[1], small.shape[0])
    net.setInput(cv2.dnn.blobFromImage(small, 1 / 127.5, size, (127.5, 127.5, 127.5), swapRB=True))
    return np.clip(net.forward()[0, 0].astype(np.float32), 0.0, 1.0)


def still_gray(frame, size):
    """The frame's brightness at the model's size, each pixel the mean of
    the frame's pixels it covers: what ``Steady`` reads movement from."""
    import cv2
    import numpy as np

    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), size, interpolation=cv2.INTER_AREA).astype(np.float32)


class Steady:
    """The matte averaged over time, pixel by pixel, at the model's size:
    where the picture is still the last matte keeps ``hold`` of its weight,
    where it moves the new one takes over at once, so no ghost trails a
    moving arm. ``gray`` is the frame's brightness (``still_gray``)."""

    STILL, MOVING = 4.0, 16.0

    def __init__(self, hold: float = HOLD) -> None:
        self.hold = hold
        self.last_gray = None
        self.last = None

    def __call__(self, gray, matte):
        import cv2
        import numpy as np

        if self.last is None or not self.hold:
            self.last_gray, self.last = gray, matte
            return matte
        change = cv2.blur(np.abs(gray - self.last_gray), (3, 3))
        weight = self.hold * np.clip((self.MOVING - change) / (self.MOVING - self.STILL), 0.0, 1.0)
        out = weight * self.last + (1.0 - weight) * matte
        self.last_gray, self.last = gray, out
        return out


def claim_bytes(size: tuple[int, int], alpha: bool, reuse: bool = False) -> float:
    """What a cut-out of frames of ``size`` claims at the gate."""
    pixels = size[0] * size[1]
    return ((0 if reuse else MODEL_CLAIM) + pixels * CLAIM_PER_PIXEL
            + (ALPHA_CLAIM + pixels * ALPHA_CLAIM_PER_PIXEL if alpha else 0))


def _minutes(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min"


def _key(src: str, start: float, end: float, rate: float, hold: float) -> str:
    """The kept matte's key: the source itself (device, inode, size and both
    its times, read with no link followed), the session's agent, the span,
    the rate, the smoothing and the model. Blocking: a thread runs it."""
    from shared import _agent_var, read_identity

    try:
        st = read_identity(src)
    except FileNotFoundError:
        raise ValueError(f"file not found: {os.path.basename(src)}") from None
    raw = (f"{_agent_var.get()}:{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
           f":{start:.3f}-{end:.3f}:{rate:.3f}:{hold:.2f}:{SHORT_SIDE}:{MODEL_SHA256[:16]}")
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _first_frame(src: str, start: float, stop):
    """``(capture, frame, second)`` of the first frame at or after ``start``:
    the frame ffmpeg's own trim starts a clip with. The capture is asked for
    a place two seconds earlier and walked forward, and read from the file's
    beginning when that landed late."""
    import cv2

    from shared import open_capture

    tolerance = 0.001
    for seek in ([start - 2.0] if start > 2.0 else []) + [0.0]:
        cap = open_capture(src)
        try:
            cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)
            if seek > 0:
                cap.set(cv2.CAP_PROP_POS_MSEC, seek * 1000)
            ok, frame = cap.read()
            at = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if ok and (seek == 0 or at <= start):
                while ok and at < start - tolerance:
                    stop.check()
                    ok, frame = cap.read()
                    at = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
                if ok:
                    return cap, frame, at
        except BaseException:
            cap.release()
            raise
        cap.release()
    raise ValueError(f"no frame at {start:.2f} s of {os.path.basename(src)} to cut out")


class _KeptBroken(Exception):
    """The kept matte ended before the span did."""


def _first_second(src: str, start: float, *, stop) -> float:
    """The second of the first frame at or after ``start``. Blocking."""
    cap, _, first = _first_frame(src, start, stop)
    cap.release()
    return first


def _gray_writer(width: int, height: int, rate: float, out: str):
    """The matte's encoder: lossless gray x264, the form a shape mask has."""
    import fftools
    from fftools import _f

    return subprocess.Popen(  # noqa: S603
        [fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo",
         "-pix_fmt", "gray", "-s", f"{width}x{height}", "-r", _f(rate), "-i", "pipe:0",
         "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", "-pix_fmt", "gray",
         "-threads", "1", out],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _gray_reader(path: str):
    """A kept matte's frames, as raw gray bytes on a pipe."""
    import fftools

    return subprocess.Popen(  # noqa: S603
        [fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-i", path,
         "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _alpha_writer(width: int, height: int, rate: float, alpha: dict, src: str, first: float,
                  seconds: float, files: contextlib.ExitStack):
    """The cut-out's encoder: the frames with their alpha as VP9, the
    source's sound beside them. The source opens by descriptor (fftools)."""
    import fftools
    from fftools import _f

    args = [fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *ALPHA_PIPE, "-f", "rawvideo",
            "-pix_fmt", "bgra", "-s", f"{width}x{height}", "-r", _f(rate), "-i", "pipe:0"]
    if alpha["audio"]:
        args += ["-ss", _f(first), "-t", _f(seconds), "-i", src]
    args += ["-map", "0:v"]
    args += ["-map", "1:a:0", "-c:a", "libopus", "-b:a", "128k"] if alpha["audio"] else ["-an"]
    args += ["-vf", alpha["vf"], *ALPHA_ENCODE, alpha["out"]]
    args, fds = files.enter_context(fftools.bound_files(args))
    return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,  # noqa: S603
                            stderr=subprocess.PIPE, pass_fds=fds)


def _end(proc, what: str) -> None:
    from fftools import FFmpegError

    proc.stdin.close()
    err = proc.stderr.read().decode(errors="replace")
    if proc.wait() != 0:
        raise FFmpegError(f"{what} failed to encode: {err[-400:]}", err)


def _cut(src: str, start: float, end: float, rate: float, hold: float, matte_out: str | None,
         alpha: dict | None, kept: str | None, began: float, *, stop) -> dict:
    """Read the span, and write its matte (``matte_out``) or read the kept
    one (``kept``), and its cut-out with alpha (``alpha``). The caller
    removes what a failed run left of them. Blocking."""
    import cv2
    import numpy as np

    import composition as comp_mod
    from fftools import FFmpegError

    cap, frame, first = _first_frame(src, start, stop)
    procs: list = []
    files = contextlib.ExitStack()
    try:
        height, width = frame.shape[:2]
        megapixels = width * height / 1e6
        total = comp_mod.frames_for(end - first, rate)
        if total < 1:
            raise ValueError(f"no frame between {start:.2f} s and {end:.2f} s to cut out")
        size = fit32(width, height)
        net = steady = None
        per_frame = 0.0
        if kept is None:
            net = load_model()
            try:
                small = cv2.resize(frame, size, interpolation=cv2.INTER_LINEAR)
                matte_of(net, small)            # the first pass sets the net up
                passes = []
                for _ in range(3):
                    clock = _now()
                    matte_of(net, small)
                    passes.append(_now() - clock)
                per_frame = sorted(passes)[1]
            except cv2.error:
                raise ValueError(f"the cut-out model could not read this video's frames ({width}x{height})") from None
            steady = Steady(hold)
            cost = per_frame * (1 + OVERHEAD + (ALPHA_PER_MP * megapixels if alpha else 0.0))
        else:
            cost = ALPHA_ALONE_PER_MP * megapixels
        expected = total * cost
        if (_now() - began) + expected > PLAN_S:
            fits = max(0.0, PLAN_S - (_now() - began)) / cost / rate
            raise ValueError(
                f"cut_out reads every frame, and this span would take about {_minutes(expected)} here "
                f"({cost:.2f} s a frame at {width}x{height}, {total} frames). One call holds about "
                f"{_minutes(fits)} of this video: cut the span in parts with start and end")

        writer = _gray_writer(width, height, rate, matte_out) if matte_out else None
        reader = _gray_reader(kept) if kept else None
        procs += [p for p in (writer, reader) if p]
        painter = None
        if alpha:
            painter = _alpha_writer(width, height, rate, alpha, src, first, total / rate, files)
            procs.append(painter)
            bgra = np.empty((height, width, 4), np.uint8)

        half = 0.5 / rate - 1e-4
        ahead_ok, ahead = cap.read()
        ahead_at = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
        last_at, gray, fresh, written = first, None, True, 0
        for n in range(total):
            stop.check()
            if _now() - began > STOP_S:
                raise ValueError(RAN_OUT)
            at = first + n / rate
            while ahead_ok and ahead_at <= at + half:
                frame, last_at, fresh = ahead, ahead_at, True
                ahead_ok, ahead = cap.read()
                ahead_at = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if not ahead_ok and at > last_at + half:
                break                           # the file ended before the span did
            if reader is not None:
                data = reader.stdout.read(width * height)
                if len(data) != width * height:
                    raise _KeptBroken
                gray = np.frombuffer(data, np.uint8).reshape(height, width)
            elif fresh:
                small = cv2.resize(frame, size, interpolation=cv2.INTER_LINEAR)
                low = steady(still_gray(frame, size), matte_of(net, small))
                full = cv2.resize(low, (width, height), interpolation=cv2.INTER_LINEAR)
                gray = np.clip(full * 255.0 + 0.5, 0, 255).astype(np.uint8)
            fresh = False
            if writer is not None:
                writer.stdin.write(gray.tobytes())
            if painter is not None:
                bgra[..., :3] = frame
                bgra[..., 3] = gray
                painter.stdin.write(bgra.tobytes())
            written += 1
        if writer is not None:
            _end(writer, "the matte")
        if painter is not None:
            _end(painter, "the cut-out with alpha")
        return {"frames": written, "first": first, "width": width, "height": height,
                "per_frame": per_frame, "seconds": _now() - began}
    except BrokenPipeError:
        tail = b"".join(p.stderr.read() for p in procs if p.stderr is not None).decode(errors="replace")
        raise FFmpegError(f"an encode of the cut-out ended early: {tail[-400:]}", tail) from None
    finally:
        cap.release()
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()
        files.close()


def _number(op: dict, key: str, lo: float, hi: float, said: str) -> float | None:
    value = op.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise ValueError(said)
    return float(value)


async def op_cut_out(src: str, base, op: dict):
    """The ``edit_video`` op: ``(the matte's file, the answer's line)``."""
    import color as color_mod
    import composition as comp_mod
    import slowmo
    from fftools import (
        audio_stream,
        heavy_run,
        media_duration,
        probe,
        refuse_interlaced,
        render_budget_bytes,
        stream_color,
        stream_fps,
        stream_rotation,
        video_stream,
    )
    from shared import (
        OP_TYPE_KEYS,
        _notify_file_written,
        _to_agents_relative,
        in_thread_until_cancelled,
        place_file,
    )

    began = _now()
    # The matte must match the person's file and the second it names: a step's
    # own file (a trim, a resize before it) is neither.
    if Path(src).parent == Path(base).parent:
        raise ValueError(ALONE)
    unknown = sorted(set(op) - {*OP_TYPE_KEYS, *KEYS})
    if unknown:
        raise ValueError(f"unknown keys {unknown} (known: {', '.join(KEYS)})")
    start = _number(op, "start", 0, 86400, "start is a second of the video, 0 or later") or 0.0
    end = _number(op, "end", 0, 86400, "end is a second of the video, after start")
    hold = _number(op, "smoothing", 0, MAX_HOLD,
                   f"smoothing is 0 (off) to {MAX_HOLD}: how much of the last matte a still pixel keeps")
    hold = HOLD if hold is None else hold
    info = await probe(src)
    vs = video_stream(info)
    if vs is None:
        raise ValueError("cut_out needs a video, and this file has none")
    await refuse_interlaced(src, vs)
    duration = media_duration(info)
    if end is None:
        if not duration:
            raise ValueError("the length of this video is not known: give end")
        end = duration
    elif duration:
        end = min(end, duration)
    if end <= start:
        raise ValueError(f"start ({start:g} s) must come before end ({end:g} s)")
    rate = min(MAX_RATE, stream_fps(vs) or 30.0)
    frames = comp_mod.frames_for(end - start, rate)
    if frames > MAX_FRAMES:
        raise ValueError(
            f"cut_out reads every frame: {MAX_FRAMES} frames a call at most ({MAX_FRAMES / rate:.0f} s of "
            f"this video), and this span has {frames}. Cut it in parts with start and end")
    width, height = int(vs.get("width") or 0), int(vs.get("height") or 0)
    if round(stream_rotation(vs)) % 180:
        width, height = height, width
    if width < 64 or height < 64:
        raise ValueError("cut_out needs a picture of 64 pixels or more on each side")

    alpha = None
    alpha_out = None
    alpha_arg = op.get("alpha")
    if alpha_arg is not None:
        if not isinstance(alpha_arg, str) or not alpha_arg.lower().endswith(".webm"):
            raise ValueError("alpha is a workspace path ending in .webm, where the cut-out with alpha is saved")
        colour = color_mod.edit_contract(stream_color(vs), vs.get("height"))
        if colour.keep:
            raise ValueError("the cut-out with alpha is 8-bit video, and this source is HDR or BT.2020. "
                             "Leave alpha out and use the matte as a mask in a composition")
        # edit_video resolved it before its first op (``quickops._with_files``).
        alpha_out = alpha_arg
        chain = [*colour.cv2_return, colour.convert, "format=yuva420p", colour.pin]
        alpha = {"out": str(base) + ".alpha.webm", "audio": audio_stream(info) is not None,
                 "vf": ",".join(f for f in chain if f)}

    slowmo.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = await asyncio.to_thread(_key, src, start, end, rate, hold)
    kept = slowmo.CACHE_DIR / f"mezz-matte-{key}.mp4"
    hit = kept.exists()
    if not hit and not model_there():
        raise ValueError(NO_MODEL if not model_path().exists() else WRONG_MODEL)
    if alpha:
        # The matte is written at every size. The alpha file's encoder holds
        # far more, so a frame it cannot hold in one job's memory is refused.
        need, room = claim_bytes((width, height), True, hit), render_budget_bytes()
        if need > room:
            raise ValueError(
                f"the cut-out with alpha of a {width}x{height} video needs about {need / 1e6:,.0f} MB of "
                f"memory, and one job of Video Tools has {room / 1e6:,.0f} MB here. Leave alpha out: the "
                "matte works at every size. Or ask an admin to give Video Tools more memory")
    result = None
    if not hit or alpha:
        partial = None if hit else str(slowmo.CACHE_DIR / f".mezz-matte-{key}.{secrets.token_hex(8)}.mp4")
        try:
            async with heavy_run(claim_bytes((width, height), alpha is not None, hit)):
                result = await in_thread_until_cancelled(
                    _cut, src, start, end, rate, hold, partial, alpha, str(kept) if hit else None, began)
            if partial:
                os.replace(partial, kept)
        except _KeptBroken:
            with contextlib.suppress(OSError):
                kept.unlink()
            raise ValueError("the matte kept from an earlier call was not whole and was removed. "
                             "Run the call again") from None
        except BaseException:
            for path in (partial, alpha["out"] if alpha else None):
                if path:
                    with contextlib.suppress(OSError):
                        os.unlink(path)
            raise
        if partial:
            slowmo._prune_cache()
    else:
        os.utime(kept)
    out = str(base) + ".mp4"
    await asyncio.to_thread(shutil.copyfile, kept, out)

    if result is None:
        info_kept = video_stream(await probe(out)) or {}
        count = int(info_kept.get("nb_frames") or 0) or frames
        first = await in_thread_until_cancelled(_first_second, src, start)
    else:
        count, first = result["frames"], result["first"]
    # Floored: a clip whose in is this second starts with the matte's first frame.
    at = math.floor(first * 1000 + 1e-6) / 1000
    line = (f"this call's output is the matte: gray, white is the person, {count} frames "
            f"({count / rate:.2f} s at {rate:g} fps, {width}x{height}). It starts at second {at:g} of the "
            f'source: put it on an overlay clip of that source with in: {at:g}, as mask {{"video": <the matte>}}')
    if alpha:
        await asyncio.to_thread(place_file, alpha["out"], alpha_out)
        await _notify_file_written(alpha_out)
        line += (f". The cut-out with alpha (VP9 WebM, the picture with the matte as its alpha"
                 f"{', with its sound' if alpha['audio'] else ''}) is {_to_agents_relative(alpha_out)}")
    if result is not None and not hit:
        line += (f". Took {_minutes(result['seconds'])} ({result['per_frame']:.2f} s a frame in the model)")
    elif result is not None:
        line += f". The matte was kept from an earlier call, and the alpha file took {_minutes(result['seconds'])}"
    else:
        line += ". The matte was kept from an earlier call, so the model did not run again"
    return out, line
