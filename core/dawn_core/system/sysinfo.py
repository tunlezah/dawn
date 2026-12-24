"""System status service: uptime, CPU temp, load, memory, heartbeat, watchdog."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import time
from pathlib import Path

from .. import __version__, tasks
from ..context import DawnContext
from ..services import Service
from ..tasks import spawn
from . import hw as hwmod

log = logging.getLogger("dawn.sysinfo")
HEARTBEAT_URL_EVERY_S = 300.0
REPO_DIR = str(Path(__file__).resolve().parents[3])


_notify: socket.socket | None = None


def sd_notify(msg: str) -> None:
    """Minimal sd_notify(3) without a dependency. Its socket is opened once and kept: one opened for each keepalive
    found no file to spare while connections held them all, and systemd's watchdog killed dawn-core (the sceptic,
    round Y)."""
    global _notify
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        if _notify is None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            s.connect(addr)
            _notify = s
        _notify.sendall(msg.encode())
    except OSError:
        if _notify is not None:  # (opened again at the next one)
            _notify.close()
            _notify = None


def watchdog_armed() -> bool:
    """systemd expects keepalives from this process (sd_watchdog_enabled(3): the unit has WatchdogSec, so it set
    WATCHDOG_USEC, and WATCHDOG_PID, when it is set, names this process)."""
    try:
        if int(os.environ.get("WATCHDOG_USEC", "0")) <= 0:
            return False
        pid = os.environ.get("WATCHDOG_PID")
        return pid is None or int(pid) == os.getpid()
    except ValueError:
        return False


def alarms_alive(ctx: DawnContext) -> bool:
    """The alarm engine is ticking and every loop that gates the watchdog (the state pump, the display loop, the face
    and timer ticks) is alive. The face's own backup alarm trusts this (`alarms.engine_alive`, `/api/health`)."""
    try:
        from ..alarms.service import AlarmService

        engine = ctx.svc(AlarmService).alive()
    except (ImportError, KeyError):
        engine = True
    return engine and not ctx.liveness.gating_dead()


