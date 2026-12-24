"""Backup/restore of config.yaml + database contents as one JSON document."""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlmodel import delete, select

from .. import __version__
from ..config import DawnConfig, policy
from ..config.loader import explain, tidy_names, tidy_plain
from ..context import DawnContext
from ..db.models import KV, AlarmRow, DabEnsembleRow, DabServiceRow, PresetRow
from ..texts import (
    ALARMS_TEXT,
    PRESETS_TEXT,
    STATION_FIELDS,
    STATIONS_TEXT,
    Label,
    Short,
    Source,
    Tiny,
    text_of,
    too_much,
)

log = logging.getLogger("dawn.backup")

TABLES = {"alarms": AlarmRow, "presets": PresetRow, "dab_services": DabServiceRow, "dab_ensembles": DabEnsembleRow}
# the most rows of each that a restore takes, and of settings: well past what a clock has (a DAB scan finds some
# hundreds of services where most are), and refused whole beyond (security review, round X: a backup of 172 KiB with
# 10,000 alarms kept dawn-core busy for minutes after it was restored, its health unanswered)
# (stations: 1,000, each in every state sent; security review, round Z: 5,000 of them, each within its bounds, were a
# state of MiB)
MOST = {"alarms": 100, "presets": 500, "dab_services": 1000, "dab_ensembles": 500, "kv": 1000}
SHAPE_MOST = max(MOST.values())
# characters of any text in it: as much as one request may send (64 KiB), so that what a clock's own pages stored is
# never what refuses its backup (the sceptic, round Z: a city's name of 5,000 characters, taken by PATCH /api/config,
# refused the backup with it); what each text may hold is checked with its row (ROW_CHECKS, _check_alarm)
TEXT_MOST = 64 * 1024
NODES_MOST = 100_000  # values in it in all, names included (one with the most of everything has some 45,000)
KV_TEXT = 64 * 1024  # characters of the settings the clock keeps (kv) together
# a restore takes alarms and presets whose texts together are up to twice what the pages make: a clock that held more
# before the bounds (round Z: 300 presets of 460 bytes, 135 KiB) has a backup its restore takes (the sceptic, round AA)
RESTORE_TIMES = 2
KV_VALUE_MOST = 4096  # ... and of one of them


def _kv_kept(kv: dict[Any, Any]) -> dict[str, str]:
    """The settings the clock keeps (kv) that a backup carries and a restore takes: text (a number or a yes/no made
    text), a name of 128 characters and a value of 4,096 at most, 64 KiB together. They are runtime state (a volume,
    the display's mode, the last source): what is past that is left out, by the backup and the restore alike, not a
    reason to refuse the rest (security review, round AA: a source played of 65,521 characters made the clock's own
    backup one its restore refused)."""
    out: dict[str, str] = {}
    total = 0
    for k, v in kv.items():
        if isinstance(v, bool):
            v = "true" if v else "false"
        elif isinstance(v, int | float):
            v = str(v)
        if not isinstance(k, str) or not isinstance(v, str) or len(k) > 128 or len(v) > KV_VALUE_MOST:
            continue
        if total + len(k) + len(v) > KV_TEXT:
            continue
        out[k] = v
        total += len(k) + len(v)
    return out


class _Row(BaseModel):
    model_config = ConfigDict(extra="ignore")  # (what a row of another version has more is not kept)

    id: int | None = Field(None, ge=1, le=2**31)


class _PresetIn(_Row):
    label: Label
    source: Source
    position: int = Field(0, ge=0, le=100_000)




class _ServiceIn(_Row):
    sid: Tiny
    channel: Tiny
    ensemble_eid: Tiny = ""
    ensemble_label: Short = ""
    label: Short = ""
    short_label: Short = ""
    bitrate: int | None = Field(None, ge=0, le=100_000)
    codec: Tiny | None = None
    pty: Short | None = None
    signal: int | None = Field(None, ge=-1000, le=1000)
    has_slide: bool = False


class _EnsembleIn(_Row):
    channel: Tiny
    eid: Tiny = ""
    label: Short = ""
    snr: float | None = Field(None, ge=-1000, le=1000)


# every row a restore stores is one it checked, as its own pages make them (security review, round Z: a preset's
# position "first" was stored, and GET /api/presets answered 500 from then on; its label, 4,000 characters)
ROW_CHECKS: dict[str, type[_Row]] = {"presets": _PresetIn, "dab_services": _ServiceIn, "dab_ensembles": _EnsembleIn}


# What stays this clock's own, neither written to a backup nor taken from one: its secrets, and what its microphone
# heard of its speaker in its room (alarms/listener.py: on another clock that would be believed without a check).
OWN_KV = ("auth.", "alarms.listen", "away.")  # (away.: round T kept the away bookkeeping there; never carried)


