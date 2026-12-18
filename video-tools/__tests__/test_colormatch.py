"""Unit tests for colormatch.py — ref parsing, LUT math on synthetic
frames, cube output. The end-to-end cut-matching A/B lives in
test_render_smoke.py."""

from pathlib import Path

import numpy as np
import pytest

import colormatch


def test_parse_ref():
    assert colormatch.parse_ref("workspace/a.mp4@11.8") == ("workspace/a.mp4", 11.8)
    assert colormatch.parse_ref("dir@2/b.mp4@0") == ("dir@2/b.mp4", 0.0)
    for bad in ("a.mp4", "a.mp4@x", "@1.0", "a.mp4@-2", 3):
        with pytest.raises(ValueError):
            colormatch.parse_ref(bad)


def _flat_frames(bgr, n=2, noise=6):
    """Synthetic frames around a BGR color with a little spread (flat
    frames have ~zero std — the scale clamp path)."""
    rng = np.random.default_rng(7)
    base = np.array(bgr, dtype=np.int16)
    return [np.clip(base + rng.integers(-noise, noise, (60, 80, 3)),
                    0, 255).astype(np.uint8) for _ in range(n)]


def _lut_lookup(lut, size, rgb):
    """Nearest-index lookup of an (size³, 3) red-fastest LUT grid."""
    idx = [int(round(c * (size - 1))) for c in rgb]   # r, g, b
    flat = idx[2] * size * size + idx[1] * size + idx[0]
    return lut[flat]


def test_match_moves_target_color_toward_reference():
    size = 33
    cold = _flat_frames((140, 90, 60))    # BGR: blue-ish
    warm = _flat_frames((60, 100, 170))   # BGR: warm orange
    tgt = colormatch._rgb_quantiles(cold)
    ref = colormatch._rgb_quantiles(warm)
    lut = colormatch._build_lut(tgt, ref, 1.0, size)

    mapped = _lut_lookup(lut, size, (60 / 255, 90 / 255, 140 / 255))  # RGB
    want = np.array([170, 100, 60]) / 255.0                            # RGB
    before = np.linalg.norm(np.array([60, 90, 140]) / 255.0 - want)
    after = np.linalg.norm(mapped - want)
    assert after < before * 0.2, (before, after, mapped)


def test_gamma_difference_is_recovered():
    """Quantile curves capture tone differences an affine cannot: a
    gamma-darkened copy must map back onto the original."""
    rng = np.random.default_rng(3)
    base = rng.integers(20, 235, (80, 100, 3)).astype(np.uint8)
    dark = (255.0 * (base / 255.0) ** 1.8).astype(np.uint8)
    tgt = colormatch._rgb_quantiles([dark])
    ref = colormatch._rgb_quantiles([base])
    size = 33
    lut = colormatch._build_lut(tgt, ref, 1.0, size)
    for v in (0.2, 0.5, 0.8):
        mapped = _lut_lookup(lut, size, (v ** 1.8,) * 3)
        assert abs(float(mapped[0]) - v) < 0.06, (v, mapped)


def test_strength_zero_is_identity_and_half_is_between():
    size = 17
    a = colormatch._rgb_quantiles(_flat_frames((200, 60, 40)))
    b = colormatch._rgb_quantiles(_flat_frames((40, 60, 200)))
    ident = colormatch._build_lut(a, b, 0.0, size)
    axis = np.linspace(0, 1, size)
    bb, gg, rr = np.meshgrid(axis, axis, axis, indexing="ij")
    grid = np.stack([rr.ravel(), gg.ravel(), bb.ravel()], axis=-1)
    assert np.allclose(ident, grid, atol=1e-9)

    full = colormatch._build_lut(a, b, 1.0, size)
    half = colormatch._build_lut(a, b, 0.5, size)
    assert np.allclose(half, (grid + full) / 2, atol=1e-9)


