from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from ..config.loader import explain
from ..context import DawnContext
from ..logging_setup import RING
from ..system import backup, power, update
from .deps import get_ctx

router = APIRouter(prefix="/api/system", tags=["system"])
wifi_router = APIRouter(prefix="/api/wifi", tags=["wifi"])


@router.get("/backup")
async def get_backup(ctx: DawnContext = Depends(get_ctx)) -> JSONResponse:
    doc = backup.make_backup(ctx)
    name = f"dawn-backup-{ctx.store.now().strftime('%Y%m%d-%H%M')}.json"
    return JSONResponse(doc, headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _not_json(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


@router.post("/restore")
async def post_restore(request: Request, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    # (the body is read once the backup can be restored: one refused is not parsed; security review, round W)
    if ctx.db.mode != "rw":
        # the alarms, presets and stations would be kept only until dawn-core starts again, and the backup's settings
        # (config.yaml) for good: the two would not match (the sceptic, round O)
        # (and what they would last, as the notice on every page says: the sceptic, round S)
        lasts = f"they would last only {ctx.db.keeps}" if ctx.db.keeps else "they could not be saved at all"
        raise HTTPException(409, f"Dawn cannot save its alarms, presets and stations for good right now ({ctx.db.open_error or 'its database is not writable'}): "
                                 f"restored now, {lasts}, and the backup's settings would stay for good. Put that right "
                                 "first (Settings → Diagnostics → System → Database says how), then restore.")
    try:
        # (NaN and Infinity are not JSON: every answer with one in, the backup's too, would be a 500)
        doc = json.loads(await request.body(), parse_constant=_not_json)
    except (ValueError, RecursionError) as e:  # (nested past what Python reads: security review, round X)
        raise HTTPException(422, "that is not a backup of Dawn's: it is not JSON Dawn reads") from e
    if not isinstance(doc, dict):
        raise HTTPException(422, "that is not a backup of Dawn's")
    kept: list[str] = []  # settings that belong to the install: the backup's values for them are not taken
    try:
        counts = await backup.restore_backup(ctx, doc, kept=kept)
    except ValidationError as e:
        # not str(e): pydantic quotes the document it refused, and this clock's PIN has been put into that by then
        raise HTTPException(422, explain(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(422, str(e)[:2000]) from e  # (what is said, not a book: security review, round Y)
    return {"ok": True, "restored": counts, "kept": kept}


@router.put("/hostname")
async def set_hostname(body: dict[str, str], ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    name = "".join(c for c in body.get("hostname", "") if c.isalnum() or c == "-")[:63]
    if not name:
        raise HTTPException(422, "invalid hostname")
    if not ctx.sim:
        import asyncio

        proc = await asyncio.create_subprocess_exec(ctx.config.system.sudo_binary, "-n", "/usr/local/bin/dawn-set-hostname", name)
        try:
            await asyncio.wait_for(proc.wait(), 60)
        except TimeoutError:
            proc.kill()
            raise HTTPException(504, "hostname change did not finish in 60 s") from None
        if proc.returncode:
            raise HTTPException(500, "hostname change failed")
    await ctx.cfg_mgr.update({"general": {"hostname": name}})
    ctx.store.state.system.hostname = name
    ctx.store.touch()
    return {"hostname": name}


@router.post("/update")
async def start_update(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        await update.run_update(ctx)
    except update.UpdateRefused as e:
        raise HTTPException(409, f"Not now: {e}.") from e
    return {"started": True}


@router.post("/update/check")
async def check_update(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    return await update.check(ctx)


@wifi_router.get("/networks")
async def wifi_networks(ctx: DawnContext = Depends(get_ctx)) -> list[dict[str, Any]]:
    from ..net.service import NetworkService

    try:
        return await ctx.svc(NetworkService).wifi_networks()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)) from e


@wifi_router.post("/connect")
async def wifi_connect(body: dict[str, str], ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    from ..net.service import NetworkService

    ssid = body.get("ssid", "")
    if not ssid:
        raise HTTPException(422, "ssid required")
    try:
        msg = await ctx.svc(NetworkService).wifi_connect(ssid, body.get("psk") or None)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)) from e
    return {"ok": True, "message": msg}


class ShutdownBody(BaseModel):
    confirm: bool = False


@router.post("/shutdown")
async def shutdown(body: ShutdownBody | None = None, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """With an alarm or nap due within a day, `{"confirm": true}` is needed (409 says which alarm); never while ringing."""
    try:
        await power.shutdown(ctx, confirmed=bool(body and body.confirm), source="api")
    except power.ShutdownRefused as e:
        raise HTTPException(409, f"Not shut down: {e}.") from e
    return {"ok": True}


@router.post("/reboot")
async def reboot(ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    await power.reboot(ctx)
    return {"ok": True}


@router.get("/logs")
async def logs(lines: int = 200, ctx: DawnContext = Depends(get_ctx)) -> dict[str, Any]:
    """Recent log lines: journald on the Pi (dawn-core, dawn-dab and dawn-timed), the in-memory ring buffer otherwise."""
    lines = max(10, min(lines, ctx.config.system.log_tail_lines))
    if not ctx.sim:
        # On the Pi dawn is a system account: its units' lines are in the system journal, which it cannot read, and
        # plain journalctl answered with nothing (so this page only ever showed dawn-core's own memory). The one sudo
        # rule for it (deploy/sudoers/dawn, DAWN_LOGS) has exactly these arguments. Without that rule (a developer's
        # machine, an install whose sudoers is older) journalctl is asked directly, as before.
        out = await _journal_cached(ctx.config.system.sudo_binary)
        if out:
            return {"source": "journald", "lines": out[-lines:]}
    return {"source": "memory", "lines": [f"{r['ts']} {r['level']:<7} {r['logger']}: {r['msg']}" for r in RING.records[-lines:]]}


# the argument list of the sudo rule DAWN_LOGS, word for word; 2000 is the most system.log_tail_lines can be
JOURNAL_CMD = ("journalctl", "-u", "dawn-core", "-u", "dawn-dab", "-u", "dawn-timed", "-n", "2000", "--no-pager", "-o", "short-iso")


JOURNAL_CACHE_S = 5.0
JOURNAL_WAIT_S = 5.0
_journal_last: tuple[float, list[str]] = (float("-inf"), [])
_journal_lock: asyncio.Lock | None = None
# journalctl runs that took longer than JOURNAL_WAIT_S, still being read to their end (see _journal)
_journal_late: set[asyncio.Task[None]] = set()


async def _journal_cached(sudo: str) -> list[str]:
    """The journal's last 2000 lines for the three units, asked for at most once in JOURNAL_CACHE_S: each ask starts
    sudo and journalctl as root, and sudo writes a few lines of its own into dawn-core's journal. A page that polls,
    or a client that keeps asking, gets the same answer; requests that arrive together share one run. While a run
    that took too long is still going, no other is started beside it: a journal slow to read (a large one on a slow
    SD card) would otherwise gather one more root journalctl every few seconds."""
    global _journal_last, _journal_lock
    if _journal_lock is None:
        _journal_lock = asyncio.Lock()
    async with _journal_lock:
        at, out = _journal_last
        if time.monotonic() - at < JOURNAL_CACHE_S or _journal_late:
            return out
        out = await _journal([sudo, "-n", *JOURNAL_CMD]) or await _journal(list(JOURNAL_CMD))
        _journal_last = (time.monotonic(), out)
        return out


async def _journal(cmd: list[str]) -> list[str]:
    """The lines a journalctl command prints; none when it cannot run, fails, or takes more than JOURNAL_WAIT_S."""

    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return []
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), JOURNAL_WAIT_S)
    except TimeoutError:
        with suppress(OSError):  # gone already; or sudo, which runs as root and does not take a signal from dawn
            proc.kill()
        # What it still prints is read, and dropped, until it ends: left unread, it would stop on a full pipe and never
        # end, and sudo's journalctl is root's, so dawn could not stop it either.
        late = asyncio.create_task(_read_to_end(proc))
        _journal_late.add(late)
        late.add_done_callback(_journal_late.discard)
        return []
    return out.decode(errors="ignore").splitlines() if proc.returncode == 0 and out.strip() else []


async def _read_to_end(proc: asyncio.subprocess.Process) -> None:
    with suppress(Exception):
        if proc.stdout is not None:
            while await proc.stdout.read(1 << 16):
                pass
        await proc.wait()
