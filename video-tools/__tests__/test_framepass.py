"""The pass over a video's own frames (framepass.py), and the two that run
through it: ``edit_video``'s blurs (track.py) and a clip's ``inpaint``
(edit/inpaint.py). A pixel they leave alone keeps its value, in SDR and in
HDR; each frame keeps its time; the sound stays beside the picture."""

import asyncio
import json
import subprocess
import threading

import pytest

from conftest import HAVE_FFMPEG, same_path

import color as color_mod
import fftools
import framepass
import quickops
import slowmo
from edit import inpaint
from fftools import audio_stream, probe, stream_color, stream_fps, video_stream
from shared import Stop

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")



@pytest.fixture(autouse=True)
def _a_plain_box_will_do(monkeypatch):
    """A blur doubts a box that looks like what is around it: not what
    these clips test."""
    import track

    monkeypatch.setattr(track, "distinct_warning", lambda d: None)


W, H = 320, 192
BOX = [96, 64, 64, 64]
# A still box's 12% on each side, and the pixels a codec spreads.
REACH = 24


def _ff(*args):
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
                   check=True, timeout=120)


def _run(coro):
    return asyncio.run(coro)


def _hevc10(transfer: int) -> tuple:
    return ("yuv420p10le", ("-c:v", "libx265", "-preset", "ultrafast", "-crf", "8", "-tag:v", "hvc1",
                            "-x265-params", "log-level=none"),
            "hevc_metadata=colour_primaries=9:matrix_coefficients=9:video_full_range_flag=0"
            f":transfer_characteristics={transfer}")


def _h264(tags: str, pix_fmt: str = "yuv420p") -> tuple:
    return pix_fmt, ("-c:v", "libx264", "-preset", "veryfast", "-crf", "8"), tags and "h264_metadata=" + tags


# The tags go in the stream: ffmpeg 7.1 drops the primaries and the transfer
# given as output options.
SOURCES = {
    "hlg": _hevc10(18),
    "pq": _hevc10(16),
    "hlg 4:2:2": ("yuv422p10le", *_hevc10(18)[1:]),
    "sdr 709": _h264("colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"),
    "sdr 601": _h264("colour_primaries=5:transfer_characteristics=6:matrix_coefficients=5:video_full_range_flag=0"),
    "sdr full range": _h264("colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1"
                            ":video_full_range_flag=1", "yuvj420p"),
    "sdr untagged": _h264(""),
}
BARS = ("-f", "lavfi", "-i", f"smptehdbars=size={W}x{H}:rate=30:duration=1")
HDR = {"hlg": "arib-std-b67", "pq": "smpte2084", "hlg 4:2:2": "arib-std-b67"}
TAGS709 = {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709", "color_range": "tv"}


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    """A one-second clip of each kind, made when a test asks for it."""
    folder = tmp_path_factory.mktemp("kinds")
    made: dict = {}

    def make(kind: str, turn: int = 0, soft: bool = False):
        key = (kind, turn, soft)
        if key not in made:
            pix_fmt, codec, tags = SOURCES[kind]
            space = "bt2020" if kind in HDR else "bt601" if "601" in kind else "bt709"
            path = folder / f"{len(made)}.mp4"
            _ff(*BARS, "-vf",
                f"{'gblur=sigma=10,' if soft else ''}format=gbrp,scale=out_color_matrix={space}:out_range="
                f"{'pc' if 'full' in kind else 'tv'},format={pix_fmt}",
                *codec, *(["-bsf:v", tags] if tags else []), path)
            if turn:
                turned = folder / f"{len(made)}-turned.mp4"
                _ff("-display_rotation", turn, "-i", path, "-c", "copy", turned)
                path = turned
            made[key] = path
        return made[key]
    return make


def _stream(path) -> dict:
    return video_stream(_run(probe(str(path))))


def _levels(path, n: int = 5, chain: str = ""):
    """Frame ``n`` of a clip as 4:4:4 Y, U and V in steps of 8 bits, read
    with no matrix and no range changed: what the file stores."""
    import numpy as np

    vs = _stream(path)
    w, h = int(vs["width"]), int(vs["height"])
    if round(fftools.stream_rotation(vs)) % 180:
        w, h = h, w
    deep = "10" in vs["pix_fmt"]
    plain = "setparams=range=tv:colorspace=bt709"
    out = subprocess.run(
        [fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path), "-vf",
         ",".join(f for f in (chain, plain, f"select=eq(n\\,{n})", "scale=flags=neighbor",
                              f"format=yuv444p{'10le' if deep else ''}") if f),
         "-frames:v", "1", "-f", "rawvideo", "-"], capture_output=True, check=True, timeout=60).stdout
    data = np.frombuffer(out, "<u2" if deep else "u1").reshape(3, h, w).astype(float)
    return data / 4 if deep else data


def _worst(a, b, keep) -> float:
    """The largest difference of two pictures, as means of 8 by 8 pixels,
    over the pixels ``keep`` says."""
    import numpy as np

    worst = 0.0
    _, h, w = a.shape
    for y in range(0, h - 7, 8):
        for x in range(0, w - 7, 8):
            if keep(x, y) and keep(x + 7, y + 7) and keep(x + 7, y) and keep(x, y + 7):
                d = np.abs(a[:, y:y + 8, x:x + 8].mean(axis=(1, 2)) - b[:, y:y + 8, x:x + 8].mean(axis=(1, 2)))
                worst = max(worst, float(d.max()))
    return worst


def _far(box, reach=REACH):
    x0, y0, x1, y1 = box[0] - reach, box[1] - reach, box[0] + box[2] + reach, box[1] + box[3] + reach
    return lambda x, y: not (x0 <= x < x1 and y0 <= y < y1)


def _blur(src, out, monkeypatch, speed: float = 0.0, **op) -> str:
    """The op on ``src``, its box going right at ``speed`` pixels a second.
    OpenCV's tracker draws at random and may wander off a box: it says the
    times here, and the box is the true one."""
    import track

    real = track.track_span

    def true_box(path, box, start=0.0, *a, **kw):
        result = real(path, box, start, *a, **kw)
        x, y, w, h = box
        for p in result["points"]:
            p.update(x=x + speed * (p["t"] - start), y=y, w=w, h=h)
        return result
    monkeypatch.setattr(track, "track_span", true_box)
    monkeypatch.setattr(track, "smooth_path", lambda points, strength: [
        {"t": p["t"], "cx": p["x"] + p["w"] / 2, "cy": p["y"] + p["h"] / 2, "w": p["w"], "h": p["h"]} for p in points])
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    text = _run(quickops.handle_edit_video({
        "path": str(src), "output_path": str(out),
        "operations": [{"type": "blur_region", "box": BOX, **op}]}))
    assert "ok: blur_region" in text, text
    return text


def _meant(src) -> str:
    """The chain every one-shot op runs: what the source's picture is in the
    space its output has."""
    vs = _stream(src)
    c = color_mod.edit_contract(stream_color(vs), vs.get("height"))
    return ",".join(f for f in [c.head, c.convert] if f)


# ── the colours ──────────────────────────────────────────────────────────


@needs_ffmpeg
@pytest.mark.parametrize("kind", SOURCES)
def test_a_blur_keeps_every_colour_outside_its_box(sources, tmp_path, monkeypatch, kind):
    src, out = sources(kind), tmp_path / "out.mp4"
    text = _blur(src, out, monkeypatch)
    before, after = _levels(src, chain=_meant(src)), _levels(out)
    assert _worst(before, after, _far(BOX)) <= 4.0
    # Inside it, the edges of the bars are gone.
    assert _worst(before, after, lambda x, y: not _far(BOX, 0)(x, y)) > 12.0
    vs = _stream(out)
    if kind in HDR:
        assert vs["pix_fmt"] == SOURCES[kind][0], "10 bits stay 10 bits"
        assert stream_color(vs) == stream_color(_stream(src)) and stream_color(vs)["color_transfer"] == HDR[kind]
        assert f"source kept {color_mod.HDR_TRANSFERS[HDR[kind]]} as it is" in text, text
    else:
        assert vs["pix_fmt"] == "yuv420p" and stream_color(vs) == TAGS709
        assert "source kept" not in text, text


