"""Heat protection (power.heat_protect): at 80 °C for 30 s the screen goes dark, the CPU is capped at 600 MHz, the radio
stops unless it plays, AirPlay and Bluetooth stop unless they stream; alarms ring as usual. Off after 10 minutes below
70 °C. At 90 °C for a minute Dawn powers off, after a warning, and says why after the next boot."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.config.schema import PowerConfig
from dawn_core.display.service import DisplayService
from dawn_core.face.service import FaceService
from dawn_core.power.cool import CoolInputs, CoolPlanner
from dawn_core.power.service import POWEROFF_MARKER, PowerService

SYD = ZoneInfo("Australia/Sydney")
WALL = datetime(2027, 6, 10, 14, 0, tzinfo=SYD)


def _plan(p: CoolPlanner, t: float, temp: float | None, **kw):
    return p.update(t, WALL, CoolInputs(**{"soc_temp_c": temp, "last_activity": t, "ntp_live": True, **kw}))


# ---- the planner ---------------------------------------------------------------------------------------------------
def test_heat_protection_comes_on_at_80_for_30_s_and_goes_off_after_10_min_below_70() -> None:
    p = CoolPlanner(PowerConfig(cool_mode="off", dab_standby=False))
    assert not _plan(p, 0, 81).heat
    assert not _plan(p, 29, 82).heat  # not held long enough
    assert _plan(p, 30, 80).heat
    assert _plan(p, 300, 75).heat  # between 70 and 80: still on
    assert _plan(p, 301, 69).heat
    assert _plan(p, 600, 69).heat  # below 70, not yet for ten minutes
    assert _plan(p, 700, 71).heat  # back above 70: the ten minutes start again
    assert _plan(p, 701, 60).heat and _plan(p, 1300, 60).heat
    assert not _plan(p, 1301, 60).heat
    assert not _plan(p, 2000, None).heat  # no reading: nothing to act on
    off = CoolPlanner(PowerConfig(heat_protect=False))
    assert not _plan(off, 0, 85).heat and not _plan(off, 100, 85).heat


def test_what_heat_protection_does_and_what_it_leaves_alone() -> None:
    p = CoolPlanner(PowerConfig(cool_mode="off", dab_standby=False), prepare_minutes=5)
    _plan(p, 0, 85)
    hot = _plan(p, 40, 85)
    assert hot.heat and not hot.cool and hot.cpu_cap_mhz == 600 and hot.freeze and hot.poll_scale == 2.0
    assert not hot.dab_wanted and hot.dab_pause_reason == "heat protection"  # in use or not, the radio stops unless it plays
    assert _plan(p, 45, 85, dab_in_slot=True).dab_wanted  # a station playing carries on
    assert _plan(p, 50, 85, alarm_on=True).cpu_cap_mhz is None  # a ring: no cap
    prep = _plan(p, 55, 85, next_alarm_at=WALL + timedelta(minutes=4))
    assert prep.cpu_cap_mhz is None  # an alarm's preparation: no cap
    both = CoolPlanner(PowerConfig(cool_mode="on", dab_standby=False))
    _plan(both, 0, 85, last_activity=-10_000.0)
    assert _plan(both, 40, 85, last_activity=-10_000.0).cpu_cap_mhz == 600  # the lower of cool mode's 1000 and 600


def test_power_off_after_a_minute_at_90() -> None:
    p = CoolPlanner(PowerConfig())
    first = _plan(p, 0, 90.5)
    assert first.poweroff_in == 60 and not first.poweroff
    assert _plan(p, 59, 91).poweroff_in == 1
    assert _plan(p, 60, 91).poweroff
    q = CoolPlanner(PowerConfig())
    _plan(q, 0, 92)
    assert _plan(q, 40, 89).poweroff_in is None  # one reading below resets it
    assert _plan(q, 50, 92).poweroff_in == 60
    never = CoolPlanner(PowerConfig(poweroff_c=None))
    assert _plan(never, 0, 99).poweroff_in is None and not _plan(never, 600, 99).poweroff


def test_the_thresholds_must_make_sense() -> None:
    with pytest.raises(ValidationError):
        PowerConfig(heat_enter_c=75, heat_exit_c=75)
    with pytest.raises(ValidationError):
        PowerConfig(heat_enter_c=85, poweroff_c=85)


# ---- the service ---------------------------------------------------------------------------------------------------
@pytest.fixture()
async def heat_app(tmp_config):
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        pw: PowerService = ctx.svc(PowerService)
        pw._task.cancel()
        disp: DisplayService = ctx.svc(DisplayService)
        disp._task.cancel()
        disp.sensor, disp.lux = None, None
        pw._first = False
        calls: list[tuple[str, str | None]] = []

        async def systemctl(verb: str, unit: str | None = None) -> bool:
            calls.append((verb, unit))
            return True

        pw._systemctl = systemctl
        clock = {"t": 1000.0}

        async def at(temp: float | None, secs: float = 5.0):
            clock["t"] += secs
            ctx.store.state.system.cpu_temp_c = temp
            plan = await pw.tick(now=clock["t"])
            ctx.svc(FaceService).recompute()  # as the next state broadcast does
            disp._last_publish = 0.0
            await disp.tick()
            return plan

        yield ctx, pw, disp, calls, at


async def test_hot_the_screen_goes_dark_a_tap_shows_it_and_an_alarm_lights_it(heat_app) -> None:
    ctx, pw, disp, calls, at = heat_app
    st = ctx.store.state
    face: FaceService = ctx.svc(FaceService)
    await at(85, 0)
    await at(85, 30)
    assert st.power.heat and st.face.mode == "sleep" and st.display.sleep_screen_off
    assert disp.controller.target == 0  # backlight off
    face.touch()  # the first tap: the sleep clock for a few seconds
    assert st.face.mode == "sleep" and st.face.peek_until is not None
    face.touch()  # the second: the face
    assert st.face.mode == "standby"
    st.face.wake_until = None
    face.recompute()
    assert st.face.mode == "sleep"
    from dawn_core.alarms.ringing import RingRequest
    from dawn_core.alarms.service import AlarmService

    a: AlarmService = ctx.svc(AlarmService)
    await a.start_ring(RingRequest(kind="alarm", label="Work", source="chime:birds", volume=50, ramp_seconds=0))
    await at(85)
    assert st.face.mode == "ringing" and disp.controller.target > 0 and pw.plan.cpu_cap_mhz is None
    await a.stop_ringing()
    await at(85)
    assert st.face.mode == "sleep"
    for _ in range(3):
        await at(60, 300)
    assert not st.power.heat and st.face.mode == "standby" and not st.display.sleep_screen_off


async def test_airplay_and_bluetooth_stop_unless_streaming_and_start_again(heat_app) -> None:
    ctx, pw, disp, calls, at = heat_app
    st = ctx.store.state
    st.bluetooth.playing = True  # a phone is streaming
    await at(85, 0)
    await at(85, 30)
    assert calls == [("stop", "shairport-sync")] and st.power.heat_stopped == ["shairport-sync"]
    st.bluetooth.playing = False  # the stream ends: now it stops too
    await at(85)
    assert calls[-1] == ("stop", "bluetooth") and st.power.heat_stopped == ["shairport-sync", "bluetooth"]
    await at(85)
    assert len(calls) == 2  # once
    for _ in range(3):
        await at(60, 300)
    assert not st.power.heat and ("start", "shairport-sync") in calls and ("start", "bluetooth") in calls and st.power.heat_stopped == []
    events = [e["kind"] for e in ctx.db.recent_events(50)]
    assert "heat_protect" in events and "heat_service" in events


async def test_a_minute_at_90_warns_then_powers_off_and_the_next_start_says_why(heat_app, tmp_config) -> None:
    ctx, pw, disp, calls, at = heat_app
    st = ctx.store.state
    plan = await at(91, 0)
    assert plan.poweroff_in == 60 and st.face.message is not None and st.face.message.title == "Too hot: switching off"
    assert st.power.poweroff_in_s == 60 and ("poweroff", None) not in calls
    await at(89)  # cooled a little: not now
    assert st.face.message is None
    await at(92)
    await at(92, 60)
    assert ("poweroff", None) in calls
    marker = ctx.data_dir / POWEROFF_MARKER
    assert json.loads(marker.read_text())["temp_c"] == 92
    assert [e for e in ctx.db.recent_events(50) if e["kind"] == "heat_poweroff"]
    st.face.message = None
    await pw.start()  # as after the next boot
    pw._task.cancel()
    await asyncio.sleep(0)
    assert st.face.message is not None and st.face.message.title == "Switched off because it was too hot" and "92" in st.face.message.body
    assert not marker.exists()
