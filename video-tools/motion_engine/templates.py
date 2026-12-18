"""The motion templates: pages the tool fills from parameters and a brand.

A template is a page of the kit (``kit/templates/<page>``) drawn from the
frame's time, and a list of parameters with their kinds and defaults. The
tool checks the parameters a call gives, merges the brand, and hands both to
the page as ``window.vtParams`` and ``window.vtBrand`` before its scripts
run, with the brand's colours and fonts as CSS variables.

A brand is a ``brand.json`` of the person's own: colours, two fonts, a logo,
the label style and look, and the shade of the looks with no box. A key it
leaves out keeps the house value.

The label track is the step label with many cues: one transparent overlay
for a whole edit, each label timed from a shot of a composition.
"""

import json
import math
import re
from dataclasses import dataclass, field

from motion_engine import page as page_mod

TEMPLATES_DIR = page_mod.KIT_DIR / "templates"

HOUSE_BRAND = {
    "colors": {
        "background": "#0f1115",
        "text": "#ffffff",
        "muted": "#9aa3ad",
        "accent": "#ff7a1a",
        "panel": "rgba(16, 16, 18, 0.86)",
    },
    "fonts": {"display": "inter", "text": "inter"},
    "logo": None,
    "label": {"background": None, "text": None, "accent": None, "radius": 0.22, "bar": False, "look": None},
    "shade": {"color": None, "strength": 0.55, "softness": 0.5, "reach": 1.0},
}
BRAND_MAX_BYTES = 64 * 1024
# The longest clip a template's own text may ask for (render_motion_clip's).
MAX_SECONDS = 120.0

# A colour the way CSS writes one: a hex value, rgb()/rgba()/hsl()/hsla(), or
# a plain name. Anything else could carry more CSS than a colour.
_COLOR = re.compile(r"^(#[0-9a-fA-F]{3,8}|(rgb|rgba|hsl|hsla)\(\s*[0-9.,%\s/deg-]+\)|[a-zA-Z]{3,30})$")
_FONT_NAME = re.compile(r"^[A-Za-z0-9 \-]{1,60}$")


class TemplateError(ValueError):
    """A template, its parameters or a brand the tool cannot use, in words
    for the person who wrote them."""


@dataclass(frozen=True)
class Param:
    """One parameter: its kind (text, number, integer, bool, color, choice,
    point, path, list, object), its default (None when the call must give
    it), and for a list or an object the parameters of each item."""
    name: str
    kind: str
    description: str
    default: object = None
    required: bool = False
    choices: tuple = ()
    low: float | None = None
    high: float | None = None
    max_len: int = 120
    max_items: int = 64
    item: tuple = ()

    def schema(self) -> dict:
        out: dict = {"kind": self.kind, "description": self.description}
        if self.required:
            out["required"] = True
        elif self.default is not None:
            out["default"] = self.default
        if self.choices:
            out["choices"] = list(self.choices)
        if self.low is not None or self.high is not None:
            out["range"] = [self.low, self.high]
        if self.item:
            out["item"] = {p.name: p.schema() for p in self.item}
        return out


@dataclass(frozen=True)
class Template:
    id: str
    title: str
    description: str
    page: str
    duration: float
    params: tuple
    transparent: bool = False
    sample: dict = field(default_factory=dict)

    def schema(self) -> dict:
        return {"template": self.id, "title": self.title, "description": self.description,
                "duration": self.duration, "transparent": self.transparent,
                "params": {p.name: p.schema() for p in self.params}}


_POINT = "a point of the frame as {x, y}, each 0 to 1 from the top left"
_POSITION = Param("position", "choice", "Where the label sits: in the upper third, the lower third, the middle, "
                  "or at its anchor.", "lower-third", choices=("upper-third", "lower-third", "middle", "anchor"))
_LABEL_STYLE = (
    Param("background", "color", "The box's colour. The brand's label colour when left out."),
    Param("text", "color", "The title's colour."),
    Param("accent", "color", "The bar's colour, and the kicker's line's and the bold block's when given."),
    Param("radius", "number", "The corners' roundness, a share of the title's size.", low=0, high=1),
    Param("bar", "bool", "An accent bar at the left edge, in the panel and plain looks. Off unless asked for."),
)
# The shade of the looks with no box: the words' own soft shadows, fading to
# nothing around the letters.
_SHADE = (
    Param("color", "color", "Its colour; the brand's background when left out."),
    Param("strength", "number", "How dark it is at the letters, 0 to 1 (0.55 unless the brand says); 0 turns it "
          "off.", low=0, high=1),
    Param("softness", "number", "0 keeps it close to the letters, 1 spreads it wide and faint (0.5).", low=0,
          high=1),
    Param("reach", "number", "How far it spreads from the letters, a share of the house reach (1).", low=0.25,
          high=3),
)
_SHADE_PARAM_HELP = ("The soft shade of the plain, hairline, kicker and cinema looks, over the brand's: the words' "
                     "own soft shadows, so they read on light or busy footage with no box. Its colour, strength "
                     "(0 turns it off), softness and reach.")
