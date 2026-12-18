"""The motion templates: their parameters, the brand, and the label track.

A template is a page of the kit filled from parameters the tool checks and a
brand of the person's own. The label track is the step label with one cue a
shot, timed from a composition by the composition module.
"""

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from conftest import HAVE_FFMPEG

import composition as comp_mod
import fftools
import motion
from motion_engine import templates as T
from test_motion_contract import needs_browser


@pytest.fixture(autouse=True)
def _paths_as_given(monkeypatch, tmp_path):
    """Absolute paths as given; a relative one in a workspace of its own,
    where no brand.json is, as the platform answers the session's."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def resolve(path, writing=False):
        return path if str(path).startswith("/") else str(workspace / path)
    monkeypatch.setattr(motion, "_resolve_path", resolve)


# --- parameters ---------------------------------------------------------------------


def test_ten_templates_each_with_a_page_and_a_schema():
    assert list(T.TEMPLATES) == ["step_label", "title", "kinetic_type", "callout", "bar_chart", "line_chart",
                                 "counter", "logo_reveal", "end_card", "captions_card"]
    for schema in T.schemas():
        assert schema["params"] and schema["duration"] > 0
        T.check_params(schema["template"], T.TEMPLATES[schema["template"]].sample)


def test_the_step_labels_parameters_stay_as_lane_t_builds_on_them():
    names = [p.name for p in T.TEMPLATES["step_label"].params]
    assert names[:3] == ["title", "number", "subtitle"]
    assert {"cues", "position", "anchor", "align", "pointer", "style", "size", "exit", "lead", "look",
            "shade"} <= set(names)
    style = next(p for p in T.TEMPLATES["step_label"].params if p.name == "style")
    assert [p.name for p in style.item] == ["background", "text", "accent", "radius", "bar"]


def test_the_title_and_the_label_share_their_looks_their_shade_and_their_places():
    def param(template, name):
        return next(p for p in T.TEMPLATES[template].params if p.name == name)
    for template in ("step_label", "title"):
        assert param(template, "look").choices == T.LOOKS == ("plain", "hairline", "kicker", "cinema", "panel",
                                                              "bold")
        assert [p.name for p in param(template, "shade").item] == ["color", "strength", "softness", "reach"]
        assert param(template, "align").choices == ("left", "center", "right")
        assert set(param(template, "position").choices) == {"upper-third", "lower-third", "middle", "anchor"}
        assert param(template, "anchor").kind == "point"
    title = T.check_params("title", {"title": "x", "position": "anchor", "anchor": {"x": 0.8, "y": 0.3},
                                     "align": "right", "shade": {"strength": 0}})
    assert (title["position"], title["anchor"], title["align"], title["shade"]) == (
        "anchor", {"x": 0.8, "y": 0.3}, "right", {"strength": 0.0})
    assert T.check_params("title", {"title": "x"})["position"] == "middle"


def test_parameters_get_their_defaults_and_numbers_become_text_where_text_is_asked():
    params = T.check_params("step_label", {"title": "Screen in", "number": 1})
    assert params["number"] == "1" and params["position"] == "lower-third" and params["lead"] == 0.0
    assert params["align"] == "center" and "size" not in params and "look" not in params
    assert params["anchor"] == {"x": 0.5, "y": 0.8} and "subtitle" not in params and "shade" not in params


@pytest.mark.parametrize(("name", "given", "said"), [
    ("step_label", {}, "params needs a title, or cues for a label track"),
    ("step_label", {"title": "x", "colour": "red"}, "params has no parameter 'colour'. It has: title,"),
    ("step_label", {"title": "x" * 81}, "params.title is longer than 80 characters"),
    ("step_label", {"title": "x", "anchor": {"x": 3, "y": 0}}, "params.anchor.x is a number near 0 to 1"),
    ("step_label", {"title": "x", "style": {"accent": "red;background:url(x)"}}, "params.style.accent is a colour"),
    ("step_label", {"title": "x", "position": "left"}, "params.position is one of: upper-third,"),
    ("step_label", {"cues": [{"start": 1}]}, "params.cues[0].title is required"),
    ("bar_chart", {"data": [{"label": "a", "value": "3"}]}, "params.data[0].value is a number"),
    ("counter", {"value": float("nan")}, "params.value is a number"),
    ("captions_card", {}, "params needs words with their times, or a text"),
    ("title", {"title": "x", "position": "left"}, "params.position is one of: middle, upper-third, lower-third,"),
    ("title", {"title": "x", "look": "loud"}, "params.look is one of: plain, hairline, kicker, cinema, panel,"),
    ("step_label", {"title": "x", "shade": {"reach": 9}}, "params.shade.reach is 0.25 to 3"),
    ("step_label", {"title": "x", "shade": {"color": "red;x:url(y)"}}, "params.shade.color is a colour"),
    ("nope", {}, "there is no template 'nope'. The templates are: step_label,"),
])
def test_a_parameter_the_template_cannot_use_is_refused_in_words(name, given, said):
    with pytest.raises(T.TemplateError) as refused:
        T.check_params(name, given)
    assert str(refused.value).startswith(said)


# --- the brand ----------------------------------------------------------------------


def test_a_brand_gives_what_it_names_and_keeps_the_house_values_for_the_rest():
    brand = T.parse_brand(json.dumps({"colors": {"accent": "#00aaff"}, "fonts": {"display": "Fraunces"},
                                      "label": {"radius": 0.4}}).encode())
    assert brand["colors"]["accent"] == "#00aaff" and brand["colors"]["text"] == "#ffffff"
    assert brand["fonts"] == {"display": "fraunces", "text": "inter"}
    assert brand["label"]["radius"] == 0.4 and brand["label"]["bar"] is False and brand["label"]["look"] is None
    assert brand["shade"] == {"color": None, "strength": 0.55, "softness": 0.5, "reach": 1.0}
    assert T.parse_brand(None) == T.HOUSE_BRAND
    shaded = T.parse_brand(b'{"shade": {"strength": 0.3, "color": "#102030"}, "label": {"look": "kicker"}}')
    assert shaded["shade"] == {"color": "#102030", "strength": 0.3, "softness": 0.5, "reach": 1.0}
    assert shaded["label"]["look"] == "kicker"


@pytest.mark.parametrize(("raw", "said"), [
    (b"{", "the brand file is not JSON"),
    (b'{"colour": {}}', "the brand file has no key 'colour'"),
    (b'{"colors": {"accent": "url(evil)"}}', "brand.colors.accent is a colour"),
    (b'{"colors": {"shadow": "#000"}}', "the brand's colors have no 'shadow'"),
    (b'{"shade": {"strength": 2}}', "brand.shade.strength is 0 to 1"),
    (b'{"shade": 3}', "brand.shade is an object: color, strength, softness and reach"),
    (b'{"shade": false}', "brand.shade is an object: color, strength, softness and reach"),
    (b'{"label": {"look": "loud"}}', "brand.label.look is one of: plain, hairline, kicker, cinema, panel, bold"),
    (b'{"glow": {}}', "the brand file has no key 'glow'. It has: colors, fonts, logo, label, shade."),
])
def test_a_brand_the_tool_cannot_use_is_refused_in_words(raw, said):
    with pytest.raises(T.TemplateError) as refused:
        T.parse_brand(raw)
    assert str(refused.value).startswith(said)


def test_the_page_carries_the_parameters_the_brand_and_its_fonts_and_no_text_closes_its_script():
    params = T.check_params("step_label", {"title": "</script><script>alert(1)</script>"})
    params["cues"] = T.label_cues(params, None, 3.0)
    brand = T.parse_brand(b'{"fonts": {"display": "fraunces"}, "colors": {"accent": "#00aaff"}}')
    page = T.build_page("step_label", params, brand, width=640, height=360).decode()
    head = page[page.index("<head>"):page.index("</head>")]
    assert head.count("</script>") == 1 + 2  # the tool's own script, and the page's two library tags
    assert "\\u003c/script\\u003e" in head
    assert '<link rel="stylesheet" href="/__kit__/fonts/fraunces/wght.css">' in head
    assert '<link rel="stylesheet" href="/__kit__/fonts/inter/wght.css">' in head
    assert "--vt-accent:#00aaff;" in head and '--vt-display:"Fraunces",sans-serif;' in head
    assert "--vt-short:360px;" in head
    assert "--vt-label-bar:false;" in head and "--vt-shade-strength:0.55;" in head and "--vt-shade-reach:1.0;" in head
    assert "--vt-label-look" not in head and "--vt-label-block" not in head and "--vt-shade-color" not in head
    named = T.parse_brand(b'{"label": {"look": "bold", "accent": "#00aaff"}, "shade": {"color": "#102030"}}')
    head = T.build_page("title", T.check_params("title", {"title": "x"}), named, width=640, height=360).decode()
    assert "--vt-label-look:bold;" in head and "--vt-label-block:#00aaff;" in head
    assert "--vt-shade-color:#102030;" in head


async def _workspace_reader(files: dict):
    """A resolver of the names in ``files``; any other is not found, as the
    platform answers a file that is not there."""
    async def resolve(path, writing=False):
        if path in files:
            return files[path]
        raise ValueError(f"Cannot open '{path}': proxy resolve-path 404: not found")
    return resolve


def test_the_workspaces_brand_json_is_used_and_its_logo_is_taken_from_beside_it(tmp_path):
    (tmp_path / "brand").mkdir()
    (tmp_path / "brand" / "brand.json").write_text('{"logo": "mark.png", "colors": {"accent": "#123456"}}')
    (tmp_path / "brand" / "mark.png").write_bytes(b"\x89PNG")
    (tmp_path / "brand.json").write_text('{"logo": "brand/mark.png", "colors": {"accent": "#654321"}}')
    files = {"brand/brand.json": str(tmp_path / "brand" / "brand.json"),
             "brand/mark.png": str(tmp_path / "brand" / "mark.png"),
             "brand.json": str(tmp_path / "brand.json")}

    async def main(args):
        return await T.prepare_call(args, await _workspace_reader(files))
    named = asyncio.run(main({"template": "step_label", "params": {"title": "Free files"}, "brand": "brand/brand.json"}))
    found = asyncio.run(main({"template": "step_label", "params": {"title": "Free files"}}))
    for call, accent in ((named, "#123456"), (found, "#654321")):
        page = call.html.decode()
        assert f"--vt-accent:{accent};" in page
        assert json.dumps(str(tmp_path / "brand" / "mark.png")) in page
    assert (named.brand_said, found.brand_said) == ("Brand: brand/brand.json.", "Brand: brand.json.")


def test_a_brand_file_the_call_names_and_cannot_read_is_an_error_and_a_missing_default_is_not():
    async def main(args):
        return await T.prepare_call(args, await _workspace_reader({}))
    with pytest.raises(T.TemplateError, match="the brand file mine.json could not be read"):
        asyncio.run(main({"template": "step_label", "params": {"title": "x"}, "brand": "mine.json"}))
    call = asyncio.run(main({"template": "step_label", "params": {"title": "x"}}))
    assert "--vt-accent:#ff7a1a;" in call.html.decode()
    assert call.brand_said == T.HOUSE_SAID


@pytest.mark.parametrize("make", ["folder", "too-big", "refused"])
def test_a_workspace_brand_json_the_tool_cannot_read_is_said_not_ignored(tmp_path, make):
    """Only a brand.json that is not there means the house brand."""
    where = tmp_path / "brand.json"
    files = {"brand.json": str(where)}
    if make == "folder":
        where.mkdir()
    elif make == "too-big":
        where.write_text('{"colors": {"accent": "#123456"}}' + " " * (T.BRAND_MAX_BYTES + 1))
    else:
        files = {}

    async def refusing(path, writing=False):
        raise ValueError(f"Cannot open '{path}': proxy resolve-path 403: outside the agent tree")

    async def main():
        resolve = refusing if make == "refused" else await _workspace_reader(files)
        return await T.prepare_call({"template": "step_label", "params": {"title": "x"}}, resolve)
    with pytest.raises(T.TemplateError, match="the brand file brand.json could not be read"):
        asyncio.run(main())


_FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


@pytest.mark.skipif(not _FONT.exists(), reason="no DejaVu font on this machine")
def test_a_brand_takes_its_own_font_file_by_its_family(tmp_path):
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts" / "ours.ttf").write_bytes(_FONT.read_bytes())
    (tmp_path / "brand.json").write_text('{"fonts": {"display": "fonts/ours.ttf", "text": "inter"}}')
    files = {"brand.json": str(tmp_path / "brand.json"), "fonts/ours.ttf": str(tmp_path / "fonts" / "ours.ttf")}

    async def main():
        return await T.prepare_call({"template": "title", "params": {"title": "Ours"}},
                                    await _workspace_reader(files))
    page = asyncio.run(main()).html.decode()
    assert f'@font-face{{font-family:"DejaVu Sans";src:url("{tmp_path / "fonts" / "ours.ttf"}")' in page
    assert '--vt-display:"DejaVu Sans",sans-serif;' in page
    with pytest.raises(T.TemplateError, match="brand.fonts.display is the name of a font, such as inter, or a font"):
        T.parse_brand(b'{"fonts": {"display": "ours.exe"}}')


def test_a_logo_that_is_not_a_file_stops_the_call_before_any_browser(tmp_path):
    async def main():
        return await T.prepare_call({"template": "logo_reveal", "params": {"logo": "gone.png"}},
                                    await _workspace_reader({"gone.png": str(tmp_path / "gone.png")}))
    with pytest.raises(T.TemplateError, match="params.logo gone.png is not a file"):
        asyncio.run(main())


# --- the label track ----------------------------------------------------------------


def test_a_cue_takes_its_shots_times_and_enters_after_the_lead():
    timeline = {"duration": 3.6, "base": [{"index": 0, "start": 0.0, "end": 1.0},
                                          {"index": 1, "start": 1.0, "end": 2.2},
                                          {"index": 2, "start": 2.2, "end": 3.6}]}
    params = T.check_params("step_label", {"lead": 0.2, "cues": [
        {"shot": 0, "title": "Screen in."}, {"shot": 2, "title": "Head on.", "position": "upper-third"},
        {"start": 0.5, "end": 9.0, "title": "Kept to the clip"}]})
    cues = T.label_cues(params, timeline, 3.6)
    assert cues == [{"title": "Screen in.", "start": 0.2, "end": 1.0},
                    {"title": "Head on.", "position": "upper-third", "start": 2.4, "end": 3.6},
                    {"title": "Kept to the clip", "start": 0.5, "end": 3.6}]
    single = T.label_cues(T.check_params("step_label", {"title": "One"}), None, 2.0)
    assert single == [{"title": "One", "number": "", "subtitle": "", "start": 0.0, "end": 2.0}]


def test_in_a_dissolve_one_label_ends_and_the_next_begins_at_its_middle():
    """Shot 1 dissolves in over 0.5 s (1.5 to 2.0): the labels change at
    1.75, never both at once. A cut changes them on the cut."""
    timeline = {"duration": 4.5, "base": [{"start": 0.0, "end": 2.0, "transition": None},
                                          {"start": 1.5, "end": 3.0, "transition": {"type": "fade"}},
                                          {"start": 3.0, "end": 4.5, "transition": None}]}
    params = T.check_params("step_label", {"cues": [{"shot": i, "title": f"Step {i}"} for i in range(3)]})
    cues = T.label_cues(params, timeline, 4.5)
    assert [(c["start"], c["end"]) for c in cues] == [(0.0, 1.75), (1.75, 3.0), (3.0, 4.5)]


def test_a_stretch_of_the_edit_takes_its_own_cues_placed_at_its_start():
    timeline = {"duration": 300.0, "base": [{"start": 100.0 * i, "end": 100.0 * (i + 1)} for i in range(3)]}
    params = T.check_params("step_label", {"cues": [{"shot": i, "title": f"Step {i}"} for i in range(3)]})
    assert T._stretch([150, 250], timeline) == (150.0, 100.0)
    cues = T.label_cues(params, timeline, 100.0, offset=150.0)
    assert [(c["title"], c["start"], c["end"]) for c in cues] == [("Step 1", 0.0, 50.0), ("Step 2", 50.0, 100.0)]
    with pytest.raises(T.TemplateError, match="range must lie in the composition, which is 300.000 s long"):
        T._stretch([250, 400], timeline)
    with pytest.raises(T.TemplateError, match="range is a stretch of a composition"):
        T._stretch([0, 10], None)


@pytest.mark.parametrize(("cue", "said"), [
    ({"shot": 5, "title": "x"}, "params.cues[0].shot is 5, and the composition has 3 shots (0 to 2)"),
    ({"title": "x"}, "params.cues[0] needs a shot, or a start and an end"),
    ({"start": 2, "end": 1, "title": "x"}, "params.cues[0] ends at 1.000 s, before it starts at 2.000 s"),
    ({"start": 3, "end": 4, "title": "Late"}, "params.cues[0] ('Late') starts at 3.000 s, at or after the clip's "
                                              "end (3.000 s): give a longer duration, or leave the cue out"),
])
def test_a_cue_the_track_cannot_place_is_refused(cue, said):
    timeline = {"duration": 3.0, "base": [{"start": 0, "end": 1}, {"start": 1, "end": 2}, {"start": 2, "end": 3}]}
    with pytest.raises(T.TemplateError) as refused:
        T.label_cues(T.check_params("step_label", {"cues": [cue]}), timeline, 3.0)
    assert str(refused.value) == said
    with pytest.raises(T.TemplateError, match="names a shot: give the composition"):
        T.label_cues(T.check_params("step_label", {"cues": [{"shot": 0, "title": "x"}]}), None, 3.0)


def _alpha_of_box(png: Path, box: tuple) -> float:
    """The mean opacity of a region of a transparent frame, 0 to 255."""
    from PIL import Image
    alpha = Image.open(png).convert("RGBA").crop(box).getchannel("A")
    return sum(alpha.histogram()[v] * v for v in range(256)) / ((box[2] - box[0]) * (box[3] - box[1]))


def _three_shots(tmp_path, lengths=(1.0, 1.2, 1.4), fps=10) -> Path:
    """A composition of three grey shots of 1.0, 1.2 and 1.4 s at 320x180."""
    shots = []
    for i, length in enumerate(lengths):
        clip = tmp_path / f"shot{i}.mp4"
        subprocess.run([fftools.FFMPEG, "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c=gray:s=320x180:r=30:d={length}", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        str(clip)], check=True, timeout=60)
        shots.append({"src": str(clip), "in": 0, "out": length})
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": fps})
    comp["tracks"][0]["clips"] = shots
    comp_mod.save_composition(str(tmp_path / "edit.vproj.json"), comp)
    return tmp_path / "edit.vproj.json"


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_label_track_shows_each_label_in_its_shot_only(tmp_path):
    """Three shots of 1.0, 1.2 and 1.4 s. The first label is there on its
    shot's first frame, faint, whole a tenth of a second later, and cut
    where its shot ends; the second sits in the upper third through its own
    shot; none shows in the last shot, which has no cue."""
    edit = _three_shots(tmp_path)

    async def main():
        call = await T.prepare_call({"template": "step_label", "composition": str(edit),
                                     "params": {"look": "panel", "size": 0.07,
                                                "cues": [{"shot": 0, "title": "Screen in."},
                                                         {"shot": 1, "title": "Head on.", "position": "upper-third"}]}},
                                    motion._resolve_path)
        assert (call.width, call.height, call.fps, call.duration, call.transparent) == (320, 180, 10.0, 3.6, True)
        out = tmp_path / "frames"
        out.mkdir()
        await motion._capture_frames(motion._page_doc(call.html, None), out, 320, 180, call.fps, call.duration,
                                     True, deadline=time.monotonic() + 120)
        return sorted(out.glob("f*.png"))
    frames = asyncio.run(main())
    assert len(frames) == 36
    # Inside each centred box: the lower third's label is about 123 to 143 px
    # down, the upper's 30 to 50.
    lower = [_alpha_of_box(f, (150, 130, 170, 137)) for f in frames]
    upper = [_alpha_of_box(f, (150, 37, 170, 44)) for f in frames]
    # Frame n is t = n / 10. Shot 0 is 0 to 1.0: faint on frame 0, whole from 0.1.
    assert 0 < lower[0] < 150, lower[0]
    assert all(value > 150 for value in lower[1:10]), lower[1:10]
    assert all(value == 0 for value in lower[10:]), lower[10:]
    # Shot 1 is 1.0 to 2.2: its label in the upper third from 1.0, cut at 2.2.
    assert 0 < upper[10] < 150 and all(value > 150 for value in upper[11:22])
    assert all(value == 0 for value in upper[22:]) and all(value == 0 for value in upper[:10])


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_shots_label_is_on_its_cut_frame_at_30_fps(tmp_path):
    """Shot 1 starts on frame 41 at 30 fps, 1.3666... s, which a cue's six
    decimals round up to 1.366667: read as written, the label would show from
    frame 42. Each label shows on the frames its shot's whole frames name, its
    first one faint."""
    edit = _three_shots(tmp_path, lengths=(round(41 / 30, 6), 1.0, 1.0), fps=30)

    async def main():
        call = await T.prepare_call({"template": "step_label", "composition": str(edit),
                                     "params": {"look": "panel", "size": 0.07,
                                                "cues": [{"shot": 1, "title": "Head on."}]}},
                                    motion._resolve_path)
        out = tmp_path / "frames"
        out.mkdir()
        await motion._capture_frames(motion._page_doc(call.html, None), out, 320, 180, call.fps, call.duration,
                                     True, deadline=time.monotonic() + 120)
        return sorted(out.glob("f*.png"))
    frames = asyncio.run(main())
    lower = [_alpha_of_box(f, (150, 130, 170, 137)) for f in frames[38:74]]
    # Frames 38 to 40 hold shot 0 (no label), 41 is the cut, 71 the next cut.
    assert lower[:3] == [0, 0, 0] and lower[3] > 0, lower[:6]
    assert all(value > 0 for value in lower[3:33]) and lower[33:] == [0, 0, 0], lower[30:]


@needs_browser
def test_render_motion_clip_and_render_still_take_a_template(tmp_path):
    out = tmp_path / "label.png"
    text = asyncio.run(motion.handle_render_still({
        "template": "step_label", "params": {"number": "4", "title": "M2 screws + inserts", "look": "panel",
                                             "size": 0.07},
        "width": 640, "height": 360, "output_path": str(out)}))
    assert text.startswith("Rendered still:") and "640x360px" in text and text.endswith(T.HOUSE_SAID)
    assert _alpha_of_box(out, (300, 258, 340, 274)) > 150
    refused = asyncio.run(motion.handle_render_still({
        "template": "step_label", "html": "<p>x</p>", "params": {"title": "x"}, "output_path": str(out)}))
    assert refused == "Error: pass exactly one of html (inline), html_path or template"
    stray = asyncio.run(motion.handle_render_motion_clip({
        "html": "<p>x</p>", "params": {"title": "x"}, "duration": 1, "output_path": str(tmp_path / "x.mp4")}))
    assert stray == "Error: params, brand and composition go with a template"
    wrong = asyncio.run(motion.handle_render_motion_clip({
        "template": "step_label", "params": {"colour": 1}, "output_path": str(tmp_path / "x.mp4")}))
    assert wrong.startswith("Error: params has no parameter 'colour'.")


# --- goldens --------------------------------------------------------------------------
#
# Each template drawn with its sample parameters at four moments, kept as
# numbers: the mean colour of each cell of an 8x4 grid. Each look of the step
# label and of the title (over nothing) is kept once, held, at 320x180 and
# 180x320. The step label is
# kept closer: at 640x360, cropped to its box, a 16x4 grid with each cell's
# spread of light too (a blur shows there), at moments inside its entrance,
# and once more in a test brand. No picture is kept in git. VT_WRITE_GOLDENS=1
# writes the file from today's drawing instead of holding the drawing
# against it; read the pictures before you commit one.

GOLDENS = Path(__file__).with_name("golden_motion_templates.json")
_GOLDEN_SIZE = (320, 180)
_GRID = (8, 4)
_SHARES = (0.0, 0.35, 0.7, 0.95)
_LABEL_SIZE = (640, 360)
_LABEL_CROP = (200, 226, 440, 306)
_LABEL_GRID = (16, 4)
_LABEL_MOMENTS = (0.0, 0.03, 0.06, 0.1, 1.5)
_TEST_BRAND = {"colors": {"accent": "#00e0a0", "panel": "rgba(20, 30, 90, 0.9)"}, "fonts": {"display": "fraunces"},
               "label": {"radius": 0.5}}
# How far a cell's number may move, in levels of 255: text is drawn a
# little differently by another Chromium or on another machine.
_TOLERANCE = 10


def _cells(png: bytes, grid=_GRID, box=None, spread=False) -> list[list[int]]:
    """Each cell's mean RGBA, and with ``spread`` its light's deviation."""
    from io import BytesIO

    from PIL import Image, ImageStat
    picture = Image.open(BytesIO(png)).convert("RGBA")
    if box:
        picture = picture.crop(box)
    cw, ch = picture.width // grid[0], picture.height // grid[1]
    out = []
    for r in range(grid[1]):
        for c in range(grid[0]):
            cell = picture.crop((c * cw, r * ch, (c + 1) * cw, (r + 1) * ch))
            numbers = [round(v) for v in ImageStat.Stat(cell).mean]
            if spread:
                numbers.append(round(ImageStat.Stat(cell.convert("L")).stddev[0]))
            out.append(numbers)
    return out


async def _drawn(name: str, params: dict, size: tuple, moments, resolve, **cells) -> dict[str, list]:
    call = await T.prepare_call({"template": name, "params": params, "width": size[0], "height": size[1]}, resolve)
    frames = {}
    for at in moments:
        png = await motion._capture_still(motion._page_doc(call.html, None), call.width, call.height, at,
                                          call.transparent, 1.0, deadline=time.monotonic() + 60)
        frames[f"{at:.2f}"] = _cells(png, **cells)
    return frames


async def _all_goldens(tmp_path: Path) -> dict:
    plain = await _workspace_reader({})
    templates = {}
    for name, found in T.TEMPLATES.items():
        moments = [round(found.duration * share, 2) for share in _SHARES]
        templates[name] = await _drawn(name, found.sample, _GOLDEN_SIZE, moments, plain)
    sample = T.TEMPLATES["step_label"].sample
    label = await _drawn("step_label", sample, _LABEL_SIZE, _LABEL_MOMENTS, plain, grid=_LABEL_GRID,
                         box=_LABEL_CROP, spread=True)
    (tmp_path / "brand.json").write_text(json.dumps(_TEST_BRAND))
    branded = await _workspace_reader({"brand.json": str(tmp_path / "brand.json")})
    brand = await _drawn("step_label", sample, _LABEL_SIZE, (1.5,), branded, grid=_LABEL_GRID, box=_LABEL_CROP,
                         spread=True)
    looks = {}
    for look in T.LOOKS:
        for size in (_GOLDEN_SIZE, _GOLDEN_SIZE[::-1]):
            key = f"{look} {size[0]}x{size[1]}"
            looks[f"label {key}"] = await _drawn("step_label", {**sample, "look": look}, size, (2.0,), plain)
            looks[f"title {key}"] = await _drawn("title", {**T.TEMPLATES["title"].sample, "look": look,
                                                           "background": False}, size, (2.0,), plain)
    return {"templates": templates, "label": label, "label_brand": brand, "looks": looks}


@needs_browser
def test_each_template_draws_its_golden_frames(tmp_path):
    drawn = asyncio.run(_all_goldens(tmp_path))
    if os.environ.get("VT_WRITE_GOLDENS") == "1":
        GOLDENS.write_text(json.dumps({"size": _GOLDEN_SIZE, "grid": _GRID, "label_size": _LABEL_SIZE,
                                       "label_crop": _LABEL_CROP, "label_grid": _LABEL_GRID, **drawn},
                                      indent=None, separators=(",", ":")) + "\n")
        pytest.skip("the goldens were written")
    kept = json.loads(GOLDENS.read_text())
    assert sorted(kept["templates"]) == sorted(drawn["templates"]), "a template without goldens (VT_WRITE_GOLDENS=1)"
    groups = [(f"{name}", frames, kept["templates"][name]) for name, frames in drawn["templates"].items()]
    groups += [("the step label close", drawn["label"], kept["label"]),
               ("the step label in a test brand", drawn["label_brand"], kept["label_brand"])]
    assert sorted(kept["looks"]) == sorted(drawn["looks"]), "a look without goldens (VT_WRITE_GOLDENS=1)"
    groups += [(name, frames, kept["looks"][name]) for name, frames in drawn["looks"].items()]
    for name, frames, want in groups:
        assert sorted(frames) == sorted(want), name
        for at, cells in frames.items():
            worst = max(abs(a - b) for cell, golden in zip(cells, want[at]) for a, b in zip(cell, golden))
            assert worst <= _TOLERANCE, f"{name} at {at} s moved {worst} levels from its golden"


def _label_still(tmp_path, at=1.5, **params):
    """The sample step label at 640x360, its RGBA rows."""
    from PIL import Image
    out = tmp_path / f"label-{at}.png"
    text = asyncio.run(motion.handle_render_still({
        "template": "step_label", "params": {**T.TEMPLATES["step_label"].sample, **params}, "width": 640,
        "height": 360, "at": at, "output_path": str(out)}))
    assert text.startswith("Rendered still:"), text
    return Image.open(out).convert("RGBA")


def _orange(picture) -> int:
    """How many pixels are the house accent's orange."""
    return sum(1 for r, g, b, a in picture.getdata() if a > 100 and r > 200 and 80 < g < 160 and b < 80)


