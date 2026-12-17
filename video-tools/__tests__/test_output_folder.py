"""A render into a folder that does not exist yet: its fast half makes the
folder, so the render never fails at its last step."""

import asyncio
import subprocess

import pytest

from conftest import HAVE_FFMPEG, same_path

import composition as comp_mod
import renderer

pytestmark = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not available")


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    from fftools import FFMPEG
    root = tmp_path_factory.mktemp("outfolder")
    src = root / "src.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=30:duration=3", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=3", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)],
                   check=True, timeout=120)
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["tracks"][0]["clips"] = [{"src": str(src), "in": 0, "out": 1.5},
                                  {"src": str(src), "in": 1.5, "out": 3}]
    path = root / "p.vproj.json"
    comp_mod.save_composition(str(path), comp)
    return root, path


@pytest.mark.parametrize("budget_mb", ["100000", "1"], ids=["one-pass", "windows"])
def test_a_final_render_into_a_missing_folder_lands(project, monkeypatch, budget_mb):
    root, path = project
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", budget_mb)
    out = root / f"out-{budget_mb}" / "deep" / "final.mp4"
    plan = asyncio.run(renderer.plan_render(str(path), same_path, mode="final",
                                            output_path=str(out)))
    # The fast half made the folder: the heavy half only writes into it.
    assert out.parent.is_dir() and not out.exists()
    result = asyncio.run(renderer.run_render(plan))
    assert out.is_file() and result["output"] == str(out)


def test_an_output_whose_folder_is_a_file_fails_before_the_work(project):
    root, path = project
    (root / "taken").write_text("a file, not a folder")
    with pytest.raises(PermissionError, match="Cannot write .*taken/final.mp4"):
        asyncio.run(renderer.plan_render(str(path), same_path, mode="final",
                                         output_path=str(root / "taken" / "final.mp4")))