# The looks of a label and a title, from quiet to bold.
LOOKS = ("plain", "hairline", "kicker", "cinema", "panel", "bold")
_LOOK_HELP = ("plain: two lines of type, no box (documentary, interviews). hairline: over a thin rule, the "
              "second line in spaced capitals (brand films). kicker: the second line above, small, in spaced "
              "capitals: a place, a company, a topic (news, explainers). cinema: spaced capitals that close in "
              "slowly (travel, film). panel: a rounded box (product and explainer reels, busy footage). bold: "
              "heavy capitals on a light block (events, sport, social). The kicker's line and the bold block "
              "take the label's accent when the call or the brand names one.")
_BRAND_LABEL = _LABEL_STYLE + (
    Param("look", "choice", "The look of every label and title that names none. " + _LOOK_HELP, choices=LOOKS),
)
_CUE = (
    Param("title", "text", "The label's bold line.", required=True, max_len=80),
    Param("number", "text", "A step number shown before the title, as in '1 · Screen in'.", max_len=8),
    Param("subtitle", "text", "The smaller line under the title.", max_len=100),
    Param("start", "number", "The second the label enters.", low=0),
    Param("end", "number", "The second the label is cut.", low=0),
    Param("shot", "integer", "The composition's shot (0 is the first base clip) whose times the label takes, "
          "instead of start and end.", low=0),
    Param("position", "choice", "This label's place, instead of the track's.",
          choices=("upper-third", "lower-third", "middle", "anchor")),
)

TEMPLATES: dict[str, Template] = {}


def _add(template: Template) -> None:
    TEMPLATES[template.id] = template


_add(Template(
    "step_label", "Step label",
    "A title, an optional step number and a smaller line under it, in one of six looks: a person's name and "
    "role, or a step of a build. It is there on its shot's first frame, comes in within a quarter of a "
    "second in a one-second shot (the panel within a tenth), and is cut with its shot. With cues it is a "
    "label track: one transparent overlay for a whole edit, each cue a label of its own.",
    "step-label.html", 3.0, transparent=True,
    params=(
        Param("title", "text", "The label's bold line (when there are no cues).", max_len=80),
        Param("number", "text", "A step number before the title.", max_len=8),
        Param("subtitle", "text", "The smaller line under the title, such as a person's role.", max_len=100),
        Param("cues", "list", "Labels of a track, each with its own times or its shot.", item=_CUE,
              max_items=200),
        _POSITION,
        Param("anchor", "point", "With position 'anchor': the point the label sits on, " + _POINT + ".",
              {"x": 0.5, "y": 0.8}),
        Param("align", "choice", "Which side of the label sits on its anchor, and how the lines align.",
              "center", choices=("left", "center", "right")),
        Param("pointer", "point", "A point the label points at with a dot and a leader line, " + _POINT + "."),
        Param("lead", "number", "Seconds from a shot's start to its label's entrance.", 0.0, low=0, high=2),
        Param("exit", "choice", "How a label leaves: cut with its shot, or fade in its last 0.15 s.", "cut",
              choices=("cut", "fade")),
        Param("look", "choice", "The label's look; the brand's, or plain, when left out. " + _LOOK_HELP,
              choices=LOOKS),
        Param("style", "object", "The label style, over the brand's.", item=_LABEL_STYLE),
        Param("shade", "object", _SHADE_PARAM_HELP, item=_SHADE),
        Param("size", "number", "The title's size as a share of the frame's shorter side. Left out: 0.07 in a "
              "tall frame, 0.045 in a wide one.", low=0.02, high=0.15),
    ),
    sample={"number": "1", "title": "Screen in", "subtitle": "Waveshare · 1.3 inch"},
))

_add(Template(
    "title", "Title",
    "A big title with an optional subtitle, in one of six looks (the step label's), placed as the step "
    "label is.",
    "title.html", 3.0,
    params=(
        Param("title", "text", "The title.", required=True, max_len=90),
        Param("subtitle", "text", "A line under the title.", max_len=120),
        Param("align", "choice", "Which side of the title sits on its place, and how the lines align.", "center",
              choices=("left", "center", "right")),
        Param("position", "choice", "Where the title sits: the middle, the upper third, the lower third, or at "
              "its anchor.", "middle", choices=("middle", "upper-third", "lower-third", "anchor")),
        Param("anchor", "point", "With position 'anchor': the point the title sits on, " + _POINT + ".",
              {"x": 0.5, "y": 0.5}),
        Param("look", "choice", "The title's look; the brand's, or plain, when left out. " + _LOOK_HELP,
              choices=LOOKS),
        Param("entrance", "choice", "In the plain and panel looks: words rise, words come out of a blur, or whole "
              "lines rise.", "words", choices=("words", "blur", "lines")),
        Param("background", "bool", "Fill the frame with the brand's background. Off: transparent.", True),
        Param("shade", "object", _SHADE_PARAM_HELP + " Over footage only.", item=_SHADE),
    ),
    sample={"title": "Built in one afternoon", "subtitle": "A small desk display"},
))

_add(Template(
    "kinetic_type", "Kinetic type",
    "Short phrases, one after the other, each word arriving in turn; chosen words take the accent colour.",
    "kinetic-type.html", 6.0,
    params=(
        Param("lines", "list", "The phrases, in order.", required=True, max_items=8,
              item=(Param("text", "text", "One phrase.", required=True, max_len=60),)),
        Param("emphasis", "list", "Words shown in the accent colour.", max_items=12,
              item=(Param("word", "text", "A word.", required=True, max_len=30),)),
        Param("align", "choice", "The lines' alignment.", "center", choices=("left", "center")),
        Param("background", "bool", "Fill the frame with the brand's background. Off: transparent.", True),
    ),
    sample={"lines": [{"text": "Not just a screen."}, {"text": "Show anything you want."}],
            "emphasis": [{"word": "anything"}]},
))