def git_rev(repo: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", repo, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


# a stick that has just appeared: udev sets its permissions a moment after sysfs shows it
REPLUG_SETTLE_S = 2.0


class SysInfoService(Service):
    name = "sysinfo"

    def __init__(self, ctx: DawnContext):
        self.ctx = ctx
        self._task: asyncio.Task[None] | None = None
        self.hw = hwmod.HardwareInfo()
        self.booted = time.time()
        self._stall_logged = False
        self._watchdog_off_logged = False
        self._vcgencmd_at = 0.0
        self._pinged_at: float | None = None
        self._ping_task: asyncio.Task[None] | None = None
        self._sdr_id: tuple[str, ...] | None = None
        self._sdr_restart: asyncio.Task[None] | None = None

    async def start(self) -> None:
        cfg = self.ctx.config
        if self.ctx.sim:
            self.hw = hwmod.HardwareInfo(model="simulator", panel="hdmi", i2c_buses=[])
        else:
            self.hw = await asyncio.to_thread(hwmod.detect, cfg.display.panel, cfg.display.backlight.sysfs_path)
            self._sdr_id = hwmod.sdr_fingerprint(await asyncio.to_thread(hwmod.sdr_usb))
        st = self.ctx.store.state.system
        st.model = self.hw.model
        st.panel = self.hw.panel
        st.sdr_present = self.hw.sdr_present
        st.sdr_tuner = self.hw.sdr_tuner
        st.hostname = socket.gethostname()
        st.version = __version__
        st.git_rev = await asyncio.to_thread(lambda: git_rev(cfg.system.update_repo_dir) or git_rev(REPO_DIR))
        st.booted_at = self.ctx.store.iso()
        from .power import can_wake

        st.can_wake = can_wake(self.ctx)
        self.ctx.store.state.dab.sdr_present = self.hw.sdr_present
        self.ctx.store.state.dab.tuner = self.hw.sdr_tuner
        low = cfg.display.low_cpu
        self.ctx.store.state.display.low_cpu = (self.hw.low_power if low == "auto" else low == "on")
        self.ctx.refresh_settings_summary()
        sd_notify("READY=1")
        self._task = spawn(self._loop(), name="sysinfo")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        sd_notify("STOPPING=1")

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except Exception:  # noqa: BLE001
                log.exception("sysinfo tick failed")
            await asyncio.sleep(self.ctx.config.system.heartbeat_interval_s)

    async def _check_sdr(self, st) -> None:
        """Hot plug, from sysfs only (rtl_test would open the stick, and a welle-cli starting at that moment would find
        it taken). A stick that is swapped or replugged gets a fresh welle-cli: one left running when its stick went
        away keeps answering on its web port with no samples, so neither systemd nor the supervisor would restart it."""
        u = await asyncio.to_thread(hwmod.sdr_usb)
        ident = hwmod.sdr_fingerprint(u)
        if ident == self._sdr_id:
            return
        prev, self._sdr_id = self._sdr_id, ident
        present = u is not None
        log.info("SDR %s: %s", "plugged in" if present else "unplugged",
                 f"{u['manufacturer']} {u['product']} at {u['path']} (#{u['devnum']})" if u else (prev[0] if prev else "-"))
        # rtl_test's name was for the stick that was there at boot; welle-cli names the new one once it has it open
        tuner = hwmod.sdr_name(u["vidpid"], u.get("manufacturer", ""), u.get("product", "")) if u else None
        st.sdr_present, st.sdr_tuner = present, tuner
        self.ctx.store.state.dab.sdr_present = present
        self.ctx.store.state.dab.tuner = tuner
        if present and self.ctx.config.dab.enabled and not (self._sdr_restart and not self._sdr_restart.done()):
            self._sdr_restart = spawn(self._restart_dab_for_new_stick(), name="sdr-replug", owner="sysinfo")

    async def _restart_dab_for_new_stick(self) -> None:
        from ..dab.service import DabService  # dab imports system: keep the cycle out of module load

        await asyncio.sleep(REPLUG_SETTLE_S)  # let udev apply the plugdev permissions first
        try:
            dab = self.ctx.svc(DabService)
        except KeyError:
            return
        if dab.paused:
            return  # cool mode stopped the decoder: it opens the new stick when it starts again
        if not await dab.restart_welle(force=True, reason="replugged"):
            await asyncio.sleep(REPLUG_SETTLE_S * 3)  # restarted moments ago (forced restarts are 5 s apart): once more for this stick
            await dab.restart_welle(force=True, reason="replugged")

    def _alarms_alive(self) -> bool:
        return alarms_alive(self.ctx)

    def heartbeat_message(self, alive: bool) -> tuple[str, str]:
        """(status, msg) for the outside check-in: fail when the alarms are not alive or Diagnostics has a problem."""
        st = self.ctx.store.state
        nxt = st.alarms.next
        problems = st.diagnostics.fail
        msg = f"alarms_alive={'yes' if alive else 'no'}; next={nxt.at[:16] if nxt else 'none'}; problems={problems}; warnings={st.diagnostics.warn}"
        return ("ok" if alive and not problems else "fail"), msg

    def _heartbeat_url(self, alive: bool, now: float | None = None) -> None:
        url = self.ctx.config.system.heartbeat_url
        now = time.monotonic() if now is None else now
        if not url or (self._pinged_at is not None and now - self._pinged_at < HEARTBEAT_URL_EVERY_S):
            return
        if self._ping_task is not None and not self._ping_task.done():
            return
        self._pinged_at = now
        status, msg = self.heartbeat_message(alive)
        self._ping_task = spawn(self._ping(url, status, msg), name="heartbeat-url", owner="sysinfo")

    async def _ping(self, url: str, status: str, msg: str) -> None:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=10.0) as c:
                r = await c.get(url, params={"status": status, "msg": msg})
            if r.status_code >= 400:
                log.warning("heartbeat URL answered %s", r.status_code)
        except Exception as e:  # noqa: BLE001
            log.warning("heartbeat URL not reachable: %s", e)

    async def _tick(self) -> None:
        cfg = self.ctx.config
        st = self.ctx.store.state.system
        temp = hwmod._read(cfg.system.cpu_temp_path)
        st.cpu_temp_c = round(int(temp) / 1000, 1) if temp and temp.isdigit() else None
        up = hwmod._read("/proc/uptime")
        st.uptime_s = int(float(up.split()[0])) if up else int(time.time() - self.booted)
        try:
            st.load1 = round(os.getloadavg()[0], 2)
        except OSError:
            st.load1 = None
        mem = hwmod._read("/proc/meminfo") or ""
        tot = avail = None
        for line in mem.splitlines():
            if line.startswith("MemTotal:"):
                tot = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail = int(line.split()[1])
        if tot and avail is not None:
            st.mem_used_percent = round(100 * (1 - avail / tot), 1)
        if self.hw.is_pi:
            # under-voltage (bit 0x10000 since boot) is the first thing to check on a single 5 V supply,
            # and with a passive heatsink thermal throttling has to stay visible too
            th = hwmod.read_throttled_sysfs()
            if th is None:
                # no sysfs file: vcgencmd, every heartbeat (every 30 s in cool mode: it is a process each time)
                from ..power.service import cool_plan

                plan = cool_plan(self.ctx)
                now = time.monotonic()
                if plan and plan.cool and now - self._vcgencmd_at < 30:
                    th = st.throttled
                else:
                    self._vcgencmd_at = now
                    th = await asyncio.to_thread(hwmod.read_throttled, cfg.system.vcgencmd_binary)
            if th != st.throttled and th:
                log.warning("vcgencmd get_throttled=0x%x (%s)", th, ", ".join(hwmod.throttle_flags(th)))
            st.throttled = th
            st.throttle_flags = hwmod.throttle_flags(th)
        st.heartbeat_at = self.ctx.store.iso()
        st.task_failures = tasks.failures()
        # heartbeat file + systemd watchdog. The watchdog is only fed while the alarm engine ticks: an engine stuck
        # on something is a reason for systemd to restart dawn-core (a ring in progress carries on afterwards).
        try:
            (self.ctx.runtime_dir / "heartbeat").write_text(str(int(time.time())))
        except OSError:
            pass
        # the loops inside dawn-core: a dead or stale one is restarted (5 s, 30 s, 120 s apart); one that gates the
        # watchdog and is still dead after that holds the watchdog back, so systemd restarts dawn-core
        lv = self.ctx.liveness
        repairing = cfg.system.supervisor.enabled  # self-repair off: nothing is restarted, a dead gating loop starves the watchdog at once
        if repairing:
            await lv.repair()
        dead = lv.check()
        st.loops_dead = dead
        alive = self._alarms_alive()
        self.ctx.store.state.alarms.engine_alive = alive  # the face rings by itself when this stays false
        self._heartbeat_url(alive)
        given_up = lv.exhausted() if repairing else lv.gating_dead()
        feed = not given_up
        # Armed by systemd, the watchdog is fed whatever system.watchdog says: the installed unit has WatchdogSec=60,
        # and with the setting off systemd used to kill dawn-core, and a ringing alarm with it, every minute.
        armed = watchdog_armed()
        if armed and not cfg.system.watchdog and not self._watchdog_off_logged:
            self._watchdog_off_logged = True
            log.warning("system.watchdog is off, but dawn-core.service has WatchdogSec: the keepalives are sent all the same (without them systemd restarts dawn-core every minute). To run without a watchdog: sudo systemctl edit dawn-core, put WatchdogSec=0 under [Service], save, and sudo systemctl restart dawn-core (installs and updates leave that file as it is, unlike the unit).")
        if cfg.system.watchdog or armed:
            if feed:
                sd_notify("WATCHDOG=1")
                self._stall_logged = False
            elif not self._stall_logged:
                self._stall_logged = True
                log.error("%s stopped and could not be restarted; holding back the watchdog so systemd restarts dawn-core", ", ".join(given_up))
        if not self.ctx.sim:
            await self._check_sdr(st)
        self.ctx.store.touch()
