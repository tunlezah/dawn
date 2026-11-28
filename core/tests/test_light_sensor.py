"""The light sensor, and brightness without one: a sensor that stops answering is let go after LOST_AFTER_S (the
brightness no longer sticks at its last reading), one that is missing is looked for every PROBE_EVERY_S, and without
a sensor the brightness follows the sun's height, from the day level at 6° up to the dimmest at sunset."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient

from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.display import service as display_service
from dawn_core.display.service import LOST_AFTER_S, PROBE_EVERY_S, DisplayService
from dawn_core.display.sun import SUNSET_ELEVATION, solar_elevation, twilight_level

SYD = ZoneInfo("Australia/Sydney")


class Sensor:
    name = "veml6030"

    def __init__(self, lux: float | None):
        self.lux = lux
        self.stopped = False

    async def read(self) -> float | None:
        return self.lux

    async def stop(self) -> None:
        self.stopped = True


def test_the_twilight_ramp() -> None:
    assert twilight_level(30.0, 60, 1) == 60 and twilight_level(6.0, 60, 1) == 60
    assert twilight_level(SUNSET_ELEVATION, 60, 1) == 1 and twilight_level(-12.0, 60, 1) == 1
    levels = [twilight_level(e / 10, 60, 1) for e in range(-9, 61)]
    assert levels == sorted(levels) and 1 < twilight_level(2.5, 60, 1) < 60


def test_solar_elevation() -> None:
    noon = solar_elevation(-33.87, 151.21, datetime(2026, 12, 21, 12, 55, tzinfo=SYD))
    assert 75 < noon < 82  # Sydney at the summer solstice
    assert solar_elevation(-33.87, 151.21, datetime(2026, 12, 21, 0, 30, tzinfo=SYD)) < -20


@pytest.fixture()
async def disp(tmp_config, monkeypatch):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            ctx = app.state.ctx
            d: DisplayService = ctx.svc(DisplayService)
            d._task.cancel()
            d.sensor, d.lux = None, None
            clock = {"now": datetime(2026, 11, 29, 12, 0, tzinfo=SYD), "mono": 10_000.0}
            monkeypatch.setattr(ctx.store, "now", lambda: clock["now"])
            monkeypatch.setattr(display_service.time, "monotonic", lambda: clock["mono"])

            async def at(t: datetime | None = None, secs: float = 0.1) -> dict:
                if t is not None:
                    clock["now"] = t
                clock["mono"] += secs
                d._last_publish = 0.0
                await d.tick()
                return ctx.store.state.display.model_dump()

            yield d, ctx, c, at


async def test_without_a_sensor_it_follows_the_sun_and_is_dimmest_from_sunset(disp) -> None:
    d, ctx, c, at = disp
    await at()
    sunset, sunrise = d._sun["sunset"], d._sun["sunrise"]
    noon = await at(datetime(2026, 11, 29, 13, 0, tzinfo=SYD))
    assert noon["target"] == 60 and noon["sun_elevation"] > 60
    before = await at(sunset - timedelta(minutes=20))
    assert 1 < before["target"] < 60  # easing down through the last of the day
    assert (await at(sunset))["target"] == 1  # the dimmest at sunset
    assert (await at(sunset + timedelta(hours=2)))["target"] == 1
    early = await at(sunrise + timedelta(minutes=10, days=1))
    assert 1 < early["target"] < 60
    assert (await at(sunrise + timedelta(hours=2, days=1)))["target"] == 60


async def test_full_cloud_dims_the_day_a_little(disp) -> None:
    d, ctx, c, at = disp
    from dawn_core.state.ui import WeatherHour

    w = ctx.store.state.weather
    w.available, w.hours = True, [WeatherHour(time="2026-11-29T13:00", cloud_cover=100.0), WeatherHour(time="2026-11-29T14:00", cloud_cover=40.0)]
    assert (await at(datetime(2026, 11, 29, 13, 10, tzinfo=SYD)))["target"] == 45  # 60, a quarter dimmer
    assert (await at(datetime(2026, 11, 29, 14, 10, tzinfo=SYD)))["target"] == 60  # broken cloud: no change
    w.stale = True
    assert (await at(datetime(2026, 11, 29, 13, 20, tzinfo=SYD)))["target"] == 60  # an old forecast says nothing


async def test_the_old_step_at_sunset_when_switched_off(disp) -> None:
    d, ctx, c, at = disp
    await c.patch("/api/config", json={"display": {"brightness": {"sun_fallback": False}}})
    await at()
    assert (await at(d._sun["sunset"] - timedelta(minutes=20)))["target"] == 60
    assert (await at(d._sun["sunset"] + timedelta(minutes=1)))["target"] == 1


async def test_a_sensor_that_stops_answering_is_let_go_and_found_again(disp, monkeypatch) -> None:
    d, ctx, c, at = disp
    s = Sensor(300.0)
    d.sensor = s
    first = await at(datetime(2026, 11, 29, 20, 30, tzinfo=SYD))  # after sunset, but a lit room
    assert first["lux"] == 300.0 and first["target"] > 1
    s.lux = None  # a loose wire
    for _ in range(int(LOST_AFTER_S / 0.5) - 1):
        st = await at(secs=0.5)
    assert d.sensor is s and st["lux"] == 300.0  # a glitch shorter than LOST_AFTER_S keeps the last reading
    st = await at(secs=1.0)
    assert d.sensor is None and st["lux"] is None and not st["sensor_found"] and s.stopped
    assert "lost" in (st["sensor_note"] or "") and st["target"] == 1  # the schedule now: dimmest after sunset
    assert [e for e in ctx.db.recent_events(20) if e["kind"] == "lux_sensor" and e.get("found") is False]

    back = Sensor(5.0)
    probes = []

    async def make_sensor(cfg, sim, hub_url):
        probes.append(1)
        return back

    monkeypatch.setattr(display_service, "make_sensor", make_sensor)
    d._reprobe = True  # the simulator's own sensor is always there, so the tests switch the probe on
    await at(secs=PROBE_EVERY_S - 2)
    assert probes == []  # not a minute yet
    await at(secs=3)
    await asyncio.wait([d._probe_task], timeout=2)
    st = await at()
    assert probes == [1] and d.sensor is back and st["sensor_found"] and st["sensor"] == "veml6030" and st["sensor_note"] is None
    assert st["lux"] == 5.0
