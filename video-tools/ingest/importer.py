"""import_media: a link brought into the workspace as a media file.

A direct link to a media file is read by the tool itself, every redirect hop
checked at the dial (``netguard.checked_client``). Any other link is a post
on a site, read by yt-dlp as a child (``ytdlp``): public posts only, with
no cookie, no login and no browser profile, whatever the site.

What a site served never reaches a reader unchecked. yt-dlp is given no
ffmpeg, so the parts it leaves in the call's scratch folder are first read
by the tool's own ffmpeg under the lists a person's file is read with
(``READ_GUARD``: no playlist, no other file, no network), copied stream by
stream into one clean file. Only that file is probed, conformed and landed
in the workspace through the atomic writer.

One import runs at a time. A download holds no memory claim; the conform
holds one.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import httpx

import color as color_mod
import fftools
import shared
from fftools import FFmpegError, audio_stream, media_duration, probe, run_ffmpeg, stream_color, stream_fps, video_stream
from ingest import hop_proxy, netguard, ytdlp, ytdlp_update
from ingest.exit_marker import FAILED, UNSET, platform_endpoints, read_exit
from shared import (
    LANDED_GONE,
    _notify_file_written,
    _resolve_path,
    _to_agents_relative,
    landed_size_mb,
    logger,
    place_file,
)

MAX_BYTES = 4 * 1000 ** 3
MAX_MEDIA_S = 2 * 3600
MAX_WALL_S = 30 * 60
# The call's own ceiling is an hour (the manifest's tool_timeout_sec): the
# conform gets what the download left of it, less a margin to land the file.
CALL_CEILING_S = 3300

VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mpg", ".mpeg", ".ts", ".mts", ".flv"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
# The containers ffprobe reads a picture as, and a picture's codec with the
# extension it lands with.
_PICTURE_FORMATS = {"image2", "png_pipe", "apng", "jpeg_pipe", "webp_pipe", "gif", "bmp_pipe", "tiff_pipe"}
_PICTURE_CODECS = {"png": ".png", "apng": ".png", "mjpeg": ".jpg", "webp": ".webp", "gif": ".gif",
                   "bmp": ".bmp", "tiff": ".tif"}
# What an mp4 holds that every player reads; anything else stays in Matroska.
_MP4_VIDEO = {"h264", "hevc", "av1", "vp9", "mpeg4"}
_MP4_AUDIO = {"aac", "mp3", "ac3", "eac3", "opus", "alac"}
# What WebM holds, for the streams mp4 does not (VP8, Vorbis): a browser
# plays a WebM, and no browser plays Matroska.
_WEBM_VIDEO = {"vp8", "vp9", "av1"}
_WEBM_AUDIO = {"vorbis", "opus"}
_AUDIO_ONLY = {"aac": ".m4a", "alac": ".m4a", "mp3": ".mp3", "flac": ".flac", "opus": ".opus",
               "vorbis": ".ogg"}

BUSY = "An import is already running. Ask again when it has ended."
RIGHTS = ("Rights: the tool does not check them. The person who asked for this import answers "
          "for the right to use the media.")
TOO_BIG = "The media is larger than 4 GB, the most one import brings in."
TOO_LONG = "The media is longer than two hours, the most one import brings in."
TOO_SLOW = "The download did not end within 30 minutes and was stopped."
TOO_HEAVY = ("The site's page was too large to read: yt-dlp was stopped at 512 MB of memory. Give the "
             "media's own link, or another post.")
LIVE_OR_LONG = "The post is a live stream or longer than two hours. The tool imports neither."
SIGN_IN = ("The site asks to sign in for this post. The tool reads public posts only: it uses "
           "no login, no cookies and no browser profile.")

_lock = asyncio.Lock()
# The clock of the 30 minutes a post's download has (the tests move it).
_now = time.monotonic


class ImportFailed(Exception):
    """The import ended with a reason for the agent."""


def link_kind(url: str) -> str:
    """``direct`` for a link whose path ends like a media file, ``post`` for
    any other: a page on a site, which yt-dlp reads."""
    suffix = Path(urlsplit(url).path).suffix.lower()
    return "direct" if suffix in VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS else "post"


def conform_spec(value) -> dict | None:
    """The conform asked for, checked: None for none, else ``{width?,
    height?, fps?}``. ``true`` keeps the source's size and makes its frame
    rate constant."""
    if value is None or value is False or value == "":
        return None
    if value is True or value == {}:
        return {}
    if not isinstance(value, dict):
        raise ValueError("conform is true, or {width, height, fps} of the project the media is for.")
    unknown = set(value) - {"width", "height", "fps"}
    if unknown:
        raise ValueError(f"conform takes width, height and fps, not {sorted(unknown)}.")
    spec: dict = {}
    for key in ("width", "height"):
        if value.get(key) is not None:
            if isinstance(value[key], bool) or not isinstance(value[key], int) or not 16 <= value[key] <= 8192:
                raise ValueError(f"conform.{key} is a whole number of pixels from 16 to 8192.")
            spec[key] = value[key]
    if ("width" in spec) != ("height" in spec):
        raise ValueError("conform needs width and height together.")
    if value.get("fps") is not None:
        fps = value["fps"]
        if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not 1 <= fps <= 120:
            raise ValueError("conform.fps is a frame rate from 1 to 120.")
        spec["fps"] = float(fps)
    return spec


# --- the two downloads ----------------------------------------------------


async def _download_direct(url: str, policy: netguard.Policy, home: str) -> list[str]:
    """A direct link streamed into ``home``, every hop checked at the dial,
    stopped past the size or the time."""
    suffix = Path(urlsplit(url).path).suffix.lower()
    target = os.path.join(home, "media" + suffix)
    size = 0
    timeout = httpx.Timeout(connect=15, read=60, write=30, pool=15)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; OtoDock Video Tools)", "Accept": "*/*"}
    try:
        async with asyncio.timeout(MAX_WALL_S):
            async with netguard.checked_client(policy, timeout=timeout, follow_redirects=True,
                                               max_redirects=5, headers=headers) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        raise ImportFailed(f"The link answered {resp.status_code}, not a file.")
                    kind = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    if kind in ("text/html", "application/xhtml+xml"):
                        raise ImportFailed("The link gave a web page, not a media file. If the media "
                                           "is on that page, give the page's own link.")
                    with open(target, "xb") as fh:
                        async for chunk in resp.aiter_bytes(1 << 20):
                            size += len(chunk)
                            if size > MAX_BYTES:
                                raise ImportFailed(TOO_BIG)
                            await asyncio.to_thread(fh.write, chunk)
    except TimeoutError:
        raise ImportFailed(TOO_SLOW) from None
    except httpx.TooManyRedirects:
        raise ImportFailed("The link redirects more than five times.") from None
    except httpx.HTTPError as exc:
        raise ImportFailed(f"The link could not be read: {_plain(exc)}.") from None
    if size == 0:
        raise ImportFailed("The link gave an empty file.")
    return [target]


def _plain(exc: Exception) -> str:
    text = str(exc).strip().rstrip(".") or type(exc).__name__
    return text[:300]


_NOISE_SUFFIXES = (".info.json", ".part", ".ytdl", ".tmp")


def _parts(home: str) -> list[str]:
    """The media files a download left in ``home``, largest first."""
    found = []
    for name in os.listdir(home):
        path = os.path.join(home, name)
        if name.endswith(_NOISE_SUFFIXES) or name.startswith(".") or not os.path.isfile(path):
            continue
        if os.path.islink(path) or os.lstat(path).st_size == 0:
            continue
        found.append(path)
    return sorted(found, key=lambda p: os.lstat(p).st_size, reverse=True)


def _empty(home: str) -> None:
    """A failed run's leftovers out of the scratch folder, before the next."""
    for name in os.listdir(home):
        if name == "bin":
            continue
        path = os.path.join(home, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.unlink(path)


def site_text(value, cap: int = 200) -> str:
    """A site's own words as one line of the answer: every control
    character and line break a space, ``cap`` characters at most. A title
    that holds a line break cannot write a line of its own (a false
    ``license:``)."""
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Zl", "Zp") else ch for ch in str(value))
    return " ".join(text.split())[:cap]


def _last_error(stderr: str) -> str:
    errors = [line for line in stderr.splitlines() if line.startswith("ERROR:")]
    return site_text(errors[-1][len("ERROR:"):] if errors else stderr.strip()[-300:], 400)


def _asks_login(text: str) -> bool:
    low = text.lower()
    return any(word in low for word in ("sign in", "log in", "login", "cookies", "private video",
                                        "members-only", "authentication"))


YTDLP_OPTIONS = [
    "--format", "bv*+ba/b", "--format-sort", "res:2160",
    "--match-filters", "!is_live & duration<=?7200",
    "--max-filesize", "4G", "--fixup", "never",
    "--write-info-json", "--no-write-thumbnail", "--no-write-subs",
    "--output", "media.%(ext)s",
]


async def _download_post(url: str, home: str, policy: netguard.Policy) -> tuple[list[str], dict]:
    """A post read by yt-dlp into ``home``: its parts and its facts. Every
    hop yt-dlp makes goes through the import's own proxy, judged by
    ``policy``. A copy that fails to read the site asks at once for a newer
    yt-dlp, and the import runs once more when one was installed."""
    async with hop_proxy.HopProxy(policy) as proxy:
        return await _read_post(url, home, proxy)


async def _read_post(url: str, home: str, proxy: hop_proxy.HopProxy) -> tuple[list[str], dict]:
    await ytdlp_update.check()
    started = _now()
    for attempt in (1, 2):
        copy = await ytdlp.usable()
        # A second run after an update gets what is left of the 30 minutes.
        left = MAX_WALL_S - (_now() - started)
        if left <= 0:
            raise ImportFailed(TOO_SLOW)
        try:
            result = await ytdlp.run(copy, home, YTDLP_OPTIONS, url, timeout=left, max_bytes=MAX_BYTES,
                                     proxy=proxy.url)
        except ytdlp.ChildStopped as exc:
            raise ImportFailed({"size": TOO_BIG, "memory": TOO_HEAVY}.get(str(exc), TOO_SLOW)) from None
        parts = _parts(home)
        if result.code == 0 and parts:
            info = await asyncio.to_thread(ytdlp.read_info, home)
            info["_ytdlp"] = f"yt-dlp {copy.version} ({copy.where})"
            return parts, info
        said = result.stdout + "\n" + result.stderr
        if "does not pass filter" in said:
            raise ImportFailed(LIVE_OR_LONG)
        if "larger than max-filesize" in said:
            raise ImportFailed(TOO_BIG)
        error = _last_error(result.stderr)
        if attempt == 1 and result.code != 0:
            if "was installed" in await ytdlp_update.check(forced=True):
                await asyncio.to_thread(_empty, home)
                continue
        if _asks_login(error):
            raise ImportFailed(f"{SIGN_IN} The site said: {error}")
        if proxy.refused:
            raise ImportFailed(f"The post sent yt-dlp to an address the tool does not reach: "
                               f"{site_text(proxy.refused[-1])}.")
        raise ImportFailed(f"The site gave no media for this link. yt-dlp {copy.version} said: "
                           f"{error or 'nothing'}")
    raise ImportFailed("The site gave no media for this link.")


# --- from what a site served to one clean file ------------------------------


def _guarded_inputs(parts: list[str]) -> list[str]:
    args: list[str] = []
    for part in parts:
        args += [*fftools.READ_GUARD, "-i", part]
    return args


async def _clean_copy(parts: list[str], home: str) -> str:
    """The parts a site served copied stream by stream into one Matroska
    file of the tool's own, read under ``READ_GUARD``: their video and
    audio streams, nothing else (no subtitle, no attachment, no tag)."""
    if len(parts) > 4:
        raise ImportFailed("The site gave more files than one video and its sound.")
    out = os.path.join(home, "clean.mkv")
    maps: list[str] = []
    for index in range(len(parts)):
        maps += ["-map", f"{index}:V?", "-map", f"{index}:a?"]
    try:
        await run_ffmpeg([*_guarded_inputs(parts), *maps, "-c", "copy", "-sn", "-dn",
                          "-map_metadata", "-1", "-f", "matroska", out],
                         timeout=900, heavy=False)
    except FFmpegError as exc:
        logger.info("import: the download is no media the tool reads: %s", exc)
        raise ImportFailed("The link gave a file the tool does not read as video or sound.") from None
    return out


async def _picture_ext(part: str) -> str | None:
    """The extension of a picture, from the container ffprobe reads it as
    (under the lists a person's file is read with), or None when it is no
    picture: a link named ``cat.gif`` that serves an mp4 is a video."""
    try:
        info = await probe(part)
    except FFmpegError:
        return None
    names = set(str((info.get("format") or {}).get("format_name") or "").split(","))
    if not names & _PICTURE_FORMATS or audio_stream(info) is not None:
        return None
    return _PICTURE_CODECS.get((video_stream(info) or {}).get("codec_name"))


async def _checked_image(part: str) -> str:
    """A picture, decoded once under ``READ_GUARD`` to see that it is one."""
    try:
        await run_ffmpeg([*_guarded_inputs([part]), "-frames:v", "1", "-f", "null", "-"],
                         timeout=120, heavy=False)
    except FFmpegError:
        raise ImportFailed("The link gave a file the tool does not read as a picture.") from None
    return part


def _container(info: dict) -> str:
    vs, aus = video_stream(info), audio_stream(info)
    vcodec = (vs or {}).get("codec_name")
    acodec = (aus or {}).get("codec_name")
    if vs is None:
        return _AUDIO_ONLY.get(acodec, ".mka")
    if vcodec in _MP4_VIDEO and (aus is None or acodec in _MP4_AUDIO):
        return ".mp4"
    if vcodec in _WEBM_VIDEO and (aus is None or acodec in _WEBM_AUDIO):
        return ".webm"
    return ".mkv"


async def _final_container(clean: str, info: dict, home: str) -> str:
    """The clean file in the container its streams sit best in: mp4 when
    every player reads them there, WebM for the streams only it and Matroska
    hold, else Matroska as it is."""
    ext = _container(info)
    if ext == ".mkv":
        return clean
    out = os.path.join(home, "final" + ext)
    flags = ["-movflags", "+faststart"] if ext in (".mp4", ".m4a") else []
    try:
        await run_ffmpeg(["-i", clean, "-map", "0", "-c", "copy", *flags, out], timeout=900, heavy=False)
    except FFmpegError as exc:
        logger.info("import: kept as Matroska, the streams do not sit in %s: %s", ext, exc)
        return clean
    return out


def conform_args(info: dict, spec: dict) -> list[str]:
    """The encode of an edit intermediate: a constant frame rate, the
    project's size (the media fitted inside it, never enlarged, never
    cropped), H.264 at CRF 16, AAC at 48 kHz. The high profile, except for
    an HDR or BT.2020 source, which keeps its colour and bit depth as every
    one-shot edit does: x264 picks the profile its format needs."""
    vs = video_stream(info)
    fps = spec.get("fps") or round(stream_fps(vs), 3) or 30.0
    contract = color_mod.edit_contract(stream_color(vs), vs.get("height"))
    filters = [f"fps={fftools._f(fps)}"]
    has_scale = "width" in spec
    if has_scale:
        box = (f"w='min(iw,{spec['width']})':h='min(ih,{spec['height']})'"
               ":force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos")
        filters.append(contract.scale(box))
    chain = ",".join(f for f in [contract.head, *filters, *contract.tail(has_scale)] if f)
    profile = [] if contract.keep else ["-profile:v", "high"]
    audio = ["-c:a", "aac", "-b:a", "256k", "-ar", "48000"] if audio_stream(info) else ["-an"]
    return ["-map", "0:V:0", "-map", "0:a:0?", "-vf", chain, "-fps_mode", "cfr",
            "-c:v", "libx264", "-preset", "medium", "-crf", "16", *profile,
            "-g", str(max(1, round(fps))), *audio, "-movflags", "+faststart"]


async def _conform(clean: str, info: dict, spec: dict, home: str, budget_s: float) -> str:
    out = os.path.join(home, "conformed.mp4")
    await run_ffmpeg(["-i", clean, *conform_args(info, spec), out], timeout=max(60.0, budget_s))
    return out


# --- the tool ---------------------------------------------------------------


def _facts(info: dict) -> str:
    vs, aus = video_stream(info), audio_stream(info)
    bits = [f"{media_duration(info):.2f}s"]
    if vs:
        bits.append(f"{vs.get('width')}x{vs.get('height')} {vs.get('codec_name')} @ {stream_fps(vs):.3g} fps")
    if aus:
        bits.append(f"{aus.get('codec_name')} {aus.get('sample_rate')} Hz")
    return " · ".join(bits)


def _source_lines(url: str, post: dict) -> list[str]:
    lines = [f"source: {site_text(post.get('webpage_url') or url, 400)}"]
    if post.get("extractor_key") or post.get("extractor"):
        lines.append(f"site: {site_text(post.get('extractor_key') or post.get('extractor'), 60)}")
    if post.get("title"):
        lines.append(f"title: {site_text(post['title'])}")
    author = post.get("uploader") or post.get("channel") or post.get("creator")
    if author:
        lines.append(f"author: {site_text(author, 120)}")
    if post:
        lines.append(f"license: {site_text(post['license'])}" if post.get("license")
                     else "license: the site names none")
    count = post.get("playlist_count")
    if isinstance(count, int) and count > 1:
        lines.append(f"The link holds {count} items: the first one was imported. "
                     "Give one item's own link for another.")
    if post.get("_ytdlp"):
        lines.append(f"read with: {post['_ytdlp']}")
    return lines


async def handle_import_media(args: dict):
    url = args.get("url")
    try:
        netguard.link_parts(url)
        spec = conform_spec(args.get("conform"))
    except ValueError as exc:
        return f"Error: {exc}"
    if not args.get("output_path"):
        return "Error: output_path is needed: where in the workspace the media goes."
    exit_ = await asyncio.to_thread(read_exit)
    if exit_.state == UNSET:
        return f"Error: {netguard.NO_CLOSE}"
    if exit_.state == FAILED:
        return f"Error: {netguard.CLOSE_FAILED}"
    out = await _resolve_path(args["output_path"], writing=True)
    try:
        shared.declare(out)
    except ValueError as exc:
        return f"Error: {exc}"
    shared.work_begins()
    if _lock.locked():
        return f"Error: {BUSY}"
    async with _lock:
        home = ytdlp.make_home()
        try:
            return await _import(url, out, spec, exit_, home)
        except ImportFailed as exc:
            return f"Error: {exc}"
        finally:
            await asyncio.shield(asyncio.to_thread(shutil.rmtree, home, True))


async def _import(url: str, out: str, spec: dict | None, exit_, home: str) -> str:
    started = time.monotonic()
    policy = netguard.policy_for(exit_, await asyncio.to_thread(platform_endpoints))
    try:
        await netguard.check_link(url, policy)
    except ValueError as exc:
        raise ImportFailed(str(exc)) from None

    post: dict = {}
    if link_kind(url) == "direct":
        parts = await _download_direct(url, policy, home)
    else:
        parts, post = await _download_post(url, home, policy)

    notes: list[str] = []
    picture = await _picture_ext(parts[0]) if len(parts) == 1 and Path(parts[0]).suffix.lower() in IMAGE_EXTS else None
    is_image = picture is not None
    if is_image:
        named = os.path.join(home, "picture" + picture)
        os.rename(parts[0], named)
        ready = await _checked_image(named)
        if spec is not None:
            notes.append("conform: not applied, the media is a picture")
    else:
        clean = await _clean_copy(parts, home)
        info = await probe(clean)
        if video_stream(info) is None and audio_stream(info) is None:
            raise ImportFailed("The link gave a file with no video and no sound in it.")
        if media_duration(info) > MAX_MEDIA_S:
            raise ImportFailed(TOO_LONG)
        ready = ""
        if spec is not None and video_stream(info) is None:
            notes.append("conform: not applied, the media has no video")
        elif spec is not None:
            try:
                ready = await _conform(clean, info, spec, home, CALL_CEILING_S - (time.monotonic() - started))
                size = (f"inside {spec['width']}x{spec['height']}" if "width" in spec else "at its own size")
                notes.append(f"conform: constant frame rate, {size}, H.264 CRF 16, AAC 48 kHz")
            except fftools.FFmpegTimeout:
                notes.append("conform: it did not end within the call's hour, so the media was "
                             "imported as the site gave it")
        if not ready:
            ready = await _final_container(clean, info, home)

    ext = Path(ready).suffix.lower()
    if Path(out).suffix.lower() != ext:
        if shared.handing():
            # The platform judges the name it gives the file.
            out = shared.redeclare(out, str(Path(out).with_suffix(ext)))
        else:
            # Another name is another place: judged again.
            out = await _resolve_path(str(Path(out).with_suffix(ext)), writing=True)
        notes.append(f"note: the file's extension is {ext}, what the media is")
    await asyncio.to_thread(place_file, ready, out)
    await _notify_file_written(out)
    try:
        size_mb = await asyncio.to_thread(landed_size_mb, shared.landed(out))
        facts = "a picture" if is_image else _facts(await probe(shared.landed(out)))
    except FileNotFoundError:
        raise ImportFailed(LANDED_GONE.format(name=Path(out).name)) from None
    except FFmpegError:
        facts = "written"
    return "\n".join([f"imported: {_to_agents_relative(out)} ({facts} · {size_mb:.1f} MB)",
                      *_source_lines(url, post), *notes, RIGHTS])