_add(Template(
    "callout", "Callout",
    "A ring around a point of the frame, a line drawn out of it and a short text in a box at its end.",
    "callout.html", 3.0, transparent=True,
    params=(
        Param("text", "text", "The callout's line.", required=True, max_len=60),
        Param("subtitle", "text", "A smaller line under it.", max_len=80),
        Param("target", "point", "The point the callout marks, " + _POINT + ".", {"x": 0.5, "y": 0.5}),
        Param("box", "point", "Where the text box sits, " + _POINT + ".", {"x": 0.72, "y": 0.3}),
        Param("at", "number", "The second the callout starts.", 0.2, low=0),
    ),
    sample={"text": "Half-mirror cube", "subtitle": "50% reflective", "target": {"x": 0.42, "y": 0.58},
            "box": {"x": 0.7, "y": 0.3}},
))

_add(Template(
    "bar_chart", "Bar chart",
    "Bars that grow in reading order with their values counting up; one bar can take the accent colour.",
    "bar-chart.html", 5.0,
    params=(
        Param("title", "text", "The chart's title.", max_len=80),
        Param("data", "list", "The bars, in order.", required=True, max_items=12,
              item=(Param("label", "text", "The bar's name.", required=True, max_len=30),
                    Param("value", "number", "The bar's value.", required=True))),
        Param("highlight", "text", "The label of the bar in the accent colour.", max_len=30),
        Param("unit", "text", "A unit after each value, such as '%' or ' h'.", "", max_len=8),
        Param("decimals", "integer", "Decimals of the values.", 0, low=0, high=3),
        Param("source", "text", "A source line under the chart.", max_len=100),
        Param("orientation", "choice", "Bars standing or lying.", "vertical", choices=("vertical", "horizontal")),
        Param("background", "bool", "Fill the frame with the brand's background. Off: transparent.", True),
    ),
    sample={"title": "Hours saved a week", "data": [{"label": "Mon", "value": 3}, {"label": "Tue", "value": 5},
                                                    {"label": "Wed", "value": 8}, {"label": "Thu", "value": 6}],
            "highlight": "Wed", "unit": " h"},
))

_add(Template(
    "line_chart", "Line chart",
    "A line drawn on over its axis, with the last value marked and an optional note on one point.",
    "line-chart.html", 5.0,
    params=(
        Param("title", "text", "The chart's title.", max_len=80),
        Param("points", "list", "The points, in order.", required=True, max_items=60,
              item=(Param("label", "text", "The point's name on the axis.", required=True, max_len=20),
                    Param("value", "number", "The point's value.", required=True))),
        Param("unit", "text", "A unit after the values.", "", max_len=8),
        Param("decimals", "integer", "Decimals of the values.", 0, low=0, high=3),
        Param("note", "text", "A short note.", max_len=60),
        Param("note_at", "text", "The label of the point the note marks; the last point when left out.",
              max_len=20),
        Param("source", "text", "A source line under the chart.", max_len=100),
        Param("background", "bool", "Fill the frame with the brand's background. Off: transparent.", True),
    ),
    sample={"title": "Visitors", "points": [{"label": "Jan", "value": 120}, {"label": "Feb", "value": 180},
                                             {"label": "Mar", "value": 170}, {"label": "Apr", "value": 260}],
            "note": "Launch", "note_at": "Apr"},
))

_add(Template(
    "counter", "Counter",
    "A big number that counts up and stops, with a line under it. Its digits keep their width.",
    "counter.html", 3.0,
    params=(
        Param("value", "number", "The number it counts to.", required=True),
        Param("start", "number", "The number it counts from.", 0),
        Param("prefix", "text", "Text before the number, such as '$'.", "", max_len=6),
        Param("suffix", "text", "Text after the number, such as '%' or 'k'.", "", max_len=8),
        Param("decimals", "integer", "Decimals shown.", 0, low=0, high=3),
        Param("label", "text", "The line under the number.", max_len=60),
        Param("background", "bool", "Fill the frame with the brand's background. Off: transparent.", True),
    ),
    sample={"value": 1250, "suffix": "+", "label": "builds shared"},
))

_add(Template(
    "logo_reveal", "Logo reveal",
    "The logo opens out of a soft mask and settles, then the name and a line come in under it.",
    "logo-reveal.html", 3.0,
    params=(
        Param("logo", "path", "A picture of the logo in the workspace; the brand's logo when left out."),
        Param("name", "text", "The name shown with the logo.", max_len=40),
        Param("tagline", "text", "A line under the name.", max_len=80),
        Param("background", "bool", "Fill the frame with the brand's background. Off: transparent.", True),
    ),
    sample={"name": "OtoDock", "tagline": "Agents for the whole team"},
))

