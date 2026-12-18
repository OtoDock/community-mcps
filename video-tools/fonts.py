"""The fonts the tool draws text with: one list, a fetch by name, and what a
font covers.

The list is ``kit/fonts.json``: the library (one family for each job of
video text), the families the kit carried before it (kept for older
projects), and the families the image's own packages carry. Captions and
motion pages read the same list. The library's and the kept families' files
come from google/fonts at the commit the list pins: the image's build puts
them in the kit (``fonts/<key>/``), where fontconfig finds them for captions
(libass), and the kit's route serves them to a page with a stylesheet made
here (``stylesheet``), every axis kept.

A family the list does not hold, and fontconfig does not know, is fetched by
name the first time a call needs it: only a name the catalogue knows
(``fonts/catalog.json`` in the kit, built from the same commit), from
google/fonts at that commit, over the public internet only. Each file is
checked against its git blob id in the catalogue and read as a font, then
kept in the state volume (``<state>/fonts/``). A page gets it as a brand's
font file, with its stylesheet. libass finds it by its name through the
tool's own fontconfig file (``use_fontconfig``), which lists the families
this process checked: libass reads only the first face of a font file in a
``fontsdir`` (a variable font's default instance, often its thinnest), and
fontconfig gives it every named instance. A call fetches while it resolves
its files, before anything renders. An install with no internet keeps the
library, and the call says why the fetch failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import tempfile
import time
import unicodedata
import urllib.parse
import zlib
from dataclasses import dataclass
from pathlib import Path

LIST_FILE = Path(__file__).resolve().parent / "kit" / "fonts.json"
# A font file past this is no font (the renderers' own cap).
FILE_MAX_BYTES = 64 << 20
# One family's files together, its whole fetch, and what the cache keeps.
FAMILY_MAX_BYTES = 128 << 20
FETCH_TIMEOUT_S = 60.0
CACHE_MAX_BYTES = 512 << 20
# A fetch that stopped leaves a folder no one writes after this.
PART_MAX_AGE_S = 3600
# The page's address of a fetched family's files, under the kit's prefix.
# Its stylesheet is at fonts/<name>/wght.css, as a family of the kit's is.
FETCHED = "fonts/fetched/"
_MANIFEST = "fetched.json"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-\[\],+]{1,120}$")
_LICENSE_FILES = {"OFL-1.1": "OFL.txt", "Apache-2.0": "LICENSE.txt", "UFL-1.0": "UFL.txt"}


class FontError(ValueError):
    """A font the call names that the tool cannot use, in words for the
    person who named it."""


# --- the list ----------------------------------------------------------------------


@dataclass(frozen=True)
class Family:
    """A family of the list. ``key`` names its folder in the kit, empty for
    a family of the image's packages; ``alias`` is the name the kit gave it
    before; ``greek_pair`` the family to use for Greek text when it has no
    Greek."""
    name: str
    job: str
    greek: bool
    key: str = ""
    folder: str = ""
    alias: str = ""
    greek_pair: str = ""
    kept: bool = False

    @property
    def system(self) -> bool:
        return not self.key


@dataclass(frozen=True)
class Listing:
    source: dict
    families: tuple[Family, ...]
    by_category: dict

    def library(self) -> tuple[Family, ...]:
        return tuple(f for f in self.families if f.key and not f.kept)


def norm(name: str) -> str:
    """A family's name as the list compares it: no case, a hyphen or an
    underscore a space, spaces collapsed."""
    return " ".join(re.sub(r"[-_]", " ", str(name)).casefold().split())


@functools.lru_cache(maxsize=1)
def listing() -> Listing:
    data = json.loads(LIST_FILE.read_text(encoding="utf-8"))
    fields = Family.__dataclass_fields__
    families = [Family(**{k: v for k, v in f.items() if k in fields}) for f in data["library"]]
    families += [Family(kept=True, **{k: v for k, v in f.items() if k in fields}) for f in data["kept"]]
    families += [Family(**{k: v for k, v in f.items() if k in fields}) for f in data["system"]]
    return Listing(data["source"], tuple(families), data["by_category"])


@functools.lru_cache(maxsize=1)
def _by_name() -> dict[str, Family]:
    found: dict[str, Family] = {}
    for family in listing().families:
        for name in (family.name, family.key, family.alias):
            if name:
                found.setdefault(norm(name), family)
    return found


def find(name) -> Family | None:
    """The family of the list a name means: its name, its key or its old
    name, in any case."""
    return _by_name().get(norm(name)) if isinstance(name, str) else None


# A weight a name may end with, as the image's static files named their
# families before the library ("Montserrat Black"), and the extra names of
# Debian's Inter and JetBrains Mono.
WEIGHTS = {"thin": 100, "hairline": 100, "extralight": 200, "exlight": 200, "ultralight": 200, "light": 300,
           "regular": 400, "medium": 500, "semibold": 600, "demibold": 600, "bold": 700, "extrabold": 800,
           "ultrabold": 800, "black": 900, "heavy": 900}
_CUTS = ("display", "nl")


def weighted(name) -> tuple[Family, int | None] | None:
    """``(family, weight)`` for a name of the list, with a weight at its
    end or not (``Montserrat Black`` is Montserrat at 900); None for a name
    the list does not hold."""
    if not isinstance(name, str):
        return None
    words = norm(name).split()
    weight = None
    if len(words) > 2 and "".join(words[-2:]) in WEIGHTS:
        weight = WEIGHTS["".join(words[-2:])]
        words = words[:-2]
    elif len(words) > 1 and words[-1] in WEIGHTS:
        weight = WEIGHTS[words.pop()]
    family = _by_name().get(" ".join(words))
    if family is None and len(words) > 1 and words[-1] in _CUTS:
        family = _by_name().get(" ".join(words[:-1]))
    return (family, weight) if family is not None else None


def named(name: str) -> Family:
    found = find(name)
    if found is None:
        raise KeyError(name)
    return found


def say(family: Family) -> str:
    """A family with its job, for an answer."""
    return f"{family.name} ({family.job[0].lower()}{family.job[1:]})"


def library_line() -> str:
    """The library in one line, for an answer that names what the tool has."""
    return ", ".join(f.name for f in listing().library())


def greek_choice(name: str | None, category: str | None = None) -> Family:
    """A family with Greek to name instead of ``name``: its pair in the
    list, or the library's family with Greek for its Google Fonts category,
    or Inter."""
    found = find(name) if name else None
    if found is not None and found.greek_pair:
        return named(found.greek_pair)
    pick = listing().by_category.get(category or "", {}).get("greek")
    return named(pick or "Inter")


def shipped_choice(category: str | None) -> Family:
    """The library's family for a Google Fonts category."""
    return named(listing().by_category.get(category or "", {}).get("shipped") or "Inter")


