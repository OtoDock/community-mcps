"""check_motion: what a motion clip or page does that a viewer stumbles on.

A rendered clip is read through its frames (``analysis.filmstrip`` takes
them, a few a second, in one ffmpeg run a span): a frozen stretch and a plain
frame 0; its scenes are its shots (``analysis._detect_shots``). A page is
captured as a clip is, a few frames a second, and each frame's text is read
from the page too: text shown for less than its reading time, an element
outside the safe areas, text of low contrast, and a font that fell back. No
full frame is kept once it is read. Both answers come with one sheet of the
frames where the scenes start (``analysis._grid``).

A transparent page or clip is an overlay: it is seen over a dark backdrop,
and its still stretches and its frame 0 belong to the edit it goes into.
"""

import asyncio
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import analysis
import fftools
import motion
import shared
from shared import in_thread_until_cancelled
from motion_engine import page as page_mod
from motion_engine import templates as templates_mod

# Nothing moving for this long is a frozen stretch: something always moves.
FROZEN_S = 1.5
# A pixel that changes by less than this between two frames is noise: a
# keyframe of the tool's own stream moves a still pixel by up to 12 levels
# (measured), and a moving element changes its pixels by far more.
STILL_LEVELS = 24
# The mean change between two frames above which a new scene starts.
SCENE_LEVELS = 40.0
# The safe areas: graphics inside the middle 90% of each side, text inside
# the middle 80%.
ACTION_SAFE = 0.90
TITLE_SAFE = 0.80
# WCAG's least contrast: 3:1 for large text, 4.5:1 for the rest. Text is
# large from this share of the frame's height.
CONTRAST_LARGE = 3.0
CONTRAST_SMALL = 4.5
LARGE_TEXT = 0.035
# How many frames a second are read, and the most a check reads.
CHECK_FPS = 10
CLIP_SAMPLES_PER_S = 4
CLIP_SAMPLES_MAX = 240
SHEET_MAX = 12
# analyze_video's own threshold for a new shot.
SHOT_THRESHOLD = 27.0
STRIP_HEIGHT = 180

# One frame's text and graphics, read in the page as the frame is drawn.
INSPECT_JS = r"""
(() => {
  const W = innerWidth, H = innerHeight;
  const keys = globalThis.__vtCheckKeys || (globalThis.__vtCheckKeys = new WeakMap());
  let next = globalThis.__vtCheckNext || 0;
  const key = (el) => { if (!keys.has(el)) keys.set(el, ++next); globalThis.__vtCheckNext = next; return keys.get(el); };
  const shown = (el) => {
    let opacity = 1;
    for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const s = getComputedStyle(e);
      if (s.display === 'none' || s.visibility === 'hidden') return 0;
      opacity *= parseFloat(s.opacity);
    }
    return opacity;
  };
  const texts = [], graphics = [];
  const owners = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const el = n.parentElement;
    if (!el || owners.has(el) || !n.textContent.trim() || /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE)$/.test(el.tagName)) continue;
    owners.add(el);
    const range = document.createRange();
    range.selectNodeContents(el);
    const r = range.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    const s = getComputedStyle(el);
    texts.push({ key: key(el), text: el.textContent.replace(/\s+/g, ' ').trim().slice(0, 200), x: r.left, y: r.top,
                 w: r.width, h: r.height, opacity: shown(el), color: s.color, family: s.fontFamily,
                 size: parseFloat(s.fontSize) });
  }
  for (const el of document.body.querySelectorAll('img, svg, video, canvas, [style*="background"], div')) {
    if (el.closest('svg') && el.tagName.toLowerCase() !== 'svg') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || (r.width > W * 0.6 && r.height > H * 0.6)) continue;
    const s = getComputedStyle(el);
    const painted = /^(IMG|VIDEO|CANVAS)$/.test(el.tagName) || el.tagName.toLowerCase() === 'svg'
      || (s.backgroundColor !== 'rgba(0, 0, 0, 0)' && s.backgroundColor !== 'transparent') || s.backgroundImage !== 'none';
    if (!painted || owners.has(el)) continue;
    graphics.push({ key: key(el), name: el.id ? `#${el.id}` : el.tagName.toLowerCase()
                    + (el.classList.length ? '.' + el.classList[0] : ''),
                    x: r.left, y: r.top, w: r.width, h: r.height, opacity: shown(el) });
  }
  return { texts, graphics };
})()
"""

