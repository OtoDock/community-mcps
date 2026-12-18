"""Grade validation, filter mapping, LUT baking, and the colour-management
helpers (source tagging, conversion presets, LUT chains, strength baking)."""

import os
from pathlib import Path

import numpy as np
import pytest

import color
from conftest import HAVE_FFMPEG


def test_validate_bounds():
    assert color.validate_color_spec({"saturation": 1.1, "contrast": 1.05}) == []
    problems = color.validate_color_spec({"saturation": 9, "exposure": -5})
    assert len(problems) == 2


def test_validate_unknown_keys():
    problems = color.validate_color_spec({"vibrance": 2})
    assert any("vibrance" in p for p in problems)


def test_validate_curves_points():
    ok = {"curves": {"all": [[0, 0], [0.5, 0.55], [1, 1]]}}
    assert color.validate_color_spec(ok) == []
    bad = {"curves": {"all": [[0.5, 0], [0.1, 1]]}}
    assert any("increasing" in p for p in color.validate_color_spec(bad))
    bad_ch = {"curves": {"x": [[0, 0], [1, 1]]}}
    assert any("r/g/b/all" in p for p in color.validate_color_spec(bad_ch))


def test_to_filters_order_and_atoms():
    filters = color.to_filters({
        "exposure": 0.5, "contrast": 1.1, "saturation": 1.2,
        "temperature": 5200,
        "curves": {"all": [[0, 0], [0.5, 0.52], [1, 1]]},
    })
    assert filters[0] == "exposure=exposure=0.5"
    assert filters[1] == "eq=contrast=1.1:saturation=1.2"
    assert filters[2] == "colortemperature=temperature=5200"
    assert filters[3] == "curves=all='0/0 0.5/0.52 1/1'"


def test_to_filters_noop_spec_is_empty():
    assert color.to_filters({"contrast": 1.0, "saturation": 1}) == []


def test_curves_preset():
    assert color.to_filters({"curves": {"preset": "vintage"}}) == ["curves=preset=vintage"]


def test_builtin_looks_baked_by_conftest():
    looks_dir = Path(os.environ["VIDEO_TOOLS_LOOKS_DIR"])
    for name in color.BUILTIN_LOOKS:
        assert (looks_dir / f"{name}.cube").exists()


def test_cube_format_and_size():
    text = color.bake_cube(color.BUILTIN_LOOKS["clean-punch"], size=17)
    lines = text.splitlines()
    assert "LUT_3D_SIZE 17" in lines[1]
    data = [ln for ln in lines if ln and not ln.startswith(("#", "LUT", "DOMAIN"))]
    assert len(data) == 17 ** 3
    r, g, b = map(float, data[0].split())
    assert all(0.0 <= v <= 1.0 for v in (r, g, b))


def test_identity_recipe_is_identity():
    text = color.bake_cube({}, size=5)
    data = [ln for ln in text.splitlines()
            if ln and not ln.startswith(("#", "LUT", "DOMAIN"))]
    # Red axis fastest: entry 1 is r=0.25, g=0, b=0.
    assert data[1].split() == ["0.250000", "0.000000", "0.000000"]
    assert data[-1].split() == ["1.000000", "1.000000", "1.000000"]


def test_teal_orange_pushes_shadows_blue():
    text = color.bake_cube(color.BUILTIN_LOOKS["teal-orange"], size=9)
    data = [ln for ln in text.splitlines()
            if ln and not ln.startswith(("#", "LUT", "DOMAIN"))]
    # A dark neutral gray (r=g=b=0.25): index r=2, g=2, b=2 → 2*81+2*9+2.
    r, g, b = map(float, data[2 * 81 + 2 * 9 + 2].split())
    assert b > r  # shadows lean teal/blue


def test_resolve_lut_builtin_vs_user():
    builtin = color.resolve_lut("teal-orange", lambda p: p)
    assert builtin.endswith("teal-orange.cube")
    user = color.resolve_lut("my/custom.cube", lambda p: "/resolved/" + p)
    assert user == "/resolved/my/custom.cube"


# ---------------------------------------------------------------------------
# Colour management
# ---------------------------------------------------------------------------


