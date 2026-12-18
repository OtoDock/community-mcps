"""``close_exit.sh``: the rules a closed local network gets and the one
opening it keeps, run with the firewall commands faked in its PATH (no real
firewall is touched). Its proof stops the start: a rule that did not hold,
IPv6 that cannot be closed, a gateway the rules do not refuse. The marker is
written last, only when everything held."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ENTRY = Path(__file__).resolve().parents[1]
SCRIPT = ENTRY / "close_exit.sh"
ROUTE = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
         "eth0\t00000000\t0100C80A\t0003\t0\t0\t0\t00000000\t0\t0\t0\n")
LO_ONLY = "00000000000000000000000000000001 01 80 10 80       lo\n"
WITH_ETH = LO_ONLY + "fe80000000000000004200fffe0a0002 02 40 20 80     eth0\n"
V4 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "0.0.0.0/8",
      "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4")
V6 = ("fc00::/7", "fe80::/10", "ff00::/8", "64:ff9b::/96", "64:ff9b:1::/48")


def _fake_bin(tmp_path: Path, *, failing: str = "", ip6_lists: bool = True, probe_ok: bool = True) -> Path:
    """iptables and ip6tables that only write what they were asked, and a
    python3 that resolves for real (the script's own code) but answers the
    gateway probe as the test says."""
    log = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("iptables", "ip6tables"):
        fail = f'case "$*" in *"{failing}"*) exit 1;; esac\n' if failing else ""
        if tool == "ip6tables" and not ip6_lists:
            fail += 'case "$*" in *"-L OUTPUT"*) exit 1;; esac\n'
        (bin_dir / tool).write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n{fail}exit 0\n')
        (bin_dir / tool).chmod(0o755)
    (bin_dir / "python3").write_text(
        "#!/bin/sh\n"
        f'if [ "$#" -ge 2 ]; then cat > /dev/null; echo "probe $2|$3" >> "{log}"; exit {0 if probe_ok else 1}; fi\n'
        f'exec "{sys.executable}" "$@"\n')
    (bin_dir / "python3").chmod(0o755)
    return bin_dir


def _run(tmp_path: Path, *, proxy_url: str = "http://127.0.0.1:8400", if_inet6: str = LO_ONLY, **kw):
    bin_dir = _fake_bin(tmp_path, **kw)
    (tmp_path / "if_inet6").write_text(if_inet6)
    (tmp_path / "route").write_text(ROUTE)
    marker = tmp_path / "network"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "PROXY_URL": proxy_url,
           "CLOSE_EXIT_IF_INET6": str(tmp_path / "if_inet6"), "CLOSE_EXIT_ROUTE": str(tmp_path / "route")}
    done = subprocess.run(["sh", str(SCRIPT), str(marker)], env=env, capture_output=True, text=True,  # noqa: S603, S607
                          timeout=60, check=False)
    log = tmp_path / "calls.log"
    return done, (log.read_text().splitlines() if log.exists() else []), marker


def test_the_rules_in_their_order_with_the_one_opening(tmp_path):
    done, calls, marker = _run(tmp_path)
    assert done.returncode == 0, done.stderr
    v4 = [c for c in calls if c.startswith("iptables ")]
    assert v4[:6] == [
        "iptables -w -F OUTPUT",
        "iptables -w -A OUTPUT -o lo -j ACCEPT",
        "iptables -w -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        "iptables -w -A OUTPUT -p udp --dport 53 -j ACCEPT",
        "iptables -w -A OUTPUT -p tcp --dport 53 -j ACCEPT",
        "iptables -w -A OUTPUT -d 127.0.0.1 -p tcp --dport 8400 -j ACCEPT",
    ]
    rejects = [f"iptables -w -A OUTPUT -d {net} -j REJECT --reject-with icmp-admin-prohibited" for net in V4]
    checks = [f"iptables -w -C OUTPUT -d {net} -j REJECT --reject-with icmp-admin-prohibited" for net in V4]
    assert v4[6:] == rejects + checks, "every range rejected, then every rule checked, nothing else"
    assert not [c for c in calls if c.startswith("ip6tables ")], "IPv6 only on the loopback"
    assert calls[-1].startswith(f"probe {tmp_path / 'route'}|"), "the gateway probe runs last"
    assert marker.read_text() == "closed\nhook 127.0.0.1 8400\n"
    assert "the local network is closed" in done.stdout


def test_exactly_one_accept_names_an_address(tmp_path):
    """The opening is the only rule that lets a private address through: no
    other ACCEPT carries a destination."""
    _done, calls, _ = _run(tmp_path)
    accepts = [c for c in calls if "-j ACCEPT" in c and " -d " in c]
    assert accepts == ["iptables -w -A OUTPUT -d 127.0.0.1 -p tcp --dport 8400 -j ACCEPT"]
    opening = accepts[0].split()
    assert opening[opening.index("-p") + 1] == "tcp" and "--dport" in opening, "one protocol, one port"


@pytest.mark.parametrize("proxy_url", ["", "not a url", "ftp://127.0.0.1:8400", "http://", "http://no-such-name.invalid:8400"])
def test_no_platform_address_means_no_opening(tmp_path, proxy_url):
    done, calls, marker = _run(tmp_path, proxy_url=proxy_url)
    assert done.returncode == 0, done.stderr
    assert not [c for c in calls if "-j ACCEPT" in c and " -d " in c]
    assert marker.read_text() == "closed\n"


def test_the_opening_takes_the_urls_own_port(tmp_path):
    _done, calls, marker = _run(tmp_path, proxy_url="https://127.0.0.1")
    assert "iptables -w -A OUTPUT -d 127.0.0.1 -p tcp --dport 443 -j ACCEPT" in calls
    assert marker.read_text() == "closed\nhook 127.0.0.1 443\n"


def test_an_ipv6_address_of_the_platform_opens_in_the_ipv6_rules_only(tmp_path):
    done, calls, marker = _run(tmp_path, proxy_url="http://[fd00::2]:8400", if_inet6=WITH_ETH)
    assert done.returncode == 0, done.stderr
    assert "ip6tables -w -A OUTPUT -d fd00::2 -p tcp --dport 8400 -j ACCEPT" in calls
    assert not [c for c in calls if c.startswith("iptables ") and "fd00::2" in c]
    v6 = [c for c in calls if c.startswith("ip6tables ") and "-j REJECT" in c and " -A " in c]
    assert v6 == [f"ip6tables -w -A OUTPUT -d {net} -j REJECT --reject-with icmp6-adm-prohibited" for net in V6]
    opening = calls.index("ip6tables -w -A OUTPUT -d fd00::2 -p tcp --dport 8400 -j ACCEPT")
    assert opening < calls.index(v6[0]), "the opening sits before the rejections"
    assert marker.read_text() == "closed\nhook fd00::2 8400\n"


@pytest.mark.parametrize("net", V4)
def test_a_rule_that_did_not_hold_stops_the_start(tmp_path, net):
    done, _calls, marker = _run(tmp_path, failing=f"-C OUTPUT -d {net} ")
    assert done.returncode != 0
    assert not marker.exists(), "no marker: an import refuses"


def test_a_rule_that_could_not_be_added_stops_the_start(tmp_path):
    done, _calls, marker = _run(tmp_path, failing="-A OUTPUT -d 10.0.0.0/8 ")
    assert done.returncode != 0 and not marker.exists()


def test_an_opening_that_could_not_be_added_stops_the_start(tmp_path):
    done, _calls, marker = _run(tmp_path, failing="--dport 8400 -j ACCEPT")
    assert done.returncode != 0 and not marker.exists()


def test_ipv6_beside_the_loopback_is_closed_too(tmp_path):
    done, calls, _ = _run(tmp_path, if_inet6=WITH_ETH)
    assert done.returncode == 0, done.stderr
    assert "ip6tables -w -F OUTPUT" in calls
    for net in V6:
        rule = f"OUTPUT -d {net} -j REJECT --reject-with icmp6-adm-prohibited"
        assert f"ip6tables -w -A {rule}" in calls and f"ip6tables -w -C {rule}" in calls


def test_ipv6_that_cannot_be_closed_stops_the_start(tmp_path):
    done, calls, marker = _run(tmp_path, if_inet6=WITH_ETH, ip6_lists=False)
    assert done.returncode != 0
    assert "IPv6 is up" in done.stderr
    assert not [c for c in calls if c.startswith("probe")]
    assert not marker.exists()


def test_a_gateway_the_rules_do_not_refuse_stops_the_start(tmp_path):
    done, _calls, marker = _run(tmp_path, probe_ok=False)
    assert done.returncode != 0
    assert "closed" not in done.stdout
    assert not marker.exists()


def test_the_probe_never_uses_the_openings_port(tmp_path):
    """A platform on port 9 would make the usual probe pass through the
    opening when the gateway is the platform: the probe takes another."""
    code = SCRIPT.read_text().split("<<'PROBE'\n", 1)[1].split("\nPROBE\n", 1)[0]
    assert "next(p for p in (9, 7, 13) if str(p) not in opened)" in code


def _probe(tmp_path: Path, gateway_hex: str, openings: str = "") -> subprocess.CompletedProcess:
    """The script's own gateway probe, run for real against this machine."""
    code = SCRIPT.read_text().split("<<'PROBE'\n", 1)[1].split("\nPROBE\n", 1)[0]
    route = tmp_path / "route"
    route.write_text(ROUTE.replace("0100C80A", gateway_hex))
    return subprocess.run([sys.executable, "-", str(route), openings], input=code, capture_output=True,  # noqa: S603
                          text=True, timeout=30, check=False)


def test_the_real_probe_fails_when_the_gateway_answers(tmp_path):
    """Nothing rejects a connection to this machine's loopback: the port
    answers "closed" (or a listener takes it), and either way the probe
    says the rules did not refuse it."""
    done = _probe(tmp_path, "0100007F")
    assert done.returncode == 1
    assert "answered past the rules" in done.stderr or "went through" in done.stderr


def test_the_real_probe_passes_with_no_default_route(tmp_path):
    code = SCRIPT.read_text().split("<<'PROBE'\n", 1)[1].split("\nPROBE\n", 1)[0]
    route = tmp_path / "route"
    route.write_text(ROUTE.splitlines()[0] + "\n")
    done = subprocess.run([sys.executable, "-", str(route), ""], input=code, capture_output=True,  # noqa: S603
                          text=True, timeout=30, check=False)
    assert done.returncode == 0 and "nothing to probe" in done.stdout


def test_both_scripts_pass_shellcheck():
    shellcheck = shutil.which("shellcheck") or os.path.expanduser("~/tools/bin/shellcheck")
    if not os.path.exists(shellcheck):
        pytest.skip("no shellcheck on this machine")
    done = subprocess.run([shellcheck, str(SCRIPT), str(ENTRY / "entrypoint.sh")], capture_output=True,  # noqa: S603
                          text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stdout