# Each first family a page names, and whether the browser has it: a family
# it lacks measures the same as the fallback it names after it.
FONTS_JS = r"""
(families) => {
  const g = document.createElement('canvas').getContext('2d');
  const probe = 'Hamburgefontsiv 0123456789 ÆØÅ';
  const width = (font) => { g.font = font; return g.measureText(probe).width; };
  const out = {};
  for (const family of families) {
    out[family] = ['monospace', 'serif'].some((base) => width(`72px "${family}", ${base}`) !== width(`72px ${base}`));
  }
  return out;
}
"""
_GENERIC = {"serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui", "ui-serif", "ui-sans-serif",
            "ui-monospace", "ui-rounded", "emoji", "math", "fangsong", "-apple-system", "inherit", "initial"}


@dataclass
class Sample:
    t: float
    picture: object  # a PIL image, the frame at STRIP_HEIGHT or its own size
    texts: list = field(default_factory=list)
    graphics: list = field(default_factory=list)


# --- the rules -----------------------------------------------------------------------


def _changed(a, b) -> tuple[int, float]:
    """The largest change of a pixel between two frames, and the mean."""
    from PIL import ImageChops, ImageStat
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
    return max(high for _, high in diff.getextrema()), sum(ImageStat.Stat(diff).mean) / 3


def frozen_stretches(samples: list[Sample]) -> list[tuple[float, float]]:
    """Each stretch of FROZEN_S or more in which no pixel changes."""
    out, start = [], None
    for prev, cur in zip(samples, samples[1:]):
        still = _changed(prev.picture, cur.picture)[0] < STILL_LEVELS
        if still and start is None:
            start = prev.t
        if start is not None and (not still or cur is samples[-1]):
            end = cur.t if still else prev.t
            if end - start >= FROZEN_S - 1e-6:
                out.append((start, end))
            start = None
    return out


def plain_colour(picture) -> str | None:
    """The colour of a frame that is one colour, else None."""
    rgb = picture.convert("RGB")
    if max(high - low for low, high in rgb.getextrema()) >= 16:
        return None
    from PIL import ImageStat
    r, g, b = (round(v) for v in ImageStat.Stat(rgb).mean)
    return f"#{r:02x}{g:02x}{b:02x}"


def scene_starts(samples: list[Sample]) -> list[float]:
    """The times a new scene starts: the first frame, and each frame that
    differs from the one before by more than SCENE_LEVELS on average."""
    starts = [samples[0].t] if samples else []
    for prev, cur in zip(samples, samples[1:]):
        if _changed(prev.picture, cur.picture)[1] > SCENE_LEVELS:
            starts.append(cur.t)
    return starts


reading_time = templates_mod.reading_time


def short_texts(samples: list[Sample], step: float, duration: float) -> list[tuple[str, float, float]]:
    """Each text on screen for less than its reading time: (text, shown, needed).
    A text is on screen in a frame when it is at least half opaque."""
    shown: dict[int, float] = {}
    words: dict[int, str] = {}
    for sample in samples:
        for text in sample.texts:
            if text["opacity"] >= 0.5:
                shown[text["key"]] = shown.get(text["key"], 0.0) + step
                if len(text["text"]) > len(words.get(text["key"], "")):
                    words[text["key"]] = text["text"]
    out = []
    for key, seconds in shown.items():
        needed = min(reading_time(words[key]), duration)
        if seconds < needed - step / 2:
            out.append((words[key], seconds, needed))
    return out


def outside_safe(samples: list[Sample], width: int, height: int) -> list[tuple[str, str, float, str]]:
    """Each element that leaves its safe area while it shows, once:
    (what, which area, when, where)."""
    out, told = [], set()
    for sample in samples:
        for kind, items, share in (("text", sample.texts, TITLE_SAFE), ("graphic", sample.graphics, ACTION_SAFE)):
            margin_x, margin_y = width * (1 - share) / 2, height * (1 - share) / 2
            for item in items:
                if item["opacity"] < 0.5 or item["key"] in told:
                    continue
                x0, y0, x1, y1 = item["x"], item["y"], item["x"] + item["w"], item["y"] + item["h"]
                if x1 <= 0 or y1 <= 0 or x0 >= width or y0 >= height:
                    continue  # off the frame: entering or leaving
                sides = []
                if x0 < margin_x - 0.5:
                    sides.append(f"left {x0 / width:.0%}")
                if x1 > width - margin_x + 0.5:
                    sides.append(f"right {x1 / width:.0%}")
                if y0 < margin_y - 0.5:
                    sides.append(f"top {y0 / height:.0%}")
                if y1 > height - margin_y + 0.5:
                    sides.append(f"bottom {y1 / height:.0%}")
                if sides:
                    told.add(item["key"])
                    name = f"\"{_short(item['text'])}\"" if kind == "text" else item["name"]
                    out.append((name, f"{share:.0%}", sample.t, ", ".join(sides)))
    return out


