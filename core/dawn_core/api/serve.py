"""How dawn-core's server takes connections: some from each address at once, and none with a request that does not
arrive in time.

With no limit on connections, another device on the network could hold enough of them, idle or with a request
trickling in, to take all of dawn-core's files (the health check, the face's stop button and the watchdog's keepalives
then failed) or a lot of its memory (400 uploads held one byte short: 868 MiB); with uvicorn's own limit on all
connections at once, 31 of them had every request answered 503 (security review and the sceptic, rounds X and Y).
So: at most PER_ADDRESS connections at once from one address (a /64 for IPv6, where a device has many) and OTHERS from
all of them together, and a request's head and body must arrive within REQUEST_S. Connections from this machine (the
face, dawn-update, dawn-timed) are never counted nor refused. A connection that becomes a WebSocket keeps its place
until it ends.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from typing import Any

try:
    import h11
    from uvicorn.protocols.http.h11_impl import H11Protocol, RequestResponseCycle
    from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol
except ImportError:  # (a uvicorn laid out otherwise: dawn-core is served as uvicorn serves, and says so; usable())
    h11 = H11Protocol = RequestResponseCycle = AutoWebSocketsProtocol = None  # type: ignore[assignment,misc]

log = logging.getLogger("dawn.serve")

PER_ADDRESS = 16
OTHERS = 256
REQUEST_S = 30.0

HEAD_LINES_MOST = 100 + 2  # (a request's line, 100 headers and the blank line: api/limits.py's HEADERS_MOST)
HEAD_MOST = 16 * 1024  # (as uvicorn holds a head that comes in pieces to: limits.HEAD_MAX)
_HEAD_END = re.compile(rb"\n\r?\n")  # (as h11 finds it)
SAY_EVERY_S = 60.0  # (what was refused, or closed late, said once in so long: each one said flooded the journal)

_open: dict[str, int] = {}  # address (or /64) -> connections open from it


class _Tally:
    """Connections refused (or closed for being late), said in the journal at most once every SAY_EVERY_S, with how many
    since and from where: one line for each was 147,000 lines in 75 s from one device (round Z)."""

    def __init__(self, what: str) -> None:
        self.what, self.n, self.said, self.where = what, 0, -SAY_EVERY_S, set()

    def add(self, client: Any) -> None:
        self.n += 1
        if len(self.where) < 8:
            self.where.add(str(client[0]) if isinstance(client, tuple | list) and client else "?")
        now = time.monotonic()
        if now - self.said >= SAY_EVERY_S:
            log.warning("%d connection(s) %s in the last %.0f s, from %s", self.n, self.what, min(now - self.said, SAY_EVERY_S),
                        ", ".join(sorted(self.where)) + (" and others" if len(self.where) >= 8 else ""))
            self.n, self.said, self.where = 0, now, set()


_refused = _Tally(f"refused ({PER_ADDRESS} at once from one address, {OTHERS} from all others together, at most)")
_late = _Tally(f"closed, their request not all there within {REQUEST_S:.0f} s")


def usable() -> str | None:
    """None if this uvicorn has what DawnH11Protocol builds on, else what it lacks: pip installs the newest uvicorn,
    whose protocol may have changed, and dawn-core is then served as uvicorn serves (no limits, and the journal says
    why) rather than not at all."""
    if h11 is None or H11Protocol is None or RequestResponseCycle is None or AutoWebSocketsProtocol is None:
        return "its h11 and WebSocket protocols are not where they were"
    lacks = [n for n in ("connection_made", "connection_lost", "handle_events", "on_response_complete", "handle_websocket_upgrade")
             if not callable(getattr(H11Protocol, n, None))]
    names = set(H11Protocol.__init__.__code__.co_names) | set(H11Protocol.connection_made.__code__.co_names)
    lacks += [f"self.{n}" for n in ("cycle", "transport", "loop", "client", "conn") if n not in names]
    if not callable(getattr(H11Protocol, "data_received", None)) or getattr(h11, "IDLE", None) is None:
        lacks.append("data_received, or h11.IDLE")
    if "more_body" not in RequestResponseCycle.__init__.__code__.co_names:
        lacks.append("RequestResponseCycle.more_body")
    return f"its h11 protocol has no {', '.join(lacks)}" if lacks else None


def address_key(client: Any) -> str | None:
    """What a connection from `client` ((host, port), as uvicorn has it) is counted under, or None for this machine."""
    host = client[0] if isinstance(client, tuple | list) and client else None
    try:
        ip = ipaddress.ip_address(str(host))
    except ValueError:
        return "unknown"
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return None
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def _take(key: str | None) -> bool:
    if key is None:
        return True
    if _open.get(key, 0) >= PER_ADDRESS or sum(_open.values()) >= OTHERS:
        return False
    _open[key] = _open.get(key, 0) + 1
    return True


def _give_back(key: str | None) -> None:
    if key is not None and key in _open:
        _open[key] -= 1
        if _open[key] <= 0:
            del _open[key]


class DawnH11Protocol(H11Protocol or asyncio.Protocol):  # type: ignore[misc]
    """uvicorn's HTTP/1.1 protocol, with the limits above."""

    _dawn_key: str | None = None
    _dawn_timer: asyncio.TimerHandle | None = None
    _dawn_seen: Any = None  # (the request cycle the deadline is not for: the one before)
    _dawn_head: tuple[int, int, bytes] | None = None  # (lines and bytes of the head on its way, and its last 2 bytes)

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        key = address_key(self.client)
        if not _take(key):
            _refused.add(self.client)
            transport.close()
            return
        self._dawn_key = key
        self._dawn_arm()

    def connection_lost(self, exc: Exception | None) -> None:
        self._dawn_disarm()
        _give_back(self._dawn_key)
        self._dawn_key = None
        super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        """A head is counted as it comes, before h11 makes anything of it: one of thousands of tiny headers that arrived
        whole was parsed into thousands of objects before api/limits.py could refuse it (431), and 450 of them, one
        after another, left dawn-core holding some 100 MiB more (round Z)."""
        if not self._dawn_head_ok(data):
            body = f"a request's head may hold {HEAD_LINES_MOST - 2} headers and {HEAD_MOST // 1024} KiB at most".encode()
            self.transport.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\ncontent-type: text/plain; charset=utf-8\r\n"
                                 b"content-length: %d\r\nconnection: close\r\n\r\n%s" % (len(body), body))
            self.transport.close()
            return
        super().data_received(data)

    def _dawn_head_ok(self, data: bytes) -> bool:
        if self.transport.is_closing() or getattr(getattr(self, "conn", None), "their_state", None) is not h11.IDLE:
            self._dawn_head = None  # (no head on its way: a body, or an answer being sent)
            return True
        lines, size, tail = self._dawn_head or (0, 0, b"")
        seen = tail + data
        end = _HEAD_END.search(seen)
        part = data if end is None else data[: max(0, end.end() - len(tail))]
        lines, size = lines + part.count(b"\n"), size + len(part)
        if lines > HEAD_LINES_MOST or size > HEAD_MOST:
            return False
        self._dawn_head = None if end is not None else (lines, size, seen[-2:])
        return True

    def handle_events(self) -> None:
        super().handle_events()
        cycle = self.cycle
        if cycle is not None and cycle is not self._dawn_seen and not getattr(cycle, "more_body", False):
            self._dawn_disarm()  # (this request is all here)

    def on_response_complete(self) -> None:
        # (the next request on this connection in time too: armed before uvicorn takes up one already sent, which is
        # then all here, and disarmed; never for one being answered)
        self._dawn_seen = self.cycle
        self._dawn_arm()
        super().on_response_complete()
        if self.transport.is_closing():
            self._dawn_disarm()

    def handle_websocket_upgrade(self, event: Any) -> None:
        self._dawn_disarm()
        key, self._dawn_key = self._dawn_key, None
        super().handle_websocket_upgrade(event)
        protocol = self.transport.get_protocol()
        if isinstance(protocol, DawnWebSocketProtocol):
            protocol._dawn_key = key  # (given back when the WebSocket ends)
        else:
            _give_back(key)

    def _dawn_arm(self) -> None:
        self._dawn_disarm()
        self._dawn_timer = self.loop.call_later(REQUEST_S, self._dawn_late)

    def _dawn_disarm(self) -> None:
        if self._dawn_timer is not None:
            self._dawn_timer.cancel()
            self._dawn_timer = None

    def _dawn_late(self) -> None:
        self._dawn_timer = None
        if not self.transport.is_closing():
            _late.add(self.client)
            self.transport.close()


class DawnWebSocketProtocol(AutoWebSocketsProtocol or asyncio.Protocol):  # type: ignore[misc]
    """uvicorn's own WebSocket protocol (the one it would choose), giving back the place the connection had
    (DawnH11Protocol) when it ends."""

    _dawn_key: str | None = None

    def connection_lost(self, exc: Exception | None) -> None:
        _give_back(self._dawn_key)
        self._dawn_key = None
        super().connection_lost(exc)
