"""The entrypoint's watch of the platform's address.

A closed exit keeps one opening: the platform's port at the address its
name resolved to when the container started. When the platform's container
is made again it can come back at another address, and the hooks of every
call would then be rejected by the tool's own rules. Nothing inside the
container can change the rules (the capability is gone), so this watch ends
with ``MOVED`` and the entrypoint ends the container: its restart opens the
new address. It waits while a background render runs.

Run by the entrypoint as ``python -m ingest.exit_watch <marker>``.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

from ingest.exit_marker import CLOSED, platform_endpoints, read_exit

MOVED = 3
INTERVAL_S = 60.0
# One odd answer of the resolver moves nothing: the address must be new at
# this many checks in a row.
STRIKES = 2


def has_moved(hooks, resolved) -> bool:
    """Whether the platform now answers at an address with no opening. A
    name that does not resolve says nothing."""
    return bool(resolved) and not set(resolved) <= set(hooks)


def _busy(port: int) -> bool:
    """Whether the server says a background render waits or runs. A server
    that does not answer is not busy: a restart cannot hurt it."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/busy", timeout=5) as resp:
            return bool(json.loads(resp.read(4096)).get("busy"))
    except (OSError, ValueError):
        return False


def watch(marker: str, *, resolve=platform_endpoints, busy=_busy, sleep=time.sleep,
          port: int | None = None) -> int:
    exit_ = read_exit(marker)
    if exit_.state != CLOSED:
        return 0
    port = int(os.environ.get("MCP_PORT", "8933")) if port is None else port
    strikes = 0
    while True:
        sleep(INTERVAL_S)
        strikes = strikes + 1 if has_moved(exit_.hooks, resolve()) else 0
        if strikes >= STRIKES and not busy(port):
            return MOVED


if __name__ == "__main__":
    sys.exit(watch(sys.argv[1]))
