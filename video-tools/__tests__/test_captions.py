"""Caption parsing, cue grouping, and ASS generation."""

import json

import pytest

import captions as caps


WORDS = [
    {"word": "Meet", "start": 0.10, "end": 0.35},
    {"word": "OtoDock,", "start": 0.35, "end": 0.90},
    {"word": "your", "start": 0.95, "end": 1.10},
    {"word": "agents", "start": 1.10, "end": 1.60},
    {"word": "everywhere.", "start": 1.60, "end": 2.30},
    # 1.5s gap → new cue
    {"word": "Self-hosted.", "start": 3.80, "end": 4.60},
]


def _transcript_file(tmp_path, words=WORDS):
    p = tmp_path / "demo.transcript.json"
    p.write_text(json.dumps({"text": "…", "words": words}))
    return str(p)


def test_parse_transcript_json(tmp_path):
    words = caps.parse_transcript_json(_transcript_file(tmp_path))
    assert len(words) == 6
    assert words[0] == {"word": "Meet", "start": 0.10, "end": 0.35}


def test_parse_transcript_rejects_missing_words(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"text": "no words"}))
    with pytest.raises(caps.CaptionError, match="words"):
        caps.parse_transcript_json(str(p))


def test_sanitize_strips_ass_control_chars(tmp_path):
    words = [{"word": "he{llo}\\N", "start": 0, "end": 1}]
    parsed = caps.parse_transcript_json(_transcript_file(tmp_path, words))
    assert parsed[0]["word"] == "helloN"


def test_group_words_splits_on_gap_and_punctuation():
    cues = caps.group_words(WORDS, max_words=4)
    # 'OtoDock,' doesn't end a sentence; 'everywhere.' does; the gap also splits.
    assert [len(c) for c in cues] == [4, 1, 1]


def test_group_words_splits_on_phrase_pause():
    # A ~0.6s pause is a spoken phrase break: a 0.8s threshold glues
    # "…cove" + "Crystal…" into one cue.
    words = [
        {"word": "perfect", "start": 0.0, "end": 0.4},
        {"word": "cove", "start": 0.4, "end": 0.8},
        {"word": "Crystal", "start": 1.4, "end": 1.8},
        {"word": "water", "start": 1.8, "end": 2.2},
    ]
    assert [len(c) for c in caps.group_words(words, max_words=4)] == [2, 2]


def test_karaoke_k_durations_are_centiseconds(tmp_path):
    ass = caps.build_ass(_transcript_file(tmp_path), 1080, 1920,
                         preset="karaoke")
    # First word runs 0.10→0.35 but fills to the NEXT word's start (0.35):
    # 25cs. Verify a \k tag with that value exists on the first line.
    line = next(ln for ln in ass.splitlines() if ln.startswith("Dialogue:"))
    assert "{\\k25}Meet" in line
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass


def test_karaoke_colors_sung_vs_unsung():
    assert caps.hex_to_ass("#FFD400") == "&H0000D4FF&"
    assert caps.hex_to_ass("#FFFFFF") == "&H00FFFFFF&"
    assert caps.hex_to_ass("#000000", 0x60) == "&H60000000&"


def test_word_pop_one_event_per_word_no_overlap(tmp_path):
    ass = caps.build_ass(_transcript_file(tmp_path), 1080, 1920,
                         preset="word-pop")
    dialogues = [ln for ln in ass.splitlines() if ln.startswith("Dialogue:")]
    assert len(dialogues) == len(WORDS)
    assert "\\t(0,90," in dialogues[0]          # pop-in transform
    assert "MEET" in dialogues[0]               # uppercase default


