"""Shot color matching (match_color): make one shot's color sit with
another's — drone vs camera, AI bridge vs real footage.

Method: sample frames from the target and the reference and map each RGB
channel's quantile curve onto the reference's (a smooth monotone transfer
through ~9 quantile pairs), baked as a .cube LUT applied via lut3d.
Quantile curves recover multiplicative casts (white balance, channel
gain) AND tone differences (gamma, lifted blacks) — a Lab mean/std affine
was measured to overshoot badly on saturated content because a tint is
multiplicative in RGB, not additive in Lab. The sparse quantile set keeps
the curve smooth (no histogram-matching posterization). Assumption:
target and reference frames show SIMILAR content — true at bridge
junctions and for same-scene shot matching, which is the use case.

For AI-bridge joins the renderer requests TWO LUTs (bridge start matched
to clip A's endpoint, bridge end to clip B's) and the compiler dissolves
between the two GRADES of the same footage — an invisible grade ramp; the
cuts themselves stay hard cuts.

Frames are sampled through ffmpeg with the file's colour declaration (the
same head tag the render chain carries), so the LUT is built in the RGB it
is applied in. numpy is imported lazily — parse_ref stays import-light for
the validator.
"""

import contextlib
import hashlib
import os
import secrets
import tempfile
from pathlib import Path

MATCH_KEYS = ("ref", "ramp_from", "ramp_to", "strength", "target_time")

_QUANTILES = (0.0, 0.02, 0.1, 0.25, 0.5, 0.75, 0.9, 0.98, 1.0)
_STATS_MAX_WIDTH = 480
# One frame's decode ends within this (the probe has its own 30 s): a stuck
# read never holds a render, and with it the tool's busy answer, for good.
_FRAME_TIMEOUT_S = 60


def parse_ref(ref: str) -> tuple[str, float]:
    """'path@seconds' → (path, seconds). Raises ValueError on bad syntax."""
    if not isinstance(ref, str) or "@" not in ref:
        raise ValueError(
            f"match reference must be 'path@seconds' (got {ref!r})")
    path, _, t = ref.rpartition("@")
    try:
        time = float(t)
    except ValueError:
        raise ValueError(f"match reference time must be a number (got {t!r})")
    if not path or time < 0:
        raise ValueError(f"match reference must be 'path@seconds' (got {ref!r})")
    return path, time


async def _frame_size(path: str) -> tuple[int, int, str]:
    from fftools import FFmpegError, probe, video_stream

    try:
        vs = video_stream(await probe(path)) or {}
        return int(vs["width"]), int(vs["height"]), str(vs.get("pix_fmt") or "")
    except (FFmpegError, KeyError, TypeError, ValueError):
        raise ValueError(f"could not read the frame size of '{path}'") from None


# Exact frames evenly spread over one stretch this long or shorter are read
# in one decode pass, not one seek each: every seek decodes from the same
# key frame again, 26 s for five frames of a 6 s 4K VP9 clip.
SWEEP_MAX_S = 30.0

# One read's memory: a single-thread decoder holds about eight frames of
# its source, beside ffmpeg itself (measured: 44 to 56 MB at 1080p 8-bit,
# 96 MB at 4K VP9, 225 MB at 4K 10-bit HEVC).
_READ_BASE_BYTES = 40e6
_READ_FRAMES = 8


def read_claim(width: int, height: int, pix_fmt: str) -> float:
    """The bytes one frame read of a source claims (``fftools.search_run``)."""
    deep = any(d in pix_fmt for d in ("10", "12", "16"))
    planes = 3.0 if ("444" in pix_fmt or pix_fmt.startswith(("rgb", "bgr", "gbr"))) else (
        2.0 if "422" in pix_fmt else 1.5)
    return _READ_BASE_BYTES + _READ_FRAMES * width * height * planes * (2 if deep else 1)


