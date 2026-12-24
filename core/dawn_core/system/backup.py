"""Backup/restore of config.yaml + database contents as one JSON document."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlmodel import delete, select

from .. import __version__
from ..config import DawnConfig, policy
from ..config.loader import explain, tidy_names, tidy_plain
from ..context import DawnContext
from ..db.models import KV, AlarmRow, DabEnsembleRow, DabServiceRow, PresetRow

log = logging.getLogger("dawn.backup")

TABLES = {"alarms": AlarmRow, "presets": PresetRow, "dab_services": DabServiceRow, "dab_ensembles": DabEnsembleRow}
# the most rows of each that a restore takes, and of settings: well past what a clock has (a DAB scan finds some
# hundreds of services where most are), and refused whole beyond (security review, round X: a backup of 172 KiB with
# 10,000 alarms kept dawn-core busy for minutes after it was restored, its health unanswered)
MOST = {"alarms": 100, "presets": 500, "dab_services": 5000, "dab_ensembles": 500, "kv": 1000}
SHAPE_MOST = max(MOST.values())
TEXT_MOST = 4096  # characters of any text in it (a stream's address, the longest, is some hundreds)


# What stays this clock's own, neither written to a backup nor taken from one: its secrets, and what its microphone
# heard of its speaker in its room (alarms/listener.py: on another clock that would be believed without a check).
OWN_KV = ("auth.", "alarms.listen", "away.")  # (away.: round T kept the away bookkeeping there; never carried)


def make_backup(ctx: DawnContext) -> dict[str, Any]:
    out: dict[str, Any] = {"dawn_backup": 1, "version": __version__, "created_at": ctx.store.iso(), "config": policy.redact(ctx.config.model_dump(mode="json")), "db": {}}
    with ctx.db.session() as s:
        for name, model in TABLES.items():
            out["db"][name] = [r.model_dump(mode="json") for r in s.exec(select(model)).all()]
        out["db"]["kv"] = {r.key: r.value for r in s.exec(select(KV)).all() if not r.key.startswith(OWN_KV)}
    return out


def _check_alarm(r: dict[str, Any]) -> dict[str, Any]:
    """An alarm row from a backup must make a valid alarm (time, days, ranges), or the whole restore is refused. What
    is stored is what was checked: the row with its alarm's fields as validated (security review, round Y: a row's
    days, a string of 1.9 MB, was checked as numbers and stored as it came, and read at every tick)."""
    from ..alarms.schemas import AlarmIn

    fields = {k: r[k] for k in AlarmIn.model_fields if k in r and k != "days"}
    days = r.get("days")
    fields["days"] = [int(x) for x in str(days).split(",") if x.strip()] if isinstance(days, str) else (days or [])
    try:
        alarm = AlarmIn.model_validate(fields)
    except ValueError as e:
        # (what is wrong, not the input: the first 20 things; the sceptic, round Y)
        raise ValueError(f"alarm {str(r.get('label', r.get('id')))[:60]!r} in the backup is not valid: {explain(e)}") from e
    return {**r, **alarm.model_dump(exclude={"days"}), "days": ",".join(map(str, alarm.days))}


async def restore_backup(ctx: DawnContext, doc: dict[str, Any], *, kept: list[str] | None = None) -> dict[str, int]:
    """Replace the database tables and the configuration with a backup's. Returns how many rows of each table came
    back. `kept` (a list to fill in) receives the settings of this clock that the backup did not replace."""
    if doc.get("dawn_backup") != 1:
        raise ValueError("not a Dawn backup document")
    # (before anything in it is looked at: each item of a list is, and a list of a million made a million errors)
    for name, most in MOST.items():
        rows = (doc.get("db") or {}).get(name)
        if isinstance(rows, list | dict) and len(rows) > most:
            raise ValueError(f"the backup holds more {name.replace('_', ' ')} than a clock keeps ({most} at most)")
    # and no list or mapping anywhere in it longer than the longest of those: each item of a list is checked, and a
    # million made a million errors and 1.1 GB (the sceptic, round Y)
    stack: list[Any] = [doc]
    while stack:
        v = stack.pop()
        if isinstance(v, list | dict):
            if len(v) > SHAPE_MOST:
                raise ValueError(f"the backup holds a list of more than {SHAPE_MOST} things, which no backup of Dawn's has")
            stack.extend(v.values() if isinstance(v, dict) else v)
            if isinstance(v, dict):
                stack.extend(v.keys())
        elif isinstance(v, str) and len(v) > TEXT_MOST:  # (a station's name of 1.9 MB was taken: security review, round Y)
            raise ValueError(f"the backup holds a text of more than {TEXT_MOST} characters, which no backup of Dawn's has")
    cfg_doc = doc.get("config") or {}
    if isinstance(cfg_doc, dict):
        tidy_names(cfg_doc, "backup")  # a backup from before the name rule is restored, not refused
        tidy_plain(cfg_doc, "backup")  # ...and so is one from before decoder arguments and the branch had to be plain
        cfg_doc = policy.own_pin(ctx.config, cfg_doc)  # a backup carries no PIN: this clock keeps the one it has
    cfg = DawnConfig.model_validate(cfg_doc)
    if isinstance(doc.get("db"), dict) and isinstance(doc["db"].get("alarms"), list):
        doc["db"]["alarms"] = [_check_alarm(dict(r)) for r in doc["db"]["alarms"]]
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
