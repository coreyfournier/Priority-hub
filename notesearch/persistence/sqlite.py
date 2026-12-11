"""SQLite plumbing shared by the SQLite repositories of one database file."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path


class SqliteDatabase:
    """One SQLite file: a connection shared by its repositories, and a lock that serializes their use of it.

    Repositories use rows/row/value to read and tx() to change things; tx() commits when its block ends and rolls
    back if the block raises."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock | None = None):
        conn.row_factory = sqlite3.Row
        self.conn = conn
        self.lock = lock or threading.RLock()

    @classmethod
    def open(cls, path: Path, wal: bool = True) -> "SqliteDatabase":
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
        if wal:
            conn.execute("PRAGMA journal_mode = WAL")
        return cls(conn)

    @contextmanager
    def tx(self):
        """A block of changes made together: committed at the end, rolled back on an error."""
        with self.lock:
            try:
                yield self.conn
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def script(self, sql: str) -> None:
        """Schema: CREATE ... IF NOT EXISTS statements."""
        with self.lock:
            self.conn.executescript(sql)
            self.conn.commit()

    def migrate_users(self, schema: str, tables, **kw) -> list[str]:
        """Create a schema, first converting tables from before users (persistence/sqlite_migrate.add_users)."""
        from . import sqlite_migrate
        with self.lock:
            done = sqlite_migrate.add_users(self.conn, schema, tables, **kw)
            self.conn.commit()
        return done

    def add_columns(self, columns: dict) -> None:
        """Columns added after a table was first made: {table: {column: declaration}}."""
        from . import sqlite_migrate
        with self.lock:
            sqlite_migrate.add_columns(self.conn, columns)
            self.conn.commit()

    def rows(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def row(self, sql: str, args=()) -> dict | None:
        with self.lock:
            r = self.conn.execute(sql, args).fetchone()
        return dict(r) if r is not None else None

    def value(self, sql: str, args=(), default=None):
        """The first column of the first row, or default."""
        with self.lock:
            r = self.conn.execute(sql, args).fetchone()
        return r[0] if r is not None and r[0] is not None else default

    def run(self, sql: str, args=()) -> int:
        """One change, committed: the number of rows it touched."""
        with self.tx() as c:
            return c.execute(sql, args).rowcount


# ---- database files (backups, the Storage page)

class DatabaseFileError(Exception):
    """A database file couldn't be opened or read."""


def copy_database(src: Path, dest: Path) -> None:
    """One consistent copy of a database file, while writers carry on (in WAL mode the copy reads a snapshot)."""
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def table_stats(path: Path) -> list[dict]:
    """Per table of a database file: name, rows, bytes (with its indexes, when SQLite can tell) and whether it is
    virtual (a full-text index, counted through its own storage tables). Read-only. Largest first."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error as e:
        raise DatabaseFileError(str(e)) from e
    try:
        conn.execute("PRAGMA query_only = 1")
        tables = conn.execute("SELECT name, type, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE "
                              "'sqlite_%' ORDER BY name").fetchall()
        sizes = {}
        try:  # space per table, including its indexes
            index_of = dict(conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'").fetchall())
            for name, pgsize in conn.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"):
                owner = index_of.get(name, name)
                sizes[owner] = sizes.get(owner, 0) + int(pgsize or 0)
        except sqlite3.Error:
            pass  # dbstat isn't compiled in: rows only
        out = []
        for name, _type, sql in tables:
            virtual = (sql or "").upper().startswith("CREATE VIRTUAL")
            rows = None
            if not virtual:
                try:
                    rows = conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                except sqlite3.Error:
                    rows = None
            out.append({"name": name, "rows": rows, "bytes": sizes.get(name), "virtual": virtual})
        out.sort(key=lambda t: (-(t["bytes"] or 0), t["name"]))
        return out
    except sqlite3.Error as e:
        raise DatabaseFileError(str(e)) from e
    finally:
        conn.close()