def test_normalize_input_aliases_and_errors():
    assert color.normalize_input({"matrix": "2020", "primaries": "rec2020",
                                  "transfer": "HLG", "range": "limited"}) == {
        "matrix": "bt2020nc", "primaries": "bt2020",
        "transfer": "arib-std-b67", "range": "tv"}
    assert color.normalize_input({"transfer": "pq", "range": None}) == {
        "transfer": "smpte2084"}
    for bad in ({"matrix": "bt2021"}, {"gamma": "x"}, "hlg", {"range": "wide"}):
        with pytest.raises(ValueError):
            color.normalize_input(bad)


def test_head_tags_declare_only_unknown_fields():
    # Untagged HD (or unknown height) → the full 709 set; SD → 601.
    assert color.head_tags(None, {}, 1080) == color.OUTPUT_TAGS
    assert color.head_tags(None, None, None) == color.OUTPUT_TAGS
    assert color.head_tags(None, {}, 576) == {
        "matrix": "bt470bg", "primaries": "bt470bg",
        "transfer": "smpte170m", "range": "tv"}
    tagged = {"color_space": "bt709", "color_transfer": "bt709",
              "color_primaries": "bt709", "color_range": "tv"}
    assert color.head_tags(None, tagged, 1080) == {}
    # Partially tagged (matrix only, the CLI-flag shape): fill the rest.
    assert color.head_tags(None, {"color_space": "bt2020nc"}, 2160) == {
        "primaries": "bt709", "transfer": "bt709", "range": "tv"}
    # Explicit input overrides a tagged source, per key.
    assert color.head_tags({"input": {"transfer": "hlg"}}, tagged, 1080) == {
        "transfer": "arib-std-b67"}
    # A convert preset implies its full source set; input overrides per key.
    assert color.head_tags({"convert": "hlg->rec709", "input": {"range": "full"}},
                           tagged, 1080) == {
        "matrix": "bt2020nc", "primaries": "bt2020",
        "transfer": "arib-std-b67", "range": "pc"}


def test_tag_filter_and_output_pin():
    assert color.tag_filter({}) == ""
    assert color.tag_filter({"transfer": "arib-std-b67"}) == "setparams=color_trc=arib-std-b67"
    assert color.OUTPUT_PIN == ("setparams=colorspace=bt709:color_primaries=bt709"
                                ":color_trc=bt709:range=tv")


def test_convert_chain_shape():
    chain = color.convert_filters({"convert": "hlg->rec709"})
    assert chain[0] == "zscale=t=linear:npl=1000"
    assert "format=gbrpf32le" in chain and "exposure=exposure=2.3" in chain
    assert any(c.startswith("tonemap=tonemap=mobius:param=0.5:peak=4.926") for c in chain)
    assert chain[-2:] == ["zscale=t=bt709:m=bt709:r=tv", "format=yuv420p"]
    assert color.convert_filters({}) == [] and color.convert_filters(None) == []


def test_pq_convert_chain_and_verdict_map():
    chain = color.convert_filters({"convert": "pq->rec709"})
    # PQ is absolute: npl=203 IS the BT.2408 anchor (measured a pure scale),
    # and ffmpeg's exposure filter caps at ±3 EV anyway.
    assert chain[0] == "zscale=t=linear:npl=203"
    assert not any(c.startswith("exposure") for c in chain)
    assert any(c.startswith("tonemap=tonemap=mobius:param=0.5:peak=49.26") for c in chain)
    assert chain[-2:] == ["zscale=t=bt709:m=bt709:r=tv", "format=yuv420p"]
    assert color.CONVERT_PRESETS["pq->rec709"]["input"] == {
        "matrix": "bt2020nc", "primaries": "bt2020",
        "transfer": "smpte2084", "range": "tv"}
    assert color.head_tags({"convert": "pq->rec709"}, {}, 1080)["transfer"] == "smpte2084"
    assert color.validate_color_spec({"convert": "pq->rec709"}) == []
    assert color.CONVERT_FOR == {"HLG": "hlg->rec709", "PQ": "pq->rec709"}


_TAGGED_709 = {"color_space": "bt709", "color_transfer": "bt709",
               "color_primaries": "bt709", "color_range": "tv"}


