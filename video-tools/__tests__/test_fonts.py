"""The fonts: one list for captions and motion pages, each family of the kit
drawing its own glyphs in both, a family fetched by name before anything
renders, and the warning on Greek text in a font without Greek."""

import asyncio
import functools
import hashlib
import http.server
import json
import os
import shutil
import struct
import subprocess
import threading
import time
import zlib
from pathlib import Path

import pytest
from conftest import HAVE_FFMPEG, same_path

import captions as captions_mod
import composition as comp_mod
import fonts
import motion
import quickops
import renderer
import shared
from motion_engine import page as page_mod
from motion_engine import templates as T
from test_motion_contract import needs_browser

KIT = page_mod.kit_lib()
needs_kit = pytest.mark.skipif(KIT is None or not (KIT / "fonts" / "catalog.json").is_file(),
                               reason="the kit is not built with its fonts (kit/build.mjs)")
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="no ffmpeg")
_DEJAVU = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")

LIBRARY = ["Inter", "TikTok Sans", "Montserrat", "Anton", "Sofia Sans Condensed", "Unbounded", "Fraunces",
           "Noto Serif Display", "Great Vibes", "Caveat", "Mynerve", "Permanent Marker", "Mansalva",
           "Sedgwick Ave Display", "Rubik Spray Paint", "JetBrains Mono", "Tektur", "Fredoka", "Comfortaa",
           "Bangers"]
WITH_GREEK = {"Inter", "TikTok Sans", "Sofia Sans Condensed", "Noto Serif Display", "Mynerve", "Mansalva",
              "JetBrains Mono", "Tektur", "Comfortaa"}
# The Greek a caption needs: both cases, the tonos and the dialytika.
GREEK = "αβγδεζηθικλμνξοπρσςτυφχψωΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩάέήίόύώϊϋΐΰ"


def _run(coro):
    return asyncio.run(coro)


# --- the one list ------------------------------------------------------------------


def test_the_library_is_the_twenty_families_picked_each_with_its_job_and_its_greek():
    library = fonts.listing().library()
    assert [f.name for f in library] == LIBRARY
    assert {f.name for f in library if f.greek} == WITH_GREEK
    for family in library:
        assert 10 < len(family.job) < 90 and family.key == fonts.slug(family.name), family
        if not family.greek:
            pair = fonts.named(family.greek_pair)
            assert pair.greek and pair.key and not pair.kept, family
    kept = [f.name for f in fonts.listing().families if f.kept]
    assert kept == ["Archivo", "Bricolage Grotesque", "Manrope", "Playfair Display", "Source Serif 4",
                    "Space Grotesk"]


def test_captions_and_pages_read_the_same_list(monkeypatch, tmp_path):
    """A family of the list is accepted by name, by key and by its old name
    wherever a font is named: a brand, a caption's font. There is no second
    list in either."""
    monkeypatch.setattr(captions_mod, "installed_font_families", lambda: frozenset())
    srt = tmp_path / "c.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 5}]
    media = {"a.mp4": {"duration": 10.0, "has_audio": True, "has_video": True, "width": 640, "height": 360,
                       "fps": 30.0}}
    for family in fonts.listing().families:
        for name in filter(None, (family.name, family.key, family.alias, family.name.upper())):
            assert fonts.find(name) is family, name
            assert T.font_name(name, "brand.fonts.display") == (family.key or family.name)
            comp["captions"] = {"source": str(srt), "font": name}
            assert not [i for i in comp_mod.validate(comp, exists=lambda p: True, media_info=media)
                        if i["where"] == "captions"], name
        brand = T.parse_brand(json.dumps({"fonts": {"display": family.name}}).encode())
        head = T.brand_head(brand, width=640, height=360)
        assert f'--vt-display:"{family.name}",sans-serif;' in head
        assert (f'href="/__kit__/fonts/{family.key}/wght.css"' in head) == bool(family.key)
    assert not hasattr(captions_mod, "SHIPPED_FONTS") and not hasattr(T, "KIT_FONTS")
    assert not hasattr(T, "SYSTEM_FONTS")


@needs_kit
def test_each_family_of_the_kit_ships_its_files_its_license_and_its_greek():
    index = json.loads((KIT / "index.json").read_text())
    notices = (KIT / "THIRD_PARTY_NOTICES.txt").read_text()
    commit = fonts.listing().source["commit"]
    for family in [f for f in fonts.listing().families if f.key]:
        faces = fonts.kit_faces(family)
        assert faces, family.name
        licence = "LICENSE.txt" if family.folder.startswith("apache/") else "OFL.txt"
        assert (KIT / "fonts" / family.key / licence).is_file(), family.name
        for face in faces:
            record = index["files"][f"fonts/{family.key}/{face.name}"]
            assert record["license"] == ("Apache-2.0" if licence == "LICENSE.txt" else "OFL-1.1")
            assert record["source"].startswith(f"git:https://github.com/google/fonts.git@{commit}/{family.folder}/")
            assert hashlib.sha256(face.read_bytes()).hexdigest() == record["sha256"]
        assert f"{family.name}, google/fonts at {commit[:12]}" in notices
        lacks = fonts.family_lacks(family, GREEK)
        assert (lacks == "") == family.greek, (family.name, lacks)


