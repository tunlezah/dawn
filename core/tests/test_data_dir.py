"""Dawn's data directory: dawn-core starts whatever state it is in, and does not use the copy on the SD card while
/etc/fstab names a disk for it that is not mounted (system/datadir.py). The sceptical review of round N: with the
directory missing, or root's (the top of a fresh disk, the SD card's directory an earlier install left root's),
dawn-core exited, and systemd started it again every 2 s, with no face; with the disk missing at boot, it ran on
the SD card's old copy, rang its old alarms, and what was changed there was hidden once the disk was back."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

import dawn_core.db.engine as engine
from dawn_core.app import create_app
from dawn_core.config import ConfigManager
from dawn_core.dab.logos import LogoCache
from dawn_core.db import Database
from dawn_core.db.models import AlarmRow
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


def wal_only_copy(sd: Path) -> dict[str, bytes]:
    """What a dawn-core stopped with SIGTERM leaves (the sceptic, round Q): dawn.db a page or so, every table and row
    only in its -wal (SQLite moves the log into the file at 1000 pages, hours of an idle clock). Made so: a database
    written and left open, its files copied as they are then."""
    import shutil
    import sqlite3

    live = tmp = sd.parent / "live"
    tmp.mkdir()
    db = Database(tmp / "dawn.db")
    db.set("audio.volume", 33)
    c = sqlite3.connect(tmp / "dawn.db")
    c.execute("insert into alarm (label, enabled, time, repeat, days, skip_public_holidays, source, volume, ramp_seconds, snooze_minutes,"
              " fallback_after_s, max_ring_minutes, skip_next, light_wake, light_wake_minutes, created_at, updated_at)"
              " values ('only in the wal', 1, '06:45', 'daily', '', 0, 'chime:gentle_bell', 30, 60, 9, 15, 60, 0, 0, 10, '2026-01-01 00:00:00', '2026-01-01 00:00:00')")
    c.commit()
    sd.mkdir(exist_ok=True)
    for f in live.iterdir():
        shutil.copyfile(f, sd / f.name)
    c.close()
    db.engine.dispose()
    with sqlite3.connect(f"file:{sd / 'dawn.db'}?mode=ro&immutable=1", uri=True) as ro:  # dawn.db alone: no tables at all
        assert ro.execute("select name from sqlite_master").fetchall() == []
    return {f.name: f.read_bytes() for f in sd.iterdir()}


def test_the_sd_cards_copy_is_worked_on_in_a_copy_while_the_data_disk_is_away(tmp_path: Path) -> None:
    """The owner's choices after the sceptic's rounds O and Q: with the disk away, the SD card's old copy rings its
    alarms, and what is changed lasts until the disk is back. It is copied, with its -wal (round Q: an immutable read
    of dawn.db alone saw no tables at all after a stop), into the runtime directory, and worked on there; nothing on the
    SD card is written; within a boot the same copy is worked on again (round Q: a stopped alarm rang again)."""
    sd, run = tmp_path / "sd", tmp_path / "run" / "away"
    files = wal_only_copy(sd)
    away = "its data disk (UUID=x) is not mounted"
    db = Database(sd / "dawn.db", away=away, work_dir=run)
    assert db.mode == "away" and not db.degraded and db.away == away and db.work_path == run / "dawn.db"
    assert db.open_error == f"{away}: Dawn runs on a copy of the copy on the SD card under it, as Dawn last left it there"
    assert db.keeps == "until Dawn's data disk is back, or the Pi restarts"
    assert db.get("audio.volume") == 33  # from the -wal
    with db.session() as s:
        assert [r.label for r in s.exec(select(AlarmRow)).all()] == ["only in the wal"]
    db.set("audio.volume", 40)  # changes work, on the copy
    db.engine.dispose()
    assert {f.name: f.read_bytes() for f in sd.iterdir()} == files  # not a byte of the SD card's files changed, none made
    # dawn-core started again in the same boot: the same copy, with what was changed
    db = Database(sd / "dawn.db", away=away, work_dir=run)
    assert db.mode == "away" and db.get("audio.volume") == 40
    db.engine.dispose()
    # the SD card's copy changed since (Dawn ran on it, the line taken out, and put back): copied again
    (sd / "dawn.db-wal").write_bytes((sd / "dawn.db-wal").read_bytes())
    os.utime(sd / "dawn.db-wal", (2_000_000_000, 2_000_000_000))
    db = Database(sd / "dawn.db", away=away, work_dir=run)
    assert db.get("audio.volume") == 33
    db.engine.dispose()
    # no copy there (a first install straight onto a disk): nothing is known, nothing made
    empty = tmp_path / "none"
    empty.mkdir()
    db = Database(empty / "dawn.db", away=away, work_dir=tmp_path / "run2")
    assert db.mode == "memory" and db.degraded and db.open_error == f"{away}; there is no copy of Dawn's database on the SD card under it"
    assert db.keeps == "until Dawn restarts" and list(empty.iterdir()) == []
    # one that cannot be read, and ones that open and are not Dawn's (an empty file, another program's database):
    # nothing is known, and said why (the sceptic, round Q: a garbage file was taken for a copy whose alarms ring)
    import sqlite3

    (empty / "dawn.db").write_bytes(b"not a database" * 50)
    db = Database(empty / "dawn.db", away=away, work_dir=tmp_path / "run3")
    assert db.mode == "memory" and db.open_error.startswith(f"{away}; the copy on the SD card under it cannot be read (DatabaseError: "), db.open_error
    for name, make in (("empty", lambda f: f.write_bytes(b"")), ("another's", lambda f: sqlite3.connect(f).execute("create table notes(x)").connection.commit())):
        f = tmp_path / name / "dawn.db"
        f.parent.mkdir()
        make(f)
        db = Database(f, away=away, work_dir=tmp_path / name / "run")
        assert db.mode == "memory" and db.open_error.startswith(f"{away}; the copy on the SD card under it is not Dawn's database ("), (name, db.open_error)
        assert db.get("audio.volume") is None  # memory: the tables are there, and empty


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


def test_the_station_slides_kept_are_bounded(tmp_path: Path, monkeypatch) -> None:
    """Security review, round Q: a transmitter in range, with slides for ever new service ids, or large ones, could
    fill the SD card's root filesystem (where <data>/logos is without a data disk). At most MAX_SLIDES services keep a
    slide, the oldest going first, and none larger than any DAB slideshow sends."""
    from dawn_core.dab import logos

    monkeypatch.setattr(logos, "MAX_SLIDES", 5)
    cache = LogoCache(tmp_path / "data")
    for i in range(8):
        assert cache.store(f"c{i:03x}", b"\x89PNG" + bytes([i]), "image/png") is not None
        os.utime(cache.dir / f"c{i:03x}.png", (1_000_000 + i, 1_000_000 + i))
    kept = sorted(f.name for f in cache.dir.iterdir())
    assert kept == ["c003.png", "c004.png", "c005.png", "c006.png", "c007.png"], kept
    # a new slide for a service that has one takes nothing else's place
    assert cache.store("c004", b"\x89PNG new", "image/png") and len(list(cache.dir.iterdir())) == 5
    assert cache.store("c4ff", b"x" * (logos.MAX_SLIDE_BYTES + 1), "image/png") is None and cache.path_for("c4ff") is None
    assert len(list(cache.dir.iterdir())) == 5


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
    assert ctx.db.mode == "memory" and ctx.data_away is None and state["system"]["data_away"] is False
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


async def test_dawn_core_rings_the_old_copy_and_takes_changes_while_its_disk_is_away(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The owner's choices after the sceptic's rounds O and Q (F5, F2): with the disk away, Dawn rings the alarms of the
    SD card's old copy (a copy of it, made in memory), and the face its own remembered alarm too (alarms.degraded);
    what is changed (an old alarm switched off, a new one) lasts until the disk is back or the Pi restarts, and nothing
    on the SD card is written; everything that says so says what rings, and how long changes last."""
    data, fstab, mi, before = away_setup(tmp_path, monkeypatch)
    # the database's files (the services' own files, dab.env and the like, are written there all the same: a known limit)
    files = {f.name: f.read_bytes() for f in data.iterdir() if f.name.startswith("dawn.db")}
    # the disk is mounted while dawn-core runs (by hand, or late at boot): it is used once dawn-core starts again
    disk_comes = lambda: mi.write_text(MOUNTINFO + f"70 22 8:1 / {data} rw,nosuid,nodev shared:40 - ext4 /dev/sda1 rw\n")  # noqa: E731
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            health, state = (await c.get("/api/health")).json(), (await c.get("/api/state")).json()
            assert health["ok"] and ctx.db.mode == "away" and ctx.data_away and health["database"] == "away"
            assert [a["label"] for a in state["alarms"]["items"]] == ["old copy 1"] and state["alarms"]["next"]["label"] == "old copy 1"
            assert state["alarms"]["degraded"]  # the face keeps the next alarm it heard of before, and rings it too
            reason = (f"its data disk, UUID=feed-0001, was not mounted at {data} when dawn-core started: Dawn runs on a copy of the copy on the SD "
                      "card under it, as Dawn last left it there")
            assert state["alarms"]["degraded_reason"] == reason and state["system"]["storage_error"] == reason
            assert state["system"]["storage_lasts"] == "until Dawn's data disk is back, or the Pi restarts"
            # changes work (the sceptic, round Q: each was a 500): the old alarm switched off, a new one set
            old = (await c.get("/api/alarms")).json()[0]
            r = await c.put(f"/api/alarms/{old['id']}", json={**{k: old[k] for k in ("label", "time", "repeat", "days", "source")}, "enabled": False},
                            headers={"If-Match": old["version"]})
            assert r.status_code == 200 and r.json()["enabled"] is False, r.text
            assert (await c.post("/api/alarms", json={"label": "set while away", "time": "07:15"})).status_code == 201
            assert sorted(a["label"] for a in (await c.get("/api/alarms")).json()) == ["old copy 1", "set while away"]
            # the face drops its own ring of an alarm the person changed (the sceptic, round S: it rang the one switched
            # off); not of one set since, whose id may be another alarm's on the disk, which the face remembers
            new = next(a for a in (await c.get("/api/alarms")).json() if a["label"] == "set while away")
            assert (await c.post(f"/api/alarms/{new['id']}/skip-next", json={"skip": True})).status_code == 200
            # (the very occurrence it was due at when the copy was made: security review, round T, an id alone named
            # another alarm on the disk; kept beside the copy, never in the database, so never in a backup)
            changed = (await c.get("/api/state")).json()["alarms"]["changed_away"]
            made = state["alarms"]["next"]["created"]  # (when it was made: with its id it names the alarm; round U)
            assert made and changed == [{"id": old["id"], "at": state["alarms"]["next"]["at"], "created": made}], changed
            kept = json.loads((ctx.db.work_path.parent / "away-alarms.json").read_text())
            assert kept == {"base": {str(old["id"]): [state["alarms"]["next"]["at"], made]}, "changed": [old["id"]]}, kept
            assert not [k for k in ctx.db.all_kv() if k.startswith("away.")]
            ctx.db.set("away.from-round-t", [1])  # (a key round T kept there: never carried in a backup)
            assert not [k for k in (await c.get("/api/system/backup")).json()["db"]["kv"] if k.startswith("away.")]
            # the copy, in memory, is bounded (security review, round S: changes from the LAN filled /run), by what was
            # set when it was made (round T: the bound taken afresh at each start grew)
            bound = json.loads((ctx.db.work_path.parent / "copied-from.json").read_text())["bound"]
            with ctx.db.engine.connect() as conn:
                pages = conn.exec_driver_sql("PRAGMA max_page_count").fetchone()[0]
                page = conn.exec_driver_sql("PRAGMA page_size").fetchone()[0]
            assert ctx.db.work_path.stat().st_size <= bound and pages == bound // page, (pages, bound)
            diag = await c.post("/api/diag/run")
            assert diag.status_code == 200, diag.text
            checks = {x["id"]: x for x in diag.json()["checks"]}
            away = checks["system.database"]
            assert away["status"] == "fail" and "it was not mounted when dawn-core started. Until dawn-core starts with it mounted, it runs on a copy of the copy of its database" in away["detail"]
            # (as Dawn last left that copy, not "that day": the sceptic, round W, a run on the card since made it newer)
            assert ("as Dawn last left it there (the day the data moved off the card, or a run on the card since), made in memory: its alarms ring "
                    "as they were then (one deleted on the disk since can ring: switch it off, skip it or delete it, here or on the face") in away["detail"], away["detail"]
            assert "alarms, presets and stations, the volume, the brightness and a leave changed now last until the disk is back or the Pi restarts (its database on the SD card is not written)" in away["detail"]
            assert away["hint"].startswith("The face also rings the next alarm it remembers, where there is a panel. Connect the disk and reboot")
            assert "system.db_writes" not in checks and not any("Could not run" in x.get("detail", "") for x in checks.values())  # it all runs
            disk_comes()
            back = {x["id"]: x for x in (await c.post("/api/diag/run")).json()["checks"]}["system.database"]
            assert "and is now; dawn-core still runs on a copy of the copy of its database" in back["detail"] and "sudo systemctl restart dawn-core" in back["hint"]
    assert {f.name: f.read_bytes() for f in data.iterdir() if f.name.startswith("dawn.db")} == files and (data / "dawn.db").read_bytes() == before


