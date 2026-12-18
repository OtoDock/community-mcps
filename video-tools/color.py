"""Color grading: per-clip/global grade specs → ffmpeg filters, the built-in
look library (recipes baked to .cube LUTs at image build), and the colour
management that makes the timeline a Rec.709 pipeline.

A grade spec is a dict:
  {"input": {"matrix": "bt2020nc", "primaries": "bt2020", "transfer": "hlg",
             "range": "tv"},                      # declare the SOURCE colorimetry
   "convert": "hlg->rec709",                      # technical conversion into 709
   "exposure": 0.3, "brightness": 0.0, "contrast": 1.06, "saturation": 1.05,
   "gamma": 1.0, "temperature": 5800,
   "curves": {"all": [[0,0],[0.5,0.52],[1,1]], "r": ..., "g": ..., "b": ...}
             or {"preset": "increase_contrast"},
   "lut": "teal-orange" | "looks/x.cube" | ["tech.cube", {"lut": "filmic",
          "strength": 0.6}],                      # chain, per-entry strength
   "strength": 0.7,                               # mix of the creative grade
   "clarity": 0.4, "sharpness": 0.3,              # cas / unsharp, after the LUTs
   "correct": true}                               # the clip's own correction

Order in the chain (the compiler enforces it): input tag → convert →
correction → match → hand grade → LUT chain → [strength mix] → clarity →
sharpness. `input`, `convert`, the correction and `match` are technical
transforms and never take part in the mix.

`correct` (true, false or an amount 0–1) turns on a video clip's own
correction (colormatch.correction_recipe), measured on its frames. On
``project.color`` it is the default of every footage clip on the base track;
an overlay clip is corrected only when its own grade asks. Absent
everywhere, nothing is corrected.

The project's grade (``project.color``: its correction default, hand grade,
looks, clarity and sharpness) reaches FOOTAGE only, never the graphics on
top: a colourist grades the picture, not a label, a logo or an end card. A
video clip is footage unless the tool made it (``render_motion_clip``,
``render_scene``: their files carry ``MADE_COMMENT``) or it is a GIF. A
still is footage when it is a photo: no alpha, not an SVG. A fill never is.
A clip's own ``footage`` (true or false) overrides all of that.

The look library is OURS: every .cube is generated from the numeric recipes
below — nothing third-party is redistributed (most "free LUT" packs are
free-to-use, not free-to-redistribute).
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from fftools import _COLR_NAMES
from shared import own_folder

# A colour that ffmpeg's filter graph carries as written: a hex value (# or 0x,
# then 3, 6 or 8 digits) or a name of letters only, each with an optional
# @opacity. Nothing else can reach a graph, where any other character could
# add text to it.
_COLOUR = re.compile(r"^(?:(?:#|0x)(?P<hex>[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})"
                     r"|(?P<name>[A-Za-z]{1,40}))(?P<alpha>@(?:\d+(?:\.\d+)?|\.\d+))?$")


def is_colour(value) -> bool:
    return isinstance(value, str) and bool(_COLOUR.match(value.strip()))


def graph_colour(value: str) -> str:
    """A colour in ffmpeg's own form (``0xRRGGBB``, a name), or ValueError."""
    m = _COLOUR.match((value or "").strip()) if isinstance(value, str) else None
    if not m:
        raise ValueError(f"not a colour: {value!r}")
    alpha = m.group("alpha") or ""
    if m.group("name"):
        return m.group("name") + alpha
    hexv = m.group("hex")
    if len(hexv) == 3:
        hexv = "".join(ch * 2 for ch in hexv)
    return "0x" + hexv + alpha


LOOKS_DIR = os.environ.get("VIDEO_TOOLS_LOOKS_DIR", "/app/looks")
own_folder(LOOKS_DIR)

_CURVES_PRESETS = {
    "color_negative", "cross_process", "darker", "increase_contrast",
    "lighter", "linear_contrast", "medium_contrast", "negative",
    "strong_contrast", "vintage",
}

_SPEC_BOUNDS = {
    "exposure": (-3.0, 3.0),
    "brightness": (-0.5, 0.5),
    "contrast": (0.3, 2.0),
    "saturation": (0.0, 2.5),
    "gamma": (0.4, 2.5),
    "temperature": (2000, 12000),
}
# 0–1 taste knobs (strength = grade mix, clarity = cas, sharpness = unsharp).
_UNIT_KEYS = ("strength", "clarity", "sharpness")
# "match" (shot color-matching) is validated in composition.py and compiled
# from the renderer-generated LUT — to_filters ignores it by design.
_SPEC_KEYS = (set(_SPEC_BOUNDS) | set(_UNIT_KEYS)
              | {"curves", "lut", "match", "input", "convert", "correct", "footage"})

# The comment the tool writes into every clip it makes (motion graphics, 3D):
# such a clip is a graphic, and the project's grade passes it by.
MADE_COMMENT = "made by OtoDock video-tools"
# The grade keys that are no grade of the project's own.
_NOT_A_GRADE = ("correct", "footage")


def made_by_tool(tags) -> bool:
    """Whether a file's container tags (ffprobe's ``format.tags``) say the
    tool made it."""
    return any(str(k).lower() == "comment" and str(v) == MADE_COMMENT
               for k, v in (tags or {}).items())


# Pixel formats with an alpha plane (a palette may carry one too): a still
# in one is a graphic, a logo or a cut-out, never a photo.
_ALPHA_PREFIXES = ("rgba", "bgra", "argb", "abgr", "ya8", "ya16", "yuva", "gbrap", "pal8")


def is_footage(clip: dict, media_info: dict) -> bool:
    """Whether the project's grade reaches a clip: its own ``footage`` key;
    else a video clip the tool did not make, or a still that is a photo."""
    spec = clip.get("color") if isinstance(clip.get("color"), dict) else {}
    if isinstance(spec.get("footage"), bool):
        return spec["footage"]
    path = clip.get("src") or clip.get("image")
    if not path:
        return False
    entry = media_info.get(path) or {}
    if entry.get("made"):
        return False
    if clip.get("src"):
        return True
    pix = str(entry.get("pix_fmt") or "")
    return entry.get("codec") != "svg" and not pix.startswith(_ALPHA_PREFIXES)


def project_grade(spec) -> dict | None:
    """The project's own grade, for each footage clip: its spec without the
    keys that are no grade (None when nothing in it changes a picture)."""
    if not isinstance(spec, dict):
        return None
    grade = {k: v for k, v in spec.items() if k not in _NOT_A_GRADE}
    if not to_filters(grade) and not lut_entries(grade) and not sharpen_filters(grade):
        return None
    return grade


def correct_amount(value) -> float:
    """``correct``'s value → the correction's amount 0–1 (true is 1, false
    and absent 0). Raises ValueError on anything else."""
    if value is None or value is False:
        return 0.0
    if value is True:
        return 1.0
    if isinstance(value, (int, float)) and 0.0 <= float(value) <= 1.0:
        return float(value)
    raise ValueError("color.correct must be true, false or an amount 0–1")


def clip_correction(clip: dict, project: dict, track_kind: str, footage: bool = True) -> float:
    """How much of its own correction a clip gets: its grade's ``correct``,
    else (on the base track, footage only) the project's. Video clips and
    stills (a photo is corrected once, as a still); never a fill."""
    if not isinstance(clip, dict) or not (clip.get("src") or clip.get("image")):
        return 0.0
    spec = clip.get("color") if isinstance(clip.get("color"), dict) else {}
    if "correct" in spec:
        return correct_amount(spec["correct"])
    proj = (project or {}).get("color")
    if track_kind == "video" and footage and isinstance(proj, dict):
        return correct_amount(proj.get("correct"))
    return 0.0


