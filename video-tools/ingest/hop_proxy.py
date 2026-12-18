"""A forward proxy on the loopback for yt-dlp's own hops.

yt-dlp resolves a name again, follows redirects and fetches the addresses a
manifest names, all past the tool's check of the link. Run with ``--proxy``
pointing here, every one of those connections is judged by the import's
own rule (``netguard.checked_addresses`` with the import's policy) and the
checked address is the one dialled, as a direct download's are. So in a
closed exit the container's own loopback is not reachable through
yt-dlp, and in an open one this machine, link-local addresses and the
platform's own port stay out of reach.

Two forms, all yt-dlp sends: ``CONNECT host:port`` for https (a tunnel of
bytes, the TLS stays end to end), and a plain ``GET http://host/path``,
sent on with ``Connection: close`` so one connection carries one request.
A refused hop gets ``403`` and is logged by host only.
"""

from __future__ import annotations

import asyncio
import contextlib
from urllib.parse import urlsplit

from ingest import netguard
from shared import logger

HEAD_MAX = 64 * 1024
# The dial of a checked address (the tests put a stand-in in its place).
_open = asyncio.open_connection
IDLE_S = 120.0
MAX_CLIENTS = 16
_DROPPED = (b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive")


class _Refusal(Exception):
    """A hop the proxy answers itself: its status and why."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status


async def _read_head(reader: asyncio.StreamReader) -> bytes:
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), IDLE_S)
    except asyncio.LimitOverrunError:
        raise _Refusal(431, "a request head past 64 KB") from None
    except (asyncio.IncompleteReadError, asyncio.TimeoutError):
        raise _Refusal(400, "no whole request head") from None
    return head


async def _dial(host: str, port: int, policy: netguard.Policy):
    """A connection to ``host`` at an address the import's rule lets it
    reach: the checked address is the one dialled."""
    try:
        addresses = await asyncio.wait_for(
            asyncio.to_thread(netguard.checked_addresses, host, port, policy), 15)
    except netguard.Refused as exc:
        raise _Refusal(403, str(exc)) from None
    except (OSError, asyncio.TimeoutError):
        raise _Refusal(502, f"{host} does not resolve") from None
    last: Exception | None = None
    for address in addresses:
        try:
            return await asyncio.wait_for(_open(address, port), 30)
        except (OSError, asyncio.TimeoutError) as exc:
            last = exc
    raise _Refusal(502, f"{host} did not answer ({last})")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await asyncio.wait_for(reader.read(65536), IDLE_S):
            writer.write(chunk)
            await writer.drain()
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        pass
    finally:
        with contextlib.suppress(OSError):
            writer.close()


async def _relay(client: tuple, upstream: tuple) -> None:
    (c_reader, c_writer), (u_reader, u_writer) = client, upstream
    await asyncio.gather(_pipe(c_reader, u_writer), _pipe(u_reader, c_writer))


def _origin_form(head: bytes, path: str) -> bytes:
    """The request head sent on: origin-form, its proxy headers gone and one
    request a connection."""
    lines = head.split(b"\r\n")
    method, _, version = lines[0].split(b" ", 2)
    kept = [line for line in lines[1:] if line and line.split(b":", 1)[0].strip().lower() not in _DROPPED]
    return b"\r\n".join([b" ".join([method, path.encode("ascii"), version]), *kept,
                         b"Connection: close", b"", b""])


class HopProxy:
    """The proxy of one import: ``url`` is what yt-dlp's ``--proxy`` takes."""

    def __init__(self, policy: netguard.Policy) -> None:
        self._policy = policy
        self._server: asyncio.base_events.Server | None = None
        self._slots = asyncio.Semaphore(MAX_CLIENTS)
        self._tasks: set[asyncio.Task] = set()
        self.refused: list[str] = []
        self.url = ""

    async def __aenter__(self) -> HopProxy:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=HEAD_MAX)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            async with self._slots:
                await self._serve(reader, writer)
        except _Refusal as exc:
            self.refused.append(str(exc))
            logger.info("import: a hop of yt-dlp was refused: %s", exc)
            with contextlib.suppress(OSError):
                writer.write(f"HTTP/1.1 {exc.status} Refused\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                             .encode())
                await writer.drain()
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            with contextlib.suppress(OSError):
                writer.close()
            if task is not None:
                self._tasks.discard(task)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await _read_head(reader)
        try:
            method, target, _ = head.split(b"\r\n", 1)[0].decode("ascii").split(" ", 2)
        except (UnicodeDecodeError, ValueError):
            raise _Refusal(400, "a request line the proxy does not read") from None
        if method == "CONNECT":
            host, sep, port = target.rpartition(":")
            host = host.strip("[]")
            if not sep or not port.isdigit() or not host:
                raise _Refusal(400, "a CONNECT with no host and port")
            upstream = await _dial(host, int(port), self._policy)
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await _relay((reader, writer), upstream)
            return
        try:
            parts = urlsplit(target)
            host, port = parts.hostname, parts.port or 80
        except ValueError:
            raise _Refusal(400, "a link the proxy does not read") from None
        if parts.scheme != "http" or not host:
            raise _Refusal(400, "a plain request must name an http link")
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        upstream = await _dial(host, port, self._policy)
        upstream[1].write(_origin_form(head, path))
        await upstream[1].drain()
        await _relay((reader, writer), upstream)
