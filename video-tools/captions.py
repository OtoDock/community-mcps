"""Caption styling: word-timestamped transcripts / SRT → styled ASS.

Consumes the platform transcript format (``{"words": [{"word", "start",
"end"}, ...]}`` — what transcribe-mcp writes as ``<stem>.transcript.json``),
plain SRT, or a ready-made ASS (burned as-is). Presets cover the current
short-form styles plus broadcast-clean; all sizes are PlayResY-relative so
the same preset renders correctly at any project resolution — including
preview renders at reduced scale, because the ASS is regenerated against the
render canvas.

ASS notes (the classic bugs, so they stay fixed):
- colors are &HAABBGGRR (BGR, alpha 00=opaque FF=transparent)
- \\k karaoke durations are CENTISECONDS; \\t() times are MILLISECONDS
- Bold in a Style line is -1 (true) / 0 (false), not 1
- '{' '}' and '\\' inside caption text corrupt override blocks — sanitized out
"""

import json
import re
import shutil
import subprocess
import unicodedata
from functools import lru_cache
from pathlib import Path

DEFAULT_PRESET = "karaoke"

# Per-preset defaults. font_scale is fraction of PlayResY. libass sizes Inter
# by its ascent plus descent, so a capital is 0.509 of the size: karaoke and
# clean draw capitals 0.029 of the height, minimal 0.026, the size measured
# captions and subtitles keep in 9:16 and 16:9.
PRESETS: dict[str, dict] = {
    # Active word fills with the highlight color as it is spoken (TikTok
    # karaoke). Cues of a few words, bottom-centered.
    "karaoke": {
        "font": "Inter",
        "font_scale": 0.057,
        "max_words": 4,
        "per_word": False,
        "karaoke": True,
        "uppercase": False,
        "outline_scale": 0.045,
        "shadow_scale": 0.020,
    },
    # One word at a time, big and bold with a pop-in.
    "word-pop": {
        "font": "Inter",
        "font_scale": 0.062,
        "max_words": 1,
        "per_word": True,
        "karaoke": False,
        "uppercase": True,
        "outline_scale": 0.055,
        "shadow_scale": 0.025,
    },
    # Broadcast-style sentence cues, no per-word effects.
    "clean": {
        "font": "Inter",
        "font_scale": 0.057,
        "max_words": 7,
        "per_word": False,
        "karaoke": False,
        "uppercase": False,
        "outline_scale": 0.035,
        "shadow_scale": 0.015,
    },
    # Small, unobtrusive, on a translucent box.
    "minimal": {
        "font": "Inter",
        "font_scale": 0.051,
        "max_words": 8,
        "per_word": False,
        "karaoke": False,
        "uppercase": False,
        "boxed": True,
        "outline_scale": 0.012,
        "shadow_scale": 0.0,
    },
}

_POSITION_ALIGN = {"lower_third": 2, "center": 5, "top": 8}
# The bottom margin of the lower third, a share of the height: in a tall
# frame the line stands above the bottom band the apps cover with their own
# buttons and text, its centre near 0.72 of the height.
LOWER_MARGIN = 0.13
TALL_LOWER_MARGIN = 0.25
# The most words a cue of a tall frame holds: at the captions' size two
# lines, as measured reels show one to five words at a time.
TALL_MAX_WORDS = 4


def tall(play_w: int, play_h: int) -> bool:
    """A tall frame, as the motion templates count one."""
    return play_h > play_w * 1.15

DEFAULT_HIGHLIGHT = "#FFD400"
_MAX_CUE_SPAN = 3.4       # seconds a multi-word cue may cover
# Silence gap that forces a new cue. Within-phrase word gaps in real speech
# sit under ~0.3s; a phrase pause runs 0.5-0.9s. A split at 0.8 would let a
# 0.79s pause glue two phrases into one cue.
_CUE_GAP_SPLIT = 0.45