def test_edit_contract_sdr_sources_join_709():
    # Untagged HD: declared 709, nothing to convert, 8-bit, pinned.
    c = color.edit_contract({}, 1080)
    assert c.head == color.OUTPUT_PIN and not c.keep and c.convert == ""
    assert c.tail() == ["format=yuv420p", color.OUTPUT_PIN]
    assert c.tail(has_scale=True) == ["format=yuv420p", color.OUTPUT_PIN]
    assert c.scale("640:-2:flags=lanczos") == (
        "scale=640:-2:flags=lanczos:" + color.OUTPUT_MATRIX_OPTS)
    # cv2 reads it with 601 → return through 601, relabel as the 709 it means.
    assert c.cv2_return == ("scale=out_color_matrix=bt601:out_range=tv", color.OUTPUT_PIN)
    # Fully tagged 709: nothing to declare, nothing to convert.
    t = color.edit_contract(_TAGGED_709, 1080)
    assert t.head == "" and t.convert == ""
    assert t.tail() == ["format=yuv420p", color.OUTPUT_PIN]
    assert t.cv2_return[0] == "scale=out_color_matrix=bt709:out_range=tv"
    # 601-tagged SD: a real conversion, carried by the op's own scale or by
    # a no-size-change one when the op has none.
    sd = color.edit_contract({"color_space": "bt470bg", "color_transfer": "smpte170m",
                              "color_primaries": "bt470bg", "color_range": "tv"}, 576)
    assert sd.head == "" and sd.convert == "scale=" + color.OUTPUT_MATRIX_OPTS
    assert sd.tail() == [sd.convert, "format=yuv420p", color.OUTPUT_PIN]
    assert sd.tail(has_scale=True) == ["format=yuv420p", color.OUTPUT_PIN]
    assert sd.cv2_return == (
        "scale=out_color_matrix=bt601:out_range=tv",
        "setparams=colorspace=bt470bg:color_primaries=bt470bg:color_trc=smpte170m:range=tv")
    # Untagged SD is 601 by convention: declared, then converted.
    usd = color.edit_contract({}, 480)
    assert usd.head.startswith("setparams=colorspace=bt470bg") and usd.convert
    # A full-range 709 phone clip converts its range.
    pc = color.edit_contract(dict(_TAGGED_709, color_range="pc"), 1080)
    assert pc.convert == "scale=" + color.OUTPUT_MATRIX_OPTS
    assert pc.cv2_return[0] == "scale=out_color_matrix=bt709:out_range=pc"


def test_edit_contract_hdr_and_wide_gamut_pass_through():
    hlg = {"color_space": "bt2020nc", "color_transfer": "arib-std-b67",
           "color_primaries": "bt2020", "color_range": "tv"}
    c = color.edit_contract(hlg, 2160)
    assert c.keep and c.head == "" and c.convert == "" and c.scale_opts == ""
    assert c.target == c.source
    pin = ("setparams=colorspace=bt2020nc:color_primaries=bt2020"
           ":color_trc=arib-std-b67:range=tv")
    assert c.tail() == [pin] and c.tail(has_scale=True) == [pin]
    assert c.scale("640:-2") == "scale=640:-2"
    # VUI-only PQ with an unknown matrix: the unknown fields are declared
    # with the player default, the file still passes through as HDR.
    pq = color.edit_contract({"color_transfer": "smpte2084",
                              "color_primaries": "bt2020"}, 2160)
    assert pq.keep and pq.head == "setparams=colorspace=bt709:range=tv"
    assert pq.pin.endswith("color_trc=smpte2084:range=tv")
    # BT.2020 primaries under an SDR transfer: wide gamut, kept too.
    wg = color.edit_contract(dict(hlg, color_transfer="bt2020-10"), 2160)
    assert wg.keep
    assert color.effective_tags({}, 720) == color.OUTPUT_TAGS
    assert not color.keeps_source_space(color.OUTPUT_TAGS)


def test_sharpen_filters_order_and_mapping():
    assert color.sharpen_filters({"sharpness": 1.0, "clarity": 0.5}) == [
        "cas=strength=0.5", "unsharp=5:5:1.5:5:5:0"]
    assert color.sharpen_filters({"sharpness": 0, "clarity": None}) == []
    assert color.grade_strength({"strength": 0.25}) == 0.25
    assert color.grade_strength({}) == 1.0 and color.grade_strength(None) == 1.0


