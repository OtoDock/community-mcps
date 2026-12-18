"""The network door of an import: the marker the entrypoint writes, the rule
of a link's addresses in each state of the exit, the client whose every
dial is checked (a redirect hop, a name that changes its answer), and the
watch of the platform's address."""

import asyncio
import http.server
import os
import socket
import threading

import httpx
import pytest

from ingest import exit_marker, exit_watch, netguard
from ingest.exit_marker import CLOSED, OPEN, UNSET, Exit


@pytest.fixture(autouse=True)
def _the_suite_owns_its_markers(monkeypatch):
    monkeypatch.setattr(exit_marker, "MARKER_OWNER", os.getuid())


def _marker(tmp_path, text, mode=0o444):
    path = tmp_path / "network"
    path.write_text(text)
    path.chmod(mode)
    return str(path)


# --- the marker -------------------------------------------------------------


def test_a_closed_marker_names_its_openings(tmp_path):
    exit_ = exit_marker.read_exit(_marker(tmp_path, "closed\nhook 172.18.0.2 8400\nhook fd00::2 8400\n"))
    assert exit_ == Exit(CLOSED, (("172.18.0.2", 8400), ("fd00::2", 8400)))


def test_an_open_marker_and_no_marker(tmp_path):
    assert exit_marker.read_exit(_marker(tmp_path, "open\n")) == Exit(OPEN)
    (tmp_path / "failed").mkdir()
    failed = exit_marker.read_exit(_marker(tmp_path / "failed", "failed\nhook 10.0.0.1 1\n"))
    assert failed == Exit(exit_marker.FAILED), "a failed close has no openings"
    assert netguard.policy_for(failed)("8.8.8.8", 443) == netguard.CLOSE_FAILED
    assert exit_marker.read_exit(str(tmp_path / "missing")) == Exit(UNSET)


@pytest.mark.parametrize("text", ["", "maybe\n", "closed-ish\n", "CLOSED\n", "\nclosed\n"])
def test_a_first_line_the_reader_does_not_know_is_unset(tmp_path, text):
    assert exit_marker.read_exit(_marker(tmp_path, text)).state == UNSET


def test_a_marker_another_user_wrote_is_unset(tmp_path, monkeypatch):
    path = _marker(tmp_path, "closed\n")
    monkeypatch.setattr(exit_marker, "MARKER_OWNER", os.getuid() + 1)
    assert exit_marker.read_exit(path).state == UNSET


@pytest.mark.parametrize("mode", [0o464, 0o446, 0o666])
def test_a_marker_others_can_write_is_unset(tmp_path, mode):
    assert exit_marker.read_exit(_marker(tmp_path, "closed\n", mode)).state == UNSET


def test_a_marker_that_is_a_link_is_unset(tmp_path):
    real = _marker(tmp_path, "closed\n")
    link = tmp_path / "link"
    link.symlink_to(real)
    assert exit_marker.read_exit(str(link)).state == UNSET


def test_a_marker_that_is_a_folder_is_unset(tmp_path):
    assert exit_marker.read_exit(str(tmp_path)).state == UNSET


def test_a_broken_opening_line_is_dropped(tmp_path):
    exit_ = exit_marker.read_exit(_marker(tmp_path, "closed\nhook 10.0.0.1\nhook 10.0.0.1 x\nopen 1 2\n"))
    assert exit_ == Exit(CLOSED)


# --- the rule of an address ---------------------------------------------------

PRIVATE = ["10.1.2.3", "172.16.0.1", "172.31.255.254", "192.168.1.10", "100.64.0.1", "169.254.169.254",
           "127.0.0.1", "0.0.0.0", "0.1.2.3", "198.18.0.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
           "::1", "::", "fc00::1", "fd00:ec2::254", "fe80::1", "fe80::1%eth0", "ff02::1", "fec0::1",
           "::ffff:10.0.0.1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "64:ff9b::7f00:1",
           "192.0.2.1", "2001:db8::1", "not-an-address", ""]
PUBLIC = ["1.1.1.1", "8.8.8.8", "93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"]


@pytest.mark.parametrize("address", PRIVATE)
def test_a_closed_exit_refuses_every_address_that_is_not_public(address):
    assert netguard.policy_for(Exit(CLOSED))(address, 443)


@pytest.mark.parametrize("address", PUBLIC)
def test_a_closed_exit_lets_a_public_address_through(address):
    assert netguard.policy_for(Exit(CLOSED))(address, 443) == ""


@pytest.mark.parametrize("address", ["10.1.2.3", "172.16.0.1", "192.168.1.10", "100.64.0.1", "fc00::1",
                                     "1.1.1.1", "::ffff:10.0.0.1"])
def test_an_open_exit_reaches_the_local_network(address):
    assert netguard.policy_for(Exit(OPEN))(address, 80) == ""