_add(Template(
    "end_card", "End card",
    "A closing card: a title, up to three short lines, a handle and the logo.",
    "end-card.html", 4.0,
    params=(
        Param("title", "text", "The card's first line.", required=True, max_len=60),
        Param("lines", "list", "Short lines under the title.", max_items=3,
              item=(Param("text", "text", "One line.", required=True, max_len=60),)),
        Param("handle", "text", "A handle or an address, shown last.", max_len=60),
        Param("logo", "path", "A picture of the logo in the workspace; the brand's logo when left out."),
        Param("background", "bool", "Fill the frame with the brand's background. Off: transparent, over "
              "footage.", True),
    ),
    sample={"title": "Free files", "lines": [{"text": "Build guide: GitHub"}], "handle": "link in description"},
))

_add(Template(
    "captions_card", "Captions",
    "Captions of two lines at most in the title-safe area, the spoken word marked as it is said.",
    "captions.html", 4.0, transparent=True,
    params=(
        Param("words", "list", "The words with their times, as a transcript gives them.", max_items=400,
              item=(Param("text", "text", "A word.", required=True, max_len=40),
                    Param("start", "number", "Its first second.", required=True, low=0),
                    Param("end", "number", "Its last second.", required=True, low=0))),
        Param("text", "text", "Or a text, spread evenly over the clip when there are no words.", max_len=400),
        Param("look", "choice", "The current word in the accent colour, each word popping in, or lines in a "
              "box.", "highlight", choices=("highlight", "pop", "box")),
        Param("position", "choice", "Where the captions sit.", "lower-third",
              choices=("lower-third", "middle", "upper-third")),
    ),
    sample={"text": "Peel the film, then press the screen in until it clicks."},
))


# What a transparent template is seen over, on the template sheet and in
# check_motion: a dark grey like most footage under a label.
OVERLAY_BACKDROP = "#3a3f47"


# A label track's sidecar, beside it: the cuts it was placed on, so a later
# change of the edit is noticed (validate_composition).
LABELS_SUFFIX = ".labels.json"
_CUT_TOLERANCE_S = 1e-3


def labels_sidecar(call_cuts: list, composition: str, given_range) -> bytes:
    return json.dumps({"composition": composition, "cuts": call_cuts, "range": given_range}).encode("utf-8")


