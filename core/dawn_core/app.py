"""FastAPI application factory."""

from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import router_config, router_state, ws
from .api.limits import BodyLimit
from .config import ConfigManager
from .context import DawnContext
from .texts import short_loc
from .wiring import build_services

log = logging.getLogger("dawn.app")


def find_web_dist(override: str | None) -> Path | None:
    candidates = []
    if override:
        candidates.append(Path(override))
    env = os.environ.get("DAWN_WEB_DIST")
    if env:
        candidates.append(Path(env))
    candidates.append(Path(__file__).resolve().parents[2] / "web" / "dist")
    candidates.append(Path("/opt/dawn/web/dist"))
    for c in candidates:
        if (c / "index.html").exists():
            return c
    return None


# No page of another site may show Dawn's in a frame (a click on an invisible Shut down or Delete is still a click on
# the real page, which the X-Dawn-Client check cannot tell from an intended one); nothing is guessed to be a script
# from its content; and addresses on the clock are not handed to other sites as referrers.
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
_ORIGIN = re.compile(r"https?://[A-Za-z0-9.\-]+(:[0-9]{1,5})?|https?://\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?")


VALIDATION_ERRORS_SHOWN = 20  # (a 422 answer: what was wrong, the first of it)


def security_headers(cors_origins: list[str]) -> dict[str, str]:
    """The headers every answer carries. An origin the owner listed in `web.cors_origins` may already call the API
    and open the live connection; it may also show the clock's pages in a frame (a dashboard with the clock in it).
    Only what is plainly an origin goes into the header."""
    allowed = [o for o in (c.strip().rstrip("/") for c in cors_origins) if _ORIGIN.fullmatch(o)]
    if not allowed:
        return SECURITY_HEADERS
    out = dict(SECURITY_HEADERS)
    del out["X-Frame-Options"]  # it can only say all or nothing; frame-ancestors is what browsers go by
    out["Content-Security-Policy"] = "frame-ancestors 'self' " + " ".join(dict.fromkeys(allowed))
    return out


def file_under(root: Path, path: str) -> Path | None:
    """The file `path` names inside `root` (already resolved), or None. `root / path` alone is not enough: an absolute
    `path` replaces the root (`dist / "/etc/passwd"` is `/etc/passwd`) and `..` walks out of it, and the fallback route
    below is served to anyone, PIN or not."""
    try:
        candidate = (root / path).resolve()
        if candidate.is_relative_to(root) and candidate.is_file():
            return candidate
    except (OSError, ValueError, RuntimeError):
        # a NUL in the path (ValueError), a name too long (OSError), a symlink loop (OSError from Python 3.13,
        # RuntimeError before it; the Pi runs 3.11)
        pass
    return None


def create_app(cfg_mgr: ConfigManager | None = None) -> FastAPI:
    cfg_mgr = cfg_mgr or ConfigManager()
    ctx = DawnContext(cfg_mgr)
    hub = ws.WsHub()
    ctx.ws_hub = hub

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await ctx.store.start()
        # the pump carries every change to the face; sysinfo touches the store each heartbeat, so it runs every few s
        ctx.liveness.register("state-pump", max_age_s=60, gates_watchdog=True, restart=ctx.store.restart_loop)
        ctx.liveness.task("state-pump", ctx.store._task)
        ctx.store.subscribe(lambda _s: hub.broadcast(ctx.store.snapshot()))
        build_services(ctx)
        await ctx.registry.start_all()
        await cfg_mgr.start()
        ctx.refresh_settings_summary()
        log.info("dawn-core %s started (sim=%s)", __version__, ctx.sim)
        try:
            yield
        finally:
            await cfg_mgr.stop()
            await ctx.registry.stop_all()
            await ctx.store.stop()

    app = FastAPI(title="Dawn", version=__version__, lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.ctx = ctx
    app.state.ws_hub = hub
    # same-origin only, unless origins are listed by name: "*" (the old default, still in some config files) would let
    # any page on the network pass the X-Dawn-Client check through a preflighted fetch
    origins = [o for o in cfg_mgr.config.web.cors_origins if o.strip() != "*"]
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

    from .api.auth import install_auth
    from .api.guard import install_guard

    install_auth(app, ctx)

    @app.middleware("http")
    async def activity_mw(request, call_next):
        # a change made from the web (not a read, and not the face's own heartbeat) is someone using the clock
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
            ctx.note_activity()
        return await call_next(request)

    # added last, so it runs first: a refused request reaches neither the activity note, auth, nor the routes
    app.state.host_check = install_guard(app, ctx)
    # ... and before it, the size of a request's body: nothing reads one larger than a route takes (api/limits.py)
    app.add_middleware(BodyLimit)

    @app.middleware("http")
    async def headers_mw(request, call_next):
        # on every answer, the guard's refusals included. A route that sets one of these itself keeps its own.
        response = await call_next(request)
        for name, value in security_headers(ctx.config.web.cors_origins).items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        # what was wrong, the first few things, each by where and what: FastAPI's own answer had every error with the
        # input that made it, and 64 KiB of {"days": [{}, {}, ...]} made 21,841 of them, an answer of 2 MiB (security
        # review, round X)
        errors = exc.errors()
        shown = [{k: (short_loc(e[k]) if k == "loc" else e[k]) for k in ("loc", "msg", "type") if k in e} for e in errors[:VALIDATION_ERRORS_SHOWN]]
        more = {"more": len(errors) - len(shown)} if len(errors) > len(shown) else {}
        return JSONResponse({"detail": shown, **more}, status_code=422)

    @app.exception_handler(Exception)
    async def crashed(request: Request, exc: Exception) -> PlainTextResponse:
        # the answer to a request that raised is made outside every middleware; it is still an answer. The exception
        # is raised again after it (Starlette does), so the log has it as before.
        return PlainTextResponse("Internal Server Error", status_code=500, headers=security_headers(ctx.config.web.cors_origins))

    app.include_router(router_state.router)
    app.include_router(router_config.router)
    app.include_router(ws.router)
    from .api.registry import include_phase_routers

    include_phase_routers(app)

    dist = find_web_dist(cfg_mgr.config.web.static_dir)
    if dist:
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
        if (dist / "static").exists():
            app.mount("/static", StaticFiles(directory=dist / "static"), name="static")
        face_index = dist / "face" / "index.html"
        index = dist / "index.html"

        @app.get("/face", include_in_schema=False)
        @app.get("/face/{path:path}", include_in_schema=False)
        async def face_spa(path: str = "") -> FileResponse:
            return FileResponse(face_index if face_index.exists() else index)

        for name in ("manifest.webmanifest", "sw.js", "favicon.svg", "icon-192.png", "icon-512.png", "robots.txt"):
            if (dist / name).exists():

                def _mk(p: Path):
                    async def f() -> FileResponse:
                        return FileResponse(p)

                    return f

                app.add_api_route(f"/{name}", _mk(dist / name), include_in_schema=False)

        dist_root = dist.resolve()

        @app.get("/{path:path}", include_in_schema=False)
        async def control_spa(path: str, request: Request):
            if path.startswith("api/") or path == "ws":
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            # only files inside the web root; anything else (a route of the single-page app, or an attempt to walk
            # out of the root) gets the app itself
            candidate = file_under(dist_root, path) if path else None
            return FileResponse(candidate or index)

        log.info("serving web UI from %s", dist)
    else:
        log.warning("web/dist not found; API only (run `make web-build`)")

        @app.get("/", include_in_schema=False)
        async def no_ui() -> JSONResponse:
            return JSONResponse({"detail": "web UI not built; see /api/docs"})

    return app