@pytest.mark.parametrize("address", ["127.0.0.1", "::1", "0.0.0.0", "0.9.9.9", "169.254.169.254", "169.254.1.1",
                                     "fe80::1", "fd00:ec2::254", "224.0.0.1", "ff02::1", "240.0.0.1",
                                     "::ffff:127.0.0.1", "64:ff9b::7f00:1", "nope"])
def test_an_open_exit_still_refuses_this_machine_and_link_local(address):
    assert netguard.policy_for(Exit(OPEN))(address, 80)


@pytest.mark.parametrize("address", PUBLIC + PRIVATE)
def test_an_unset_exit_refuses_everything(address):
    assert netguard.policy_for(Exit(UNSET))(address, 443) == netguard.NO_CLOSE


def test_the_platforms_own_door_is_refused_in_both_states():
    closed = netguard.policy_for(Exit(CLOSED, (("172.18.0.2", 8400),)))
    assert "platform" in closed("172.18.0.2", 8400)
    opened = netguard.policy_for(Exit(OPEN), frozenset({("192.168.1.50", 8400)}))
    assert "platform" in opened("192.168.1.50", 8400)
    assert opened("192.168.1.50", 8080) == "", "another port of that machine is the admin's to open"
    public_door = netguard.policy_for(Exit(CLOSED), frozenset({("93.184.216.34", 443)}))
    assert "platform" in public_door("93.184.216.34", 443)
    assert public_door("93.184.216.34", 80) == ""


def test_an_openings_address_is_compared_in_one_form():
    policy = netguard.policy_for(Exit(OPEN), frozenset({("fd00:0:0::2", 8400)}))
    assert "platform" in policy("fd00::2", 8400)


# --- a link -------------------------------------------------------------------


@pytest.mark.parametrize("url", ["", None, 5, "ftp://example.com/a.mp4", "file:///etc/passwd", "example.com/a.mp4",
                                 "ytsearch:cats", "http://", "https:///a.mp4", "http://exa mple.com/",
                                 "http://example.com/a\n.mp4", "javascript:alert(1)", "//example.com/a.mp4",
                                 "http://[::1/a.mp4"])
def test_a_link_that_is_no_http_link_is_refused(url):
    with pytest.raises(ValueError):
        netguard.link_parts(url)


@pytest.mark.parametrize("url", ["http://user@example.com/a.mp4", "https://user:pw@example.com/a.mp4",
                                 "https://:pw@example.com/a.mp4"])
def test_a_link_with_a_login_in_it_is_refused(url):
    with pytest.raises(ValueError, match="signs in nowhere"):
        netguard.link_parts(url)


def test_a_links_parts():
    assert netguard.link_parts("https://Example.com/a.mp4?x=1") == ("https", "example.com", 443)
    assert netguard.link_parts("http://example.com:8080/a") == ("http", "example.com", 8080)
    assert netguard.link_parts("http://[2606:4700::1111]/a") == ("http", "2606:4700::1111", 80)


def _answers(monkeypatch, table):
    def fake(host, port, type=None, **_kw):
        if host not in table:
            raise socket.gaierror("no such name")
        answers = table[host]() if callable(table[host]) else table[host]
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in answers]
    monkeypatch.setattr(socket, "getaddrinfo", fake)


def test_a_name_with_one_private_answer_is_refused_whole(monkeypatch):
    _answers(monkeypatch, {"mixed.example": ["93.184.216.34", "10.0.0.5"], "ok.example": ["93.184.216.34"]})
    policy = netguard.policy_for(Exit(CLOSED))
    with pytest.raises(netguard.Refused):
        netguard.checked_addresses("mixed.example", 443, policy)
    assert netguard.checked_addresses("ok.example", 443, policy) == ["93.184.216.34"]


def test_check_link_says_why(monkeypatch):
    _answers(monkeypatch, {"nas.example": ["192.168.1.20"], "ok.example": ["1.1.1.1"]})
    policy = netguard.policy_for(Exit(CLOSED))
    with pytest.raises(ValueError, match="\"Local network\" on Video Tools' row in Admin, MCP Servers"):
        asyncio.run(netguard.check_link("http://nas.example/a.mp4", policy))
    with pytest.raises(ValueError, match="does not resolve"):
        asyncio.run(netguard.check_link("http://gone.example/a.mp4", policy))
    asyncio.run(netguard.check_link("http://ok.example/a.mp4", policy))
    asyncio.run(netguard.check_link("http://nas.example/a.mp4", netguard.policy_for(Exit(OPEN))))


# --- the checked client -------------------------------------------------------