async def test_diagnostics_collects_a_connected_disk_and_what_is_wrong_with_the_directory(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round Q (F7): with collect() never asking whether the away disk is connected, nor taking the kind
    of the directory's problem, every test passed (checks() alone was tested, with facts handed to it). Asked here of a
    dawn-core that runs: the disk connected (udev's link stood in for), and storage gone read-only."""
    data, _, _, _ = away_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(datadir, "_is_block", lambda p: p == "/dev/disk/by-uuid/feed-0001")
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            db = {x["id"]: x for x in (await c.post("/api/diag/run")).json()["checks"]}["system.database"]
            assert "although it is connected (/dev/disk/by-uuid/feed-0001)" in db["detail"]
            assert "sudo e2fsck -f /dev/disk/by-uuid/feed-0001 mends what it can" in db["hint"]
            # what engine.py found wrong with the directory reaches the hint (storage gone read-only: not the installer's)
            ctx.data_away = None
            ctx.db.mode, ctx.db.open_error = "memory", f"the data directory {data} is on storage that is read-only"
            ctx.db.dir_problem, ctx.db.dir_kind = ctx.db.open_error, "read_only"
            db = {x["id"]: x for x in (await c.post("/api/diag/run")).json()["checks"]}["system.database"]
            assert "The storage it is on has gone read-only" in db["hint"] and "installer cannot change that" in db["hint"], db["hint"]


async def test_with_no_copy_on_the_sd_card_only_the_face_rings_and_that_is_said(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """A first install straight onto a disk leaves no copy on the SD card: with the disk away, nothing is known, and
    only the face rings its one remembered alarm, once, where there is a panel (the sceptic, round O: F5)."""
    data, _, _, _ = away_setup(tmp_path, monkeypatch, copy=False)
    health, state, ctx, (away,) = await started(tmp_config, diag=1)
    assert ctx.db.mode == "memory" and state["alarms"]["degraded"] and not state["alarms"]["items"]
    assert "there is no copy of Dawn's database on the SD card under it" in state["system"]["storage_error"]
    assert "an empty in-memory database, with no copy on the SD card under it that it can use" in away["detail"]
    assert state["system"]["storage_lasts"] == "until Dawn restarts"
    assert away["hint"].startswith("Only the face rings, the next alarm it remembers, once, and only where there is a panel: a clock without one rings nothing.")
    assert not (data / "dawn.db").exists()


async def test_the_line_taken_out_while_the_disk_is_away_is_not_said_to_be_the_disk_back(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The texts' way to Dawn on the SD card's copy, written: the line out of /etc/fstab, then a restart. Between the
    two, the disk is not mounted: Diagnostics said it "is now", and to restart "to use the disk"."""
    data, fstab, _, _ = away_setup(tmp_path, monkeypatch)
    line_out = lambda: fstab.write_text(FSTAB)  # noqa: E731
    _, _, ctx, (away, gone) = await started(tmp_config, diag=2, between=line_out)
    assert ctx.db.mode == "away" and ctx.data_away and away["status"] == "fail" and "runs on a copy of the copy of its database" in away["detail"]
    assert gone["status"] == "fail" and "/etc/fstab no longer names it" in gone["detail"] and "is now" not in gone["detail"]
    assert "To run Dawn on the copy on the SD card, and change it" in gone["hint"] and "sudo systemctl restart dawn-core" in gone["hint"]
    assert "Start dawn-core again to use the disk" not in gone["hint"]


async def test_sessions_while_the_disk_is_away_are_signed_with_a_secret_of_this_dawn_cores_own(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """Security review, round Q: with the disk away, sessions were signed with the SD card's copy's auth.secret, as old
    as the copy, so a session ended on the disk since (a PIN changed and back) was good again; and a copy with none
    made every login fail (500: the secret could not be written). A secret of this process's own signs them then."""
    import hashlib
    import hmac
    import time

    import yaml

    data, _, _, _ = away_setup(tmp_path, monkeypatch, copy=False)
    old = Database(data / "dawn.db")
    old.set("auth.secret", "s0-the-copys-own")
    old.engine.dispose()
    for extra in ("-wal", "-shm"):
        Path(f"{data / 'dawn.db'}{extra}").unlink(missing_ok=True)
    cfg = yaml.safe_load(tmp_config.read_text())
    cfg.setdefault("web", {}).setdefault("auth", {})["pin"] = "1234"
    tmp_config.write_text(yaml.safe_dump(cfg))
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        assert ctx.db.mode == "away"
        phone = AsyncClient(transport=ASGITransport(app=app, client=("192.168.1.50", 50000)), base_url="http://test", headers={"X-Dawn-Client": "1"})
        async with phone as c:
            # a session the copy's secret signed (from Dawn on the card, or an earlier time away) is no session now
            exp = str(int(time.time()) + 3600)
            old_token = f"{exp}.{hmac.new(b's0-the-copys-own|1234', exp.encode(), hashlib.sha256).hexdigest()}"
            c.cookies.set("dawn_session", old_token)
            assert (await c.get("/api/state")).status_code == 401
            c.cookies.clear()
            r = await c.post("/api/auth/login", json={"pin": "1234"})
            assert r.status_code == 200, r.text
            assert (await c.get("/api/state")).status_code == 200
            assert ctx.auth_secret and ctx.auth_secret != "s0-the-copys-own" and ctx.db.get("auth.secret") == "s0-the-copys-own"
            # a new PIN gives a new secret, here too: the session made under the old one ends
            before = ctx.auth_secret
            await ctx.cfg_mgr.update({"web": {"auth": {"pin": "4321"}}})
            assert ctx.auth_secret != before and (await c.get("/api/state")).status_code == 401
            assert tmp_config.with_name("auth-renew").exists()  # (security review, round S: see the next test)
    # a copy with no secret in it: the login works all the same (it was 500)
    (data / "dawn.db").unlink()
    away_setup(tmp_path, monkeypatch)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        assert app.state.ctx.db.mode == "away" and app.state.ctx.db.get("auth.secret") is None
        async with AsyncClient(transport=ASGITransport(app=app, client=("192.168.1.50", 50000)), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            assert (await c.post("/api/auth/login", json={"pin": "4321"})).status_code == 200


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
            assert detail.startswith(f"Dawn cannot save its alarms, presets and stations for good right now (its data disk, UUID=feed-0001, was not mounted at {data}")
            # (what it would last, as every page says: the sceptic, round S, found "gone when Dawn starts again")
            assert "restored now, they would last only until Dawn's data disk is back, or the Pi restarts, and the backup's settings would stay for good" in detail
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


async def test_a_pin_changed_while_the_disk_was_away_ends_the_sessions_made_before_once_it_is_back(tmp_config: Path, tmp_path: Path) -> None:
    """Security review, round S: a PIN changed while Dawn's database could not be written (the disk away), and changed
    back, brought the sessions made before (signed with the database's secret and that PIN) back with the disk. The
    mark it leaves beside config.yaml renews the database's secret at the next start on it, and goes."""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    db = Database(data / "dawn.db")
    db.set("auth.secret", "s1-before")
    db.engine.dispose()
    tmp_config.with_name("auth-renew").write_text("")
    health, _, ctx, _ = await started(tmp_config)
    assert health["ok"] and ctx.db.mode == "rw" and ctx.db.get("auth.secret") not in (None, "s1-before")
    assert not tmp_config.with_name("auth-renew").exists()
    # and with no mark, the secret is kept (sessions made since last)
    kept = ctx.db.get("auth.secret")
    _, _, ctx2, _ = await started(tmp_config)
    assert ctx2.db.get("auth.secret") == kept


async def test_the_away_copy_goes_once_dawns_database_is_in_use_again(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round S: a change made while the disk was away came back the next time it was away in that boot:
    the copy in /run was worked on again, from the same files on the card. Once dawn-core runs on its database again,
    the copy goes, and what was changed on it with it, as every text says."""
    data, fstab, mi, _ = away_setup(tmp_path, monkeypatch)
    health, _, ctx, _ = await started(tmp_config)
    assert ctx.db.mode == "away" and (tmp_path / "run" / "away" / "dawn.db").is_file()
    # the disk back: dawn-core starts on it (its database rw), and the copy goes
    mi.write_text(MOUNTINFO + f"70 22 8:1 / {data} rw,nosuid,nodev shared:40 - ext4 /dev/sda1 rw\n")
    health, _, ctx, _ = await started(tmp_config)
    assert ctx.db.mode == "rw" and not (tmp_path / "run" / "away").exists()
    # away again: a copy made afresh, with nothing of the first time in it
    mi.write_text(MOUNTINFO)
    _, state, ctx, _ = await started(tmp_config)
    assert ctx.db.mode == "away" and state["alarms"]["changed_away"] == []
    assert json.loads((tmp_path / "run" / "away" / "away-alarms.json").read_text())["changed"] == []


def test_the_away_copy_is_bounded(tmp_path: Path, monkeypatch) -> None:
    """Security review, round S: with no PIN set, a client on the LAN filled /run, where the copy is, through the
    API: sudo, logind and the installer failed with it. The copy may grow by what the rule leaves it as it is made
    (16 MiB at most; here 64 KiB), and a write past that fails, as "database or disk is full", which Diagnostics shows.
    Round T: the bound, taken afresh at each start, grew by 4 MiB at every restart; it is the one set when the copy was
    made."""
    monkeypatch.setattr(engine, "AWAY_GROWTH", 64 * 1024)
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    size = (sd / "dawn.db").stat().st_size
    work = tmp_path / "work"
    db = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    bound = json.loads((work / "copied-from.json").read_text())["bound"]
    assert db.mode == "away" and bound == size + 64 * 1024, (bound, size)
    with pytest.raises(Exception, match="full"):
        db.set("filler", "x" * (2 * 1024 * 1024))
    assert db.get("audio.volume") == 77  # what was there is read as ever
    db.set("audio.volume", 50)  # and a small change still made
    db.engine.dispose()
    assert (work / "dawn.db").stat().st_size <= bound
    # restarted three times, with the copy as large as it may be: the bound is the same
    for _ in range(3):
        again = Database(sd / "dawn.db", away="away for the test", work_dir=work)
        with again.engine.connect() as conn:
            pages = conn.exec_driver_sql("PRAGMA max_page_count").fetchone()[0] * conn.exec_driver_sql("PRAGMA page_size").fetchone()[0]
        assert again.mode == "away" and again.get("audio.volume") == 50 and pages == bound // 4096 * 4096, (pages, bound)
        again.engine.dispose()


def test_a_copy_too_large_for_memory_is_not_made(tmp_path: Path, monkeypatch) -> None:
    """Security review, round T: a card's copy of 64 MiB filled /run as it was copied, its part was left there, and
    dawn-core fell back to memory at every start. One larger than may be copied (128 MiB at most; with what it may grow
    by, three eighths of what is free there) is not copied: memory, with why; and a copy cut short leaves nothing in
    memory."""
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    monkeypatch.setattr(engine, "AWAY_COPY_MAX", (sd / "dawn.db").stat().st_size - 1)
    work = tmp_path / "work"
    db = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    assert db.mode == "memory" and "more than may be copied into memory" in (db.open_error or ""), db.open_error
    assert not list(work.glob("dawn.db*"))
    monkeypatch.setattr(engine, "AWAY_COPY_MAX", 128 * 1024 * 1024)
    real = engine.shutil.copyfile

    def cut_short(src, dst):  # (the copy fills what is free, part way)
        real(src, dst)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(engine.shutil, "copyfile", cut_short)
    db = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    assert db.mode == "memory" and "No space left on device" in (db.open_error or "")
    assert not list(work.glob("dawn.db*")), list(work.iterdir())


async def test_history_and_events_are_pruned_while_away(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round S: away, nothing was pruned (only rw was): a row of history a minute, and the events, grew
    the copy in /run until a reboot."""
    from dawn_core.diagnostics.service import DiagnosticsService
    away_setup(tmp_path, monkeypatch)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        assert ctx.db.mode == "away"
        pruned: list[str] = []
        diag = ctx.svc(DiagnosticsService)
        monkeypatch.setattr(diag.history, "prune", lambda days: pruned.append("history") or 0)
        monkeypatch.setattr(ctx.db, "prune_events", lambda days: pruned.append("events") or 0)
        await diag._prune()
        assert pruned == ["history", "events"]
        monkeypatch.setattr(ctx.db, "mode", "ro")
        await diag._prune()
        assert pruned == ["history", "events"]  # read-only: nothing can be deleted


def test_the_away_copy_is_never_made_in_the_data_directory(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round S: with the runtime directory inside the data directory (a fallback; not on a Pi), a copy
    made there was never noticed by a test: that directory is the SD card's while the disk is away."""
    from dawn_core.context import DawnContext
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    ctx = DawnContext.__new__(DawnContext)
    ctx.data_dir = tmp_path / "data"
    ctx.runtime_dir = tmp_path / "data" / "run"
    d = ctx._away_dir()
    assert tmp_path / "data" not in d.parents and d.parent == tmp_path / "tmp" and d.name.startswith("dawn-core-away-")
    ctx.runtime_dir = tmp_path / "run"
    assert ctx._away_dir() == tmp_path / "run" / "away"


async def test_every_change_the_person_makes_while_away_is_told_to_the_face(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round T (MC2, MC3): only an edit was tried, so a delete or a skip not told to the face passed every
    test. Switched off, skipped, deleted: each is told, as the occurrence it was due at when the copy was made."""
    import sqlite3

    data, _, _, _ = away_setup(tmp_path, monkeypatch)
    c = sqlite3.connect(data / "dawn.db")
    for label, time_ in (("second", "07:00"), ("third", "08:00")):
        c.execute("insert into alarm (label, enabled, time, repeat, days, skip_public_holidays, source, volume, ramp_seconds, snooze_minutes,"
                  " fallback_after_s, max_ring_minutes, skip_next, light_wake, light_wake_minutes, created_at, updated_at)"
                  " values (?, 1, ?, 'daily', '', 0, 'chime:gentle_bell', 30, 60, 9, 15, 60, 0, 0, 10, '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
                  (label, time_))
    c.commit()
    c.close()
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        assert app.state.ctx.db.mode == "away"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            items = {a["label"]: a for a in (await c.get("/api/state")).json()["alarms"]["items"]}
            assert set(items) == {"old copy 1", "second", "third"}
            assert (await c.post(f"/api/alarms/{items['old copy 1']['id']}/enabled", json={"enabled": False})).status_code == 200
            assert (await c.post(f"/api/alarms/{items['second']['id']}/skip-next", json={"skip": True})).status_code == 200
            assert (await c.delete(f"/api/alarms/{items['third']['id']}")).status_code == 200
            changed = (await c.get("/api/state")).json()["alarms"]["changed_away"]
            assert [(x["id"], x["at"]) for x in changed] == sorted((items[n]["id"], items[n]["next_at"]) for n in ("old copy 1", "second", "third")), changed
            assert all(x["created"] and x["created"].startswith("2026-01-01T00:00:00") for x in changed), changed
    # dawn-core started again in that boot: what was changed is read back from beside the copy (the sceptic, round U, MU3)
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        assert app.state.ctx.db.mode == "away"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            # (when it was made too: the sceptic, round V, losing it at a restart passed every test)
            assert (await c.get("/api/state")).json()["alarms"]["changed_away"] == changed


def test_the_away_copy_and_its_growth_take_three_eighths_of_what_is_free_and_it_keeps_a_rollback_journal(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round T (MC4, MC5): the limit set by what is free, and the bounds on the write-ahead log, could each
    be taken out with no test noticing. Here 4 MiB free: the copy is made, and it and what it may grow by take three
    eighths of that (security review, round V: a journal as large again); it keeps a rollback journal, not a write-ahead
    log (security review and the sceptic, round W)."""
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    size = (sd / "dawn.db").stat().st_size
    real = engine.os.statvfs

    class Little:  # 4 MiB free where the copy goes
        def __init__(self, st):
            self.f_frsize, self.f_bavail, self.f_flag = 4096, 1024, st.f_flag

    monkeypatch.setattr(engine.os, "statvfs", lambda p: Little(real(p)))
    db = Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work")
    bound = json.loads((tmp_path / "work" / "copied-from.json").read_text())["bound"]
    assert db.mode == "away" and bound == 4 * 1024 * 1024 * 3 // 8 - engine.AWAY_SLACK, (bound, size)
    with db.engine.connect() as conn:
        page = conn.exec_driver_sql("PRAGMA page_size").fetchone()[0]
        assert conn.exec_driver_sql("PRAGMA max_page_count").fetchone()[0] == bound // page
        assert conn.exec_driver_sql("PRAGMA journal_mode").fetchone()[0] == "truncate"
    # and with 4 MiB free, a copy of more than 0.25 MiB is not made (1.5 MiB, less the journal's 0.25 MiB, and the 1 MiB
    # it may at least grow by)
    (sd / "dawn.db-wal").write_bytes(b"\0" * (256 * 1024 - size + 1))
    assert Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work2").mode == "memory"
    (sd / "dawn.db-wal").write_bytes(b"\0" * (256 * 1024 - size))
    assert Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work3").mode == "away"


def test_a_copy_made_afresh_leaves_nothing_of_the_one_before(tmp_path: Path) -> None:
    """Security review, round U: the SD card's files changed within a boot while away, the copy was made again, and
    the first copy's bookkeeping (away-alarms.json: its alarms, and what was changed on them) was told of the second."""
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    work = tmp_path / "work"
    db = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    db.engine.dispose()
    (work / "away-alarms.json").write_text('{"base": {"1": ["2026-01-01T06:45:00+11:00", null]}, "changed": [1]}')
    os.utime(sd / "dawn.db", (1_800_000_000, 1_800_000_000))  # (the card's file changed: a new copy)
    again = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    assert again.mode == "away" and not (work / "away-alarms.json").exists(), sorted(p.name for p in work.iterdir())


async def test_a_copy_too_large_for_memory_is_said_with_why(tmp_config: Path, tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round U: Diagnostics said "no copy on the SD card under it that it can use", and not why (one too
    large for memory, not Dawn's, unreadable): why is said."""
    data, _, _, _ = away_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(engine, "AWAY_COPY_MAX", 1024)
    health, state, ctx, (away,) = await started(tmp_config, diag=1)
    assert ctx.db.mode == "memory", ctx.db.open_error
    assert ("an empty in-memory database, with no copy on the SD card under it that it can use (the copy on the SD card under it is "
            in away["detail"]) and "more than may be copied into memory" in away["detail"], away["detail"]


def test_a_copy_of_weeks_of_history_is_made_on_a_pi_zero(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round U: a quarter of what is free refused two weeks of Diagnostics history (14 MiB) on a Pi Zero
    2 W (41 MiB free in /run). With a log as large as the copy and its growth (security review, round V), it is still
    made, and may grow by more than 1 MiB; one of 14.25 MiB is not."""
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    size = (sd / "dawn.db").stat().st_size
    (sd / "dawn.db-wal").write_bytes(b"\0" * (14 * 1024 * 1024 - size))  # (an empty log, to make the copy that large)
    real = engine.os.statvfs

    class PiZero:  # 41 MiB free where the copy goes
        def __init__(self, st):
            self.f_frsize, self.f_bavail, self.f_flag = 4096, 41 * 256, st.f_flag

    monkeypatch.setattr(engine.os, "statvfs", lambda p: PiZero(real(p)))
    db = Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work")
    bound = json.loads((tmp_path / "work" / "copied-from.json").read_text())["bound"]
    assert db.mode == "away" and bound == 41 * 1024 * 1024 * 3 // 8 - engine.AWAY_SLACK and bound - 14 * 1024 * 1024 > 1024 * 1024, bound
    (sd / "dawn.db-wal").write_bytes(b"\0" * (14 * 1024 * 1024 + 256 * 1024 - size))
    db = Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work2")
    assert db.mode == "memory" and "is 14.2 MiB, more than may be copied into memory (14.1 MiB at most there" in (db.open_error or ""), db.open_error


def test_history_and_events_are_pruned_in_batches(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round U: one delete of weeks of rows logged as much as the file, in memory. Each batch is a
    transaction of its own; all are deleted."""
    from datetime import UTC, datetime, timedelta

    from dawn_core.db.models import EventRow
    monkeypatch.setattr(engine, "PRUNE_BATCH", 3)
    db = Database(tmp_path / "dawn.db")
    old = datetime.now(UTC) - timedelta(days=400)
    with db.session() as s:
        for i in range(10):
            s.add(EventRow(kind=f"old {i}", at=old))
        s.add(EventRow(kind="new"))
        s.commit()
    opened = []
    real = db.session

    def counted():
        opened.append(1)
        return real()

    monkeypatch.setattr(db, "session", counted)
    assert db.prune_events(30) == 10 and len(opened) == 4
    monkeypatch.setattr(db, "session", real)
    assert [e["kind"] for e in db.recent_events(20)] == ["new"]
    # the Diagnostics history too (the sceptic, round V: History.prune back to one DELETE passed every test)
    from dawn_core.db.models import MetricRow
    from dawn_core.diagnostics.history import History
    with db.session() as s:
        for _ in range(7):
            s.add(MetricRow(at=old, data="{}"))
        s.add(MetricRow(data="{}"))
        s.commit()
    opened.clear()
    monkeypatch.setattr(db, "session", counted)
    assert History(db).prune(30) == 7 and len(opened) == 3
    monkeypatch.setattr(db, "session", real)


def test_a_batch_of_a_prune_is_2000_rows(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round V: one batch of 2 million rows (one transaction, as before round U) passed every test."""
    import sqlite3

    db = Database(tmp_path / "dawn.db")
    db.engine.dispose()
    c = sqlite3.connect(tmp_path / "dawn.db")
    c.executemany("insert into metric (at, data) values (?, '{}')", [("2000-01-01 00:00:00.000000",)] * 4001)
    c.commit()
    c.close()
    opened = []
    real = db.session

    def counted():
        opened.append(1)
        return real()

    monkeypatch.setattr(db, "session", counted)
    from dawn_core.diagnostics.history import History
    assert History(db).prune(30) == 4001 and len(opened) == 3


def test_the_copy_and_its_journal_leave_a_quarter_of_what_is_free(tmp_path: Path, monkeypatch) -> None:
    """Security review, round V: the copy mostly history from before the data moved off the card, which the prune at
    start frees, and then one change as large as what that freed and the growth: its write-ahead log took that much
    again beside the file, and /run stayed full for the rest of the boot. Round W: the copy keeps a rollback journal,
    which holds the pages one change changes, once, and is emptied as it commits; the file is bound. After the largest
    change the copy allows, there is no write-ahead log, the journal is empty, and the file is within its bound."""
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from dawn_core.db.models import MetricRow
    free = 12 * 1024 * 1024
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    c = sqlite3.connect(sd / "dawn.db")
    old = datetime.now(UTC) - timedelta(days=60)
    payload = "{" + ",".join(f'"k{i}":[1.0,2.0,3.0]' for i in range(40)) + "}"
    n = 0
    while c.execute("PRAGMA page_count").fetchone()[0] * 4096 < free // 4:  # (history: a quarter of what is free)
        c.executemany("insert into metric (at, data) values (?, ?)",
                      [((old + timedelta(minutes=n + i)).strftime("%Y-%m-%d %H:%M:%S.000000"), payload) for i in range(200)])
        n += 200
        c.commit()
    c.close()
    for extra in ("-wal", "-shm"):
        assert not Path(f"{sd / 'dawn.db'}{extra}").exists()
    real = engine.os.statvfs

    class Free:  # 12 MiB free where the copy goes
        def __init__(self, st):
            self.f_frsize, self.f_bavail, self.f_flag = 4096, free // 4096, st.f_flag

    monkeypatch.setattr(engine.os, "statvfs", lambda p: Free(real(p)))
    work = tmp_path / "work"
    db = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    assert db.mode == "away", db.open_error
    assert db.prune_in_batches(MetricRow, datetime.now(UTC) - timedelta(days=7)) == n
    with db.engine.connect() as conn:
        page, most, pages, unused = (conn.exec_driver_sql(f"PRAGMA {p}").fetchone()[0] for p in ("page_size", "max_page_count", "page_count", "freelist_count"))
    db.set("filler", "x" * ((most - pages + unused) * page - 64 * 1024))  # one change: what the prune freed, and the growth
    files = {f.name: f.stat().st_size for f in work.iterdir() if f.name.startswith("dawn.db")}
    assert "dawn.db-wal" not in files and "dawn.db-shm" not in files and files.get("dawn.db-journal", 0) == 0, files
    assert (most - 24) * page <= files["dawn.db"] <= most * page, (files, most * page)
    db.set("audio.volume", 50)  # and the next change is made
    assert db.get("audio.volume") == 50 and not (work / "dawn.db-wal").exists()



async def test_what_an_older_dawn_core_kept_beside_the_copy_is_read(tmp_config: Path, tmp_path: Path, monkeypatch, caplog) -> None:
    """Security review, round V: round U kept each alarm the copy had with its occurrence alone ({id: at}); such a
    file, left in memory by an update in that boot, was taken for no alarm at all, and kept: no change made after was
    told to the face. It is read (with no time of making); one of another shape is made again from the copy as it is
    then; one that cannot be read is too, and said once."""
    import sqlite3

    data, _, _, _ = away_setup(tmp_path, monkeypatch)
    c = sqlite3.connect(data / "dawn.db")
    c.execute("insert into alarm (label, enabled, time, repeat, days, skip_public_holidays, source, volume, ramp_seconds, snooze_minutes,"
              " fallback_after_s, max_ring_minutes, skip_next, light_wake, light_wake_minutes, created_at, updated_at)"
              " values ('second', 1, '07:00', 'daily', '', 0, 'chime:gentle_bell', 30, 60, 9, 15, 60, 0, 0, 10, '2026-01-01 00:00:00', '2026-01-01 00:00:00')")
    c.commit()
    c.close()
    kept = tmp_path / "run" / "away" / "away-alarms.json"

    async def run(*steps: tuple[str, str]) -> list[dict]:
        app = create_app(ConfigManager(tmp_config, poll_s=10))
        async with app.router.lifespan_context(app):
            assert app.state.ctx.db.mode == "away"
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as h:
                items = {a["label"]: a for a in (await h.get("/api/state")).json()["alarms"]["items"]}
                run.items = items  # type: ignore[attr-defined]
                for label, _ in steps:
                    assert (await h.post(f"/api/alarms/{items[label]['id']}/enabled", json={"enabled": False})).status_code == 200
                for _ in range(3):  # (asked again at every change told)
                    out = (await h.get("/api/state")).json()["alarms"]["changed_away"]
                return out

    assert await run() == []
    first, second = run.items["old copy 1"], run.items["second"]  # type: ignore[attr-defined]
    # round U's file: read, and a change told as that occurrence, with no time of making
    kept.write_text(json.dumps({"base": {str(first["id"]): first["next_at"], str(second["id"]): second["next_at"]}, "changed": []}))
    assert await run(("old copy 1", "")) == [{"id": first["id"], "at": first["next_at"], "created": None}]
    # another shape: made again from the copy as it is now (the first switched off: no occurrence, nothing to tell)
    kept.write_text(json.dumps({"base": {str(first["id"]): 5}, "changed": [first["id"]]}))
    told = await run(("second", ""))
    assert [(x["id"], x["at"]) for x in told] == [(second["id"], second["next_at"])] and told[0]["created"], told
    # one whose numbers are no ids (Infinity: an OverflowError went by; security review, round W): made again
    kept.write_text('{"base": {"1": [null, null]}, "changed": [Infinity]}')
    assert await run() == [] and json.loads(kept.read_text())["changed"] == []
    # one that cannot be read: made again, and said once
    kept.write_text("{not json")
    caplog.clear()
    assert await run() == []
    assert json.loads(kept.read_text())["changed"] == []
    assert len([r for r in caplog.records if "cannot read which alarms the SD card's copy had" in r.getMessage()]) == 1, caplog.records


async def test_an_alarm_is_named_by_when_it_was_made_which_an_edit_and_a_restore_keep(tmp_config: Path) -> None:
    """NextAlarm.created names the alarm to the face, with its id: when it was made, which an edit keeps (the sceptic,
    round V: when it was last changed, in its place, passed every test), and a restore of a backup too (the sceptic,
    round V: a restore made it new, and switched off on the SD card's copy while the disk was away, the alarm still
    rang from the face)."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as c:
            made = (await c.post("/api/alarms", json={"label": "Work", "time": "06:30"})).json()
            first = (await c.get("/api/state")).json()["alarms"]["next"]
            assert first["id"] == made["id"] and first["created"], first
            await asyncio.sleep(0.01)
            r = await c.put(f"/api/alarms/{made['id']}", json={"label": "Work, edited", "time": "06:40"})
            assert r.status_code == 200, r.text
            again = (await c.get("/api/state")).json()["alarms"]["next"]
            assert again["label"] == "Work, edited" and again["created"] == first["created"], (first, again)
            backup = (await c.get("/api/system/backup")).json()
            await asyncio.sleep(0.01)
            assert (await c.post("/api/system/restore", json=backup)).status_code == 200
            restored = (await c.get("/api/state")).json()["alarms"]["next"]
            assert restored["id"] == first["id"] and restored["created"] == first["created"], (first, restored)
            # one written with no offset (by an install whose SQLModel is 0.0.44 or older), and one with another
            # offset: the same instant, in UTC (the sceptic, round W: a restore refused the first whole)
            for stamp in (first["created"][:26], (datetime.fromisoformat(first["created"]).astimezone(timezone(timedelta(hours=11)))).isoformat()):
                for a in backup["db"]["alarms"]:
                    a["created_at"] = stamp
                r = await c.post("/api/system/restore", json=backup)
                assert r.status_code == 200, r.text
                assert (await c.get("/api/state")).json()["alarms"]["next"]["created"] == first["created"], stamp
            # one in a backup with no time of making (hand-made, or older): made now, as before
            for a in backup["db"]["alarms"]:
                a.pop("created_at", None)
            assert (await c.post("/api/system/restore", json=backup)).status_code == 200
            assert (await c.get("/api/state")).json()["alarms"]["next"]["created"] != first["created"]


@pytest.mark.parametrize("change", ["deleted", "switched on", "edited"])
async def test_an_alarm_due_at_no_time_when_the_copy_was_made_is_told_too(tmp_config: Path, tmp_path: Path, monkeypatch, change: str) -> None:
    """The sceptic, round V: Work was off on the card when the data moved, and switched on (and moved) on the disk.
    The disk away, Work deleted, switched on or edited here: changed_away said nothing, Work being due at no time when
    the copy was made, and the face rang it (twice, switched on here: core's ring and its own). Told, by when it was
    made, by which the face takes the alarm itself."""
    import sqlite3

    data, _, _, _ = away_setup(tmp_path, monkeypatch)
    c = sqlite3.connect(data / "dawn.db")
    c.execute("insert into alarm (label, enabled, time, repeat, days, skip_public_holidays, source, volume, ramp_seconds, snooze_minutes,"
              " fallback_after_s, max_ring_minutes, skip_next, light_wake, light_wake_minutes, created_at, updated_at)"
              " values ('Work', 0, '06:30', 'daily', '', 0, 'chime:gentle_bell', 30, 60, 9, 15, 60, 0, 0, 10, '2026-02-02 00:00:00', '2026-02-02 00:00:00')")
    c.commit()
    c.close()
    app = create_app(ConfigManager(tmp_config, poll_s=10))
    async with app.router.lifespan_context(app):
        assert app.state.ctx.db.mode == "away"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Dawn-Client": "1"}) as h:
            state = (await h.get("/api/state")).json()
            assert state["system"]["data_away"] is True  # (what the leave setting's text goes by)
            work = next(a for a in state["alarms"]["items"] if a["label"] == "Work")
            if change == "deleted":
                r = await h.delete(f"/api/alarms/{work['id']}")
            elif change == "switched on":
                r = await h.post(f"/api/alarms/{work['id']}/enabled", json={"enabled": True})
            else:
                r = await h.put(f"/api/alarms/{work['id']}", json={"label": "Work", "time": "06:40", "enabled": False})
            assert r.status_code == 200, r.text
            changed = (await h.get("/api/state")).json()["alarms"]["changed_away"]
            assert changed == [{"id": work["id"], "at": None, "created": changed[0]["created"]}] and changed[0]["created"].startswith("2026-02-02T00:00:00"), changed


def test_the_copy_grows_by_16_mib_and_is_128_mib_at_most_however_much_is_free(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round V: the 16 MiB its growth may take, and the 128 MiB the copy may, could be changed with no test
    noticing. Here 10 GiB free: the copy may grow by 16 MiB, and one of 129 MiB is not made (it is not copied to be
    measured: what is on the card says its size)."""
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    size = (sd / "dawn.db").stat().st_size
    real = engine.os.statvfs

    class Lots:  # 10 GiB free where the copy goes
        def __init__(self, st):
            self.f_frsize, self.f_bavail, self.f_flag = 4096, 10 * 1024 * 256, st.f_flag

    monkeypatch.setattr(engine.os, "statvfs", lambda p: Lots(real(p)))
    db = Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work")
    assert db.mode == "away" and json.loads((tmp_path / "work" / "copied-from.json").read_text())["bound"] == size + 16 * 1024 * 1024
    db.engine.dispose()
    with (sd / "dawn.db-wal").open("wb") as f:  # (sparse: nothing written)
        f.truncate(129 * 1024 * 1024 - size)
    db = Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work2")
    assert db.mode == "memory" and "is 129.0 MiB, more than may be copied into memory (128.0 MiB at most there" in (db.open_error or ""), db.open_error
    assert not list((tmp_path / "work2").glob("dawn.db*"))


def test_a_reader_held_open_makes_a_change_to_the_copy_wait_and_nothing_grows(tmp_path: Path) -> None:
    """Security review and the sceptic, round W: reads kept in flight (Diagnostics' history, the events) held the copy's
    write-ahead log open, every change made meanwhile was appended to it, past the bound, and /run was full until a
    reboot. The copy keeps a rollback journal: a change waits for the reader, and nothing grows meanwhile. A copy whose
    tables are all in the card's -wal (a dawn-core stopped with SIGTERM) is read whole into the file as it is made."""
    import sqlite3
    import threading

    sd = tmp_path / "sd"
    sd.mkdir()
    wal_only_copy(sd)
    work = tmp_path / "work"
    db = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    assert db.mode == "away" and not (work / "dawn.db-wal").exists(), sorted(f.name for f in work.iterdir())
    with db.engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").fetchone()[0] == "truncate"
    bound = json.loads((work / "copied-from.json").read_text())["bound"]
    reader = sqlite3.connect(work / "dawn.db", check_same_thread=False, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM kv").fetchone()  # (a read, held open until its transaction ends)
    threading.Timer(1.0, lambda: reader.execute("COMMIT")).start()
    sizes = []
    for i in range(20):
        db.set(f"filler {i}", "x" * (64 * 1024))
        sizes.append(sum(f.stat().st_size for f in work.iterdir() if f.name.startswith("dawn.db")))
    reader.close()
    assert not (work / "dawn.db-wal").exists() and max(sizes) <= bound + 64 * 1024, (sizes, bound)
    assert all(db.get(f"filler {i}") == "x" * (64 * 1024) for i in range(20))


def test_a_copy_that_cannot_keep_a_rollback_journal_is_not_run_on(tmp_path: Path, monkeypatch) -> None:
    """Security review and the sceptic, round W: the copy keeps a rollback journal (with a write-ahead log, reads kept in
    flight let it grow until /run was full). One that cannot switch to it is not run on: memory, with why."""
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    monkeypatch.setattr(engine, "AWAY_JOURNAL", "nonsense")  # (SQLite leaves the journal as it is for a mode it does not know)
    db = Database(sd / "dawn.db", away="away for the test", work_dir=tmp_path / "work")
    assert db.mode == "memory" and "its journal could not be made a rollback journal (it is" in (db.open_error or ""), db.open_error


def test_a_copy_kept_from_earlier_that_cannot_be_used_is_made_again(tmp_path: Path) -> None:
    """The sceptic, round X: a copy kept in /run from earlier in the boot that could not be used (one an older dawn-core
    made with a write-ahead log, /run too full to switch it) left Dawn with no alarms, said to be the SD card's fault,
    and stayed in /run. It is made again from the SD card's copy, and that what was changed on it is lost is said."""
    sd = tmp_path / "sd"
    sd.mkdir()
    seed_sd_copy(sd / "dawn.db")
    work = tmp_path / "work"
    db = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    assert db.mode == "away"
    db.set("audio.volume", 50)
    db.engine.dispose()
    (work / "dawn.db").write_bytes(b"not a database, now" * 300)
    again = Database(sd / "dawn.db", away="away for the test", work_dir=work)
    assert again.mode == "away" and again.get("audio.volume") == 77, again.open_error
    assert again.open_error.endswith("the copy made of it earlier in this boot could not be used, and was made again: what was changed on it is lost")
    # a fresh copy that cannot be used is not made again and again: memory, with why, and nothing of it left in memory
    # (the sceptic, round Y: one of 23 MiB stayed in /run, and was made again at every restart)
    again.engine.dispose()
    (sd / "dawn.db").write_bytes(b"not a database either" * 300)
    os.utime(sd / "dawn.db", (1_900_000_000, 1_900_000_000))
    assert Database(sd / "dawn.db", away="away for the test", work_dir=work).mode == "memory"
    assert not [f.name for f in work.iterdir() if f.name.startswith("dawn.db") or f.name == "copied-from.json"], sorted(f.name for f in work.iterdir())


def test_an_engine_that_could_not_open_its_database_is_disposed_of(tmp_path: Path, monkeypatch) -> None:
    """The sceptic, round Y: _open disposing of an engine that failed (so that nothing holds the copy it would have
    worked on, which is then made again) was in no test."""
    from sqlalchemy.engine import Engine

    disposed = []
    real = Engine.dispose
    monkeypatch.setattr(Engine, "dispose", lambda self, *a, **k: (disposed.append(1), real(self, *a, **k))[1])
    (tmp_path / "dawn.db").write_bytes(b"not a database" * 300)
    with pytest.raises(Exception):  # noqa: B017
        Database(tmp_path / "dawn.db")._open(f"sqlite:///{tmp_path / 'dawn.db'}", create=False)
    assert disposed, "not disposed of"
