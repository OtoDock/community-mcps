"""The fast capture of a motion clip, and what its frames are made of.

The page is drawn into a canvas and encoded in the page (``capture.js``):
H.264 from Chromium's own encoder, sent in batches to the route's sink and
written to one stream file. The stream is the clip's intermediate: every
format is encoded from it as from pictures, in BT.709 at limited range.

Before the first frame is encoded the canvas's picture is held against a
screenshot of the page as it was; while the clip runs, the page may not
touch what the canvas would not draw (its root's and body's attributes and
animations, the scroll); at the end the page is put back and its picture
held against the last frame. A page that fails any of these, and a
transparent clip (the encoder keeps no alpha), is captured with screenshots.

The frames folder says what a capture made: one stream file, or numbered
JPEG pictures (opaque frames from the screenshot path), or numbered PNG
pictures (transparent frames).
"""

import asyncio
import io
import math
from pathlib import Path

FAST_JS = Path(__file__).with_name("capture.js").read_text(encoding="utf-8")

SINK_PREFIX = "/__vt_sink__/"
STREAM_NAME = "stream.h264"
CHECK_NAME = "check"
LAST_NAME = "last"

# Chromium's encoder gives avc1 the bitrate mode 'variable' and no quantizer
# (Chromium 159, measured): the bitrate is set from the frame's size. At 0.2
# a page of 48 moving cards at 720p is 37.2 dB from its screenshots, against
# 36.8 for the x264 encode (crf 18) of the same screenshots, and the
# encoder takes little more than 0.3 when it is given more.
BITS_PER_PIXEL = 0.2
# The canvas's frame against the page's screenshot, at the first frame and
# the last. Measured: the canvas draws a paused, sub-pixel transform a little
# differently from the screen, 37.1 dB on a page of 48 moving cards (its
# fast clip is 37.2 dB from its screenshots); the test pages and
# templates draw the same or above 50 dB. A page the canvas draws wrong
# scores far lower: 26 dB for an animation drawn unseeked, 0.1 dB for a
# rule that turned the body white.
CHECK_FLOOR_DB = 34.0
# The stream may not outgrow eight times its bitrate, over the frames so far
# (at least a second's), with a megabyte for the first key frame.
STREAM_HEADROOM = 8.0
STREAM_FLOOR = 1 << 20
# The canvas draws a page past 4096 device pixels a side differently (36.6
# dB at 7680x4320, the cards page): such a clip takes screenshots at once.
FAST_MAX_PX = 4096
# How long the page may take to start the encoder and check its first frame,
# and then to draw and encode one frame, before the fast way gives up on it.
BEGIN_WAIT_S = 20.0
FRAME_WAIT_S = 10.0
# The colour the encoder states for its stream (Chromium 159): BT.709 at full
# range, also in the stream's own colour signal, which ffmpeg reads as it
# decodes. The encode writes limited range from it; a stream that states
# anything else is not encoded on a guess.
STREAM_COLOUR = {"matrix": "bt709", "fullRange": True}

# H.264's levels: the most macroblocks a frame and a second each allows.
_LEVELS = ((30, 1620, 40500), (31, 3600, 108000), (32, 5120, 216000), (40, 8192, 245760),
           (42, 8704, 522240), (50, 22080, 589824), (51, 36864, 983040), (52, 36864, 2073600),
           (60, 139264, 4177920), (61, 139264, 8355840), (62, 139264, 16711680))

ALPHA_KEPT = "a transparent clip keeps its alpha only so"
# The canvas draws a WebGL canvas it holds as blank (16.9 dB from the
# screenshot in the image, Chromium 159): such a page goes to screenshots
# at once rather than load twice.
WEBGL_KEPT = "a page that draws with WebGL is pictured only so"
TOO_BIG = f"the fast way draws at most {FAST_MAX_PX} device pixels a side"


class FastRefused(Exception):
    """The fast capture cannot take this page: its words say why.
    ``page_fault`` says whether the page could change it, and ``moved``
    whether the page was already in the canvas (it is then loaded again)."""

    def __init__(self, why: str, page_fault: bool = True, moved: bool = True):
        super().__init__(why)
        self.page_fault = page_fault
        self.moved = moved