def test_write_cube_format(tmp_path):
    size = 5
    lut = np.tile(np.linspace(0, 1, size * size * size)[:, None], (1, 3))
    path = tmp_path / "m.cube"
    colormatch.write_cube(lut, size, str(path))
    lines = path.read_text().splitlines()
    assert f"LUT_3D_SIZE {size}" in lines[1]
    assert len([ln for ln in lines if ln and not ln.startswith(("#", "LUT", "DOMAIN"))]) == size ** 3


def test_sample_window_clamps():
    assert colormatch.sample_window(1.0, 0.0, 5.0) == [0.85, 1.0, 1.15]
    assert colormatch.sample_window(0.05, 0.0, 5.0) == [0.0, 0.05, 0.2]
    assert colormatch.sample_window(4.99, 0.0, 5.0) == [4.84, 4.99, 5.0]


def test_a_samplings_lut_is_made_once_and_kept_across_calls(tmp_path, monkeypatch):
    """A preview and then a final sample the same frames once; a changed
    source is sampled again."""
    import asyncio
    import os

    import colormatch
    target, ref = tmp_path / "t.mp4", tmp_path / "r.mp4"
    target.write_bytes(b"t")
    ref.write_bytes(b"r")
    made = []

    async def generate(t, tt, r, rt, out, strength=1.0, size=33, **kw):
        made.append(out)
        Path(out).write_text("LUT_3D_SIZE 2\n")
    monkeypatch.setattr(colormatch, "generate_match_lut", generate)
    monkeypatch.setattr(colormatch, "CACHE_DIR", tmp_path / "cache")

    def lut():
        return asyncio.run(colormatch.match_lut(str(target), [1.0], str(ref), [2.0], 0.8))
    first, second = lut(), lut()
    assert first == second and len(made) == 1 and Path(first).read_text() == "LUT_3D_SIZE 2\n"
    assert not list((tmp_path / "cache").glob(".match-*"))
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert lut() != first and len(made) == 2


def test_two_agents_never_share_a_match(tmp_path):
    """The match cache is shared by every agent of the install: its key holds
    the agent, so one agent's LUT never answers another's sampling."""
    import contextvars

    from shared import _agent_var
    target, ref = tmp_path / "t.mp4", tmp_path / "r.mp4"
    target.write_bytes(b"t")
    ref.write_bytes(b"r")

    def key(agent):
        def run():
            _agent_var.set(agent)
            return colormatch._cache_key(str(target), [1.0], str(ref), [2.0], 1.0, "", "")
        return contextvars.copy_context().run(run)
    assert key("alpha") == key("alpha") != key("beta")


# ---------------------------------------------------------------------------
# A clip's own correction
# ---------------------------------------------------------------------------

import color  # noqa: E402

_GREYS = (40, 90, 140, 190, 225)
_COLOURS = ((200, 60, 50), (60, 150, 70), (60, 90, 200), (220, 190, 60), (210, 160, 130))


