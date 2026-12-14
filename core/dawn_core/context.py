"""The DawnContext ties config, state, DB and services together.

It is created once in the FastAPI lifespan and attached to `app.state.ctx`.
Services receive the context so they can read config, mutate state and reach
each other through the registry.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from .config import ConfigManager, DawnConfig
from .db import Database
from .liveness import Liveness
from .services import ServiceRegistry
from .state import StateStore
from .system.datadir import data_away

log = logging.getLogger("dawn.ctx")


def is_sim() -> bool:
    return os.environ.get("DAWN_SIM", "") not in ("", "0", "false", "no")


class DawnContext:
    def __init__(self, cfg_mgr: ConfigManager):
        self.cfg_mgr = cfg_mgr
        self.sim = is_sim()
        self.store = StateStore(tz=self.config.general.timezone)
        self.data_dir = self._data_dir()
        # Dawn's data on a disk that /etc/fstab names and that is not mounted: a copy of the SD card's copy under it is
        # worked on, in the runtime directory (db/engine.py), and the face keeps its own memory of the next alarm
        # (alarms/service.py)
        self.data_away = data_away(self.data_dir)
        self.runtime_dir = self._runtime_dir()
        self.db = Database(self.data_dir / "dawn.db", away=self.data_away, work_dir=self._away_dir() if self.data_away else None)
        if self.db.mode == "rw":
            self._drop_away_copy()
        self.registry = ServiceRegistry()
        self.liveness = Liveness()  # the loops inside dawn-core (liveness.py); checked on every heartbeat
        self.last_activity = time.monotonic()  # someone used the clock (controls, a write to the API): cool mode waits
        self.store.on_beat = lambda: self.liveness.beat("state-pump")
        self.store.on_restart = lambda task: self.liveness.task("state-pump", task)
        self.ws_hub: Any = None  # api.ws.WsHub, set by the app (Diagnostics lists the connected clients)
        self.auth_secret: str | None = None  # sessions' secret while the database cannot be written (api/auth.py)
        self.store.state.system.sim = self.sim
        self.store.state.system.config_error = cfg_mgr.last_error  # a file that only partly validated at start
        self.store.state.system.storage_error = None if self.db.mode == "rw" else (self.db.open_error or "its database cannot be written")
        self.store.state.system.storage_lasts = None if self.db.mode == "rw" else self.db.keeps
        self.store.state.system.data_away = self.db.mode == "away"
        self.cfg_mgr.on_change(self._on_config)
        self.cfg_mgr.on_error(self._on_config_error)

    @property
    def config(self) -> DawnConfig:
        return self.cfg_mgr.config

    def _data_dir(self) -> Path:
        env = os.environ.get("DAWN_DATA_DIR")
        p = Path(env) if env else Path(self.config.general.data_dir)
        if self.sim and not env and not os.access(p.parent, os.W_OK):
            p = Path.cwd() / "var" / "dawn"
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            # (removed by hand, under a parent only root writes: the installer makes it) dawn-core runs all the same, on
            # an empty in-memory database (db/engine.py), and Diagnostics says why; it used to exit, and systemd to
            # start it again every 2 s, with no face
            log.error("cannot make the data directory %s: %s", p, e)
        return p

    def _runtime_dir(self) -> Path:
        env = os.environ.get("DAWN_RUNTIME_DIR")
        p = Path(env) if env else Path(self.config.general.runtime_dir)
        # systemd's RuntimeDirectory= on a Pi; otherwise one in the data directory, or a private temporary one when
        # dawn-core cannot write that either (a data directory that is root's, or missing)
        for q in (p, self.data_dir / "run"):
            try:
                q.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                log.warning("cannot use %s as the runtime directory: %s", q, e)
                continue
            if os.access(q, os.W_OK | os.X_OK):
                return q
            log.warning("cannot use %s as the runtime directory: not writable", q)
        q = Path(tempfile.mkdtemp(prefix="dawn-core-"))
        log.error("the runtime directory is %s", q)
        return q

    def _away_dir(self) -> Path:
        """Where the copy of the SD card's copy is worked on while Dawn's data disk is away: the runtime directory (in
        memory on a Pi, /run/dawn, kept until it restarts, and across restarts of dawn-core), not one in the data
        directory, which is the SD card's then; a private temporary directory in that case."""
        rt = self.runtime_dir.resolve()
        if rt == self.data_dir.resolve() or self.data_dir.resolve() in rt.parents:
            d = Path(tempfile.mkdtemp(prefix="dawn-core-away-"))
            log.error("the copy of Dawn's data is worked on in %s (the runtime directory is in the data directory)", d)
            return d
        return rt / "away"

    def _drop_away_copy(self) -> None:
        """Dawn's database in use again: the copy worked on while its disk was away goes, and what was changed on it
        with it, as every text says (the sceptic, round S: it was worked on again, the next time the disk was away in
        that boot, and a change made the first time was back)."""
        rt = self.runtime_dir.resolve()
        data = self.data_dir.resolve()
        if rt == data or data in rt.parents:
            return  # (the copy was never made here: _away_dir)
        away = rt / "away"
        if away.is_dir() and not away.is_symlink():
            shutil.rmtree(away, ignore_errors=True)
            log.info("the copy worked on while Dawn's data disk was away (%s) is gone: Dawn's database is in use again", away)

    def note_activity(self) -> None:
        """A touch, the controls, a change from the web: cool mode (power/) ends at once and waits idle_after_s."""
        self.last_activity = time.monotonic()

    def svc(self, cls: type) -> Any:
        return self.registry.get(cls)

    async def _on_config(self, old: DawnConfig, new: DawnConfig) -> None:
        if old.general.timezone != new.general.timezone:
            self.store.set_timezone(new.general.timezone)
        self.store.state.system.config_error = None
        self.refresh_settings_summary()
        await self.registry.notify_config(old, new)

    def _on_config_error(self, error: str | None) -> None:
        """A rejected reload shows under Diagnostics -> System until the file validates again."""
        self.store.state.system.config_error = error
        self.store.touch()

    def refresh_settings_summary(self) -> None:
        c = self.config
        st = self.store.state
        st.settings.timezone = c.general.timezone
        st.settings.holiday_region = c.holidays.region
        st.settings.holiday_scope = c.holidays.scope
        st.settings.name = c.general.name
        st.settings.clock_24h = c.display.clock_24h
        st.settings.theme = c.display.theme
        st.settings.auth_required = bool(c.web.auth.pin)
        st.display.layout = c.display.layout
        st.display.show_seconds = c.display.show_seconds
        st.display.ambient_after_s = c.display.ambient_after_s
        st.display.scene = c.display.scene
        st.display.sleep_enabled = c.display.sleep.enabled
        st.display.sleep_screen_off = c.display.sleep.screen_off
        st.display.sleep_jump_s = c.display.sleep.jump_every_s
        st.display.sleep_level = c.display.sleep.level_percent
        st.display.orbit = c.display.burn_in.pixel_orbit
        st.display.strip_autohide_s = c.display.burn_in.strip_autohide_s
        st.display.scene_daily = c.display.burn_in.scene_daily
        st.timers.sleep_choices = list(c.timers.sleep_choices_min)
        st.timers.nap_choices = list(c.timers.nap_choices_min)
        lat, lon, src = self.position()
        st.settings.latitude, st.settings.longitude, st.settings.location_source = lat, lon, src
        self.store.touch()

    def position(self) -> tuple[float, float, str]:
        """Current (lat, lon, source) preferring a GPS fix when configured."""
        g = self.store.state.time_sources.gps
        if self.config.location.prefer_gps and g.fix >= 2 and g.lat is not None and g.lon is not None:
            return g.lat, g.lon, "gps"
        return self.config.location.latitude, self.config.location.longitude, "config"
