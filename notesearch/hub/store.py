"""hub.db: ingested items, connector settings and status, and hub settings. Only the hub writes it."""
import copy
import hashlib
import re
import json
import sqlite3
import threading
import time
from pathlib import Path

from .. import migrate
from ..users import OWNER, SYSTEM, scoped_id

# Kinds of ingested items; the indexer uses them as the section kind, so search can filter on them
KINDS = ("email", "chat", "meeting", "transcript", "page", "work_item", "pull_request", "document")
FORMATS = ("text", "html", "markdown", "vtt")
MAX_BODY_CHARS = 400_000

# Connector types, the settings each takes, and which settings are secrets (never returned by the API)
CONNECTOR_TYPES = {
    "graph": {
        "label": "Microsoft 365 (Outlook mail and calendar, Teams chats and meeting transcripts) through Graph",
        "settings": {"tenant": "organizations", "client_id": "", "mail": True, "mail_folders": ["inbox", "sentitems"],
                     "calendar": True, "chats": True, "transcripts": False, "days_back": 30},
        "secrets": [],
    },
    "outlook_com": {
        "label": "Outlook desktop on Windows (classic Outlook), mail and calendar; no app registration needed",
        "settings": {"mail_folders": ["Inbox", "Sent Items"], "calendar": True, "days_back": 30},
        "secrets": [],
    },
    "zoom": {
        "label": "Zoom cloud recording transcripts and AI Companion meeting summaries",
        "settings": {"auth": "user", "client_id": "", "account_id": "", "redirect_port": 8768, "summaries": True,
                     "days_back": 30},
        "secrets": ["client_secret"],
    },
    "transcript_folder": {
        "label": "A folder of transcript files (.vtt, .txt, .md, .docx), e.g. downloaded Zoom or Teams transcripts",
        "settings": {"path": "", "patterns": ["*.vtt", "*.txt", "*.md", "*.docx"], "recursive": True,
                     "kind": "transcript"},
        "secrets": [],
    },
    "confluence": {
        "label": "Confluence Cloud pages (CQL search) with your email and API token",
        "settings": {"base_url": "", "email": "", "cql": "contributor = currentUser() OR watcher = currentUser()",
                     "days_back": 365},
        "secrets": ["api_token"],
    },
    "azure_devops": {
        "label": "Azure DevOps work items and pull requests with a personal access token",
        "settings": {"org_url": "", "projects": [], "work_items": True, "pull_requests": True, "days_back": 90,
                     "discover_repos": True, "index_code": True, "max_file_kb": 512, "max_archive_mb": 500},
        "secrets": ["pat"],
    },
    "github": {
        "label": "GitHub pull requests and issues you're involved in, with their latest comments",
        "settings": {"api_url": "https://api.github.com", "orgs": [], "pull_requests": True, "issues": True,
                     "max_comments": 20, "extra_query": "", "days_back": 90, "discover_repos": True,
                     "index_code": True, "max_file_kb": 512, "max_archive_mb": 500},
        "secrets": ["token"],
    },
    # Nothing runs on a collector: an agent or script sends items to /ingest/v1/items under this connector's name
    "push": {
        "label": "Pushed by an agent or script (for example Claude with its Zoom connector); nothing to set up here",
        "settings": {},
        "secrets": [],
        "push": True,
    },
}

