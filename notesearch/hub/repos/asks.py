"""Ask: each question, its steps, answer and sources (hub/ask.py). steps, sources and documents are stored as JSON
and handed out as Python values."""
from __future__ import annotations

import json
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase

JSON_FIELDS = {"steps": "[]", "sources": "{}", "documents": "[]", "pending": "{}"}


class AskRepository(Protocol):
    def get(self, user: int, ask_id: str) -> dict | None: ...
    def add(self, user: int, ask: dict) -> None: ...
    def update(self, user: int, ask_id: str, fields: dict) -> None: ...
    def history(self, user: int, review_id: str, scope: str, words: list[str], limit: int, offset: int,
                with_total: bool) -> tuple[list[dict], int | None]: ...
    def done_ids(self, user: int) -> list[str]: ...  # oldest first


SCHEMA = """
CREATE TABLE IF NOT EXISTS asks (
    id        TEXT PRIMARY KEY,
    user_id   INTEGER NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',   -- the previous question in the same conversation
    question  TEXT NOT NULL,
    status    TEXT NOT NULL,              -- running, done, failed
    steps     TEXT NOT NULL DEFAULT '[]', -- [{thought, tool, args, summary}]
    answer    TEXT NOT NULL DEFAULT '',
    sources   TEXT NOT NULL DEFAULT '{}', -- label -> source
    error     TEXT NOT NULL DEFAULT '',
    model     TEXT NOT NULL DEFAULT '',
    rating    TEXT,
    rating_note TEXT NOT NULL DEFAULT '',
    created   REAL NOT NULL,
    finished  REAL
);
"""
# added after the first version (added on start-up when missing)
ASK_COLUMNS = {"review_id": "TEXT NOT NULL DEFAULT ''",  # a question about a PR review
               "scope": "TEXT NOT NULL DEFAULT ''",      # or about the Focus list ("focus"), to-dos ("todos"),
                                                         # a Focus chat or email ("msg:<key>") or item ("task:<key>")
               "documents": "TEXT NOT NULL DEFAULT '[]'",  # documents this question wrote or revised
               "mode": "TEXT NOT NULL DEFAULT ''",          # fast, balanced or deep ('' = balanced)
               "model_choice": "TEXT NOT NULL DEFAULT ''",  # a model the person picked ('' = the mode's default)
               "pending": "TEXT NOT NULL DEFAULT '{}'"}     # a tool call waiting for the person's approval
COLUMNS = {"id", "parent_id", "question", "status", "steps", "answer", "sources", "error", "model", "rating",
           "rating_note", "created", "finished", *ASK_COLUMNS}


class SqliteAsks:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.migrate_users(SCHEMA, ("asks",), extra_columns={"asks": ASK_COLUMNS})

    def get(self, user: int, ask_id: str) -> dict | None:
        r = self.db.row("SELECT * FROM asks WHERE id = ? AND user_id = ?", (ask_id, user))
        if r is None:
            return None
        r.pop("user_id", None)
        for k, empty in JSON_FIELDS.items():
            r[k] = json.loads(r.get(k) or empty)
        return r

    def _check(self, fields: dict) -> dict:
        bad = set(fields) - COLUMNS
        if bad:
            raise ValueError(f"not a question field: {sorted(bad)}")
        return {k: json.dumps(v) if k in JSON_FIELDS else v for k, v in fields.items()}

    def add(self, user: int, ask: dict) -> None:
        values = self._check(ask)
        cols = ["user_id", *values]
        self.db.run(f"INSERT INTO asks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    (user, *values.values()))

    def update(self, user: int, ask_id: str, fields: dict) -> None:
        values = self._check(fields)
        self.db.run(f"UPDATE asks SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ? AND user_id = ?",
                    (*values.values(), ask_id, user))

    def history(self, user: int, review_id: str, scope: str, words: list[str], limit: int, offset: int,
                with_total: bool) -> tuple[list[dict], int | None]:
        where, args = ["user_id = ?"], [user]
        if review_id:
            where.append("review_id = ?"); args.append(review_id)
        elif scope:
            where.append("scope = ?"); args.append(scope)
        if words:
            for w in words:
                where.append("(question LIKE ? OR answer LIKE ?)"); args += [f"%{w}%", f"%{w}%"]
        else:  # the latest question of each conversation
            where.append("id NOT IN (SELECT parent_id FROM asks WHERE user_id = ? AND parent_id != '')")
            args.append(user)
        sql_where = " WHERE " + " AND ".join(where)
        rows = self.db.rows("SELECT id, parent_id, question, status, created, rating, review_id, scope, "
                            "substr(answer, 1, 240) AS preview FROM asks" + sql_where +
                            " ORDER BY created DESC LIMIT ? OFFSET ?", (*args, limit, offset))
        total = self.db.value("SELECT count(*) FROM asks" + sql_where, args, 0) if with_total else None
        return rows, total

    def done_ids(self, user: int) -> list[str]:
        return [r["id"] for r in self.db.rows("SELECT id FROM asks WHERE user_id = ? AND status = 'done' "
                                              "ORDER BY created", (user,))]
