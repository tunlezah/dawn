"""The microphone check: a USB microphone that hears whether a ringing alarm is in the room.

Everything else that watches a ring asks the software: is mpv playing, is its PipeWire stream running. An amplifier
without power, a speaker wire that came off and an output routed to nowhere all look fine to it. The microphone
listens to the room instead.

A ring that the software says is audible, at a volume the microphone was shown to hear, and that it does not hear
for `alarm_defaults.listen.after_s`, gets the GPIO buzzer beside its own sound; one it still does not hear after
that, or on a clock with no GPIO buzzer, goes to the backup tone (alarms/ringing.py). Nothing here can stop, quieten
or shorten a ring, and a microphone that is missing, busy, muted, unplugged in the night or never checked leaves the
ring exactly as it is without one.

It only counts for anything once it has been checked against the speaker (Diagnostics → Audio → Check the microphone):
the chime is played at `listen.min_volume` and has to come out well above the room's own noise. Rings are judged at
that volume or above, on the output the check was made on. A microphone that sent a ring to the backup tone and then
did not hear that either is no longer believed until it is checked again.

What it cannot know: it measures loudness and nothing else. Noise in the room that comes and goes by more than the
margin counts as "heard"; a programme much quieter than the chime of the check can count as "not heard".

Privacy: the samples are turned into one loudness figure per tenth of a second as they arrive, and dropped. No audio
is kept, written or sent, and no running level leaves this process. What is kept is the last check: when, on which
card and output, at what volume, how far above the room the chime was heard (`rise_db`) and how far it had to be
(`need_db`). Those are shown under Diagnostics and written to the event log; the two absolute levels behind them
stay in the database for the comparison during a ring and are not shown or put in a backup. The microphone is open
only while a ring sounds, for three seconds at a time while the next alarm is being prepared (the room's noise, to
compare with), and during the check.

Who can make it listen: whether it is used at all (`listen.enabled`) and on which card are set only in
/etc/dawn/config.yaml on the clock (config/policy.py). The check itself can be started from the control UI, so by
anything on the network that can reach it; it plays the chime at `min_volume` (never lower: it is refused where
`audio.max_volume` would not let it) and not more often than every CHECK_EVERY_S.

The capture is `arecord` straight on the card (ALSA), not a PipeWire source: PipeWire is one of the things that may
be what broke, and its default source can be anything (a phone on Bluetooth).
"""

from __future__ import annotations

import array
import asyncio
import logging
import math
import operator
import re
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..context import DawnContext

log = logging.getLogger("dawn.listen")

RATE = 16_000  # a piezo beeps at 2 to 4 kHz: 8 kHz sampling would not hear the upper ones
BLOCK = RATE // 10  # samples per loudness figure: a tenth of a second
LOW_DB = -120.0  # digital silence
DEAD_DB = -95.0  # below one bit of noise: no microphone's own hiss is this low, a muted or switched-off capture is
SILENT = "the microphone gives no signal (its capture is muted or switched off?)"
ERR_LIMIT = 256 * 1024  # an arecord that has said this much on stderr is stopped
RESTART_S = 10.0  # a capture that ended (unplugged, busy) is started again at most this often
SETTLE_S = 0.6  # a microphone's first moments are a pop and its gain settling
AMBIENT_S = 3.0  # how long the room is listened to for its own noise
AMBIENT_EVERY_S = 45.0  # ...and at most this often (an alarm's preparation comes round every 5 to 20 s)
AMBIENT_FRESH_S = 900.0  # a measurement of the room older than this is not used (the check's own is, instead)
CHECK_QUIET_S = 2.0
CHECK_START_S = 0.8  # the chime's player starting
CHECK_PLAY_S = 3.5
CHECK_HEADROOM_DB = 6.0  # the check wants this much more than `margin_db`: an alarm is not always as loud as the chime
NEAR_ALARM_S = 120.0  # no check this close to the next alarm
CHECK_EVERY_S = 20.0  # ...and no check this soon after the last one: the chime is not for playing in a loop
DB_RANGE = (-200.0, 200.0)  # a level in the record outside this was not written by the check
KEY = "alarms.listen"  # the last check, in the database
HELD_BACK = ("quiet_db", "heard_db")  # of that record, what Diagnostics is not given: how loud the room was


