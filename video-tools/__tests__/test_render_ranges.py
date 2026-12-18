"""A range render is a render of part of the timeline: half-open in whole
frames, split into windows like a full render, its audio its own pass. A
final's audio is measured as delivered and corrected once past its true-peak
ceiling."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from conftest import HAVE_FFMPEG, same_path

import audiofx
import composition as comp_mod
import renderer
from windows import plan_segments

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


@pytest.mark.parametrize(("asked", "got"), [
    ((1.0, 2.0), (1.0, 2.0)),
    ((1.01, 1.99), (1.0, 2.0)),              # snapped to the nearest frames
    ((-1.0, 0.5), (0.0, 0.5)),
    ((9.0, 99.0), (9.0, 10.0)),              # the end at most the timeline's
])
def test_a_range_is_whole_frames(asked, got):
    assert renderer.frame_span(asked, 30.0, 10.0) == got


@pytest.mark.parametrize("asked", [(2.0, 2.01), (12.0, 13.0), (3.0, 1.0)])
def test_a_range_without_a_frame_is_refused(asked):
    with pytest.raises(ValueError, match="holds no frame"):
        renderer.frame_span(asked, 30.0, 10.0)


def test_a_span_splits_like_the_timeline_and_stays_inside_it():
    comp = comp_mod.new_composition({"width": 640, "height": 360, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2} for _ in range(10)]
    media = {"a.mp4": {"duration": 10.0, "has_video": True, "has_audio": False}}
    from windows import estimate_window_bytes
    budget = estimate_window_bytes(comp, media, 4.0, 8.0)
    segs = plan_segments(comp, media, budget, span=(3.0, 15.0))
    assert segs[0][0] == 3.0 and segs[-1][1] == 15.0 and len(segs) > 1
    assert all(estimate_window_bytes(comp, media, a, b) <= budget for a, b in segs)
    assert plan_segments(comp, media, 1e15, span=(3.0, 15.0)) == []


def _ff(*args):
    from fftools import FFMPEG
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=120)


def _frames(path) -> int:
    out = subprocess.run([os.environ.get("FFPROBE_PATH", "ffprobe"), "-v", "error", "-select_streams",
                          "v:0", "-count_frames", "-show_entries", "stream=nb_read_frames", "-of",
                          "csv=p=0", str(path)], capture_output=True, text=True, check=True, timeout=120)
    return int(out.stdout.strip())


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = tmp_path_factory.mktemp("ranges")
    src = root / "src.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=4", "-f", "lavfi", "-i",
        "sine=frequency=330:duration=4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt",
        "yuv420p", "-c:a", "aac", "-shortest", str(src))
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0, "out": 2} for _ in range(4)]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    path = root / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    return root, path


@needs_ffmpeg
@pytest.mark.parametrize("budget_mb", ["100000", "1"], ids=["one-window", "windows"])
def test_a_range_render_holds_exactly_its_frames(project, monkeypatch, budget_mb):
    root, path = project
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", budget_mb)
    windowed = []
    real_plan = renderer.plan_segments

    def plan(*a, **kw):
        windowed.append(real_plan(*a, **kw))
        return windowed[-1]
    monkeypatch.setattr(renderer, "plan_segments", plan)
    out = root / f"range-{budget_mb}.mp4"
    result = asyncio.run(renderer.render_composition(
        str(path), same_path, mode="preview", output_path=str(out), time_range=(1.01, 5.49)))
    # 1.0 to 5.5 in whole frames: 135 of them, the end's frame not among them.
    assert _frames(out) == 135
    assert abs(result["duration"] - 4.5) < 0.05
    assert bool(windowed[0]) == (budget_mb == "1")
    if windowed[0]:
        assert windowed[0][0][0] == 1.0 and windowed[0][-1][1] == 5.5


def test_a_finals_audio_past_its_ceiling_is_encoded_once_more_with_the_excess_off(
        monkeypatch, tmp_path):
    graphs, measured = [], iter([
        {"integrated_lufs": -14.0, "true_peak_dbtp": -1.8, "lra": 3.0},
        {"integrated_lufs": -14.9, "true_peak_dbtp": -3.1, "lra": 3.0},
    ])

    async def run(args, **kw):
        script = args[args.index("-filter_complex_script") + 1]
        graphs.append(Path(script).read_text())
        return b"", ""

    async def loudness(resolved, media_info, cfg, tmp):
        return "LN", {"input_i": -20}

    async def delivered(path):
        return next(measured)
    monkeypatch.setattr(renderer, "run_ffmpeg", run)
    monkeypatch.setattr(renderer, "_measure_loudnorm", loudness)
    monkeypatch.setattr(renderer, "_measure_delivered", delivered)
    monkeypatch.setattr(renderer, "_apply_loudnorm", lambda g, ln, r, i: g.replace("__LOUDNORM__", ln))
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2}]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": {"target_lufs": -14, "true_peak": -3}}
    media = {"a.mp4": {"duration": 2.0, "has_video": True, "has_audio": True}}
    issues = []
    _, _, got = asyncio.run(renderer._render_audio(
        comp, comp, media, mode="final", span=None, tmp=tmp_path, issues=issues))
    # -1.8 dBTP against a -3 ceiling: the peaks held 1.2 dB lower, and 0.1 more.
    assert len(graphs) == 2 and "LN," + audiofx.peak_cut(-3, 1.3) in graphs[1] and "alimiter" not in graphs[0]
    assert got["true_peak_dbtp"] == -3.1
    assert [i["message"] for i in issues] == [
        "the encoded audio passed the -3 dBTP ceiling: its peaks were held 1.3 dB lower, now -14.9 LUFS at "
        "-3.1 dBTP"]

    # Without loudness a final is measured as delivered all the same, and never turned down.
    graphs.clear()
    measured = iter([{"integrated_lufs": -19.6, "true_peak_dbtp": -0.2, "lra": 0.8}])
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    _, _, got = asyncio.run(renderer._render_audio(
        comp, comp, media, mode="final", span=None, tmp=tmp_path, issues=issues))
    assert got["integrated_lufs"] == -19.6 and len(graphs) == 1


@needs_ffmpeg

def test_a_finals_audio_is_encoded_again_until_its_true_peak_is_under_the_ceiling(monkeypatch, tmp_path):
    """The codec's overshoot moves with the signal: a mix of music and a
    voice delivered at -1.75 dBTP against a -2 ceiling came out at -1.30
    once turned down 0.35 dB (measured). Each pass still over holds the
    peaks its new excess lower too, and 0.1 dB more than the pass before;
    nothing is let through over the ceiling, not 0.03 dB."""
    graphs = []

    async def run(args, **kw):
        script = args[args.index("-filter_complex_script") + 1]
        graphs.append(Path(script).read_text())
        return b"", ""

    async def loudness(resolved, media_info, cfg, tmp):
        return "LN", {"input_i": -20}
    monkeypatch.setattr(renderer, "run_ffmpeg", run)
    monkeypatch.setattr(renderer, "_measure_loudnorm", loudness)
    monkeypatch.setattr(renderer, "_apply_loudnorm", lambda g, ln, r, i: g.replace("__LOUDNORM__", ln))
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": 0, "out": 2}]
    comp["audio_master"] = {"gain_db": 0, "loudnorm": {"target_lufs": -14, "true_peak": -2}}
    media = {"a.mp4": {"duration": 2.0, "has_video": True, "has_audio": True}}

    def final(peaks):
        measured = iter({"integrated_lufs": -14.5, "true_peak_dbtp": peak, "lra": 1.6} for peak in peaks)

        async def delivered(path):
            return next(measured)
        monkeypatch.setattr(renderer, "_measure_delivered", delivered)
        graphs.clear()
        issues = []
        _, _, got = asyncio.run(renderer._render_audio(
            comp, comp, media, mode="final", span=None, tmp=tmp_path, issues=issues))
        return got["true_peak_dbtp"], [g.split("LN", 1)[1].split("[", 1)[0] for g in graphs], issues

    # 0.25 over, then 0.7 over after the first pass: 0.35 dB, then 0.35 + 0.9.
    peak, cuts, issues = final([-1.75, -1.30, -2.2])
    assert peak == -2.2 and cuts == ["", "," + audiofx.peak_cut(-2, 0.35), "," + audiofx.peak_cut(-2, 1.25)]
    assert [i["message"] for i in issues] == ["the encoded audio passed the -2 dBTP ceiling: its peaks were "
                                              "held 1.25 dB lower, now -14.5 LUFS at -2.2 dBTP"]
    # A hair over is over.
    peak, cuts, _ = final([-1.97, -2.1])
    assert peak == -2.1 and cuts == ["", "," + audiofx.peak_cut(-2, 0.13)]
    # Still over after every pass: said, and the passes end.
    peak, cuts, issues = final([-1.5] * (renderer.PEAK_PASSES + 1))
    assert len(cuts) == renderer.PEAK_PASSES + 1 and issues[0]["message"].endswith(
        "at -1.5 dBTP, still over: lower true_peak in audio_master")

def test_each_heavy_step_of_a_final_range_claims_its_share(project, monkeypatch):
    """The loudness measure, the audio, the delivered measure and each
    window claim, in that order; a window's side on the range's edge claims
    its pad too, a side inside the range none; the join claims nothing."""
    root, path = project
    comp = comp_mod.load_composition(str(path))
    comp["audio_master"] = {"gain_db": 0, "loudnorm": {"target_lufs": -16, "true_peak": -1.5}}
    loud = root / "loud.vproj.json"
    comp_mod.save_composition(str(loud), comp)
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", "1")
    calls = []
    real = renderer.run_ffmpeg

    async def recording(args, **kw):
        calls.append((kw.get("claim"), kw.get("heavy", True)))
        return await real(args, **kw)
    monkeypatch.setattr(renderer, "run_ffmpeg", recording)
    span = (1.0, 5.5)
    asyncio.run(renderer.render_composition(str(loud), same_path, mode="final",
                                            output_path=str(root / "claims.mp4"), time_range=span))
    resolved, media_info, _ = asyncio.run(renderer.prepare(comp_mod.load_composition(str(loud)),
                                                           same_path))
    total = comp_mod.compute_timeline(resolved, media_info)["duration"]
    pruned = renderer.window_pruned(resolved, media_info, *span, pad=renderer.WINDOW_PAD)
    windows = plan_segments(pruned, media_info, renderer.render_budget_bytes(), span=span)
    assert len(windows) > 1
    audio = [renderer.AUDIO_CLAIM_BYTES] * (len(calls) - len(windows) - 1)
    assert len(audio) in (3, 5)                   # measure, encode, delivered (and once more)
    claims = [renderer._window_plan(pruned, media_info, a, b, span, total)[1] for a, b in windows]
    from windows import estimate_window_bytes
    # A 1 MB budget fits no window: each runs its decoders on one thread.
    pad = renderer.WINDOW_PAD
    assert claims[0] == estimate_window_bytes(pruned, media_info, max(0.0, span[0] - pad),
                                              windows[0][1], decoder_threads=1)
    assert claims[-1] == estimate_window_bytes(pruned, media_info, windows[-1][0],
                                               min(total, span[1] + pad), decoder_threads=1)
    assert calls == [(c, True) for c in audio + claims] + [(None, False)]