# ---------------------------------------------------------------------------
# Colour management: source tagging, the timeline contract, conversions
# ---------------------------------------------------------------------------
#
# The timeline is Rec.709 / limited range. Every media chain declares its
# source colorimetry at the head (setparams) so that every RGB conversion
# downstream — lut3d, curves, exposure, colortemperature, keying, the gbrp
# transitions — decodes with the right matrix; the canvas-fit scale converts
# matrix/range into 709/limited for real; and each chain ends pinned as 709 so
# folds see uniform properties and the encoder writes a truthful VUI + colr.
# Measured: an untagged HD source is otherwise decoded with the 601
# matrix, and a setparams pin after the conversion point only relabels.

INPUT_KEYS = ("matrix", "primaries", "transfer", "range")

# Friendly names → ffmpeg setparams/zscale enum names.
_MATRIX_ALIASES = {
    "bt709": "bt709", "709": "bt709", "rec709": "bt709",
    "bt2020nc": "bt2020nc", "bt2020": "bt2020nc", "2020": "bt2020nc",
    "rec2020": "bt2020nc", "bt2020c": "bt2020c",
    "bt470bg": "bt470bg", "601": "bt470bg", "bt601": "bt470bg",
    "smpte170m": "smpte170m", "fcc": "fcc", "ycgco": "ycgco",
}
_PRIMARIES_ALIASES = {
    "bt709": "bt709", "709": "bt709", "rec709": "bt709",
    "bt2020": "bt2020", "2020": "bt2020", "rec2020": "bt2020",
    "bt470bg": "bt470bg", "601": "bt470bg", "bt601": "bt470bg",
    "smpte170m": "smpte170m", "bt470m": "bt470m", "film": "film",
    "smpte431": "smpte431", "smpte432": "smpte432", "p3": "smpte432",
    "dci-p3": "smpte431", "display-p3": "smpte432",
}
_TRANSFER_ALIASES = {
    "bt709": "bt709", "709": "bt709", "rec709": "bt709",
    "arib-std-b67": "arib-std-b67", "hlg": "arib-std-b67",
    "smpte2084": "smpte2084", "pq": "smpte2084", "st2084": "smpte2084",
    "smpte170m": "smpte170m", "601": "smpte170m", "bt601": "smpte170m",
    "iec61966-2-1": "iec61966-2-1", "srgb": "iec61966-2-1",
    "linear": "linear", "bt2020-10": "bt2020-10", "bt2020-12": "bt2020-12",
    "bt470m": "bt470m", "gamma22": "bt470m", "bt470bg": "bt470bg",
    "gamma28": "bt470bg",
}
_RANGE_ALIASES = {
    "tv": "tv", "limited": "tv", "mpeg": "tv",
    "pc": "pc", "full": "pc", "jpeg": "pc",
}
_ALIASES = {"matrix": _MATRIX_ALIASES, "primaries": _PRIMARIES_ALIASES,
            "transfer": _TRANSFER_ALIASES, "range": _RANGE_ALIASES}

# ffprobe reports these stream fields; the compiler maps them onto INPUT_KEYS.
PROBE_FIELDS = {"matrix": "color_space", "primaries": "color_primaries",
                "transfer": "color_transfer", "range": "color_range"}
# The names ffprobe prints for each field, a closed list: a field it calls
# 'unknown' or 'reserved' is none of them.
_PROBE_NAMES = {key: frozenset(names.values()) for key, names in _COLR_NAMES.items()}
_PROBE_NAMES["range"] = frozenset({"tv", "pc"})

# The timeline: what every base chain and the composited tail are pinned to.
OUTPUT_TAGS = {"matrix": "bt709", "primaries": "bt709", "transfer": "bt709",
               "range": "tv"}
# Explicit conversion point (canvas fit / fill generation): matrix + range
# into the timeline space — a no-op for 709/limited sources, a real
# conversion for 601-tagged or full-range ones.
OUTPUT_MATRIX_OPTS = "out_color_matrix=bt709:out_range=tv"

_SETPARAMS_KEY = {"matrix": "colorspace", "primaries": "color_primaries",
                  "transfer": "color_trc", "range": "range"}

# Transfer values that are SDR — a convert request on these is a mistake.
SDR_TRANSFERS = frozenset({"bt709", "smpte170m", "bt470bg", "bt470m",
                           "iec61966-2-1", "bt2020-10", "bt2020-12"})
HDR_TRANSFERS = {"arib-std-b67": "HLG", "smpte2084": "PQ"}

# Conversions into the timeline space. A preset carries the source tags it
# implies (an explicit `input` overrides per key) and the filter chain.
#
# hlg->rec709: zscale to display-linear with HLG's 1000-nit reference OOTF
# (npl=1000 puts HLG code 1.0 at linear 1.0), then anchor BT.2408 reference
# white — HLG 75 % = 203 nits — at SDR white: +2.30 EV (1000/203 = 4.926×),
# a Möbius knee (linear below 0.5, soft roll-off to the 4.926 signal peak)
# so highlights above reference white keep detail instead of clipping, then
# 709 primaries/transfer, limited range. Measured: HLG 100/75/50/25 % → SDR
# Y 235/209/139/78; 50 % grey survives an SDR→HLG→SDR round trip exactly.
#
# pq->rec709: PQ is absolute, so the same anchor is one zscale option —
# `npl=203` puts 203 nits at linear 1.0 (measured: a pure scale, PQ
# 100/203/1000/10000 nits → 0.49/1.00/4.95/49.26; the `exposure` filter is
# capped at ±3 EV, so the +5.62 EV step could not be one atom anyway). The
# knee spans the whole PQ range (peak 49.26 = 10000/203) so no signal ever
# clips: 100/203/1000/10000 nits → SDR Y 179/211/231/235, everything under
# ~100 nits is linear and SDR 50 % grey survives SDR→PQ→SDR exactly. HLG
# keeps its exposure step because its OOTF gamma depends on npl.
CONVERT_PRESETS = {
    "hlg->rec709": {
        "input": {"matrix": "bt2020nc", "primaries": "bt2020",
                  "transfer": "arib-std-b67", "range": "tv"},
        "filters": [
            "zscale=t=linear:npl=1000",
            "format=gbrpf32le",
            "zscale=p=bt709",
            "exposure=exposure=2.3",
            "tonemap=tonemap=mobius:param=0.5:peak=4.926:desat=0",
            "zscale=t=bt709:m=bt709:r=tv",
            "format=yuv420p",
        ],
    },
    "pq->rec709": {
        "input": {"matrix": "bt2020nc", "primaries": "bt2020",
                  "transfer": "smpte2084", "range": "tv"},
        "filters": [
            "zscale=t=linear:npl=203",
            "format=gbrpf32le",
            "zscale=p=bt709",
            "tonemap=tonemap=mobius:param=0.5:peak=49.26:desat=0",
            "zscale=t=bt709:m=bt709:r=tv",
            "format=yuv420p",
        ],
    },
}
# The preset that matches a probe verdict (HDR_TRANSFERS value → name).
CONVERT_FOR = {"HLG": "hlg->rec709", "PQ": "pq->rec709"}


