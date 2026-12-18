"""``entrypoint.sh``'s root half: what it hands ``setpriv`` (every
capability dropped, the server's user, no new privileges), a close that
fails stopping the start, and the marker each state leaves. ``id`` and
``setpriv`` are stand-ins on the PATH that write what they were asked; the
script's two places are folders of the test's own."""

import shutil
import subprocess
from pathlib import Path

import pytest

ENTRY = Path(__file__).resolve().parents[1]
SCRIPT = ENTRY / "entrypoint.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def _start(tmp_path: Path, state: str | None, *, close_ok: bool = True, old_marker: bool = True,
           uid: str = "0", args: tuple[str, ...] = ()):
    bin_dir, run_dir = tmp_path / "bin", tmp_path / "run"
    bin_dir.mkdir()
    run_dir.mkdir()
    log = tmp_path / "calls.log"
    (bin_dir / "id").write_text(f'#!/bin/sh\n[ "$1" = "-u" ] && echo {uid} && exit 0\nexec /usr/bin/id "$@"\n')
    (bin_dir / "setpriv").write_text(f'#!/bin/sh\necho "setpriv $*" >> "{log}"\nexit 0\n')
    close = tmp_path / "close_exit.sh"
    close.write_text(
        "#!/bin/sh\n"
        f'if [ -e "$1" ]; then echo "close saw an old marker" >> "{log}"; else echo "close $1" >> "{log}"; fi\n'
        + ('printf "closed\\n" > "$1"\nexit 0\n' if close_ok else "exit 1\n"))
    for path in (bin_dir / "id", bin_dir / "setpriv", close):
        path.chmod(0o755)
    if old_marker:
        (run_dir / "network").write_text("closed\nhook 10.0.0.9 8400\n")
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "VIDEO_TOOLS_RUN_DIR": str(run_dir),
           "VIDEO_TOOLS_CLOSE_EXIT": str(close)}
    if state is not None:
        env["OTODOCK_LOCAL_NETWORK"] = state
    done = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True,  # noqa: S603, S607
                          timeout=60, check=False)
    calls = log.read_text().splitlines() if log.exists() else []
    marker = run_dir / "network"
    return done, calls, (marker.read_text() if marker.exists() else None)


def test_every_capability_is_dropped_before_the_server_runs(tmp_path):
    done, calls, _ = _start(tmp_path, "closed")
    assert done.returncode == 0, done.stderr
    setpriv = [c for c in calls if c.startswith("setpriv ")]
    assert len(setpriv) == 1
    words = setpriv[0].split()
    for flag in ("--reuid=mcp", "--regid=mcp", "--init-groups", "--bounding-set=-all", "--inh-caps=-all",
                 "--no-new-privs"):
        assert flag in words, flag
    assert words[words.index("--") + 1] == str(SCRIPT), "the script runs itself again, as mcp"


def test_a_close_that_fails_starts_the_tool_with_a_failed_marker(tmp_path):
    """A host that cannot run iptables in a container still runs Video Tools:
    the server starts, with every capability dropped all the same, and the
    marker says the close failed, so an import refuses."""
    done, calls, marker = _start(tmp_path, "closed", close_ok=False)
    assert done.returncode == 0 and "could not be closed" in done.stderr
    setpriv = [c for c in calls if c.startswith("setpriv ")]
    assert len(setpriv) == 1 and "--bounding-set=-all" in setpriv[0].split()
    assert marker == "failed\n"


def test_the_last_starts_marker_is_gone_before_the_close_runs(tmp_path):
    done, calls, marker = _start(tmp_path, "closed")
    assert calls[0] == f"close {tmp_path / 'run' / 'network'}", calls
    assert marker == "closed\n", "the close wrote its own"


@pytest.mark.parametrize(("state", "marker"), [("open", "open\n"), (None, None), ("sideways", None)])
def test_open_writes_open_and_anything_else_no_marker(tmp_path, state, marker):
    done, calls, written = _start(tmp_path, state)
    assert done.returncode == 0, done.stderr
    assert written == marker
    assert not [c for c in calls if c.startswith("close")], "only closed runs the close"


def test_a_command_given_runs_as_mcp_in_place_of_the_server(tmp_path):
    """`docker run <image> python smoke.py` runs the command, not the server:
    the root half hands it on to `setpriv` after the close, and the second
    half runs it."""
    done, calls, _ = _start(tmp_path, "closed", args=("python", "smoke.py"))
    setpriv = [c for c in calls if c.startswith("setpriv ")]
    assert setpriv[0].split()[-3:] == [str(SCRIPT), "python", "smoke.py"]
    (tmp_path / "as-mcp").mkdir()
    done, _, _ = _start(tmp_path / "as-mcp", None, uid="1000", args=("echo", "the smoke ran"))
    assert done.returncode == 0 and done.stdout == "the smoke ran\n", done.stderr
