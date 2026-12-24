"""Texts Dawn keeps are bounded as Dawn sends them, alone and together, by its pages and a restore alike (security
review, round Z: 500 presets of 200 emoji were a state of 13 MiB sent three times a second; an alarm's source had no
bound; a restore stored presets and stations as they came)."""

from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from dawn_core import texts
from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.system import backup as backup_mod

EMOJI = "\U0001f600"  # (12 bytes as sent)


def test_a_text_is_measured_as_it_is_sent() -> None:
    assert texts.sent_bytes("abc") == 3 and texts.sent_bytes("é") == 6 and texts.sent_bytes(EMOJI) == 12
    assert texts.sent_bytes('a"b') == 4 and texts.sent_bytes("\n") == 2
    assert texts.text_of([{"label": "ab", "source": "cd"}, {"label": EMOJI}]) == 16


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"})


async def test_an_alarms_and_a_presets_texts_are_bounded_as_sent(tmp_config: Path) -> None:
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        ok = {"time": "07:00"}
        assert (await c.post("/api/alarms", json={**ok, "label": EMOJI * 50})).status_code == 201
        # a label longer than that is cut to fit, not refused (round AA: so is one kept from before, when saved)
        r = await c.post("/api/alarms", json={**ok, "label": EMOJI * 51})
        assert r.status_code == 201 and r.json()["label"] == EMOJI * 50, r.text[:200]
        r = await c.post("/api/alarms", json={**ok, "label": "é" * 101})
        assert r.status_code == 201 and r.json()["label"] == "é" * 100, r.text[:200]
        # an alarm's source: bounded (it had no bound), as sent
        assert (await c.post("/api/alarms", json={**ok, "source": "url:http://x/" + "a" * 3000})).status_code == 422
        assert (await c.post("/api/alarms", json={**ok, "source": "chime:" + EMOJI * 171})).status_code == 422
        assert (await c.post("/api/alarms", json={**ok, "holiday_region": "x" * 129})).status_code == 422
        # a preset's
        r = await c.post("/api/presets", json={"label": EMOJI * 51, "source": "chime:gentle_bell"})
        assert r.status_code == 200 and [p["label"] for p in (await c.get("/api/presets")).json()] == [EMOJI * 50], r.text
        assert (await c.post("/api/presets", json={"label": "p", "source": "chime:" + EMOJI * 171})).status_code == 422


async def test_the_texts_of_all_presets_and_of_all_alarms_are_bounded_together(tmp_config: Path, monkeypatch) -> None:
    """Each within its bounds, 500 presets were 13 MiB of state: together, 128 KiB of presets and 64 KiB of alarms."""
    from dawn_core.api import router_dab

    monkeypatch.setattr(router_dab, "source_problem", lambda source: None)  # (any address: playing it is not the test)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        source = "url:http://radio.example/" + "a" * 2000  # (2,025 bytes)
        made = 0
        for i in range(80):
            r = await c.post("/api/presets", json={"label": f"p{i}", "source": source})
            if r.status_code != 200:
                break
            made += 1
        assert 60 <= made < 66 and r.status_code == 409 and "128 KiB at most" in r.text, (made, r.status_code, r.text)
        presets = (await c.get("/api/presets")).json()
        room = texts.PRESETS_TEXT - texts.text_of(presets)
        assert 0 < room < 2100, room
        filler = "url:http://x/" + "a" * (room - 1 - 13 - 5)  # (to within 5 bytes of the most)
        assert (await c.post("/api/presets", json={"label": "f", "source": filler})).status_code == 200
        first = presets[0]
        r = await c.put(f"/api/presets/{first['id']}", json={"label": first["label"] + "abcd", "source": first["source"]})
        assert r.status_code == 200, r.text  # (4 bytes more: still within)
        r = await c.put(f"/api/presets/{first['id']}", json={"label": first["label"] + "abcdefgh", "source": first["source"]})
        assert r.status_code == 409 and "128 KiB at most" in r.text, r.text
        # alarms: 64 KiB together
        a_source = "chime:gentle_bell"
        n = 0
        for _ in range(40):
            r = await c.post("/api/alarms", json={"time": "07:00", "label": EMOJI * 50, "source": a_source + "#" + "s" * 1900})
            if r.status_code != 201:
                break
            n += 1
        assert 20 <= n < 30 and r.status_code == 409 and "64 KiB at most" in r.text, (n, r.status_code, r.text)
        first = (await c.get("/api/alarms")).json()[0]
        r = await c.put(f"/api/alarms/{first['id']}", json={"time": "07:00", "label": EMOJI * 50, "source": a_source + "#" + "s" * 2000})
        assert r.status_code == 409, r.text