# --- the kit's files ---------------------------------------------------------------


def kit_faces(family: Family) -> list[Path]:
    """The font files the built kit carries of a family (none for a system
    family, or where the kit was never built)."""
    from motion_engine import page as page_mod
    if not family.key:
        return []
    prefix = f"fonts/{family.key}/"
    return [path for name, path in sorted(page_mod.kit().files.items())
            if name.startswith(prefix) and name.endswith((".ttf", ".otf"))]


@functools.lru_cache(maxsize=2)
def _load_catalog(path: Path, stamp: float) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"commit": data["commit"], "raw": data["raw"],
            "families": {norm(f["name"]): f for f in data["families"]},
            "folders": {f["folder"]: f for f in data["families"]}}


def catalog() -> dict | None:
    """The catalogue of google/fonts the kit was built with: ``commit``,
    ``raw`` (the files' address) and ``families`` by name. None where the kit
    was never built."""
    from motion_engine import page as page_mod
    lib = page_mod.kit_lib()
    path = lib / "fonts" / "catalog.json" if lib else None
    try:
        return _load_catalog(path, path.stat().st_mtime) if path else None
    except (OSError, ValueError, KeyError):
        return None


def _faces_css(family_names: list[str], faces: list[tuple[str, str, int]], axes: dict) -> str:
    """``@font-face`` rules for files ``(url, style, weight)``: one for each
    file and each name, its weight and width ranges from the axes."""
    wght = axes.get("wght")
    wdth = axes.get("wdth")
    rules = []
    for name in family_names:
        for url, style, weight in faces:
            weight_css = f"{wght[0]:g} {wght[1]:g}" if wght else f"{weight:g}"
            kind = "opentype" if url.endswith(".otf") else "truetype"
            rule = (f"@font-face{{font-family:{json.dumps(name)};src:url({json.dumps(url)}) format('{kind}');"
                    f"font-style:{'italic' if style == 'italic' else 'normal'};font-weight:{weight_css};")
            if wdth:
                rule += f"font-stretch:{wdth[0]:g}% {wdth[1]:g}%;"
            rules.append(rule + "font-display:block}")
    return "\n".join(rules) + "\n"