def _luminance(rgb) -> float:
    def channel(v):
        v /= 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = rgb[:3]
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a, b) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _parse_rgb(css: str):
    parts = css[css.index("(") + 1:css.index(")")].replace("/", ",").split(",")
    return tuple(float(p) for p in parts[:3])


def measure_behind(frame, texts: list) -> None:
    """What is behind each opaque text of a frame, kept on the text as
    ``behind``: the frame's median colour in the text's box (the strokes are
    a small part of it). Only this is kept of the frame."""
    from PIL import ImageStat
    for text in texts:
        if text["opacity"] < 0.9:
            continue
        box = (max(0, int(text["x"])), max(0, int(text["y"])),
               min(frame.width, int(text["x"] + text["w"])), min(frame.height, int(text["y"] + text["h"])))
        if box[2] - box[0] >= 2 and box[3] - box[1] >= 2:
            text["behind"] = ImageStat.Stat(frame.crop(box)).median


def low_contrast(samples: list[Sample], height: int) -> list[tuple[str, float, float, float]]:
    """Each text whose colour stands out too little from what is behind it
    (``measure_behind``), once: (text, ratio, least, when)."""
    out, told = [], set()
    for sample in samples:
        for text in sample.texts:
            if text["opacity"] < 0.9 or text["key"] in told or "behind" not in text:
                continue
            behind = text["behind"]
            try:
                colour = _parse_rgb(text["color"])
            except ValueError:
                continue
            ratio = contrast(colour, behind)
            least = CONTRAST_LARGE if text["size"] >= LARGE_TEXT * height else CONTRAST_SMALL
            if ratio < least:
                told.add(text["key"])
                out.append((_short(text["text"]), ratio, least, sample.t))
    return out


def first_families(samples: list[Sample]) -> list[str]:
    families = []
    for sample in samples:
        for text in sample.texts:
            first = text["family"].split(",")[0].strip().strip("'\"")
            if first and first.lower() not in _GENERIC and first not in families:
                families.append(first)
    return families


def _short(text: str) -> str:
    return text if len(text) <= 40 else text[:37] + "..."


# --- reading frames ------------------------------------------------------------------


async def _strip(path: str, times: list[float], scratch: Path, n: int) -> list:
    """The frames of ``path`` at ``times`` through the filmstrip, each cut
    out of the strip."""
    from PIL import Image
    out = scratch / f"strip{n}.jpg"
    await analysis.filmstrip(path, times, STRIP_HEIGHT, str(out))
    picture = Image.open(out).convert("RGB")
    width = picture.width // len(times)
    return [picture.crop((i * width, 0, (i + 1) * width, picture.height)) for i in range(len(times))]


async def clip_samples(path: str) -> tuple[list[Sample], dict]:
    """The clip's frames at CLIP_SAMPLES_PER_S through the filmstrip (frame
    0 among them), and where its shots start. A WebM that keeps alpha says
    so (``overlay``)."""
    info = await motion.probe(path)
    duration = motion.media_duration(info)
    stream = fftools.video_stream(info)
    if duration <= 0 or stream is None:
        raise ValueError("the file has no video to read")
    count = max(2, min(CLIP_SAMPLES_MAX, round(duration * CLIP_SAMPLES_PER_S)))
    # Frame 0 first, then the middle of each share of the clip.
    times = [0.0] + [round(duration * (i + 0.5) / count, 3) for i in range(count)]
    samples: list[Sample] = []
    scratch = Path(tempfile.mkdtemp(prefix="vt-check-"))
    try:
        per = analysis.FILMSTRIP_MAX_FRAMES
        for n, at in enumerate(range(0, len(times), per)):
            span = times[at:at + per]
            samples += [Sample(t, picture) for t, picture in zip(span, await _strip(path, span, scratch, n))]
        shots = await in_thread_until_cancelled(analysis._detect_shots, path, SHOT_THRESHOLD)
        starts = [round(start, 3) for start, _ in shots] or [0.0]
        firsts = await _strip(path, [min(t + 0.02, duration) for t in starts[:SHEET_MAX - 1]] + [times[-1]],
                              scratch, len(times))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    tags = {key.lower(): value for key, value in (stream.get("tags") or {}).items()}
    return samples, {"duration": duration, "width": int(stream.get("width") or 0),
                     "height": int(stream.get("height") or 0), "overlay": tags.get("alpha_mode") == "1",
                     "starts": starts, "sheet": [Sample(t, p) for t, p in zip(starts + [times[-1]], firsts)]}