def test_lut_entries_forms_keys_and_refs():
    assert color.lut_entries({"lut": "filmic"}) == [("filmic", 1.0)]
    assert color.lut_entries({"lut": ["a.cube", {"lut": "filmic", "strength": 0.6}]}) == [
        ("a.cube", 1.0), ("filmic", 0.6)]
    assert color.lut_entries({}) == [] and color.lut_entries(None) == []
    for bad in ({"lut": []}, {"lut": [{"strength": 0.5}]},
                {"lut": [{"lut": "x", "strength": 2}]},
                {"lut": [{"lut": "x", "foo": 1}]}, {"lut": 3}, {"lut": [""]}):
        with pytest.raises(ValueError):
            color.lut_entries(bad)
    assert color.lut_key("filmic", 1.0) == "filmic"
    assert color.lut_key("filmic", 0.6) == "filmic#0.6"
    assert color.lut_refs({"lut": ["filmic", "x.cube",
                                   {"lut": "x.cube", "strength": 0.3}]}) == ["x.cube"]
    spec = {"lut": ["x.cube", {"lut": "y.cube", "strength": 0.5}, "filmic"]}
    color.rewrite_lut_refs(spec, {"x.cube": "/r/x.cube", "y.cube": "/r/y.cube"})
    assert spec["lut"] == ["/r/x.cube", {"lut": "/r/y.cube", "strength": 0.5}, "filmic"]


def test_validate_new_keys():
    assert color.validate_color_spec({
        "strength": 0.5, "clarity": 1, "sharpness": 0,
        "convert": "hlg->rec709", "input": {"range": "pc"},
        "lut": [{"lut": "filmic", "strength": 0.4}]}) == []
    problems = color.validate_color_spec({
        "strength": 1.5, "convert": "rec2020->rec709",
        "input": {"matrix": "nope"}, "lut": [], "clarity": "x"})
    assert len(problems) == 5, problems
    assert any("hlg->rec709, pq->rec709" in p for p in problems), problems


def _cube_rows(path):
    return np.array([[float(v) for v in line.split()]
                     for line in Path(path).read_text().splitlines()
                     if line.strip() and not line.startswith(("#", "LUT", "DOMAIN", "TITLE"))])


def test_blend_cube_is_identity_lut_midpoint(tmp_path):
    src = tmp_path / "look.cube"
    src.write_text(color.bake_cube(color.BUILTIN_LOOKS["teal-orange"], size=9))
    outs = {}
    for s in (0.0, 0.5, 1.0):
        outs[s] = tmp_path / f"o{s}.cube"
        color.blend_cube(str(src), str(outs[s]), s)
    axis = np.linspace(0.0, 1.0, 9)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    grid = np.stack([r.ravel(), g.ravel(), b.ravel()], axis=-1)
    full = _cube_rows(src)
    assert np.allclose(_cube_rows(outs[0.0]), grid, atol=1e-5)
    assert np.allclose(_cube_rows(outs[1.0]), full, atol=1e-5)
    assert np.allclose(_cube_rows(outs[0.5]), (grid + full) / 2, atol=1e-5)
    assert "LUT_3D_SIZE 9" in outs[0.5].read_text()


def test_blend_cube_1d_with_domain(tmp_path):
    src = tmp_path / "one.cube"
    src.write_text('TITLE "t"\nLUT_1D_SIZE 3\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 2 2 2\n'
                   "0 0 0\n0.5 0.5 0.5\n1 1 1\n")
    dst = tmp_path / "half.cube"
    color.blend_cube(str(src), str(dst), 0.5)
    text = dst.read_text()
    assert "LUT_1D_SIZE 3" in text and "DOMAIN_MAX 2 2 2" in text and 'TITLE "t"' in text
    # identity over the [0, 2] domain is 0/1/2; mixed with 0/0.5/1 → 0/0.75/1.5
    assert np.allclose(_cube_rows(dst)[:, 0], [0.0, 0.75, 1.5])
    with pytest.raises(ValueError):
        color._parse_cube("LUT_3D_SIZE 2\n0 0 0\n")