async def test_a_restore_stores_only_rows_it_checked(tmp_config: Path) -> None:
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        base = (await c.get("/api/system/backup")).json()

        async def restore(**db) -> tuple[int, str]:
            doc = json.loads(json.dumps(base))
            doc["db"].update(db)
            r = await c.post("/api/system/restore", json=doc)
            return r.status_code, r.text

        preset = {"label": "Radio", "source": "chime:gentle_bell", "position": 0}
        assert (await restore(presets=[preset]))[0] == 200
        status, text = await restore(presets=[{**preset, "position": "first"}])
        assert status == 422 and "presets row 1" in text, text  # (GET /api/presets answered 500 after it)
        assert (await c.get("/api/presets")).status_code == 200
        assert (await restore(presets=[{**preset, "label": "x" * 4000}]))[0] == 200  # (a label kept from before: cut)
        assert [p["label"] for p in (await c.get("/api/presets")).json()] == ["x" * 200]
        assert (await restore(presets=[{**preset, "label": EMOJI * 100}]))[0] == 200
        assert [p["label"] for p in (await c.get("/api/presets")).json()] == [EMOJI * 50]
        assert (await restore(presets=[{**preset, "source": "chime:" + EMOJI * 300}]))[0] == 422
        many = [{**preset, "label": f"p{i}", "source": "url:http://x/" + "a" * 2000, "position": i} for i in range(70)]
        assert (await restore(presets=many))[0] == 200  # (138 KiB: past what the pages make, as a clock before the bounds held)
        status, text = await restore(presets=many * 2)  # (277 KiB: past twice that)
        assert status == 422 and "256 KiB at most" in text, text
        service = {"sid": "c221", "channel": "9A", "label": "Radio", "short_label": "Radio", "bitrate": 96}
        assert (await restore(dab_services=[service]))[0] == 200
        assert (await restore(dab_services=[{**service, "label": "x" * 300}]))[0] == 422
        assert (await restore(dab_services=[{**service, "bitrate": "fast"}]))[0] == 422
        status, text = await restore(dab_services=[dict(service, sid=f"{i:x}") for i in range(1001)])
        assert status == 422 and "more dab services than a clock keeps (1000 at most)" in text, text
        assert (await restore(dab_ensembles=[{"channel": "9A", "eid": "1001", "label": "x" * 300}]))[0] == 422
        heavy = [{"label": EMOJI * 50, "time": "07:00", "source": "chime:gentle_bell#" + "s" * 1900} for _ in range(30)]
        assert (await restore(alarms=heavy))[0] == 200  # (75 KiB: past what the pages make, within twice that)
        status, text = await restore(alarms=heavy * 2)  # (each within its bounds; together past twice 64 KiB)
        assert status == 422 and "alarms are too large" in text and "128 KiB at most" in text, text
        # an alarm: its fields as checked, its id, when it was made and what it last rang for; nothing else
        alarm = {"label": "Work", "time": "07:00", "id": 7, "created_at": "2026-01-01T00:00:00", "evil": "x" * 100}
        assert (await restore(alarms=[alarm]))[0] == 200
        [a] = (await c.get("/api/alarms")).json()
        assert a["id"] == 7 and a["label"] == "Work", a
        assert (await restore(alarms=[{**alarm, "id": "seven"}]))[0] == 422
        assert (await restore(alarms=[{**alarm, "last_fired_occurrence": "not a time"}]))[0] == 422
        # the settings the clock keeps: text, 64 KiB together; what is not is left out, not a reason to refuse the rest
        # (round AA: the clock's own backup was refused over its last source)
        assert (await restore(kv={"display.mode": '"auto"', "x": 5}))[0] == 200
        assert (await restore(kv={"never.text": {"a": 1}, "kept": '"yes"'}))[0] == 200  # (a restore adds to what is kept)
        kv = (await c.get("/api/system/backup")).json()["db"]["kv"]
        assert "never.text" not in kv and kv.get("kept") == '"yes"', kv
        assert (await restore(kv={f"k{i:03d}": "v" * 100 for i in range(700)}))[0] == 200
        kv = (await c.get("/api/system/backup")).json()["db"]["kv"]
        assert 600 <= len(kv) < 700 and sum(len(k) + len(v) for k, v in kv.items()) <= 64 * 1024, len(kv)
        # stations: their texts together, 96 KiB
        long_ones = [dict(service, sid=f"{i:x}", label="L" * 128, ensemble_label="E" * 128, short_label="S" * 16) for i in range(400)]
        status, text = await restore(dab_services=long_ones)
        assert status == 422 and "stations are too large" in text and "96 KiB at most" in text, text
        assert (await restore(dab_services=[dict(service, sid=f"{i:x}") for i in range(1000)]))[0] == 200
        assert (await restore(dab_services=[{**service, "codec": "c" * 17}]))[0] == 422


