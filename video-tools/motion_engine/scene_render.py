"""render_scene and validate_scene: a 3D scene to clips, camera data, a
.glb, and a contact sheet.

A call reads and checks the scene, resolves every file it names (each model
file of the session, the archive's assets, every output), then measures
the scene once in the browser (``kit/vt-scene.js``, "measure"), computes
every frame (``scene.Built``) and renders one pass at a time. Each pass is
one capture through the motion renderer: a page that draws with WebGL, its
browser's memory claimed while it captures and given back before its
encode, so the call never holds two claims. The pose pass and the
top-down camera path are drawn here from the same numbers.
"""

import asyncio
import base64
import json
import math
import posixpath
import re
import shutil
import tempfile
import time
import urllib.parse
from pathlib import Path

import motion
import shared
from fftools import FFmpegError, FFmpegTimeout, media_duration, probe, run_ffmpeg
from motion_engine import page as page_mod
from motion_engine import scene as scene_mod
from motion_engine import scene_checks
from motion_engine import materials as mat_mod
from motion_engine import models as models_mod
from motion_engine import templates as templates_mod
from shared import (
    LANDED_GONE,
    _notify_file_written,
    _push_image_preview,
    _resolve_path,
    _to_agents_relative,
    in_thread_until_cancelled,
    landed_size_mb,
    place_file,
    safe_kind,
    safe_read_bytes,
    safe_write_bytes,
)
from safe_fs import FileTooLarge

RUNTIME = page_mod.KIT_DIR / "vt-scene.js"
SCENE_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_PASSES = {"reference": ["clay"], "showcase": ["beauty"]}
# The measure, an export and a sheet's stills are a page load: each ends
# within this.
_PROBE_MAX_S = 300.0
# A contact sheet's tiles: this wide, six stills of the clip.
SHEET_TILE = 640
SHEET_STILLS = 6
GLB_MAX_BYTES = 200 * 1024 * 1024
_CSS = "html,body{margin:0;overflow:hidden;background:#000}canvas{display:block}"
NO_SCENE = "Error: pass exactly one of scene (the scene as JSON) or scene_path (a .json file of it)"
NOTHING_WRITTEN = " Nothing was written."
OUT_OF_TIME = ("Error: the call's time ran out before every output was made, so nothing was written. Render fewer "
               "passes, or a shorter or smaller scene.")
_LABEL_SCRIPTS = ("vt-motion.js", "templates/step-label.js", "templates/callout.js")


def document(payload: dict) -> bytes:
    """The page of one pass: the scene's numbers as data, and the runtime as
    the page's one module. No ``<`` of the scene's own words reaches the
    page's markup: a label's text cannot end or comment out the script.
    A page with labels gets the brand's fonts and label style
    (``templates.brand_head``) and the callout template's scripts, which
    draw its labels."""
    data = json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")
    runtime = RUNTIME.read_text(encoding="utf-8")
    labels = ""
    if payload.get("labels"):
        w, h = payload["size"]
        brand = payload.get("brand") or templates_mod.parse_brand(None)
        labels = (templates_mod.brand_head(brand, width=w, height=h)
                  + "".join(f'<script src="{page_mod.KIT_PREFIX}{name}"></script>' for name in _LABEL_SCRIPTS))
    html = ('<!doctype html><html><head><meta charset="utf-8"><meta name="vt-needs" content="webgl">'
            f"{labels}<style>{_CSS}</style></head><body>"
            f'<script type="application/json" id="vt-scene">{data}</script>'
            f'<script type="module">\n{runtime}\n'
            "boot(JSON.parse(document.getElementById('vt-scene').textContent));\n</script></body></html>")
    return html.encode("utf-8")


def page_doc(payload: dict, places: dict | None = None) -> motion.PageDoc:
    """The page of a pass. A model file is asked for by the session's own
    path of it, relative to the session's folder (``""``) when it is
    relative, as the scene named it. ``places`` is the call's book of the
    names its pages resolved, shared by every page of the call, so a later
    pass asks the platform nothing."""
    doc = motion._page_doc(document(payload), "")
    if places is not None:
        doc.places = places
    return doc