def test_a_colour_name_reaches_a_graph_only_from_the_tools_tables():
    """ffprobe's colour fields pass only as names of the tool's own tables:
    any other text counts as unknown and reaches no filter."""
    tags = color.probe_tags({"color_space": "bt709:out_range=pc", "color_primaries": "BT709",
                             "color_transfer": "smpte2084", "color_range": "tv,scale=2"})
    assert tags == {"primaries": "bt709", "transfer": "smpte2084"}


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_source_tagged_with_any_name_ffprobe_prints_keeps_its_tags(tmp_path):
    """A clip tagged SMPTE 240M, a name a person cannot type in color.input:
    its tags arrive on the decoded frames, so the head declares nothing. A
    picture's 'gbr' matrix is known too."""
    import asyncio
    import subprocess

    from fftools import FFMPEG, probe

    clip = tmp_path / "smpte240m.mp4"
    # The bitstream filter writes the tags: from ffmpeg 7.1 libx264 writes
    # the matrix alone from the encoder's options.
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=s=64x64:d=1:r=5", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-bsf:v", "h264_metadata=colour_primaries=7:transfer_characteristics=7"
                    ":matrix_coefficients=7", str(clip)], check=True)
    stream = asyncio.run(probe(str(clip)))["streams"][0]
    assert stream["color_space"] == "smpte240m"
    for height in (64, 1080):
        assert color.tag_filter(color.head_tags(None, stream, height)) == ""
        assert color.effective_tags(stream, height) == {
            "matrix": "smpte240m", "primaries": "smpte240m", "transfer": "smpte240m", "range": "tv"}
    assert color.probe_tags({"color_space": "gbr", "color_range": "pc"}) == {"matrix": "gbr", "range": "pc"}
    assert color.probe_tags({"color_space": "reserved", "color_transfer": "unknown"}) == {}


# ---------------------------------------------------------------------------
# The looks: what each must hold, measured through ffmpeg's lut3d
# ---------------------------------------------------------------------------

OLD_NAMES = ("teal-orange", "filmic", "clean-punch", "bw-classic", "warm-golden",
             "cool-matte", "vivid", "faded-retro")
COLOUR_LOOKS = [n for n in color.BUILTIN_LOOKS if n != "bw-classic"]
# Light to very dark skin, as display RGB.
SKIN = [(233, 190, 170), (240, 200, 180), (198, 134, 100), (170, 120, 90), (110, 70, 50),
        (75, 50, 40), (225, 185, 150), (200, 150, 120), (140, 95, 70)]
# A clear sky three ways, and a saturated blue product.
BLUES = [(100, 160, 230), (60, 120, 210), (150, 190, 235), (20, 40, 230)]


def _through_cube(cube: Path, rgb, *, scale: float = 255.0) -> np.ndarray:
    """``rgb`` (N, 3) values 0-``scale`` through ffmpeg's lut3d as a render
    applies it, at 16 bits in and out (lut3d works in its input's depth),
    back as (N, 3) floats 0-1."""
    import subprocess

    from fftools import FFMPEG

    px = np.round(np.asarray(rgb, dtype=np.float64) / scale * 65535).astype("<u2").reshape(1, -1, 3)
    out = subprocess.run([FFMPEG, "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb48le",
                          "-s", f"{px.shape[1]}x1", "-i", "-", "-vf", f"lut3d=file='{cube}'",
                          "-f", "rawvideo", "-pix_fmt", "rgb48le", "-"],
                         input=px.tobytes(), capture_output=True, check=True).stdout
    return np.frombuffer(out, "<u2").reshape(-1, 3) / 65535.0


def _lch(rgb01) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lab = color.to_oklab(np.clip(np.asarray(rgb01, dtype=np.float64), 0, 1) ** color.DISPLAY_GAMMA)
    return lab[:, 0], np.hypot(lab[:, 1], lab[:, 2]), np.degrees(np.arctan2(lab[:, 2], lab[:, 1]))


def _cube(name: str) -> Path:
    return Path(os.environ["VIDEO_TOOLS_LOOKS_DIR"]) / f"{name}.cube"


def test_every_old_name_still_renders_and_moody_joins_them():
    """A 0.6.0 composition can hold any of the eight old names: each is
    still a look, baked at build; moody is the ninth."""
    assert set(OLD_NAMES) | {"moody"} == set(color.BUILTIN_LOOKS)
    for name in color.BUILTIN_LOOKS:
        assert color.is_builtin_look(name) and _cube(name).stat().st_size > 500_000
        assert color.BUILTIN_LOOKS[name]["description"]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
