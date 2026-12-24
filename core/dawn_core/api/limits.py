"""The most a request may send to dawn-core (security review, round V).

One alarm with a label of 20 MiB was one change to the database: with Dawn's data disk away, its write-ahead log took
what was left of /run, which sudo, logind and the installer need too. And a body is held in memory whole as it is
read, and parsed: a JSON body of 1 MiB made dawn-core hold some 37 MiB more, one of 16 MiB some 400 (security review,
round W). No route takes more than a few KiB but the restore of a backup (alarms, presets, stations and settings),
which reads it only once it can be restored. A body must say its length (Content-Length), which the server holds it
to; one sent in chunks, which no page of Dawn's sends, is refused before it is read. A request's head that arrives
in pieces is bounded by uvicorn (16 KiB), and so is a WebSocket message (__main__.serve_options); one that arrives
whole is held to as much here, and to HEADERS_MOST headers, before anything works on it (security review, round Y: a
head of 60 KB, thousands of tiny headers, took some 2 MiB while its request was held).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

KIB = 1024
BODY_MAX = 64 * KIB  # (the whole of the settings, as JSON, is some 6 KiB)
BODY_MAX_FOR = {"/api/system/restore": 2 * 1024 * KIB}  # (a backup: alarms, presets, stations and settings)
BIG_AT_ONCE = 2  # bodies larger than BODY_MAX (a backup) read at once: more are answered 503
HEAD_MAX = 16 * KIB  # (as uvicorn holds a head that comes in pieces to: a browser's are 1 or 2 KiB)
HEADERS_MOST = 100  # (a browser sends some 20)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


def body_max(path: str) -> int:
    return BODY_MAX_FOR.get(path, BODY_MAX)


class BodyLimit:
    """Answers 413 to a request that says its body is larger than body_max(its path), and 411 to one whose body comes
    in chunks, before anything reads it."""

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self.app = app
        self.big = 0  # (bodies larger than BODY_MAX being read or worked on now)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = scope.get("headers") or []
            if len(headers) > HEADERS_MOST or sum(len(k) + len(v) + 4 for k, v in headers) > HEAD_MAX:
                if scope["type"] == "http":
                    await _refuse(send, 431, f"a request's head may hold {HEADERS_MOST} headers and {HEAD_MAX // KIB} KiB at most")
                else:
                    await send({"type": "websocket.close", "code": 1009})  # (refused before it is taken: 403)
                return
        if scope["type"] == "http":
            most = body_max(scope.get("path") or "")
            for name, value in scope.get("headers") or []:
                if name == b"transfer-encoding":
                    await _refuse(send, 411, "a request's body must say its length (Content-Length)")
                    return
                if name == b"content-length":
                    try:
                        length = int(value)
                    except ValueError:
                        length = -1
                    if not 0 <= length <= most:
                        await _refuse(send, 413, f"a request here may send {most // KIB} KiB at most")
                        return
                    if length > BODY_MAX:
                        # a few at once, whoever sends them: 300 uploads of a backup held open, one byte short, made
                        # dawn-core hold 760 MiB (the sceptic, round Y). Small bodies are never held back by this
                        if self.big >= BIG_AT_ONCE:
                            await _refuse(send, 503, "Dawn is reading another backup: try again in a moment")
                            return
                        self.big += 1
                        try:
                            await self.app(scope, receive, send)
                        finally:
                            self.big -= 1
                        return
        await self.app(scope, receive, send)


async def _refuse(send: Send, status: int, text: str) -> None:
    body = text.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})