def slug(name: str) -> str:
    """A family's name in a page's address: ``TikTok Sans`` is ``tiktok-sans``."""
    return norm(name).replace(" ", "-")


_SHEET = re.compile(r"fonts/([a-z0-9][a-z0-9-]{0,80})/(?:wght|wght-italic|wdth)\.css")


def stylesheet(name: str) -> bytes | None:
    """The stylesheet at ``fonts/<name>/wght.css`` (``wght-italic.css`` and
    ``wdth.css``, the names pages linked before, hold the same): every face
    of the family, every axis kept. A family of the kit by its key; any other
    by its Google Fonts name, once fetched (``fetch``). None for anything
    else."""
    match = _SHEET.fullmatch(name)
    if match is None:
        return None
    cat = catalog()
    family = find(match[1])
    if family is not None and family.key == match[1]:
        entry = (cat or {}).get("folders", {}).get(family.folder)
        faces = {path.name for path in kit_faces(family)}
        if not entry or not faces:
            return None
        names = [family.name] + ([family.alias] if family.alias else [])
        return _faces_css(names, [(f"/__kit__/fonts/{family.key}/{_kit_name(f[0])}", f[2], int(f[3]))
                                  for f in entry["files"] if _kit_name(f[0]) in faces],
                          entry.get("axes", {})).encode("utf-8")
    entry = (cat or {}).get("families", {}).get(norm(match[1]))
    if entry is None:
        return None
    path = _fetched_path(_dir_name(entry["folder"]), "wght.css")
    return path.read_bytes() if path is not None else None


def _kit_name(file: str) -> str:
    """The name the kit gives a google/fonts file: its axes in brackets dropped."""
    return re.sub(r"\[[^\]]*\]", "", file)


# --- what a font covers ------------------------------------------------------------


def _u16(data: bytes, at: int) -> int:
    return struct.unpack_from(">H", data, at)[0]


def _u32(data: bytes, at: int) -> int:
    return struct.unpack_from(">I", data, at)[0]


def _tables(data: bytes) -> dict[str, bytes]:
    """The tables of a TrueType or OpenType font (the first of a
    collection), or a WOFF. A WOFF2 or anything else raises ValueError."""
    tag, start = data[:4], 0
    if tag == b"wOFF":
        out = {}
        for i in range(_u16(data, 12)):
            at = 44 + 20 * i
            offset, comp, orig = _u32(data, at + 4), _u32(data, at + 8), _u32(data, at + 12)
            raw = data[offset:offset + comp]
            out[data[at:at + 4].decode("latin-1")] = zlib.decompress(raw) if comp < orig else raw
        return out
    if tag == b"ttcf":
        # A collection's table offsets count from the start of the file.
        start = _u32(data, 12)
        tag = data[start:start + 4]
    if tag not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
        raise ValueError("not a TrueType, OpenType or WOFF font")
    out = {}
    for i in range(_u16(data, start + 4)):
        at = start + 12 + 16 * i
        offset, length = _u32(data, at + 8), _u32(data, at + 12)
        out[data[at:at + 4].decode("latin-1")] = data[offset:offset + length]
    return out


