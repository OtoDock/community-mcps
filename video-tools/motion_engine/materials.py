"""The looks of a 3D scene as data: material presets, light presets and the
world each style starts from.

The page (``kit/vt-scene.js``) builds three.js materials and lights from
these tables and nothing else, so a preset is changed here, once. A
material is a set of numbers the page can blend: a material keyframe moves
an object from one preset to another, the x-ray look included.

Two styles share them. **reference** is the plain blockout an AI video model
follows for the camera and the layout: clay, flat colours, a checker floor,
no text. **showcase** is the product and explainer look: real materials, a
studio light with soft shadows on a dark floor.
"""

import colorsys
import re

STYLES = ("reference", "showcase")

# Every number a material carries. The page blends two presets by these keys.
_BASE = {
    "color": "#b8b8b8",
    "roughness": 0.9,
    "metalness": 0.0,
    "opacity": 1.0,
    "clearcoat": 0.0,
    "transmission": 0.0,
    "ior": 1.5,
    "env": 1.0,
    "emissive": "#000000",
    "edges": 0.0,
    "edge_color": "#ffffff",
    # A frosted shell in the part's own colour: solid to the eye, with the
    # inside showing through.
    "shell": 0.0,
    # A mirror or glass: it reflects the studio's strips, and what it
    # reflects is as solid as it is bright.
    "mirror": 0.0,
}

MATERIALS: dict[str, dict] = {
    # The blockout look: no shine, no texture, its colour flat.
    "clay": {"color": "#c9c9c9", "roughness": 1.0, "env": 0.8},
    # Plastic and rubber take a soft highlight along their edges, as a
    # printed part's small chamfers do.
    "plastic-matte": {"color": "#d9773a", "roughness": 0.5, "env": 1.0, "edges": 0.5},
    "plastic-glossy": {"color": "#d9773a", "roughness": 0.18, "clearcoat": 0.6, "env": 1.1, "edges": 0.4},
    "rubber": {"color": "#2a2b2e", "roughness": 0.75, "env": 0.9, "edges": 0.4},
    "metal": {"color": "#c8ccd2", "roughness": 0.26, "metalness": 1.0, "env": 1.5},
    "metal-brushed": {"color": "#a9adb3", "roughness": 0.45, "metalness": 1.0, "env": 1.4},
    "gold": {"color": "#e3b55b", "roughness": 0.24, "metalness": 1.0, "env": 1.6},
    # Glass is drawn as a clear, shiny shell: transmission would render the
    # scene a second time, which a software GPU pays for on every frame.
    "glass": {"color": "#e9f1f5", "roughness": 0.04, "opacity": 0.16, "clearcoat": 1.0, "env": 0.8,
              "edges": 0.35, "edge_color": "#eef4f8", "mirror": 0.6},
    # A beam-splitter cube: mirror faces you can half see through.
    "half-mirror": {"color": "#eef2f6", "roughness": 0.03, "metalness": 1.0, "opacity": 0.42,
                    "env": 1.0, "edges": 0.55, "edge_color": "#f4f7fa", "mirror": 1.0},
    "board": {"color": "#1f3a2c", "roughness": 0.45, "clearcoat": 0.35, "env": 1.0, "edges": 0.2},
    "screen": {"color": "#0b0d10", "roughness": 0.12, "clearcoat": 1.0, "env": 0.5},
    "light": {"color": "#ffffff", "roughness": 1.0, "emissive": "#ffffff", "env": 0.0},
    # The see-through look: the part as a frosted shell, its inside showing.
    # A material key to it keeps the part's own colour (scene.py).
    "xray": {"color": "#e8eef5", "roughness": 0.55, "opacity": 0.34, "env": 0.9, "edges": 0.4,
             "edge_color": "#ffffff", "shell": 1.0},
}