async def test_a_restore_refuses_what_no_answer_could_carry(tmp_config: Path, monkeypatch) -> None:
    """NaN and lone surrogates are taken by Python's json but by no answer: each GET with one in (the backup's, the
    alarms') would be a 500 from then on. And no more than 100,000 values in all."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        base = (await c.get("/api/system/backup")).json()
        body = json.dumps(base).replace('"dawn_backup": 1', '"dawn_backup": 1, "x": NaN')
        r = await c.post("/api/system/restore", content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and "not JSON Dawn reads" in r.text, r.text
        doc = json.loads(json.dumps(base))
        doc["db"]["presets"] = [{"label": "a\\ud800b", "source": "chime:gentle_bell"}]
        body = json.dumps(doc).replace("a\\\\ud800b", "a\\ud800b")
        r = await c.post("/api/system/restore", content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and "not UTF-8" in r.text, r.text
        assert (await c.get("/api/presets")).status_code == 200 and (await c.get("/api/system/backup")).status_code == 200
        doc = json.loads(json.dumps(base))
        doc["filler"] = [[[] for _ in range(150)] for _ in range(700)]  # (105,700 values, no list longer than allowed)
        r = await c.post("/api/system/restore", json=doc)
        assert r.status_code == 422 and "more than 100000 values" in r.text, r.text


async def test_a_clock_with_the_most_of_everything_has_a_backup_its_restore_takes(tmp_config: Path, monkeypatch) -> None:
    """Round Z: a clock's own backup of 6.25 MiB was refused by its own restore (2 MiB). The sceptic, round AA: "the
    most of everything" made only presets and alarms, and measured the state as /api/state answers it, not as a page
    is sent it (escaped): with stations at their bounds it was 1.1 MiB. Here every table at what a restore takes
    (stations at their total, presets and alarms at twice what the pages make, the city's name at its bound): the
    state a page is sent stays under 768 KiB, and the clock's backup is restored. What the pages make alone (presets
    and alarms at their totals) stays under 384 KiB."""
    import json as _json

    from dawn_core.api import limits, router_dab

    monkeypatch.setattr(router_dab, "source_problem", lambda source: None)
    app = create_app(ConfigManager(tmp_config, poll_s=10))

    def sent() -> int:  # (the state as the hub sends it: api/ws.py)
        return len(_json.dumps({"type": "state", "data": app.state.ctx.store.snapshot()}, separators=(",", ":")))
    async with app.router.lifespan_context(app), _client(app) as c:
        # what the pages make: presets and alarms to their totals
        made = 0
        while (await c.post("/api/presets", json={"label": EMOJI * 50, "source": "url:http://x/" + "a" * 860})).status_code == 200:
            made += 1
        n = 0
        while n < 100 and (await c.post("/api/alarms", json={"time": "07:00", "label": EMOJI * 50, "source": "chime:gentle_bell#" + "s" * 680})).status_code == 201:
            n += 1
        assert made >= 80 and n >= 40, (made, n)
        assert sent() < 384 * 1024, sent()
        # what a restore takes: every table at its bound
        doc = (await c.get("/api/system/backup")).json()
        per = texts.STATIONS_TEXT // 1000 - 2
        doc["db"]["dab_services"] = [{"sid": f"{i:04x}", "channel": "9A", "label": "L" * (per - 10), "codec": "AAC", "pty": "Pop"} for i in range(1000)]
        doc["db"]["presets"] = [{"label": EMOJI * 50, "source": "url:http://x/" + "a" * 860, "position": i} for i in range(170)]
        doc["db"]["alarms"] = [{"label": EMOJI * 50, "time": "07:00", "source": "chime:gentle_bell#" + "s" * 680} for _ in range(100)]
        doc["config"]["location"]["city_label"] = EMOJI * 50
        r = await c.post("/api/system/restore", json=doc)
        assert r.status_code == 200, r.text[:300]
        assert r.json()["restored"]["dab_services"] == 1000 and r.json()["restored"]["presets"] == 170
        assert sent() < 768 * 1024, sent()
        body = (await c.get("/api/system/backup")).content
        assert len(body) < limits.BODY_MAX_FOR["/api/system/restore"] // 2, len(body)
        r = await c.post("/api/system/restore", content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text[:300]


def test_the_restore_cap_on_stations_is_what_the_shape_check_allows() -> None:
    assert backup_mod.MOST["dab_services"] == 1000 and backup_mod.SHAPE_MOST == 1000


async def test_an_alarm_kept_from_before_the_bounds_is_shown_rings_and_is_restored(tmp_config: Path) -> None:
    """The sceptic, round Z: an alarm with a label of 250 characters, as round Y's pages took it, was shown as a
    problem, and its backup refused. Shown as it is (its label cut when next saved), and restored with its label cut."""
    from dawn_core.db.models import AlarmRow

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        with app.state.ctx.db.session() as s:
            s.add(AlarmRow(label="L" * 250, time="07:00", repeat="daily"))
            s.commit()
        [a] = (await c.get("/api/alarms")).json()
        assert a["problem"] is None and a["next_at"] and len(a["label"]) == 250, a
        body = (await c.get("/api/system/backup")).content
        r = await c.post("/api/system/restore", content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        [a] = (await c.get("/api/alarms")).json()
        assert a["label"] == "L" * 200 and a["next_at"], a


async def test_the_display_curves_errors_are_named_twenty_times_at_most(tmp_config: Path) -> None:
    """The sceptic, round Z: 2,000 points out of range made a 422 of 457 KB naming each, with its value."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        r = await c.put("/api/display/curve", json={"curve": [{"lux": i, "brightness": 5000} for i in range(2000)]})
        assert r.status_code == 422 and len(r.content) < 4 * 1024, (r.status_code, len(r.content))


