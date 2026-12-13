"""Opening the database never stops dawn-core: a file that cannot be written is read, one that cannot be read is
replaced by an empty one in memory, and both are said so."""

from __future__ import annotations

import os
import pwd
import sqlite3
from pathlib import Path

from dawn_core.db import Database


def test_a_database_that_cannot_be_written_is_opened_read_only(tmp_path: Path, monkeypatch) -> None:
    p = tmp_path / "dawn.db"
    good = Database(p)
    good.set("audio.volume", 42)
    good.log_event("x")
    good.engine.dispose()
    real_open = Database._open

    def ro_only(self, url, *, create):  # the card has gone read-only: the writable open fails
        if create and "memory" not in url and "mode=ro" not in url and not url.startswith("sqlite://" + "?"):
            raise sqlite3.OperationalError("unable to open database file")
        return real_open(self, url, create=create)

    monkeypatch.setattr(Database, "_open", ro_only)
    db = Database(p)
    assert db.mode == "ro" and not db.degraded and "unable to open" in (db.open_error or "")
    assert db.get("audio.volume") == 42  # read from the file
    # nothing changed is kept, and nothing says otherwise (the sceptic, round S: "until Dawn restarts" passed every test)
    assert db.keeps is None
    assert db.try_set("audio.volume", 50) is False and db.write_errors == 1  # nothing can be saved
    db.log_event("y")  # never raises
    assert db.write_errors == 2


def test_a_database_that_cannot_be_read_gives_an_empty_one_in_memory(tmp_path: Path) -> None:
    blocker = tmp_path / "data"
    blocker.write_text("not a directory")  # the data directory cannot exist
    db = Database(blocker / "dawn.db")
    assert db.mode == "memory" and db.degraded and db.open_error
    assert db.get("audio.volume", 35) == 35
    db.set("audio.volume", 40)  # works, in memory
    assert db.get("audio.volume") == 40 and db.write_errors == 0


def test_a_corrupt_database_file_gives_an_empty_one_in_memory(tmp_path: Path) -> None:
    p = tmp_path / "dawn.db"
    p.write_bytes(b"this is not a database at all" * 100)
    db = Database(p)
    assert db.mode == "memory" and db.degraded and "not a database" in (db.open_error or "")
    assert "sqlalche.me" not in (db.open_error or "") and db.dir_problem is None  # the driver's words, without SQLAlchemy's link


def test_an_in_memory_database_by_choice_is_not_degraded() -> None:
    db = Database(":memory:")
    assert db.mode == "memory" and not db.degraded and db.open_error is None


def _memory_databases(tmp_path: Path) -> list[Database]:
    """The three ways to an in-memory database: by choice, when the file cannot be read, and while the data disk is away."""
    blocker = tmp_path / "data"
    blocker.write_text("not a directory")
    return [Database(":memory:"), Database(blocker / "dawn.db"), Database(tmp_path / "dawn.db", away="its data disk is away")]