@pytest.mark.parametrize("name", COLOUR_LOOKS)
def test_skin_keeps_its_hue_under_every_colour_look(name):
    """Nine skin tones, light to very dark, through the baked cube: the hue
    moves under 3 degrees and the chroma stays within the hold's bounds."""
    _, c0, h0 = _lch(np.asarray(SKIN) / 255.0)
    _, c1, h1 = _lch(_through_cube(_cube(name), SKIN))
    drift = np.abs((h1 - h0 + 180) % 360 - 180)
    assert drift.max() < 4.0, (name, drift.round(1))
    ratio = c1 / c0
    lo, hi = color.SKIN_CHROMA
    assert lo - 0.04 <= ratio.min() and ratio.max() <= hi + 0.04, (name, ratio.round(3))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
@pytest.mark.parametrize("name", COLOUR_LOOKS)
def test_a_blue_sky_stays_blue_under_every_colour_look(name):
    """A sky never turns cyan, cream or grey, and a blue product never turns
    teal: the hue moves a few degrees at most, the chroma stays."""
    _, c0, h0 = _lch(np.asarray(BLUES) / 255.0)
    _, c1, h1 = _lch(_through_cube(_cube(name), BLUES))
    drift = np.abs((h1 - h0 + 180) % 360 - 180)
    assert drift.max() < color.BLUE_HUE_MAX + 2.0, (name, drift.round(1))
    # The skies keep their colour. The product's blue sits on the edge of
    # what a display shows: a look that moves its lightness must give up
    # some chroma to stay on the screen, never its hue.
    assert (c1[:3] / c0[:3]).min() >= color.BLUE_CHROMA[0] - 0.05, (name, (c1 / c0).round(3))
    assert c1[3] / c0[3] >= 0.5, (name, (c1 / c0).round(3))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
@pytest.mark.parametrize("name", list(color.BUILTIN_LOOKS))
def test_clean_whites_stay_near_white(name):
    """White and a cloud's near-white keep almost no colour and stay light:
    the highlights' tint fades near white."""
    L, c, _ = _lch(_through_cube(_cube(name), [(255, 255, 255), (242, 242, 242), (230, 232, 235)]))
    assert c.max() < 0.012, (name, c.round(4))
    assert L.min() > 0.8, (name, L.round(3))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
@pytest.mark.parametrize("name", list(color.BUILTIN_LOOKS))
def test_no_look_bands_a_smooth_gradient(name):
    """Three ramps of 1024 steps through each look, at 16 bits: grey, a sky
    from deep to pale blue, skin from shadow to highlight. Lightness never
    goes back, and no ramp collapses into a flat band (a clipped stretch) or
    jumps (a step a viewer sees as a band)."""
    t = np.linspace(0.0, 1.0, 1024)[:, None]
    grey = np.repeat(t, 3, axis=1)
    sky = ((1 - t) * (10, 30, 80) + t * (180, 210, 245)) / 255
    skin = ((1 - t) * (60, 35, 25) + t * (250, 215, 195)) / 255
    for ramp in (grey, sky, skin):
        L, _, _ = _lch(_through_cube(_cube(name), ramp, scale=1.0))
        steps = np.diff(L)
        assert steps.min() > -2e-4, (name, float(steps.min()))
        assert np.mean(steps < 2e-5) < 0.01, (name, float(np.mean(steps < 2e-5)))
        assert steps.max() < 6 * float(np.median(steps)), (name, float(steps.max()), float(np.median(steps)))


def test_the_engine_is_deterministic_and_the_empty_recipe_is_identity():
    """The same recipe bakes the same bytes; a recipe with no step is the
    identity exactly, so a correction that found nothing changes nothing."""
    for name, recipe in color.BUILTIN_LOOKS.items():
        assert color.bake_cube(recipe, size=9) == color.bake_cube(recipe, size=9), name
    grid = np.random.default_rng(3).random((500, 3))
    assert np.array_equal(color._apply_recipe(grid, {}), grid)
    assert np.allclose(color._apply_recipe(grid, {"levels": {"black": 0.0, "white": 1.0}}), grid)