class _Site(http.server.BaseHTTPRequestHandler):
    hits: list = []
    redirect_to = ""

    def log_message(self, *args):
        pass

    def do_GET(self):
        type(self).hits.append((self.server.server_address[1], self.path))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", type(self).redirect_to)
            self.end_headers()
            return
        body = b"media bytes"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def two_sites():
    _Site.hits = []
    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield [s.server_address[1] for s in servers]
    for server in servers:
        server.shutdown()
        server.server_close()


def _only_port(allowed: int):
    def policy(address: str, port: int) -> str:
        return "" if port == allowed else "refused by the test's rule"
    return policy


async def _get(policy, url):
    async with netguard.checked_client(policy, follow_redirects=True, timeout=10) as client:
        return await client.get(url)


def test_the_client_reads_where_the_rule_lets_it(two_sites):
    first, _ = two_sites
    resp = asyncio.run(_get(_only_port(first), f"http://127.0.0.1:{first}/file"))
    assert resp.status_code == 200 and resp.content == b"media bytes"


def test_a_refused_address_is_never_connected(two_sites):
    first, second = two_sites
    with pytest.raises(httpx.ConnectError, match="refused by the test's rule"):
        asyncio.run(_get(_only_port(first), f"http://127.0.0.1:{second}/file"))
    assert _Site.hits == []


def test_a_redirect_hop_is_checked_at_its_own_dial(two_sites):
    first, second = two_sites
    _Site.redirect_to = f"http://127.0.0.1:{second}/secret"
    with pytest.raises(httpx.ConnectError, match="refused by the test's rule"):
        asyncio.run(_get(_only_port(first), f"http://127.0.0.1:{first}/redirect"))
    assert _Site.hits == [(first, "/redirect")], "the second site saw no request"


def test_a_name_that_changes_its_answer_changes_nothing(two_sites, monkeypatch):
    """The address that passed the check is the one dialled: the resolver is
    asked once per dial, and a second answer (a private address) is never
    used."""
    first, _ = two_sites
    answers = iter([["127.0.0.1"], ["10.0.0.5"], ["10.0.0.5"]])
    asked = []
    real = socket.getaddrinfo

    def fake(host, port, *args, **kw):
        if host == "rebind.example":
            asked.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in next(answers)]
        return real(host, port, *args, **kw)
    monkeypatch.setattr(socket, "getaddrinfo", fake)

    def loopback_only(address: str, port: int) -> str:
        return "" if address == "127.0.0.1" else "refused by the test's rule"
    resp = asyncio.run(_get(loopback_only, f"http://rebind.example:{first}/file"))
    assert resp.status_code == 200
    assert asked == ["rebind.example"], "one lookup, and its answer was the address dialled"


def test_the_client_reads_no_proxy_from_the_environment(two_sites, monkeypatch):
    first, second = two_sites
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{second}")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{second}")
    resp = asyncio.run(_get(_only_port(first), f"http://127.0.0.1:{first}/file"))
    assert resp.status_code == 200
    assert [port for port, _ in _Site.hits] == [first]


# --- the platform's endpoints and the watch ------------------------------------


def test_the_platforms_endpoints(monkeypatch):
    _answers(monkeypatch, {"otodock-proxy": ["172.18.0.2"], "host.docker.internal": ["172.17.0.1", "fd00:0::1"]})
    assert exit_marker.platform_endpoints("http://otodock-proxy:8400") == {("172.18.0.2", 8400)}
    assert exit_marker.platform_endpoints("http://host.docker.internal:8400/x") == {
        ("172.17.0.1", 8400), ("fd00::1", 8400)}
    assert exit_marker.platform_endpoints("https://otodock-proxy") == {("172.18.0.2", 443)}
    assert exit_marker.platform_endpoints("http://gone:8400") == frozenset()
    assert exit_marker.platform_endpoints("") == frozenset()
    assert exit_marker.platform_endpoints("http://[bad") == frozenset()


def test_moved_means_an_address_with_no_opening():
    hooks = (("172.18.0.2", 8400),)
    assert not exit_watch.has_moved(hooks, {("172.18.0.2", 8400)})
    assert exit_watch.has_moved(hooks, {("172.18.0.5", 8400)})
    assert exit_watch.has_moved(hooks, {("172.18.0.2", 8400), ("172.18.0.5", 8400)})
    assert exit_watch.has_moved(hooks, {("172.18.0.2", 8401)})
    assert exit_watch.has_moved((), {("172.18.0.2", 8400)}), "it resolved only after the start"
    assert not exit_watch.has_moved(hooks, frozenset()), "a name that does not resolve says nothing"


class _Clock:
    def __init__(self, limit=50):
        self.sleeps = 0
        self.limit = limit

    def __call__(self, seconds):
        self.sleeps += 1
        if self.sleeps > self.limit:
            raise AssertionError("the watch never ended")