def _cmap_points(cmap: bytes) -> set[int]:
    """The code points the Unicode subtables of a cmap map to a glyph."""
    points: set[int] = set()
    seen = set()
    for i in range(_u16(cmap, 2)):
        platform, encoding, offset = _u16(cmap, 4 + 8 * i), _u16(cmap, 6 + 8 * i), _u32(cmap, 8 + 8 * i)
        if not (platform == 0 or (platform == 3 and encoding in (1, 10))) or offset in seen:
            continue
        seen.add(offset)
        sub = cmap[offset:]
        kind = _u16(sub, 0)
        if kind == 4:
            count = _u16(sub, 6) // 2
            ends, starts = 14, 16 + 2 * count
            deltas, ranges = starts + 2 * count, starts + 4 * count
            for s in range(count):
                end, start = _u16(sub, ends + 2 * s), _u16(sub, starts + 2 * s)
                delta, rng = _u16(sub, deltas + 2 * s), _u16(sub, ranges + 2 * s)
                for code in range(start, min(end, 0xFFFE) + 1):
                    if rng == 0:
                        glyph = (code + delta) & 0xFFFF
                    else:
                        at = ranges + 2 * s + rng + 2 * (code - start)
                        glyph = _u16(sub, at) if at + 2 <= len(sub) else 0
                        glyph = (glyph + delta) & 0xFFFF if glyph else 0
                    if glyph:
                        points.add(code)
        elif kind in (12, 13):
            for g in range(_u32(sub, 12)):
                start, end, glyph = struct.unpack_from(">III", sub, 16 + 12 * g)
                end = min(end, 0x10FFFF)
                if kind == 13 and glyph == 0:
                    continue
                points.update(range(start + (1 if kind == 12 and glyph == 0 else 0), end + 1))
        elif kind == 6:
            first, count = _u16(sub, 6), _u16(sub, 8)
            points.update(first + k for k in range(count) if _u16(sub, 10 + 2 * k))
        elif kind == 0:
            points.update(k for k in range(256) if sub[6 + k])
    return points


@functools.lru_cache(maxsize=64)
def _codepoints_of(path: str, stamp: tuple[int, int]) -> frozenset[int]:
    with open(path, "rb") as fh:
        data = fh.read(FILE_MAX_BYTES + 1)
    if len(data) > FILE_MAX_BYTES:
        raise ValueError("the file is larger than a font can be")
    try:
        cmap = _tables(data).get("cmap")
        if not cmap:
            raise ValueError("the font has no character map")
        return frozenset(_cmap_points(cmap))
    except (struct.error, zlib.error, IndexError) as exc:
        raise ValueError(f"the font cannot be read ({exc})") from None


def codepoints(path) -> frozenset[int]:
    """The code points a font file has a glyph for. ValueError for a file
    that is no font this reads (a WOFF2 among them)."""
    st = os.stat(path)
    return _codepoints_of(os.fspath(path), (st.st_mtime_ns, st.st_size))


def greek_letters(text: str) -> str:
    """The Greek letters of a text, each once, in order."""
    seen: dict[str, None] = {}
    for ch in unicodedata.normalize("NFC", text):
        if ("\u0370" <= ch <= "\u03ff" or "\u1f00" <= ch <= "\u1fff") and unicodedata.category(ch).startswith("L"):
            seen.setdefault(ch, None)
    return "".join(seen)


def family_lacks(family: Family, letters: str) -> str:
    """The letters a family of the list has no glyph for: read from its
    kit file, or from the list where the kit was never built."""
    faces = kit_faces(family)
    if faces:
        try:
            have = codepoints(faces[0])
        except (OSError, ValueError):
            have = None
        if have is not None:
            return "".join(ch for ch in letters if ord(ch) not in have)
    return "" if family.greek else letters


def file_lacks(path, letters: str) -> str | None:
    """The letters a font file has no glyph for; None when the file cannot
    be read here (a WOFF2)."""
    try:
        have = codepoints(path)
    except (OSError, ValueError):
        return None
    return "".join(ch for ch in letters if ord(ch) not in have)


# --- fontconfig --------------------------------------------------------------------

_fontconfig: dict[str, Path] = {}


def _fontconfig_dir() -> Path:
    """This process's folder of its fontconfig file and of the links to the
    fetched families it checked."""
    if "dir" not in _fontconfig:
        import atexit
        folder = Path(tempfile.mkdtemp(prefix="vt-fontconfig-"))
        (folder / "fetched").mkdir()
        atexit.register(shutil.rmtree, folder, True)
        _fontconfig["dir"] = folder
    return _fontconfig["dir"]


