"""
agent/sqlite_db.py -- the one place OpenMailBot opens SQLite.

Every SQLite file the server touches (per-user ``chat_thread_processing.db`` and
``draft_cache.db``, ``backend/imap_users.db``, the
system ``keys.db``, the agent_backend databases) should be opened through this
module, so they all get the same settings:

* ``journal_mode=WAL``   readers no longer block the writer and vice versa.
  WAL is a persistent property of the file; it is switched on once per file
  per process (see below) and existing rollback-journal databases are
  converted in place on first open, no migration step.
* busy timeout of ``BUSY_TIMEOUT_SECONDS`` -- a connection that finds the
  database locked waits for the lock instead of failing at once with
  "database is locked".
* ``synchronous=NORMAL`` -- safe against application crashes in WAL mode; a
  power cut can lose the last few commits, never corrupt the file.
* ``foreign_keys`` -- off by default, which is what every database except the
  agent_backend ``app.db`` expects; callers that want it pass
  ``foreign_keys=True``.

Usage::

    from agent.sqlite_db import connect

    with connect(path) as conn:          # commit on success, rollback on error,
        cur = conn.cursor()              # connection always closed
        cur.execute("SELECT ...", (...,))
        row = cur.fetchone()

    with connect(path, immediate=True) as conn:   # read-then-write atomically
        ...

``conn`` is a plain ``sqlite3.Connection``, so cursors, ``row_factory``,
``rowcount``, ``lastrowid`` and exception types are unchanged; converting an
old ``sqlite3.connect`` call site does not change its SQL.

Design choice
-------------
A small, cheap ``SQLiteEngine`` object per absolute database path, kept in a
bounded LRU cache, that hands out a *short-lived* stdlib ``sqlite3``
connection for each ``with connect(...)`` block.

* Why stdlib and not SQLAlchemy: SQLAlchemy is not a dependency of
  ``backend/`` or ``agent/`` (it appears only in
  ``impa-agent/impa_agent/login/requirements.txt``) and none of this code uses
  it; every call site is written against ``sqlite3`` cursors and rows.
* Why short-lived connections and not a pool or a per-thread connection cache:
  the server runs pipelines in a thread pool whose threads come and go plus a
  background IMAP monitor thread, and there is one database file per user.
  A cached connection would pin an open file descriptor per (thread, user),
  would have to be invalidated when a user's tree is wiped and recreated
  (an open connection keeps writing to the unlinked inode), and could not be
  shared across threads without ``check_same_thread=False`` plus locking.
  Opening an SQLite connection is cheap (tens of microseconds), so each
  ``with`` block owns its connection, it never crosses threads, and nothing is
  held open between calls. Thread safety comes from confinement, concurrency
  between connections from WAL plus the busy timeout.
* What the engine caches: only the fact that per-file setup (parent directory
  creation, switching the file to WAL) was done, keyed by the file's
  ``(st_dev, st_ino)``. If the file is deleted and recreated (a user reset),
  the inode changes and setup runs again for the new file. Engines hold no
  file handles, so evicting one from the LRU (``MAX_CACHED_ENGINES``) costs
  nothing but a repeat of the idempotent setup.

When the last connection to a WAL database closes, SQLite checkpoints and
removes the ``-wal`` and ``-shm`` files, so while the server is idle the
``.db`` file alone is the complete database. Code that copies or deletes a
database while connections may be open must treat ``<db>``, ``<db>-wal`` and
``<db>-shm`` as one unit. SQLite creates the side files with the same
permission bits as the database file.
"""

import logging
import os
import sqlite3
import threading
from collections import OrderedDict
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

logger = logging.getLogger(__name__)

BUSY_TIMEOUT_SECONDS = 10.0
MAX_CACHED_ENGINES = 256

_MEMORY_PATHS = ("", ":memory:")


