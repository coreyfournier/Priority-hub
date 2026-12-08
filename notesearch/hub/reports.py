"""Automated reports posted in Teams chats (an ML anomaly report, a SQL health check, ...): what each one says, and
how its numbers changed since the previous day's and the previous week's report.

Which messages count is a setting (report_watch: text a report's first line contains). Each report message is read
once by the planner model (metered, cached by its text) into a status, a summary and its numbers. The numbers are
compared with the same report's earlier runs, and Focus scores the latest run of each report: an alert or a change
over the thresholds (report_day_pct, report_week_pct) is called to your attention; an all-clear stays at the bottom.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta

import httpx

from .. import migrate, users
from ..users import OWNER

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS report_runs (
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,      -- item:<item_id>#HH:MM (the chat day and the message's time)
    report  TEXT NOT NULL,      -- the watched text it matched
    day     TEXT NOT NULL,      -- YYYY-MM-DD
    at      REAL NOT NULL,      -- when it was posted
    hash    TEXT NOT NULL,      -- of its text: read again when the text changes (e.g. the card's contents arrive later)
    text    TEXT NOT NULL,
    result  TEXT,               -- JSON from the model; NULL until read
    created REAL NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE INDEX IF NOT EXISTS report_runs_report ON report_runs (user_id, report, day);
"""
CHAT_LINE = re.compile(r"^(\d\d:\d\d) ([^:]{1,80}): (.*)$")
TITLE_DATE = re.compile(r"\((\d{4}-\d\d-\d\d)\)\s*$")
READ_EVERY = 60          # seconds between background reading passes
READ_BATCH = 8           # report messages read per pass
HISTORY_DAYS = 10        # how far back runs are kept current (a week's comparison needs 7-8 days)
STATUSES = ("ok", "warning", "alert")
SYSTEM = ("You read automated monitoring reports (ML model health, anomaly detection, data pipelines, database checks) "
          "for an engineering leader. Extract what the report says, exactly as written; never invent numbers. "
          "Return JSON only.")


def pct(now: float | None, before: float | None) -> float | None:
    if now is None or before is None or before == 0:
        return None
    return (now - before) / abs(before) * 100


def num(v) -> str:
    if v is None:
        return "–"
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    return f"{v:.4g}"


