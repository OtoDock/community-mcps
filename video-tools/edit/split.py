"""A split screen: 2 to 6 clips at once, each in a cell of the frame.

``{"split": {...}, "duration": s}`` on the base track is a full-frame shot,
joined to its neighbours by any transition; on an overlay track, with
``start``, it sits over the footage (in its ``box``, the whole frame when
left out). The split holds:

- ``cells``: 2 to 6, each ``{src | image, in?, speed?, fit?: cover |
  contain, focus?: [x, y] (0 to 1 of the source as it shows), zoom?: 1 to 4,
  color?, box?}``.
- ``layout``: a preset (``LAYOUTS``) or ``boxes`` (each cell's own ``box``
  in the split's pixels); left out, the preset that crops the clips least,
  their shapes read from the files (``choose``).
- Its look: ``gap``, ``margin``, ``border`` ({width, color} or a width),
  ``radius`` and ``background``, in project pixels; colours left out are
  the brand's (``resolve``).
- ``arrive`` and ``leave``: ``{type, stagger | stagger_beats, duration?,
  from | to?, flash?, order?}``, each cell in turn by a flash (the
  flash_cut's frames), a slide from a side, a fade or nothing; a leave of
  ``cut`` keeps every cell to the end.
- ``sound``: the cell whose sound plays, from its arrival; none when left out.

Nothing here renders: each cell becomes an overlay clip of the compiler's
(``cell_clips``, drawn by ``compiler._overlay_chain``), cropped and padded
by this module's ``video_filters``, its round corners a mask picture and its
border ring a picture ``prepare`` draws. On the base track the cells sit on a
fill of the background colour (``composite``), so the split's grade and its
transitions are any base clip's.
"""

import itertools

from edit.rules import in_range, issue

CLIP_KEYS = frozenset({"split"})
MIN_CELLS, MAX_CELLS = 2, 6
SPLIT_KEYS = {"layout", "columns", "cells", "box", "gap", "margin", "border", "radius",
              "background", "brand", "arrive", "leave", "sound", "bpm"}
CELL_KEYS = {"src", "image", "in", "speed", "fit", "focus", "zoom", "color", "box"}
# The split clip's own keys besides split and duration: its place on the
# timeline, its grade and finish as a whole, and the chosen cell's sound.
OWN_KEYS = {"split", "duration", "start", "transition_in", "label", "color", "color_keys",
            "vignette", "grain", "sharpen", "volume_db", "gain_db", "mute", "audio",
            "audio_fade_in", "audio_fade_out", "gain_keyframes"}
BASE_ONLY = ("transition_in", "color", "color_keys", "vignette", "grain", "sharpen", "audio",
             "audio_fade_in", "audio_fade_out", "gain_keyframes")
ARRIVALS = ("none", "flash", "slide", "fade")
LEAVES = ("cut", "none", "flash", "slide", "fade")
SIDES = ("auto", "left", "right", "top", "bottom")
MOVE_KEYS = {"type", "stagger", "stagger_beats", "duration", "from", "to", "flash", "order"}
DEFAULT_SECONDS = {"slide": 0.35, "fade": 0.3}
FITS = ("cover", "contain")
# The default gap at a short side of 1080 pixels, scaled with the frame:
# strips sit a little closer.
GAP_AT_1080 = 8
STRIP_GAP_AT_1080 = 6
# A cell whose shorter side is under this share of the frame's shorter side
# is too small to read on a phone; one showing less than this share of its
# clip crops it hard; a face with more than this share outside its cell is
# cut.
MIN_SIDE_SHARE = 0.12
MIN_SHOWN = 0.6
FACE_CUT = 0.2
# A cell opens its clip this far before its in point (windows.SEEK_PREROLL).
SEEK_PREROLL = 1.0
HOUSE_BACKGROUND = "#0f1115"
HOUSE_ACCENT = "#ff7a1a"

# ---------------------------------------------------------------------------
# Layouts: boxes as shares of the split's frame, (x, y, w, h). ``aspect`` is
# the frame's width over its height. A box marked "float" keeps its own
# edges (a picture in picture); the others give up half the gap on every
# side they share with another cell, and the margin on the frame's edge.
# ---------------------------------------------------------------------------


def _rows(n: int) -> list:
    return [(0.0, i / n, 1.0, 1 / n) for i in range(n)]


def _columns(n: int) -> list:
    return [(i / n, 0.0, 1 / n, 1.0) for i in range(n)]


def _grid_of(counts: list[int]) -> list:
    """Rows of cells, each row's cells sharing its width."""
    out, rows = [], len(counts)
    for r, k in enumerate(counts):
        out += [(c / k, r / rows, 1 / k, 1 / rows) for c in range(k)]
    return out


def _turn(boxes: list) -> list:
    """The same layout on a frame turned on its side."""
    return [(b[1], b[0], b[3], b[2], *b[4:]) for b in boxes]


def _upright(make):
    """A layout drawn for a tall frame (its width over its height below 1),
    turned for a wide one."""
    def boxes(n: int, aspect: float) -> list:
        return make(n, aspect) if aspect < 1 else _turn(make(n, 1 / aspect))
    return boxes


