"""A video's frames as the file stores them: one ffmpeg decodes them, Python
looks at them or changes some of their pixels, another ffmpeg encodes them.

``edit_video``'s blurs and a clip's ``inpaint`` change pixels here (``run``).
The frames cross as the planes of the source's own YUV, at 8 or 10 bits, so
no colour is converted on the way: a pixel the pass leaves alone keeps its
value, in SDR and in HDR.

What finds a face or follows a box looks at the same frames (``pictures``):
the same ffmpeg with the same options, so a picture's number is its frame's
number in the pass. OpenCV's own reader gives other frames: it leaves out a
mirror and a crop, drops what comes before the first key frame, stops at
damage, sees black in interlaced video, and turns HDR light into SDR's.

Every frame keeps its time. The decoder writes each frame's on a pipe of its
own, and the frames reach the encoder as raw video in Matroska, which holds
it. A video with a rotation arrives upright, as it shows.
"""

import contextlib
import os
import re
import signal
import subprocess
import threading
from typing import NamedTuple

import fftools
from fftools import FFmpegError, _f, bound_files, search_run
from shared import Stop, in_thread_until_cancelled

# The formats a pass works in, by Matroska's name for each.
_FOURCC = {"yuv420p": b"I420", "yuv422p": b"Y42B", "yuv444p": b"444P",
           "yuv420p10le": b"Y3\x0b\x0a", "yuv422p10le": b"Y3\x0a\x0a", "yuv444p10le": b"Y3\x00\x0a"}
# The clock the frames' times are written in: microseconds. And the least
# time from one frame to the next, for a file whose times stand or go back.
_CLOCK = 1_000_000
_STEP = 1_000
# Each reader's decoder threads: each holds frames of its own.
DECODE_THREADS = 2


def pixel_format(contract, source: str | None) -> str:
    """The format a pass works and encodes in, from the source's ``contract``
    (``color.EditContract``) and its own format. SDR is 8-bit 4:2:0, as every
    one-shot op writes it. HDR and BT.2020 keep their sampling, and 10 bits
    when they have more than 8, the most x264 writes."""
    sampling, bits = fftools.sampling_and_bits(source if contract.keep else None)
    name = f"yuv{sampling}p" + ("10le" if bits > 8 else "")
    return name if name in _FOURCC else name.replace(sampling, "420")


def _sampling(pix_fmt: str) -> tuple[int, int]:
    """How many of the picture's pixels one colour sample covers, across and
    down."""
    return (1 if "444" in pix_fmt else 2), (2 if "420" in pix_fmt else 1)