@needs_kit
def test_a_familys_stylesheet_holds_every_face_and_every_axis():
    sheet = fonts.stylesheet("fonts/tiktok-sans/wght.css").decode()
    assert sheet.count("@font-face") == 1
    assert ('font-family:"TikTok Sans";src:url("/__kit__/fonts/tiktok-sans/TikTokSans.ttf") format(\'truetype\');'
            in sheet)
    assert "font-weight:300 900;" in sheet and "font-stretch:75% 150%;" in sheet
    inter = fonts.stylesheet("fonts/inter/wght.css").decode()
    assert inter.count("@font-face") == 4 and inter.count('"Inter Variable"') == 2
    assert inter.count("font-style:italic") == 2 and "font-stretch" not in inter
    assert fonts.stylesheet("fonts/inter/wght-italic.css") == fonts.stylesheet("fonts/inter/wdth.css") \
        == inter.encode()
    origin = motion.ORIGIN
    served = page_mod.kit_file(f"{origin}/__kit__/fonts/anton/wght.css", origin)
    assert served.mime == "text/css" and b'"Anton"' in served.body
    for name in ("fonts/no-such-family/wght.css", "fonts/anton/other.css", "fonts/inter-variable/wght.css",
                 "fonts/../inter/wght.css"):
        assert fonts.stylesheet(name) is None, name
    assert page_mod.kit_file(f"{origin}/__kit__/fonts/no-such-family/wght.css", origin).body is None


# --- what a font covers ------------------------------------------------------------


def _sfnt(tables: dict[str, bytes], flavor: bytes = b"\x00\x01\x00\x00") -> bytes:
    """A font file of these tables, in tag order (no checksums: no reader here asks)."""
    tags = sorted(tables)
    head = flavor + struct.pack(">HHHH", len(tags), 0, 0, 0)
    offset = len(head) + 16 * len(tags)
    records, body = b"", b""
    for tag in tags:
        data = tables[tag] + b"\0" * (-len(tables[tag]) % 4)
        records += tag.encode() + struct.pack(">III", 0, offset + len(body), len(tables[tag]))
        body += data
    return head + records + body


def _cmap(*subtables: tuple[int, int, bytes]) -> bytes:
    out = struct.pack(">HH", 0, len(subtables))
    offset = 4 + 8 * len(subtables)
    body = b""
    for platform, encoding, sub in subtables:
        out += struct.pack(">HHI", platform, encoding, offset + len(body))
        body += sub
    return out + body


def _format4(segments: list[tuple[int, int, int, list[int] | None]]) -> bytes:
    """Segments (start, end, delta, glyph ids or None), the closing one added."""
    segments = segments + [(0xFFFF, 0xFFFF, 1, None)]
    count = len(segments)
    ends = b"".join(struct.pack(">H", s[1]) for s in segments)
    starts = b"".join(struct.pack(">H", s[0]) for s in segments)
    deltas = b"".join(struct.pack(">H", s[2] & 0xFFFF) for s in segments)
    glyphs, ranges = b"", b""
    for i, (start, end, _, ids) in enumerate(segments):
        if ids is None:
            ranges += struct.pack(">H", 0)
        else:
            ranges += struct.pack(">H", 2 * (count - i) + len(glyphs))
            glyphs += b"".join(struct.pack(">H", g) for g in ids)
    body = struct.pack(">HHHH", count * 2, 0, 0, 0) + ends + b"\0\0" + starts + deltas + ranges + glyphs
    return struct.pack(">HHH", 4, 6 + len(body), 0) + body


def _format12(groups: list[tuple[int, int, int]]) -> bytes:
    body = b"".join(struct.pack(">III", *g) for g in groups)
    return struct.pack(">HHIII", 12, 0, 16 + len(body), 0, len(groups)) + body