HUB_DEFAULTS = {
    "index_notes": False,      # the new note store is not searched until this is turned on
    "mcp_write_notes": False,  # Claude may create notes and add to them through the MCP tools (never delete)
    "index_connectors": {},    # connector name -> bool (default True: ingested items are searched)
    # PR reviews: which AI endpoint and models (the enricher's spend limits apply)
    "review_endpoint": "cloud",
    "review_model": "gemini-3.5-flash",
    "planner_model": "gemini-3.5-flash-lite",
    "watch_minutes": 5,
    # what a PR review searches for context, by default (each review can change it)
    "review_sources": {"notes": True, "messages": True, "work": True, "code": True},
    # how the web UI shows times and dates (all devices)
    "display": {"time": "12h", "date": "short"},
    "chat_gap_minutes": 30,
    "metrics": {},             # Settings › Time: work hours, week start, which meetings count, the estimates (hub/metrics.py)    # Today: a chat goes quiet this long, and what follows is a new conversation (entry)        # how often posted reviews are checked for replies
    "notify_webhook": "",      # optional: POSTs new review activity (Teams workflow / Slack: {"text"}; ntfy: plain)
    # Focus (priorities)
    "priority_days": 30,           # open to-dos from notes dated within this many days
    "priority_request_days": 7,    # emails and chats that look like requests, from this many days
    "vip_people": [],              # people whose involvement raises priority
    "urgent_words": [],            # extra words that mark something urgent
    "priority_ai": False,          # ask the planner model to rate urgency and importance (cached, metered)
    "priority_summary": True,
    "focus_notify": ["P1", "P2"],  # announce new Focus items in these bands (through notify_webhook)      # summarize a chat or email when you open it in Focus (planner model, cached, metered)
    # automated reports in Teams chats: text their first line contains; each is read once (planner model, metered)
    "report_watch": ["Anomaly Report"],
    "report_day_pct": 10,          # a number changing this much vs the prior day's report is called to your attention
    "report_week_pct": 20,         # ... or this much vs the report a week earlier
    "ask_model": "gemini-3.5-flash",   # the Ask agent's model (on review_endpoint; metered)
    "ask_max_steps": 8,                # tool calls per question before it must answer
    "ask_web_search": False,           # let Ask search the public web (Gemini's Google Search; metered per search)
    "agent_hub_url": "",           # the hub's address as the push agents' computer reaches it (filled into their prompts)
    "teams_channels": [],          # Teams channels the Teams agent copies (alert channels: only alerts count in Focus)
    "my_names": [],                # names meetings use for you (next steps owned by these are yours); empty: OWNER_NAMES
}
# settings shared by everyone (stored under user 0): which models and endpoints run, and how the hub is reached.
# Only an admin changes them. Every other setting is each person's own.
SYSTEM_SETTINGS = {"review_endpoint", "review_model", "planner_model", "ask_model", "ask_max_steps", "watch_minutes",
                   "agent_hub_url"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0,
    created  REAL NOT NULL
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


USER_TABLES = ("items", "connectors", "connector_status", "run_requests", "collectors", "link_overrides", "settings")


def item_id(connector: str, external_id: str, user: int = OWNER) -> str:
    return scoped_id(user, f"{connector}:{hashlib.sha1(external_id.encode()).hexdigest()[:20]}")


def _to_epoch(value, name: str) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        from datetime import datetime, timezone
        v = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(v)
        except ValueError:
            raise ValueError(f"{name} must be an ISO date-time or seconds since 1970, not {value!r}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise ValueError(f"{name} is required")


def clean_item(raw: dict) -> dict:
    """Validate one ingested item. Raises ValueError with a readable message."""
    if not isinstance(raw, dict):
        raise ValueError("each item must be an object")
    ext = raw.get("id")
    if not isinstance(ext, str) or not ext.strip():
        raise ValueError("item id (the source's own id) is required")
    kind = raw.get("kind", "document")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    fmt = raw.get("format", "text")
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    people = raw.get("people") or []
    if not isinstance(people, list) or not all(isinstance(p, str) for p in people):
        raise ValueError("people must be a list of names")
    occurred = _to_epoch(raw.get("occurred"), "occurred")
    modified = _to_epoch(raw.get("modified") or raw.get("occurred"), "modified")
    metadata = raw.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    out = {
        "external_id": ext.strip()[:500], "kind": kind, "format": fmt,
        "title": str(raw.get("title") or "")[:500], "body": str(raw.get("body") or "")[:MAX_BODY_CHARS],
        "url": str(raw.get("url") or "")[:2000], "container": str(raw.get("container") or "")[:200],
        "people": sorted({p.strip()[:120] for p in people if p.strip()})[:200],
        "occurred": occurred, "modified": modified, "metadata": metadata,
    }
    out["hash"] = hashlib.sha256(json.dumps({k: out[k] for k in sorted(out)}, sort_keys=True, default=str)
                                 .encode()).hexdigest()[:20]
    return out


class HubDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        converted = migrate.add_users(self.conn, SCHEMA, USER_TABLES)
        migrate.add_columns(self.conn, {"items": {"token_id": "TEXT NOT NULL DEFAULT ''"}})
        if "settings" in converted:  # shared settings move to user 0
            keys = sorted(SYSTEM_SETTINGS)
            self.conn.execute(f"UPDATE settings SET user_id = ? WHERE key IN ({','.join('?' * len(keys))})",
                              (SYSTEM, *keys))
        self.conn.execute("INSERT OR IGNORE INTO users (id, name, is_admin, created) VALUES (?, '', 1, ?)",
                          (OWNER, time.time()))
        self.conn.commit()
        self.lock = threading.RLock()
        self.version = 0  # bumped on every change that affects the published snapshot

    def _changed(self):
        self.version += 1

    # ------------------------------------------------------------ settings

    # ------------------------------------------------------------ users

    def users(self) -> list[dict]:
        with self.lock:
            return [{"id": r["id"], "name": r["name"], "admin": bool(r["is_admin"])}
                    for r in self.conn.execute("SELECT * FROM users ORDER BY id")]

    def user(self, user: int) -> dict | None:
        return next((u for u in self.users() if u["id"] == user), None)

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
            if key in ("index_notes", "mcp_write_notes") and not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            if key == "ask_max_steps" and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 20):
                raise ValueError("ask_max_steps must be 1-20")
            if key in ("review_endpoint", "review_model", "planner_model", "ask_model") and (
                    not isinstance(value, str) or not re.fullmatch(r"[\w.\-:/]{1,100}", value)):
                raise ValueError(f"{key} must be a model or endpoint name")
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
            if key in ("priority_ai", "priority_summary", "ask_web_search") and not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            if key == "review_sources":
                if not isinstance(value, dict) or not set(value) <= set(HUB_DEFAULTS["review_sources"]) or \
                        not all(isinstance(v, bool) for v in value.values()):
                    raise ValueError("review_sources must map notes, messages, work and code to true or false")
                changes[key] = {**self.settings(user)["review_sources"], **value}
            if key == "display":
                ok = {"time": ("12h", "12h_pad", "24h"), "date": ("short", "medium", "us", "eu", "iso")}
                if not isinstance(value, dict) or not all(k in ok and v in ok[k] for k, v in value.items()):
                    raise ValueError("display.time must be 12h, 12h_pad or 24h; display.date short, medium, us, eu or iso")
                changes[key] = {**self.settings(user)["display"], **value}
            if key == "metrics":
                from .metrics import validate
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

    @staticmethod
    def _connector(r, with_secrets: bool = False) -> dict:
        secrets = json.loads(r["secrets"])
        out = {"name": r["name"], "type": r["type"], "runs_on": r["runs_on"], "enabled": bool(r["enabled"]),
               "interval_minutes": r["interval_minutes"],
               "settings": {**CONNECTOR_TYPES[r["type"]]["settings"], **json.loads(r["settings"])},
               "secrets_set": {k: bool(secrets.get(k)) for k in CONNECTOR_TYPES[r["type"]]["secrets"]}}
        if with_secrets:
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
        secrets = json.loads(row["secrets"]) if row else {}
        for key, value in (body.get("secrets") or {}).items():
            if key not in spec["secrets"]:
                raise ValueError(f"unknown secret {key} for {ctype}")
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            if value:
                secrets[key] = value.strip()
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
        return next(c for c in self.connectors(user) if c["name"] == name)

    def delete_connector(self, name: str, purge: bool, user: int = OWNER) -> int:
        with self.lock:
            n = self.purge(name, user) if purge else 0
            self.conn.execute("DELETE FROM connectors WHERE user_id = ? AND name = ?", (user, name))
            self.conn.execute("DELETE FROM connector_status WHERE user_id = ? AND name = ?", (user, name))
            self.conn.commit()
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

    def seen_collector(self, name: str, version: str, platform: str, user: int = OWNER) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO collectors VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id, name) DO UPDATE SET "
                              "last_seen = excluded.last_seen, version = excluded.version, platform = excluded.platform",
                              (user, name, time.time(), version[:40], platform[:80]))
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
