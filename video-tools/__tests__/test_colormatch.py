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
