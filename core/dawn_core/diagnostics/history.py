"""Signal and timing history for the Diagnostics graphs.

Sampled every 10 s from what the services already hold (no extra hardware access), folded into
one-minute buckets (average, minimum, maximum) and written as one SQLite row a minute, so a week
is ~10 000 small rows and an overnight problem can still be looked at after a reboot.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import select

from ..db.engine import Database
from ..db.models import MetricRow

log = logging.getLogger("dawn.diag.history")

# key -> (label, unit). Keys ending in .sync/.synced/.online/.flowing are fractions shown as %.
METRICS: dict[str, tuple[str, str]] = {
    "dab.snr": ("DAB SNR", "dB"),
    "dab.sync": ("DAB ensemble decoded", "%"),
    "dab.fic": ("DAB data-channel errors", "/min"),
    "dab.err": ("DAB decode errors (station playing)", "/min"),
    "dab.freq": ("DAB frequency correction", "Hz"),
    "dab.gain": ("Tuner gain", "dB"),
    "gps.used": ("Satellites used", ""),
    "gps.seen": ("Satellites in view", ""),
    "gps.snr": ("GPS signal (mean of used)", "dBHz"),
    "gps.fix": ("GPS fix (2 = 2D, 3 = 3D)", ""),
    "gps.hdop": ("GPS HDOP", ""),
    "gps.toff": ("GPS time arrives after the second", "ms"),
    "time.system": ("System clock offset", "ms"),
    "time.gps": ("GPS source offset", "ms"),
    "time.dab": ("DAB source offset", "ms"),
    "time.ntp": ("NTP source offset", "ms"),
    "time.synced": ("Clock synchronised", "%"),
    "net.online": ("Online", "%"),
    "net.wifi": ("Wi-Fi signal", "dBm"),
    "sys.temp": ("CPU temperature", "°C"),
    "sys.load": ("Load", ""),
    "sys.mem": ("Memory used", "%"),
    "display.lux": ("Room light", "lx"),
    "display.backlight": ("Backlight", "%"),
    "audio.flowing": ("Audio flowing while playing", "%"),
}
FRACTIONS = {k for k in METRICS if k.rsplit(".", 1)[1] in ("sync", "synced", "online", "flowing")}
HISTORY_CHUNK = 2000  # rows read at a time by series (a minute's row is some hundreds of bytes)


def first_row(since: datetime) -> Any:
    """The id of the first row of a window that begins at `since`, through the index on the rows' time (History.series),
    from an hour before it."""
    return select(MetricRow.id).where(MetricRow.at >= since - timedelta(hours=1)).order_by(MetricRow.at).limit(1)  # type: ignore[arg-type,operator]


class History:
    def __init__(self, db: Database):
        self.db = db
        self._minute: int | None = None  # epoch minute of the open bucket
        self._acc: dict[str, list[float]] = {}  # key -> [sum, n, min, max]

    # ---- sampling ----------------------------------------------------------
    def add(self, sample: dict[str, float | None], now: float | None = None) -> bool:
        """Fold one sample in; returns True when a finished minute was written."""
        now = now if now is not None else time.time()
        minute = int(now // 60)
        wrote = False
        if self._minute is not None and minute != self._minute and self._acc:
            self._write(self._minute, self._acc)
            wrote = True
            self._acc = {}
        self._minute = minute
        for k, v in sample.items():
            if v is None or k not in METRICS:
                continue
            v = float(v) * (100.0 if k in FRACTIONS else 1.0)
            a = self._acc.get(k)
            if a is None:
                self._acc[k] = [v, 1, v, v]
            else:
                a[0] += v
                a[1] += 1
                a[2] = min(a[2], v)
                a[3] = max(a[3], v)
        return wrote

    @staticmethod
    def _fold(acc: dict[str, list[float]]) -> dict[str, list[float]]:
        return {k: [round(a[0] / a[1], 3), round(a[2], 3), round(a[3], 3)] for k, a in acc.items() if a[1]}

    def _write(self, minute: int, acc: dict[str, list[float]]) -> None:
        at = datetime.fromtimestamp(minute * 60, UTC)
        try:
            with self.db.session() as s:
                s.add(MetricRow(at=at, data=json.dumps(self._fold(acc), separators=(",", ":"))))
                s.commit()
        except Exception:  # noqa: BLE001
            log.exception("cannot write history row")

    def prune(self, days: int) -> int:
        # (in batches: Database.prune_in_batches)
        return self.db.prune_in_batches(MetricRow, datetime.now(UTC) - timedelta(days=days))

    # ---- queries -----------------------------------------------------------
    def series(self, keys: list[str], hours: float, points: int = 240, now: float | None = None) -> dict[str, Any]:
        """{key: {label, unit, points: [[iso, avg, min, max], ...]}} over the last `hours`, in at most `points` buckets.
        The minute in progress is included, so a fresh page has something to show."""
        now = now if now is not None else time.time()
        start = now - hours * 3600
        keys = list(dict.fromkeys(k for k in keys if k in METRICS))  # each key once, whatever was asked
        width = max(60.0, hours * 3600 / max(1, points))
        buckets: dict[str, dict[int, list[float]]] = {k: {} for k in keys}

        def fold(t: float, data: dict[str, list[float]]) -> None:
            for k, per in buckets.items():
                v = data.get(k)
                if not v:
                    continue
                b = int((t - start) // width)
                cur = per.get(b)
                if cur is None:
                    per[b] = [v[0], 1, v[1], v[2]]
                else:
                    cur[0] += v[0]
                    cur[1] += 1
                    cur[2] = min(cur[2], v[1])
                    cur[3] = max(cur[3], v[2])

        # read in chunks, each whole before it is folded and the next is asked for: memory stays at a chunk and the
        # answer, and no read holds the database long, which a change waits for while Dawn's data disk is away (the
        # sceptic, round X: one read of 31 days held some 50 MiB, the rows fetched whole however the loop was written)
        since = datetime.fromtimestamp(start, UTC)
        # the window's first row found through the index on its time, from an hour before it (rows are written in time
        # order, but a clock set back makes a few out of it): chunks are read by id from there, not from the table's
        # first row (the sceptic, round Y: every read went through all 31 days' rows)
        with self.db.session() as s:
            first = s.exec(first_row(since)).first()
        last = (first - 1) if first is not None else None
        while last is not None:
            q = (select(MetricRow.id, MetricRow.at, MetricRow.data).where(MetricRow.at >= since, MetricRow.id > last)  # type: ignore[arg-type,operator]
                 .order_by(MetricRow.id).limit(HISTORY_CHUNK))  # type: ignore[arg-type]
            with self.db.session() as s:
                rows = s.exec(q).all()
            for _rid, at, raw in rows:
                at = at if at.tzinfo else at.replace(tzinfo=UTC)
                try:
                    fold(at.timestamp(), json.loads(raw))
                except ValueError:
                    continue
            if len(rows) < HISTORY_CHUNK:
                break
            last = rows[-1][0]
        if self._minute is not None and self._acc:
            fold(self._minute * 60.0, self._fold(self._acc))
        out: dict[str, Any] = {}
        for k, per in buckets.items():
            pts = [[datetime.fromtimestamp(start + (b + 0.5) * width, UTC).isoformat(timespec="seconds"), round(c[0] / c[1], 3), c[2], c[3]]
                   for b, c in sorted(per.items())]
            label, unit = METRICS[k]
            out[k] = {"label": label, "unit": unit, "points": pts}
        return out