def test_the_character_map_is_read_from_each_kind_of_file(tmp_path):
    """Format 4 by delta and by its glyph array (a zero there is no glyph),
    format 12 (its first character on glyph 0 is none), a symbol subtable
    left out, and the same font as a collection and as a WOFF."""
    four = _format4([(0x41, 0x43, -0x40, None), (0x3B1, 0x3B4, 3, [5, 0, 7, 8])])
    twelve = _format12([(0x1F600, 0x1F602, 0), (0x10000, 0x10001, 9)])
    symbol = _format4([(0xF020, 0xF021, 1, None)])
    font = _sfnt({"cmap": _cmap((3, 1, four), (3, 10, twelve), (3, 0, symbol)), "name": b""})
    want = {0x41, 0x42, 0x43, 0x3B1, 0x3B3, 0x3B4, 0x1F601, 0x1F602, 0x10000, 0x10001}
    (tmp_path / "a.ttf").write_bytes(font)
    assert fonts.codepoints(tmp_path / "a.ttf") == want
    collection = b"ttcf" + struct.pack(">HHII", 1, 0, 1, 16) + _sfnt({"cmap": b"", "name": b""})[:0]
    inner = _sfnt({"cmap": _cmap((3, 1, four), (3, 10, twelve)), "name": b""})
    # The collection's table offsets count from the start of its file.
    shift = len(collection)
    moved = bytearray(inner)
    for i in range(struct.unpack_from(">H", inner, 4)[0]):
        at = 12 + 16 * i + 8
        struct.pack_into(">I", moved, at, struct.unpack_from(">I", inner, at)[0] + shift)
    (tmp_path / "b.ttc").write_bytes(collection + bytes(moved))
    assert fonts.codepoints(tmp_path / "b.ttc") == want
    raw = _cmap((3, 1, four), (3, 10, twelve))
    packed = zlib.compress(raw)
    woff = (b"wOFF" + b"\x00\x01\x00\x00" + struct.pack(">IHH", 0, 1, 0) + b"\0" * 28
            + b"cmap" + struct.pack(">IIII", 64, len(packed), len(raw), 0) + packed)
    (tmp_path / "c.woff").write_bytes(woff)
    assert fonts.codepoints(tmp_path / "c.woff") == want
    (tmp_path / "d.woff2").write_bytes(b"wOF2" + b"\0" * 64)
    with pytest.raises(ValueError):
        fonts.codepoints(tmp_path / "d.woff2")
    assert fonts.file_lacks(tmp_path / "d.woff2", "α") is None
    assert fonts.file_lacks(tmp_path / "a.ttf", "αβγ") == "β"


def test_greek_letters_are_found_composed_and_each_once():
    assert fonts.greek_letters("Hello Ζωή, ζωή! ἀγάπη") == "Ζωήζἀγάπη"
    assert fonts.greek_letters("ή") == "ή"  # composed from eta and a combining tonos
    assert fonts.greek_letters("Hello · 3 µ") == ""  # the micro sign is no Greek letter


# --- Greek text in a font without Greek --------------------------------------------