async def load_scene(args: dict) -> tuple[dict, str | None, str | None]:
    """The scene the call names, the folder of its file (a model's relative
    path is beside it) and the file's own place."""
    scene, path = args.get("scene"), args.get("scene_path")
    if (scene is None) == (path is None):
        raise ValueError(NO_SCENE[len("Error: "):])
    if path is None:
        if isinstance(scene, str):
            try:
                scene = json.loads(scene)
            except ValueError as exc:
                raise ValueError(f"the scene is not JSON: {exc}") from None
        return scene, None, None
    container = await _resolve_path(path)
    if (await asyncio.to_thread(safe_kind, container)).kind != "file":
        raise ValueError(f"no scene file at {path}")
    try:
        raw = await asyncio.to_thread(safe_read_bytes, container, SCENE_MAX_BYTES)
    except FileTooLarge:
        raise ValueError(f"{path} is past {SCENE_MAX_BYTES // (1024 * 1024)} MB, the most a scene file "
                         "holds") from None
    try:
        return json.loads(raw.decode("utf-8")), posixpath.dirname(path), container
    except ValueError as exc:
        raise ValueError(f"{path} is not JSON: {exc}") from None


def _model_url(path: str) -> str:
    if path.startswith("/"):
        return motion._origin_url(path)
    return motion.ORIGIN + motion._PAGE_PREFIX + urllib.parse.quote(path)


async def sources(scene: dict, scene_dir: str | None) -> tuple[str | None, set[str]]:
    """Every file the scene shows, resolved now: each model file looked at
    and counted, the page given the path the scene named it by; each asset
    and the HDRI given the route's address of it in the archive.
    ``(the HDRI's address, every input's place)``. The page asks the
    platform for nothing once it runs.

    The archive's files are the kit's to the route, held to its ceiling
    (``motion._KIT_MAX_BYTES``), which the whole archive and the kit fit
    in together: a scene counts none of them."""
    faults: list[str] = []
    files: dict[str, dict] = {}
    pages: dict[str, str] = {}
    # What the page draws: every object, a file or a prop shown twice twice.
    drawn = 0
    for obj in scene["objects"]:
        if obj["kind"] != "model":
            drawn += models_mod.DRAWN_TRIANGLES[obj["kind"]]
            continue
        try:
            if "src" in obj:
                found = await models_mod.resolve_file(obj["src"], scene_dir, obj["where"])
                files[found["container"]] = found
                obj["url"] = _model_url(found["path"])
                pages[_page_name(obj["url"])] = found["container"]
                obj["format"] = found["format"]
                drawn += found["triangles"]
            else:
                obj["url"], tris = models_mod.model_asset(obj["asset"], obj["where"])
                drawn += tris
        except ValueError as exc:
            faults.append(str(exc))
    total = sum(f["bytes"] for f in files.values())
    if len(files) > models_mod.MODELS_MAX:
        faults.append(f"the scene names {len(files)} model files, and a scene shows {models_mod.MODELS_MAX} at most")
    if total > models_mod.MODELS_MAX_BYTES:
        faults.append(f"the scene's model files are {total / 1e6:.0f} MB, and a scene shows "
                      f"{models_mod.MODELS_MAX_BYTES // (1024 * 1024)} MB at most")
    pixels = sum(f["pixels"] for f in files.values())
    if pixels > models_mod.PICTURE_PIXELS_MAX:
        faults.append(f"the scene's model files hold pictures of {pixels / 1e6:.0f} megapixels, and a scene shows "
                      f"{models_mod.PICTURE_PIXELS_MAX // 1_000_000} at most: make their pictures smaller")
    if drawn > models_mod.TRIANGLES_MAX:
        faults.append(f"the scene draws {drawn:,} triangles, each object counted (a file or a prop shown twice "
                      f"counts twice), and a scene draws {models_mod.TRIANGLES_MAX:,} at most on the tool's CPU: "
                      "show fewer objects, or decimate the model files")
    hdri = None
    if scene["light"].get("env") == "hdri":
        try:
            hdri = models_mod.hdri(scene["hdri"], "hdri")
        except ValueError as exc:
            faults.append(str(exc))
    if faults:
        raise scene_mod.SceneError(faults)
    scene["_pages"] = pages
    return hdri, set(files)