def make_backup(ctx: DawnContext) -> dict[str, Any]:
    out: dict[str, Any] = {"dawn_backup": 1, "version": __version__, "created_at": ctx.store.iso(), "config": policy.redact(ctx.config.model_dump(mode="json")), "db": {}}
    with ctx.db.session() as s:
        for name, model in TABLES.items():
            out["db"][name] = [r.model_dump(mode="json") for r in s.exec(select(model)).all()]
        out["db"]["kv"] = _kv_kept({r.key: r.value for r in s.exec(select(KV)).all() if not r.key.startswith(OWN_KV)})
    return out


def _check_alarm(r: dict[str, Any]) -> dict[str, Any]:
    """An alarm row from a backup must make a valid alarm (time, days, ranges), or the whole restore is refused. What
    is stored is what was checked: its alarm's fields as validated, its id, when it was made and the occurrence it last
    rang for, nothing else (security review, round Y: a row's days, a string of 1.9 MB, was checked as numbers and stored
    as it came, and read at every tick; round Z: what the row had besides was stored unchecked)."""
    from ..alarms.schemas import AlarmIn

    fields = {k: r[k] for k in AlarmIn.model_fields if k in r and k != "days"}
    days = r.get("days")
    fields["days"] = [int(x) for x in str(days).split(",") if x.strip()] if isinstance(days, str) else (days or [])
    try:
        alarm = AlarmIn.model_validate(fields)
    except ValueError as e:
        # (what is wrong, not the input: the first 20 things; the sceptic, round Y)
        raise ValueError(f"alarm {str(r.get('label', r.get('id')))[:60]!r} in the backup is not valid: {explain(e)}") from e
    out: dict[str, Any] = {**alarm.model_dump(exclude={"days"}), "days": ",".join(map(str, alarm.days))}
    label = str(r.get("label", r.get("id")))[:60]
    try:
        out["id"] = _Row.model_validate({"id": r.get("id")}).id
    except ValidationError as e:
        raise ValueError(f"alarm {label!r} in the backup is not valid: {explain(e)}") from e
    last = r.get("last_fired_occurrence")
    if last is not None:
        try:
            datetime.fromisoformat(last if isinstance(last, str) and len(last) <= 40 else "")
        except ValueError:
            raise ValueError(f"alarm {label!r} in the backup is not valid: the occurrence it last rang for is not a time") from None
        out["last_fired_occurrence"] = last
    if "created_at" in r:
        out["created_at"] = r["created_at"]  # (made a time below)
    return out


def _check_rows(name: str, rows: list[Any]) -> list[dict[str, Any]]:
    """The rows of a table in a backup, each as checked (ROW_CHECKS), or the whole restore refused."""
    check = ROW_CHECKS[name]
    out = []
    for i, r in enumerate(rows):
        try:
            out.append(check.model_validate(r).model_dump())
        except ValidationError as e:
            raise ValueError(f"{name.replace('_', ' ')} row {i + 1} in the backup is not valid: {explain(e)}") from e
    return out