def _blurred_in_rgb(src, out, pixelate: bool) -> None:
    """``src`` blurred through RGB: OpenCV's 8-bit frames, back to YUV by the
    matrix they were read with, and kept whole."""
    import cv2

    vs = _stream(src)
    c = color_mod.edit_contract(stream_color(vs), vs.get("height"))
    x, y, w, h = BOX
    x0, y0, x1, y1 = int(x - w * 0.12), int(y - h * 0.12), int(x + w * 1.12), int(y + h * 1.12)
    frames, cap = [], cv2.VideoCapture(str(src))
    while (frame := cap.read()[1]) is not None:
        roi = frame[y0:y1, x0:x1]
        if pixelate:
            small = cv2.resize(roi, ((x1 - x0) // 14, (y1 - y0) // 14), interpolation=cv2.INTER_LINEAR)
            frame[y0:y1, x0:x1] = cv2.resize(small, roi.shape[1::-1], interpolation=cv2.INTER_NEAREST)
        else:
            frame[y0:y1, x0:x1] = cv2.GaussianBlur(roi, (0, 0), (y1 - y0) / 5)
        frames.append(frame.tobytes())
    cap.release()
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
                    "-s", f"{W}x{H}", "-i", "-", "-vf", ",".join(f for f in (*c.cv2_return, c.convert) if f),
                    "-pix_fmt", "yuv420p", "-c:v", "libx264", "-qp", "0", str(out)],
                   input=b"".join(frames), check=True, timeout=60)


@needs_ffmpeg
@pytest.mark.parametrize("pixelate", [False, True], ids=["soft", "mosaic"])
@pytest.mark.parametrize("kind", ["sdr 709", "sdr 601", "sdr untagged"])
def test_a_blur_of_sdr_shows_the_picture_it_did_in_rgb(sources, tmp_path, monkeypatch, kind, pixelate):
    """Blurring a frame's own planes shows what blurring its RGB did, inside
    the box too."""
    src, out, was = sources(kind, soft=True), tmp_path / "out.mp4", tmp_path / "was.mp4"
    _blur(src, out, monkeypatch, pixelate=pixelate)
    _blurred_in_rgb(src, was, pixelate)
    assert _worst(_levels(was), _levels(out), lambda x, y: True) <= 6.0


@pytest.fixture
def cache(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("cache")
    monkeypatch.setattr(slowmo, "CACHE_DIR", folder)
    from shared import own_folder
    own_folder(folder)
    return folder


def _media(path) -> dict:
    vs = _stream(path)
    return {"width": int(vs["width"]), "height": int(vs["height"]), "fps": stream_fps(vs),
            "pix_fmt": vs["pix_fmt"], "color": stream_color(vs), "rotation": fftools.stream_rotation(vs)}


def _mask(path, size=(W, H), box=BOX):
    from PIL import Image

    mask = Image.new("L", size)
    mask.paste(255, (box[0], box[1], box[0] + box[2], box[1] + box[3]))
    mask.save(path)
    return path


def _painted(src, span, mask, rate=30.0, radius=3):
    return _run(inpaint.ensure_inpainted(str(src), span, str(mask), radius, _media(src), rate))[0]


@needs_ffmpeg
@pytest.mark.parametrize("kind", SOURCES)
def test_a_painted_copy_keeps_every_colour_outside_its_mask(sources, cache, tmp_path, kind):
    src = sources(kind)
    copy = _painted(src, (0.0, 1.0), _mask(tmp_path / "m.png"))
    before, after = _levels(src), _levels(copy)
    assert _worst(before, after, _far(BOX, 8)) <= 4.0
    assert _worst(before, after, lambda x, y: not _far(BOX, 0)(x, y)) > 12.0
    vs, was = _stream(copy), _stream(src)
    # What the source says of its colours the copy says, and what it leaves
    # out the copy says as a player takes it.
    assert stream_color(vs).items() >= stream_color(was).items(), (stream_color(vs), stream_color(was))
    if kind in HDR:
        assert vs["pix_fmt"] == SOURCES[kind][0]


@needs_ffmpeg
@pytest.mark.parametrize("kind", ["hlg", "sdr 709"])
def test_a_painted_mark_leaves_neither_its_light_nor_its_colour(cache, tmp_path, kind):
    pix_fmt, codec, tags = SOURCES[kind]
    clips = {}
    for name, mark in (("marked", ",drawbox=x=101:y=75:w=39:h=31:color=red:t=fill"), ("clean", "")):
        clips[name] = tmp_path / f"{name}.mp4"
        _ff("-f", "lavfi", "-i", f"color=0x406080:s={W}x{H}:r=30:d=0.5", "-vf",
            f"format={pix_fmt}{mark}", *codec, "-bsf:v", tags, clips[name])
    copy = _painted(clips["marked"], (0.0, 0.5), _mask(tmp_path / "m.png", box=(98, 72, 45, 37)))
    clean = _levels(clips["clean"])
    assert _worst(clean, _levels(clips["marked"]), lambda x, y: True) > 60.0
    assert _worst(clean, _levels(copy), lambda x, y: True) <= 4.0


@needs_ffmpeg
def test_an_hlg_clip_renders_with_the_same_colours_painted_or_not(sources, cache, tmp_path):
    import composition as comp_mod
    import renderer

    src = sources("hlg")
    outs = {}
    for name, extra in (("plain", {}), ("painted", {"inpaint": {"mask": str(_mask(tmp_path / "m.png"))}})):
        comp = comp_mod.new_composition({"width": W, "height": H, "fps": 30})
        comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0, "out": 1,
                                       "color": {"convert": "hlg->rec709"}, **extra}]
        path = tmp_path / f"{name}.vproj.json"
        comp_mod.save_composition(str(path), comp)
        outs[name] = tmp_path / f"{name}.mp4"
        _run(renderer.render_composition(str(path), same_path, mode="final", output_path=str(outs[name])))
    assert _worst(_levels(outs["plain"]), _levels(outs["painted"]), _far(BOX, 8)) <= 4.0


@pytest.mark.parametrize(("color", "source", "expected"), [
    ({}, "yuv420p", "yuv420p"),
    ({}, "yuv420p10le", "yuv420p"),
    ({"color_transfer": "arib-std-b67"}, "yuv420p10le", "yuv420p10le"),
    ({"color_transfer": "smpte2084"}, "yuv422p10le", "yuv422p10le"),
    ({"color_transfer": "smpte2084"}, "yuv420p12le", "yuv420p10le"),
    ({"color_transfer": "smpte2084"}, "p010le", "yuv420p10le"),
    ({"color_primaries": "bt2020"}, "yuv420p", "yuv420p"),
    ({"color_primaries": "bt2020"}, None, "yuv420p"),
])
def test_the_format_a_pass_works_in(color, source, expected):
    assert framepass.pixel_format(color_mod.edit_contract(color, 1080), source) == expected


# ── time, turns, sound ───────────────────────────────────────────────────


def _times(path) -> list[float]:
    out = subprocess.run(
        [fftools.FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts_time",
         "-of", "json", str(path)], capture_output=True, check=True, timeout=60).stdout
    return [float(f["pts_time"]) for f in json.loads(out)["frames"]]