def level_db(data: bytes) -> float:
    """The loudness of a block of 16-bit little-endian samples, in dB below full scale. The block's mean is taken off
    first: a cheap USB microphone's DC offset is not sound, and would otherwise hide everything quieter than itself."""
    a = array.array("h")
    a.frombytes(data[: len(data) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    n = len(a)
    if not n:
        return LOW_DB
    mean = sum(a) / n
    power = sum(map(operator.mul, a, a)) / n - mean * mean
    if power < 1e-3:
        return LOW_DB
    return max(LOW_DB, 10.0 * math.log10(power / (32768.0 * 32768.0)))


@dataclass(frozen=True)
class Card:
    index: int
    id: str
    name: str
    usb: bool
    device: int = 0

    @property
    def key(self) -> str:
        """What a check is remembered under: another microphone has to be checked itself."""
        return f"{self.id}|{self.name}"

    @property
    def alsa(self) -> str:
        return f"plughw:{self.index},{self.device}"  # numbers only: nothing from a name reaches the command line


def _read(path: str) -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return ""


# /proc/asound/cards has two lines a card: ` 1 [Device         ]: USB-Audio - USB PnP Sound Device`, then an indented
# one with the long name. For a USB card both names are whatever the device says about itself, so only a line laid
# out exactly as the kernel prints a card's own is read ("%2i [%-15s]: %s - %s"): the number in two columns, the id
# filled to fifteen, and an id of the characters ALSA gives one. That is not proof against a device whose name holds
# a line break and the layout to the column; what such a line could do is name a card, which plugging in a device
# of that name does as well. Only the card's number ever reaches a command line (Card.alsa).
# /proc/asound/pcm ends a line that can record with `: capture <n>`.
CARD_LINE = re.compile(r"^([ \d]\d) \[(?=.{15}\])([A-Za-z0-9_-]{1,15}) *\]: (\S+) - (.*)$", re.M)
PCM_LINE = re.compile(r"^(\d{2})-(\d{2}): .*: capture \d+ *$", re.M)


def capture_cards(cards_text: str | None = None, pcm_text: str | None = None) -> list[Card]:
    """The sound cards that can record, from /proc/asound: USB ones first."""
    cards_text = _read("/proc/asound/cards") if cards_text is None else cards_text
    pcm_text = _read("/proc/asound/pcm") if pcm_text is None else pcm_text
    capture: dict[int, int] = {}
    for m in PCM_LINE.finditer(pcm_text):
        capture.setdefault(int(m.group(1)), int(m.group(2)))
    out = []
    for m in CARD_LINE.finditer(cards_text):
        idx = int(m.group(1))
        if idx in capture:
            driver, name = m.group(3), m.group(4).strip()
            out.append(Card(idx, m.group(2), name, "usb" in f"{driver} {name}".lower(), capture[idx]))
    return sorted(out, key=lambda c: (not c.usb, c.index))


def pick_card(cards: list[Card], want: str | None) -> Card | None:
    """The card named in the settings (its id or number); with none named, the first USB card that can record."""
    if want:
        return next((c for c in cards if want in (c.id, str(c.index))), None)
    return next((c for c in cards if c.usb), None)


class Capture:
    """`arecord` on one card, reduced to loudness as it is read. Nothing of the audio is kept."""

    def __init__(self, device: str, binary: str = "arecord"):
        self.device = device
        self.binary = binary
        self.problem: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._err_task: asyncio.Task[None] | None = None
        self._err = b""
        self._err_bytes = 0
        self._peak: float | None = None

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            self.binary, "-q", "-D", self.device, "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self._task = asyncio.create_task(self._read(self._proc), name="mic-levels")
        self._err_task = asyncio.create_task(self._errors(self._proc), name="mic-stderr")

    async def _errors(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(65536):
            self._err = (self._err + chunk)[-1024:]  # what arecord says (overruns too) must not fill the pipe
            self._err_bytes += len(chunk)
            if self._err_bytes > ERR_LIMIT:  # it does nothing but complain: not worth the processor
                self._err = b"arecord wrote nothing but errors"
                with suppress(ProcessLookupError):
                    proc.kill()
                return

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                lvl = level_db(await proc.stdout.readexactly(BLOCK * 2))
                self._peak = lvl if self._peak is None else max(self._peak, lvl)
        except asyncio.IncompleteReadError:
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), 2.0)
            await asyncio.sleep(0.05)  # what it said on the way out
            lines = self._err.decode(errors="ignore").strip().splitlines()
            self.problem = lines[-1].strip() if lines else f"arecord ended (exit {proc.returncode})"

    @property
    def alive(self) -> bool:
        return self._task is not None and not self._task.done()

    def take(self) -> float | None:
        """The loudest tenth of a second since the last take (None: nothing arrived)."""
        peak, self._peak = self._peak, None
        return peak

    async def stop(self) -> None:
        for t in (self._task, self._err_task):
            if t and not t.done():
                t.cancel()
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), 2.0)
        self._task = self._err_task = None


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def sane_record(rec: Any) -> dict[str, Any] | None:
    """The record of a check as check() writes it, or None. It comes back from the database, and what it holds
    decides whether a ring is judged: a record with a level that is no number, or a volume that is no volume, is
    treated as no check at all (check again) instead of being reasoned with."""
    if not isinstance(rec, dict):
        return None
    for key in ("quiet_db", "heard_db", "rise_db", "need_db"):
        v = rec.get(key)
        if v is not None and not (_number(v) and DB_RANGE[0] <= v <= DB_RANGE[1]):
            return None
    for key in ("volume", "ceiling"):
        v = rec.get(key)
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100):
            return None
    for key in ("card", "name", "sink", "at", "note", "dropped_at"):
        v = rec.get(key)
        if v is not None and not (isinstance(v, str) and len(v) <= 300):
            return None
    return rec


