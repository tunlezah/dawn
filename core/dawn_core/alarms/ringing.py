"""A ring session: one alarm or nap ringing, with ramp, snooze, max ring, and a ladder of sounds.

The ladder is the alarm's own source, then the chime, then the backup tone (alarms/buzzer.py: beeps played
without mpv, plus an optional GPIO buzzer). Every rung is watched: when nothing has been heard within its time
(`fallback_after_s` from the ring for the source, `buzzer_after_s` for the chime), or what was heard stops for a
while, the next rung takes over. The backup tone is the last; on it the face beeps as well, since core's own
sound may not be getting out at all.

The sound starts in the background, so the ring shows at once and the alarm engine never waits for a DAB
station to tune. Snooze and stop can therefore arrive while a rung is still starting: every start carries an
epoch, and a start that was overtaken stands down instead of carrying on, so nothing rings on through a snooze
or after a stop.

Beside the ladder runs the ring's guard (`_guard`), once a second, for what the ladder cannot know because it only
asks the software. Nothing in it can stop, quieten, shorten or delay a ring:
  - the GPIO buzzer joins in while the ring's own sound carries on, when the pinned output is missing (the sound
    is going to whatever else there is) or there is no output at all, for two looks at the outputs in a row, and
    when nobody has answered for `alarm_defaults.buzzer.unanswered_after_minutes`;
  - on the backup tone, a GPIO buzzer whose pin could not be taken is tried again every few seconds;
  - with a checked microphone (alarms/listener.py), a rung the software calls audible that the microphone does not
    hear for `alarm_defaults.listen.after_s` has the GPIO buzzer join in; still unheard for as long again (or with
    no GPIO buzzer fitted), it gives way to the backup tone. That last step is the only one that swaps a sound for
    another (a louder one); it is not taken back for the rest of the ring.
A step of the guard that fails is logged and tried again; the ladder, the snooze and the hour's limit do not depend
on it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from typing import Any

from ..audio.arbiter import Slot
from ..audio.service import AudioService
from ..context import DawnContext
from ..state.ui import RingingInfo

log = logging.getLogger("dawn.ring")

TIERS = ("source", "chime", "buzzer")
TIER_NAMES = {"source": "alarm source", "chime": "chime", "buzzer": "backup tone"}
MIN_HEARD_S = {"source": 5.0, "chime": 3.0}  # a rung that was slow to start still gets this long to be heard
DROPOUT_S = {"source": 10.0, "chime": 5.0}  # audio that stops for this long has failed (DAB drops out briefly)
START_EXTRA_S = 10.0  # a rung still starting this long after its deadline is abandoned
DAB_RESTART_AFTER_S = 3.0
DAB_NOSYNC_RESTART_S = 20.0  # a decoder that answers but has had no sync this long, on a channel scanned good, is restarted
BUZZER_RETRY_S = 5.0
SAVE_EVERY_S = 30.0  # a ringing session is saved this often, so a restart knows it was still going
PIEZO_RETRY_S = 5.0  # a GPIO buzzer that should be beeping and is not is started again this often
OUTPUT_MISSING_S = 12.0  # the outputs are looked at every 10 s: two looks have to agree before the buzzer joins for it
MAX_RING_MINUTES = 60  # no ring goes on longer than this from its first sound, snoozes included


def heard_enough(after_s: int) -> int:
    """In how many of the last `after_s` seconds the microphone has to have heard a ring for it to count as heard:
    two of twenty. One loud second (a door, a cough, a car) is not the alarm; more than that would also catch a
    programme that pauses for ten seconds after a quiet stretch, which is no fault."""
    return max(2, after_s // 10)


def ring_limit_s(max_ring_minutes: int) -> float:
    """How long a ring may go on from its first sound: its own limit, never more than MAX_RING_MINUTES."""
    return 60.0 * max(1, min(int(max_ring_minutes), MAX_RING_MINUTES))


@dataclass
class RingRequest:
    kind: str  # alarm | nap | test
    label: str
    source: str
    volume: int
    ramp_seconds: int = 60
    ramp_start_percent: int = 10
    snooze_minutes: int = 9
    fallback_after_s: int = 15
    buzzer_after_s: int = 8
    max_ring_minutes: int = MAX_RING_MINUTES  # from the first sound, snoozes included
    chime: str = "gentle_bell"
    alarm_id: int | None = None
    occurrence: str | None = None
    start_tier: str = "source"  # a rung below the source when the alarm's preparation found it will not play
    start_reason: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> RingRequest:
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


class RingSession:
    def __init__(
        self,
        ctx: DawnContext,
        req: RingRequest,
        on_done: Callable[[RingSession, str], Awaitable[None] | None],
        *,
        buzzer: Any = None,
        persist: Callable[[dict[str, Any] | None, str], None] | None = None,
        listener: Any = None,
    ):
        self.ctx = ctx
        self.req = req
        self.on_done = on_done
        self.buzzer = buzzer
        self.listener = listener  # alarms/listener.py, or None: nothing listens to the room
        self.audio: AudioService = ctx.svc(AudioService)
        self.started_at = ctx.store.now()
        self.prev_volume = self.audio.volume
        self.prev_muted = self.audio.muted
        if listener is not None:
            with suppress(Exception):
                held = listener.hand_over()  # the microphone check had the volume changed: what it was before that
                if held:
                    self.prev_volume, self.prev_muted = int(held[0]), bool(held[1])
        self.tier = req.start_tier if req.start_tier in TIERS else "source"
        self.fallback_reason = req.start_reason
        self.audible: bool | None = None
        self.restarted_dab = False
        self.snooze_count = 0
        self.snoozed_until: datetime | None = None
        self._snooze_deadline: float | None = None  # monotonic; snoozed_until is derived from it when shown or saved
        self.ring_elapsed = 0.0  # time spent sounding (not snoozed); for the log
        self._end_deadline: float | None = None  # monotonic: the ring stops here, snoozed or not (set by start())
        self.active = False
        self.epoch = 0
        self._persist_cb = persist
        self._ramp_origin = time.monotonic()
        self._started = asyncio.Event()
        self._start_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._ramp_task: asyncio.Task[None] | None = None
        self._snooze_task: asyncio.Task[None] | None = None
        self._max_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._stopped = asyncio.Event()
        self._dab_task: asyncio.Task[None] | None = None
        self._trouble_logged: str | None = None
        # the guard (see the module docstring)
        self._guard_task: asyncio.Task[None] | None = None
        self.piezo_reason: str | None = None  # why the GPIO buzzer joined in beside the ring's own sound
        self._piezo_retry_at = 0.0
        self._sounding_since: float | None = None  # monotonic: since when it has sounded without a snooze
        self._output_missing_since: float | None = None
        self._floor: float | None = None  # the room's own noise this ring is compared with: as it was when it began
        self._mic_verdict: str | None = None  # the microphone never heard this ring: the GPIO buzzer rejoins after a snooze
        self._window: deque[bool] = deque()  # heard or not, for each of the last `after_s` seconds that were judged
        self._heard_own = False  # the microphone heard the ring's own sound since it last began to sound
        self._piezo_heard = False  # ...and the GPIO buzzer (for the log, once)
        self._listening = False  # the microphone is open for this ring
        self._listen_epoch = -1
        self._unheard_since: float | None = None  # monotonic: since when the software has called it audible and the microphone has not heard it
        self._mic_heard = False  # the microphone has heard this ring
        self._by_mic = False  # the microphone sent this ring to the backup tone...
        self._tone_heard = False  # ...and has heard that

    @property
    def fallback(self) -> bool:
        return self.tier != "source"

    @property
    def snoozed(self) -> bool:
        return self.snoozed_until is not None

    def _stale(self, epoch: int) -> bool:
        return self._stopping or epoch != self.epoch

    def _ref(self, tier: str) -> str:
        return {"source": self.req.source, "chime": f"chime:{self.req.chime}", "buzzer": "buzzer:"}[tier]

    def _resolved(self, tier: str) -> str:
        """The reference to play, with `last-played` looked up (a database that cannot answer leaves it as is)."""
        ref = self._ref(tier)
        try:
            return self.audio.resolve(ref)
        except Exception:  # noqa: BLE001
            return ref

    # ---- lifecycle -------------------------------------------------------
    async def start(self, *, snoozed_until: datetime | None = None) -> None:
        """Show the ring now and start its sound in the background. `snoozed_until` resumes a snoozed ring
        (after a restart of dawn-core): it stays quiet until then."""
        self.active = True
        # the hour counts from the first sound: a ring carried on after a restart has used up the time since then
        used = max(0.0, (self.ctx.store.now() - self.started_at).total_seconds())
        self._end_deadline = time.monotonic() + max(0.0, ring_limit_s(self.req.max_ring_minutes) - used)
        self.ctx.db.log_event("ring_start", ring_kind=self.req.kind, label=self.req.label, source=self.req.source, alarm_id=self.req.alarm_id, tier=self.tier)
        self._max_task = asyncio.create_task(self._max_ring(), name="ring-max")
        self._guard_task = asyncio.create_task(self._guard(), name="ring-guard")
        if self.tier != "source":
            log.warning("%s starts on the %s: %s", self.req.label, TIER_NAMES[self.tier], self.fallback_reason)
            self.ctx.db.log_event("ring_fallback", ring_kind=self.req.kind, label=self.req.label, reason=self.fallback_reason, source=self.req.source, tier=self.tier)
        now = self.ctx.store.now()
        if snoozed_until is not None and snoozed_until > now:
            self.snoozed_until = snoozed_until
            left = (snoozed_until - now).total_seconds()
            self._snooze_deadline = time.monotonic() + left
            self._snooze_task = asyncio.create_task(self._wake_from_snooze(left), name="ring-snooze")
            self._started.set()
            self._publish()
            self._persist()
            return
        self._ramp_origin = time.monotonic()
        self._go(self.tier)

    async def settled(self, timeout: float = 10.0) -> None:
        """Wait until the current rung has started (or failed to); for tests and callers that want the sound going."""
        deadline = time.monotonic() + timeout
        while True:
            evt = self._started
            await asyncio.wait_for(evt.wait(), max(0.01, deadline - time.monotonic()))
            if evt is self._started:
                return

    def _go(self, tier: str) -> None:
        """Start `tier` in the background; whatever was starting or watching before stands down."""
        self.epoch += 1
        self.tier = tier
        self.audible = None
        self._cancel_watch()
        self._started = asyncio.Event()
        self._start_task = asyncio.create_task(self._run(tier, self.epoch), name=f"ring-{tier}")
        self._publish()
        self._persist()

    async def _run(self, tier: str, epoch: int) -> None:
        t0 = time.monotonic()
        started = self._started
        reason: str | None
        try:
            reason = await asyncio.wait_for(self._start_tier(tier, epoch), self._wait(tier) + START_EXTRA_S)
        except TimeoutError:
            reason = "did not start in time"
        except Exception as e:  # noqa: BLE001
            expected = isinstance(e, (RuntimeError, ValueError, OSError))  # mpv missing, a deleted playlist...
            log.warning("%s: the %s could not start: %s", self.req.label, TIER_NAMES[tier], e, exc_info=not expected)
            reason = str(e) or type(e).__name__
        finally:
            started.set()
        if self._stale(epoch):
            return
        if reason is not None:
            self._climb(tier, reason, epoch)
            return
        self._ramp_task = asyncio.create_task(self._ramp(epoch), name="ring-ramp")
        self._watch_task = asyncio.create_task(self._watch(tier, epoch, t0), name="ring-watchdog")

    def _wait(self, tier: str) -> float:
        """How long a rung has to be heard, counted from when it began."""
        if tier == "source" and not self.req.source.startswith("chime:"):
            return float(self.req.fallback_after_s)
        return float(self.req.buzzer_after_s)

    async def _start_tier(self, tier: str, epoch: int) -> str | None:
        """Start `tier` at the alarm level. None when it is playing (or the start was overtaken), else why not."""
        await self._prepare_output(tier, epoch)
        if self._stale(epoch):
            return None
        ref = self._resolved(tier)
        if ref.startswith("dab:") and not self.ctx.store.state.dab.sdr_present:
            return "no SDR"
        try:
            slot = await self.audio.play(ref, level="alarm", remember=False)
        except Exception as e:
            if tier != "buzzer" or self.buzzer is None:
                raise
            log.error("%s: the backup tone could not go through the audio arbiter (%s); starting it directly", self.req.label, e)
            await self.buzzer.start()
            return None
        if self._stale(epoch):
            await self._stand_down(slot)
            return None
        if slot.state == "error":
            return slot.source.error or "source failed"
        return None

    async def _stand_down(self, slot: Slot) -> None:
        """A start that a snooze or a stop overtook: do not leave its sound playing."""
        if self.audio.arbiter.slot("alarm") is not slot:
            return  # a newer start owns the alarm level now
        if self._stopping:
            await self.audio.stop_level("alarm")
        elif self.snoozed and slot.state in ("playing", "starting", "ducked"):
            await self.audio.arbiter.pause_level("alarm")

    async def _prepare_output(self, tier: str, epoch: int) -> None:
        """Unmute and set the starting volume. Best effort: a backend that cannot do it must not stop the sound."""
        try:
            await self.audio.ensure_unmuted()
            if not self._stale(epoch):
                await self.audio.set_volume(self._ramp_level(tier), persist=False, overlay=False)
        except Exception:  # noqa: BLE001
            log.exception("could not set the alarm volume")

    def _climb(self, tier: str, reason: str, epoch: int) -> None:
        i = TIERS.index(tier)
        nxt = TIERS[min(i + 1, len(TIERS) - 1)]
        if nxt == "chime" and self._resolved("source").startswith("chime:"):
            nxt = "buzzer"  # the source was a chime already: the same player will not do better
        if nxt == tier:
            log.error("%s: the backup tone did not start (%s); trying again", self.req.label, reason)
            self._start_task = asyncio.create_task(self._retry(tier, epoch), name="ring-retry")
            return
        log.warning("%s: %s on the %s; switching to the %s", self.req.label, reason, TIER_NAMES[tier], TIER_NAMES[nxt])
        self.ctx.db.log_event("ring_fallback", ring_kind=self.req.kind, label=self.req.label, reason=reason, source=self.req.source, tier=nxt, from_tier=tier)
        self.fallback_reason = reason
        self._go(nxt)

    async def _retry(self, tier: str, epoch: int) -> None:
        await asyncio.sleep(BUZZER_RETRY_S)
        if not self._stale(epoch):
            self._go(tier)

    def _ramp_level(self, tier: str) -> int:
        """The ramp counts from the ring (or the end of a snooze), so it carries on across rungs; the backup tone
        goes straight to the alarm's volume."""
        target = self.req.volume
        if tier == "buzzer" or self.req.ramp_seconds <= 0:
            return target
        start = min(target, max(1, self.req.ramp_start_percent))
        frac = min(1.0, (time.monotonic() - self._ramp_origin) / self.req.ramp_seconds)
        return round(start + (target - start) * frac)

    async def _ramp(self, epoch: int) -> None:
        """Raise the volume to the alarm's over ramp_seconds. A change by hand while it ramps ends it: the knob wins.
        Only a hand counts (the knob, the face, the web: `AudioService.hand_changes`); a change by another part of
        core (a sleep timer's fade ending as the alarm starts, a lowered maximum) is stepped over at the next step.
        A step the backend refuses is tried again at the next one, so the ramp never stalls at its quiet start."""
        hand = self.audio.hand_changes
        while not self._stale(epoch):
            if self.audio.hand_changes != hand:
                log.info("%s: volume changed by hand to %s; the ramp stops", self.req.label, self.audio.volume)
                return
            done = self.tier == "buzzer" or self.req.ramp_seconds <= 0 or time.monotonic() - self._ramp_origin >= self.req.ramp_seconds
            v = self._ramp_level(self.tier)
            if v != self.audio.volume:
                try:
                    await self.audio.set_volume(v, persist=False, overlay=False)
                except Exception as e:  # noqa: BLE001
                    self._trouble("setting the volume", e)
                    done = False  # try the next step
            if done:
                return
            await asyncio.sleep(0.5)

    async def _watch(self, tier: str, epoch: int, t0: float) -> None:
        """Climb a rung when nothing has been heard by the deadline, or what was heard stops for a while. Nothing
        here may end the watch early: a check that fails counts as silence, so the ladder still climbs."""
        deadline = max(t0 + self._wait(tier), time.monotonic() + MIN_HEARD_S.get(tier, 3.0))
        heard = False
        silent_since: float | None = None
        while True:
            await asyncio.sleep(1.0)
            if self._stale(epoch):
                return
            try:
                flowing = await self.audio.level_flowing("alarm")
            except Exception as e:  # noqa: BLE001
                self._trouble("checking for sound", e)
                flowing = False
            if self._stale(epoch):
                return
            now = time.monotonic()
            if flowing:
                heard, silent_since = True, None
                self._set_audible(True)
                continue
            if tier == "buzzer":
                self._set_audible(False)  # nothing above it: it keeps trying the next player, and the face beeps
                if self.buzzer is not None and not self.buzzer.active:
                    log.error("%s: the backup tone stopped; starting it again", self.req.label)
                    self._go("buzzer")
                    return
                continue
            if (tier == "source" and not self.restarted_dab and now - t0 >= DAB_RESTART_AFTER_S
                    and (self._dab_task is None or self._dab_task.done()) and self._resolved(tier).startswith("dab:")):
                # in the background: a `systemctl restart` of a wedged welle-cli can take a minute and a half
                self._dab_task = asyncio.create_task(self._restart_dab_if_dead(), name="ring-dab-restart")
            if not heard:
                if now >= deadline:
                    self._set_audible(False)
                    self._climb(tier, f"no audio after {now - t0:.0f} s", epoch)
                    return
            else:
                silent_since = silent_since or now
                if now - silent_since >= DROPOUT_S[tier]:
                    self._set_audible(False)
                    self._climb(tier, f"audio stopped for {now - silent_since:.0f} s", epoch)
                    return

    def _trouble(self, what: str, e: BaseException) -> None:
        msg = f"{what}: {e}"
        if msg != self._trouble_logged:
            self._trouble_logged = msg
            log.warning("%s: %s failed (%s); carrying on", self.req.label, what, e)

    async def _restart_dab_if_dead(self) -> None:
        """Once per ring: restart welle-cli when it does not answer, or when it answers but has had no sync for
        DAB_NOSYNC_RESTART_S on a channel a scan found good (a stick that stopped delivering samples). In the background
        and best effort: the ladder climbs to the chime on its own timing whatever happens here."""
        try:
            from ..dab.service import DabService

            dab = self.ctx.svc(DabService)
            if not await dab.healthy():
                self.restarted_dab = True
                log.warning("DAB not healthy during ring; restarting welle-cli once")
                await dab.restart_welle(reason="alarm")
                return
            for _ in range(int(DAB_NOSYNC_RESTART_S - DAB_RESTART_AFTER_S)):
                if dab.live_sync or not self.active or self.snoozed or self.restarted_dab:
                    return
                await asyncio.sleep(1.0)
            if not dab.live_sync and self.active and not self.restarted_dab and dab.channel_known_good():
                self.restarted_dab = True
                log.warning("DAB answers but has had no sync for %.0f s during the ring; restarting welle-cli once", DAB_NOSYNC_RESTART_S)
                await dab.restart_welle(reason="alarm")
        except Exception:  # noqa: BLE001
            log.exception("dab restart attempt failed")

    def _set_audible(self, value: bool) -> None:
        if self.audible != value:
            self.audible = value
            self._publish()

    async def _max_ring(self) -> None:
        """Stops the ring at its limit from the first sound (an hour at most), snoozed or not: a snooze never carries
        it past the end. On the monotonic clock, so a clock step cannot stretch or cut it. Also saves the ring every
        SAVE_EVERY_S, so a restart knows it was still going."""
        saved = time.monotonic()
        while self._end_deadline is None or time.monotonic() < self._end_deadline:
            await asyncio.sleep(max(0.05, min(1.0, (self._end_deadline or 0.0) - time.monotonic())))
            if self.snoozed_until is None:
                self.ring_elapsed += 1.0
            if time.monotonic() - saved >= SAVE_EVERY_S:
                saved = time.monotonic()
                self._persist()
        mins = round(ring_limit_s(self.req.max_ring_minutes) / 60)
        log.warning("%s: %d min since it first rang (%d snoozes, %.0f min sounding); stopping", self.req.label, mins, self.snooze_count, self.ring_elapsed / 60)
        await self.stop("max_ring")

    def ends_at(self) -> datetime:
        """When the ring stops, as a wall-clock time (derived from the monotonic deadline)."""
        if self._end_deadline is None:
            return self.started_at + timedelta(seconds=ring_limit_s(self.req.max_ring_minutes))
        return self.ctx.store.now() + timedelta(seconds=max(0.0, self._end_deadline - time.monotonic()))

    # ---- the guard: what can only add sound ------------------------------
    async def _guard(self) -> None:
        """Once a second for as long as the ring lasts. Nothing here may end it: a step that fails is logged once
        and tried again the next second."""
        while not self._stopping:
            await asyncio.sleep(1.0)
            if self._stopping:
                return
            try:
                await self._guard_step(time.monotonic())
            except Exception as e:  # noqa: BLE001
                self._trouble("the ring's guard", e)

    async def _guard_step(self, now: float) -> None:
        if self.snoozed:
            # quiet until the snooze ends; what made the buzzer join is looked at afresh then
            self._sounding_since = self._output_missing_since = None
            if self.piezo_reason is not None:
                self.piezo_reason = None
                self._publish()
            await self._stop_listening()
            return
        if self._sounding_since is None:
            self._sounding_since = now
            if self._mic_verdict is not None and self.piezo_reason is None and self.tier != "buzzer" and self._piezo_fitted():
                # ringing on after a snooze: a speaker the microphone could not hear is not waited on a second time
                self._piezo_join(self._mic_verdict)
        self._piezo_step(now)
        await self._listen_step(now)

    def _piezo_step(self, now: float) -> None:
        b = self.buzzer
        if b is None or getattr(b, "piezo_pin", None) is None or b.piezo_pin() is None:
            return  # no GPIO buzzer fitted
        if self.piezo_reason is None:
            why = self._piezo_due(now)
            if why is not None:
                self._piezo_join(why)
        # on the backup tone it belongs to the rung; otherwise only once it has joined
        if (self.piezo_reason is not None or self.tier == "buzzer") and not b.gpio.beeping and now >= self._piezo_retry_at:
            self._piezo_retry_at = now + PIEZO_RETRY_S
            if self.tier == "buzzer" and not b.active:
                return  # the tone itself is not started yet (or stopped): its start brings the buzzer with it
            b.piezo_on()

    def _piezo_fitted(self) -> bool:
        b = self.buzzer
        return b is not None and getattr(b, "piezo_pin", None) is not None and b.piezo_pin() is not None

    def _piezo_join(self, why: str) -> None:
        """The GPIO buzzer beeps beside the ring's own sound from the next step on (and is tried again every few
        seconds if its pin cannot be taken), until a snooze or the stop."""
        self.piezo_reason = why
        log.warning("%s: %s; the GPIO buzzer joins in", self.req.label, why)
        self.ctx.db.log_event("ring_piezo", ring_kind=self.req.kind, label=self.req.label, reason=why, tier=self.tier)
        self._piezo_retry_at = 0.0
        self._publish()

    def _piezo_due(self, now: float) -> str | None:
        """Why the GPIO buzzer should join in now, or None."""
        if self.tier != "buzzer":
            # two looks in a row that found no output (or not the pinned one), and 12 s: one failed pw-dump is neither
            # (the audio service looks every 2 s while it is missing, so the second look is never far)
            looks = self.audio.missing_looks
            no_output = not self.audio.has_output()
            if looks >= 1 and (no_output or self.audio.pinned_missing()):
                since = self._output_missing_since = self._output_missing_since or now
                if looks >= 2 and now - since >= OUTPUT_MISSING_S:
                    return "no audio output" if no_output else f"the pinned output ({self.ctx.config.audio.pinned_sink}) is missing"
            else:
                self._output_missing_since = None
        minutes = self.ctx.config.alarm_defaults.buzzer.unanswered_after_minutes
        if minutes > 0 and self._sounding_since is not None and now - self._sounding_since >= minutes * 60:
            return f"nobody answered for {minutes} min"
        return None

    async def _listen_step(self, now: float) -> None:
        li = self.listener
        if li is None or li.busy or not li.trusted() or self.req.volume < li.judge_volume():
            # nothing to judge by (no checked microphone), or this ring never gets as loud as the check was
            await self._stop_listening()
            return
        self._listening = True
        if not await li.open("ring"):
            self._forget_heard()
            return
        if self.epoch != self._listen_epoch:  # another rung, or the same one started again: count afresh
            self._listen_epoch, self._heard_own = self.epoch, False
            self._forget_heard()
            li.take()
            return
        level = li.take()
        if self._floor is None:
            self._floor = li.floor_db()  # kept for the whole ring: a measurement going stale during it changes nothing
        floor = self._floor
        if level is None or floor is None or li.silent(level):
            self._forget_heard()  # nothing arrived this second, or the microphone is muted: no judging by that
            return
        cfg = self.ctx.config.alarm_defaults.listen
        heard = level >= floor + cfg.margin_db
        b = self.buzzer
        if self.tier == "buzzer":
            if b is None or not (b.sounding or b.gpio.beeping):
                self._unheard_since = None
                return
            if heard:
                self._tone_heard, self._unheard_since = True, None
                return
            if self._unheard_since is None:
                self._unheard_since = now
            if self._by_mic and not self._tone_heard and now - self._unheard_since >= cfg.after_s:
                # it sent the ring here and does not hear this either: the microphone is what is wrong (moved, fallen
                # behind the bed), or nothing at all can sound; either way it is no judge until checked again
                self._by_mic = False
                li.drop_trust("it sent an alarm to the backup tone and did not hear that either")
            return
        # the alarm's source or the chime: only while the software calls it audible, at a volume the check covered
        if self.audible is not True or self.audio.muted or self.audio.volume < li.judge_volume():
            self._forget_heard()
            return
        if heard:
            if b is not None and b.gpio.beeping:
                if not self._piezo_heard:
                    self._piezo_heard = True
                    log.info("%s: the microphone hears the GPIO buzzer", self.req.label)
            else:
                self._heard_own = True
                if not self._mic_heard:
                    self._mic_heard = True
                    log.info("%s: the microphone hears it", self.req.label)
        # Heard in too few of the last `after_s` seconds (one of twenty), not "in none of them": a door, a cough or
        # one car in the street must not count as the alarm. A chime, speech and the buzzer's beeps are heard in most.
        after = int(cfg.after_s)
        self._window.append(heard)
        while len(self._window) > after:
            self._window.popleft()
        if len(self._window) >= after:
            n = sum(self._window)
            if n < heard_enough(after):
                self._unheard(f"the microphone heard {'nothing' if n == 0 else 'almost nothing'} for {after} s", now)

    def _forget_heard(self) -> None:
        self._unheard_since = None
        self._window.clear()

    def _unheard(self, reason: str, now: float) -> None:
        """The microphone's verdict on a ring the software calls audible. First the GPIO buzzer, beside the sound
        there is: if it is the microphone that is wrong, nothing was taken away. A ring it still does not hear after
        that (or one whose GPIO buzzer is not there to beep) goes to the backup tone."""
        if self._stopping or self.snoozed:
            return
        self._forget_heard()  # listen afresh: with the buzzer, that is what should be heard now
        b = self.buzzer
        if self._piezo_fitted() and self.piezo_reason is None:
            if not self._heard_own:
                # not heard once since it began to sound: after a snooze the buzzer is back without another wait.
                # (Heard and then lost may be a soft passage: that is judged afresh after a snooze.)
                self._mic_verdict = reason
            self._piezo_join(reason)
            self._piezo_step(now)  # beeping now, not a second from now
            if b.gpio.beeping:
                return
            # its pin cannot be taken: nothing to wait another `after_s` for
        self._to_backup(reason)

    def _to_backup(self, reason: str) -> None:
        """To the backup tone (and with it the GPIO buzzer and the face's beep), not to the chime: that would come
        out of the same speaker the microphone cannot hear. This is the one thing the microphone can take away: the
        alarm's own sound, which it has not heard for at least `after_s`, for the tone's own players."""
        if self._stopping or self.snoozed or self.tier == "buzzer":
            return
        log.warning("%s: %s on the %s; switching to the %s", self.req.label, reason, TIER_NAMES[self.tier], TIER_NAMES["buzzer"])
        self.ctx.db.log_event("ring_fallback", ring_kind=self.req.kind, label=self.req.label, reason=reason, source=self.req.source,
                              tier="buzzer", from_tier=self.tier, by="microphone")
        self.fallback_reason = reason
        self._by_mic, self._tone_heard = True, False
        self._go("buzzer")

    def _quiet_piezo(self) -> None:
        """The GPIO buzzer off at once (a snooze, the stop): the rest of the buzzer follows when the audio has let go."""
        b = self.buzzer
        if b is None:
            return
        with suppress(Exception):
            b.piezo_off()

    async def _stop_listening(self) -> None:
        if self._listening and self.listener is not None:
            self._listening = False
            self._forget_heard()
            with suppress(Exception):
                await self.listener.close("ring")

    # ---- snooze ----------------------------------------------------------
    async def snooze(self) -> bool:
        if not self.active or self.snoozed_until is not None:
            return False
        self.snooze_count += 1
        self.snoozed_until = self.ctx.store.now() + timedelta(minutes=self.req.snooze_minutes)
        self._snooze_deadline = time.monotonic() + self.req.snooze_minutes * 60
        self.epoch += 1  # a rung still starting stands down; the watchdog and the ramp stop
        self._cancel_watch()
        self.audible = None
        self._snooze_task = asyncio.create_task(self._wake_from_snooze(self.req.snooze_minutes * 60), name="ring-snooze")
        self._publish()  # the face reacts now, even if the audio takes a moment to let go
        self._quiet_piezo()
        self._persist()
        self.ctx.db.log_event("ring_snooze", ring_kind=self.req.kind, label=self.req.label, count=self.snooze_count, until=self.snoozed_until.isoformat())
        try:
            await self.audio.arbiter.pause_level("alarm")
        except Exception:  # noqa: BLE001
            log.exception("pausing the alarm for the snooze failed; stopping its sound instead")
            with suppress(Exception):
                await self.audio.stop_level("alarm")
        if self.buzzer is not None:
            await self.buzzer.stop()
        return True

    async def _wake_from_snooze(self, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        self._ring_again("snooze over")

    async def wake_now(self, why: str) -> bool:
        """End a snooze early (a nap timer running out while the alarm is snoozed)."""
        if not self.active or self.snoozed_until is None:
            return False
        if self._snooze_task and not self._snooze_task.done():
            self._snooze_task.cancel()
        self._ring_again(why)
        return True

    def _ring_again(self, why: str) -> None:
        if not self.active or self._stopping:
            return
        self.snoozed_until = None
        self._snooze_deadline = None
        self._ramp_origin = time.monotonic()  # the ramp starts again
        self.ctx.db.log_event("ring_resume", ring_kind=self.req.kind, label=self.req.label, reason=why)
        self._go(self.tier)

    # ---- stop ------------------------------------------------------------
    async def stop(self, reason: str = "user", *, forget: bool = True) -> None:
        """End the ring. `forget=False` (dawn-core shutting down) keeps it saved, so the restart carries on with it.
        A second call waits for the first to finish: a ring that replaces this one must not start before this one
        has let go of the alarm level and put the volume and mute back, or that would land on the new ring."""
        if self._stopping:
            await self._stopped.wait()
            return
        self._stopping = True
        try:
            self.active = False
            self.epoch += 1
            self._cancel_watch()
            for t in (self._snooze_task, self._max_task, self._guard_task):
                if t and not t.done() and t is not asyncio.current_task():
                    t.cancel()
            # the face first: tearing the audio down can wait for a DAB tune that is still under way
            self.ctx.store.state.alarms.ringing = None
            self.ctx.store.touch()
            self._quiet_piezo()
            if forget and self._persist_cb and self.req.kind != "test":
                self._persist_cb(None, self.started_at.isoformat())
            try:
                await self.audio.stop_level("alarm")
            except Exception:  # noqa: BLE001
                log.exception("stopping the alarm's sound failed")
            if self.buzzer is not None:
                with suppress(Exception):
                    await self.buzzer.stop()
            if self.listener is not None:
                self._listening = False
                with suppress(Exception):
                    await self.listener.close("ring")
            try:
                await self.audio.set_volume(self.prev_volume, overlay=False)
                if self.prev_muted:
                    await self.audio.set_mute(True, overlay=False)
            except Exception:  # noqa: BLE001
                log.exception("restoring the volume after the alarm failed")
            self.ctx.db.log_event("ring_stop", ring_kind=self.req.kind, label=self.req.label, reason=reason, snoozes=self.snooze_count, fallback=self.fallback, tier=self.tier)
        finally:
            self._stopped.set()
        r = self.on_done(self, reason)
        if asyncio.iscoroutine(r):
            await r

    def _cancel_watch(self) -> None:
        """The watchdog and the ramp; a rung that is still starting is left to notice the epoch and stand down
        (cancelling it could orphan an mpv that is coming up)."""
        for t in (self._watch_task, self._ramp_task):
            if t and not t.done() and t is not asyncio.current_task():
                t.cancel()
        self._watch_task = self._ramp_task = None

    # ---- state -----------------------------------------------------------
    def _derive_snooze(self) -> None:
        """A snooze is a duration and runs on the monotonic clock; the wall-clock time shown and saved follows from it,
        so a clock step (chrony at boot) cannot make the face show the wrong end."""
        if self._snooze_deadline is not None and self.snoozed_until is not None:
            self.snoozed_until = self.ctx.store.now() + timedelta(seconds=max(0.0, self._snooze_deadline - time.monotonic()))

    def on_clock_step(self) -> None:
        """The wall clock jumped (ClockWatch): show and save the snooze's end as it now is."""
        self._publish()
        self._persist()

    def snapshot(self) -> dict[str, Any]:
        """What a restart of dawn-core needs to carry on with this ring."""
        self._derive_snooze()
        return {
            "req": asdict(self.req), "started_at": self.started_at.isoformat(), "snooze_count": self.snooze_count,
            "snoozed_until": self.snoozed_until.isoformat() if self.snoozed_until else None, "tier": self.tier,
            "fallback_reason": self.fallback_reason, "prev_volume": self.prev_volume, "prev_muted": self.prev_muted,
            "ring_elapsed": self.ring_elapsed, "saved_at": self.ctx.store.iso(),
        }

    def _persist(self) -> None:
        if self._persist_cb and self.req.kind != "test" and not self._stopping:
            self._persist_cb(self.snapshot(), self.started_at.isoformat())

    def _publish(self) -> None:
        if self._stopping:
            return  # a stopped ring never comes back on the face
        self._derive_snooze()
        ends = self.ends_at()
        self.ctx.store.state.alarms.ringing = RingingInfo(
            kind="nap" if self.req.kind == "nap" else "alarm",
            alarm_id=self.req.alarm_id,
            occurrence=self.req.occurrence,
            test=self.req.kind == "test",
            label=self.req.label,
            started_at=self.started_at.isoformat(timespec="seconds"),
            snoozed_until=self.snoozed_until.isoformat(timespec="seconds") if self.snoozed_until else None,
            snooze_count=self.snooze_count,
            source=self._ref(self.tier),
            fallback=self.fallback,
            tier=self.tier,  # type: ignore[arg-type]
            fallback_reason=self.fallback_reason if self.fallback else None,
            audible=self.audible,
            face_beep=self.tier == "buzzer" and self.snoozed_until is None,
            piezo=self.piezo_reason if self.snoozed_until is None else None,
            volume_target=self.req.volume,
            ends_at=ends.isoformat(timespec="seconds"),
        )
        self.ctx.store.touch()
