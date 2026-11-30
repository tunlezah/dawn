"""DisplayService: 10 Hz brightness loop, night palette, sunrise/sunset, manual override."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

from ..config import DawnConfig
from ..context import DawnContext
from ..services import Service
from ..system.sysinfo import SysInfoService
from ..tasks import spawn
from .backlight import Backlight, make_backlight
from .curve import BrightnessController, Hysteresis
from .sensors import LuxSensor, SimLuxSensor, make_sensor
from .sleep import SleepPlanner, SleepSettings, last_at, parse_hhmm
from .sun import next_sunrise, solar_elevation, sun_times, twilight_level

log = logging.getLogger("dawn.display")

LOST_AFTER_S = 5.0  # a sensor without a reading this long is let go (a loose wire): the brightness follows the sun
PROBE_EVERY_S = 60.0  # a missing sensor is looked for this often, so one wired up later is found without a restart
ELEVATION_EVERY_S = 30.0


class DisplayService(Service):
    name = "display"

    def __init__(self, ctx: DawnContext):
        self.ctx = ctx
        self.sensor: LuxSensor | None = None
        self.backlight: Backlight = Backlight()
        self.controller = BrightnessController([], 4, 2)
        self.night_hys = Hysteresis(5, 7)
        self.lux: float | None = None
        self.mode: str = "auto"
        self.manual_percent: int = 60
        self.manual_until: datetime | None = None
        self._sun_day = None
        self._sun: dict[str, datetime] = {}
        self._task: asyncio.Task[None] | None = None
        self._last_applied: int | None = None
        self._last_publish = 0.0
        self.sleep = SleepPlanner()
        self._sleep_at = 0.0
        self._forced = False  # the last tick forced a level (sleep, tap, light-wake)
        self._fail_since: float | None = None  # monotonic: the sensor's reads have failed since
        self._probe_at = time.monotonic()  # the last look for a missing sensor
        self._probe_task: asyncio.Task[None] | None = None
        self._reprobe = not ctx.sim  # the simulator's sensor is always there
        self._elev: float | None = None
        self._elev_at: datetime | None = None  # wall time of the last elevation (a clock step recomputes it)
        self.sensor_note: str | None = None

    # ---- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        cfg = self.ctx.config
        hw = self.ctx.svc(SysInfoService).hw
        self._configure(cfg)
        self.sensor = await make_sensor(cfg.display.lux_sensor, self.ctx.sim, cfg.sim.hub_url)
        self.backlight = await make_backlight(cfg.display.backlight, hw.panel, hw.backlight_sysfs, self.ctx.sim, cfg.sim.hub_url, self.ctx.store)
        self.mode = self.ctx.db.get("display.mode", cfg.display.brightness.mode)
        self.manual_percent = int(self.ctx.db.get("display.manual_percent", cfg.display.brightness.manual_percent))
        mu = self.ctx.db.get("display.manual_until")
        self.manual_until = datetime.fromisoformat(mu) if mu else None
        st = self.ctx.store.state.display
        st.sensor = self.sensor.name if self.sensor else None
        st.sensor_found = self.sensor is not None
        st.backlight_driver = self.backlight.name
        self._note_missing(cfg)
        self.controller.jump(self.manual_percent)
        self._task = spawn(self._loop(), name="display-loop")
        self.ctx.liveness.register("display-loop", max_age_s=15, gates_watchdog=True, restart=self.restart_loop)
        self.ctx.liveness.task("display-loop", self._task)
        log.info("display: sensor=%s backlight=%s mode=%s", st.sensor, st.backlight_driver, self.mode)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self.sensor:
            await self.sensor.stop()
        await self.backlight.stop()

    async def on_config(self, old: DawnConfig, new: DawnConfig) -> None:
        self._configure(new)
        if old.display.lux_sensor != new.display.lux_sensor or old.display.backlight != new.display.backlight:
            log.info("display hardware config changed; re-initialising")
            if self.sensor:
                await self.sensor.stop()
            await self.backlight.stop()
            hw = self.ctx.svc(SysInfoService).hw
            self.sensor = await make_sensor(new.display.lux_sensor, self.ctx.sim, new.sim.hub_url)
            self.backlight = await make_backlight(new.display.backlight, hw.panel, hw.backlight_sysfs, self.ctx.sim, new.sim.hub_url, self.ctx.store)
            st = self.ctx.store.state.display
            st.sensor = self.sensor.name if self.sensor else None
            st.sensor_found = self.sensor is not None
            st.backlight_driver = self.backlight.name
            self._fail_since, self.lux = None, None
            self._note_missing(new)
        self._sun_day = None
        self._last_applied = None

    def _configure(self, cfg: DawnConfig) -> None:
        b = cfg.display.brightness
        self.controller.curve = [(p.lux, p.brightness) for p in b.curve]
        self.controller.hysteresis = b.hysteresis_percent
        self.controller.slew_s = b.slew_s
        self.controller.lo = cfg.display.backlight.min_percent
        self.controller.hi = cfg.display.backlight.max_percent
        self.night_hys.low = b.night_lux_threshold
        self.night_hys.high = b.night_lux_threshold + b.night_hysteresis_lux

    # ---- the light sensor: lost and found -----------------------------------
    def _note_missing(self, cfg: DawnConfig) -> None:
        if self.sensor is None and cfg.display.lux_sensor.driver != "none" and self._reprobe:
            self.sensor_note = self.sensor_note or "not found; looked for every minute"
        elif self.sensor is not None:
            self.sensor_note = None

    async def _read_lux(self, mono: float) -> None:
        """One reading, smoothed. Reads failing for LOST_AFTER_S let the sensor go (the last reading is not kept
        for ever); a missing one is looked for every PROBE_EVERY_S, in the background."""
        cfg = self.ctx.config
        if self.sensor is None:
            if self._reprobe and cfg.display.lux_sensor.driver != "none" and mono - self._probe_at >= PROBE_EVERY_S \
                    and (self._probe_task is None or self._probe_task.done()):
                self._probe_at = mono
                self._probe_task = spawn(self._probe(), name="lux-probe", owner="display")
            return
        try:
            raw = await self.sensor.read()
        except Exception as e:  # noqa: BLE001
            log.debug("lux read failed: %s", e)
            raw = None
        if raw is not None:
            self._fail_since = None
            a = cfg.display.lux_sensor.smoothing
            self.lux = raw if self.lux is None else (self.lux + a * (raw - self.lux))
            return
        if isinstance(self.sensor, SimLuxSensor):
            return  # the simulator's hub not answering: its last reading stands
        self._fail_since = mono if self._fail_since is None else self._fail_since
        if mono - self._fail_since >= LOST_AFTER_S:
            await self._lose_sensor(mono - self._fail_since)

    async def _lose_sensor(self, silent_s: float) -> None:
        s, self.sensor = self.sensor, None
        self.lux, self._fail_since = None, None
        self._probe_at = time.monotonic()
        when = self.ctx.store.now().strftime("%H:%M")
        self.sensor_note = f"lost at {when} (no reading for {silent_s:.0f} s); looked for every minute"
        log.warning("light sensor %s lost: no reading for %.0f s; the brightness follows the sun until it is back", s.name if s else "?", silent_s)
        self.ctx.db.log_event("lux_sensor", found=False, sensor=s.name if s else None)
        st = self.ctx.store.state.display
        st.sensor, st.sensor_found = None, False
        self.ctx.store.touch()
        if s is not None:
            try:
                await s.stop()
            except Exception:  # noqa: BLE001
                log.debug("stopping the lost sensor failed", exc_info=True)

    async def _probe(self) -> None:
        cfg = self.ctx.config
        try:
            found = await make_sensor(cfg.display.lux_sensor, self.ctx.sim, cfg.sim.hub_url)
        except Exception:  # noqa: BLE001
            log.debug("lux sensor probe failed", exc_info=True)
            return
        if found is None:
            return
        if self.sensor is not None:  # a config change found one meanwhile
            await found.stop()
            return
        self.sensor, self.lux, self._fail_since, self.sensor_note = found, None, None, None
        log.info("light sensor %s found", found.name)
        self.ctx.db.log_event("lux_sensor", found=True, sensor=found.name)
        st = self.ctx.store.state.display
        st.sensor, st.sensor_found = found.name, True
        self.ctx.store.touch()

    # ---- brightness without a sensor ---------------------------------------
    def _sun_elevation(self, now: datetime) -> float:
        if self._elev is None or self._elev_at is None or abs((now - self._elev_at).total_seconds()) >= ELEVATION_EVERY_S:
            lat, lon, _ = self.ctx.position()
            self._elev = round(solar_elevation(lat, lon, now, self.ctx.config.location.elevation_m), 1)
            self._elev_at = now
        return self._elev

    def _cloud_now(self, now: datetime) -> float | None:
        """This hour's cloud cover (%) from the forecast, or None (no weather, or it is stale)."""
        w = self.ctx.store.state.weather
        if not w.available or w.stale:
            return None
        key = now.strftime("%Y-%m-%dT%H:00")
        return next((h.cloud_cover for h in w.hours if h.time == key), None)

    def _fallback_level(self, now: datetime, schedule_night: bool) -> int:
        """manual_percent by day (a little dimmer under full cloud), the curve's minimum at night; in between, the
        sun's height decides (sun_fallback), so the screen is dimmest from sunset."""
        b = self.ctx.config.display.brightness
        night = min(b.manual_percent, max(1, int(self.controller.curve[0][1])) if self.controller.curve else 10)
        day = float(b.manual_percent)
        cloud = self._cloud_now(now)
        if cloud is not None and cloud > 50:
            day *= 1 - b.overcast_dim_percent / 100 * min(1.0, (cloud - 50) / 50)
        day = max(day, night)
        if not b.sun_fallback:
            return round(night if schedule_night else day)
        return round(twilight_level(self._sun_elevation(now), day, night))

    # ---- sun -------------------------------------------------------------
    def _update_sun(self, now: datetime) -> None:
        lat, lon, _ = self.ctx.position()
        key = (now.date(), round(lat, 2), round(lon, 2))
        if self._sun_day != key:
            self._sun = sun_times(lat, lon, now.date(), self.ctx.store.tz, self.ctx.config.location.elevation_m)
            self._sun_day = key
            st = self.ctx.store.state.display
            st.sunrise = self._sun["sunrise"].isoformat(timespec="seconds")
            st.sunset = self._sun["sunset"].isoformat(timespec="seconds")

    def is_daytime(self, now: datetime) -> bool:
        return bool(self._sun) and self._sun["sunrise"] <= now < self._sun["sunset"]

    def palette_hours(self, now: datetime) -> bool:
        """May the face use the night palette now? Only once `night_palette_from` has passed since the last sunrise:
        the evening keeps the normal colours and background (dimmed) until bedtime, sensor or not."""
        frm = self.ctx.config.display.brightness.night_palette_from
        if frm is None or not self._sun:
            return True
        rise = self._sun["sunrise"]
        last_rise = rise if rise <= now else rise - timedelta(days=1)
        return last_at(now, parse_hhmm(frm)).timestamp() >= last_rise.timestamp()

    # ---- loop ------------------------------------------------------------
    async def restart_loop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = spawn(self._loop(), name="display-loop")
        self.ctx.liveness.task("display-loop", self._task)

    async def _loop(self) -> None:
        from ..power.service import cool_plan

        while True:
            plan = cool_plan(self.ctx)
            # cool mode reads the light sensor less often (power.lux_sample_hz)
            period = 1.0 / ((plan.lux_hz if plan and plan.lux_hz else None) or self.ctx.config.display.lux_sensor.sample_hz)
            t0 = time.monotonic()
            self.ctx.liveness.beat("display-loop")
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("display tick failed")
            await asyncio.sleep(max(0.02, period - (time.monotonic() - t0)))

    async def tick(self) -> None:
        cfg = self.ctx.config
        b = cfg.display.brightness
        st = self.ctx.store.state
        now = self.ctx.store.now()
        self._update_sun(now)

        # 1. lux
        await self._read_lux(time.monotonic())

        # 2. night: `dim` is night for the eyes (a dark room, or after sunset without a sensor) and sets the tap and
        # ring levels; the night palette (`night`) also waits for night_palette_from, so the evening keeps its colours
        schedule_night = not self.is_daytime(now)
        if self.sensor and self.lux is not None:
            dim = self.night_hys.update(self.lux)
        else:
            dim = schedule_night and b.sunset_night_palette
        night = dim and self.palette_hours(now)

        # 3. manual override expiry
        if self.mode == "manual" and self.manual_until and now >= self.manual_until:
            log.info("manual brightness override expired at sunrise")
            self._set_mode_internal("auto")

        # 4. sleep mode (1 Hz is plenty)
        mono = time.monotonic()
        if mono - self._sleep_at >= 1.0:
            self._sleep_at = mono
            self._update_sleep(now)

        # 5. target
        sl = cfg.display.sleep
        sleeping = st.face.mode == "sleep"
        screen_off = sl.screen_off or st.power.heat  # heat protection darkens the screen as screen-off sleep does
        dark = screen_off and not (st.face.peek_until and datetime.fromisoformat(st.face.peek_until) > now)
        floor = sl.backlight_percent if sl.backlight_percent is not None else cfg.display.backlight.min_percent
        self.controller.lo = 0 if sleeping and (dark or floor == 0) else cfg.display.backlight.min_percent
        forced: float | None = None
        ringing = st.alarms.ringing is not None and not st.alarms.ringing.snoozed_until and st.face.mode == "ringing"
        if st.alarms.light_wake_active:
            forced = 100
        elif ringing:
            # an alarm lights the screen as a tap does, so its time and how to snooze or stop it can be read at once
            # (dimly at night: the curve alone would leave it at the backlight minimum in a dark bedroom)
            forced = sl.wake_percent if (dim or st.display.sleep) else b.standby_wake_percent
        elif sleeping:
            forced = 0 if dark else floor
        elif st.face.mode == "standby" and (st.face.alarms_open or (st.face.wake_until and datetime.fromisoformat(st.face.wake_until) > now)):
            # a tap at night (or out of sleep mode) must not be a torch in the face; alarm management stays as readable
            # as a tap leaves the clock for as long as it is open
            forced = sl.wake_percent if (dim or st.display.sleep) else b.standby_wake_percent
        # cool mode's optional backlight cap; never on a ring or a light wake
        from ..power.service import cool_plan

        plan = cool_plan(self.ctx)
        cap = cfg.power.max_backlight_percent if plan and plan.cool and not ringing and not st.alarms.light_wake_active else None
        self.controller.hi = min(cfg.display.backlight.max_percent, cap) if cap else cfg.display.backlight.max_percent
        was_forced, self._forced = self._forced, forced is not None
        if forced is not None:
            self.controller.set_target(forced, mono)
        elif self.mode == "manual":
            self.controller.set_target(self.manual_percent, mono)
        elif self.sensor and self.lux is not None:
            if was_forced:
                self.controller.retarget(self.lux, mono)
            else:
                self.controller.target_from_lux(self.lux, mono)
            self._apply_sunset_cap(now, mono)
        else:
            # no sensor: the sun's height (dimmest from sunset), or the old step at sunset
            self.controller.set_target(self._fallback_level(now, schedule_night), mono)
            self._apply_sunset_cap(now, mono)

        applied = round(self.controller.step(mono))
        if applied != self._last_applied:
            self._last_applied = applied
            await self.backlight.set(applied)

        # 6. publish (throttled to 2 Hz unless something notable changed)
        d = st.display
        changed = d.night != night or d.brightness != applied or d.mode != self.mode or d.schedule_night != schedule_night \
            or d.sleep_screen_off != screen_off
        if changed or time.monotonic() - self._last_publish > 0.5:
            d.sleep_screen_off = screen_off
            self._last_publish = time.monotonic()
            d.lux = round(self.lux, 1) if self.lux is not None else None
            d.sun_elevation = self._elev if self.sensor is None else None
            d.sensor_note = self.sensor_note
            d.night = night
            d.schedule_night = schedule_night
            d.palette = "night" if night else cfg.display.theme
            d.brightness = applied
            d.target = int(self.controller.target)
            d.mode = self.mode  # type: ignore[assignment]
            d.manual_until = self.manual_until.isoformat(timespec="seconds") if self.manual_until else None
            d.layout = cfg.display.layout
            self.ctx.store.touch()

    # ---- sleep mode ----------------------------------------------------------
    def _sleep_settings(self) -> SleepSettings:
        c = self.ctx.config.display.sleep
        return SleepSettings(
            start_at_time=c.start_at_time, start=parse_hhmm(c.start), start_when_dark=c.start_when_dark, end_at_time=c.end_at_time,
            end=parse_hhmm(c.end), end_before_alarm=c.end_before_alarm, alarm_lead_minutes=c.alarm_lead_minutes, end_when_bright=c.end_when_bright,
            dark_lux=c.dark_lux, dark_after_s=c.dark_after_s, bright_lux=c.bright_lux, bright_after_s=c.bright_after_s,
        )

    def _next_wake(self) -> datetime | None:
        nxt = self.ctx.store.state.alarms.next
        if nxt is None:
            return None
        return datetime.fromisoformat(nxt.light_wake_at or nxt.at)

    def _update_sleep(self, now: datetime) -> None:
        st = self.ctx.store.state
        d = st.display
        s = self._sleep_settings()
        if not self.ctx.config.display.sleep.enabled:
            if self.sleep.asleep or self.sleep.room is not None:
                was = self.sleep.asleep
                self.sleep = SleepPlanner()  # turned off: forget the room and the schedule; it starts afresh when on
                if was:
                    self.sleep.events.append(("wake", "turned off"))
            asleep = False
        else:
            ringing = st.alarms.ringing is not None or st.alarms.light_wake_active
            asleep = self.sleep.update(s, now, self.lux if self.sensor else None, self._next_wake(), ringing)
        for what, why in self.sleep.events:
            log.info("sleep mode %s (%s)", "on" if what == "sleep" else "off", why)
            self.ctx.db.log_event("sleep_mode", on=what == "sleep", reason=why)
        self.sleep.events.clear()
        nxt_start = self.sleep.next_start(s, now) if d.sleep_enabled else None
        nxt_end = self.sleep.next_end(s, now, self._next_wake()) if d.sleep_enabled else None
        new = (asleep, self.sleep.reason if asleep else None, self.sleep.room,
               nxt_start.isoformat(timespec="seconds") if nxt_start else None, nxt_end.isoformat(timespec="seconds") if nxt_end else None)
        if new != (d.sleep, d.sleep_reason, d.room, d.sleep_next_start, d.sleep_next_end):
            d.sleep, d.sleep_reason, d.room, d.sleep_next_start, d.sleep_next_end = new
            self.ctx.store.touch()

    def manual_sleep(self, on: bool) -> None:
        """Sleep now / wake now (web UI). Going to sleep also drops a tap-wake and the open menu."""
        self.sleep.manual(on)
        if on:
            f = self.ctx.store.state.face
            f.wake_until, f.menu_open, f.menu_page, f.alarms_open = None, False, None, False
        self._update_sleep(self.ctx.store.now())
        self.ctx.store.touch()

    def _apply_sunset_cap(self, now: datetime, mono: float) -> None:
        b = self.ctx.config.display.brightness
        if not self._sun or b.post_sunset_cap_minutes <= 0:
            return
        sunset = self._sun["sunset"]
        if sunset <= now and (now - sunset).total_seconds() < b.post_sunset_cap_minutes * 60 and self.controller.target > b.post_sunset_cap_percent:
            self.controller.set_target(b.post_sunset_cap_percent, mono)

    # ---- API -------------------------------------------------------------
    def set_manual(self, percent: int) -> None:
        percent = max(1, min(100, int(percent)))
        self.manual_percent = percent
        self.ctx.db.set("display.manual_percent", percent)
        self._set_mode_internal("manual")

    def set_mode(self, mode: str) -> None:
        self._set_mode_internal(mode)

    def _set_mode_internal(self, mode: str) -> None:
        self.mode = mode
        if mode == "manual":
            if self.ctx.config.display.brightness.manual_override_until == "sunrise":
                lat, lon, _ = self.ctx.position()
                self.manual_until = next_sunrise(lat, lon, self.ctx.store.now(), self.ctx.store.tz, self.ctx.config.location.elevation_m)
            else:
                self.manual_until = None
        else:
            self.manual_until = None
        self.ctx.db.set("display.mode", mode)
        self.ctx.db.set("display.manual_until", self.manual_until.isoformat() if self.manual_until else None)
        st = self.ctx.store.state.display
        st.mode = mode  # type: ignore[assignment]
        st.manual_until = self.manual_until.isoformat(timespec="seconds") if self.manual_until else None
        self.ctx.store.touch()

    def sun(self) -> dict[str, str]:
        return {k: v.isoformat(timespec="seconds") for k, v in self._sun.items()}