async def restore_backup(ctx: DawnContext, doc: dict[str, Any], *, kept: list[str] | None = None) -> dict[str, int]:
    """Replace the database tables and the configuration with a backup's. Returns how many rows of each table came
    back. `kept` (a list to fill in) receives the settings of this clock that the backup did not replace."""
    if doc.get("dawn_backup") != 1:
        raise ValueError("not a Dawn backup document")
    if not isinstance(doc.get("db", {}), dict) or not isinstance(doc.get("config", {}), dict | None):
        raise ValueError("that is not a backup of Dawn's: its parts are not what a backup holds")
    # (before anything in it is looked at: each item of a list is, and a list of a million made a million errors)
    for name, most in MOST.items():
        rows = (doc.get("db") or {}).get(name)
        if isinstance(rows, list | dict) and len(rows) > most:
            raise ValueError(f"the backup holds more {name.replace('_', ' ')} than a clock keeps ({most} at most)")
    # and no list or mapping anywhere in it longer than the longest of those: each item of a list is checked, and a
    # million made a million errors and 1.1 GB (the sceptic, round Y)
    stack: list[Any] = [doc]
    nodes = 0
    while stack:
        v = stack.pop()
        nodes += 1
        if nodes > NODES_MOST:  # (695,000 empty lists, none longer than allowed, took a second of a Pi's: round Z)
            raise ValueError(f"the backup holds more than {NODES_MOST} values, which no backup of Dawn's has")
        if isinstance(v, list | dict):
            if len(v) > SHAPE_MOST:
                raise ValueError(f"the backup holds a list of more than {SHAPE_MOST} things, which no backup of Dawn's has")
            stack.extend(v.values() if isinstance(v, dict) else v)
            if isinstance(v, dict):
                stack.extend(v.keys())
        elif isinstance(v, str):
            if len(v) > TEXT_MOST:  # (a station's name of 1.9 MB was taken: security review, round Y)
                raise ValueError(f"the backup holds a text of more than {TEXT_MOST} characters, which no backup of Dawn's has")
            try:
                v.encode("utf-8")
            except UnicodeEncodeError:  # (a lone surrogate: every answer with it in, the backup's too, would be a 500)
                raise ValueError("the backup holds a text that is not UTF-8, which no backup of Dawn's has") from None
        elif isinstance(v, float) and not math.isfinite(v):
            raise ValueError("the backup holds a number that is not one (NaN or infinity), which no backup of Dawn's has")
    cfg_doc = doc.get("config") or {}
    if isinstance(cfg_doc, dict):
        tidy_names(cfg_doc, "backup")  # a backup from before the name rule is restored, not refused
        tidy_plain(cfg_doc, "backup")  # ...and so is one from before decoder arguments and the branch had to be plain
        cfg_doc = policy.own_pin(ctx.config, cfg_doc)  # a backup carries no PIN: this clock keeps the one it has
    cfg = DawnConfig.model_validate(cfg_doc)
    db = doc.get("db") if isinstance(doc.get("db"), dict) else {}
    if isinstance(db.get("alarms"), list):
        db["alarms"] = [_check_alarm(dict(r)) for r in db["alarms"]]
        said = too_much("alarms", text_of(db["alarms"]), RESTORE_TIMES * ALARMS_TEXT)
        if said:
            raise ValueError(f"the backup's alarms are too large: {said}")
    for name in ROW_CHECKS:
        if isinstance(db.get(name), list):
            db[name] = _check_rows(name, db[name])
    if isinstance(db.get("presets"), list):
        said = too_much("presets", text_of(db["presets"]), RESTORE_TIMES * PRESETS_TEXT)
        if said:
            raise ValueError(f"the backup's presets are too large: {said}")
    kv_in = db.get("kv")
    if kv_in is not None:
        if not isinstance(kv_in, dict):
            raise ValueError("the settings the clock keeps (kv) in the backup are not a mapping")
        kept_kv = _kv_kept(kv_in)
        if len(kept_kv) < len(kv_in):
            log.info("restore: %d of the settings the clock keeps (kv) left out (not text, or too long)", len(kv_in) - len(kept_kv))
        db["kv"] = kept_kv
    if isinstance(db.get("dab_services"), list):
        said = too_much("stations", text_of(db["dab_services"], STATION_FIELDS), STATIONS_TEXT)
        if said:
            raise ValueError(f"the backup's stations are too large: {said}")
    counts: dict[str, int] = {}
    with ctx.db.session() as s:
        for name, model in TABLES.items():
            rows = doc.get("db", {}).get(name)
            if rows is None:
                continue
            s.exec(delete(model))  # type: ignore[arg-type]
            for r in rows:
                r = dict(r)
                for k in ("updated_at", "scanned_at"):
                    r.pop(k, None)
                # when a row was made is kept: with its id, it is what names an alarm to the face (NextAlarm.created,
                # changed_away), which a restore that made it new told apart from the same alarm on the SD card's copy
                # (the sceptic, round V: switched off there while the disk was away, it still rang from the face)
                made = r.pop("created_at", None)
                if isinstance(made, str):
                    try:
                        when = datetime.fromisoformat(made)
                    except ValueError:
                        when = None
                    if when is not None:
                        # as Dawn keeps it, in UTC: a backup from an install whose SQLModel wrote it with no offset (up
                        # to 0.0.44) says UTC so; a newer one refuses a time with none (the sceptic, round W: such a
                        # backup was refused whole)
                        r["created_at"] = when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)
                s.add(model(**r))
            counts[name] = len(rows)
        kv = doc.get("db", {}).get("kv")
        if isinstance(kv, dict):
            kv = {k: v for k, v in kv.items() if not str(k).startswith(OWN_KV)}  # this clock's own (see OWN_KV)
            for k, v in kv.items():
                row = s.get(KV, k)
                if row is None:
                    s.add(KV(key=k, value=str(v)))
                else:
                    row.value = str(v)
                    s.add(row)
            counts["kv"] = len(kv)
        s.commit()
    # a backup is a document from the network like any other: this clock's programs, paths and addresses stay its own
    if kept is not None:
        kept.extend(policy.changed_locked(ctx.config, cfg))
    await ctx.cfg_mgr.replace(cfg.model_dump(mode="json"), policy=policy.keep_locked)
    ctx.db.log_event("restore", **counts)
    # services re-read their data on publish
    from ..alarms.service import AlarmService
    from ..audio.service import AudioService

    try:
        ctx.svc(AlarmService).reset_memory()
        ctx.svc(AlarmService).publish(force=True)
        ctx.svc(AudioService).publish()
    except Exception:  # noqa: BLE001
        log.exception("post-restore publish failed")
    return counts