def _chart(gains=(1.0, 1.0, 1.0), scale=1.0, noise=2.0, seed=1):
    """A camera's picture of a chart, BGR as ``_grab_frames`` reads it:
    grey and colour patches under a light of ``gains`` (linear RGB), the
    whole frame at ``scale`` of its light, with sensor noise."""
    rng = np.random.default_rng(seed)
    rgb = np.zeros((160, 240, 3))
    patches = [(g, g, g) for g in _GREYS] + list(_COLOURS)
    for i, p in enumerate(patches):
        y, x = (i // 5) * 80, (i % 5) * 48
        rgb[y:y + 80, x:x + 48] = p
    lin = (rgb / 255.0) ** color.DISPLAY_GAMMA * np.asarray(gains) * scale
    out = np.clip(lin, 0, 1) ** (1 / color.DISPLAY_GAMMA) * 255 + rng.normal(0, noise, rgb.shape)
    return np.clip(np.round(out), 0, 255).astype(np.uint8)[:, :, ::-1]


def _grey_chroma(frame, recipe):
    """The mean Oklab chroma of the chart's grey patches after ``recipe``."""
    rgb = frame[:80, :, ::-1].reshape(-1, 3) / 255.0
    lab = color.to_oklab(color._apply_recipe(rgb, recipe) ** color.DISPLAY_GAMMA)
    return float(np.hypot(lab[:, 1].mean(), lab[:, 2].mean()))


def test_a_neutral_grey_stays_neutral():
    """A chart already balanced: the correction moves no colour, and its
    greys come out grey."""
    frame = _chart()
    recipe = colormatch.correction_recipe([frame])
    assert "gains" not in recipe
    assert _grey_chroma(frame, recipe) < 0.004


def test_a_cast_is_taken_out_part_of_the_way_never_to_grey():
    """A cool light: the greys come out much closer to grey, and still a
    little cool, so a scene keeps its light."""
    frame = _chart(gains=(0.9, 1.0, 1.15))
    before = _grey_chroma(frame, {})
    after = _grey_chroma(frame, colormatch.correction_recipe([frame]))
    assert 0.2 * before < after < 0.7 * before, (before, after)


def test_a_warm_light_is_kept_more_than_a_cold_one():
    """Tungsten and sunsets are warm on purpose: a warm cast moves less
    than a cool one of the same size."""
    def taken(gains):
        frame = _chart(gains=gains)
        return 1 - _grey_chroma(frame, colormatch.correction_recipe([frame])) / _grey_chroma(frame, {})
    assert taken((1.15, 1.0, 0.87)) < taken((0.87, 1.0, 1.15)) - 0.05


def test_stage_light_is_kept():
    """A stage under red and magenta light, nothing grey in it: the cast is
    the light, and the white balance leaves it."""
    assert "gains" not in colormatch.correction_recipe([_chart(gains=(1.6, 0.55, 1.1))])


def test_a_night_with_lights_stays_dark():
    """A dark street with lamps that reach white: nothing is lifted. Lamps
    just under white leave a little room, and the lift stops where they
    would reach it."""
    frame = _chart(scale=0.02)
    frame[10:30, 10:60] = 255                     # the lamps
    assert colormatch.correction_recipe([frame]).get("exposure", 0.0) == 0.0
    frame[10:30, 10:60] = 245
    lift = colormatch.correction_recipe([frame]).get("exposure", 0.0)
    assert 0.0 < lift <= color.DISPLAY_GAMMA * np.log2(255 / 245) + 1e-3


def test_an_under_exposed_frame_is_lifted_within_its_caps():
    """A dark frame with room at the top is lifted, at most EV_MAX_UP; a lit
    subject on a dark ground (low-key on purpose) at most LOW_KEY_EV."""
    flat = colormatch.correction_recipe([_chart(scale=0.12)])
    assert 0.1 < flat["exposure"] <= colormatch.EV_MAX_UP
    portrait = _chart(scale=0.1)
    portrait[:, 168:240] = _chart(scale=0.8)[:, 168:240]   # a lit face on a dark ground
    low_key = colormatch.correction_recipe([portrait])
    assert low_key.get("exposure", 0.0) <= colormatch.LOW_KEY_EV


def test_milky_blacks_come_down_part_of_the_way():
    """Lifted blacks (a hazy lens, a flat profile) are pulled down by a
    capped amount, never crushed."""
    frame = np.clip(_chart().astype(int) * 0.85 + 30, 0, 255).astype(np.uint8)
    levels = colormatch.correction_recipe([frame])["levels"]
    assert 0.0 < levels["black"] <= colormatch.BLACK_MAX


def _ui():
    """A screen recording's frame: a mostly white UI with a strong brand bar
    (orange, BGR) and lines of grey text."""
    ui = np.full((270, 480, 3), 255, np.uint8)
    ui[0:40] = (30, 90, 235)
    for y in range(70, 250, 14):
        ui[y:y + 6, 20:20 + 120 + (y * 7) % 280] = (60, 60, 60)
    ui[60:250, 440:470] = (245, 245, 245)
    return ui


def test_a_screen_recording_comes_out_unchanged():
    """Whole areas of it are flat to the level, so the measure takes it for a
    made picture and leaves it as it is (no step in the chain at all)."""
    ui = _ui()
    assert colormatch.made_share([ui, ui]) > colormatch.FLAT_SHARE
    assert colormatch.correction_recipe([ui, ui]) == {}


def _editor(bg, fg, accent, seed):
    """A code editor's frame in a dark or light theme, BGR: a sidebar, a
    title bar and lines of text that move from frame to frame."""
    from PIL import Image, ImageDraw
    rng = np.random.default_rng(seed)
    img = Image.new("RGB", (640, 360), bg)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 120, 360], fill=tuple(max(0, c - 8) for c in bg))
    d.rectangle([0, 0, 640, 24], fill=tuple(min(255, c + 10) for c in bg))
    y = 40
    while y < 350:
        n = int(rng.integers(10, 40))
        d.text((140 + int(rng.integers(0, 40)), y), "x" * n, fill=fg if rng.random() < 0.6 else accent)
        y += 14
    return np.asarray(img)[:, :, ::-1].copy()