def shapes(width: int, height: int, pix_fmt: str) -> list[tuple[int, int]]:
    """The ``(rows, columns)`` of a frame's Y, U and V planes."""
    across, down = _sampling(pix_fmt)
    colour = (-(-height // down), -(-width // across))
    return [(height, width), colour, colour]


def frame_bytes(width: int, height: int, pix_fmt: str) -> int:
    samples = sum(rows * columns for rows, columns in shapes(width, height, pix_fmt))
    return samples * (2 if pix_fmt.endswith("10le") else 1)


# What a pass holds beside its frames: the server's part of it and the two
# ffmpegs.
CLAIM_BASE = 200e6


def claim_bytes(width: int, height: int, pix_fmt: str, frames: float) -> float:
    """What a pass that holds ``frames`` of its frames claims at the gate
    (``fftools.heavy_run``)."""
    return CLAIM_BASE + frames * frame_bytes(width, height, pix_fmt)


def _planes(buffer: bytearray, width: int, height: int, pix_fmt: str) -> list:
    """The planes of the frame in ``buffer``, to be changed in place."""
    import numpy as np

    flat = np.frombuffer(buffer, "<u2" if pix_fmt.endswith("10le") else "u1")
    out, at = [], 0
    for rows, columns in shapes(width, height, pix_fmt):
        out.append(flat[at:at + rows * columns].reshape(rows, columns))
        at += rows * columns
    return out


def _element(ident: str, body: bytes, more: int = 0) -> bytes:
    """A Matroska element: its id, its size (``body`` and the ``more`` bytes
    that follow it) and ``body``."""
    return bytes.fromhex(ident) + (len(body) + more | 1 << 56).to_bytes(8, "big") + body


def _number(ident: str, value: int) -> bytes:
    return _element(ident, value.to_bytes(8, "big"))


def _stream_head(width: int, height: int, pix_fmt: str, rate: float) -> bytes:
    """The start of a Matroska stream of raw video: the header, a segment
    with no set end, its clock, and its one track. ``rate`` is what the
    encoder plans by. When a frame shows is the frame's own."""
    picture = _number("B0", width) + _number("BA", height) + _element("2EB524", _FOURCC[pix_fmt])
    track = (_number("D7", 1) + _number("73C5", 1) + _number("83", 1)
             + _element("22B59C", b"und") + _number("23E383", round(1e9 / rate))
             + _element("86", b"V_UNCOMPRESSED")
             + _element("E0", picture))
    return (_element("1A45DFA3", _element("4282", b"matroska"))
            + bytes.fromhex("18538067") + b"\x01" + b"\xff" * 7
            + _element("1549A966", _number("2AD7B1", 1_000_000_000 // _CLOCK))
            + _element("1654AE6B", _element("AE", track)))


def _frame_head(at: int, size: int) -> bytes:
    """What goes before a frame of ``size`` bytes shown at ``at``."""
    body = _number("E7", at) + _element("A3", b"\x81\x00\x00\x80", size)
    return _element("1F43B675", body, size)


class _Child:
    """An ffmpeg of the pass. It opens files through the tool's door
    (``bound_files``). It ends with ``files``, before the door lands or
    drops its output, and at once on a cancel."""

    def __init__(self, files: contextlib.ExitStack, stop: Stop, argv: list[str], keep: tuple = (), **pipes):
        argv, fds = files.enter_context(
            bound_files([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *argv]))
        self.stop = stop
        self.said = b""
        self.proc = subprocess.Popen(argv, pass_fds=(*fds, *keep), stderr=subprocess.PIPE, **pipes)  # noqa: S603
        # Read as it comes: a pipe nobody reads fills, and stops the child.
        self.ears = threading.Thread(target=self._listen, daemon=True)
        self.ears.start()
        files.callback(self.end)
        stop.on_set(self.proc.kill)

    def _listen(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while said := self.proc.stderr.read1(4096):
                self.said = (self.said + said)[-4096:]

    def end(self) -> bytes:
        """End the child, if it has not ended. The last of what it said."""
        self.proc.kill()
        self.proc.wait()
        self.ears.join()
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
        return self.said

    def failed(self, what: str) -> FFmpegError:
        """The error of a child that ended early, or ``Stopped`` when the
        cancel ended it. One that has not ended is ended."""
        self.stop.check()
        try:
            code = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            code = None
        self.ears.join()
        err = self.said.decode(errors="replace").strip()
        if code == -signal.SIGKILL:
            return FFmpegError(fftools.out_of_memory(None), err)
        return FFmpegError(f"{what}: {err[-400:]}" if err else what, err)


class _Reader:
    """The frames of ``src``, one after the other: ``next`` puts one into
    ``planes`` and answers its number and its time, in ``_CLOCK``.

    ``filters`` run first, then only the frames from second ``after`` on go
    through ``then`` and become ``pix_fmt``. ``seek`` is the second the
    decoder starts at. A frame's number counts those before ``after`` too."""

    def __init__(self, files: contextlib.ExitStack, src: str, *, pix_fmt: str, filters: list[str] = (),
                 then: list[str] = (), seek: float = 0.0, after: float = 0.0, stop: Stop):
        self.pix_fmt, self.stop = pix_fmt, stop
        self.number, self.last, self.after = -1, None, round(after * _CLOCK)
        self.planes = self.shape = None
        stamp_r, stamp_w = os.pipe()
        self.stamps = files.enter_context(os.fdopen(stamp_r, "rb"))
        chain = [*filters, f"settb=1/{_CLOCK}", "metadata=mode=add:key=at:value=0",
                 f"metadata=mode=print:key=at:file=pipe\\\\:{stamp_w}:direct=1",
                 f"select=gte(pts\\,{self.after})+not(isnan(prev_selected_pts))" if self.after else "", *then, f"format={pix_fmt}"]
        try:
            self.child = _Child(
                files, stop,
                ["-threads", str(DECODE_THREADS), *(["-ss", _f(seek)] if seek else []),
                 "-i", src, "-map", "0:V:0", "-vf", ",".join(f for f in chain if f),
                 "-fps_mode", "passthrough", "-strict", "-1", "-f", "yuv4mpegpipe", "pipe:1"],
                keep=(stamp_w,), stdout=subprocess.PIPE)
        finally:
            os.close(stamp_w)

    def _stamp(self) -> int | None:
        """The time of the next frame to hand over, None at the end. Two
        lines a frame: "frame:0 pts:0 pts_time:0", and the key's own."""
        while line := self.stamps.readline():
            self.stamps.readline()
            found = re.search(rb"pts:(-?\d+)", line)
            if found is None:
                raise FFmpegError("the video's frames say no times")
            self.number += 1
            # Once a frame was handed over all that follow are, where a
            # clip's times go back too.
            if not self.after or self.last is not None or int(found[1]) >= self.after:
                return int(found[1])
        return None

    def _open(self) -> None:
        """The frames' header, which comes with the first."""
        out = self.child.proc.stdout
        head = {word[:1]: word[1:] for word in out.readline().decode().split()}
        if "W" not in head:
            raise self.child.failed("no frame of the video could be read")
        size = int(head["W"]), int(head["H"])
        self.buffer = bytearray(frame_bytes(*size, self.pix_fmt))
        self.planes = _planes(self.buffer, *size, self.pix_fmt)
        self.size, self.shape = size, head.get("A")

    def next(self) -> tuple[int, int] | None:
        self.stop.check()
        at = self._stamp()
        if at is None:
            if self.child.proc.wait() != 0:
                raise self.child.failed("no frame of the video could be read" if self.planes is None
                                        else "the video could not be read to its end")
            return None
        if self.planes is None:
            self._open()
        out = self.child.proc.stdout
        if out.readline() != b"FRAME\n" or out.readinto(self.buffer) != len(self.buffer):
            raise self.child.failed("the video could not be read to its end")
        self.last = max(at, 0 if self.last is None else self.last + _STEP)
        return self.number, self.last


def pictures(src: str, *, start: float = 0.0, numbered: bool = True, transfer: str | None = None, stop: Stop):
    """The frames of ``src`` from second ``start`` on, to look at: ``(n, at,
    picture)``, the picture in OpenCV's BGR and ``at`` in seconds. ``n`` is
    the frame's number in ``run``'s pass, for which every frame before
    ``start`` is decoded too: without ``numbered`` the decoder starts near
    ``start``, and ``n`` says nothing. ``transfer`` is the source's: an HDR
    picture is lit as an SDR one. Blocking: a thread runs it, and closes it
    (``contextlib.closing``)."""
    import cv2

    import color

    light = color.light_table(transfer)
    seek = 0.0 if numbered else max(0.0, start - 2.0)
    with contextlib.ExitStack() as files:
        reader = _Reader(files, src, pix_fmt="yuv444p", seek=seek,
                         # OpenCV's one matrix and range, for YUV it turns into BGR.
                         then=["scale=out_color_matrix=bt601:out_range=pc"],
                         after=max(0.0, start - seek - 0.0005), stop=stop)
        while (got := reader.next()) is not None:
            y, u, v = reader.planes
            y = y if light is None else cv2.LUT(y, light)
            yield got[0], seek + got[1] / _CLOCK, cv2.cvtColor(cv2.merge((y, v, u)), cv2.COLOR_YCrCb2BGR)


# What a search holds at its peak, in its pictures' frames: the decoder's and
# the pipes'.
LOOK_FRAMES = 55


async def look(vs: dict, search, *args, **kwargs):
    """``search(*args, stop=, **kwargs)``, which reads ``pictures`` of the
    video whose stream is ``vs``, in a thread and with the memory it needs
    (``fftools.search_run``). A cancel ends it."""
    async with search_run(claim_bytes(int(vs["width"]), int(vs["height"]), "yuv444p", LOOK_FRAMES)):
        return await in_thread_until_cancelled(search, *args, **kwargs)


class Passed(NamedTuple):
    """What a pass did: the frames it wrote, whether the source had more
    than it was to write, and whether its decoder met damage."""
    written: int
    more: bool
    damaged: bool


def run(src: str, out: str, edit, *, pix_fmt: str, filters: list[str], tags: str, rate: float,
        encode: list[str], seek: float = 0.0, frames: int | None = None, sound: bool = False,
        stop: Stop) -> Passed:
    """Pass ``src``'s frames through ``edit(n, at, planes)``, which changes
    the ``planes`` of frame ``n`` in place, and write them to ``out``. ``at``
    is the frame's time in seconds.

    ``filters`` run on the decoder's side and leave the frames meaning what
    ``tags`` (a ``setparams``) says; ``encode`` holds the encoder's options.
    ``seek`` is where the decoder starts, ``frames`` the most it gives.
    ``sound`` puts the source's beside the picture. Blocking: a thread runs
    it."""
    with contextlib.ExitStack() as files:
        reader = _Reader(files, src, pix_fmt=pix_fmt, filters=filters, seek=seek, stop=stop)
        writer, first, written = None, 0, 0
        while frames is None or written < frames:
            got = reader.next()
            if got is None:
                break
            n, at = got
            if writer is None:
                first = at
                # The frames' times count from their first: this puts them
                # back where they are beside the sound.
                writer = _Child(
                    files, stop,
                    ["-itsoffset", _f(first / _CLOCK), "-f", "matroska", "-i", "pipe:0",
                     *(["-i", src, "-map", "0:v", "-map", "1:a:0"] if sound else []),
                     "-vf", ",".join(f for f in (tags, _shape(reader.shape)) if f), *encode, out],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
            edit(n, at / _CLOCK, reader.planes)
            try:
                if not written:
                    writer.proc.stdin.write(_stream_head(*reader.size, pix_fmt, rate))
                writer.proc.stdin.write(_frame_head(at - first, len(reader.buffer)))
                writer.proc.stdin.write(reader.buffer)
            except BrokenPipeError:
                raise writer.failed("the encode ended early") from None
            written += 1
        if writer is None:
            raise FFmpegError("no frame of the video could be read")
        more = written == frames and reader.next() is not None
        # Of a file with nothing wrong the decoder says nothing.
        damaged = bool(reader.child.end())
        with contextlib.suppress(BrokenPipeError):
            writer.proc.stdin.close()
        if writer.proc.wait() != 0:
            raise writer.failed("the encode failed")
    return Passed(written, more, damaged)


def _shape(pixel: str | None) -> str:
    """The filter that keeps the source's pixel shape (``4:3`` in the
    frames' header), '' for a square one."""
    return f"setsar={pixel.replace(':', '/')}" if pixel and pixel not in ("1:1", "0:0") else ""
