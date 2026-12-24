"""AlarmService: alarm storage, the 1 Hz engine tick, firing, light-wake, preparation, ringing.

The engine is written so that an alarm rings even when other things are broken:
- Every write it makes (the occurrence it handled, a spent skip, a once-alarm switching itself off) takes effect
  in memory first and is then saved best-effort, so a database that has gone read-only (a failing SD card) or a
  full disk cannot keep an alarm from ringing, nor make it ring twice.
- Each alarm is evaluated on its own: one malformed row (a hand edit, a foreign backup) is logged and skipped
  instead of stopping every other alarm. If the alarms cannot be read at all, the last copy read is used.
- Firing never waits for the sound: the ring shows at once and its sound starts in the background
  (alarms/ringing.py), so the tick keeps its 1 Hz pace and the watchdog can trust it (`last_tick`).
- A ring in progress is saved, so a restart of dawn-core (a crash, the systemd watchdog, an update) carries on
  with it, ringing or still snoozed, instead of silently dropping it.
- In the minutes before each alarm (`alarm_defaults.prepare_minutes`) its sound is made ready: the alarm's
  players are started, a DAB station is tuned and in sync, scans are held off, and what will not play is known
  in advance, so the ring starts on a rung that works instead of waiting in silence.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlmodel import select

from ..audio.service import AudioService
from ..audio.sources import source_problem
from ..config import DawnConfig
from ..context import DawnContext
from ..db.models import AlarmRow
from ..services import Service
from ..state.ui import AlarmPrep, AlarmSummary, AwayChange, NextAlarm
from ..tasks import spawn
from ..texts import ALARMS_TEXT, text_of, too_much
from .buzzer import Buzzer, BuzzerSource
from .holidays import HolidayCalendar
from .listener import Listener
from .ringing import MAX_RING_MINUTES, RingRequest, RingSession, ring_limit_s
from .scheduler import AlarmSpec, due_occurrence, next_occurrence, parse_stamp
from .schemas import AlarmIn, AlarmOut

log = logging.getLogger("dawn.alarms")
ROWS_FRESH_S = 30.0  # alarms and the leave date are read again at least this often (every write re-reads at once)

PREP_EVERY_S = 20.0  # re-check a prepared alarm this often
PREP_RETRY_S = 5.0  # and this often while something is not ready
PREP_FRESH_S = 60.0  # a check older than this does not decide where a ring starts
PREP_TIMEOUT_S = 150.0  # a check still running after this (a decoder restart that never returns) is given up on
AMBIENT_TIMEOUT_S = 8.0  # the microphone's few seconds of the room, at the end of a check, may not hold the next check up
RESUME_MAX_AGE = timedelta(hours=4)  # a saved ring older than this is not carried on after a restart


class RingBusy(RuntimeError):
    """A test ring was asked for while an alarm rings."""


# the most alarms Dawn keeps: more is no clock's, and each is looked at every second (security review, round X: 10,000
# restored in one request kept dawn-core busy for minutes, its health unanswered; backup.restore_backup holds to it too)
MAX_ALARMS = 100


class TooManyAlarms(RuntimeError):
    """A new alarm past MAX_ALARMS, or alarms whose texts together would be past texts.ALARMS_TEXT."""


class AlarmConflict(RuntimeError):
    """A change was made against a version of the alarm that is no longer the stored one (someone else changed it)."""

    def __init__(self, row: AlarmRow):
        super().__init__(f"alarm {row.id} was changed meanwhile")
        self.row = row


def parse_days(days: str | None) -> list[int]:
    """The stored "0,1,2" form, ignoring anything that is not a weekday number."""
    out = []
    for x in (days or "").split(","):
        x = x.strip()
        if x.isdigit() and 0 <= int(x) <= 6:
            out.append(int(x))
    return sorted(set(out))


def _later(a: str | None, b: str | None, tz: Any) -> str | None:
    """The later of two ISO stamps (a malformed one loses; one without a zone counts as local time)."""
    if not a or not b:
        return a or b
    try:
        da = parse_stamp(a, tz)
    except ValueError:
        return b
    try:
        return a if da >= parse_stamp(b, tz) else b
    except ValueError:
        return a


def alarm_version(row: AlarmRow) -> str:
    """A fingerprint of an alarm's settings (the AlarmIn fields as stored), for If-Match on PUT and DELETE. Only what a
    person sets counts: the engine's bookkeeping (the occurrence it handled) does not make an edit stale, while a
    one-off alarm switching itself off, or a skip being used, does."""
    data: dict[str, Any] = {k: getattr(row, k, None) for k in AlarmIn.model_fields}
    data["days"] = parse_days(row.days)
    blob = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _check_version(row: AlarmRow, expect: str | None) -> None:
    if expect is not None and alarm_version(row) != expect:
        raise AlarmConflict(row)


def source_family(ref: str) -> str | None:
    """The player family a source reference plays through (None for sources without a player)."""
    scheme = ref.partition(":")[0]
    return {"dab": "dab", "chime": "chime", "url": "media", "playlist": "media"}.get(scheme)


def _created(row: AlarmRow) -> str | None:
    """When the alarm was made, as said to the face (NextAlarm.created, AwayChange.created): with its id it names the alarm,
    which an id alone does not (SQLite gives an id again)."""
    c = getattr(row, "created_at", None)
    if c is None:
        return None
    return c.isoformat() if hasattr(c, "isoformat") else str(c)


def _away_read(f: Path) -> tuple[dict[int, tuple[str | None, str | None]], set[int]] | None:
    """What away-alarms.json keeps (the alarms the SD card's copy had, and which of them the person changed), or None
    when there is none, or none this dawn-core can read: it is then made again from the copy as it is now, and a change
    made before is not known (the face still rings that alarm, as it would with none). Round U kept the occurrence
    alone ({id: at}): read as that, with no time of making (security review, round V: such a file was taken for no
    alarm at all, and kept, so after an update in that boot no change was told to the face)."""
    try:
        kept = json.loads(f.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("cannot read which alarms the SD card's copy had (%s): made again from the copy as it is now", e)
        return None

    def entry(v: object) -> tuple[str | None, str | None]:
        if v is None or isinstance(v, str):  # (round U's)
            return v or None, None
        if isinstance(v, list) and len(v) == 2 and all(x is None or isinstance(x, str) for x in v):
            return v[0] or None, v[1] or None
        raise ValueError(f"an alarm kept as {v!r:.40}")

    try:
        base = {int(k): entry(v) for k, v in kept["base"].items()}
        changed = {int(i) for i in kept.get("changed") or []}
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as e:  # (Infinity: security review, round W)
        log.warning("which alarms the SD card's copy had is not kept as this dawn-core keeps it (%s): made again from the copy "
                    "as it is now", e)
        return None
    return base, changed & base.keys()


class AlarmService(Service):
    name = "alarms"

    def __init__(self, ctx: DawnContext):
        self.ctx = ctx
        self.ring: RingSession | None = None
        self.buzzer = Buzzer(ctx)
        self.listener = Listener(ctx)  # the microphone check (off unless alarm_defaults.listen.enabled)
        self._task: asyncio.Task[None] | None = None
        self._calendars: dict[tuple[str, str], HolidayCalendar] = {}
        self._light_wake_alarm: int | None = None
        self._light_wake_occurrence: str | None = None  # occurrence ISO currently being lit
        self._light_wake_dismissed: str | None = None  # occurrence ISO
        self._last_summary: Any = None
        # what the engine changed but the database may not have taken (see the module docstring)
        self._handled: dict[int, str] = {}  # alarm id -> latest occurrence handled
        self._away_ids: dict[int, tuple[str | None, str | None]] | None = None  # Dawn's data disk away: the copy's alarms (_away_base)
        self._away_changed: set[int] = set()  # ... and those of them the person has changed since
        self._away_said = False  # (that they could not be told, logged once)
        self._pulled: dict[int, str] = {}  # alarm id -> a stored stamp from a fast clock, to be ignored
        self._disabled: set[int] = set()  # once-alarms that switched themselves off
        self._skip_spent: set[int] = set()  # alarms whose skip-next has been used
        self._rows_cache: list[AlarmRow] = []
        # The engine reads the table and the leave date many times a second (tick, publish, next_for per alarm), on the
        # event loop. Both are kept in memory: every write path bumps the generation (seen by the very next pass), and
        # otherwise they are read again at most every ROWS_FRESH_S, so an edit to dawn.db from outside is seen too.
        # (Not moved to a thread: in "memory" mode the pool would hand another thread a different, empty database.)
        self._gen = 0
        self._rows_read: tuple[int, float] | None = None  # (generation, monotonic) of _rows_cache
        self._leave_read: tuple[int, float] | None = None
        self._mono = time.monotonic  # tests replace it
        self._rows_error: str | None = None
        self._row_errors: dict[int, str] = {}  # logged once per alarm and message
        self._leave: date | None = None
        self.last_tick: float | None = None  # monotonic time the last engine tick *completed* (the watchdog checks it)
        self.tick_failures = 0  # ticks that raised since the last one that completed
        self.started: float | None = None
        # preparation of the next alarm
        self._prep: AlarmPrep | None = None
        self._prep_key: tuple[int, str] | None = None
        self._prep_task: asyncio.Task[None] | None = None
        self._prep_due = 0.0
        self._prep_at = 0.0  # monotonic time of the last finished check
        self._dab_fail: dict[tuple[int, str], int] = {}  # consecutive failed DAB checks per occurrence
        self._next_dab: tuple[str, datetime] | None = None  # the next alarm on DAB: (label, when)
        self.next_dab_wake: datetime | None = None  # ...and when it first needs the radio's attention (its light wake if earlier)
        self._evening_on: str | None = None  # the day the evening readiness check ran
        self.dab_check: str | None = None  # the evening check is using the radio: power/ keeps the decoder running
        self._evening_task: asyncio.Task[None] | None = None

    # ---- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        self.started = time.monotonic()
        # the engine first: nothing below may keep it from running (and once only, should start() be tried again)
        if self._task is None or self._task.done():
            self._task = spawn(self._loop(), name="alarm-engine")
        self.ctx.liveness.register("alarm-engine", max_age_s=30, gates_watchdog=True, restart=self.restart_loop)
        self.ctx.liveness.task("alarm-engine", self._task)
        try:
            self.ctx.svc(AudioService).register_factory("buzzer", self._make_buzzer)
        except KeyError:
            log.error("no audio service: alarms can only show on the face")
        try:
            self.ctx.store.state.alarms.on_leave_until = self.ctx.db.get("alarms.leave_until")
        except Exception:  # noqa: BLE001
            log.exception("cannot read the leave setting")
        self._away_base()  # (before any change: the alarms the copy had)
        self.publish_safe(force=True)
        self._migrate_max_ring()
        if self.buzzer.piezo_pin() is not None:
            spawn(self._claim_piezo_at_start(), name="piezo-claim", owner="alarms")
        await self._resume_ring()

    async def _claim_piezo_at_start(self) -> None:
        """Take the GPIO buzzer's pin now, not at the first alarm that needs it: a pin that cannot be used (wrong
        number, something else on it, no GPIO access) then shows under Diagnostics today. Once the inputs have set
        GPIO up (they start after this service and choose the pin factory, inputs.pin_factory), so the buzzer is on
        the same one as when its pin was first taken at the first backup tone."""
        for _ in range(30):
            try:
                from ..inputs.service import InputService

                if self.ctx.svc(InputService).backend is not None:
                    break
            except Exception:  # noqa: BLE001
                break  # no input service: nothing to wait for
            await asyncio.sleep(0.5)
        self._claim_piezo()

    async def _claim_piezo_later(self) -> None:
        await asyncio.sleep(1.0)
        self._claim_piezo()

    def _claim_piezo(self) -> None:
        try:
            pin = self.buzzer.piezo_pin()
            if self.buzzer.piezo_claim():
                log.info("GPIO buzzer ready on GPIO%s", pin[0] if pin else "?")
        except Exception:  # noqa: BLE001
            log.exception("the GPIO buzzer's pin could not be taken")

    def _migrate_max_ring(self) -> None:
        """Once: alarms saved before the hour's limit, on the old default of 30 min or above an hour, move to 60."""
        try:
            if self.ctx.db.get("migrations.max_ring_60"):
                return
            moved = 0
            with self.ctx.db.session() as s:
                for row in s.exec(select(AlarmRow)).all():
                    if row.max_ring_minutes == 30 or row.max_ring_minutes > MAX_RING_MINUTES:
                        row.max_ring_minutes = MAX_RING_MINUTES
                        s.add(row)
                        moved += 1
                s.commit()
            self.ctx.db.set("migrations.max_ring_60", True)
            if moved:
                log.info("%d alarm(s) now stop an hour after they first ring", moved)
                self._invalidate()
        except Exception:  # noqa: BLE001
            log.exception("could not move the alarms to the hour's limit (they still stop within an hour)")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._prep_task:
            self._prep_task.cancel()
        if self.ring:
            await self.ring.stop("shutdown", forget=False)
        self.buzzer.close()

    async def on_config(self, old: DawnConfig, new: DawnConfig) -> None:
        if old.holidays != new.holidays or old.general.timezone != new.general.timezone:
            self._calendars.clear()
        if old.alarm_defaults.buzzer != new.alarm_defaults.buzzer or old.inputs != new.inputs:
            self._claim_piezo()  # another pin, or none: taken (or let go of) now
            if self.buzzer.piezo_pin() is not None and not self.buzzer.gpio.claimed:
                # the pin may be one the inputs are about to let go of (they take this change in after the alarms)
                spawn(self._claim_piezo_later(), name="piezo-claim", owner="alarms")
        self.publish_safe(force=True)

    async def _make_buzzer(self, arg: str, level: str = "alarm") -> BuzzerSource:
        if level != "alarm":
            raise ValueError("the backup tone only plays for alarms")
        return BuzzerSource(self.buzzer)

    def alive(self, max_age_s: float = 30.0) -> bool:
        """The engine is ticking (the systemd watchdog is only fed while it is). Before it has started (the services
        start one after another at boot, the heartbeat first) it counts as alive."""
        if self.started is None:
            return True
        if self._task is None or self._task.done():
            return False
        now = time.monotonic()
        if self.last_tick is None:
            return self.started is not None and now - self.started < 90
        return now - self.last_tick < max_age_s

    # ---- holidays --------------------------------------------------------
    def calendar(self, region: str | None = None, scope: str | None = None) -> HolidayCalendar:
        h = self.ctx.config.holidays
        key = (region or h.region, scope or h.scope)
        cal = self._calendars.get(key)
        if cal is None:
            cal = HolidayCalendar(key[0], key[1], h.extra_dates, h.exclude_names)
            self._calendars[key] = cal
        return cal

    # ---- storage ---------------------------------------------------------
    def rows(self) -> list[AlarmRow]:
        with self.ctx.db.session() as s:
            return list(s.exec(select(AlarmRow).order_by(AlarmRow.time)).all())  # type: ignore[attr-defined]

    def _invalidate(self) -> None:
        """An alarm or the leave date was written: the next pass reads them again."""
        self._gen += 1

    def _fresh(self, read: tuple[int, float] | None) -> bool:
        return read is not None and read[0] == self._gen and self._mono() - read[1] < ROWS_FRESH_S

    def rows_safe(self) -> list[AlarmRow]:
        """The alarms as the engine sees them: read when they changed or every ROWS_FRESH_S (the last copy if the
        database cannot be read), with the engine's own unsaved changes on top."""
        if self._fresh(self._rows_read) and self._rows_error is None:
            rows = self._rows_cache
        else:
            try:
                gen = self._gen
                rows = self.rows()
                self._rows_cache = rows
                self._rows_read = (gen, self._mono())
                if self._rows_error:
                    log.warning("alarms can be read again")
                self._rows_error = None
            except Exception as e:  # noqa: BLE001
                if self._rows_error is None:
                    log.error("cannot read the alarms (%s); using the last copy read (%d alarms)", e, len(self._rows_cache))
                self._rows_error = str(e)
                rows = self._rows_cache
        for row in rows:
            rid = row.id or 0
            stored = row.last_fired_occurrence
            if stored is not None and self._pulled.get(rid) == stored:
                stored = None  # a stamp from a fast clock that has been pulled back (see _tick_row)
            row.last_fired_occurrence = _later(stored, self._handled.get(rid), self.ctx.store.tz)
            if rid in self._disabled:
                row.enabled = False
            if rid in self._skip_spent:
                row.skip_next = False
        return rows

    def get(self, alarm_id: int) -> AlarmRow | None:
        with self.ctx.db.session() as s:
            return s.get(AlarmRow, alarm_id)

    def _armed(self, now: datetime | None) -> str:
        """An alarm only answers for occurrences after it was created, edited or switched on: one set at 22:00
        for 06:30 must not count this morning's 06:30 as missed (and a once-alarm must not disable itself)."""
        return (now or self.ctx.store.now()).isoformat(timespec="seconds")

    def _forget(self, alarm_id: int) -> None:
        """The user changed this alarm: the engine's unsaved changes to it no longer apply."""
        self._handled.pop(alarm_id, None)
        self._pulled.pop(alarm_id, None)
        self._disabled.discard(alarm_id)
        self._skip_spent.discard(alarm_id)
        self._row_errors.pop(alarm_id, None)

    def create(self, data: AlarmIn, *, now: datetime | None = None) -> AlarmRow:
        row = AlarmRow(**data.model_dump(exclude={"days"}), days=",".join(map(str, data.days)), last_fired_occurrence=self._armed(now))
        with self.ctx.db.session() as s:
            rows = s.exec(select(AlarmRow)).all()
            if len(rows) >= MAX_ALARMS:
                raise TooManyAlarms(f"Dawn keeps {MAX_ALARMS} alarms at most: delete one first")
            said = too_much("alarms", text_of(rows) + text_of([data]), ALARMS_TEXT, before=text_of(rows))
            if said:
                raise TooManyAlarms(said)
            s.add(row)
            s.commit()
            s.refresh(row)
        self._invalidate()
        self._forget(row.id or 0)
        self.ctx.db.log_event("alarm_create", id=row.id, label=row.label, time=row.time)
        self.publish_safe(force=True)
        return row

    def update(self, alarm_id: int, data: AlarmIn, *, now: datetime | None = None, expect: str | None = None) -> AlarmRow | None:
        """Replace an alarm's settings. With `expect` (the version the caller read) the change is refused with
        AlarmConflict if the stored alarm is no longer that version; the check and the write are one step."""
        self._invalidate()
        with self.ctx.db.session() as s:
            row = s.get(AlarmRow, alarm_id)
            if not row:
                return None
            _check_version(row, expect)
            others = [r for r in s.exec(select(AlarmRow)).all() if r.id != alarm_id]
            said = too_much("alarms", text_of(others) + text_of([data]), ALARMS_TEXT, before=text_of(others) + text_of([row]))
            if said:
                raise TooManyAlarms(said)
            for k, v in data.model_dump(exclude={"days"}).items():
                setattr(row, k, v)
            row.days = ",".join(map(str, data.days))
            row.last_fired_occurrence = self._armed(now)
            row.updated_at = datetime.now(UTC)
            s.add(row)
            s.commit()
            s.refresh(row)
        self._forget(alarm_id)
        self._changed_by_person(alarm_id)  # (once the change is made: a write of its own, never inside that session)
        self.publish_safe(force=True)
        return row

    def set_enabled(self, alarm_id: int, enabled: bool, *, now: datetime | None = None) -> AlarmRow | None:
        row = self.get(alarm_id)
        if row is None:
            return None
        self._changed_by_person(alarm_id)
        if enabled and (not row.enabled or alarm_id in self._disabled):
            out = self.patch(alarm_id, enabled=True, last_fired_occurrence=self._armed(now))
            self._forget(alarm_id)  # armed from now: what the engine remembered no longer applies
            return out
        # anything else keeps an occurrence handled but not saved, so it cannot ring twice once saving works again
        return self.patch(alarm_id, enabled=enabled)

    def set_skip_next(self, alarm_id: int, skip: bool) -> AlarmRow | None:
        if self.get(alarm_id) is not None:
            self._changed_by_person(alarm_id)
        out = self.patch(alarm_id, skip_next=skip)
        self._skip_spent.discard(alarm_id)
        return out

    # ---- Dawn's data disk away -------------------------------------------------
    def _away_file(self) -> Path | None:
        work = getattr(self.ctx.db, "work_path", None)
        if getattr(self.ctx.db, "away", None) is None or self.ctx.db.mode != "away" or work is None:
            return None
        return Path(work).with_name("away-alarms.json")

    def _away_base(self) -> dict[int, tuple[str | None, str | None]] | None:
        """The alarms the SD card's copy had when it was copied (Dawn's data disk away), each with the occurrence it was
        due at then, or None when not away. Kept beside the copy, in memory (a restart of dawn-core in that boot reads
        it again; it goes with the copy; a backup never holds it: security review, round T). A change the person makes
        to one of them is told to the face as that very occurrence (changed_away), which the face drops when it is the
        one it remembers: an id alone named another alarm on the disk, which the face remembered, when SQLite had given
        it again there (security review, round T: that alarm then rang nowhere)."""
        f = self._away_file()
        if f is None:
            return None
        if self._away_ids is None:
            kept = _away_read(f)
            if kept is not None:
                self._away_ids, self._away_changed = kept
                return self._away_ids
            try:
                now = self.ctx.store.now()
                base: dict[int, tuple[str | None, str | None]] = {}
                for row in self.rows_safe():
                    if row.id is None:
                        continue
                    try:
                        n = self.next_for(row, now)
                    except Exception:  # noqa: BLE001
                        n = None
                    base[row.id] = (n.isoformat(timespec="seconds") if n else None, _created(row))
                self._away_ids, self._away_changed = base, set()
                self._away_save()
            except Exception:  # noqa: BLE001
                if not self._away_said:  # (once: this is asked at every change the face is told of)
                    self._away_said = True
                    log.exception("cannot tell which alarms the SD card's copy has: a change made to one while Dawn's data "
                                  "disk is away is not told to the face, which still rings it")
                return None
        return self._away_ids

    def _away_save(self) -> None:
        f = self._away_file()
        if f is None or self._away_ids is None:
            return
        try:
            tmp = f.with_name(f.name + ".tmp")
            tmp.write_text(json.dumps({"base": {str(k): list(v) for k, v in self._away_ids.items()}, "changed": sorted(self._away_changed)}))
            tmp.replace(f)
        except OSError as e:
            log.error("cannot keep which alarms were changed while away (%s): a restart of dawn-core forgets them", e)

    def _changed_by_person(self, alarm_id: int) -> None:
        """The person changed this alarm (switched it off or on, skipped it, edited, deleted it): while away, the face
        drops its own ring of the occurrence it was due at when the copy was made (changed_away)."""
        base = self._away_base()
        if base is None or alarm_id not in base or alarm_id in self._away_changed:
            return
        self._away_changed.add(alarm_id)
        self._away_save()

    def _changed_away(self) -> list[AwayChange]:
        base = self._away_base()
        if base is None:
            return []
        # (one that was due at no time then, switched off on the card, is told as well, by when it was made, by which the
        # face takes the alarm itself: the sceptic, round V, it rang from the face, deleted or switched on here)
        return [AwayChange(id=i, at=base[i][0], created=base[i][1]) for i in sorted(self._away_changed)
                if base.get(i) and (base[i][0] or base[i][1])]

    def patch(self, alarm_id: int, **fields: Any) -> AlarmRow | None:
        self._invalidate()
        with self.ctx.db.session() as s:
            row = s.get(AlarmRow, alarm_id)
            if not row:
                return None
            for k, v in fields.items():
                setattr(row, k, v)
            s.add(row)
            s.commit()
            s.refresh(row)
        self.publish_safe(force=True)
        return row

    def delete(self, alarm_id: int, *, expect: str | None = None) -> bool:
        self._invalidate()
        with self.ctx.db.session() as s:
            row = s.get(AlarmRow, alarm_id)
            if not row:
                return False
            _check_version(row, expect)
            s.delete(row)
            s.commit()
        self._forget(alarm_id)
        self._changed_by_person(alarm_id)
        self.publish_safe(force=True)
        return True

    def reset_memory(self) -> None:
        """The alarm table was replaced (a backup restored): drop everything remembered about the old rows."""
        self._handled.clear()
        self._pulled.clear()
        self._disabled.clear()
        self._skip_spent.clear()
        self._row_errors.clear()
        self._rows_cache = []
        self._invalidate()

    def _save(self, row: AlarmRow, **fields: Any) -> None:
        """A change the engine makes to an alarm. It takes effect in memory at once and is then saved; if saving
        fails the engine keeps acting on it for as long as dawn-core runs, so the alarm neither rings twice nor
        stops ringing because the storage broke."""
        rid = row.id or 0
        for k, v in fields.items():
            setattr(row, k, v)
        if "last_fired_occurrence" in fields:
            self._handled[rid] = _later(fields["last_fired_occurrence"], self._handled.get(rid), self.ctx.store.tz) or fields["last_fired_occurrence"]
        if fields.get("enabled") is False:
            self._disabled.add(rid)
        if fields.get("skip_next") is False:
            self._skip_spent.add(rid)
        try:
            self.patch(rid, **fields)
        except Exception as e:  # noqa: BLE001
            self.ctx.db.write_failed(f"alarm {row.label}", e)

    def _row_failed(self, row: AlarmRow, e: BaseException) -> None:
        rid = row.id or 0
        msg = f"{type(e).__name__}: {e}"
        if self._row_errors.get(rid) != msg:
            self._row_errors[rid] = msg
            log.error("alarm %s (%r) cannot be evaluated and is skipped: %s", rid, row.label, msg)

    # ---- scheduling helpers ---------------------------------------------
    @staticmethod
    def spec_for(row: AlarmRow) -> AlarmSpec:
        return AlarmSpec(
            time=row.time, repeat=row.repeat, days=parse_days(row.days), enabled=row.enabled, skip_public_holidays=row.skip_public_holidays,
            skip_next=row.skip_next, last_fired_occurrence=row.last_fired_occurrence,
        )

    def leave_until(self) -> date | None:
        if self._fresh(self._leave_read):
            return self._leave
        gen = self._gen
        try:
            v = self.ctx.db.get("alarms.leave_until")
        except Exception:  # noqa: BLE001
            return self._leave  # the database cannot answer: the last value read
        try:
            self._leave = date.fromisoformat(v) if v else None
        except (TypeError, ValueError):
            self._leave = None
        self._leave_read = (gen, self._mono())
        return self._leave

    def _holiday_fn(self, row: AlarmRow):
        if not row.skip_public_holidays:
            return None
        return self.calendar(row.holiday_region, row.holiday_scope).is_holiday

    def next_for(self, row: AlarmRow, after: datetime | None = None) -> datetime | None:
        after = after or self.ctx.store.now()
        return next_occurrence(self.spec_for(row), after, self.ctx.store.tz, self._holiday_fn(row), self.leave_until())

    def to_out(self, row: AlarmRow) -> AlarmOut:
        try:
            nxt = self.next_for(row)
        except Exception as e:  # noqa: BLE001
            self._row_failed(row, e)
            nxt = None
        problem = self._row_errors.get(row.id or 0)
        fields: dict[str, Any] = dict(
            id=row.id or 0, label=row.label, enabled=row.enabled, time=row.time, repeat=row.repeat,
            days=parse_days(row.days), skip_public_holidays=row.skip_public_holidays,
            holiday_region=row.holiday_region, holiday_scope=row.holiday_scope, source=row.source, volume=row.volume,
            ramp_seconds=row.ramp_seconds, snooze_minutes=row.snooze_minutes, fallback_after_s=row.fallback_after_s,
            max_ring_minutes=row.max_ring_minutes, skip_next=row.skip_next, light_wake=row.light_wake,
            light_wake_minutes=row.light_wake_minutes, next_at=nxt.isoformat(timespec="seconds") if nxt and not problem else None,
            last_fired_occurrence=row.last_fired_occurrence, problem=problem, version=alarm_version(row),
        )
        try:
            return AlarmOut(**fields)
        except ValidationError as e:
            # a row whose values do not even validate (a time of 25:99): listed all the same, as broken, so it is not
            # hidden from the one place it can be edited or deleted
            fields["problem"] = problem or f"ValidationError: {e.errors()[0]['msg']}"
            return AlarmOut.model_construct(**fields)

    def _resolve(self, ref: str) -> str:
        try:
            return self.ctx.svc(AudioService).resolve(ref)
        except Exception:  # noqa: BLE001
            return ref

    # ---- engine ----------------------------------------------------------
    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                # not counted as a tick: a tick that keeps failing evaluates no alarm, so the watchdog is held back
                # (systemd restarts dawn-core) and the face sees `engine_alive` go false and rings by itself
                self.tick_failures += 1
                log.exception("alarm tick failed (%d in a row)", self.tick_failures)
            else:
                self.tick_failures = 0
                self.last_tick = time.monotonic()
                self.ctx.liveness.beat("alarm-engine")  # only a tick that worked counts
                self._maybe_evening_check()
            await asyncio.sleep(1.0)

    def _maybe_evening_check(self, now: datetime | None = None) -> None:
        """Half an hour before bed, check the next alarm without disturbing anything (alarms/evening.py). In the
        background: the engine's tick never waits for it. The result is dropped once that alarm has passed."""
        from . import evening

        now = now or self.ctx.store.now()
        st = self.ctx.store.state.alarms
        ec = st.evening_check
        if ec is not None and (datetime.fromisoformat(ec.at) < now or st.next is None or st.next.id != ec.alarm_id or st.next.at != ec.at):
            st.evening_check = None
            self.ctx.store.touch()
        if self._evening_task is not None and not self._evening_task.done():
            return
        if not evening.due(self.ctx, now, self._evening_on):
            return
        self._evening_on = now.date().isoformat()

        async def go() -> None:
            res = await evening.run(self.ctx, self, now)
            self.ctx.store.state.alarms.evening_check = res
            self.ctx.store.touch()

        self._evening_task = spawn(go(), name="evening-check", owner="alarms")

    async def restart_loop(self) -> None:
        """Liveness found the engine dead or stuck: a new engine task (a ring in progress is its own session)."""
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = spawn(self._loop(), name="alarm-engine")
        self.ctx.liveness.task("alarm-engine", self._task)

    async def tick(self, now: datetime | None = None) -> None:
        now = now or self.ctx.store.now()
        tz = self.ctx.store.tz
        grace = self.ctx.config.alarm_defaults.missed_grace_minutes
        leave = self.leave_until()
        light_candidate: tuple[int, datetime] | None = None
        prep_candidate: tuple[AlarmRow, datetime] | None = None
        next_dab: tuple[str, datetime] | None = None
        next_dab_wake: datetime | None = None
        for row in self.rows_safe():
            if not row.enabled:
                continue
            try:
                nxt = await self._tick_row(row, now, tz, grace, leave)
            except Exception as e:  # noqa: BLE001
                self._row_failed(row, e)
                continue
            if self._row_errors.pop(row.id or 0, None) is not None:
                log.info("alarm %s (%r) can be evaluated again", row.id, row.label)
            if nxt is None:
                continue
            if row.light_wake and self.ring is None and nxt - now <= timedelta(minutes=row.light_wake_minutes):
                if self._light_wake_dismissed != nxt.isoformat() and (light_candidate is None or nxt < light_candidate[1]):
                    light_candidate = (row.id or 0, nxt)
            if prep_candidate is None or nxt < prep_candidate[1]:
                prep_candidate = (row, nxt)
            if self._resolve(row.source).startswith("dab:") and (next_dab is None or nxt < next_dab[1]):
                next_dab = (row.label, nxt)
            if self._resolve(row.source).startswith("dab:"):
                wake = nxt - timedelta(minutes=row.light_wake_minutes) if row.light_wake else nxt
                next_dab_wake = wake if next_dab_wake is None or wake < next_dab_wake else next_dab_wake
        self._next_dab = next_dab
        self.next_dab_wake = next_dab_wake
        active = light_candidate is not None
        self._light_wake_alarm = light_candidate[0] if light_candidate else None
        self._light_wake_occurrence = light_candidate[1].isoformat() if light_candidate else None
        if active != self.ctx.store.state.alarms.light_wake_active:
            self.ctx.store.state.alarms.light_wake_active = active
            self.ctx.db.log_event("light_wake", active=active, alarm_id=self._light_wake_alarm)
            self.ctx.store.touch()
        self._schedule_prepare(prep_candidate, now)
        self.publish_safe()

    async def _tick_row(self, row: AlarmRow, now: datetime, tz, grace: int, leave: date | None) -> datetime | None:
        """Fire, miss or skip what is due for one alarm; returns its next occurrence after `now`. `grace` is in whole
        minutes: an occurrence `grace` minutes and 59 s late still rings, so 0 means within the alarm's own minute
        (the tick always lands a second or more past it)."""
        stamp = row.last_fired_occurrence
        if stamp and parse_stamp(stamp, tz) > now + timedelta(minutes=10):
            # stamped while the clock was fast, and it has been stepped back since: only up to now is handled.
            # The stored stamp is ignored from here on, even if the database cannot take the new one.
            rid = row.id or 0
            self._pulled[rid] = stamp
            self._handled.pop(rid, None)
            self._save(row, last_fired_occurrence=now.isoformat(timespec="seconds"))
        spec = self.spec_for(row)
        hol = self._holiday_fn(row)
        # a pending skip whose occurrence has now passed: consume it
        if row.skip_next:
            plain = AlarmSpec(**{**spec.__dict__, "skip_next": False})
            skipped = next_occurrence(plain, now - timedelta(hours=26), tz, hol, leave, horizon_days=3)
            while skipped is not None and spec.last_fired_occurrence and parse_stamp(spec.last_fired_occurrence, tz) >= skipped:
                skipped = next_occurrence(plain, skipped, tz, hol, leave, horizon_days=3)
            if skipped is not None and skipped <= now:
                log.info("alarm %s: skipped occurrence %s", row.label, skipped)
                self.ctx.db.log_event("alarm_skipped", id=row.id, label=row.label, occurrence=skipped.isoformat())
                self._save(row, skip_next=False, last_fired_occurrence=skipped.isoformat())
                return next_occurrence(self.spec_for(row), now, tz, hol, leave)
        due = due_occurrence(spec, now, tz, hol, leave)
        if due is not None:
            age = now - due
            if int(age.total_seconds() // 60) <= grace:
                await self.fire(row, due, late_s=int(age.total_seconds()))
            else:
                log.warning("alarm %s missed (%s, %d min late)", row.label, due, age.total_seconds() // 60)
                self.ctx.db.log_event("alarm_missed", id=row.id, label=row.label, occurrence=due.isoformat(), late_minutes=int(age.total_seconds() // 60))
                self._save(row, last_fired_occurrence=due.isoformat(), **({"enabled": False} if row.repeat == "once" else {}))
            if not row.enabled:
                return None
        return next_occurrence(self.spec_for(row), now, tz, hol, leave)

    async def fire(self, row: AlarmRow, occurrence: datetime, late_s: int = 0) -> None:
        """Ring this occurrence, then mark it handled. The ring shows at once and its sound starts in the background,
        so this is quick; if starting the ring raised, the occurrence stays due and the next tick tries again."""
        self._light_wake_dismissed = occurrence.isoformat()
        await self.start_ring(self._request(row, occurrence))
        self._save(row, last_fired_occurrence=occurrence.isoformat(), **({"enabled": False} if row.repeat == "once" else {}))
        self.ctx.db.log_event("alarm_fire", id=row.id, label=row.label, occurrence=occurrence.isoformat(), late_s=late_s, source=row.source)

    def _request(self, row: AlarmRow, occurrence: datetime) -> RingRequest:
        """The ring for an alarm, with its defaults standing in for anything missing or out of range in the row."""
        d = self.ctx.config.alarm_defaults

        def num(v: Any, default: int, lo: int, hi: int) -> int:
            try:
                n = int(v)
            except (TypeError, ValueError):
                return default
            return n if lo <= n <= hi else default

        tier, reason = self._start_tier(row.id or 0, occurrence)
        return RingRequest(
            kind="alarm", label=str(row.label or "Alarm"), source=str(row.source or f"chime:{d.chime}"), volume=num(row.volume, d.volume, 1, 100),
            ramp_seconds=num(row.ramp_seconds, d.ramp_seconds, 0, 600), ramp_start_percent=d.ramp_start_percent,
            snooze_minutes=num(row.snooze_minutes, d.snooze_minutes, 1, 60), fallback_after_s=num(row.fallback_after_s, d.fallback_after_s, 3, 120),
            buzzer_after_s=d.buzzer_after_s, max_ring_minutes=min(num(row.max_ring_minutes, d.max_ring_minutes, 1, 180), MAX_RING_MINUTES), chime=d.chime,
            alarm_id=row.id, occurrence=occurrence.isoformat(), start_tier=tier, start_reason=reason,
        )

    # ---- preparation -------------------------------------------------------
    def _schedule_prepare(self, cand: tuple[AlarmRow, datetime] | None, now: datetime) -> None:
        mins = self.ctx.config.alarm_defaults.prepare_minutes
        if cand is None or mins <= 0 or cand[1] - now > timedelta(minutes=mins) or self.ring is not None:
            if self._prep is not None or self._prep_key is not None:
                self._prep, self._prep_key = None, None
                self.ctx.store.state.alarms.prepare = None
                self.ctx.store.touch()
            return
        row, at = cand
        key = (row.id or 0, at.isoformat())
        if key != self._prep_key:
            self._prep_key, self._prep, self._prep_due = key, None, 0.0
            self._dab_fail = {k: v for k, v in self._dab_fail.items() if k == key}  # the old occurrences are over
            log.info("preparing %s for %s", row.label, at.strftime("%H:%M"))
        if (self._prep_task and not self._prep_task.done()) or time.monotonic() < self._prep_due:
            return
        self._prep_task = asyncio.create_task(self._prepare(row, at, key), name="alarm-prepare")

    async def _prepare(self, row: AlarmRow, at: datetime, key: tuple[int, str]) -> None:
        """Get one alarm's sound ready, and work out the rung it will start on if nothing changes. A check that hangs
        (a decoder restart that never returns) is given up on after PREP_TIMEOUT_S: nothing else can prepare an alarm
        while one check runs, so one that never ends would leave every later alarm unprepared."""
        ref = self._resolve(row.source)
        try:
            problems, pending, start = await asyncio.wait_for(self._check(row, key, ref), PREP_TIMEOUT_S)
        except TimeoutError:
            log.error("preparing %s did not finish in %.0f s; giving up on this check", row.label, PREP_TIMEOUT_S)
            problems, pending, start = [f"the check did not finish in {PREP_TIMEOUT_S:.0f} s"], False, "source"
        if key != self._prep_key:
            return  # the target moved on while this ran
        prev = self._prep
        self._prep = AlarmPrep(
            alarm_id=key[0], label=row.label, at=at.isoformat(timespec="seconds"), source=ref, ready=not problems, pending=bool(problems) and pending,
            problems=problems, start_tier=start, checked_at=self.ctx.store.iso(),  # type: ignore[arg-type]
        )
        self._prep_at = time.monotonic()
        self._prep_due = self._prep_at + (PREP_EVERY_S if not problems else PREP_RETRY_S)
        self.ctx.store.state.alarms.prepare = self._prep
        self.ctx.store.touch()
        if prev is None or prev.problems != problems:
            if not problems:
                log.info("%s at %s is ready", row.label, at.strftime("%H:%M"))
            else:
                (log.info if self._prep.pending else log.warning)("%s at %s: %s (starts on the %s)", row.label, at.strftime("%H:%M"), "; ".join(problems), start)
            self.ctx.db.log_event("alarm_prepare", id=key[0], label=row.label, occurrence=key[1], ready=not problems, problems=problems, start_tier=start)
        # last, and bounded: the room's own noise for the microphone check to compare the ring with (it does nothing
        # unless a checked microphone is in use, and never while anything plays)
        try:
            await asyncio.wait_for(self.listener.sample_ambient(), AMBIENT_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            log.debug("listening to the room ahead of %s failed: %s", row.label, e)

    async def _check(self, row: AlarmRow, key: tuple[int, str], ref: str) -> tuple[list[str], bool, str]:
        """(what is not ready, whether that is a step under way rather than a fault, the rung the ring would start on)."""
        problems: list[str] = []
        pending = True  # every problem so far is a step under way (tuning), not something wrong
        start = "source"
        family = source_family(ref)
        try:
            audio = self.ctx.svc(AudioService)
            failed = await audio.prepare_players([f for f in dict.fromkeys([family, "chime"]) if f])
            problems += failed
            pending = pending and not failed
            source_player_ok = not any(p.startswith(f"{family} player") for p in failed)
            chime_ok = not any(p.startswith("chime player") for p in failed)
            no_output = not audio.has_output()
            if no_output:
                problems.append("no audio output found")
                pending = False
            if family and not source_player_ok:
                start = "chime" if family != "chime" else "buzzer"
            if no_output:
                start = "buzzer"  # nothing to play to: the GPIO buzzer and the face at once
            refused = source_problem(ref)
            if refused and start == "source":
                problems.append(refused)
                pending = False
                start = "chime"
            if ref.startswith("dab:") and start == "source":
                dab_problem, hard, under_way = await self._prepare_dab(ref[4:], key)
                if dab_problem:
                    problems.append(dab_problem)
                    pending = pending and under_way
                    if hard:
                        start = "chime"
            if start == "chime" and not chime_ok:
                start = "buzzer"
        except Exception as e:  # noqa: BLE001
            log.exception("preparing %s failed", row.label)
            problems.append(f"preparation failed: {e}")
            pending = False
        return problems, pending, start

    async def _prepare_dab(self, sid: str, key: tuple[int, str]) -> tuple[str | None, bool, bool]:
        """(what is not ready, whether the ring should start on the chime because of it, whether it is a step
        under way rather than a fault)."""
        try:
            from ..dab.service import DabService

            dab = self.ctx.svc(DabService)
        except (ImportError, KeyError):
            return "no DAB service", True, False
        audio = self.ctx.svc(AudioService)
        listening = [s for s in (audio.arbiter.slot("user"), audio.arbiter.slot("sleep"))
                     if s is not None and s.source.kind == "dab" and s.state in ("playing", "starting", "ducked")]
        status, msg = await dab.prepare_for(sid, may_retune=not listening, occurrence=f"{key[0]}@{key[1]}")
        if status == "ok":
            self._dab_fail.pop(key, None)
            return None, False, False
        if status in ("busy", "tuning"):
            return msg, False, True
        n = self._dab_fail[key] = self._dab_fail.get(key, 0) + 1
        # one failed check may be the tuner settling; two in a row will not come right in time
        return msg, status == "fail" and (n >= 2 or msg in ("no SDR", "station unknown")), False

    def _start_tier(self, alarm_id: int, occurrence: datetime) -> tuple[str, str | None]:
        """Where a ring starts: below its source when a recent check found the source will not play."""
        p = self._prep
        if p is None or p.alarm_id != alarm_id or self._prep_key != (alarm_id, occurrence.isoformat()):
            return "source", None
        if time.monotonic() - self._prep_at > PREP_FRESH_S or p.start_tier == "source":
            return "source", None
        return p.start_tier, "not ready: " + "; ".join(p.problems)

    def dab_conflict(self, within_s: float = 0.0, *, ringing_only: bool = False) -> str | None:
        """Why the DAB tuner must not be taken away now: an alarm on DAB ringing or snoozed, or (unless
        `ringing_only`) one due within the preparation window plus `within_s`, the time the caller needs it for."""
        r = self.ring
        if r is not None and r.active and self._resolve(r.req.source).startswith("dab:") and not r.fallback:
            return f"{r.req.label} is {'snoozed' if r.snoozed else 'ringing'} on the radio"
        if ringing_only or self._next_dab is None:
            return None
        label, at = self._next_dab
        lead = self.ctx.config.alarm_defaults.prepare_minutes * 60 + within_s
        if (at - self.ctx.store.now()).total_seconds() <= lead:
            return f"{label} rings at {at.strftime('%H:%M')} on the radio"
        return None

    # ---- ringing ---------------------------------------------------------
    async def start_ring(self, req: RingRequest) -> RingSession:
        cur = self.ring
        if cur is not None and cur.active and cur.req.kind == "alarm" and req.kind != "alarm":
            if req.kind == "test":
                raise RingBusy(f"{cur.req.label} is ringing; stop it first")
            # a nap running out while an alarm rings or is snoozed: the alarm is what wakes you
            log.info("%s ended while %s is %s; the alarm carries on", req.label, cur.req.label, "snoozed" if cur.snoozed else "ringing")
            self.ctx.db.log_event("ring_merged", ring_kind=req.kind, label=req.label, into=cur.req.label)
            await cur.wake_now(f"{req.label.lower()} ended")
            return cur
        if cur is not None:
            log.info("replacing active ring %s with %s", cur.req.label, req.label)
            await cur.stop("replaced")
        session = RingSession(self.ctx, req, self._ring_done, buzzer=self.buzzer, persist=self._persist_ring, listener=self.listener)
        self.ring = session
        await session.start()
        return session

    def _persist_ring(self, data: dict[str, Any] | None, started: str) -> None:
        ok = self.ctx.db.try_set("alarms.ring", data)
        marker = self.ctx.runtime_dir / "ring-stopped"
        try:
            if data is None and not ok:
                # the database still holds the ring: note in /run that it was stopped, so a restart does not bring it back
                marker.write_text(started)
            elif ok and marker.exists():
                marker.unlink()
        except OSError:
            pass

    async def _resume_ring(self) -> None:
        """A ring that a restart of dawn-core cut short (a crash, the watchdog, an update) carries on: ringing again
        now, or still snoozed until its time."""
        try:
            data = self.ctx.db.get("alarms.ring")
        except Exception:  # noqa: BLE001
            return
        if not isinstance(data, dict):
            return
        now = self.ctx.store.now()
        try:
            req = RingRequest.from_dict(data["req"])
            started = datetime.fromisoformat(data["started_at"])
            saved = datetime.fromisoformat(data.get("saved_at") or data["started_at"])
            snoozed = datetime.fromisoformat(data["snoozed_until"]) if data.get("snoozed_until") else None
        except (KeyError, TypeError, ValueError) as e:
            log.warning("a saved ring could not be read (%s); dropped", e)
            self.ctx.db.try_set("alarms.ring", None)
            return
        grace = timedelta(minutes=self.ctx.config.alarm_defaults.missed_grace_minutes)
        elapsed = float(data.get("ring_elapsed") or 0.0)
        if snoozed is None:
            elapsed += max(0.0, (now - saved).total_seconds())  # for the log: it would have been sounding meanwhile
        # within the hour from the first sound (the time core was down counts, so a crash loop cannot ring past it),
        # and, when snoozed, still snoozed or not long past the snooze's end
        alive = (now - started).total_seconds() < ring_limit_s(req.max_ring_minutes) and (snoozed is None or now - snoozed <= grace)
        try:
            stopped = (self.ctx.runtime_dir / "ring-stopped").read_text().strip() == data["started_at"]
        except OSError:
            stopped = False
        if not alive or stopped or now - started > RESUME_MAX_AGE or started > now + timedelta(minutes=10):
            self.ctx.db.try_set("alarms.ring", None)
            return
        req.start_tier = str(data.get("tier") or "source")
        req.start_reason = data.get("fallback_reason")
        log.warning("carrying on with %s after a restart (%s)", req.label, "snoozed" if snoozed and snoozed > now else "ringing")
        self.ctx.db.log_event("ring_restored", ring_kind=req.kind, label=req.label, alarm_id=req.alarm_id, snoozed_until=data.get("snoozed_until"))
        session = RingSession(self.ctx, req, self._ring_done, buzzer=self.buzzer, persist=self._persist_ring, listener=self.listener)
        session.started_at = started
        session.snooze_count = int(data.get("snooze_count") or 0)
        session.prev_volume = int(data.get("prev_volume", session.prev_volume))
        session.prev_muted = bool(data.get("prev_muted", False))
        session.ring_elapsed = elapsed
        self.ring = session
        self._light_wake_dismissed = req.occurrence
        await session.start(snoozed_until=snoozed)

    async def _ring_done(self, session: RingSession, reason: str) -> None:
        if self.ring is session:
            self.ring = None
        self.publish_safe(force=True)

    async def snooze(self) -> bool:
        if self.ring:
            return await self.ring.snooze()
        return await self.stop_orphan_tone("tap")

    async def stop_ringing(self) -> bool:
        if not self.ring:
            return await self.stop_orphan_tone("user")
        await self.ring.stop("user")
        return True

    async def stop_orphan_tone(self, why: str) -> bool:
        """The nap timer's last resort (no ring session could be made, so it sounded the backup tone directly): a tap,
        a hold or the button ends it like a ring."""
        st = self.ctx.store.state.alarms
        if self.ring is not None or st.ringing is None:
            return False
        log.info("backup tone without a ring session stopped (%s)", why)
        with suppress(Exception):
            await self.buzzer.stop()
        kind = st.ringing.kind
        st.ringing = None
        self.ctx.store.touch()
        self.ctx.db.log_event("ring_stop", ring_kind=kind, label="Nap", reason=why, tier="buzzer")
        return True

    async def ring_nap(self) -> RingSession:
        t = self.ctx.config.timers
        d = self.ctx.config.alarm_defaults
        return await self.start_ring(RingRequest(kind="nap", label="Nap", source=f"chime:{t.nap_chime}", volume=t.nap_volume, ramp_seconds=0,
                                                 chime=t.nap_chime, snooze_minutes=d.snooze_minutes, buzzer_after_s=d.buzzer_after_s,
                                                 max_ring_minutes=d.max_ring_minutes))

    async def test_ring(self, row: AlarmRow | None = None, *, source: str | None = None, label: str = "Test", volume: int = 60, ramp_seconds: int = 0) -> None:
        d = self.ctx.config.alarm_defaults
        if row is not None:
            req = RingRequest(kind="test", label=f"{row.label} (test)", source=row.source, volume=row.volume, ramp_seconds=row.ramp_seconds,
                              ramp_start_percent=d.ramp_start_percent, snooze_minutes=row.snooze_minutes, fallback_after_s=row.fallback_after_s,
                              buzzer_after_s=d.buzzer_after_s, max_ring_minutes=min(row.max_ring_minutes, 5), chime=d.chime, alarm_id=row.id)
        else:
            req = RingRequest(kind="test", label=label, source=source or f"chime:{d.chime}", volume=volume, ramp_seconds=ramp_seconds,
                              buzzer_after_s=d.buzzer_after_s, max_ring_minutes=5, chime=d.chime)
        await self.start_ring(req)

    async def dismiss_light_wake(self) -> None:
        if self.ctx.store.state.alarms.light_wake_active:
            self._light_wake_dismissed = self._light_wake_occurrence
            self.ctx.store.state.alarms.light_wake_active = False
            self.ctx.store.touch()

    async def set_leave(self, until: str | None) -> None:
        if until:
            date.fromisoformat(until)
        self._invalidate()
        self.ctx.db.set("alarms.leave_until", until)
        self.ctx.store.state.alarms.on_leave_until = until
        self.ctx.db.log_event("leave", until=until)
        self.publish_safe(force=True)

    # ---- state -----------------------------------------------------------
    def publish_safe(self, force: bool = False) -> None:
        try:
            self.publish(force)
        except Exception:  # noqa: BLE001
            log.exception("publishing the alarms failed")

    def publish(self, force: bool = False) -> None:
        now = self.ctx.store.now()
        self.leave_until()
        items = []
        nxt: tuple[datetime, AlarmRow] | None = None
        for row in self.rows_safe():
            try:
                n = self.next_for(row, now)
            except Exception as e:  # noqa: BLE001
                self._row_failed(row, e)
                n = None
            # a row the engine cannot evaluate (here, or on its tick) is shown as broken, never as scheduled, and is
            # never the next alarm: a silent row that every screen calls armed is the one failure nobody would notice
            problem = self._row_errors.get(row.id or 0)
            if problem is not None:
                n = None
            items.append(
                AlarmSummary(
                    id=row.id or 0, label=row.label, enabled=row.enabled, time=row.time, repeat=row.repeat,
                    days=parse_days(row.days), source=row.source, volume=row.volume,
                    skip_next=row.skip_next, skip_public_holidays=row.skip_public_holidays,
                    next_at=n.isoformat(timespec="seconds") if n else None, light_wake=row.light_wake, problem=problem,
                    version=alarm_version(row),
                )
            )
            if n and (nxt is None or n < nxt[0]):
                nxt = (n, row)
        summary = ([(i.id, i.enabled, i.next_at, i.skip_next, i.label, i.time, i.problem, i.version) for i in items], nxt[0].isoformat() if nxt else None, (nxt[0] - now).total_seconds() // 60 if nxt else None)
        if not force and summary == self._last_summary:
            return
        self._last_summary = summary
        st = self.ctx.store.state.alarms
        st.items = items
        st.next = NextAlarm(
            id=nxt[1].id or 0, label=nxt[1].label, at=nxt[0].isoformat(timespec="seconds"), in_seconds=int((nxt[0] - now).total_seconds()),
            created=_created(nxt[1]),
            light_wake_at=(nxt[0] - timedelta(minutes=nxt[1].light_wake_minutes)).isoformat(timespec="seconds") if nxt[1].light_wake else None,
        ) if nxt else None
        st.on_leave_until = self._leave.isoformat() if self._leave else None
        st.changed_away = self._changed_away()
        # nothing could be read from the database, or what was read may miss recent changes (a read-only open that
        # cannot see the write-ahead log): the alarms are not to be trusted here, and the face rings from what it last
        # heard (alarms/degraded on the face)
        # (and Dawn's data away: what is read is the SD card's old copy; the face keeps its own memory of the next
        # alarm, and rings it too, should that be one the old copy does not have)
        unreliable = self.ctx.db.degraded or self.ctx.db.stale or getattr(self.ctx.db, "away", None) is not None
        st.degraded = unreliable or (self._rows_error is not None and not self._rows_cache)
        st.degraded_reason = self.ctx.db.open_error if unreliable else self._rows_error
        self.ctx.store.touch()