LIGHTS: dict[str, dict] = {
    # Flat and even, for a reference: the model relights the scene itself.
    "clay": {
        "hemi": {"sky": "#ffffff", "ground": "#9a9a9a", "intensity": 1.6},
        "key": {"color": "#ffffff", "intensity": 1.6, "azimuth": 35, "elevation": 55, "shadow": "soft"},
        "fill": None, "rim": None, "env": None, "exposure": 1.0,
    },
    # A strong warm key from one side, a softbox for a weak cool fill, and a
    # clear rim: the product look. "area" is the key's size as a share of its distance: its
    # shadow on the studio floor is as soft as a softbox's, and darkest
    # where the part touches. "boxes" are the softboxes a part reflects and
    # is filled by, and "strips" the ones glass and mirrors show: each
    # {azimuth, elevation, width and height in degrees, color, intensity},
    # in a room as bright as "room".
    "studio": {
        "hemi": {"sky": "#eff3fb", "ground": "#37322e", "intensity": 0.12},
        "key": {"color": "#fff1e4", "intensity": 2.5, "azimuth": 50, "elevation": 40, "shadow": "soft",
                "area": 0.2},
        "fill": None,
        "rim": {"color": "#f3f7ff", "intensity": 1.8, "azimuth": 172, "elevation": 12},
        "env": "softboxes", "env_intensity": 0.75, "exposure": 1.0,
        "room": ["#0e0f11", "#292725"],
        "boxes": [
            {"azimuth": 52, "elevation": 38, "width": 62, "height": 56, "color": "#fff2e6", "intensity": 4.3},
            {"azimuth": -30, "elevation": 78, "width": 120, "height": 30, "color": "#ffffff", "intensity": 0.8},
            {"azimuth": -78, "elevation": 8, "width": 34, "height": 74, "color": "#dbe6ff", "intensity": 0.55},
            {"azimuth": 168, "elevation": 26, "width": 26, "height": 70, "color": "#f4f8ff", "intensity": 3.2},
            # What a flat metal face turned to the camera reflects.
            {"azimuth": 0, "elevation": 2, "width": 130, "height": 60, "color": "#f4f4f4", "intensity": 0.25},
        ],
        "strips": [
            {"azimuth": 46, "elevation": 0, "width": 22, "height": 130, "color": "#fff6ee", "intensity": 1.1},
            {"azimuth": 17, "elevation": 0, "width": 3, "height": 130, "color": "#ffffff", "intensity": 1},
            {"azimuth": -22, "elevation": 0, "width": 9, "height": 130, "color": "#e9f0ff", "intensity": 0.55},
            {"azimuth": -74, "elevation": 0, "width": 15, "height": 130, "color": "#dbe6ff", "intensity": 0.8},
            {"azimuth": 96, "elevation": 0, "width": 6, "height": 130, "color": "#ffffff", "intensity": 0.8},
            {"azimuth": 136, "elevation": 0, "width": 18, "height": 130, "color": "#ffffff", "intensity": 1.1},
            {"azimuth": 172, "elevation": 0, "width": 5, "height": 130, "color": "#ffffff", "intensity": 1.3},
            {"azimuth": -146, "elevation": 0, "width": 20, "height": 130, "color": "#ffffff", "intensity": 1.2},
            {"azimuth": -112, "elevation": 0, "width": 4, "height": 130, "color": "#ffffff", "intensity": 0.7},
            {"azimuth": 0, "elevation": 88, "width": 60, "height": 40, "color": "#ffffff", "intensity": 0.8},
        ],
    },
    # The sun and the sky of an HDRI of the asset archive.
    "outdoor": {
        "hemi": {"sky": "#dbe9ff", "ground": "#6b6b5a", "intensity": 0.3},
        "key": {"color": "#fff2dc", "intensity": 2.8, "azimuth": 120, "elevation": 40, "shadow": "soft"},
        "fill": None, "rim": None, "env": "hdri", "env_intensity": 1.0, "exposure": 1.0,
    },
}

DEFAULT_HDRI = "kloofendal_48d_partly_cloudy_puresky"

