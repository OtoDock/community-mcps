"""An overlay's mask: what of it shows (white) and what is hidden (black).

- ``{image: path}``: a grayscale picture, the same for the whole clip.
- ``{video: path, in?: s}``: a mask video from its second ``in``, aligned
  to the clip's start; its brightness is the mask, its last frame held when
  it is shorter than the clip.
- ``{shape: rect | ellipse, keys: [{t, box: [x, y, w, h], feather?}, ...],
  invert?: bool}``: a shape in the overlay's own pixels, t clip-local, joined
  in straight lines between keys and held outside them; ``feather`` softens
  its edge by that many pixels. A pre-pass draws it, frame by frame, to a
  lossless mask video in the render's scratch folder (``_mask``).

The compiler merges each as the overlay's alpha (``alphamerge``, the mask
scaled to the clip).
"""

import contextlib
import os
import subprocess

from edit.rules import in_range, issue

CLIP_KEYS = frozenset({"mask"})
# Measured: drawing and encoding a shape holds 102 MB at 1080p (about 49
# gray frames) and 312 MB at 4K, and takes about 3 ms a frame per megapixel.
# The claim keeps a fifth more.
CLAIM_BYTES_PER_PIXEL = 60
COST_PER_MP = 0.004
SHAPES = ("rect", "ellipse")
MAX_FEATHER = 200
MAX_KEYS = 240


def clip_paths(clip: dict) -> list[str]:
    mask = clip.get("mask")
    if not isinstance(mask, dict):
        return []
    return [mask[k] for k in ("image", "video") if isinstance(mask.get(k), str) and mask[k]]


def rewrite_paths(clip: dict, mapping: dict) -> None:
    mask = clip.get("mask")
    if isinstance(mask, dict):
        for key in ("image", "video"):
            if mask.get(key) in mapping:
                mask[key] = mapping[mask[key]]


FORMS = ('mask is {"image": path}, {"video": path, "in": 0} or {"shape": "rect", '
         '"keys": [{"t": 0, "box": [x, y, w, h], "feather": 20}]}: white shows, black hides')


def validate_clip(clip: dict, kind: str, where: str, issues: list, *,
                  exists=None, media_info: dict | None = None, project: dict | None = None) -> None:
    mask = clip.get("mask")
    if mask is None:
        return
    if kind != "overlay":
        issue(issues, "error", where, "mask applies to overlay clips only")
        return
    where = where + ".mask"
    forms = [k for k in ("image", "video", "shape") if isinstance(mask, dict) and k in mask]
    if len(forms) != 1:
        issue(issues, "error", where, FORMS)
        return
    form = forms[0]
    known = {"image": {"image"}, "video": {"video", "in"}, "shape": {"shape", "keys", "invert"}}[form]
    unknown = set(mask) - known
    if unknown:
        # A warning, not an error: an older composition may hold such keys.
        issue(issues, "warning", where, f"unknown {form} mask keys ignored: {sorted(unknown)} "
              f"(known: {', '.join(sorted(known))})")
    if form in ("image", "video"):
        path = mask[form]
        if not isinstance(path, str) or not path:
            issue(issues, "error", where, FORMS)
        elif exists is not None and not exists(path):
            issue(issues, "error", where, f"mask {form} not found: {path}")
        if form == "video" and "in" in mask and not in_range(mask["in"], 0, 86400):
            issue(issues, "error", where, "in must be ≥ 0 seconds of the mask video")
        return
    if mask["shape"] not in SHAPES:
        issue(issues, "error", where, f"shape must be one of {', '.join(SHAPES)}")
        return
    keys = mask.get("keys")
    if (not isinstance(keys, list) or not 1 <= len(keys) <= MAX_KEYS
            or not all(isinstance(k, dict) for k in keys)):
        issue(issues, "error", where, f"keys needs 1 to {MAX_KEYS} keys: "
              '[{"t": 0, "box": [x, y, w, h], "feather": 20}]')
        return
    last = -1.0
    for i, key in enumerate(keys):
        w = f"{where}.keys[{i}]"
        if set(key) - {"t", "box", "feather"}:
            issue(issues, "error", w, f"unknown key properties {sorted(set(key) - {'t', 'box', 'feather'})}")
            return
        if not in_range(key.get("t"), 0, 86400) or float(key["t"]) <= last:
            issue(issues, "error", w, "each key needs t ≥ 0 seconds, rising (clip-local)")
            return
        last = float(key["t"])
        box = key.get("box")
        if (not isinstance(box, (list, tuple)) or len(box) != 4
                or not all(in_range(v, -16384, 16384) for v in box) or box[2] <= 0 or box[3] <= 0):
            issue(issues, "error", w, "box must be [x, y, width, height] in the overlay's pixels")
            return
        if "feather" in key and not in_range(key["feather"], 0, MAX_FEATHER):
            issue(issues, "error", w, f"feather must be 0–{MAX_FEATHER} pixels")
            return
    if "invert" in mask and not isinstance(mask["invert"], bool):
        issue(issues, "error", where, "invert is true or false")


