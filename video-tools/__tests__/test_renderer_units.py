"""Unit tests for renderer helpers that don't need a real ffmpeg.

The loudnorm pass-1 parse is exercised with a monkeypatched ``run_ffmpeg``:
a silent mix measures ``input_i = -inf``, which pass 2 rejects outright
("Value -inf for parameter 'measured_I' out of range" — ffmpeg exit 222,
killing the whole render), so
``_measure_loudnorm`` must return ``None`` (= skip normalization) instead of
interpolating -inf into the filter string.
"""

import asyncio
from pathlib import Path

import composition as comp_mod
import fftools
import renderer


def _silent_comp():
    comp = comp_mod.new_composition({"width": 320, "height": 180})
    comp["tracks"][0]["clips"] = [{"fill": "#204060", "duration": 1.0}]
    return comp


_CFG = {"i": -14.0, "tp": -1.5, "lra": 11.0}


def _measure_with_stderr(monkeypatch, tmp_path, stderr: str, cfg=None):
    async def fake_run(args, timeout=0, heavy=True, claim=None):
        return 0, stderr

    monkeypatch.setattr(renderer, "run_ffmpeg", fake_run)
    return asyncio.run(renderer._measure_loudnorm(
        _silent_comp(), {}, dict(cfg or _CFG), Path(tmp_path)))


# +6 dB of gain lands the −9 dBTP peak at −3: ffmpeg stays linear.
_NORMAL = (
    'progress {"frame": 1}\n{\n"input_i" : "-20.00",\n'
    '"input_tp" : "-9.00",\n"input_lra" : "6.20",\n'
    '"input_thresh" : "-30.50",\n"target_offset" : "0.40"\n}\n'
)
_WIDE = (
    '{\n"input_i" : "-14.77",\n"input_tp" : "-1.45",\n"input_lra" : "6.30",\n'
    '"input_thresh" : "-25.00",\n"target_offset" : "0.60"\n}\n'
)


def test_silent_measurement_returns_none(monkeypatch, tmp_path):
    stderr = (
        '[Parsed_loudnorm] {\n"input_i" : "-inf",\n"input_tp" : "-inf",\n'
        '"input_lra" : "0.00",\n"input_thresh" : "-70.00",\n'
        '"target_offset" : "0.00"\n}\n'
    )
    assert _measure_with_stderr(monkeypatch, tmp_path, stderr) == (None, None)


def test_near_silent_measurement_returns_none(monkeypatch, tmp_path):
    # Below the -70 LUFS floor: "normalizing" would amplify the noise floor
    # by ~+56 dB — treat as silent.
    stderr = (
        '{\n"input_i" : "-84.30",\n"input_tp" : "-60.00",\n'
        '"input_lra" : "0.00",\n"input_thresh" : "-94.30",\n'
        '"target_offset" : "0.00"\n}\n'
    )
    assert _measure_with_stderr(monkeypatch, tmp_path, stderr) == (None, None)


def test_normal_measurement_returns_linear_two_pass(monkeypatch, tmp_path):
    flt, report = _measure_with_stderr(monkeypatch, tmp_path, _NORMAL)
    assert flt is not None
    assert "measured_I=-20:" in flt
    assert "linear=true" in flt and flt.endswith(",aresample=48000")
    assert report["normalization_type"] == "linear"


def test_auto_mode_predicts_and_warns_on_dynamic_fallback(monkeypatch, tmp_path):
    flt, report = _measure_with_stderr(monkeypatch, tmp_path, _WIDE)
    assert "linear=true" in flt          # ffmpeg decides — and will go dynamic
    assert report["normalization_type"] == "dynamic"
    issues = []
    graph = renderer._apply_loudnorm("[a]__LOUDNORM__[out]", flt, report, issues)
    assert graph == f"[a]{flt}[out]"
    assert len(issues) == 1 and "DYNAMIC" in issues[0]["message"]
    assert 'mode to "linear"' in issues[0]["message"]