class CaptionError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def installed_font_families() -> frozenset | None:
    """Lower-cased family names fontconfig knows, or None where fontconfig
    is unavailable (the check is then skipped, never failed). The system's
    families: not the families this process fetched (``fonts``), which a
    call finds through the fetch."""
    import os
    fc = shutil.which("fc-list")
    if not fc:
        return None
    env = {k: v for k, v in os.environ.items() if k != "FONTCONFIG_FILE"}
    try:
        out = subprocess.run([fc, ":", "family"], capture_output=True,
                             text=True, timeout=20, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    names = set()
    for line in out.splitlines():
        for fam in line.split(","):
            fam = fam.strip().lower()
            if fam:
                names.add(fam)
    return frozenset(names)


def font_file_family(path: str) -> str:
    """The family name a font file declares — libass matches fontsdir faces
    by that name, so the Style line must carry it, whatever the file is
    called. Raises CaptionError on an unreadable font."""
    from PIL import ImageFont
    try:
        family, _style = ImageFont.truetype(str(path)).getname()
    except (OSError, ValueError) as exc:
        raise CaptionError(f"cannot read font file '{path}': {exc}")
    if not family:
        raise CaptionError(f"font file '{path}' declares no family name")
    return family


async def font_for(name):
    """The family a caption names, found before anything renders: None when
    libass finds it as it is (a family of the tool's list, ``fonts.py``, or
    one fontconfig knows), and None too for a name Google Fonts lacks (the
    validator says so). A Google Fonts family is fetched (``fonts.fetch``),
    and libass finds it by its name through the tool's fontconfig file.
    ``fonts.FontError`` when the fetch fails."""
    import asyncio

    import fonts
    if not isinstance(name, str) or not name.strip() or fonts.weighted(name) is not None:
        return None
    installed = await asyncio.to_thread(installed_font_families)
    if installed is not None and name.strip().lower() in installed:
        return None
    return await fonts.fetch(name)


def stage_fonts(paths: list[str], fonts_dir: Path, landed: Path, max_size: int) -> str:
    """Font files copied under names of the tool's own into ``fonts_dir``
    (user-controlled names never reach the filtergraph), through ``landed``,
    a folder of the call's own. → the family the first file declares: libass
    matches a fontsdir face by that name, not by path. Blocking."""
    import os

    from shared import private_copy
    fonts_dir.mkdir(exist_ok=True)
    landed.mkdir(exist_ok=True)
    first = None
    for i, path in enumerate(paths):
        staged = fonts_dir / (("caption" if i == 0 else f"caption-{i}") + Path(path).suffix.lower())
        os.replace(private_copy(path, str(landed), max_size), staged)
        first = first or staged
    return font_file_family(str(first))


def greek_issues(caps: dict) -> list[dict]:
    """A warning for each font of the captions that lacks Greek letters
    their text has: libass draws a missing letter from another font, so one
    word mixes two fonts. ``caps`` is the resolved copy (``font_file`` and a
    fetched family's ``_font_files`` judged paths). A source that cannot be
    read says nothing here. Blocking."""
    import fonts
    try:
        groups = _texts_by_font(caps)
    except (CaptionError, OSError, ValueError):
        return []
    issues = []
    for font, text in groups.items():
        letters = fonts.greek_letters(text)
        if not letters:
            continue
        lacks, name, category = _font_lacks(caps, font, letters)
        if not lacks:
            continue
        choice = fonts.greek_choice(name, category)
        shown = "".join(sorted(set(lacks)))[:12]
        issues.append({"level": "warning", "where": "captions", "message": (
            f"the text has Greek letters ({shown}) that the font {name} has no glyph for: "
            f"libass draws them from another font, so a word mixes two fonts. Use a font with Greek, "
            f"such as {fonts.say(choice)}.")})
    return issues


def _texts_by_font(caps: dict) -> dict:
    """The captions' text by the font that draws it: None for the captions'
    own font, a family's name for each style of an ASS source."""
    source = caps.get("source", "")
    ext = Path(str(source)).suffix.lower()
    if ext == ".json":
        return {None: " ".join(w["word"] for w in parse_transcript_json(source))}
    if ext == ".srt":
        return {None: " ".join(c["text"] for c in parse_srt(source))}
    if ext != ".ass":
        return {}
    styles, out = {}, {}
    for line in _read_source(source, "utf-8-sig").splitlines():
        if line.startswith("Style:"):
            fields = line[6:].split(",")
            if len(fields) > 1:
                styles[fields[0].strip()] = fields[1].strip().lstrip("@")
        elif line.startswith("Dialogue:"):
            fields = line[9:].split(",", 9)
            if len(fields) == 10:
                font = styles.get(fields[3].strip(), fields[3].strip())
                out[font] = out.get(font, "") + " " + re.sub(r"\{[^}]*\}", "", fields[9])
    return out


def _font_lacks(caps: dict, font, letters: str) -> tuple[str, str | None, str | None]:
    """``(letters lacking, the font's name, its Google Fonts category)``;
    no letters when the font cannot be read here."""
    import fonts
    if font is None:
        fetched = caps.get("_font_files")
        if fetched:
            return fonts.file_lacks(fetched[0], letters) or "", caps.get("font"), caps.get("_font_category")
        if caps.get("font_file"):
            try:
                declared = font_file_family(caps["font_file"])
            except CaptionError:
                declared = Path(caps["font_file"]).name
            return fonts.file_lacks(caps["font_file"], letters) or "", declared, None
        font = caps.get("font") or PRESETS.get(caps.get("preset", DEFAULT_PRESET), PRESETS[DEFAULT_PRESET])["font"]
    found = fonts.weighted(font)
    if found is None:
        return "", font, None
    family = found[0]
    return fonts.family_lacks(family, letters), family.name, None


def ass_filter(ass_path: str, fonts_dir: str | None = None) -> str:
    """The libass burn atom; `fontsdir` makes staged user fonts visible."""
    flt = f"ass=filename='{ass_path}'"
    if fonts_dir:
        flt += f":fontsdir='{fonts_dir}'"
    return flt


# ---------------------------------------------------------------------------
# Source parsing
# ---------------------------------------------------------------------------


def _sanitize(text: str) -> str:
    """Strip characters that would corrupt ASS override blocks."""
    return re.sub(r"[{}\\]", "", str(text)).strip()


def _sanitize_family(name: str) -> str:
    """A Style line is comma-separated: a comma or newline in the family
    name would shift every following field."""
    return re.sub(r"[,\r\n{}\\]", " ", str(name)).strip() or "Inter"


# A caption source (a transcript, an SRT, an ASS) past this is no caption file.
SOURCE_MAX_BYTES = 32 * 1024 * 1024


def _read_source(path: str, encoding: str) -> str:
    """A caption source read beneath the mount with no link followed."""
    from shared import safe_read_bytes

    return safe_read_bytes(path, SOURCE_MAX_BYTES).decode(encoding, errors="replace")


def parse_transcript_json(path: str) -> list[dict]:
    """Word list from a platform transcript JSON → [{word, start, end}]."""
    try:
        data = json.loads(_read_source(path, "utf-8"))
    except json.JSONDecodeError as exc:
        raise CaptionError(f"transcript is not valid JSON: {exc}")
    if isinstance(data, dict):
        words = data.get("words")
        if words is None and isinstance(data.get("transcript"), dict):
            words = data["transcript"].get("words")
    elif isinstance(data, list):
        words = data
    else:
        words = None
    if not isinstance(words, list) or not words:
        raise CaptionError(
            "transcript JSON has no 'words' array with per-word timestamps — "
            "expected the transcribe-mcp <stem>.transcript.json format")
    out = []
    for w in words:
        if not isinstance(w, dict):
            continue
        text = _sanitize(w.get("word", ""))
        try:
            start, end = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if text and end >= start >= 0:
            out.append({"word": text, "start": start, "end": end})
    if not out:
        raise CaptionError("transcript contained no usable timestamped words")
    return out


_SRT_TIME = re.compile(
    r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})"
)


