"""Optional PIN authentication for the control UI.

No auth by default on the LAN. When `web.auth.pin` is set, /api/* requires a
session cookie obtained from POST /api/auth/login. The face (localhost) and the
WebSocket from localhost are exempt so the kiosk keeps working.

"Localhost" means the kiosk and the box's own programs, not everything that arrives from 127.0.0.1: a reverse
proxy on the box (`tailscale serve`, Caddy, nginx) connects from there too, on behalf of someone far away. Those
say so in a header (`is_local`).

A session is the expiry time signed with a key made of a random secret and the PIN, so a new PIN signs every
session out; the secret is also replaced when the PIN changes, so going back to an earlier PIN does not bring that
PIN's sessions back. While the database cannot be written (Dawn's data disk away, and the SD card's old copy read;
or a card gone read-only), the secret is one of this process's own, kept in memory: the copy's is as old as the copy,
and would sign again sessions ended on the disk since, and a copy without one could not be given one.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection

from ..config import DawnConfig
from ..context import DawnContext
from .guard import LOOPBACK, LoginLimiter, _addr, arrived_on, from_hotspot

log = logging.getLogger("dawn.auth")

COOKIE = "dawn_session"
EXEMPT_PREFIXES = ("/api/auth/", "/api/health", "/assets", "/face", "/static", "/manifest.webmanifest", "/sw.js")
# what a reverse proxy adds to the requests it passes on: tailscale serve (X-Forwarded-*, Tailscale-*), Caddy
# (X-Forwarded-*), nginx as usually set up (X-Real-IP, X-Forwarded-For), Cloudflare's tunnel (CF-Connecting-IP).
# Chromium on the box sends none of them. A forwarder that adds nothing (nginx with a bare proxy_pass, a TCP forward)
# cannot be told from the kiosk this way: README, Troubleshooting.
PROXY_HEADERS = ("forwarded", "via", "x-real-ip", "x-client-ip", "true-client-ip", "cf-connecting-ip", "x-original-forwarded-for")
PROXY_PREFIXES = ("x-forwarded-", "tailscale-")


def is_local(conn: HTTPConnection) -> bool:
    """Is this the clock's own kiosk (or another program on the box talking to it directly)? Then no PIN is asked.
    A request a proxy on the box passed on comes from the loopback address as well, and is not."""
    # _addr: a server listening on `::` reports the kiosk as ::ffff:127.0.0.1
    if _addr(conn.client.host if conn.client else None) not in LOOPBACK:
        return False
    return not any(name in PROXY_HEADERS or name.startswith(PROXY_PREFIXES) for name in (k.lower() for k in conn.headers.keys()))


def _secret(ctx: DawnContext) -> str:
    if ctx.db.mode != "rw":
        # (security review, round Q: a session revoked on the disk was good again with the disk away, and a copy with
        # no secret made every login fail)
        if not getattr(ctx, "auth_secret", None):
            ctx.auth_secret = secrets.token_hex(32)
        return ctx.auth_secret
    s = ctx.db.get("auth.secret")
    if not s:
        s = secrets.token_hex(32)
        ctx.db.set("auth.secret", s)
    return s


def _key(ctx: DawnContext) -> bytes:
    """What sessions are signed with. The PIN is part of it: sessions made under another PIN (or none) end with it."""
    return f"{_secret(ctx)}|{ctx.config.web.auth.pin or ''}".encode()


def _sign(ctx: DawnContext, exp: str) -> str:
    return hmac.new(_key(ctx), exp.encode(), hashlib.sha256).hexdigest()


def make_token(ctx: DawnContext) -> str:
    exp = int(time.time()) + ctx.config.web.auth.session_hours * 3600
    return f"{exp}.{_sign(ctx, str(exp))}"


def check_token(ctx: DawnContext, token: str | None) -> bool:
    if not token or "." not in token:
        return False
    exp_s, sig = token.split(".", 1)
    # ASCII digits only, and few of them: isdigit() is also true for digits int() refuses, and int() of a very long
    # string raises
    if not (exp_s.isascii() and exp_s.isdigit() and len(exp_s) <= 12) or int(exp_s) < time.time():
        return False
    # bytes: compare_digest raises on a str that is not ASCII, and the cookie is whatever the client sent
    return hmac.compare_digest(_sign(ctx, exp_s).encode(), sig.encode())


def _renew_mark(ctx: DawnContext) -> Path:
    """Left beside config.yaml when the PIN changes while Dawn's database cannot be written (its data disk away, say):
    the database's own secret, which signed the sessions made before, is renewed the next time it is in use, so that
    those sessions do not come back with it (security review, round S: a PIN changed, and changed back, while the
    disk was away, brought them back with the disk). Beside config.yaml, which the PIN is in: it lasts a reboot."""
    return ctx.cfg_mgr.path.with_name("auth-renew")


def install_auth(app: FastAPI, ctx: DawnContext) -> None:
    def new_pin_new_secret(old: DawnConfig, new: DawnConfig) -> None:
        if old.web.auth.pin != new.web.auth.pin:
            if ctx.db.mode != "rw":
                ctx.auth_secret = secrets.token_hex(32)
                try:
                    _renew_mark(ctx).touch()
                except OSError as e:
                    log.error("the sessions made before this PIN could come back with Dawn's database: %s cannot be written (%s)", _renew_mark(ctx), e)
            else:
                ctx.db.set("auth.secret", secrets.token_hex(32))

    ctx.cfg_mgr.on_change(new_pin_new_secret)
    if ctx.db.mode == "rw" and _renew_mark(ctx).exists():
        if ctx.db.try_set("auth.secret", secrets.token_hex(32)):
            _renew_mark(ctx).unlink(missing_ok=True)
            log.warning("the PIN was changed while Dawn's database could not be written: sessions made before then have ended")

    @app.middleware("http")
    async def auth_mw(request: Request, call_next):
        pin = ctx.config.web.auth.pin
        path = request.url.path
        if pin and path.startswith("/api") and not path.startswith(EXEMPT_PREFIXES):
            if not is_local(request) and not check_token(ctx, request.cookies.get(COOKIE)):
                return JSONResponse({"detail": "PIN required"}, status_code=401)
        return await call_next(request)

    limiter = LoginLimiter()
    app.state.login_limiter = limiter

    @app.post("/api/auth/login", tags=["auth"])
    async def login(body: dict, request: Request) -> JSONResponse:
        pin = ctx.config.web.auth.pin
        addr = request.client.host if request.client else "?"
        if from_hotspot(ctx, addr, arrived_on(request)):
            addr = "the setup hotspot"  # one allowance for all of it: a device there can take any of its 253 addresses in turn
        wait = limiter.locked(addr)
        if wait:
            return JSONResponse({"ok": False, "detail": f"Too many wrong PINs; try again in {wait:.0f} s."}, status_code=429,
                                headers={"Retry-After": str(int(wait) + 1)})
        # bytes: a guess that is not ASCII is a wrong PIN like any other (and counts), not an exception
        if pin and not hmac.compare_digest(str(body.get("pin", "")).encode(), pin.encode()):
            limiter.failed(addr)
            return JSONResponse({"ok": False}, status_code=401)
        limiter.succeeded(addr)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, make_token(ctx), max_age=ctx.config.web.auth.session_hours * 3600, httponly=True, samesite="lax")
        return resp

    @app.post("/api/auth/logout", tags=["auth"])
    async def logout() -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE)
        return resp

    @app.get("/api/auth/status", tags=["auth"])
    async def status(request: Request) -> dict:
        pin = ctx.config.web.auth.pin
        return {"required": bool(pin), "authenticated": (not pin) or check_token(ctx, request.cookies.get(COOKIE))}
