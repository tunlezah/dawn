"""SQLite engine wrapper (sync SQLModel, called from the event loop via to_thread
only where it matters; the DB is tiny and local).

Opening never fails: an SD card that has gone read-only, or a database file that
cannot be opened, must not keep dawn-core (and with it every alarm) from
starting. The file is opened for writing; if that fails it is opened read-only
(the alarms are read, nothing can be saved); if even that fails an empty
in-memory database stands in, and `mode` says so for Diagnostics and the face.
When Dawn's data is on a disk that is not mounted (`away`), the file here is
the SD card's old copy (system/datadir.py). Dawn works on a copy of it, with
its write-ahead log (what a stopped dawn-core leaves holds its newest changes,
or every table, only there), made in the runtime directory: in memory, kept
until the Pi restarts. Its alarms ring as Dawn last left them on the SD card
(the day the data moved off it, or a run on the card since); what is changed
lasts until the disk is back or the Pi restarts; nothing on the SD card, nor
on the disk, is written.

An in-memory database exists only on its connection: it is one connection,
shared by every thread (Diagnostics and its history run in threads of their
own), and `session` lets one thread at a time use it.
"""

from __future__ import annotations

import json
import logging
import os
import pwd
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, delete, select

from .models import KV, EventRow

log = logging.getLogger("dawn.db")


def _why(e: BaseException) -> str:
    """An exception in a line: SQLAlchemy's wrapper adds the SQL and a link to its documentation to the driver's own
    words, which the face and Diagnostics show."""
    orig = getattr(e, "orig", None)
    inner = orig if isinstance(orig, BaseException) else e
    return f"{type(inner).__name__}: {inner}"


# the copy worked on while Dawn's data disk is away, in memory (Database._working_copy)
MIB = 1024 * 1024
AWAY_COPY_MAX = 128 * MIB  # the largest copy made
AWAY_GROWTH = 16 * MIB  # how much it may grow, at most
AWAY_MIN_GROWTH = 1 * MIB  # and at least: a copy with no room for that is not made
AWAY_SLACK = MIB // 4  # what its journal adds to the pages it holds (a header; 8 bytes a page), with room to spare
AWAY_JOURNAL = "truncate"  # a rollback journal, emptied as each change commits (Database._open)
PRUNE_BATCH = 2000  # rows deleted in one transaction


class AwayTooLarge(Exception):
    """The SD card's copy is larger than may be copied into memory (Database._working_copy)."""


