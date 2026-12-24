"""How dawn-core's server takes connections: some from each address at once, and none with a request that does not
arrive in time.

With no limit on connections, another device on the network could hold enough of them, idle or with a request
trickling in, to take all of dawn-core's files (the health check, the face's stop button and the watchdog's keepalives
then failed) or a lot of its memory (400 uploads held one byte short: 868 MiB); with uvicorn's own limit on all
connections at once, 31 of them had every request answered 503 (security review and the sceptic, rounds X and Y).
So: at most PER_ADDRESS connections at once from one address, of them WS_PER_ADDRESS WebSockets (so that a browser's
tabs, each with its WebSocket, never leave its requests no room: the sceptic, round Z, 16 tabs and the stop button
failed in every one), and OTHERS from all of them together; a request's head and body must arrive within REQUEST_S.
Connections from this machine (the face, dawn-update, dawn-timed) are never counted nor refused. A connection that
becomes a WebSocket keeps its place until it ends.
"""

from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import logging
import re
import socket
import struct
import termios
import time
from contextlib import suppress
from typing import Any

try:
    import h11
    from uvicorn.protocols.http.h11_impl import H11Protocol, RequestResponseCycle
    from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol
except ImportError:  # (a uvicorn laid out otherwise: dawn-core is served as uvicorn serves, and says so; usable())
    h11 = H11Protocol = RequestResponseCycle = AutoWebSocketsProtocol = None  # type: ignore[assignment,misc]

log = logging.getLogger("dawn.serve")

PER_ADDRESS = 32
WS_PER_ADDRESS = 24
OTHERS = 512
REQUEST_S = 30.0

HEAD_LINES_MOST = 100 + 2  # (a request's line, 100 headers and the blank line: api/limits.py's HEADERS_MOST)
HEAD_MOST = 16 * 1024  # (as uvicorn holds a head that comes in pieces to: limits.HEAD_MAX)
_HEAD_END = re.compile(rb"\n\r?\n")  # (as h11 finds it)
SAY_EVERY_S = 60.0  # (what was refused, or closed late, said once in so long: each one said flooded the journal)
WRITE_STALL_S = 30.0  # what is sent to a connection, once it piles up, must be taken within so long, or it is cut
USER_TIMEOUT_MS = 60_000  # (TCP_USER_TIMEOUT, another device's connections: what it does not take for so long ends it)

_open: dict[str, int] = {}  # address -> connections open from it
_ws_open: dict[str, int] = {}  # address -> of them, WebSockets


class _Tally:
    """Connections refused (or closed for being late), said in the journal at most once every SAY_EVERY_S, with how many
    since and from where: one line for each was 147,000 lines in 75 s from one device (round Z)."""

    def __init__(self, what: str, of: str = "connection(s)") -> None:
        self.what, self.of, self.n, self.said = what, of, 0, -SAY_EVERY_S
        self.where: set[str] = set()
        self.flush: asyncio.TimerHandle | None = None

    def add(self, client: Any) -> None:
        self.n += 1
        if len(self.where) < 8 and isinstance(client, tuple | list) and client:
            self.where.add(str(client[0]))
        now = time.monotonic()
        if now - self.said >= SAY_EVERY_S:
            self._say(now)
        elif self.flush is None:  # (what comes after is said when the minute is up, should nothing more come)
            with suppress(RuntimeError):
                self.flush = asyncio.get_running_loop().call_later(SAY_EVERY_S - (now - self.said), self._flushed)

    def _flushed(self) -> None:
        self.flush = None
        if self.n:
            self._say(time.monotonic())

    def _say(self, now: float) -> None:
        where = (", from " + ", ".join(sorted(self.where)) + (" and others" if len(self.where) >= 8 else "")) if self.where else ""
        log.warning("%d %s %s in the last %.0f s%s", self.n, self.of, self.what, min(now - self.said, SAY_EVERY_S), where)
        self.n, self.said, self.where = 0, now, set()


_refused = _Tally(f"refused ({PER_ADDRESS} at once from one address, {OTHERS} from all others together, at most)")
_late = _Tally(f"closed, their request not all there within {REQUEST_S:.0f} s")
_ws_refused = _Tally(f"refused a WebSocket ({WS_PER_ADDRESS} at once from one address at most)")
_stalled = _Tally(f"cut, what was sent to them not taken within {WRITE_STALL_S:.0f} s")
_bad = _Tally("refused by the web server (not HTTP Dawn reads)", of="request(s)")
_upgrades = _Tally("asked for an upgrade Dawn does not do (answered over HTTP/1.1)", of="request(s)")
_no_ws = _Tally("for a WebSocket refused: the web server has no WebSocket library (pip install 'uvicorn[standard]')", of="request(s)")