def test_linear_mode_never_enters_loudnorm(monkeypatch, tmp_path):
    flt, report = _measure_with_stderr(monkeypatch, tmp_path, _WIDE,
                                       cfg=dict(_CFG, mode="linear"))
    assert flt.startswith("volume=0.77dB,aresample=192000,alimiter=")
    assert "loudnorm" not in flt
    assert report["normalization_type"] == "linear"
    issues = []
    renderer._apply_loudnorm("__LOUDNORM__", flt, report, issues)
    assert issues == []


def test_silent_mix_substitutes_anull_with_a_warning():
    issues = []
    graph = renderer._apply_loudnorm("[a]__LOUDNORM__[out]", None, None, issues)
    assert graph == "[a]anull[out]"
    assert issues[0]["message"].startswith("mix is silent")


def test_unparseable_measurement_falls_back_to_single_pass(monkeypatch, tmp_path):
    flt, report = _measure_with_stderr(monkeypatch, tmp_path, "no json here")
    assert flt == "loudnorm=I=-14.0:TP=-1.5:LRA=11.0,aresample=48000"
    assert report is None


def test_render_budget_env_override(monkeypatch):
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", "2000")
    assert fftools.render_budget_bytes() == 2000 * 1e6
    monkeypatch.setattr(fftools, "_cgroup_memory_limit_bytes", lambda: None)
    monkeypatch.setenv("VIDEO_TOOLS_RENDER_BUDGET_MB", "not-a-number")
    assert fftools.render_budget_bytes() >= 1.5e9
    monkeypatch.delenv("VIDEO_TOOLS_RENDER_BUDGET_MB")
    assert fftools.render_budget_bytes() >= 1.5e9


def test_render_budget_is_the_limit_less_the_server_and_the_room_for_unclaimed_work(monkeypatch):
    monkeypatch.delenv("VIDEO_TOOLS_RENDER_BUDGET_MB", raising=False)
    monkeypatch.setattr(fftools, "_cgroup_memory_limit_bytes", lambda: 4e9)
    assert fftools.render_budget_bytes() == 4e9 - fftools.SERVER_BYTES - fftools.UNCLAIMED_BYTES
    monkeypatch.setattr(fftools, "_cgroup_memory_limit_bytes", lambda: 1e9)
    assert fftools.render_budget_bytes() == fftools.MIN_BUDGET_BYTES


