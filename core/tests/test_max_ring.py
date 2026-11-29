"""Every alarm and nap stops an hour after it first sounds, snoozes included (an alarm's own limit can be shorter)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import yaml

from dawn_core.alarms import ringing
from dawn_core.alarms.ringing import MAX_RING_MINUTES, RingRequest, ring_limit_s
from dawn_core.alarms.schemas import AlarmIn
from dawn_core.alarms.service import AlarmService
from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.config.schema import AlarmDefaults
from dawn_core.db.models import AlarmRow


def _app(tmp_config):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    return app, app.router.lifespan_context(app)


async def _until(pred, timeout: float = 6.0) -> None:
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < end, "timed out"
        await asyncio.sleep(0.05)


def test_the_limit_is_an_hour_at_most() -> None:
    assert MAX_RING_MINUTES == 60
    assert ring_limit_s(180) == ring_limit_s(60) == 3600 and ring_limit_s(20) == 1200 and ring_limit_s(0) == 60
    assert RingRequest(kind="alarm", label="x", source="chime:birds", volume=50).max_ring_minutes == 60
    assert AlarmIn().max_ring_minutes == 60 and AlarmIn(max_ring_minutes=90).max_ring_minutes == 60
    assert AlarmIn(max_ring_minutes=15).max_ring_minutes == 15
    assert AlarmDefaults().max_ring_minutes == 60 and AlarmDefaults(max_ring_minutes=120).max_ring_minutes == 60
    assert AlarmRow().max_ring_minutes == 60


async def test_a_snooze_does_not_carry_a_ring_past_its_end(tmp_config, monkeypatch) -> None:
    monkeypatch.setattr(ringing, "ring_limit_s", lambda m: float(m))  # seconds for minutes
    app, life = _app(tmp_config)
    async with life:
        ctx = app.state.ctx
        a: AlarmService = ctx.svc(AlarmService)
        await a.start_ring(RingRequest(kind="alarm", label="Work", source="chime:birds", volume=50, ramp_seconds=0, snooze_minutes=9, max_ring_minutes=2))
        session = a.ring
        await session.settled()
        info = ctx.store.state.alarms.ringing
        ends = datetime.fromisoformat(info.ends_at)
        assert abs((ends - session.started_at).total_seconds() - 2) <= 1  # shown on the face (and its backup alarm)
        assert await a.snooze()
        assert ctx.store.state.alarms.ringing.snoozed_until is not None  # snoozed for 9 min, but the ring ends first
        await _until(lambda: a.ring is None and ctx.store.state.alarms.ringing is None)
        assert ctx.svc(ringing.AudioService).arbiter.slot("alarm") is None
        stops = [e for e in ctx.db.recent_events(20) if e["kind"] == "ring_stop"]
        assert stops and stops[0]["reason"] == "max_ring" and stops[0]["snoozes"] == 1
        assert ctx.db.get("alarms.ring") is None  # not carried on after a restart either


async def test_a_ring_resumed_after_a_restart_still_ends_an_hour_after_it_began(tmp_config) -> None:
    app, life = _app(tmp_config)
    async with life:
        ctx = app.state.ctx
        now = ctx.store.now()
        ctx.db.set("alarms.ring", {"req": {"kind": "alarm", "label": "Work", "source": "chime:birds", "volume": 50, "max_ring_minutes": 60},
                                   "started_at": (now - timedelta(minutes=55)).isoformat(), "saved_at": now.isoformat(),
                                   "snoozed_until": (now + timedelta(minutes=5)).isoformat(), "tier": "source", "snooze_count": 4})
    app2, life2 = _app(tmp_config)
    async with life2:
        a2: AlarmService = app2.state.ctx.svc(AlarmService)
        assert a2.ring is not None and a2.ring.snoozed
        left = (a2.ring.ends_at() - app2.state.ctx.store.now()).total_seconds()
        assert 4 * 60 < left <= 5 * 60 + 1
        await a2.stop_ringing()
        now = app2.state.ctx.store.now()
        app2.state.ctx.db.set("alarms.ring", {"req": {"kind": "alarm", "label": "Old", "source": "chime:birds", "volume": 50, "max_ring_minutes": 180},
                                              "started_at": (now - timedelta(minutes=61)).isoformat(), "saved_at": now.isoformat(),
                                              "snoozed_until": (now + timedelta(minutes=3)).isoformat(), "tier": "source"})
    app3, life3 = _app(tmp_config)
    async with life3:
        assert app3.state.ctx.svc(AlarmService).ring is None  # past the hour: snoozed or not, saved with 180 or not
        assert app3.state.ctx.db.get("alarms.ring") is None


async def test_alarms_on_the_old_default_move_to_an_hour_once(tmp_config) -> None:
    app, life = _app(tmp_config)
    async with life:
        ctx = app.state.ctx
        ctx.db.set("migrations.max_ring_60", None)
        with ctx.db.session() as s:
            for m in (30, 90, 20):
                s.add(AlarmRow(label=f"m{m}", time="06:30", max_ring_minutes=m))
            s.commit()
    app2, life2 = _app(tmp_config)
    async with life2:
        ctx = app2.state.ctx
        a: AlarmService = ctx.svc(AlarmService)
        got = {r.label: r.max_ring_minutes for r in a.rows()}
        assert got == {"m30": 60, "m90": 60, "m20": 20}
        with ctx.db.session() as s:
            row = s.get(AlarmRow, [r.id for r in a.rows() if r.label == "m20"][0])
            row.max_ring_minutes = 30  # chosen after the move: stays
            s.add(row)
            s.commit()
    app3, life3 = _app(tmp_config)
    async with life3:
        got = {r.label: r.max_ring_minutes for r in app3.state.ctx.svc(AlarmService).rows()}
        assert got["m20"] == 30


async def test_a_nap_stops_at_the_defaults_limit(tmp_config) -> None:
    app, life = _app(tmp_config)
    async with life:
        a: AlarmService = app.state.ctx.svc(AlarmService)
        session = await a.ring_nap()
        assert session.req.max_ring_minutes == 60
        await a.stop_ringing()


def test_an_old_config_file_moves_to_an_hour(tmp_path) -> None:
    p = tmp_path / "config.yaml"
    p.write_text("version: 1\nalarm_defaults:\n  max_ring_minutes: 30\n  snooze_minutes: 7\n")
    cm = ConfigManager(p, poll_s=10)
    assert cm.config.alarm_defaults.max_ring_minutes == 60 and cm.config.alarm_defaults.snooze_minutes == 7
    saved = yaml.safe_load(p.read_text())
    assert saved["version"] == 2 and saved["alarm_defaults"]["max_ring_minutes"] == 60  # written back once
    p.write_text("version: 2\nalarm_defaults:\n  max_ring_minutes: 30\n")
    assert ConfigManager(p, poll_s=10).config.alarm_defaults.max_ring_minutes == 30  # a choice made since
    p.write_text("version: 1\nalarm_defaults:\n  max_ring_minutes: 45\n")
    assert ConfigManager(p, poll_s=10).config.alarm_defaults.max_ring_minutes == 45
    p.write_text("version: 2\nalarm_defaults:\n  max_ring_minutes: 120\n  snooze_minutes: 7\n")
    cm = ConfigManager(p, poll_s=10)
    assert cm.config.alarm_defaults.max_ring_minutes == 60 and cm.config.alarm_defaults.snooze_minutes == 7 and cm.last_error is None