class _QuietUvicorn(logging.Filter):
    """uvicorn's own warning for each request it refuses, said once a minute with how many instead: one line for each
    was 55,121 lines in 10 s from one device, which wore the SD card and pushed Dawn's own out of the journal (security
    review, round Z)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno > logging.WARNING:
            return True
        msg = str(record.msg)
        # each said apart: an upgrade it does not do (h2c, say) is answered, not refused; and a web server with no
        # WebSocket library is an install to mend, not a device's doing (the sceptic, round AA)
        for start, tally in (("Invalid HTTP request received.", _bad), ("Unsupported upgrade request.", _upgrades),
                             ("No supported WebSocket library detected", _no_ws)):
            if msg.startswith(start):
                tally.add(None)
                return False
        return True


_QUIET = _QuietUvicorn()


def quiet_uvicorn() -> None:
    """Put the filter on uvicorn's logger (once)."""
    lg = logging.getLogger("uvicorn.error")
    if _QUIET not in lg.filters:
        lg.addFilter(_QUIET)


def usable() -> str | None:
    """None if this uvicorn has what DawnH11Protocol builds on, else what it lacks: pip installs the newest uvicorn,
    whose protocol may have changed, and dawn-core is then served as uvicorn serves (no limits, and the journal says
    why) rather than not at all. Never raises (the sceptic, round Z: a protocol with no __init__ of its own made it
    raise, and dawn-core did not start)."""
    try:
        return _lacks()
    except Exception as e:  # noqa: BLE001
        return f"its protocol could not be looked at ({type(e).__name__}: {e})"


def _lacks() -> str | None:
    if h11 is None or H11Protocol is None or RequestResponseCycle is None or AutoWebSocketsProtocol is None:
        return "its h11 and WebSocket protocols are not where they were"
    lacks = [n for n in ("connection_made", "connection_lost", "handle_events", "on_response_complete", "handle_websocket_upgrade")
             if not callable(getattr(H11Protocol, n, None))]
    names = set(_names(H11Protocol.__init__)) | set(_names(H11Protocol.connection_made))
    lacks += [f"self.{n}" for n in ("cycle", "transport", "loop", "client", "conn") if n not in names]
    if not callable(getattr(H11Protocol, "data_received", None)) or getattr(h11, "IDLE", None) is None:
        lacks.append("data_received, or h11.IDLE")
    lacks += [f"RequestResponseCycle.{n}" for n in ("more_body", "keep_alive", "response_complete")
              if n not in _names(RequestResponseCycle.__init__)]
    lacks += [f"h11.{n}" for n in ("DONE", "SEND_BODY", "MIGHT_SWITCH_PROTOCOL") if getattr(h11, n, None) is None]
    if not isinstance(getattr(getattr(h11, "Connection", None), "trailing_data", None), property):
        lacks.append("h11.Connection.trailing_data")
    lacks += [f"{n} of its WebSocket protocol" for n in ("pause_writing", "resume_writing", "connection_lost")
              if not callable(getattr(AutoWebSocketsProtocol, n, None))]
    return f"its h11 protocol has no {', '.join(lacks)}" if lacks else None


def _names(fn: Any) -> tuple[str, ...]:
    """The names a function's code uses (none for one not written in Python)."""
    return getattr(getattr(fn, "__code__", None), "co_names", ())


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
    return str(ip)  # (an IPv6 address as itself: a home's /64 is every device's in it; the sceptic, round Z)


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


def _ws_give_back(key: str | None) -> None:
    if key is not None and key in _ws_open:
        _ws_open[key] -= 1
        if _ws_open[key] <= 0:
            del _ws_open[key]