def codec_for(width: int, height: int, fps: float) -> str:
    """High profile at the lowest level the clip's size and rate fit."""
    blocks = math.ceil(width / 16) * math.ceil(height / 16)
    for level, frame_max, rate_max in _LEVELS:
        if blocks <= frame_max and blocks * fps <= rate_max:
            return f"avc1.6400{level:02X}"
    return "avc1.64003E"


def bitrate_for(width: int, height: int, fps: float) -> int:
    return int(width * height * fps * BITS_PER_PIXEL)


def fell_back(why: str, page_fault: bool = True) -> str:
    """The answer's sentence for a clip the screenshot path took."""
    said = f"Captured with screenshots, the slower way: {why}."
    if page_fault:
        said += (" A page drawn from t that leaves its root, its body and the scroll alone, with no frames, "
                 "takes the fast way.")
    return said


class Sink:
    """The page's stream, received in batches in their order, written to one
    file. Its cap grows with the frames encoded so far (``frames``, set by
    the capture), at least a second's worth. The first and last frames'
    check pictures are kept apart."""

    def __init__(self, folder: Path, width: int, height: int, fps: float):
        self.path = folder / STREAM_NAME
        self.frame_bytes = bitrate_for(width, height, fps) / 8 / fps
        self.fps = fps
        self.frames = 0
        self.received = 0
        self.check: bytes | None = None
        self.last: bytes | None = None
        self.next = 0
        self.error = ""

    @property
    def cap(self) -> int:
        return int(self.frame_bytes * max(self.frames, self.fps) * STREAM_HEADROOM) + STREAM_FLOOR

    def take(self, name: str, body: bytes) -> int:
        """The status to answer the page's request with."""
        if name in (CHECK_NAME, LAST_NAME):
            if getattr(self, name) is not None or len(body) > 256 << 20:
                return 409
            setattr(self, name, body)
            return 204
        if name != str(self.next) or self.error:
            self.error = self.error or f"the page sent batch {name} where {self.next} was due"
            return 409
        if self.received + len(body) > self.cap:
            self.error = f"the stream grew past {self.cap >> 20} MB in {self.frames} frames"
            return 413
        with open(self.path, "ab") as f:
            f.write(body)
        self.received += len(body)
        self.next += 1
        return 204


def psnr(a: bytes, b: bytes) -> float:
    """The peak signal-to-noise ratio of two pictures of one size, in dB
    (``inf`` when they are the same)."""
    from PIL import Image, ImageChops
    one = Image.open(io.BytesIO(a)).convert("RGB")
    two = Image.open(io.BytesIO(b)).convert("RGB")
    if one.size != two.size:
        return 0.0
    histogram = ImageChops.difference(one, two).histogram()
    squares = sum(count * (i % 256) ** 2 for i, count in enumerate(histogram))
    mse = squares / (one.size[0] * one.size[1] * 3)
    return math.inf if mse == 0 else 10 * math.log10(255 ** 2 / mse)


async def _held(before: bytes, drawn: bytes | None, when: str) -> float:
    if drawn is None:
        raise FastRefused(f"the canvas's {when} frame did not arrive", page_fault=False)
    score = await asyncio.to_thread(psnr, before, drawn)
    if score < CHECK_FLOOR_DB:
        raise FastRefused(f"the canvas drew the page's {when} frame differently ({score:.1f} dB from its "
                          "screenshot)")
    return score


async def begin(page, width: int, height: int, fps: float, fill: str | None = None) -> None:
    """Moves the page into the canvas and starts the encoder: FastRefused,
    with nothing moved, when the page or the browser cannot."""
    try:
        await page.evaluate(FAST_JS)
        told = await asyncio.wait_for(page.evaluate(
            "(o) => __vtFast.begin(o)",
            {"width": width, "height": height, "fps": fps, "fill": fill,
             "bitrate": bitrate_for(width, height, fps), "codec": codec_for(width, height, fps)}), BEGIN_WAIT_S)
    except Exception as exc:
        raise FastRefused(f"the page could not be drawn into a canvas ({_said(exc)})", page_fault=False,
                          moved=False) from None
    if told.get("why"):
        raise FastRefused(told["why"], page_fault=bool(told.get("page")), moved=False)