async def page_samples(doc, width: int, height: int, fps: float, duration: float, deadline: float,
                       overlay: bool = False) -> tuple[list[Sample], dict[str, bool], list[str]]:
    """The page captured at CHECK_FPS (or its own rate, when lower), each
    frame's text and graphics read as it is drawn and what is behind each
    text measured. Only each frame at STRIP_HEIGHT is kept. The frames, the
    fonts, and the sub-resources that failed. An overlay's frames are seen
    over the dark backdrop."""
    from PIL import Image
    rate = min(fps, CHECK_FPS)
    found: dict[int, dict] = {}
    families: dict[str, bool] = {}

    async def inspect(page, n):
        found[n] = await page.evaluate(INSPECT_JS)
        names = [name for name in first_families([Sample(0.0, None, found[n]["texts"])]) if name not in families]
        if names:
            families.update(await page.evaluate(FONTS_JS, names))

    def read(path: Path, texts: list):
        with Image.open(path) as shot:
            full = shot.convert("RGBA")
        full = Image.alpha_composite(Image.new("RGBA", full.size, templates_mod.OVERLAY_BACKDROP),
                                     full).convert("RGB")
        measure_behind(full, texts)
        return full.resize((max(2, round(full.width * STRIP_HEIGHT / full.height)), STRIP_HEIGHT))

    scratch = Path(tempfile.mkdtemp(prefix="vt-check-"))
    try:
        captured, _, failed = await motion._capture_frames(doc, scratch, width, height, rate, duration, overlay,
                                                          deadline=deadline, inspect=inspect)
        samples = []
        for n in range(captured):
            seen = found.get(n, {})
            texts = seen.get("texts", [])
            small = await asyncio.to_thread(read, scratch / f"f{n:05d}.png", texts)
            samples.append(Sample(round(n / rate, 3), small, texts, seen.get("graphics", [])))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return samples, families, failed


