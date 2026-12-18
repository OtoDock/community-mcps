"""The asset archive: the CC0 HDRIs and props a 3D scene may load, and
cut_out's matting model. ``kit/assets.lock.json`` records every file of it
with its pinned sources, bytes, sha256 and license, and the Dockerfile
fetches the archive by its sha256. An entry's name is its path below the
folder it lands in; the archive holds it at lands_at less /app/, with
LICENSES/ and index.json at its root. The archive is never in git: the tests
that open it skip, saying why, when no archive is found
(VIDEO_TOOLS_ASSETS_ARCHIVE names one)."""

import gzip
import hashlib
import io
import json
import os
import re
import struct
import tarfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ENTRY = Path(__file__).resolve().parents[1]
LOCK = json.loads((ENTRY / "kit" / "assets.lock.json").read_text(encoding="utf-8"))
DOCKERFILE = (ENTRY / "Dockerfile").read_text(encoding="utf-8")
# The maintainer's scripts and records are no part of this entry: the tests
# that read them skip without them.
MAINTAINER = ENTRY.parent / "dev" / "video-tools"
CUTOUT = MAINTAINER / "cutout_model.json"
BUILDER = MAINTAINER / "build_assets.py"
# The archive: VIDEO_TOOLS_ASSETS_ARCHIVE, else the one in the work folder
# (VIDEO_TOOLS_ASSETS_WORK).
WORK = Path(os.environ.get("VIDEO_TOOLS_ASSETS_WORK") or Path.home() / ".cache" / "video-tools-assets")
BUILT = WORK / "build" / LOCK["archive"]["name"]

ENTRIES = LOCK["assets"] + LOCK["licenses"]
LICENSE_FILES = {e["name"] for e in LOCK["licenses"]}
ROOTS = ("assets/", "models/", "LICENSES/")
INDEX = "index.json"
HEX64 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"/[0-9a-f]{40}/")
MIXAMO = re.compile(r"mixamo|soldier|xbot|michelle", re.IGNORECASE)
# The hosts a source may come from: two pin a commit in the path, and Poly
# Haven's files are pinned by their sha256 alone.
HOSTS = {"raw.githubusercontent.com", "huggingface.co", "dl.polyhaven.org"}
MODNET = {"bytes": 25888640, "sha256": "07c308cf0fc7e6e8b2065a12ed7fc07e1de8febb7dc7839d7b7f15dd66584df9"}


def _name_ok(name: str) -> bool:
    parts = name.split("/")
    return ((name == INDEX or name.startswith(ROOTS)) and not name.startswith("/")
            and "\\" not in name and ".." not in parts and "" not in parts)


def _member(entry: dict) -> str:
    path = entry["lands_at"].removeprefix("/app/")
    return path.removeprefix("assets/") if path.startswith("assets/LICENSES/") else path


MEMBERS = [_member(e) for e in ENTRIES]


def _pins(entry: dict) -> list[tuple[str, int, str]]:
    """Each fetched file of an entry: its URL, bytes and sha256."""
    if "text" in entry:
        return []
    if "parts" in entry:
        return ([(entry["source"], entry["source_bytes"], entry["source_sha256"])]
                + [(p["source"], p["bytes"], p["sha256"]) for p in entry["parts"]])
    return [(entry["source"], entry["bytes"], entry["sha256"])]


def test_every_file_names_a_pinned_source_its_bytes_and_sha256():
    for e in ENTRIES:
        assert e["name"], e
        if "text" in e:
            assert "source" not in e and e["kind"] == "license", e["name"]
        for url, size, digest in _pins(e):
            assert urlsplit(url).scheme in ("https", "http") and urlsplit(url).netloc, e["name"]
            assert HEX64.fullmatch(digest) and isinstance(size, int) and size > 0, url
        assert HEX64.fullmatch(e["sha256"]), e["name"]
        assert isinstance(e["bytes"], int) and e["bytes"] > 0, e["name"]


def test_a_source_is_a_lasting_url_not_a_signed_link():
    for e in ENTRIES:
        for source, _, _ in _pins(e):
            url = urlsplit(source)
            assert url.netloc in HOSTS, source
            assert not url.query and not url.fragment, source
            if url.netloc != "dl.polyhaven.org":
                assert COMMIT.search(url.path), f"{source} names no commit"


def test_a_file_made_from_parts_is_a_glb_and_says_how():
    packed = [e for e in LOCK["assets"] if "parts" in e]
    assert packed
    for e in packed:
        assert e["kind"] == "model" and e["name"].endswith(".glb"), e["name"]
        assert e["source"].endswith(".gltf") and e["made"].strip(), e["name"]


def test_every_asset_has_an_allowed_license_and_its_evidence():
    assert LOCK["licenses_allowed"] == ["CC0-1.0", "Apache-2.0"]
    for e in LOCK["assets"]:
        assert e["license"] in LOCK["licenses_allowed"], e["name"]
        evidence = e["license_evidence"]
        assert urlsplit(evidence["url"]).scheme in ("https", "http"), e["name"]
        assert evidence["quote"].strip(), e["name"]
        assert e["credit"].strip(), e["name"]
        assert e["license_file"] in LICENSE_FILES, e["name"]