@pytest.mark.parametrize("text, expected", [
    ("στιγμή", "ΣΤΙΓΜΗ"),
    ("Ελλάδα 2026", "ΕΛΛΑΔΑ 2026"),
    ("τσάι", "ΤΣΑΪ"),             # the accent kept the pair apart
    ("ρολόι", "ΡΟΛΟΪ"),
    ("άυλος", "ΑΫΛΟΣ"),
    ("και", "ΚΑΙ"),               # a real pair stays a pair
    ("προϊόν", "ΠΡΟΪΟΝ"),         # a diaeresis stays
    ("ἄνθρωπος", "ΑΝΘΡΩΠΟΣ"),     # polytonic marks go too
    ("στιγμη\u0301", "ΣΤΙΓΜΗ"),   # decomposed input
    ("τσα\u0301ι", "ΤΣΑΪ"),      # decomposed, the pair still split
    ("Café crème", "CAFÉ CRÈME"),  # other scripts keep their marks
])
def test_greek_capitals_drop_their_accents(text, expected):
    assert caps.upper_text(text) == expected


@pytest.mark.parametrize("preset", sorted(caps.PRESETS))
def test_greek_captions_in_capitals_carry_no_accents(tmp_path, preset):
    words = [{"word": "Αυτή", "start": 0.1, "end": 0.5},
             {"word": "είναι", "start": 0.5, "end": 0.9},
             {"word": "στιγμή.", "start": 0.9, "end": 1.4}]
    ass = caps.build_ass(_transcript_file(tmp_path, words), 1080, 1920, preset=preset,
                         uppercase=True)
    text = " ".join(ln.split(",,", 1)[-1] for ln in ass.splitlines()
                    if ln.startswith("Dialogue:"))
    assert "ΣΤΙΓΜΗ" in text and "ΑΥΤΗ" in text and "ΕΙΝΑΙ" in text
    assert not any(ch in text for ch in "ΆΈΉΊΌΎΏ")


def test_greek_subtitles_in_capitals_carry_no_accents(tmp_path):
    srt = tmp_path / "subs.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,500\nΤο τσάι είναι έτοιμο\n", encoding="utf-8")
    ass = caps.build_ass(str(srt), 1920, 1080, preset="clean", uppercase=True)
    assert "ΤΟ ΤΣΑΪ ΕΙΝΑΙ ΕΤΟΙΜΟ" in ass


def test_clean_preset_plain_sentence_cues(tmp_path):
    ass = caps.build_ass(_transcript_file(tmp_path), 1920, 1080,
                         preset="clean", position="lower_third")
    dialogues = [ln for ln in ass.splitlines() if ln.startswith("Dialogue:")]
    assert all("\\k" not in d for d in dialogues)
    assert "Meet OtoDock, your agents" in dialogues[0]


def test_positions_map_to_alignment(tmp_path):
    top = caps.build_ass(_transcript_file(tmp_path), 1080, 1920,
                         preset="clean", position="top")
    center = caps.build_ass(_transcript_file(tmp_path), 1080, 1920,
                            preset="clean", position="center")
    assert ",8," in top.split("Style: Cap,")[1]
    assert ",5," in center.split("Style: Cap,")[1]


def test_offset_shifts_all_events(tmp_path):
    ass = caps.build_ass(_transcript_file(tmp_path), 1080, 1920,
                         preset="clean", offset=10.0)
    first = next(ln for ln in ass.splitlines() if ln.startswith("Dialogue:"))
    assert first.split(",")[1] == "0:00:10.10"


def test_srt_parsing_and_plain_render(tmp_path):
    srt = tmp_path / "subs.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,500\nHello world\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\nSecond line\n")
    cues = caps.parse_srt(str(srt))
    assert cues == [
        {"start": 1.0, "end": 2.5, "text": "Hello world"},
        {"start": 3.0, "end": 4.0, "text": "Second line"},
    ]
    ass = caps.build_ass(str(srt), 1920, 1080, preset="clean")
    assert "Hello world" in ass


def test_srt_with_karaoke_distributes_word_timing(tmp_path):
    srt = tmp_path / "subs.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\none two\n")
    ass = caps.build_ass(str(srt), 1080, 1920, preset="karaoke")
    line = next(ln for ln in ass.splitlines() if ln.startswith("Dialogue:"))
    assert "{\\k100}one" in line  # 2s / 2 words = 100 cs each


