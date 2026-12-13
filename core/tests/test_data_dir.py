"""Dawn's data directory: dawn-core starts whatever state it is in, and does not use the copy on the SD card while
/etc/fstab names a disk for it that is not mounted (system/datadir.py). The sceptical review of round N: with the
directory missing, or root's (the top of a fresh disk, the SD card's directory an earlier install left root's),
dawn-core exited, and systemd started it again every 2 s, with no face; with the disk missing at boot, it ran on
the SD card's old copy, rang its old alarms, and what was changed there was hidden once the disk was back."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.dab.logos import LogoCache
from dawn_core.db import Database
from dawn_core.system import datadir

FSTAB = """\
# /etc/fstab: static file system information.
proc            /proc           proc    defaults          0       0
PARTUUID=1a2b3c4d-01  /boot/firmware  vfat    defaults          0       2
PARTUUID=1a2b3c4d-02  /               ext4    defaults,noatime  0       1
#UUID=dead-beef /var/lib/dawn ext4 defaults 0 2
UUID=c0ffee00-1234 /var/lib/dawn/ ext4 defaults,noatime,nosuid,nodev,data=journal,nofail,x-systemd.device-timeout=30s 0 2
/srv/my\\040disk.img /srv/with\\040space ext4 loop 0 0
"""

MOUNTINFO = """\
22 1 179:2 / / rw,noatime shared:1 - ext4 /dev/root rw
25 22 0:22 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - proc proc rw
40 22 179:1 / /boot/firmware rw,relatime shared:14 - vfat /dev/mmcblk0p1 rw
"""


def test_what_fstab_mounts_at_a_place(tmp_path: Path) -> None:
    fstab = tmp_path / "fstab"
    fstab.write_text(FSTAB)
    # the line's own spelling of the place ("/var/lib/dawn/") is the same place; a commented line is not a line
    assert datadir.fstab_source("/var/lib/dawn", fstab) == "UUID=c0ffee00-1234"
    assert datadir.fstab_source(Path("/var/lib/dawn/"), fstab) == "UUID=c0ffee00-1234"
    assert datadir.fstab_source("/srv/with space", fstab) == "/srv/my disk.img"  # \040 is a space
    assert datadir.fstab_source("/var/lib", fstab) is None and datadir.fstab_source("/var/lib/dawn/logos", fstab) is None
    assert datadir.fstab_source("/var/lib/dawn", tmp_path / "no-fstab") is None
    # repeated slashes and a "." do not count either, as for systemd and the installer (test_installer.py holds the
    # three together); ".." is left as it is
    fstab.write_text("UUID=0123 //var//lib/./dawn/. ext4 defaults 0 2\n")
    assert datadir.fstab_source("/var/lib/dawn", fstab) == "UUID=0123" and datadir.fstab_source("/var/lib/daw", fstab) is None
    fstab.write_text("UUID=0123 /var/lib/x/../dawn ext4 defaults 0 2\n")
    assert datadir.fstab_source("/var/lib/dawn", fstab) is None


def test_what_is_mounted_is_read_from_mountinfo(tmp_path: Path) -> None:
    mi = tmp_path / "mountinfo"
    place = tmp_path / "data dir"
    place.mkdir()
    mi.write_text(MOUNTINFO)
    assert not datadir.is_mounted(place, mi)
    # a bind mount of a directory of the same filesystem is listed too (os.path.ismount, comparing devices, misses it)
    mi.write_text(MOUNTINFO + f"61 22 179:2 /srv/dawn {str(place).replace(' ', chr(92) + '040')} rw,relatime shared:1 - ext4 /dev/root rw\n")
    assert datadir.is_mounted(place, mi) and not os.path.ismount(place)
    # no /proc: what os.path.ismount says
    assert datadir.is_mounted("/", tmp_path / "no-mountinfo") and not datadir.is_mounted(place, tmp_path / "no-mountinfo")


def test_the_data_is_away_only_when_fstab_names_a_disk_for_it_that_is_not_mounted(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    fstab, mi = tmp_path / "fstab", tmp_path / "mountinfo"
    fstab.write_text(FSTAB + f"UUID=feed-0001 {data} ext4 defaults,nofail 0 2\n")
    mi.write_text(MOUNTINFO)
    why = datadir.data_away(data, fstab, mi)
    assert why == f"its data disk, UUID=feed-0001, was not mounted at {data} when dawn-core started, and the old copy on the SD card under it is not opened"
    mi.write_text(MOUNTINFO + f"70 22 8:1 / {data} rw,nosuid,nodev,noatime shared:40 - ext4 /dev/sda1 rw,data=journal\n")
    assert datadir.data_away(data, fstab, mi) is None  # mounted: it is Dawn's data
    fstab.write_text(FSTAB)
    mi.write_text(MOUNTINFO)
    assert datadir.data_away(data, fstab, mi) is None  # no line for it: the data is on the SD card


def seed_sd_copy(path: Path) -> bytes:
    """An old copy of Dawn's database, with one alarm in it: what the SD card keeps under the data disk."""
    db = Database(path)
    db.set("audio.volume", 77)
    db.engine.dispose()
    for extra in ("-wal", "-shm"):
        Path(f"{path}{extra}").unlink(missing_ok=True)
    return path.read_bytes()


def test_the_sd_cards_copy_is_not_opened_while_the_data_disk_is_away(tmp_path: Path) -> None:
    p = tmp_path / "dawn.db"
    before = seed_sd_copy(p)
    db = Database(p, away="its data disk (UUID=x) is not mounted")
    assert db.mode == "memory" and db.degraded and db.open_error == "its data disk (UUID=x) is not mounted"
    assert db.get("audio.volume") is None  # nothing of the old copy is read
    db.set("audio.volume", 40)  # works, in memory
    assert p.read_bytes() == before and not Path(f"{p}-wal").exists() and not Path(f"{p}-shm").exists()