@needs_browser
def test_the_panel_look_is_a_round_box_with_no_bar_and_a_light_line_unless_a_bar_is_asked_for(tmp_path):
    picture = _label_still(tmp_path, look="panel", size=0.07)
    alpha = picture.getchannel("A")
    x0, y0, x1, y1 = alpha.point(lambda v: 255 if v > 100 else 0).getbbox()
    # The corner's radius is about 5 px here: a pixel inside it on the top row
    # is clear, where a square box's top row is whole.
    top = y0 + 1
    edge = alpha.getpixel(((x0 + x1) // 2, top))
    assert edge > 200 and alpha.getpixel((x0 + 1, top)) < edge - 100, (alpha.getpixel((x0 + 1, top)), edge)
    # No orange anywhere: no bar, and the line under the title is light.
    assert _orange(picture) == 0
    lower = picture.crop((x0, (y0 + 2 * y1) // 3, x1, y1))
    light = [r for r, g, b, a in lower.getdata() if a > 230 and abs(r - g) < 12 and abs(g - b) < 12 and r > 170]
    assert len(light) >= 20, len(light)
    # Asked for, the bar is about 2.1 px wide: its accent, summed across the
    # columns it covers, is near two full columns (a hairline gives one).
    barred = _label_still(tmp_path, at=1.4, look="panel", size=0.07, style={"bar": True})
    x0, y0, x1, y1 = barred.getchannel("A").point(lambda v: 255 if v > 100 else 0).getbbox()
    middle = (y0 + y1) // 2
    ink = sum(max(0, barred.getpixel((x, middle))[0] - 16) / (255 - 16) for x in range(x0, x0 + 30))
    assert ink >= 1.8 and _orange(barred) >= 20, ink


@needs_browser
def test_a_long_label_wraps_inside_the_title_safe_area_and_passes_the_check(tmp_path):
    """63 characters at 9:16: the label wraps on balanced lines and stays in
    the middle 80% of the frame."""
    from motion_engine import check as C
    title = "Hologram for Claude limits and the tiny screen that shows them"
    text = asyncio.run(C.handle_check_motion({"template": "step_label", "params": {"title": title}, "width": 720,
                                              "height": 1280, "duration": 2, "output_path": str(tmp_path / "s.png")}))
    assert "Outside the" not in text, text


def test_a_single_labels_length_follows_its_text():
    nine = "one two three four five six seven eight nine"
    assert T.content_duration("step_label", T.check_params("step_label", {"title": nine})) == pytest.approx(
        0.1 + T.reading_time(nine))
    assert T.content_duration("step_label", T.check_params("step_label", {"title": "Hi"})) < 3.0


def test_the_reading_rule_is_the_same_in_the_kit():
    """vt-motion.js holds text as long as check_motion asks."""
    import re
    js = (T.page_mod.KIT_DIR / "vt-motion.js").read_text()
    base, word = re.search(r"hold: \(text\) => ([0-9.]+) \+ ([0-9.]+) \*", js).groups()
    assert (float(base), float(word)) == (T.READ_BASE_S, T.READ_WORD_S)
    from motion_engine import check as C
    assert C.reading_time is T.reading_time


@needs_browser
def test_the_list_gives_each_templates_parameters_and_one_picture_kept_for_the_next_call(monkeypatch):
    import base64
    from io import BytesIO

    from PIL import Image
    monkeypatch.setattr(motion, "_SHEETS", {})
    picture, text = asyncio.run(motion.handle_list_motion_templates({}))
    listed = json.loads(text.text)["templates"]
    assert [entry["template"] for entry in listed] == list(T.TEMPLATES)
    assert Image.open(BytesIO(base64.b64decode(picture.data))).size[0] == 4 * 320
    drawn = []
    real = motion._template_picture

    async def counted(*args):
        drawn.append(args[0])
        return await real(*args)
    monkeypatch.setattr(motion, "_template_picture", counted)
    again, _ = asyncio.run(motion.handle_list_motion_templates({}))
    assert again.data == picture.data and drawn == []
    one, text = asyncio.run(motion.handle_list_motion_templates({"template": "counter"}))
    assert [entry["template"] for entry in json.loads(text.text)["templates"]] == ["counter"]
    assert drawn == ["counter"] * 4
    assert Image.open(BytesIO(base64.b64decode(one.data))).size[0] == 2 * 320
    assert asyncio.run(motion.handle_list_motion_templates({"template": "nope"})).startswith(
        "Error: there is no template 'nope'.")


def test_a_template_with_more_text_than_its_length_holds_runs_longer_unless_a_duration_is_given():
    lines = [{"text": "one two three four"}, {"text": "five six seven"}, {"text": "eight nine"}]
    need = T.content_duration("kinetic_type", T.check_params("kinetic_type", {"lines": lines}))
    assert need == pytest.approx(0.33 + 0.3 + 1.7 + 0.22 + 0.3 + 1.4 + 0.11 + 0.3 + 1.1 + 0.48 + 0.5)
    words = [{"text": "w", "start": i * 0.5, "end": i * 0.5 + 0.4} for i in range(14)]
    assert T.content_duration("captions_card", T.check_params("captions_card", {"words": words})) == 7.6
    assert T.content_duration("counter", T.check_params("counter", {"value": 3})) == 0.0

    async def main(args):
        return await T.prepare_call(args, await _workspace_reader({}))
    long = asyncio.run(main({"template": "kinetic_type", "params": {"lines": lines}}))
    short = asyncio.run(main({"template": "kinetic_type", "params": {"lines": lines[:1]}}))
    given = asyncio.run(main({"template": "kinetic_type", "params": {"lines": lines}, "duration": 2}))
    assert (long.duration, short.duration, given.duration) == (pytest.approx(need), 6.0, 2.0)


def test_the_list_says_the_parameters_when_its_picture_cannot_be_drawn(monkeypatch):
    from mcp.types import TextContent
    monkeypatch.setattr(motion, "_SHEETS", {})

    async def no_turn(*args):
        raise RuntimeError("no capture turn came within the call's time")
    monkeypatch.setattr(motion, "_template_picture", no_turn)
    answer = asyncio.run(motion.handle_list_motion_templates({}))
    assert isinstance(answer, TextContent)
    told = json.loads(answer.text)
    assert [entry["template"] for entry in told["templates"]] == list(T.TEMPLATES)
    assert told["sheet"] == "The picture of the templates could not be drawn: no capture turn came within the call's time"
    assert told["brand"] == T.HOUSE_SAID


def test_the_list_keeps_its_last_few_sheets_and_shows_one_templates_entrance(monkeypatch):
    from PIL import Image
    monkeypatch.setattr(motion, "_SHEETS", {})
    moments = []

    async def drawn(name, params, brand, at):
        moments.append(at)
        return Image.new("RGBA", (48, 27))
    monkeypatch.setattr(motion, "_template_picture", drawn)
    for name in list(T.TEMPLATES)[:6]:
        asyncio.run(motion.handle_list_motion_templates({"template": name}))
    assert len(motion._SHEETS) == motion._SHEETS_KEPT
    assert moments[0] == motion._ENTRANCE_MOMENT == 0.05 and moments[1] == round(3.0 * 0.35, 2)


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_label_track_keeps_its_cuts_and_validate_composition_warns_when_they_moved(tmp_path, monkeypatch):
    import project
    import shared
    monkeypatch.setattr(project, "_resolve_path", motion._resolve_path)
    monkeypatch.setattr(shared, "_resolve_path", motion._resolve_path)
    edit = _three_shots(tmp_path)
    track = tmp_path / "labels.webm"
    text = asyncio.run(motion.handle_render_motion_clip({
        "template": "step_label", "composition": str(edit), "output_path": str(track),
        "params": {"cues": [{"shot": 0, "title": "Screen in."}]}}))
    assert text.startswith("Rendered motion clip"), text
    kept = json.loads((tmp_path / f"labels{T.LABELS_SUFFIX}").read_text())
    assert kept["cuts"] == [[0.0, 1.0], [1.0, 2.2], [2.2, 3.6]] and kept["composition"] == str(edit)
    comp = comp_mod.load_composition(str(edit))
    comp["tracks"].append({"kind": "overlay", "clips": [{"src": str(track), "start": 0}]})
    comp_mod.save_composition(str(edit), comp)
    same = asyncio.run(project.handle_validate_composition({"path": str(edit)}))
    assert "was placed on other cuts" not in same, same
    comp["tracks"][0]["clips"][0]["out"] = 0.8
    comp_mod.save_composition(str(edit), comp)
    moved = asyncio.run(project.handle_validate_composition({"path": str(edit)}))
    assert "the label track labels.webm was placed on other cuts than this composition has now: render it again" \
        in moved


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
def test_a_label_tracks_sidecar_is_announced_right_after_its_clip(tmp_path, monkeypatch):
    """A session on a paired computer gets a file the tool writes only when
    the tool announces it: the sidecar is announced as its clip is."""
    import shared
    monkeypatch.setattr(shared, "_resolve_path", motion._resolve_path)
    edit = _three_shots(tmp_path)
    track = tmp_path / "labels.webm"

    async def captured(doc, out_dir, *a, **kw):
        return 36, 36, []
    monkeypatch.setattr(motion, "_capture_frames", captured)

    async def encode(frames_dir, fps, fmt, transparent, background, width, height, out, **kw):
        Path(out).write_bytes(b"clip")
    monkeypatch.setattr(motion, "_encode", encode)

    async def unread(path):
        raise fftools.FFmpegError("not probed in this test")
    monkeypatch.setattr(motion, "probe", unread)
    announced = []

    async def notify(path):
        announced.append(path)
        return True
    monkeypatch.setattr(motion, "_notify_file_written", notify)
    text = asyncio.run(motion.handle_render_motion_clip({
        "template": "step_label", "composition": str(edit), "output_path": str(track),
        "params": {"cues": [{"shot": 0, "title": "Screen in."}]}}))
    assert text.startswith("Rendered motion clip"), text
    side = tmp_path / f"labels{T.LABELS_SUFFIX}"
    assert announced == [str(track), str(side)]
    assert json.loads(side.read_text())["cuts"] == [[0.0, 1.0], [1.0, 2.2], [2.2, 3.6]]


# --- the looks, the shade and the place -------------------------------------------------
#
# Every number here is read from a still the tool draws (render_still), over
# nothing: the label or the title alone, its RGBA as the overlay carries it.


def _still(tmp_path, template: str, params: dict, size=(640, 360), at=2.5, **call):
    """A template drawn at ``at`` seconds of a 4-second clip, as RGBA."""
    from PIL import Image
    out = tmp_path / f"still-{len(list(tmp_path.glob('still-*.png')))}.png"
    text = asyncio.run(motion.handle_render_still({
        "template": template, "params": params, "width": size[0], "height": size[1], "at": at, "duration": 4,
        "output_path": str(out), **call}))
    assert text.startswith("Rendered still:"), text
    return Image.open(out).convert("RGBA")


def _ink(picture, threshold=128):
    """The box of the pixels more opaque than ``threshold``: the words, and
    a label's box or blocks."""
    return picture.getchannel("A").point(lambda v: 255 if v > threshold else 0).getbbox()


def _bands(picture) -> list[tuple[int, int]]:
    """The rows of the inked box that hold words, as runs (top, bottom)."""
    x0, y0, x1, y1 = _ink(picture)
    alpha = picture.getchannel("A")
    runs, start = [], None
    for y in range(y0, y1 + 1):
        inked = y < y1 and any(alpha.getpixel((x, y)) > 128 for x in range(x0, x1))
        if inked and start is None:
            start = y
        if not inked and start is not None:
            runs.append((start, y))
            start = None
    return runs


_NAME = {"title": "Maria Papadopoulou", "subtitle": "Head of Product", "align": "left"}


@needs_browser
@pytest.mark.parametrize("look", T.LOOKS)
def test_each_look_draws_its_own_shape(tmp_path, look):
    picture = _still(tmp_path, "step_label", {**_NAME, "look": look})
    x0, y0, x1, y1 = _ink(picture)
    crop = picture.crop((x0, y0, x1, y1))
    pixels = list(crop.getdata())
    solid = sum(1 for p in pixels if p[3] > 200) / len(pixels)
    if look == "panel":
        assert solid > 0.85, solid
        return
    if look == "bold":
        white = sum(1 for r, g, b, a in pixels if a > 240 and min(r, g, b) > 235) / len(pixels)
        dark = sum(1 for r, g, b, a in pixels if a > 240 and max(r, g, b) < 60) / len(pixels)
        assert white > 0.3 and dark > 0.03, (white, dark)
        return
    # The four quiet looks: words on the picture, no box under them.
    assert solid < 0.45, solid
    bands = _bands(picture)
    if look == "hairline":
        # A thin rule as wide as the words, between the name and the role:
        # rows opaque nearly all across (the words' rows are not, between
        # their letters only the shade is).
        alpha = crop.getchannel("A")
        rows = [y for y in range(crop.height)
                if sum(1 for x in range(crop.width) if alpha.getpixel((x, y)) > 160) > 0.85 * crop.width]
        assert rows and max(rows) - min(rows) <= 3, rows
        assert any(b < min(rows) + y0 for _, b in bands) and any(t > max(rows) + y0 for t, _ in bands), (rows, bands)
    elif look == "kicker":
        # The small line above the name.
        assert len(bands) == 2 and bands[0][1] - bands[0][0] < 0.7 * (bands[1][1] - bands[1][0]), bands
    elif look == "plain":
        assert len(bands) == 2 and bands[0][1] - bands[0][0] > bands[1][1] - bands[1][0], bands
    else:
        # The spaced capitals close in: the name is wider early than late.
        early = _ink(_still(tmp_path, "step_label", {"title": "Maria Papadopoulou", "look": "cinema"}, at=0.6))
        late = _ink(_still(tmp_path, "step_label", {"title": "Maria Papadopoulou", "look": "cinema"}, at=3.6))
        assert early[2] - early[0] > (late[2] - late[0]) * 1.04, (early, late)


def _halo(picture, reach=90) -> list[int]:
    """The alpha along the middle of the name, from just past its last
    letter outwards: the shade alone."""
    x0, y0, x1, y1 = _ink(picture)
    bands = _bands(picture)
    y = (bands[0][0] + bands[0][1]) // 2
    alpha = picture.getchannel("A")
    return [alpha.getpixel((x, y)) for x in range(x1 + 2, min(picture.width, x1 + 2 + reach))]


@needs_browser
def test_the_shade_is_the_words_own_soft_shadow_fading_to_nothing_and_set_as_asked(tmp_path):
    name = {"title": "Maria Papadopoulou", "align": "left", "look": "plain"}
    halo = _halo(_still(tmp_path, "step_label", name))
    # There, darkest by the letters, falling with no step to nothing.
    assert halo[0] > 5, halo[:6]
    assert all(b <= a + 2 for a, b in zip(halo, halo[1:])), halo
    assert max(a - b for a, b in zip(halo, halo[1:])) <= 8, halo
    assert halo[-1] <= 2, halo[-6:]
    gone = lambda values: next((i for i, v in enumerate(values) if v <= 2), len(values))  # noqa: E731
    # Strength 0 turns it off, in the call or in the brand.
    assert max(_halo(_still(tmp_path, "step_label", {**name, "shade": {"strength": 0}}))) == 0
    (tmp_path / "brand.json").write_text('{"shade": {"strength": 0}}')
    branded = _still(tmp_path, "step_label", name, brand=str(tmp_path / "brand.json"))
    assert max(_halo(branded)) == 0
    # Reach widens it, softness spreads it out, colour colours it.
    wide = _halo(_still(tmp_path, "step_label", {**name, "shade": {"reach": 2}}), reach=180)
    assert gone(wide) >= 1.5 * gone(halo), (gone(wide), gone(halo))
    soft = _halo(_still(tmp_path, "step_label", {**name, "shade": {"softness": 1}}))
    crisp = _halo(_still(tmp_path, "step_label", {**name, "shade": {"softness": 0}}))
    assert sum(soft[:12]) > 1.3 * sum(crisp[:12]), (soft[:12], crisp[:12])
    red = _still(tmp_path, "step_label", {**name, "shade": {"color": "#ff0000"}})
    x0, y0, x1, y1 = _ink(red)
    beside = [red.getpixel((x, (y0 + y1) // 2)) for x in range(x1 + 2, x1 + 14)]
    assert all(r > g + 100 and r > b + 100 for r, g, b, a in beside if a > 4) and any(a > 4 for *_, a in beside)
    # The title carries the same shade over footage, and none on its own background.
    title = {"title": "Stories", "look": "plain", "background": False, "align": "left"}
    assert _halo(_still(tmp_path, "title", title))[0] > 5
    assert max(_halo(_still(tmp_path, "title", {**title, "shade": {"strength": 0}}))) == 0


@needs_browser
def test_a_label_is_48px_at_1080p_in_a_wide_frame_and_its_lower_third_clears_the_apps_band_in_a_tall_one(tmp_path):
    """Inter's capitals are 0.727 of its size: an H of a wide 960x540 label
    is 0.045 x 540 x 0.727 = 17.7 px tall, of a tall 540x960 one 0.07 x 540 x
    0.727 = 27.5 px. The lower third sits at 74% of a wide frame and at 60%
    of a tall one, above the band the apps cover."""
    for size, cap, middle in (((960, 540), 17.7, 0.74 * 540), ((540, 960), 27.5, 0.6 * 960)):
        x0, y0, x1, y1 = _ink(_still(tmp_path, "step_label", {"title": "H", "shade": {"strength": 0}}, size=size))
        assert abs((y1 - y0) - cap) <= 1.5, (size, y1 - y0)
        assert abs((y0 + y1) / 2 - middle) <= 6, (size, (y0 + y1) / 2)


@needs_browser
def test_a_caption_card_ends_above_the_apps_band_in_a_tall_frame(tmp_path):
    """The card's lower third ends at 75% of a tall frame, as burned-in
    captions do, out of the band the apps cover; a wide frame's ends at 86%."""
    words = [{"text": t, "start": 0.3 * i, "end": 0.3 * i + 0.25} for i, t in enumerate(["Press", "the", "screen"])]
    for size, end in (((540, 960), 0.75), ((960, 540), 0.86)):
        x0, y0, x1, y1 = _ink(_still(tmp_path, "captions_card", {"words": words}, size=size, at=1.5))
        assert (end - 0.03) * size[1] <= y1 <= end * size[1], (size, y1)


@needs_browser
def test_a_title_takes_the_labels_places_its_anchor_and_its_side(tmp_path):
    base = {"title": "Stories", "look": "plain", "background": False, "shade": {"strength": 0}}
    size = (960, 540)
    x0, y0, x1, y1 = _ink(_still(tmp_path, "title", base, size=size))
    assert abs((x0 + x1) / 2 - 480) <= 6 and abs((y0 + y1) / 2 - 270) <= 8, (x0, y0, x1, y1)
    right = {**base, "position": "anchor", "anchor": {"x": 0.8, "y": 0.3}, "align": "right"}
    x0, y0, x1, y1 = _ink(_still(tmp_path, "title", right, size=size))
    assert abs(x1 - 768) <= 6 and abs((y0 + y1) / 2 - 162) <= 8, (x0, y0, x1, y1)
    left = {**base, "position": "anchor", "anchor": {"x": 0.2, "y": 0.7}, "align": "left"}
    x0, y0, x1, y1 = _ink(_still(tmp_path, "title", left, size=size))
    assert abs(x0 - 192) <= 6 and abs((y0 + y1) / 2 - 378) <= 8, (x0, y0, x1, y1)
    # Past the edge it is held inside the title-safe area.
    edge = {**base, "position": "anchor", "anchor": {"x": 0.99, "y": 0.5}, "align": "left"}
    assert _ink(_still(tmp_path, "title", edge, size=size))[2] <= 0.9 * 960 + 2
    # The step label at the same anchor and side stands where the title does.
    label = {"title": "Stories", "position": "anchor", "anchor": {"x": 0.8, "y": 0.3}, "align": "right",
             "shade": {"strength": 0}}
    assert abs(_ink(_still(tmp_path, "step_label", label, size=size))[2] - 768) <= 6


@needs_browser
def test_greek_capitals_drop_their_accents_in_every_look_that_sets_capitals(tmp_path):
    from PIL import ImageChops
    for look in ("bold", "hairline", "kicker"):
        accented = _still(tmp_path, "step_label", {"title": "Ελένη", "subtitle": "Αρχιτέκτονας, Αθήνα", "look": look})
        bare = _still(tmp_path, "step_label", {"title": "Ελένη", "subtitle": "ΑΡΧΙΤΕΚΤΟΝΑΣ, ΑΘΗΝΑ", "look": look})
        worst = max(ImageChops.difference(accented, bare).getextrema(), key=lambda band: band[1])[1]
        assert worst <= 2, (look, worst)


@needs_browser
def test_the_kickers_line_and_the_bold_block_are_white_unless_a_label_colour_is_named(tmp_path):
    def kicker_line(picture):
        top, bottom = _bands(picture)[0]
        x0, _, x1, _ = _ink(picture)
        words = [p for p in picture.crop((x0, top, x1, bottom)).getdata() if p[3] > 230]
        return [sum(p[i] for p in words) / len(words) for i in range(3)]

    kicker = {**_NAME, "look": "kicker"}
    assert min(kicker_line(_still(tmp_path, "step_label", kicker))) > 225
    r, g, b = kicker_line(_still(tmp_path, "step_label", {**kicker, "style": {"accent": "#00aaff"}}))
    assert b > 200 and r < 80, (r, g, b)
    (tmp_path / "brand.json").write_text('{"label": {"accent": "#00aaff"}}')
    r, g, b = kicker_line(_still(tmp_path, "step_label", kicker, brand=str(tmp_path / "brand.json")))
    assert b > 200 and r < 80, (r, g, b)
    # The house accent alone names no label colour: still white.
    (tmp_path / "accent.json").write_text('{"colors": {"accent": "#00aaff"}}')
    assert min(kicker_line(_still(tmp_path, "step_label", kicker, brand=str(tmp_path / "accent.json")))) > 225

    def block(picture):
        x0, y0, x1, y1 = _ink(picture)
        left = picture.crop((x0, y0, x0 + 4, y0 + 6))
        return [sum(p[i] for p in left.getdata()) / (4 * 6) for i in range(3)]

    bold = {**_NAME, "look": "bold"}
    assert min(block(_still(tmp_path, "step_label", bold))) > 235
    r, g, b = block(_still(tmp_path, "step_label", bold, brand=str(tmp_path / "brand.json")))
    assert b > 200 and r < 60, (r, g, b)


@needs_browser
def test_a_brand_sets_the_look_of_every_label_and_title_that_names_none(tmp_path):
    (tmp_path / "brand.json").write_text('{"label": {"look": "panel"}}')
    picture = _still(tmp_path, "step_label", _NAME, brand=str(tmp_path / "brand.json"))
    crop = picture.crop(_ink(picture))
    assert sum(1 for p in crop.getdata() if p[3] > 200) / (crop.width * crop.height) > 0.85
    (tmp_path / "bold.json").write_text('{"label": {"look": "bold"}}')
    title = _still(tmp_path, "title", {"title": "Stories", "background": False}, brand=str(tmp_path / "bold.json"))
    crop = title.crop(_ink(title))
    assert sum(1 for r, g, b, a in crop.getdata() if a > 240 and min(r, g, b) > 235) / (crop.width * crop.height) > 0.3
    # A look the call names goes over the brand's.
    plain = _still(tmp_path, "step_label", {**_NAME, "look": "plain"}, brand=str(tmp_path / "brand.json"))
    crop = plain.crop(_ink(plain))
    assert sum(1 for p in crop.getdata() if p[3] > 200) / (crop.width * crop.height) < 0.45


@needs_browser
@pytest.mark.parametrize("look", T.LOOKS)
def test_check_motion_finds_nothing_in_a_title_or_a_label_of_each_look(tmp_path, look):
    from motion_engine import check as C
    calls = [("title", {"title": "Stories of the street", "subtitle": "A short documentary", "background": False}),
             ("title", {"title": "Η πόλη που δεν κοιμάται", "subtitle": "Αθήνα τη νύχτα", "background": False,
                        "position": "lower-third", "align": "left"}),
             ("step_label", {"title": "Maria Papadopoulou", "subtitle": "Head of Product, Lumen Labs"})]
    for template, params in calls:
        for size in ((960, 540), (540, 960)):
            text = asyncio.run(C.handle_check_motion({
                "template": template, "params": {**params, "look": look}, "width": size[0], "height": size[1],
                "duration": 3, "output_path": str(tmp_path / f"{template}-{size[0]}.png")}))
            assert "No problems found." in text, (template, size, text)


@needs_browser
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")
@pytest.mark.parametrize("look", ["plain", "hairline"])
def test_a_label_track_in_the_quiet_default_look_is_in_by_a_quarter_of_its_shot_and_cut_with_it(tmp_path, look):
    """The three shots of the label track's test: each label shows on its
    shot's first frame, is whole by 0.2 s (a quarter of a one-second shot,
    which caps even hairline's 0.4 s), and is gone on the next shot's first
    frame."""
    edit = _three_shots(tmp_path)

    async def main():
        call = await T.prepare_call({"template": "step_label", "composition": str(edit),
                                     "params": {"look": look, "cues": [{"shot": 0, "title": "Screen in."},
                                                         {"shot": 1, "title": "Head on.", "position": "upper-third"}]}},
                                    motion._resolve_path)
        out = tmp_path / "frames"
        out.mkdir()
        await motion._capture_frames(motion._page_doc(call.html, None), out, 320, 180, call.fps, call.duration,
                                     True, deadline=time.monotonic() + 120)
        return sorted(out.glob("f*.png"))
    frames = asyncio.run(main())
    # The words' band in each third, wide enough for the label and its shade.
    lower = [_alpha_of_box(f, (100, 122, 220, 145)) for f in frames]
    upper = [_alpha_of_box(f, (100, 28, 220, 52)) for f in frames]
    assert lower[0] > 0 and lower[2] >= 0.97 * lower[8] > 0, lower[:10]
    assert all(value == 0 for value in lower[10:]), lower[10:]
    assert upper[10] > 0 and upper[12] >= 0.97 * upper[20] > 0, upper[10:22]
    assert all(value == 0 for value in upper[22:]) and all(value == 0 for value in upper[:10])


def _cut_frame_reading(picture) -> tuple[float, float, int, float]:
    """A label's width (its pixels over alpha 20), the sum of its alpha, its
    peak, and the spread of its light (a blur lowers it)."""
    from PIL import ImageStat
    alpha = picture.getchannel("A")
    box = alpha.point(lambda v: 255 if v > 20 else 0).getbbox()
    cover, peak = _coverage(picture)
    spread = ImageStat.Stat(picture.convert("L").crop(box)).stddev[0] if box else 0.0
    return (box[2] - box[0] if box else 0), cover, peak, spread


@needs_browser
@pytest.mark.parametrize("look", T.LOOKS)
def test_a_label_is_on_its_cut_frame_and_the_panel_starts_small_faint_and_readable(tmp_path, look):
    """At 0.8 of its size and a third of its strength, under a blur of 0.12 of
    its title, the panel's cut frame reads as an empty frame in a 9:16 reel.
    Every look shows on its cut frame, hairline's rule over half drawn. The
    panel starts at three quarters of its size and half its strength under a
    light blur, readable, and is whole two frames later at 24 fps."""
    params = {**_NAME, "look": look}
    width, cover, peak, spread = _cut_frame_reading(_still(tmp_path, "step_label", params, size=(540, 960), at=2.0))
    cut = _cut_frame_reading(_still(tmp_path, "step_label", params, size=(540, 960), at=0.0))
    assert cut[1] >= 0.05 * cover, (cut[1] / cover)
    if look != "panel":
        return
    assert 0.70 <= cut[0] / width <= 0.79 and 0.42 <= cut[2] / peak <= 0.6, (cut[0] / width, cut[2] / peak)
    assert 0.75 * spread <= cut[3] <= 0.92 * spread, cut[3] / spread
    later = _cut_frame_reading(_still(tmp_path, "step_label", params, size=(540, 960), at=2 / 24))
    assert later[0] >= 0.98 * width and later[1] >= 0.97 * cover, (later[0] / width, later[1] / cover)


@needs_browser
def test_the_end_cards_panel_has_no_bar_unless_the_brands_label_asks_for_one(tmp_path):
    card = {"title": "Free files", "lines": [{"text": "Build guide: GitHub"}], "background": False}

    def bar(picture):
        x0, y0, x1, y1 = _ink(picture)
        edge = picture.crop((x0, y0, x0 + (x1 - x0) // 5, y1))
        return _orange(edge)
    assert bar(_still(tmp_path, "end_card", card)) == 0
    (tmp_path / "brand.json").write_text('{"label": {"bar": true}}')
    assert bar(_still(tmp_path, "end_card", card, brand=str(tmp_path / "brand.json"))) >= 20


def _coverage(picture) -> tuple[float, int]:
    """The sum of a frame's alpha and its peak: words out of a blur, faded
    or still masked read lower on both."""
    alpha = picture.getchannel("A")
    return float(sum(v * n for v, n in enumerate(alpha.histogram()))), max(alpha.getdata())


@needs_browser
@pytest.mark.parametrize(("template", "look", "within"), [
    ("step_label", "plain", 0.3), ("step_label", "kicker", 0.3), ("step_label", "bold", 0.15),
    ("step_label", "hairline", 0.3), ("step_label", "cinema", 0.45), ("step_label", "panel", 0.15),
    ("title", "plain", 0.7), ("title", "kicker", 0.75), ("title", "bold", 0.45), ("title", "hairline", 0.9),
    ("title", "cinema", 0.65)])
def test_a_label_or_a_title_is_whole_as_fast_as_professionals_bring_text_in(tmp_path, template, look, within):
    """Measured labels are whole within 0.1 s of their cut and animated
    changes take 0.13 to 0.3 s: a label held three seconds is in by a
    quarter of a second (hairline and cinema by 0.4 s), a title's words by
    their stagger and as much again."""
    params = ({**_NAME, "look": look} if template == "step_label" else
              {"title": "Stories of the street", "subtitle": "A short documentary", "background": False,
               "look": look})
    whole, peak = _coverage(_still(tmp_path, template, params, at=2.0))
    early, early_peak = _coverage(_still(tmp_path, template, params, at=within))
    # Cinema's capitals keep closing in after they are in: their shadows
    # meet a little more each second.
    least = 0.95 if look == "cinema" else 0.97
    assert least <= early / whole <= 1.03 and early_peak >= 0.97 * peak, (early / whole, early_peak, peak)
