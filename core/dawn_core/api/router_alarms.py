from __future__ import annotations

import logging
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response

from ..alarms.schemas import AlarmIn, LeaveIn, TestRingIn
from ..alarms.service import AlarmConflict, AlarmService, RingBusy, TooManyAlarms
from ..audio.sources import source_problem
from ..context import DawnContext
from .deps import get_ctx

router = APIRouter(prefix="/api/alarms", tags=["alarms"])
log = logging.getLogger("dawn.api.alarms")


def alarms(ctx: DawnContext = Depends(get_ctx)) -> AlarmService:
    return ctx.svc(AlarmService)


def _version(if_match: str | None) -> str | None:
    """The version an If-Match header names (an ETag: quoted, maybe weak), or None when there is none or it is "*"."""
    if if_match is None:
        return None
    v = if_match.strip()
    if v.startswith("W/"):
        v = v[2:]
    v = v.strip().strip('"')
    return None if v in ("", "*") else v


def _conflict(a: AlarmService, e: AlarmConflict) -> HTTPException:
    """412: the alarm is no longer the version the client read. The current one comes back, so the client can show it."""
    try:
        current: Any = a.to_out(e.row).model_dump()
    except Exception:  # noqa: BLE001
        current = None
    return HTTPException(412, {"message": "This alarm was changed somewhere else meanwhile", "alarm": current})


@router.get("")
async def list_alarms(a: AlarmService = Depends(alarms)) -> list[dict[str, Any]]:
    out = []
    for r in a.rows():
        try:
            out.append(a.to_out(r).model_dump())
        except ValueError as e:  # a malformed row (hand edit, foreign backup) must not hide the others
            log.error("alarm %s cannot be listed: %s", r.id, e)
    return out


def _playable(source: str) -> None:
    """Refuse (422) a new sound that would not be played: the alarm would ring its backup chime instead, unannounced."""
    problem = source_problem(source)
    if problem:
        raise HTTPException(422, f"This sound cannot be played: {problem}")


@router.post("", status_code=201)
async def create_alarm(body: AlarmIn, a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    _playable(body.source)
    try:
        return a.to_out(a.create(body)).model_dump()
    except TooManyAlarms as e:
        raise HTTPException(409, str(e)) from e


@router.post("/snooze")
async def snooze(a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    return {"snoozed": await a.snooze()}


@router.post("/stop")
async def stop(a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    return {"stopped": await a.stop_ringing()}


@router.post("/test")
async def test_ring(body: TestRingIn, a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    try:
        await a.test_ring(source=body.source, label=body.label, volume=body.volume, ramp_seconds=body.ramp_seconds)
    except RingBusy as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@router.put("/leave")
async def set_leave(body: LeaveIn, a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    try:
        await a.set_leave(body.until)
    except ValueError as e:
        raise HTTPException(422, "until must be YYYY-MM-DD") from e
    return {"until": body.until}


@router.get("/holidays")
async def holidays(year: int | None = None, region: str | None = None, scope: str | None = None, a: AlarmService = Depends(alarms)) -> list[dict[str, Any]]:
    y = year or date.today().year
    return [{"date": d.isoformat(), "name": n, "regional": r} for d, n, r in a.calendar(region, scope).holidays_in(y)]


@router.post("/light-wake/dismiss")
async def dismiss_light(a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    await a.dismiss_light_wake()
    return {"ok": True}


@router.get("/{alarm_id}")
async def get_alarm(alarm_id: int, response: Response, a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    row = a.get(alarm_id)
    if not row:
        raise HTTPException(404)
    out = a.to_out(row).model_dump()
    response.headers["ETag"] = f'"{out["version"]}"'
    return out


@router.put("/{alarm_id}")
async def update_alarm(alarm_id: int, body: AlarmIn, a: AlarmService = Depends(alarms), if_match: str | None = Header(None)) -> dict[str, Any]:
    """Replace an alarm's settings. With If-Match (the `version` read earlier) a change made meanwhile by someone else
    is refused with 412 rather than overwritten; without it the last write wins, as it always has."""
    before = a.get(alarm_id)
    if before is None or before.source != body.source:  # an alarm keeps the sound it has while its time is changed
        _playable(body.source)
    try:
        row = a.update(alarm_id, body, expect=_version(if_match))
    except AlarmConflict as e:
        raise _conflict(a, e) from e
    except TooManyAlarms as e:  # (their texts together: texts.ALARMS_TEXT)
        raise HTTPException(409, str(e)) from e
    if not row:
        raise HTTPException(404)
    return a.to_out(row).model_dump()


@router.delete("/{alarm_id}")
async def delete_alarm(alarm_id: int, a: AlarmService = Depends(alarms), if_match: str | None = Header(None)) -> dict[str, Any]:
    try:
        ok = a.delete(alarm_id, expect=_version(if_match))
    except AlarmConflict as e:
        raise _conflict(a, e) from e
    if not ok:
        raise HTTPException(404)
    return {"ok": True}


@router.post("/{alarm_id}/test")
async def test_alarm(alarm_id: int, a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    row = a.get(alarm_id)
    if not row:
        raise HTTPException(404)
    try:
        await a.test_ring(row)
    except RingBusy as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@router.post("/{alarm_id}/skip-next")
async def skip_next(alarm_id: int, body: dict | None = None, a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    row = a.get(alarm_id)
    if not row:
        raise HTTPException(404)
    value = (body or {}).get("skip", not row.skip_next)
    a.set_skip_next(alarm_id, bool(value))
    return {"skip_next": bool(value)}


@router.post("/{alarm_id}/enabled")
async def set_enabled(alarm_id: int, body: dict, a: AlarmService = Depends(alarms)) -> dict[str, Any]:
    row = a.set_enabled(alarm_id, bool(body.get("enabled", True)))
    if not row:
        raise HTTPException(404)
    return {"enabled": row.enabled}
