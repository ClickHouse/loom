"""Read a coding tool's SQLite store without changing it, while the tool may be running.

A store the tool is using in WAL mode is read in place under one snapshot; a closed one
is opened `immutable`, which creates no side file, and the result is kept only when the
file did not change during the read. A store held in a way SQLite cannot share (an
exclusive WAL, a rollback journal mid-write) or that changed during the read is copied
to a private temporary directory first, unless the copy would be too large.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path

# not a setting: a copy of a larger store fills the temp disk; close the app instead
_MAX_COPY_BYTES = 2 * 1024**3
# not a setting: a store still changing after this many copies is being written
_COPY_ATTEMPTS = 3


class StoreTooLarge(Exception):
    """A store that must be copied to be read, and is over the copy cap or kept changing
    under every copy: the caller prints the line that asks to close the app."""

    def __init__(self, path: Path, size: int) -> None:
        super().__init__(path, size)
        self.path = path
        self.size = size


def _side(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def _fingerprint(path: Path) -> tuple[object, ...] | None:
    """What changes when a rollback-journal writer commits: size, mtime and the file
    change counter (header bytes 24-27, raised by every commit, so a same-size write
    within one mtime tick is seen), plus whether a journal or WAL exists. None when
    the file cannot be read: that counts as changed."""
    try:
        st = path.stat()
        with path.open("rb") as fh:
            header = fh.read(100)
    except OSError:
        return None
    journal = _side(path, "-journal").exists()
    wal = _side(path, "-wal").exists()
    return (st.st_size, st.st_mtime_ns, header[24:28], journal, wal)


def _side_stats(path: Path) -> tuple[object, ...]:
    out: list[object] = [_fingerprint(path)]
    for suffix in ("-wal", "-journal"):
        try:
            st = _side(path, suffix).stat()
            out.append((st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            out.append(None)
    return tuple(out)


def _connect(path: Path, query: str) -> sqlite3.Connection:
    """A read-only connection; the probe reads the schema so a locked or broken store
    fails here, before `read` runs."""
    conn = sqlite3.connect(path.resolve().as_uri() + query, uri=True, timeout=2.0)
    try:
        conn.execute("PRAGMA query_only=1")
        conn.execute("BEGIN")  # one snapshot for every statement of `read`
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _copy_and_read[T](
    path: Path, read: Callable[[sqlite3.Connection], T], *, label: str, say: Callable[[str], None]
) -> T:
    sides = [p for p in (_side(path, "-wal"), _side(path, "-journal")) if p.exists()]
    size = sum(p.stat().st_size for p in (path, *sides) if p.exists())
    if size > _MAX_COPY_BYTES:
        raise StoreTooLarge(path, size)
    from server.cli._transcripts.model import format_bytes

    say(f"copying {path} ({format_bytes(size)}) to read it while {label} holds it")
    with tempfile.TemporaryDirectory(prefix="loom-import-") as tmp:
        copy = Path(tmp) / path.name
        for _ in range(_COPY_ATTEMPTS):
            before = _side_stats(path)
            shutil.copyfile(path, copy)
            for side in sides:
                if side.exists():
                    shutil.copyfile(side, _side(copy, side.name[len(path.name) :]))
            if _side_stats(path) == before and before[0] is not None:
                break
        else:
            raise StoreTooLarge(path, size)
        # A plain connection: SQLite replays the copied WAL or rolls back a hot journal.
        with closing(sqlite3.connect(copy, timeout=2.0)) as conn:
            conn.execute("PRAGMA query_only=1")
            return read(conn)


def read_store[T](
    path: Path, read: Callable[[sqlite3.Connection], T], *, label: str, say: Callable[[str], None]
) -> T:
    """`read(conn)` on `path` without writing to it or beside it. `read` returns plain
    data, never a cursor: its result may be thrown away and `read` run again on a copy.
    Raises `StoreTooLarge` when a needed copy is over the cap."""
    journal = _side(path, "-journal").exists()
    wal = _side(path, "-wal").exists()
    shm = _side(path, "-shm").exists()
    if journal or (wal and not shm):
        return _copy_and_read(path, read, label=label, say=say)
    if wal:
        # The app has the store open: a WAL snapshot keeps its writes out of the read,
        # and only the -shm reader marks change.
        try:
            conn = _connect(path, "?mode=ro")
        except sqlite3.DatabaseError:
            return _copy_and_read(path, read, label=label, say=say)
        with closing(conn):
            return read(conn)
    before = _fingerprint(path)
    try:
        # `immutable` creates no -wal or -shm, but turns off SQLite's locks: a rollback
        # writer committing during the read can hand it torn pages, hence the check.
        with closing(_connect(path, "?mode=ro&immutable=1")) as conn:
            result = read(conn)
    except sqlite3.DatabaseError:
        return _copy_and_read(path, read, label=label, say=say)
    after = _fingerprint(path)
    if before is not None and before == after and not after[3] and not after[4]:
        return result
    return _copy_and_read(path, read, label=label, say=say)


def tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def has_columns(conn: sqlite3.Connection, table: str, cols: Iterable[str]) -> bool:
    """Whether `table` (a name from `tables`, never a caller's value) has every column."""
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    return set(cols) <= have
