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
        r = await c.post("/api/alarms", json={**ok, "label": EMOJI * 51})
        assert r.status_code == 422 and "bytes as Dawn sends it" in r.text, r.text
        assert (await c.post("/api/alarms", json={**ok, "label": "é" * 101})).status_code == 422
        # an alarm's source: bounded (it had no bound), as sent
        assert (await c.post("/api/alarms", json={**ok, "source": "url:http://x/" + "a" * 3000})).status_code == 422
        assert (await c.post("/api/alarms", json={**ok, "source": "chime:" + EMOJI * 171})).status_code == 422
        assert (await c.post("/api/alarms", json={**ok, "holiday_region": "x" * 129})).status_code == 422
        assert (await c.post("/api/alarms/test", json={"label": EMOJI * 51})).status_code == 422
        # a preset's
        assert (await c.post("/api/presets", json={"label": EMOJI * 51, "source": "chime:gentle_bell"})).status_code == 422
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
        status, text = await restore(presets=many)
        assert status == 422 and "128 KiB at most" in text, text
        service = {"sid": "c221", "channel": "9A", "label": "Radio", "short_label": "Radio", "bitrate": 96}
        assert (await restore(dab_services=[service]))[0] == 200
        assert (await restore(dab_services=[{**service, "label": "x" * 300}]))[0] == 422
        assert (await restore(dab_services=[{**service, "bitrate": "fast"}]))[0] == 422
        status, text = await restore(dab_services=[dict(service, sid=f"{i:x}") for i in range(1001)])
        assert status == 422 and "more dab services than a clock keeps (1000 at most)" in text, text
        assert (await restore(dab_ensembles=[{"channel": "9A", "eid": "1001", "label": "x" * 300}]))[0] == 422
        heavy = [{"label": EMOJI * 50, "time": "07:00", "source": "chime:gentle_bell#" + "s" * 1900} for _ in range(30)]
        status, text = await restore(alarms=heavy)  # (each within its bounds; together past 64 KiB)
        assert status == 422 and "alarms are too large" in text and "64 KiB at most" in text, text
        # an alarm: its fields as checked, its id, when it was made and what it last rang for; nothing else
        alarm = {"label": "Work", "time": "07:00", "id": 7, "created_at": "2026-01-01T00:00:00", "evil": "x" * 100}
        assert (await restore(alarms=[alarm]))[0] == 200
        [a] = (await c.get("/api/alarms")).json()
        assert a["id"] == 7 and a["label"] == "Work", a
        assert (await restore(alarms=[{**alarm, "id": "seven"}]))[0] == 422
        assert (await restore(alarms=[{**alarm, "last_fired_occurrence": "not a time"}]))[0] == 422
        # the settings the clock keeps: text, 64 KiB together
        assert (await restore(kv={"display.mode": '"auto"', "x": 5}))[0] == 200
        assert (await restore(kv={"display.mode": {"a": 1}}))[0] == 422
        assert (await restore(kv={f"k{i}": "v" * 100 for i in range(700)}))[0] == 422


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
    """Round Z: a clock's own backup of 6.25 MiB was refused by its own restore (2 MiB). With every text and every
    total at its bound, the backup is well under it, and restores."""
    from dawn_core.api import limits, router_dab

    monkeypatch.setattr(router_dab, "source_problem", lambda source: None)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        for i in range(500):
            r = await c.post("/api/presets", json={"label": EMOJI * 20 + f"{i}", "source": f"chime:{i}"})
            assert r.status_code == 200, r.text
        r = await c.post("/api/presets", json={"label": "one more", "source": "chime:x"})
        assert r.status_code == 409
        for i in range(100):
            r = await c.post("/api/alarms", json={"time": "07:00", "label": EMOJI * 40 + f"{i}", "source": "chime:gentle_bell"})
            if r.status_code != 201:
                break
        body = (await c.get("/api/system/backup")).content
        state = (await c.get("/api/state")).content
        assert len(body) < limits.BODY_MAX_FOR["/api/system/restore"] // 2, len(body)
        assert len(state) < 512 * 1024, len(state)
        r = await c.post("/api/system/restore", content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text
        assert r.json()["restored"]["presets"] == 500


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


async def test_a_backup_with_a_long_setting_made_by_the_settings_page_restores(tmp_config: Path) -> None:
    """The sceptic, round Z: a city's name of 5,000 characters, taken by PATCH /api/config, made a backup the restore
    refused (a text of more than 4,096). No text one request may store refuses the backup with it."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app), _client(app) as c:
        assert (await c.patch("/api/config", json={"location": {"city_label": "C" * 5000}})).status_code == 200
        body = (await c.get("/api/system/backup")).content
        r = await c.post("/api/system/restore", content=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 200, r.text[:300]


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


def test_the_tests_never_reach_the_weather_service_and_the_server_is_one_checked(tmp_config: Path) -> None:
    """The sceptic, round Z: each test's dawn-core fetched the weather from the internet. And api/serve.py is checked on
    the uvicorn versions pyproject.toml asks for."""
    assert ConfigManager(tmp_config, poll_s=10).config.weather.provider == "none"
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert '"uvicorn[standard]>=0.54,<0.60"' in pyproject and '"h11>=0.16"' in pyproject