def test_station_slides_are_kept_elsewhere_or_not_at_all_when_the_data_directory_cannot_be_written(tmp_path: Path) -> None:
    blocked = tmp_path / "data"
    blocked.write_text("a file where the directory would be")  # no directory can be made in it
    spare = tmp_path / "run"
    cache = LogoCache(blocked, spare=spare)
    assert cache.dir == spare / "logos"
    assert cache.store("c221", b"\x89PNG...", "image/png") == spare / "logos" / "c221.png" and cache.path_for("c221")
    nowhere = LogoCache(blocked, spare=blocked)
    assert nowhere.dir is None and nowhere.store("c221", b"x", "image/png") is None and nowhere.path_for("c221") is None
    assert nowhere.url("c221") == "/api/dab/logo/c221?v=0"


@pytest.fixture()
def blocked_data(tmp_config: Path, tmp_path: Path, monkeypatch) -> Path:
    """The data directory cannot be made (here: a file is where its parent would be; on a Pi: removed by hand, under
    /var/lib, which only root writes; or root's)."""
    (tmp_path / "blocked").write_text("not a directory")
    monkeypatch.setenv("DAWN_DATA_DIR", str(tmp_path / "blocked" / "dawn"))
    return tmp_config


async def started(cfg: Path, diag: int = 0, between=None) -> tuple[dict, dict, object, list[dict]]:
    """/api/health, /api/state and the context of a dawn-core started on `cfg`, and the Database check of `diag`
    Diagnostics runs (`between` is called before each one after the first)."""
    app = create_app(ConfigManager(cfg, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            health = (await c.get("/api/health")).json()
            state = (await c.get("/api/state")).json()
            checks = []
            for n in range(diag):
                if n and between:
                    between()
                report = (await c.post("/api/diag/run")).json()
                db = [x for x in report["checks"] if x["id"] == "system.database"]
                assert len(db) == 1, report["checks"]
                checks.append(db[0])
            return health, state, app.state.ctx, checks


async def test_dawn_core_starts_without_a_data_directory(blocked_data: Path) -> None:
    health, state, ctx, _ = await started(blocked_data)
    assert health["ok"] and state["alarms"]["degraded"]  # the face rings what it remembers
    assert ctx.db.mode == "memory" and ctx.data_away is None


async def test_dawn_core_starts_with_neither_a_data_nor_a_runtime_directory(blocked_data: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DAWN_RUNTIME_DIR", str(tmp_path / "blocked" / "run"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # a private temporary directory: here, not in /tmp
    health, state, ctx, _ = await started(blocked_data)
    assert health["ok"] and state["alarms"]["degraded"]
    assert ctx.runtime_dir.parent == tmp_path and ctx.runtime_dir.name.startswith("dawn-core-")
    assert ctx.runtime_dir.is_dir() and os.access(ctx.runtime_dir, os.W_OK)


async def test_dawn_core_runs_without_its_data_while_its_disk_is_away(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    before = seed_sd_copy(data / "dawn.db")
    fstab, mi = tmp_path / "fstab", tmp_path / "mountinfo"
    fstab.write_text(FSTAB + f"UUID=feed-0001 {data} ext4 defaults,nofail,x-systemd.device-timeout=30s 0 2\n")
    mi.write_text(MOUNTINFO)
    monkeypatch.setattr(datadir, "FSTAB", fstab)
    monkeypatch.setattr(datadir, "MOUNTINFO", mi)
    # the disk is mounted while dawn-core runs (by hand, or late at boot): it is used once dawn-core starts again
    disk_comes = lambda: mi.write_text(MOUNTINFO + f"70 22 8:1 / {data} rw,nosuid,nodev shared:40 - ext4 /dev/sda1 rw\n")  # noqa: E731
    health, state, ctx, (away, back) = await started(tmp_config, diag=2, between=disk_comes)
    assert health["ok"] and state["alarms"]["degraded"]
    assert f"its data disk, UUID=feed-0001, was not mounted at {data} when dawn-core started" in state["alarms"]["degraded_reason"]
    assert ctx.db.mode == "memory" and ctx.data_away
    assert (data / "dawn.db").read_bytes() == before and not (data / "dawn.db-wal").exists()  # the SD card's copy as it was
    # Diagnostics says what it is and what to do
    assert away["status"] == "fail" and "it was not mounted when dawn-core started" in away["detail"]
    assert "is not opened" in away["detail"] and "sudo /opt/dawn/deploy/install.sh --update" in away["hint"]
    assert f"take the line for {data} out of /etc/fstab (keep it, to put it back) and reboot" in away["hint"]
    assert back["status"] == "fail" and "and is now; dawn-core still runs on an empty in-memory database" in back["detail"]
    assert "sudo systemctl restart dawn-core" in back["hint"]


async def test_an_unreadable_database_is_not_said_to_be_away(tmp_config: Path, tmp_path: Path) -> None:
    """No line in /etc/fstab for the data directory (the tests' machine has none): a database that cannot be read is
    said as before, with what to check, and nothing about a disk."""
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "dawn.db").write_bytes(b"not a database" * 50)
    health, state, ctx, (db,) = await started(tmp_config, diag=1)
    assert health["ok"] and state["alarms"]["degraded"] and ctx.data_away is None and ctx.db.mode == "memory"
    assert "not a database" in state["alarms"]["degraded_reason"]
    assert db["status"] == "fail" and "could not be opened or read at start" in db["detail"] and "fstab" not in db["detail"] + db["hint"]
