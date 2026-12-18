"""The network door of an import.

Two layers hold a link away from the local network:

1. The container's own exit, closed by the entrypoint with the platform's
   ``network_exit`` (``close_exit.sh``): the kernel rejects every new
   connection to a private address, whoever makes it (yt-dlp, the Node it
   starts, a redirect, a name that changes its answer). The entrypoint
   writes what it did to a marker only root can write
   (``exit_marker.read_exit``).
2. This module's own check of an address before a connection is made
   (``refusal``): the link's host before anything starts, every dial of a
   direct download (``checked_client``), each redirect hop included, and
   every hop yt-dlp makes, through the import's own proxy (``hop_proxy``).

An import needs the first layer: ``read_exit`` says ``closed`` (the kernel
holds), ``open`` (an admin opened the local network with "Local network" on
Video Tools' row in Admin, MCP Servers, so the company's own servers are
reachable on purpose), ``failed`` (the close did not hold on this host: the
tool started all the same, and an import refuses with ``CLOSE_FAILED``), or
``unset`` (a platform before 2.0, which closes nothing: no import).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import time
import typing
from urllib.parse import urlsplit

import httpcore
import httpx

from ingest.exit_marker import CLOSED, FAILED, OPEN, Exit, _resolve

# The cloud metadata addresses no address-class test catches: the AWS IPv6
# endpoint is a ULA, private but not link-local.
_METADATA = frozenset({ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")})
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SITE_LOCAL_V6 = ipaddress.ip_network("fec0::/10")

NO_CLOSE = ("Importing from a link needs OtoDock 2.0 or newer: this platform does not close "
            "the tool's local network, so the tool opens no link.")
CLOSE_FAILED = ("Video Tools could not close its local network when it started: this host does not let "
                "a container set its own network rules. So the tool opens no link. Renders and its other "
                "tools work. An admin can turn on \"Local network\" on Video Tools' row in Admin, MCP "
                "Servers to import without the close.")


def _ipv4_inside(ip):
    """The address ``ip`` stands for: the IPv4 address inside an IPv4-mapped
    IPv6 address or one under the NAT64 prefix, else ``ip`` itself."""
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def not_public(address: str) -> bool:
    """True for every address that is not publicly routable: private,
    shared (CGNAT), loopback, link-local (the cloud metadata address
    included), reserved, unspecified, multicast, the documentation and
    benchmark ranges, and a string that is no address."""
    try:
        ip = _ipv4_inside(ipaddress.ip_address(address.split("%", 1)[0]))
    except ValueError:
        return True
    if ip.version == 6 and ip in _SITE_LOCAL_V6:
        return True
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
            or ip.is_unspecified or ip.is_multicast or not ip.is_global)


def not_a_host(address: str) -> bool:
    """True for the addresses no link reaches even when an admin opened the
    local network: this machine's own (loopback, unspecified, ``0.0.0.0/8``),
    link-local and the metadata addresses, multicast and reserved."""
    try:
        ip = _ipv4_inside(ipaddress.ip_address(address.split("%", 1)[0]))
    except ValueError:
        return True
    return (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
            or ip.is_reserved or ip in _METADATA
            or (ip.version == 4 and ip in _THIS_NETWORK))


def _normal(address: str) -> str:
    """An address in the one form the marker and the resolver's answers are
    compared in."""
    try:
        return str(ipaddress.ip_address(address.split("%", 1)[0]))
    except ValueError:
        return address


#: ``policy(address, port)`` answers why a connection is refused, or "".
Policy = typing.Callable[[str, int], str]


def policy_for(exit_: Exit, platform: frozenset[tuple[str, int]] = frozenset()) -> Policy:
    """The rule of a link's addresses for the exit's state. Closed: public
    addresses only. Open: the local network too, but never this machine, a
    link-local address or the platform's own door. Unset: nothing."""
    own = frozenset((_normal(a), p) for a, p in (*platform, *exit_.hooks))

    def refusal(address: str, port: int) -> str:
        if exit_.state not in (CLOSED, OPEN):
            return CLOSE_FAILED if exit_.state == FAILED else NO_CLOSE
        if (_normal(address), port) in own:
            return "it is the platform's own address"
        if exit_.state == CLOSED and not_public(address):
            return ("it is an address of the local network, which this tool does not reach "
                    "unless an admin turns on \"Local network\" on Video Tools' row in Admin, "
                    "MCP Servers")
        if not_a_host(address):
            return "it is an address of this machine or of no machine"
        return ""

    return refusal