@pytest.mark.parametrize("theme", [((30, 30, 30), (212, 212, 212), (86, 156, 214)),
                                   ((13, 17, 23), (201, 209, 217), (121, 192, 255)),
                                   ((17, 24, 39), (229, 231, 235), (96, 165, 250)),
                                   ((255, 255, 255), (36, 41, 47), (9, 105, 218))])
def test_a_dark_or_light_screen_recording_is_left_alone(theme):
    """Three dark editor themes and a light one, the text moving between
    the five frames: the flat, unchanging background marks a made picture
    at any level above the black clip."""
    frames = [_editor(*theme, seed=i) for i in range(5)]
    assert colormatch.made_share(frames) > colormatch.FLAT_SHARE
    assert colormatch.correction_recipe(frames) == {}


def _night(seed):
    """A night street from a camera, BGR: crushed blacks, a dark noisy
    ground, lights, each frame with its own sensor noise."""
    rng = np.random.default_rng(seed)
    frame = np.clip(rng.normal(18, 6, (270, 480, 3)), 0, 255)
    frame[:90] = 0                                            # the sky, crushed to black
    frame[120:140, 40:400] = rng.normal(200, 8, (20, 360, 3))  # a lit shop front
    return np.clip(frame, 0, 255).astype(np.uint8)


def test_camera_frames_are_never_taken_for_screens():
    """A camera's sensor noise keeps every block off flat, and its crushed
    blacks, flat as they are, sit under the black clip."""
    assert colormatch.made_share([_chart(seed=i) for i in range(5)]) < 0.05
    assert colormatch.made_share([_chart(noise=0.8, seed=i) for i in range(5)]) < 0.1
    assert colormatch.made_share([_night(i) for i in range(5)]) < 0.05


def test_correction_times_spread_over_the_clip():
    times = colormatch.correction_times(2.0, 12.0)
    assert len(times) == colormatch.CORRECT_SAMPLES and times == sorted(times)
    assert times[0] > 2.0 and times[-1] < 11.95


