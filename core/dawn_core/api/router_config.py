from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError

from ..config import DawnConfig, policy
from ..config.loader import dump_doc
from ..context import DawnContext
from ..texts import short_loc, unsendable
from .deps import get_ctx

router = APIRouter(prefix="/api/config", tags=["config"])


def _errors(e: ValidationError) -> list[dict[str, Any]]:
    """pydantic error dicts contain exception objects in ctx; make them JSON-safe. The first 20, and how many more (the
    sceptic, round Y: 64 KiB of settings made 32,000 errors, an answer of 3 MiB)."""
    errors = e.errors(include_url=False, include_context=False, include_input=False)
    out: list[dict[str, Any]] = [{"loc": short_loc(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type", "")} for err in errors[:20]]
    if len(errors) > 20:
        out.append({"loc": [], "msg": f"and {len(errors) - 20} more", "type": "more"})
    return out


def shown(cfg: DawnConfig) -> dict[str, Any]:
    """The configuration as the API gives it out: everything, except that a PIN reads `********`."""
    return policy.redact(cfg.model_dump(mode="json"))


@router.get("")
def get_config(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    return shown(ctx.config)


@router.get("/schema")
def get_schema() -> dict[str, Any]:
    """The JSON Schema of config.yaml. Settings that are only changed on the clock itself are marked `readOnly`."""
    return policy.mark_schema(DawnConfig.model_json_schema())


@router.get("/yaml")
def get_yaml(ctx: DawnContext = Depends(get_ctx)) -> dict[str, str]:
    return {"path": str(ctx.cfg_mgr.path), "yaml": dump_doc(shown(ctx.config))}


@router.get("/defaults")
def get_defaults() -> dict[str, Any]:
    return DawnConfig().model_dump(mode="json")


def _sendable(doc: Any) -> None:
    """422 for what no answer could carry (texts.unsendable): saved, it made the settings page, the state and the
    backup answer 500 until the file was mended by hand (security review, round AA)."""
    said = unsendable(doc)
    if said:
        raise HTTPException(422, detail=f"the settings hold {said}, which no answer could carry")


@router.patch("")
async def patch_config(patch: dict[str, Any], ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """Deep-merge a partial document into the config, validate, write and hot-apply. A change to a setting that
    belongs to the install (programs, paths, addresses, wiring: config/policy.py) is refused with 403."""
    _sendable(patch)
    try:
        new = await ctx.cfg_mgr.update(policy.unmask(ctx.config, patch), policy=policy.refuse_locked)
    except ValidationError as e:
        raise HTTPException(422, detail=_errors(e)) from e
    except policy.LockedSetting as e:
        raise HTTPException(403, detail=str(e)) from e
    return shown(new)


@router.put("")
async def put_config(doc: dict[str, Any], ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """Replace the whole document. The settings that belong to the install keep the values the clock has."""
    _sendable(doc)
    try:
        new = await ctx.cfg_mgr.replace(policy.absent_pin(ctx.config, policy.unmask(ctx.config, doc)), policy=policy.keep_locked)
    except ValidationError as e:
        raise HTTPException(422, detail=_errors(e)) from e
    return shown(new)


@router.post("/reload")
async def reload_config(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    ok = await ctx.cfg_mgr.reload()
    return {"ok": ok, "error": ctx.cfg_mgr.last_error}