class Refused(OSError):
    """The link, or a hop of it, names an address the import may not reach."""


def checked_addresses(host: str, port: int, policy: Policy) -> list[str]:
    """The addresses ``host`` resolves to, when every one passes ``policy``.
    One that does not refuses the whole name: a name that answers a public
    and a private address is not dialled at all. Blocking."""
    addresses = _resolve(host, port)
    if not addresses:
        raise socket.gaierror(f"the host {host!r} does not resolve")
    for address in addresses:
        why = policy(address, port)
        if why:
            raise Refused(f"{host} is refused: {why}")
    return addresses


LINK_FORM = "Give a link that starts with http:// or https://."


def link_parts(url: str) -> tuple[str, str, int]:
    """``(scheme, host, port)`` of a link the tool may open, or
    ``ValueError`` with the reason: http and https only, a host, no user
    name or password in it (that is a login, and the tool logs in nowhere)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"No link was given. {LINK_FORM}")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        raise ValueError(f"The link has a space or a control character in it. {LINK_FORM}")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError(f"This is not a link the tool can read. {LINK_FORM}") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"This is not a link the tool can read. {LINK_FORM}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("The link carries a user name or a password. The tool signs in nowhere: "
                         "give a link that needs no login.")
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80)


async def check_link(url: str, policy: Policy) -> None:
    """Refuse a link whose host resolves to an address ``policy`` refuses
    (``ValueError`` with the reason), before anything is started for it."""
    _, host, port = link_parts(url)
    try:
        await asyncio.wait_for(asyncio.to_thread(checked_addresses, host, port, policy), 15)
    except Refused as exc:
        raise ValueError(f"The link was not opened: {exc}.") from None
    except (OSError, asyncio.TimeoutError):
        raise ValueError(f"The link was not opened: the name {host} does not resolve.") from None


def _same_origin(url: httpx.URL, platform: str) -> bool:
    """Whether ``url`` is on the platform's own scheme, host and port: a
    host that only starts like it (``proxy:8400.example.com``) is not."""
    try:
        own = httpx.URL(platform)
    except (httpx.InvalidURL, TypeError):
        return False
    return bool(platform) and (url.scheme, url.host, url.port) == (own.scheme, own.host, own.port)


class _HostOnly(logging.Filter):
    """httpx writes each request's whole URL to the log. A person's link can
    carry a key in its path or query, so a URL that is not the platform's
    own is cut to its scheme and host there."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 2 and isinstance(args[1], httpx.URL):
            url = args[1]
            if not _same_origin(url, os.environ.get("PROXY_URL", "")):
                record.args = (args[0], f"{url.scheme}://{url.host}/…", *args[2:])
        return True


logging.getLogger("httpx").addFilter(_HostOnly())


class _CheckedBackend(httpcore.AsyncNetworkBackend):
    """httpcore's backend with the dial checked: the pool hands it a URL's
    host, it connects only to that host's checked addresses. A redirect is
    a new dial, checked the same way, and a name that changes its answer
    between the check and the dial changes nothing: the checked address is
    the one dialled."""

    def __init__(self, policy: Policy) -> None:
        self._policy = policy
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            addresses = await asyncio.wait_for(
                asyncio.to_thread(checked_addresses, host, port, self._policy), timeout)
        except asyncio.TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"resolving {host!r} timed out") from exc
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        last: Exception | None = None
        for i, address in enumerate(addresses):
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                break
            share = left if left is None else left / (len(addresses) - i)
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=share, local_address=local_address,
                    socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        if last is not None:
            raise last
        raise httpcore.ConnectTimeout(f"connecting to {host!r} timed out")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("a checked client connects over TCP only")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _CheckedTransport(httpx.AsyncHTTPTransport):
    """An httpx transport on the checked backend. The base class's
    ``__init__`` only builds the pool, so it is not called (httpx 0.28)."""

    def __init__(self, policy: Policy) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=4, max_keepalive_connections=0,
            http1=True, http2=False, retries=0,
            network_backend=_CheckedBackend(policy),
        )


def checked_client(policy: Policy, **kwargs) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` that connects only where ``policy`` lets it,
    every redirect hop included. It reads no proxy from the environment: a
    proxy would make the dial, past the check."""
    return httpx.AsyncClient(transport=_CheckedTransport(policy), trust_env=False, **kwargs)