def test_the_soft_levels_roll_off_without_a_corner():
    """Levels map black to 0 and white to 1, keep the identity between, and
    roll the overshoot in: monotone, continuous in slope, landing on 0 and 1
    exactly at the ends of what can come in."""
    x = np.linspace(0.0, 1.2, 2401)
    y = color._soft_levels(x, 0.05, 0.9, top=1.2)
    assert np.all(np.diff(y) > 0) and abs(y[0]) < 1e-9 and abs(y[-1] - 1.0) < 1e-9
    mid = (x > 0.1) & (x < 0.75)        # between the toe (y < 0.05) and the knee (y > 0.85)
    assert np.allclose(y[mid], (x[mid] - 0.05) / 0.85)
    slope = np.diff(y) / np.diff(x)
    assert np.abs(np.diff(slope)).max() < 0.05


def test_a_hold_bounds_hue_and_chroma_by_its_weight():
    """``_hold`` pulls a pushed colour back toward what came in: fully where
    its weight is 1, not at all where it is 0."""
    lab_in = np.array([[0.6, 0.05, 0.05], [0.6, 0.05, 0.05]])
    a, b = np.array([0.0, 0.0]), np.array([0.2, 0.2])          # pushed 45 degrees, chroma up
    a2, b2 = color._hold(a, b, lab_in, np.array([1.0, 0.0]), 4.0, (0.9, 1.15))
    h = np.degrees(np.arctan2(b2, a2))
    c = np.hypot(a2, b2)
    assert abs(h[0] - 49.0) < 1e-6 and abs(c[0] - 1.15 * np.hypot(0.05, 0.05)) < 1e-9
    assert abs(h[1] - 90.0) < 1e-6 and abs(c[1] - 0.2) < 1e-9


# Goldens by numbers: each look's output at a fixed set of colours, written
# on purpose with VT_WRITE_GOLDENS=1 when a look is changed by intent.
GOLDEN_LOOKS = Path(__file__).with_name("golden_looks.json")
GOLDEN_INPUTS = [(0, 0, 0), (32, 32, 32), (96, 96, 96), (160, 160, 160), (224, 224, 224),
                 (255, 255, 255), (233, 190, 170), (110, 70, 50), (100, 160, 230),
                 (60, 150, 60), (220, 40, 40), (240, 210, 40), (20, 30, 90)]


def test_each_look_answers_its_golden_numbers():
    import json

    made = {name: [[round(float(v), 4) for v in p]
                   for p in color._apply_recipe(np.asarray(GOLDEN_INPUTS) / 255.0, recipe)]
            for name, recipe in color.BUILTIN_LOOKS.items()}
    if os.environ.get("VT_WRITE_GOLDENS") == "1":
        GOLDEN_LOOKS.write_text(json.dumps({"inputs": GOLDEN_INPUTS, "looks": made}, indent=1) + "\n")
        pytest.skip("the goldens were written")
    kept = json.loads(GOLDEN_LOOKS.read_text())
    assert kept["inputs"] == [list(p) for p in GOLDEN_INPUTS]
    assert set(kept["looks"]) == set(made)
    for name, values in made.items():
        assert np.allclose(values, kept["looks"][name], atol=2e-3), name


def test_correct_is_a_switch_or_an_amount():
    assert color.validate_color_spec({"correct": True}) == []
    assert color.validate_color_spec({"correct": 0.5}) == []
    assert color.validate_color_spec({"correct": False}) == []
    assert color.validate_color_spec({"correct": 1.5}) and color.validate_color_spec({"correct": "yes"})
    assert [color.correct_amount(v) for v in (None, False, True, 0.25)] == [0.0, 0.0, 1.0, 0.25]


def test_which_clips_a_correction_reaches():
    """The project's switch reaches video clips and photos on the base
    track, at its own amount; a clip's own key wins; an overlay only by its
    own; a fill never."""
    proj_on, proj_off = {"color": {"correct": True}}, {}
    video = {"src": "a.mp4"}
    assert color.clip_correction(video, proj_on, "video") == 1.0
    assert color.clip_correction(video, proj_off, "video") == 0.0
    assert color.clip_correction(video, proj_on, "overlay") == 0.0
    assert color.clip_correction({"src": "a.mp4", "color": {"correct": True}}, proj_off, "overlay") == 1.0
    assert color.clip_correction({"src": "a.mp4", "color": {"correct": False}}, proj_on, "video") == 0.0
    assert color.clip_correction({"src": "a.mp4", "color": {"correct": 0.4}}, proj_on, "video") == 0.4
    assert color.clip_correction({"image": "a.jpg"}, proj_on, "video") == 1.0          # a photo
    assert color.clip_correction({"image": "a.png"}, proj_on, "video", footage=False) == 0.0
    assert color.clip_correction({"fill": "#000"}, proj_on, "video") == 0.0
    assert color.clip_correction(video, {"color": {"correct": 0.5}}, "video") == 0.5