class SQLiteEngine:
    """Per-database-file settings and one-time setup. Cheap; holds no handles."""

    def __init__(self, path: str):
        self.path = path
        self.journal_mode: Optional[str] = None
        self._setup_for = None  # (st_dev, st_ino) of the file setup was done for
        self._lock = threading.Lock()

    def _file_key(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def open(
        self,
        *,
        row_factory: Optional[Callable] = None,
        foreign_keys: bool = False,
        create_dirs: bool = True,
    ) -> sqlite3.Connection:
        key = self._file_key()
        if key is None and create_dirs:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)

        conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS)
        try:
            if key is None or key != self._setup_for:
                self._setup_file(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=%s" % ("ON" if foreign_keys else "OFF"))
            if row_factory is not None:
                conn.row_factory = row_factory
        except BaseException:
            conn.close()
            raise
        return conn

    def _setup_file(self, conn: sqlite3.Connection) -> None:
        with self._lock:
            key = self._file_key()
            if key is not None and key == self._setup_for:
                return
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            except sqlite3.OperationalError as e:
                # Another connection held a lock past the busy timeout. The
                # database still works in its current mode; try again next open.
                logger.warning("Could not switch %s to WAL yet: %s", self.path, e)
                return
            self.journal_mode = str(mode).lower()
            if self.journal_mode != "wal":
                logger.warning("SQLite %s is in journal_mode=%s, not wal", self.path, mode)
            self._setup_for = self._file_key()


_engines: "OrderedDict[str, SQLiteEngine]" = OrderedDict()
_engines_lock = threading.Lock()


def get_engine(path: str) -> SQLiteEngine:
    """Return the cached engine for ``path`` (made absolute), creating it if needed."""
    abspath = os.path.abspath(os.fspath(path))
    with _engines_lock:
        engine = _engines.get(abspath)
        if engine is None:
            engine = SQLiteEngine(abspath)
            _engines[abspath] = engine
            while len(_engines) > MAX_CACHED_ENGINES:
                _engines.popitem(last=False)
        else:
            _engines.move_to_end(abspath)
        return engine


def open_connection(
    path: str,
    *,
    row_factory: Optional[Callable] = None,
    foreign_keys: bool = False,
    create_dirs: bool = True,
) -> sqlite3.Connection:
    """Open a configured connection that the caller owns and must close.

    Prefer ``connect()``. This exists for the few places that keep one
    connection for an object's lifetime; wrap their
    writes in ``transaction(conn)``.
    """
    if os.fspath(path) in _MEMORY_PATHS:
        conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS)
        conn.execute("PRAGMA foreign_keys=%s" % ("ON" if foreign_keys else "OFF"))
        if row_factory is not None:
            conn.row_factory = row_factory
        return conn
    return get_engine(path).open(
        row_factory=row_factory, foreign_keys=foreign_keys, create_dirs=create_dirs
    )


@contextmanager
def transaction(conn: sqlite3.Connection, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on exception, on an existing connection."""
    if immediate:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    else:
        conn.commit()


@contextmanager
def connect(
    path: str,
    *,
    row_factory: Optional[Callable] = None,
    foreign_keys: bool = False,
    immediate: bool = False,
    create_dirs: bool = True,
) -> Iterator[sqlite3.Connection]:
    """Short-lived connection: commit on success, rollback on error, always closed.

    ``immediate=True`` starts the transaction with ``BEGIN IMMEDIATE`` so a
    SELECT-then-INSERT/UPDATE sequence holds the write lock throughout and
    cannot race another writer. ``create_dirs`` creates the parent directory
    when the database file does not exist yet.
    """
    conn = open_connection(
        path, row_factory=row_factory, foreign_keys=foreign_keys, create_dirs=create_dirs
    )
    try:
        with transaction(conn, immediate=immediate):
            yield conn
    finally:
        conn.close()


def _cache_size() -> int:
    """Number of cached engines (for tests)."""
    with _engines_lock:
        return len(_engines)