def test_a_clips_correction_is_measured_once_and_kept(tmp_path, monkeypatch):
    """The cube lands in the match's cache, keyed by the source itself: a
    second ask reads it, a changed file is measured again, a clip that needs
    nothing is remembered as such, an amount mixes it with the identity."""
    import asyncio
    import os

    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"c")
    reads = []
    frames = {"now": [_chart(gains=(0.9, 1.0, 1.15))]}

    async def grab(path, times, head="", pre=(), keys=False):
        reads.append((path, tuple(times), head, tuple(pre)))
        return frames["now"]
    monkeypatch.setattr(colormatch, "_grab_frames", grab)
    monkeypatch.setattr(colormatch, "CACHE_DIR", tmp_path / "cache")

    def lut(**kw):
        return asyncio.run(colormatch.correction_lut(str(clip), [1.0, 2.0], head="h", **kw))
    first = lut()
    assert first and lut() == first and len(reads) == 1 and reads[0][2] == "h"
    half = lut(amount=0.5)
    assert half != first and len(reads) == 2
    full = color._parse_cube(Path(first).read_text())["rows"]
    mixed = color._parse_cube(Path(half).read_text())["rows"]
    ident = color._parse_cube(color.bake_cube({}))["rows"]
    assert np.allclose(np.asarray(mixed), (np.asarray(full) + np.asarray(ident)) / 2, atol=2e-6)
    st = clip.stat()
    os.utime(clip, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    frames["now"] = [_ui()]
    assert lut() is None and lut() is None and len(reads) == 3
    assert not list((tmp_path / "cache").glob(".correct-*"))


@pytest.mark.skipif(not Path(__import__("fftools").FFMPEG).exists(), reason="ffmpeg not available")
def test_a_10bit_source_keeps_its_depth_through_correction(tmp_path):
    """A 10-bit ramp through the chain's own atoms (the head tag, the fit's
    matrix, the correction's lut3d): over 600 distinct levels come out of
    1024, where an 8-bit hop before the correction (the control) leaves at
    most 256."""
    import subprocess

    from fftools import FFMPEG

    cube = tmp_path / "c.cube"
    cube.write_text(color.bake_cube({"gains": (1.04, 1.0, 0.95), "exposure": 0.2,
                                     "levels": {"black": 0.02, "white": 0.97}}))
    ramp = np.round(np.repeat(np.linspace(0.1, 0.9, 1024)[:, None], 3, axis=1) * 1023) * 64
    raw = ramp.astype("<u2").reshape(1, -1, 3).tobytes()
    head = color.tag_filter(color.OUTPUT_TAGS)

    def levels(between: str) -> int:
        chain = ",".join(f for f in ("format=yuv444p10le", head, f"scale={color.OUTPUT_MATRIX_OPTS}",
                                     between, f"lut3d=file='{cube}'", "format=rgb48le") if f)
        out = subprocess.run([FFMPEG, "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s", "1024x1",
                              "-i", "-", "-vf", chain, "-f", "rawvideo", "-pix_fmt", "rgb48le", "-"],
                             input=raw, capture_output=True, check=True).stdout
        return len(np.unique(np.frombuffer(out, "<u2").reshape(-1, 3)[:, 1]))
    assert levels("") > 600
    assert levels("format=gbrp") <= 256



def _sunset(seed=0):
    """An evening sky, BGR: orange to deep red, nothing neutral in it."""
    rng = np.random.default_rng(seed)
    t = np.linspace(0, 1, 270)[:, None, None]
    rgb = (1 - t) * np.array([250, 150, 60]) + t * np.array([170, 50, 40])
    frame = np.repeat(rgb, 480, axis=1) + rng.normal(0, 2, (270, 480, 3))
    return np.clip(frame, 0, 255).astype(np.uint8)[:, :, ::-1].copy()


def _sky_over_grass(seed=0):
    rng = np.random.default_rng(seed)
    frame = np.empty((270, 480, 3))
    frame[:200] = (60, 120, 210)
    frame[200:] = (110, 120, 70)                              # olive ground
    frame += rng.normal(0, 2, frame.shape)
    return np.clip(frame, 0, 255).astype(np.uint8)[:, :, ::-1].copy()


@pytest.mark.parametrize("scene", [_sunset, _sky_over_grass])
def test_a_scene_with_nothing_neutral_keeps_its_colours(scene):
    """A sunset and a clear sky over olive ground have no grey to measure a
    cast on: no white balance at all, so no colour moves."""
    frame = scene()
    recipe = colormatch.correction_recipe([frame])
    assert "gains" not in recipe, recipe
    rgb = frame.reshape(-1, 3)[:, ::-1] / 255.0
    before = color.to_oklab(rgb ** color.DISPLAY_GAMMA)
    after = color.to_oklab(color._apply_recipe(rgb, {k: v for k, v in recipe.items() if k == "gains"})
                           ** color.DISPLAY_GAMMA)
    moved = np.hypot(*(after[:, 1:] - before[:, 1:]).T)
    assert np.quantile(moved, 0.99) <= colormatch.WB_COLOUR_SHIFT + 0.003, recipe


def test_a_blue_cast_moves_less_than_a_green_one():
    """Shade and a cold screen are blue on purpose more often than a light
    is green: of two casts of one size, the blue keeps more."""
    def taken(gains):
        frame = _chart(gains=gains)
        return 1 - _grey_chroma(frame, colormatch.correction_recipe([frame])) / _grey_chroma(frame, {})
    assert taken((0.92, 0.98, 1.1)) < taken((0.94, 1.08, 0.96)) - 0.015


def test_a_bright_frame_with_blown_areas_is_not_darkened():
    """Darkening would only turn its blown areas grey."""
    frame = np.clip(_chart().astype(int) * 0.45 + 130, 0, 255).astype(np.uint8)
    frame[:40] = 255                                                  # a blown sky, a quarter
    assert colormatch.correction_recipe([frame]).get("exposure", 0.0) == 0.0
    clean = np.clip(_chart().astype(int) * 0.45 + 130, 0, 255).astype(np.uint8)
    clean[:2] = 255                                                   # a glint, under 2 %
    assert colormatch.correction_recipe([clean]).get("exposure", 0.0) < 0.0


def test_the_sampling_spreads_over_every_stretch_of_a_source():
    times = colormatch.correction_times_over([[0.0, 2.0], [10.0, 12.0], [1.0, 3.0]])
    assert len(times) == colormatch.CORRECT_SAMPLES == 5
    assert times[0] < 3.0 and times[-1] > 10.0 and all(t <= 3.0 or 10.0 <= t <= 12.0 for t in times)
    assert colormatch.key_samples([1.0, 2.0]) is None
    assert colormatch.key_samples([float(k) for k in range(20)]) == [0.0, 5.0, 10.0, 14.0, 19.0]


def test_a_correction_is_kept_apart_for_its_head_and_conversion(tmp_path, monkeypatch):
    """One file read with another head tag or an HDR conversion is another
    picture: each gets its own cube."""
    import asyncio

    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"c")
    reads = []

    async def grab(path, times, head="", pre=(), keys=False):
        reads.append((head, tuple(pre), keys))
        return [_chart(gains=(0.9, 1.0, 1.15))]
    monkeypatch.setattr(colormatch, "_grab_frames", grab)
    monkeypatch.setattr(colormatch, "CACHE_DIR", tmp_path / "cache")
    for head, pre, keys in (("", (), False), ("setparams=range=tv", (), False), ("", ("zscale=t=linear",), False),
                            ("", (), True)):
        asyncio.run(colormatch.correction_lut(str(clip), [1.0], head=head, pre=pre, keys=keys))
    assert len(reads) == 4 and reads[3][2] is True


