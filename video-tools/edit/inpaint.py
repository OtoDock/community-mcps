"""Painting out a mark of any shape: ``inpaint``, OpenCV's Telea inpainting
from a mask picture, in a pre-pass that writes the clip's frames once into
the tool's mezzanine cache, as flow slow motion does. The frames are painted
in their own YUV (``framepass``), so the copy has the source's colours.

``{mask: "mask.png", radius?: 3}``: the white of the mask is painted out
from the pixels around it, frame by frame, over the clip's span. The mask
is the frame's size as it shows (another size is stretched to it). The
clip's video then reads the painted copy (``_inpaint``: the copy and the
source second it starts at); its audio still comes from the source.
"""

import asyncio
import contextlib
import hashlib
import os
import secrets

import color as color_mod
import framepass
from edit.rules import in_range, issue

CLIP_KEYS = frozenset({"inpaint"})
RADIUS = 3
MASK_MAX_BYTES = 32 << 20
# A mask bigger than an 8K frame is not a frame's mask.
MASK_MAX_PIXELS = 7680 * 4320
# The pre-pass decodes, paints and encodes every frame of the span.
MAX_SPAN_S = 600.0
# Seconds of work per frame per megapixel, for the expected time: 66 ms a
# 1080p frame and 256 ms a 4K frame measured.
COST_PER_MP = 0.035


def clip_paths(clip: dict) -> list[str]:
    spec = clip.get("inpaint")
    mask = spec.get("mask") if isinstance(spec, dict) else None
    return [mask] if isinstance(mask, str) and mask else []


def rewrite_paths(clip: dict, mapping: dict) -> None:
    spec = clip.get("inpaint")
    if isinstance(spec, dict) and spec.get("mask") in mapping:
        spec["mask"] = mapping[spec["mask"]]


def _span(clip: dict, media_info: dict | None) -> tuple[float, float] | None:
    mi = (media_info or {}).get(clip.get("src")) or {}
    cin = float(clip.get("in", 0.0))
    cout = clip.get("out")
    if cout is None:
        if not mi.get("duration"):
            return None
        cout = mi["duration"]
    return cin, float(cout)


def validate_clip(clip: dict, kind: str, where: str, issues: list, *,
                  exists=None, media_info: dict | None = None, project: dict | None = None) -> None:
    spec = clip.get("inpaint")
    if spec is None:
        return
    where = where + ".inpaint"
    if kind == "audio" or clip.get("src") is None:
        issue(issues, "error", where, "inpaint applies to a video clip with a src")
        return
    if not isinstance(spec, dict) or not isinstance(spec.get("mask"), str) or not spec["mask"]:
        issue(issues, "error", where,
              'inpaint is {"mask": "mask.png", "radius": 3}: white in the mask is painted out')
        return
    unknown = set(spec) - {"mask", "radius"}
    if unknown:
        issue(issues, "error", where, f"unknown inpaint keys {sorted(unknown)} (known: mask, radius)")
        return
    if "radius" in spec and not in_range(spec["radius"], 1, 20):
        issue(issues, "error", where, "radius must be 1–20 pixels")
    if exists is not None and not exists(spec["mask"]):
        issue(issues, "error", where, f"mask not found: {spec['mask']}")
    span = _span(clip, media_info)
    if span and span[1] - span[0] > MAX_SPAN_S:
        issue(issues, "error", where,
              f"inpaint paints every frame: a clip of {MAX_SPAN_S:.0f} s at most "
              f"(this one is {span[1] - span[0]:.0f} s); split it")


def _rate(comp: dict, mi: dict) -> float:
    """The painted copy's rate: at least the timeline's, so no frame the
    clip shows is lost, at most 120."""
    return min(120.0, max(float(mi.get("fps") or 0.0), float(comp["project"].get("fps", 30))))


