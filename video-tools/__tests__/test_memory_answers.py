"""Video Tools' memory in its answers: the container's limit and use now
(cgroup), and the highest memory a render's ffmpeg children reached
(``VmHWM``, sampled while they run)."""

import asyncio
import json

import pytest

import fftools
import project


@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    """A cgroup v2 folder of the test's own: 4 GiB, 1 GiB held now."""
    folder = tmp_path / "cgroup"
    folder.mkdir()
    (folder / "memory.max").write_text(f"{4 << 30}\n")
    (folder / "memory.current").write_text(f"{1 << 30}\n")
    monkeypatch.setattr(fftools, "CGROUP_DIR", folder)
    return folder


def test_the_memory_now_reads_the_limit_and_the_use(cgroup):
    assert fftools.memory_now() == {"limit_mb": 4096, "used_mb": 1024}
    (cgroup / "memory.max").write_text("max\n")
    assert fftools.memory_now() == {"limit_mb": None, "used_mb": 1024}


def test_cgroup_v1_is_read_too(tmp_path, monkeypatch):
    v1 = tmp_path / "memory"
    v1.mkdir()
    (v1 / "memory.limit_in_bytes").write_text(f"{2 << 30}\n")
    (v1 / "memory.usage_in_bytes").write_text(f"{512 << 20}\n")
    monkeypatch.setattr(fftools, "CGROUP_DIR", tmp_path)
    assert fftools.memory_now() == {"limit_mb": 2048, "used_mb": 512}


def test_a_peak_keeps_the_highest_mark_of_its_children(tmp_path, monkeypatch):
    monkeypatch.setattr(fftools, "PROC_DIR", tmp_path)
    for pid, kb in ((11, 900_000), (12, 2_400_000), (13, 1_200_000)):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "status").write_text(f"Name:\tffmpeg\nVmPeak:\t9 kB\nVmHWM:\t{kb} kB\n")
    peak = fftools.Peak()
    for pid in (11, 12, 13, 99):              # 99 already ended: no file, no change
        peak.sample(pid)
    assert peak.bytes == 2_400_000 * 1024 and peak.mb == 2344


def test_a_running_child_is_sampled_into_the_calls_peak(tmp_path, monkeypatch):
    """A real child (sleep) and the real sampler: its own high-water mark
    lands in the peak of the context that started it."""
    script = tmp_path / "ffmpeg"
    script.write_text("#!/bin/sh\nsleep 0.6\n")
    script.chmod(0o755)
    monkeypatch.setattr(fftools, "FFMPEG", str(script))
    monkeypatch.setenv("VIDEOTOOLS_WRITE_ROOT", str(tmp_path / "mount"))
    monkeypatch.setattr(fftools, "PEAK_SAMPLE_S", 0.05)
    peak = fftools.Peak()

    async def main():
        with fftools.tracking(peak):
            await fftools.run_ffmpeg(["-version"], heavy=False)
    asyncio.run(main())
    assert peak.bytes > 0


def test_a_step_the_limit_ended_says_the_numbers_and_where_to_raise_it(cgroup):
    peak = fftools.Peak()
    peak.bytes = 3_900 << 20
    text = fftools.out_of_memory(peak)
    assert text.startswith(fftools.OUT_OF_MEMORY)
    assert text.endswith("Video Tools may use 4,096 MB, and this render reached about 3,900 MB.")
    assert "Memory limit in Admin" in text and "OTODOCK_VIDEOTOOLS_MEM_LIMIT" in text


def test_a_child_the_kernel_killed_fails_with_the_numbers(cgroup, tmp_path, monkeypatch):
    """A real child ended by SIGKILL, as the container's limit ends one: the
    error is the memory answer with its numbers, not ffmpeg's exit."""
    script = tmp_path / "ffmpeg"
    script.write_text("#!/bin/sh\nkill -9 $$\n")
    script.chmod(0o755)
    monkeypatch.setattr(fftools, "FFMPEG", str(script))
    monkeypatch.setenv("VIDEOTOOLS_WRITE_ROOT", str(tmp_path / "mount"))
    peak = fftools.Peak()
    peak.bytes = 3_900 << 20

    async def main():
        with fftools.tracking(peak):
            await fftools.run_ffmpeg(["-version"], heavy=False)
    with pytest.raises(fftools.FFmpegError) as err:
        asyncio.run(main())
    assert str(err.value) == fftools.out_of_memory(peak)
    assert "this render reached about 3,900 MB" in str(err.value)


def test_the_render_report_and_validate_show_the_memory(cgroup, monkeypatch, tmp_path):
    report = project._render_report({
        "mode": "final", "output": "/agents/a/workspace/o.mp4", "canvas": "320x180", "fps": 30.0,
        "duration": 2.0, "size_mb": 1.0, "warnings": [],
        "memory": {"limit_mb": 4096, "peak_mb": 2310}}, "final")
    assert "memory: this render reached 2,310 MB, Video Tools may use 4,096 MB" in report

    async def block(comp):
        return "ok", [], comp, {}

    async def resolve(path, writing=False):
        return str(tmp_path / "p.vproj.json")
    import composition as comp_mod
    comp_mod.save_composition(str(tmp_path / "p.vproj.json"), comp_mod.new_composition())
    monkeypatch.setattr(project, "_validation_block", block)
    monkeypatch.setattr(project, "_resolve_path", resolve)
    text = asyncio.run(project.handle_validate_composition({"path": "/workspace/p.vproj.json"}))
    assert "memory: 1,024 MB in use now, Video Tools may use 4,096 MB" in text.splitlines()
    data = json.loads(asyncio.run(project.handle_validate_composition(
        {"path": "/workspace/p.vproj.json", "format": "json"})))
    assert data["memory"] == {"limit_mb": 4096, "used_mb": 1024}
