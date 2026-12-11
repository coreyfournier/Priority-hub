"""enrich.db: enricher settings and one result per (enricher, input). Only the enricher writes it."""
import copy
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

from .. import migrate

# Defaults for every enricher. Settings other than "enabled" are part of each result's fingerprint, so changing them
# makes the enricher redo its work.
DEFAULTS = {
    "entities": {"enabled": True, "labels": ["PERSON", "ORG", "PRODUCT", "GPE", "EVENT", "LAW", "WORK_OF_ART"]},
    "ocr": {"enabled": True, "languages": "eng", "min_chars": 5},
    "embeddings": {"enabled": True, "model": "BAAI/bge-small-en-v1.5"},
    "links": {"enabled": True, "summarize": True, "model": "qwen2.5:3b", "cloud_model": "", "max_words": 80,
              "refetch_days": 30,
              "max_bytes": 5_000_000, "timeout_seconds": 20, "respect_robots_txt": True, "blocked_domains": [],
              "user_agent": "NoteSearchLinkReader/1.0 (personal note indexer)"},
    "summaries": {"enabled": True, "model": "qwen2.5:3b", "cloud_model": "", "min_chars": 1200, "max_words": 80},
    # which documents may be sensitive (HR, layoffs, pay, health, legal), so the web UI blurs them; small and local
    "sensitivity": {"enabled": True, "model": "qwen2.5:3b", "cloud_model": ""},
    "image_descriptions": {"enabled": False, "model": "moondream", "cloud_model": "", "max_words": 80},
    # runs on a named endpoint (the cloud one: local 3B models can't follow long transcripts); "model" is the cloud model
    "next_steps": {"enabled": True, "endpoint": "cloud", "model": "gemini-3.5-flash-lite", "max_chars": 120_000,
                   "max_items": 40},
}
# "model" is the local (Ollama) model; "cloud_model" overrides the cloud endpoint's model for this operation ("" means
# the endpoint's own model). Which endpoint runs a request is decided at run time, so cloud_model is not fingerprinted.
# Settings that can be changed without redoing work
NON_FINGERPRINT_SETTINGS = {"enabled", "refetch_days", "timeout_seconds", "max_bytes", "respect_robots_txt",
                            "user_agent", "cloud_model", "endpoint"}

# Cloud spending: estimated USD per million tokens (input, output), edited through the admin API, and the limits that
# switch the cloud endpoint off for the rest of the day or month when reached. Unknown models use FALLBACK_PRICE.
# Flash models share those limits only. Every other model also has its own [daily, monthly] cap (model_limits, else
# other_model_limit), so an expensive model can't use up the whole budget; its spend still counts toward the totals.
CLOUD_DEFAULTS = {
    "daily_limit_usd": 1.0,
    "monthly_limit_usd": 10.0,
    "prices": {
        "gemini-3.5-flash-lite": [0.30, 2.50],
        # Google bills gemini-3.5-flash as Gemini 3.6 Flash (the name is served by the newer model), so it has no
        # price of its own on Google's pricing page
        "gemini-3.5-flash": [0.75, 3.75],
        "gemini-3.6-flash": [0.75, 3.75],
        "gemini-3.8-flash": [0.75, 3.75],
        "gemini-3.1-flash-lite": [0.25, 1.50],
        "gemini-2.5-flash-lite": [0.10, 0.40],
        # Google's Standard price for prompts up to 200k tokens (longer prompts: $4 / $18); gemini-pro-latest is
        # an alias of 3.1 Pro preview
        "gemini-3.1-pro-preview": [2.00, 12.00],
        "gemini-pro-latest": [2.00, 12.00],
    },
    "model_limits": {
        "gemini-3.1-pro-preview": [1.00, 4.00],
        "gemini-pro-latest": [1.00, 4.00],
    },
    "other_model_limit": [0.50, 2.00],
}


def is_flash(model: str) -> bool:
    """Flash models (and Flash-Lite) share the overall limits and have no cap of their own."""
    return "flash" in (model or "").lower()