async def key_times(path: str, spans) -> list[float]:
    """The key frames of ``path``'s video inside ``spans``, from its packets
    (no frame is decoded)."""
    from fftools import FFmpegError, _ffprobe

    intervals = ",".join(f"{max(0.0, a):.3f}%{b:.3f}" for a, b in spans)
    try:
        info = await _ffprobe(path, "-select_streams", "v:0", "-read_intervals", intervals,
                              "-show_entries", "packet=pts_time,flags")
    except FFmpegError:
        return []
    keys = set()
    for packet in info.get("packets") or []:
        try:
            t = float(packet["pts_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if "K" in str(packet.get("flags", "")) and any(a <= t <= b for a, b in spans):
            keys.add(round(t, 3))
    return sorted(keys)


async def _grab_frames(path: str, times: list[float], head: str = "", pre=(), *, keys: bool = False):
    """Sample BGR frames at the given seconds through ffmpeg (downscaled
    for stats), decoded in the RGB the LUT is later applied in: `head` is
    the chain's setparams declaration for the fields the file leaves
    untagged. (cv2's decoder honours tags but reads an untagged HD file
    with the 601 matrix — measured — which is not what lut3d sees after
    the head tag.) Each decode is a run the call's cancel kills, on one
    decoder thread: it claims no memory, and a 4K 10-bit frame's decoder
    holds about three frames per thread. ``pre`` are the chain's filters
    between the canvas fit and the sampled step (an HDR conversion, the
    clip's own correction), run after the downscale as the chain runs them
    after its fit. With ``keys`` each time is a key frame, decoded alone
    (seconds faster on a long-GOP 4K source than an exact seek). The reads
    hold the room for work that takes no claim (``fftools.search_run``),
    one source at a time. Returns at least one frame or raises
    ValueError."""
    import numpy as np

    from fftools import FFmpegError, run_ffmpeg, search_run

    w, h, pix = await _frame_size(path)
    ow = min(_STATS_MAX_WIDTH, w)
    oh = max(2, int(round(h * ow / w / 2)) * 2)
    vf = ",".join(f for f in (head, f"scale={ow}:{oh}:flags=area", *pre, "format=bgr24") if f)
    seek = ["-skip_frame", "nokey", "-noaccurate_seek"] if keys else []
    frames = []
    size = ow * oh * 3
    async with search_run(read_claim(w, h, pix)):
        step = (times[-1] - times[0]) / (len(times) - 1) if len(times) > 1 else 0.0
        if not keys and step > 0 and times[-1] - times[0] <= SWEEP_MAX_S and all(
                abs(b - a - step) < 0.01 for a, b in zip(times, times[1:])):
            # One pass from the first time, a frame every ``step``.
            pick = f"select='isnan(prev_selected_t)+gte(t-prev_selected_t\\,{step - 0.01:.3f})'"
            try:
                buf, _ = await run_ffmpeg(
                    ["-loglevel", "error", "-nostdin", "-threads", "1", "-ss", f"{max(0.0, times[0]):.3f}",
                     "-i", path, "-t", f"{times[-1] - times[0] + 0.5:.3f}",
                     "-vf", f"{pick},{vf}", "-fps_mode", "passthrough", "-frames:v", str(len(times)),
                     "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                    timeout=_FRAME_TIMEOUT_S * len(times), heavy=False, capture_stdout=True)
            except FFmpegError:
                buf = b""
            frames = [np.frombuffer(buf[i * size:(i + 1) * size], np.uint8).reshape(oh, ow, 3).copy()
                      for i in range(len(buf) // size)]
            if frames:
                return frames
        for t in times:
            try:
                buf, _ = await run_ffmpeg(
                    ["-loglevel", "error", "-nostdin", "-threads", "1", *seek, "-ss", f"{max(0.0, t):.3f}",
                     "-i", path,
                     "-vf", vf, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                    timeout=_FRAME_TIMEOUT_S, heavy=False, capture_stdout=True)
            except FFmpegError:
                continue   # a frame that never decodes reads like an unreadable one
            if len(buf) != size:
                continue   # past the end / unreadable — like a failed cv2 read
            frames.append(np.frombuffer(buf, np.uint8).reshape(oh, ow, 3).copy())
    if not frames:
        raise ValueError(f"could not read frames from '{path}' at {times}")
    return frames


def _rgb_quantiles(frames):
    """(len(_QUANTILES), 3) per-channel RGB quantiles in [0,1] over all
    pixels of all frames."""
    import numpy as np

    px = np.concatenate(
        [f.reshape(-1, 3)[:, ::-1].astype(np.float64) for f in frames],
        axis=0) / 255.0
    return np.quantile(px, _QUANTILES, axis=0)


def _build_lut(tgt_q, ref_q, strength: float, size: int):
    """(size³, 3) RGB float grid in [0,1], red axis fastest (.cube order).
    Separable: each channel gets the monotone quantile-pair curve."""
    import numpy as np

    axis = np.linspace(0.0, 1.0, size)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    grid = np.stack([r.ravel(), g.ravel(), b.ravel()], axis=-1)

    matched = np.empty_like(grid)
    # Tiny strictly-increasing nudge: np.interp needs increasing xp, and a
    # near-flat frame collapses several quantiles onto one value.
    eps = np.linspace(0.0, 1e-6, len(_QUANTILES))
    for c in range(3):
        matched[:, c] = np.interp(
            grid[:, c], tgt_q[:, c] + eps, np.clip(ref_q[:, c], 0.0, 1.0))
    s = min(max(float(strength), 0.0), 1.0)
    return grid * (1.0 - s) + matched * s


def write_cube(lut, size: int, path: str) -> None:
    lines = [
        "# Generated by OtoDock video-tools match_color",
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    lines.extend(f"{p[0]:.6f} {p[1]:.6f} {p[2]:.6f}" for p in lut)
    with open(path, "w", encoding="ascii") as fh:
        fh.write("\n".join(lines) + "\n")


async def generate_match_lut(target_path: str, target_times: list[float],
                             ref_path: str, ref_times: list[float],
                             out_path: str, strength: float = 1.0,
                             size: int = 33, *, target_head: str = "",
                             ref_head: str = "", target_pre=(), ref_pre=()) -> None:
    """Sample both sides, build the target→reference LUT, write .cube.
    `target_head` / `ref_head` are the two files' colour declarations
    (color.head_tags → tag_filter) so the samples are read in the RGB the
    LUT is applied in; `target_pre` / `ref_pre` each side's own correction,
    so a corrected shot is matched to the corrected reference. The decodes
    are runs a cancel kills; the numpy work runs in a thread."""
    import asyncio

    tgt = await asyncio.to_thread(_rgb_quantiles, await _grab_frames(target_path, target_times, target_head,
                                                                      target_pre))
    ref = await asyncio.to_thread(_rgb_quantiles, await _grab_frames(ref_path, ref_times, ref_head, ref_pre))
    await asyncio.to_thread(lambda: write_cube(_build_lut(tgt, ref, strength, size), size, out_path))


# ---------------------------------------------------------------------------
# A clip's own correction
# ---------------------------------------------------------------------------
#
# Measured on frames spread over the clip, read as the chain reads them, and
# baked by color.bake_cube into a .cube the chain applies before any match
# or look. Each step is capped so a scene keeps its intent:
#  - White balance from the least colourful tenth of the mid-bright pixels,
#    only when that tenth is nearly neutral (a grey, a white wall): a scene
#    with nothing neutral in it (a sunset, a stage, a sky over grass) keeps
#    its colours. A small cast is mostly corrected, a warm one less than a
#    green, magenta or blue one. No colour of the frame, a saturated one
#    included, moves more than ``WB_COLOUR_SHIFT``. The gains fade near white,
#    so a blown light stays white.
#  - Exposure moves half way toward a sensible middle, only where the frame
#    has room: a frame whose lights already reach white is not lifted (a
#    night stays dark), a low-key frame at most ``LOW_KEY_EV``.
#  - Black and white points move part of the way, by capped amounts, with a
#    soft toe and shoulder (color._soft_levels).
# A frame already right gives the identity: nothing to correct, nothing done.
# So does a made picture (a screen recording, light or dark, a slide, a
# graphic): whole areas of it are flat to the level and the same from frame
# to frame, which a camera's never are, and its colours are meant as they
# are. A camera's crushed blacks are flat too, so the black clip is left out.
#
# A source is measured once over every stretch of it the composition uses
# (renderer._mark_correction), on its key frames when enough of them fall
# inside those stretches: one exact seek each would decode up to a whole
# group of pictures, 14 s for five frames of a 4K HEVC take.

CORRECT_SAMPLES = 5
# Raised when the measure changes, so no cached correction outlives it.
CORRECT_VERSION = "2"
WB_CAST_FREE = 0.006          # under this the frame is neutral already
# The least colourful tenth is a neutral reference only under this chroma
# (fully under the first, not at all over the second).
WB_NEUTRAL = (0.03, 0.05)
# The most any of the frame's own colours moves (Oklab chroma, about a 600 K
# move of a grey at daylight). Behind the neutral reference's gate it seldom
# binds; it holds whatever the gate lets through.
WB_COLOUR_SHIFT = 0.03
EV_MAX_UP, EV_MAX_DOWN, LOW_KEY_EV = 0.6, 0.5, 0.25
MID_TARGET = 0.42             # display luminance of a well-placed middle
BLACK_MAX, WHITE_GAIN_MAX = 0.06, 1.12
# A made picture: this share of its 8 by 8 blocks is flat to under
# FLAT_LEVELS of 255 in every channel, the same to STILL_LEVELS in every
# sampled frame, and above the black clip BLACK_CLIP (camera frames measured
# at 0 to 10 %, light and dark UIs at 60 % and more).
FLAT_SHARE, FLAT_LEVELS, STILL_LEVELS, BLACK_CLIP = 0.3, 0.6, 0.5, 4.0


def made_share(frames) -> float:
    """The share of the frames' 8 by 8 blocks that are flat in every frame,
    the same in every frame and above the black clip."""
    import numpy as np

    h = min(f.shape[0] for f in frames) // 8 * 8
    w = min(f.shape[1] for f in frames) // 8 * 8
    if not h or not w:
        return 0.0
    stack = np.stack([f[:h, :w].astype(np.float64).reshape(h // 8, 8, w // 8, 8, 3) for f in frames])
    flat = (stack.std(axis=(2, 4)).max(axis=-1) < FLAT_LEVELS).all(axis=0)
    means = stack.mean(axis=(2, 4))
    same = (means.max(axis=0) - means.min(axis=0)).max(axis=-1) < STILL_LEVELS
    lit = means.mean(axis=(0, -1)) > BLACK_CLIP
    return float((flat & same & lit).mean())


def _merged(spans) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted([float(a), float(b)] for a, b in spans):
        if out and a <= out[-1][1] + 1e-6:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def correction_times_over(spans) -> list[float]:
    """``CORRECT_SAMPLES`` times spread over the stretches ``spans`` cover
    together, by their length, off their very ends."""
    merged = [[a, max(a, b - 0.05)] for a, b in _merged(spans)]
    total = sum(b - a for a, b in merged)
    if total <= 0:
        return [round(merged[0][0], 3)] if merged else [0.0]
    times = []
    for i in range(CORRECT_SAMPLES):
        at = total * (i + 0.5) / CORRECT_SAMPLES
        for a, b in merged:
            if at <= b - a:
                times.append(round(a + at, 3))
                break
            at -= b - a
    return times


def key_samples(keys: list[float]) -> list[float] | None:
    """``CORRECT_SAMPLES`` key frames spread over those found, or None when
    fewer than three fall inside the stretches: then exact seeks."""
    if len(keys) < 3:
        return None
    if len(keys) <= CORRECT_SAMPLES:
        return list(keys)
    return [keys[round(i * (len(keys) - 1) / (CORRECT_SAMPLES - 1))] for i in range(CORRECT_SAMPLES)]


def correction_times(cin: float, cout: float) -> list[float]:
    """``CORRECT_SAMPLES`` times spread over [cin, cout], off its very ends."""
    hi = max(cin, cout - 0.05)
    n = CORRECT_SAMPLES
    return [round(cin + (hi - cin) * (i + 0.5) / n, 3) for i in range(n)]


def _cast_fraction(chroma: float, hue_deg: float) -> float:
    """How much of a measured cast to take out: most of a small one, little
    of a strong one, less of a warm one."""
    if chroma < WB_CAST_FREE:
        return 0.0
    if chroma <= 0.05:
        frac = 0.6
    elif chroma <= 0.1:
        frac = 0.6 - 0.45 * (chroma - 0.05) / 0.05
    else:
        frac = 0.15
    if 25.0 <= hue_deg <= 110.0:       # orange to yellow: tungsten, sunsets
        frac *= 0.6
    elif 200.0 <= hue_deg <= 290.0:    # blue: shade, a cold screen
        frac *= 0.8
    return frac


def _capped_gains(full, frac: float, mean, lin, lab, weights):
    """``full ** frac``, its luminance kept, then the power taken down until
    no more than one in a hundred of the frame's own colours moves over
    ``WB_COLOUR_SHIFT``: gains in linear light move a saturated colour
    about three times as far as the grey they were measured on."""
    import numpy as np

    import color as color_mod

    pick = lin[:: max(1, len(lin) // 40000)]
    ab = lab[:: max(1, len(lin) // 40000), 1:]

    def gains_at(power):
        g = full ** power
        return g / float((mean * g) @ weights / (mean @ weights))

    def moved(power):
        after = color_mod.to_oklab(pick * gains_at(power))[:, 1:]
        return float(np.quantile(np.hypot(*(after - ab).T), 0.99))

    lo, hi = 0.0, frac
    if moved(hi) > WB_COLOUR_SHIFT:
        for _ in range(16):
            mid = (lo + hi) / 2.0
            lo, hi = (mid, hi) if moved(mid) <= WB_COLOUR_SHIFT else (lo, mid)
        frac = lo
    return gains_at(frac)


def correction_recipe(frames) -> dict:
    """The correction of frames (BGR uint8 arrays, as ``_grab_frames``
    reads them) as a color.bake_cube recipe. An empty dict when the frames
    need nothing."""
    import numpy as np

    import color as color_mod

    if made_share(frames) >= FLAT_SHARE:
        return {}
    px = np.concatenate([f.reshape(-1, 3)[:, ::-1] for f in frames], axis=0).astype(np.float64) / 255.0
    lin = px ** color_mod.DISPLAY_GAMMA
    weights = np.array([0.2126, 0.7152, 0.0722])
    lum = lin @ weights
    lab = color_mod.to_oklab(lin)
    recipe: dict = {}

    gains = np.ones(3)
    mid = (lab[:, 0] > 0.3) & (lab[:, 0] < 0.92) & (px.max(axis=1) < 0.98)
    if mid.sum() >= 0.02 * len(px):
        chroma = np.hypot(lab[mid, 1], lab[mid, 2])
        calm = chroma <= np.quantile(chroma, 0.1)
        mean = lin[mid][calm].mean(axis=0)
        cast = color_mod.to_oklab(mean[None, :])[0]
        size = float(np.hypot(cast[1], cast[2]))
        hue = float(np.degrees(np.arctan2(cast[2], cast[1])) % 360.0)
        calm_chroma = float(np.median(chroma[calm]))
        frac = _cast_fraction(size, hue) * (1.0 - float(color_mod._smooth(*WB_NEUTRAL, calm_chroma)))
        if frac > 0:
            full = float(mean @ weights) / np.maximum(mean, 1e-6)
            gains = _capped_gains(full, frac, mean, lin, lab, weights)
    display = lum ** (1.0 / color_mod.DISPLAY_GAMMA)
    lo, med, lit, hi = (float(v) for v in np.quantile(display, [0.005, 0.5, 0.9, 0.995]))
    pinned = float(np.mean(px.min(axis=1) >= 0.985))

    ev = 0.0
    if med < 0.3 and hi < 1.0:
        ev = 0.5 * color_mod.DISPLAY_GAMMA * np.log2(MID_TARGET / max(med, 1e-3))
        ev = min(ev, EV_MAX_UP, color_mod.DISPLAY_GAMMA * np.log2(1.0 / max(hi, 1e-3)))
        if med < 0.12 or lit > 0.55:
            # Dark on purpose: a night, or a lit subject on a dark ground.
            ev = min(ev, LOW_KEY_EV)
    elif med > 0.62 and lo > 0.06 and hi >= 0.98 and pinned < 0.02:
        # Washed out AND reaching white: over. A bright frame with room
        # left at the top is a high-key one and stays; one with whole areas
        # blown would only turn them grey.
        ev = max(-EV_MAX_DOWN, 0.5 * color_mod.DISPLAY_GAMMA * np.log2(0.5 / med))
    ev = max(0.0, ev) if med < 0.3 else ev
    lift = 2.0 ** (ev / color_mod.DISPLAY_GAMMA)
    lo2, hi2 = lo * lift, hi * lift

    black = 0.0
    if lo2 > 0.035:
        black = min(BLACK_MAX, 0.6 * (lo2 - 0.01))
    white = 1.0
    if hi2 < 0.93 and ev >= 0.0:
        aim = hi2 + 0.6 * (0.96 - hi2)
        gain = min((aim - black) / max(hi2 - black, 1e-3),
                   1.06 if med < 0.15 else WHITE_GAIN_MAX)
        white = black + (1.0 - black) / gain
    if not np.allclose(gains, 1.0, atol=1e-3):
        recipe["gains"] = tuple(round(float(g), 5) for g in gains)
    if abs(ev) >= 0.02:
        recipe["exposure"] = round(float(ev), 4)
    if black > 0.0 or white < 1.0:
        recipe["levels"] = {"black": round(float(black), 4), "white": round(float(white), 4)}
    if recipe and "levels" not in recipe:
        recipe["levels"] = {"black": 0.0, "white": 1.0}
    return recipe


def sample_window(t: float, lo: float, hi: float) -> list[float]:
    """Three sample times around t clamped to [lo, hi] — a small window
    beats a single frame (motion blur, flicker)."""
    return [max(lo, t - 0.15), min(max(lo, t), hi), min(hi, t + 0.15)]


# The LUTs one sampling made, kept in the tool's own temp folder: a preview
# and then a final, or frames and a render, sample the same frames once.
CACHE_DIR = Path(tempfile.gettempdir()) / "vt-match"
CACHE_MAX_FILES = 128


def _file_ids(*paths: str) -> str:
    """The files themselves (device, inode, size and times, read with no
    link followed) and the session's agent. Blocking: a thread runs it."""
    from shared import _agent_var, read_identity

    try:
        files = [read_identity(p) for p in paths]
    except FileNotFoundError as exc:
        raise ValueError(f"file not found: {exc.filename}") from None
    ids = ":".join(f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
                   for st in files)
    return f"{_agent_var.get()}:{ids}"


def _atom_ids(pre) -> list[str]:
    """A chain's filters as the cache knows them: a cube by its content, as
    a render's copy of it lives in that render's own folder."""
    out = []
    for atom in pre:
        if atom.startswith("lut3d=file='") and atom.endswith("'"):
            try:
                atom = "lut3d:" + hashlib.sha256(Path(atom[12:-1]).read_bytes()).hexdigest()[:24]
            except OSError:
                pass
        out.append(atom)
    return out


def _cache_key(target_path: str, target_times: list[float], ref_path: str,
               ref_times: list[float], strength: float, target_head: str, ref_head: str,
               target_pre=(), ref_pre=()) -> str:
    """Both files themselves, the session's agent, and the sampling.
    Blocking: a thread runs it."""
    raw = (f"{_file_ids(target_path, ref_path)}:{target_times}:{ref_times}:{strength:.4f}"
           f":{target_head}:{ref_head}:{_atom_ids(target_pre)}:{_atom_ids(ref_pre)}")
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _prune_cache() -> None:
    """Keep the newest ``CACHE_MAX_FILES`` LUTs, matches and corrections
    together."""
    try:
        files = sorted([*CACHE_DIR.glob("match-*.cube"), *CACHE_DIR.glob("correct-*")],
                       key=lambda p: p.stat().st_mtime)
        for victim in files[:-CACHE_MAX_FILES]:
            victim.unlink()
    except OSError:
        pass


async def match_lut(target_path: str, target_times: list[float], ref_path: str,
                    ref_times: list[float], strength: float = 1.0, *, target_head: str = "",
                    ref_head: str = "", target_pre=(), ref_pre=()) -> str:
    """The path of the target→reference LUT in the tool's own cache, made by
    ``generate_match_lut`` the first time this sampling is asked for. Two
    calls that miss on one key write temps of their own, and the rename
    makes the last one win."""
    import asyncio

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = await asyncio.to_thread(_cache_key, target_path, target_times, ref_path, ref_times,
                                  strength, target_head, ref_head, target_pre, ref_pre)
    out = CACHE_DIR / f"match-{key}.cube"
    if out.exists():
        os.utime(out)
        return str(out)
    tmp = CACHE_DIR / f".match-{key}.{secrets.token_hex(8)}.cube"
    try:
        await generate_match_lut(target_path, target_times, ref_path, ref_times, str(tmp), strength,
                                 target_head=target_head, ref_head=ref_head,
                                 target_pre=target_pre, ref_pre=ref_pre)
        os.replace(tmp, out)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    _prune_cache()
    return str(out)


def _write_correction(recipe: dict, amount: float, out: Path) -> None:
    """The correction's .cube at ``out``, mixed with the identity for an
    amount under 1 (color.blend_cube). Blocking: a thread runs it."""
    import color as color_mod

    out.write_text(color_mod.bake_cube(recipe), encoding="ascii")
    if amount < 1.0:
        color_mod.blend_cube(str(out), str(out), amount)


async def correction_lut(path: str, times: list[float], *, head: str = "", pre=(),
                         amount: float = 1.0, keys: bool = False) -> str | None:
    """The path of a clip's own correction in the tool's cache, measured the
    first time this sampling is asked for; None when its frames need
    nothing, so the chain gets no step at all. ``pre`` are the chain's
    filters before the correction (an HDR conversion), so it is measured on
    the picture it is applied to."""
    import asyncio

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ids = await asyncio.to_thread(_file_ids, path)
    raw = f"{ids}:{times}:{keys}:{head}:{list(pre)}:{amount:.4f}:v{CORRECT_VERSION}"
    key = hashlib.sha256(raw.encode()).hexdigest()[:24]
    out, nothing = CACHE_DIR / f"correct-{key}.cube", CACHE_DIR / f"correct-{key}.none"
    for found in (out, nothing):
        if found.exists():
            os.utime(found)
            return str(out) if found is out else None
    recipe = await asyncio.to_thread(correction_recipe, await _grab_frames(path, times, head, pre, keys=keys))
    if not recipe or amount <= 0.0:
        nothing.touch()
        _prune_cache()
        return None
    tmp = CACHE_DIR / f".correct-{key}.{secrets.token_hex(8)}.cube"
    try:
        await asyncio.to_thread(_write_correction, recipe, amount, tmp)
        os.replace(tmp, out)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    _prune_cache()
    return str(out)