async def check(page, sink: Sink, before: bytes) -> float:
    """The canvas's first frame against ``before``, the page's screenshot at
    the same moment: FastRefused under the floor."""
    try:
        await asyncio.wait_for(page.evaluate("() => __vtFast.check()"), BEGIN_WAIT_S)
    except Exception as exc:
        raise FastRefused(f"the canvas did not draw the page ({_said(exc)})", page_fault=False) from None
    return await _held(before, sink.check, "first")


async def frame(page, n: int, sink: Sink) -> None:
    sink.frames = n + 1
    try:
        told = await asyncio.wait_for(page.evaluate("(n) => __vtFast.frame(n)", n), FRAME_WAIT_S)
    except Exception as exc:
        if sink.error:
            raise FastRefused(sink.error, page_fault=False) from None
        raise FastRefused(f"the page's encoder stopped at frame {n} ({_said(exc)})", page_fault=False) from None
    if told.get("page"):
        raise FastRefused(f"{told['page']} at frame {n}, which the canvas does not draw")


def stream_colour_ok(colour: dict | None) -> bool:
    """Whether the encoder states the colour the encode reads its stream as."""
    return bool(colour) and all(colour.get(key) == value for key, value in STREAM_COLOUR.items())


async def finish(page, sink: Sink) -> dict:
    """Ends the stream. FastRefused when the bytes the page sent did not all
    arrive, or the encoder states another colour than the encode reads.
    What the page told: its bytes, frames, colour space and backlog."""
    try:
        done = await asyncio.wait_for(page.evaluate("() => __vtFast.finish()"), BEGIN_WAIT_S)
    except Exception as exc:
        raise FastRefused(sink.error or f"the page's encoder did not finish ({_said(exc)})",
                          page_fault=False) from None
    if done.get("page"):
        raise FastRefused(f"{done['page']} at its last frame, which the canvas does not draw")
    if done["bytes"] != sink.received or not sink.received:
        raise FastRefused(sink.error or "the stream did not arrive whole", page_fault=False)
    if not stream_colour_ok(done.get("colorSpace")):
        raise FastRefused(f"the browser's encoder wrote colours the tool does not read ({done.get('colorSpace')})",
                          page_fault=False)
    return done


async def last(page, sink: Sink, redraw) -> float:
    """The canvas's last frame against a screenshot of the page put back as
    it was: FastRefused under the floor. A node put back starts its CSS
    animations again, so ``redraw()`` draws the last frame once more first."""
    try:
        await asyncio.wait_for(page.evaluate("() => __vtFast.last()"), BEGIN_WAIT_S)
        await redraw()
        after = await page.screenshot(type="png")
    except Exception as exc:
        raise FastRefused(f"the page could not be put back ({_said(exc)})", page_fault=False) from None
    return await _held(after, sink.last, "last")


def _said(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "it did not answer in time"
    text = str(exc).strip().splitlines()
    return (text[0] if text else type(exc).__name__)[:160]


def source_of(folder: Path) -> str:
    """What a capture left in ``folder``: 'stream', 'jpeg' or 'png'."""
    if (folder / STREAM_NAME).exists():
        return "stream"
    if (folder / "f00000.jpg").exists():
        return "jpeg"
    return "png"


def pattern_of(folder: Path, source: str) -> str:
    if source == "stream":
        return str(folder / STREAM_NAME)
    return str(folder / ("f%05d.jpg" if source == "jpeg" else "f%05d.png"))


# The matrix and range of each source's YUV, for the conversion to the
# output's: a PNG frame is RGB, and the stream states its own.
SOURCE_RANGE = {"png": "", "jpeg": ":in_color_matrix=bt601:in_range=pc",
                "stream": ""}