def parse_srt(path: str) -> list[dict]:
    """SRT → cues [{start, end, text}]."""
    text = _read_source(path, "utf-8-sig")
    cues = []
    for block in re.split(r"\n\s*\n", text):
        m = _SRT_TIME.search(block)
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = m.groups()
        start = int(h1) * 3600 + int(m1) * 60 + int(s1) + int(ms1.ljust(3, "0")) / 1000
        end = int(h2) * 3600 + int(m2) * 60 + int(s2) + int(ms2.ljust(3, "0")) / 1000
        lines = block[m.end():].strip().splitlines()
        body = _sanitize(" ".join(line.strip() for line in lines if line.strip()))
        if body and end > start:
            cues.append({"start": start, "end": end, "text": body})
    if not cues:
        raise CaptionError("no cues found in SRT file")
    return cues


def _cues_to_words(cues: list[dict]) -> list[dict]:
    """Approximate per-word timing by splitting each cue evenly — used when a
    karaoke preset is asked to render from an SRT (no word timestamps)."""
    words = []
    for cue in cues:
        parts = [p for p in cue["text"].split() if p]
        if not parts:
            continue
        span = (cue["end"] - cue["start"]) / len(parts)
        for i, p in enumerate(parts):
            words.append({
                "word": p,
                "start": cue["start"] + i * span,
                "end": cue["start"] + (i + 1) * span,
            })
    return words


# ---------------------------------------------------------------------------
# Cue grouping
# ---------------------------------------------------------------------------


