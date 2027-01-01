"""hub.db in SQLite: imported items, connectors and their status, collectors, settings and users (hub/store.py).
Only the hub writes it. The other areas of hub.db (Focus, reviews, Ask, ...) have their own repositories beside this
one, on the same SqliteDatabase."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Protocol

from ...persistence import sqlite_migrate as migrate
from ...users import OWNER, SYSTEM, scoped_id  # noqa: F401
from ..store import CONNECTOR_TYPES, HUB_DEFAULTS, INT_RANGES, SYSTEM_SETTINGS, item_id  # noqa: F401

log = logging.getLogger(__name__)


class HubRepository(Protocol):
    version: int  # bumped on every change that affects the published snapshot
    settings_version: int  # bumped whenever settings change: what's worked out from them can be kept until then
    def repo(self, name: str): ...  # the repository for another area of hub.db (hub/repos)
    def repo(self, name: str): ...
    def users(self) -> list[dict]: ...
    def user(self, user: int) -> dict | None: ...
    def rename_user(self, user: int, name: str) -> dict: ...
    def add_user(self, name: str, sign_in: str = "") -> dict: ...  # a new person (not an admin); they join organizations separately
    def set_sign_in(self, user: int, email: str) -> dict: ...  # the e-mail they sign in with ('' for none)
    def user_by_sign_in(self, email: str) -> dict | None: ...
    def settings(self, user: int = OWNER) -> dict: ...
    def update_settings(self, changes: dict, user: int = OWNER) -> dict: ...
    def set_link(self, transcript_id: str, section_id: str, action: str, user: int = OWNER) -> None: ...
    def link_overrides(self) -> list[tuple]: ...
    def set_sensitivity(self, doc_id: str, mark: str, user: int = OWNER) -> None: ...
    def sensitivity_marks(self) -> list[tuple]: ...
    def connectors(self, user: int = OWNER) -> list[dict]: ...
    def save_connector(self, name: str, body: dict, user: int = OWNER) -> dict: ...
    def delete_connector(self, name: str, purge: bool, user: int = OWNER) -> int: ...
    def purge(self, name: str, user: int = OWNER) -> int: ...
    def connectors_with_secrets(self, user: int = OWNER) -> list[dict]: ...
    def config_for(self, collector: str, user: int = OWNER) -> list[dict]: ...
    def seen_collector(self, name: str, version: str, platform: str, user: int = OWNER, prompts: str = "") -> None: ...
    def collectors(self, user: int = OWNER) -> list[dict]: ...
    def set_status(self, name: str, collector: str, ok: bool | None, message: str, items_sent: int, auth_prompt: dict | None, user: int = OWNER) -> None: ...
    def request_run(self, name: str, user: int = OWNER) -> None: ...
    def connector_type(self, name: str, user: int = OWNER) -> str | None: ...
    def upsert(self, connector: str, items: list[dict], user: int = OWNER, token_id: str = "") -> dict: ...
    def delete_items(self, connector: str, external_ids: list[str], user: int = OWNER) -> int: ...
    def recent_items(self, connector: str | None, limit: int, user: int = OWNER) -> list[dict]: ...
    def items_for_snapshot(self, connectors: set[str], user: int = OWNER): ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0,
    created  REAL NOT NULL,
    sign_in  TEXT NOT NULL DEFAULT ''   -- the e-mail they sign in with (the sign-in gate), lower case; '' for none
);
CREATE TABLE IF NOT EXISTS items (
    item_id     TEXT PRIMARY KEY,          -- unique across people (see users.scoped_id)
    user_id     INTEGER NOT NULL,
    connector   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    format      TEXT NOT NULL DEFAULT 'text',
    url         TEXT NOT NULL DEFAULT '',
    container   TEXT NOT NULL DEFAULT '',
    people      TEXT NOT NULL DEFAULT '[]',
    occurred    REAL NOT NULL,
    modified    REAL NOT NULL,
    metadata    TEXT NOT NULL DEFAULT '{}',
    hash        TEXT NOT NULL,
    received    REAL NOT NULL,
    token_id    TEXT NOT NULL DEFAULT ''   -- the access token that last sent it (hub/tokens.py); '' for .env's
);
CREATE INDEX IF NOT EXISTS items_connector ON items (user_id, connector, occurred);
CREATE TABLE IF NOT EXISTS connectors (
    user_id          INTEGER NOT NULL,
    name             TEXT NOT NULL,
    type             TEXT NOT NULL,
    runs_on          TEXT NOT NULL,     -- the collector that runs it, e.g. "nas" or "work-pc"
    enabled          INTEGER NOT NULL DEFAULT 1,
    interval_minutes INTEGER NOT NULL DEFAULT 15,
    settings         TEXT NOT NULL DEFAULT '{}',
    secrets          TEXT NOT NULL DEFAULT '{}',
    created          REAL NOT NULL,
    PRIMARY KEY (user_id, name)
);
CREATE TABLE IF NOT EXISTS connector_status (
    user_id     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    collector   TEXT NOT NULL DEFAULT '',
    last_run    REAL,
    ok          INTEGER,
    message     TEXT NOT NULL DEFAULT '',
    items_sent  INTEGER NOT NULL DEFAULT 0,
    auth_prompt TEXT NOT NULL DEFAULT '',
    updated     REAL,
    PRIMARY KEY (user_id, name)
);
-- "Run now" on the Admin page: the collector runs the connector at its next check-in, then reports and clears it
CREATE TABLE IF NOT EXISTS run_requests (
    user_id   INTEGER NOT NULL,
    name      TEXT NOT NULL,
    requested REAL NOT NULL,
    PRIMARY KEY (user_id, name)
);
CREATE TABLE IF NOT EXISTS collectors (
    user_id   INTEGER NOT NULL,
    name      TEXT NOT NULL,
    last_seen REAL NOT NULL,
    version   TEXT NOT NULL DEFAULT '',
    platform  TEXT NOT NULL DEFAULT '',
    prompts   TEXT NOT NULL DEFAULT '',     -- the agents set up with it and their prompts' fingerprints
    PRIMARY KEY (user_id, name)
);
-- the user's decisions about which note section a transcript belongs to
CREATE TABLE IF NOT EXISTS link_overrides (
    user_id       INTEGER NOT NULL,
    transcript_id TEXT NOT NULL,
    section_id    TEXT NOT NULL,
    action        TEXT NOT NULL,      -- confirm or reject
    created       REAL NOT NULL,
    PRIMARY KEY (user_id, transcript_id, section_id)
);
-- the user's say on whether a document is sensitive (blurred in the web UI), over the model's
CREATE TABLE IF NOT EXISTS sensitivity_marks (
    user_id INTEGER NOT NULL,
    doc_id  TEXT NOT NULL,          -- a search document: a note, or an ingested item's id
    mark    TEXT NOT NULL,          -- sensitive or clear
    created REAL NOT NULL,
    PRIMARY KEY (user_id, doc_id)
);
-- user 0 holds the settings shared by everyone (SYSTEM_SETTINGS)
CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
"""