def normalize_input(spec) -> dict:
    """A user `input` object → {key: ffmpeg enum name} for the keys given.
    Raises ValueError on an unknown key or value."""
    if not isinstance(spec, dict):
        raise ValueError("color.input must be an object with matrix / "
                         "primaries / transfer / range")
    unknown = set(spec) - set(INPUT_KEYS)
    if unknown:
        raise ValueError(f"unknown color.input keys {sorted(unknown)} "
                         f"(accepted: {list(INPUT_KEYS)})")
    out: dict[str, str] = {}
    for key, raw in spec.items():
        if raw is None:
            continue
        name = str(raw).strip().lower()
        table = _ALIASES[key]
        if name not in table:
            raise ValueError(
                f"color.input.{key} '{raw}' is not a known value — accepted: "
                + ", ".join(sorted(set(table))))
        out[key] = table[name]
    return out


def default_tags(height) -> dict:
    """Player convention for an untagged source: 601 up to SD, 709 above
    (and when the height is unknown)."""
    try:
        sd = 0 < int(height or 0) <= 576
    except (TypeError, ValueError):
        sd = False
    if sd:
        return {"matrix": "bt470bg", "primaries": "bt470bg",
                "transfer": "smpte170m", "range": "tv"}
    return dict(OUTPUT_TAGS)


def probe_tags(probe_color) -> dict:
    """ffprobe's stream colour fields → {key: value} for the KNOWN fields
    only: a value reaches a graph when it is a name ffprobe prints for that
    field (``_PROBE_NAMES``), and any other counts as unknown, as ffprobe's
    own 'unknown' does."""
    out: dict[str, str] = {}
    for key, field in PROBE_FIELDS.items():
        val = str((probe_color or {}).get(field) or (probe_color or {}).get(key) or "").lower()
        if val in _PROBE_NAMES[key]:
            out[key] = val
    return out


def head_tags(spec, probe_color, height) -> dict:
    """The colour properties a media chain must DECLARE at its head.

    Explicit `input` keys always win. A `convert` preset supplies the rest of
    its implied source tags (zscale needs a fully known input). Otherwise
    only the fields the probe reports UNKNOWN are declared, with the player
    default — tagged fields already arrive on the decoded frames.
    """
    spec = spec if isinstance(spec, dict) else {}
    explicit = normalize_input(spec["input"]) if spec.get("input") else {}
    convert = spec.get("convert")
    if convert:
        tags = dict(CONVERT_PRESETS[convert]["input"])
        tags.update(explicit)
        return tags
    known = probe_tags(probe_color)
    defaults = default_tags(height)
    tags = {k: defaults[k] for k in INPUT_KEYS if k not in known}
    tags.update(explicit)
    return tags


def tag_filter(tags: dict) -> str:
    """{matrix, primaries, transfer, range} → one `setparams=` atom ('' when
    there is nothing to declare)."""
    parts = [f"{_SETPARAMS_KEY[k]}={tags[k]}" for k in INPUT_KEYS if tags.get(k)]
    return "setparams=" + ":".join(parts) if parts else ""


OUTPUT_PIN = tag_filter(OUTPUT_TAGS)


def convert_filters(spec) -> list[str]:
    name = (spec or {}).get("convert") if isinstance(spec, dict) else None
    if not name:
        return []
    return list(CONVERT_PRESETS[name]["filters"])


def sharpen_filters(spec) -> list[str]:
    """clarity (contrast-adaptive, halo-free) → sharpness (classic 5x5 USM,
    luma only). Both run AFTER every LUT and at the render canvas — the
    compiler places them after the canvas fit and the grade mix."""
    out: list[str] = []
    clarity = float((spec or {}).get("clarity") or 0)
    if clarity > 0:
        out.append(f"cas=strength={_fmt(clarity)}")
    sharp = float((spec or {}).get("sharpness") or 0)
    if sharp > 0:
        out.append(f"unsharp=5:5:{_fmt(1.5 * sharp)}:5:5:0")
    return out


def grade_strength(spec) -> float:
    s = (spec or {}).get("strength") if isinstance(spec, dict) else None
    return 1.0 if s is None else min(1.0, max(0.0, float(s)))


# ---------------------------------------------------------------------------
# edit_video: the one-shot ops' colour contract
# ---------------------------------------------------------------------------
#
# A one-shot op has no `color` field, so the source alone decides: an SDR
# source joins the Rec.709/limited space exactly like a composition clip —
# head tag, a real matrix/range conversion where needed, `format=yuv420p`,
# the 709 pin — while an HDR (HLG/PQ) or BT.2020 source keeps its
# colorimetry and bit depth untouched. edit_video never tone-maps; a
# mislabelled 709 file would be worse than the tagged 10-bit file an op
# writes for such a source.

# ffprobe matrix names → the scale filter's option names.
_SCALE_MATRIX = {"bt709": "bt709", "bt470bg": "bt601", "smpte170m": "smpte170m",
                 "bt2020nc": "bt2020", "bt2020c": "bt2020", "fcc": "fcc",
                 "smpte240m": "smpte240m"}


def effective_tags(probe_color, height) -> dict:
    """What a source's frames MEAN to a player: the probe's known tags over
    the convention defaults for the unknown ones (all four keys)."""
    tags = default_tags(height)
    tags.update(probe_tags(probe_color))
    return tags


def keeps_source_space(tags: dict) -> bool:
    """HDR (HLG/PQ) or wide-gamut (BT.2020) sources are never squeezed into
    the 709 space by a one-shot op."""
    return (tags.get("transfer") in HDR_TRANSFERS
            or tags.get("primaries") == "bt2020")


@dataclass(frozen=True)
class EditContract:
    """The colour atoms of one edit_video op, from the source's probe."""
    head: str          # declares the fields the probe left unknown ('' if none)
    source: dict       # effective source tags
    target: dict       # tags the output is pinned to
    keep: bool         # HDR / wide-gamut pass-through
    scale_opts: str    # options for the op's OWN scale ('' in pass-through)
    convert: str       # no-size-change conversion for ops without a scale ('')
    pin: str           # the setparams tail
    cv2_return: tuple  # cv2-decoded SDR RGB → the source's YUV, relabelled (cut_out's alpha file)

    def tail(self, has_scale: bool = False) -> list[str]:
        """Atoms that end a re-encoding mp4 chain: the conversion when the
        op has no scale to carry it, the web-safe 8-bit pin for SDR, the
        colour pin."""
        out = [self.convert] if self.convert and not has_scale else []
        if not self.keep:
            out.append("format=yuv420p")
        out.append(self.pin)
        return out

    def scale(self, expr: str) -> str:
        """`scale=<expr>` carrying the conversion options."""
        return f"scale={expr}:{self.scale_opts}" if self.scale_opts else f"scale={expr}"


def edit_contract(probe_color, height) -> EditContract:
    known = probe_tags(probe_color)
    source = effective_tags(probe_color, height)
    keep = keeps_source_space(source)
    target = dict(source) if keep else dict(OUTPUT_TAGS)
    needs_convert = (not keep and (source["matrix"], source["range"])
                     != (OUTPUT_TAGS["matrix"], OUTPUT_TAGS["range"]))
    # cv2 honours a file's tags and falls back to 601/limited when there are
    # none (measured) — return through exactly that matrix so untouched
    # pixels land back on the source values.
    cv2_matrix = (_SCALE_MATRIX.get(known["matrix"], "bt709")
                  if "matrix" in known else "bt601")
    cv2_range = known.get("range", "tv")
    return EditContract(
        head=tag_filter(head_tags(None, probe_color, height)),
        source=source,
        target=target,
        keep=keep,
        scale_opts="" if keep else OUTPUT_MATRIX_OPTS,
        convert=f"scale={OUTPUT_MATRIX_OPTS}" if needs_convert else "",
        pin=tag_filter(target),
        cv2_return=(f"scale=out_color_matrix={cv2_matrix}:out_range={cv2_range}",
                    tag_filter(source)),
    )