def stale_label_tracks(resolved: dict, timeline: dict) -> list[dict]:
    """A warning for each overlay of the composition that is a label track
    placed on other cuts than the composition has now. Blocking: it reads
    the tracks' sidecars."""
    from pathlib import Path

    from shared import safe_read_bytes
    now = [[shot["start"], shot["end"]] for shot in timeline.get("base", [])]
    found = []
    for t, track in enumerate(resolved.get("tracks", [])):
        if track.get("kind") != "overlay":
            continue
        for c, clip in enumerate(track.get("clips", [])):
            src = clip.get("src")
            if not isinstance(src, str) or not src.startswith("/"):
                continue
            side = Path(src).with_name(Path(src).stem + LABELS_SUFFIX)
            try:
                kept = json.loads(safe_read_bytes(str(side), 1 << 20))
                cuts = kept["cuts"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            same = len(cuts) == len(now) and all(
                abs(a - b) <= _CUT_TOLERANCE_S for was, cut in zip(cuts, now) for a, b in zip(was, cut))
            if not same:
                found.append({"level": "warning", "where": f"tracks[{t}].clips[{c}]",
                              "message": f"the label track {Path(src).name} was placed on other cuts than this "
                                         "composition has now: render it again"})
    return found


def kit_stamp() -> int:
    """The newest change of the template pages: a sheet drawn before it is
    drawn again."""
    return max((f.stat().st_mtime_ns for f in TEMPLATES_DIR.iterdir() if f.is_file()), default=0)


def schemas() -> list[dict]:
    return [template.schema() for template in TEMPLATES.values()]


def template(name: str) -> Template:
    found = TEMPLATES.get(str(name))
    if found is None:
        raise TemplateError(f"there is no template '{name}'. The templates are: {', '.join(TEMPLATES)}.")
    return found


def _check(param: Param, value, where: str):
    """The value checked against its parameter, in the form the page reads."""
    kind = param.kind
    if kind == "text":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = format(value, "g")
        if not isinstance(value, str):
            raise TemplateError(f"{where} is text")
        if len(value) > param.max_len:
            raise TemplateError(f"{where} is longer than {param.max_len} characters")
        return value
    if kind in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise TemplateError(f"{where} is a number")
        if kind == "integer" and value != int(value):
            raise TemplateError(f"{where} is a whole number")
        if (param.low is not None and value < param.low) or (param.high is not None and value > param.high):
            raise TemplateError(f"{where} is {param.low} to {param.high}" if param.high is not None
                                else f"{where} is {param.low} or more")
        return int(value) if kind == "integer" else float(value)
    if kind == "bool":
        if not isinstance(value, bool):
            raise TemplateError(f"{where} is true or false")
        return value
    if kind == "color":
        if not isinstance(value, str) or not _COLOR.match(value.strip()):
            raise TemplateError(f"{where} is a colour, such as #ff7a1a or rgba(0, 0, 0, 0.8)")
        return value.strip()
    if kind == "choice":
        if value not in param.choices:
            raise TemplateError(f"{where} is one of: {', '.join(param.choices)}")
        return value
    if kind == "point":
        if not (isinstance(value, dict) and set(value) == {"x", "y"}):
            raise TemplateError(f"{where} is a point as {{x, y}}, each 0 to 1")
        point = {}
        for axis in ("x", "y"):
            v = value[axis]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not -0.5 <= v <= 1.5:
                raise TemplateError(f"{where}.{axis} is a number near 0 to 1")
            point[axis] = float(v)
        return point
    if kind == "path":
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            raise TemplateError(f"{where} is the path of a file in the workspace")
        return value.strip()
    if kind == "object":
        if not isinstance(value, dict):
            raise TemplateError(f"{where} is an object")
        return _check_all(param.item, value, where)
    if kind == "list":
        if not isinstance(value, list):
            raise TemplateError(f"{where} is a list")
        if len(value) > param.max_items:
            raise TemplateError(f"{where} holds at most {param.max_items} items")
        out = []
        for i, item in enumerate(value):
            if not isinstance(item, dict):
                raise TemplateError(f"{where}[{i}] is an object")
            out.append(_check_all(param.item, item, f"{where}[{i}]"))
        return out
    raise TemplateError(f"{where} has a kind the tool does not know")


def _check_all(params: tuple, given: dict, where: str) -> dict:
    known = {p.name: p for p in params}
    unknown = sorted(set(given) - set(known))
    if unknown:
        raise TemplateError(f"{where} has no parameter {', '.join(repr(u) for u in unknown)}. "
                            f"It has: {', '.join(known)}.")
    out = {}
    for name, param in known.items():
        if given.get(name) is None:
            if param.required:
                raise TemplateError(f"{where}.{name} is required: {param.description}")
            if param.default is not None:
                out[name] = param.default
            continue
        out[name] = _check(param, given[name], f"{where}.{name}")
    return out


def check_params(name: str, given: dict | None) -> dict:
    """The call's parameters for template ``name``, checked, with every
    default filled in. A TemplateError says what is wrong."""
    found = template(name)
    if given is None:
        given = {}
    if not isinstance(given, dict):
        raise TemplateError("params is an object of the template's parameters")
    params = _check_all(found.params, given, "params")
    if name == "step_label" and not params.get("title") and not params.get("cues"):
        raise TemplateError("params needs a title, or cues for a label track")
    if name == "captions_card" and not params.get("words") and not params.get("text"):
        raise TemplateError("params needs words with their times, or a text")
    return params


def parse_brand(raw: bytes | None) -> dict:
    """The brand: the house brand, with what a ``brand.json`` gives over it."""
    brand = json.loads(json.dumps(HOUSE_BRAND))
    if raw is None:
        return brand
    try:
        given = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TemplateError(f"the brand file is not JSON: {exc}") from None
    if not isinstance(given, dict):
        raise TemplateError("the brand file holds one object: colors, fonts, logo, label and shade")
    unknown = sorted(set(given) - set(HOUSE_BRAND))
    if unknown:
        raise TemplateError(f"the brand file has no key {', '.join(repr(u) for u in unknown)}. "
                            "It has: colors, fonts, logo, label, shade.")
    for key, value in (given.get("colors") or {}).items():
        if key not in HOUSE_BRAND["colors"]:
            raise TemplateError(f"the brand's colors have no '{key}'. They are: "
                                f"{', '.join(HOUSE_BRAND['colors'])}.")
        brand["colors"][key] = _check(Param(key, "color", ""), value, f"brand.colors.{key}")
    for key, value in (given.get("fonts") or {}).items():
        if key not in HOUSE_BRAND["fonts"]:
            raise TemplateError("the brand's fonts are 'display' and 'text'")
        if isinstance(value, str) and value.lower().endswith(FONT_FILES):
            brand["fonts"][key] = {"path": _check(Param(key, "path", ""), value, f"brand.fonts.{key}")}
        else:
            brand["fonts"][key] = font_name(value, f"brand.fonts.{key}")
    if given.get("logo") is not None:
        brand["logo"] = _check(Param("logo", "path", ""), given["logo"], "brand.logo")
    label = given.get("label") or {}
    if not isinstance(label, dict):
        raise TemplateError("brand.label is an object")
    brand["label"].update(_check_all(_BRAND_LABEL, label, "brand.label"))
    shade = {} if given.get("shade") is None else given["shade"]
    if not isinstance(shade, dict):
        raise TemplateError("brand.shade is an object: color, strength, softness and reach")
    brand["shade"].update(_check_all(_SHADE, shade, "brand.shade"))
    return brand


# A brand's own font, by its file in the workspace.
FONT_FILES = (".ttf", ".otf", ".woff", ".woff2")


def font_name(value, where: str) -> str | dict:
    """A brand's font by its name: a family of the tool's list (``fonts.py``),
    as its key when the kit carries its files, else as its name; any other
    name is a family to fetch from Google Fonts when the call resolves its
    files (``brand_files``)."""
    import fonts as fonts_mod
    if not isinstance(value, str) or not _FONT_NAME.match(value) or not value.strip():
        raise TemplateError(f"{where} is the name of a font, such as inter, or a font file "
                            f"({', '.join(FONT_FILES)}) in the workspace")
    family = fonts_mod.find(value)
    if family is not None:
        return family.key or family.name
    return {"name": " ".join(value.split()), "where": where}


def _family(name: str) -> str:
    import fonts as fonts_mod
    family = fonts_mod.find(name)
    return family.name if family is not None else name


def _kit_family(name: str) -> bool:
    """A brand's font the kit carries the files of."""
    import fonts as fonts_mod
    family = fonts_mod.find(name)
    return family is not None and family.key == name


def label_cues(params: dict, timeline: dict | None, duration: float, offset: float = 0.0) -> list[dict]:
    """The step label's cues with their seconds in the clip: a cue's own
    start and end, its shot's times, or the whole clip for a single label.

    A shot's label enters ``lead`` seconds after the shot shows and is cut
    when the next shows: in a dissolve both change at its middle, so two
    labels never stand on each other. ``offset`` is where the clip starts in
    the edit (a label track of a stretch, ``range``): a shot's times are
    moved by it, and a cue that ends before the clip is left out. A cue
    that starts at or after the clip's end is refused by name."""
    lead = float(params.get("lead", 0.0))
    cues = params.get("cues") or []
    if not cues:
        return [{"title": params["title"], "number": params.get("number", ""),
                 "subtitle": params.get("subtitle", ""), "start": 0.0, "end": duration}]
    shots = (timeline or {}).get("base", [])
    out = []
    for i, cue in enumerate(cues):
        if cue.get("shot") is not None:
            if timeline is None:
                raise TemplateError(f"params.cues[{i}] names a shot: give the composition its times come from")
            k = cue["shot"]
            if k >= len(shots):
                raise TemplateError(f"params.cues[{i}].shot is {k}, and the composition has "
                                    f"{len(shots)} shots (0 to {len(shots) - 1})")
            start, end = _shown_from(shots, k) + lead - offset, _shown_until(shots, k) - offset
        elif cue.get("start") is not None and cue.get("end") is not None:
            start, end = cue["start"], cue["end"]
        else:
            raise TemplateError(f"params.cues[{i}] needs a shot, or a start and an end")
        if end <= start:
            raise TemplateError(f"params.cues[{i}] ends at {end:.3f} s, before it starts at {start:.3f} s")
        if offset and end <= 0:
            continue
        if start >= duration:
            raise TemplateError(f"params.cues[{i}] ('{cue['title']}') starts at {start + offset:.3f} s, at or "
                                f"after the clip's end ({duration + offset:.3f} s): give a longer duration, or "
                                "leave the cue out")
        item = {k: cue[k] for k in ("title", "number", "subtitle", "position") if k in cue}
        out.append({**item, "start": round(max(0.0, float(start)), 6),
                    "end": round(min(float(end), duration), 6)})
    return out


def _shown_from(shots: list, k: int) -> float:
    """When shot ``k`` shows: its start, or the middle of the dissolve into it."""
    shot = shots[k]
    if k > 0 and shot.get("transition"):
        return (shot["start"] + shots[k - 1]["end"]) / 2
    return shot["start"]


def _shown_until(shots: list, k: int) -> float:
    """When shot ``k`` stops showing: its end, or the middle of the dissolve
    out of it."""
    if k + 1 < len(shots) and shots[k + 1].get("transition"):
        return (shots[k + 1]["start"] + shots[k]["end"]) / 2
    return shots[k]["end"]


def build_page(name: str, params: dict, brand: dict, *, width: int, height: int) -> bytes:
    """The template's page with its parameters, its brand and the brand's
    fonts and colours, ready for the route to serve."""
    found = template(name)
    html = (TEMPLATES_DIR / found.page).read_bytes()
    head = ("<script>window.vtParams=" + _script_json(params) + ";window.vtBrand=" + _script_json(brand)
            + ";</script>" + brand_head(brand, width=width, height=height)).encode("utf-8")
    at = html.find(b"<head>")
    if at < 0:
        raise TemplateError(f"the template page {found.page} has no head")
    at += len(b"<head>")
    return html[:at] + head + html[at:]


def brand_head(brand: dict, *, width: int, height: int) -> str:
    """The brand in a page's head: its fonts' stylesheets and faces, and its
    colours, fonts and label style as CSS variables. A template's page and a
    3D scene's callouts read the same ones."""
    colors = brand["colors"]
    label = brand["label"]
    named = {value for value in brand["fonts"].values() if isinstance(value, str)}
    fonts = {key: value["family"] if isinstance(value, dict) else _family(value)
             for key, value in brand["fonts"].items()}
    sheets = sorted({f"{page_mod.KIT_PREFIX}fonts/{value}/wght.css" for value in named if _kit_family(value)}
                    | {value["css"] for value in brand["fonts"].values() if isinstance(value, dict) and value.get("css")})
    links = "".join(f'<link rel="stylesheet" href="{href}">' for href in sheets)
    faces = "".join(f"@font-face{{font-family:{_css_string(value['family'])};"
                    f"src:url({_css_string(value['path'])});font-display:block}}"
                    for value in brand["fonts"].values() if isinstance(value, dict) and value.get("path"))
    style = faces + (":root{" + "".join(f"--vt-{key}:{value};" for key, value in colors.items())
             + f"--vt-display:{_css_string(fonts['display'])},sans-serif;"
             + f"--vt-text-font:{_css_string(fonts['text'])},sans-serif;"
             + f"--vt-label-bg:{label.get('background') or colors['panel']};"
             + f"--vt-label-text:{label.get('text') or colors['text']};"
             + f"--vt-label-accent:{label.get('accent') or colors['accent']};"
             + f"--vt-label-radius:{float(label['radius'])};--vt-label-bar:{'true' if label['bar'] else 'false'};"
             + "".join(f"--vt-shade-{key}:{float(brand['shade'][key])};" for key in ("strength", "softness", "reach"))
             + (f"--vt-shade-color:{brand['shade']['color']};" if brand["shade"].get("color") else "")
             + (f"--vt-label-look:{label['look']};" if label.get("look") else "")
             + (f"--vt-label-block:{label['accent']};" if label.get("accent") else "")
             + f"--vt-w:{width}px;--vt-h:{height}px;--vt-short:{min(width, height)}px;}}")
    return links + "<style>" + style + "</style>"


def _css_string(value: str) -> str:
    """A CSS string: quoted, its quotes, backslashes and line ends escaped,
    and no '<' (it sits in a style element)."""
    escaped = "".join(f"\\{ord(c):x} " if c in "\"\\\n\r<>" else c for c in str(value))
    return f'"{escaped}"'


def _script_json(value) -> str:
    """JSON safe inside a script element: no '</' closes it early."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


@dataclass
class TemplateCall:
    """A call that names a template: its page, and the clip's size, rate,
    length and transparency, each the call's own or the template's (or the
    composition's, for a label track). ``brand_said`` is the answer's line
    on the brand it used, and ``cuts`` the shots' times a label track was
    placed on (its sidecar keeps them)."""
    html: bytes
    width: int
    height: int
    fps: float
    duration: float
    transparent: bool
    still_at: float
    brand_said: str = ""
    cuts: list | None = None


# The reading rule, the one check_motion holds text to: half a second to
# find the line, and 0.3 s a word (vt-motion.js's times.hold is the same).
READ_BASE_S = 0.5
READ_WORD_S = 0.3


def reading_time(text: str) -> float:
    return READ_BASE_S + READ_WORD_S * len(str(text).split())


_hold = reading_time


def content_duration(name: str, params: dict) -> float:
    """The least length a template's own text needs, so a call that gives no
    duration shows all of it for its reading time (at most the longest clip)."""
    if name == "kinetic_type":
        lines = [str(line["text"]) for line in params.get("lines", [])]
        need = sum(0.11 * (len(line.split()) - 1) + 0.3 + _hold(line) for line in lines)
        need += 0.24 * max(0, len(lines) - 1) + 0.5
    elif name == "captions_card" and params.get("words"):
        need = max(float(word["end"]) for word in params["words"]) + 0.7
    elif name in ("title", "callout"):
        text = " ".join(str(params.get(key) or "") for key in ("title", "text", "subtitle"))
        words = len(text.split())
        need = float(params.get("at") or 0) + 0.11 * max(0, words - 1) + 0.6 + _hold(text) + 0.3
    elif name == "step_label" and not params.get("cues"):
        text = " ".join(str(params.get(key) or "") for key in ("number", "title", "subtitle"))
        need = float(params.get("lead") or 0) + 0.1 + _hold(text)
    else:
        need = 0.0
    return round(min(need, MAX_SECONDS), 2)


async def prepare_call(args: dict, resolve) -> TemplateCall:
    """Everything a template call needs before its browser starts: the
    parameters checked, the brand read, the composition's shots timed, and
    every file the page shows resolved, so none is asked for later."""
    found = template(args.get("template"))
    params = check_params(found.id, args.get("params"))
    brand, brand_said = await _load_brand(args.get("brand"), resolve)
    timeline = project = None
    if args.get("composition"):
        timeline, project = await _composition_timeline(str(args["composition"]), resolve)
    project = project or {}
    offset, stretch = _stretch(args.get("range"), timeline)
    width = int(args.get("width") or project.get("width") or 1920)
    height = int(args.get("height") or project.get("height") or 1080)
    fps = float(args.get("fps") or project.get("fps") or 30)
    duration = float(args.get("duration") or stretch or (timeline["duration"] if timeline else
                                                         max(found.duration, content_duration(found.id, params))))
    transparent = bool(args["transparent"]) if args.get("transparent") is not None else (
        found.transparent or params.get("background") is False)
    cuts = None
    if found.id == "step_label":
        params["cues"] = label_cues(params, timeline, duration, offset)
        if timeline:
            cuts = [[shot["start"], shot["end"]] for shot in timeline["base"]]
    for param in found.params:
        if param.kind == "path" and params.get(param.name):
            params[param.name] = await _shown_file(params[param.name], resolve, f"params.{param.name}")
    await brand_files(brand, resolve)
    html = build_page(found.id, params, brand, width=width, height=height)
    return TemplateCall(html, width, height, fps, duration, transparent, still_at=round(duration * 0.6, 3),
                        brand_said=brand_said, cuts=cuts)


async def brand_files(brand: dict, resolve) -> None:
    """The files a brand shows, its logo and its font files, resolved now:
    the page names each by the place the platform answered."""
    if brand.get("logo"):
        brand["logo"] = await _shown_file(brand["logo"], resolve, "the brand's logo")
    for key, font in brand["fonts"].items():
        if isinstance(font, dict) and font.get("path"):
            font["path"] = await _shown_file(font["path"], resolve, f"the brand's {key} font")
            font["family"] = await _font_family(font["path"], key)
        elif isinstance(font, dict) and font.get("name") and not font.get("css"):
            fetched = await _fetched_font(font["name"], font.get("where", f"brand.fonts.{key}"))
            brand["fonts"][key] = {"name": fetched.name, "css": fetched.css, "family": fetched.name}


async def _fetched_font(name: str, where: str):
    """A brand's font fetched by name from Google Fonts, before the page loads."""
    import fonts as fonts_mod
    try:
        fetched = await fonts_mod.fetch(name)
    except fonts_mod.FontError as exc:
        raise TemplateError(f"{where}: {exc}") from None
    if fetched is None:
        raise TemplateError(f"{where}: the tool has no font '{name}', and Google Fonts has no family of that "
                            f"name. The tool's library: {fonts_mod.library_line()}; or name a font file "
                            f"({', '.join(FONT_FILES)}) in the workspace.")
    return fetched


async def load_brand(path, resolve) -> tuple[dict, str]:
    """``(brand, said)``: the brand a call uses, as a template call reads it
    (``_load_brand``), its files resolved (``brand_files``)."""
    brand, said = await _load_brand(path, resolve)
    await brand_files(brand, resolve)
    return brand, said


def _stretch(given, timeline: dict | None) -> tuple[float, float | None]:
    """``(offset, length)`` of a label track's stretch of the edit
    (``range`` [start, end] in seconds of the composition), or (0, None)."""
    if given is None:
        return 0.0, None
    if timeline is None:
        raise TemplateError("range is a stretch of a composition: give the composition too")
    try:
        start, end = (float(v) for v in given)
    except (TypeError, ValueError):
        raise TemplateError("range is [start, end] in seconds of the composition") from None
    if not 0 <= start < end <= timeline["duration"] + 1e-6:
        raise TemplateError(f"range must lie in the composition, which is {timeline['duration']:.3f} s long, "
                            "with end after start")
    return start, end - start


async def _font_family(container: str, key: str) -> str:
    """The family a brand's font file declares, as the captions read it."""
    import asyncio

    import captions
    try:
        return await asyncio.to_thread(captions.font_file_family, container)
    except captions.CaptionError as exc:
        raise TemplateError(f"the brand's {key} font: {exc}") from None


HOUSE_SAID = "Brand: the house brand (no brand.json in the workspace)."


def _missing(exc: BaseException) -> bool:
    """A file that is not there: the platform's 'not found', or none on disk."""
    return isinstance(exc, FileNotFoundError) or (isinstance(exc, ValueError) and "resolve-path 404" in str(exc))


async def _load_brand(path, resolve) -> tuple[dict, str]:
    """``(brand, said)``: the brand file the call names, or the workspace's
    ``brand.json``, or the house brand when there is no such file; and the
    answer's line on which. Any other failure to read a brand file is said.
    A logo or a font file it names is taken from beside the file."""
    import asyncio
    import posixpath

    from shared import safe_read_bytes

    given = path is not None
    name = str(path) if given else "brand.json"
    try:
        container = await resolve(name)
        raw = await asyncio.to_thread(safe_read_bytes, container, BRAND_MAX_BYTES)
    except (ValueError, OSError) as exc:
        if not given and _missing(exc):
            return parse_brand(None), HOUSE_SAID
        raise TemplateError(f"the brand file {name} could not be read: {exc}") from None
    brand = parse_brand(raw)
    beside = posixpath.dirname(name)
    logo = brand.get("logo")
    if logo and not logo.startswith("/"):
        brand["logo"] = posixpath.join(beside, logo)
    for font in brand["fonts"].values():
        if isinstance(font, dict) and font.get("path") and not font["path"].startswith("/"):
            font["path"] = posixpath.join(beside, font["path"])
    return brand, f"Brand: {name}."


async def _shown_file(path: str, resolve, what: str) -> str:
    """A file a page shows, resolved now: the page names it by the place the
    platform answered, so the route serves it before the first frame."""
    import asyncio

    from shared import safe_kind

    try:
        container = await resolve(path)
    except ValueError as exc:
        raise TemplateError(f"{what} {path} cannot be opened: {exc}") from None
    if (await asyncio.to_thread(safe_kind, container)).kind != "file":
        raise TemplateError(f"{what} {path} is not a file")
    return container


async def _composition_timeline(path: str, resolve) -> tuple[dict, dict]:
    """The composition's shots with their seconds, and its project: read and
    timed by the composition module, as a render reads them."""
    import asyncio

    import composition as comp_mod
    import renderer

    try:
        comp = await asyncio.to_thread(comp_mod.load_composition, await resolve(path))
    except (ValueError, comp_mod.CompositionError) as exc:
        raise TemplateError(f"the composition {path} could not be read: {exc}") from None
    resolved, media_info, issues = await renderer.prepare(comp, resolve)
    errors = [issue for issue in issues if issue.get("level") == "error"]
    if errors:
        raise TemplateError(f"the composition {path} has errors: run validate_composition. The first: "
                            f"{errors[0].get('where', '')} {errors[0].get('message', '')}".strip())
    try:
        timeline = comp_mod.compute_timeline(resolved, media_info)
    except comp_mod.CompositionError as exc:
        raise TemplateError(f"the composition {path} has no timeline: {exc}") from None
    return timeline, dict(comp.get("project") or {})
