"""WebSocket: pushes the full UI state on connect and on every change.

Who may open it: a browser applies neither CORS nor the same-origin rule to a WebSocket, so any page anywhere could
open one to the clock and read the state. The browser does say which page is asking (`Origin`): only the pages this
server itself handed out (the origin is the host and port the request is addressed to), and origins listed in
`web.cors_origins`, get in. Programs that are not browsers send no Origin.

Who is the face: the kiosk says `hello role=face`, and the supervisor restarts the kiosk when no face is heard from.
Only a connection from the box itself is taken at its word; a face page open on a phone is `face-remote`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from contextlib import suppress
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .guard import host_name, host_port

log = logging.getLogger("dawn.ws")
router = APIRouter()
SEND_TIMEOUT_S = 2.0
FACE, REMOTE_FACE = "face", "face-remote"
class RefusalLog:
    """Says in the log that a page was turned away from the live connection (the browser tells its page nothing):
    once in ten minutes per origin, and no more than twenty times in ten minutes in all. The Origin header is
    whatever a client that is not a browser cares to send, and each handshake with a new one would be a line in the
    journal."""

    EVERY_S = 600.0

    def __init__(self) -> None:
        self.origins: dict[str, float] = {}  # origin -> when it was last logged
        self.lines: deque[float] = deque(maxlen=20)  # when the last lines were logged, whatever the origin
        self.left_out_at = -1e9  # when it was last said that lines are being left out

    def note(self, origin: str, host: str) -> None:
        now = time.monotonic()
        key = origin[:200]
        if now - self.origins.get(key, -1e9) < self.EVERY_S:
            return
        if len(self.lines) == self.lines.maxlen and now - self.lines[0] < self.EVERY_S:
            if self.left_out_at < self.lines[0]:  # once for each such stretch
                self.left_out_at = now
                log.warning("more pages are being refused the live connection; they are not listed for the next minutes")
            return
        while len(self.origins) >= 50:
            del self.origins[min(self.origins, key=self.origins.__getitem__)]  # the one not heard from for longest
        self.origins[key] = now
        self.lines.append(now)
        log.warning("a page at %r was refused the live connection: it is not a page of this clock as it was asked for (%r). "
                    "If it is yours (a dashboard, or the clock behind a proxy that changes Host), list it in web.cors_origins.", key, host[:200])


refusals = RefusalLog()


def note_refused(origin: str, host: str) -> None:
    refusals.note(origin, host)


def origin_ok(origin: str | None, host: str | None, cors_origins: list[str]) -> bool:
    """May a page from `origin` open the socket? Yes when it is a page this server handed out: the origin's host and
    port are the ones the request itself is addressed to (`host`, its Host header, already checked to be a name of
    this clock), or the origin is listed in `web.cors_origins`; `*` there is ignored, as it is for the API.

    Not "any name of the clock": localhost and 10.42.0.1 are among those, and in a visitor's browser they are the
    visitor's own machine and whatever hotspot it has joined; another port on the clock's name is another program."""
    if not origin:
        return True  # not a browser: there is no page of another site behind it
    o = origin.strip().rstrip("/").lower()
    if o in {c.strip().rstrip("/").lower() for c in cors_origins if c.strip() != "*"}:
        return True
    try:
        u = urlsplit(o)
        name, port = u.hostname, u.port
    except ValueError:
        return False
    # an origin is scheme://host[:port] and nothing else; "null" (a file:// page) has no host
    if u.scheme not in ("http", "https") or not name or not host or "@" in u.netloc or u.path or u.query or u.fragment:
        return False
    default = 443 if u.scheme == "https" else 80
    return name == host_name(host) and (port or default) == (host_port(host) or default)


class WsHub:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        # remote address, connected_at, role ("face" from the kiosk), user agent, and last_seen: time.monotonic() of
        # the last message the page itself sent (monotonic, so a clock step cannot make a live face look absent) (the face pings every 15 s, so a kiosk whose page has frozen can be told
        # from one that is fine: the browser keeps answering protocol pings on a frozen page's behalf)
        self.info: dict[WebSocket, dict] = {}
        self._closing: set[asyncio.Task] = set()  # (closes of clients too slow: kept until done)
        self._sending: dict[WebSocket, asyncio.Task] = {}  # (each client's sender, while it sends)
        self._next: dict[WebSocket, str] = {}  # (the latest state for a client still taking the one before)

    def connections(self) -> list[dict]:
        return [dict(v) for v in self.info.values()]

    def face_frozen(self, max_raf_age_ms: float = 60_000) -> bool:
        """A face whose page still pings but whose last animation frame is older than `max_raf_age_ms`: JavaScript runs
        but the compositor or the GPU is stuck, so the screen is frozen."""
        return any(v.get("role") == "face" and (v.get("raf_age_ms") or 0) > max_raf_age_ms for v in self.info.values())

    def face_seen(self, max_age_s: float = 60.0) -> bool:
        """A face is connected and its page has spoken within `max_age_s`."""
        now = time.monotonic()
        return any(v.get("role") == "face" and now - v.get("last_seen", 0.0) < max_age_s for v in self.info.values())

    def _close(self, ws: WebSocket) -> None:
        """A client too slow to take what is sent is closed, not only forgotten: its socket held every state sent to it
        that it did not read (security review, round Y: 20 such, 619 MiB). The page opens another."""
        async def close() -> None:
            with suppress(Exception):
                await asyncio.wait_for(ws.close(code=1013), timeout=SEND_TIMEOUT_S)
        task = asyncio.get_running_loop().create_task(close())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def send_face(self, payload: dict) -> int:
        """A one-shot message to the face pages only (the encoder moving through alarm management). In order: one
        message is sent to every face before the next is. A face open elsewhere follows along as before; the count
        returned is of the clock's own face(s) reached."""
        faces = [ws for ws, v in self.info.items() if v.get("role") in (FACE, REMOTE_FACE) and ws in self.clients]
        if not faces:
            return 0
        own = {ws for ws in faces if self.info[ws].get("role") == FACE}
        msg = json.dumps(payload, separators=(",", ":"))

        async def send(ws: WebSocket) -> bool:
            try:
                await asyncio.wait_for(ws.send_text(msg), timeout=SEND_TIMEOUT_S)
                return True
            except Exception:  # noqa: BLE001
                return False

        results = await asyncio.gather(*(send(ws) for ws in faces))
        for ws, ok in zip(faces, results, strict=True):
            if not ok:
                self.clients.discard(ws)
                self.info.pop(ws, None)
                self._close(ws)
        return sum(ok for ws, ok in zip(faces, results, strict=True) if ws in own)

    async def broadcast(self, payload: dict) -> None:
        """Send to every client, each on its own and none waited for: one taking its time (a phone on poor Wi-Fi) holds
        back neither the face's copy nor the next state (the sceptic, round AA: the store waited for every send, and a
        phone reading at 1 MB/s cut the face's states from 40 to 13 in 15 s; before round Y the sends went one after
        another). A client still taking the state before is sent the latest after it, those between never; one whose
        send takes longer than SEND_TIMEOUT_S is dropped and closed."""
        if not self.clients:
            return
        msg = json.dumps({"type": "state", "data": payload}, separators=(",", ":"))
        loop = asyncio.get_running_loop()
        for ws in list(self.clients):
            if ws in self._sending:
                self._next[ws] = msg
                continue
            self._sending[ws] = loop.create_task(self._send_to(ws, msg))

    async def _send_to(self, ws: WebSocket, msg: str | None) -> None:
        try:
            while msg is not None:
                await asyncio.wait_for(ws.send_text(msg), timeout=SEND_TIMEOUT_S)
                msg = self._next.pop(ws, None)
        except Exception:  # noqa: BLE001
            self._next.pop(ws, None)
            self.clients.discard(ws)
            self.info.pop(ws, None)
            self._close(ws)
        finally:
            self._sending.pop(ws, None)

    async def settled(self) -> None:
        """Until the sends under way are done (the tests; a stop)."""
        while self._sending:
            await asyncio.gather(*list(self._sending.values()), return_exceptions=True)


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    ctx = ws.app.state.ctx
    hub: WsHub = ws.app.state.ws_hub
    from .auth import COOKIE, check_token, is_local

    local = is_local(ws)  # the kiosk, not a proxy on the box passing someone else on
    hosts = getattr(ws.app.state, "host_check", None)
    if hosts is not None and not ctx.sim:  # the simulator runs under whatever name the developer uses
        if not hosts.ok(ws.headers.get("host")):
            await ws.close(code=4421)  # DNS rebinding: not a name of this clock
            return
        if not origin_ok(ws.headers.get("origin"), ws.headers.get("host"), ctx.config.web.cors_origins):
            note_refused(ws.headers.get("origin", ""), ws.headers.get("host", ""))
            await ws.close(code=4403)  # a page of another site: it would read the state through its visitor's browser
            return
    pin = ctx.config.web.auth.pin
    if pin and not local and not check_token(ctx, ws.cookies.get(COOKIE)):
        await ws.close(code=4401)  # the state carries everything the PIN protects
        return
    await ws.accept()
    hub.clients.add(ws)
    hub.info[ws] = {"remote": ws.client.host if ws.client else None, "connected_at": ctx.store.iso(), "role": None,
                    "agent": ws.headers.get("user-agent", "")[:160], "last_seen": time.monotonic()}
    try:
        await ws.send_text(json.dumps({"type": "state", "data": ctx.store.snapshot()}, separators=(",", ":")))
        while True:
            raw = await ws.receive_text()
            info = hub.info.get(ws)
            if info is not None:
                info["last_seen"] = time.monotonic()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "ping":
                if info is not None and isinstance(msg.get("raf_age_ms"), int | float):
                    info["raf_age_ms"] = float(msg["raf_age_ms"])
                await ws.send_text(json.dumps({"type": "pong", "now": ctx.store.iso()}))
            elif msg.get("type") == "hello":
                role = str(msg.get("role") or "")[:16] or None
                if role == FACE and not (local or ctx.sim):
                    role = REMOTE_FACE  # a face page open on a phone or laptop: not the kiosk the supervisor watches
                hub.info.setdefault(ws, {})["role"] = role
            elif msg.get("type") == "refresh":
                await ws.send_text(json.dumps({"type": "state", "data": ctx.store.snapshot()}, separators=(",", ":")))
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        log.debug("ws closed with error", exc_info=True)
    finally:
        hub.clients.discard(ws)
        hub.info.pop(ws, None)
