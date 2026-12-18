"""yt-dlp updates itself into the state volume.

Sites change every few weeks and an old yt-dlp stops reading them. At most
once a day, at an import, the tool asks PyPI for the newest release and
installs it beside the image's copy, in ``<state>/ytdlp/<version>/``. The
server's own Python environment is never touched: yt-dlp runs only as a
child, with the copy's folder first on its path.

A release is installed only when every check holds:

1. it is a plain release (no nightly, no pre-release), not yanked, for this
   Python, and newer than every copy the tool has;
2. it is at least two days old (a bad release is usually pulled sooner);
3. PyPI's provenance for the wheel names the project's own repository and
   release workflow as its publisher, with the wheel's name and sha256;
4. the bytes downloaded have that sha256;
5. the same four hold for the one ``yt-dlp-ejs`` release it pins;
6. the wheels unpack to their own packages and nothing else;
7. the new copy passes its self-test (``ytdlp.self_test``).

Any failure leaves things as they were, and the image's copy stays the
fallback. The tool takes PyPI's word for the publisher over TLS: it does not
verify the attestation's signature itself.

The state volume is writable by the tool's own user, the user yt-dlp runs
as, so a copy found there is trusted only after a check of its own, once a
process (``verified``): its two wheels, kept beside it, still have the
sha256 PyPI lists for them and are not yanked, and every file of the copy
is the file its wheel holds, with no file the wheels do not hold. A copy
that fails is removed and the image's runs.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ingest import netguard, ytdlp
from ingest.exit_marker import CLOSED, Exit
from shared import logger

INDEX = "https://pypi.org/simple/{project}/"
PROVENANCE = "https://pypi.org/integrity/{project}/{version}/{filename}/provenance"
FILES_HOST = "files.pythonhosted.org"
PUBLISH_PREDICATE = "https://docs.pypi.org/attestations/publish/v1"

MIN_AGE_S = 2 * 86400
CHECK_EVERY_S = 86400
# A failing import asks at once, but not more often than this.
FORCED_EVERY_S = 600
KEEP = 2
CHECK_TIMEOUT_S = 120.0

_INDEX_CAP = 16 << 20
_PROVENANCE_CAP = 1 << 20
_WHEEL_CAP = 32 << 20
_UNPACK_CAP = 96 << 20
_UNPACK_FILES = 6000


@dataclass(frozen=True)
class Package:
    project: str        # the name on PyPI
    wheel: str          # the wheel's name before its version
    top: str            # the one package folder the wheel may unpack
    repository: str     # the publisher PyPI must name
    workflow: str


YT_DLP = Package("yt-dlp", "yt_dlp", "yt_dlp", "yt-dlp/yt-dlp", "release.yml")
EJS = Package("yt-dlp-ejs", "yt_dlp_ejs", "yt_dlp_ejs", "yt-dlp/ejs", "release.yml")
_EJS_PIN = re.compile(r"^Requires-Dist:\s*yt-dlp-ejs\s*==\s*([0-9][0-9A-Za-z.]*)\s*;", re.M)
_EJS_VERSION = re.compile(r"\d+(\.\d+){1,3}")


class Refused(Exception):
    """A check did not hold: nothing is installed."""


# --- PyPI -----------------------------------------------------------------


def client() -> "PyPI":
    """The PyPI the updater and the copies' check ask (the tests put a fake
    in its place)."""
    return PyPI()


class PyPI:
    """What the updater reads from PyPI, through a client that connects to
    public addresses only. The tests put a fake in its place."""

    def __init__(self) -> None:
        self._policy = netguard.policy_for(Exit(CLOSED))

    async def json(self, url: str, cap: int, accept: str) -> dict:
        async with netguard.checked_client(self._policy, timeout=30, follow_redirects=False) as client:
            async with client.stream("GET", url, headers={"Accept": accept}) as resp:
                if resp.status_code != 200:
                    raise Refused(f"PyPI answered {resp.status_code} for {url}")
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > cap:
                        raise Refused(f"PyPI's answer for {url} is too large")
        try:
            data = json.loads(body)
        except ValueError:
            raise Refused(f"PyPI's answer for {url} is no JSON") from None
        if not isinstance(data, dict):
            raise Refused(f"PyPI's answer for {url} is no JSON object")
        return data

    async def download(self, url: str, path: str, cap: int) -> str:
        """The file at ``url`` written to ``path``: its sha256."""
        digest = hashlib.sha256()
        size = 0
        async with netguard.checked_client(self._policy, timeout=60, follow_redirects=False) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise Refused(f"PyPI's file host answered {resp.status_code}")
                with open(path, "xb") as fh:
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > cap:
                            raise Refused("the wheel is larger than a yt-dlp wheel can be")
                        digest.update(chunk)
                        fh.write(chunk)
        return digest.hexdigest()


# --- the checks -----------------------------------------------------------


def _python_fits(spec: str | None) -> bool:
    """Whether this Python meets a wheel's ``requires-python``. Only the
    form the project uses is read (``>=3.N``); any other is not installed."""
    if not spec:
        return True
    match = re.fullmatch(r"\s*>=\s*(\d+)\.(\d+)\s*", spec)
    return bool(match) and sys.version_info[:2] >= (int(match[1]), int(match[2]))


def _uploaded(entry: dict) -> float | None:
    try:
        stamp = datetime.fromisoformat(str(entry["upload-time"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _wheel_version(package: Package, filename: str) -> str | None:
    prefix, suffix = package.wheel + "-", "-py3-none-any.whl"
    if isinstance(filename, str) and filename.startswith(prefix) and filename.endswith(suffix):
        return filename[len(prefix):-len(suffix)]
    return None


def _entry_problem(entry: dict, now: float) -> str:
    """Why an index entry is not installable, or ""."""
    if entry.get("yanked"):
        return "it was yanked"
    if not _python_fits(entry.get("requires-python")):
        return "it is not for this Python"
    uploaded = _uploaded(entry)
    if uploaded is None:
        return "it has no upload time"
    if now - uploaded < MIN_AGE_S:
        return "it is less than two days old"
    sha = (entry.get("hashes") or {}).get("sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        return "it has no sha256"
    url = entry.get("url")
    if not isinstance(url, str) or not url.startswith(f"https://{FILES_HOST}/"):
        return "its file is not on PyPI's file host"
    return ""


def newest_release(index: dict, floor: tuple[int, ...] | None, now: float) -> tuple[str, dict] | None:
    """The newest yt-dlp release of the index that may be installed and is
    newer than ``floor``: ``(version, entry)``, or None."""
    best: tuple[tuple[int, ...], str, dict] | None = None
    for entry in index.get("files") or []:
        if not isinstance(entry, dict):
            continue
        version = _wheel_version(YT_DLP, entry.get("filename"))
        key = ytdlp.version_key(version) if version else None
        if key is None or (floor is not None and key <= floor):
            continue
        if _entry_problem(entry, now):
            continue
        if best is None or key > best[0]:
            best = (key, version, entry)
    return (best[1], best[2]) if best else None


def exact_release(package: Package, index: dict, version: str, now: float) -> dict:
    """The wheel of ``version`` in ``index``, held to the same rules."""
    for entry in index.get("files") or []:
        if isinstance(entry, dict) and _wheel_version(package, entry.get("filename")) == version:
            problem = _entry_problem(entry, now)
            if problem:
                raise Refused(f"{package.project} {version} is not installed: {problem}")
            return entry
    raise Refused(f"{package.project} {version} is not on PyPI as a wheel")


def check_provenance(package: Package, provenance: dict, filename: str, sha256: str) -> None:
    """PyPI's provenance must name the project's own repository and release
    workflow as the publisher of exactly this file: its name and sha256 in
    an attestation of that publisher's bundle."""
    for bundle in provenance.get("attestation_bundles") or []:
        publisher = bundle.get("publisher") if isinstance(bundle, dict) else None
        if not isinstance(publisher, dict):
            continue
        if (publisher.get("kind") != "GitHub" or publisher.get("repository") != package.repository
                or publisher.get("workflow") != package.workflow):
            continue
        for attestation in bundle.get("attestations") or []:
            try:
                statement = json.loads(base64.b64decode(attestation["envelope"]["statement"], validate=True))
            except (KeyError, TypeError, ValueError, binascii.Error):
                continue
            if not isinstance(statement, dict) or statement.get("predicateType") != PUBLISH_PREDICATE:
                continue
            for subject in statement.get("subject") or []:
                if (isinstance(subject, dict) and subject.get("name") == filename
                        and (subject.get("digest") or {}).get("sha256") == sha256):
                    return
    raise Refused(f"PyPI names no publisher {package.repository} ({package.workflow}) for {filename}")


