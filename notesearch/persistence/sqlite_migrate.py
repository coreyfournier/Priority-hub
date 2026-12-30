"""One-time conversion of tables from before users: each gets a user_id column, and its rows go to the owner.

Tables whose key changes (a connector's name, a setting's key: unique per person now, not overall) can't be altered
in place in SQLite, so each is rebuilt: renamed aside, created again from the module's current schema, filled from
the old rows (keeping rowids, so full-text indexes built on them stay valid), and the old one dropped. It runs in
one transaction: either every listed table is converted or none is.
"""
import logging
import sqlite3

from ..users import OWNER

log = logging.getLogger(__name__)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def needs_users(conn: sqlite3.Connection, tables) -> list[str]:
    """The listed tables that exist and have no user_id yet."""
    return [t for t in tables if _exists(conn, t) and "user_id" not in _columns(conn, t)]


def add_users(conn: sqlite3.Connection, schema: str, tables, owner_value=OWNER,
              extra_columns: dict | None = None) -> list[str]:
    """Create the schema; first convert any listed table from before users (its rows go to owner_value).

    extra_columns ({table: {column: declaration}}) are the columns a module adds after its schema (ALTER TABLE on
    start-up); they're added to the new table before the old rows are copied, so their values are kept. Returns the
    tables converted. owner_value can differ per table: pass a dict {table: user}.
    """
    todo = needs_users(conn, tables)
    if not todo:
        conn.executescript(schema)
        add_columns(conn, extra_columns or {})
        return []
    log.info("adding users to %s", ", ".join(todo))
    old_cols = {t: _columns(conn, t) for t in todo}
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for t in todo:
            # the old table's own indexes and triggers would keep their names and block the new ones'
            for kind, name in conn.execute("SELECT type, name FROM sqlite_master WHERE tbl_name = ? AND type IN "
                                           "('index', 'trigger') AND name NOT LIKE 'sqlite_autoindex%'", (t,)).fetchall():
                conn.execute(f'DROP {kind.upper()} "{name}"')
            conn.execute(f'ALTER TABLE "{t}" RENAME TO "_before_users_{t}"')
        for statement in _statements(schema):
            conn.execute(statement)
        add_columns(conn, {t: c for t, c in (extra_columns or {}).items() if t in todo})
        for t in todo:
            new_cols = _columns(conn, t)
            keep = [c for c in old_cols[t] if c in new_cols and c != "user_id"]
            # rowid too: an FTS index whose content table is this one refers to rows by rowid (a table with an
            # INTEGER PRIMARY KEY copies it as that column already)
            cols = (["rowid"] if _has_rowid(conn, t) and not _rowid_alias(conn, t) else []) + keep
            user = owner_value.get(t, OWNER) if isinstance(owner_value, dict) else owner_value
            quoted = ", ".join(f'"{c}"' if c != "rowid" else "rowid" for c in cols)
            conn.execute(f'INSERT INTO "{t}" (user_id, {quoted}) SELECT ?, {quoted} FROM "_before_users_{t}"', (user,))
            conn.execute(f'DROP TABLE "_before_users_{t}"')
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    return todo


def add_columns(conn: sqlite3.Connection, extra_columns: dict) -> None:
    """Add columns that are missing ({table: {column: declaration}})."""
    for table, cols in extra_columns.items():
        have = set(_columns(conn, table))
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {col} {decl}')


def _has_rowid(conn: sqlite3.Connection, table: str) -> bool:
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0] or ""
    return "WITHOUT ROWID" not in sql.upper()


def _rowid_alias(conn: sqlite3.Connection, table: str) -> bool:
    """True when the table's key is a single INTEGER PRIMARY KEY column, which is the rowid under another name."""
    pk = [(r[2] or "").upper() for r in conn.execute(f'PRAGMA table_info("{table}")') if r[5]]
    return pk == ["INTEGER"]


def _statements(schema: str) -> list[str]:
    """The schema's statements one by one (executescript would commit the open transaction)."""
    out, buf = [], ""
    for line in schema.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("--") and not buf.strip():
            continue
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out
