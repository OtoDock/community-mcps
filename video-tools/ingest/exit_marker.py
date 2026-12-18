"""What the entrypoint did to the container's own exit, and where the
platform's door is. Kept free of heavy imports: the entrypoint's watch
(``exit_watch``) runs for the container's whole life on this module alone.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import stat
from dataclasses import dataclass
from urllib.parse import urlsplit

MARKER = "/run/video-tools/network"
# The marker counts only as root's own file: the server's user cannot have
# written it. The suite names its own user here.
MARKER_OWNER = 0

CLOSED, OPEN, UNSET, FAILED = "closed", "open", "unset", "failed"


@dataclass(frozen=True)
class Exit:
    """The container's exit as the entrypoint left it: ``state`` and, when
    closed, the openings it kept for the platform's hooks."""
    state: str
    hooks: tuple[tuple[str, int], ...] = ()


def read_exit(path: str | None = None) -> Exit:
    """The marker, read with no link followed. Anything but a regular file
    of ``MARKER_OWNER`` that no one else can write, with a first line this
    module knows, is ``unset``: an import then refuses."""
    try:
        fd = os.open(path or MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return Exit(UNSET)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != MARKER_OWNER
                or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            return Exit(UNSET)
        lines = os.read(fd, 4096).decode("ascii", "replace").splitlines()
    finally:
        os.close(fd)
    if not lines or lines[0] not in (CLOSED, OPEN, FAILED):
        return Exit(UNSET)
    if lines[0] == FAILED:
        return Exit(FAILED)
    hooks = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) == 3 and parts[0] == "hook" and parts[2].isdigit():
            hooks.append((parts[1], int(parts[2])))
    return Exit(lines[0], tuple(hooks))


def _resolve(host: str, port: int) -> list[str]:
    out: list[str] = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        address = str(info[4][0])
        if address not in out:
            out.append(address)
    return out


def platform_endpoints(proxy_url: str | None = None) -> frozenset[tuple[str, int]]:
    """The platform's own door as this container reaches it: every address
    the host of ``PROXY_URL`` resolves to, with its port; nothing for a
    scheme other than http or https. ``close_exit.sh`` opens exactly these,
    and the watch compares them with the marker. No link is read from there.
    Blocking: a thread runs it."""
    url = os.environ.get("PROXY_URL", "") if proxy_url is None else proxy_url
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return frozenset()
    if not host or parts.scheme not in ("http", "https"):
        return frozenset()
    try:
        return frozenset((str(ipaddress.ip_address(address.split("%", 1)[0])), port)
                         for address in _resolve(host, port))
    except (OSError, ValueError):
        return frozenset()