def _members(package: Package, archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """A wheel's members, refused when there are more, or they hold more,
    than a yt-dlp wheel can: the caps bound a bomb before a byte is read."""
    members = archive.infolist()
    if len(members) > _UNPACK_FILES or sum(m.file_size for m in members) > _UNPACK_CAP:
        raise Refused(f"the {package.project} wheel is larger than it can be")
    return members


def unpack(package: Package, wheel: str, target: str) -> None:
    """Unpack a pure-Python wheel into ``target``: its one package folder
    and its ``.dist-info``, nothing else. What ``pip install --no-deps
    --target`` would do for such a wheel, with no installer to trust: every
    name is checked, and a link, an absolute name or a name that climbs is
    refused."""
    root = os.path.realpath(target)
    with zipfile.ZipFile(wheel) as archive:
        for member in _members(package, archive):
            name = member.filename
            parts = name.split("/")
            if name.startswith("/") or "\\" in name or ".." in parts or "" in parts[:-1]:
                raise Refused(f"the {package.project} wheel holds an unsafe name")
            top = parts[0]
            if top.endswith(".data"):
                continue  # completions and man pages: not needed to run it
            if top != package.top and not (top.startswith(package.wheel + "-") and top.endswith(".dist-info")):
                raise Refused(f"the {package.project} wheel holds a folder that is not its own: {top[:60]}")
            if stat.S_ISLNK(member.external_attr >> 16):
                raise Refused(f"the {package.project} wheel holds a link")
            path = os.path.join(root, *parts)
            if os.path.commonpath([root, os.path.realpath(os.path.dirname(path))]) != root:
                raise Refused(f"the {package.project} wheel holds an unsafe name")
            if member.is_dir():
                os.makedirs(path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with archive.open(member) as src, open(path, "xb") as dst:
                shutil.copyfileobj(src, dst)
    if not os.path.isfile(os.path.join(root, package.top, "__init__.py")):
        raise Refused(f"the {package.project} wheel holds no {package.top} package")


def ejs_pin(target: str, version: str) -> str:
    """The one yt-dlp-ejs version this yt-dlp names for itself."""
    metadata = Path(target) / f"{YT_DLP.wheel}-{version}.dist-info" / "METADATA"
    try:
        found = set(_EJS_PIN.findall(metadata.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        found = set()
    if len(found) != 1 or not _EJS_VERSION.fullmatch(next(iter(found))):
        raise Refused(f"yt-dlp {version} names no single yt-dlp-ejs version")
    return found.pop()


# --- the state ------------------------------------------------------------


def _state_file() -> Path:
    return ytdlp.state_dir() / "state.json"


def read_state() -> dict:
    try:
        data = json.loads(_state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(state: dict) -> None:
    folder = ytdlp.state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f".state.{secrets.token_hex(4)}.tmp"
    temp.write_text(json.dumps(state, indent=1) + "\n", encoding="utf-8")
    os.replace(temp, _state_file())


def _due(state: dict, now: float, forced: bool) -> bool:
    last = state.get("checked_at")
    if not isinstance(last, (int, float)) or last > now:
        return True
    return now - last >= (FORCED_EVERY_S if forced else CHECK_EVERY_S)


def prune() -> None:
    """Keep the newest ``KEEP`` copies of the volume; remove older ones and
    what an interrupted install left."""
    folder = ytdlp.state_dir()
    for copy in ytdlp.volume_copies()[KEEP:]:
        shutil.rmtree(copy.path, ignore_errors=True)
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            if name.startswith(".incoming-"):
                shutil.rmtree(folder / name, ignore_errors=True)


# --- the update -----------------------------------------------------------

_lock = asyncio.Lock()


async def _fetch_wheel(pypi, package: Package, version: str, entry: dict, folder: str) -> str:
    filename = entry["filename"]
    sha256 = entry["hashes"]["sha256"]
    provenance = await pypi.json(
        PROVENANCE.format(project=package.project, version=version, filename=filename),
        _PROVENANCE_CAP, "application/vnd.pypi.integrity.v1+json")
    check_provenance(package, provenance, filename, sha256)
    path = os.path.join(folder, filename)
    got = await pypi.download(entry["url"], path, _WHEEL_CAP)
    if got != sha256:
        raise Refused(f"the {package.project} wheel's sha256 is not the one PyPI lists")
    return path


async def _install(pypi, version: str, entry: dict, now: float) -> None:
    folder = ytdlp.state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    incoming = folder / f".incoming-{secrets.token_hex(6)}"
    wheels = incoming / ".wheels"
    wheels.mkdir(parents=True)
    try:
        main = await _fetch_wheel(pypi, YT_DLP, version, entry, str(wheels))
        await asyncio.to_thread(unpack, YT_DLP, main, str(incoming))
        pin = ejs_pin(str(incoming), version)
        index = await pypi.json(INDEX.format(project=EJS.project), _INDEX_CAP,
                                "application/vnd.pypi.simple.v1+json")
        ejs_entry = exact_release(EJS, index, pin, now)
        ejs = await _fetch_wheel(pypi, EJS, pin, ejs_entry, str(wheels))
        await asyncio.to_thread(unpack, EJS, ejs, str(incoming))
        failed = await ytdlp.self_test(ytdlp.Copy(version, str(incoming)))
        if failed:
            raise Refused(f"yt-dlp {version} is not installed: {failed}")
        # The two wheels stay beside the copy (``.wheels``): what the copy
        # is checked against at each process's first use of it.
        (incoming / ytdlp.OK_STAMP).write_text(json.dumps({
            "version": version, "ejs": pin, "installed_at": int(now),
            "sha256": {entry["filename"]: entry["hashes"]["sha256"],
                       ejs_entry["filename"]: ejs_entry["hashes"]["sha256"]},
        }) + "\n", encoding="utf-8")
        final = folder / version
        if final.exists():
            shutil.rmtree(final)
        os.rename(incoming, final)
    finally:
        shutil.rmtree(incoming, ignore_errors=True)


async def check(*, forced: bool = False, pypi=None, now: float | None = None) -> str:
    """Look for a newer yt-dlp when a look is due, and install it when every
    check holds. Answers one line for the log: "" when no look was due.
    Never raises: an import goes on with the copy the tool has."""
    async with _lock:
        now = time.time() if now is None else now
        state = await asyncio.to_thread(read_state)
        if not _due(state, now, forced):
            return ""
        state["checked_at"] = now
        try:
            await asyncio.to_thread(_write_state, state)
            line = await asyncio.wait_for(_check(pypi or client(), now), CHECK_TIMEOUT_S)
        except Refused as exc:
            line = f"yt-dlp was not updated: {exc}"
        except asyncio.TimeoutError:
            line = "yt-dlp was not updated: the check did not end in time"
        except Exception as exc:  # the network, the volume: an import goes on
            line = f"yt-dlp was not updated: {type(exc).__name__}: {exc}"
        logger.info(line)
        state["result"] = line
        with contextlib.suppress(OSError):
            await asyncio.to_thread(_write_state, state)
        return line


async def _check(pypi, now: float) -> str:
    # What an install cut by a restart or a timeout left goes first, and a
    # copy that fails its check is never the newest the tool has.
    await asyncio.to_thread(prune)
    for copy in ytdlp.volume_copies():
        await verified(copy, pypi)
    have = [ytdlp.version_key(c.version) for c in ytdlp.candidates()]
    floor = max((k for k in have if k), default=None)
    index = await pypi.json(INDEX.format(project=YT_DLP.project), _INDEX_CAP,
                            "application/vnd.pypi.simple.v1+json")
    found = newest_release(index, floor, now)
    if found is None:
        return "yt-dlp is up to date: PyPI has no newer release that is two days old"
    version, entry = found
    await _install(pypi, version, entry, now)
    ytdlp.forget_tests()
    await asyncio.to_thread(prune)
    return f"yt-dlp {version} was installed in the state volume"


# --- a copy found in the volume -------------------------------------------

# A copy's check, once a process: True or False. A check PyPI could not
# answer is not kept, so the next import asks again.
_verified: dict[str, bool] = {}
_WHEELS = ".wheels"


def _expected_files(package: Package, wheel: str) -> dict[str, str]:
    """``{path in the copy: sha256}`` of what ``unpack`` takes from a wheel.
    Blocking."""
    out: dict[str, str] = {}
    with zipfile.ZipFile(wheel) as archive:
        for member in _members(package, archive):
            if member.is_dir() or member.filename.split("/")[0].endswith(".data"):
                continue
            digest = hashlib.sha256()
            with archive.open(member) as src:
                for block in iter(lambda: src.read(1 << 20), b""):
                    digest.update(block)
            out[member.filename] = digest.hexdigest()
    return out


def _copy_problem(copy: ytdlp.Copy, listed: dict[str, dict]) -> str:
    """Why ``copy`` is not the two wheels PyPI lists (``listed``: filename
    to index entry), or "". Blocking."""
    folder = Path(copy.path)
    wheels = folder / _WHEELS
    try:
        names = sorted(os.listdir(wheels))
    except OSError:
        return "it keeps no wheels"
    main = f"{YT_DLP.wheel}-{copy.version}-py3-none-any.whl"
    ejs = [n for n in names if _wheel_version(EJS, n)]
    if main not in names or len(ejs) != 1 or len(names) != 2:
        return "its wheels are not one yt-dlp of its version and one yt-dlp-ejs"
    expected: dict[str, str] = {}
    for package, name in ((YT_DLP, main), (EJS, ejs[0])):
        path = wheels / name
        if path.is_symlink() or not path.is_file():
            return f"{name} is not a file"
        entry = listed.get(name)
        if entry is None:
            return f"PyPI lists no {name}"
        if entry.get("yanked"):
            return f"{name} was yanked"
        with open(path, "rb") as fh:
            sha = hashlib.file_digest(fh, "sha256").hexdigest()
        if sha != (entry.get("hashes") or {}).get("sha256"):
            return f"{name} is not the file PyPI lists"
        expected.update(_expected_files(package, str(path)))
    found: set[str] = set()
    for root, dirs, files in os.walk(folder):
        rel_root = os.path.relpath(root, folder)
        if rel_root == _WHEELS:
            dirs[:] = []
            continue
        for name in dirs:
            if os.path.islink(os.path.join(root, name)):
                return "it holds a link"
        for name in files:
            rel = os.path.normpath(os.path.join(rel_root, name)).replace(os.sep, "/")
            if rel == ytdlp.OK_STAMP:
                continue
            full = os.path.join(root, name)
            if os.path.islink(full):
                return "it holds a link"
            if rel not in expected:
                return f"it holds a file its wheels do not: {rel[:80]}"
            with open(full, "rb") as fh:
                if hashlib.file_digest(fh, "sha256").hexdigest() != expected[rel]:
                    return f"{rel[:80]} is not the file its wheel holds"
            found.add(rel)
    missing = set(expected) - found
    if missing:
        return f"it lacks a file of its wheels: {sorted(missing)[0][:80]}"
    return ""


async def verified(copy: ytdlp.Copy, pypi=None) -> bool | None:
    """Whether a copy in the state volume may run: its files are its two
    wheels' and PyPI still lists those wheels, with their sha256, not
    yanked. A copy that fails is removed. None when PyPI could not be asked:
    the copy is not used this time, and asked about again later."""
    if copy.path is None:
        return True
    if copy.path in _verified:
        return _verified[copy.path]
    pypi = pypi or client()
    listed: dict[str, dict] = {}
    try:
        for package in (YT_DLP, EJS):
            index = await asyncio.wait_for(pypi.json(INDEX.format(project=package.project), _INDEX_CAP,
                                                     "application/vnd.pypi.simple.v1+json"), CHECK_TIMEOUT_S)
            listed.update({e["filename"]: e for e in index.get("files") or []
                           if isinstance(e, dict) and isinstance(e.get("filename"), str)})
    except Exception as exc:  # the network: the copy waits for a later import
        logger.info("yt-dlp %s in the state volume is not used now: PyPI could not be asked (%s)",
                    copy.version, exc)
        return None
    problem = await asyncio.to_thread(_copy_problem, copy, listed)
    if problem:
        logger.warning("yt-dlp %s in the state volume is removed: %s", copy.version, problem)
        await asyncio.to_thread(shutil.rmtree, copy.path, True)
    _verified[copy.path] = not problem
    return not problem


def forget_checks() -> None:
    _verified.clear()