# Price changes Google has announced, each [effective day, input, output]: a call is charged at the price in effect on
# its day. Each call's cost is worked out when it is made and kept, so a change never alters earlier days or months. A
# price saved in Settings on or after a change's day replaces it.
PRICE_CHANGES = {
    "gemini-3.5-flash": [["2027-01-01", 1.50, 7.50]],
    "gemini-3.6-flash": [["2027-01-01", 1.50, 7.50]],
    "gemini-3.8-flash": [["2027-01-01", 1.50, 7.50]],
}
FALLBACK_PRICE = [2.00, 12.00]  # deliberately high, so an unpriced model reaches the limits early
MAX_ATTEMPTS = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    name     TEXT PRIMARY KEY,
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS results (
    enricher    TEXT NOT NULL,
    key         TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status      TEXT NOT NULL,          -- done, skipped, failed
    reason      TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    data        TEXT NOT NULL DEFAULT '{}',
    vector      BLOB,
    attempts    INTEGER NOT NULL DEFAULT 0,
    updated     REAL NOT NULL,
    next_try    REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (enricher, key)
);
CREATE INDEX IF NOT EXISTS results_status ON results (enricher, status);
CREATE TABLE IF NOT EXISTS usage (
    user_id       INTEGER NOT NULL,     -- who asked (X-User-Id from the hub); 0: the enricher's own work, for everyone
    day           TEXT NOT NULL,        -- YYYY-MM-DD, local time
    endpoint      TEXT NOT NULL,
    model         TEXT NOT NULL,
    operation     TEXT NOT NULL,        -- summaries, links, image_descriptions, ...
    requests      INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, endpoint, model, operation, user_id)
);
"""


def fingerprint(enricher: str, version: str, settings: dict, input_fp: str) -> str:
    relevant = {k: v for k, v in settings.items() if k not in NON_FINGERPRINT_SETTINGS}
    raw = json.dumps([enricher, version, relevant, input_fp], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


class EnrichDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        migrate.add_users(self.conn, SCHEMA, ("usage",), owner_value=0)  # earlier spending: not attributed
        self.lock = threading.RLock()  # the worker and the admin API share the connection
        self.config_version = 0

    # ------------------------------------------------------------ config

    def settings(self, name: str) -> dict:
        with self.lock:
            row = self.conn.execute("SELECT settings FROM config WHERE name = ?", (name,)).fetchone()
        merged = copy.deepcopy(DEFAULTS[name])
        if row:
            merged.update(json.loads(row[0]))
        return merged

    def all_settings(self) -> dict:
        return {name: self.settings(name) for name in DEFAULTS}

    def update_settings(self, name: str, changes: dict) -> dict:
        if name not in DEFAULTS:
            raise KeyError(name)
        unknown = set(changes) - set(DEFAULTS[name])
        if unknown:
            raise ValueError(f"unknown settings for {name}: {', '.join(sorted(unknown))}")
        for key, value in changes.items():
            expected = type(DEFAULTS[name][key])
            if expected is float and isinstance(value, int):
                continue
            if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
                raise ValueError(f"{name}.{key} must be {expected.__name__}")
        merged = self.settings(name)
        merged.update(changes)
        stored = {k: v for k, v in merged.items() if DEFAULTS[name].get(k) != v}
        with self.lock:
            self.conn.execute("INSERT INTO config VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET settings = "
                              "excluded.settings", (name, json.dumps(stored)))
            self.conn.commit()
            self.config_version += 1
        return merged

    # ------------------------------------------------------------ Ollama endpoints (priority order)

    def ollama_endpoints(self, default: list[dict]) -> list[dict]:
        with self.lock:
            row = self.conn.execute("SELECT settings FROM config WHERE name = '_ollama'").fetchone()
        return json.loads(row[0])["endpoints"] if row else default

    def set_ollama_endpoints(self, endpoints: list[dict]) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO config VALUES ('_ollama', ?) ON CONFLICT (name) DO UPDATE SET "
                              "settings = excluded.settings", (json.dumps({"endpoints": endpoints}),))
            self.conn.commit()

    # ------------------------------------------------------------ waking the GPU PC (wake.py)

    def wake_settings(self) -> dict:
        from . import wake
        with self.lock:
            row = self.conn.execute("SELECT settings FROM config WHERE name = '_wake'").fetchone()
        stored = json.loads(row[0]) if row else {}
        return {**wake.DEFAULTS, **{k: v for k, v in stored.items() if k in wake.DEFAULTS}}

    def update_wake_settings(self, changes: dict) -> dict:
        from . import wake
        settings = wake.validate(changes, self.wake_settings())
        with self.lock:
            self.conn.execute("INSERT INTO config VALUES ('_wake', ?) ON CONFLICT (name) DO UPDATE SET "
                              "settings = excluded.settings", (json.dumps(settings),))
            self.conn.commit()
        return settings

    # ------------------------------------------------------------ cloud spending

    def cloud_settings(self) -> dict:
        with self.lock:
            row = self.conn.execute("SELECT settings FROM config WHERE name = '_cloud'").fetchone()
        merged = copy.deepcopy(CLOUD_DEFAULTS)
        merged["price_from"] = {}
        if row:
            stored = json.loads(row[0])
            merged["prices"].update(stored.pop("prices", {}))
            merged["model_limits"].update(stored.pop("model_limits", {}))
            merged.update(stored)
        merged["base_prices"] = dict(merged["prices"])
        merged["prices"] = {m: self._price_on(merged, m, time.strftime("%Y-%m-%d")) for m in merged["prices"]}
        merged["price_changes"] = PRICE_CHANGES
        return merged

    @staticmethod
    def _price_on(settings: dict, model: str, day: str) -> list[float]:
        """The price in effect on day: the latest announced change on or before it, unless the price saved in
        Settings was saved on or after that change."""
        base = settings["base_prices"].get(model) if "base_prices" in settings else settings["prices"].get(model)
        due = [c for c in PRICE_CHANGES.get(model, []) if c[0] <= day]
        if due:
            change = max(due, key=lambda c: c[0])
            saved = settings.get("price_from", {}).get(model, "")
            if not saved or saved < change[0]:
                return [float(change[1]), float(change[2])]
        return base if base is not None else FALLBACK_PRICE

    def update_cloud_settings(self, changes: dict) -> dict:
        unknown = set(changes) - set(CLOUD_DEFAULTS)
        if unknown:
            raise ValueError(f"unknown cloud settings: {', '.join(sorted(unknown))}")
        for key in ("daily_limit_usd", "monthly_limit_usd"):
            if key in changes:
                v = changes[key]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                    raise ValueError(f"{key} must be a number of dollars, 0 or more")
        for key in ("model_limits", "other_model_limit"):
            if key not in changes:
                continue
            caps = changes[key] if key == "model_limits" else {"other": changes[key]}
            if not isinstance(caps, dict):
                raise ValueError("model_limits must map a model name to [daily, monthly] USD")
            for model, pair in caps.items():
                if pair is None and key == "model_limits":
                    continue  # removes a stored cap (the model falls back to other_model_limit)
                if (not isinstance(pair, list) or len(pair) != 2
                        or any(isinstance(x, bool) or not isinstance(x, (int, float)) or x < 0 for x in pair)):
                    raise ValueError(f"the cap for {model} must be [daily, monthly] USD, 0 or more")
                if is_flash(model) and key == "model_limits":
                    raise ValueError(f"{model} is a Flash model: Flash models share the overall limits")
        prices = changes.get("prices", {})
        if not isinstance(prices, dict):
            raise ValueError("prices must map a model name to [input, output] USD per million tokens")
        for model, pair in prices.items():
            if pair is None:
                continue  # removes a stored price
            if (not isinstance(pair, list) or len(pair) != 2
                    or any(isinstance(x, bool) or not isinstance(x, (int, float)) or x < 0 for x in pair)):
                raise ValueError(f"price for {model} must be [input, output] USD per million tokens")
        with self.lock:
            row = self.conn.execute("SELECT settings FROM config WHERE name = '_cloud'").fetchone()
            stored = json.loads(row[0]) if row else {}
            stored_prices, price_from = stored.get("prices", {}), stored.get("price_from", {})
            current = self.cloud_settings()["prices"]
            for model, pair in prices.items():
                if pair is None:
                    stored_prices.pop(model, None)
                    price_from.pop(model, None)
                elif [float(pair[0]), float(pair[1])] != current.get(model):  # unchanged rows are sent back as is
                    stored_prices[model] = [float(pair[0]), float(pair[1])]
                    price_from[model] = time.strftime("%Y-%m-%d")
            stored["price_from"] = price_from
            stored_caps = stored.get("model_limits", {})
            for model, pair in (changes.get("model_limits") or {}).items():
                if pair is None:
                    stored_caps.pop(model, None)
                else:
                    stored_caps[model] = [float(pair[0]), float(pair[1])]
            if "other_model_limit" in changes:
                stored["other_model_limit"] = [float(x) for x in changes["other_model_limit"]]
            stored.update({k: float(v) for k, v in changes.items()
                           if k in ("daily_limit_usd", "monthly_limit_usd")})
            stored["prices"] = stored_prices
            stored["model_limits"] = stored_caps
            self.conn.execute("INSERT INTO config VALUES ('_cloud', ?) ON CONFLICT (name) DO UPDATE SET "
                              "settings = excluded.settings", (json.dumps(stored),))
            self.conn.commit()
        return self.cloud_settings()

    def price(self, model: str, day: str = "") -> list[float]:
        """USD per million tokens [input, output] for a call on day (YYYY-MM-DD; default today)."""
        return self._price_on(self.cloud_settings(), model, day or time.strftime("%Y-%m-%d"))

    def record_usage(self, day: str, endpoint: str, model: str, operation: str, input_tokens: int,
                     output_tokens: int, user: int = 0, extra_usd: float = 0.0) -> float:
        """extra_usd: charges not priced by tokens, such as web searches."""
        price_in, price_out = self.price(model, day)
        cost = (input_tokens * price_in + output_tokens * price_out) / 1_000_000 + max(0.0, extra_usd)
        with self.lock:
            self.conn.execute(
                "INSERT INTO usage (user_id, day, endpoint, model, operation, requests, input_tokens, output_tokens, "
                "cost_usd) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?) ON CONFLICT (day, endpoint, model, operation, user_id) DO "
                "UPDATE SET requests = requests + 1, input_tokens = input_tokens + excluded.input_tokens, "
                "output_tokens = output_tokens + excluded.output_tokens, cost_usd = cost_usd + excluded.cost_usd",
                (user, day, endpoint, model, operation or "other", input_tokens, output_tokens, cost))
            self.conn.commit()
        return cost

    def spent(self, since_day: str, model: str | None = None) -> float:
        with self.lock:
            if model is not None:
                return self.conn.execute("SELECT coalesce(sum(cost_usd), 0) FROM usage WHERE day >= ? AND model = ?",
                                         (since_day, model)).fetchone()[0]
            return self.conn.execute("SELECT coalesce(sum(cost_usd), 0) FROM usage WHERE day >= ?",
                                     (since_day,)).fetchone()[0]

    def model_cap(self, model: str) -> list[float] | None:
        """[daily, monthly] USD for a model with its own cap; None for Flash models (they share the overall limits)."""
        if is_flash(model):
            return None
        s = self.cloud_settings()
        return s["model_limits"].get(model) or s["other_model_limit"]

    def usage_by_month(self, since_day: str) -> list[dict]:
        """Spending per month, person, model and operation since a day (YYYY-MM-DD), newest month first. Added up
        from the daily rows when asked: nothing shared is updated on every call, so people never wait on each other."""
        with self.lock:
            rows = self.conn.execute(
                "SELECT substr(day, 1, 7) AS month, user_id, model, operation, sum(requests) AS requests, "
                "sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens, sum(cost_usd) AS cost_usd "
                "FROM usage WHERE day >= ? GROUP BY month, user_id, model, operation "
                "ORDER BY month DESC, cost_usd DESC", (since_day,)).fetchall()
        return [dict(r) for r in rows]

    def usage_rows(self, since_day: str) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM usage WHERE day >= ? ORDER BY day DESC, cost_usd DESC",
                                     (since_day,)).fetchall()
        return [dict(r) for r in rows]

    def enabled(self) -> list[str]:
        return [name for name in DEFAULTS if self.settings(name)["enabled"]]

    # ------------------------------------------------------------ results

    def states(self, enricher: str) -> dict[str, sqlite3.Row]:
        with self.lock:
            rows = self.conn.execute("SELECT key, fingerprint, status, attempts, updated, next_try FROM results "
                                     "WHERE enricher = ?", (enricher,)).fetchall()
        return {r["key"]: r for r in rows}

    def save(self, enricher: str, key: str, fp: str, status: str, reason: str = "", text: str = "",
             data: dict | None = None, vector: bytes | None = None) -> None:
        now = time.time()
        with self.lock:
            prev = self.conn.execute("SELECT attempts, fingerprint FROM results WHERE enricher = ? AND key = ?",
                                     (enricher, key)).fetchone()
            attempts = 0
            if status == "failed":
                attempts = (prev["attempts"] if prev and prev["fingerprint"] == fp else 0) + 1
            next_try = now + min(3600 * 6, 60 * 2 ** attempts) if status == "failed" else 0
            self.conn.execute(
                "INSERT INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (enricher, key) DO UPDATE SET "
                "fingerprint = excluded.fingerprint, status = excluded.status, reason = excluded.reason, "
                "text = excluded.text, data = excluded.data, vector = excluded.vector, attempts = excluded.attempts, "
                "updated = excluded.updated, next_try = excluded.next_try",
                (enricher, key, fp, status, reason, text, json.dumps(data or {}), vector, attempts, now, next_try))
            self.conn.commit()

    def prune(self, enricher: str, keep_keys: set[str]) -> int:
        """Delete results whose input no longer exists."""
        with self.lock:
            keys = [r[0] for r in self.conn.execute("SELECT key FROM results WHERE enricher = ?", (enricher,))]
            gone = [k for k in keys if k not in keep_keys]
            self.conn.executemany("DELETE FROM results WHERE enricher = ? AND key = ?", [(enricher, k) for k in gone])
            self.conn.commit()
        return len(gone)

    def purge(self, enricher: str) -> int:
        with self.lock:
            n = self.conn.execute("DELETE FROM results WHERE enricher = ?", (enricher,)).rowcount
            self.conn.commit()
            self.config_version += 1
        return n

    def reprocess(self, enricher: str) -> int:
        """Make every result of this enricher stale so it is redone."""
        with self.lock:
            n = self.conn.execute("UPDATE results SET fingerprint = '', attempts = 0, next_try = 0 WHERE enricher = ?",
                                  (enricher,)).rowcount
            self.conn.commit()
            self.config_version += 1
        return n

    def counts(self, enricher: str) -> dict:
        with self.lock:
            rows = self.conn.execute("SELECT status, reason, count(*) AS n FROM results WHERE enricher = ? "
                                     "GROUP BY status, reason", (enricher,)).fetchall()
            recent = self.conn.execute("SELECT count(*) FROM results WHERE enricher = ? AND updated > ? "
                                       "AND status != 'failed'", (enricher, time.time() - 3600)).fetchone()[0]
        out = {"done": 0, "skipped": {}, "failed": 0, "processed_last_hour": recent}
        for r in rows:
            if r["status"] == "skipped":
                out["skipped"][r["reason"] or "unknown"] = r["n"]
            else:
                out[r["status"]] = out.get(r["status"], 0) + r["n"]
        return out

    def items(self, enricher: str | None, status: str | None, limit: int, offset: int) -> list[dict]:
        where, args = [], []
        if enricher:
            where.append("enricher = ?")
            args.append(enricher)
        if status:
            where.append("status = ?")
            args.append(status)
        sql = ("SELECT enricher, key, status, reason, substr(text, 1, 500) AS text, data, attempts, updated FROM results"
               + (f" WHERE {' AND '.join(where)}" if where else "") + " ORDER BY updated DESC LIMIT ? OFFSET ?")
        with self.lock:
            rows = self.conn.execute(sql, (*args, limit, offset)).fetchall()
        return [{**dict(r), "data": json.loads(r["data"])} for r in rows]