def use_fontconfig() -> None:
    """Every program the tool starts (ffmpeg's libass, fc-list, the browser)
    reads a fontconfig file of the tool's own: the system's, the kit's fonts
    (which the image's own configuration lists too), and the families
    fetched by name that this process checked."""
    folder = _fontconfig_dir()
    conf = folder / "fonts.conf"
    if not conf.exists():
        from xml.sax.saxutils import escape

        from motion_engine import page as page_mod
        base = os.environ.get("FONTCONFIG_FILE") or "/etc/fonts/fonts.conf"
        lib = page_mod.kit_lib()
        dirs = ([lib / "fonts"] if lib else []) + [folder / "fetched"]
        conf.write_text(
            '<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n<fontconfig>\n'
            f'<include ignore_missing="yes">{escape(base)}</include>\n'
            + "".join(f"<dir>{escape(str(d))}</dir>\n" for d in dirs)
            + f"<cachedir>{escape(str(folder / 'cache'))}</cachedir>\n</fontconfig>\n", encoding="utf-8")
    os.environ["FONTCONFIG_FILE"] = str(conf)


def _link(folder: Path) -> None:
    """A checked family in the fontconfig file's folder of links."""
    link = _fontconfig_dir() / "fetched" / folder.name
    if os.path.islink(link) and os.readlink(link) == str(folder):
        return
    temp = link.with_name(f".{folder.name}-{secrets.token_hex(4)}")
    os.symlink(folder, temp)
    os.replace(temp, link)


def _unlink(folder: Path) -> None:
    with contextlib.suppress(OSError):
        os.unlink(_fontconfig_dir() / "fetched" / folder.name)


# --- the fetch by name -------------------------------------------------------------


@dataclass(frozen=True)
class Fetched:
    """A family fetched from google/fonts and checked: its files in the
    cache (regular first), each ``(path, style, weight)``, its license and
    where a page finds its stylesheet."""
    name: str
    folder: str
    license: str
    category: str
    files: tuple[tuple[Path, str, int], ...]
    licence: Path
    css: str        # the stylesheet's address for a page
    commit: str

    @property
    def paths(self) -> list[Path]:
        return [path for path, _, _ in self.files]

    def said(self) -> str:
        return (f"the font '{self.name}' is from Google Fonts ({self.license}, google/fonts at "
                f"{self.commit[:12]}), kept in the tool's own storage")


@dataclass(frozen=True)
class Source:
    """Where a fetch reads: the files' address at the commit, and the rule
    of the addresses it may reach."""
    base: str
    policy: object


def source(cat: dict) -> Source:
    """google/fonts at the catalogue's commit, over public addresses only
    (the tests put a stand-in in its place)."""
    from ingest import netguard
    from ingest.exit_marker import CLOSED, Exit
    return Source(f"{cat['raw']}{cat['commit']}/", netguard.policy_for(Exit(CLOSED)))


def cache_root() -> Path:
    import shared
    root = Path(shared.STATE_DIR) / "fonts"
    shared.own_folder(root)
    return root


def _commit_dir(cat: dict) -> Path:
    return cache_root() / cat["commit"][:12]


def _dir_name(folder: str) -> str:
    return folder.replace("/", "-")


def _blob_id(path: Path) -> str:
    digest = hashlib.sha1(f"blob {path.stat().st_size}\0".encode())
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ordered(entry: dict) -> list[list]:
    """The family's files with its regular face first: normal style, the
    weight nearest 400."""
    return sorted(entry["files"], key=lambda f: (f[2] != "normal", abs(int(f[3]) - 400), f[0]))


def _fetched_from(entry: dict, folder: Path) -> Fetched:
    files = tuple((folder / _kit_name(f[0]), f[2], int(f[3])) for f in _ordered(entry))
    return Fetched(entry["name"], entry["folder"], entry["license"], entry.get("category", ""), files,
                   folder / entry["licence"][0], f"/__kit__/fonts/{slug(entry['name'])}/wght.css",
                   folder.parent.name)


def _css_for(entry: dict, folder_name: str) -> bytes:
    faces = [(f"/__kit__/{FETCHED}{folder_name}/{_kit_name(f[0])}", f[2], int(f[3])) for f in _ordered(entry)]
    return _faces_css([entry["name"]], faces, entry.get("axes", {})).encode("utf-8")