# The world a style starts from: what is behind the scene and under it.
WORLDS: dict[str, dict] = {
    "reference": {"background": "#d6d6d6", "floor": {"kind": "checker", "color": "#bdbdbd",
                                                     "color2": "#b0b0b0", "tile": 1.0, "size": 60}},
    "showcase": {"background": "#060607", "floor": {"kind": "studio", "color": "#666667", "size": 30,
                                                    "fade": 0.55}},
}

STYLE_LIGHT = {"reference": "clay", "showcase": "studio"}
STYLE_MATERIAL = {"reference": "clay", "showcase": "plastic-matte"}

# A reference tells its figures and hero objects apart by flat, distinct
# colours (the blockout guides' advice); the set stays grey.
REFERENCE_COLOURS = ("#e05a47", "#4aa3df", "#f2c14e", "#6cc070", "#b07cd8", "#ef8a3c", "#58c4bc", "#d46a9c")

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_SHORT_HEX = re.compile(r"^#[0-9a-fA-F]{3}$")


def colour(value, where: str) -> str:
    """A colour as ``#rrggbb``: six or three hex digits. Anything else is a
    ValueError that names ``where``."""
    if isinstance(value, str):
        if _HEX.match(value):
            return value.lower()
        if _SHORT_HEX.match(value):
            return "#" + "".join(c * 2 for c in value[1:]).lower()
    raise ValueError(f"{where}: a colour is written #rrggbb, got {value!r}")


def material(name: str | None, overrides: dict | None, where: str) -> dict:
    """A preset's full set of numbers with an object's own overrides on it
    (``color``, ``roughness``, ``metalness``, ``opacity`` ...)."""
    if name is not None and name not in MATERIALS:
        raise ValueError(f"{where}: no material '{name}'. The materials: {', '.join(MATERIALS)}")
    out = dict(_BASE)
    out.update(MATERIALS.get(name or "clay", {}))
    for key, value in (overrides or {}).items():
        if key not in _BASE:
            raise ValueError(f"{where}: a material has no '{key}'. It takes: {', '.join(_BASE)}")
        if key in ("color", "emissive", "edge_color"):
            out[key] = colour(value, f"{where}.{key}")
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}.{key}: a number is expected")
        else:
            low, high = (1.0, 2.5) if key == "ior" else (0.0, 2.0) if key == "env" else (0.0, 1.0)
            if not low <= value <= high:
                raise ValueError(f"{where}.{key}: {value} is outside {low:g} to {high:g}")
            out[key] = float(value)
    out["name"] = name or "clay"
    return out


def floor_under(background: str, own: str) -> str:
    """The studio floor's colour under a backdrop of a person's colour: that
    colour, lit at least as bright as the floor's own, so a dark backdrop
    keeps its pool of light. Black keeps the floor's own."""
    def linear(hex_: str) -> list[float]:
        return [(int(hex_[k:k + 2], 16) / 255) ** 2.2 for k in (1, 3, 5)]

    def bright(rgb: list[float]) -> float:
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    back = linear(background)
    if bright(back) >= bright(linear(own)):
        return background
    if bright(back) < 0.002:
        return own
    lift = bright(linear(own)) / bright(back)
    return "#" + "".join(f"{round(255 * min(1.0, c * lift) ** (1 / 2.2)):02x}" for c in back)


def light(name: str, where: str) -> dict:
    if name not in LIGHTS:
        raise ValueError(f"{where}: no light '{name}'. The lights: {', '.join(LIGHTS)}")
    return {**LIGHTS[name], "name": name}


def id_colour(index: int) -> str:
    """The flat colour of the object at ``index`` in the id pass: hues a
    golden angle apart, so neighbours never look alike."""
    hue = (index * 0.618033988749895) % 1.0
    r, g, b = colorsys.hls_to_rgb(hue, 0.5, 0.9)
    return "#{:02x}{:02x}{:02x}".format(round(r * 255), round(g * 255), round(b * 255))