def test_the_matting_model_is_the_only_file_that_is_not_cc0():
    assert [e["name"] for e in LOCK["assets"] if e["license"] != "CC0-1.0"] == ["modnet.onnx"]


def test_no_file_is_mixamo():
    for e in ENTRIES:
        said = " ".join(str(e.get(k, "")) for k in ("name", "source", "source_page", "title", "credit"))
        said += " ".join(url for url, _, _ in _pins(e))
        assert not MIXAMO.search(said), e["name"]


def test_names_are_unique_and_stay_beneath_the_archive_roots():
    for key in ("name", "lands_at"):
        values = [e[key] for e in ENTRIES]
        assert len(set(values)) == len(values), key
    for path in MEMBERS:
        assert path != INDEX and _name_ok(path), path


def test_lands_at_is_where_the_image_puts_each_file():
    for e in ENTRIES:
        cut_out = e["kind"] == "ml-model" or e["name"] == "modnet.LICENSE.txt"
        assert e["lands_at"] == ("/app/models/" if cut_out else "/app/assets/") + e["name"], e["name"]
    assert "WORKDIR /app\n" in DOCKERFILE
    assert "&& mv /out/LICENSES /out/index.json /out/assets/\n" in DOCKERFILE
    own = DOCKERFILE.index("COPY models/ models/\n")
    assert DOCKERFILE.index("COPY --from=assets /out/assets/ assets/\n") > own
    assert DOCKERFILE.index("COPY --from=assets /out/models/ models/\n") > own


def test_the_whole_archive_and_the_kit_fit_the_ceiling_one_page_is_served_of_them():
    """A scene counts none of the archive's files: the page's route serves
    them as the kit's, under one ceiling for a page. A page that showed
    every model and HDRI of the archive, with every file of the kit, is
    still well under it."""
    import motion
    from motion_engine import page as page_mod
    lib = page_mod.kit_lib()
    if lib is None:
        pytest.skip("the kit is not built: cd kit && npm ci --ignore-scripts && node build.mjs")
    shown = sum(e["bytes"] for e in LOCK["assets"] if e["lands_at"].startswith("/app/assets/"))
    kit = sum(path.stat().st_size for path in page_mod.kit().files.values())
    assert shown > 5e6 and kit > 5e6
    assert shown + kit < motion._KIT_MAX_BYTES / 2


def test_the_dockerfile_fetches_the_archive_the_lock_names():
    archive = LOCK["archive"]
    url = re.search(r"^ARG VT_ASSETS_URL=(\S+)$", DOCKERFILE, re.MULTILINE)
    add = re.search(r"^ADD --checksum=sha256:(\S+) \$\{VT_ASSETS_URL\} /assets\.tar\.gz$", DOCKERFILE, re.MULTILINE)
    assert url and add
    assert url.group(1) == archive["url"]
    assert add.group(1) == archive["sha256"]
    assert HEX64.fullmatch(archive["sha256"]) and archive["bytes"] > 0
    assert archive["url"].endswith("/" + archive["name"])
    assert LOCK["version"] in archive["name"]


def test_the_matting_model_is_the_file_cut_out_checks():
    modnet = next(e for e in LOCK["assets"] if e["kind"] == "ml-model")
    assert {k: modnet[k] for k in MODNET} == MODNET
    assert modnet["name"] == "modnet.onnx" and modnet["lands_at"] == "/app/models/modnet.onnx"
    assert modnet["license"] == "Apache-2.0"
    assert modnet["license_file"] == "modnet.LICENSE.txt"


@pytest.mark.skipif(not CUTOUT.is_file(), reason=f"no {CUTOUT}: the maintainer's records are not beside this entry")
def test_the_matting_model_agrees_with_the_cut_out_record():
    record = json.loads(CUTOUT.read_text(encoding="utf-8"))
    modnet = next(e for e in LOCK["assets"] if e["kind"] == "ml-model" and e["name"] == record["file"])
    for key in ("source", "bytes", "sha256", "license"):
        assert modnet[key] == record[key], key


# The built archive.

@pytest.fixture(scope="module")
def archive() -> bytes:
    path = Path(os.environ.get("VIDEO_TOOLS_ASSETS_ARCHIVE") or BUILT)
    if not path.is_file():
        pytest.skip(f"no archive at {path}: set VIDEO_TOOLS_ASSETS_ARCHIVE to a copy of it")
    return path.read_bytes()


@pytest.fixture(scope="module")
def members(archive) -> dict[str, tuple[tarfile.TarInfo, bytes]]:
    out = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for m in tar.getmembers():
            assert m.name not in out, m.name
            out[m.name] = (m, tar.extractfile(m).read() if m.isreg() else b"")
    return out


def test_the_archive_is_the_one_the_lock_names(archive):
    assert len(archive) == LOCK["archive"]["bytes"]
    assert hashlib.sha256(archive).hexdigest() == LOCK["archive"]["sha256"]