def _page_name(url: str) -> str:
    """The name a page's request of ``url`` is resolved by (``motion``'s
    route): its path, unquoted."""
    return urllib.parse.unquote(urllib.parse.urlsplit(url).path)


def _measure_payload(scene: dict, hdri: str | None) -> dict:
    objects = []
    for obj in scene["objects"]:
        entry = {k: obj[k] for k in ("id", "kind", "parent", "size", "radius", "format", "units", "up", "fit",
                                     "place", "url", "clay", "src", "asset") if k in obj}
        if obj["kind"] == "group":
            entry.pop("fit", None)
        if obj["kind"] == "mannequin":
            entry["height"] = obj["height"]
            entry["skeleton"] = models_mod.skeleton(obj["height"])
            entry["head_radius"] = models_mod.HEAD_RADIUS * obj["height"]
        entry["idc"] = "#000000"
        objects.append(entry)
    light = dict(scene["light"])
    light["shadow_box"] = {"centre": [0, 0, 0], "radius": 1.0}
    # Where each object is solid, for the check that finds a person inside
    # one: only a scene with a person asks for it.
    solids = any(obj["kind"] == "mannequin" for obj in scene["objects"])
    return {"mode": "measure", "pass": "clay", "size": scene["size"], "fps": scene["fps"], "frames": 1,
            "style": scene["style"], "world": scene["world"], "light": light, "hdri": None,
            "materials": [], "objects": objects, "camera": [], "labels": [], "solids": solids}


def payload(built: scene_mod.Built, pass_name: str, hdri: str | None, mode: str = "capture") -> dict:
    """The page of one pass. The clay pass is the reference look whatever
    the style: its light and its world."""
    out = built.payload(pass_name)
    out["mode"] = mode
    out["hdri"] = hdri if pass_name == "beauty" else None
    out["brand"] = built.scene.get("brand") if out["labels"] else None
    for entry in out["objects"]:
        obj = built.by_id[entry["id"]]
        for key in ("src", "asset", "url"):
            if key in obj:
                entry[key] = obj[key]
        if obj["kind"] == "mannequin":
            entry["head_radius"] = models_mod.HEAD_RADIUS * obj["height"]
    if pass_name == "clay":
        light = dict(mat_mod.light("clay", "light"))
        light["shadow_box"] = out["light"]["shadow_box"]
        out["light"] = light
        out["world"] = mat_mod.WORLDS["reference"] if built.scene["style"] == "showcase" else out["world"]
    return out


async def _with_page(doc: motion.PageDoc, width: int, height: int, deadline: float, work):
    """``work(page)`` on a page of the scene loaded as a still is
    (``motion._load_page``): what the call asks of a scene with no capture.
    Around the load is what it leaves to its caller: the browser's memory
    claimed at the gate like a capture's, and given back before the call
    goes on, and the route's and the page's notes joined to
    ``doc.refused``."""
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    claim = motion.capture_claim_bytes(width, height, webgl=True)
    limit = max(1.0, deadline - time.monotonic())
    async with motion._capture_turn(deadline, claim=claim), async_playwright() as p:
        try:
            browser = await motion._launch_for(p, doc)
        except Exception as exc:
            raise RuntimeError(f"Chromium is not available: {exc}")
        try:
            async with asyncio.timeout(max(1.0, deadline - time.monotonic())):
                context = await motion._page_context(browser, doc, viewport={"width": width, "height": height},
                                                     device_scale_factor=1)
                page, _ = await motion._load_page(context, doc, {"width": width, "height": height, "fps": 0,
                                                                 "duration": 0, "frames": 1}, still=True)
                result = await work(page)
                doc.refused += await page_mod.notes(page, motion.PAGE_URL, 0.0)
                return result
        except TimeoutError:
            raise RuntimeError(f"the scene was not loaded within {limit:.0f} seconds. Make it lighter, or run "
                               "the call again.") from None
        except PlaywrightError as exc:
            raise RuntimeError(f"the scene's page failed: {page_mod._page_error(exc)}") from None
        finally:
            await browser.close()