class Reports:
    def __init__(self, db, settings_fn, enricher_url: str, admin_token: str, today=None, user: int = OWNER):
        self.db, self.settings_fn, self.user = db, settings_fn, user
        self.enricher_url, self.admin_token = enricher_url.rstrip("/"), admin_token
        self.today = today or (lambda: date.today())
        self._reading = threading.Lock()
        self._read_last = 0.0
        with db.lock:
            migrate.add_users(db.conn, SCHEMA, ("report_runs",))
            db.conn.commit()

    # ------------------------------------------------------------ finding report messages

    def watched(self) -> list[str]:
        return [w.strip() for w in self.settings_fn().get("report_watch") or [] if w.strip()]

    def _match(self, text: str) -> str | None:
        first = text.split("\n", 1)[0].lower()
        return next((w for w in self.watched() if w.lower() in first), None)

    @staticmethod
    def messages(body: str) -> list[dict]:
        """A chat day's messages: time, who, text (a message's further lines, such as a card's contents, included)."""
        out = []
        for raw in body.splitlines():
            m = CHAT_LINE.match(raw)
            if m:
                out.append({"time": m.group(1), "who": m.group(2).strip(), "text": m.group(3)})
            elif out and raw.strip():
                out[-1]["text"] += "\n" + raw.strip()
        return out

    def strip(self, body: str) -> str:
        """The chat day without its report messages (so they aren't also scored as ordinary messages)."""
        if not self.watched():
            return body
        keep, skipping = [], False
        for raw in body.splitlines():
            m = CHAT_LINE.match(raw)
            if m:
                skipping = self._match(m.group(3)) is not None
            if not skipping:
                keep.append(raw)
        return "\n".join(keep)

    def scan(self) -> None:
        """Record the report messages in recent chat days (new ones, and ones whose text changed)."""
        if not self.watched():
            return
        since = time.time() - (HISTORY_DAYS + 1) * 86400
        with self.db.lock:
            rows = self.db.conn.execute("SELECT item_id, title, body, occurred FROM items WHERE user_id = ? AND "
                                        "kind = 'chat' AND occurred >= ?", (self.user, since)).fetchall()
            known = {r[0]: r[1] for r in self.db.conn.execute("SELECT key, hash FROM report_runs WHERE user_id = ? AND "
                                                              "at >= ?", (self.user, since - 86400))}
        new = []
        for r in rows:
            m = TITLE_DATE.search(r["title"] or "")
            day = m.group(1) if m else datetime.fromtimestamp(r["occurred"]).date().isoformat()
            for msg in self.messages(r["body"] or ""):
                name = self._match(msg["text"])
                if not name:
                    continue
                key = f"item:{r['item_id']}#{msg['time']}"
                h = hashlib.sha1(msg["text"].encode()).hexdigest()[:20]
                if known.get(key) == h:
                    continue
                at = datetime.fromisoformat(f"{day}T{msg['time']}").timestamp()
                new.append((key, name, day, at, h, msg["text"][:12000]))
        if new:
            with self.db.lock:
                for key, name, day, at, h, text in new:
                    self.db.conn.execute(
                        "INSERT INTO report_runs (user_id, key, report, day, at, hash, text, result, created) VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, NULL, ?) ON CONFLICT (user_id, key) DO UPDATE SET report = excluded.report, "
                        "hash = excluded.hash, text = excluded.text, result = NULL",
                        (self.user, key, name, day, at, h, text, time.time()))
                self.db.conn.commit()

    # ------------------------------------------------------------ reading a report (planner model, cached)

    @staticmethod
    def title_only(text: str) -> bool:
        """Only the report's heading reached NoteSearch (the card with its numbers didn't)."""
        return "\n" not in text.strip() and len(text.strip()) < 100

    def _previous_names(self, report: str, before: float) -> list[str]:
        with self.db.lock:
            row = self.db.conn.execute("SELECT result FROM report_runs WHERE user_id = ? AND report = ? AND at < ? AND "
                                       "result IS NOT NULL "
                                       "ORDER BY at DESC LIMIT 1", (self.user, report, before)).fetchone()
        if not row:
            return []
        return [m["name"] for m in json.loads(row[0]).get("metrics", []) if m.get("name")]

    def read(self, run: dict) -> dict:
        if self.title_only(run["text"]):
            return {"status": "unknown", "summary": "", "flags": [], "metrics": [], "title_only": True}
        names = self._previous_names(run["report"], run["at"])
        prompt = (f"Report \"{run['report']}\", posted {run['day']}:\n\n{run['text'][:10000]}\n\n"
                  + (f"Yesterday's run used these metric names; use the same name for the same measure: "
                     f"{json.dumps(names)}\n\n" if names else "")
                  + "Return JSON: {\"status\": \"ok\" (all clear) | \"warning\" | \"alert\" (anomalies, failures, "
                    "thresholds crossed, things needing attention), \"summary\": \"one sentence: what the report says\", "
                    "\"flags\": [\"each problem or anomaly it reports, short\"], \"metrics\": [{\"name\": \"short, "
                    "stable name, including the segment (e.g. 'approval rate - instant transfer')\", \"value\": "
                    "<number as written, no units or % sign>, \"unit\": \"%, ms, count, $ ...\", \"change_pct\": "
                    "<a change the report itself states, in percent, or null>, \"change_period\": \"day | week | "
                    "other | null\"}]}. Include every number the report gives for a measure; leave out dates and IDs.")
        s = self.settings_fn()
        r = httpx.post(f"{self.enricher_url}/llm/generate", headers=users.headers(self.user, self.admin_token),
                       json={"endpoint": s.get("review_endpoint", "cloud"), "model": s.get("planner_model", ""),
                             "prompt": prompt, "system": SYSTEM, "max_tokens": 3000, "purpose": "priority",
                             "json": True}, timeout=180, trust_env=False)
        if r.status_code >= 400:
            raise RuntimeError(r.text[:200])
        raw = r.json()["text"]
        m = re.search(r"\{.*\}", raw, re.S)
        got = json.loads(m.group(0) if m else raw)
        metrics = []
        for x in got.get("metrics") or []:
            if not isinstance(x, dict) or not x.get("name"):
                continue
            try:
                value = float(str(x.get("value")).replace(",", "").replace("%", "")) if x.get("value") is not None else None
            except ValueError:
                value = None
            try:
                change = float(x["change_pct"]) if x.get("change_pct") not in (None, "", "null") else None
            except (TypeError, ValueError):
                change = None
            metrics.append({"name": str(x["name"])[:120], "value": value, "unit": str(x.get("unit") or "")[:20],
                            "change_pct": change, "change_period": x.get("change_period") if x.get("change_period")
                            in ("day", "week", "other") else None})
        status = got.get("status") if got.get("status") in STATUSES else "ok"
        return {"status": status, "summary": str(got.get("summary") or "")[:500],
                "flags": [str(f)[:200] for f in got.get("flags") or [] if f][:10], "metrics": metrics[:60]}

    def read_pending(self) -> None:
        """Read report messages not read yet (background; a few per pass, at most one pass a minute)."""
        if time.time() - self._read_last < READ_EVERY or not self._reading.acquire(blocking=False):
            return
        self._read_last = time.time()
        try:
            with self.db.lock:
                rows = [dict(r) for r in self.db.conn.execute(
                    "SELECT key, report, day, at, text FROM report_runs WHERE user_id = ? AND result IS NULL ORDER BY at "
                    "LIMIT ?", (self.user, READ_BATCH))]
            for run in rows:  # oldest first, so each one can reuse the names of the run before it
                try:
                    res = self.read(run)
                except Exception as e:
                    log.warning("reading report %s failed: %s", run["key"], e)
                    break
                with self.db.lock:
                    self.db.conn.execute("UPDATE report_runs SET result = ? WHERE user_id = ? AND key = ?",
                                         (json.dumps(res), self.user, run["key"]))
                    self.db.conn.commit()
        finally:
            self._reading.release()

    # ------------------------------------------------------------ comparing and scoring

    def _runs(self, report: str) -> list[dict]:
        with self.db.lock:
            rows = self.db.conn.execute("SELECT key, day, at, result FROM report_runs WHERE user_id = ? AND report = ? "
                                        "AND result IS NOT NULL ORDER BY at", (self.user, report)).fetchall()
        return [{"key": r[0], "day": r[1], "at": r[2], **json.loads(r[3])} for r in rows]

    @staticmethod
    def _earlier(runs: list[dict], run: dict, lo: int, hi: int) -> dict | None:
        """The latest run with numbers from lo..hi days before this one (closest to lo)."""
        d = date.fromisoformat(run["day"])
        best = None
        for r in runs:
            if r.get("title_only") or not r.get("metrics"):
                continue
            gap = (d - date.fromisoformat(r["day"])).days
            if lo <= gap <= hi and (best is None or gap < best[0] or (gap == best[0] and r["at"] > best[1]["at"])):
                best = (gap, r)
        return best[1] if best else None

    def detail(self, key: str) -> dict | None:
        """One run with its changes: each metric with the prior day's and the week-earlier value."""
        with self.db.lock:
            row = self.db.conn.execute("SELECT report FROM report_runs WHERE user_id = ? AND key = ?",
                                       (self.user, key)).fetchone()
        if not row:
            return None
        runs = self._runs(row[0])
        run = next((r for r in runs if r["key"] == key), None)
        if run is None:
            return {"report": row[0], "pending": True}
        day_run, week_run = self._earlier(runs, run, 1, 3), self._earlier(runs, run, 6, 8)
        by = lambda r: {m["name"].lower(): m for m in (r or {}).get("metrics", [])}
        prev_day, prev_week = by(day_run), by(week_run)
        metrics = []
        for m in run.get("metrics", []):
            d, w = prev_day.get(m["name"].lower()), prev_week.get(m["name"].lower())
            item = {**m, "day_prev": d["value"] if d else None, "week_prev": w["value"] if w else None,
                    "day_pct": pct(m["value"], d["value"] if d else None),
                    "week_pct": pct(m["value"], w["value"] if w else None)}
            if item["day_pct"] is None and m.get("change_period") == "day":
                item["day_pct"] = m.get("change_pct")  # no earlier run to compare with: use the change it states
            if item["week_pct"] is None and m.get("change_period") == "week":
                item["week_pct"] = m.get("change_pct")
            metrics.append(item)
        s = self.settings_fn()
        day_t, week_t = float(s.get("report_day_pct", 10)), float(s.get("report_week_pct", 20))
        for m in metrics:  # over a threshold: called out on the page
            m["day_big"] = m["day_pct"] is not None and abs(m["day_pct"]) >= day_t
            m["week_big"] = m["week_pct"] is not None and abs(m["week_pct"]) >= week_t
        return {"key": run["key"], "report": row[0], "day": run["day"], "status": run.get("status"),
                "day_threshold": day_t, "week_threshold": week_t,
                "summary": run.get("summary", ""), "flags": run.get("flags", []),
                "title_only": bool(run.get("title_only")), "metrics": metrics,
                "compared_day": day_run["day"] if day_run else None,
                "compared_week": week_run["day"] if week_run else None}

    def score(self, d: dict) -> tuple[float, list[str]]:
        s = self.settings_fn()
        day_t, week_t = float(s.get("report_day_pct", 10)), float(s.get("report_week_pct", 20))
        if d.get("title_only"):
            return 20.0, ["only the report's title reached NoteSearch: its numbers aren't captured yet"]
        reasons, score = [], 10.0
        if d["status"] == "alert":
            score = 72.0
            reasons.append("report flags a problem")
        elif d["status"] == "warning":
            score = 48.0
            reasons.append("report has warnings")
        big = []
        for m in d["metrics"]:
            for period, t, label, prev in (("day_pct", day_t, "vs prior day", "day_prev"), ("week_pct", week_t, "vs a week earlier", "week_prev")):
                v = m.get(period)
                if v is not None and abs(v) >= t:
                    big.append((abs(v) / t, m, v, label, m.get(prev)))
        if big:
            big.sort(key=lambda b: -b[0])
            score = max(score, 50.0 + min(25.0, 5.0 * (len({id(b[1]) for b in big}) - 1) + (10.0 if big[0][0] >= 2 else 0.0)))
            seen = []  # one reason per measure, with each change over its threshold
            for _, m, _, _, _ in big:
                if m not in seen:
                    seen.append(m)
            for m in seen[:3]:
                unit = m.get("unit") or ""
                unit = unit if unit in ("%", "ms", "s") else ""
                parts = [f"{v:+.0f}% {label} ({num(prev)}{unit} → {num(m['value'])}{unit})" if prev is not None
                         else f"{v:+.0f}% {label}" for _, x, v, label, prev in big if x is m]
                reasons.append(f"{m['name']} " + ", ".join(sorted(parts, key=lambda p: "week" in p)))
        reasons += [f for f in d.get("flags", [])[:2]]
        if score == 10.0:
            reasons.append("all clear" if d["status"] == "ok" and not d["metrics"] else
                           f"no change over {day_t:g}% (day) / {week_t:g}% (week)")
        if d["day"] < (self.today() - timedelta(days=1)).isoformat():
            score = max(0.0, score - 20)
            reasons.append(f"latest report is from {d['day']}")
        return min(100.0, score), reasons

    def candidates(self, days: int = 7) -> list[dict]:
        """Focus items: the latest run of each watched report from the last `days` days."""
        self.scan()
        threading.Thread(target=self.read_pending, daemon=True).start()
        since = (self.today() - timedelta(days=days)).isoformat()
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT r.key, r.report, r.day, r.text, i.title, i.url, i.people FROM report_runs r JOIN items i ON "
                "i.user_id = r.user_id AND i.item_id = substr(r.key, 6, instr(r.key, '#') - 6) WHERE r.user_id = ? AND "
                "r.day >= ? AND r.at = (SELECT max(at) FROM report_runs WHERE user_id = r.user_id AND report = r.report) "
                "ORDER BY r.at DESC", (self.user, since)).fetchall()
        out = []
        for r in rows:
            if r["report"] not in self.watched():
                continue
            d = self.detail(r["key"])
            if not d or d.get("pending"):
                score, reasons = 25.0, ["new report: reading it"]
            else:
                score, reasons = self.score(d)
            first = r["text"].split("\n", 1)[0]
            out.append({"key": r["key"], "kind": "report", "title": first[:200], "detail": r["title"],
                        "text": r["text"][:3000], "date": r["day"], "due": None, "people": json.loads(r["people"] or "[]"),
                        "note_id": "", "section_id": "", "url": r["url"], "waiting": False,
                        "extra": {"alert": "report", "item_id": r["key"][5:].split("#")[0], "score": score,
                                  "reasons": reasons, "report": r["report"]}})
        return out