def _greek_caption(tmp_path, monkeypatch, kind: str, font=None, **more) -> list[dict]:
    """The captions' warnings of a composition whose captions are Greek."""
    text = "Καλημέρα κόσμε"
    if kind == "srt":
        source = tmp_path / "g.srt"
        source.write_text(f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n", encoding="utf-8")
    elif kind == "json":
        source = tmp_path / "g.transcript.json"
        source.write_text(json.dumps({"words": [{"word": w, "start": i, "end": i + 0.5}
                                                for i, w in enumerate(text.split())]}), encoding="utf-8")
    else:
        source = tmp_path / "g.ass"
        source.write_text("[V4+ Styles]\nFormat: Name, Fontname, Fontsize\nStyle: Title,Anton,40\n"
                          "Style: Body,Inter,30\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, "
                          f"MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:00.00,0:00:01.00,Title,,0,0,0,,{{\\b1}}"
                          f"{text}\nDialogue: 0,0:00:01.00,0:00:02.00,Body,,0,0,0,,{text}\n", encoding="utf-8")
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["captions"] = {"source": str(source), **({"font": font} if font else {}), **more}
    _, _, issues = _run(renderer.prepare(comp, same_path))
    return [i for i in issues if i["where"] == "captions"]


@pytest.mark.parametrize(("kind", "font", "named", "choice"), [
    ("srt", "Montserrat", "Montserrat", "TikTok Sans"),
    ("json", "caveat", "Caveat", "Mynerve"),
    ("ass", None, "Anton", "Sofia Sans Condensed"),
])
def test_greek_text_in_a_font_without_greek_is_warned_with_a_font_that_has_it(tmp_path, monkeypatch, kind,
                                                                              font, named, choice):
    said = _greek_caption(tmp_path, monkeypatch, kind, font)
    assert len(said) == 1 and said[0]["level"] == "warning", said
    assert f"the font {named} has no glyph for" in said[0]["message"]
    assert f"such as {choice} (" in said[0]["message"]


@pytest.mark.parametrize("font", [None, "Inter", "TikTok Sans", "sofia-sans-condensed", "Roboto", "Mansalva"])
def test_greek_text_in_a_font_with_greek_says_nothing(tmp_path, monkeypatch, font):
    monkeypatch.setattr(captions_mod, "installed_font_families", lambda: frozenset({"roboto"}))
    assert _greek_caption(tmp_path, monkeypatch, "srt", font) == []


def test_a_font_file_without_greek_is_warned_by_its_family(tmp_path, monkeypatch):
    font = tmp_path / "latin.ttf"
    four = _format4([(0x20, 0x7E, -0x1F, None)])
    font.write_bytes(_sfnt({"cmap": _cmap((3, 1, four))}))
    monkeypatch.setattr(captions_mod, "font_file_family", lambda path: "Ours")
    said = _greek_caption(tmp_path, monkeypatch, "srt", font_file=str(font))
    assert len(said) == 1 and "the font Ours has no glyph for" in said[0]["message"], said
    assert "such as Inter (" in said[0]["message"]


def test_without_the_built_kit_the_list_says_which_family_has_greek(tmp_path, monkeypatch):
    monkeypatch.setattr(fonts, "kit_faces", lambda family: [])
    assert len(_greek_caption(tmp_path, monkeypatch, "srt", "Fredoka")) == 1
    assert _greek_caption(tmp_path, monkeypatch, "srt", "Comfortaa") == []


def test_keys_of_the_renderers_own_in_the_captions_are_refused(tmp_path):
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["captions"] = {"source": str(tmp_path / "x.srt"), "_font_files": ["/etc/passwd"]}
    resolved, _, issues = _run(renderer.prepare(comp, same_path))
    assert "_font_files" not in resolved["captions"]
    assert any("keys that start with an underscore are not allowed: ['_font_files']" in i["message"]
               for i in issues)


# --- each family draws its own glyphs ----------------------------------------------


def _draw_caption(tmp_path: Path, text: str, font: str) -> bytes:
    """One frame of a caption in ``font``, as libass draws it in a render."""
    srt = tmp_path / "one.srt"
    srt.write_text(f"1\n00:00:00,000 --> 00:00:02,000\n{text}\n", encoding="utf-8")
    ass = tmp_path / "one.ass"
    ass.write_text(captions_mod.build_ass(str(srt), 960, 160, preset="clean", position="center", font=font,
                                          font_size=56),
                   encoding="utf-8")
    out = tmp_path / "one.png"
    subprocess.run([os.environ["FFMPEG_PATH"], "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=960x160:d=1",
                    "-vf", captions_mod.ass_filter(str(ass)), "-ss", "0.5", "-frames:v", "1", "-pix_fmt", "gray",
                    "-f", "rawvideo", str(out)], check=True, timeout=60)
    return out.read_bytes()


def _apart(a: bytes, b: bytes) -> float:
    """The mean change of a pixel between two pictures of the same size."""
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


@needs_kit
@needs_ffmpeg
def test_each_family_of_the_kit_draws_its_own_glyphs_in_a_caption(tmp_path):
    """Each family against what libass draws for a family it lacks, and
    against every other family: a family that fell back draws the same as
    the fallback. A family with Greek draws its Greek too."""
    fallback = _draw_caption(tmp_path, "Hamburg 0123", "Zz No Such Family")
    fallback_greek = _draw_caption(tmp_path, "Ζωή στην πόλη", "Zz No Such Family")
    drawn = {}
    for family in [f for f in fonts.listing().families if f.key]:
        drawn[family.name] = _draw_caption(tmp_path, "Hamburg 0123", family.name)
        assert _apart(drawn[family.name], fallback) > 2.0, family.name
        if family.greek:
            assert _apart(_draw_caption(tmp_path, "Ζωή στην πόλη", family.name), fallback_greek) > 2.0, family.name
    names = sorted(drawn)
    closest = min((_apart(drawn[a], drawn[b]), a, b) for i, a in enumerate(names) for b in names[i + 1:])
    assert closest[0] > 1.0, closest


@needs_kit
@needs_browser
def test_each_family_of_the_kit_draws_its_own_glyphs_on_a_motion_page(tmp_path):
    """Each family by its sheet, against a family the page lacks, Greek
    where it has it; and TikTok Sans as wide at 150% as it is narrow at 75%."""
    families = [f for f in fonts.listing().families if f.key]
    line = 40

    def page(own: bool) -> str:
        sheets = "".join(f'<link rel="stylesheet" href="/__kit__/fonts/{f.key}/wght.css">' for f in families)
        rows = "".join(f'<div style="font-family:\'{f.name if own else "Zz None"}\',serif">'
                       f'Hamburg{" Ζωή" if f.greek else ""}</div>' for f in families)
        widths = ('<span id=n style="font-family:\'TikTok Sans\';font-stretch:75%">MMMMMMMM</span><br>'
                  '<span id=w style="font-family:\'TikTok Sans\';font-stretch:150%">MMMMMMMM</span>')
        loads = ",".join(f"document.fonts.load('700 30px {json.dumps(f.name)}', 'Hamburg Ζωή')" for f in families)
        return (f"<!doctype html><html><head>{sheets}<style>html,body{{margin:0;background:#000;color:#fff}}"
                f"div,span{{font-size:30px;font-weight:700;line-height:{line}px;height:{line}px;white-space:nowrap}}"
                f"</style></head><body>{rows}{widths}<script>vt.ready(Promise.all([{loads}]))</script></body></html>")

    height = line * (len(families) + 2)

    async def still(html: str) -> bytes:
        doc = await motion._prepare_page_doc(html, None)
        return await motion._capture_still(doc, 900, height, 0.0, False, 1.0, deadline=time.monotonic() + 120)

    from io import BytesIO

    from PIL import Image
    own = Image.open(BytesIO(_run(still(page(True))))).convert("L")
    other = Image.open(BytesIO(_run(still(page(False))))).convert("L")
    for i, family in enumerate(families):
        band = (0, i * line, 900, (i + 1) * line)
        assert _apart(own.crop(band).tobytes(), other.crop(band).tobytes()) > 2.0, family.name

    def ink(row: int) -> int:
        band = own.crop((0, row * line, 900, (row + 1) * line))
        cols = [x for x in range(band.width) if max(band.getpixel((x, y)) for y in range(band.height)) > 128]
        return cols[-1] - cols[0] if cols else 0
    assert ink(len(families) + 1) > 1.6 * ink(len(families))


# --- a family fetched by name ------------------------------------------------------


_COMMIT = "c0ffee" * 6 + "c0ff"
_INSTALLED = captions_mod.installed_font_families


def _renamed(font: bytes, family: str) -> bytes:
    """``font`` with a name table that calls it ``family``."""
    import fonts as f
    tables = f._tables(font)
    records = [(1, family), (2, "Regular"), (4, f"{family} Regular"), (6, family.replace(" ", "") + "-Regular")]
    strings, entries = b"", b""
    for name_id, text in records:
        data = text.encode("utf-16-be")
        entries += struct.pack(">HHHHHH", 3, 1, 0x409, name_id, len(data), len(strings))
        strings += data
    tables["name"] = struct.pack(">HHH", 0, len(records), 6 + 12 * len(records)) + entries + strings
    flavor = font[:4] if font[:4] != b"ttcf" else b"\x00\x01\x00\x00"
    return _sfnt(tables, flavor)


def _blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class _Served(http.server.ThreadingHTTPServer):
    daemon_threads = True


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """google/fonts stood in by a server on this machine: two families of a
    catalogue, one font each (Anton of the kit, or DejaVu Sans, renamed so no
    program here knows them)."""
    base = KIT / "fonts" / "anton" / "Anton-Regular.ttf" if KIT else None
    base = base if base and base.is_file() else _DEJAVU
    if not base.is_file():
        pytest.skip("no font file to stand in with")
    served = tmp_path / "served" / _COMMIT
    families = {}
    for name, folder, file in (("Vt Stand In", "ofl/vtstandin", "VtStandIn[wght].ttf"),
                               ("Vt Other", "ofl/vtother", "VtOther-Regular.ttf")):
        data = _renamed(base.read_bytes(), name)
        (served / folder).mkdir(parents=True)
        (served / folder / file).write_bytes(data)
        licence = f"Copyright the {name} authors. SIL OPEN FONT LICENSE Version 1.1\n".encode()
        (served / folder / "OFL.txt").write_bytes(licence)
        families[fonts.norm(name)] = {"name": name, "folder": folder, "license": "OFL-1.1",
                                      "category": "DISPLAY", "greek": False,
                                      "files": [[file, _blob(data), "normal", 400]], "licence": ["OFL.txt", _blob(licence)]}
    asked = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(tmp_path / "served"), **kwargs)

        def log_message(self, *args):
            pass

        def do_GET(self):
            asked.append(self.path)
            super().do_GET()

    server = _Served(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cat = {"commit": _COMMIT, "raw": "https://raw.githubusercontent.com/google/fonts/", "families": families,
           "folders": {e["folder"]: e for e in families.values()}}
    monkeypatch.setattr(fonts, "catalog", lambda: cat)
    url = f"http://127.0.0.1:{server.server_address[1]}/{_COMMIT}/"
    monkeypatch.setattr(fonts, "source", lambda c: fonts.Source(url, lambda address, port: ""))
    monkeypatch.setattr(shared, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(captions_mod, "installed_font_families", lambda: frozenset())
    fonts._checked.clear()
    fonts._locks.clear()
    try:
        yield {"asked": asked, "served": served, "server": server, "url": url, "cat": cat}
    finally:
        server.shutdown()
        server.server_close()
        fonts._checked.clear()
        for link in (fonts._fontconfig_dir() / "fetched").iterdir():
            link.unlink()


def _cache(tmp_path) -> Path:
    return tmp_path / "state" / "fonts" / _COMMIT[:12]


def test_a_family_is_fetched_once_checked_kept_and_served_to_a_page(stand_in, tmp_path):
    got = _run(fonts.fetch("vt stand in"))
    folder = _cache(tmp_path) / "ofl-vtstandin"
    assert got.name == "Vt Stand In" and got.paths == [folder / "VtStandIn.ttf"]
    assert got.licence.read_bytes().startswith(b"Copyright the Vt Stand In authors")
    assert got.said() == ("the font 'Vt Stand In' is from Google Fonts (OFL-1.1, google/fonts at "
                          f"{_COMMIT[:12]}), kept in the tool's own storage")
    assert stand_in["asked"] == [f"/{_COMMIT}/ofl/vtstandin/VtStandIn%5Bwght%5D.ttf", f"/{_COMMIT}/ofl/vtstandin/OFL.txt"]
    assert _run(fonts.fetch("Vt-Stand-In")) == got and len(stand_in["asked"]) == 2
    assert not [p for p in _cache(tmp_path).iterdir() if p.name.startswith(".part-")]
    linked = fonts._fontconfig_dir() / "fetched" / "ofl-vtstandin"
    assert linked.is_symlink() and Path(os.readlink(linked)) == folder
    sheet = fonts.stylesheet("fonts/vt-stand-in/wght.css").decode()
    assert 'font-family:"Vt Stand In";src:url("/__kit__/fonts/fetched/ofl-vtstandin/VtStandIn.ttf")' in sheet
    origin = motion.ORIGIN
    assert page_mod.kit_file(f"{origin}/__kit__/fonts/fetched/ofl-vtstandin/VtStandIn.ttf", origin).path \
        == folder / "VtStandIn.ttf"
    for name in ("ofl-vtstandin/fetched.json", "ofl-vtstandin/../ofl-vtstandin/VtStandIn.ttf", "ofl-vtother/VtOther-Regular.ttf"):
        assert page_mod.kit_file(f"{origin}/__kit__/fonts/fetched/{name}", origin).path is None, name


def test_a_file_that_is_not_the_one_google_fonts_holds_is_not_kept(stand_in, tmp_path):
    target = stand_in["served"] / "ofl" / "vtstandin" / "VtStandIn[wght].ttf"
    target.write_bytes(target.read_bytes()[:-1] + b"!")
    with pytest.raises(fonts.FontError, match="is not the file the tool expects .*is not the file google/fonts holds"):
        _run(fonts.fetch("Vt Stand In"))
    assert [p.name for p in _cache(tmp_path).iterdir()] == []


def test_a_family_changed_in_the_cache_is_fetched_again(stand_in, tmp_path):
    got = _run(fonts.fetch("Vt Stand In"))
    data = got.paths[0].read_bytes()
    got.paths[0].write_bytes(data[:100] + bytes([data[100] ^ 0xFF]) + data[101:])
    fonts._checked.clear()  # a new process
    again = _run(fonts.fetch("Vt Stand In"))
    assert again.paths[0].read_bytes() == data and len(stand_in["asked"]) == 4


def test_a_name_google_fonts_lacks_is_the_warning_it_was(stand_in, tmp_path, monkeypatch):
    assert _run(fonts.fetch("Zz Nothing")) is None
    monkeypatch.setattr(captions_mod, "installed_font_families", lambda: frozenset())
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    srt = tmp_path / "c.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    comp["captions"] = {"source": str(srt), "font": "Zz Nothing"}
    _, _, issues = _run(renderer.prepare(comp, same_path))
    said = [i for i in issues if i["where"] == "captions"]
    assert [i["level"] for i in said] == ["warning"] and "the tool has no font 'Zz Nothing'" in said[0]["message"]


def _offline(stand_in) -> None:
    stand_in["server"].shutdown()
    stand_in["server"].server_close()


def test_no_internet_stops_a_render_before_anything_runs(stand_in, tmp_path, monkeypatch):
    _offline(stand_in)
    with pytest.raises(fonts.FontError) as failed:
        _run(fonts.fetch("Vt Stand In"))
    assert "could not fetch the font 'Vt Stand In' from Google Fonts (" in str(failed.value)
    assert "this install may have no internet. Use a font the tool ships, such as Anton (" in str(failed.value)
    assert not _cache(tmp_path).exists() or not list(_cache(tmp_path).iterdir())

    srt = tmp_path / "c.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["captions"] = {"source": str(srt), "font": "Vt Stand In"}
    path = tmp_path / "c.vproj.json"
    comp_mod.save_composition(str(path), comp)

    def never(*args, **kwargs):
        raise AssertionError("the render started")
    monkeypatch.setattr(renderer, "compile_render", never)
    monkeypatch.setattr(renderer, "_stage_captions", never)
    with pytest.raises(ValueError, match="could not fetch the font 'Vt Stand In'"):
        _run(renderer.plan_render(str(path), same_path, mode="preview"))
    _, _, issues = _run(renderer.prepare(comp, same_path))
    said = [i for i in issues if i["where"] == "captions"]
    assert [i["level"] for i in said] == ["error"], said

    ran = []

    async def trim(src, base, op):
        ran.append(op)
        return src, "trimmed"
    monkeypatch.setitem(quickops._OPS, "trim", trim)
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"\0")
    text = _run(quickops.handle_edit_video({"path": str(video), "operations": [
        {"type": "trim", "start": 0, "end": 1},
        {"type": "burn_subtitles", "subtitle_path": str(srt), "font": "Vt Stand In"}]}))
    assert text.startswith("error: burn_subtitles: could not fetch the font 'Vt Stand In'") and ran == [], text

    monkeypatch.setattr(motion, "_launch", never)
    with pytest.raises(ValueError, match=r"links /__kit__/fonts/vt-stand-in/wght.css, and could not fetch"):
        _run(motion._prepare_page_doc('<link rel="stylesheet" href="/__kit__/fonts/vt-stand-in/wght.css">', None))
    with pytest.raises(ValueError, match="nor has Google Fonts"):
        _run(motion._prepare_page_doc('<link rel="stylesheet" href="/__kit__/fonts/zz-nothing/wght.css">', None))
    brand = tmp_path / "brand.json"
    brand.write_text('{"fonts": {"display": "Vt Stand In"}}')
    resolve = functools.partial(_files, {"brand.json": str(brand)})
    with pytest.raises(T.TemplateError, match="brand.fonts.display: could not fetch the font 'Vt Stand In'"):
        _run(T.prepare_call({"template": "title", "params": {"title": "x"}}, resolve))


async def _files(files: dict, path, writing=False):
    if path in files:
        return files[path]
    raise ValueError(f"Cannot open '{path}': proxy resolve-path 404: not found")


def test_the_fetch_reaches_public_addresses_only(stand_in, monkeypatch):
    """The stand-in on this machine, asked with the real rule of addresses."""
    from ingest import netguard
    from ingest.exit_marker import CLOSED, Exit
    monkeypatch.setattr(fonts, "source", lambda c: fonts.Source(stand_in["url"], netguard.policy_for(Exit(CLOSED))))
    with pytest.raises(fonts.FontError, match="127.0.0.1 is refused: it is an address of the local network"):
        _run(fonts.fetch("Vt Stand In"))
    assert stand_in["asked"] == []


def test_the_real_source_is_google_fonts_at_the_catalogues_commit_and_public_only():
    from ingest import netguard
    from ingest.exit_marker import CLOSED, Exit
    got = fonts.source({"raw": "https://raw.githubusercontent.com/google/fonts/", "commit": _COMMIT})
    assert got.base == f"https://raw.githubusercontent.com/google/fonts/{_COMMIT}/"
    closed = netguard.policy_for(Exit(CLOSED))
    for address in ("127.0.0.1", "10.0.0.2", "192.168.1.1", "169.254.169.254", "::1"):
        assert got.policy(address, 443) and got.policy(address, 443) == closed(address, 443), address
    assert got.policy("185.199.108.133", 443) == ""


def test_the_cache_keeps_to_its_size_the_newest_first(stand_in, tmp_path, monkeypatch):
    old = tmp_path / "state" / "fonts" / "0123456789ab" / "ofl-gone"
    old.mkdir(parents=True)
    root = _cache(tmp_path)
    root.mkdir(parents=True)
    stale, fresh = root / ".part-stale", root / ".part-fresh"
    stale.mkdir()
    fresh.mkdir()
    os.utime(stale, (time.time() - 2 * 3600,) * 2)
    _run(fonts.fetch("Vt Stand In"))
    os.utime(root / "ofl-vtstandin" / "fetched.json", (time.time() - 60,) * 2)
    monkeypatch.setattr(fonts, "CACHE_MAX_BYTES", 1)
    _run(fonts.fetch("Vt Other"))
    assert sorted(p.name for p in root.iterdir()) == [".part-fresh", "ofl-vtother"]
    assert not old.parent.exists()
    assert not (fonts._fontconfig_dir() / "fetched" / "ofl-vtstandin").exists()


def test_a_brand_names_a_google_fonts_family_and_the_page_gets_its_sheet(stand_in, tmp_path):
    brand = tmp_path / "brand.json"
    brand.write_text('{"fonts": {"display": "Vt Stand In", "text": "tiktok-sans"}}')
    resolve = functools.partial(_files, {"brand.json": str(brand)})
    page = _run(T.prepare_call({"template": "title", "params": {"title": "x"}}, resolve)).html.decode()
    assert '<link rel="stylesheet" href="/__kit__/fonts/tiktok-sans/wght.css">' in page
    assert '<link rel="stylesheet" href="/__kit__/fonts/vt-stand-in/wght.css">' in page
    assert '--vt-display:"Vt Stand In",sans-serif;' in page and '--vt-text-font:"TikTok Sans",sans-serif;' in page
    brand.write_text('{"fonts": {"display": "Comic Sans"}}')
    with pytest.raises(T.TemplateError, match="brand.fonts.display: the tool has no font 'Comic Sans', and Google "
                                              "Fonts has no family of that name. The tool's library: Inter, "):
        _run(T.prepare_call({"template": "title", "params": {"title": "x"}}, resolve))


@needs_kit
@needs_ffmpeg
def test_a_fetched_family_draws_in_a_caption_with_its_own_glyphs(stand_in, tmp_path, monkeypatch):
    """The stand-in is Anton renamed: once fetched, a caption that names it
    draws as Anton does, not as the fallback, through the tool's fontconfig
    file and not a staged copy."""
    monkeypatch.setattr(captions_mod, "installed_font_families", lambda: frozenset())
    srt = tmp_path / "c.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHamburg 0123\n", encoding="utf-8")
    comp = comp_mod.new_composition({"width": 960, "height": 160, "fps": 30})
    comp["captions"] = {"source": str(srt), "font": "Vt Stand In", "preset": "clean", "position": "center"}
    resolved, _, issues = _run(renderer.prepare(comp, same_path))
    assert any(i["message"].startswith("the font 'Vt Stand In' is from Google Fonts") for i in issues)
    _, fonts_dir = renderer._stage_captions(resolved, tmp_path, (960, 160), issues)
    assert fonts_dir is None
    drawn = _draw_caption(tmp_path, "Hamburg 0123", "Vt Stand In")
    assert _apart(drawn, _draw_caption(tmp_path, "Hamburg 0123", "Zz No Such Family")) > 2.0
    assert _apart(drawn, _draw_caption(tmp_path, "Hamburg 0123", "Anton")) < 0.5


