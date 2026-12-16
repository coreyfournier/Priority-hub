"""PR reviews: the reviews, their rules, the events seen on each PR, and its comment threads (hub/review.py).
JSON columns are handed out as Python values."""
from __future__ import annotations

import json
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase

REVIEW_JSON = {"pr": "null", "context": "null", "result": "null", "posted": "null", "models": "null", "me": "null",
               "context_text": "[]"}


class ReviewRepository(Protocol):
    # rules
    def rules(self, user: int) -> list[dict]: ...  # oldest first
    def rule_exists(self, user: int, rule_id: str) -> bool: ...
    def save_rule(self, user: int, rule: dict, reference: str | None, source: str) -> None: ...
    def delete_rule(self, user: int, rule_id: str) -> None: ...
    # reviews
    def add(self, user: int, review: dict) -> None: ...
    def get(self, user: int, review_id: str) -> dict | None: ...  # JSON columns decoded
    def exists(self, user: int, review_id: str) -> bool: ...
    def update(self, user: int, review_id: str, fields: dict) -> None: ...
    def delete(self, review_id: str) -> None: ...  # with its events and threads
    def recent(self, user: int, limit: int) -> list[dict]: ...  # newest first, with unread counts
    def urls(self, user: int) -> list[tuple[str, str]]: ...  # (id, PR url), oldest first
    def ids(self, user: int, watched_only: bool = False) -> list[str]: ...  # finished ones, oldest first
    # events
    def events(self, review_id: str) -> list[dict]: ...
    def add_events(self, review_id: str, events: list[dict], at: float) -> list[dict]: ...  # the ones that were new
    def mark_seen(self, review_id: str, event_id: str | None = None) -> None: ...
    def unread(self, user: int, limit: int) -> list[dict]: ...
    # threads
    def threads(self, review_id: str) -> list[dict]: ...  # latest activity first
    def save_threads(self, review_id: str, threads: list[dict]) -> None: ...
    def assess_thread(self, review_id: str, thread: str, verdict: dict, assessed_for: str, at: float) -> None: ...
    # read by Focus
    def watched_threads(self, user: int) -> list[dict]: ...  # comment threads on PRs being watched, with the PR
    def unanswered_comments(self, user: int) -> list[dict]: ...  # replies and comments with no reply of yours yet
    # the PR lists last fetched from GitHub and Azure DevOps (waiting on your review, your own), shown at once
    def kept_list(self, user: int, name: str) -> dict | None: ...
    def keep_list(self, user: int, name: str, data: dict) -> None: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS review_rules (
    id      TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    name    TEXT NOT NULL,
    text    TEXT NOT NULL,
    scope   TEXT NOT NULL DEFAULT 'all',   -- all, project:<name>, repo:<key>
    enabled INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pr_lists (
    user_id INTEGER NOT NULL,
    name    TEXT NOT NULL,                  -- requests, mine
    data    TEXT NOT NULL,                  -- the list as last fetched (JSON)
    at      REAL NOT NULL,
    PRIMARY KEY (user_id, name)
);
CREATE TABLE IF NOT EXISTS reviews (
    id        TEXT PRIMARY KEY,
    user_id   INTEGER NOT NULL,
    pr_url    TEXT NOT NULL,
    host      TEXT NOT NULL DEFAULT '',
    repo_key  TEXT NOT NULL DEFAULT '',
    title     TEXT NOT NULL DEFAULT '',
    status    TEXT NOT NULL,                -- running, done, failed; reviewed: marked reviewed outside the hub
    step      TEXT NOT NULL DEFAULT '',     -- running: the current step; reviewed: who and the verdict, if recorded
    error     TEXT NOT NULL DEFAULT '',
    focus     TEXT NOT NULL DEFAULT '',
    pr        TEXT NOT NULL DEFAULT '{}',   -- PR facts shown in the UI (no full diff)
    context   TEXT NOT NULL DEFAULT '[]',   -- sources used, with ids for the UI
    result    TEXT NOT NULL DEFAULT '{}',   -- summary, risk, findings
    posted    TEXT NOT NULL DEFAULT '[]',
    created   REAL NOT NULL,
    finished  REAL
);
-- what happened on the PR after the review: replies to the reviewer's comments, new comments, resolved threads,
-- merges; and the reviewer's own replies. Used for notifications and kept as training data.
CREATE TABLE IF NOT EXISTS review_events (
    review_id  TEXT NOT NULL,
    event_id   TEXT NOT NULL,          -- host-specific comment id, or state:<state>
    kind       TEXT NOT NULL,          -- reply, comment, thread_status, state, my_reply
    finding_id TEXT NOT NULL DEFAULT '',
    author     TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL DEFAULT '',
    url        TEXT NOT NULL DEFAULT '',
    data       TEXT NOT NULL DEFAULT '{}',
    created    REAL NOT NULL,
    seen       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (review_id, event_id)
);
-- every thread on a watched PR that you started or took part in (posted here or by hand on the host), with the
-- latest judgment: resolved, check (they say it's fixed: verify), reply (they need an answer), waiting (on them)
CREATE TABLE IF NOT EXISTS review_threads (
    review_id     TEXT NOT NULL,
    thread        TEXT NOT NULL,
    path          TEXT NOT NULL DEFAULT '',
    line          INTEGER,
    status        TEXT NOT NULL DEFAULT '',
    finding_id    TEXT NOT NULL DEFAULT '',
    comments      TEXT NOT NULL DEFAULT '[]',  -- [{author, mine, body, created, event_id}]
    last_activity TEXT NOT NULL DEFAULT '',     -- newest comment time or status, to know when to judge again
    verdict       TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    evidence      TEXT NOT NULL DEFAULT '',
    assessed_for  TEXT NOT NULL DEFAULT '',
    assessed_at   REAL,
    PRIMARY KEY (review_id, thread)
);
"""
# columns added to reviews after the first version (added on start-up when missing)
RULE_COLUMNS = {"reference": "TEXT NOT NULL DEFAULT ''",  # documents the rule cites (an imported skill's references)
                "source": "TEXT NOT NULL DEFAULT ''"}     # where it came from, e.g. skill:my-review.zip 2026-12-07
REVIEW_COLUMNS = {"watch": "INTEGER NOT NULL DEFAULT 0", "last_checked": "REAL", "pr_state": "TEXT NOT NULL DEFAULT ''",
                  "context_text": "TEXT NOT NULL DEFAULT '[]'", "models": "TEXT NOT NULL DEFAULT '{}'",
                  "me": "TEXT NOT NULL DEFAULT '{}'"}


class SqliteReviews:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        # review_events and review_threads belong to their review: they're only reached through one the user owns
        db.migrate_users(SCHEMA, ("review_rules", "reviews"),
                         extra_columns={"reviews": REVIEW_COLUMNS, "review_rules": RULE_COLUMNS})
        self.columns = {r["name"] for r in db.rows("PRAGMA table_info(reviews)")}

    # ---- rules

    def rules(self, user: int) -> list[dict]:
        return [r | {"enabled": bool(r["enabled"])}
                for r in self.db.rows("SELECT * FROM review_rules WHERE user_id = ? ORDER BY created", (user,))]

    def rule_exists(self, user: int, rule_id: str) -> bool:
        return self.db.value("SELECT 1 FROM review_rules WHERE id = ? AND user_id = ?", (rule_id, user)) is not None

    def save_rule(self, user: int, rule: dict, reference: str | None, source: str) -> None:
        with self.db.tx() as c:
            c.execute("INSERT INTO review_rules (id, user_id, name, text, scope, enabled, created) VALUES "
                      "(?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET name = excluded.name, text = excluded.text, "
                      "scope = excluded.scope, enabled = excluded.enabled",
                      (rule["id"], user, rule["name"], rule["text"], rule["scope"], int(rule["enabled"]), rule["created"]))
            if reference is not None:  # left out: the rule keeps the reference it has
                c.execute("UPDATE review_rules SET reference = ?, source = ? WHERE id = ? AND user_id = ?",
                          (reference, source, rule["id"], user))

    def delete_rule(self, user: int, rule_id: str) -> None:
        self.db.run("DELETE FROM review_rules WHERE id = ? AND user_id = ?", (rule_id, user))

    # ---- reviews

    def add(self, user: int, review: dict) -> None:
        cols = ["user_id", *review]
        self.db.run(f"INSERT INTO reviews ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    (user, *review.values()))

    def get(self, user: int, review_id: str) -> dict | None:
        r = self.db.row("SELECT * FROM reviews WHERE id = ? AND user_id = ?", (review_id, user))
        if r is None:
            return None
        r.pop("user_id", None)
        for k, empty in REVIEW_JSON.items():
            if k in r:
                r[k] = json.loads(r[k] or empty)
        r["watch"] = bool(r["watch"])
        return r

    def exists(self, user: int, review_id: str) -> bool:
        return self.db.value("SELECT 1 FROM reviews WHERE id = ? AND user_id = ?", (review_id, user)) is not None

    def update(self, user: int, review_id: str, fields: dict) -> None:
        bad = set(fields) - self.columns
        if bad:
            raise ValueError(f"not a review field: {sorted(bad)}")
        values = {k: json.dumps(v) if k in REVIEW_JSON else v for k, v in fields.items()}
        self.db.run(f"UPDATE reviews SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ? AND user_id = ?",
                    (*values.values(), review_id, user))

    def delete(self, review_id: str) -> None:
        with self.db.tx() as c:
            for table, col in (("review_events", "review_id"), ("review_threads", "review_id"), ("reviews", "id")):
                c.execute(f"DELETE FROM {table} WHERE {col} = ?", (review_id,))

    def recent(self, user: int, limit: int) -> list[dict]:
        return self.db.rows(
            "SELECT id, pr_url, host, repo_key, title, status, step, error, created, finished, watch, pr_state, "
            "(SELECT count(*) FROM review_events e WHERE e.review_id = reviews.id AND e.seen = 0) AS unread "
            "FROM reviews WHERE user_id = ? ORDER BY created DESC LIMIT ?", (user, limit))

    def urls(self, user: int) -> list[tuple[str, str]]:
        return [(r["id"], r["pr_url"]) for r in self.db.rows("SELECT id, pr_url FROM reviews WHERE user_id = ? "
                                                             "ORDER BY created", (user,))]

    def ids(self, user: int, watched_only: bool = False) -> list[str]:
        return [r["id"] for r in self.db.rows("SELECT id FROM reviews WHERE user_id = ? AND status = 'done'"
                                              + (" AND watch = 1" if watched_only else "") + " ORDER BY created",
                                              (user,))]

    # ---- events

    def events(self, review_id: str) -> list[dict]:
        return [r | {"data": json.loads(r["data"] or "{}"), "seen": bool(r["seen"])}
                for r in self.db.rows("SELECT * FROM review_events WHERE review_id = ? ORDER BY created", (review_id,))]

    def add_events(self, review_id: str, events: list[dict], at: float) -> list[dict]:
        added = []
        with self.db.tx() as c:
            for e in events:
                cur = c.execute(
                    "INSERT OR IGNORE INTO review_events (review_id, event_id, kind, finding_id, author, body, url, data, "
                    "created, seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (review_id, e["event_id"], e["kind"], e["finding_id"], e["author"], e["body"], e["url"],
                     json.dumps(e["data"]), at, 1 if e["kind"] == "my_reply" else 0))
                if cur.rowcount:
                    added.append(e)
        return added

    def mark_seen(self, review_id: str, event_id: str | None = None) -> None:
        if event_id is None:
            self.db.run("UPDATE review_events SET seen = 1 WHERE review_id = ?", (review_id,))
        else:
            self.db.run("UPDATE review_events SET seen = 1 WHERE review_id = ? AND event_id = ?", (review_id, event_id))

    def unread(self, user: int, limit: int) -> list[dict]:
        return self.db.rows(
            "SELECT e.review_id, e.kind, e.author, substr(e.body, 1, 200) AS body, e.created, r.title FROM "
            "review_events e JOIN reviews r ON r.id = e.review_id WHERE r.user_id = ? AND e.seen = 0 AND "
            "e.kind != 'my_reply' ORDER BY e.created DESC LIMIT ?", (user, limit))

    # ---- threads

    def threads(self, review_id: str) -> list[dict]:
        return [r | {"comments": json.loads(r["comments"] or "[]")} for r in self.db.rows(
            "SELECT * FROM review_threads WHERE review_id = ? ORDER BY last_activity DESC", (review_id,))]

    def save_threads(self, review_id: str, threads: list[dict]) -> None:
        with self.db.tx() as c:
            for t in threads:
                c.execute(
                    "INSERT INTO review_threads (review_id, thread, path, line, status, finding_id, comments, "
                    "last_activity) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (review_id, thread) DO UPDATE SET "
                    "path = excluded.path, line = excluded.line, status = excluded.status, "
                    "finding_id = excluded.finding_id, comments = excluded.comments, "
                    "last_activity = excluded.last_activity",
                    (review_id, t["thread"], t["path"], t["line"], t["status"], t["finding_id"],
                     json.dumps(t["comments"]), t["last_activity"]))

    def assess_thread(self, review_id: str, thread: str, verdict: dict, assessed_for: str, at: float) -> None:
        self.db.run("UPDATE review_threads SET verdict = ?, reason = ?, evidence = ?, assessed_for = ?, assessed_at = ? "
                    "WHERE review_id = ? AND thread = ?",
                    (verdict["verdict"], verdict["reason"], verdict["evidence"] or "", assessed_for, at, review_id,
                     thread))

    # ---- read by Focus

    def watched_threads(self, user: int) -> list[dict]:
        return self.db.rows(
            "SELECT t.review_id, t.thread, t.path, t.line, t.comments, t.verdict, t.reason, t.last_activity, "
            "r.title, r.pr_url FROM review_threads t JOIN reviews r ON r.id = t.review_id "
            "WHERE r.user_id = ? AND r.watch = 1", (user,))

    def unanswered_comments(self, user: int) -> list[dict]:
        return self.db.rows(
            "SELECT e.review_id, e.event_id, e.kind, e.author, e.body, e.url, e.created, e.data, r.title, r.pr_url "
            "FROM review_events e JOIN reviews r ON r.id = e.review_id WHERE r.user_id = ? AND e.kind IN ('reply', "
            "'comment') AND NOT EXISTS (SELECT 1 FROM review_events m WHERE m.review_id = e.review_id AND "
            "m.kind = 'my_reply' AND m.data LIKE '%' || e.event_id || '%')", (user,))

    # ---- PR lists kept between fetches

    def kept_list(self, user: int, name: str) -> dict | None:
        r = self.db.row("SELECT data FROM pr_lists WHERE user_id = ? AND name = ?", (user, name))
        return json.loads(r["data"]) if r else None

    def keep_list(self, user: int, name: str, data: dict) -> None:
        self.db.run("INSERT INTO pr_lists (user_id, name, data, at) VALUES (?, ?, ?, ?) ON CONFLICT (user_id, name) "
                    "DO UPDATE SET data = excluded.data, at = excluded.at",
                    (user, name, json.dumps(data, default=str), data.get("at") or 0))