def _in_threads(*runs: tuple) -> None:
    """Run (function, *args) each in a thread of its own, and wait for all."""
    import threading

    threads = [threading.Thread(target=f, args=args) for f, *args in runs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def _read_and_log(db: Database, seen: dict[str, object]) -> None:
    try:
        seen["volume"] = db.get("audio.volume")
        db.log_event("from_a_thread")
    except Exception as e:  # noqa: BLE001
        seen["error"] = e


def test_an_in_memory_database_is_the_same_in_every_thread(tmp_path: Path) -> None:
    """Diagnostics and its history use the database from threads of their own: each one had a database of its own
    there, empty and without tables ('no such table'), and wrote into nothing."""
    for db in _memory_databases(tmp_path):
        assert db.mode == "memory"
        db.set("audio.volume", 40)
        seen: dict[str, object] = {}
        _in_threads((_read_and_log, db, seen))
        assert seen == {"volume": 40}
        assert [e["kind"] for e in db.recent_events()] == ["from_a_thread"] and db.write_errors == 0


def _writer(db: Database, i: int, errors: list[BaseException]) -> None:
    for j in range(100):
        try:
            db.set(f"k{i}.{j}", j)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        db.log_event("t", i=i, j=j)


def _reader(db: Database, errors: list[BaseException]) -> None:
    for _ in range(200):
        try:
            db.all_kv()
            db.recent_events(5)
        except Exception as e:  # noqa: BLE001
            errors.append(e)


def test_threads_take_turns_on_an_in_memory_database(tmp_path: Path) -> None:
    """One connection for every thread: used by two at once it loses writes and fails ('bad parameter or other API
    misuse'), so a session is one thread's at a time. (All three are opened alike: the one while the disk is away.)"""
    db = _memory_databases(tmp_path)[2]
    errors: list[BaseException] = []
    _in_threads(*[(_writer, db, i, errors) for i in range(4)], (_reader, db, errors), (_reader, db, errors))
    assert errors == [] and db.write_errors == 0
    assert len(db.all_kv()) == 400 and len(db.recent_events(10_000)) == 400


def test_a_data_directory_that_is_missing_or_not_dawns_is_said_so(tmp_path: Path, monkeypatch) -> None:
    """What the face and Diagnostics say is what to put right: the directory (the installer does), not the SD card."""
    (tmp_path / "file").write_text("x")
    db = Database(tmp_path / "file" / "data" / "dawn.db")
    assert db.mode == "memory" and db.open_error == db.dir_problem == f"the data directory {tmp_path / 'file' / 'data'} is missing"
    assert db.dir_kind == "missing"
    not_dir = Database(tmp_path / "file" / "dawn.db")
    assert not_dir.open_error == f"the data directory {tmp_path / 'file'} is not a directory" and not_dir.dir_kind == "not_dir"
    # another user's (root's, to the dawn user: the top of a fresh disk, or what an old install left on the SD card)
    data, empty = tmp_path / "data", tmp_path / "empty"
    empty.mkdir()
    seed = Database(data / "dawn.db")
    seed.set("audio.volume", 42)
    seed.engine.dispose()
    real_open, real_access = Database._open, os.access

    def no_write(self, url, *, create):
        if "mode=ro" not in url and url != "sqlite://":
            raise sqlite3.OperationalError("unable to open database file")
        return real_open(self, url, create=create)

    monkeypatch.setattr(Database, "_open", no_write)
    monkeypatch.setattr(os, "access", lambda p, mode, **kw: False if Path(p) in (data, empty) else real_access(p, mode, **kw))
    # dawn-core is another user than the directory's owner here (the tests may run as its owner, root even)
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 4321)
    owner = pwd.getpwuid(data.stat().st_uid).pw_name
    db = Database(data / "dawn.db")  # read, nothing saved: the reason is the directory
    assert db.mode == "ro" and db.open_error == db.dir_problem == f"the data directory {data} is {owner}'s, and dawn-core cannot write in it"
    assert db.dir_kind == "not_writable"
    assert db.get("audio.volume") == 42
    db = Database(empty / "dawn.db")  # nothing to read either
    assert db.mode == "memory" and db.degraded and db.open_error == f"the data directory {empty} is {owner}'s, and dawn-core cannot write in it"
    # its own, without write permission: a mode to change, not an owner (nor the installer, which does not change modes)
    monkeypatch.setattr(os, "geteuid", lambda: data.stat().st_uid)
    db = Database(empty / "dawn.db")
    assert db.dir_kind == "mode" and db.open_error.startswith(f"the data directory {empty} is dawn-core's own, but its mode (d")
    # storage gone read-only (the sceptic, round O: it was said to be dawn's, with the installer as the advice)
    real_statvfs = os.statvfs

    class ReadOnly:
        def __init__(self, p):
            self.f_flag = real_statvfs(p).f_flag | os.ST_RDONLY

    monkeypatch.setattr(os, "statvfs", lambda p: ReadOnly(p) if Path(p) in (data, empty) else real_statvfs(p))
    db = Database(empty / "dawn.db")
    assert db.dir_kind == "read_only" and db.open_error == f"the data directory {empty} is on storage that is read-only"
    db = Database(data / "dawn.db")
    assert db.mode == "ro" and db.dir_kind == "read_only" and db.get("audio.volume") == 42
