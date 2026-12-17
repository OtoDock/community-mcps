"""A window may end exactly on a cut preset's join: the windows' frames, hash
for hash, are the frames of one pass. The filtergraph's own frames are
compared (``-f framemd5``), before any encoder, so a lossy encode's
different decisions at a window edge cannot hide a wrong frame."""

import subprocess

import pytest

from conftest import HAVE_FFMPEG

import composition as comp_mod
from compiler import compile_render
from composition import PRESET_TRANSITIONS
from windows import bare_cut_points, window_pruned

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


def _ff(*args, capture=False):
    from fftools import FFMPEG
    return subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args],
                          check=True, timeout=300, capture_output=capture, text=capture)


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    root = tmp_path_factory.mktemp("joins")
    paths = []
    for n, pattern in enumerate(("testsrc2", "smptebars", "rgbtestsrc")):
        path = root / f"s{n}.mp4"
        _ff("-f", "lavfi", "-i", f"{pattern}=size=320x180:rate=30:duration=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path))
        paths.append(str(path))
    return root, paths


def _media(paths):
    return {p: {"duration": 4.0, "has_video": True, "has_audio": False, "width": 320,
                "height": 180, "fps": 30.0, "pix_fmt": "yuv420p", "color": {}} for p in paths}


def _hashes(comp, media, root, time_range=None):
    """The frames a pass's filtergraph makes, as md5 hashes in order."""
    plan = compile_render(comp, media, mode="final", time_range=time_range, streams="v")
    graph = root / "graph.txt"
    graph.write_text(plan.graph, encoding="utf-8")
    args = []
    for opts, path in plan.inputs:
        args += [*opts, "-i", path]
    out = _ff(*args, "-filter_complex_script", str(graph), "-map", f"[{plan.video_label}]",
              "-f", "framemd5", "-", capture=True).stdout
    return [line.rsplit(",", 1)[1].strip() for line in out.splitlines()
            if line and not line.startswith("#")]


@pytest.mark.parametrize("preset", PRESET_TRANSITIONS)
def test_windows_split_at_a_cut_presets_joins_equal_one_pass(sources, preset):
    root, paths = sources
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    comp["tracks"][0]["clips"] = [
        {"src": paths[n % 3], "in": 0.5 + 0.1 * n, "out": 1.2 + 0.1 * n, "mute": True,
         "transform": {"scale": 1.2}, "vignette": 0.3,
         **({"transition_in": {"type": preset, "duration": 0.3}} if n else {})}
        for n in range(4)]
    media = _media(paths)
    whole = _hashes(comp, media, root)
    cuts = bare_cut_points(comp, media)
    assert len(cuts) == 3
    end = comp_mod.compute_timeline(comp, media)["duration"]
    spans = list(zip([0.0, *cuts], [*cuts, end]))
    joined = []
    for t0, t1 in spans:
        joined += _hashes(window_pruned(comp, media, t0, t1), media, root, time_range=(t0, t1))
    assert len(whole) == 4 * 21
    assert joined == whole


def test_a_defocus_join_renders(sources):
    """One real join: the filters the compiler places are ones ffmpeg runs."""
    root, paths = sources
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["audio_master"] = {"gain_db": 0, "loudnorm": False}
    comp["tracks"][0]["clips"] = [
        {"src": paths[0], "in": 0, "out": 2, "mute": True},
        {"src": paths[1], "in": 0, "out": 2, "mute": True,
         "transition_in": {"type": "defocus", "duration": 0.8}}]
    hashes = _hashes(comp, _media(paths), root)
    # 2 + 2 s less the 0.8 s overlap, at 30 fps; the overlap is frames 36 to 59.
    assert len(hashes) == 96 and len(set(hashes[36:60])) == 24
