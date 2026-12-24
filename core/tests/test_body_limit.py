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
            assert r.status_code == 413 and r.text == "a request here may send 64 KiB at most", r.text
            assert r.headers.get("x-content-type-options") == "nosniff"  # (as every answer: the security headers)
            assert read == [] and len((await c.get("/api/alarms")).json()) == alarms
            # one just as large as may be: taken
            label = "x" * (limits.BODY_MAX - len('{"label":"","time":"07:15"}'))
            r = await c.post("/api/alarms", content=f'{{"label":"{label}","time":"07:15"}}', headers={"Content-Type": "application/json"})
            assert r.status_code == 201, r.text
            # a backup may be larger, 2 MiB just as it may be (what is said of one that is not a backup is not about its
            # size), and not a byte more (the sceptic, round W: the restore's own limit was pinned by no test)
            most = limits.BODY_MAX_FOR["/api/system/restore"]
            assert most == 2 * 1024 * 1024
            body = '{"not":"' + "x" * (most - len('{"not":""}')) + '"}'
            r = await c.post("/api/system/restore", content=body, headers={"Content-Type": "application/json"})
            assert r.status_code == 422 and len(body) == most, (r.status_code, r.text[:200])
            r = await c.post("/api/system/restore", content=body + " ", headers={"Content-Type": "application/json"})
            assert r.status_code == 413, r.status_code
            r = await c.post("/api/system/restore", content=b"[1]", headers={"Content-Type": "application/json"})
            assert r.status_code == 422 and "not a backup" in r.text, r.text
            # a body in chunks, which says no length: refused, unread

            async def chunks():
                yield b'{"label": "Work", "time": "07:15"}'

            read.clear()
            r = await c.post("/api/alarms", content=chunks(), headers={"Content-Type": "application/json"})
            assert r.status_code == 411 and read == [], (r.status_code, read)
            # a request with no body, as ever
            assert (await c.get("/api/health")).status_code == 200


async def test_a_restore_refused_while_the_disk_is_away_is_not_read(tmp_config: Path, monkeypatch) -> None:
    """Security review, round W: FastAPI parsed a restore's body (16 MiB: some 400 MiB held) before the route refused it
    while Dawn's database could not be saved for good. It is read only once it can be restored."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        monkeypatch.setattr(app.state.ctx.db, "mode", "away")
        read = []
        real = limits.BodyLimit.__call__

        async def watched(self, scope, receive, send):
            async def counted():
                message = await receive()
                read.append(len(message.get("body", b"")))
                return message
            await real(self, scope, counted, send)

        monkeypatch.setattr(limits.BodyLimit, "__call__", watched)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            r = await c.post("/api/system/restore", content=b'{"db": {}}', headers={"Content-Type": "application/json"})
            assert r.status_code == 409 and read == [], (r.status_code, read)


def test_uvicorn_holds_a_requests_head_and_a_websocket_message_to_a_few_kib() -> None:
    """Security review, round W: uvicorn's defaults read a header of 64 MiB whole (with a PIN set or not) and parsed a
    WebSocket message of 16 MiB, compressed or not."""
    from dawn_core.__main__ import serve_options

    o = serve_options("0.0.0.0", 8080)
    assert o["http"] == "h11" and o["ws_max_size"] == 64 * 1024 and o["ws_per_message_deflate"] is False and o["limit_concurrency"] == 32, o
    assert (o["host"], o["port"], o["ws_ping_interval"], o["ws_ping_timeout"]) == ("0.0.0.0", 8080, 20, 20)


async def test_one_history_read_at_a_time(tmp_config: Path, monkeypatch) -> None:
    """Security review and the sceptic, round W: several history reads kept in flight held the database read open, and
    while Dawn's data disk was away every change made meanwhile was kept beside the copy. One is read at a time (a page
    asking again within 20 s is given the answer read before)."""
    import asyncio
    import threading
    import time

    from dawn_core.diagnostics.service import DiagnosticsService

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        d = app.state.ctx.registry.get(DiagnosticsService)
        at_once, most, lock = [0], [0], threading.Lock()

        def slow(keys, hours, points):
            with lock:
                at_once[0] += 1
                most[0] = max(most[0], at_once[0])
            time.sleep(0.2)
            with lock:
                at_once[0] -= 1
            return {"points": points}

        monkeypatch.setattr(d.history, "series", slow)
        out = await asyncio.gather(*(d.series(["cpu.temp"], 24, p) for p in (100, 200, 300)), d.series(["cpu.temp"], 24, 100))
        assert most[0] == 1 and [o["points"] for o in out] == [100, 200, 300, 100], (most, out)
