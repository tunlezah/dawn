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
    # escapes: the four libmount reads, and no other (\\144 is no "d" to it, nor to systemd: the sceptic, round O)
    fstab.write_text("UUID=0123 /var/lib/\\144awn ext4 defaults 0 2\nUUID=4567 /srv/a\\011b\\134c\\012d ext4 defaults 0 2\n")
    assert datadir.fstab_source("/var/lib/dawn", fstab) is None and datadir.fstab_source("/srv/a\tb\\c\nd", fstab) == "UUID=4567"
    # fields are split at spaces and tabs only, as libmount and the installer split them
    fstab.write_text("UUID=0123\t/var/lib/dawn\text4\tdefaults 0 2\nUUID=4567\xa0/var/lib/dawn ext4 defaults 0 2\n")
    assert datadir.fstab_source("/var/lib/dawn", fstab) == "UUID=0123"
    fstab.write_text("UUID=4567\xa0/var/lib/dawn ext4 defaults 0 2\nLABEL=x\u2028/var/lib/dawn ext4 defaults 0 2\n")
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
    # a mount anyone may make (FUSE: fsname=, or a mount point in a directory of one's own) whose text, which the
    # kernel writes as it is, would read as a line of its own for the data directory, split at more than spaces and
    # newlines (security review, round O): not mounted
    esc = str(place).replace(" ", chr(92) + "040")  # as the kernel writes it
    for a, b in (("\x1c", "\x1f"), ("\u2028", "\xa0"), ("\x85", "\v")):
        mi.write_text(MOUNTINFO + f"62 22 0:51 / /home/someone/m rw,relatime shared:9 - fuse x{a}1{b}1{b}0:0{b}/{b}{esc} rw\n")
        assert not datadir.is_mounted(place, mi), repr((a, b))


