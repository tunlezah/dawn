"""The most a request may send to dawn-core (security review, round V: one alarm with a label of 20 MiB was one change
to the database; with Dawn's data disk away, its log filled /run)."""

from __future__ import annotations

import contextlib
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
            # one just as large as may be: taken (a label is 200 characters at most: the rest is room, as JSON has it)
            doc = '{"label":"Work","time":"07:15"}'
            body = doc + " " * (limits.BODY_MAX - len(doc))
            r = await c.post("/api/alarms", content=body, headers={"Content-Type": "application/json"})
            assert r.status_code == 201 and len(body) == limits.BODY_MAX, r.text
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


def read_response(c) -> bytes:
    """One whole answer from a socket: its head, then as much body as its Content-Length says (one recv may hold only the
    head: the sceptic, round Z, found a test that read the rest of an answer as the server's close)."""
    data = b""
    while b"\r\n\r\n" not in data:
        b = c.recv(65536)
        if not b:
            return data
        data += b
    head, _, body = data.partition(b"\r\n\r\n")
    length = next((int(line.split(b":", 1)[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")), 0)
    while len(body) < length:
        b = c.recv(65536)
        if not b:
            break
        body += b
    return head + b"\r\n\r\n" + body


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
    from dawn_core.api.serve import DawnH11Protocol, DawnWebSocketProtocol

    o = serve_options("127.0.0.1", 0)
    assert o["http"] is DawnH11Protocol and o["ws"] is DawnWebSocketProtocol and o["ws_max_size"] == 64 * 1024, o
    assert o["timeout_graceful_shutdown"] == 10, o  # (a stop waits 10 s at most: systemd kills at 45)
    assert o["ws_per_message_deflate"] is False and "limit_concurrency" not in o, o
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(ConfigManager(tmp_config, poll_s=10)), **{**o, "port": port}))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    def ask(raw: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # (a head refused as it comes: cut off mid-send)
                c.sendall(raw)
            out = b""
            while b"\r\n\r\n" not in out:
                try:
                    part = c.recv(65536)
                except ConnectionResetError:
                    break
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
        with connect(f"ws://127.0.0.1:{port}/ws", additional_headers={"Origin": f"http://127.0.0.1:{port}"}, open_timeout=10, proxy=None) as ws:
            ws.recv(timeout=10)  # (the state, sent first)
            ws.send('{"type": "ping"}')
            for _ in range(20):  # (a state may come first: the pong is what is waited for)
                if "pong" in ws.recv(timeout=10):
                    break
            else:
                raise AssertionError("no pong")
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
            # presets: as many as a restore takes, so a backup of a clock is never one its restore refuses (round Y)
            from dawn_core.db.models import PresetRow
            with app.state.ctx.db.session() as s:
                for i in range(MOST["presets"]):
                    s.add(PresetRow(label=f"p{i}", source="chime:gentle_bell", position=i))
                s.commit()
            r = await c.post("/api/presets", json={"label": "one more", "source": "chime:gentle_bell"})
            assert r.status_code == 409 and f"Dawn keeps {MOST['presets']} presets at most" in r.text, r.text
            # what was wrong: the first 20 things, by where and what, and how many more; not the input (a list with no
            # bound of its own: an alarm's days are 7 at most, and said so in one)
            r = await c.post("/api/alarms", json={"label": "x", "time": "07:00", "days": [{}] * 3000})
            assert r.status_code == 422 and len(r.json()["detail"]) == 1 and "at most 7" in r.text, r.text
            r = await c.put("/api/presets/order", json={"ids": [{}] * 3000})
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


async def test_backups_are_read_two_at_a_time_and_small_bodies_never_wait(tmp_config: Path, monkeypatch) -> None:
    """The sceptic, round Y: with no limit on connections, 300 restores held open one byte short made dawn-core hold
    760 MiB. Bodies larger than any other route takes (a backup) are read two at a time; a third is answered 503 at
    once; a small body is never held back by them."""
    import asyncio

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        held = asyncio.Event()
        released = asyncio.Event()

        async def hold(scope, receive, send):  # (an app that, for a backup, reads nothing and waits, as a slow upload keeps a request)
            if int(dict(scope["headers"]).get(b"content-length", b"0")) > limits.BODY_MAX:
                held.set()
                await released.wait()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        mw = limits.BodyLimit(hold)
        big = limits.BODY_MAX + 1

        async def call(length: int) -> int:
            out: list[int] = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(m):
                if m["type"] == "http.response.start":
                    out.append(m["status"])
            scope = {"type": "http", "path": "/api/system/restore", "headers": [(b"content-length", str(length).encode())]}
            await mw(scope, receive, send)
            return out[0]

        first = asyncio.create_task(call(big))
        second = asyncio.create_task(call(big))
        await asyncio.sleep(0.05)
        assert mw.big == 2
        assert await asyncio.wait_for(call(big), 2) == 503  # (a third backup, at once)
        assert await asyncio.wait_for(call(100), 2) == 204  # (a small one, while the two are held: straight through)
        released.set()
        assert await first == 204 and await second == 204 and mw.big == 0


async def test_what_is_wrong_is_named_twenty_times_at_most_everywhere(tmp_config: Path) -> None:
    """The sceptic, round Y: the settings (PATCH /api/config) and the restore named every error: 64 KiB of settings,
    32,000 errors and 3 MiB; a restore with a million wrong values, 61 MB and 1.1 GB. The first 20, and how many more;
    and a restore with a list longer than any backup's is refused before anything in it is looked at."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            r = await c.patch("/api/config", json={"holidays": {"extra_dates": list(range(10_000))}})
            assert r.status_code == 422 and len(r.content) < 16 * 1024, (r.status_code, len(r.content))
            detail = r.json()["detail"]
            assert len(detail) == 21 and detail[-1]["msg"].startswith("and ") and detail[-1]["msg"].endswith(" more"), detail[-1]
            backup = (await c.get("/api/system/backup")).json()
            backup["config"].setdefault("holidays", {})["extra_dates"] = list(range(900))
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 422 and len(r.content) < 8 * 1024 and "more" in r.text, (r.status_code, r.text[:300])
            backup["config"]["holidays"]["extra_dates"] = list(range(1500))
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 422 and "a list of more than 1000 things" in r.text, r.text[:300]
            del backup["config"]["holidays"]["extra_dates"]
            backup["config"]["k" * 70_000] = 1  # (a name is a text too)
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 422 and "a text of more than 65536 characters" in r.text, r.text[:300]
            del backup["config"]["k" * 70_000]
            backup["config"]["k" * 5000] = [1] * 30  # (where an error is: each name in it cut, round Z)
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 422 and len(r.content) < 8 * 1024, (r.status_code, len(r.content))
            del backup["config"]["k" * 5000]
            r = await c.patch("/api/config", json={"general": {"k" * 3000: list(range(30))}, "k" * 3000: [{}] * 30})
            assert r.status_code == 422 and len(r.content) < 16 * 1024, (r.status_code, len(r.content))
            r = await c.post("/api/alarms", json={"k" * 3000: 1, "label": [1] * 30, "time": "07:00"})
            assert len(r.content) < 16 * 1024, len(r.content)
            # twenty errors, each under a name of 2,000 characters the request gave: the names cut (an answer of 40 KB)
            r = await c.post("/api/audio/volume/step", json={f"{i:02d}" + "k" * 2000: "x" for i in range(25)})
            assert r.status_code == 422 and len(r.content) < 8 * 1024 and "..." in r.text, (r.status_code, len(r.content))
            backup["db"]["alarms"] = [{"label": "bad", "time": "07:00", "days": [{}] * 500}]
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 422 and "days: List should have at most 7 items" in r.text and len(r.content) < 8 * 1024, (r.status_code, r.text[:300])
            # what is stored is what was checked: days given as a long string of weekdays are stored as the days they
            # are, and a text longer than any backup's is refused (security review, round Y)
            backup["db"]["alarms"] = [{"label": "ok", "time": "07:00", "repeat": "custom", "days": "1,2,3"}]
            assert (await c.post("/api/system/restore", json=backup)).status_code == 200
            backup["db"]["alarms"] = [{"label": "long", "time": "07:00", "repeat": "custom", "days": ",".join(["1"] * 3000)}]
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 422 and "days: List should have at most 7 items" in r.text, r.text[:300]
            backup["db"]["alarms"] = [{"label": "dup", "time": "07:00", "repeat": "custom", "days": "1,1,1,1,1,1,1,1"}]
            assert (await c.post("/api/system/restore", json=backup)).status_code == 422
            backup["db"]["alarms"] = [{"label": "as checked", "time": "7:5", "repeat": "custom", "days": [3, 1]}]
            assert (await c.post("/api/system/restore", json=backup)).status_code == 200
            [stored] = (await c.get("/api/alarms")).json()
            assert stored["time"] == "07:05" and stored["days"] == [1, 3], stored
            backup["db"]["alarms"] = [{"label": "x" * 250, "time": "07:00"}]  # (as round Y's pages took it: cut, round Z)
            assert (await c.post("/api/system/restore", json=backup)).status_code == 200
            [stored] = (await c.get("/api/alarms")).json()
            assert stored["label"] == "x" * 200 and stored["problem"] is None, stored
            # what the restore says when something else in it is wrong: 2,000 characters at most
            from dawn_core.api import router_system

            async def wordy(*a, **k):
                raise ValueError("wrong " * 5000)
            real = router_system.backup.restore_backup
            router_system.backup.restore_backup = wordy
            try:
                r = await c.post("/api/system/restore", json=backup)
            finally:
                router_system.backup.restore_backup = real
            assert r.status_code == 422 and len(r.json()["detail"]) == 2000, (r.status_code, len(r.text))
            # and an alarm's label, a preset's and its source as long as a clock shows (a label cut to fit: round AA)
            r = await c.post("/api/alarms", json={"label": "x" * 201, "time": "07:00"})
            assert r.status_code == 201 and r.json()["label"] == "x" * 200, r.text[:200]
            assert (await c.post("/api/presets", json={"label": "p", "source": "x" * 2049})).status_code == 422


def test_dawn_cores_keepalives_need_no_new_file_and_it_has_files_to_spare(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round Y: with connections holding all of systemd's 1024 files, each keepalive opened a socket of its
    own, found no file, and systemd's watchdog killed dawn-core every minute. The socket is opened once; the unit gives
    dawn-core more files."""
    import socket

    from dawn_core.system import sysinfo

    path = tmp_path / "notify"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    srv.bind(str(path))
    srv.settimeout(2)
    monkeypatch.setenv("NOTIFY_SOCKET", str(path))
    monkeypatch.setattr(sysinfo, "_notify", None)
    opened = []
    real = socket.socket
    monkeypatch.setattr(sysinfo.socket, "socket", lambda *a, **k: (opened.append(1), real(*a, **k))[1])
    try:
        for _ in range(3):
            sysinfo.sd_notify("WATCHDOG=1")
        assert [srv.recv(64) for _ in range(3)] == [b"WATCHDOG=1"] * 3 and len(opened) == 1, opened
        # one that fails (systemd restarted, its socket made anew) is let go, and the next keepalive opens it again
        sysinfo._notify.close()
        sysinfo.sd_notify("WATCHDOG=1")
        assert sysinfo._notify is None
        sysinfo.sd_notify("WATCHDOG=1")
        assert srv.recv(64) == b"WATCHDOG=1" and len(opened) == 2, opened
    finally:
        srv.close()
        if sysinfo._notify is not None:
            sysinfo._notify.close()
            monkeypatch.setattr(sysinfo, "_notify", None)
    unit = (Path(__file__).resolve().parents[2] / "deploy" / "systemd" / "dawn-core.service").read_text()
    assert "\nLimitNOFILE=16384\n" in unit


async def test_the_history_cache_lets_an_answer_go_once_it_is_20_s_old(tmp_config: Path, monkeypatch) -> None:
    """The sceptic, round Y: an answer was let go only when another came, so up to 4 stayed however long nobody asked."""
    from dawn_core.diagnostics import service as diag_service
    from dawn_core.diagnostics.service import DiagnosticsService

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        d = app.state.ctx.registry.get(DiagnosticsService)
        monkeypatch.setattr(d.history, "series", lambda keys, hours, points: {"points": points})
        clock = [1000.0]
        monkeypatch.setattr(diag_service.time, "monotonic", lambda: clock[0])
        for p in (20, 21, 22):
            await d.series(["dab.snr"], 24, p)
        assert len(d._series_cache) == 3
        clock[0] += 25
        await d.series(["dab.snr"], 24, 20)  # (asked again, past 20 s: read again, the others let go)
        assert list(d._series_cache) == [(("dab.snr",), 24, 20)], list(d._series_cache)


def test_this_uvicorn_has_what_the_limits_on_connections_build_on_and_another_is_served_all_the_same(monkeypatch, caplog) -> None:
    """Round Z: the limits subclass uvicorn's own protocol, and pip installs the newest uvicorn. On this one they are
    used; on one laid out otherwise dawn-core is served as uvicorn serves, and the journal says why."""
    import logging

    from dawn_core.__main__ import serve_options
    from dawn_core.api import serve

    assert serve.usable() is None, serve.usable()
    with monkeypatch.context() as m:  # (one with none of it: said what)
        m.setattr(serve, "H11Protocol", type("Another", (), {"__init__": lambda self: None, "connection_made": lambda self, t: None}))
        assert "handle_events" in (serve.usable() or "") and "self.cycle" in (serve.usable() or ""), serve.usable()
    with monkeypatch.context() as m:  # (one with no __init__ of its own: said, not raised; the sceptic, round Z)
        m.setattr(serve, "H11Protocol", type("Bare", (), {}))
        assert "connection_made" in (serve.usable() or ""), serve.usable()
    with monkeypatch.context() as m:  # (and whatever looking at it raises)
        m.setattr(serve, "_lacks", lambda: 1 / 0)
        assert "could not be looked at" in (serve.usable() or "")
    monkeypatch.setattr(serve, "usable", lambda: "its h11 protocol has no handle_events")
    caplog.set_level(logging.WARNING, logger="dawn.serve")
    o = serve_options("127.0.0.1", 0)
    assert o["http"] == "h11" and o["ws"] == "auto", o
    assert any("served without its limits on connections" in r.getMessage() and "handle_events" in r.getMessage() for r in caplog.records)


def test_some_connections_from_each_address_and_all_others_together(monkeypatch) -> None:
    """Round Z: PER_ADDRESS from one address, OTHERS from all but this machine together; this machine's never counted."""
    from dawn_core.api import serve

    monkeypatch.setattr(serve, "_open", {})
    monkeypatch.setattr(serve, "PER_ADDRESS", 2)
    monkeypatch.setattr(serve, "OTHERS", 3)
    assert [serve._take("a"), serve._take("a"), serve._take("a")] == [True, True, False]
    assert [serve._take("b"), serve._take("c")] == [True, False]  # (3 from all others: a, a, b)
    assert all(serve._take(None) for _ in range(10))
    serve._give_back("a")
    assert serve._take("c") and serve._open == {"a": 1, "b": 1, "c": 1}
    for k in ("a", "b", "c", "c", None):
        serve._give_back(k)
    assert serve._open == {}


def test_what_a_connection_is_counted_under() -> None:
    """Security review, round Y: some connections at once from each address; this machine's never counted (the face,
    dawn-update). An IPv6 address counts as itself (the sceptic, round Z: a home's /64 is every device's in it)."""
    from dawn_core.api.serve import address_key

    assert [address_key(c) for c in (("127.0.0.1", 5), ("::1", 5), ("::ffff:127.0.0.1", 5))] == [None, None, None]
    assert address_key(("192.168.1.5", 5)) == "192.168.1.5" and address_key(("::ffff:192.168.1.5", 5)) == "192.168.1.5"
    assert address_key(("2001:db8::1", 5)) == "2001:db8::1" != address_key(("2001:db8::ffff", 5))
    assert address_key(None) == address_key(("not an address", 5)) == "unknown"


def test_dawn_cores_server_takes_some_connections_from_each_address_and_a_request_in_time(tmp_config: Path, monkeypatch, caplog) -> None:
    """Security review and the sceptic, round Y: with no limit on connections, about a thousand held by another device
    took all of dawn-core's files (the face's stop button, the health check and the watchdog's keepalives failed), and
    held uploads its memory. Some at once from each address, a request (or none) in time, and this machine's never
    refused: here PER_ADDRESS 4 and REQUEST_S 1 s, from this machine's address on the network and from loopback."""
    import logging
    import socket
    import threading
    import time

    import pytest as _pytest
    import uvicorn

    from dawn_core.__main__ import serve_options
    from dawn_core.api import serve

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
        try:
            u.connect(("192.0.2.1", 9))  # (no packet is sent: the address this machine would use)
            here = u.getsockname()[0]
        except OSError:
            here = ""
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    monkeypatch.setattr(serve, "PER_ADDRESS", 4)
    monkeypatch.setattr(serve, "REQUEST_S", 1.0)
    monkeypatch.setattr(serve, "_refused", serve._Tally("refused"))
    caplog.set_level(logging.WARNING, logger="dawn.serve")
    with socket.socket() as probe:
        probe.bind(("0.0.0.0", 0))
        port = probe.getsockname()[1]
    app = create_app(ConfigManager(tmp_config, poll_s=10))

    async def slow() -> dict:  # (a request all here whose answer takes longer than REQUEST_S: answered)
        import asyncio

        await asyncio.sleep(1.6)
        return {"ok": True}
    app.add_api_route("/api/slow-for-the-test", slow)
    app.router.routes.insert(0, app.router.routes.pop())  # (before the pages' catch-all)
    seen: list[str] = []  # (requests that reached the app at all)

    async def counted(scope, receive, send):
        if scope["type"] == "http":
            seen.append(scope.get("path"))
        await app(scope, receive, send)
    server = uvicorn.Server(uvicorn.Config(counted, **serve_options("0.0.0.0", port)))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    def closed(c: socket.socket, within: float) -> bool:
        c.settimeout(within)
        try:
            return c.recv(1) == b""
        except (TimeoutError, OSError) as e:
            return not isinstance(e, TimeoutError)

    def health(host: str) -> bytes:
        with socket.create_connection((host, port), timeout=10) as c:
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            return c.recv(64)

    held: list[socket.socket] = []
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        held = [socket.create_connection((here, port), timeout=10) for _ in range(4)]
        time.sleep(0.1)
        fifth = socket.create_connection((here, port), timeout=10)
        assert closed(fifth, 0.5), "a fifth from one address was let in"
        fifth.close()
        # (and what is refused is said once in so long, not once for each: 147,000 lines in 75 s, round Z)
        for _ in range(30):
            socket.create_connection((here, port), timeout=10).close()
        time.sleep(0.3)
        said = [r for r in caplog.records if r.name == "dawn.serve" and "refused" in r.getMessage()]
        assert len(said) == 1 and said[0].getMessage().startswith("1 connection(s) refused"), [r.getMessage() for r in said]
        assert health("127.0.0.1").startswith(b"HTTP/1.1 200")  # (this machine: never counted)
        # what sends nothing, or a head that trickles, is closed once REQUEST_S has gone by
        held[0].sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n")
        assert all(closed(c, 3) for c in held), "a connection with no whole request was kept"
        # and with them gone, that address is let in again
        assert health(here).startswith(b"HTTP/1.1 200")
        with socket.create_connection((here, port), timeout=10) as c:
            c.sendall(b"GET /api/slow-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            assert c.recv(64).startswith(b"HTTP/1.1 200")
        # after an answer, the next request on the connection must come in time too (a head trickled after it: closed)
        with socket.create_connection((here, port), timeout=10) as c:
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            assert read_response(c).startswith(b"HTTP/1.1 200")
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n")
            t = time.monotonic()
            assert closed(c, 4) and time.monotonic() - t < 3, "a trickled head after an answer was kept"
        # a WebSocket from it keeps its place while open, and gives it back when it ends
        from websockets.sync.client import connect

        for _ in range(6):
            with connect(f"ws://{here}:{port}/ws", additional_headers={"Origin": f"http://{here}:{port}"}, open_timeout=10, proxy=None) as ws:
                ws.recv(timeout=10)
                assert serve._open.get(here) == 1, serve._open
        for _ in range(50):
            if not serve._open.get(here):
                break
            time.sleep(0.05)
        assert not serve._open.get(here), serve._open
        # a head of more headers than a request may have is refused as it comes, before it is parsed (round Z), and so
        # is one larger than 16 KiB that arrives whole; one just within is answered
        before = len(seen)
        with socket.create_connection((here, port), timeout=10) as c:
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n" + b"".join(b"x%d: 1\r\n" % i for i in range(serve.HEAD_LINES_MOST - 2)) + b"\r\n")
            assert c.recv(4096).startswith(b"HTTP/1.1 431"), "a head of 101 lines of headers was taken"
        with socket.create_connection((here, port), timeout=10) as c:
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nx-big: " + b"y" * serve.HEAD_MOST + b"\r\n\r\n")
            assert c.recv(4096).startswith(b"HTTP/1.1 431")
        assert len(seen) == before, seen[before:]  # (neither became a request: refused before h11 parsed them)
        with socket.create_connection((here, port), timeout=10) as c:  # (99 headers and Host, in pieces: taken)
            head = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n" + b"".join(b"x%d: 1\r\n" % i for i in range(98)) + b"\r\n"
            for i in range(0, len(head), 7):
                c.sendall(head[i:i + 7])
            assert c.recv(64).startswith(b"HTTP/1.1 200")
        with socket.create_connection((here, port), timeout=10) as c:  # (a head's end split between two reads is found:
            # the next head on the connection is counted from nothing)
            head = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n" + b"".join(b"x%d: 1\r\n" % i for i in range(98)) + b"\r\n"
            c.sendall(head[:-2])
            time.sleep(0.2)
            c.sendall(head[-2:])
            assert read_response(c).startswith(b"HTTP/1.1 200")
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            assert c.recv(64).startswith(b"HTTP/1.1 200")
        with socket.create_connection((here, port), timeout=10) as c:  # (and a body that comes after its head is no head:
            # the sign-in's answer waits for it)
            body = b'{\n' + b'"a": 1,\n' * 199 + b'"pin": ""\n}'  # (201 lines, none blank: as a head, one too long)
            c.sendall(b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Dawn-Client: 1\r\nConnection: close\r\n"
                      b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body))
            time.sleep(0.2)
            c.sendall(body)
            assert c.recv(64).startswith(b"HTTP/1.1 200")
    finally:
        for c in held:
            c.close()
        server.should_exit = True
        thread.join(15)



async def test_a_websocket_client_too_slow_to_take_the_state_is_closed(monkeypatch) -> None:
    """Security review, round Y: a client whose send timed out was forgotten but left open, and its socket held every
    state sent to it (20 such: 619 MiB). It is closed (1013), and the others are sent to as before."""
    import asyncio

    from dawn_core.api import ws as ws_mod

    monkeypatch.setattr(ws_mod, "SEND_TIMEOUT_S", 0.2)
    closed: list[int] = []

    class Stuck:
        async def send_text(self, msg: str) -> None:
            await asyncio.sleep(10)

        async def close(self, code: int = 1000) -> None:
            closed.append(code)

    class Fine:
        sent: list[str] = []

        async def send_text(self, msg: str) -> None:
            self.sent.append(msg)

        async def close(self, code: int = 1000) -> None:
            closed.append(-1)

    hub = ws_mod.WsHub()
    stuck, fine = Stuck(), Fine()
    hub.clients.update({stuck, fine})  # type: ignore[arg-type]
    hub.info[stuck] = {"role": "phone"}  # type: ignore[index]
    hub.info[fine] = {"role": "face"}  # type: ignore[index]
    await hub.broadcast({"x": 1})
    await hub.settled()
    await asyncio.sleep(0.1)
    assert closed == [1013] and stuck not in hub.clients and fine in hub.clients and len(fine.sent) == 1, (closed, hub.clients)


async def test_a_head_that_arrives_whole_is_held_to_what_one_in_pieces_is(tmp_config: Path) -> None:
    """Security review, round Y: uvicorn bounds a head that arrives in pieces (16 KiB) but not one that arrives whole: a
    head of 60 KB, thousands of tiny headers, took some 2 MiB while its request (the PIN's sign-in) was held. More than
    HEADERS_MOST headers or HEAD_MAX of them: 431 at once, as a WebSocket is refused before it is taken."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            assert (await c.get("/api/health", headers={f"x-{i}": "1" for i in range(limits.HEADERS_MOST - 10)})).status_code == 200
            r = await c.post("/api/auth/login", json={"pin": "1"}, headers={f"x-{i}": "1" for i in range(limits.HEADERS_MOST + 1)})
            assert r.status_code == 431 and "100 headers" in r.text, (r.status_code, r.text)
            r = await c.get("/api/health", headers={"x-big": "y" * limits.HEAD_MAX})
            assert r.status_code == 431, r.status_code

    sent: list[dict] = []

    async def app_ws(scope, receive, send):  # (never reached)
        raise AssertionError("a WebSocket with too large a head was taken")

    async def send(m):
        sent.append(m)
    scope = {"type": "websocket", "path": "/ws", "headers": [(b"x-%d" % i, b"1") for i in range(limits.HEADERS_MOST + 1)]}
    await limits.BodyLimit(app_ws)(scope, None, send)  # type: ignore[arg-type]
    assert sent == [{"type": "websocket.close", "code": 1009}], sent


def _here() -> str:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
        try:
            u.connect(("192.0.2.1", 9))  # (no packet is sent: the address this machine would use)
            return u.getsockname()[0]
        except OSError:
            return ""


class _Live:
    """dawn-core served as it is (serve_options) on a port of its own, from a thread, with a route of the test's."""

    def __init__(self, tmp_config: Path, routes: dict | None = None, asgi: dict | None = None) -> None:
        import socket
        import threading

        import uvicorn

        from dawn_core.__main__ import serve_options

        app = create_app(ConfigManager(tmp_config, poll_s=10))
        for path, fn in (routes or {}).items():
            app.add_api_route(path, fn)
            app.router.routes.insert(0, app.router.routes.pop())  # (before the pages' catch-all)
        if asgi:
            from starlette.routing import Route

            for path, fn in asgi.items():
                app.router.routes.insert(0, Route(path, fn))
        self.seen: list[str] = []

        async def counted(scope, receive, send):
            if scope["type"] == "http":
                self.seen.append(scope.get("path"))
            await app(scope, receive, send)
        with socket.socket() as probe:
            probe.bind(("0.0.0.0", 0))
            self.port = probe.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(counted, **serve_options("0.0.0.0", self.port)))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _Live:
        import time

        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return self
            time.sleep(0.05)
        raise AssertionError("dawn-core did not start")

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(40)
        assert not self.thread.is_alive(), "dawn-core did not stop"


def test_a_request_sent_before_the_one_before_is_answered_is_counted_as_any(tmp_config: Path) -> None:
    """Security review, round Z: a head behind another on one connection (pipelined), or a chunked body's trailer, was
    parsed by h11 unchecked: thousands of headers at 18 ms of the event loop each. What comes while an answer is being
    finished is held (a head's worth) and read after it, counted as any head; more ends the connection with the answer;
    what follows a chunked head is not read (411)."""
    import socket

    import pytest as _pytest

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    big = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n" + b"".join(b"x%d: 1\r\n" % i for i in range(3969)) + b"\r\n"

    def answers(c: socket.socket) -> bytes:
        c.settimeout(5)
        data = b""
        while True:
            try:
                b = c.recv(65536)
            except (TimeoutError, ConnectionResetError):
                break
            if not b:
                break
            data += b
        return data

    with _Live(tmp_config) as live:
        with socket.create_connection((here, live.port), timeout=10) as c:
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n" + big)
            got = answers(c)
        assert got.count(b"HTTP/1.1 200") == 1 and got.count(b"HTTP/1.1 ") == 1 and live.seen.count("/api/health") == 1, got[:200]
        with socket.create_connection((here, live.port), timeout=10) as c:  # (two small ones: both answered, in turn)
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\nGET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            got = answers(c)
        assert got.count(b"HTTP/1.1 200") == 2, got[:300]
        before = len(live.seen)
        with socket.create_connection((here, live.port), timeout=10) as c:  # (a small one, then a big one: the big one refused as it comes)
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\nGET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                      + b"".join(b"x%d: 1\r\n" % i for i in range(150)) + b"\r\n")
            got = answers(c)
        assert got.count(b"HTTP/1.1 200") == 1 and b"HTTP/1.1 431" in got, got[:300]
        assert len(live.seen) == before + 1, live.seen[before:]  # (the big one never became a request)
        with socket.create_connection((here, live.port), timeout=10) as c:  # (behind a body, the same)
            c.sendall(b"POST /api/auth/logout HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Dawn-Client: 1\r\nContent-Length: 2\r\n\r\n{}" + big)
            got = answers(c)
        assert got.count(b"HTTP/1.1 ") == 1, got[:200]
        # a chunked body's trailer, in the same read as its head, is not parsed: 411 (h11 would have said 400 to this one)
        with socket.create_connection((here, live.port), timeout=10) as c:
            c.sendall(b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Dawn-Client: 1\r\nTransfer-Encoding: chunked\r\n\r\n"
                      b"0\r\nthis is no header line\r\n\r\n")
            got = answers(c)
        assert got.startswith(b"HTTP/1.1 411"), got[:200]
        # and a keep-alive request after an answer is read as before
        with socket.create_connection((here, live.port), timeout=10) as c:
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            assert read_response(c).startswith(b"HTTP/1.1 200")
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            assert answers(c).startswith(b"HTTP/1.1 200")


def test_a_device_that_takes_nothing_of_what_it_is_sent_is_cut(tmp_config: Path, monkeypatch, caplog) -> None:
    """Security review, round Z: a client that read nothing kept its connection, its place and what was sent to it
    (16 WebSockets: +336 MiB) for as long as it liked: a close waits for what was sent to go. What piles up must be
    taken within WRITE_STALL_S (here 1 s), or the connection is cut; a device's connections also have TCP_USER_TIMEOUT."""
    import logging
    import socket
    import time

    import pytest as _pytest

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    monkeypatch.setattr(serve, "WRITE_STALL_S", 1.0)
    monkeypatch.setattr(serve, "_stalled", serve._Tally("cut"))
    caplog.set_level(logging.WARNING, logger="dawn.serve")
    timed: list[int] = []
    real_timeout = serve._user_timeout
    monkeypatch.setattr(serve, "_user_timeout", lambda t: (timed.append(1), real_timeout(t))[1])

    async def big() -> dict:
        return {"x": "y" * (4 * 1024 * 1024)}

    async def middling() -> dict:  # (one the socket's buffers hold whole: the transport never pauses)
        return {"x": "y" * (200 * 1024)}

    class Trickle:  # (what is pending grows a little, again and again, as WebSocket pings make it: no progress)
        async def __call__(self, scope, receive, send):
            import asyncio

            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"y" * (200 * 1024), "more_body": True})
            for _ in range(100):
                await asyncio.sleep(0.1)
                await send({"type": "http.response.body", "body": b"z" * 10, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
    with _Live(tmp_config, {"/api/big-for-the-test": big, "/api/middling-for-the-test": middling},
               asgi={"/api/trickle-for-the-test": Trickle()}) as live:
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        try:
            c.sendall(b"GET /api/big-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            time.sleep(0.5)
            assert serve._open.get(here) == 1
            for _ in range(80):  # (nothing read: cut within the second and some)
                if not serve._open.get(here):
                    break
                time.sleep(0.05)
            assert not serve._open.get(here), serve._open
            assert any("cut" in r.getMessage() for r in caplog.records if r.name == "dawn.serve")
            c.settimeout(3)  # (cut with a reset, not a close: what the kernel held for it let go)
            with _pytest.raises(ConnectionResetError):
                while c.recv(65536):
                    pass
            assert timed == [1], timed  # (the connection from another device had its TCP_USER_TIMEOUT)
            with socket.create_connection(("127.0.0.1", live.port), timeout=10) as local:  # (this machine's: none)
                local.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                assert read_response(local).startswith(b"HTTP/1.1 200")
            assert timed == [1], timed
        finally:
            c.close()
        # an answer the socket's buffers hold whole, never read: cut too
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        try:
            c.sendall(b"GET /api/middling-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            time.sleep(0.3)
            assert serve._open.get(here) == 1
            for _ in range(80):
                if not serve._open.get(here):
                    break
                time.sleep(0.05)
            assert not serve._open.get(here), serve._open
        finally:
            c.close()
        # and one sent a little more, again and again, that takes none of it: cut as well
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        try:
            c.sendall(b"GET /api/trickle-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            time.sleep(0.3)
            assert serve._open.get(here) == 1
            for _ in range(80):
                if not serve._open.get(here):
                    break
                time.sleep(0.05)
            assert not serve._open.get(here), serve._open
        finally:
            c.close()
        # and one asked to be closed after it (Connection: close): the close waits for it to be taken, the place kept
        # meanwhile (else the kernel kept it, and the device could open another), and the connection is cut after
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        try:
            c.sendall(b"GET /api/middling-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            time.sleep(0.5)
            assert serve._open.get(here) == 1, serve._open  # (closed by uvicorn, not yet by the kernel: still counted)
            for _ in range(80):
                if not serve._open.get(here):
                    break
                time.sleep(0.05)
            assert not serve._open.get(here), serve._open
        finally:
            c.close()
        # one that reads, if slowly (4 MiB in some 6 s: what is sent piles up the whole time), is not cut
        with socket.create_connection((here, live.port), timeout=10) as c:
            c.sendall(b"GET /api/big-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            got = 0
            while True:
                b = c.recv(64 * 1024)
                if not b:
                    break
                got += len(b)
                time.sleep(0.1)
            assert got > 4 * 1024 * 1024, got


def test_another_devices_connections_have_a_user_timeout() -> None:
    import socket

    from dawn_core.api import serve

    with socket.socket() as s:
        class T:
            def get_extra_info(self, name):
                return s if name == "socket" else None
        serve._user_timeout(T())
        assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == serve.USER_TIMEOUT_MS


def test_what_uvicorn_refuses_is_said_once_a_minute_and_the_last_of_it_too(tmp_config: Path, monkeypatch, caplog) -> None:
    """Security review, round Z: uvicorn's own warning for each request it could not read was 55,121 lines in 10 s
    from one device. Said once a minute, with how many; and what comes after the line is said when the minute is up."""
    import logging
    import socket
    import time

    import pytest as _pytest

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    monkeypatch.setattr(serve, "SAY_EVERY_S", 1.0)
    monkeypatch.setattr(serve, "_bad", serve._Tally("refused by the web server", of="request(s)"))
    caplog.set_level(logging.WARNING)
    with _Live(tmp_config) as live:
        for _ in range(20):
            with socket.create_connection((here, live.port), timeout=10) as c:
                c.sendall(b"NOT HTTP AT ALL\r\n\r\n")
                c.settimeout(5)
                with contextlib.suppress(OSError):
                    c.recv(1024)
        time.sleep(1.5)  # (the minute, here a second, is up: the rest is said)
    said = [r.getMessage() for r in caplog.records if "refused by the web server" in r.getMessage()]
    raw = [r for r in caplog.records if r.getMessage() == "Invalid HTTP request received."]
    assert not raw and len(said) == 2 and said[0].startswith("1 request(s)") and said[1].startswith("19 request(s)"), (said, len(raw))


def test_an_upgrade_dawn_does_not_do_is_answered_and_said_as_such(tmp_config: Path, caplog) -> None:
    """The sceptic, round AA: curl --http2 (an h2c upgrade) is answered over HTTP/1.1, but the journal said it was
    refused. Said apart, once a minute, and never one line of uvicorn's for each."""
    import logging
    import socket

    import pytest as _pytest

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    caplog.set_level(logging.WARNING)
    with _Live(tmp_config) as live:
        for _ in range(3):
            with socket.create_connection((here, live.port), timeout=10) as c:
                c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: Upgrade, HTTP2-Settings\r\nUpgrade: h2c\r\n"
                          b"HTTP2-Settings: AAMAAABkAAQCAAAAAAIAAAAA\r\n\r\n")
                assert read_response(c).startswith(b"HTTP/1.1 200")
    msgs = [r.getMessage() for r in caplog.records]
    assert any("asked for an upgrade Dawn does not do" in m for m in msgs), msgs[-5:]
    assert not any("refused by the web server" in m for m in msgs) and "Unsupported upgrade request." not in msgs


def test_the_limits_are_the_ones_said() -> None:
    """The numbers the CHANGELOG and serve.py say, pinned (the tests set their own, shorter, to run in seconds: the
    sceptic, round AA, tripled the stall limit and no test noticed)."""
    from dawn_core.api import serve

    assert (serve.PER_ADDRESS, serve.WS_PER_ADDRESS, serve.OTHERS) == (32, 24, 512)
    assert (serve.REQUEST_S, serve.WRITE_STALL_S, serve.USER_TIMEOUT_MS) == (30.0, 30.0, 60_000)
    assert (serve.HEAD_LINES_MOST, serve.HEAD_MOST, serve.SAY_EVERY_S) == (102, 16 * 1024, 60.0)
    assert (limits.HEADERS_MOST, limits.HEAD_MAX, limits.BIG_AT_ONCE, limits.BODY_MAX) == (100, 16 * 1024, 2, 64 * 1024)


def test_dawn_core_stops_at_once_whatever_its_websockets_have_not_taken(tmp_config: Path) -> None:
    """The sceptic, round AA: with 20 WebSockets from another device reading nothing, dawn-core stopped in 0.2 s, but in
    26.5 s without the WebSocket's hurry, and no test noticed (the one there covered an HTTP answer)."""
    import base64
    import os
    import socket
    import time

    import pytest as _pytest

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    assert serve.WRITE_STALL_S >= 30
    socks = []
    live = _Live(tmp_config)
    with live:
        for _ in range(3):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.connect((here, live.port))
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall(f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
            socks.append(s)
        for _ in range(60):  # (the states pile up, none read)
            if serve._ws_open.get(here) == 3:
                break
            time.sleep(0.05)
        assert serve._ws_open.get(here) == 3, serve._ws_open
        time.sleep(4)  # (the store sends a state some 3 times a second: none of it taken)
        t = time.monotonic()
    try:
        assert time.monotonic() - t < 10, time.monotonic() - t
    finally:
        for s in socks:
            s.close()


def test_a_link_local_device_counts_as_itself() -> None:
    from dawn_core.api.serve import address_key

    assert address_key(("fe80::1", 5)) == "fe80::1" and address_key(("fe80::2", 5)) == "fe80::2"


def test_a_devices_websockets_leave_its_requests_room(tmp_config: Path, monkeypatch) -> None:
    """The sceptic, round Z: a browser with 16 tabs of Dawn's held 16 WebSockets, every place its address had, and the
    stop button failed in every tab while each still looked connected. WebSockets may take WS_PER_ADDRESS of the
    places (here 2 of 4): one more is refused (503), and requests are still answered."""
    import socket

    import pytest as _pytest
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    monkeypatch.setattr(serve, "PER_ADDRESS", 4)
    monkeypatch.setattr(serve, "WS_PER_ADDRESS", 2)
    with _Live(tmp_config) as live:
        url = f"ws://{here}:{live.port}/ws"
        kw = {"additional_headers": {"Origin": f"http://{here}:{live.port}"}, "open_timeout": 10, "proxy": None}
        with connect(url, **kw) as a, connect(url, **kw) as b:
            a.recv(timeout=10)
            b.recv(timeout=10)
            assert serve._ws_open.get(here) == 2
            with _pytest.raises(InvalidStatus) as refused:
                connect(url, **kw)
            assert refused.value.response.status_code == 503
            for _ in range(3):  # (and the stop button is answered, over and over)
                with socket.create_connection((here, live.port), timeout=10) as c:
                    c.sendall(b"POST /api/alarms/stop HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Dawn-Client: 1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    assert read_response(c).startswith(b"HTTP/1.1 200")
        import time

        for _ in range(50):
            if not serve._ws_open.get(here) and not serve._open.get(here):
                break
            time.sleep(0.05)
        assert not serve._ws_open.get(here) and not serve._open.get(here), (serve._ws_open, serve._open)


def test_a_browsers_next_request_sent_as_soon_as_it_has_the_body_is_answered(tmp_config: Path) -> None:
    """Round Z (found in its own tests): an answer's body is all there before the answer ends (Dawn's middleware sends
    an empty last part after it), and a browser sends its next request on the connection as soon as it has the body.
    Taken for pipelining, the connection was ended and that request (a stop, say) left unanswered. It is held and
    answered after the answer before."""
    import asyncio
    import socket

    import pytest as _pytest

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")

    class Slow:  # (the whole body, then, half a second later, the answer's end)
        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
            await send({"type": "http.response.body", "body": b"ok", "more_body": True})
            await asyncio.sleep(0.5)
            await send({"type": "http.response.body", "body": b"", "more_body": False})
    with _Live(tmp_config, asgi={"/api/slow-end-for-the-test": Slow()}) as live:
        with socket.create_connection((here, live.port), timeout=10) as c:
            c.sendall(b"GET /api/slow-end-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            first = read_response(c)
            assert first.startswith(b"HTTP/1.1 200") and first.endswith(b"ok"), first
            c.sendall(b"POST /api/alarms/stop HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Dawn-Client: 1\r\nContent-Length: 0\r\n\r\n")
            assert read_response(c).startswith(b"HTTP/1.1 200")


def test_dawn_core_stops_at_once_whatever_a_device_has_not_taken(tmp_config: Path) -> None:
    """A close waits for what was sent to be taken (WRITE_STALL_S, 30 s, at most); dawn-core stopping (an update, a
    restart) waits for none of it: what is pending is cut."""
    import socket
    import time

    import pytest as _pytest

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    assert serve.WRITE_STALL_S >= 30

    async def middling() -> dict:
        return {"x": "y" * (200 * 1024)}
    live = _Live(tmp_config, {"/api/middling-for-the-test": middling})
    with live:
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        c.sendall(b"GET /api/middling-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        time.sleep(0.5)
        assert serve._open.get(here) == 1
        t = time.monotonic()
    try:
        assert time.monotonic() - t < 10, time.monotonic() - t  # (_Live waited for it to stop)
    finally:
        c.close()


def test_a_device_that_half_closes_and_takes_nothing_is_cut_too(tmp_config: Path, monkeypatch) -> None:
    """Security review, round AA: a request, then a FIN (shutdown(SHUT_WR)), then nothing read: the transport closed
    itself past _Conn, no cut, the place held a minute, the kernel kept the answer. Closed through _Conn now: cut; and
    one that half-closes and reads gets all of its answer."""
    import socket
    import time

    import pytest as _pytest

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    monkeypatch.setattr(serve, "WRITE_STALL_S", 1.0)

    async def big() -> dict:
        return {"x": "y" * (4 * 1024 * 1024)}
    with _Live(tmp_config, {"/api/big-for-the-test": big}) as live:
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        try:
            c.sendall(b"GET /api/big-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            c.shutdown(socket.SHUT_WR)
            time.sleep(0.5)
            assert serve._open.get(here) == 1
            for _ in range(80):
                if not serve._open.get(here):
                    break
                time.sleep(0.05)
            assert not serve._open.get(here), serve._open
        finally:
            c.close()
        # a WebSocket that half-closes and reads nothing: cut too
        import base64
        import os

        w = socket.socket()
        w.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        w.connect((here, live.port))
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            w.sendall(f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
            time.sleep(0.5)
            assert serve._ws_open.get(here) == 1, serve._ws_open
            w.shutdown(socket.SHUT_WR)
            for _ in range(80):
                if not serve._open.get(here):
                    break
                time.sleep(0.05)
            assert not serve._open.get(here) and not serve._ws_open.get(here), (serve._open, serve._ws_open)
        finally:
            w.close()
        with socket.create_connection((here, live.port), timeout=10) as c:
            c.sendall(b"GET /api/big-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            c.shutdown(socket.SHUT_WR)
            got = b""
            while True:
                part = c.recv(1 << 20)
                if not part:
                    break
                got += part
            assert got.startswith(b"HTTP/1.1 200") and len(got) > 4 * 1024 * 1024, len(got)


def test_no_head_behind_a_body_its_answer_did_not_wait_for_is_read(tmp_config: Path) -> None:
    """Security review, round AA: a request saying a body of 1 byte, answered without it; then the byte and a head of
    thousands of lines behind it: h11 read the head whole. The connection ends instead; the head is never a request."""
    import socket

    import pytest as _pytest

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    with _Live(tmp_config) as live:
        before = len(live.seen)
        with socket.create_connection((here, live.port), timeout=10) as c:
            c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1\r\n\r\n")
            assert read_response(c).startswith(b"HTTP/1.1 200")
            c.sendall(b"x" + b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n" + b"".join(b"x%d: 1\r\n" % i for i in range(150)) + b"\r\n")
            c.settimeout(5)
            rest = b""
            with contextlib.suppress(OSError):
                while True:
                    part = c.recv(65536)
                    if not part:
                        break
                    rest += part
        assert b"HTTP/1.1" not in rest and len(live.seen) == before + 1, (rest[:100], live.seen[before:])


def test_dawn_core_stops_at_once_with_an_answer_still_being_sent(tmp_config: Path) -> None:
    """Security review, round AA: hurry() hurried only a close already asked for; with a 234 KiB answer being sent to
    a device that read a little every 10 s, a stop took 61 s (systemd kills at 45). What is pending is cut at once."""
    import socket
    import time

    import pytest as _pytest

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    assert serve.WRITE_STALL_S >= 30

    async def big() -> dict:
        return {"x": "y" * (4 * 1024 * 1024)}
    live = _Live(tmp_config, {"/api/big-for-the-test": big})
    with live:
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        c.sendall(b"GET /api/big-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")  # (keep-alive: no close asked)
        time.sleep(0.5)
        assert serve._open.get(here) == 1
        t = time.monotonic()
    try:
        assert time.monotonic() - t < 10, time.monotonic() - t
    finally:
        c.close()


def test_what_the_kernel_still_holds_for_another_device_is_let_go_as_it_ends() -> None:
    """The last stop: a connection from another device that ends with something still queued for it (a path past
    _Conn) is reset; one from this machine is not."""
    import socket
    import struct

    from dawn_core.api import serve

    with socket.socket() as s:
        class T:
            def get_extra_info(self, name):
                return s if name == "socket" else None

            def get_write_buffer_size(self):
                return 5
        serve._let_go(T(), "192.168.1.5")
        assert struct.unpack("ii", s.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8)) == (1, 0)
    with socket.socket() as s:
        class L(T):
            def get_extra_info(self, name):
                return s if name == "socket" else None
        serve._let_go(L(), None)
        assert struct.unpack("ii", s.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8))[0] == 0


async def test_what_is_played_is_bounded_as_sent(tmp_config: Path) -> None:
    """Security review, round AA: POST /api/audio/play took a source of 65,521 characters, kept as the last one, in
    every state, and the clock's backup was then refused by its restore."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            r = await c.post("/api/audio/play", json={"source": "url:http://x/" + "a" * 3000})
            assert r.status_code == 422, r.text[:200]



def test_a_client_that_resets_while_its_close_waits_lets_its_place_go_at_once(tmp_config: Path) -> None:
    """Round AA's flood: reading stopped while a close waited for what was sent to be taken, so a client's reset was
    not seen, and its place was held until the cut (30 s). Reading goes on: the reset is seen, the place let go."""
    import socket
    import struct
    import time

    import pytest as _pytest

    from dawn_core.api import serve

    here = _here()
    if not here or here.startswith("127."):
        _pytest.skip("no address on a network here to connect from")
    assert serve.WRITE_STALL_S >= 30

    async def big() -> dict:
        return {"x": "y" * (4 * 1024 * 1024)}
    with _Live(tmp_config, {"/api/big-for-the-test": big}) as live:
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect((here, live.port))
        c.sendall(b"GET /api/big-for-the-test HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        time.sleep(0.5)
        assert serve._open.get(here) == 1
        c.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")  # (what comes while it ends: let go)
        time.sleep(0.3)
        c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        c.close()  # (a reset)
        t = time.monotonic()
        for _ in range(60):
            if not serve._open.get(here):
                break
            time.sleep(0.05)
        assert not serve._open.get(here) and time.monotonic() - t < 3, (serve._open, time.monotonic() - t)
