"""Colour keyframes inside a clip (edit/colorkeys.py): the rules, the
filters they compile to and where, and a real render that eases in."""

import subprocess

import pytest

from conftest import HAVE_FFMPEG

import composition as comp_mod
from compiler import compile_render
from edit import colorkeys

MEDIA = {"a.mp4": {"duration": 4.0, "has_video": True, "has_audio": False}}


def _comp(clip, overlay=False):
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    base = {"src": "a.mp4", "in": 0, "out": 4}
    comp["tracks"][0]["clips"] = [base if overlay else {**base, **clip}]
    if overlay:
        comp["tracks"].append({"kind": "overlay", "clips": [{"src": "a.mp4", "in": 0, "out": 2,
                                                             "start": 0.5, **clip}]})
    return comp


@pytest.mark.parametrize(("keys", "extra", "message"), [
    ([{"t": 0, "saturation": 0}], {}, "two or more keyframes"),
    ([{"t": 0, "saturation": 0}, {"t": 0, "saturation": 1}], {}, "rising"),
    ([{"t": 0, "saturation": 0}, {"t": 1, "saturation": 9}], {}, "saturation must be 0–3"),
    ([{"t": 0, "saturation": 0}, {"t": 1, "hue": 1}], {}, "unknown color_keys properties ['hue']"),
    ([{"t": 0, "saturation": 0, "exposure": 1}, {"t": 1, "saturation": 1}], {}, "missing ['exposure']"),
    ([{"t": 0, "saturation": 0}, {"t": 1, "saturation": 1}], {"speed_ramp": {"from": 1, "to": 0.5}},
     "cannot combine with speed_ramp"),
])
def test_bad_keys_are_said(keys, extra, message):
    issues = comp_mod.validate(_comp({"color_keys": keys, **extra}), media_info=MEDIA)
    assert any(message in i["message"] and i["level"] == "error" for i in issues), issues


def test_good_keys_pass_and_are_known_keys():
    keys = [{"t": 0, "saturation": 0, "exposure": 1.5}, {"t": 1, "saturation": 1, "exposure": 0}]
    issues = comp_mod.validate(_comp({"color_keys": keys}), media_info=MEDIA)
    assert not [i for i in issues if i["level"] == "error" or "color_keys" in i["message"]], issues


def test_the_eq_keys_follow_t_and_the_stepped_ones_step_once_a_frame():
    keys = [{"t": 0, "saturation": 0, "exposure": 1.0, "temperature": 6500},
            {"t": 0.5, "saturation": 1, "exposure": 0.0, "temperature": 6500}]
    filters = colorkeys.video_filters("graded", {"color_keys": keys}, fps=30)
    eq = filters[0]
    assert eq.startswith("eq=saturation='") and eq.endswith(":eval=frame") and "if(lt(t," in eq
    steps = [f for f in filters if f.startswith("exposure=")]
    # 0.5 s at 30 fps is 15 steps; the hold at 0 after it changes nothing.
    assert len(steps) == 15 and "enable='gte(t,0)*lt(t,0.033333)'" in steps[0]
    assert not [f for f in filters if "colortemperature" in f]    # 6500 K is neutral
    assert colorkeys.video_filters("graded", {}, fps=30) == []


def test_the_moving_grade_sits_on_the_grade_and_under_the_finish():
    keys = [{"t": 0, "saturation": 0}, {"t": 1, "saturation": 1}]
    graph = compile_render(_comp({"color_keys": keys, "color": {"saturation": 1.2},
                                  "vignette": 0.3}), MEDIA).graph
    chain = next(c for c in graph.split(";\n") if "eval=frame" in c)
    assert chain.index("eq=saturation=1.2") < chain.index(":eval=frame") < chain.index("vignette")
    overlay = compile_render(_comp({"color_keys": keys}, overlay=True), MEDIA).graph
    ochain = next(c for c in overlay.split(";\n") if "eval=frame" in c)
    assert ochain.index(":eval=frame") < ochain.index("format=rgba")


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_black_and_white_eases_into_colour(tmp_path):
    from PIL import Image

    from fftools import FFMPEG
    src = tmp_path / "bars.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "smptebars=size=320x180:rate=30:duration=2", "-c:v", "libx264", "-preset",
                    "ultrafast", "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0, "out": 2, "color_keys": [
        {"t": 0, "saturation": 0}, {"t": 1, "saturation": 1}]}]
    media = {str(src): {"duration": 2.0, "has_video": True, "has_audio": False, "width": 320,
                        "height": 180, "fps": 30.0, "pix_fmt": "yuv420p", "color": {}}}
    plan = compile_render(comp, media, mode="final", streams="v")
    graph = tmp_path / "g.txt"
    graph.write_text(plan.graph + f";\n[{plan.video_label}]select='eq(n\\,0)+eq(n\\,15)+eq(n\\,45)',"
                     "tile=3x1[strip]")
    args = []
    for opts, path in plan.inputs:
        args += [*opts, "-i", path]
    out = tmp_path / "strip.png"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args, "-filter_complex_script",
                    str(graph), "-map", "[strip]", "-frames:v", "1", str(out)], check=True, timeout=60)
    strip = Image.open(out).convert("RGB")

    def spread(x):                              # how far apart R, G and B are on the yellow bar
        r, g, b = strip.getpixel((x, 40))
        return max(r, g, b) - min(r, g, b)
    first, half, full = spread(70), spread(320 + 70), spread(640 + 70)
    assert first < 12 < half < full