def expected_seconds(comp: dict, media_info: dict) -> float:
    """The pre-pass's expected time: every painted frame, at ``COST_PER_MP``."""
    total = 0.0
    for track in comp.get("tracks", []):
        for clip in track.get("clips", []) if track.get("kind") in ("video", "overlay") else []:
            span = _span(clip, media_info) if clip.get("inpaint") and clip.get("src") else None
            if span:
                mi = media_info.get(clip["src"]) or {}
                w, h = _shown_size(mi)
                frames = max(0.0, span[1] - span[0]) * _rate(comp, mi)
                total += frames * w * h / 1e6 * COST_PER_MP
    return total


async def prepare(comp: dict, media_info: dict, *, issues: list, **ctx) -> None:
    """Paint every clip that asks, and point its video at the painted copy."""
    built = reused = 0
    for track in comp.get("tracks", []):
        if track.get("kind") not in ("video", "overlay"):
            continue
        for clip in track.get("clips", []):
            spec = clip.get("inpaint")
            span = _span(clip, media_info) if spec and clip.get("src") else None
            if not span:
                continue
            mi = media_info.get(clip["src"]) or {}
            path, hit = await ensure_inpainted(
                clip["src"], span, spec["mask"], int(spec.get("radius", RADIUS)), mi,
                _rate(comp, mi))
            built += 0 if hit else 1
            reused += 1 if hit else 0
            clip["_inpaint"] = {"src": path, "start": span[0]}
    if built or reused:
        issues.append({"level": "warning", "where": "inpaint",
                       "message": f"inpaint: {built} painted, {reused} reused from cache"})


def _key(src: str, mask: str, span: tuple[float, float], radius: int, rate: float) -> str:
    """The painted copy's key: the source and the mask themselves (device,
    inode, size and times, read with no link followed), the session's agent,
    the span, the radius and the copy's rate. Blocking: a thread runs it."""
    from shared import _agent_var, read_identity

    ids = []
    for path in (src, mask):
        try:
            st = read_identity(path)
        except FileNotFoundError:
            raise ValueError(f"file not found: {path}") from None
        ids.append(f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}")
    raw = f"{_agent_var.get()}:{':'.join(ids)}:{span[0]:.3f}-{span[1]:.3f}:{radius}:{rate:.3f}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _shown_size(mi: dict) -> tuple[int, int]:
    w, h = int(mi.get("width") or 1920), int(mi.get("height") or 1080)
    return (h, w) if round(float(mi.get("rotation") or 0)) % 180 else (w, h)


# How long before the span the decoder starts, to have the frame that shows
# at its first moment.
LEAD_S = 2.0
# The encoder's threads: each holds frames of its own.
ENCODE_THREADS = 2
# What a paint holds at its peak in frames, beside framepass's own: 92
# measured at 1080p (486 MB in all), 120 at 4K (1.7 GB) and 116 at 4K in 10
# bits (3.1 GB). The claim keeps a sixth more.
CLAIM_FRAMES = 140


def _format(mi: dict) -> tuple:
    """``(the source's colour contract, the format its copy is painted
    in)``."""
    contract = color_mod.edit_contract(mi.get("color"), mi.get("height"))
    return contract, framepass.pixel_format(contract, mi.get("pix_fmt"))


def claim_bytes(mi: dict) -> float:
    """What a paint of this source's frames claims at the gate."""
    return framepass.claim_bytes(*_shown_size(mi), _format(mi)[1], CLAIM_FRAMES)


async def ensure_inpainted(src: str, span: tuple[float, float], mask: str, radius: int,
                           mi: dict, rate: float) -> tuple[str, bool]:
    """``(path, cache_hit)`` of the clip's span painted with ``mask``, at a
    constant ``rate``."""
    import slowmo
    from fftools import heavy_run
    from shared import in_thread_until_cancelled

    slowmo.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = await asyncio.to_thread(_key, src, mask, span, radius, rate)
    out = slowmo.CACHE_DIR / f"mezz-paint-{key}.mp4"
    if out.exists():
        os.utime(out)
        return str(out), True
    tmp = slowmo.CACHE_DIR / f".mezz-paint-{key}.{secrets.token_hex(8)}.mp4"
    try:
        async with heavy_run(claim_bytes(mi)):
            await in_thread_until_cancelled(_paint, src, span, mask, radius, rate, mi, str(tmp))
        os.replace(tmp, out)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    slowmo._prune_cache()
    return str(out), False


