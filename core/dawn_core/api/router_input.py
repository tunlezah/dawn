"""Input injection (sim, tests, the face's touch surface) and face controls."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..context import DawnContext
from ..face.service import FaceService
from ..inputs.service import InputService
from .deps import get_ctx

router = APIRouter(prefix="/api", tags=["input", "face"])

EVENTS = {"encoder_cw", "encoder_ccw", "encoder_push", "encoder_long", "button_down", "button_up", "button_short", "button_long", "touch"}


class InputBody(BaseModel):
    event: str
    value: Any = None


class MenuBody(BaseModel):
    open: bool
    page: str | None = None


class DemoBody(BaseModel):
    mode: str | None = None


class SetupBody(BaseModel):
    open: bool = True


@router.post("/input")
async def inject(body: InputBody, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    if body.event not in EVENTS:
        raise HTTPException(400, f"unknown event; expected one of {sorted(EVENTS)}")
    await ctx.svc(InputService).inject(body.event)
    return {"ok": True, "face": ctx.store.state.face.mode}


@router.post("/face/touch")
async def face_touch(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    await ctx.svc(InputService).inject("touch")
    return {"ok": True, "face": ctx.store.state.face.mode}


@router.post("/face/menu")
async def face_menu(body: MenuBody, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    ctx.svc(FaceService).set_menu(body.open, body.page)
    return {"ok": True}


@router.post("/face/setup")
async def face_setup(body: SetupBody, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """The face's "No Wi-Fi" chip: show the full Setup screen (SSID, password, QR code) for a while."""
    ok = ctx.svc(FaceService).open_setup(body.open)
    return {"ok": ok, "face": ctx.store.state.face.mode}


class AlarmsBody(BaseModel):
    open: bool = True


@router.post("/face/alarms")
async def face_alarms(body: AlarmsBody, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """The menu's Alarms tile (open) and alarm management's Back (closed): while it is open the encoder moves through
    it. Refused (ok false) over a ringing alarm."""
    ok = ctx.svc(FaceService).open_alarms(body.open)
    return {"ok": ok, "open": ctx.store.state.face.alarms_open}


@router.post("/face/alarms/activity")
async def face_alarms_activity(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """A finger on alarm management: hold its auto-close timer (inputs.alarms_timeout_s)."""
    return {"ok": True, "open": ctx.svc(FaceService).alarms_activity()}


@router.post("/face/menu/activity")
async def face_menu_activity(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """A finger is on the open menu (slider drag, tile press): hold the auto-close timer."""
    return {"ok": True, "open": ctx.svc(FaceService).menu_activity()}


@router.post("/face/dismiss")
async def face_dismiss(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    face = ctx.svc(FaceService)
    face.dismiss_message()
    try:
        from ..alarms.service import AlarmService

        await ctx.svc(AlarmService).dismiss_light_wake()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@router.post("/face/wake")
async def face_wake(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    ctx.svc(FaceService).wake()
    return {"ok": True}


@router.post("/face/demo")
async def face_demo(body: DemoBody, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """Force a face mode (screenshots, kiosk checks). Only setup/message/standby etc; null clears."""
    if body.mode == "setup" and ctx.store.state.face.setup is None:
        from ..state.ui import SetupInfo

        # a picture of the setup screen, not the setup screen: the real hotspot password is not put on show
        ctx.store.state.face.setup = SetupInfo(ssid="Dawn-Setup", password="demo-only", url=f"http://10.42.0.1:{ctx.config.web.port}/", qr_payload="WIFI:T:WPA;S:Dawn-Setup;P:demo-only;;")
    ctx.svc(FaceService).set_demo(body.mode)
    return {"ok": True, "face": ctx.store.state.face.mode}