class _Conn:
    """The transport uvicorn is given for a connection: what is sent on it must be taken. It counts what is written, so
    that what the client has taken (written, less what dawn-core and the kernel still hold) is known; while anything
    is not yet taken it is watched, and if none of it is taken for WRITE_STALL_S the connection is cut (a reset, the
    kernel's buffers let go). A close waits until all of it is taken, or the cut: the connection keeps its place till
    then. Before this, a client that read nothing kept its connection, its place and what was sent to it as long as it
    liked (a close waits for what was sent to go: 16 WebSockets, +336 MiB; security review, round Z); and once dawn-core
    let go, the kernel kept the socket and what was queued for a minute or more (round AA's own run)."""

    def __init__(self, transport: Any, client: Any) -> None:
        self._t, self._client = transport, client
        self._written = 0
        self._closing = False
        self._hurry = False  # (dawn-core is stopping: a close waits for nothing)
        self._timer: asyncio.TimerHandle | None = None
        self._taken = -1
        self._since = 0.0
        self._delay = 0.05  # (how soon it is looked at again: soon after a close, then less often)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._t, name)

    def write(self, data: Any) -> None:
        self._written += len(data)
        self._t.write(data)
        self._watch()

    def writelines(self, lines: Any) -> None:
        for data in lines:
            self.write(data)

    def is_closing(self) -> bool:
        return self._closing or self._t.is_closing()

    def close(self) -> None:
        if self._closing or self._t.is_closing():
            return
        self._closing = True  # (reading goes on: a reset or a FIN from the client is seen, and what comes is let go)
        if self._hurry:
            self._finish()
        else:
            self._stop()
            self._delay = 0.05
            self._check()

    def hurry(self) -> None:
        """dawn-core is stopping: its connections are closed now, what is still pending cut, an answer being sent too,
        and a restart does not wait on a device that reads nothing (security review, round AA: one reading a little
        every 10 s held a stop 61 s, past systemd's 45)."""
        self._hurry = True
        if self._t.is_closing():
            return
        try:
            pending = _pending(self._t)
        except Exception:  # noqa: BLE001
            pending = 0
        if pending or self._closing:
            self._closing = True
            self._finish()

    def _finish(self) -> None:
        self._stop()
        try:
            pending = _pending(self._t)
        except Exception:  # noqa: BLE001
            pending = 0
        if pending:
            _cut(self._t)
        else:
            self._t.close()

    def abort(self) -> None:
        self._stop()
        self._t.abort()

    def _watch(self) -> None:
        if self._timer is None and not self._t.is_closing():
            self._taken, self._since, self._delay = -1, time.monotonic(), _every()
            self._timer = asyncio.get_running_loop().call_later(self._delay, self._check)

    def _stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _check(self) -> None:
        self._timer = None
        if self._t.is_closing():
            return
        try:
            pending = _pending(self._t)
        except Exception:  # noqa: BLE001
            pending = 0
        if not pending:
            if self._closing:
                self._t.close()  # (all taken: closed as uvicorn asked)
            return
        taken = self._written - pending
        now = time.monotonic()
        if taken != self._taken:  # (some of it taken since it was last looked at: more time)
            self._taken, self._since = taken, now
        elif now - self._since >= WRITE_STALL_S:
            _stalled.add(self._client)
            _cut(self._t)
            return
        self._delay = min(self._delay * 2, _every())
        self._timer = asyncio.get_running_loop().call_later(self._delay, self._check)


def _every() -> float:
    return min(5.0, WRITE_STALL_S / 4)


def _pending(transport: Any) -> int:
    """What is sent to a connection and not yet taken: the transport's buffer and the socket's queue (what the kernel
    holds unsent or unacknowledged; only once that empties does the transport's buffer go down, and a client reading
    steadily, if slowly, looked as if it took nothing: round Z's own test)."""
    n = transport.get_write_buffer_size()
    with suppress(Exception):
        sock = transport.get_extra_info("socket")
        n += struct.unpack("i", fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b"\0\0\0\0"))[0]
    return n


def _cut(transport: Any) -> None:
    """End a connection now, what is queued for it let go: a reset (SO_LINGER 0), not a close that leaves the kernel
    holding the socket and its buffers, MiB of them, until it gives up (round AA's own run)."""
    with suppress(Exception):
        transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    transport.abort()


def _let_go(transport: Any, key: str | None) -> None:
    """When a connection from another device ends with what was sent to it still in the kernel's queue (a path that
    closed it past _Conn), a reset, so that the kernel does not keep it: the last stop after every other (round AA)."""
    if key is None:
        return
    with suppress(Exception):
        if _pending(transport):
            transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


def _user_timeout(transport: Any) -> None:
    """TCP_USER_TIMEOUT on a connection from another device: what is sent to it and not taken (or not acknowledged: a
    device gone) for USER_TIMEOUT_MS ends it, as a close that waits for it would not."""
    with suppress(Exception):
        sock = transport.get_extra_info("socket")
        if sock is not None and hasattr(socket, "TCP_USER_TIMEOUT"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, USER_TIMEOUT_MS)