def _read_mask(path: str):
    """The mask picture as one gray plane, its size checked from its header
    before it is decoded."""
    import io

    import numpy as np
    from PIL import Image

    from shared import safe_read_bytes

    data = safe_read_bytes(path, MASK_MAX_BYTES)
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > MASK_MAX_PIXELS:
                raise ValueError(f"the inpaint mask is {im.width}x{im.height}: make it the "
                                 "frame's size")
            return np.asarray(im.convert("L"))
    except (OSError, Image.DecompressionBombError):
        raise ValueError(f"the inpaint mask is not a picture: {os.path.basename(path)}") from None


def _spots(mask, radius: int, planes) -> list:
    """For each plane of a frame, ``(window, mask, radius)``: the part of it
    the mask touches with what the painting reads around it, the mask there,
    and the radius in its samples. None for a plane with nothing to paint."""
    import cv2
    import numpy as np

    height, width = planes[0].shape
    if mask.shape != (height, width):
        mask = cv2.resize(mask, (width, height), interpolation=cv2.INTER_NEAREST)
    white = np.where(mask > 127, np.uint8(255), np.uint8(0))
    spots = []
    for plane in planes:
        rows, columns = plane.shape
        down, across = -(-height // rows), -(-width // columns)
        # A colour sample is painted when any pixel it colours is.
        whole = np.zeros((rows * down, columns * across), np.uint8)
        whole[:height, :width] = white
        there = whole.reshape(rows, down, columns, across).max(axis=(1, 3))
        ys, xs = np.flatnonzero(there.any(axis=1)), np.flatnonzero(there.any(axis=0))
        if not len(ys):
            spots.append(None)
            continue
        reach = max(1, round(radius / across))
        around = reach + 2
        window = (slice(max(0, ys[0] - around), ys[-1] + around + 1),
                  slice(max(0, xs[0] - around), xs[-1] + around + 1))
        spots.append((window, there[window], reach))
    return spots


def _paint(src: str, span: tuple[float, float], mask_path: str, radius: int, rate: float,
           mi: dict, out: str, *, stop) -> None:
    """Paint the span's frames into ``out`` at a constant ``rate``: frame n
    of the copy is the source frame showing at the span's start plus n /
    rate, so a variable-rate clip keeps its timing. Blocking."""
    import cv2
    import numpy as np

    import composition as comp_mod
    from fftools import _f

    mask = _read_mask(mask_path)
    contract, pix_fmt = _format(mi)
    lead = max(0.0, span[0] - LEAD_S)
    spots: list = []
    last: dict[int, tuple] = {}

    def edit(n: int, at: float, planes) -> None:
        if not spots:
            spots.extend(_spots(mask, radius, planes))
        for i, (plane, spot) in enumerate(zip(planes, spots)):
            if spot is None:
                continue
            window, white, reach = spot
            before = plane[window].copy()
            if i not in last or not np.array_equal(before, last[i][0]):
                last[i] = (before, cv2.inpaint(before, white, reach, cv2.INPAINT_TELEA))
            plane[window] = last[i][1]          # a frame shown twice is painted once

    framepass.run(
        src, out, edit, pix_fmt=pix_fmt, seek=lead,
        frames=max(1, comp_mod.frames_for(span[1] - span[0], rate)), rate=rate,
        # The last frame at or before each tick, a time a hair past its tick
        # (Matroska's whole milliseconds) counted as on it. The last one
        # holds when the file ends before the span does.
        filters=[contract.head, "settb=1/1000000", "setpts=PTS-600",
                 f"fps=fps={_f(rate)}:start_time={_f(span[0] - lead)}:round=up",
                 "tpad=stop=-1:stop_mode=clone", "setpts=PTS-STARTPTS",
                 f"scale=out_range={contract.source['range']}"],
        tags=color_mod.tag_filter(contract.source),
        encode=["-fps_mode", "cfr", "-r", _f(rate), "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "10", "-threads", str(ENCODE_THREADS), "-an"],
        stop=stop)
