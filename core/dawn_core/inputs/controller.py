"""Control semantics. Never ambiguous:

Big button  short: ringing -> stop; playing -> standby; standby -> wake face 20 s
            hold 3 s: safe shutdown with on-screen countdown, except while ringing: then any press,
            short or long, stops the alarm (a sleepy hand must not power the clock off, nor have a
            slightly long press do nothing)
Encoder     rotate: volume; push while ringing: snooze; push otherwise: next preset
            hold: nap-timer picker on the face; while ringing: snooze, like a push
            alarm management open on the face (and nothing ringing): rotate moves through it (or changes the
            value being set), push selects, hold goes back; a ring takes the knob back at once
Touch       ringing: snooze (whole screen); otherwise: face menu
Snooze and stop are never on the same control.

The encoder and button are optional. The face's menu sheet carries the same jobs by touch:
a volume slider, and a Standby tile that sends button_down / button_up so a tap is the
button's short press and a 3 s hold is the same shutdown countdown. While ringing the face
holds 2 s to stop (tap = snooze), so snooze and stop stay on different gestures.
"""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger("dawn.inputs")


class Actions:
    """What the controller can do; implemented by InputService over the other services."""

    async def is_ringing(self) -> bool: ...
    async def is_playing(self) -> bool: ...
    async def stop_ringing(self) -> None: ...
    async def snooze(self) -> None: ...
    async def standby(self) -> None: ...
    async def wake_face(self) -> None: ...
    async def volume_step(self, direction: int) -> None: ...
    async def next_preset(self) -> None: ...
    async def open_nap_picker(self) -> None: ...
    async def touch(self) -> None: ...
    async def face_nav(self, action: str, steps: int = 0) -> bool:
        """Hand an encoder action to alarm management on the face ("turn" with steps, "press", "back"). False when it
        is not open or no face is there to take it: the knob then does its usual job."""
        return False

    async def shutdown_countdown(self, seconds_left: int | None) -> None: ...
    async def shutdown(self) -> None: ...


class InputController:
    def __init__(self, actions: Actions, long_press_s: float = 3.0):
        self.a = actions
        self.long_press_s = long_press_s
        self._hold_task: asyncio.Task[None] | None = None
        self._held_fired = False
        self._countdown_shown = False
        self._ring_press = False  # the button went down while ringing: its release stops the alarm

    async def handle(self, event: str) -> None:
        try:
            await self._handle(event)
        except Exception:  # noqa: BLE001
            log.exception("input %s failed", event)

    async def volume_turn(self, steps: int) -> None:
        """Several encoder detents at once (InputService adds up the ones that queued): one volume change."""
        try:
            await self.a.volume_step(steps)
        except Exception:  # noqa: BLE001
            log.exception("volume change of %+d steps failed", steps)

    async def turn(self, steps: int) -> None:
        """Encoder detents: they move through alarm management when it is open on the face, else the volume. While
        an alarm rings the knob is the volume, whatever was open."""
        try:
            if not await self.a.is_ringing() and await self.a.face_nav("turn", steps):
                return
            await self.a.volume_step(steps)
        except Exception:  # noqa: BLE001
            log.exception("encoder turn of %+d steps failed", steps)

    async def _nav(self, action: str) -> bool:
        """Push or hold for alarm management, never while ringing (snooze comes first)."""
        return not await self.a.is_ringing() and await self.a.face_nav(action)

    async def _handle(self, event: str) -> None:
        if event == "encoder_cw":
            await self.turn(+1)
        elif event == "encoder_ccw":
            await self.turn(-1)
        elif event == "encoder_push":
            if await self.a.is_ringing():
                await self.a.snooze()
            elif not await self._nav("press"):
                await self.a.next_preset()
        elif event == "encoder_long":
            if await self.a.is_ringing():
                await self.a.snooze()
            elif not await self._nav("back"):
                await self.a.open_nap_picker()
        elif event == "button_down":
            self._held_fired = False
            self._countdown_shown = False
            self._cancel_hold()
            self._ring_press = await self.a.is_ringing()
            if not self._ring_press:  # while ringing there is no shutdown countdown
                self._hold_task = asyncio.create_task(self._hold_countdown())
        elif event == "button_up":
            fired, shown, ring_press = self._held_fired, self._countdown_shown, self._ring_press
            self._ring_press = False
            self._cancel_hold()
            await self.a.shutdown_countdown(None)
            if ring_press:
                await self.a.stop_ringing()
            elif not fired and not shown:
                await self.button_short()
            # released while the countdown was showing: cancelled, nothing else happens
        elif event == "button_short":
            await self.button_short()
        elif event == "button_long":
            if await self.a.is_ringing():
                await self.a.stop_ringing()
            else:
                await self.a.shutdown()
        elif event == "touch":
            if await self.a.is_ringing():
                await self.a.snooze()
            else:
                await self.a.touch()
        else:
            log.debug("ignoring unknown input %s", event)

    async def button_short(self) -> None:
        if await self.a.is_ringing():
            await self.a.stop_ringing()
        elif await self.a.is_playing():
            await self.a.standby()
        else:
            await self.a.wake_face()

    async def _hold_countdown(self) -> None:
        try:
            # show the countdown after half a second so a short press never flashes it
            await asyncio.sleep(0.5)
            self._countdown_shown = True
            remaining = self.long_press_s - 0.5
            while remaining > 0:
                await self.a.shutdown_countdown(int(remaining + 0.999))
                await asyncio.sleep(min(1.0, remaining))
                remaining -= 1.0
            self._held_fired = True
            await self.a.shutdown_countdown(0)
            if await self.a.is_ringing():
                return  # an alarm started during the hold: never power off under a ringing alarm
            await self.a.shutdown()
        except asyncio.CancelledError:
            pass

    def _cancel_hold(self) -> None:
        if self._hold_task and not self._hold_task.done():
            self._hold_task.cancel()
        self._hold_task = None