def _size(clip: dict, media_info: dict) -> tuple[int, int]:
    """The overlay's own frame as it shows: what the shape's pixels count in."""
    mi = media_info.get(clip.get("src") or clip.get("image")) or {}
    w, h = int(mi.get("width") or 0), int(mi.get("height") or 0)
    if not w or not h:
        raise ValueError(f"the size of {clip.get('src') or clip.get('image')} is not known")
    return (h, w) if round(float(mi.get("rotation") or 0)) % 180 else (w, h)


def shape_at(keys: list, t: float) -> tuple[list[float], float]:
    """The box and the feather at clip second ``t``: straight lines between
    keys, held before the first and after the last."""
    pts = [(float(k["t"]), [float(v) for v in k["box"]], float(k.get("feather", 0.0)))
           for k in keys]
    if t <= pts[0][0]:
        return pts[0][1], pts[0][2]
    for (t0, b0, f0), (t1, b1, f1) in zip(pts, pts[1:]):
        if t <= t1:
            a = (t - t0) / (t1 - t0)
            return [p + (q - p) * a for p, q in zip(b0, b1)], f0 + (f1 - f0) * a
    return pts[-1][1], pts[-1][2]


def _shapes(comp: dict):
    for track in comp.get("tracks", []):
        if track.get("kind") == "overlay":
            for clip in track.get("clips", []):
                if isinstance(clip.get("mask"), dict) and "shape" in clip["mask"]:
                    yield clip


def expected_seconds(comp: dict, media_info: dict) -> float:
    """Drawing every shape mask, at ``COST_PER_MP``."""
    import composition as comp_mod

    fps, total = float(comp["project"].get("fps", 30)), 0.0
    for clip in _shapes(comp):
        try:
            w, h = _size(clip, media_info)
            total += comp_mod.clip_duration(clip, media_info) * fps * w * h / 1e6 * COST_PER_MP
        except (ValueError, comp_mod.CompositionError):
            continue
    return total


async def prepare(comp: dict, media_info: dict, *, issues: list, tmp=None, **ctx) -> None:
    """Draw each shape mask to a mask video in ``tmp``."""
    import composition as comp_mod
    from fftools import heavy_run
    from shared import in_thread_until_cancelled

    fps = float(comp["project"].get("fps", 30))
    for n, clip in enumerate(_shapes(comp) if tmp is not None else ()):
        size = _size(clip, media_info)
        frames = comp_mod.frames_for(comp_mod.clip_duration(clip, media_info), fps)
        out = str(tmp / f"mask{n}.mp4")
        async with heavy_run(size[0] * size[1] * CLAIM_BYTES_PER_PIXEL):
            await in_thread_until_cancelled(_draw, clip["mask"], size, frames, fps, out)
        clip["_mask"] = {"src": out}


def _soften(canvas, feather: float):
    """The shape's edge softened by ``feather`` pixels. A wide feather blurs
    a smaller copy and scales it back: the same soft edge, many times
    faster than a blur of that width at full size."""
    import cv2

    shrink = max(1, int(feather // 8))
    if shrink == 1:
        return cv2.GaussianBlur(canvas, (0, 0), sigmaX=feather / 2)
    h, w = canvas.shape
    small = cv2.resize(canvas, (max(1, w // shrink), max(1, h // shrink)), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), sigmaX=feather / 2 / shrink)
    return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)


def _draw(mask: dict, size: tuple[int, int], frames: int, fps: float, out: str, *, stop) -> None:
    """The shape's frames, gray, to a lossless x264 file (FFV1 holds about
    390 MB at 1080p, x264 at qp 0 on one thread about 100). Blocking."""
    import cv2
    import numpy as np

    import fftools
    from fftools import FFmpegError, _f

    w, h = size
    proc = subprocess.Popen(
        [fftools.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo",
         "-pix_fmt", "gray", "-s", f"{w}x{h}", "-r", _f(fps), "-i", "pipe:0",
         "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", "-pix_fmt", "gray",
         "-threads", "1", out],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        canvas = np.zeros((h, w), np.uint8)
        for i in range(frames):
            stop.check()
            (x, y, bw, bh), feather = shape_at(mask["keys"], i / fps)
            canvas[:] = 0
            if mask["shape"] == "rect":
                cv2.rectangle(canvas, (round(x), round(y)), (round(x + bw) - 1, round(y + bh) - 1),
                              255, thickness=-1)
            else:
                cv2.ellipse(canvas, (round(x + bw / 2), round(y + bh / 2)),
                            (max(1, round(bw / 2)), max(1, round(bh / 2))), 0, 0, 360, 255,
                            thickness=-1)
            frame = canvas
            if feather >= 0.5:
                frame = _soften(canvas, feather)
            if mask.get("invert"):
                frame = 255 - frame
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait() != 0:
            raise FFmpegError(f"the shape mask failed to encode: {err[-400:]}", err)
    except BaseException:
        proc.kill()
        proc.wait()
        with contextlib.suppress(OSError):
            os.unlink(out)
        raise