async def measure(scene: dict, hdri: str | None, deadline: float,
                  places: dict | None = None) -> tuple[dict, list[str]]:
    """The page's measures of the scene, and what its route refused."""
    doc = page_doc(_measure_payload(scene, hdri), places)
    w, h = scene["size"]
    found = await _with_page(doc, min(w, 640), min(h, 640), deadline,
                             lambda page: page.evaluate("() => window.vtScene.measure()"))
    return found, doc.refused


async def prepare(args: dict) -> tuple[dict, str | None, set[str]]:
    """The scene the call names, checked, with every file it shows
    resolved: ``(scene, the HDRI's address, every input's place)``. No
    browser has started. A fault of the scene is a SceneError.

    A scene with labels takes the brand a template call takes
    (``templates.load_brand``): the call's brand file, or the workspace's
    ``brand.json``, or the house brand. ``scene["brand_said"]`` is the
    answer's line on it, and a brand file that cannot be read is the call's
    error."""
    raw, scene_dir, scene_file = await load_scene(args)
    style = args.get("style")
    if style is not None and style not in mat_mod.STYLES:
        raise scene_mod.SceneError([f"style: reference or showcase, not '{style}'"])
    scene = scene_mod.normalize(raw, style)
    scene["brand"] = scene["brand_said"] = None
    if scene["labels"]:
        scene["brand"], scene["brand_said"] = await templates_mod.load_brand(args.get("brand"), _resolve_path)
    hdri, inputs = await sources(scene, scene_dir)
    if scene_file is not None:
        inputs.add(scene_file)
    # The brand's files a label's page links by the place they resolved to.
    brand = scene["brand"] or {}
    shown = [brand.get("logo")] + [f.get("path") for f in (brand.get("fonts") or {}).values() if isinstance(f, dict)]
    scene["_pages"].update({path: path for path in shown if path})
    return scene, hdri, inputs


def _computed(scene: dict, measured: dict, *, stop) -> tuple[scene_mod.Built, list[str]]:
    built = scene_mod.Built(scene, measured, stop)
    stop.check()
    return built, scene_checks.checks(built)


async def build(scene: dict, hdri: str | None, deadline: float,
                places: dict | None = None) -> tuple[scene_mod.Built, list[str]]:
    """The scene measured in the page, then every frame computed in a
    thread, which a cancel stops: ``(built, notes)``."""
    measured, refused = await measure(scene, hdri, deadline, places)
    built, notes = await in_thread_until_cancelled(_computed, scene, measured)
    return built, refused + notes


def _clash(places: dict[str, str], inputs: set[str], files: dict[str, str]) -> None:
    """An output that would replace a file the scene reads is refused."""
    for key, place in places.items():
        if place in inputs:
            raise ValueError(f"the {key} output {files[key]} is a file this scene reads, and the call would "
                             "replace it: name the output otherwise")


def _faults(exc: Exception) -> str:
    if isinstance(exc, scene_mod.SceneError) and len(exc.faults) > 1:
        return f"Error: the scene has {len(exc.faults)} faults:\n" + "\n".join(f"- {f}" for f in exc.faults)
    return f"Error: {exc}"


async def _encode(frames: Path, built, pass_name: str, out: str, left: float) -> None:
    w, h = built.scene["size"]
    fps = built.fps
    if pass_name in ("depth", "id"):
        # The id pass keeps its colours exactly: lossless RGB.
        codec = (["-c:v", "libx264rgb", "-pix_fmt", "rgb24", "-crf", "0"] if pass_name == "id" else
                 ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "12"])
        async with asyncio.timeout(left) as limit:
            await run_ffmpeg(["-framerate", f"{fps:.6g}", "-i", str(frames / "f%05d.png"), *codec,
                              "-preset", "medium", "-movflags", "+faststart", *motion.MADE, out],
                             timeout=left, landing=lambda: limit.reschedule(None))
        return
    async with asyncio.timeout(left) as limit:
        await motion._encode(frames, fps, "mp4", False, "#000000", w, h, out, timeout=left,
                             landing=lambda: limit.reschedule(None))