# ---------------------------------------------------------------------------
# HDR for a pass that only looks, and for x264
# ---------------------------------------------------------------------------


def light_table(transfer: str | None):
    """The 256 levels an HDR picture's brightness is seen at by a search
    made for SDR pictures (faces, a tracked box): HDR's reference white
    lands at SDR's, as ``CONVERT_PRESETS`` puts it. None for an SDR one.
    Measured on faces: without it YuNet's score in PQ falls from 0.83 to
    0.77, with it to 0.81."""
    import numpy as np

    code = np.arange(256) / 255.0
    if transfer == "smpte2084":
        root = code ** (1 / 78.84375)
        nits = 10000 * (np.maximum(root - 0.8359375, 0) / (18.8515625 - 18.6875 * root)) ** (1 / 0.1593017578125)
    elif transfer == "arib-std-b67":
        scene = np.where(code <= 0.5, code ** 2 / 3, (np.exp((code - 0.55991073) / 0.17883277) + 0.28466892) / 12)
        nits = 1000 * scene ** 1.2
    else:
        return None
    white = nits / 203
    white = np.where(white <= 0.5, white, 1 - 0.5 * np.exp(1 - white / 0.5))
    return np.rint(255 * white ** (1 / 2.2)).astype(np.uint8)


_CHROMA_PLACES = {"left": 0, "center": 1, "topleft": 2, "top": 3, "bottomleft": 4, "bottom": 5}


def x264_hdr(vs: dict, frame: dict) -> list[str]:
    """x264's options for what an HDR source says beside its tags: where its
    colour samples sit (``vs``, its stream) and its brightness
    (``frame``, its first picture, ``fftools.first_frame``)."""
    from fractions import Fraction

    def in_steps(value, step: int) -> int:
        return round(Fraction(str(value)) * step)

    words = []
    place = _CHROMA_PLACES.get(vs.get("chroma_location"))
    if place:
        words.append(f"chromaloc={place}")
    for data in frame.get("side_data_list") or []:
        try:
            if data.get("side_data_type") == "Mastering display metadata":
                points = "".join(f"{name}({in_steps(data[key + '_x'], 50000)},{in_steps(data[key + '_y'], 50000)})"
                                 for name, key in (("G", "green"), ("B", "blue"), ("R", "red"), ("WP", "white_point")))
                light = f"L({in_steps(data['max_luminance'], 10000)},{in_steps(data['min_luminance'], 10000)})"
                words.append(f"mastering-display={points}{light}")
            elif data.get("side_data_type") == "Content light level metadata":
                words.append(f"cll={int(data['max_content'])},{int(data['max_average'])}")
        except (KeyError, ValueError, ZeroDivisionError):
            continue
    return ["-x264-params", ":".join(words)] if words else []


# ---------------------------------------------------------------------------
# LUT chain: entries, keys, strength baking
# ---------------------------------------------------------------------------


def lut_entries(spec) -> list[tuple[str, float]]:
    """`lut` (string | list of string | {"lut", "strength"}) → [(ref, strength)]
    in application order. Raises ValueError on a malformed entry."""
    raw = (spec or {}).get("lut") if isinstance(spec, dict) else None
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    if not items:
        raise ValueError("color.lut list is empty")
    out: list[tuple[str, float]] = []
    for item in items:
        strength = 1.0
        if isinstance(item, dict):
            ref = item.get("lut")
            unknown = set(item) - {"lut", "strength"}
            if unknown:
                raise ValueError(f"unknown lut entry keys {sorted(unknown)} "
                                 "(accepted: lut, strength)")
            if item.get("strength") is not None:
                try:
                    strength = float(item["strength"])
                except (TypeError, ValueError):
                    raise ValueError("lut entry strength must be a number 0–1")
                if not 0.0 <= strength <= 1.0:
                    raise ValueError("lut entry strength must be 0–1")
        else:
            ref = item
        if not isinstance(ref, str) or not ref:
            raise ValueError("each lut entry must be a built-in look name or a "
                             ".cube path — a string or {\"lut\": …, "
                             "\"strength\": 0–1}")
        out.append((ref, strength))
    return out


def lut_key(ref: str, strength: float = 1.0) -> str:
    """Key of a staged LUT in the compiler's `luts` map. A full-strength
    entry keys by its ref alone."""
    s = min(1.0, max(0.0, float(strength)))
    return ref if s >= 1.0 else f"{ref}#{s:g}"


def lut_refs(spec) -> list[str]:
    """Distinct non-built-in file refs of a grade's LUT chain (for path
    resolution and existence checks)."""
    seen, out = set(), []
    for ref, _ in lut_entries(spec):
        if not is_builtin_look(ref) and ref not in seen:
            seen.add(ref)
            out.append(ref)
    return out


def rewrite_lut_refs(spec: dict, mapping: dict) -> None:
    """Rewrite a grade's LUT refs in place through `mapping` (path
    resolution), preserving the string / list / entry shapes."""
    raw = spec.get("lut")
    if raw is None:
        return

    def one(item):
        if isinstance(item, dict):
            if item.get("lut") in mapping:
                item = dict(item)
                item["lut"] = mapping[item["lut"]]
            return item
        return mapping.get(item, item)

    spec["lut"] = [one(i) for i in raw] if isinstance(raw, list) else one(raw)