class Listener:
    def __init__(self, ctx: DawnContext, capture: Callable[[str], Any] | None = None, cards: Callable[[], list[Card]] | None = None):
        self.ctx = ctx
        self._make = capture or Capture
        self._cards = cards or capture_cards
        self._cap: Any = None
        self._owners: set[str] = set()
        self._retry_at = 0.0
        self._lock = asyncio.Lock()
        self.problem: str | None = None  # why the microphone cannot be listened to right now
        self._logged: str | None = None  # the problem last written to the log (once, not every ten seconds)
        self.busy = False  # the check is running
        self._held: tuple[int, bool] | None = None  # the volume and mute from before the check, while it has them changed
        self._overrun = False  # a ring started during the check
        self.ambient_db: float | None = None  # the room's own noise, as last measured ahead of an alarm
        self._ambient_at = 0.0
        self._record: dict[str, Any] | None = None
        self._record_read = False
        self._checked_at: float | None = None  # when the last check ended (time.monotonic)

    # ---- settings and what is known ------------------------------------------
    @property
    def cfg(self) -> Any:
        return self.ctx.config.alarm_defaults.listen

    def usable(self) -> bool:
        return bool(self.cfg.enabled) and not self.ctx.sim

    def card(self) -> Card | None:
        try:
            return pick_card(self._cards(), self.cfg.device)
        except Exception:  # noqa: BLE001
            log.exception("listing the sound cards failed")
            return None

    def record(self) -> dict[str, Any] | None:
        """The last check (None: never checked)."""
        if not self._record_read:
            try:
                rec = self.ctx.db.get(KEY)
                self._record = sane_record(rec)
                self._record_read = True
                if rec is not None and self._record is None:
                    log.warning("the stored microphone check is not one this version wrote: check the microphone again")
            except Exception:  # noqa: BLE001
                return None  # the database cannot answer: asked again next time
        return self._record

    def trusted(self) -> bool:
        """The microphone in use was checked against the speaker and heard it. Only then is a ring judged by it."""
        if not self.usable():
            return False
        rec = self.record()
        if not rec or not rec.get("ok"):
            return False
        card = self.card()
        return card is not None and rec.get("card") == card.key and not self.output_changed(rec)

    def _output(self) -> tuple[str | None, int]:
        """The output the alarm plays into and how far its volume may go: what a check holds for."""
        from ..audio.service import AudioService

        return self.ctx.svc(AudioService).output_name(), int(self.ctx.config.audio.output_ceiling_percent)

    def output_changed(self, rec: dict[str, Any]) -> bool:
        """The check was made on another output, or with a higher ceiling on the volume: what the microphone heard
        then says nothing about now."""
        try:
            sink, ceiling = self._output()
            return rec.get("sink") != sink or ceiling < int(rec.get("ceiling") or 0)
        except Exception:  # noqa: BLE001
            return True

    def silent(self, level: float) -> bool:
        """Digital silence from a microphone that had a hiss of its own when it was checked: muted or switched off
        since, and no judge of anything."""
        try:
            was = float((self.record() or {})["quiet_db"])
        except (KeyError, TypeError, ValueError, OverflowError):
            was = 0.0
        if level <= DEAD_DB < was:
            self.problem = SILENT
            return True
        if self.problem == SILENT:
            self.problem = None
        return False

    @staticmethod
    def _real(levels: list[float]) -> list[float]:
        """Without the moments of digital silence, where there are others: a dropout in the capture is not how quiet
        the room is. (All of them silent is a microphone with a noise gate, or a muted one: see silent().)"""
        return [x for x in levels if x > DEAD_DB] or levels

    def hand_over(self) -> tuple[int, bool] | None:
        """A ring is starting. If the check has the volume changed, the ring gets what it was before (and puts that
        back when it ends); the check is over and keeps no result."""
        if not self.busy:
            return None
        self._overrun = True
        held, self._held = self._held, None
        return held

    def judge_volume(self) -> int:
        """A ring is judged at this volume or above: what the check played at (or the setting, if that is higher)."""
        rec = self.record() or {}
        try:
            checked = int(rec.get("volume") or 0)
        except (TypeError, ValueError, OverflowError):
            checked = 0
        return max(int(self.cfg.min_volume), min(checked, 100))

    def floor_db(self) -> float | None:
        """The room's own noise to compare with: measured in the minutes before this alarm, else at the check."""
        if self.ambient_db is not None and time.monotonic() - self._ambient_at <= AMBIENT_FRESH_S:
            return self.ambient_db
        rec = self.record() or {}
        try:
            floor = float(rec["quiet_db"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        return floor if math.isfinite(floor) else None

    def _save(self, rec: dict[str, Any]) -> None:
        self._record, self._record_read = rec, True
        self.ctx.db.try_set(KEY, rec)

    def drop_trust(self, why: str) -> None:
        rec = dict(self.record() or {})
        if not rec.get("ok"):
            return
        rec.update(ok=False, note=why, dropped_at=self.ctx.store.iso())
        self._save(rec)
        log.error("the microphone is no longer believed: %s. Check it again under Diagnostics.", why)
        self.ctx.db.log_event("listen_distrust", reason=why)

    # ---- the capture ---------------------------------------------------------
    async def open(self, owner: str) -> bool:
        """Listen (for `owner`: several may at once). True when samples are arriving or about to."""
        async with self._lock:
            self._owners.add(owner)
            if self._cap is not None and self._cap.alive:
                return True
            if self._cap is not None:  # it ended: unplugged, or the card is busy
                self.problem = self._cap.problem or "the capture ended"
                with suppress(Exception):
                    await self._cap.stop()
                self._cap = None
                self._note()
            now = time.monotonic()
            if now < self._retry_at:
                return False
            self._retry_at = now + RESTART_S
            card = self.card()
            if card is None:
                self.problem = "no USB microphone found" if not self.cfg.device else f"no sound card {self.cfg.device!r} that can record"
                return False
            cap = self._make(card.alsa)
            try:
                await cap.start()
            except Exception as e:  # noqa: BLE001
                self.problem = f"arecord could not be started: {e}"
                self._note()
                return False
            self._cap = cap
            if self.problem != SILENT:  # that one is cleared by sound arriving, not by arecord starting
                self.problem = None
            return True

    def _note(self) -> None:
        """A problem goes to the log when it is new, not at every attempt (one every ten seconds of a ring)."""
        if self.problem != self._logged:
            self._logged = self.problem
            log.warning("microphone: %s", self.problem)

    async def close(self, owner: str) -> None:
        self._owners.discard(owner)  # before the lock: a close that is cancelled while it waits has still let go
        await asyncio.shield(self._close())  # ...and the capture is stopped all the same: no microphone left open

    async def _close(self) -> None:
        async with self._lock:
            if self._owners or self._cap is None:
                return
            cap, self._cap = self._cap, None
            self._retry_at = 0.0
            with suppress(Exception):
                await cap.stop()

    def take(self) -> float | None:
        """The loudest tenth of a second since the last take; None when nothing arrived (no judging by that)."""
        cap = self._cap
        if cap is None:
            return None
        try:
            return cap.take()
        except Exception:  # noqa: BLE001
            return None

    async def _collect(self, seconds: float, step: float = 0.25, *, check: bool = False) -> list[float]:
        out: list[float] = []
        for _ in range(max(1, round(seconds / step))):
            await asyncio.sleep(step)
            if check and self._overrun:
                break  # a ring started: the check is over
            lvl = self.take()
            if lvl is not None:
                out.append(lvl)
        return out

    def _something_playing(self) -> bool:
        from ..audio.service import AudioService

        try:
            return self.ctx.svc(AudioService).arbiter.active is not None
        except Exception:  # noqa: BLE001
            return True

    # ---- the room, ahead of an alarm -----------------------------------------
    async def sample_ambient(self) -> float | None:
        """Listen to the room for a few seconds while nothing plays, and remember its quietest moment: what a ring has
        to come out above. The quietest, so that a cough or a snore does not count as the room."""
        if self.ambient_db is not None and time.monotonic() - self._ambient_at < AMBIENT_EVERY_S:
            return None
        if not self.trusted() or self.busy or self.ctx.store.state.alarms.ringing is not None or self._something_playing():
            return None
        try:
            if not await self.open("ambient"):
                return None
            await asyncio.sleep(SETTLE_S)
            self.take()
            levels = await self._collect(AMBIENT_S)
            if self._something_playing() or self.ctx.store.state.alarms.ringing is not None:
                return None  # something started meanwhile: that was not the room alone
            if len(levels) < 4:
                return None
            quietest = min(self._real(levels))
            if self.silent(quietest):
                return None  # its capture is muted: that is not how quiet the room is
            self.ambient_db, self._ambient_at = round(quietest, 1), time.monotonic()
            return self.ambient_db
        finally:
            await self.close("ambient")

    # ---- the check -----------------------------------------------------------
    def _near_alarm(self) -> bool:
        """The next alarm, or a nap running out, is less than two minutes away."""
        from datetime import datetime

        st = self.ctx.store.state
        for at in (getattr(st.alarms.next, "at", None), getattr(st.timers.nap, "ends_at", None)):
            try:
                if at and (datetime.fromisoformat(at) - self.ctx.store.now()).total_seconds() < NEAR_ALARM_S:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def check(self) -> tuple[bool, str]:
        """Play the chime at `min_volume` and see whether the microphone hears it above the room. The result is kept:
        only a microphone that passed is listened to during a ring."""
        from ..audio.service import AudioService

        cfg = self.cfg
        if self.ctx.sim:
            return False, "The simulator has no microphone."
        if not cfg.enabled:
            return False, "Listening is off: set alarm_defaults.listen.enabled to true in /etc/dawn/config.yaml on the clock first."
        if self.busy:
            return False, "A check is running already."
        since = None if self._checked_at is None else time.monotonic() - self._checked_at
        if since is not None and since < CHECK_EVERY_S:
            return False, f"The microphone was checked a moment ago; check again in {max(1, math.ceil(CHECK_EVERY_S - since))} s."
        if int(cfg.min_volume) > int(self.ctx.config.audio.max_volume):
            # not played more quietly instead: a chime nobody hears would make the check a way to listen unnoticed
            return False, (f"The check plays its chime at alarm_defaults.listen.min_volume ({cfg.min_volume}), which is above audio.max_volume "
                           f"({self.ctx.config.audio.max_volume}). Raise the one or lower the other, then check again.")
        st = self.ctx.store.state.alarms
        if st.ringing is not None:
            return False, "An alarm is ringing."
        if self._near_alarm():
            return False, "An alarm or a nap rings within two minutes; check after it."
        audio = self.ctx.svc(AudioService)
        if audio.arbiter.active is not None:
            return False, "Something is playing; stop it first."
        card = self.card()
        if card is None:
            return False, ("No USB microphone found (/proc/asound/cards lists none that can record)." if not cfg.device
                           else f"No sound card {cfg.device!r} that can record (alarm_defaults.listen.device).")
        self.busy, self._overrun, self._held = True, False, None
        prev_volume, prev_muted = audio.volume, audio.muted
        volume = int(cfg.min_volume)
        ref = f"chime:{self.ctx.config.audio.default_chime}"
        quiet: list[float] = []
        heard: list[float] = []
        changed = False  # the volume was set for the check, and is to be put back
        try:
            self._retry_at = 0.0
            if not await self.open("check"):
                return False, f"The microphone ({card.name}) could not be opened: {self.problem}."
            await asyncio.sleep(SETTLE_S)
            self.take()
            quiet = await self._collect(CHECK_QUIET_S, check=True)
            if self._overrun:
                return False, "An alarm started during the check; check again after it."
            if not quiet:
                await self.open("check")  # notes why, if the capture ended
                return False, f"The microphone ({card.name}) gave no sound: {self.problem or 'nothing arrived from arecord'}."
            if self._overrun or st.ringing is not None or audio.arbiter.active is not None:
                return False, "Something started playing; try again."
            changed = True
            self._held = (prev_volume, prev_muted)  # a ring that starts from here on is handed these (hand_over)
            await audio.set_volume(volume, persist=False, overlay=False)
            await audio.play(ref, remember=False)
            await asyncio.sleep(CHECK_START_S)
            self.take()
            heard = await self._collect(CHECK_PLAY_S, check=True)
        finally:
            try:
                slot = audio.arbiter.slot("user")
                if slot and slot.source.ref == ref:
                    await audio.stop_level("user")
                # an alarm that began meanwhile keeps its own volume, and puts the one from before the check back
                if changed and not self._overrun and self.ctx.store.state.alarms.ringing is None:
                    await audio.set_volume(prev_volume, persist=False, overlay=False)
                    if prev_muted:
                        await audio.set_mute(True, overlay=False)
            except Exception:  # noqa: BLE001
                log.exception("putting the volume back after the microphone check failed")
            await self.close("check")
            self._checked_at = time.monotonic()
            overrun, self._overrun = self._overrun, False  # the flag is the check's own: nothing else may see it set
            self.busy, self._held = False, None
        if overrun or self.ctx.store.state.alarms.ringing is not None:
            return False, "An alarm started during the check; check again after it."
        if not heard:
            return False, f"The microphone ({card.name}) stopped giving sound during the check: {self.problem or 'nothing arrived'}."
        q, h = min(self._real(quiet)), max(heard)
        if h <= DEAD_DB:
            return False, (f"The microphone ({card.name}) gives only silence: its capture is muted or switched off "
                           "(alsamixer, F4, on that card). Nothing was changed.")
        rise, need = h - q, float(cfg.margin_db) + CHECK_HEADROOM_DB
        ok = rise >= need
        sink, ceiling = self._output()
        self._save({
            "ok": ok, "at": self.ctx.store.iso(), "card": card.key, "name": card.name, "volume": volume,
            "sink": sink, "ceiling": ceiling,
            "quiet_db": round(q, 1), "heard_db": round(h, 1), "rise_db": round(rise, 1), "need_db": round(need, 1),
            "note": None if ok else "it did not hear the chime well enough",
        })
        self.ctx.db.log_event("listen_check", ok=ok, card=card.name, volume=volume, rise_db=round(rise, 1), need_db=round(need, 1))
        if ok:
            return True, (f"{card.name} heard the chime {rise:.0f} dB above the room at volume {volume}. "
                          f"From now on a ring it cannot hear for {cfg.after_s} s has the GPIO buzzer join in, "
                          "and goes to the backup tone if it still hears nothing.")
        return False, (f"{card.name} heard the chime only {rise:.0f} dB above the room at volume {volume}; it needs {need:.0f} dB. "
                       "Move it nearer the speaker, or raise alarm_defaults.listen.min_volume, and check again. Until then rings are not judged by it.")

    # ---- for Diagnostics -----------------------------------------------------
    def status(self) -> dict[str, Any]:
        cfg = self.cfg
        card = self.card() if cfg.enabled and not self.ctx.sim else None
        rec = self.record()
        shown = {k: v for k, v in rec.items() if k not in HELD_BACK} if rec else None
        return {
            "enabled": bool(cfg.enabled), "sim": self.ctx.sim, "device": cfg.device,
            "card": card.name if card else None, "trusted": self.trusted(), "record": shown,
            "other_card": bool(rec and card and rec.get("card") != card.key),
            "other_output": bool(rec and rec.get("ok") and self.output_changed(rec)),
            "problem": self.problem, "after_s": cfg.after_s, "judge_volume": self.judge_volume(), "listening": bool(self._owners),
        }