def test_the_data_is_away_only_when_fstab_names_a_disk_for_it_that_is_not_mounted(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    fstab, mi = tmp_path / "fstab", tmp_path / "mountinfo"
    fstab.write_text(FSTAB + f"UUID=feed-0001 {data} ext4 defaults,nofail 0 2\n")
    mi.write_text(MOUNTINFO)
    why = datadir.data_away(data, fstab, mi)
    assert why == f"its data disk, UUID=feed-0001, was not mounted at {data} when dawn-core started"
    mi.write_text(MOUNTINFO + f"70 22 8:1 / {data} rw,nosuid,nodev,noatime shared:40 - ext4 /dev/sda1 rw,data=journal\n")
    assert datadir.data_away(data, fstab, mi) is None  # mounted: it is Dawn's data
    fstab.write_text(FSTAB)
    mi.write_text(MOUNTINFO)
    assert datadir.data_away(data, fstab, mi) is None  # no line for it: the data is on the SD card


def test_whether_the_disk_a_line_names_is_connected() -> None:
    """The sceptic, round O: a data disk that is connected but not mounted at boot (its check at boot failed) was told
    to be connected and rebooted. Whether it is there is asked of udev's links in /dev/disk, as boot finds it."""
    here = {"/dev/disk/by-uuid/c0ffee00-1234", "/dev/disk/by-label/dawn\\x20data", "/dev/disk/by-partuuid/1a2b3c4d-03", "/dev/sdb1"}
    on = here.__contains__
    assert datadir.disk_connected("UUID=c0ffee00-1234", on) == "/dev/disk/by-uuid/c0ffee00-1234"
    assert datadir.disk_connected("UUID=C0FFEE00-1234", on) == "/dev/disk/by-uuid/c0ffee00-1234"  # as blkid writes an ext4 UUID
    assert datadir.disk_connected("LABEL=dawn data", on) == "/dev/disk/by-label/dawn\\x20data"  # udev's \\x20 for the space
    assert datadir.disk_connected("PARTUUID=1a2b3c4d-03", on) == "/dev/disk/by-partuuid/1a2b3c4d-03"
    assert datadir.disk_connected("/dev/sdb1", on) == "/dev/sdb1"
    assert datadir.disk_connected("UUID=dead-beef", on) is None and datadir.disk_connected("/dev/sdc1", on) is None
    assert datadir.disk_connected("/var/dawn-data.img", lambda p: True) is None  # an image is no disk: boot does not check it
    assert datadir.disk_connected("server:/share", lambda p: True) is None
    assert datadir._udev_name("a/b c") == "a\\x2fb\\x20c" and datadir._udev_name("Dawn-Data_1.x") == "Dawn-Data_1.x"


def seed_sd_copy(path: Path) -> bytes:
    """An old copy of Dawn's database, with a setting and one alarm in it: what the SD card keeps under the data disk."""
    import sqlite3

    db = Database(path)
    db.set("audio.volume", 77)
    db.engine.dispose()
    c = sqlite3.connect(path)
    c.execute("insert into alarm (label, enabled, time, repeat, days, skip_public_holidays, source, volume, ramp_seconds, snooze_minutes,"
              " fallback_after_s, max_ring_minutes, skip_next, light_wake, light_wake_minutes, created_at, updated_at)"
              " values ('old copy 1', 1, '06:45', 'daily', '', 0, 'chime:gentle_bell', 30, 60, 9, 15, 60, 0, 0, 10, '2026-01-01 00:00:00', '2026-01-01 00:00:00')")
    c.commit()
    c.close()
    for extra in ("-wal", "-shm"):
        Path(f"{path}{extra}").unlink(missing_ok=True)
    return path.read_bytes()


def test_the_sd_cards_copy_is_read_and_not_written_while_the_data_disk_is_away(tmp_path: Path) -> None:
    """The owner's choice after the sceptic's round-O review: with the disk away, the alarms of the SD card's old copy
    ring (rather than none but the face's one remembered alarm, once, and on a clock without a panel, none), and
    nothing is written to it (what was set meanwhile would be hidden under the disk once it is back)."""
    p = tmp_path / "dawn.db"
    before = seed_sd_copy(p)
    away = "its data disk (UUID=x) is not mounted"
    db = Database(p, away=away)
    assert db.mode == "ro" and not db.degraded and db.away == away and not db.stale
    assert db.open_error == f"{away}: the copy on the SD card under it, as old as the day the data moved off the card, is read, not written"
    assert db.get("audio.volume") == 77  # the old copy's
    assert db.try_set("audio.volume", 40) is False and db.write_errors == 1  # nothing is written
    db.engine.dispose()
    assert p.read_bytes() == before and not Path(f"{p}-wal").exists() and not Path(f"{p}-shm").exists()
    # a write-ahead log beside it, which an immutable open does not read: said
    Path(f"{p}-wal").write_bytes(b"\0" * 64)
    db = Database(p, away=away)
    assert db.mode == "ro" and db.stale and "its write-ahead log is not read" in db.open_error
    Path(f"{p}-wal").unlink()
    # no copy there (a first install straight onto a disk), or none that can be read: nothing is known, nothing made
    empty = tmp_path / "none"
    empty.mkdir()
    db = Database(empty / "dawn.db", away=away)
    assert db.mode == "memory" and db.degraded and db.open_error == f"{away}; there is no copy of Dawn's database on the SD card under it"
    assert list(empty.iterdir()) == []
    (empty / "dawn.db").write_bytes(b"not a database" * 50)
    db = Database(empty / "dawn.db", away=away)
    assert db.mode in ("ro", "memory")
    if db.mode == "memory":
        assert db.open_error.startswith(f"{away}; the copy on the SD card under it cannot be read (")


def test_station_slides_are_not_kept_when_the_data_directory_cannot_be_written(tmp_path: Path, monkeypatch) -> None:
    """Not in the runtime directory either: it is in memory, and slides for ever new service ids would fill it
    (security review, round O)."""
    blocked = tmp_path / "data"
    blocked.write_text("a file where the directory would be")  # no directory can be made in it
    nowhere = LogoCache(blocked)
    assert nowhere.dir is None and nowhere.store("c221", b"x", "image/png") is None and nowhere.path_for("c221") is None
    assert nowhere.url("c221") == "/api/dab/logo/c221?v=0"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]  # nothing made anywhere else
    # logos/ there, and not writable (root's, or read-only storage): as dawn-core finds it; the tests may run as root,
    # who writes anything, so it is asked as dawn-core asks (the sceptic, round O: as root, this case was never run)
    readonly = tmp_path / "ro"
    (readonly / "logos").mkdir(parents=True)
    real_access = os.access
    monkeypatch.setattr(os, "access", lambda p, mode, **kw: False if Path(p) == readonly / "logos" else real_access(p, mode, **kw))
    assert LogoCache(readonly).dir is None and LogoCache(readonly).store("c221", b"x", "image/png") is None
    assert list((readonly / "logos").iterdir()) == []
    monkeypatch.setattr(os, "access", real_access)
    cache = LogoCache(tmp_path / "ok")
    assert cache.dir == tmp_path / "ok" / "logos"
    assert cache.store("c221", b"\x89PNG...", "image/png") == tmp_path / "ok" / "logos" / "c221.png" and cache.path_for("c221")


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
    from dawn_core.dab.service import DabService
    health, state, ctx, _ = await started(blocked_data)
    assert health["ok"] and state["alarms"]["degraded"]  # the face rings what it remembers
    assert ctx.db.mode == "memory" and ctx.data_away is None
    # every page of the web app says that nothing changed now is kept (presets and stations too, not only alarms)
    assert state["system"]["storage_error"] == ctx.db.open_error and state["system"]["storage_error"].startswith("the data directory ")
    # no station slides are kept: not in the runtime directory instead, which is in memory (security review, round O)
    assert ctx.registry.get(DabService).logos.dir is None and not (ctx.runtime_dir / "logos").exists()