def test_ass_source_passes_through(tmp_path):
    src = tmp_path / "styled.ass"
    src.write_text("[Script Info]\nScriptType: v4.00+\n")
    assert caps.build_ass(str(src), 1080, 1920) == src.read_text()


def test_font_size_scales_with_playres(tmp_path):
    small = caps.build_ass(_transcript_file(tmp_path), 540, 960, preset="karaoke")
    large = caps.build_ass(_transcript_file(tmp_path), 1080, 1920, preset="karaoke")
    def size_of(a):
        return int(a.split("Style: Cap,Inter,")[1].split(",")[0])
    assert abs(size_of(large) - 2 * size_of(small)) <= 1


def test_font_family_bold_italic_land_in_the_style_line(tmp_path):
    srt = tmp_path / "f.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    default = caps.build_ass(str(srt), 1080, 1920, preset="clean")
    assert "Style: Cap,Inter," in default
    assert ",-1,0,0,0,100,100," in default          # bold on, italic off
    styled = caps.build_ass(str(srt), 1080, 1920, preset="clean",
                                font="Comfortaa", bold=False, italic=True)
    assert "Style: Cap,Comfortaa," in styled
    assert ",0,-1,0,0,100,100," in styled
    # A comma in a family name would shift every following Style field.
    odd = caps.build_ass(str(srt), 1080, 1920, font="Bad, Name")
    assert "Style: Cap,Bad  Name," in odd


def test_ass_filter_carries_fontsdir():
    assert caps.ass_filter("/t/c.ass") == "ass=filename='/t/c.ass'"
    assert caps.ass_filter("/t/c.ass", "/t/fonts") == \
        "ass=filename='/t/c.ass':fontsdir='/t/fonts'"


def test_font_file_family_reads_the_declared_name(tmp_path):
    import glob
    files = glob.glob("/usr/share/fonts/**/DejaVuSans.ttf", recursive=True)
    if not files:
        pytest.skip("no DejaVuSans.ttf on this machine")
    assert caps.font_file_family(files[0]) == "DejaVu Sans"
    bogus = tmp_path / "not-a-font.ttf"
    bogus.write_bytes(b"nope")
    with pytest.raises(caps.CaptionError):
        caps.font_file_family(str(bogus))


def test_installed_font_families_is_lowercased_or_none():
    fams = caps.installed_font_families()
    assert fams is None or all(f == f.lower() for f in fams)


# --- size and place, as libass draws them -----------------------------------------------
#
# Professionals' captions and subtitles keep their capitals at 0.028 to 0.030
# of the frame's height; a tall frame's line stands above the bottom band the
# apps cover with their own buttons and text.


def _drawn(tmp_path, words, preset, size, at, position="lower_third"):
    """The rows of white letters libass draws at ``at`` seconds: a list of
    (top, bottom) runs, and the frame's height."""
    import os
    import subprocess
    w, h = size
    src = tmp_path / f"{preset}-{w}.transcript.json"
    src.write_text(json.dumps({"text": "", "words": words}))
    ass = tmp_path / f"{preset}-{w}.ass"
    ass.write_text(caps.build_ass(str(src), w, h, preset=preset, position=position), encoding="utf-8")
    raw = subprocess.run([os.environ["FFMPEG_PATH"], "-v", "error", "-f", "lavfi", "-i", f"color=0x808080:s={w}x{h}:d=8",
                          "-vf", caps.ass_filter(str(ass)), "-ss", f"{at}", "-frames:v", "1", "-pix_fmt", "gray",
                          "-f", "rawvideo", "-"], check=True, timeout=60, capture_output=True).stdout
    runs, start = [], None
    for y in range(h + 1):
        lit = y < h and any(v > 170 for v in raw[y * w:(y + 1) * w])
        if lit and start is None:
            start = y
        if not lit and start is not None:
            runs.append((start, y))
            start = None
    return runs, h