def test_video_encode_args_strip_audio():
    args = ["-c:v", "libx264", "-preset", "slow", "-crf", "18",
            "-profile:v", "high", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart"]
    assert renderer._video_encode_args(args) == [
        "-c:v", "libx264", "-preset", "slow", "-crf", "18",
        "-profile:v", "high", "-movflags", "+faststart"]


def test_the_manifest_lets_a_call_run_as_long_as_a_final_render():
    """An engine ends a tool call at its own limit (Codex's is 60 s with none
    declared): the manifest declares the platform's bound of an hour, which
    a preview fits in. A final that waits goes on as a platform job, whose
    ceiling is two hours (``BACKGROUND_WORK_CEILING_S``'s default), so its
    encode may take that long; a call that stays in its call is closed at
    the hour, and its encode stops with it."""
    import json
    manifest = json.loads((Path(__file__).parent.parent / "manifest.json").read_text())
    limit = manifest["server"].get("tool_timeout_sec")
    assert limit == 3600 and "render_composition" in manifest["server"]["jobs"]
    assert renderer.PREVIEW_TIMEOUT_S <= limit < renderer.FINAL_TIMEOUT_S == 7200


def test_a_background_render_ends_before_the_platform_stops_keeping_the_tool_awake():
    """The platform keeps a tool that says it is busy awake for at most the
    manifest's tool_timeout_sec (more is dropped, so 3600 is the most): a
    background render's own ceiling is no longer."""
    import json

    import jobs
    manifest = json.loads((Path(__file__).parent.parent / "manifest.json").read_text())
    assert jobs.JOB_MAX_S <= manifest["server"]["tool_timeout_sec"] <= 3600


def test_a_lone_render_plans_against_the_whole_budget(monkeypatch):
    monkeypatch.delenv("VIDEO_TOOLS_RENDER_BUDGET_MB", raising=False)
    monkeypatch.setattr(fftools, "MAX_RENDERS", 2)
    monkeypatch.setattr(fftools, "_cgroup_memory_limit_bytes", lambda: 4 * 1024 ** 3)
    assert round(fftools.render_budget_bytes() / 1e6) == 3399


# ---------------------------------------------------------------------------
# A clip's own correction: which clips, measured on what, staged where
# ---------------------------------------------------------------------------

_CMEDIA = {"a.mp4": {"duration": 10.0, "has_video": True, "has_audio": False, "height": 1080, "color": {}},
           "b.mp4": {"duration": 8.0, "has_video": True, "has_audio": False, "height": 1080,
                     "color": {"color_transfer": "arib-std-b67"}},
           "photo.jpg": {"duration": 0.04, "has_video": True, "height": 1080, "pix_fmt": "yuvj420p",
                         "codec": "mjpeg", "color": {}},
           "logo.png": {"duration": 0.04, "has_video": True, "height": 200, "pix_fmt": "rgba",
                        "codec": "png", "color": {}}}


def _corrected_comp(project_correct=True):
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    if project_correct:
        comp["project"]["color"] = {"correct": True}
    comp["tracks"][0]["clips"] = [
        {"src": "a.mp4", "in": 1.0, "out": 9.0},
        {"src": "b.mp4", "in": 0.0, "color": {"convert": "hlg->rec709"}},
        {"src": "a.mp4", "in": 0.0, "out": 2.0, "color": {"correct": False}},
        {"image": "photo.jpg", "duration": 1.0},
        {"image": "logo.png", "duration": 1.0},
        {"fill": "#000000", "duration": 1.0},
    ]
    comp["tracks"].append({"kind": "overlay", "clips": [
        {"src": "a.mp4", "in": 0, "out": 2, "start": 0},
        {"src": "a.mp4", "in": 0, "out": 2, "start": 3, "color": {"correct": 0.5}}]})
    return comp


def _keys(comp):
    return [(c.get("_correct") or {}).get("key") for t in comp["tracks"] for c in t["clips"]]


def test_the_project_switch_reaches_footage_and_photos_and_an_overlay_only_by_asking():
    """The project's switch reaches the base track's video clips and its
    photo, never a logo with alpha or a fill; an overlay is corrected only
    by its own key; a clip's own false wins. Clips of one source corrected
    alike share one group."""
    comp = _corrected_comp()
    renderer._mark_correction(comp, _CMEDIA)
    base, over = comp["tracks"][0]["clips"], comp["tracks"][1]["clips"]
    assert [bool(c.get("_correct")) for c in base] == [True, True, False, True, False, False]
    assert [bool(c.get("_correct")) for c in over] == [False, True]
    groups = comp["_correct"]["groups"]
    assert groups[base[0]["_correct"]["key"]]["spans"] == [[1.0, 9.0]]
    assert groups[base[3]["_correct"]["key"]]["still"] is True
    assert groups[over[1]["_correct"]["key"]]["amount"] == 0.5
    off = _corrected_comp(project_correct=False)
    renderer._mark_correction(off, _CMEDIA)
    assert _keys(off).count(None) == len(_keys(off)) - 1          # the overlay that asks


def test_cuts_of_one_take_are_measured_once_over_all_their_stretches():
    """Ten cuts of one take corrected alike: one group, every stretch in it,
    one measure."""
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["project"]["color"] = {"correct": True}
    comp["tracks"][0]["clips"] = [{"src": "a.mp4", "in": i * 0.9, "out": i * 0.9 + 0.5} for i in range(10)]
    renderer._mark_correction(comp, _CMEDIA)
    assert len(set(_keys(comp))) == 1 and len(comp["_correct"]["groups"]) == 1
    assert len(next(iter(comp["_correct"]["groups"].values()))["spans"]) == 10


def test_every_piece_of_a_split_clip_keeps_its_groups_measure(monkeypatch, tmp_path):
    """A speed ramp's segments and a range's trimmed piece keep the clip's
    group, so they read the one measure of the full render."""
    import colormatch
    import speedramp
    from windows import window_pruned

    asked = []

    async def lut(path, times, *, head="", pre=(), amount=1.0, keys=False):
        asked.append(times)
        return _cube(tmp_path)

    async def no_keys(path, spans):
        return []
    monkeypatch.setattr(colormatch, "correction_lut", lut)
    monkeypatch.setattr(colormatch, "key_times", no_keys)
    comp = _corrected_comp()
    comp["tracks"][0]["clips"][0]["speed_ramp"] = {"from": 1.0, "to": 0.5}
    renderer._mark_correction(comp, _CMEDIA)
    expanded = speedramp.expand_composition(comp, _CMEDIA)
    pieces = {c["_correct"]["key"] for c in expanded["tracks"][0]["clips"] if c.get("src") == "a.mp4"
              and c.get("_correct")}
    assert pieces == {comp["tracks"][0]["clips"][0]["_correct"]["key"]}
    plain = _corrected_comp()
    plain["tracks"].pop()
    renderer._mark_correction(plain, _CMEDIA)
    asyncio.run(renderer._prepare_correction(window_pruned(plain, _CMEDIA, 5.0, 6.0), _CMEDIA, tmp_path))
    assert colormatch.correction_times_over([[1.0, 9.0]]) in asked


def _cube(folder):
    import color
    path = folder / "cache-cube.cube"
    if not path.exists():
        path.write_text(color.bake_cube({"gains": (1.02, 1.0, 0.98)}, size=5))
    return str(path)


def test_the_correction_is_staged_and_read_as_the_chain_shows_it(monkeypatch, tmp_path):
    """Each group is measured once, through the head tag and the HDR
    conversion, on key frames when three or more fall inside its stretches
    (else exact seeks), a still on its one frame; its cube is copied into
    the render's own folder, so the cache's prune never takes it."""
    import colormatch

    asked = []

    async def lut(path, times, *, head="", pre=(), amount=1.0, keys=False):
        asked.append((path, times, head, list(pre), amount, keys))
        return None if path == "b.mp4" else _cube(tmp_path)

    async def key_frames(path, spans):
        return [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0] if path == "a.mp4" else [0.0]
    monkeypatch.setattr(colormatch, "correction_lut", lut)
    monkeypatch.setattr(colormatch, "key_times", key_frames)
    comp = _corrected_comp()
    renderer._mark_correction(comp, _CMEDIA)
    render = tmp_path / "render"
    render.mkdir()
    asyncio.run(renderer._prepare_correction(comp, _CMEDIA, render))
    base, over = comp["tracks"][0]["clips"], comp["tracks"][1]["clips"]
    assert base[0]["_correct"]["cube"].startswith(str(render)) and base[1]["_correct"]["cube"] is None
    by_path = {a[0]: a for a in asked if a[4] == 1.0}
    assert by_path["a.mp4"][1] == [1.0, 3.0, 5.0, 6.0, 8.0] and by_path["a.mp4"][5] is True
    assert by_path["b.mp4"][5] is False and by_path["b.mp4"][3] == list(
        renderer.color_mod.CONVERT_PRESETS["hlg->rec709"]["filters"])
    assert by_path["photo.jpg"][1] == [0.0]
    untagged = renderer.color_mod.tag_filter(renderer.color_mod.head_tags(None, {}, 1080))
    assert by_path["a.mp4"][2] == untagged and len(asked) == 4      # a, b, the photo, the half overlay
    (tmp_path / "cache-cube.cube").unlink()
    assert Path(base[0]["_correct"]["cube"]).exists() and Path(over[1]["_correct"]["cube"]).exists()
    asyncio.run(renderer._prepare_correction(comp, _CMEDIA, render))
    assert len(asked) == 4, "a group measured once is not measured again"


def test_a_match_reads_its_reference_as_the_timeline_shows_it(monkeypatch, tmp_path):
    """The reference through the correction of the clip that shows that
    second of it; none when that clip is not corrected; the project's
    choice when no clip shows it. The target through its own."""
    import colormatch

    matched = []

    async def lut(path, times, *, head="", pre=(), amount=1.0, keys=False):
        return _cube(tmp_path) if path == "a.mp4" else str(_other(tmp_path))

    async def no_keys(path, spans):
        return []

    async def match(src, tt, ref, rt, strength=1.0, **kw):
        matched.append((ref, rt, kw.get("target_pre"), kw.get("ref_pre")))
        return _cube(tmp_path)
    monkeypatch.setattr(colormatch, "correction_lut", lut)
    monkeypatch.setattr(colormatch, "key_times", no_keys)
    monkeypatch.setattr(colormatch, "match_lut", match)
    media = {**_CMEDIA, "c.mp4": {"duration": 8.0, "has_video": True, "height": 1080, "color": {}}}
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["project"]["color"] = {"correct": True}
    comp["tracks"][0]["clips"] = [
        {"src": "a.mp4", "in": 1.0, "out": 9.0},                                    # shows a@3, corrected
        {"src": "b.mp4", "in": 0.0, "out": 4.0, "color": {"correct": False}},       # shows b@2, not
        {"src": "c.mp4", "in": 0, "out": 2, "color": {"match": {"ref": "a.mp4@3.0"}}},
        {"src": "c.mp4", "in": 2, "out": 4, "color": {"match": {"ref": "b.mp4@2.0"}}},
        {"src": "c.mp4", "in": 4, "out": 6, "color": {"match": {"ref": "a.mp4@9.5"}}}]   # no clip shows it
    renderer._mark_correction(comp, media)
    render = tmp_path / "render"
    render.mkdir()
    asyncio.run(renderer._prepare_correction(comp, media, render))
    asyncio.run(renderer._prepare_match(comp, media, render))
    on_a, on_b, off_timeline = matched
    clip_a = comp["tracks"][0]["clips"][0]["_correct"]["cube"]
    assert on_a[3] == [f"lut3d=file='{clip_a}'"] and on_a[2] and on_a[2][0].startswith("lut3d=")
    assert on_b[3] == []
    assert off_timeline[3] and off_timeline[3][0].startswith(f"lut3d=file='{render}")
    assert all(Path(c["_match"]["cube"]).parent == render for c in comp["tracks"][0]["clips"][2:])
    comp["project"]["color"] = {}
    for c in comp["tracks"][0]["clips"]:
        c.pop("_correct", None)
        c.pop("_match", None)
    matched.clear()
    renderer._mark_correction(comp, media)
    asyncio.run(renderer._prepare_correction(comp, media, render))
    asyncio.run(renderer._prepare_match(comp, media, render))
    assert matched[2][3] == []                                       # the project corrects nothing


def _other(folder):
    import color
    path = folder / "other-cube.cube"
    if not path.exists():
        path.write_text(color.bake_cube({"gains": (0.98, 1.0, 1.02)}, size=5))
    return path


def test_the_correction_is_a_step_of_its_own_in_the_expected_time():
    comp = _corrected_comp()
    renderer._mark_correction(comp, _CMEDIA)
    steps = renderer.expected_steps(comp, _CMEDIA, mode="preview", span=(0.0, 11.0), total=11.0,
                                    canvas=(320, 180), windows=1)
    # Three video groups to measure (a, b and the half overlay; a's two
    # whole-amount clips are one, a still's one frame costs next to
    # nothing), a source with no size known at least one MP.
    assert steps["colour correction"] == renderer.CORRECT_S_PER_MP * 3
    assert list(steps).index("colour correction") < list(steps).index("video")


def test_a_clip_the_tool_made_says_so_and_is_never_corrected_by_default(monkeypatch):
    """Motion graphics and 3D renders, the depth and id passes too, carry
    the made comment in their files; the probe reads it (an MP4's or a
    WebM's tags); such a clip takes no correction from the project, only by
    its own key."""
    import motion
    from motion_engine import scene_render

    asked = []

    async def run(args, **kw):
        asked.append(args)
    monkeypatch.setattr(motion, "run_ffmpeg", run)
    monkeypatch.setattr(scene_render, "run_ffmpeg", run)
    for fmt in ("mp4", "webm"):
        asyncio.run(motion._encode(Path("/nowhere"), 30, fmt, False, "#000000", 64, 64, f"/o.{fmt}", 10))

    class Built:
        scene = {"size": [64, 64]}
        fps = 30
    for pass_name in ("depth", "id"):
        asyncio.run(scene_render._encode(Path("/nowhere"), Built, pass_name, f"/{pass_name}.mp4", 10))
    assert len(asked) == 4 and all(renderer.color_mod.MADE_COMMENT in " ".join(a) for a in asked)
    assert renderer.color_mod.made_by_tool({"COMMENT": renderer.color_mod.MADE_COMMENT})
    assert not renderer.color_mod.made_by_tool({"comment": "phone"}) and not renderer.color_mod.made_by_tool(None)
    media = {**_CMEDIA, "made.mp4": {"duration": 4.0, "has_video": True, "height": 1080, "color": {}, "made": True}}
    comp = comp_mod.new_composition({"width": 320, "height": 180, "fps": 30})
    comp["project"]["color"] = {"correct": True}
    comp["tracks"][0]["clips"] = [{"src": "made.mp4", "in": 0, "out": 2},
                                  {"src": "made.mp4", "in": 0, "out": 2, "color": {"footage": True}},
                                  {"src": "made.mp4", "in": 0, "out": 2, "color": {"correct": True}}]
    renderer._mark_correction(comp, media)
    assert [bool(c.get("_correct")) for c in comp["tracks"][0]["clips"]] == [False, True, True]


def test_a_project_amount_reaches_its_clips():
    comp = _corrected_comp()
    comp["project"]["color"] = {"correct": 0.5}
    renderer._mark_correction(comp, _CMEDIA)
    groups = comp["_correct"]["groups"]
    assert groups[comp["tracks"][0]["clips"][0]["_correct"]["key"]]["amount"] == 0.5


def test_the_probe_marks_a_gif_and_a_tagged_clip_as_made(monkeypatch):
    """An animated GIF or WebP and a clip carrying the made comment are
    graphics; a phone clip and a still WebP are read for what they are (the
    alpha decides a still in color.is_footage). ffmpeg 7 probes an animated
    WebP with no pixel format."""
    files = {"a.gif": ({}, {"codec_name": "gif", "pix_fmt": "bgra"}),
             "m.mp4": ({"comment": renderer.color_mod.MADE_COMMENT}, {"codec_name": "h264", "pix_fmt": "yuv420p"}),
             "p.mov": ({"comment": "iPhone"}, {"codec_name": "hevc", "pix_fmt": "yuv420p"}),
             "l.webp": ({}, {"codec_name": "webp", "pix_fmt": "yuva420p"}),
             "a.webp": ({}, {"codec_name": "webp", "pix_fmt": "unknown"}),
             "s.webp": ({}, {"codec_name": "webp", "pix_fmt": "yuv420p"})}

    async def probe(path):
        tags, vs = files[path]
        return {"format": {"tags": tags, "duration": "2"},
                "streams": [{"codec_type": "video", "width": 64, "height": 64, "r_frame_rate": "30/1", **vs}]}
    monkeypatch.setattr(renderer, "probe", probe)
    info = asyncio.run(renderer.probe_media_paths(list(files)))
    assert {k: v["made"] for k, v in info.items()} == {"a.gif": True, "m.mp4": True, "p.mov": False,
                                                       "l.webp": False, "a.webp": True, "s.webp": False}
    assert not renderer.color_mod.is_footage({"image": "l.webp"}, info)
    assert not renderer.color_mod.is_footage({"image": "a.webp"}, info)
    assert renderer.color_mod.is_footage({"image": "s.webp"}, info)
