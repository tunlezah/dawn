"""The most a request may send to dawn-core (security review, round V).

One alarm with a label of 20 MiB was one change to the database: with Dawn's data disk away, its write-ahead log took
what was left of /run, which sudo, logind and the installer need too. And a body is held in memory whole as it is
read: on a Pi Zero, a large enough one is more than dawn-core has. No route takes more than a few tens of KiB but the
restore of a backup (alarms, presets, stations and settings). A body must say its length (Content-Length), which the
server holds it to; one sent in chunks, which no page of Dawn's sends, is refused before it is read.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

KIB = 1024
BODY_MAX = 1024 * KIB
BODY_MAX_FOR = {"/api/system/restore": 16 * 1024 * KIB}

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

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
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
        await self.app(scope, receive, send)


async def _refuse(send: Send, status: int, text: str) -> None:
    body = text.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})
