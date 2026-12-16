#!/usr/bin/env python3
"""Generate registry.json for the OtoDock community MCPs catalog.

Walks every `<mcp>/manifest.json`, validates required fields, and emits a
top-level `registry.json` consumed by the OtoDock platform's Browse Community
MCPs UI.

Usage:
    python scripts/generate-registry.py            # write registry.json
    python scripts/generate-registry.py --check    # exit non-zero if stale
    python scripts/generate-registry.py --check --against <git rev>
                                                   # also hold git+ entries to
                                                   # the registry at that rev
    python scripts/generate-registry.py --validate # check every entry, write
                                                   # and compare nothing
    python scripts/generate-registry.py --ci EVENT --repository OWNER/NAME [--against REV]
                                                   # the rule of validate.yml

A publish signs the public catalog's registry.json: it adds `catalog`,
`sequence` and `signature` at the top and `files_sha256` to each entry. The
generator never writes them and `--check` compares without them.

Each entry's `platform_min_version` in the registry is the higher of the one
its manifest declares and the floor its fields imply, read from the OtoDock
platform's manifest schema (`mcps/manifest.schema.json` of OtoDock/oto-dock):
`--schema PATH`, else `$OTODOCK_MANIFEST_SCHEMA` (CI fetches the file at a
pinned release), else the `oto-dock` checkout beside this repository. There
is no default: the registry must not change with where it was generated.

The script is intentionally dependency-free so CI doesn't need a venv.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = REPO_ROOT / "registry.json"
REGISTRY_VERSION = "1"
PLATFORM_MIN_VERSION = "1.0.0"

REQUIRED_MANIFEST_FIELDS = ("name", "label", "description", "version", "server")
ALLOWED_RUNTIMES = {"python", "node", "docker", "remote"}

# How far the catalog vouches for an entry's server code, shown as a badge in
# Browse (nothing gates on it). In the registry only: inside manifest.json it
# would move every entry's manifest_hash. "first-party": OtoDock writes or
# forks the server; "maintained": the vendor's own server (hosted or
# published), reviewed by the catalog; "third-party": a community package
# that follows its upstream. An entry not listed here is third-party.
TRUST = {
    "camoufox": "first-party",
    "espo-crm": "first-party",
    "video-tools": "first-party",
    "blender": "maintained",
    "github-mcp": "maintained",
    "google-analytics-mcp": "maintained",
    "linear-mcp": "maintained",
    "notion-mcp": "maintained",
    "postiz-mcp": "maintained",
    "slack-mcp": "maintained",
    "zoom-mcp": "maintained",
}
TRUST_TIERS = {"first-party", "maintained", "third-party"}

# A git+ source pins the full commit of a release: a tag can be moved
# upstream with no catalog change, and from platform 1.8.0 the weekly update
# builds a git+ entry's new ref unattended.
GIT_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
# The version a pinned entry carries (PEP 440, the subset catalogs use).
VERSION_RE = re.compile(r"^\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?$")


SCHEMA_ENV = "OTODOCK_MANIFEST_SCHEMA"
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def _schema_path(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    if os.environ.get(SCHEMA_ENV):
        return Path(os.environ[SCHEMA_ENV])
    return REPO_ROOT.parent / "oto-dock" / "mcps" / "manifest.schema.json"


def _load_schema(arg: str | None) -> dict:
    path = _schema_path(arg)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"the platform's manifest schema is needed to compute each entry's floor: {path} ({exc}); "
            f"pass --schema PATH or set {SCHEMA_ENV}"
        )


# The floor walk. The same algorithm as the platform's
# services/mcp/manifest_floor.py, whose release gate holds the two equal on
# every manifest of this catalog: the annotations `x-otodock-since` (a field)
# and `x-otodock-floors` (a value pattern of server.source) of every subschema
# that describes a value the manifest gives, composition keywords followed
# without evaluating them.

def _version_key(version) -> tuple:
    m = _SEMVER_RE.match(str(version or ""))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)


def _floor_walk(inst, node, root: dict, path: str, found: dict, seen: set) -> None:
    if not isinstance(node, dict):
        return
    key = (id(node), id(inst))
    if key in seen:
        return
    seen.add(key)
    if isinstance(node.get("$ref"), str) and node["$ref"].startswith("#/"):
        target = root
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        _floor_walk(inst, target, root, path, found, seen)
    since = node.get("x-otodock-since")
    if since and inst not in (None, "", [], {}, False):
        _floor_note(found, path or "/", since)
    if isinstance(inst, str):
        for floor in node.get("x-otodock-floors") or []:
            if re.search(floor["pattern"], inst):
                _floor_note(found, f"{path} matching {floor['pattern']}", floor["since"])
    for kw in ("allOf", "anyOf", "oneOf"):
        for sub in node.get(kw) or []:
            _floor_walk(inst, sub, root, path, found, seen)
    for kw in ("then", "else"):
        if kw in node:
            _floor_walk(inst, node[kw], root, path, found, seen)
    if isinstance(inst, dict):
        props = node.get("properties") or {}
        extra = node.get("additionalProperties")
        for name, value in inst.items():
            if name in props:
                _floor_walk(value, props[name], root, f"{path}/{name}", found, seen)
            elif isinstance(extra, dict):
                _floor_walk(value, extra, root, f"{path}/{name}", found, seen)
    elif isinstance(inst, list) and isinstance(node.get("items"), dict):
        for i, value in enumerate(inst):
            _floor_walk(value, node["items"], root, f"{path}/{i}", found, seen)


def _floor_note(found: dict, where: str, since: str) -> None:
    if _version_key(since) > _version_key(found.get(where, "0.0.0")):
        found[where] = since


def _platform_floor(manifest: dict, schema: dict) -> tuple[str, list[str]]:
    """The lowest platform release that reads every field the manifest uses."""
    found: dict = {}
    _floor_walk(manifest, schema, schema, "", found, set())
    floor = max(found.values(), key=_version_key, default=PLATFORM_MIN_VERSION)
    if _version_key(floor) < _version_key(PLATFORM_MIN_VERSION):
        floor = PLATFORM_MIN_VERSION
    return floor, [f"{where} ({since})" for where, since in sorted(found.items())]


def _iter_mcp_dirs() -> list[Path]:
    dirs = []
    for entry in sorted(REPO_ROOT.iterdir()):
        if not entry.is_dir():
            continue
        if entry.name.startswith(".") or entry.name in {"scripts", "docs"}:
            continue
        if (entry / "manifest.json").is_file():
            dirs.append(entry)
    return dirs


def _manifest_hash(manifest: dict) -> str:
    """Stable hash of a manifest, ignoring the two fields the platform pins
    locally on install (`version` + `server.source`).

    CONTRACT — must stay byte-identical to the platform's
    ``proxy/services/community_catalog.normalized_manifest_hash``: the platform
    compares this against the same hash of each install's manifest to detect
    integration changes ("re-converge this MCP"). Dropping exactly version +
    source makes a freshly-installed (pinned) manifest hash-equal to its catalog
    source. The serialization is pinned (`sort_keys`, compact `separators`,
    `ensure_ascii=True`) so contributor formatting doesn't affect the hash.
    """
    m = copy.deepcopy(manifest)
    m.pop("version", None)
    server = m.get("server")
    if isinstance(server, dict):
        server.pop("source", None)
    blob = json.dumps(m, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _read_manifest(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path}: invalid JSON ({exc})")


def _runtime(server: dict) -> str | None:
    """Catalog runtime. ``server.runtime`` when declared (python/node/docker);
    remote MCPs (``source: remote:…``) run on vendor infra and omit it, so
    derive ``"remote"`` from the source prefix."""
    rt = server.get("runtime")
    if rt:
        return rt
    if str(server.get("source", "")).startswith("remote:"):
        return "remote"
    return None


def _validate(manifest: dict, mcp_dir: Path) -> None:
    missing = [f for f in REQUIRED_MANIFEST_FIELDS if f not in manifest]
    if missing:
        raise SystemExit(f"{mcp_dir.name}: missing required fields {missing}")
    runtime = _runtime(manifest["server"])
    if runtime not in ALLOWED_RUNTIMES:
        raise SystemExit(
            f"{mcp_dir.name}: server.runtime must be one of {sorted(ALLOWED_RUNTIMES)}, got {runtime!r}"
        )
    if not (mcp_dir / "README.md").is_file():
        raise SystemExit(f"{mcp_dir.name}: README.md missing")
    author_url = manifest.get("author_url")
    if author_url is not None and not str(author_url).startswith("https://"):
        raise SystemExit(f"{mcp_dir.name}: author_url must be an https:// URL, got {author_url!r}")
    icon = mcp_dir / "icon.png"
    if icon.is_file():
        problem = _icon_problem(icon)
        if problem:
            raise SystemExit(f"{mcp_dir.name}: icon.png {problem}")
    source = str(manifest["server"].get("source", ""))
    if source.startswith("git+"):
        locator = source[4:].split("#", 1)[0]
        ref = locator.rpartition("@")[2] if "@" in locator else ""
        if not GIT_COMMIT_RE.fullmatch(ref):
            raise SystemExit(
                f"{mcp_dir.name}: a git+ source must pin a full 40-character commit "
                f"(git+<url>@<commit>#subdirectory=...), got ref {ref or '(none)'!r}"
            )
        if not VERSION_RE.fullmatch(str(manifest.get("version", ""))):
            raise SystemExit(
                f"{mcp_dir.name}: a git+ entry's version must be the release it pins "
                f"(e.g. 1.0.3), got {manifest.get('version')!r}"
            )
    if manifest["name"] in TRUST and TRUST[manifest["name"]] not in TRUST_TIERS:
        raise SystemExit(f"{mcp_dir.name}: unknown trust tier {TRUST[manifest['name']]!r}")
    replaces = manifest.get("replaces", [])
    if replaces is None:
        replaces = []
    if not isinstance(replaces, list):
        raise SystemExit(f"{mcp_dir.name}: replaces must be a list")
    for entry in replaces:
        problem = _replaces_entry_problem(entry)
        if problem:
            raise SystemExit(f"{mcp_dir.name}: replaces entry {entry!r} {problem}")


ICON_SIZE = 256
ICON_MAX_BYTES = 256 * 1024

# A credential key in a `replaces` rename: a plain identifier, never one of
# the platform's `_`-prefixed control keys. Mirrors the platform's rule
# (`replaces_entry_error`), so a declared move never shows as undeclared
# because of a typo the catalog let through.
REPLACES_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def _replaces_entry_problem(entry) -> str | None:
    """Why one `replaces[]` entry is malformed (None when well formed): an
    object with a non-empty string `source` and an optional `credentials`
    map of identifiers to identifiers."""
    if not isinstance(entry, dict):
        return "must be an object"
    source = entry.get("source")
    if not isinstance(source, str) or not source.strip():
        return "needs a non-empty string source"
    creds = entry.get("credentials", {})
    if creds is None:
        creds = {}
    if not isinstance(creds, dict):
        return "credentials must be an object of old key to new key"
    for old, new in creds.items():
        if not isinstance(old, str) or not REPLACES_KEY_RE.fullmatch(old):
            return f"credential key {old!r} is not a plain identifier"
        if not isinstance(new, str) or not REPLACES_KEY_RE.fullmatch(new):
            return f"credential key {new!r} is not a plain identifier"
    return None


def _icon_problem(path: Path) -> str | None:
    """Why an icon.png is not the 256×256 PNG the catalog contract asks for
    (None when it is). Reads the signature and the IHDR chunk by hand so the
    script needs no imaging library."""
    if path.stat().st_size > ICON_MAX_BYTES:
        return f"is {path.stat().st_size} bytes (limit {ICON_MAX_BYTES})"
    with path.open("rb") as fh:
        head = fh.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return "is not a PNG"
    width = int.from_bytes(head[16:20], "big")
    height = int.from_bytes(head[20:24], "big")
    if (width, height) != (ICON_SIZE, ICON_SIZE):
        return f"is {width}x{height}, must be {ICON_SIZE}x{ICON_SIZE}"
    return None


def _directory_size(path: Path) -> int:
    total = 0
    for root, dirs, files in os.walk(path):
        # Only what ships counts: the gate's test and lint runs leave caches
        # in an entry that a clean checkout (CI, the publish) does not have.
        dirs[:] = [d for d in dirs if d not in {
            "node_modules", "venv", ".venv", "__pycache__", ".git",
            ".pytest_cache", ".ruff_cache", ".mypy_cache",
        }]
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _url_host(server: dict) -> str:
    """The host of a remote MCP's `url_template`, lower-cased ("" when the
    template is not a URL)."""
    from urllib.parse import urlsplit
    try:
        return (urlsplit(str(server.get("url_template") or "")).hostname or "").lower()
    except ValueError:
        return ""


def _derive_tags(manifest: dict) -> list[str]:
    tags = set()
    label = manifest.get("label", "").lower()
    for token in label.split():
        if token.isalpha() and len(token) > 2:
            tags.add(token)
    runtime = manifest.get("server", {}).get("runtime")
    if runtime:
        tags.add(runtime)
    return sorted(tags)


def _entry_for_mcp(mcp_dir: Path, schema: dict) -> dict:
    manifest = _read_manifest(mcp_dir / "manifest.json")
    _validate(manifest, mcp_dir)
    server = manifest["server"]
    runtime = _runtime(server)
    requires_credentials = bool(
        manifest.get("credentials", {}).get("type") not in (None, "none")
        or manifest.get("instances", {}).get("fields")
    )
    assignment_mode = manifest.get("assignment_mode", "auto")
    has_icon = (mcp_dir / "icon.png").is_file()
    entry = {
        "name": manifest["name"],
        "label": manifest["label"],
        "description": manifest["description"],
        "category": manifest.get("category", "community"),
        "version": manifest["version"],
        "runtime": runtime,
        "source": server.get("source", ""),
        # The source identity the platform judges an installed entry against
        # without fetching the manifest: a container's image repository and
        # a hosted MCP's endpoint host ("" where the runtime has none).
        "image": str(server.get("image") or "") if runtime == "docker" else "",
        "url_host": _url_host(server) if runtime == "remote" else "",
        # node/python auto-update bound (PEP 440 specifier; "" = unbounded latest).
        "version_constraint": server.get("version_constraint", ""),
        # Hash of the integration manifest (minus the locally-pinned version+source);
        # lets the platform detect catalog changes and re-converge installs.
        "manifest_hash": _manifest_hash(manifest),
        "manifest_url": f"./{mcp_dir.name}/manifest.json",
        "readme_url": f"./{mcp_dir.name}/README.md",
        "icon_url": f"./{mcp_dir.name}/icon.png" if has_icon else None,
        "tags": _derive_tags(manifest),
        # Who wrote the server code the entry wraps and where it lives. The
        # catalog gate requires both; the defaults only cover entries that
        # were published before the fields existed and are regenerated here.
        "author": manifest.get("author", "OtoDock"),
        "author_url": manifest.get("author_url", "https://github.com/OtoDock"),
        "license": manifest.get("license", "MIT"),
        "requires_credentials": requires_credentials,
        "requires_system_packages": manifest.get("requires_system_packages", []),
        # The higher of the declared floor and the one the fields imply.
        "platform_min_version": max(
            (str(manifest.get("platform_min_version") or PLATFORM_MIN_VERSION), _platform_floor(manifest, schema)[0]),
            key=_version_key,
        ),
        "trust": TRUST.get(manifest["name"], "third-party"),
        "assignment_mode": assignment_mode,
        "size_bytes": _directory_size(mcp_dir),
        "deprecated": bool(manifest.get("deprecated", False)),
        "patched": bool(manifest.get("patched", False)),
        "patch_note": manifest.get("patch_note"),
    }
    return entry


def _build_registry(schema: dict) -> dict:
    mcps = [_entry_for_mcp(d, schema) for d in _iter_mcp_dirs()]
    return {
        "registry_version": REGISTRY_VERSION,
        "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform_min_version": PLATFORM_MIN_VERSION,
        "mcps": mcps,
    }


def _git_ref_moves_without_version(previous: dict, registry: dict) -> list[str]:
    """git+ entries whose pinned ref moved while their version stayed: an
    install would read the move as an integration update instead of the new
    release, so the version must move with the ref."""
    before = {e.get("name"): e for e in previous.get("mcps", []) if isinstance(e, dict)}
    problems = []
    for entry in registry["mcps"]:
        old = before.get(entry["name"])
        if not old or not str(entry["source"]).startswith("git+"):
            continue
        if old.get("source") != entry["source"] and old.get("version") == entry["version"]:
            problems.append(
                f"{entry['name']}: the git ref moved but the version is still "
                f"{entry['version']!r}; bump the version with the ref"
            )
    return problems


def _registry_at(rev: str) -> dict:
    import subprocess
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{rev}:registry.json"],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise SystemExit(f"cannot read registry.json at {rev}: {out.stderr.strip()}")
    return json.loads(out.stdout)


# What a publish adds to registry.json and the generator never writes.
SIGNED_KEYS = ("catalog", "sequence", "signature")
FILES_KEY = "files_sha256"
CATALOG = "mcps"
PUBLIC_REPO = "OtoDock/community-mcps"


def _unsigned(doc: dict) -> dict:
    """The list without what a publish adds, and without `updated_at`."""
    out = {k: v for k, v in doc.items() if k not in SIGNED_KEYS and k != "updated_at"}
    for key, value in out.items():
        if isinstance(value, list):
            out[key] = [{k: v for k, v in e.items() if k != FILES_KEY} if isinstance(e, dict) else e
                        for e in value]
    return out


def _bytes_at(rev: str) -> bytes | None:
    import subprocess
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "show", f"{rev}:registry.json"], capture_output=True)
    return out.stdout if out.returncode == 0 else None


def _resolves(rev: str) -> bool:
    import subprocess
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "-q", "--verify", f"{rev}^{{commit}}"],
                         capture_output=True)
    return out.returncode == 0


def _signed_problem(doc: dict, base: dict | None) -> str | None:
    """Why a list pushed to the public catalog is not one a publish wrote:
    its catalog, a number above its base's, a signature of two strings."""
    if doc.get("catalog") != CATALOG:
        return f"`catalog` is not {CATALOG!r}"
    sequence = doc.get("sequence")
    if type(sequence) is not int or sequence < 1:
        return "`sequence` is not a whole number of 1 or more"
    before = (base or {}).get("sequence")
    if type(before) is int and sequence <= before:
        return f"`sequence` {sequence} is not above the base's {before}"
    signature = doc.get("signature")
    if not (isinstance(signature, dict) and set(signature) == {"key_id", "ed25519"}
            and all(isinstance(v, str) for v in signature.values())):
        return "`signature` is not an object of two strings"
    return None


