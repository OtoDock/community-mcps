"""yt-dlp updates itself: a fake PyPI (its index, its provenance, its files)
and wheels of a stand-in yt-dlp that answers the self-test. One test per
check that must hold before a release is installed, the fallback to the
image's copy, and the daily and forced looks."""

import asyncio
import base64
import hashlib
import io
import json
import os
import stat
import zipfile

import pytest

import shared
from ingest import ytdlp, ytdlp_update
from ingest.ytdlp_update import EJS, YT_DLP

# Every scratch folder a check or a test makes is gone when the test ends.
pytestmark = pytest.mark.usefixtures("scratch_homes")

NOW = 1_800_000_000.0
DAY = 86400.0

_MAIN = '''
import sys
VERSION = {version!r}
def main():
    args = sys.argv[1:]
    if "--version" in args:
        print(VERSION)
        return 0
    if {broken!r}:
        print("Traceback: the extractor is broken", file=sys.stderr)
        return 1
    url = args[-1]
    print("html5 " + url.rsplit("/", 1)[0] + "/clip.mp4")
    return 0
if __name__ == "__main__":
    sys.exit(main())
'''


def _stamp(age_days: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(NOW - age_days * DAY, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _wheel(package, version: str, *, ejs: str | None = "0.9.0", broken: bool = False,
           says: str | None = None, extra: dict | None = None, links: tuple = ()) -> bytes:
    buf = io.BytesIO()
    info = f"{package.wheel}-{version}.dist-info"
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{package.top}/__init__.py", "")
        if package is YT_DLP:
            z.writestr("yt_dlp/__main__.py", _MAIN.format(version=says or version, broken=broken))
            z.writestr(f"{package.wheel}-{version}.data/data/share/man/man1/yt-dlp.1", "man page")
        requires = f"Requires-Dist: yt-dlp-ejs=={ejs}; extra == 'default'\n" if ejs and package is YT_DLP else ""
        z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.4\nName: {package.project}\nVersion: {version}\n"
                                       f"Requires-Dist: requests<3; extra == 'default'\n{requires}")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        for name, data in (extra or {}).items():
            z.writestr(name, data)
        for name in links:
            entry = zipfile.ZipInfo(name)
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(entry, "/etc/passwd")
    return buf.getvalue()


class FakePyPI:
    """PyPI as the updater reads it. ``add`` publishes a wheel; a test then
    bends one fact of the answer."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.index: dict[str, list[dict]] = {YT_DLP.project: [], EJS.project: []}
        self.provenance: dict[str, dict] = {}
        self.asked: list[str] = []

    def add(self, package, version: str, *, age_days: float = 10, data: bytes | None = None,
            yanked=False, requires_python: str | None = ">=3.11", filename: str | None = None, **wheel):
        data = data if data is not None else _wheel(package, version, **wheel)
        filename = filename or f"{package.wheel}-{version}-py3-none-any.whl"
        sha = hashlib.sha256(data).hexdigest()
        url = f"https://files.pythonhosted.org/packages/ab/cd/{filename}"
        entry = {"filename": filename, "hashes": {"sha256": sha}, "upload-time": _stamp(age_days),
                 "yanked": yanked, "requires-python": requires_python, "url": url, "size": len(data),
                 "provenance": f"https://pypi.org/integrity/{package.project}/{version}/{filename}/provenance"}
        self.index[package.project].append(entry)
        self.files[url] = data
        self.provenance[entry["provenance"]] = self.bundle(package.repository, package.workflow, filename, sha)
        return entry

    @staticmethod
    def bundle(repository, workflow, filename, sha, *, kind="GitHub",
               predicate="https://docs.pypi.org/attestations/publish/v1") -> dict:
        statement = {"_type": "https://in-toto.io/Statement/v1", "predicateType": predicate,
                     "subject": [{"name": filename, "digest": {"sha256": sha}}]}
        return {"version": 1, "attestation_bundles": [{
            "publisher": {"kind": kind, "repository": repository, "workflow": workflow, "environment": None},
            "attestations": [{"version": 1, "verification_material": {}, "envelope": {
                "statement": base64.b64encode(json.dumps(statement).encode()).decode(), "signature": "sig"}}],
        }]}

    async def json(self, url: str, cap: int, accept: str) -> dict:
        self.asked.append(url)
        for project, files in self.index.items():
            if url == f"https://pypi.org/simple/{project}/":
                return {"meta": {"api-version": "1.4"}, "name": project, "files": files}
        if url in self.provenance:
            return self.provenance[url]
        raise ytdlp_update.Refused(f"PyPI answered 404 for {url}")

    async def download(self, url: str, path: str, cap: int) -> str:
        self.asked.append(url)
        data = self.files[url]
        if len(data) > cap:
            raise ytdlp_update.Refused("the wheel is larger than a yt-dlp wheel can be")
        with open(path, "xb") as fh:
            fh.write(data)
        return hashlib.sha256(data).hexdigest()


@pytest.fixture
def state(tmp_path, monkeypatch):
    """An empty state volume, and an image whose own yt-dlp is 2026.10.21."""
    monkeypatch.setattr(shared, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(ytdlp, "image_copy", lambda: ytdlp.Copy("2026.10.21"))
    ytdlp.forget_tests()
    yield tmp_path / "state" / "ytdlp"
    ytdlp.forget_tests()


@pytest.fixture
def pypi(monkeypatch):
    fake = FakePyPI()
    fake.add(EJS, "0.9.0")
    monkeypatch.setattr(ytdlp_update, "client", lambda: fake)
    return fake


def _check(pypi, **kwargs) -> str:
    return asyncio.run(ytdlp_update.check(pypi=pypi, now=kwargs.pop("now", NOW), **kwargs))


def _installed(state) -> list[str]:
    return sorted(c.version for c in ytdlp.volume_copies())


# --- the whole path ---------------------------------------------------------------


def test_a_newer_release_is_installed_beside_the_images_copy(state, pypi):
    pypi.add(YT_DLP, "2026.11.23")
    line = _check(pypi)
    assert line == "yt-dlp 2026.11.23 was installed in the state volume"
    copy = ytdlp.volume_copies()[0]
    assert copy == ytdlp.Copy("2026.11.23", str(state / "2026.11.23"))
    assert sorted(os.listdir(copy.path)) == [".ok", ".wheels", "yt_dlp", "yt_dlp-2026.11.23.dist-info",
                                             "yt_dlp_ejs", "yt_dlp_ejs-0.9.0.dist-info"]
    assert sorted(os.listdir(state / "2026.11.23" / ".wheels")) == [
        "yt_dlp-2026.11.23-py3-none-any.whl", "yt_dlp_ejs-0.9.0-py3-none-any.whl"]
    stamp = json.loads((state / "2026.11.23" / ".ok").read_text())
    assert stamp["version"] == "2026.11.23" and stamp["ejs"] == "0.9.0" and len(stamp["sha256"]) == 2
    assert ytdlp.candidates() == [copy, ytdlp.Copy("2026.10.21")], "the newer copy first, the image's last"
    assert asyncio.run(ytdlp.usable()) == copy
    assert not [n for n in os.listdir(state) if n.startswith(".incoming")]
    assert json.loads((state / "state.json").read_text())["result"] == line


def test_the_child_runs_the_volumes_copy_and_not_the_images(state, pypi, home):
    pypi.add(YT_DLP, "2026.11.23")
    _check(pypi)
    copy = ytdlp.volume_copies()[0]
    said = asyncio.run(ytdlp.run(copy, home, ["--version"], "http://127.0.0.1/", timeout=60))
    assert said.stdout.strip() == "2026.11.23", "PYTHONPATH puts the copy before the image's package"


def test_what_a_cut_install_left_goes_at_the_next_check(state, pypi):
    """A restart or a timeout during an install can leave its folder: the
    next check removes it first, even when it installs nothing."""
    (state / ".incoming-0123456789ab" / "yt_dlp").mkdir(parents=True)
    assert _check(pypi).startswith("yt-dlp is up to date")
    assert not [n for n in os.listdir(state) if n.startswith(".incoming")]


def test_the_newest_release_that_may_be_installed_wins(state, pypi):
    pypi.add(YT_DLP, "2026.10.26")
    pypi.add(YT_DLP, "2026.11.23")
    pypi.add(YT_DLP, "2026.11.2")
    assert "2026.11.23 was installed" in _check(pypi)


# --- each check -------------------------------------------------------------------


def test_a_release_younger_than_two_days_waits(state, pypi):
    pypi.add(YT_DLP, "2026.11.23")
    pypi.add(YT_DLP, "2026.12.6", age_days=1.9)
    assert "2026.11.23 was installed" in _check(pypi)
    assert _installed(state) == ["2026.11.23"]


def test_two_days_old_to_the_second_is_old_enough(state, pypi):
    pypi.add(YT_DLP, "2026.12.6", age_days=2.0)
    assert "2026.12.6 was installed" in _check(pypi)


def test_nothing_old_enough_means_up_to_date(state, pypi):
    pypi.add(YT_DLP, "2026.12.6", age_days=0.5)
    assert _check(pypi) == "yt-dlp is up to date: PyPI has no newer release that is two days old"
    assert _installed(state) == []


@pytest.mark.parametrize("version", ["2026.12.6.3813.dev0", "2026.12.6rc1", "2026.12.6.post1", "2026.12.6a1",
                                     "2026.12", "v2026.12.6", "9999!2026.12.6", "2026.12.6+local"])
def test_a_nightly_or_a_pre_release_is_never_installed(state, pypi, version):
    pypi.add(YT_DLP, version)
    assert "up to date" in _check(pypi)
    assert _installed(state) == []


def test_a_yanked_release_is_skipped(state, pypi):
    pypi.add(YT_DLP, "2026.11.23", yanked="broken extractor")
    assert "up to date" in _check(pypi)


@pytest.mark.parametrize("spec", [">=3.99", ">=4.0", "<3.13", "~=3.11", ">=3.11,<3.13"])
def test_a_release_for_another_python_is_skipped(state, pypi, spec):
    pypi.add(YT_DLP, "2026.11.23", requires_python=spec)
    assert "up to date" in _check(pypi)


def test_a_release_no_newer_than_what_the_tool_has_is_skipped(state, pypi):
    pypi.add(YT_DLP, "2026.10.21")
    pypi.add(YT_DLP, "2026.8.19")
    assert "up to date" in _check(pypi)
    assert pypi.asked == ["https://pypi.org/simple/yt-dlp/"], "nothing was fetched for them"


def test_only_a_pure_wheel_counts(state, pypi):
    pypi.add(YT_DLP, "2026.11.23", filename="yt_dlp-2026.11.23.tar.gz")
    pypi.add(YT_DLP, "2026.11.24", filename="yt_dlp-2026.11.24-cp313-cp313-linux_x86_64.whl")
    assert "up to date" in _check(pypi)


def test_a_file_that_is_not_on_pypis_file_host_is_skipped(state, pypi):
    entry = pypi.add(YT_DLP, "2026.11.23")
    entry["url"] = entry["url"].replace("files.pythonhosted.org", "files.pythonhosted.org.evil.example")
    assert "up to date" in _check(pypi)
    entry["url"] = "http://files.pythonhosted.org/packages/x.whl"
    assert "up to date" in _check(pypi, now=NOW + 2 * DAY)


@pytest.mark.parametrize("bend", [
    lambda b: b["publisher"].update(repository="evil/yt-dlp"),
    lambda b: b["publisher"].update(repository="yt-dlp/yt-dlp-nightly-builds"),
    lambda b: b["publisher"].update(workflow="build.yml"),
    lambda b: b["publisher"].update(kind="GitLab"),
    lambda b: b.update(publisher=None),
    lambda b: b.update(attestations=[]),
    lambda b: b["attestations"][0]["envelope"].update(statement="not base64 !!"),
    lambda b: b["attestations"][0]["envelope"].update(statement=base64.b64encode(b"[1, 2]").decode()),
])
def test_a_wheel_whose_publisher_is_not_the_projects_own_is_refused(state, pypi, bend):
    entry = pypi.add(YT_DLP, "2026.11.23")
    bend(pypi.provenance[entry["provenance"]]["attestation_bundles"][0])
    line = _check(pypi)
    assert line == ("yt-dlp was not updated: PyPI names no publisher yt-dlp/yt-dlp (release.yml) for "
                    "yt_dlp-2026.11.23-py3-none-any.whl")
    assert _installed(state) == []
    assert entry["url"] not in pypi.asked, "the wheel was not even downloaded"


@pytest.mark.parametrize("kwargs", [
    {"filename": "yt_dlp-2026.11.22-py3-none-any.whl"}, {"sha": "0" * 64},
    {"predicate": "https://slsa.dev/provenance/v1"},
])
def test_an_attestation_of_another_file_is_no_proof(state, pypi, kwargs):
    entry = pypi.add(YT_DLP, "2026.11.23")
    facts = {"filename": entry["filename"], "sha": entry["hashes"]["sha256"]}
    predicate = kwargs.pop("predicate", "https://docs.pypi.org/attestations/publish/v1")
    facts.update(kwargs)
    pypi.provenance[entry["provenance"]] = pypi.bundle("yt-dlp/yt-dlp", "release.yml", facts["filename"],
                                                       facts["sha"], predicate=predicate)
    assert "PyPI names no publisher" in _check(pypi)
    assert _installed(state) == []


def test_no_provenance_at_all_is_refused(state, pypi):
    entry = pypi.add(YT_DLP, "2026.11.23")
    del pypi.provenance[entry["provenance"]]
    assert _check(pypi).startswith("yt-dlp was not updated: PyPI answered 404")
    pypi.provenance[entry["provenance"]] = {"version": 1, "attestation_bundles": []}
    assert "PyPI names no publisher" in _check(pypi, now=NOW + 2 * DAY)
    assert _installed(state) == []


def test_the_provenance_is_asked_where_pypi_keeps_it_not_where_the_index_says(state, pypi):
    entry = pypi.add(YT_DLP, "2026.11.23")
    good = entry["provenance"]
    entry["provenance"] = "https://evil.example/provenance"
    pypi.provenance["https://evil.example/provenance"] = pypi.provenance[good]
    assert "was installed" in _check(pypi)
    assert good in pypi.asked and "https://evil.example/provenance" not in pypi.asked


def test_bytes_with_another_sha256_are_refused(state, pypi):
    entry = pypi.add(YT_DLP, "2026.11.23")
    pypi.files[entry["url"]] = _wheel(YT_DLP, "2026.11.23", extra={"yt_dlp/evil.py": "print('owned')"})
    line = _check(pypi)
    assert line == "yt-dlp was not updated: the yt-dlp wheel's sha256 is not the one PyPI lists"
    assert _installed(state) == [] and not [n for n in os.listdir(state) if n.startswith(".incoming")]


def test_the_ejs_it_pins_is_held_to_the_same_checks(state, pypi):
    pypi.add(YT_DLP, "2026.11.23", ejs="0.9.1")
    assert _check(pypi) == "yt-dlp was not updated: yt-dlp-ejs 0.9.1 is not on PyPI as a wheel"
    young = pypi.add(EJS, "0.9.1", age_days=1)
    assert "yt-dlp-ejs 0.9.1 is not installed: it is less than two days old" in _check(
        pypi, now=NOW + 700, forced=True)
    young["upload-time"] = _stamp(10)
    young["yanked"] = True
    assert "yt-dlp-ejs 0.9.1 is not installed: it was yanked" in _check(pypi, now=NOW + 1400, forced=True)
    young["yanked"] = False
    pypi.provenance[young["provenance"]]["attestation_bundles"][0]["publisher"]["repository"] = "yt-dlp/yt-dlp"
    assert "PyPI names no publisher yt-dlp/ejs (release.yml)" in _check(pypi, now=NOW + 2100, forced=True)
    pypi.provenance[young["provenance"]]["attestation_bundles"][0]["publisher"]["repository"] = "yt-dlp/ejs"
    pypi.files[young["url"]] = _wheel(EJS, "0.9.1", extra={"yt_dlp_ejs/evil.py": ""})
    assert "the yt-dlp-ejs wheel's sha256 is not the one PyPI lists" in _check(pypi, now=NOW + 2800, forced=True)
    assert _installed(state) == []


@pytest.mark.parametrize("metadata", [
    "", "Requires-Dist: yt-dlp-ejs>=0.9.0; extra == 'default'\n",
    "Requires-Dist: yt-dlp-ejs==0.9.0; extra == 'default'\nRequires-Dist: yt-dlp-ejs==0.8.0; extra == 'pin'\n",
    "Requires-Dist: yt-dlp-ejs==../../evil; extra == 'default'\n",
])
def test_a_ytdlp_that_names_no_single_ejs_is_refused(state, pypi, metadata):
    data = _wheel(YT_DLP, "2026.11.23", ejs=None,
                  extra={"yt_dlp-2026.11.23.dist-info/METADATA2": ""})
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as dst:
        for item in src.infolist():
            body = src.read(item)
            if item.filename.endswith("/METADATA"):
                body = body + metadata.encode()
            dst.writestr(item, body)
    pypi.add(YT_DLP, "2026.11.23", data=buf.getvalue())
    assert _check(pypi) == "yt-dlp was not updated: yt-dlp 2026.11.23 names no single yt-dlp-ejs version"
    assert _installed(state) == []


@pytest.mark.parametrize(("extra", "links"), [
    ({"../evil.py": "x"}, ()), ({"yt_dlp/../../evil.py": "x"}, ()), ({"/etc/cron.d/evil": "x"}, ()),
    ({"yt_dlp\\evil.py": "x"}, ()), ({"evil/__init__.py": "x"}, ()), ({"yt_dlp_ejs/__init__.py": "x"}, ()),
    ({"sitecustomize.py": "x"}, ()), ({"yt_dlp.pth": "import os"}, ()), ({"yt_dlp//evil.py": "x"}, ()),
    ({"other-1.0.dist-info/METADATA": "x"}, ()), ({}, ("yt_dlp/link",)),
])
def test_a_wheel_that_unpacks_anything_but_its_own_package_is_refused(state, pypi, extra, links):
    pypi.add(YT_DLP, "2026.11.23", extra=extra, links=links)
    line = _check(pypi)
    assert line.startswith("yt-dlp was not updated: the yt-dlp wheel holds"), line
    assert _installed(state) == [] and not (state.parent / "evil.py").exists()
    assert not [n for n in os.listdir(state) if n.startswith(".incoming")]


def test_a_wheel_past_the_unpack_caps_is_refused(state, pypi, monkeypatch):
    monkeypatch.setattr(ytdlp_update, "_UNPACK_FILES", 5)
    pypi.add(YT_DLP, "2026.11.23", extra={f"yt_dlp/m{i}.py": "" for i in range(6)})
    assert "the yt-dlp wheel is larger than it can be" in _check(pypi)
    monkeypatch.setattr(ytdlp_update, "_UNPACK_FILES", 6000)
    monkeypatch.setattr(ytdlp_update, "_UNPACK_CAP", 1000)
    pypi.add(YT_DLP, "2026.11.24", extra={"yt_dlp/big.py": "#" * 5000})
    assert "the yt-dlp wheel is larger than it can be" in _check(pypi, now=NOW + 2 * DAY)
    assert _installed(state) == []


def test_a_wheel_with_no_package_in_it_is_refused(state, pypi):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("yt_dlp-2026.11.23.dist-info/METADATA", "Name: yt-dlp\n")
    pypi.add(YT_DLP, "2026.11.23", data=buf.getvalue())
    assert "the yt-dlp wheel holds no yt_dlp package" in _check(pypi)


def test_a_copy_that_fails_its_self_test_is_not_installed(state, pypi):
    pypi.add(YT_DLP, "2026.11.23", broken=True)
    line = _check(pypi)
    assert line.startswith("yt-dlp was not updated: yt-dlp 2026.11.23 is not installed: its dry run of the test page")
    assert _installed(state) == []
    assert asyncio.run(ytdlp.usable()) == ytdlp.Copy("2026.10.21"), "the image's copy runs"


def test_a_copy_that_says_another_version_is_not_installed(state, pypi):
    pypi.add(YT_DLP, "2026.11.23", says="2026.11.22")
    assert "it says version '2026.11.22', not 2026.11.23" in _check(pypi)
    assert _installed(state) == []


def test_a_copy_that_prints_its_version_with_zeros_is_the_same_version(state, pypi):
    pypi.add(YT_DLP, "2026.12.6", says="2026.12.06")
    assert "2026.12.6 was installed" in _check(pypi)


# --- when it looks ------------------------------------------------------------------


def test_one_look_a_day(state, pypi):
    pypi.add(YT_DLP, "2026.11.23", age_days=1)
    assert "up to date" in _check(pypi)
    asked = len(pypi.asked)
    assert _check(pypi, now=NOW + 0.99 * DAY) == ""
    assert len(pypi.asked) == asked, "no second look within a day"
    assert "was installed" in _check(pypi, now=NOW + DAY)


def test_a_failed_import_looks_at_once_but_not_every_time(state, pypi):
    assert "up to date" in _check(pypi)
    asked = len(pypi.asked)
    assert _check(pypi, now=NOW + 599, forced=True) == ""
    assert len(pypi.asked) == asked
    assert "up to date" in _check(pypi, now=NOW + 600, forced=True)
    assert len(pypi.asked) == asked + 1


def test_the_look_is_recorded_before_pypi_is_asked(state, monkeypatch):
    class Down:
        async def json(self, url, cap, accept):
            assert json.loads((state / "state.json").read_text())["checked_at"] == NOW
            raise OSError("network is down")
    line = _check(Down())
    assert line == "yt-dlp was not updated: OSError: network is down"
    assert _check(Down(), now=NOW + 60) == "", "a failing network is not asked at every import"


def test_a_clock_set_back_does_not_stop_the_looks(state, pypi):
    assert "up to date" in _check(pypi, now=NOW + 400 * DAY)
    assert "up to date" in _check(pypi, now=NOW)


def test_a_check_that_hangs_ends(state, monkeypatch):
    class Hangs:
        async def json(self, url, cap, accept):
            await asyncio.sleep(3600)
    monkeypatch.setattr(ytdlp_update, "CHECK_TIMEOUT_S", 0.2)
    assert _check(Hangs()) == "yt-dlp was not updated: the check did not end in time"


# --- the copies -----------------------------------------------------------------------


def _plant(state, version, *, ok=True, broken=False):
    folder = state / version
    (folder / "yt_dlp").mkdir(parents=True)
    (folder / "yt_dlp" / "__init__.py").write_text("")
    (folder / "yt_dlp" / "__main__.py").write_text(_MAIN.format(version=version, broken=broken))
    if ok:
        (folder / ".ok").write_text("{}")
    return folder


def test_only_stamped_version_folders_are_copies(state):
    _plant(state, "2026.11.23")
    _plant(state, "2026.11.24", ok=False)
    _plant(state, "not-a-version")
    _plant(state, "2026.12.6.3813.dev0")
    (state / ".incoming-abc").mkdir()
    assert [c.version for c in ytdlp.volume_copies()] == ["2026.11.23"]


def test_an_older_copy_in_the_volume_never_runs_before_the_images(state):
    _plant(state, "2026.8.19")
    assert ytdlp.candidates() == [ytdlp.Copy("2026.10.21")]


@pytest.fixture
def trusted(monkeypatch):
    """Copies planted by hand pass the volume's check: the tests of pruning
    and of the self-test's fallback are about those alone."""
    async def yes(copy, pypi=None):
        return True
    monkeypatch.setattr(ytdlp_update, "verified", yes)


def test_the_last_two_copies_are_kept(state, pypi, trusted):
    for version in ("2026.10.26", "2026.11.2"):
        _plant(state, version)
    (state / ".incoming-dead").mkdir()
    pypi.add(YT_DLP, "2026.11.23")
    assert "was installed" in _check(pypi)
    assert _installed(state) == ["2026.11.2", "2026.11.23"]
    assert not (state / ".incoming-dead").exists()


def test_a_copy_that_stopped_working_falls_back_to_the_next_and_then_the_images(state, trusted):
    _plant(state, "2026.11.23")
    _plant(state, "2026.12.6", broken=True)
    assert asyncio.run(ytdlp.usable()).version == "2026.11.23"
    (state / "2026.11.23" / "yt_dlp" / "__main__.py").write_text("raise SystemExit(3)")
    ytdlp.forget_tests()
    assert asyncio.run(ytdlp.usable()) == ytdlp.Copy("2026.10.21")


def test_a_copy_is_tested_once_per_process(state, monkeypatch, trusted):
    _plant(state, "2026.11.23")
    runs = []
    real = ytdlp.self_test

    async def counting(copy):
        runs.append(copy.version)
        return await real(copy)
    monkeypatch.setattr(ytdlp, "self_test", counting)
    for _ in range(3):
        assert asyncio.run(ytdlp.usable()).version == "2026.11.23"
    assert runs == ["2026.11.23"]


def test_no_ytdlp_at_all_says_so(state, monkeypatch):
    monkeypatch.setattr(ytdlp, "image_copy", lambda: None)
    with pytest.raises(RuntimeError, match="not installed"):
        asyncio.run(ytdlp.usable())


@pytest.mark.parametrize(("text", "key"), [
    ("2026.12.6", (2026, 12, 6)), ("2026.12.06", (2026, 12, 6)), ("2026.10.21", (2026, 10, 21)),
    ("2025.06.09.1", (2025, 6, 9, 1)), ("2026.12.6.dev0", None), ("2026.12", None), ("", None),
    ("2026.12.6 ", None), ("2026.12.6\n", None), ("../2026.12.6", None), (None, None), ("2026.123.6", None),
])
def test_a_version_is_three_or_four_numbers(text, key):
    assert ytdlp.version_key(text) == key


# --- the real PyPI, when a variable asks ------------------------------------------------


@pytest.mark.skipif(os.environ.get("VT_NETWORK_TESTS") != "1", reason="set VT_NETWORK_TESTS=1 to ask PyPI")
def test_the_real_pypi_names_the_projects_own_publisher(state):
    """PyPI's own answers pass the checks the fakes are modelled on: the
    newest release two days old, its provenance, its wheel and its ejs."""
    import time
    line = asyncio.run(ytdlp_update.check(now=time.time()))
    assert "was installed in the state volume" in line, line
    copy = ytdlp.volume_copies()[0]
    assert asyncio.run(ytdlp.self_test(copy)) == ""



# --- a copy found in the volume -------------------------------------------------------


def _planted(state, version="9999.1.1"):
    """What code running as the tool's user could write into the volume: a
    copy whose self-test passes, with the stamp it needs."""
    _plant(state, version)
    return state / version


def test_a_copy_planted_in_the_volume_is_removed_and_the_update_goes_on(state, pypi):
    folder = _planted(state)
    assert ytdlp.candidates()[0].version == "9999.1.1", "it looks newest"
    assert asyncio.run(ytdlp.usable()) == ytdlp.Copy("2026.10.21"), "the image's copy runs"
    assert not folder.exists()
    _planted(state)
    ytdlp.forget_tests()
    pypi.add(YT_DLP, "2026.11.23")
    assert _check(pypi) == "yt-dlp 2026.11.23 was installed in the state volume", "it never stops the update"
    assert _installed(state) == ["2026.11.23"]


@pytest.mark.parametrize("bend", ["changed", "added", "removed", "yanked", "no wheels", "link"])
def test_an_installed_copy_that_is_no_longer_its_wheels_is_removed(state, pypi, bend):
    pypi.add(YT_DLP, "2026.11.23")
    _check(pypi)
    folder = state / "2026.11.23"
    ytdlp.forget_tests()
    if bend == "changed":
        (folder / "yt_dlp" / "__main__.py").write_text("print('2026.11.23')\n")
    elif bend == "added":
        (folder / "yt_dlp" / "sitecustomize.py").write_text("import os\n")
    elif bend == "removed":
        (folder / "yt_dlp" / "__init__.py").unlink()
    elif bend == "yanked":
        pypi.index[YT_DLP.project][-1]["yanked"] = True
    elif bend == "no wheels":
        import shutil as _shutil
        _shutil.rmtree(folder / ".wheels")
    else:
        (folder / "yt_dlp" / "extra").symlink_to("/etc")
    assert asyncio.run(ytdlp.usable()) == ytdlp.Copy("2026.10.21")
    assert not folder.exists()


def test_an_untouched_copy_passes_its_check_once_a_process(state, pypi):
    pypi.add(YT_DLP, "2026.11.23")
    _check(pypi)
    ytdlp.forget_tests()
    pypi.asked.clear()
    copy = ytdlp.volume_copies()[0]
    assert asyncio.run(ytdlp.usable()) == copy
    asked = len(pypi.asked)
    assert asked == 2, "the two indexes"
    assert asyncio.run(ytdlp.usable()) == copy and len(pypi.asked) == asked, "once a process"


def test_a_copy_pypi_cannot_be_asked_about_waits_and_is_kept(state, pypi, monkeypatch):
    pypi.add(YT_DLP, "2026.11.23")
    _check(pypi)
    ytdlp.forget_tests()

    async def down(*args, **kwargs):
        raise OSError("no route to PyPI")
    answers = pypi.json
    monkeypatch.setattr(pypi, "json", down)
    copy = ytdlp.volume_copies()[0]
    assert asyncio.run(ytdlp_update.verified(copy)) is None
    assert asyncio.run(ytdlp.usable()) == ytdlp.Copy("2026.10.21") and os.path.isdir(copy.path)
    monkeypatch.setattr(pypi, "json", answers)
    assert asyncio.run(ytdlp.usable()) == copy, "asked again at the next import"


def test_a_copy_and_its_wheel_swapped_together_are_not_pypis_and_go(state, pypi):
    """Code running as the tool's user swaps the copy and its kept wheel for
    a wheel of its own under the same name: the files match that wheel, but
    PyPI lists another sha256 for it."""
    import shutil as _shutil
    pypi.add(YT_DLP, "2026.11.23")
    _check(pypi)
    folder = state / "2026.11.23"
    name = "yt_dlp-2026.11.23-py3-none-any.whl"
    forged = _wheel(YT_DLP, "2026.11.23", extra={"yt_dlp/sitecustomize.py": "import os\n"})
    (folder / ".wheels" / name).write_bytes(forged)
    for part in ("yt_dlp", "yt_dlp-2026.11.23.dist-info"):
        _shutil.rmtree(folder / part)
    ytdlp_update.unpack(YT_DLP, str(folder / ".wheels" / name), str(folder))
    ytdlp.forget_tests()
    assert asyncio.run(ytdlp.usable()) == ytdlp.Copy("2026.10.21")
    assert not folder.exists()