def _spoken(text, gap=0.2):
    """Words said one after the other with no pause between them."""
    return [{"word": t, "start": round(0.1 + gap * i, 2), "end": round(0.1 + gap * (i + 1), 2)}
            for i, t in enumerate(text.split())]


@pytest.mark.parametrize(("preset", "cap"), [("karaoke", 0.029), ("clean", 0.029), ("minimal", 0.026),
                                             ("word-pop", 0.032)])
def test_captions_draw_capitals_near_three_percent_of_the_height(tmp_path, preset, cap):
    for size in ((1920, 1080), (1080, 1920)):
        runs, h = _drawn(tmp_path, _spoken("HHH"), preset, size, 0.2)
        assert len(runs) == 1 and abs((runs[0][1] - runs[0][0]) / h - cap) <= 0.0015, (preset, size, runs)


def test_a_tall_frames_line_stands_above_the_apps_band_and_a_wide_ones_at_the_bottom(tmp_path):
    words = _spoken("Professionals measured captions everywhere between these numbers")
    for preset in ("karaoke", "clean", "minimal"):
        runs, h = _drawn(tmp_path, words, preset, (1080, 1920), 0.5)
        middle = (runs[0][0] + runs[-1][1]) / 2 / h
        assert 0.68 <= middle <= 0.75 and runs[-1][1] / h <= 0.76, (preset, runs)
        # Four words a cue at most, on two lines at most.
        assert len(runs) <= 2, (preset, runs)
        runs, h = _drawn(tmp_path, words, preset, (1920, 1080), 0.5)
        assert len(runs) == 1 and 0.83 <= (runs[0][0] + runs[0][1]) / 2 / h <= 0.87, (preset, runs)
    # The top stays where it was, in both frames.
    runs, h = _drawn(tmp_path, words, "clean", (1080, 1920), 0.5, position="top")
    assert runs[0][0] / h <= 0.16, runs


def test_a_tall_frames_cue_holds_four_words_unless_the_call_says(tmp_path):
    src = tmp_path / "w.transcript.json"
    src.write_text(json.dumps({"text": "", "words": _spoken("one two three four five six seven eight")}))
    def cues(w, h, **kw):
        return [line for line in caps.build_ass(str(src), w, h, preset="clean", **kw).splitlines()
                if line.startswith("Dialogue")]
    assert len(cues(1080, 1920)) == 2 and len(cues(1920, 1080)) == 2
    assert [c.rsplit(",", 1)[1] for c in cues(1080, 1920)] == ["one two three four", "five six seven eight"]
    assert cues(1920, 1080)[0].rsplit(",", 1)[1] == "one two three four five six seven"
    assert len(cues(1080, 1920, max_words_per_cue=8)) == 1


def test_a_cue_ends_before_the_next_begins_so_libass_never_stacks_them(tmp_path):
    """Two cues on screen at once are stacked by libass, and the later one
    keeps its raised place to its end."""
    words = _spoken("one two three four five six")
    for preset in ("karaoke", "clean"):
        src = tmp_path / f"{preset}.transcript.json"
        src.write_text(json.dumps({"text": "", "words": words}))
        lines = [line.split(",") for line in caps.build_ass(str(src), 1920, 1080, preset=preset,
                                                                max_words_per_cue=3).splitlines()
                 if line.startswith("Dialogue")]
        assert len(lines) == 2 and lines[0][2] <= lines[1][1], (preset, lines)
        # The later cue stands where the first stood, not a line above it.
        first, _ = _drawn(tmp_path, words, preset, (1920, 1080), 0.3)
        second, _ = _drawn(tmp_path, words, preset, (1920, 1080), 0.95)
        assert abs(first[-1][1] - second[-1][1]) <= 3, (preset, first, second)