def _public_ci(event: str, against: str | None, registry: dict) -> int:
    """In the public catalog a publish writes registry.json: a pull request
    leaves it as its base had it, and a push to main keeps its signature."""
    current = REGISTRY_PATH.read_bytes() if REGISTRY_PATH.is_file() else None
    if event == "pull_request":
        if not against or not _resolves(against):
            print("The pull request's base could not be read, so registry.json cannot be compared with it.",
                  file=sys.stderr)
            return 1
        if _bytes_at(against) != current:
            print("registry.json is written by a publish. Leave it out of the pull request.", file=sys.stderr)
            return 1
        print(f"every entry is valid ({len(registry['mcps'])} MCPs); registry.json is left to the publish")
        return 0
    stale = _stale(registry)
    if stale:
        print(stale, file=sys.stderr)
        return 1
    base_bytes = _bytes_at(against) if against else None
    try:
        base = json.loads(base_bytes) if base_bytes else None
    except ValueError:
        base = None
    problem = _signed_problem(json.loads(current or b"{}"), base)
    if problem:
        print(f"This list has no signature. Only a publish changes registry.json ({problem}).", file=sys.stderr)
        return 1
    print("registry.json is current and signed")
    return 0


def _stale(registry: dict) -> str | None:
    if not REGISTRY_PATH.is_file():
        return "registry.json missing"
    existing = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    if _unsigned(existing) != _unsigned(registry):
        return "registry.json is stale — run scripts/generate-registry.py"
    return None