class DawnH11Protocol(H11Protocol or asyncio.Protocol):  # type: ignore[misc]
    """uvicorn's HTTP/1.1 protocol, with the limits above."""

    _dawn_key: str | None = None
    _dawn_timer: asyncio.TimerHandle | None = None
    _dawn_seen: Any = None  # (the request cycle the deadline is not for: the one before)
    _dawn_head: tuple[int, int, bytes] | None = None  # (lines and bytes of the head on its way, and its last 2 bytes)
    _dawn_cycle: Any = None  # (the request cycle _dawn_chunked is of)
    _dawn_chunked = False  # (its body comes in chunks: refused, and what follows its head not read)
    _dawn_held = b""  # (what came while the answer before was being finished: read once it is, as any request)

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(_Conn(transport, transport.get_extra_info("peername")))  # type: ignore[arg-type]
        key = address_key(self.client)
        if not _take(key):
            _refused.add(self.client)
            transport.close()
            return
        self._dawn_key = key
        if key is not None:
            _user_timeout(self.transport)
        self._dawn_arm()

    def connection_lost(self, exc: Exception | None) -> None:
        self._dawn_disarm()
        self._dawn_held = b""
        _let_go(self.transport, self._dawn_key)
        _give_back(self._dawn_key)
        self._dawn_key = None
        super().connection_lost(exc)

    def eof_received(self) -> bool:
        """The client has sent all it will (a FIN): the connection ends through _Conn, the answer being sent first (and
        what is sent of it must still be taken, or it is cut). uvicorn's own returned None, and the transport closed
        itself, past _Conn: no cut, the place held a minute, and the kernel kept the answer (security review, round
        AA: 320 such from one device in 7 s)."""
        cycle = self.cycle
        if cycle is not None and not getattr(cycle, "response_complete", True):
            cycle.keep_alive = False
        else:
            self.transport.close()
        return True

    def data_received(self, data: bytes) -> None:
        """A head is counted as it comes, before h11 makes anything of it: one of thousands of tiny headers that arrived
        whole was parsed into thousands of objects before api/limits.py could refuse it (431), and 450 of them, one
        after another, left dawn-core holding some 100 MiB more (round Z). h11 is given the head alone, then what follows
        it by the same rules. What comes while the answer before is being finished (a browser sends its next request as
        soon as it has the whole body, which comes before the answer's end) is held, a head's worth at most, and read
        once that answer is done, counted as any head; more than that (pipelining, which no browser does) ends the
        connection with that answer. Nor is what follows a head whose body comes in chunks read (refused, 411). A head
        behind another, or a chunked body's trailer, was parsed unchecked (security review, round Z)."""
        if self.transport.is_closing():
            return  # (the connection is ending: what still comes is let go; round AA's flood held 32 till their cut)
        state = getattr(getattr(self, "conn", None), "their_state", None)
        if state is not None and state in (h11.DONE, h11.MIGHT_SWITCH_PROTOCOL):
            if len(self._dawn_held) + len(data) > HEAD_MOST:
                self._dawn_held = b""
                self._dawn_one_only()
            else:
                self._dawn_held += data
            return
        if state is not None and state is h11.SEND_BODY and self._dawn_chunked:
            return
        if state is not None and state is h11.SEND_BODY and getattr(self.conn, "our_state", None) is h11.DONE:
            # (the rest of a body its answer did not wait for, and what may follow it: not read, and the connection
            # ends; h11 would have read a head behind it whole: security review, round AA)
            self._dawn_one_only()
            return
        ok, cut = self._dawn_head_ok(data)
        if not ok:
            body = f"a request's head may hold {HEAD_LINES_MOST - 2} headers and {HEAD_MOST // 1024} KiB at most".encode()
            self.transport.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\ncontent-type: text/plain; charset=utf-8\r\n"
                                 b"content-length: %d\r\nconnection: close\r\n\r\n%s" % (len(body), body))
            self.transport.close()
            return
        if cut is None or cut >= len(data):
            super().data_received(data)
            return
        super().data_received(data[:cut])
        if not self.transport.is_closing() and self.transport.get_protocol() is self:
            self.data_received(data[cut:])

    def _dawn_head_ok(self, data: bytes) -> tuple[bool, int | None]:
        """Whether the head on its way is still within bounds, and where in `data` it ends (None: it does not, or no
        head is on its way)."""
        if self.transport.is_closing() or getattr(getattr(self, "conn", None), "their_state", None) is not h11.IDLE:
            self._dawn_head = None  # (no head on its way: a body, or an answer being sent)
            return True, None
        lines, size, tail = self._dawn_head or (0, 0, b"")
        seen = tail + data
        end = _HEAD_END.search(seen)
        cut = None if end is None else max(0, end.end() - len(tail))
        part = data if cut is None else data[:cut]
        lines, size = lines + part.count(b"\n"), size + len(part)
        if lines > HEAD_LINES_MOST or size > HEAD_MOST:
            return False, None
        self._dawn_head = None if end is not None else (lines, size, seen[-2:])
        return True, cut

    def _dawn_one_only(self) -> None:
        """No more requests on this connection than the one being answered: it ends with its answer."""
        cycle = self.cycle
        if cycle is not None and not getattr(cycle, "response_complete", True):
            cycle.keep_alive = False
        elif not self.transport.is_closing():
            self.transport.close()

    def handle_events(self) -> None:
        super().handle_events()
        cycle = self.cycle
        if cycle is not None and cycle is not self._dawn_cycle:
            self._dawn_cycle = cycle
            self._dawn_chunked = any(k == b"transfer-encoding" for k, _ in (getattr(self, "headers", None) or ()))
        if cycle is not None and cycle is not self._dawn_seen and not getattr(cycle, "more_body", False):
            self._dawn_disarm()  # (this request is all here)
        conn = getattr(self, "conn", None)
        if cycle is not None and conn is not None and conn.their_state is h11.DONE and conn.trailing_data[0]:
            self._dawn_one_only()  # (another request behind a body, pipelined: not read)

    def on_response_complete(self) -> None:
        # (the next request on this connection in time too: armed before uvicorn takes up one already sent, which is
        # then all here, and disarmed; never for one being answered)
        self._dawn_seen = self.cycle
        self._dawn_arm()
        super().on_response_complete()
        if self.transport.is_closing():
            self._dawn_disarm()
            self._dawn_held = b""
        elif self._dawn_held:
            held, self._dawn_held = self._dawn_held, b""
            self.data_received(held)  # (the next request, come before this answer was done: read now, as any)

    def shutdown(self) -> None:
        if isinstance(self.transport, _Conn):
            self.transport.hurry()
        super().shutdown()

    def handle_websocket_upgrade(self, event: Any) -> None:
        key = self._dawn_key
        if key is not None and _ws_open.get(key, 0) >= WS_PER_ADDRESS:
            # (refused, and the place kept for requests: the page tries again in a while)
            _ws_refused.add(self.client)
            body = f"{WS_PER_ADDRESS} WebSockets at once from one address at most: close a page of Dawn's".encode()
            self.transport.write(b"HTTP/1.1 503 Service Unavailable\r\ncontent-type: text/plain; charset=utf-8\r\n"
                                 b"content-length: %d\r\nconnection: close\r\n\r\n%s" % (len(body), body))
            self.transport.close()
            return
        self._dawn_disarm()
        self._dawn_key = None
        if key is not None:
            _ws_open[key] = _ws_open.get(key, 0) + 1
        try:
            super().handle_websocket_upgrade(event)
        except BaseException:
            _give_back(key)
            _ws_give_back(key)
            raise
        protocol = self.transport.get_protocol()
        if isinstance(protocol, DawnWebSocketProtocol):
            protocol._dawn_key = key  # (given back when the WebSocket ends)
        else:
            _give_back(key)
            _ws_give_back(key)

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
    (DawnH11Protocol) when it ends; it writes through the connection's _Conn, cut when what it is sent is not taken."""

    _dawn_key: str | None = None

    def shutdown(self) -> None:
        if isinstance(self.transport, _Conn):
            self.transport.hurry()
        super().shutdown()

    def eof_received(self) -> bool:
        """As DawnH11Protocol's: a FIN ends the WebSocket through _Conn."""
        self.transport.close()
        return True

    def data_received(self, data: bytes) -> None:
        if self.transport.is_closing():
            return  # (the connection is ending: what still comes is let go)
        super().data_received(data)

    def connection_lost(self, exc: Exception | None) -> None:
        _let_go(self.transport, self._dawn_key)
        _give_back(self._dawn_key)
        _ws_give_back(self._dawn_key)
        self._dawn_key = None
        super().connection_lost(exc)