def _drawn(built, pass_name: str, frames: Path, *, stop) -> int:
    for n in range(built.frames):
        stop.check()
        img = scene_checks.pose_frame(built, n) if pass_name == "pose" else \
            scene_checks.witness(built, n, *built.scene["size"])
        img.save(frames / f"f{n:05d}.png", compress_level=1)
    return built.frames


def _outputs(base: str, passes: list[str], camera_json: bool, glb: bool) -> dict[str, str]:
    stem = base[:-4] if base.lower().endswith(".mp4") else base
    out: dict[str, str] = {}
    if len(passes) == 1:
        out[passes[0]] = stem + ".mp4"
    else:
        for name in passes:
            out[name] = f"{stem}.{name}.mp4"
    if "id" in passes:
        out["ids"] = f"{stem}.ids.json"
    if camera_json:
        out["camera"] = f"{stem}.camera.json"
    if glb:
        # Never <stem>.glb: a clip named after its model would replace it.
        out["glb"] = f"{stem}.scene.glb"
    return out


async def handle_render_scene(args: dict):
    """Every output is made in the call's own folder and lands only once the
    last one is done: a call that stops, runs out of time or fails leaves
    none of them."""
    out_arg = args.get("output_path")
    if not out_arg:
        return "Error: output_path is required"
    passes = args.get("passes")
    camera_json = bool(args.get("camera_json", False))
    glb = bool(args.get("glb", False))
    try:
        if passes is not None and (not isinstance(passes, list) or not passes
                                   or any(p not in scene_mod.PASSES for p in passes)):
            raise ValueError(f"passes: a list of {', '.join(scene_mod.PASSES)}")
        if passes is not None and len(set(passes)) != len(passes):
            raise ValueError("passes: each pass once")
        started = time.monotonic()
        scene, hdri, inputs = await prepare(args)
        if passes is None:
            passes = DEFAULT_PASSES[scene["style"]]
        files = _outputs(out_arg, passes, camera_json, glb)
        if len(files) > scene_mod.MAX_FILES:
            raise ValueError(f"the call would write {len(files)} files, and one call writes "
                             f"{scene_mod.MAX_FILES} at most: ask for fewer passes")
        if "pose" in passes and not any(o["kind"] == "mannequin" for o in scene["objects"]):
            raise ValueError("the pose pass draws the mannequins' skeletons, and the scene has no mannequin")
        places = {key: await _resolve_path(path, writing=True) for key, path in files.items()}
        _clash(places, inputs, files)
        for place in places.values():
            shared.declare(place)
        # Every page of the call finds the files the scene shows by the
        # names ``prepare`` resolved: no page asks the platform.
        pages = dict(scene["_pages"])
        built, notes = await build(scene, hdri, started + _PROBE_MAX_S, pages)
    except (ValueError, RuntimeError) as exc:
        return _faults(exc)
    shared.work_begins()
    from playwright.async_api import Error as PlaywrightError

    usable = motion.call_budget_s() - motion._ANSWER_MARGIN_S
    report = motion._progress()
    made: dict[str, Path] = {}
    tmp = Path(tempfile.mkdtemp(prefix="vt-scene-"))
    try:
        for k, name in enumerate(passes):
            left = started + usable - time.monotonic()
            if left <= 0:
                return OUT_OF_TIME
            share = left / (len(passes) - k)
            frames = tmp / name
            frames.mkdir()
            if name in scene_mod.PAGE_PASSES:
                doc = page_doc(payload(built, name, hdri), pages)
                w, h = built.scene["size"]
                captured, total, failed = await motion._capture_frames(
                    doc, frames, w, h, built.fps, built.scene["duration"], False,
                    deadline=time.monotonic() + share * (1 - motion._ENCODE_SHARE), report=report)
                # A pass its share of the time cut short lands nothing: every
                # output is whole, or none is written.
                if captured < total:
                    return OUT_OF_TIME
                if failed or doc.refused:
                    notes += doc.refused + [f"The page could not load {page_mod.cut(u)}." for u in failed[:3]]
            else:
                await in_thread_until_cancelled(_drawn, built, name, frames)
            left = started + usable - time.monotonic()
            if left <= 0:
                return OUT_OF_TIME
            made[name] = tmp / f"{name}.mp4"
            await _encode(frames, built, name, str(made[name]), left)
            shutil.rmtree(frames, ignore_errors=True)
        if "ids" in places:
            ids = {e["id"]: e["idc"] for e in built.payload("id")["objects"]
                   if built.by_id[e["id"]]["kind"] != "group"}
            made["ids"] = tmp / "ids.json"
            made["ids"].write_text(json.dumps({"background": "#000000", "objects": ids}, indent=1))
        if camera_json:
            w, h = built.scene["size"]
            made["camera"] = tmp / "camera.json"
            made["camera"].write_text(json.dumps(scene_mod.cam_mod.camera_file(built.camera, w, h, built.fps)))
        if glb:
            left = started + usable - time.monotonic()
            if left <= 0:
                return OUT_OF_TIME
            made["glb"] = tmp / "scene.glb"
            made["glb"].write_bytes(await export_glb(built, hdri, time.monotonic() + min(_PROBE_MAX_S, left), pages))
        written = []
        for key, temp in made.items():
            await asyncio.to_thread(place_file, str(temp), places[key])
            written.append((key, places[key]))
    except (FFmpegTimeout, asyncio.TimeoutError):
        return OUT_OF_TIME
    except PlaywrightError as exc:
        said = re.sub(r"^\w+\.\w+: ", "", page_mod._page_error(exc)).rstrip(".")
        return f"Error: the scene's page failed: {said}." + NOTHING_WRITTEN
    except (RuntimeError, ValueError, FFmpegError) as exc:
        return f"Error: {exc}" + ("" if str(exc).endswith(".") else ".") + NOTHING_WRITTEN
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return await _answer(built, written, notes)