# A cached family checked by this process: its folder and its files' sizes
# and times. The state volume is the tool user's to write, so a family found
# there is checked against the catalogue once a process before it is used.
_checked: dict[str, tuple] = {}


def _stamp(folder: Path, entry: dict) -> tuple:
    names = [_kit_name(f[0]) for f in entry["files"]] + [entry["licence"][0], "wght.css"]
    out = []
    for name in names:
        st = os.lstat(folder / name)
        out.append((name, st.st_size, st.st_mtime_ns, st.st_mode))
    return tuple(out)


def _cached(entry: dict, folder: Path) -> Fetched | None:
    """The family in the cache, checked: every file the catalogue names,
    a plain file of the blob id it gives, and the stylesheet made here.
    None when it is not there whole; a family that fails the check is
    removed."""
    if not (folder / _MANIFEST).is_file():
        return None
    try:
        stamp = _stamp(folder, entry)
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        return None
    if _checked.get(str(folder)) != stamp:
        good = all(os.path.isfile(folder / name) and not os.path.islink(folder / name)
                   for name, *_ in stamp)
        pairs = [(folder / _kit_name(f[0]), f[1]) for f in entry["files"]]
        pairs.append((folder / entry["licence"][0], entry["licence"][1]))
        good = good and all(size <= FILE_MAX_BYTES for _, size, _, _ in stamp)
        good = good and all(_blob_id(path) == blob for path, blob in pairs)
        good = good and (folder / "wght.css").read_bytes() == _css_for(entry, folder.name)
        if not good:
            _unlink(folder)
            shutil.rmtree(folder, ignore_errors=True)
            _checked.pop(str(folder), None)
            return None
        _checked[str(folder)] = stamp
        _link(folder)
    with contextlib.suppress(OSError):
        os.utime(folder / _MANIFEST)
    return _fetched_from(entry, folder)


_locks: dict[str, asyncio.Lock] = {}