def _parse_cube(text: str) -> dict:
    """Minimal .cube reader: {size, dim (1|3), dmin, dmax, header (kept
    lines), rows [(r,g,b), …]}. Raises ValueError on anything unreadable."""
    size = dim = None
    dmin, dmax = (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)
    header: list[str] = []
    rows: list[tuple[float, float, float]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            header.append(line)
            continue
        up = s.upper()
        if up.startswith("LUT_3D_SIZE"):
            size, dim = int(s.split()[1]), 3
            continue
        if up.startswith("LUT_1D_SIZE"):
            size, dim = int(s.split()[1]), 1
            continue
        if up.startswith("DOMAIN_MIN"):
            dmin = tuple(float(v) for v in s.split()[1:4])
            header.append(line)
            continue
        if up.startswith("DOMAIN_MAX"):
            dmax = tuple(float(v) for v in s.split()[1:4])
            header.append(line)
            continue
        if up.startswith("TITLE") or up.startswith("LUT_1D_INPUT_RANGE") \
                or up.startswith("LUT_3D_INPUT_RANGE"):
            header.append(line)
            continue
        parts = s.split()
        try:
            rows.append((float(parts[0]), float(parts[1]), float(parts[2])))
        except (IndexError, ValueError):
            raise ValueError(f"unreadable .cube line: {s[:40]!r}")
    if size is None or dim is None:
        raise ValueError(".cube has no LUT_3D_SIZE / LUT_1D_SIZE")
    expected = size ** dim
    if len(rows) != expected:
        raise ValueError(f".cube declares {expected} entries, found {len(rows)}")
    return {"size": size, "dim": dim, "dmin": dmin, "dmax": dmax,
            "header": header, "rows": rows}


def blend_cube(src_path: str, dst_path: str, strength: float) -> None:
    """Write a copy of a .cube whose output is `identity·(1−s) + lut·s`.
    Per-pixel linear blending of the graded frame against the ungraded one
    is exactly this in LUT space, so the strength costs nothing at render
    time. Identity is computed inside the LUT's input domain."""
    import numpy as np

    s = min(1.0, max(0.0, float(strength)))
    cube = _parse_cube(Path(src_path).read_text(encoding="utf-8", errors="replace"))
    size, dim = cube["size"], cube["dim"]
    dmin = np.asarray(cube["dmin"], dtype=np.float64)
    dmax = np.asarray(cube["dmax"], dtype=np.float64)
    axis = np.linspace(0.0, 1.0, size)
    if dim == 3:
        b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
        ident = np.stack([r.ravel(), g.ravel(), b.ravel()], axis=-1)
    else:
        ident = np.stack([axis, axis, axis], axis=-1)
    ident = dmin + ident * (dmax - dmin)
    lut = np.asarray(cube["rows"], dtype=np.float64)
    out = ident * (1.0 - s) + lut * s
    lines = list(cube["header"])
    lines.append(f"LUT_{dim}D_SIZE {size}")
    lines.extend(f"{p[0]:.6f} {p[1]:.6f} {p[2]:.6f}" for p in out)
    Path(dst_path).write_text("\n".join(lines) + "\n", encoding="ascii")


# ---------------------------------------------------------------------------
# Built-in look recipes
# ---------------------------------------------------------------------------
#
# A recipe is baked into a .cube by ``bake_cube``; its fields run in this
# order, each one optional (an empty recipe is the identity):
#   gains (r, g, b)   white balance, multiplied in linear light (a correction),
#                     fading out at the very top, so a blown light stays white
#   tint (r, g, b)    a look's tint, the same but fading out near white, so
#                     clean whites stay white
#   exposure          stops, in linear light
#   mono (r, g, b)    black and white from these weights of linear light
#   tone [[x, y]...]  a monotone curve on lightness (Oklab L): the toe, the
#                     middle's contrast and the highlight shoulder
#   saturation        the chroma factor in the mids; ``shadow_sat`` and
#                     ``highlight_sat`` are its factors in deep shadows and
#                     bright highlights, so colour falls off at both ends
#   vibrance          lifts weak colours more than strong ones
#   hues [{hue, width, shift, sat}]   one band of hues turned and saturated
#   split {"shadows": (hue, amount), "highlights": (hue, amount)}   colour
#                     by brightness, an Oklab hue in degrees
#   skin 0-1          how much skin keeps its hue and its saturation (within
#                     ``SKIN_CHROMA``) through every step above
#   blue 0-1          the same for a clear blue (``BLUE_HUE_MAX`` degrees,
#                     ``BLUE_CHROMA``): a sky stays blue, a blue product too
#   levels {"black", "white", "knee"}   display values mapped to 0 and 1, the
#                     overshoot rolled off softly (a clip's correction)
# Lightness, chroma and hue are Oklab's, from linear light decoded with
# BT.1886's 2.4 gamma: a hue keeps its name as it gets lighter or darker,
# which per-channel curves do not do. Skin sits at Oklab hue 42 to 63
# degrees at chroma 0.04 to 0.11 (light to very dark skin, measured);
# orange products reach 0.2 and are not taken for skin.
#
# A saved composition holds a look by its name, so a name keeps its meaning.
# Each look is made to be right at strength 1.0 and still good at 0.5.

BUILTIN_LOOKS: dict[str, dict] = {
    "filmic": {
        "description": "Cinematic film: soft toe, rolled highlights, restrained colour, "
                       "cool shadows and warm highlights, greens toward olive.",
        "tone": [(0.0, 0.03), (0.12, 0.085), (0.32, 0.26), (0.5, 0.48), (0.72, 0.74),
                 (0.9, 0.895), (1.0, 0.95)],
        "saturation": 0.88, "shadow_sat": 0.6, "highlight_sat": 0.7,
        "hues": [{"hue": 140, "width": 28, "shift": -16, "sat": 0.72}],
        "split": {"shadows": (225, 0.036), "highlights": (70, 0.024)},
        "skin": 1.0, "blue": 1.0,
    },
    "teal-orange": {
        "description": "Blockbuster: teal shadows and backgrounds, warm highlights, skin kept natural.",
        "tone": [(0.0, 0.015), (0.12, 0.075), (0.5, 0.49), (0.85, 0.875), (1.0, 0.97)],
        "saturation": 1.05, "shadow_sat": 0.85, "highlight_sat": 0.8,
        "hues": [{"hue": 145, "width": 30, "shift": 38, "sat": 0.85},
                 {"hue": 255, "width": 26, "shift": -14, "sat": 0.92},
                 {"hue": 100, "width": 20, "shift": -22, "sat": 1.0},
                 {"hue": 60, "width": 22, "shift": 0, "sat": 1.15}],
        "split": {"shadows": (220, 0.068), "highlights": (62, 0.044)},
        "skin": 1.0, "blue": 1.0,
    },
    "warm-golden": {
        "description": "Golden hour: warm glowing highlights and soft contrast for people, "
                       "travel and lifestyle.",
        "tint": (1.03, 1.0, 0.94),
        "tone": [(0.0, 0.02), (0.2, 0.19), (0.5, 0.52), (0.88, 0.89), (1.0, 0.965)],
        "saturation": 1.06, "vibrance": 0.18, "shadow_sat": 0.8, "highlight_sat": 0.85,
        "split": {"shadows": (235, 0.014), "highlights": (78, 0.055)},
        "skin": 1.0, "blue": 1.0,
    },
    "cool-matte": {
        "description": "Cool and airy: lifted matte blacks, a cool tint and quiet colour for "
                       "tech, product and winter.",
        "tint": (0.96, 1.0, 1.07),
        "tone": [(0.0, 0.075), (0.2, 0.225), (0.5, 0.5), (0.85, 0.85), (1.0, 0.945)],
        "saturation": 0.82, "shadow_sat": 0.75,
        "split": {"shadows": (235, 0.045), "highlights": (215, 0.018)},
        "skin": 1.0, "blue": 1.0,
    },
    "vivid": {
        "description": "Punchy and saturated for reels, events, concerts and sports; lights "
                       "and skin kept.",
        "tone": [(0.0, 0.0), (0.12, 0.075), (0.5, 0.5), (0.86, 0.9), (1.0, 0.99)],
        "saturation": 1.28, "vibrance": 0.5, "shadow_sat": 0.85, "highlight_sat": 0.72,
        "skin": 1.0, "blue": 1.0,
    },
    "faded-retro": {
        "description": "Faded film: milky blacks, warm-yellow highlights and muted greens for "
                       "nostalgia and travel diaries.",
        "tone": [(0.0, 0.1), (0.15, 0.185), (0.5, 0.5), (0.85, 0.815), (1.0, 0.91)],
        "saturation": 0.8,
        "hues": [{"hue": 140, "width": 30, "shift": -24, "sat": 0.68},
                 {"hue": 250, "width": 30, "shift": -10, "sat": 0.78}],
        "split": {"shadows": (175, 0.026), "highlights": (85, 0.042)},
        "skin": 1.0, "blue": 1.0,
    },
    "clean-punch": {
        "description": "Clean commercial: crisp contrast, clean whites, natural skin and a "
                       "little more colour for products, ads and corporate work.",
        "tone": [(0.0, 0.0), (0.1, 0.07), (0.5, 0.5), (0.9, 0.93), (1.0, 0.995)],
        "saturation": 1.1, "vibrance": 0.3, "highlight_sat": 0.9,
        "skin": 1.0, "blue": 1.0,
    },
    "bw-classic": {
        "description": "Rich black and white: deep blacks, bright clean whites, skin a little "
                       "light as under an orange filter.",
        "mono": (0.34, 0.54, 0.12),
        "tone": [(0.0, 0.0), (0.1, 0.06), (0.5, 0.5), (0.88, 0.91), (1.0, 0.98)],
        "split": {"highlights": (75, 0.005)},
    },
    "moody": {
        "description": "Moody and dark: deep soft shadows, quiet colour and teal shadows for "
                       "drama, night and storytelling.",
        "exposure": -0.25,
        "tone": [(0.0, 0.02), (0.2, 0.145), (0.5, 0.45), (0.8, 0.77), (1.0, 0.92)],
        "saturation": 0.8, "shadow_sat": 0.55, "highlight_sat": 0.8,
        "hues": [{"hue": 30, "width": 18, "shift": 0, "sat": 0.85}],
        "split": {"shadows": (205, 0.036), "highlights": (70, 0.012)},
        "skin": 1.0, "blue": 1.0,
    },
}


def is_builtin_look(name) -> bool:
    return isinstance(name, str) and name in BUILTIN_LOOKS


def resolve_lut(lut: str, resolve_path) -> str:
    """A grade's ``lut`` → absolute .cube path (built-in look or user file)."""
    if is_builtin_look(lut):
        return str(Path(LOOKS_DIR) / f"{lut}.cube")
    return resolve_path(lut)


# ---------------------------------------------------------------------------
# Spec validation + ffmpeg filter mapping
# ---------------------------------------------------------------------------


def validate_color_spec(spec: dict) -> list[str]:
    """Structural validation of a grade spec → list of problems."""
    problems: list[str] = []
    unknown = set(spec) - _SPEC_KEYS
    if unknown:
        problems.append(
            f"unknown color keys {sorted(unknown)} (accepted: {sorted(_SPEC_KEYS)})")
    for key, (lo, hi) in _SPEC_BOUNDS.items():
        if key in spec and spec[key] is not None:
            try:
                v = float(spec[key])
                if not lo <= v <= hi:
                    problems.append(f"color.{key} must be {lo}–{hi}")
            except (TypeError, ValueError):
                problems.append(f"color.{key} must be a number")
    for key in _UNIT_KEYS:
        if key in spec and spec[key] is not None:
            try:
                v = float(spec[key])
                if not 0.0 <= v <= 1.0:
                    problems.append(f"color.{key} must be 0–1")
            except (TypeError, ValueError):
                problems.append(f"color.{key} must be a number 0–1")
    curves = spec.get("curves")
    if curves is not None:
        if not isinstance(curves, dict):
            problems.append("color.curves must be an object")
        elif "preset" in curves:
            if curves["preset"] not in _CURVES_PRESETS:
                problems.append(
                    f"unknown curves preset '{curves['preset']}' — valid: "
                    + ", ".join(sorted(_CURVES_PRESETS)))
        else:
            for ch, pts in curves.items():
                if ch not in ("r", "g", "b", "all"):
                    problems.append(f"curves channel must be r/g/b/all, got '{ch}'")
                    continue
                if (not isinstance(pts, list) or len(pts) < 2
                        or not all(isinstance(p, (list, tuple)) and len(p) == 2 for p in pts)):
                    problems.append(f"curves.{ch} must be a list of [x, y] pairs")
                    continue
                xs = [p[0] for p in pts]
                if not all(0 <= p[i] <= 1 for p in pts for i in (0, 1)):
                    problems.append(f"curves.{ch} points must be within 0–1")
                elif xs != sorted(xs):
                    problems.append(f"curves.{ch} x values must be increasing")
    if "correct" in spec:
        try:
            correct_amount(spec["correct"])
        except ValueError as exc:
            problems.append(str(exc))
    if "footage" in spec and not isinstance(spec["footage"], bool):
        problems.append("color.footage must be true or false")
    if spec.get("lut") is not None:
        try:
            lut_entries(spec)
        except ValueError as exc:
            problems.append(f"color.lut: {exc}")
    if spec.get("input") is not None:
        try:
            normalize_input(spec["input"])
        except ValueError as exc:
            problems.append(str(exc))
    convert = spec.get("convert")
    if convert is not None and convert not in CONVERT_PRESETS:
        problems.append(
            f"unknown color.convert '{convert}' — available: "
            + ", ".join(sorted(CONVERT_PRESETS)))
    return problems


def _fmt(v: float) -> str:
    return f"{v:.6g}"


def _curves_channel(pts: list) -> str:
    return " ".join(f"{_fmt(float(x))}/{_fmt(float(y))}" for x, y in pts)


def to_filters(spec: dict) -> list[str]:
    """Hand-grade atoms of a spec, in order (exposure → eq → temperature →
    curves). The LUT chain, the conversion and sharpening are separate
    builders — the compiler assembles the full order."""
    filters: list[str] = []
    if spec.get("exposure"):
        filters.append(f"exposure=exposure={_fmt(float(spec['exposure']))}")

    eq_parts = []
    if spec.get("brightness"):
        eq_parts.append(f"brightness={_fmt(float(spec['brightness']))}")
    if spec.get("contrast") not in (None, 1, 1.0):
        eq_parts.append(f"contrast={_fmt(float(spec['contrast']))}")
    if spec.get("saturation") not in (None, 1, 1.0):
        eq_parts.append(f"saturation={_fmt(float(spec['saturation']))}")
    if spec.get("gamma") not in (None, 1, 1.0):
        eq_parts.append(f"gamma={_fmt(float(spec['gamma']))}")
    if eq_parts:
        filters.append("eq=" + ":".join(eq_parts))

    if spec.get("temperature"):
        filters.append(f"colortemperature=temperature={int(spec['temperature'])}")

    curves = spec.get("curves")
    if isinstance(curves, dict) and curves:
        if "preset" in curves:
            filters.append(f"curves=preset={curves['preset']}")
        else:
            parts = []
            chan_opt = {"r": "red", "g": "green", "b": "blue", "all": "all"}
            for ch in ("all", "r", "g", "b"):
                if ch in curves:
                    parts.append(f"{chan_opt[ch]}='{_curves_channel(curves[ch])}'")
            if parts:
                filters.append("curves=" + ":".join(parts))
    return filters


# ---------------------------------------------------------------------------
# Look baking (recipes → .cube)
# ---------------------------------------------------------------------------


# Oklab (Ottosson 2020) from linear Rec.709 light, and back.
_LMS = ((0.4122214708, 0.5363325363, 0.0514459929),
        (0.2119034982, 0.6806995451, 0.1073969566),
        (0.0883024619, 0.2817188376, 0.6299787005))
_LAB = ((0.2104542553, 0.7936177850, -0.0040720468),
        (1.9779984951, -2.4285922050, 0.4505937099),
        (0.0259040371, 0.7827717662, -0.8086757660))
_LAB_INV = ((1.0, 0.3963377774, 0.2158037573),
            (1.0, -0.1055613458, -0.0638541728),
            (1.0, -0.0894841775, -1.2914855480))
_LMS_INV = ((4.0767416621, -3.3077115913, 0.2309699292),
            (-1.2684380046, 2.6097574011, -0.3413193965),
            (-0.0041960863, -0.7034186147, 1.7076147010))
DISPLAY_GAMMA = 2.4
# Skin through a look: its Oklab hue held, its chroma kept within these
# factors of what came in.
SKIN_HUE, SKIN_HUE_SIGMA = 52.0, 15.0
SKIN_CHROMA = (0.85, 1.15)
# Blue (a sky, a blue product) through a look: its hue moves at most
# BLUE_HUE_MAX degrees, its chroma stays within these factors, so a sky
# stays blue instead of going cyan, cream or grey.
BLUE_HUE, BLUE_HUE_SIGMA, BLUE_HUE_MAX = 258.0, 16.0, 4.0
BLUE_CHROMA = (0.9, 1.15)


def to_oklab(lin):
    """(N, 3) linear light → (N, 3) Oklab L, a, b."""
    import numpy as np

    lms = np.cbrt(lin @ np.asarray(_LMS).T)
    return lms @ np.asarray(_LAB).T


def from_oklab(lab):
    import numpy as np

    lms = (lab @ np.asarray(_LAB_INV).T) ** 3
    return lms @ np.asarray(_LMS_INV).T


def _smooth(e0: float, e1: float, x):
    import numpy as np

    t = np.clip((x - e0) / (e1 - e0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _monotone(points, x):
    """A monotone C1 cubic through ``points`` (Fritsch and Carlson): a tone
    curve that never bends back on itself and has no corner to band."""
    import numpy as np

    xs = np.array([p[0] for p in points], dtype=np.float64)
    ys = np.array([p[1] for p in points], dtype=np.float64)
    h = np.diff(xs)
    d = np.diff(ys) / h
    m = np.empty_like(xs)
    m[0], m[-1] = d[0], d[-1]
    m[1:-1] = np.where(d[:-1] * d[1:] > 0, (d[:-1] + d[1:]) / 2.0, 0.0)
    for k in range(len(d)):
        if d[k] == 0:
            m[k] = m[k + 1] = 0.0
            continue
        a, b = m[k] / d[k], m[k + 1] / d[k]
        r = a * a + b * b
        if r > 9.0:
            t = 3.0 / np.sqrt(r)
            m[k], m[k + 1] = t * a * d[k], t * b * d[k]
    xc = np.clip(x, xs[0], xs[-1])
    k = np.clip(np.searchsorted(xs, xc, side="right") - 1, 0, len(h) - 1)
    t = (xc - xs[k]) / h[k]
    t2, t3 = t * t, t * t * t
    return ((2 * t3 - 3 * t2 + 1) * ys[k] + (t3 - 2 * t2 + t) * h[k] * m[k]
            + (-2 * t3 + 3 * t2) * ys[k + 1] + (t3 - t2) * h[k] * m[k + 1])


def _roll(span: float) -> float:
    """The rate ``a`` of a roll-off ``(1 - e^-at) / (1 - e^-aT)`` that leaves
    its knee at slope 1 and lands exactly on its end, for a span ``T`` > 1
    (the overshoot over the room left above the knee)."""
    import math

    lo, hi = 1e-9, 60.0
    for _ in range(80):
        a = (lo + hi) / 2.0
        if a - 1.0 + math.exp(-a * span) > 0:
            hi = a
        else:
            lo = a
    return (lo + hi) / 2.0


def _soft_levels(x, black: float, white: float, top: float, knee: float = 0.85,
                 toe: float = 0.05):
    """Display values mapped so ``black`` lands on 0 and ``white`` on 1,
    identity in between, the overshoot rolled into the ends with no corner:
    ``top`` is the largest value that can come in, so a white past 1 and a
    black under 0 both still show detail, and nothing clips flat."""
    import numpy as np

    y = (x - black) / (white - black)
    ymax = (top - black) / (white - black)
    if ymax > 1.0:
        span = (ymax - knee) / (1.0 - knee)
        a = _roll(span)
        t = (y - knee) / (1.0 - knee)
        rolled = knee + (1.0 - knee) * (1.0 - np.exp(-a * t)) / (1.0 - np.exp(-a * span))
        y = np.where(y > knee, rolled, y)
    ymin = -black / (white - black)
    if ymin < 0.0:
        span = (toe - ymin) / toe
        a = _roll(span)
        t = (toe - y) / toe
        rolled = toe - toe * (1.0 - np.exp(-a * t)) / (1.0 - np.exp(-a * span))
        y = np.where(y < toe, rolled, y)
    return y


def _on_screen(lab):
    import numpy as np

    rgb = from_oklab(lab)
    return np.all((rgb >= -1e-7) & (rgb <= 1.0 + 1e-7), axis=1)


def _into_gamut(lab, lab_in=None):
    """Lab points outside the display's [0, 1] light brought back on the
    screen with their hue. For a colour that came in strongly saturated
    (``lab_in``, chroma 0.08 to 0.16 and up) the look's lightness move is
    given back first, only as far as needed, so it keeps its strength, as
    film keeps a neon light; then chroma goes, at the lightness left. A grey
    or a soft colour keeps the look's lightness, so a tone never goes back.
    Each step is a bisection over a segment the screen's colours cross
    once."""
    import numpy as np

    lab = lab.copy()
    lab[:, 0] = np.clip(lab[:, 0], 0.0, 1.0)
    out = ~_on_screen(lab)
    if not out.any():
        return lab
    sub = lab[out]
    if lab_in is not None:
        start = np.clip(lab_in[out, 0], 0.0, 1.0)

        def at(t):
            return np.column_stack([start + t * (sub[:, 0] - start), sub[:, 1], sub[:, 2]])
        lo, hi = np.zeros(len(sub)), np.ones(len(sub))
        for _ in range(24):
            mid = (lo + hi) / 2.0
            ok = _on_screen(at(mid))
            lo = np.where(ok, mid, lo)
            hi = np.where(ok, hi, mid)
        back = np.where(_on_screen(at(np.zeros(len(sub)))), at(lo)[:, 0], start)
        strong = _smooth(0.08, 0.16, np.hypot(lab_in[out, 1], lab_in[out, 2]))
        sub[:, 0] = sub[:, 0] + (back - sub[:, 0]) * strong
    lo, hi = np.zeros(len(sub)), np.ones(len(sub))
    for _ in range(24):
        mid = (lo + hi) / 2.0
        ok = _on_screen(np.column_stack([sub[:, 0], sub[:, 1] * mid, sub[:, 2] * mid]))
        lo = np.where(ok, mid, lo)
        hi = np.where(ok, hi, mid)
    fits = _on_screen(sub)
    sub[:, 1] = np.where(fits, sub[:, 1], sub[:, 1] * lo)
    sub[:, 2] = np.where(fits, sub[:, 2], sub[:, 2] * lo)
    lab[out] = sub
    return lab


def skin_weight(lab):
    """0 to 1: how much an Oklab colour is skin (hue, chroma and lightness
    windows, all soft)."""
    import numpy as np

    chroma = np.hypot(lab[:, 1], lab[:, 2])
    hue = np.degrees(np.arctan2(lab[:, 2], lab[:, 1]))
    dh = (hue - SKIN_HUE + 180.0) % 360.0 - 180.0
    return (np.exp(-0.5 * (dh / SKIN_HUE_SIGMA) ** 2)
            * _smooth(0.012, 0.03, chroma) * (1.0 - _smooth(0.12, 0.17, chroma))
            * _smooth(0.12, 0.28, lab[:, 0]) * (1.0 - _smooth(0.93, 0.99, lab[:, 0])))


def blue_weight(lab):
    """0 to 1: how much an Oklab colour is a clear blue (a sky, a blue
    product): hue, chroma and lightness windows, all soft."""
    import numpy as np

    chroma = np.hypot(lab[:, 1], lab[:, 2])
    hue = np.degrees(np.arctan2(lab[:, 2], lab[:, 1]))
    dh = (hue - BLUE_HUE + 180.0) % 360.0 - 180.0
    return (np.exp(-0.5 * (dh / BLUE_HUE_SIGMA) ** 2)
            * _smooth(0.025, 0.055, chroma) * _smooth(0.1, 0.25, lab[:, 0]))


def _hold(a, b, lab_in, w, hue_max: float, bounds: tuple[float, float]):
    """Pull (a, b) back toward what came in, by weight ``w``: the hue to
    within ``hue_max`` degrees of the input's, the chroma within
    ``bounds`` times the input's."""
    import numpy as np

    c_in = np.hypot(lab_in[:, 1], lab_in[:, 2])
    h_in = np.arctan2(lab_in[:, 2], lab_in[:, 1])
    chroma, hue = np.hypot(a, b), np.arctan2(b, a)
    dh = (hue - h_in + np.pi) % (2 * np.pi) - np.pi
    limit = np.radians(hue_max)
    hue = hue + (np.clip(dh, -limit, limit) - dh) * w
    bounded = np.clip(chroma, c_in * bounds[0], c_in * bounds[1])
    chroma = chroma + (bounded - chroma) * w
    return chroma * np.cos(hue), chroma * np.sin(hue)


def _look_lab(lab, lab_in, recipe: dict):
    """The look's lightness and colour steps on Oklab points; ``lab_in``
    is what came into the look, for skin and blue."""
    import numpy as np

    L, a, b = lab[:, 0], lab[:, 1], lab[:, 2]
    tone = recipe.get("tone")
    if tone:
        L2 = _monotone(tone, L)
        # Chroma follows a darkening (no coloured blacks) and half follows
        # a lightening (colour keeps its weight in a lifted mid).
        ratio = np.where(L > 1e-6, L2 / np.maximum(L, 1e-6), 1.0)
        follow = np.where(ratio < 1.0, ratio, np.sqrt(ratio))
        a, b, L = a * follow, b * follow, L2
    chroma = np.hypot(a, b)
    hue = np.arctan2(b, a)
    factor = np.full_like(L, float(recipe.get("saturation", 1.0)))
    if "shadow_sat" in recipe:
        factor *= 1.0 + (float(recipe["shadow_sat"]) - 1.0) * (1.0 - _smooth(0.1, 0.38, L))
    if "highlight_sat" in recipe:
        factor *= 1.0 + (float(recipe["highlight_sat"]) - 1.0) * _smooth(0.72, 0.98, L)
    if recipe.get("vibrance"):
        factor *= 1.0 + float(recipe["vibrance"]) * (1.0 - _smooth(0.0, 0.16, chroma))
    chroma = chroma * factor
    for band in recipe.get("hues") or ():
        dh = (np.degrees(hue) - float(band["hue"]) + 180.0) % 360.0 - 180.0
        w = np.exp(-0.5 * (dh / float(band["width"])) ** 2) * _smooth(0.015, 0.05, chroma)
        hue = hue + np.radians(float(band.get("shift", 0.0))) * w
        chroma = chroma * (1.0 + (float(band.get("sat", 1.0)) - 1.0) * w)
    a, b = chroma * np.cos(hue), chroma * np.sin(hue)
    split = recipe.get("split") or {}
    # The highlights' tint fades again where white came in, so clean whites
    # and clouds stay near white whatever the tone curve made of them.
    near_white = _smooth(0.8, 0.96, lab_in[:, 0])
    for key, weight in (("shadows", (1.0 - _smooth(0.08, 0.55, L)) * _smooth(0.0, 0.07, L)),
                        ("highlights", _smooth(0.42, 0.82, L) * (1.0 - 0.9 * near_white))):
        if key in split:
            h, amount = split[key]
            a = a + float(amount) * np.cos(np.radians(float(h))) * weight
            b = b + float(amount) * np.sin(np.radians(float(h))) * weight
    # Full hold well inside each window, soft only at its edges.
    if recipe.get("skin"):
        w = float(recipe["skin"]) * np.minimum(1.0, 1.6 * skin_weight(lab_in))
        a, b = _hold(a, b, lab_in, w, 0.0, SKIN_CHROMA)
    if recipe.get("blue"):
        w = float(recipe["blue"]) * np.minimum(1.0, 1.6 * blue_weight(lab_in))
        a, b = _hold(a, b, lab_in, w, BLUE_HUE_MAX, BLUE_CHROMA)
    return np.column_stack([L, a, b])


_LAB_STEPS = ("tone", "saturation", "shadow_sat", "highlight_sat", "vibrance", "hues",
              "split", "skin", "blue")


def _apply_recipe(rgb, recipe: dict):
    """Apply a recipe to an (N, 3) array of display values in [0, 1]."""
    import numpy as np

    out = rgb.astype(np.float64)
    gains = recipe.get("gains")
    tint = recipe.get("tint")
    exposure = float(recipe.get("exposure", 0.0))
    mono = recipe.get("mono")
    lab_steps = any(k in recipe for k in _LAB_STEPS)
    if gains or tint or exposure or mono or lab_steps:
        lin = np.clip(out, 0.0, None) ** DISPLAY_GAMMA
        lab_in = to_oklab(lin) if (lab_steps or tint or gains) else None
        lin = lin * 2.0 ** exposure
        if gains:
            fade = (1.0 - _smooth(0.9, 0.99, lab_in[:, 0]))[:, None]
            lin = lin * (1.0 + (np.asarray(gains, dtype=np.float64) - 1.0) * fade)
        if tint:
            fade = (1.0 - _smooth(0.8, 0.96, lab_in[:, 0]))[:, None]
            lin = lin * (1.0 + (np.asarray(tint, dtype=np.float64) - 1.0) * fade)
        if mono:
            lin = np.repeat((lin @ np.asarray(mono, dtype=np.float64))[:, None], 3, axis=1)
        if lab_steps:
            lab = _into_gamut(_look_lab(to_oklab(np.clip(lin, 0.0, None)), lab_in, recipe), lab_in)
            lin = from_oklab(lab)
        out = np.clip(lin, 0.0, None) ** (1.0 / DISPLAY_GAMMA)
    levels = recipe.get("levels")
    if levels:
        top = float(np.max(out)) if len(out) else 1.0
        out = _soft_levels(out, float(levels.get("black", 0.0)), float(levels.get("white", 1.0)),
                           max(top, 1.0), knee=float(levels.get("knee", 0.85)))
    return np.clip(out, 0.0, 1.0)


def bake_cube(recipe: dict, size: int = 33) -> str:
    """Bake a recipe into .cube text (red axis fastest, per the spec)."""
    import numpy as np

    axis = np.linspace(0.0, 1.0, size)
    b, g, r = np.meshgrid(axis, axis, axis, indexing="ij")
    grid = np.stack([r.ravel(), g.ravel(), b.ravel()], axis=-1)
    graded = _apply_recipe(grid, recipe)
    lines = [
        "# Generated by OtoDock video-tools - recipe-owned look, redistributable",
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    lines.extend(
        f"{p[0]:.6f} {p[1]:.6f} {p[2]:.6f}" for p in graded
    )
    return "\n".join(lines) + "\n"


def emit_builtin_looks(target_dir: str, size: int = 33) -> list[str]:
    """Write every built-in look as <name>.cube into ``target_dir``."""
    out_dir = Path(target_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, recipe in BUILTIN_LOOKS.items():
        path = out_dir / f"{name}.cube"
        path.write_text(bake_cube(recipe, size), encoding="ascii")
        written.append(str(path))
    return written