def sheet(samples: list[Sample], starts: list[float], picked: list[Sample] | None = None) -> bytes:
    """The frames at the scene starts, labelled, and the last frame; spread
    evenly when the clip has one scene. ``picked`` are frames taken at the
    starts already (a clip's)."""
    by_time = {s.t: s for s in samples}
    picked = list(picked or [by_time[t] for t in starts if t in by_time])
    if len(picked) < 2:
        step = max(1, len(samples) // 6)
        picked = samples[::step][:6]
    if samples and samples[-1] not in picked:
        picked.append(samples[-1])
    picked = picked[:SHEET_MAX]
    return analysis._grid([(f"{s.t:.2f} s", s.picture) for s in picked], columns=4, cell_width=320)


# --- the tool ------------------------------------------------------------------------


OVERLAY_SAID = ("A transparent clip is an overlay: whether it stands still and what its frame 0 shows are "
                "judged on the edit it goes into.")


def findings(samples: list[Sample], width: int, height: int, duration: float, step: float,
             page: bool = False, families: dict | None = None, overlay: bool = False) -> list[str]:
    lines = []
    if not overlay:
        for start, end in frozen_stretches(samples):
            lines.append(f"Frozen: nothing moves from {start:.2f} to {end:.2f} s ({end - start:.1f} s). "
                         "Something should always move: a slow drift, a zoom, a counter.")
        colour = plain_colour(samples[0].picture) if samples else None
        if colour:
            lines.append(f"Frame 0 is one plain colour ({colour}). A feed shows frame 0 as the thumbnail: put "
                         "the title or the subject there at t = 0.")
    if not page:
        return lines
    for text, seen, needed in short_texts(samples, step, duration):
        lines.append(f"Text shown too briefly: \"{_short(text)}\" is on screen {seen:.1f} s, and its "
                     f"{len(text.split())} words need {needed:.1f} s.")
    for name, share, t, where in outside_safe(samples, width, height):
        area = "title-safe" if share == f"{TITLE_SAFE:.0%}" else "action-safe"
        lines.append(f"Outside the {area} area ({share} of the frame): {name} at {t:.2f} s reaches {where}.")
    for text, ratio, least, t in low_contrast(samples, height):
        lines.append(f"Low contrast: \"{text}\" at {t:.2f} s is {ratio:.1f}:1 on what is behind it; "
                     f"{least:.1f}:1 is the least.")
    for family, present in (families or {}).items():
        if not present:
            lines.append(f"Font fell back: the page names \"{family}\", which the tool does not have, so the "
                         "text shows in another font. Link the family's sheet, /__kit__/fonts/<name>/wght.css: "
                         "the library's or any Google Fonts family by its name in lowercase with hyphens.")
    return lines


async def handle_check_motion(args: dict):
    path = args.get("path")
    page_given = any(args.get(k) for k in ("html", "html_path", "template"))
    if bool(path) == page_given:
        return "Error: pass a rendered clip (path), or a page (html, html_path or template), not both"
    out_arg = args.get("output_path")
    started = time.monotonic()
    try:
        if path:
            source = await motion._resolve_path(path)
            samples, info = await clip_samples(source)
            duration, width, height = info["duration"], info["width"], info["height"]
            overlay = info["overlay"]
            step = duration / max(1, len(samples) - 1)
            lines = findings(samples, width, height, duration, step, overlay=overlay)
            lines.append("Text, safe areas, contrast and fonts are read from a page: check the page itself "
                         "for those.")
            starts, picked = info["starts"], info["sheet"]
            beside = analysis._sidecar_path(source, ".check-motion.png")
            name = motion._to_agents_relative(source)
        else:
            call = await motion._template_call(args)
            width = int(call.width if call else args.get("width", 1920))
            height = int(call.height if call else args.get("height", 1080))
            fps = float(call.fps if call else args.get("fps", 30))
            duration = float(call.duration if call else args.get("duration", 0))
            overlay = bool(call.transparent if call else args.get("transparent", False))
            if not 0.2 <= duration <= motion.MAX_DURATION:
                return f"Error: duration must be 0.2–{motion.MAX_DURATION:.0f}s"
            if not (16 <= width <= motion.MAX_DIM and 16 <= height <= motion.MAX_DIM):
                return f"Error: width/height must be 16–{motion.MAX_DIM}"
            doc = (motion._page_doc(call.html, None) if call
                   else await motion._prepare_page_doc(args.get("html"), args.get("html_path")))
            usable = motion.call_budget_s() - motion._ANSWER_MARGIN_S
            samples, families, failed = await page_samples(doc, width, height, fps, duration,
                                                           started + usable * 0.8, overlay)
            step = 1 / min(fps, CHECK_FPS)
            lines = findings(samples, width, height, duration, step, True, families, overlay)
            starts, picked = scene_starts(samples), None
            if failed:
                lines.append(f"{len(failed)} file(s) the page asked for did not load: "
                             + ", ".join(page_mod.cut(url) for url in failed[:4]))
            lines += doc.refused
            html_path = args.get("html_path")
            beside = (analysis._sidecar_path(await motion._resolve_path(html_path), ".check-motion.png")
                      if html_path else None)
            name = html_path or (f"template {args['template']}" if args.get("template") else "the page")
    except (ValueError, RuntimeError, motion.FFmpegError) as exc:
        return f"Error: {exc}"
    if not samples:
        return "Error: no frame was read in the call's time"

    picture = await asyncio.to_thread(sheet, samples, starts, picked)
    if out_arg:
        target = await motion._resolve_path(out_arg, writing=True)
    else:
        target = await shared._write_beside(str(beside)) if beside else None
        if target is None:
            return "Error: give an output_path for the sheet of frames"
    await asyncio.to_thread(shared.safe_write_bytes, target, picture)
    await motion._notify_file_written(target)

    head = (f"Checked {name}: {width}x{height}, {duration:.2f} s, {len(samples)} frames read. "
            f"Scenes start at {', '.join(f'{t:.2f}' for t in starts)} s. "
            f"Sheet of frames: {motion._to_agents_relative(target)}")
    problems = [line for line in lines if not line.startswith("Text, safe areas")]
    told = lines if problems else ["No problems found."] + lines
    return "\n".join([head] + told + ([OVERLAY_SAID] if overlay else []))
