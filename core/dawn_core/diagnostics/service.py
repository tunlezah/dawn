"""DiagnosticsService: runs the checks, keeps the history, and publishes a short problem summary.

Checks run in the background every `diagnostics.check_interval_s` (and on demand from the page);
the history is sampled every 10 s from what the other services already hold.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..config import DawnConfig
from ..context import DawnContext
from ..services import Service
from ..state.ui import DiagnosticsSummary, DiagProblem
from ..tasks import spawn
from . import dab, gps, network, system, timepath
from .checks import AREAS, Check, summarise
from .history import History
from .host import Host, make_host
from .network import parse_wireless

log = logging.getLogger("dawn.diag")
SAMPLE_S = 10


def _broken(area: str, e: BaseException) -> Check:
    return Check(f"{area}.diagnostics", area, "Diagnostics", "warn", f"Could not run these checks: {type(e).__name__}: {e}",
                 "This is a bug in the checks themselves; the log has the details.")


class DiagnosticsService(Service):
    name = "diagnostics"

    def __init__(self, ctx: DawnContext):
        self.ctx = ctx
        self.host: Host = make_host(ctx)
        self.history = History(ctx.db)
        self._tasks: list[asyncio.Task[None]] = []
        self._lock = asyncio.Lock()
        self.report: dict[str, Any] | None = None
        self._report_at = 0.0
        self._wifi_dbm: float | None = None
        self._problems: dict[str, Check] = {}  # last published, to log what appears and clears
        self._pruned_at = time.monotonic()
        self._series_cache: dict[tuple[tuple[str, ...], float, int], tuple[float, dict[str, Any]]] = {}
        # one history read at a time: each holds a read of the database open while it folds what it reads, and a
        # change waits for it while Dawn's data disk is away (security review and the sceptic, round W)
        self._series_lock = asyncio.Lock()

    async def start(self) -> None:
        await self._prune()
        self._tasks = [spawn(self._sample_loop(), name="diag-sample"), spawn(self._check_loop(), name="diag-checks")]
        lv = self.ctx.liveness
        lv.register("diag-sample", max_age_s=SAMPLE_S * 6 + 60, restart=self.restart_loop)
        lv.register("diag-checks", max_age_s=3 * self.ctx.config.diagnostics.check_interval_s + 300, restart=self.restart_loop)
        lv.task("diag-sample", self._tasks[0])
        lv.task("diag-checks", self._tasks[1])

    async def restart_loop(self) -> None:
        """Both loops again (whichever died: they are cheap)."""
        for t in self._tasks:
            if not t.done():
                t.cancel()
        self._tasks = [spawn(self._sample_loop(), name="diag-sample"), spawn(self._check_loop(), name="diag-checks")]
        self.ctx.liveness.task("diag-sample", self._tasks[0])
        self.ctx.liveness.task("diag-checks", self._tasks[1])

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await self.host.close()

    async def on_config(self, old: DawnConfig, new: DawnConfig) -> None:
        if old.diagnostics.history_days > new.diagnostics.history_days or old.diagnostics.events_days > new.diagnostics.events_days:
            await self._prune()

    async def _prune(self) -> None:
        """Keep only `history_days` of metrics and `events_days` of events (at start and once an hour: a clock that
        never restarts must not grow its database for ever)."""
        d = self.ctx.config.diagnostics
        if self.ctx.db.mode not in ("rw", "away"):
            # read-only: nothing can be deleted; in-memory: a thread would see another, empty database. Away, the copy
            # worked on is in memory (/run) and grows by a row a minute: it is kept short too (the sceptic, round S)
            return
        try:
            n = await asyncio.to_thread(self.history.prune, d.history_days)
            if n:
                log.info("history: pruned %d rows older than %d days", n, d.history_days)
        except Exception:  # noqa: BLE001
            log.exception("history prune failed")
        n = await asyncio.to_thread(self.ctx.db.prune_events, d.events_days)
        if n:
            log.info("events: pruned %d rows older than %d days", n, d.events_days)

    # ---- checks ------------------------------------------------------------
    async def _check_loop(self) -> None:
        await asyncio.sleep(20)  # let the other services settle after boot
        while True:
            self.ctx.liveness.beat("diag-checks")
            try:
                await self.run(max_age_s=0)
            except Exception:  # noqa: BLE001
                log.exception("diagnostics run failed")
            await asyncio.sleep(self.ctx.config.diagnostics.check_interval_s)

    async def collect(self, fresh: bool = False) -> dict[str, Any]:
        ctx, host = self.ctx, self.host
        names = ["dab", "gps", "network", "system"]
        got = await asyncio.gather(dab.collect(ctx, host), gps.collect(ctx, host), network.collect(ctx, host), system.collect(ctx, host),
                                   return_exceptions=True)
        facts: dict[str, Any] = dict(zip(names, got, strict=True))
        try:
            g = facts["gps"] if not isinstance(facts["gps"], BaseException) else {"enabled": False, "detail": {}, "unit": None}
            d = facts["dab"] if not isinstance(facts["dab"], BaseException) else {"enabled": False, "mux": None}
            online = facts["network"]["online"] if not isinstance(facts["network"], BaseException) else ctx.store.state.system.network.online
            facts["time"] = await timepath.collect(ctx, host, g, d, online, fresh=fresh)
        except Exception as e:  # noqa: BLE001
            facts["time"] = e
        return facts

    @staticmethod
    def build_checks(facts: dict[str, Any]) -> list[Check]:
        out: list[Check] = []
        for area, mod in (("dab", dab), ("gps", gps), ("time", timepath), ("network", network), ("system", system)):
            f = facts.get(area)
            if isinstance(f, BaseException):
                log.error("diagnostics: collecting %s failed: %r", area, f)
                out.append(_broken(area, f))
                continue
            try:
                out += mod.checks(f)  # type: ignore[attr-defined]
            except Exception as e:  # noqa: BLE001
                log.exception("diagnostics: %s checks failed", area)
                out.append(_broken(area, e))
        return sorted(out, key=lambda c: AREAS.index(c.area) if c.area in AREAS else 99)

    async def run(self, max_age_s: float = 3.0, fresh: bool = False) -> dict[str, Any]:
        """`fresh` (Check again, after a fix) also re-reads what is otherwise reused for a while (sudo chronyc)."""
        async with self._lock:
            if self.report is not None and time.monotonic() - self._report_at < max_age_s:
                return self.report
            facts = await self.collect(fresh=fresh)
            checks = self.build_checks(facts)
            s = summarise(checks)
            self.report = {
                "generated_at": self.ctx.store.iso(), "counts": s["counts"], "checks": [c.as_dict() for c in checks],
                "facts": {k: v for k, v in facts.items() if not isinstance(v, BaseException)},
            }
            self._report_at = time.monotonic()
            self._publish(s["problems"])
            return self.report

    def invalidate(self) -> None:
        """After a fix action: the next report re-checks instead of serving the cached one."""
        self._report_at = 0.0
        self.host.forget()

    async def live(self, area: str) -> dict[str, Any]:
        """One area right now, without the rest (the DAB antenna meter polls this every second)."""
        mod = {"dab": dab, "gps": gps}[area]
        f = await mod.collect(self.ctx, self.host)
        return {"generated_at": self.ctx.store.iso(), "facts": f, "checks": [c.as_dict() for c in mod.checks(f)]}

    def _publish(self, problems: list[Check]) -> None:
        # the journal gets a line when a problem appears or clears, so an overnight fault can be found afterwards
        now = {p.id: p for p in problems}
        for pid, p in now.items():
            if pid not in self._problems:
                log.warning("problem: %s (%s): %s", p.title, pid, p.detail)
        for pid in self._problems.keys() - now.keys():
            log.info("cleared: %s", pid)
        self._problems = now
        st = self.ctx.store.state
        st.diagnostics = DiagnosticsSummary(
            updated_at=self.ctx.store.iso(), fail=sum(1 for p in problems if p.status == "fail"), warn=sum(1 for p in problems if p.status == "warn"),
            problems=[DiagProblem(id=p.id, area=p.area, title=p.title, status=p.status, detail=p.detail) for p in problems[:8]],  # type: ignore[arg-type]
        )
        self.ctx.store.touch()

    # ---- history -----------------------------------------------------------
    async def series(self, keys: list[str], hours: float, points: int) -> dict[str, Any]:
        """History for the graphs. Several open pages poll the same ranges: answers are reused for 20 s."""
        key = (tuple(sorted(set(keys))), round(hours, 2), points)
        now = time.monotonic()
        for k in [k for k, (at, _) in self._series_cache.items() if now - at >= 20]:  # (gone at every look past 20 s)
            del self._series_cache[k]
        hit = self._series_cache.get(key)
        if hit:
            return hit[1]
        async with self._series_lock:
            hit = self._series_cache.get(key)  # (made meanwhile by the read before)
            if hit and time.monotonic() - hit[0] < 20:
                return hit[1]
            out = await asyncio.to_thread(self.history.series, list(key[0]), hours, points)
        # (4 answers at most, each reused for 20 s and let go at the first look after: each can be some MiB, and 32 of
        # them were kept until a 33rd came; security review, round X)
        now = time.monotonic()
        while len(self._series_cache) >= 4:
            del self._series_cache[next(iter(self._series_cache))]
        self._series_cache[key] = (now, out)
        return out

    async def _sample_loop(self) -> None:
        while True:
            self.ctx.liveness.beat("diag-sample")
            try:
                sample = await self.sample()
                await asyncio.to_thread(self.history.add, sample)
                if time.monotonic() - self._pruned_at > 3600:
                    self._pruned_at = time.monotonic()
                    await self._prune()
            except Exception:  # noqa: BLE001
                log.exception("history sample failed")
            await asyncio.sleep(SAMPLE_S)

    async def sample(self) -> dict[str, float | None]:
        st = self.ctx.store.state
        out: dict[str, float | None] = {}
        now = time.time()
        try:
            from ..dab.service import DabService

            d = self.ctx.svc(DabService)
            m = d.last_mux if d.last_mux_at and now - d.last_mux_at < 20 else None
            if m is not None:
                out["dab.sync"] = 1.0 if m.sync else 0.0
                if m.sync:
                    out.update({"dab.snr": m.snr, "dab.freq": m.freq_correction_hz, "dab.fic": d.fic_errors_per_min})
                out["dab.gain"] = m.gain_db
            np = st.now_playing
            r = d.error_rates.get(np.station_sid or "") if np.source == "dab" else None
            if r and now - r["at"] < 120:
                out["dab.err"] = r["frame"] + r["rs"] + r["aac"]
        except KeyError:
            pass
        try:
            from ..timesync.service import TimeSourceService

            g = self.ctx.svc(TimeSourceService).gps
            if g is not None and g.connected:
                fx = g.fix
                out.update({"gps.used": fx.sats_used, "gps.seen": fx.sats_seen, "gps.snr": fx.snr_summary()[0], "gps.fix": fx.mode,
                            "gps.hdop": fx.hdop if fx.hdop is not None and fx.hdop < 50 else None})
                if fx.toff_ms is not None and fx.toff_at and now - fx.toff_at < 30:
                    out["gps.toff"] = -fx.toff_ms
        except KeyError:
            pass
        ts = st.time_sources
        if ts.chrony_available:
            out["time.synced"] = 1.0 if ts.synced else 0.0
            out["time.system"] = ts.system_offset_ms
            for kind in ("gps", "dab"):
                src = next((s for s in ts.sources if s.kind == kind and s.live), None)
                out[f"time.{kind}"] = src.offset_ms if src else None
            ntp = [s.offset_ms for s in ts.sources if s.kind == "ntp" and s.live and s.offset_ms is not None]
            out["time.ntp"] = min(ntp, key=abs) if ntp else None
        out["net.online"] = 1.0 if st.system.network.online else 0.0
        w = parse_wireless(await self.host.read("/proc/net/wireless") or "")
        out["net.wifi"] = next(iter(w.values()))["level_dbm"] if w else None
        out.update({"power.cool": 1.0 if st.power.cool else 0.0})
        out.update({"sys.temp": st.system.cpu_temp_c, "sys.load": st.system.load1, "sys.mem": st.system.mem_used_percent,
                    "display.lux": st.display.lux, "display.backlight": st.display.brightness})
        if st.audio.active_source != "none":
            out["audio.flowing"] = 1.0 if (st.audio.audio_flowing or st.airplay.playing or st.bluetooth.playing) else 0.0
        return out