def _write(registry: dict, path: Path) -> None:
    text = json.dumps(registry, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if registry.json is stale instead of writing.",
    )
    parser.add_argument(
        "--against",
        metavar="REV",
        help="With --check: also compare the git+ entries with registry.json at "
             "this git revision (a ref that moved needs a new version).",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Check every entry (with --against, the git+ refs too); write and compare nothing.",
    )
    parser.add_argument(
        "--ci",
        metavar="EVENT",
        help="The rule of validate.yml for a GitHub event (push, pull_request).",
    )
    parser.add_argument(
        "--repository",
        metavar="OWNER/NAME",
        help=f"With --ci: the repository it runs in ({PUBLIC_REPO} is the public catalog).",
    )
    parser.add_argument(
        "--schema",
        metavar="PATH",
        help=f"The platform's manifest schema (default: ${SCHEMA_ENV}, else ../oto-dock/mcps/manifest.schema.json).",
    )
    args = parser.parse_args()

    registry = _build_registry(_load_schema(args.schema))
    check = args.check or bool(args.ci)

    previous = None
    if args.against:
        previous = _registry_at(args.against) if _bytes_at(args.against) is not None else None
    elif not (check or args.validate) and REGISTRY_PATH.is_file():
        previous = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    if previous is not None:
        problems = _git_ref_moves_without_version(previous, registry)
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1

    if args.ci and args.repository == PUBLIC_REPO:
        return _public_ci(args.ci, args.against, registry)
    if args.validate:
        print(f"every entry is valid ({len(registry['mcps'])} MCPs)")
        return 0
    if check:
        stale = _stale(registry)
        if stale:
            print(stale, file=sys.stderr)
            return 1
        print(f"registry.json is up to date ({len(registry['mcps'])} MCPs)")
        return 0

    _write(registry, REGISTRY_PATH)
    print(f"Wrote {REGISTRY_PATH.relative_to(REPO_ROOT)} ({len(registry['mcps'])} MCPs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
