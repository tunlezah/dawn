"""The most a request may send to dawn-core (security review, round V: one alarm with a label of 20 MiB was one change
to the database; with Dawn's data disk away, its log filled /run)."""

from __future__ import annotations

from pathlib import Path

from httpx import ASGITransport, AsyncClient

from dawn_core.api import limits
from dawn_core.app import create_app
from dawn_core.config import ConfigManager


async def test_a_body_larger_than_a_route_takes_is_refused_before_it_is_read(tmp_config: Path, monkeypatch) -> None:
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    read = []
    real = limits.BodyLimit.__call__

    async def watched(self, scope, receive, send):  # (what the app behind it reads of the body)
        async def counted():
            message = await receive()
            read.append(len(message.get("body", b"")))
            return message
        await real(self, scope, counted, send)

    monkeypatch.setattr(limits.BodyLimit, "__call__", watched)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            alarms = len((await c.get("/api/alarms")).json())
            read.clear()
            r = await c.post("/api/alarms", json={"label": "x" * limits.BODY_MAX, "time": "07:15"})
            assert r.status_code == 413 and r.text == "a request here may send 1024 KiB at most", r.text
            assert r.headers.get("x-content-type-options") == "nosniff"  # (as every answer: the security headers)
            assert read == [] and len((await c.get("/api/alarms")).json()) == alarms
            # one just as large as may be: taken
            label = "x" * (limits.BODY_MAX - len('{"label":"","time":"07:15"}'))
            r = await c.post("/api/alarms", content=f'{{"label":"{label}","time":"07:15"}}', headers={"Content-Type": "application/json"})
            assert r.status_code == 201, r.text
            # a backup may be larger: what is said of one that is not a backup is not about its size
            r = await c.post("/api/system/restore", json={"not": "x" * (2 * limits.BODY_MAX)})
            assert r.status_code == 422, (r.status_code, r.text[:200])
            r = await c.post("/api/system/restore", json={"not": "x" * limits.BODY_MAX_FOR["/api/system/restore"]})
            assert r.status_code == 413
            # a body in chunks, which says no length: refused, unread

            async def chunks():
                yield b'{"label": "Work", "time": "07:15"}'

            read.clear()
            r = await c.post("/api/alarms", content=chunks(), headers={"Content-Type": "application/json"})
            assert r.status_code == 411 and read == [], (r.status_code, read)
            # a request with no body, as ever
            assert (await c.get("/api/health")).status_code == 200
