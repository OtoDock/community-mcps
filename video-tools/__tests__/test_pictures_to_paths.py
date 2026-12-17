"""render_frames, sample_frames and analyze_video's contact sheet saved to
a path the call names, besides the picture in the answer."""

import asyncio
import subprocess

import pytest

from conftest import HAVE_FFMPEG, same_path

import analysis
import composition as comp_mod
import project
import shared

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    from fftools import FFMPEG
    root = tmp_path_factory.mktemp("pictures")
    path = root / "clip.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=30:duration=3", "-c:v", "libx264", "-preset",
                    "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=120)
    return root, path


def _kind(path) -> str:
    from PIL import Image
    return Image.open(path).format


def test_sample_frames_saves_its_grid(clip, monkeypatch):
    root, path = clip
    monkeypatch.setattr(analysis, "_resolve_path", same_path)
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    out = root / "sheets" / "samples.jpg"
    answer = asyncio.run(analysis.handle_sample_frames(
        {"path": str(path), "timestamps": [0.5, 1.5], "output_path": str(out)}))
    assert answer[0].type == "image" and f"saved: {out}" in answer[1].text
    assert _kind(out) == "JPEG"
    refused = asyncio.run(analysis.handle_sample_frames(
        {"path": str(path), "timestamps": [0.5], "output_path": str(root / "x.gif")}))
    assert refused == "Error: output_path must end in .png or .jpg"


def test_render_frames_saves_its_grid(clip, monkeypatch):
    root, path = clip
    monkeypatch.setattr(project, "_resolve_path", same_path)
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(path), "in": 0, "out": 3}]
    comp_path = root / "p.vproj.json"
    comp_mod.save_composition(str(comp_path), comp)
    out = root / "qc.png"
    answer = asyncio.run(project.handle_render_frames(
        {"path": str(comp_path), "timestamps": [1.0, 2.0], "output_path": str(out)}))
    assert answer[0].type == "image" and f"saved: {out}" in answer[1].text
    assert _kind(out) == "PNG"


def test_analyze_video_puts_its_contact_sheet_where_asked(clip, monkeypatch):
    root, path = clip
    monkeypatch.setattr(analysis, "_resolve_path", same_path)
    monkeypatch.setattr(shared, "_resolve_path", same_path)
    out = root / "sheet.png"
    answer = asyncio.run(analysis.handle_analyze_video({"path": str(path), "output_path": str(out)}))
    text = next(part.text for part in answer if part.type == "text")
    assert f"contact sheet: {out}" in text and _kind(out) == "PNG"
    assert not (root / "clip.shots.png").exists()