async def test_a_backup_with_a_long_setting_from_an_older_clock_restores_and_the_page_bounds_it(tmp_config: Path) -> None:
    """The sceptic, round Z: a city's name of 5,000 characters, taken by PATCH /api/config, made a backup the restore
    refused. Security review, round AA: and in every state sent. The city's name is bounded as sent, cut to fit, from
    the page and an older clock's backup alike."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        r = await c.patch("/api/config", json={"location": {"city_label": "C" * 5000}})
        assert r.status_code == 200 and r.json()["location"]["city_label"] == "C" * 200, r.text[:200]
        r = await c.patch("/api/config", json={"location": {"city_label": EMOJI * 51}})
        assert r.status_code == 200 and r.json()["location"]["city_label"] == EMOJI * 50, r.text[:200]
        body = (await c.get("/api/system/backup")).json()
        body["config"]["location"]["city_label"] = "C" * 5000  # (as an older clock kept it)
        r = await c.post("/api/system/restore", json=body)
        assert r.status_code == 200, r.text[:300]
        assert (await c.get("/api/config")).json()["location"]["city_label"] == "C" * 200


async def test_a_restore_called_without_the_api_refuses_nan_too(tmp_config: Path) -> None:
    """The router refuses NaN as it reads the JSON; restore_backup refuses it as well, for any other caller."""
    import pytest

    from dawn_core.system.backup import restore_backup

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        doc = (await c.get("/api/system/backup")).json()
        doc["db"]["dab_ensembles"] = [{"channel": "9A", "snr": float("nan")}]
        with pytest.raises(ValueError, match="NaN or infinity"):
            await restore_backup(app.state.ctx, doc)


async def test_the_tests_never_reach_the_weather_service_and_the_server_is_one_checked(tmp_config: Path, monkeypatch) -> None:
    """The sceptic, round Z: each test's dawn-core fetched the weather from the internet; round AA: one that restored
    empty settings still did (the default provider back). Whatever the settings, a test's weather service is offline
    and asks nothing of the internet. And api/serve.py is checked on the uvicorn versions pyproject.toml asks for."""
    import httpx

    from dawn_core.weather.service import WeatherService

    assert ConfigManager(tmp_config, poll_s=10).config.weather.provider == "none"
    asked: list[str] = []
    real_get = httpx.AsyncClient.get

    async def watched_get(self, url, *a, **k):
        if "open-meteo" in str(url):
            asked.append(str(url))
            raise httpx.ConnectError("a test asked the internet for the weather")
        return await real_get(self, url, *a, **k)
    monkeypatch.setattr(httpx.AsyncClient, "get", watched_get)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        doc = (await c.get("/api/system/backup")).json()
        doc["config"] = {}  # (the defaults: open-meteo)
        assert (await c.post("/api/system/restore", json=doc)).status_code == 200
        assert app.state.ctx.config.weather.provider == "open-meteo"
        assert await app.state.ctx.svc(WeatherService).refresh() is False
    assert not [u for u in asked if "open-meteo" in u], asked
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert '"uvicorn[standard]>=0.54,<0.60"' in pyproject and '"h11>=0.16"' in pyproject


async def test_the_settings_page_refuses_what_no_answer_could_carry_and_a_file_with_it_is_mended(tmp_config: Path, tmp_path: Path) -> None:
    """Security review, round AA: PATCH /api/config took NaN, and a city's name with a lone surrogate (500, but saved):
    from then on GET /api/config, /api/state and the backup answered 500, across restarts. Refused now (422); and a
    file that holds one (written before) is mended as it is read."""
    from dawn_core.config.loader import load_config

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        for body in ('{"location": {"elevation_m": NaN}}', '{"location": {"elevation_m": Infinity}}', '{"location": {"elevation_m": 1e400}}',
                     '{"location": {"city_label": "Syd\\ud800ney"}}'):
            r = await c.patch("/api/config", content=body.replace("\\\\", "\\"), headers={"Content-Type": "application/json"})
            assert r.status_code == 422, (body, r.status_code, r.text[:200])
        r = await c.put("/api/config", content='{"location": {"city_label": "a\\udfffb"}}'.replace("\\\\", "\\"), headers={"Content-Type": "application/json"})
        assert r.status_code == 422, r.text[:200]
        for path in ("/api/config", "/api/state", "/api/system/backup"):
            assert (await c.get(path)).status_code == 200, path
    bad = tmp_path / "bad.yaml"
    bad.write_text('location:\n  city_label: "Syd\\uD800ney"\n  elevation_m: .nan\n  latitude: -33.0\n')
    cfg = load_config(bad)
    assert cfg.location.city_label == "Syd?ney" and cfg.location.latitude == -33.0, cfg.location



async def test_a_clock_past_a_total_from_before_may_rename_shorter_but_add_nothing(tmp_config: Path, monkeypatch) -> None:
    """The sceptic, round AA: a clock whose presets took 135 KiB before the totals (as round Z let it) could not rename
    one shorter. A change that makes them no larger is taken; one that adds is not."""
    from dawn_core.api import router_dab

    monkeypatch.setattr(router_dab, "source_problem", lambda source: None)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        doc = (await c.get("/api/system/backup")).json()
        doc["db"]["presets"] = [{"label": f"preset {i}", "source": "url:http://x/" + "a" * 2000, "position": i} for i in range(70)]
        assert (await c.post("/api/system/restore", json=doc)).status_code == 200
        first = (await c.get("/api/presets")).json()[0]
        r = await c.put(f"/api/presets/{first['id']}", json={"label": "p", "source": first["source"]})
        assert r.status_code == 200, r.text  # (shorter: taken, though still past 128 KiB)
        r = await c.post("/api/presets", json={"label": "one more", "source": "chime:gentle_bell"})
        assert r.status_code == 409 and "128 KiB at most" in r.text, r.text
        assert (await c.delete(f"/api/presets/{first['id']}")).status_code == 200


async def test_a_backup_leaves_out_what_the_clock_keeps_for_itself_that_a_restore_would_not_take(tmp_config: Path) -> None:
    """Security review, round AA: a last source of 65,521 characters (kept for itself, kv) made the clock's own backup
    one its restore refused. Left out of the backup, as the restore leaves it out."""
    from dawn_core.db.models import KV

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        with app.state.ctx.db.session() as s:
            s.add(KV(key="audio.last_source", value='"' + "a" * 70_000 + '"'))
            s.add(KV(key="small", value='"ok"'))
            s.commit()
        doc = (await c.get("/api/system/backup")).json()
        assert "audio.last_source" not in doc["db"]["kv"] and doc["db"]["kv"]["small"] == '"ok"', list(doc["db"]["kv"])
        assert (await c.post("/api/system/restore", json=doc)).status_code == 200


async def test_the_display_curve_takes_no_nan(tmp_config: Path) -> None:
    """Security review, round AA: no NaN nor infinity in any setting (StrictModel): saved, every backup answered 500."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        r = await c.put("/api/display/curve", content='{"curve": [{"lux": NaN, "brightness": 50}]}', headers={"Content-Type": "application/json"})
        assert r.status_code == 422, (r.status_code, r.text[:200])
        r = await c.put("/api/display/curve", content='{"curve": [{"lux": 1e400, "brightness": 50}]}', headers={"Content-Type": "application/json"})
        assert r.status_code == 422, (r.status_code, r.text[:200])
        assert (await c.get("/api/system/backup")).status_code == 200


def test_no_setting_takes_nan_or_an_infinity() -> None:
    """Security review, round AA: the settings took NaN and infinities (elevation_m), and every backup answered 500
    after. Refused by the settings themselves (StrictModel), whichever way a value comes."""
    import math

    import pytest
    from pydantic import ValidationError

    from dawn_core.config.schema import DawnConfig

    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValidationError):
            DawnConfig.model_validate({"location": {"elevation_m": bad}})
    assert DawnConfig.model_validate({"location": {"elevation_m": 120.5}}).location.elevation_m == 120.5