class Database:
    def __init__(self, path: str | Path, away: str | None = None, work_dir: Path | None = None):
        """`away`: why the file is not Dawn's database as it is now (Dawn's data is on a disk that is not mounted, and
        the file is the SD card's old copy under it: system/datadir.py). A copy of it is worked on then, in `work_dir`
        (_away); with none to copy, nothing is known."""
        self.path = Path(path)
        self.away = away
        self.work_path: Path | None = None  # the copy worked on while away
        # how long what is changed lasts, when it is not for good (the face, the web app and Diagnostics say it)
        self.keeps: str | None = None
        self.write_errors = 0  # writes that failed (storage read-only or full); Diagnostics shows them
        self.last_write_error: str | None = None
        self._write_error_logged = 0.0
        # rw | ro (the file is read, nothing can be saved) | memory (nothing could be read) | away (a copy of the SD
        # card's old copy is worked on: _away)
        self.mode = "rw"
        self.open_error: str | None = None  # why it is not rw
        # what is wrong with the directory, said plainly (missing, or another user's): Diagnostics says to run the
        # installer then, rather than to check the SD card; dir_kind is which (missing, unreachable, not_dir, read_only,
        # mode: its own, without write permission; not_writable: another user's)
        self.dir_problem: str | None = None
        self.dir_kind: str | None = None
        # read-only, with a write-ahead log beside the file that this open cannot read: what was read is as of the last
        # checkpoint, so alarms changed since then are missing and the face's own memory of them is the better one
        self.stale = False
        self._lock = threading.RLock()  # in memory: one session at a time (session)
        if str(self.path) == ":memory:":
            self.engine = self._open("sqlite://", create=True)
            self.mode = "memory"
            return
        if away is not None:
            self._away(away, work_dir)
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.error("cannot create %s: %s", self.path.parent, e)
        try:
            self.engine = self._open(f"sqlite:///{self.path}", create=True)
            return
        except Exception as e:  # noqa: BLE001
            self.dir_kind, self.dir_problem = self._dir_problem() or (None, None)
            self.open_error = self.dir_problem or _why(e)
            log.error("cannot open %s for writing (%s); trying read-only", self.path, _why(e) if self.dir_problem is None else f"{self.dir_problem}: {_why(e)}")
        try:
            # immutable: no locks and no -shm/-wal files, which a read-only filesystem cannot create
            self.engine = self._open(f"sqlite:///file:{self.path}?mode=ro&immutable=1&uri=true", create=False)
            self.mode = "ro"
            log.error("%s is read-only: alarms and settings are read from it, but nothing can be saved", self.path)
            self.stale = self._wal_unread()
            if self.stale:
                wal = self.path.with_name(self.path.name + "-wal")
                self.open_error = f"{self.open_error}; {wal.name} is present and an immutable open does not read it: changes since the last checkpoint are missing"
                log.critical("%s has a write-ahead log this read-only open cannot read: alarms changed since the last checkpoint are missing", self.path)
            return
        except Exception as e:  # noqa: BLE001
            if self.dir_problem is None:  # (otherwise the same cause)
                self.open_error = f"{self.open_error}; read-only: {_why(e)}"
            log.critical("cannot read %s at all (%s); running with an empty in-memory database: no alarms are known",
                         self.path, self.open_error if self.dir_problem is None else f"{self.dir_problem}; read-only: {_why(e)}")
        self.engine = self._open("sqlite://", create=True)
        self.mode = "memory"
        self.keeps = "until Dawn restarts"

    def _away(self, away: str, work_dir: Path | None) -> None:
        """Dawn's data disk away. The SD card's copy is copied, with its write-ahead log, into `work_dir` and opened
        there as Dawn's database: its alarms ring as Dawn last left them on the SD card (the owner's choice
        after the sceptic's round-O review: rather than none but the face's one remembered alarm, and on a clock without
        a panel, none), and what is changed on it lasts until the disk is back or the Pi restarts (the owner's choice
        after round Q: refused, an old alarm could be neither switched off nor skipped). The copy is read as a rw open
        sees it, -wal and all (the sceptic, round Q: an immutable read of dawn.db alone saw no tables at all after a
        stop, for hours after an install), and nothing on the SD card is written. The copy made earlier in this boot,
        from the same files, is the one worked on again: what was changed, and what rang, are kept across a restart of
        dawn-core (round Q: a stopped alarm rang again)."""
        why = "there is no copy of Dawn's database on the SD card under it"
        if self.path.is_file():
            try:
                if work_dir is None:
                    raise OSError("no runtime directory to make a copy in")
                made, again = work_dir / "copied-from.json", ""
                kept = made.is_file()
                try:
                    work = self._run_on_copy(work_dir)
                except AwayTooLarge:
                    raise
                except Exception as e:  # noqa: BLE001
                    if not kept:
                        raise
                    # a copy kept from earlier in this boot that cannot be used now (one an older dawn-core made with a
                    # write-ahead log, in a /run with no room left to switch it: the sceptic, round X, and its fault
                    # was put on the SD card's copy): made again from the SD card's copy, and what was changed on the
                    # one before is lost, as said
                    log.error("the copy in %s, made earlier in this boot, cannot be used (%s): made again from %s", work_dir, _why(e), self.path)
                    made.unlink(missing_ok=True)
                    work = self._run_on_copy(work_dir)
                    again = "; the copy made of it earlier in this boot could not be used, and was made again: what was changed on it is lost"
                self.mode, self.work_path = "away", work
                self.keeps = "until Dawn's data disk is back, or the Pi restarts"
                self.open_error = f"{away}: Dawn runs on a copy of the copy on the SD card under it, as Dawn last left it there{again}"
                log.critical("%s is copied to %s and run on: %s", self.path, work, away)
                return
            except AwayTooLarge as e:
                why = str(e)
            except sqlite3.DatabaseError as e:  # (OperationalError too: no such table)
                what = "is not Dawn's database" if "no such table" in str(e) else "cannot be read"
                why = f"the copy on the SD card under it {what} ({_why(e)})"
            except Exception as e:  # noqa: BLE001
                why = f"the copy on the SD card under it cannot be read or copied ({_why(e)})"
        self.open_error = f"{away}; {why}"
        self.keeps = "until Dawn restarts"
        log.critical("%s not used: %s; running with an empty in-memory database: no alarms are known", self.path, self.open_error)
        self.engine = self._open("sqlite://", create=True)
        self.mode = "memory"

    def _run_on_copy(self, work_dir: Path) -> Path:
        """The copy (_working_copy) checked to be Dawn's, and opened as the database. One that cannot be is not left in
        memory (the sceptic, round Y: a card's copy of 23 MiB that was not Dawn's stayed in /run, and was made again at
        every restart)."""
        work, bound = self._working_copy(work_dir)
        try:
            c = sqlite3.connect(work)  # a copy that opens and is not Dawn's is not taken
            try:
                c.execute("SELECT 1 FROM kv, alarm, preset LIMIT 0").fetchall()
            finally:
                c.close()
            self.engine = self._open(f"sqlite:///{work}", create=True, max_bytes=bound)
        except BaseException:
            for f in work_dir.iterdir():
                if f.name.startswith("dawn.db") or f.name == "copied-from.json":
                    f.unlink(missing_ok=True)
            raise
        return work

    def _working_copy(self, work_dir: Path) -> tuple[Path, int]:
        """dawn.db and its -wal, copied into `work_dir` (made the first time in this boot, or when the SD card's files
        have changed since: their sizes and times are kept beside the copy), and how large it may grow. That is in
        memory (/run), which the rest of the system needs too (sudo, logind, the installer). The copy and what it may
        grow by (16 MiB at most, 1 MiB at least) take no more than three eighths of what is free there as it is made,
        less AWAY_SLACK (the copy 128 MiB at most). It keeps a rollback journal, not a write-ahead log: a change
        journals the pages it changes, once, and the journal is emptied as it commits; a reader makes a change wait,
        not the journal grow. So file and journal together take three quarters of what is free at most, and a quarter
        is left (security review and the sceptic, round W: with a write-ahead log, reads kept in flight held it open,
        and every change made meanwhile was appended to it, past the bound, until /run was full for the boot). Set as it is made, the same at every start in that boot (security review, rounds S and T:
        changes from the LAN, with no PIN set, filled /run; the bound, taken afresh at each start, grew by 4 MiB at
        each; a card's copy of 64 MiB filled it as it was copied. The sceptic, round U: a quarter of what is free
        refused a copy with two weeks of Diagnostics history on a Pi Zero 2 W, and no alarm rang. Security review,
        round V: with half of what is free for the copy, one alarm with a label as large as what the start's prune
        had freed, and the growth, was one change; its log could not go back into the file, and /run stayed full for
        the rest of the boot)."""
        def stamp(f: Path) -> list[int] | None:
            try:
                st = f.stat()
            except FileNotFoundError:
                return None
            return [st.st_size, st.st_mtime_ns]

        wal = self.path.with_name(self.path.name + "-wal")
        stamps = [stamp(self.path), stamp(wal)]
        work, made = work_dir / "dawn.db", work_dir / "copied-from.json"
        work_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            kept = json.loads(made.read_text())
            if work.is_file() and kept.get("from") == stamps and isinstance(kept.get("bound"), int):
                return work, kept["bound"]
        except (OSError, ValueError, AttributeError):
            pass
        # (a copy made afresh: nothing of the one before is left, the bookkeeping of what was changed on it included;
        # security review, round U)
        for f in work_dir.iterdir():
            if f.is_file() or f.is_symlink():
                f.unlink()
        st = os.statvfs(work_dir)
        free = st.f_bavail * st.f_frsize
        size = sum(s[0] for s in stamps if s)
        room = free * 3 // 8 - AWAY_SLACK  # (the copy and what it may grow by; a journal as large again)
        most = min(AWAY_COPY_MAX, room - AWAY_MIN_GROWTH)
        if size > most:
            raise AwayTooLarge(f"the copy on the SD card under it is {size / MIB:.1f} MiB, more than may be copied into memory "
                               f"({max(0, most) / MIB:.1f} MiB at most there: the copy, what it may grow by and its journal take no "
                               "more than three quarters of what is free)")
        bound = size + min(AWAY_GROWTH, room - size)
        try:
            if wal.is_file():
                shutil.copyfile(wal, work_dir / "dawn.db-wal")
            shutil.copyfile(self.path, work_dir / "dawn.db.part")
            os.replace(work_dir / "dawn.db.part", work)
        except BaseException:
            for f in work_dir.glob("dawn.db*"):  # (nothing of a copy that did not finish is left in memory)
                f.unlink(missing_ok=True)
            raise
        made.write_text(json.dumps({"from": stamps, "bound": bound}))
        return work, bound

    def _wal_unread(self) -> bool:
        """A write-ahead log beside the file, which an immutable open does not read."""
        try:
            return self.path.with_name(self.path.name + "-wal").stat().st_size > 0
        except OSError:
            return False

    def _dir_problem(self) -> tuple[str, str] | None:
        """What keeps this user from making the file in its directory (its kind, and in words), or None."""
        d = self.path.parent
        try:
            st = d.stat()
        except (FileNotFoundError, NotADirectoryError):
            return "missing", f"the data directory {d} is missing"
        except OSError as e:
            return "unreachable", f"the data directory {d} cannot be reached ({e.strerror})"
        if not stat.S_ISDIR(st.st_mode):
            return "not_dir", f"the data directory {d} is not a directory"
        if not os.access(d, os.W_OK | os.X_OK):
            # storage gone read-only is no one's to put right by owners (the sceptic, round O: it was said to be
            # "dawn's, and dawn-core cannot write in it", and the installer was the advice)
            try:
                if os.statvfs(d).f_flag & os.ST_RDONLY:
                    return "read_only", f"the data directory {d} is on storage that is read-only"
            except OSError:
                pass
            if st.st_uid == os.geteuid():
                return "mode", f"the data directory {d} is dawn-core's own, but its mode ({stat.filemode(st.st_mode)}) does not let it write there"
            try:
                owner = pwd.getpwuid(st.st_uid).pw_name
            except KeyError:
                owner = f"uid {st.st_uid}"
            return "not_writable", f"the data directory {d} is {owner}'s, and dawn-core cannot write in it"
        return None

    def _open(self, url: str, *, create: bool, max_bytes: int | None = None) -> Engine:
        # In memory, one connection for every thread: SQLAlchemy's default there is one per thread, and so, in every
        # thread but this one, another database, empty and without tables
        pool = {"poolclass": StaticPool} if url == "sqlite://" else {}
        engine = create_engine(url, connect_args={"check_same_thread": False}, **pool)

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            cur = dbapi_conn.cursor()
            pragmas = ["PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "PRAGMA foreign_keys=ON"]
            if max_bytes is not None:
                # the copy worked on while Dawn's data disk is away (_working_copy): a rollback journal (a copy made
                # by an older dawn-core in this boot is switched to one here), and a bound on the file, set on every
                # connection: SQLite keeps it per connection; a write past it fails as "database or disk is full",
                # which Diagnostics shows. A change journals what it changes, so deletes are made in batches
                page = cur.execute("PRAGMA page_size").fetchone()[0] or 4096
                # (the card's -wal goes into the file as the first connection switches; one that cannot switch is not
                # run on, as its log could fill /run: Dawn runs with no data then, and says why)
                mode = cur.execute(f"PRAGMA journal_mode={AWAY_JOURNAL}").fetchone()[0]
                if mode != AWAY_JOURNAL:
                    cur.close()
                    raise sqlite3.OperationalError(f"its journal could not be made a rollback journal (it is {mode})")
                # (the bound checked as the journal is: set, or not run on; security review, round X)
                most = max(1, max_bytes // page)
                if cur.execute(f"PRAGMA max_page_count={most}").fetchone()[0] > max(most, cur.execute("PRAGMA page_count").fetchone()[0]):
                    cur.close()
                    raise sqlite3.OperationalError("its bound could not be set")
                pragmas = ["PRAGMA synchronous=NORMAL", "PRAGMA foreign_keys=ON"]
            for pragma in pragmas:
                try:
                    cur.execute(pragma)
                except Exception as e:  # noqa: BLE001  (a read-only file cannot switch journal modes)
                    log.debug("%s: %s", pragma, e)
            cur.close()

        try:
            if create:
                SQLModel.metadata.create_all(engine)
            else:
                # prove it can be read, and is Dawn's, before relying on it: an empty file, or another SQLite database,
                # opens all the same, and every service that reads it then failed to start (security review, round Q)
                with engine.connect() as conn:
                    conn.execute(text("SELECT 1 FROM kv, alarm, preset LIMIT 0")).fetchall()
        except BaseException:
            engine.dispose()  # (nothing of it left open: the copy it would have worked on may be made again)
            raise
        return engine

    @property
    def degraded(self) -> bool:
        """Nothing could be read from the real database: the alarms are unknown."""
        return self.mode == "memory" and str(self.path) != ":memory:"

    @contextmanager
    def session(self) -> Iterator[Session]:
        if self.mode != "memory":
            with Session(self.engine) as s:
                yield s
            return
        # in memory every session is on the one connection (_open): one at a time, or one thread's commit, or the
        # rollback of a session that is closed, takes in what another thread has not finished
        with self._lock, Session(self.engine) as s:
            yield s

    # ---- kv --------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        with self.session() as s:
            row = s.get(KV, key)
            if row is None:
                return default
            try:
                return json.loads(row.value)
            except json.JSONDecodeError:
                return row.value

    def set(self, key: str, value: Any) -> None:
        with self.session() as s:
            row = s.get(KV, key)
            if row is None:
                row = KV(key=key, value=json.dumps(value))
                s.add(row)
            else:
                row.value = json.dumps(value)
                s.add(row)
            s.commit()

    def try_set(self, key: str, value: Any) -> bool:
        """`set` for state worth keeping that must not stop the caller (volume, a ring in progress): an SD card
        that has gone read-only or a full disk is logged, and False is returned."""
        try:
            self.set(key, value)
        except Exception as e:  # noqa: BLE001
            self.write_failed(key, e)
            return False
        return True

    def write_failed(self, what: str, e: BaseException) -> None:
        """Count a failed write and log it at most once a minute (the alarm engine retries every second)."""
        self.write_errors += 1
        self.last_write_error = f"{what}: {e}"
        now = time.monotonic()
        if now - self._write_error_logged > 60:
            self._write_error_logged = now
            log.error("database write failed (%s): %s", what, e)

    def all_kv(self) -> dict[str, Any]:
        with self.session() as s:
            out = {}
            for row in s.exec(select(KV)).all():
                try:
                    out[row.key] = json.loads(row.value)
                except json.JSONDecodeError:
                    out[row.key] = row.value
            return out

    # ---- events ----------------------------------------------------------
    def log_event(self, kind: str, **detail: Any) -> None:
        """Record an event. Never raises: the log is for reading later, and nothing that logs (an alarm firing
        above all) may fail because the storage has gone read-only or is full. The journal still gets it."""
        try:
            with self.session() as s:
                s.add(EventRow(kind=kind, detail=json.dumps(detail, default=str)))
                s.commit()
        except Exception as e:  # noqa: BLE001
            self.write_failed(f"event {kind}", e)
        log.info("event %s %s", kind, detail, extra={"dawn_kind": kind})

    def events_since(self, since: datetime, kinds: list[str] | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Events at or after `since` (aware datetime), newest first, optionally of some kinds only."""
        with self.session() as s:
            q = select(EventRow).where(EventRow.at >= since.astimezone(UTC))
            if kinds:
                q = q.where(EventRow.kind.in_(kinds))  # type: ignore[attr-defined]
            rows = s.exec(q.order_by(EventRow.at.desc()).limit(limit)).all()  # type: ignore[attr-defined]
        return [self._event(r) for r in rows]

    @staticmethod
    def _event(r: EventRow) -> dict[str, Any]:
        try:
            d = json.loads(r.detail)
        except json.JSONDecodeError:
            d = {"detail": r.detail}
        at = r.at if r.at.tzinfo else r.at.replace(tzinfo=UTC)
        return {"id": r.id, "at": at.isoformat(), "kind": r.kind, **d}

    def prune_events(self, days: int) -> int:
        """Delete events older than `days` (the table grew for ever otherwise). Never raises: a read-only
        database simply keeps them."""
        cutoff = datetime.now(UTC) - timedelta(days=days)
        try:
            return self.prune_in_batches(EventRow, cutoff)
        except Exception as e:  # noqa: BLE001
            self.write_failed("prune events", e)
            return 0

    def prune_in_batches(self, model: Any, cutoff: datetime) -> int:
        """Delete `model`'s rows from before `cutoff`, PRUNE_BATCH at a time, each its own transaction: the write-ahead
        log holds what one change writes, and one delete of weeks of rows in the copy worked on while Dawn's data disk
        is away (in memory) made it as large as the file (the sceptic, round U)."""
        total = 0
        while True:
            with self.session() as s:
                ids = select(model.id).where(model.at < cutoff).limit(PRUNE_BATCH)
                n = int(s.exec(delete(model).where(model.id.in_(ids))).rowcount or 0)  # type: ignore[arg-type,attr-defined,union-attr]
                s.commit()
            total += n
            if n < PRUNE_BATCH:
                return total

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.session() as s:
            rows = s.exec(select(EventRow).order_by(EventRow.at.desc()).limit(limit)).all()  # type: ignore[attr-defined]
            out = []
            for r in rows:
                try:
                    d = json.loads(r.detail)
                except json.JSONDecodeError:
                    d = {"detail": r.detail}
                at = r.at if r.at.tzinfo else r.at.replace(tzinfo=UTC)
                out.append({"id": r.id, "at": at.isoformat(), "kind": r.kind, **d})
            return out