def test_the_cache_keeps_its_newest_matches_and_corrections(tmp_path, monkeypatch):
    import os
    import time

    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(colormatch, "CACHE_DIR", cache)
    monkeypatch.setattr(colormatch, "CACHE_MAX_FILES", 4)
    for i, name in enumerate(["match-a.cube", "correct-b.cube", "correct-c.none", "match-d.cube",
                              "correct-e.cube", "correct-f.cube"]):
        (cache / name).write_text("x")
        os.utime(cache / name, (time.time() - 100 + i, time.time() - 100 + i))
    colormatch._prune_cache()
    assert sorted(p.name for p in cache.iterdir()) == ["correct-c.none", "correct-e.cube", "correct-f.cube",
                                                         "match-d.cube"]


def test_frame_reads_take_key_frames_and_hold_the_shared_room(monkeypatch):
    """A key-frame read decodes the key frame alone; every read of a source
    holds the room for unclaimed work, claimed by its size."""
    import asyncio
    import contextlib

    import fftools

    args, held = [], []

    async def size(path):
        return 3840, 2160, "yuv420p10le"

    async def run(argv, **kw):
        args.append(argv)
        return np.zeros(480 * 270 * 3, np.uint8).tobytes(), b""

    @contextlib.asynccontextmanager
    async def room(claim):
        held.append(claim)
        yield
    monkeypatch.setattr(colormatch, "_frame_size", size)
    monkeypatch.setattr(fftools, "run_ffmpeg", run)
    monkeypatch.setattr(fftools, "search_run", room)
    asyncio.run(colormatch._grab_frames("/x.mp4", [1.0, 2.0], keys=True))
    assert all(a[a.index("-skip_frame") + 1] == "nokey" and "-noaccurate_seek" in a for a in args)
    assert held == [colormatch.read_claim(3840, 2160, "yuv420p10le")]
    assert 200e6 < held[0] < 300e6 and colormatch.read_claim(1920, 1080, "yuv420p") < 70e6
    args.clear()
    asyncio.run(colormatch._grab_frames("/x.mp4", [1.0]))
    assert "-skip_frame" not in args[0]



