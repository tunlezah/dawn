"""SQLite engine wrapper (sync SQLModel, called from the event loop via to_thread
only where it matters; the DB is tiny and local).

Opening never fails: an SD card that has gone read-only, or a database file that
cannot be opened, must not keep dawn-core (and with it every alarm) from
starting. The file is opened for writing; if that fails it is opened read-only
(the alarms are read, nothing can be saved); if even that fails an empty
in-memory database stands in, and `mode` says so for Diagnostics and the face.
When Dawn's data is on a disk that is not mounted (`away`), the file here is
the SD card's old copy (system/datadir.py): it is read, never written, as a
read-only card is: its alarms ring as they were, and nothing set meanwhile
is hidden under the disk once it is back.

An in-memory database exists only on its connection: it is one connection,
shared by every thread (Diagnostics and its history run in threads of their
own), and `session` lets one thread at a time use it.
"""

from __future__ import annotations

import json
import logging
import os
import pwd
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


class Database:
    def __init__(self, path: str | Path, away: str | None = None):
        """`away`: why the file is not Dawn's database as it is now (Dawn's data is on a disk that is not mounted, and
        the file is the SD card's old copy under it: system/datadir.py). It is then only read (immutable: no lock, no
        -wal or -shm made, nothing written), or, when there is none to read, not used at all."""
        self.path = Path(path)
        self.away = away
        self.write_errors = 0  # writes that failed (storage read-only or full); Diagnostics shows them
        self.last_write_error: str | None = None
        self._write_error_logged = 0.0
        self.mode = "rw"  # rw | ro (the file is read, nothing can be saved) | memory (nothing could be read)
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
            # the alarms of that day ring, rather than none (the face's one remembered alarm, once; on a clock without
            # a panel, nothing): the owner's choice, after the sceptic's round-O review
            if self.path.is_file():
                try:
                    self.engine = self._open(f"sqlite:///file:{self.path}?mode=ro&immutable=1&uri=true", create=False)
                    self.mode = "ro"
                    self.open_error = f"{away}: the copy on the SD card under it, as old as the day the data moved off the card, is read, not written"
                    self.stale = self._wal_unread()
                    if self.stale:
                        self.open_error += "; its write-ahead log is not read, so what was changed in it last may be missing"
                    log.critical("%s is read, not written: %s; its alarms ring as they were, nothing is saved", self.path, away)
                    return
                except Exception as e:  # noqa: BLE001
                    self.open_error = f"{away}; the copy on the SD card under it cannot be read ({_why(e)})"
            else:
                self.open_error = f"{away}; there is no copy of Dawn's database on the SD card under it"
            log.critical("%s not read: %s; running with an empty in-memory database: no alarms are known", self.path, self.open_error)
            self.engine = self._open("sqlite://", create=True)
            self.mode = "memory"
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

    def _open(self, url: str, *, create: bool) -> Engine:
        # In memory, one connection for every thread: SQLAlchemy's default there is one per thread, and so, in every
        # thread but this one, another database, empty and without tables
        pool = {"poolclass": StaticPool} if url == "sqlite://" else {}
        engine = create_engine(url, connect_args={"check_same_thread": False}, **pool)

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            cur = dbapi_conn.cursor()
            for pragma in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "PRAGMA foreign_keys=ON"):
                try:
                    cur.execute(pragma)
                except Exception as e:  # noqa: BLE001  (a read-only file cannot switch journal modes)
                    log.debug("%s: %s", pragma, e)
            cur.close()

        if create:
            SQLModel.metadata.create_all(engine)
        else:
            with engine.connect() as conn:  # prove it can be read before relying on it
                conn.execute(text("SELECT name FROM sqlite_master LIMIT 1")).fetchall()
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
            with self.session() as s:
                n = s.exec(delete(EventRow).where(EventRow.at < cutoff)).rowcount  # type: ignore[arg-type,attr-defined]
                s.commit()
        except Exception as e:  # noqa: BLE001
            self.write_failed("prune events", e)
            return 0
        return int(n or 0)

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