@needs_kit
@needs_browser
def test_a_motion_page_links_a_google_fonts_family_by_its_name(stand_in, tmp_path):
    def page(family: str) -> str:
        return ('<!doctype html><html><head><link rel="stylesheet" href="/__kit__/fonts/vt-stand-in/wght.css">'
                "<style>html,body{margin:0;background:#000;color:#fff}"
                f"p{{margin:0;font:400 40px {family},serif}}</style></head><body><p>Hamburg 0123</p><script>"
                "vt.ready(document.fonts.load(\"400 40px 'Vt Stand In'\", 'Hamburg'))</script></body></html>")

    async def still(html: str) -> bytes:
        doc = await motion._prepare_page_doc(html, None)
        return await motion._capture_still(doc, 600, 60, 0.0, False, 1.0, deadline=time.monotonic() + 120)
    from io import BytesIO

    from PIL import Image
    own = Image.open(BytesIO(_run(still(page("'Vt Stand In'"))))).convert("L").tobytes()
    other = Image.open(BytesIO(_run(still(page("'Zz None'"))))).convert("L").tobytes()
    assert _apart(own, other) > 2.0
    assert stand_in["asked"][0].endswith("VtStandIn%5Bwght%5D.ttf")


def test_a_subtitle_burn_names_its_fetched_family_and_its_greek(stand_in, tmp_path, monkeypatch):
    """burn_subtitles fetches before its first op and says the family and
    its license; Greek text in it is warned."""
    monkeypatch.setattr(captions_mod, "installed_font_families", lambda: frozenset())
    if not HAVE_FFMPEG:
        pytest.skip("no ffmpeg")
    monkeypatch.setattr(quickops, "_resolve_path", same_path)
    video = tmp_path / "v.mp4"
    subprocess.run([os.environ["FFMPEG_PATH"], "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=black:s=320x180:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)],
                   check=True, timeout=60)
    srt = tmp_path / "g.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nΚαλημέρα\n", encoding="utf-8")
    text = _run(quickops.handle_edit_video({"path": str(video), "output_path": str(tmp_path / "out.mp4"),
                                            "operations": [{"type": "burn_subtitles", "subtitle_path": str(srt),
                                                            "font": "Vt Stand In"}]}))
    assert "the font 'Vt Stand In' is from Google Fonts (OFL-1.1" in text, text
    assert "the font Vt Stand In has no glyph for" in text and "such as Sofia Sans Condensed (" in text, text
    assert len(stand_in["asked"]) == 2