def test_the_archive_carries_no_time_and_no_owner(archive, members):
    header = gzip.GzipFile(fileobj=io.BytesIO(archive))
    header.read(1)
    assert header.mtime == 0
    assert list(members) == sorted(members)
    for name, (m, _) in members.items():
        assert (m.mtime, m.uid, m.gid, m.uname, m.gname, m.mode) == (0, 0, 0, "", "", 0o644), name


def test_every_member_is_a_plain_file_beneath_the_roots(members):
    for name, (m, _) in members.items():
        assert m.isreg(), name
        assert _name_ok(name), name


def test_every_member_matches_the_lock(members):
    assert set(members) == set(MEMBERS) | {INDEX}
    by_path = dict(zip(MEMBERS, ENTRIES))
    for path, (_, body) in members.items():
        if path != INDEX:
            assert len(body) == by_path[path]["bytes"], path
            assert hashlib.sha256(body).hexdigest() == by_path[path]["sha256"], path


def test_the_index_inside_is_the_lock_without_its_archive_block(members):
    index = json.loads(members[INDEX][1].decode("utf-8"))
    assert index["assets"] == LOCK["assets"]
    assert index == {k: v for k, v in LOCK.items() if k != "archive"}


def test_every_model_is_one_glb_that_holds_all_its_bytes(members):
    models = [_member(e) for e in LOCK["assets"] if e["kind"] == "model"]
    assert len(models) >= 25
    for path in models:
        body = members[path][1]
        magic, version, length = struct.unpack_from("<4sII", body, 0)
        size, kind = struct.unpack_from("<I4s", body, 12)
        assert (magic, version, length, kind) == (b"glTF", 2, len(body), b"JSON"), path
        doc = json.loads(body[20:20 + size])
        for item in doc.get("buffers", []) + doc.get("images", []):
            assert "uri" not in item or item["uri"].startswith("data:"), f"{path}: {item}"


def test_every_hdri_is_a_radiance_file(members):
    hdris = sorted(n for n in members if n.startswith("assets/hdri/"))
    assert hdris == sorted(_member(e) for e in LOCK["assets"] if e["kind"] == "hdri")
    assert len(hdris) == 6
    for name in hdris:
        assert name.endswith(".hdr") and members[name][1].startswith(b"#?RADIANCE"), name



def _builder():
    """The maintainer's script that builds the archive, loaded as a module."""
    import importlib.util
    if not BUILDER.is_file():
        pytest.skip(f"no {BUILDER}: the maintainer's scripts are not beside this entry")
    spec = importlib.util.spec_from_file_location("build_assets", BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _refused(edit) -> str:
    import copy
    builder = _builder()
    lock = copy.deepcopy(LOCK)
    edit(lock)
    with pytest.raises(SystemExit) as stopped:
        builder.check_lock(lock, ENTRY / "no-such-record.json")
    return str(stopped.value)


def test_the_builder_takes_todays_lock():
    _builder().check_lock(LOCK, ENTRY / "no-such-record.json")


def test_the_builder_refuses_a_license_off_the_list():
    def edit(lock):
        lock["assets"][0]["license"] = "CC-BY-NC-4.0"
    assert "is not one of" in _refused(edit)


def test_the_builder_refuses_mixamo_by_any_name():
    def edit(lock):
        lock["assets"][0]["title"] = "Xbot, a rigged figure"
    assert "Mixamo's assets are never shipped" in _refused(edit)


def test_the_builder_refuses_a_name_that_leaves_the_archives_roots():
    def edit(lock):
        entry = lock["assets"][0]
        entry["name"] = "../outside.hdr"
        entry["lands_at"] = "/app/assets/../outside.hdr"
    assert "not a name the archive may hold" in _refused(edit)


def test_the_builder_refuses_a_file_from_parts_that_is_not_a_glb():
    def edit(lock):
        entry = next(e for e in lock["assets"] if "parts" in e)
        entry["name"] = entry["name"][:-4] + ".gltf"
        entry["lands_at"] = entry["lands_at"][:-4] + ".gltf"
    assert "a file packed from parts is a .glb" in _refused(edit)


def test_the_image_holds_every_kit_file_a_scenes_page_loads():
    """The page holds vt-scene.js, its labels' scripts and what vt-scene.js
    imports by the route; the image copies the kit file by file."""
    render = (ENTRY / "motion_engine" / "scene_render.py").read_text(encoding="utf-8")
    named = set(re.findall(r'KIT_DIR / "([\w.-]+\.js)"', render))
    named.update(re.findall(r'"((?:templates/)?[\w.-]+\.js)"', re.search(r"_LABEL_SCRIPTS = \(([^)]*)\)", render)[1]))
    named.update(re.findall(r"/__kit__/((?:templates/)?[\w.-]+\.js)", (ENTRY / "kit" / "vt-scene.js").read_text(encoding="utf-8")))
    copied = [line.split()[1:-1] for line in DOCKERFILE.splitlines() if line.startswith("COPY kit/")]
    held = {src for sources in copied for src in sources}
    assert {"vt-look.js", "vt-scene.js", "templates/callout.js"} <= named
    for name in named:
        assert f"kit/{name}" in held or f"kit/{name.split('/')[0]}/" in held, name