def group_words(words: list[dict], max_words: int) -> list[list[dict]]:
    """Group words into cues: at most ``max_words`` each, split on silence
    gaps > _CUE_GAP_SPLIT and spans > _MAX_CUE_SPAN, and break after
    sentence-ending punctuation."""
    cues: list[list[dict]] = []
    current: list[dict] = []
    for w in words:
        if current:
            gap = w["start"] - current[-1]["end"]
            span = w["end"] - current[0]["start"]
            ended = current[-1]["word"][-1:] in ".!?;"
            if (len(current) >= max_words or gap > _CUE_GAP_SPLIT
                    or span > _MAX_CUE_SPAN or ended):
                cues.append(current)
                current = []
        current.append(w)
    if current:
        cues.append(current)
    return cues


# ---------------------------------------------------------------------------
# ASS generation
# ---------------------------------------------------------------------------


def hex_to_ass(hex_color: str, alpha: int = 0) -> str:
    """'#RRGGBB' → '&HAABBGGRR&' (ASS BGR order; alpha 0=opaque 255=clear)."""
    c = hex_color.lstrip("#")
    if len(c) != 6:
        raise CaptionError(f"expected #RRGGBB color, got '{hex_color}'")
    r, g, b = c[0:2], c[2:4], c[4:6]
    return f"&H{alpha:02X}{b}{g}{r}&".upper()


# An accent that falls on the first vowel of a pair keeps the pair apart; in
# capitals the accent goes and a diaeresis on the second vowel does its job.
_GREEK_SPLIT_PAIR = re.compile(r"([άέόύ])ι|([άέόή])υ")


def _split_pair(m: re.Match) -> str:
    return m.group(1) + "ϊ" if m.group(1) else m.group(2) + "ϋ"


def upper_text(text: str) -> str:
    """Capitals as Greek is typeset: no accent or breathing on a Greek
    letter, a diaeresis kept. Every other script keeps its marks."""
    text = unicodedata.normalize("NFC", text).lower()
    text = _GREEK_SPLIT_PAIR.sub(_split_pair, text).upper()
    out: list[str] = []
    base_is_greek = False
    for ch in unicodedata.normalize("NFD", text):
        if unicodedata.combining(ch):
            if base_is_greek and ch != "\u0308":
                continue
        else:
            base_is_greek = "\u0370" <= ch <= "\u03ff"
        out.append(ch)
    return unicodedata.normalize("NFC", "".join(out))