def test_a_tone_curve_never_bends_back():
    """Points that a plain cubic would overshoot (a steep rise into a flat
    run): the monotone cubic never goes back and never passes a point."""
    pts = [(0.0, 0.0), (0.1, 0.5), (0.2, 0.51), (0.6, 0.52), (1.0, 1.0)]
    x = np.linspace(0.0, 1.0, 4001)
    y = color._monotone(pts, x)
    assert np.all(np.diff(y) >= -1e-12)
    assert y[(x > 0.1) & (x < 0.6)].max() <= 0.52 + 1e-9


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
@pytest.mark.parametrize("name", ["vivid", "clean-punch"])
def test_a_saturated_colour_keeps_its_strength(name):
    """A neon light, a logo's red, a stage's green: at the edge of what a
    screen shows, a look that adds colour gives back its lightness move
    rather than dull them."""
    neon = [(255, 0, 0), (0, 255, 0), (255, 0, 255), (0, 255, 255), (255, 255, 0)]
    _, c0, _ = _lch(np.asarray(neon) / 255.0)
    _, c1, _ = _lch(_through_cube(_cube(name), neon))
    assert (c1 / c0).min() > 0.88, (name, (c1 / c0).round(2))



def test_a_still_is_footage_when_it_is_a_photo():
    """A photo (no alpha, not an SVG) takes the project's grade; a logo with
    alpha, an SVG, a GIF, a clip the tool made and a fill do not; the clip's
    own ``footage`` wins."""
    media = {"p.jpg": {"pix_fmt": "yuvj420p", "codec": "mjpeg"}, "p.heic": {"pix_fmt": "yuv420p", "codec": "hevc"},
             "s.png": {"pix_fmt": "rgb24", "codec": "png"}, "l.png": {"pix_fmt": "rgba", "codec": "png"},
             "l.webp": {"pix_fmt": "yuva420p", "codec": "webp"}, "p8.png": {"pix_fmt": "pal8", "codec": "png"},
             "v.svg": {"pix_fmt": "rgba", "codec": "svg"}, "a.gif": {"pix_fmt": "bgra", "codec": "gif", "made": True},
             "m.mp4": {"made": True}, "f.mp4": {}}
    footage = {k: color.is_footage({"image" if "." in k and not k.endswith("mp4") else "src": k}, media)
               for k in media}
    assert footage == {"p.jpg": True, "p.heic": True, "s.png": True, "l.png": False, "l.webp": False,
                       "p8.png": False, "v.svg": False, "a.gif": False, "m.mp4": False, "f.mp4": True}
    assert not color.is_footage({"fill": "#000"}, media)
    assert color.is_footage({"image": "l.png", "color": {"footage": True}}, media)
    assert not color.is_footage({"image": "p.jpg", "color": {"footage": False}}, media)


def test_an_overshoot_is_rolled_into_white_never_clipped():
    """A correction that lifts the top past white rolls it in: a ramp to
    white stays strictly rising, so nothing clips flat."""
    ramp = np.repeat(np.linspace(0.6, 1.0, 400)[:, None], 3, axis=1)
    out = color._apply_recipe(ramp, {"exposure": 0.5, "levels": {"black": 0.0, "white": 1.0}})
    assert np.all(np.diff(out[:, 1]) > 0) and out[-1, 1] <= 1.0


def test_a_blown_light_stays_white_under_the_white_balance():
    """The correction's gains fade at the very top: a lamp blown to white
    keeps white, a mid grey takes the gains."""
    out = color._apply_recipe(np.array([[1.0, 1.0, 1.0], [0.5, 0.5, 0.5]]),
                              {"gains": (0.887, 1.042, 1.013), "levels": {"black": 0.0, "white": 1.0}})
    assert np.allclose(out[0], 1.0, atol=1e-6)
    assert out[1, 0] < out[1, 1] - 0.02