async def test_dawn_core_starts_with_neither_a_data_nor_a_runtime_directory(blocked_data: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DAWN_RUNTIME_DIR", str(tmp_path / "blocked" / "run"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # a private temporary directory: here, not in /tmp
    health, state, ctx, _ = await started(blocked_data)
    assert health["ok"] and state["alarms"]["degraded"]
    assert ctx.runtime_dir.parent == tmp_path and ctx.runtime_dir.name.startswith("dawn-core-")
    assert ctx.runtime_dir.is_dir() and os.access(ctx.runtime_dir, os.W_OK)


def away_setup(tmp_path: Path, monkeypatch, copy: bool = True) -> tuple[Path, Path, Path, bytes]:
    """Dawn's data on a disk (UUID=feed-0001) that is not mounted; the SD card's old copy under it, or none."""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    before = seed_sd_copy(data / "dawn.db") if copy else b""
    fstab, mi = tmp_path / "fstab", tmp_path / "mountinfo"
    fstab.write_text(FSTAB + f"UUID=feed-0001 {data} ext4 defaults,nofail,x-systemd.device-timeout=30s 0 2\n")
    mi.write_text(MOUNTINFO)
    monkeypatch.setattr(datadir, "FSTAB", fstab)
    monkeypatch.setattr(datadir, "MOUNTINFO", mi)
    return data, fstab, mi, before


async def test_dawn_core_rings_the_old_copy_read_only_while_its_disk_is_away(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The owner's choice after the sceptic's round-O review (F5): with the disk away, Dawn rings the alarms of the SD
    card's old copy, read and not written, and the face its own remembered alarm too (alarms.degraded); everything that
    says so says what rings."""
    data, fstab, mi, before = away_setup(tmp_path, monkeypatch)
    # the disk is mounted while dawn-core runs (by hand, or late at boot): it is used once dawn-core starts again
    disk_comes = lambda: mi.write_text(MOUNTINFO + f"70 22 8:1 / {data} rw,nosuid,nodev shared:40 - ext4 /dev/sda1 rw\n")  # noqa: E731
    health, state, ctx, (away, back) = await started(tmp_config, diag=2, between=disk_comes)
    assert health["ok"] and ctx.db.mode == "ro" and ctx.data_away and health["database"] == "ro"
    assert [a["label"] for a in state["alarms"]["items"]] == ["old copy 1"] and state["alarms"]["next"]["label"] == "old copy 1"
    assert state["alarms"]["degraded"]  # the face keeps the next alarm it heard of before, and rings it too
    assert state["alarms"]["degraded_reason"] == (f"its data disk, UUID=feed-0001, was not mounted at {data} when dawn-core started: the copy on "
                                                  "the SD card under it, as old as the day the data moved off the card, is read, not written")
    assert state["system"]["storage_error"] == state["alarms"]["degraded_reason"]
    assert (data / "dawn.db").read_bytes() == before and not (data / "dawn.db-wal").exists() and not (data / "dawn.db-shm").exists()
    # Diagnostics says what rings, and what to do
    assert away["status"] == "fail" and "it was not mounted when dawn-core started. Until it is, dawn-core runs on the copy of its database" in away["detail"]
    assert "read and not written: its alarms ring as they were that day (one deleted since can ring, one added since does not)" in away["detail"]
    assert away["hint"].startswith("The face also rings the next alarm it remembers, where there is a panel. Connect the disk and reboot")
    assert f"To run Dawn on the copy on the SD card and change it, take the line for {data} out of /etc/fstab (keep it, to put it back) and reboot" in away["hint"]
    assert back["status"] == "fail" and "and is now; dawn-core still runs on the copy of its database on the SD card" in back["detail"]
    assert "sudo systemctl restart dawn-core" in back["hint"]


async def test_with_no_copy_on_the_sd_card_only_the_face_rings_and_that_is_said(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """A first install straight onto a disk leaves no copy on the SD card: with the disk away, nothing is known, and
    only the face rings its one remembered alarm, once, where there is a panel (the sceptic, round O: F5)."""
    data, _, _, _ = away_setup(tmp_path, monkeypatch, copy=False)
    health, state, ctx, (away,) = await started(tmp_config, diag=1)
    assert ctx.db.mode == "memory" and state["alarms"]["degraded"] and not state["alarms"]["items"]
    assert "there is no copy of Dawn's database on the SD card under it" in state["system"]["storage_error"]
    assert "an empty in-memory database, with no copy on the SD card under it to read" in away["detail"]
    assert away["hint"].startswith("Only the face rings, the next alarm it remembers, once, and only where there is a panel: a clock without one rings nothing.")
    assert not (data / "dawn.db").exists()


async def test_the_line_taken_out_while_the_disk_is_away_is_not_said_to_be_the_disk_back(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The texts' way to Dawn on the SD card's copy, written: the line out of /etc/fstab, then a restart. Between the
    two, the disk is not mounted: Diagnostics said it "is now", and to restart "to use the disk"."""
    data, fstab, _, _ = away_setup(tmp_path, monkeypatch)
    line_out = lambda: fstab.write_text(FSTAB)  # noqa: E731
    _, _, ctx, (away, gone) = await started(tmp_config, diag=2, between=line_out)
    assert ctx.db.mode == "ro" and ctx.data_away and away["status"] == "fail" and "read and not written" in away["detail"]
    assert gone["status"] == "fail" and "/etc/fstab no longer names it" in gone["detail"] and "is now" not in gone["detail"]
    assert "To run Dawn on the copy on the SD card, and change it" in gone["hint"] and "sudo systemctl restart dawn-core" in gone["hint"]
    assert "Start dawn-core again to use the disk" not in gone["hint"]


async def test_a_backup_is_not_restored_while_dawn_cannot_save_it(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round O (S3): with the disk away, a backup restored through the phone said "ok" (3 alarms); its
    settings went into config.yaml for good, its alarms and presets into the database in memory, gone at the next
    start. It is refused, with why and what to do, and nothing is changed."""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    seed_sd_copy(data / "dawn.db")
    fstab, mi = tmp_path / "fstab", tmp_path / "mountinfo"
    fstab.write_text(FSTAB + f"UUID=feed-0001 {data} ext4 defaults,nofail 0 2\n")
    mi.write_text(MOUNTINFO)
    monkeypatch.setattr(datadir, "FSTAB", fstab)
    monkeypatch.setattr(datadir, "MOUNTINFO", mi)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            backup = (await c.get("/api/system/backup")).json()
            before = tmp_config.read_bytes()  # (as dawn-core wrote it at its start)
            r = await c.post("/api/system/restore", json=backup)
            assert r.status_code == 409, r.text
            detail = r.json()["detail"]
            assert detail.startswith(f"Dawn cannot save its alarms, presets and stations right now (its data disk, UUID=feed-0001, was not mounted at {data}")
            assert "Settings → Diagnostics → System → Database says how), then restore" in detail
            assert tmp_config.read_bytes() == before


async def test_a_database_that_can_be_written_is_no_storage_error(tmp_config: Path) -> None:
    health, state, ctx, _ = await started(tmp_config)
    assert health["ok"] and ctx.db.mode == "rw" and state["system"]["storage_error"] is None and not state["alarms"]["degraded"]


async def test_an_unreadable_database_is_not_said_to_be_away(tmp_config: Path, tmp_path: Path) -> None:
    """No line in /etc/fstab for the data directory (the tests' machine has none): a database that cannot be read is
    said as before, with what to check, and nothing about a disk."""
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "dawn.db").write_bytes(b"not a database" * 50)
    health, state, ctx, (db,) = await started(tmp_config, diag=1)
    assert health["ok"] and state["alarms"]["degraded"] and ctx.data_away is None and ctx.db.mode == "memory"
    assert "not a database" in state["alarms"]["degraded_reason"]
    assert db["status"] == "fail" and "could not be opened or read at start" in db["detail"] and "fstab" not in db["detail"] + db["hint"]