async def fetch(name: str) -> Fetched | None:
    """The family ``name`` from the cache, or fetched and checked now. None
    when the catalogue has no family of that name (or the kit has no
    catalogue); FontError when it has one the tool could not fetch."""
    cat = catalog()
    entry = (cat or {}).get("families", {}).get(norm(name)) if isinstance(name, str) else None
    if entry is None:
        return None
    folder = _commit_dir(cat) / _dir_name(entry["folder"])
    lock = _locks.setdefault(str(folder), asyncio.Lock())
    async with lock:
        got = await asyncio.to_thread(_cached, entry, folder)
        if got is not None:
            return got
        try:
            await asyncio.wait_for(_download(cat, entry, folder), FETCH_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise FontError(_unreached(entry, f"no answer within {FETCH_TIMEOUT_S:.0f} seconds")) from None
        except _Unfit as exc:
            raise FontError(f"the font '{entry['name']}' fetched from Google Fonts is not the file the tool "
                            f"expects ({exc}), so it was not used.") from None
        except OSError as exc:
            raise FontError(_unreached(entry, _why(exc))) from None
        got = await asyncio.to_thread(_cached, entry, folder)
        if got is None:
            raise FontError(f"the font '{entry['name']}' could not be kept in the tool's storage.")
        await asyncio.to_thread(prune, folder)
        return got


class _Unfit(Exception):
    """A file the fetch read that is not the file the catalogue names."""


def _why(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text if len(text) <= 160 else text[:157] + "..."


def _unreached(entry: dict, why: str) -> str:
    shipped = shipped_choice(entry.get("category"))
    return (f"could not fetch the font '{entry['name']}' from Google Fonts ({why}): this install may "
            f"have no internet. Use a font the tool ships, such as {say(shipped)}, "
            "or put the font's file in the workspace and name the file.")


async def _download(cat: dict, entry: dict, folder: Path) -> None:
    """Each file of the family into a folder of the fetch's own, checked,
    then the folder moved to its place in one step."""
    import httpx

    from ingest import netguard
    where = source(cat)
    parent = folder.parent
    await asyncio.to_thread(parent.mkdir, parents=True, exist_ok=True)
    part = parent / f".part-{secrets.token_hex(6)}"
    part.mkdir()
    try:
        wanted = [(f[0], _kit_name(f[0]), f[1]) for f in entry["files"]]
        wanted.append((entry["licence"][0], entry["licence"][0], entry["licence"][1]))
        total = 0
        async with netguard.checked_client(where.policy, timeout=30, follow_redirects=False) as client:
            for file, landed, blob in wanted:
                if not _SAFE_NAME.match(file) or not _SAFE_NAME.match(landed):
                    raise _Unfit(f"a file name the tool does not use: {file!r}")
                url = where.base + urllib.parse.quote(f"{entry['folder']}/{file}")
                try:
                    async with client.stream("GET", url) as resp:
                        if resp.status_code != 200:
                            raise OSError(f"Google Fonts answered {resp.status_code} for {file}")
                        with open(part / landed, "xb") as fh:
                            async for chunk in resp.aiter_bytes():
                                total += len(chunk)
                                if fh.tell() + len(chunk) > FILE_MAX_BYTES or total > FAMILY_MAX_BYTES:
                                    raise _Unfit(f"{file} is larger than a font can be")
                                fh.write(chunk)
                except httpx.HTTPError as exc:
                    raise OSError(_why(exc)) from None
                if await asyncio.to_thread(_blob_id, part / landed) != blob:
                    raise _Unfit(f"{file} is not the file google/fonts holds at {cat['commit'][:12]}")
        for file, landed, _ in wanted[:-1]:
            try:
                await asyncio.to_thread(codepoints, part / landed)
            except ValueError as exc:
                raise _Unfit(f"{file}: {exc}") from None
        (part / "wght.css").write_bytes(_css_for(entry, folder.name))
        (part / _MANIFEST).write_text(json.dumps({"name": entry["name"], "folder": entry["folder"],
                                                   "commit": cat["commit"]}) + "\n")
        try:
            os.rename(part, folder)
        except OSError:
            if not (folder / _MANIFEST).is_file():
                raise
    finally:
        shutil.rmtree(part, ignore_errors=True)


def prune(keep: Path | None = None) -> None:
    """The cache within ``CACHE_MAX_BYTES``: families of another commit,
    fetches that stopped an hour ago, then the families used longest ago,
    never ``keep``."""
    root = cache_root()
    cat = catalog()
    current = _commit_dir(cat).name if cat else None
    try:
        commits = list(root.iterdir())
    except OSError:
        return
    for item in commits:
        if item.is_dir() and not item.is_symlink() and item.name != current:
            shutil.rmtree(item, ignore_errors=True)
    if current is None:
        return
    families = []
    now = time.time()
    for item in (root / current).iterdir() if (root / current).is_dir() else []:
        try:
            st = item.lstat()
        except OSError:
            continue
        if item.name.startswith(".part-"):
            if now - st.st_mtime > PART_MAX_AGE_S:
                shutil.rmtree(item, ignore_errors=True)
            continue
        if not item.is_dir() or item.is_symlink():
            continue
        try:
            used = (item / _MANIFEST).stat().st_mtime
            size = sum(f.stat().st_size for f in item.iterdir() if f.is_file())
        except OSError:
            used, size = 0.0, 0
        families.append((used, size, item))
    total = sum(size for _, size, _ in families)
    for used, size, item in sorted(families, key=lambda f: f[0]):
        if total <= CACHE_MAX_BYTES:
            break
        if keep is not None and item == keep:
            continue
        _unlink(item)
        shutil.rmtree(item, ignore_errors=True)
        _checked.pop(str(item), None)
        total -= size


def _fetched_path(dir_name: str, file: str) -> Path | None:
    cat = catalog()
    if cat is None or not dir_name or "/" in file:
        return None
    folder = _commit_dir(cat) / dir_name
    entry = cat["folders"].get(dir_name.replace("-", "/", 1))
    if entry is None or str(folder) not in _checked:
        return None
    try:
        if _checked[str(folder)] != _stamp(folder, entry):
            return None
    except OSError:
        return None
    names = {_kit_name(f[0]) for f in entry["files"]} | {"wght.css"}
    return folder / file if file in names else None


def fetched_file(rel: str) -> Path | None:
    """The file a page asks for under ``fonts/fetched/``: a font or the
    stylesheet of a family this process fetched or checked; None for any
    other name."""
    dir_name, _, file = rel.partition("/")
    return _fetched_path(dir_name, file)