def _grid(n: int, aspect: float, columns: int | None = None) -> list:
    """By count: halves, a triptych, a quad, 2 + 2 + 1, six up, cut along the
    frame's longer side first."""
    if columns:
        cols = max(1, min(n, int(columns)))
        return _grid_of([cols] * (n // cols) + ([n % cols] if n % cols else []))
    tall = {2: [1, 1], 3: [1, 1, 1], 4: [2, 2], 5: [2, 2, 1], 6: [2, 2, 2]}[n]
    # A grid reads row by row on either frame.
    return _grid_of(tall) if aspect < 1 else sorted(_turn(_grid_of(tall)), key=lambda b: (b[1], b[0]))


def _band(aspect: float) -> float:
    """The height of a 16:9 band across a tall frame, a share of the frame."""
    return aspect * 9 / 16


def _band_middle_band(k: int):
    def make(n: int, aspect: float) -> list:
        band = _band(aspect)
        mid = 1 - 2 * band
        return ([(0.0, 0.0, 1.0, band)] + [(c / k, band, 1 / k, mid) for c in range(k)]
                + [(0.0, band + mid, 1.0, band)])
    return make


def _band_plus_main(n: int, aspect: float) -> list:
    band = _band(aspect)
    return [(0.0, 0.0, 1.0, band), (0.0, band, 1.0, 1 - band)]


def _bento_2_3(n: int, aspect: float) -> list:
    smalls = [(c / 3, 2 / 3, 1 / 3, 1 / 3) for c in range(3)]
    if aspect < 1:
        return [(0.0, 0.0, 1.0, 1 / 3), (0.0, 1 / 3, 1.0, 1 / 3), *smalls]
    return [(0.0, 0.0, 0.5, 2 / 3), (0.5, 0.0, 0.5, 2 / 3), *smalls]


def _pip(n: int, aspect: float) -> list:
    """A full-frame cell and one or two insets of the frame's shape: on a
    tall frame 0.4 of its width down the upper left (clear of a phone app's
    buttons on the right and captions below), on a wide one 0.3 of it down
    the right, 5% in from the edges."""
    if aspect < 1:
        insets = [(0.06, 0.07, 0.4, 0.4), (0.06, 0.5, 0.4, 0.4)]
    else:
        insets = [(0.65, 0.05, 0.3, 0.3), (0.65, 0.65, 0.3, 0.3)]
    return [(0.0, 0.0, 1.0, 1.0), *[(*b, "float") for b in insets[:n - 1]]]


L_SHAPE = [(0.0, 0.0, 2 / 3, 2 / 3), (2 / 3, 0.0, 1 / 3, 1 / 3), (2 / 3, 1 / 3, 1 / 3, 1 / 3),
           (0.0, 2 / 3, 1 / 3, 1 / 3), (1 / 3, 2 / 3, 1 / 3, 1 / 3), (2 / 3, 2 / 3, 1 / 3, 1 / 3)]

# name → (cell counts it holds, boxes(n, aspect) in reading order); a box is
# a share of the split's frame.
LAYOUTS = {
    "grid": ((2, 3, 4, 5, 6), _grid),
    "strips": ((2, 3, 4, 5, 6), _upright(lambda n, a: _rows(n))),
    "side_by_side": ((2, 3, 4, 5, 6), lambda n, a: _columns(n)),
    "stacked": ((2, 3, 4, 5, 6), lambda n, a: _rows(n)),
    "double_box": ((2,), lambda n, a: [(0.0, 0.25, 0.5, 0.5), (0.5, 0.25, 0.5, 0.5)]),
    "band_plus_main": ((2,), _upright(_band_plus_main)),
    "band_pair_band": ((4,), _upright(_band_middle_band(2))),
    "band_trio_band": ((5,), _upright(_band_middle_band(3))),
    "bento_1_2": ((3,), _upright(lambda n, a: [(0.0, 0.0, 1.0, 0.5), (0.0, 0.5, 0.5, 0.5),
                                               (0.5, 0.5, 0.5, 0.5)])),
    "bento_1_3": ((4,), _upright(lambda n, a: [(0.0, 0.0, 1.0, 2 / 3),
                                               *[(c / 3, 2 / 3, 1 / 3, 1 / 3) for c in range(3)]])),
    "bento_2_3": ((5,), _bento_2_3),
    "l_shape": ((4, 5, 6), lambda n, a: L_SHAPE),
    "pip": ((2, 3), _pip),
}
# The presets ``choose`` weighs, in the order a tie goes; picture in picture
# and the side-by-side and stacked rows are chosen by name only.
CHOOSABLE = ("grid", "double_box", "band_plus_main", "band_pair_band", "band_trio_band",
             "strips", "bento_1_2", "bento_1_3", "bento_2_3", "l_shape")
# The share of its clip a cell of the chosen layout keeps at least (strips
# are slices on purpose).
KEEP_LEAST = {"strips": 0.5}
KEEP_DEFAULT = 0.6


def layout_boxes(name: str, n: int, aspect: float, columns: int | None = None) -> list:
    """The preset's boxes on a frame of ``aspect`` (width over height), in
    reading order; an L shape has six whatever the cells, the others one a
    cell."""
    counts, make = LAYOUTS[name]
    if n not in counts:
        raise ValueError(f"the layout {name} holds {_said_counts(counts)} cells, the split has {n}")
    return make(n, aspect, columns) if name == "grid" else make(n, aspect)


def _said_counts(counts) -> str:
    counts = list(counts)
    if len(counts) == 1:
        return str(counts[0])
    if counts == list(range(counts[0], counts[-1] + 1)):
        return f"{counts[0]} to {counts[-1]}"
    return ", ".join(map(str, counts[:-1])) + f" or {counts[-1]}"


CLIP_DOC = (
    "SPLIT SCREEN (a base clip, or an overlay clip with start): {split: {cells: [{src | image, "
    "in?, speed?, fit?: cover|contain, focus?: [x, y] 0-1 of the source as it shows (keeps a "
    "face in its cell), zoom?: 1-4, color?}] (2 to 6), layout?: "
    + "|".join(LAYOUTS) + "|boxes (each cell's box [x, y, w, h] in the split's pixels; left "
    "out: the preset that crops the clips least, by their shapes), columns? (grid), gap?, "
    "margin?, border?: {width, color}, radius?, background? (project pixels and colours; the "
    "brand's colours when left out), box? (an overlay split's place), arrive?: {type: "
    "none|flash|slide|fade, stagger: frames | stagger_beats with bpm, duration?, from?: "
    "auto|left|right|top|bottom, flash?: white|black, order?: reverse|[indices]}, leave?: the "
    "same with type cut (default, all to the end)|none|flash|slide|fade and to?, sound?: the "
    "cell index whose sound plays}, duration: s}.\n"
)


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


def shown_size(path: str | None, media_info: dict) -> tuple[int, int] | None:
    """A source's frame as it shows: a phone's -90 swaps its stored sides."""
    mi = (media_info or {}).get(path) or {}
    w, h = int(mi.get("width") or 0), int(mi.get("height") or 0)
    if not w or not h:
        return None
    return (h, w) if round(float(mi.get("rotation") or 0)) % 180 else (w, h)


def shown_share(cell_w: float, cell_h: float, src: tuple[int, int] | None,
                zoom: float = 1.0) -> float:
    """The share of a clip's picture a cell shows when it covers the cell."""
    if not src or cell_w <= 0 or cell_h <= 0:
        return 1.0
    a, b = cell_w / cell_h, src[0] / src[1]
    return min(a / b, b / a) / (zoom * zoom)


def choose(cells: list[dict], media_info: dict, region_w: float, region_h: float,
           gap: float = 0.0) -> tuple[str, list[int], list]:
    """The preset and each cell's box that keep most of the clips: the
    cells' kept shares weighted by their area, no cell under ``KEEP_DEFAULT``
    (a strip under half). A cell keeps its place in the list for its
    arrival; only its box moves. A tie goes to the earlier preset in
    ``CHOOSABLE``, then to the cells' own order; with no preset that keeps
    enough, the one that keeps most. Only when no layout of their count
    keeps enough, three or five cells take a grid of four or six with a box
    left empty (for a title). Returns the preset's name, each cell's box
    index and the boxes."""
    n = len(cells)
    shapes = [shown_size(c.get("src") or c.get("image"), media_info) for c in cells]
    aspect = region_w / region_h
    best = fallback = None
    candidates = [(name, layout_boxes(name, n, aspect)) for name in CHOOSABLE
                  if n in LAYOUTS[name][0]]
    if n in (3, 5):
        candidates.append(("grid", layout_boxes("grid", n + 1, aspect)))
    for rank, (name, boxes) in enumerate(candidates):
        if len(boxes) > n and best is not None and len(best[3]) == n:
            break
        sizes = [(max(1.0, b[2] * region_w - gap), max(1.0, b[3] * region_h - gap)) for b in boxes]
        least = KEEP_LEAST.get(name, KEEP_DEFAULT)
        for order in itertools.permutations(range(len(boxes)), n):
            kept = [shown_share(*sizes[slot], shapes[cell]) for cell, slot in enumerate(order)]
            area = [sizes[slot][0] * sizes[slot][1] for slot in order]
            score = sum(k * a for k, a in zip(kept, area)) / sum(area)
            key = (-round(score, 6), rank, order)
            if min(kept) >= least and (best is None or key < best[0]):
                best = (key, name, list(order), boxes)
            if fallback is None or key < fallback[0]:
                fallback = (key, name, list(order), boxes)
    chosen = best or fallback
    return chosen[1], chosen[2], chosen[3]


# ---------------------------------------------------------------------------
# The plan: every cell's box, crop and times, in render pixels and seconds
# ---------------------------------------------------------------------------


def _border(spec) -> tuple[float, str | None]:
    if isinstance(spec, dict):
        return float(spec.get("width", 0) or 0), spec.get("color")
    if spec is None or isinstance(spec, bool):
        return 0.0, None
    return float(spec), None


def _stagger(move: dict, split: dict, fps: float) -> float:
    """A move's stagger in seconds: frames, or beats at the split's bpm."""
    if move.get("stagger_beats") is not None:
        return float(move["stagger_beats"]) * 60.0 / float(split.get("bpm") or 120)
    return float(move.get("stagger", 0) or 0) / fps


def _order(move: dict, n: int) -> list[int]:
    """The cells in the order they move: their own, reversed, or a list."""
    order = move.get("order")
    if order == "reverse":
        return list(range(n))[::-1]
    if isinstance(order, list) and sorted(order) == list(range(n)):
        return [int(i) for i in order]
    return list(range(n))


def _effect_seconds(move: dict, fps: float) -> float:
    kind = move.get("type", "none")
    if kind == "flash":
        return 2 * max(1.5 / fps, 0.03)
    if kind in DEFAULT_SECONDS:
        return float(move.get("duration", DEFAULT_SECONDS[kind]))
    return 0.0


def times(clip: dict, fps: float) -> list[dict]:
    """Each cell's arrival, end and life on the split's clock, on the frame
    grid: cell k of the arrival order arrives k staggers in; with a leave
    other than ``cut``, cell k of the leave order ends k staggers before the
    last, which ends with the split."""
    import composition as comp_mod

    split = clip["split"]
    n = len(split["cells"])
    duration = times_duration(clip, fps)
    arrive, leave = split.get("arrive") or {}, split.get("leave") or {}
    step_in, step_out = _stagger(arrive, split, fps), _stagger(leave, split, fps)
    out = [{} for _ in range(n)]
    for k, i in enumerate(_order(arrive, n)):
        out[i]["start"] = comp_mod.frames_for(k * step_in, fps) / fps
    leave_kind = leave.get("type", "cut")
    for k, i in enumerate(_order(leave, n)):
        early = (0.0 if leave_kind == "cut"
                 else comp_mod.frames_for((n - 1 - k) * step_out, fps) / fps)
        out[i]["end"] = round(duration - early, 6)
    for one in out:
        one["life"] = round(one["end"] - one["start"], 6)
        one["arrive"] = {"type": arrive.get("type", "none"), "seconds": _effect_seconds(arrive, fps)}
        one["leave"] = {"type": leave_kind, "seconds": _effect_seconds(leave, fps)}
    return out


def plan(clip: dict, media_info: dict, w: int, h: int, fps: float, scale: float = 1.0) -> dict:
    """The split laid out on a ``w`` x ``h`` render frame, ``scale`` of the
    project's: its region, layout and every cell's outer box, inner box
    (inside the border), crop of its source in the source's pixels as it
    shows, and times on the split's own clock. Raises ValueError for a split
    it cannot lay out."""
    import composition as comp_mod

    split = clip["split"]
    cells = split["cells"]
    n = len(cells)
    box = split.get("box")
    if box:
        rx, ry, rw, rh = (round(float(v) * scale) for v in box)
    else:
        rx, ry, rw, rh = 0, 0, w, h
    gap = (float(split["gap"]) * scale if split.get("gap") is not None
           else (STRIP_GAP_AT_1080 if split.get("layout") == "strips" else GAP_AT_1080)
           * min(w, h) / 1080)
    margin = float(split.get("margin", 0) or 0) * scale
    bw = round(_border(split.get("border"))[0] * scale)
    name = split.get("layout")
    slots = list(range(n))
    boxes = None
    if name is None:
        name, slots, boxes = choose(cells, media_info, rw, rh, gap)
        shares = [boxes[slots[i]] for i in range(n)]
    elif name == "boxes":
        shares = [(float(c["box"][0]) * scale / rw, float(c["box"][1]) * scale / rh,
                   float(c["box"][2]) * scale / rw, float(c["box"][3]) * scale / rh, "float")
                  for c in cells]
    else:
        boxes = layout_boxes(name, n, rw / rh, split.get("columns"))
        shares = boxes[:n]
    eps = 1e-6
    out = []
    for i, (cell, share, when) in enumerate(zip(cells, shares, times(clip, fps))):
        x, y, bwid, bhgt = share[:4]
        left, top = rx + x * rw, ry + y * rh
        right, bottom = left + bwid * rw, top + bhgt * rh
        if len(share) == 4:
            left += margin if x <= eps else gap / 2
            top += margin if y <= eps else gap / 2
            right -= margin if x + bwid >= 1 - eps else gap / 2
            bottom -= margin if y + bhgt >= 1 - eps else gap / 2
        x0, y0 = round(left), round(top)
        ow, oh = round(right) - x0, round(bottom) - y0
        iw, ih = ow - 2 * bw, oh - 2 * bw
        if iw < 2 or ih < 2:
            raise ValueError(f"cell {i} has no room inside its border and gaps "
                             f"({ow}x{oh} pixels)")
        path = cell.get("src") or cell.get("image")
        src = shown_size(path, media_info)
        zoom = float(cell.get("zoom", 1.0) or 1.0)
        fit = cell.get("fit", "cover")
        crop = None
        if fit == "cover" and src:
            s = max(iw / src[0], ih / src[1]) * zoom
            cw, ch = min(src[0], iw / s), min(src[1], ih / s)
            fx, fy = cell.get("focus") or [0.5, 0.5]
            cx = min(max(0.0, float(fx) * src[0] - cw / 2), src[0] - cw)
            cy = min(max(0.0, float(fy) * src[1] - ch / 2), src[1] - ch)
            crop = [round(cw), round(ch), round(cx), round(cy)]
        out.append({"index": i, "slot": slots[i], "box": [x0, y0, ow, oh],
                    "inner": [x0 + bw, y0 + bw, iw, ih], "crop": crop, "fit": fit,
                    "source": src, "path": path, "still": "image" in cell,
                    "shown": shown_share(iw, ih, src, zoom) if fit == "cover" else 1.0, **when})
    duration = comp_mod.frames_for(float(clip["duration"]), fps) / fps
    return {"region": [rx, ry, rw, rh], "layout": name, "cells": out, "duration": duration,
            "boxes": boxes or shares,
            "border": bw, "gap": gap, "radius": float(split.get("radius", 0) or 0) * scale}


# ---------------------------------------------------------------------------
# The cells as overlay clips
# ---------------------------------------------------------------------------


def _side(move: dict, key: str, box: list, w: int, h: int, k: int) -> str:
    """The side a cell slides from or to: the one named, or the frame's edge
    nearest it (left and right in turn when it is as near to both)."""
    side = move.get(key, "auto")
    if side != "auto":
        return side
    x, y, cw, ch = box
    cx, cy = x + cw / 2, y + ch / 2
    near = {"left": cx, "right": w - cx, "top": cy, "bottom": h - cy}
    least = min(near.values())
    sides = [s for s in ("left", "right", "top", "bottom") if near[s] - least < 1]
    if "left" in sides and "right" in sides:
        return "left" if k % 2 == 0 else "right"
    if "top" in sides and "bottom" in sides:
        return "top" if k % 2 == 0 else "bottom"
    return sides[0]


def _off(side: str, box: list, w: int, h: int) -> tuple[float, float]:
    """A cell's top left just beyond the frame on ``side``."""
    x, y, cw, ch = box
    return {"left": (-cw - 2, y), "right": (w + 2, y), "top": (x, -ch - 2),
            "bottom": (x, h + 2)}[side]


def _slide_keys(cell: dict, w: int, h: int, fps: float, arrive: dict, leave: dict,
                k_in: int, k_out: int) -> list[dict] | None:
    """Position keys, one a frame through each slide (eased out as it
    arrives, in as it leaves): the cell's centre as an offset from the
    frame's centre, the overlay's ``pos``."""
    x, y, cw, ch = cell["box"]

    def pos(px: float, py: float) -> list[float]:
        return [round(px - (w - cw) / 2, 3), round(py - (h - ch) / 2, 3)]

    keys: list[dict] = []
    if cell["arrive"]["type"] == "slide":
        ox, oy = _off(_side(arrive, "from", cell["box"], w, h, k_in), cell["box"], w, h)
        n = max(1, round(cell["arrive"]["seconds"] * fps))
        for f in range(n + 1):
            e = 1 - (1 - f / n) ** 3
            keys.append({"t": round(f / fps, 6), "pos": pos(ox + (x - ox) * e, oy + (y - oy) * e)})
    if cell["leave"]["type"] == "slide":
        ox, oy = _off(_side(leave, "to", cell["box"], w, h, k_out), cell["box"], w, h)
        n = max(1, round(cell["leave"]["seconds"] * fps))
        t0 = cell["life"] - n / fps
        if not keys:
            keys.append({"t": 0.0, "pos": pos(x, y)})
        t0 = max(t0, keys[-1]["t"] + 1 / fps)
        for f in range(n + 1):
            e = (f / n) ** 3
            keys.append({"t": round(t0 + f / fps, 6), "pos": pos(x + (ox - x) * e, y + (oy - y) * e)})
    return keys or None


def cell_clips(clip: dict, pl: dict, w: int, h: int, fps: float, offset: float = 0.0) -> list[dict]:
    """The overlay clips that draw the split, in the order they stack: an
    overlay split's background, then each cell with its border ring over it
    when the corners are round. ``offset`` is the split's second on the
    timeline the overlays sit on (0 on the base track's own frame)."""
    split = clip["split"]
    drawn = clip.get("_split") or {}
    arrive, leave = split.get("arrive") or {}, split.get("leave") or {}
    n = len(pl["cells"])
    in_order, out_order = _order(arrive, n), _order(leave, n)
    border_colour = _border(split.get("border"))[1] or HOUSE_ACCENT
    letterbox = split.get("background") or HOUSE_BACKGROUND
    out = []
    if drawn.get("back"):
        rx, ry, rw, rh = pl["region"]
        out.append({"image": drawn["back"], "duration": pl["duration"], "start": offset,
                    "transform": {"pos": [rx - (w - rw) / 2, ry - (h - rh) / 2]},
                    "_cell": {"size": [rw, rh], "still": True}})
    for cell in pl["cells"]:
        i = cell["index"]
        spec = split["cells"][i]
        x, y, cw, ch = cell["box"]
        keys = _slide_keys(cell, w, h, fps, arrive, leave, in_order.index(i), out_order.index(i))
        transform = {"keyframes": keys} if keys else {"pos": [x - (w - cw) / 2, y - (h - ch) / 2]}
        fades = {}
        if cell["arrive"]["type"] == "fade":
            fades["fade_in"] = cell["arrive"]["seconds"]
        if cell["leave"]["type"] == "fade":
            fades["fade_out"] = cell["leave"]["seconds"]
        iw, ih = cell["inner"][2:]
        bw = pl["border"]
        own = {"crop": cell["crop"], "size": [iw, ih], "still": cell["still"],
               "contain": cell["fit"] == "contain", "letterbox": letterbox, "life": cell["life"],
               "pad": [cw, ch, bw, border_colour] if bw else None,
               "flash_in": arrive.get("flash", "white") if cell["arrive"]["type"] == "flash" else None,
               "flash_out": leave.get("flash", "white") if cell["leave"]["type"] == "flash" else None}
        start = round(offset + cell["start"], 6)
        if cell["still"]:
            base = {"image": spec["image"], "duration": cell["life"]}
        else:
            cin, speed = float(spec.get("in", 0.0)), float(spec.get("speed", 1.0))
            base = {"src": spec["src"], "in": cin, "out": round(cin + cell["life"] * speed, 6),
                    "speed": speed, "_seek": max(0.0, cin - SEEK_PREROLL)}
        if spec.get("color") is not None:
            base["color"] = spec["color"]
        if spec.get("_correct"):
            base["_correct"] = spec["_correct"]   # renderer._mark_correction marked the cell
        if str(i) in (drawn.get("masks") or {}):
            base["mask"] = {"image": drawn["masks"][str(i)]}
        out.append({**base, "start": start, "transform": transform, **fades, "_cell": own})
        if str(i) in (drawn.get("rings") or {}):
            out.append({"image": drawn["rings"][str(i)], "duration": cell["life"], "start": start,
                        "transform": transform, **fades, "_cell": {"size": [cw, ch], "still": True}})
    return out


def video_filters(stage: str, clip: dict, *, fps: float = 30.0) -> list[str]:
    """A cell's own filters: its source cropped and scaled to the cell
    (``source`` for footage, ``graded`` for a still, which has no source
    stage), the flash_cut's frames as it arrives or leaves, and the border
    padded round it, all after its grade."""
    cell = clip.get("_cell")
    if not cell:
        return []
    from fftools import ff_color

    out: list[str] = []
    iw, ih = cell["size"]
    if stage == ("graded" if cell.get("still") else "source"):
        if cell.get("crop"):
            cw, ch, cx, cy = cell["crop"]
            out.append(f"crop={cw}:{ch}:{cx}:{cy}")
        if cell.get("contain"):
            out += [f"scale={iw}:{ih}:force_original_aspect_ratio=decrease:flags=lanczos",
                    f"pad={iw}:{ih}:(ow-iw)/2:(oh-ih)/2:color={ff_color(cell['letterbox'])}"]
        else:
            out.append(f"scale={iw}:{ih}:flags=lanczos")
        out.append("setsar=1")
    if stage == "graded":
        import transitions as transitions_mod

        if cell.get("flash_in"):
            out += transitions_mod.head_filters("flash_cut", 0.3, iw, ih, fps,
                                                {"flash": cell["flash_in"]})
        if cell.get("flash_out"):
            out += transitions_mod.tail_filters("flash_cut", 0.3, iw, ih, fps, cell["life"],
                                                {"flash": cell["flash_out"]})
        if cell.get("pad"):
            ow, oh, bw, colour = cell["pad"]
            out.append(f"pad={ow}:{oh}:{bw}:{bw}:color={ff_color(colour)}")
    return out


# ---------------------------------------------------------------------------
# The compiler's three doors: the base track's picture, an overlay track,
# the base track's sound
# ---------------------------------------------------------------------------


def composite(g, clip: dict, media_info: dict, w: int, h: int, fps: float, bg: str,
              luts: dict, canvas_scale: float, project: dict | None = None) -> str:
    """The split as a base clip's picture: a fill of its background colour
    (the fill clip's own chain) with every cell overlaid on it."""
    import compiler

    import color as color_mod
    import composition as comp_mod
    from fftools import _f

    pl = plan(clip, media_info, w, h, fps, canvas_scale)
    back = clip["split"].get("background") or HOUSE_BACKGROUND
    label = compiler._base_video_chain(g, {"fill": back, "duration": pl["duration"]}, media_info,
                                       w, h, fps, bg, luts)
    # Pinned to its frames as a media clip is: one held frame under the
    # cells, cut back after them. The overlay filter ends with the last main
    # frame's time, and would lose a split's last one at a join or a range end.
    # The cells blend at 4:4:4, as an overlay split's do: at 4:2:0 the overlay
    # rounds a cell's place down to even pixels (a cell moved 1 px, a slide
    # stepped 2 px).
    label = g.chain(label, ["tpad=stop=1:stop_mode=clone", "format=yuv444p"], g.label("sp"))
    label = _overlay_all(g, label, cell_clips(clip, pl, w, h, fps), media_info, fps, luts, project,
                         "yuv444")
    return g.chain(label, [f"trim=end_frame={comp_mod.frames_for(pl['duration'], fps)}",
                           f"fps={_f(fps)}", "format=yuv420p", color_mod.OUTPUT_PIN],
                   g.label("sp"))


def over(g, main: str, clip: dict, media_info: dict, w: int, h: int, fps: float, luts: dict,
         canvas_scale: float, project: dict | None = None) -> str:
    """A split on an overlay track: its cells overlaid on the timeline from
    its ``start``."""
    pl = plan(clip, media_info, w, h, fps, canvas_scale)
    clips = cell_clips(clip, pl, w, h, fps, offset=float(clip.get("start", 0.0)))
    # The timeline composites its overlays at 4:4:4 (compiler.compile_render).
    return _overlay_all(g, main, clips, media_info, fps, luts, project, "yuv444")


def _overlay_all(g, main: str, clips: list[dict], media_info: dict, fps: float,
                 luts: dict, project: dict | None, fmt: str) -> str:
    """Each clip overlaid on ``main`` in the timeline's own YUV. Left to
    ``format=auto`` the overlay turns the whole frame to RGB and back by
    BT.601, labelled BT.709 (pure green 172 came back 144)."""
    import compiler

    for one in clips:
        ov, start, end, x_opt, y_opt = compiler._overlay_chain(g, one, media_info, fps, luts, 1.0,
                                                               project=project)
        main = g.chain2(main, ov, f"overlay={x_opt}:{y_opt}:{compiler.overlay_window(start, end, fps)}"
                        f":eof_action=pass:format={fmt}", g.label("sp"))
    return main


def audio(g, clip: dict, media_info: dict, timeline_dur: float, fps: float,
          declick: tuple[bool, bool] = (False, False)) -> str:
    """The split's sound on the base track: the chosen cell's from its
    arrival to its end, as a base clip's sound (the split clip's gain, chain
    and fades), padded to the split's samples; silence when none is chosen.
    ``declick`` fades the split's own edges at a hard cut, as a base clip's."""
    import compiler
    from fftools import _f

    split = clip["split"]
    chosen = split.get("sound")
    if chosen is None or clip.get("mute"):
        return compiler._base_audio_chain(g, {"fill": "black", "duration": timeline_dur},
                                          media_info, timeline_dur)
    when = times(clip, fps)[int(chosen)]
    sound = _sound_clip(split, int(chosen), when)
    for key in ("volume_db", "audio", "audio_fade_in", "audio_fade_out"):
        if key in clip:
            sound[key] = clip[key]
    if clip.get("gain_keyframes"):
        sound["gain_keyframes"] = _keys_from(clip["gain_keyframes"], when["start"])
    # The cell's own edges inside the split (it arrives late, or leaves
    # early) fade as a cut does; the split's own edges are ``declick``'s.
    duration = times_duration(clip, fps)
    own = (when["start"] > 0, when["end"] < duration - 1e-6)
    label = compiler._base_audio_chain(g, sound, media_info, when["life"], declick=own)
    # The delay in samples (whole milliseconds put it up to half of one
    # early). No asetpts after it: the chain starts at 0, and adelay's own
    # first frame carries a start time that makes the muxer refuse the file.
    delay = round(when["start"] * 48000)
    samples = round(timeline_dur * 48000)
    edges = []
    if declick[0]:
        edges.append(f"afade=t=in:d={_f(compiler.DECLICK_S)}")
    if declick[1]:
        edges.append(f"afade=t=out:st={_f(max(0.0, timeline_dur - compiler.DECLICK_S))}"
                     f":d={_f(compiler.DECLICK_S)}")
    return g.chain(label, [*([f"adelay={delay}S:all=1"] if delay else []),
                           f"apad=whole_len={samples}", f"atrim=end_sample={samples}",
                           *edges, "asettb=AVTB"], g.label("ab"))


def times_duration(clip: dict, fps: float) -> float:
    """The split's length in whole frames, as ``times`` counts it."""
    import composition as comp_mod

    return comp_mod.frames_for(float(clip["duration"]), fps) / fps


def _keys_from(keys: list, start: float) -> list[dict]:
    """Gain keys on the split's clock moved to a cell arriving at ``start``:
    the keys after it shifted, and the envelope's value at the arrival as the
    first key (linear in dB between keys, held outside them)."""
    pts = sorted((float(k["t"]), float(k["gain_db"])) for k in keys)

    def at(t: float) -> float:
        if t <= pts[0][0]:
            return pts[0][1]
        for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
            if t <= t1:
                return v0 + (v1 - v0) * (t - t0) / (t1 - t0) if t1 > t0 else v1
        return pts[-1][1]
    later = [{"t": round(t - start, 6), "gain_db": v} for t, v in pts if t > start]
    return [{"t": 0.0, "gain_db": round(at(start), 6)}] + later


def _sound_clip(split: dict, chosen: int, when: dict) -> dict:
    spec = split["cells"][chosen]
    cin, speed = float(spec.get("in", 0.0)), float(spec.get("speed", 1.0))
    return {"src": spec["src"], "in": cin, "out": round(cin + when["life"] * speed, 6),
            "speed": speed}


# ---------------------------------------------------------------------------
# Paths, the fast half (brand colours, an overlay split's sound), the
# pictures drawn before the render, the memory view
# ---------------------------------------------------------------------------


def describe(clip: dict, media_info: dict, project: dict) -> str | None:
    """A split's line in the timeline report: its layout, the one chosen
    for its clips' shapes when it names none."""
    if not isinstance(clip.get("split"), dict):
        return None
    try:
        pl = plan(clip, media_info, int(project["width"]), int(project["height"]),
                  float(project.get("fps", 30)))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return "split screen"
    chosen = "" if clip["split"].get("layout") else ", chosen for the clips"
    empty = (", a box left empty for a title" if not clip["split"].get("layout")
             and len(pl["boxes"]) > len(pl["cells"]) else "")
    return f"split: {pl['layout']} of {len(pl['cells'])}{chosen}{empty}"


def _splits(comp: dict, kinds=("video", "overlay")):
    for track in comp.get("tracks", []):
        if isinstance(track, dict) and track.get("kind") in kinds:
            for clip in track.get("clips", []):
                if isinstance(clip, dict) and isinstance(clip.get("split"), dict):
                    yield track["kind"], clip


def _cells(clip: dict) -> list:
    cells = (clip.get("split") or {}).get("cells") if isinstance(clip.get("split"), dict) else None
    return [c for c in cells if isinstance(c, dict)] if isinstance(cells, list) else []


def clip_paths(clip: dict) -> list[str]:
    return [c[k] for c in _cells(clip) for k in ("src", "image") if isinstance(c.get(k), str) and c[k]]


def rewrite_paths(clip: dict, mapping: dict) -> None:
    for cell in _cells(clip):
        for key in ("src", "image"):
            if cell.get(key) in mapping:
                cell[key] = mapping[cell[key]]


async def resolve(resolved: dict, resolve_path, problems: list) -> None:
    """The fast half, on the render's copy: the colours a split leaves out
    taken from its brand file (or the workspace's brand.json, or the house
    brand), and an overlay split's chosen sound put on an audio track (an
    overlay carries no sound of its own)."""
    from motion_engine import templates as templates_mod

    import color as color_mod

    brands: dict = {}
    for kind, clip in list(_splits(resolved)):
        split = clip["split"]
        try:
            width, colour = _border(split.get("border"))
        except (TypeError, ValueError):
            continue  # the rules say what is wrong with it
        wants_back = kind == "video" and split.get("background") is None
        if wants_back or (width and colour is None):
            name = split.get("brand")
            if name not in brands:
                try:
                    brands[name] = (await templates_mod._load_brand(name, resolve_path))[0]["colors"]
                except (templates_mod.TemplateError, ValueError, OSError) as exc:
                    # The workspace's own brand.json is read when it is there:
                    # one that cannot be read leaves the house colours.
                    issue(problems, "error" if name else "warning", "split.brand",
                          f"{exc}: " + ("set the split's colours, or fix the brand file" if name
                                        else "the split takes the house colours"))
                    brands[name] = {}
            colours = brands[name]

            def pick(key: str, house: str) -> str:
                value = colours.get(key)
                return value if color_mod.is_colour(value) else house

            if wants_back:
                split["background"] = pick("background", HOUSE_BACKGROUND)
            if width and colour is None:
                split["border"] = {"width": width, "color": pick("accent", HOUSE_ACCENT)}
    for kind, clip in list(_splits(resolved, ("overlay",))):
        chosen = clip["split"].get("sound")
        cells = _cells(clip)
        if (isinstance(chosen, int) and not isinstance(chosen, bool) and 0 <= chosen < len(cells)
                and cells[chosen].get("src") and not clip.get("mute")):
            fps = float(resolved.get("project", {}).get("fps", 30) or 30)
            try:
                when = times(clip, fps)[chosen]
            except (KeyError, TypeError, ValueError):
                continue
            import compiler
            import composition as comp_mod

            # On the frames its picture shows: the split starts on the frame
            # its time names (as an overlay does), the cell's sound with its
            # picture, faded at both ends as a cut's sound is.
            starts = comp_mod.frames_for(float(clip.get("start", 0)), fps) / fps
            sound = {**_sound_clip(clip["split"], chosen, when),
                     "start": round(starts + when["start"], 6),
                     "fade_in": compiler.DECLICK_S, "fade_out": compiler.DECLICK_S}
            gain = clip.get("gain_db", clip.get("volume_db"))
            if gain is not None:
                sound["gain_db"] = gain
            track = next((t for t in resolved["tracks"] if t.get("kind") == "audio"), None)
            if track is None:
                track = {"kind": "audio", "clips": []}
                resolved["tracks"].append(track)
            track["clips"].append(sound)


def _rgba(colour: str) -> tuple[int, int, int, int]:
    """A colour of the composition (``#rrggbb``, ``0xrrggbb``, a name, an
    ``@alpha``) as RGBA for a drawn picture."""
    from PIL import ImageColor

    text, _, alpha = colour.strip().partition("@")
    if text.lower().startswith("0x"):
        text = "#" + text[2:]
    rgb = ImageColor.getrgb(text)[:3]
    return (*rgb, round(255 * float(alpha)) if alpha else 255)


def _rounded(size: tuple[int, int], radius: float, inner: tuple | None = None,
             inner_radius: float = 0.0):
    """A gray picture: white inside a rounded rectangle of ``size`` (less a
    rounded hole ``inner`` = (x, y, w, h)), drawn four times larger and
    shrunk, so its edges are smooth."""
    from PIL import Image, ImageDraw

    k = 4
    w, h = size
    big = Image.new("L", (w * k, h * k), 0)
    draw = ImageDraw.Draw(big)
    draw.rounded_rectangle([0, 0, w * k - 1, h * k - 1], radius=min(radius, w / 2, h / 2) * k,
                           fill=255)
    if inner:
        x, y, iw, ih = inner
        draw.rounded_rectangle([x * k, y * k, (x + iw) * k - 1, (y + ih) * k - 1],
                               radius=min(inner_radius, iw / 2, ih / 2) * k, fill=0)
    return big.resize((w, h), Image.Resampling.BOX)


async def prepare(comp: dict, media_info: dict, *, issues: list, tmp=None, **ctx) -> None:
    """Draw what the overlay clips of each split read as pictures, at the
    project's size: each cell's round corners (its mask), its border ring
    over the corners, an overlay split's background."""
    if tmp is None:
        return
    from PIL import Image

    proj = comp["project"]
    w, h, fps = int(proj["width"]), int(proj["height"]), float(proj.get("fps", 30))
    for n, (kind, clip) in enumerate(_splits(comp)):
        pl = plan(clip, media_info, w, h, fps)
        split = clip["split"]
        drawn: dict = {"masks": {}, "rings": {}}
        radius, bw = pl["radius"], pl["border"]
        colour = _border(split.get("border"))[1] or HOUSE_ACCENT
        for cell in pl["cells"]:
            cw, ch = cell["box"][2:]
            if radius <= 0:
                continue
            mask = tmp / f"split{n}-mask{cell['index']}.png"
            _rounded((cw, ch), radius).save(mask)
            drawn["masks"][str(cell["index"])] = str(mask)
            if bw:
                ring = Image.new("RGBA", (cw, ch), _rgba(colour))
                ring.putalpha(_rounded((cw, ch), radius, (bw, bw, cw - 2 * bw, ch - 2 * bw),
                                       max(0.0, radius - bw)))
                path = tmp / f"split{n}-ring{cell['index']}.png"
                ring.save(path)
                drawn["rings"][str(cell["index"])] = str(path)
        if kind == "overlay" and split.get("background"):
            rw, rh = pl["region"][2:]
            path = tmp / f"split{n}-back.png"
            Image.new("RGBA", (rw, rh), _rgba(split["background"])).save(path)
            drawn["back"] = str(path)
        clip["_split"] = drawn


def as_overlays(comp: dict, media_info: dict) -> list[dict]:
    """Every overlay clip of the composition, each split's (on either
    track) as the clips its cells open, at their seconds on the timeline:
    what the memory estimate counts."""
    import composition as comp_mod

    fps = float(comp["project"].get("fps", 30))
    found: list[dict] = []

    def cells_of(clip: dict, at: float, base: bool = False) -> list[dict]:
        out = []
        for spec, when in zip(clip["split"]["cells"], times(clip, fps)):
            # A base split's cells take the project's correction, as the
            # base track's footage does (the estimate reads ``_base_cell``).
            one = {"start": at + when["start"], **({"_base_cell": True} if base else {})}
            if spec.get("image"):
                one.update(image=spec["image"], duration=when["life"])
            else:
                cin, speed = float(spec.get("in", 0.0)), float(spec.get("speed", 1.0))
                # A cell opens its own input from its seek, as ``resolve`` writes it.
                one.update(src=spec["src"], **{"in": cin}, out=cin + when["life"] * speed,
                           speed=speed, _seek=max(0.0, cin - SEEK_PREROLL))
            if spec.get("color") is not None:
                one["color"] = spec["color"]
            out.append(one)
        return out

    clips = comp_mod.base_track(comp).get("clips", [])
    if any(isinstance(c.get("split"), dict) for c in clips):
        entries = comp_mod.compute_timeline(comp, media_info)["base"]
        for e, clip in zip(entries, clips):
            if isinstance(clip.get("split"), dict):
                found += cells_of(clip, e["start"], base=True)
    for track in comp.get("tracks", []):
        if track.get("kind") != "overlay":
            continue
        for clip in track.get("clips", []):
            if isinstance(clip.get("split"), dict):
                found += cells_of(clip, float(clip.get("start", 0.0)))
            else:
                found.append(clip)
    return found


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def _is_index(value, n: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < n


def _validate_move(move, key: str, kinds: tuple, n: int, split: dict, where: str,
                   issues: list) -> None:
    if move is None:
        return
    w = f"{where}.{key}"
    if not isinstance(move, dict):
        issue(issues, "error", w, f"{key} is an object: {{type: {'|'.join(kinds)}, stagger?, ...}}")
        return
    unknown = set(move) - MOVE_KEYS
    if unknown:
        issue(issues, "warning", w, f"unknown {key} keys ignored: {sorted(unknown)} "
              f"(known: {', '.join(sorted(MOVE_KEYS))})")
    if move.get("type", kinds[0]) not in kinds:
        issue(issues, "error", w, f"type must be one of {', '.join(kinds)}")
    if "stagger" in move and "stagger_beats" in move:
        issue(issues, "error", w, "give stagger (frames) or stagger_beats, not both")
    if "stagger" in move and not in_range(move["stagger"], 0, 120):
        issue(issues, "error", w, "stagger is 0 to 120 frames")
    if "stagger_beats" in move:
        if not in_range(move["stagger_beats"], 0, 16):
            issue(issues, "error", w, "stagger_beats is 0 to 16 beats")
        if split.get("bpm") is None:
            issue(issues, "error", w, "stagger_beats needs the split's bpm (the music's tempo)")
    if "duration" in move and not in_range(move["duration"], 0.04, 3):
        issue(issues, "error", w, "duration is 0.04 to 3 seconds")
    side = "from" if key == "arrive" else "to"
    other = "to" if key == "arrive" else "from"
    if other in move:
        issue(issues, "error", w, f"{key} names its side with {side}")
    if side in move and move[side] not in SIDES:
        issue(issues, "error", w, f"{side} must be one of {', '.join(SIDES)}")
    if "flash" in move and move["flash"] not in ("white", "black"):
        issue(issues, "error", w, "flash is white or black")
    order = move.get("order")
    if order is not None and order != "reverse" and not (
            isinstance(order, list) and all(_is_index(i, n) for i in order)
            and sorted(order) == list(range(n))):
        issue(issues, "error", w, f"order is \"reverse\" or every cell's index once, as [{', '.join(map(str, range(n)))}]")


def _validate_cell(cell, i: int, kind: str, layout, where: str, issues: list, *, exists,
                   media_info, project) -> None:
    import composition as comp_mod

    w = f"{where}.cells[{i}]"
    if not isinstance(cell, dict):
        issue(issues, "error", w, 'a cell is an object: {"src": path, "in": seconds}')
        return
    unknown = set(cell) - CELL_KEYS
    if unknown:
        issue(issues, "error", w, f"a cell has no {', '.join(sorted(unknown))} "
              f"(it takes {', '.join(sorted(CELL_KEYS))})")
    sources = [k for k in ("src", "image") if cell.get(k)]
    if len(sources) != 1:
        issue(issues, "error", w, "a cell needs src (a video) or image (a still), one of them")
        return
    path = cell[sources[0]]
    if not isinstance(path, str):
        issue(issues, "error", w, f"{sources[0]} is a file's path")
        return
    if exists is not None and not exists(path):
        issue(issues, "error", w, f"file not found: {path}")
    elif media_info is not None and path in media_info and sources[0] == "src":
        if not media_info[path].get("has_video"):
            issue(issues, "error", w, f"'{path}' has no video stream")
    if "in" in cell and (sources[0] == "image" or not in_range(cell["in"], 0, 86400)):
        issue(issues, "error", w, "in is a video cell's second to start from, 0 or more")
    if "speed" in cell and (sources[0] == "image" or not in_range(cell["speed"], 0.1, 4)):
        issue(issues, "error", w, "speed is 0.1 to 4, on a video cell")
    if cell.get("fit", "cover") not in FITS:
        issue(issues, "error", w, "fit is cover (fills the cell) or contain (all of the clip)")
    focus = cell.get("focus")
    if focus is not None and (not isinstance(focus, (list, tuple)) or len(focus) != 2
                              or not all(in_range(v, 0, 1) for v in focus)):
        issue(issues, "error", w, "focus is [x, y], each 0 to 1 of the source as it shows "
              "(0.5, 0.3 keeps a face in the upper third)")
    if "zoom" in cell and not in_range(cell["zoom"], 1, 4):
        issue(issues, "error", w, "zoom is 1 to 4")
    if layout == "boxes":
        box = cell.get("box")
        if (not isinstance(box, (list, tuple)) or len(box) != 4
                or not all(in_range(v, -8192, 8192) for v in box) or box[2] < 2 or box[3] < 2):
            issue(issues, "error", w, "with layout boxes each cell needs box: [x, y, width, height] "
                  "in the split's pixels")
    elif "box" in cell:
        issue(issues, "warning", w, "box is read with layout boxes only: ignored")
    if cell.get("color") is not None:
        comp_mod._validate_color_field(
            cell["color"], w + ".color", issues, exists, kind="overlay",
            skind="media" if sources[0] == "src" else "image",
            media_entry=(media_info or {}).get(path), container=cell)


def validate_clip(clip: dict, kind: str, where: str, issues: list, *,
                  exists=None, media_info: dict | None = None, project: dict | None = None) -> None:
    split = clip.get("split")
    if split is None:
        return
    ws = where + ".split"
    if kind == "audio":
        issue(issues, "error", where, "a split goes on the base track or an overlay track")
        return
    if not isinstance(split, dict):
        issue(issues, "error", ws, 'split is an object: {"cells": [{"src": path}, ...]}')
        return
    foreign = sorted(set(clip) - OWN_KEYS - {k for k in clip if str(k).startswith("_")}
                     - {"src", "image", "fill"})
    if foreign:
        issue(issues, "error", where, f"{', '.join(foreign)} do not apply to a split: its cells "
              "carry their own in, speed, fit and color")
    if kind == "overlay":
        base_only = [k for k in BASE_ONLY if k in clip]
        if base_only:
            issue(issues, "error", where, f"on an overlay track a split takes no "
                  f"{', '.join(base_only)}: grade each cell with its own color")
    elif "box" in split:
        issue(issues, "error", ws, "box places an overlay split; on the base track a split "
              "fills the frame")
    unknown = set(split) - SPLIT_KEYS
    if unknown:
        issue(issues, "warning", ws, f"unknown split keys ignored: {sorted(unknown)} "
              f"(known: {', '.join(sorted(SPLIT_KEYS))})")
    cells = split.get("cells")
    if not isinstance(cells, list) or not MIN_CELLS <= len(cells) <= MAX_CELLS:
        count = len(cells) if isinstance(cells, list) else 0
        issue(issues, "error", ws, f"a split holds {MIN_CELLS} to {MAX_CELLS} cells, this one "
              f"has {count}")
        return
    n = len(cells)
    layout = split.get("layout")
    if layout is not None:
        if layout != "boxes" and layout not in LAYOUTS:
            issue(issues, "error", ws, f"layout is one of {', '.join([*LAYOUTS, 'boxes'])}, "
                  "or left out to fit the clips' shapes")
        elif layout != "boxes" and n not in LAYOUTS[layout][0]:
            issue(issues, "error", ws, f"the layout {layout} holds "
                  f"{_said_counts(LAYOUTS[layout][0])} cells, the split has {n}")
    if "columns" in split and (layout not in (None, "grid") or not _is_index(split["columns"], n + 1)
                               or split["columns"] < 1):
        issue(issues, "error", ws, f"columns is 1 to {n}, with layout grid")
    for i, cell in enumerate(cells):
        _validate_cell(cell, i, kind, layout, ws, issues, exists=exists, media_info=media_info,
                       project=project)
    for key, hi in (("gap", 400), ("margin", 400), ("radius", 2000)):
        if key in split and not in_range(split[key], 0, hi):
            issue(issues, "error", ws, f"{key} is 0 to {hi} pixels")
    border = split.get("border")
    if border is not None:
        try:
            width, colour = (_border(border) if isinstance(border, (dict, int, float))
                             and not isinstance(border, bool) else (None, None))
        except (TypeError, ValueError):
            width, colour = None, None
        if width is None or not in_range(width, 0, 200):
            issue(issues, "error", ws, 'border is a width in pixels (0 to 200) or {"width": 6, '
                  '"color": "#ffffff"}')
        if isinstance(border, dict) and set(border) - {"width", "color"}:
            issue(issues, "warning", ws, "border takes width and color")
        if colour is not None and not _is_colour(colour):
            issue(issues, "error", ws, "border color must be a colour, such as #ffffff or white")
    if split.get("background") is not None and not _is_colour(split["background"]):
        issue(issues, "error", ws, "background must be a colour, such as #0f1115 or black")
    if kind == "overlay" and "box" in split:
        box = split["box"]
        if (not isinstance(box, (list, tuple)) or len(box) != 4
                or not all(in_range(v, -8192, 8192) for v in box) or box[2] < 16 or box[3] < 16):
            issue(issues, "error", ws, "box is [x, y, width, height] in project pixels")
    if "bpm" in split and not in_range(split["bpm"], 30, 300):
        issue(issues, "error", ws, "bpm is 30 to 300")
    if "brand" in split and not isinstance(split["brand"], str):
        issue(issues, "error", ws, "brand is a brand file's path")
    _validate_move(split.get("arrive"), "arrive", ARRIVALS, n, split, ws, issues)
    _validate_move(split.get("leave"), "leave", LEAVES, n, split, ws, issues)
    sound = split.get("sound")
    if sound is not None:
        if not _is_index(sound, n):
            issue(issues, "error", ws, f"sound is the index of the cell whose sound plays, 0 to {n - 1}")
        elif not isinstance(cells[sound], dict) or not cells[sound].get("src"):
            issue(issues, "error", ws, f"cell {sound} is a still: it has no sound")
        elif (media_info is not None and cells[sound]["src"] in media_info
              and not media_info[cells[sound]["src"]].get("has_audio")):
            issue(issues, "warning", ws, f"cell {sound}'s clip has no sound: the split is silent")
    if any(i["level"] == "error" for i in issues) or project is None:
        return
    _check_plan(clip, kind, ws, issues, media_info or {}, project)


def _is_colour(value) -> bool:
    import color as color_mod

    return color_mod.is_colour(value)


def _check_plan(clip: dict, kind: str, where: str, issues: list, media_info: dict,
                project: dict) -> None:
    """The rules that need the split laid out: its times, its clips' length,
    a cell too small to read, a clip cropped hard."""
    try:
        w, h = int(project["width"]), int(project["height"])
        fps = float(project.get("fps", 30) or 30)
        if not in_range(clip.get("duration"), 0.05, 3600):
            return
        pl = plan(clip, media_info, w, h, fps)
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        issue(issues, "error", where, f"the split cannot be laid out: {exc}")
        return
    split = clip["split"]
    short = min(w, h)
    for cell in pl["cells"]:
        i, wc = cell["index"], f"{where}.cells[{cell['index']}]"
        if cell["start"] >= pl["duration"]:
            issue(issues, "error", wc, f"cell {i} arrives at {cell['start']:.2f} s, after the split "
                  f"ends at {pl['duration']:.2f} s: lower the stagger or lengthen the split")
            continue
        need = cell["arrive"]["seconds"] + (cell["leave"]["seconds"]
                                            if cell["leave"]["type"] != "cut" else 0.0)
        if cell["life"] < need - 1e-6:
            issue(issues, "error", wc, f"cell {i} shows for {cell['life']:.2f} s, shorter than its "
                  f"arrival and leaving ({need:.2f} s): lower the staggers or lengthen the split")
        spec = split["cells"][i]
        if spec.get("src") and spec["src"] in media_info:
            have = float(media_info[spec["src"]].get("duration") or 0)
            cin = float(spec.get("in", 0.0))
            used = cell["life"] * float(spec.get("speed", 1.0))
            if have and used > have + 0.05:
                issue(issues, "error", wc, f"cell {i} plays {used:.2f} s of its clip, which has "
                      f"{have:.2f} s: give it a longer clip, or shorten the split")
            elif have and cin + used > have + 0.05:
                issue(issues, "error", wc, f"cell {i} plays {used:.2f} s of its clip from {cin:g} s, "
                      f"which has {have:.2f} s: start it by {have - used:.2f} s, or shorten the split")
        iw, ih = cell["inner"][2:]
        if min(iw, ih) < MIN_SIDE_SHARE * short:
            issue(issues, "warning", wc, f"cell {i} is {iw}x{ih} pixels: too small to read on a "
                  "phone. Use fewer cells, or a layout with bigger ones")
        # Strips are slices on purpose.
        if cell["shown"] < MIN_SHOWN and cell["source"] and pl["layout"] != "strips":
            sw, sh = cell["source"]
            shape = "portrait" if sh > sw * 1.1 else "landscape" if sw > sh * 1.1 else "square"
            cell_shape = "tall" if ih > iw * 1.1 else "wide" if iw > ih * 1.1 else "square"
            issue(issues, "warning", wc, f"cell {i} shows {round(cell['shown'] * 100)}% of its "
                  f"{shape} clip in a {cell_shape} {iw}x{ih} cell: put it in a cell of its "
                  "shape, give it fit: contain, or leave layout out to fit the clips' shapes")


# ---------------------------------------------------------------------------
# Faces cut by their cell (validate_composition, asset-aware)
# ---------------------------------------------------------------------------

_FACES: dict = {}
_FACES_KEPT = 256


async def face_issues(resolved: dict, media_info: dict) -> list[dict]:
    """A warning for each face a cell cuts: faces found at the start, middle
    and end of the stretch each cell plays, mapped through its crop. The
    detections are kept by file and second, so an edit that moves only the
    crop asks no frame again."""
    import asyncio

    import colormatch
    import reframe

    proj = resolved.get("project") or {}
    found: list[dict] = []
    try:
        w, h, fps = int(proj["width"]), int(proj["height"]), float(proj.get("fps", 30))
    except (KeyError, TypeError, ValueError):
        return found
    for t_i, track in enumerate(resolved.get("tracks", [])):
        if not isinstance(track, dict) or track.get("kind") not in ("video", "overlay"):
            continue
        for c_i, clip in enumerate(track.get("clips", [])):
            if not isinstance(clip, dict) or not isinstance(clip.get("split"), dict):
                continue
            try:
                pl = plan(clip, media_info, w, h, fps)
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                continue
            for cell in pl["cells"]:
                spec = clip["split"]["cells"][cell["index"]]
                if not cell["crop"] or not cell["source"]:
                    continue
                path = cell["path"]
                cin = float(spec.get("in", 0.0)) if spec.get("src") else 0.0
                span = cell["life"] * float(spec.get("speed", 1.0)) if spec.get("src") else 0.0
                faces = []
                for t in sorted({round(cin + span * f, 2) for f in (0.05, 0.5, 0.95)}):
                    key = (path, t)
                    if key not in _FACES:
                        try:
                            frame = (await colormatch._grab_frames(path, [t]))[0]
                            boxes = await asyncio.to_thread(reframe.detect_face_boxes_bgr, frame)
                        except (ValueError, RuntimeError, OSError):
                            boxes, frame = [], None
                        k = cell["source"][0] / frame.shape[1] if frame is not None else 1.0
                        _FACES[key] = [tuple(v * k for v in b) for b in boxes]
                        while len(_FACES) > _FACES_KEPT:
                            _FACES.pop(next(iter(_FACES)))
                    faces += _FACES[key]
                where = f"tracks[{t_i}].clips[{c_i}].split.cells[{cell['index']}]"
                cut = cut_faces(faces, cell["crop"], cell["source"])
                missed = None if cut or spec.get("focus") else missed_face(faces, cell["crop"],
                                                                         cell["source"])
                if cut:
                    fx, fy, share = cut[0]
                    found.append({"level": "warning", "where": where,
                                  "message": f"cell {cell['index']} cuts a face ({round(share * 100)}% of "
                                             f"it outside the cell): focus [{fx:.2f}, {fy:.2f}] keeps it in"})
                elif missed:
                    found.append({"level": "warning", "where": where,
                                  "message": f"cell {cell['index']} shows none of the faces in its clip: "
                                             f"focus [{missed[0]:.2f}, {missed[1]:.2f}] brings the largest in"})
    return found


def cut_faces(faces: list, crop: list, source: tuple[int, int]) -> list[tuple[float, float, float]]:
    """The faces a crop cuts, the worst first: each as the focus that
    centres it (shares of the source) and the share of it outside. A face
    wholly outside is the crop's choice, not a cut."""
    cw, ch, cx, cy = crop
    out = []
    for x, y, fw, fh in faces:
        if fw <= 0 or fh <= 0:
            continue
        ix = max(0.0, min(x + fw, cx + cw) - max(x, cx))
        iy = max(0.0, min(y + fh, cy + ch) - max(y, cy))
        outside = 1 - ix * iy / (fw * fh)
        if FACE_CUT < outside < 0.98:
            out.append((min(1.0, max(0.0, (x + fw / 2) / source[0])),
                        min(1.0, max(0.0, (y + fh / 2) / source[1])), outside))
    return sorted(out, key=lambda f: -f[2])


def missed_face(faces: list, crop: list, source: tuple[int, int]) -> tuple[float, float] | None:
    """The focus that centres the largest face when a crop shows none of
    them (each at least mostly outside): a centred cell that misses the
    person at the frame's side."""
    cw, ch, cx, cy = crop
    shown = largest = None
    for x, y, fw, fh in faces:
        if fw <= 0 or fh <= 0:
            continue
        ix = max(0.0, min(x + fw, cx + cw) - max(x, cx))
        iy = max(0.0, min(y + fh, cy + ch) - max(y, cy))
        if ix * iy / (fw * fh) >= 1 - FACE_CUT:
            shown = True
        if largest is None or fw * fh > largest[2] * largest[3]:
            largest = (x, y, fw, fh)
    if shown or largest is None:
        return None
    x, y, fw, fh = largest
    return (min(1.0, max(0.0, (x + fw / 2) / source[0])), min(1.0, max(0.0, (y + fh / 2) / source[1])))