def test_evenly_spread_exact_frames_are_read_in_one_pass(monkeypatch):
    """Five exact frames over one short stretch: one decode pass picking a
    frame every step, not five seeks each decoding from the same key frame
    again. Uneven times, or a long stretch, read one frame at a time."""
    import asyncio
    import contextlib

    import fftools

    args = []

    async def size(path):
        return 1920, 1080, "yuv420p"

    async def run(argv, **kw):
        args.append(argv)
        frames = argv[argv.index("-frames:v") + 1]
        return np.zeros(480 * 270 * 3 * int(frames), np.uint8).tobytes(), b""

    @contextlib.asynccontextmanager
    async def room(claim):
        yield
    monkeypatch.setattr(colormatch, "_frame_size", size)
    monkeypatch.setattr(fftools, "run_ffmpeg", run)
    monkeypatch.setattr(fftools, "search_run", room)
    frames = asyncio.run(colormatch._grab_frames("/x.mp4", colormatch.correction_times_over([[0.0, 6.0]])))
    assert len(frames) == 5 and len(args) == 1 and "select=" in args[0][args[0].index("-vf") + 1]
    args.clear()
    asyncio.run(colormatch._grab_frames("/x.mp4", [0.5, 1.0, 4.0]))
    assert len(args) == 3
    args.clear()
    asyncio.run(colormatch._grab_frames("/x.mp4", colormatch.correction_times_over([[0.0, 90.0]])))
    assert len(args) == 5



def test_the_white_balance_caps_the_frames_own_colours():
    """Gains measured on a grey move a saturated colour about three times
    as far: the power is taken down until no more than one in a hundred of
    the frame's colours moves over ``WB_COLOUR_SHIFT``, and the grey still
    moves."""
    rgb = np.full((120, 160, 3), 0.6)
    rgb[:, 120:] = (0.0, 0.8, 1.0)                                     # a quarter of cyan
    lin = rgb.reshape(-1, 3) ** color.DISPLAY_GAMMA
    lab = color.to_oklab(lin)
    weights = np.array([0.2126, 0.7152, 0.0722])
    mean = lin[:10].mean(axis=0)
    full = np.array([1.3, 1.0, 0.7])
    gains = colormatch._capped_gains(full, 1.0, mean, lin, lab, weights)
    moved = np.hypot(*(color.to_oklab(lin * gains)[:, 1:] - lab[:, 1:]).T)
    assert np.quantile(moved, 0.99) <= colormatch.WB_COLOUR_SHIFT + 1e-3
    assert np.abs(gains - 1.0).max() > 0.01


def test_a_flat_picture_that_changes_between_frames_is_a_camera():
    """A smooth wall whose light changes, flat in each frame: a camera, not a
    made picture, because no block stays the same from frame to frame."""
    def wall(shift):
        x = np.linspace(0, 60, 480)[None, :, None] + 80 + shift
        return np.clip(np.repeat(np.repeat(x, 270, 0), 3, 2), 0, 255).astype(np.uint8)
    assert colormatch.made_share([wall(3 * i) for i in range(5)]) < colormatch.FLAT_SHARE
    assert colormatch.made_share([wall(0)] * 5) > colormatch.FLAT_SHARE