@pytest.fixture(scope="module")
def subject(tmp_path_factory):
    """A square of colours with edges a tracker holds."""
    from PIL import Image, ImageDraw

    path = tmp_path_factory.mktemp("subject") / "subject.png"
    img = Image.new("RGB", (48, 48), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.ellipse([3, 3, 45, 45], fill=(200, 40, 40))
    d.rectangle([17, 8, 31, 24], fill=(30, 60, 200))
    d.ellipse([24, 27, 42, 43], fill=(20, 160, 60))
    img.save(path)
    return path


def _moving(out, subject, *, codec, size=(480, 192), fps="30", frames="1", seconds=3, extra=()):
    """The square goes right at 80 pixels a second from x = 20, over bars.
    ``frames`` is a select expression, for a changing rate."""
    _ff("-f", "lavfi", "-i", f"smptehdbars=size={size[0]}x{size[1]}:rate={fps}:duration={seconds}",
        "-i", subject, "-filter_complex",
        f"[0][1]overlay=x='20+80*t':y=80,select='{frames}',format={codec[0]}[v]", "-map", "[v]",
        "-fps_mode", "vfr", *extra, *codec[1], *(["-bsf:v", codec[2]] if codec[2] else []), out)
    return out


def _subject_gone(src, out, n: int, at: float) -> None:
    """Frame ``n`` has no subject where it stands at ``at``, and its
    picture where the subject is not."""
    before, after = _levels(src, n), _levels(out, n)
    x = int(20 + 80 * at)
    inside = _worst(before, after, lambda px, py: x + 4 <= px < x + 44 and 84 <= py < 124)
    assert inside > 20.0, (n, at, inside)
    assert _worst(before, after, _far((x, 80, 48, 48), 40)) <= 4.0, (n, at)


@needs_ffmpeg
def test_a_clip_whose_rate_changes_keeps_each_frames_time_and_its_blur(subject, tmp_path, monkeypatch):
    """A second at 30 frames a second, a second at 15, a second at 30."""
    src = _moving(tmp_path / "vfr.mp4", subject, codec=SOURCES["hlg"],
                  frames="lt(t,1)+gte(t,2)+gte(t,1)*not(mod(n,2))")
    times = _times(src)
    assert len(times) == 75 and times[29] < 1 < times[33] and times[33] - times[32] > 0.06
    out = tmp_path / "out.mp4"
    _blur(src, out, monkeypatch, speed=80, box=[20, 80, 48, 48])
    assert _times(out) == pytest.approx(times, abs=1e-6)
    for n in (5, 20, 40, 60, 73):
        _subject_gone(src, out, n, times[n])


@needs_ffmpeg
@pytest.mark.parametrize("frames", ["1", "lt(t,1)+gte(t,2)+gte(t,1)*not(mod(n,2))"], ids=["constant", "changing"])
@pytest.mark.parametrize("start", [0.0, 0.5, 2.6])
def test_each_frame_is_blurred_at_the_box_the_tracker_gave_it(subject, tmp_path, monkeypatch, frames, start):
    """The tracker's nth picture after ``start`` and the blur's are one."""
    import track

    src = _moving(tmp_path / "src.mp4", subject, codec=SOURCES["sdr 709"], frames=frames)
    seen = []
    monkeypatch.setattr(track, "smooth_path", lambda points, strength: [
        {"t": p["t"], "cx": float(i), "cy": 0.0, "w": 0.0, "h": 0.0} for i, p in enumerate(points)])
    monkeypatch.setattr(track, "_blur_planes",
                        lambda planes, boxes, pixelate: seen.append(boxes[0][0] if boxes else None))
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    text = _run(quickops.handle_edit_video({
        "path": str(src), "output_path": str(tmp_path / "out.mp4"),
        "operations": [{"type": "blur_region", "box": [20, 80, 48, 48], "start": start}]}))
    assert "ok: blur_region" in text, text
    times = _times(src)
    first = sum(t < start - 0.001 for t in times)
    lead = max(0, sum(t < start - track.MARGIN_S for t in times) - 1)
    assert seen == [None] * lead + [0.0] * (first - lead) + [float(i) for i in range(len(seen) - first)]


@needs_ffmpeg
@pytest.mark.parametrize(("span", "covered"), [
    ((1.01, 2.01), range(28, 63)),
    ((1.033, 2.033), range(29, 64)),
    ((0.0, 0.5), range(17 + 1)),
])
@pytest.mark.parametrize("op", ["blur_region", "blur_faces"])
def test_a_span_covers_the_frames_on_the_screen_at_its_ends(sources, tmp_path, monkeypatch, faces, span, covered, op):
    """50 milliseconds more on each side, and one frame."""
    import track

    src, seen = tmp_path / "src.mp4", []
    _ff("-stream_loop", "2", "-i", sources("sdr 709"), "-c", "copy", src)
    monkeypatch.setattr(track, "_blur_planes", lambda planes, boxes, pixelate: seen.append(bool(boxes)))
    monkeypatch.setattr(track, "union_window", lambda frames, radius: frames)
    text = _edit(src, tmp_path / "out.mp4", type=op, start=span[0], end=span[1],
                 **({"box": BOX} if op == "blur_region" else {}))
    assert f"ok: {op}" in text and len(seen) == 90, text
    got = [n for n, hidden in enumerate(seen) if hidden]
    if op == "blur_region":
        assert got == list(covered)
    else:
        # Three frames on each side come from union_window.
        assert got[0] - 3 <= covered[0] and got[-1] == covered[-1]


@needs_ffmpeg
@pytest.mark.parametrize("numbered", [True, False])
def test_the_pictures_a_search_sees_are_the_passs_frames(subject, tmp_path, numbered):
    """The same number and the same time, from the start or from a second on."""
    src = _moving(tmp_path / "src.mp4", subject, codec=SOURCES["hlg"], frames="lt(t,1)+gte(t,1)*not(mod(n,2))")
    passed, looked = [], []
    _pass(src, tmp_path / "out.mp4", lambda n, at, planes: passed.append((n, round(at, 4))), pix_fmt="yuv420p10le")
    for n, at, picture in framepass.pictures(str(src), start=2.4, numbered=numbered, stop=Stop()):
        looked.append((n, round(at, 4)))
        assert picture.shape == (192, 480, 3)
    later = [p for p in passed if p[1] >= 2.399]
    assert [at for _, at in looked] == pytest.approx([at for _, at in later], abs=2e-4)
    if numbered:
        assert [n for n, _ in looked] == [n for n, _ in later]


@needs_ffmpeg
def test_a_phone_clip_is_blurred_where_it_shows_the_subject(subject, tmp_path, monkeypatch):
    """Filmed on its side: the box is in the upright picture's pixels, and
    the output is upright."""
    flat = _moving(tmp_path / "flat.mp4", subject, codec=SOURCES["hlg"], size=(480, 192), extra=())
    lying = tmp_path / "lying.mp4"
    _ff("-i", flat, "-vf", "transpose=1", *SOURCES["hlg"][1], "-bsf:v", SOURCES["hlg"][2], lying)
    src = tmp_path / "phone.mp4"
    _ff("-display_rotation", "90", "-i", lying, "-c", "copy", src)
    vs = _stream(src)
    assert (vs["width"], vs["height"]) == (192, 480) and round(fftools.stream_rotation(vs)) % 180
    out = tmp_path / "out.mp4"
    _blur(src, out, monkeypatch, speed=80, box=[20, 80, 48, 48])
    vs = _stream(out)
    assert (vs["width"], vs["height"]) == (480, 192) and not fftools.stream_rotation(vs)
    assert vs["pix_fmt"] == "yuv420p10le" and stream_color(vs)["color_transfer"] == "arib-std-b67"
    for n in (5, 45, 80):
        _subject_gone(src, out, n, n / 30)


@needs_ffmpeg
def test_a_phone_clip_is_searched_for_faces_as_it_shows(sources, tmp_path, monkeypatch):
    """The detector takes pictures of one size, the upright one's."""
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    text = _run(quickops.handle_edit_video({"path": str(sources("hlg", turn=90)), "operations": [
        {"type": "blur_faces"}], "output_path": str(tmp_path / "out.mp4")}))
    assert "no faces detected in the range" in text, text


@needs_ffmpeg
def test_the_blur_of_a_span_touches_no_frame_outside_it(subject, tmp_path, monkeypatch):
    src = _moving(tmp_path / "src.mp4", subject, codec=SOURCES["pq"])
    out = tmp_path / "out.mp4"
    _blur(src, out, monkeypatch, speed=80, box=[100, 80, 48, 48], start=1.0, end=2.0)
    for n in (10, 24, 70, 85):
        assert _worst(_levels(src, n), _levels(out, n), lambda x, y: True) <= 4.0, n
    for n in (32, 45, 58):
        _subject_gone(src, out, n, n / 30)


@needs_ffmpeg
def test_a_blur_keeps_the_sound_beside_the_picture(tmp_path, monkeypatch):
    """Sound that starts before the picture, and ends before it: both stay
    where they were."""
    src, out = tmp_path / "src.mp4", tmp_path / "out.mp4"
    _ff("-itsoffset", "0.4", *BARS, "-f", "lavfi", "-i", "sine=frequency=440:duration=0.9",
        "-map", "0:v", "-map", "1:a", "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-c:a", "aac", src)
    _blur(src, out, monkeypatch)
    was, now = _run(probe(str(src))), _run(probe(str(out)))
    assert _times(src)[0] == pytest.approx(0.4, abs=0.03)
    assert audio_stream(now)["codec_name"] == "aac"
    for stream in (video_stream, audio_stream):
        for key in ("start_time", "duration"):
            assert float(stream(now)[key]) == pytest.approx(float(stream(was)[key]), abs=0.03), (stream, key)
    assert _times(out) == pytest.approx(_times(src), abs=1e-4)


@needs_ffmpeg
def test_a_blur_keeps_the_shape_of_the_pixels(tmp_path, monkeypatch):
    src, out = tmp_path / "src.mp4", tmp_path / "out.mp4"
    _ff(*BARS, "-vf", "setsar=4/3", "-pix_fmt", "yuv420p", "-c:v", "libx264", src)
    _blur(src, out, monkeypatch)
    assert _stream(out)["sample_aspect_ratio"] == _stream(src)["sample_aspect_ratio"] == "4:3"


def _counting(path, *, frames: int = 90, rate: str = "30", select: str = "1"):
    """A clip whose frame n is grey at 20 + 2n: a frame says which it is."""
    _ff("-f", "lavfi", "-i", f"color=gray:s=64x64:r={rate}:d={frames / float(rate)}", "-vf",
        f"format=yuv420p,geq=lum='20+2*N':cb=128:cr=128,select='{select}'", "-fps_mode", "vfr",
        "-c:v", "libx264", "-crf", "4", "-g", "40", path)
    return path


def _counted(path, x: int = 30, y: int = 30) -> list[int]:
    out = subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path), "-vf",
                          f"crop=2:2:{x}:{y},format=yuv420p", "-f", "rawvideo", "-fps_mode", "passthrough", "-"],
                         capture_output=True, check=True, timeout=60).stdout
    return [round((v - 20) / 2) for v in out[::6]]