def _ts(seconds: float) -> str:
    """ASS timestamp H:MM:SS.cc."""
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int(seconds % 3600 // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def build_ass(
    source_path: str,
    play_w: int,
    play_h: int,
    preset: str = DEFAULT_PRESET,
    position: str = "lower_third",
    font_size: int | None = None,
    highlight_color: str | None = None,
    uppercase: bool | None = None,
    max_words_per_cue: int | None = None,
    offset: float = 0.0,
    font: str | None = None,
    bold: bool | None = None,
    italic: bool = False,
) -> str:
    """Build a styled ASS document from a transcript JSON or SRT.

    ``play_w``/``play_h`` must match the RENDER canvas — regenerate for
    preview renders so text scales with the frame. ``font`` overrides the
    preset's family (a shipped family, or the family a staged font_file
    declares); ``bold`` defaults to the preset's bold face.
    """
    ext = Path(source_path).suffix.lower()
    if ext == ".ass":
        return _read_source(source_path, "utf-8-sig")
    if preset not in PRESETS:
        raise CaptionError(f"unknown preset '{preset}' — valid: {', '.join(sorted(PRESETS))}")
    cfg = PRESETS[preset]

    plain_cues: list[dict] | None = None
    if ext == ".json":
        words = parse_transcript_json(source_path)
    elif ext == ".srt":
        cues = parse_srt(source_path)
        if cfg["karaoke"] or cfg["per_word"]:
            words = _cues_to_words(cues)
        else:
            words, plain_cues = [], cues
    else:
        raise CaptionError(f"unsupported caption source '{ext}' (use .json/.srt/.ass)")

    if offset:
        if plain_cues is not None:
            plain_cues = [{**c, "start": c["start"] + offset, "end": c["end"] + offset}
                          for c in plain_cues]
        else:
            words = [{**w, "start": w["start"] + offset, "end": w["end"] + offset}
                     for w in words]

    upper = cfg["uppercase"] if uppercase is None else bool(uppercase)
    per_cue = max_words_per_cue or (min(cfg["max_words"], TALL_MAX_WORDS) if tall(play_w, play_h)
                                    else cfg["max_words"])
    size = int(font_size or round(cfg["font_scale"] * play_h))
    # Outline/shadow proportional to font size (≈9% / 4% of the glyph height
    # reads as a solid short-form stroke without swallowing thin fonts).
    outline = max(1, round(size * 0.09)) if cfg["outline_scale"] else 0
    shadow = round(size * 0.04) if cfg["shadow_scale"] else 0
    align = _POSITION_ALIGN.get(position, 2)
    margin = TALL_LOWER_MARGIN if align == 2 and tall(play_w, play_h) else LOWER_MARGIN
    margin_v = round(play_h * (margin if align != 5 else 0.02))
    margin_lr = round(play_w * 0.06)

    white = hex_to_ass("#FFFFFF")
    highlight = hex_to_ass(highlight_color or DEFAULT_HIGHLIGHT)
    black = hex_to_ass("#000000")
    box = hex_to_ass("#000000", alpha=0x60)

    if cfg.get("boxed"):
        border_style, outline_col = 3, box
        outline = max(4, round(size * 0.22))  # box padding
    else:
        border_style, outline_col = 1, black

    # Karaoke: PrimaryColour is the SUNG color, SecondaryColour the unsung.
    primary = highlight if cfg["karaoke"] else white
    secondary = white
    family = _sanitize_family(font) if font else cfg["font"]
    # Style booleans are -1 (true) / 0 (false); every preset is bold.
    bold_flag = -1 if (bold is None or bold) else 0
    # A weight in the name ("Montserrat Black") is the family's own variable
    # file: libass draws a weight as bold or not.
    import fonts
    found = fonts.weighted(family)
    if found is not None and found[0].key:
        family = found[0].name
    if found is not None and found[1] is not None:
        if bold is None:
            bold_flag = -1 if found[1] >= 600 else 0
    italic_flag = -1 if italic else 0

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_w}
PlayResY: {play_h}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{family},{size},{primary},{secondary},{outline_col},{hex_to_ass('#000000', 0x50)},{bold_flag},{italic_flag},0,0,100,100,0,0,{border_style},{outline},{shadow},{align},{margin_lr},{margin_lr},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events: list[str] = []

    def _event(start: float, end: float, text: str) -> None:
        events.append(
            f"Dialogue: 0,{_ts(start)},{_ts(end)},Cap,,0,0,0,,{text}"
        )

    def _lingers(cues: list[list[dict]]):
        """Each cue with its end: 0.05 s past its last word, but never past
        the next cue's start. Two cues on screen at once are stacked by
        libass, and the later one keeps its raised place to its end."""
        for i, cue in enumerate(cues):
            end = cue[-1]["end"] + 0.05
            if i + 1 < len(cues):
                end = max(cue[-1]["end"], min(end, cues[i + 1][0]["start"]))
            yield cue, end

    if plain_cues is not None:
        for cue in plain_cues:
            text = upper_text(cue["text"]) if upper else cue["text"]
            _event(cue["start"], cue["end"], text)
    elif cfg["per_word"]:
        # One word per event; end clamps at the next word's start so pops
        # never overlap. \t times are MILLISECONDS.
        for i, w in enumerate(words):
            text = upper_text(w["word"]) if upper else w["word"]
            start = w["start"]
            hard_end = w["end"] + 0.28
            if i + 1 < len(words):
                hard_end = min(hard_end, words[i + 1]["start"])
            end = max(hard_end, start + 0.12)
            pop = r"{\fscx70\fscy70\t(0,90,\fscx100\fscy100)}"
            _event(start, end, pop + text)
    elif cfg["karaoke"]:
        # \k durations are CENTISECONDS; each word's fill runs to the next
        # word's start so the highlight moves continuously.
        for cue, until in _lingers(group_words(words, per_cue)):
            start, end = cue[0]["start"], cue[-1]["end"]
            parts = []
            for i, w in enumerate(cue):
                nxt = cue[i + 1]["start"] if i + 1 < len(cue) else w["end"]
                kdur = max(1, round((max(nxt, w["end"]) - w["start"]) * 100))
                text = upper_text(w["word"]) if upper else w["word"]
                parts.append(f"{{\\k{kdur}}}{text}")
            _event(start, until, " ".join(parts))
    else:
        for cue, until in _lingers(group_words(words, per_cue)):
            text = " ".join(w["word"] for w in cue)
            if upper:
                text = upper_text(text)
            _event(cue[0]["start"], until, text)

    return header + "\n".join(events) + "\n"
