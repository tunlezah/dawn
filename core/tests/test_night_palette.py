"""The night palette waits for `night_palette_from` (21:45): from sunset until then the face keeps its normal
colours and background, at the night brightness (the curve minimum without a sensor) and with dim taps."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.config.schema import BrightnessConfig
from dawn_core.display.service import DisplayService

SYD = ZoneInfo("Australia/Sydney")


class Room:
    name = "room"

    def __init__(self, lux: float):
        self.lux = lux

    async def read(self) -> float:
        return self.lux

    async def stop(self) -> None:
        pass


@pytest.fixture()
async def disp(tmp_config, monkeypatch):
    """The display service with its loop stopped, ticked by hand on a clock the test sets."""
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            ctx = app.state.ctx
            d: DisplayService = ctx.svc(DisplayService)
            d._task.cancel()
            d.sensor, d.lux = None, None
            clock = {"now": datetime(2026, 11, 29, 12, 0, tzinfo=SYD)}
            monkeypatch.setattr(ctx.store, "now", lambda: clock["now"])

            async def at(t: datetime) -> dict:
                clock["now"] = t
                d._last_publish = 0.0  # publish every hand-driven tick (the loop throttles to 2 Hz)
                await d.tick()
                return ctx.store.state.display.model_dump()

            yield d, ctx, c, at


async def test_the_evening_keeps_its_colours_dimmed_until_the_time(disp) -> None:
    d, ctx, _, at = disp
    await at(datetime(2026, 11, 29, 12, 0, tzinfo=SYD))
    sunset = d._sun["sunset"]
    assert sunset.hour < 21  # Sydney: about 19:55 at the end of November

    day = await at(datetime(2026, 11, 29, 15, 0, tzinfo=SYD))
    assert day["palette"] == "dark" and not day["night"] and day["target"] == 60  # the day level

    evening = await at(sunset + timedelta(minutes=30))
    assert evening["schedule_night"] and not evening["night"] and evening["palette"] == "dark"  # normal colours
    assert evening["target"] == ctx.config.display.backlight.min_percent == 1  # but already the dimmest

    # a tap in the evening is dim, as at night, not a torch
    ctx.store.state.face.mode = "standby"
    ctx.store.state.face.wake_until = (sunset + timedelta(minutes=31)).isoformat()
    tap = await at(sunset + timedelta(minutes=30, seconds=10))
    assert tap["target"] == ctx.config.display.sleep.wake_percent == 15 and tap["palette"] == "dark"
    ctx.store.state.face.wake_until = None

    late = await at(datetime(2026, 11, 29, 21, 45, tzinfo=SYD))
    assert late["night"] and late["palette"] == "night" and late["target"] == 1

    small_hours = await at(datetime(2026, 11, 30, 3, 0, tzinfo=SYD))
    assert small_hours["palette"] == "night"

    morning = await at(d._sun["sunrise"] + timedelta(minutes=5))
    assert morning["palette"] == "dark" and 1 <= morning["target"] < 60  # brightening with the sun (test_light_sensor)
    assert (await at(d._sun["sunrise"] + timedelta(hours=2)))["target"] == 60


async def test_a_dark_room_waits_for_the_time_too(disp) -> None:
    d, _, _, at = disp
    d.sensor, d.lux = Room(0.5), 0.5
    evening = await at(datetime(2026, 11, 29, 20, 30, tzinfo=SYD))
    assert evening["palette"] == "dark" and evening["target"] == 1  # the curve's minimum, in the normal colours
    afternoon = await at(datetime(2026, 11, 30, 15, 0, tzinfo=SYD))
    assert afternoon["palette"] == "dark"  # a dark room by day is not night either
    late = await at(datetime(2026, 11, 30, 22, 0, tzinfo=SYD))
    assert late["palette"] == "night"
    d.sensor.lux, d.lux = 200.0, 200.0
    lit = await at(datetime(2026, 11, 30, 22, 1, tzinfo=SYD))
    assert lit["palette"] == "dark"  # the lights on at bedtime: still the room's call


async def test_off_means_from_sunset_as_before(disp) -> None:
    d, _, c, at = disp
    assert (await c.patch("/api/config", json={"display": {"brightness": {"night_palette_from": None}}})).status_code == 200
    await at(datetime(2026, 11, 29, 12, 0, tzinfo=SYD))
    assert (await at(d._sun["sunset"] + timedelta(minutes=1)))["palette"] == "night"
    d.sensor, d.lux = Room(0.5), 0.5
    assert (await at(datetime(2026, 11, 30, 15, 0, tzinfo=SYD)))["palette"] == "night"  # a dark room, any time


async def test_a_time_after_midnight(disp) -> None:
    _, _, c, at = disp
    await c.patch("/api/config", json={"display": {"brightness": {"night_palette_from": "00:30"}}})
    assert (await at(datetime(2026, 11, 29, 23, 0, tzinfo=SYD)))["palette"] == "dark"
    assert (await at(datetime(2026, 11, 30, 0, 29, tzinfo=SYD)))["palette"] == "dark"
    assert (await at(datetime(2026, 11, 30, 0, 30, tzinfo=SYD)))["palette"] == "night"
    assert (await at(datetime(2026, 11, 30, 4, 0, tzinfo=SYD)))["palette"] == "night"


def test_the_setting_reads_like_a_time() -> None:
    assert BrightnessConfig().night_palette_from == "21:45"
    assert BrightnessConfig(night_palette_from=1305).night_palette_from == "21:45"  # YAML 1.1's unquoted 21:45
    assert BrightnessConfig(night_palette_from="9:05").night_palette_from == "09:05"
    assert BrightnessConfig(night_palette_from=None).night_palette_from is None
    with pytest.raises(ValidationError):
        BrightnessConfig(night_palette_from="25:00")