def test_the_cache_is_a_folder_of_the_tools_own(stand_in, tmp_path):
    """A render reads a fetched file as one of the tool's own files."""
    got = _run(fonts.fetch("Vt Stand In"))
    (tmp_path / "copy").mkdir()
    copy = shared.private_copy(str(got.paths[0]), str(tmp_path / "copy"), 64 << 20)
    assert Path(copy).read_bytes() == got.paths[0].read_bytes()


@pytest.mark.skipif(not shutil.which("fc-list"), reason="no fontconfig")
def test_a_fetched_family_is_in_the_tools_fontconfig_and_not_among_the_systems(stand_in):
    """fc-list through the tool's file finds the family once fetched; the
    families the system has, which decide whether to fetch, leave it out."""
    _run(fonts.fetch("Vt Stand In"))
    listed = subprocess.run(["fc-list", ":", "family"], capture_output=True, text=True, timeout=30).stdout
    assert "Vt Stand In" in listed
    assert "vt stand in" not in _INSTALLED.__wrapped__()


@pytest.mark.parametrize(("name", "family", "bold"), [
    ("Montserrat Black", "Montserrat", -1), ("Montserrat Light", "Montserrat", 0),
    ("Inter SemiBold", "Inter", -1), ("Inter Display Thin", "Inter", 0), ("inter extra light", "Inter", 0),
    ("JetBrains Mono NL", "JetBrains Mono", -1), ("Comfortaa Light", "Comfortaa", 0), ("Montserrat", "Montserrat", -1),
])
def test_a_weight_in_a_name_keeps_its_family(tmp_path, name, family, bold):
    """The Debian files named a weight as a family ("Montserrat Black"): an
    older composition that names one gets the library's family, bold for
    SemiBold and heavier, no warning and no fetch."""
    srt = tmp_path / "c.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    style = [line for line in captions_mod.build_ass(str(srt), 640, 360, preset="clean", font=name).splitlines()
             if line.startswith("Style:")][0].split(",")
    assert (style[1], int(style[7])) == (family, bold)
    assert fonts.weighted(name)[0].name == family
    assert _run(captions_mod.font_for(name)) is None
    assert fonts.weighted("Montserrat Alternates") is None and fonts.weighted("Black") is None