def _watch(tmp_path, answers, busy=lambda port: False, text="closed\nhook 172.18.0.2 8400\n"):
    clock = _Clock()
    feed = iter(answers)
    code = exit_watch.watch(_marker(tmp_path, text), resolve=lambda: next(feed), busy=busy, sleep=clock, port=1)
    return code, clock.sleeps


def test_the_watch_ends_after_two_checks_at_a_new_address(tmp_path):
    same, new = {("172.18.0.2", 8400)}, {("172.18.0.9", 8400)}
    assert _watch(tmp_path, [same, same, new, new]) == (exit_watch.MOVED, 4)


def test_one_odd_answer_moves_nothing(tmp_path):
    same, new = {("172.18.0.2", 8400)}, {("172.18.0.9", 8400)}
    assert _watch(tmp_path, [new, same, new, same, new, new]) == (exit_watch.MOVED, 6)


def test_the_watch_waits_for_a_render_to_end(tmp_path):
    new = {("172.18.0.9", 8400)}
    busy = iter([True, True, False])
    assert _watch(tmp_path, [new] * 6, busy=lambda port: next(busy)) == (exit_watch.MOVED, 4)


def test_the_watch_does_nothing_for_an_open_exit(tmp_path):
    assert _watch(tmp_path, [], text="open\n") == (0, 0)


def test_a_persons_link_is_cut_to_its_host_in_the_log(two_sites, caplog, monkeypatch):
    first, _ = two_sites
    monkeypatch.setenv("PROXY_URL", "http://otodock-proxy:8400")
    with caplog.at_level("INFO", logger="httpx"):
        asyncio.run(_get(_only_port(first), f"http://127.0.0.1:{first}/private/file?key=SECRET"))
    lines = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    assert lines and all("SECRET" not in line and "/private/" not in line for line in lines)
    assert any("http://127.0.0.1/…" in line for line in lines)


def test_the_platforms_own_hook_lines_stay_whole(monkeypatch):
    import logging
    monkeypatch.setenv("PROXY_URL", "http://otodock-proxy:8400")
    record = logging.LogRecord("httpx", logging.INFO, "f", 1, 'HTTP Request: %s %s "%s %d %s"',
                               ("POST", httpx.URL("http://otodock-proxy:8400/v1/hooks/resolve-path"),
                                "HTTP/1.1", 200, "OK"), None)
    assert netguard._HostOnly().filter(record)
    assert "http://otodock-proxy:8400/v1/hooks/resolve-path" in record.getMessage()


# --- each helper on its own (a second layer must not hide a broken first) -------


def test_an_ipv4_address_inside_an_ipv6_one_is_judged_as_itself():
    import ipaddress
    assert netguard._ipv4_inside(ipaddress.ip_address("::ffff:10.0.0.1")) == ipaddress.ip_address("10.0.0.1")
    assert netguard._ipv4_inside(ipaddress.ip_address("64:ff9b::7f00:1")) == ipaddress.ip_address("127.0.0.1")
    assert netguard._ipv4_inside(ipaddress.ip_address("2606:4700::1111")) == ipaddress.ip_address("2606:4700::1111")


@pytest.mark.parametrize("text", ["not-an-address", "", "10.0.0", "1.1.1.1.1", "::g"])
def test_a_string_that_is_no_address_is_never_public_and_never_a_host(text):
    assert netguard.not_public(text) is True
    assert netguard.not_a_host(text) is True


def test_each_rule_alone():
    assert netguard.not_public("10.0.0.1") and netguard.not_public("100.64.0.1") and not netguard.not_public("1.1.1.1")
    assert not netguard.not_a_host("10.0.0.1") and netguard.not_a_host("127.0.0.1")
    assert netguard.not_a_host("169.254.169.254") and netguard.not_a_host("fd00:ec2::254")


def test_only_the_platforms_own_origin_keeps_its_whole_url_in_the_log():
    platform = "http://proxy:8400"
    assert netguard._same_origin(httpx.URL("http://proxy:8400/api/hooks/x?k=1"), platform)
    assert not netguard._same_origin(httpx.URL("http://proxy:84001/k"), platform)
    assert not netguard._same_origin(httpx.URL("http://proxy.example.com:8400/k"), platform)
    assert not netguard._same_origin(httpx.URL("https://proxy:8400/"), platform)
    assert not netguard._same_origin(httpx.URL("http://proxy:8401/"), platform)
    assert not netguard._same_origin(httpx.URL("http://proxy:8400/"), "")


def test_the_platforms_door_is_http_or_https_only():
    assert exit_marker.platform_endpoints("http://127.0.0.1:8400") == frozenset({("127.0.0.1", 8400)})
    assert exit_marker.platform_endpoints("ftp://127.0.0.1:8400") == frozenset()
    assert exit_marker.platform_endpoints("unix:///run/x.sock") == frozenset()