def clean_sign_in(email) -> str:
    """A sign-in e-mail as stored: trimmed and lower case; '' for none."""
    if email is None or email == "":
        return ""
    if not isinstance(email, str) or len(email.strip()) > 200 or not re.fullmatch(r"[^@\s]+@[^@\s]+", email.strip()):
        raise ValueError("a sign-in e-mail looks like name@example.com")
    return email.strip().lower()


USER_TABLES = ("items", "connectors", "connector_status", "run_requests", "collectors", "link_overrides", "settings")


class SqliteHub:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        converted = migrate.add_users(self.conn, SCHEMA, USER_TABLES)
        migrate.add_columns(self.conn, {"items": {"token_id": "TEXT NOT NULL DEFAULT ''"},
                                        "users": {"sign_in": "TEXT NOT NULL DEFAULT ''"},
                                        "collectors": {"prompts": "TEXT NOT NULL DEFAULT ''"}})
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_sign_in ON users (sign_in) WHERE sign_in != ''")
        if "settings" in converted:  # shared settings move to user 0
            keys = sorted(SYSTEM_SETTINGS)
            self.conn.execute(f"UPDATE settings SET user_id = ? WHERE key IN ({','.join('?' * len(keys))})",
                              (SYSTEM, *keys))
        self.conn.execute("INSERT OR IGNORE INTO users (id, name, is_admin, created) VALUES (?, '', 1, ?)",
                          (OWNER, time.time()))
        self.conn.commit()
        self.lock = threading.RLock()
        self.version = 0  # bumped on every change that affects the published snapshot
        self.settings_version = 0  # bumped whenever settings change
        from ...persistence.sqlite import SqliteDatabase
        self.sql = SqliteDatabase(self.conn, self.lock)  # shared by the repositories of hub.db
        self._repos: dict = {}
        from ..vault import Secrets, Vault
        self.vault = Vault.from_file()
        self.secrets = Secrets(self.vault, self.repo("vault"))  # connector tokens, broker passwords: encrypted
        self._secrets_into_vault()

    def _secrets_into_vault(self) -> None:
        """Connector secrets stored before the vault (plain JSON in connectors.secrets) move into it, and values under
        an older key are re-encrypted with the current one. Locked: left as they are, still usable."""
        if not self.vault.unlocked:
            log.warning("%s", self.vault.locked_message())
            return
        with self.lock:
            rows = self.conn.execute("SELECT user_id, name, secrets FROM connectors WHERE secrets NOT IN ('', '{}')").fetchall()
        for r in rows:
            for key, value in json.loads(r["secrets"]).items():
                if value:
                    self.secrets.put(r["user_id"], f"connector/{r['name']}/{key}", value)
            with self.lock:
                self.conn.execute("UPDATE connectors SET secrets = '{}' WHERE user_id = ? AND name = ?",
                                  (r["user_id"], r["name"]))
                self.conn.commit()
        if rows:
            log.info("moved the secrets of %d connector(s) into the vault", len(rows))
        n = self.secrets.reencrypt()
        if n:
            log.info("re-encrypted %d secret(s) with the current vault key", n)

    def repo(self, name: str):
        """The repository for one area of hub.db (hub/repos): made once, then shared."""
        with self.lock:
            if name not in self._repos:
                from .. import repos
                self._repos[name] = repos.make(name, self.sql)
            return self._repos[name]

    def _changed(self):
        self.version += 1

    # ------------------------------------------------------------ settings

    # ------------------------------------------------------------ users

    def users(self) -> list[dict]:
        with self.lock:
            return [{"id": r["id"], "name": r["name"], "admin": bool(r["is_admin"]), "sign_in": r["sign_in"]}
                    for r in self.conn.execute("SELECT * FROM users ORDER BY id")]

    def user(self, user: int) -> dict | None:
        return next((u for u in self.users() if u["id"] == user), None)

    def add_user(self, name: str, sign_in: str = "") -> dict:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise ValueError("a person's name must be 1-80 characters")
        email = clean_sign_in(sign_in)
        with self.lock:
            if email and self.user_by_sign_in(email):
                raise ValueError("someone already signs in with that e-mail")
            user = self.conn.execute("INSERT INTO users (name, is_admin, created, sign_in) VALUES (?, 0, ?, ?)",
                                     (name.strip(), time.time(), email)).lastrowid
            self.conn.commit()
        return self.user(user)

    def set_sign_in(self, user: int, email: str) -> dict:
        email = clean_sign_in(email)
        with self.lock:
            other = self.user_by_sign_in(email) if email else None
            if other and other["id"] != user:
                raise ValueError("someone else already signs in with that e-mail")
            if not self.conn.execute("UPDATE users SET sign_in = ? WHERE id = ?", (email, user)).rowcount:
                raise KeyError(user)
            self.conn.commit()
        return self.user(user)

    def user_by_sign_in(self, email: str) -> dict | None:
        email = (email or "").strip().lower()
        if not email:
            return None
        with self.lock:
            r = self.conn.execute("SELECT id FROM users WHERE sign_in = ?", (email,)).fetchone()
        return self.user(r["id"]) if r else None

    def rename_user(self, user: int, name: str) -> dict:
        if not isinstance(name, str) or len(name.strip()) > 80:
            raise ValueError("name must be at most 80 characters")
        with self.lock:
            if not self.conn.execute("UPDATE users SET name = ? WHERE id = ?", (name.strip(), user)).rowcount:
                raise KeyError(user)
            self.conn.commit()
        return self.user(user)

    # ------------------------------------------------------------ settings

    def settings(self, user: int = OWNER) -> dict:
        """The person's settings, with the shared ones (SYSTEM_SETTINGS) filled in."""
        with self.lock:
            rows = self.conn.execute("SELECT user_id, key, value FROM settings WHERE user_id IN (?, ?)",
                                     (SYSTEM, user)).fetchall()
        merged = copy.deepcopy(HUB_DEFAULTS)
        for owner, key, value in rows:
            if key in HUB_DEFAULTS and (owner == SYSTEM) == (key in SYSTEM_SETTINGS):
                merged[key] = json.loads(value)
        return merged

    def update_settings(self, changes: dict, user: int = OWNER) -> dict:
        admin = bool((self.user(user) or {}).get("admin"))
        for key, value in changes.items():
            if key not in HUB_DEFAULTS:
                raise ValueError(f"unknown setting {key}")
            if key in SYSTEM_SETTINGS and not admin:
                raise ValueError(f"{key} is shared by everyone; only an admin can change it")
            if key in ("index_note_station", "mcp_write_notes", "mcp_focus_actions") and not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            if key.startswith("mqtt_"):
                from ..mqtt import check_one
                changes[key] = check_one(key, value)
            if key == "mcp_writes_per_hour" and (
                    not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 1000):
                raise ValueError("Claude's changes an hour must be a whole number from 0 to 1000")
            if key in INT_RANGES and (not isinstance(value, int) or isinstance(value, bool)
                                      or not INT_RANGES[key][0] <= value <= INT_RANGES[key][1]):
                raise ValueError(f"{key} must be a whole number from {INT_RANGES[key][0]} to {INT_RANGES[key][1]}")
            if key == "ask_max_steps" and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 20):
                raise ValueError("ask_max_steps must be 1-20")
            if key in ("review_endpoint", "review_model", "planner_model", "ask_model") and (
                    not isinstance(value, str) or not re.fullmatch(r"[\w.\-:/]{1,100}", value)):
                raise ValueError(f"{key} must be a model or endpoint name")
            if key in ("coding_endpoint", "coding_model") and (
                    not isinstance(value, str) or not re.fullmatch(r"[\w.\-:/]{0,100}", value)):
                raise ValueError(f"{key} must be a model or endpoint name, or empty")
            if key in ("priority_days", "priority_request_days") and (
                    not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 365):
                raise ValueError(f"{key} must be 1-365")
            if key == "agent_hub_url" and (not isinstance(value, str) or (value and not re.fullmatch(
                    r"https?://[A-Za-z0-9.\-]+(:\d{1,5})?/?", value))):
                raise ValueError("agent_hub_url must be an address such as http://nas.local:8767")
            if key == "focus_notify" and (not isinstance(value, list) or not set(value) <= {"P1", "P2", "P3", "P4"}):
                raise ValueError("focus_notify must be a list of P1, P2, P3, P4")
            if key in ("report_day_pct", "report_week_pct") and (
                    not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < value <= 1000):
                raise ValueError(f"{key} must be a percentage above 0")
            if key == "teams_channels" and (not isinstance(value, list) or len(value) > 20 or not all(
                    isinstance(v, str) and re.fullmatch(r"[^\"\n\r{}]{1,80}", v.strip()) for v in value)):
                raise ValueError("teams_channels must be a list of channel names (no quotes or braces)")
            if key in ("vip_people", "urgent_words", "my_names", "report_watch") and (
                    not isinstance(value, list) or not all(isinstance(v, str) and len(v) <= 80 for v in value)):
                raise ValueError(f"{key} must be a list of short texts")
            if key in ("priority_ai", "priority_summary", "ask_web_search", "focus_notify_details",
                       "signin_create_people", "ask_run_code", "ask_mcp") and not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            if key == "web_search_provider" and value not in ("google", "searxng", "tavily"):
                raise ValueError("web_search_provider must be google, searxng or tavily")
            if key == "tool_policy":
                from ..policy import check_policy
                changes[key] = check_policy(value)
            if key == "review_sources":
                if not isinstance(value, dict) or not set(value) <= set(HUB_DEFAULTS["review_sources"]) or \
                        not all(isinstance(v, bool) for v in value.values()):
                    raise ValueError("review_sources must map notes, messages, work and code to true or false")
                changes[key] = {**self.settings(user)["review_sources"], **value}
            if key == "display":
                ok = {"time": ("12h", "12h_pad", "24h"), "date": ("short", "medium", "us", "eu", "iso"), "slash": ("on", "off")}
                if not isinstance(value, dict) or not all(k in ok and v in ok[k] for k, v in value.items()):
                    raise ValueError("display.time must be 12h, 12h_pad or 24h; display.date short, medium, us, eu or iso; "
                                     "display.slash on or off")
                changes[key] = {**self.settings(user)["display"], **value}
            if key == "metrics":
                from ..metrics import validate
                changes[key] = validate(value, self.settings(user).get("metrics") or {})
            if key == "chat_gap_minutes" and (
                    not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 1440):
                raise ValueError("chat_gap_minutes must be 1-1440")
            if key == "watch_minutes" and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 1440):
                raise ValueError("watch_minutes must be 1-1440")
            if key == "notify_webhook" and (not isinstance(value, str) or (value and not value.startswith("https://"))):
                raise ValueError("notify_webhook must be an https:// URL, or empty")
            if key == "index_connectors" and (not isinstance(value, dict)
                                              or not all(isinstance(v, bool) for v in value.values())):
                raise ValueError("index_connectors must map connector names to true or false")
        with self.lock:
            for key, value in changes.items():
                if key == "index_connectors":
                    value = {**self.settings(user)["index_connectors"], **value}
                self.conn.execute("INSERT INTO settings VALUES (?, ?, ?) ON CONFLICT (user_id, key) DO UPDATE SET "
                                  "value = excluded.value",
                                  (SYSTEM if key in SYSTEM_SETTINGS else user, key, json.dumps(value)))
            self.conn.commit()
            self.settings_version += 1
            self._changed()
        return self.settings(user)

    # ------------------------------------------------------------ transcript links

    def set_link(self, transcript_id: str, section_id: str, action: str, user: int = OWNER) -> None:
        if not transcript_id or not section_id or len(transcript_id) > 300 or len(section_id) > 300:
            raise ValueError("transcript_id and section_id are required")
        if action not in ("confirm", "reject", "clear"):
            raise ValueError("action must be confirm, reject or clear")
        with self.lock:
            if action == "clear":
                self.conn.execute("DELETE FROM link_overrides WHERE user_id = ? AND transcript_id = ? AND "
                                  "section_id = ?", (user, transcript_id, section_id))
            else:
                if action == "confirm":
                    # one confirmed section per transcript: confirming another moves it
                    self.conn.execute("DELETE FROM link_overrides WHERE user_id = ? AND transcript_id = ? AND "
                                      "action = 'confirm'", (user, transcript_id))
                self.conn.execute("INSERT OR REPLACE INTO link_overrides VALUES (?, ?, ?, ?, ?)",
                                  (user, transcript_id, section_id, action, time.time()))
            self.conn.commit()
            self._changed()

    def link_overrides(self) -> list[tuple]:
        """Everyone's (user_id, transcript_id, section_id, action), for the published snapshot."""
        with self.lock:
            return self.conn.execute("SELECT user_id, transcript_id, section_id, action FROM link_overrides").fetchall()

    # ------------------------------------------------------------ sensitivity marks

    def set_sensitivity(self, doc_id: str, mark: str, user: int = OWNER) -> None:
        """Mark a document sensitive or not (clear); "auto" leaves it to the model again."""
        if not doc_id or len(doc_id) > 300:
            raise ValueError("doc_id is required")
        if mark not in ("sensitive", "clear", "auto"):
            raise ValueError("mark must be sensitive, clear or auto")
        with self.lock:
            if mark == "auto":
                self.conn.execute("DELETE FROM sensitivity_marks WHERE user_id = ? AND doc_id = ?", (user, doc_id))
            else:
                self.conn.execute("INSERT OR REPLACE INTO sensitivity_marks VALUES (?, ?, ?, ?)",
                                  (user, doc_id, mark, time.time()))
            self.conn.commit()
            self._changed()

    def sensitivity_marks(self) -> list[tuple]:
        """Everyone's (user_id, doc_id, mark), for the published snapshot."""
        with self.lock:
            return self.conn.execute("SELECT user_id, doc_id, mark FROM sensitivity_marks").fetchall()

    # ------------------------------------------------------------ connectors

    def connectors(self, user: int = OWNER) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT c.*, s.collector, s.last_run, s.ok, s.message, s.items_sent, s.auth_prompt, "
                "(SELECT count(*) FROM items i WHERE i.user_id = c.user_id AND i.connector = c.name) AS items, "
                "(SELECT max(received) FROM items i WHERE i.user_id = c.user_id AND i.connector = c.name) "
                "AS last_received, "
                "(SELECT requested FROM run_requests q WHERE q.user_id = c.user_id AND q.name = c.name) AS run_requested "
                "FROM connectors c LEFT JOIN connector_status s USING (user_id, name) WHERE c.user_id = ? ORDER BY c.name",
                (user,)).fetchall()
        return [self._connector(r) for r in rows]

    def _connector(self, r, with_secrets: bool = False) -> dict:
        legacy = json.loads(r["secrets"])  # from before the vault; empty once moved in
        prefix = f"connector/{r['name']}/"
        stored = self.secrets.names(r["user_id"], prefix)
        keys = CONNECTOR_TYPES[r["type"]]["secrets"]
        out = {"name": r["name"], "type": r["type"], "runs_on": r["runs_on"], "enabled": bool(r["enabled"]),
               "interval_minutes": r["interval_minutes"],
               "settings": {**CONNECTOR_TYPES[r["type"]]["settings"], **json.loads(r["settings"])},
               "secrets_set": {k: prefix + k in stored or bool(legacy.get(k)) for k in keys}}
        if with_secrets:
            secrets = {k: v for k, v in legacy.items() if v}
            for k in keys:
                if prefix + k in stored:
                    value = self.secrets.get_or_none(r["user_id"], prefix + k)
                    if value is not None:
                        secrets[k] = value
            out["secrets"] = secrets
        for k in ("collector", "last_run", "ok", "message", "items_sent", "items", "last_received", "run_requested"):
            if k in r.keys():
                out[k] = r[k]
        if "auth_prompt" in r.keys():
            out["auth_prompt"] = json.loads(r["auth_prompt"]) if r["auth_prompt"] else None
        return out

    def save_connector(self, name: str, body: dict, user: int = OWNER) -> dict:
        if not re.fullmatch(r"[a-z0-9][a-z0-9\-]{0,39}", name):
            raise ValueError("name must be 1-40 lowercase letters, digits or '-'")
        with self.lock:
            row = self.conn.execute("SELECT * FROM connectors WHERE user_id = ? AND name = ?", (user, name)).fetchone()
        ctype = body.get("type", row["type"] if row else None)
        if ctype not in CONNECTOR_TYPES:
            raise ValueError(f"type must be one of {', '.join(CONNECTOR_TYPES)}")
        if row and ctype != row["type"]:
            raise ValueError("a connector's type cannot change; create a new connector instead")
        spec = CONNECTOR_TYPES[ctype]
        settings = {**spec["settings"], **(json.loads(row["settings"]) if row else {})}
        for key, value in (body.get("settings") or {}).items():
            if key not in spec["settings"]:
                raise ValueError(f"unknown setting {key} for {ctype}")
            if type(value) is not type(spec["settings"][key]) and not (
                    isinstance(spec["settings"][key], int) and isinstance(value, int) and not isinstance(value, bool)):
                raise ValueError(f"{key} must be {type(spec['settings'][key]).__name__}")
            settings[key] = value
        secrets = json.loads(row["secrets"]) if row else {}  # only before the vault is unlocked
        new = {}
        for key, value in (body.get("secrets") or {}).items():
            if key not in spec["secrets"]:
                raise ValueError(f"unknown secret {key} for {ctype}")
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            if value.strip():
                new[key] = value.strip()
        if new and not self.vault.unlocked:
            raise ValueError(self.vault.locked_message())
        runs_on = body.get("runs_on", row["runs_on"] if row else "nas")
        enabled = body.get("enabled", bool(row["enabled"]) if row else True)
        if spec.get("push"):
            runs_on, enabled = "push", True   # no collector runs it, and it always accepts items
        if not isinstance(runs_on, str) or not re.fullmatch(r"[a-z0-9][a-z0-9\-]{0,39}", runs_on):
            raise ValueError("runs_on must be a collector name such as nas or work-pc")
        interval = body.get("interval_minutes", row["interval_minutes"] if row else 15)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        if not isinstance(interval, int) or isinstance(interval, bool) or not 1 <= interval <= 1440:
            raise ValueError("interval_minutes must be 1-1440")
        with self.lock:
            self.conn.execute(
                "INSERT INTO connectors (user_id, name, type, runs_on, enabled, interval_minutes, settings, secrets, "
                "created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, name) DO UPDATE SET "
                "runs_on = excluded.runs_on, enabled = excluded.enabled, interval_minutes = excluded.interval_minutes, "
                "settings = excluded.settings, secrets = excluded.secrets",
                (user, name, ctype, runs_on, int(enabled), interval, json.dumps(settings), json.dumps(secrets),
                 time.time()))
            self.conn.commit()
        for key, value in new.items():
            self.secrets.put(user, f"connector/{name}/{key}", value)
        return next(c for c in self.connectors(user) if c["name"] == name)

    def delete_connector(self, name: str, purge: bool, user: int = OWNER) -> int:
        with self.lock:
            n = self.purge(name, user) if purge else 0
            self.conn.execute("DELETE FROM connectors WHERE user_id = ? AND name = ?", (user, name))
            self.conn.execute("DELETE FROM connector_status WHERE user_id = ? AND name = ?", (user, name))
            self.conn.commit()
        self.secrets.delete_prefix(user, f"connector/{name}/")
        return n

    def purge(self, name: str, user: int = OWNER) -> int:
        with self.lock:
            n = self.conn.execute("DELETE FROM items WHERE user_id = ? AND connector = ?", (user, name)).rowcount
            self.conn.commit()
            self._changed()
        return n

    def connectors_with_secrets(self, user: int = OWNER) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM connectors WHERE user_id = ? AND enabled = 1 ORDER BY name",
                                     (user,)).fetchall()
        return [self._connector(r, with_secrets=True) for r in rows]

    def config_for(self, collector: str, user: int = OWNER) -> list[dict]:
        """Connectors a collector runs, with their secrets (the collector needs them to sign in)."""
        with self.lock:
            rows = self.conn.execute("SELECT * FROM connectors WHERE user_id = ? AND runs_on = ? AND enabled = 1",
                                     (user, collector)).fetchall()
            requested = {r[0] for r in self.conn.execute("SELECT name FROM run_requests WHERE user_id = ?", (user,))}
        out = []
        for r in rows:
            if CONNECTOR_TYPES[r["type"]].get("push"):
                continue
            c = self._connector(r, with_secrets=True)
            out.append({k: c[k] for k in ("name", "type", "interval_minutes", "settings", "secrets")})
            out[-1]["run_now"] = r["name"] in requested
        return out

    def seen_collector(self, name: str, version: str, platform: str, user: int = OWNER, prompts: str = "") -> None:
        with self.lock:
            self.conn.execute("INSERT INTO collectors (user_id, name, last_seen, version, platform, prompts) "
                              "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, name) DO UPDATE SET "
                              "last_seen = excluded.last_seen, version = excluded.version, platform = excluded.platform, "
                              "prompts = excluded.prompts", (user, name, time.time(), version[:40], platform[:80], prompts[:500]))
            self.conn.commit()

    def collectors(self, user: int = OWNER) -> list[dict]:
        with self.lock:
            return [{k: r[k] for k in r.keys() if k != "user_id"}
                    for r in self.conn.execute("SELECT * FROM collectors WHERE user_id = ? ORDER BY name", (user,))]

    def set_status(self, name: str, collector: str, ok: bool | None, message: str, items_sent: int,
                   auth_prompt: dict | None, user: int = OWNER) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO connector_status VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, name) DO UPDATE "
                "SET collector = excluded.collector, last_run = excluded.last_run, ok = excluded.ok, "
                "message = excluded.message, items_sent = connector_status.items_sent + excluded.items_sent, "
                "auth_prompt = excluded.auth_prompt, updated = excluded.updated",
                (user, name, collector, time.time(), None if ok is None else int(ok), message[:1000], items_sent,
                 json.dumps(auth_prompt) if auth_prompt else "", time.time()))
            self.conn.execute("DELETE FROM run_requests WHERE user_id = ? AND name = ?", (user, name))  # it ran
            self.conn.commit()

    def request_run(self, name: str, user: int = OWNER) -> None:
        """"Run now": the connector's collector runs it at its next check-in."""
        with self.lock:
            row = self.conn.execute("SELECT type, enabled FROM connectors WHERE user_id = ? AND name = ?",
                                    (user, name)).fetchone()
            if not row:
                raise KeyError(name)
            if CONNECTOR_TYPES[row["type"]].get("push"):
                raise ValueError("a push connector has nothing to run: its agent or script sends items itself")
            if not row["enabled"]:
                raise ValueError("this connector is off; turn it on first")
            self.conn.execute("INSERT INTO run_requests VALUES (?, ?, ?) ON CONFLICT (user_id, name) DO UPDATE SET "
                              "requested = excluded.requested", (user, name, time.time()))
            self.conn.commit()

    def connector_type(self, name: str, user: int = OWNER) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT type FROM connectors WHERE user_id = ? AND name = ?", (user, name)).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------ items

    def upsert(self, connector: str, items: list[dict], user: int = OWNER, token_id: str = "") -> dict:
        added = updated = unchanged = 0
        now = time.time()
        with self.lock:
            for it in items:
                iid = item_id(connector, it["external_id"], user)
                row = self.conn.execute("SELECT hash FROM items WHERE item_id = ?", (iid,)).fetchone()
                if row and row[0] == it["hash"]:
                    unchanged += 1
                    continue
                self.conn.execute(
                    "INSERT INTO items (item_id, user_id, connector, kind, external_id, title, body, format, url, "
                    "container, people, occurred, modified, metadata, hash, received, token_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (item_id) DO "
                    "UPDATE SET kind = excluded.kind, title = excluded.title, body = excluded.body, "
                    "format = excluded.format, url = excluded.url, container = excluded.container, "
                    "people = excluded.people, occurred = excluded.occurred, modified = excluded.modified, "
                    "metadata = excluded.metadata, hash = excluded.hash, received = excluded.received, "
                    "token_id = excluded.token_id",
                    (iid, user, connector, it["kind"], it["external_id"], it["title"], it["body"], it["format"], it["url"],
                     it["container"], json.dumps(it["people"]), it["occurred"], it["modified"],
                     json.dumps(it["metadata"]), it["hash"], now, token_id))
                if row:
                    updated += 1
                else:
                    added += 1
            self.conn.commit()
            if added or updated:
                self._changed()
        return {"added": added, "updated": updated, "unchanged": unchanged}

    def delete_items(self, connector: str, external_ids: list[str], user: int = OWNER) -> int:
        with self.lock:
            n = sum(self.conn.execute("DELETE FROM items WHERE user_id = ? AND item_id = ?",
                                      (user, item_id(connector, e, user))).rowcount for e in external_ids)
            self.conn.commit()
            if n:
                self._changed()
        return n

    def recent_items(self, connector: str | None, limit: int, user: int = OWNER) -> list[dict]:
        q = ("SELECT item_id, connector, kind, title, url, container, people, occurred, length(body) AS chars "
             "FROM items WHERE user_id = ?")
        args = [user]
        if connector:
            q += " AND connector = ?"
            args.append(connector)
        q += " ORDER BY occurred DESC LIMIT ?"
        with self.lock:
            rows = self.conn.execute(q, (*args, limit)).fetchall()
        return [{**dict(r), "people": json.loads(r["people"])} for r in rows]

    def items_for_snapshot(self, connectors: set[str], user: int = OWNER):
        if not connectors:
            return []
        with self.lock:
            q = f"SELECT * FROM items WHERE user_id = ? AND connector IN ({','.join('?' * len(connectors))})"
            return self.conn.execute(q, [user, *connectors]).fetchall()
