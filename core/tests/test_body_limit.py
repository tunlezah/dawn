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


def test_dawn_cores_server_bounds_a_head_and_a_websocket_message_and_lets_idle_connections_shut_no_one_out(tmp_config: Path) -> None:
    """Security review, round W: uvicorn's defaults read a header of 64 MiB whole (a PIN set or not) and parsed a
    WebSocket message of 16 MiB, compressed or not. The sceptic, round X: a limit on connections let 31 idle ones, held
    by another device, have every request answered 503 (the face's stop button, its page, dawn-update's check); and the
    test of the options alone could not tell. Here dawn-core served as it is (serve_options) on a port of its own."""
    import socket
    import threading
    import time

    import uvicorn
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    from dawn_core.__main__ import serve_options

    o = serve_options("127.0.0.1", 0)
    assert o["http"] == "h11" and o["ws_max_size"] == 64 * 1024 and o["ws_per_message_deflate"] is False and "limit_concurrency" not in o, o
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(ConfigManager(tmp_config, poll_s=10)), **{**o, "port": port}))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    def ask(raw: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
            c.sendall(raw)
            out = b""
            while b"\r\n\r\n" not in out:
                part = c.recv(65536)
                if not part:
                    break
                out += part
            return out

    health = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
    idle: list[socket.socket] = []
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        idle = [socket.create_connection(("127.0.0.1", port), timeout=10) for _ in range(40)]
        time.sleep(0.2)
        assert ask(health).startswith(b"HTTP/1.1 200"), "idle connections shut a request out"
        # a head of 1 MiB: refused, or the connection closed, unread whole
        big = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Big: " + b"a" * (1024 * 1024) + b"\r\n\r\n"
        answer = ask(big)
        assert answer == b"" or answer.startswith(b"HTTP/1.1 4"), answer[:80]
        # a WebSocket message past 64 KiB closes the socket (1009); one under it is read
        with connect(f"ws://127.0.0.1:{port}/ws", additional_headers={"Origin": f"http://127.0.0.1:{port}"}, open_timeout=10) as ws:
            ws.recv(timeout=10)  # (the state, sent first)
            ws.send('{"type": "ping"}')
            assert "pong" in ws.recv(timeout=10)
            ws.send("x" * (65 * 1024))
            try:
                while True:
                    ws.recv(timeout=10)
            except ConnectionClosed as e:
                assert e.rcvd is not None and e.rcvd.code == 1009, e
        assert ask(health).startswith(b"HTTP/1.1 200")
    finally:
        for c in idle:
            c.close()
        server.should_exit = True
        thread.join(15)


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


async def test_what_one_request_makes_dawn_core_do_or_answer_is_bounded(tmp_config: Path, monkeypatch) -> None:
    """Security review, round X: within the limits on a body, one request could still make dawn-core busy or large:
    a backup of 172 KiB with 10,000 alarms (minutes of work after the restore, health unanswered); 64 KiB of a list
    of empty objects (21,841 validation errors, an answer of 2 MiB); a restore nested past what Python reads (500,
    with a long traceback); and Diagnostics' history kept up to 32 answers. Each is bounded now."""
    from dawn_core.alarms.service import MAX_ALARMS
    from dawn_core.diagnostics.service import DiagnosticsService
    from dawn_core.system.backup import MOST

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            backup = (await c.get("/api/system/backup")).json()
            backup["db"]["alarms"] = [{"label": f"a{i}", "time": "06:30"} for i in range(MAX_ALARMS + 1)]
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 422 and f"more alarms than a clock keeps ({MAX_ALARMS} at most)" in r.text, r.text
            assert len((await c.get("/api/alarms")).json()) == 0 and MOST["alarms"] == MAX_ALARMS == 100
            backup["db"]["alarms"] = backup["db"]["alarms"][:MAX_ALARMS]
            assert (await c.post("/api/system/restore", json=backup)).status_code == 200
            r = await c.post("/api/alarms", json={"label": "one more", "time": "07:00"})
            assert r.status_code == 409 and f"Dawn keeps {MAX_ALARMS} alarms at most" in r.text, r.text
            # what was wrong: the first 20 things, by where and what, and how many more; not the input
            r = await c.post("/api/alarms", json={"label": "x", "time": "07:00", "days": [{}] * 3000})
            body = r.json()
            assert r.status_code == 422 and len(body["detail"]) == 20 and body["more"] >= 2980, (r.status_code, str(body)[:200])
            assert all(set(d) <= {"loc", "msg", "type"} for d in body["detail"]) and len(r.content) < 8 * 1024, len(r.content)
            # nested past what Python reads: not JSON Dawn reads (422), not a 500
            r = await c.post("/api/system/restore", content=b"[" * 200_000 + b"]" * 200_000, headers={"Content-Type": "application/json"})
            assert r.status_code == 422 and "not JSON Dawn reads" in r.text, (r.status_code, r.text[:200])
        # Diagnostics' history: a few answers kept, none past the 20 s they are reused for
        d = app.state.ctx.registry.get(DiagnosticsService)
        monkeypatch.setattr(d.history, "series", lambda keys, hours, points: {"points": points})
        for p in range(20, 40):
            await d.series(["dab.snr"], 24, p)
        assert len(d._series_cache) <= 4, len(d._series_cache)
