"""What is using the CPU, by systemd unit: /proc sampled twice, each process mapped to its unit through its cgroup.

Heat protection's last step before powering off (power/service.py): a stuck process can heat the SoC to 90 °C, and
restarting it cools it again, so the busiest units are restarted first when Dawn may restart them.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PROC = Path("/proc")
HOG_PERCENT = 25.0  # a unit using this much of one core (or more) counts


@dataclass(frozen=True)
class Hog:
    scope: str  # "system" (a system unit), "user" (a user's unit), "session" (a login shell, a scope), "kernel"
    unit: str | None  # "dawn-dab", "pipewire"; None for a session or a kernel thread
    uid: int | None  # the user whose unit it is ("user" scope)
    percent: float  # of one core, over the sample
    comm: str  # the busiest process in it


def unit_of(cgroup: str) -> tuple[str, str | None, int | None]:
    """(scope, unit, uid) from a /proc/<pid>/cgroup file (cgroup v2, or the v2 line of a hybrid one)."""
    lines = [ln for ln in cgroup.splitlines() if ln.strip()]
    line = next((ln for ln in lines if ln.startswith("0::")), lines[-1] if lines else "")
    path = line.split(":", 2)[-1]
    parts = [p for p in path.split("/") if p]
    if not parts:
        return "kernel", None, None
    services = [p for p in parts if p.endswith(".service")]
    if parts[0] == "user.slice":
        # user-999.slice/session-25.scope (a login, as the face kiosk's), user-999.slice/user@999.service/app.slice/pipewire.service
        uid = next((int(p[5:-6]) for p in parts if p.startswith("user-") and p.endswith(".slice") and p[5:-6].isdigit()), None)
        inner = [p for p in services if not p.startswith("user@")]
        if inner:
            return "user", inner[-1].removesuffix(".service"), uid
        return "session", None, uid
    if services:
        return "system", services[-1].removesuffix(".service"), None
    return "session", None, None  # init.scope, a machine scope


def _snapshot(proc: Path) -> dict[int, tuple[int, str, str]]:
    """pid -> (utime + stime in clock ticks, comm, cgroup file)."""
    out: dict[int, tuple[int, str, str]] = {}
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text()
            cg = (d / "cgroup").read_text()
        except OSError:
            continue  # gone meanwhile, or not ours to read
        r = stat.rfind(")")
        fields = stat[r + 2:].split()
        try:
            ticks = int(fields[11]) + int(fields[12])  # fields 14 and 15 of the line: utime, stime
        except (IndexError, ValueError):
            continue
        out[int(d.name)] = (ticks, stat[stat.find("(") + 1:r], cg)
    return out


def cpu_hogs(sample_s: float = 2.0, min_percent: float = HOG_PERCENT, proc: Path = PROC,
             sleep: Callable[[float], None] = time.sleep) -> list[Hog]:
    """The units (or, outside units, the processes) using at least `min_percent` of one core over `sample_s`,
    busiest first. Blocking: run it in a thread."""
    a = _snapshot(proc)
    sleep(sample_s)
    b = _snapshot(proc)
    hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    groups: dict[tuple[str, str | None, int | None], list[tuple[float, str]]] = {}
    for pid, (t2, comm, cg) in b.items():
        t1 = a.get(pid)
        if t1 is None or t2 <= t1[0]:
            continue
        pct = (t2 - t1[0]) / hz / sample_s * 100
        scope, unit, uid = unit_of(cg)
        key = (scope, unit, uid) if unit else (scope, comm, uid)  # outside a unit, each process stands alone
        groups.setdefault(key, []).append((pct, comm))
    hogs = []
    for (scope, name, uid), procs in groups.items():
        total = sum(p for p, _ in procs)
        if total >= min_percent:
            busiest = max(procs)[1]
            hogs.append(Hog(scope, name if scope in ("system", "user") else None, uid, round(total, 1), busiest))
    return sorted(hogs, key=lambda h: -h.percent)
