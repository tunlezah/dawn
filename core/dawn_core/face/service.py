"""FaceService: derives the face mode from the rest of the state and owns the
face-only bits (menu, alarm management, wake timer, messages, shutdown countdown, setup info)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from ..context import DawnContext
from ..services import Service
from ..state.ui import FaceMessage, UIState
from ..tasks import spawn

log = logging.getLogger("dawn.face")

PEEK_S = 10  # screen-off sleep: how long a tap shows the sleep clock


class FaceService(Service):
    name = "face"

    def __init__(self, ctx: DawnContext):
        self.ctx = ctx
        self._task: asyncio.Task[None] | None = None
        self._menu_opened_at: datetime | None = None
        self._alarms_seen_at: datetime | None = None  # alarm management: the last touch or turn of the knob on it
        self._setup_opened_at: datetime | None = None
        self._demo_mode: str | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():  # start() may be tried again after a failure
            if self._task is None:
                self.ctx.store.subscribe(self._on_state)
            self._task = spawn(self._tick(), name="face-tick")
        self.ctx.liveness.register("face-tick", max_age_s=15, gates_watchdog=True, restart=self.restart_loop)
        self.ctx.liveness.task("face-tick", self._task)
        self.recompute()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    # ---- derived mode ----------------------------------------------------
    def _on_state(self, _s: UIState) -> None:
        self.recompute()

    def recompute(self) -> None:
        st = self.ctx.store.state
        f = st.face
        now = self.ctx.store.now()
        if self._demo_mode:
            mode = self._demo_mode
        elif st.alarms.ringing is not None:
            mode = "ringing"
        elif st.alarms.light_wake_active:
            mode = "lightwake"
        elif self._heat_dark(now):
            mode = "sleep"  # heat protection: the screen dark whatever was on it; a tap shows it, an alarm lights it
        elif st.timers.nap is not None and st.audio.active_source == "none":
            mode = "countdown"
        elif st.audio.active_source != "none":
            mode = "playing"
        elif st.timers.nap is not None:
            mode = "countdown"
        elif st.system.network.hotspot_active and f.setup is not None and (not st.system.network.wifi_configured or f.setup_open):
            # A box that was never set up shows how to set it up. One with a saved network that has lost it (a
            # router rebooting at 3 am) keeps its clock, or its sleep clock, with a small "No Wi-Fi" chip: a
            # full-screen white QR code all night is worse than the problem; the chip opens this screen.
            mode = "setup"
        elif f.message is not None and (f.message.until is None or datetime.fromisoformat(f.message.until) > now):
            mode = "message"
        elif st.display.sleep and not f.menu_open and not f.alarms_open and not (f.wake_until and datetime.fromisoformat(f.wake_until) > now):
            mode = "sleep"  # sleep mode is Standby with the clock alone; a tap wakes the full face for standby_wake_s
        else:
            mode = "standby"
        if mode != f.mode:
            f.mode = mode  # type: ignore[assignment]
            if mode == "ringing":
                f.menu_open = False
            self.ctx.store.touch()

    def _heat_dark(self, now: datetime) -> bool:
        st = self.ctx.store.state
        f = st.face
        if not st.power.heat or f.menu_open or f.alarms_open or (f.wake_until and datetime.fromisoformat(f.wake_until) > now):
            return False
        # a message stays readable (the power-off warning among them)
        return not (f.message is not None and (f.message.until is None or datetime.fromisoformat(f.message.until) > now))

    async def restart_loop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = spawn(self._tick(), name="face-tick")
        self.ctx.liveness.task("face-tick", self._task)

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(1)
            self.ctx.liveness.beat("face-tick")
            try:
                self._expire()
            except Exception:  # noqa: BLE001
                log.exception("face tick")

    def _expire(self) -> None:
        st = self.ctx.store.state
        f = st.face
        now = self.ctx.store.now()
        changed = False
        if f.menu_open and self._menu_opened_at and (now - self._menu_opened_at).total_seconds() > self.ctx.config.inputs.touch_menu_timeout_s:
            f.menu_open, f.menu_page = False, None
            changed = True
        if f.wake_until and datetime.fromisoformat(f.wake_until) <= now:
            f.wake_until = None
            changed = True
        if f.peek_until and datetime.fromisoformat(f.peek_until) <= now:
            f.peek_until = None
            changed = True
        if f.message and f.message.until and datetime.fromisoformat(f.message.until) <= now:
            f.message = None
            changed = True
        if f.alarms_open:
            if st.alarms.ringing is not None or self._alarms_seen_at is None:
                # an alarm rings over it (the ring has the screen and the controls): its time starts again afterwards,
                # so whoever was editing when it rang comes back to what they were doing
                self._alarms_seen_at = now
            elif (now - self._alarms_seen_at).total_seconds() > self.ctx.config.inputs.alarms_timeout_s:
                f.alarms_open = False  # left open and forgotten: the clock comes back (anything unsaved is dropped)
                self._alarms_seen_at = None
                changed = True
        if f.setup_open and (not st.system.network.hotspot_active or (self._setup_opened_at and (now - self._setup_opened_at).total_seconds() > self.ctx.config.inputs.touch_menu_timeout_s)):
            f.setup_open = False
            changed = True
        if changed:
            self.ctx.store.touch()
        self.recompute()

    # ---- actions ---------------------------------------------------------
    def wake(self, seconds: int | None = None) -> None:
        secs = seconds or self.ctx.config.inputs.standby_wake_s
        until = self.ctx.store.now() + timedelta(seconds=secs)
        self.ctx.store.state.face.wake_until = until.isoformat(timespec="seconds")
        self.ctx.store.touch()

    def touch(self) -> None:
        """Touch while not ringing: open the minimal menu (and wake the display)."""
        f = self.ctx.store.state.face
        if f.alarms_open:
            self.alarms_activity()  # the face handles touches on alarm management itself; this only keeps it open
            return
        if f.mode == "message":
            self.dismiss_message()
            return
        if f.mode == "setup" and f.setup_open:
            self.open_setup(False)  # opened from the chip: a tap puts the clock back
            return
        if f.mode == "sleep":
            now = self.ctx.store.now()
            dark = self.ctx.config.display.sleep.screen_off or self.ctx.store.state.power.heat
            if dark and not (f.peek_until and datetime.fromisoformat(f.peek_until) > now):
                # a dark screen: the first tap shows the sleep clock for a few seconds, the next wakes the face
                f.peek_until = (now + timedelta(seconds=PEEK_S)).isoformat(timespec="seconds")
                self.ctx.store.touch()
                return
            f.peek_until = None
            self.wake()  # the first tap only wakes the face (dimly at night); the next one opens the menu
            self.recompute()
            return
        self.wake()
        if f.menu_open:
            f.menu_open, f.menu_page = False, None
        else:
            f.menu_open, f.menu_page = True, None
            self._menu_opened_at = self.ctx.store.now()
        self.ctx.store.touch()

    def open_menu(self, page: str | None = None) -> None:
        f = self.ctx.store.state.face
        f.menu_open, f.menu_page = True, page or None
        f.alarms_open = False  # one sheet at a time (the knob's hold opens the nap picker only when alarms are not open)
        self._menu_opened_at = self.ctx.store.now()
        self.wake()
        self.ctx.store.touch()

    def set_menu(self, open_: bool, page: str | None = None) -> None:
        f = self.ctx.store.state.face
        f.menu_open = open_
        f.menu_page = page or None
        if open_:
            self._menu_opened_at = self.ctx.store.now()
            f.alarms_open = False  # one sheet at a time
        self.ctx.store.touch()

    def menu_activity(self) -> bool:
        """Re-arm the menu auto-close timer: the face reports a finger on the sheet (a drag on the
        volume slider, a tap on a tile) so the menu never closes under someone's hand."""
        f = self.ctx.store.state.face
        if not f.menu_open:
            return False
        self._menu_opened_at = self.ctx.store.now()
        self.wake()
        return True

    def open_alarms(self, open_: bool = True) -> bool:
        """Alarm management on the face (the menu's Alarms tile), or back to the clock. Closing it leaves the face as it
        was: the mode underneath (standby, playing...) never changed. Not opened over a ringing alarm."""
        f = self.ctx.store.state.face
        if open_ and self.ctx.store.state.alarms.ringing is not None:
            return False
        f.alarms_open = open_
        self._alarms_seen_at = self.ctx.store.now() if open_ else None
        if open_:
            f.menu_open, f.menu_page = False, None
            self.wake()
        self.ctx.store.touch()
        self.recompute()
        return True

    def alarms_activity(self) -> bool:
        """A touch or a turn of the knob on alarm management: hold it open (and the screen awake)."""
        f = self.ctx.store.state.face
        if not f.alarms_open:
            return False
        self._alarms_seen_at = self.ctx.store.now()
        self.wake()
        return True

    def open_setup(self, open_: bool = True) -> bool:
        """Show (or close) the full Setup screen from the face's "No Wi-Fi" chip. Only while the hotspot is up."""
        f = self.ctx.store.state.face
        if open_ and not (self.ctx.store.state.system.network.hotspot_active and f.setup is not None):
            return False
        f.setup_open = open_
        self._setup_opened_at = self.ctx.store.now() if open_ else None
        if open_:
            f.menu_open, f.menu_page = False, None
            f.alarms_open = False
            self.wake()
        self.ctx.store.touch()
        self.recompute()
        return True

    def toast(self, title: str, body: str = "", level: str = "info", seconds: int | None = 8) -> None:
        until = (self.ctx.store.now() + timedelta(seconds=seconds)).isoformat(timespec="seconds") if seconds else None
        self.ctx.store.state.face.message = FaceMessage(title=title, body=body, level=level, until=until)  # type: ignore[arg-type]
        self.ctx.store.touch()
        self.recompute()

    def dismiss_message(self) -> None:
        self.ctx.store.state.face.message = None
        self.ctx.store.touch()
        self.recompute()

    def set_shutdown_countdown(self, seconds: int | None) -> None:
        self.ctx.store.state.face.shutdown_countdown = seconds
        self.ctx.store.touch()

    def set_demo(self, mode: str | None) -> None:
        """Force a face mode (screenshots/tests)."""
        self._demo_mode = mode
        self.recompute()