async def export_glb(built, hdri, deadline: float, places: dict | None = None) -> bytes:
    """The scene and its moves as a .glb. The page refuses one past
    ``GLB_MAX_BYTES`` before it hands it over."""
    data = payload(built, "beauty", hdri, mode="export")
    data["glb_max"] = GLB_MAX_BYTES
    doc = page_doc(data, places)
    w, h = built.scene["size"]
    text = await _with_page(doc, min(w, 640), min(h, 640), deadline,
                            lambda page: page.evaluate("() => window.vtScene.exportGlb()"))
    return base64.b64decode(text)


async def _answer(built, written: list[tuple[str, str]], notes: list[str]) -> str:
    scene = built.scene
    w, h = scene["size"]
    lines = [f"Rendered scene ({scene['style']}): {w}x{h} @ {built.fps:g} fps, {scene['duration']:g} s, "
             f"{built.frames} frames."]
    for name, place in written:
        await _notify_file_written(place)
        try:
            size = await asyncio.to_thread(landed_size_mb, shared.landed(place))
        except FileNotFoundError:
            return "Error: " + LANDED_GONE.format(name=Path(place).name)
        extra = ""
        if place.endswith(".mp4"):
            try:
                extra = f", {media_duration(await probe(shared.landed(place))):.2f} s"
            except FFmpegError:
                extra = ""
        if name == "glb":
            extra += ", the first frame's lens: the camera's file has every frame's"
        lines.append(f"- {name}: {_to_agents_relative(place)} ({size:.2f} MB{extra})")
    if len(scene["camera"]) > 1:
        lines += ["Shots:", *scene_checks.shot_lines(built)]
    if scene["style"] == "reference" and any(name == "clay" for name, _ in written):
        seconds = math.ceil(scene["duration"] - 0.05)
        lines.append(f"For a video generator: give the clay clip as its reference video, {seconds} whole seconds, "
                     "and say in the prompt what it gives: the camera path, pacing and layout only, never its "
                     "look or its shapes.")
    if scene["brand_said"] and any(name == "beauty" for name, _ in written):
        lines.append(scene["brand_said"])
    if notes:
        lines.append("Check:")
        lines += [f"- {n}" for n in notes]
    return "\n".join(lines)