@needs_ffmpeg
@pytest.mark.parametrize("name", ["c.mp4", "c.mkv"])
@pytest.mark.parametrize(("span", "rate", "expected"), [
    ((0.0, 0.5), 30.0, list(range(15))),
    ((0.5, 0.8), 30.0, list(range(15, 24))),
    ((2.5, 3.0), 30.0, list(range(75, 90))),
    ((2.8, 3.4), 30.0, [84, 85, 86, 87, 88, 89] + [89] * 12),      # past the file's end
    ((1.0, 1.2), 60.0, [30, 30, 31, 31, 32, 32, 33, 33, 34, 34, 35, 35]),
])
def test_frame_n_of_a_painted_copy_is_the_one_showing_at_n_over_the_rate(cache, tmp_path, name, span, rate, expected):
    src = _counting(tmp_path / name)
    copy = _painted(src, span, _mask(tmp_path / "m.png", (64, 64), (2, 2, 4, 4)), rate)
    assert _counted(copy) == expected
    assert _counted(copy, 4, 4) == pytest.approx(expected, abs=1)      # where it was painted too
    assert stream_fps(_stream(copy)) == pytest.approx(rate)


@needs_ffmpeg
def test_a_painted_copy_at_a_higher_rate_shows_the_frame_that_shows(cache, tmp_path):
    """24 frames a second at 30: a frame is never shown before its time."""
    src = _counting(tmp_path / "c.mp4", rate="24")
    copy = _painted(src, (0.0, 0.5), _mask(tmp_path / "m.png", (64, 64), (2, 2, 4, 4)))
    assert _counted(copy) == [n * 24 // 30 for n in range(15)]


@needs_ffmpeg
def test_a_painted_copy_of_a_changing_rate_holds_each_frame_as_long(cache, tmp_path):
    """A second at 30 frames a second, then 15: at 30 a frame of the slow
    part shows twice."""
    src = _counting(tmp_path / "vfr.mp4", select="lt(n,30)+gte(n,30)*not(mod(n,2))")
    copy = _painted(src, (0.8, 1.4), _mask(tmp_path / "m.png", (64, 64), (2, 2, 4, 4)))
    assert _counted(copy) == [24, 25, 26, 27, 28, 29, 30, 30, 32, 32, 34, 34, 36, 36, 38, 38, 40, 40]


@needs_ffmpeg
def test_a_phone_clip_is_painted_where_it_shows_the_mask(sources, cache, tmp_path):
    src = sources("hlg", turn=90)
    box = (40, 100, 48, 48)                      # in the 192 by 320 picture it shows
    copy = _painted(src, (0.0, 1.0), _mask(tmp_path / "m.png", (H, W), box))
    vs = _stream(copy)
    assert (vs["width"], vs["height"]) == (H, W) and not fftools.stream_rotation(vs)
    before, after = _levels(src), _levels(copy)
    assert _worst(before, after, _far(box, 8)) <= 4.0
    assert _worst(before, after, lambda x, y: not _far(box, 0)(x, y)) > 12.0


# ── the run ──────────────────────────────────────────────────────────────


def _pass(src, out, edit=lambda n, at, planes: None, stop=None, **kw):
    kw = {"pix_fmt": "yuv420p", "filters": [], "tags": color_mod.OUTPUT_PIN, "rate": 30.0,
          "encode": ["-c:v", "libx264"], **kw}
    return framepass.run(str(src), str(out), edit, stop=stop or Stop(), **kw)


@pytest.fixture
def children(monkeypatch):
    """Every child a test starts."""
    started: list = []
    real = subprocess.Popen

    def popen(*a, **kw):
        started.append(real(*a, **kw))
        return started[-1]
    monkeypatch.setattr(subprocess, "Popen", popen)
    return started


@needs_ffmpeg
def test_a_pass_hands_over_every_frame_with_its_planes_and_time(sources, tmp_path):
    seen = []

    def edit(n, at, planes):
        seen.append((n, round(at, 3), [p.shape for p in planes], planes[0].dtype.itemsize))
        planes[0][:8] = 940
    out = tmp_path / "out.mp4"
    count = _pass(sources("hlg 4:2:2"), out, edit, pix_fmt="yuv422p10le")
    assert count == (30, False, False) and len(seen) == 30
    assert seen[2] == (2, 0.067, [(H, W), (H, W // 2), (H, W // 2)], 2)
    assert _levels(out)[0][:8].mean() == pytest.approx(235, abs=1)


@pytest.fixture
def faces(monkeypatch):
    """A detector that finds one face, at ``BOX``, in every picture."""
    import reframe

    monkeypatch.setattr(reframe, "detect_face_boxes_bgr", lambda frame, det: [tuple(BOX)])
    monkeypatch.setattr(reframe, "_detector", lambda w, h: None)
    monkeypatch.setattr(quickops, "_resolve_path", same_path)


def _edit(src, out, **op) -> str:
    return _run(quickops.handle_edit_video({"path": str(src), "output_path": str(out), "operations": [op]}))


@needs_ffmpeg
def test_a_blur_ends_where_the_search_for_faces_did_and_says_so(sources, tmp_path, monkeypatch, faces):
    """A frame that was not searched for faces is not written."""
    from itertools import islice

    real = framepass.pictures

    def short(*a, **kw):
        yield from islice(real(*a, **kw), 12)
    monkeypatch.setattr(framepass, "pictures", short)
    out = tmp_path / "out.mp4"
    text = _edit(sources("sdr 709"), out, type="blur_faces")
    assert "check this: blur_faces: faces blurred on 12/12 frames" in text and "ok:" not in text, text
    assert "gave 12 frames, but more frames followed, which are left out" in text, text
    assert "Look at it with sample_frames first." in text and "Show it to the user" not in text, text
    assert len(_times(out)) == 12


@needs_ffmpeg
@pytest.mark.parametrize(("counted", "written", "said"), [
    (20, 20, "gave 20 frames, but more frames followed"), (34, 30, "gave 34 frames, but the second time it gave 30")])
def test_a_blur_that_saw_other_frames_than_the_tracker_says_so(sources, tmp_path, monkeypatch, counted, written, said):
    import track

    real = track.track_span
    monkeypatch.setattr(track, "track_span", lambda *a, **kw: {**real(*a, **kw), "frames": counted})
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    out = tmp_path / "out.mp4"
    text = _edit(sources("sdr 709"), out, type="blur_region", box=BOX)
    assert "check this: blur_region" in text and "ok:" not in text and said in text, text
    assert len(_times(out)) == written


class _Holding:
    """A tracker that holds its box for ``frames`` pictures, then loses it."""

    def __init__(self, frames):
        self.left = frames

    def init(self, frame, box):
        self.box = box

    def update(self, frame):
        self.left -= 1
        return self.left >= 0, self.box


@needs_ffmpeg
@pytest.mark.parametrize("end", [None, 0.7])
def test_a_box_that_was_lost_stays_on_and_the_answer_says_so(sources, tmp_path, monkeypatch, end):
    import track

    monkeypatch.setattr(track, "make_tracker", lambda: (_Holding(9), "mil"))
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    src, out = sources("sdr 709"), tmp_path / "out.mp4"
    text = _edit(src, out, type="blur_region", box=BOX, **({"end": end} if end else {}))
    assert "check this: blur_region" in text and "ok:" not in text, text
    assert "target lost at 0.33s: the blur stays where it last saw it" in text, text
    for n, blurred in ((5, True), (15, True), (28, end is None)):
        moved = _worst(_levels(src, n), _levels(out, n), lambda x, y: not _far(BOX, 0)(x, y))
        assert (moved > 12.0) is blurred, (n, moved)


def _gates(monkeypatch):
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", "3400")
    monkeypatch.setattr(fftools, "_gate", fftools._Gate())
    monkeypatch.setattr(fftools, "_searches", fftools._Gate(most=1))


class _Search:
    """A search that runs until it is let go."""

    def __init__(self):
        self.started, self.go = threading.Event(), threading.Event()

    def __call__(self, *, stop):
        self.started.set()
        while not self.go.wait(0.02):
            stop.check()


HD, UHD = {"width": 1920, "height": 1080}, {"width": 3840, "height": 2160}


def test_a_search_leaves_both_renders_their_turn_and_the_next_search_waits(monkeypatch):
    _gates(monkeypatch)

    async def main():
        first, second, third = _Search(), _Search(), _Search()
        running = asyncio.create_task(framepass.look(HD, first))
        assert await asyncio.to_thread(first.started.wait, 5)
        async with asyncio.timeout(5), fftools.heavy_run(), fftools.heavy_run():
            assert fftools._gate.held == 2
        waiting, last = (asyncio.create_task(framepass.look(HD, s)) for s in (second, third))
        await asyncio.sleep(0.2)
        assert not second.started.is_set() and len(fftools._searches.line) == 2
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert len(fftools._searches.line) == 1 and not third.started.is_set()
        first.go.set()
        await running
        assert await asyncio.to_thread(third.started.wait, 5) and not second.started.is_set()
        last.cancel()                              # one that runs ends and leaves its place
        with pytest.raises(asyncio.CancelledError):
            await last
        assert fftools._searches.held == 0 and fftools._gate.held == 0
    _run(main())


def test_a_search_too_big_for_that_room_takes_its_turn_at_the_gate(monkeypatch):
    _gates(monkeypatch)

    async def main():
        search = _Search()
        async with fftools.heavy_run(), fftools.heavy_run():
            waiting = asyncio.create_task(framepass.look(UHD, search))
            await asyncio.sleep(0.2)
            assert not search.started.is_set()
            assert [claim for claim, _ in fftools._gate.line] == [200e6 + 3840 * 2160 * 3 * framepass.LOOK_FRAMES]
        assert await asyncio.to_thread(search.started.wait, 5)
        assert fftools._gate.held == 1 and fftools._searches.held == 0
        search.go.set()
        await waiting
        assert fftools._gate.held == 0
    _run(main())


@needs_ffmpeg
@pytest.mark.parametrize("op", [{"type": "blur_faces"}, {"type": "blur_region", "box": BOX}], ids=["faces", "region"])
def test_each_blurs_search_asks_for_its_memory(sources, tmp_path, monkeypatch, faces, op):
    claims = []
    real = framepass.search_run
    monkeypatch.setattr(framepass, "search_run", lambda claim: claims.append(claim) or real(claim))
    assert f"ok: {op['type']}" in _edit(sources("sdr 709"), tmp_path / "out.mp4", **op)
    assert claims == [200e6 + W * H * 3 * framepass.LOOK_FRAMES]


@needs_ffmpeg
def test_a_blur_past_what_the_tracker_follows_is_refused_before_the_work(sources, tmp_path, monkeypatch):
    import track

    monkeypatch.setattr(track, "MAX_SPAN_S", 0.5)
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    src, out = sources("sdr 709"), tmp_path / "out.mp4"
    with monkeypatch.context() as m:
        m.setattr(framepass, "pictures", None)
        for over in ({}, {"end": 0.8}, {"start": 0.2, "end": 30}):
            text = _edit(src, out, type="blur_region", box=BOX, **over)
            assert "error: blur_region: blur_region follows a box for 0 s at most" in text, text
            assert "in steps of 0 s at most, each a blur_region with its own start, end and a fresh box" in text
    with monkeypatch.context() as m:               # a file that does not say how long it is
        m.setattr(quickops, "media_duration", lambda info: 0.0)
        assert "error: blur_region: blur_region follows" in _edit(src, out, type="blur_region", box=BOX)
    assert not out.exists()
    # What the sentence says to do works, up to the very length.
    text = _run(quickops.handle_edit_video({"path": str(src), "output_path": str(out), "operations": [
        {"type": "blur_region", "box": BOX, "start": a, "end": b} for a, b in ((0, 0.5), (0.5, 1.0))]}))
    assert text.count("ok: blur_region") == 2, text


@pytest.mark.parametrize("op", [{"type": "blur_faces"}, {"type": "blur_region", "box": BOX}], ids=["faces", "region"])
@needs_ffmpeg
def test_a_span_that_ends_before_it_starts_is_refused(sources, tmp_path, faces, op):
    for end in (0.2, 0.5):
        text = _edit(sources("sdr 709"), tmp_path / "out.mp4", **op, start=0.5, end=end)
        assert f"error: {op['type']}: end must be after start" in text, text


@needs_ffmpeg
def test_a_blur_that_doubts_its_box_says_to_check_it(sources, tmp_path, monkeypatch):
    import track

    monkeypatch.setattr(track, "distinct_warning", lambda d: "WARNING: the box reads only 1x as distinct.")
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    text = _edit(sources("sdr 709"), tmp_path / "out.mp4", type="blur_region", box=BOX)
    assert "check this: blur_region" in text and "ok:" not in text, text
    assert "WARNING: the box reads only 1x as distinct. Look at it with sample_frames first." in text, text


# ── what a blur hides, on the clips two readers see differently ──────────


def _checks(n: int, size=(W, H)):
    """Frame ``n`` in RGB: a checkered square goes right over grey."""
    import numpy as np

    w, h = size
    frame = np.full((h, w, 3), 128, np.uint8)
    cells = np.kron(np.indices((8, 8)).sum(0) % 2, np.ones((5, 5), int))
    frame[70:110, 10 + 4 * n:50 + 4 * n] = np.where(cells[..., None] > 0, (255, 0, 255), (40, 0, 40))
    return frame


H264 = ("-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-g", "20", "-bf", "2", "-pix_fmt", "yuv420p")
H265 = ("-c:v", "libx265", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", "-x265-params",
        "log-level=none:open-gop=1:keyint=20")


def _square(path, *codec, frames=range(60)):
    subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                    "-s", f"{W}x{H}", "-r", "30", "-i", "-", *map(str, codec), str(path)],
                   input=b"".join(_checks(n).tobytes() for n in frames), check=True, timeout=60)
    return path


def _clear(path) -> list[int]:
    """The frames whose square can be read: a hard edge of its colour."""
    import numpy as np

    vs = _stream(path)
    w, h = int(vs["width"]), int(vs["height"])
    if round(fftools.stream_rotation(vs)) % 180:
        w, h = h, w
    raw = subprocess.run([fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:V:0",
                          "-fps_mode", "passthrough", "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24",
                          "-"], capture_output=True, timeout=60).stdout
    found = []
    frames = np.frombuffer(raw, np.uint8)[:len(raw) // (w * h * 3) * (w * h * 3)].reshape(-1, h, w, 3).astype(int)
    for n, frame in enumerate(frames):
        tint = frame[..., 0] - frame[..., 1]
        if abs(tint[:, 3:] - tint[:, :-3]).max() > 160:
            found.append(n)
    return found


def _mirrored(folder, *turn):
    _ff(*turn, "-i", _square(folder / "flat.mp4", *H264), "-c", "copy", folder / "turned.mp4")
    return folder / "turned.mp4"


def _cut_between_keys(folder, *codec):
    data = _square(folder / "whole.ts", *codec).read_bytes()
    (folder / "cut.ts").write_bytes(data[:188 * 3] + data[len(data) // 3 // 188 * 188:])
    return folder / "cut.ts"


def _lost_start(folder, codec, suffix):
    _ff("-i", _square(folder / "whole.mp4", *codec), "-c", "copy", "-bsf:v", "noise=drop=lt(n\\,7)",
        folder / f"lost{suffix}")
    return folder / f"lost{suffix}"


def _joined(folder):
    a = _square(folder / "a.ts", *H264, frames=range(30))
    b = _square(folder / "b.ts", *H264, "-output_ts_offset", "100", frames=range(30, 60))
    (folder / "joined.ts").write_bytes(a.read_bytes() + b.read_bytes())
    return folder / "joined.ts"


def _raw(folder, times, crop: bool = False):
    """Raw pictures in Matroska at the ``times`` given, in seconds; with
    ``crop`` the container cuts 40 pixels off its left."""
    import cv2

    picture = framepass._number("B0", W) + framepass._number("BA", H) + framepass._element("2EB524", b"I420")
    picture += framepass._number("54CC", 40) if crop else b""
    track = (framepass._number("D7", 1) + framepass._number("73C5", 1) + framepass._number("83", 1)
             + framepass._element("86", b"V_UNCOMPRESSED") + framepass._element("E0", picture))
    out = (framepass._element("1A45DFA3", framepass._element("4282", b"matroska")) + bytes.fromhex("18538067")
           + b"\x01" + b"\xff" * 7 + framepass._element("1549A966", framepass._number("2AD7B1", 1_000_000))
           + framepass._element("1654AE6B", framepass._element("AE", track)))
    for n, at in enumerate(times):
        data = cv2.cvtColor(_checks(n), cv2.COLOR_RGB2YUV_I420).tobytes()
        out += framepass._frame_head(round(at * 1000), len(data)) + data
    path = folder / "raw.mkv"
    path.write_bytes(out)
    return path


def _damaged(folder):
    path = _square(folder / "whole.mp4", *H264)
    data = bytearray(path.read_bytes())
    at = data.find(b"mdat")
    for k in range(at + (len(data) - at) * 40 // 100, at + (len(data) - at) * 55 // 100):
        data[k] = k * 73 & 255
    path.write_bytes(data)
    return path


CLIPS = {
    "plain": lambda f: _square(f / "a.mp4", *H264),
    "mirrored": lambda f: _mirrored(f, "-display_rotation", "0", "-display_hflip"),
    "mirrored and turned": lambda f: _mirrored(f, "-display_rotation", "90", "-display_hflip"),
    "h264 ts cut between keys": lambda f: _cut_between_keys(f, *H264),
    "h265 ts cut between keys": lambda f: _cut_between_keys(f, *H265),
    "h265 mp4 without its start": lambda f: _lost_start(f, H265, ".mp4"),
    "h264 mp4 without its start": lambda f: _lost_start(f, H264, ".mp4"),
    "h264 mkv without its start": lambda f: _lost_start(f, H264, ".mkv"),
    "two ts joined": _joined,
    "cropped by its container": lambda f: _raw(f, [n / 30 for n in range(60)], crop=True),
    "bare h264": lambda f: _square(f / "a.h264", *H264),
    "avi with b-frames": lambda f: _square(f / "a.avi", *H264),
    "damaged": _damaged,
    "interlaced": lambda f: _square(f / "a.mp4", *H264, "-vf", "setfield=tff", "-flags", "+ildct+ilme",
                                    "-x264-params", "tff=1"),
    "mpeg-2": lambda f: _square(f / "a.ts", "-c:v", "mpeg2video", "-q:v", "3", "-bf", "2", "-pix_fmt", "yuv420p"),
    "times that go back": lambda f: _raw(f, [(n + 20 if n < 10 else n - 10) / 30 for n in range(60)]),
    "times that stand": lambda f: _raw(f, [n // 3 / 10 for n in range(60)]),
}


# The kinds whose decoder says that something is wrong with them.
BROKEN = {"h264 ts cut between keys", "h265 ts cut between keys", "h265 mp4 without its start",
          "damaged"}


@pytest.fixture
def finder(monkeypatch):
    """A detector and a tracker that find the square exactly, on the
    pictures they are handed: a clear frame is the pass's miss."""
    import numpy as np

    import reframe
    import track

    def find(picture):
        blue, green, red = (picture[..., i].astype(int) for i in range(3))
        there = (red - green > 35) & (blue - green > 35)
        ys, xs = np.flatnonzero(there.sum(1) > 4), np.flatnonzero(there.sum(0) > 4)
        if len(ys) < 4 or len(xs) < 4:
            return None
        return int(xs[0]), int(ys[0]), int(xs[-1] - xs[0] + 1), int(ys[-1] - ys[0] + 1)

    class Finder:
        def init(self, picture, box):
            self.box = box

        def update(self, picture):
            self.box = find(picture) or self.box
            return True, self.box
    monkeypatch.setattr(track, "make_tracker", lambda: (Finder(), "mil"))
    monkeypatch.setattr(track, "smooth_path", lambda points, strength: [
        {"t": p["t"], "cx": p["x"] + p["w"] / 2, "cy": p["y"] + p["h"] / 2, "w": p["w"], "h": p["h"]} for p in points])
    monkeypatch.setattr(reframe, "_detector", lambda w, h: None)
    monkeypatch.setattr(reframe, "detect_face_boxes_bgr", lambda picture, det: [box] if (box := find(picture)) else [])
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    return find


@needs_ffmpeg
@pytest.mark.parametrize("kind", CLIPS)
def test_a_blur_leaves_no_frame_clear(tmp_path, finder, kind):
    find = finder
    src = CLIPS[kind](tmp_path)
    assert len(_clear(src)) > 20, "the square can be read in the clip itself"
    pictures = [find(p) for _, _, p in framepass.pictures(str(src), stop=Stop())]
    box = next(b for b in pictures if b)
    for n, op in enumerate(({"type": "blur_faces"}, {"type": "blur_region", "box": list(box)})):
        out = tmp_path / f"out{n}.mp4"
        text = _edit(src, out, **op)
        assert f"{'check this' if kind in BROKEN else 'ok'}: {op['type']}" in text, text
        assert ("parts of the video could not be read" in text) is (kind in BROKEN), text
        assert _clear(out) == [], (op, text)
        times = _times(out)
        assert len(times) == len(pictures), (op, text)
        assert all(b > a for a, b in zip(times, times[1:]))


@needs_ffmpeg
def test_a_damaged_clip_with_the_real_tracker_is_never_ok(tmp_path, monkeypatch):
    """The damage swallows 0.6 seconds, the square is 60 pixels further on,
    and the tracker stays behind and does not know it."""
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    src, out = CLIPS["damaged"](tmp_path), tmp_path / "out.mp4"
    text = _edit(src, out, type="blur_region", box=[10, 70, 40, 40])
    assert "check this: blur_region" in text and "ok:" not in text, text
    assert "parts of the video could not be read, and the blur may have lost its place there" in text, text
    assert "ok: blur_region" in _edit(CLIPS["plain"](tmp_path), out, type="blur_region", box=[10, 70, 40, 40])


@needs_ffmpeg
def test_a_span_on_a_clip_whose_times_go_back_is_covered_to_its_end(tmp_path, finder):
    """The clip jumps back a second at frame 45: what follows ``start`` is
    all that comes after it."""
    src, out = _raw(tmp_path, [(n if n < 45 else n - 30) / 30 for n in range(60)]), tmp_path / "out.mp4"
    box = [finder(p) for _, _, p in framepass.pictures(str(src), stop=Stop())][30]
    text = _edit(src, out, type="blur_region", box=list(box), start=1.0)
    assert "ok: blur_region" in text and len(_times(out)) == 60, text
    assert _clear(out) and max(_clear(out)) < 29, _clear(out)


@needs_ffmpeg
def test_what_opencv_sees_as_black_is_said(tmp_path, monkeypatch):
    """The steps that still look through OpenCV refuse an interlaced clip,
    and what they say to do works."""
    import analysis
    import shared

    for module in (quickops, analysis, shared):
        monkeypatch.setattr(module, "_resolve_path", same_path)
    src = CLIPS["interlaced"](tmp_path)
    for op in ({"type": "smart_reframe", "aspect": "9:16"}, {"type": "cut_out"}):
        text = _edit(src, tmp_path / "out.mp4", **op)
        assert f"error: {op['type']}: {fftools.INTERLACED}" in text, text
    assert _run(analysis.handle_analyze_video({"path": str(src)})) == f"Error: {fftools.INTERLACED}"
    saved = tmp_path / "saved.mp4"
    assert "ok: trim" in _edit(src, saved, type="trim", start=0, end=2)
    _run(fftools.refuse_interlaced(str(saved), _stream(saved)))
    cap = shared.open_capture(str(saved))
    assert cap.read()[1].max() > 100
    cap.release()


@needs_ffmpeg
def test_both_children_open_a_persons_file_through_the_door(sources, tmp_path, children):
    """No child is given a name beneath the mount."""
    import shared

    src, out = sources("sdr 709"), tmp_path / "out.mp4"
    children.clear()
    _pass(src, out)
    argvs = [list(map(str, p.args)) for p in children]
    assert len(argvs) == 2 and out.exists()
    root = shared._write_root()
    assert not [a for argv in argvs for a in argv if root in a], argvs
    assert all(p.poll() == 0 for p in children)


@needs_ffmpeg
def test_a_stop_ends_both_children_at_once_and_writes_nothing(sources, tmp_path, children):
    """The cancel comes while the pass waits for a frame that takes 1.7 s
    to come."""
    import time

    from shared import Stopped

    src, out, stop, stopped = sources("sdr 709"), tmp_path / "out.mp4", Stop(), []
    children.clear()

    def cancel():
        stopped.append(time.monotonic())
        stop.set()

    def edit(n, at, planes):
        if n == 1:
            threading.Timer(0.3, cancel).start()
    with pytest.raises(Stopped):
        _pass(src, out, edit, stop=stop, filters=["realtime=speed=0.02"])
    assert time.monotonic() - stopped[0] < 0.8
    assert len(children) == 2 and all(p.poll() is not None for p in children)
    assert not out.exists() and not list(tmp_path.glob(".*"))


@needs_ffmpeg
def test_a_file_that_cannot_be_read_or_an_encode_that_fails_says_so(sources, tmp_path, children):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"\0" * 4096)
    out = tmp_path / "out.mp4"
    children.clear()
    with pytest.raises(fftools.FFmpegError, match="no frame of the video could be read"):
        _pass(broken, out)
    with pytest.raises(fftools.FFmpegError, match="the encode") as failed:
        _pass(sources("sdr 709"), out, encode=["-c:v", "libx264", "-preset", "nonsense"])
    assert "nonsense" in failed.value.stderr_tail, "the child's own words come with it"
    assert all(p.poll() is not None for p in children)
    assert not out.exists() and not list(tmp_path.glob(".*"))


@needs_ffmpeg
def test_a_picture_that_changes_size_is_read_at_its_first(tmp_path):
    parts = []
    for n, size in enumerate(("320x192", "160x96")):
        parts.append(tmp_path / f"{n}.ts")
        _ff("-f", "lavfi", "-i", f"testsrc2=s={size}:r=30:d=1", "-pix_fmt", "yuv420p", "-c:v", "libx264",
            "-output_ts_offset", 1.2 * n, parts[-1])
    src, out = tmp_path / "both.ts", tmp_path / "out.mp4"
    src.write_bytes(b"".join(p.read_bytes() for p in parts))
    assert _pass(src, out, encode=["-fps_mode", "vfr", "-c:v", "libx264"])[:2] == (60, False) and len(_times(out)) == 60
    # The second half is the small picture, at the first's size.
    small = tmp_path / "small.mp4"
    _ff("-i", parts[1], "-vf", "scale=320:192", "-c:v", "libx264", "-qp", "0", small)
    assert _worst(_levels(small, 20), _levels(out, 50), lambda x, y: True) <= 8.0


@needs_ffmpeg
def test_a_child_the_memory_limit_ended_says_so(sources, tmp_path, children):
    """The kernel ends a child over the limit with a kill."""
    src = sources("sdr 709")
    children.clear()

    def edit(n, at, planes):
        if n == 2:
            children[1].kill()
    with pytest.raises(fftools.FFmpegError, match="ran out of memory"):
        _pass(src, tmp_path / "out.mp4", edit)


@needs_ffmpeg
def test_a_span_shorter_than_a_frame_is_one_frame(sources, cache, tmp_path):
    copy = _painted(sources("sdr 709"), (0.5, 0.512), _mask(tmp_path / "m.png"))
    assert len(_times(copy)) == 1


@needs_ffmpeg
def test_a_child_that_waits_for_its_reader_is_ended(sources, tmp_path, children):
    """A pass of no frames: its decoder never ends by itself."""
    src = sources("sdr 709")
    children.clear()
    with pytest.raises(fftools.FFmpegError, match="no frame of the video could be read"):
        _pass(src, tmp_path / "out.mp4", frames=0)
    assert all(p.poll() is not None for p in children)


@needs_ffmpeg
def test_a_blurred_hdr10_clip_keeps_its_light_and_the_place_of_its_colours(tmp_path, monkeypatch):
    src, out = tmp_path / "hdr10.mp4", tmp_path / "out.mp4"
    _ff(*BARS, "-vf", "format=yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
        "log-level=none:hdr10=1:chromaloc=2:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:max-cll=1000,400:"
        "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)", src)
    _blur(src, out, monkeypatch)

    def said(path):
        frame = _run(fftools.first_frame(str(path)))
        return color_mod.x264_hdr(_stream(path), frame)
    assert said(src) == ["-x264-params", "chromaloc=2:mastering-display=G(13250,34500)B(7500,3000)R(34000,16000)"
                         "WP(15635,16450)L(10000000,1):cll=1000,400"]
    assert said(out) == said(src)


def test_x264_is_told_only_what_the_source_says():
    assert color_mod.x264_hdr({}, {}) == color_mod.x264_hdr({"chroma_location": "left"}, {}) == []
    broken = {"side_data_list": [{"side_data_type": "Mastering display metadata", "green_x": "1/0"},
                                 {"side_data_type": "Content light level metadata", "max_content": 600,
                                  "max_average": 200}]}
    assert color_mod.x264_hdr({}, broken) == ["-x264-params", "cll=600,200"]


def test_a_search_sees_hdr_lit_as_sdr():
    """HDR's reference white (203 nits) lands high in SDR, and no level
    comes out of order."""
    assert color_mod.light_table("bt709") is None and color_mod.light_table(None) is None
    for transfer, white in (("smpte2084", 148), ("arib-std-b67", 191)):
        table = [int(v) for v in color_mod.light_table(transfer)]
        assert table[0] == 0 and table == sorted(table) and 215 <= table[white] <= 235, (transfer, table[white])


@needs_ffmpeg
def test_a_blurred_clip_names_no_language(sources, tmp_path, monkeypatch):
    out = tmp_path / "out.mp4"
    _blur(sources("sdr 709"), out, monkeypatch)
    assert (_stream(out).get("tags") or {}).get("language", "und") == "und"


@needs_ffmpeg
def test_an_edit_that_fails_leaves_no_child(sources, tmp_path, children):
    src = sources("sdr 709")
    children.clear()

    def edit(n, at, planes):
        if n == 1:
            raise ValueError("the edit failed")
    with pytest.raises(ValueError, match="the edit failed"):
        _pass(src, tmp_path / "out.mp4", edit, filters=["realtime=speed=0.2"])
    assert len(children) == 2 and all(p.poll() is not None for p in children)


@needs_ffmpeg
def test_a_child_asked_why_it_failed_is_ended_when_it_still_runs(sources):
    import contextlib
    import time

    began = time.monotonic()
    with contextlib.ExitStack() as files:
        child = framepass._Child(files, Stop(), ["-i", str(sources("sdr 709")), "-vf", "realtime=speed=0.02",
                                                 "-f", "null", "pipe:1"], stdout=subprocess.DEVNULL)
        assert "it stopped" in str(child.failed("it stopped"))
        assert child.proc.poll() is not None
    assert time.monotonic() - began < 15


@needs_ffmpeg
def test_the_encoder_plans_by_the_sources_rate(tmp_path):
    """A frame this big is all the encoder's ffmpeg reads before it decides."""
    src, out = tmp_path / "src.mp4", tmp_path / "out.mp4"
    _ff("-f", "lavfi", "-i", "color=gray:s=1920x1080:r=30:d=0.2", "-c:v", "libx264", "-preset", "ultrafast", src)
    _pass(src, out, pix_fmt="yuv444p10le", encode=["-fps_mode", "vfr", "-enc_time_base", "1/15360", "-c:v", "libx264",
                                                   "-preset", "ultrafast"])
    vs = _stream(out)
    assert vs["r_frame_rate"] == vs["avg_frame_rate"] == "30/1" and vs["level"] <= 41, vs


@needs_ffmpeg
def test_a_search_is_handed_hdr_lit_as_sdr(sources):
    def brightness(transfer):
        return next(framepass.pictures(str(sources("pq")), transfer=transfer, stop=Stop()))[2].mean()
    assert abs(brightness("smpte2084") - brightness(None)) > 10


@needs_ffmpeg
def test_the_tracker_follows_into_the_margin_and_counts_a_whole_video(sources):
    import track

    src = str(sources("sdr 709"))
    assert track.track_span(src, BOX, numbered=True)["frames"] == 30
    last = track.track_span(src, BOX, 0.0, 0.5, numbered=True, margin=track.MARGIN_S)["points"][-1]
    assert last["t"] == pytest.approx(16 / 30, abs=1e-3)


def test_a_colour_sample_is_painted_when_any_pixel_it_colours_is():
    import numpy as np

    mask = np.zeros((16, 16), np.uint8)
    mask[5, 5] = 255
    _, (window, white, _), _ = inpaint._spots(mask, 3, [np.zeros(s, np.uint8) for s in ((16, 16), (8, 8), (8, 8))])
    where = np.zeros((8, 8), np.uint8)
    where[window] = white
    assert where[2, 2] == 255 and np.count_nonzero(where) == 1


# ── the ends of a pass, its reader and its writer ────────────────────────


@needs_ffmpeg
@pytest.mark.parametrize(("seen", "span", "covered"), [
    ({30}, {}, range(27, 34)),                                  # three frames on each side
    (set(range(90)), {"start": 0.5, "end": 1.51}, range(11, 51)),
], ids=["one frame", "a span"])
def test_the_faces_a_search_finds_are_hidden_where_and_when_they_are(tmp_path, monkeypatch, seen, span, covered):
    """A span's ends are 50 ms wider, and the frame after ``end`` is the
    last searched; the faces of each frame stay three frames more."""
    import reframe
    import track

    src = _counting(tmp_path / "c.mp4")

    def number(picture) -> int:
        luma = float(picture[..., 1].mean()) * 219 / 255 + 16         # grey: its green is its light
        return round((luma - 20) / 2)
    monkeypatch.setattr(reframe, "_detector", lambda w, h: None)
    monkeypatch.setattr(reframe, "detect_face_boxes_bgr",
                        lambda picture, det: [(8, 8, 16, 16)] if number(picture) in seen else [])
    hidden = []
    monkeypatch.setattr(track, "_blur_planes", lambda planes, boxes, pixelate: hidden.append(bool(boxes)))
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    text = _edit(src, tmp_path / "out.mp4", type="blur_faces", **span)
    assert "ok: blur_faces" in text and len(hidden) == 90, text
    assert [n for n, h in enumerate(hidden) if h] == list(covered)


def _killing(monkeypatch, which: str, how: int, after: float = 0.0):
    """``kill()`` ends the pass's reader (its first child) or its writer
    with signal ``how``, ``after`` seconds later."""
    import signal  # noqa: F401
    import time

    started: list = []
    real = subprocess.Popen

    def popen(*a, **kw):
        started.append(real(*a, **kw))
        return started[-1]
    monkeypatch.setattr(subprocess, "Popen", popen)

    def kill():
        time.sleep(after)
        started[0 if which == "reader" else 1].send_signal(how)
    return kill


@needs_ffmpeg
def test_a_reader_that_ends_halfway_is_an_error_not_a_shorter_file(sources, tmp_path, monkeypatch):
    """ffmpeg stopped by a signal ends on a whole frame, with an error."""
    import signal

    kill, out = _killing(monkeypatch, "reader", signal.SIGTERM, after=0.3), tmp_path / "out.mp4"

    def edit(n, at, planes):
        if n == 2:
            kill()
    with pytest.raises(fftools.FFmpegError, match="the video could not be read to its end"):
        _pass(sources("sdr 709"), out, edit, filters=["realtime=speed=0.5"])
    assert not out.exists()


@needs_ffmpeg
def test_half_a_frame_is_never_handed_over(tmp_path, monkeypatch):
    """A frame bigger than the pipe, its reader killed while it writes it."""
    import signal

    src = tmp_path / "big.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=1", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset",
        "ultrafast", src)
    kill, seen = _killing(monkeypatch, "reader", signal.SIGKILL, after=0.5), []

    def edit(n, at, planes):
        seen.append(n)
        if n == 1:
            kill()
    with pytest.raises(fftools.FFmpegError):
        _pass(src, tmp_path / "out.mp4", edit)
    assert seen == [0, 1]


@needs_ffmpeg
def test_an_encode_that_fails_after_its_last_frame_writes_nothing(sources, tmp_path, monkeypatch):
    import signal

    started: list = []
    real = subprocess.Popen

    class Pipe:
        """The writer's stdin: the writer is killed as it is closed."""

        def __init__(self, proc):
            self.proc, self.pipe = proc, proc.stdin

        def write(self, data):
            return self.pipe.write(data)

        def close(self):
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait()
            self.pipe.close()

    def popen(*a, **kw):
        started.append(real(*a, **kw))
        if kw.get("stdin") == subprocess.PIPE:
            started[-1].stdin = Pipe(started[-1])
        return started[-1]
    monkeypatch.setattr(subprocess, "Popen", popen)
    out = tmp_path / "out.mp4"
    with pytest.raises(fftools.FFmpegError):
        _pass(sources("sdr 709"), out)
    assert not out.exists() and not list(tmp_path.glob(".*"))


@needs_ffmpeg
def test_a_search_sees_red_as_red(tmp_path):
    src = tmp_path / "red.mp4"
    _ff("-f", "lavfi", "-i", "color=c=red:s=64x64:r=10:d=0.3", "-pix_fmt", "yuv420p", "-c:v", "libx264", src)
    blue, green, red = (float(c) for c in next(framepass.pictures(str(src), stop=Stop()))[2].mean(axis=(0, 1)))
    assert red > 200 and blue < 60 and green < 60, (blue, green, red)


@needs_ffmpeg
def test_a_search_from_a_frames_time_starts_on_that_frame(tmp_path):
    """Matroska keeps a time in whole milliseconds: frame 1 is at 0.033."""
    src = _counting(tmp_path / "c.mkv")
    n, at, _ = next(framepass.pictures(str(src), start=1 / 30, stop=Stop()))
    assert (n, at) == (1, pytest.approx(0.033))


@needs_ffmpeg
def test_a_clips_cover_picture_is_not_its_video(sources, tmp_path):
    src = tmp_path / "cover.mp4"
    _ff("-i", sources("sdr 709"), "-f", "lavfi", "-i", "color=red:s=64x64:d=0.1", "-map", "1:v", "-map", "0:v",
        "-c:v:0", "mjpeg", "-c:v:1", "copy", "-disposition:v:0", "attached_pic", src)
    shapes = [p.shape for _, _, p in framepass.pictures(str(src), stop=Stop())]
    assert shapes == [(H, W, 3)] * 30


@needs_ffmpeg
@pytest.mark.parametrize("told", ["by its stream", "by its first frame"])
def test_a_clip_that_says_it_is_interlaced_either_way_is_refused(tmp_path, monkeypatch, told):
    """The stream's field order and the first frame's flag are asked each
    on its own: some files say it in one place only. Which place a file
    says it in depends on ffmpeg's version, so each half is given alone."""
    src = tmp_path / "tape.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=s=320x192:r=30:d=0.5", "-pix_fmt", "yuv420p", "-c:v", "libx264",
        "-vf", "setfield=tff", "-flags", "+ildct+ilme", "-x264-params", "tff=1", src)
    if told == "by its stream":
        vs = {**_stream(src), "field_order": "tt"}

        async def whole(path):
            return {"interlaced_frame": 0}
        monkeypatch.setattr(fftools, "first_frame", whole)
    else:
        vs = {**_stream(src), "field_order": "progressive"}
        assert _run(fftools.first_frame(str(src))).get("interlaced_frame")
    with pytest.raises(ValueError, match="this video is interlaced"):
        _run(fftools.refuse_interlaced(str(src), vs))
    plain = tmp_path / "plain.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=s=320x192:r=30:d=0.5", "-pix_fmt", "yuv420p", "-c:v", "libx264", plain)
    _run(fftools.refuse_interlaced(str(plain), _stream(plain)))