async def handle_validate_scene(args: dict):
    out_arg = args.get("output_path")
    if not out_arg:
        if args.get("scene_path"):
            stem = args["scene_path"]
            stem = stem[:-5] if stem.lower().endswith(".json") else stem
            out_arg = stem + ".sheet.png"
        else:
            return "Error: output_path is required for an inline scene: the contact sheet's .png"
    out_arg = out_arg if out_arg.lower().endswith(".png") else out_arg + ".png"
    try:
        started = time.monotonic()
        scene, hdri, inputs = await prepare(args)
        out = await _resolve_path(out_arg, writing=True)
        _clash({"sheet": out}, inputs, {"sheet": out_arg})
        built, notes = await build(scene, hdri, started + _PROBE_MAX_S)
        pass_name = "beauty" if built.scene["style"] == "showcase" else "clay"
        w, h = built.scene["size"]
        tile_w = min(SHEET_TILE, w)
        tile_h = max(2, round(tile_w * h / w))
        frames = sorted({round(k * (built.frames - 1) / (SHEET_STILLS - 1)) for k in range(SHEET_STILLS)})
        small = payload(built, pass_name, hdri)
        small["size"] = [tile_w, tile_h]
        k = tile_w / w
        for label in small["labels"]:
            label["leader"] *= k
            label["pins"] = [None if p is None else [v * k for v in p] for p in label["pins"]]
        doc = page_doc(small)

        covered: dict[str, float] = {}

        async def stills(page):
            shots = []
            for n in frames:
                t = n / built.fps
                await page_mod.step(page, t, t * 1000.0, motion.PAGE_URL)
                shots.append((t, await page.screenshot(type="png")))
                for text in await page.evaluate("() => window.vtScene.covered()"):
                    covered.setdefault(str(text), t)
            return shots
        shots = await _with_page(doc, tile_w, tile_h, time.monotonic() + _PROBE_MAX_S, stills)
        notes += doc.refused
        notes += [f"At {t:.1f} s the label \"{text}\" lies on another one, with no free place beside it: put it on "
                  "the other side, start it later, or name fewer parts." for text, t in covered.items()]
        png = await asyncio.to_thread(scene_checks.sheet, shots, built, tile_w)
        await asyncio.to_thread(safe_write_bytes, out, png)
    except (ValueError, RuntimeError) as exc:
        return _faults(exc)
    await _notify_file_written(out)
    await _push_image_preview(png, "image/png", f"Scene sheet: {Path(out).name}")
    parts = sum(len(v) for v in built.parts.values() if v and not v[0].get("object"))
    lines = [f"The scene is valid ({scene['style']}, {len(scene['objects'])} objects"
             + (f", {parts} model parts" if parts else "") + f", {scene['duration']:g} s).",
             f"Contact sheet: {_to_agents_relative(out)} ({len(shots)} stills and the camera's path from above),"
             " shown inline to the user already. Look at it before the render."]
    named = {oid: [p["name"] for p in ps] for oid, ps in built.parts.items() if ps and not ps[0].get("object")}
    for oid, names in named.items():
        lines.append(f"Parts of '{oid}': {', '.join(names[:24])}" + (" ..." if len(names) > 24 else ""))
    for obj in scene["objects"]:
        if obj["kind"] != "group":
            size = built.size(obj["id"])
            lines.append(f"- {obj['id']}: {size[0]:.3g} x {size[1]:.3g} x {size[2]:.3g} m (width x height x depth)")
    if scene["brand_said"] and pass_name == "beauty":
        lines.append(scene["brand_said"])
    if len(scene["camera"]) > 1:
        lines += ["Shots:", *scene_checks.shot_lines(built)]
    if notes:
        lines.append("Check:")
        lines += [f"- {n}" for n in notes]
    else:
        lines.append("No warnings.")
    return "\n".join(lines)


async def built_of(args: dict) -> tuple[scene_mod.Built, str | None, list[str]]:
    """A scene's frames from a call's arguments, as the tools compute them:
    ``(built, the HDRI's address, notes)``. The tests build a scene with it."""
    scene, hdri, _ = await prepare(args)
    built, notes = await build(scene, hdri, time.monotonic() + _PROBE_MAX_S)
    return built, hdri, notes
