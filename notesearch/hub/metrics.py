"""Time metrics: where a person's day and week went, from what Priority Hub already has. Every figure is an estimate.

What is stored are facts, one row per occurrence (table activities): a meeting, a chat conversation, a sitting on a
pull request. Minutes are worked out when a page asks, from the person's settings (Settings › Time), so changing an
estimate changes past weeks too.

- Meetings: calendar events and recorded meetings (Today's matching). A recording's transcript gives its real
  length; otherwise the calendar's; a recording with neither gets meeting_default_minutes. Declined and cancelled
  ones never count; meetings_count "evidence" counts only meetings with a sign you were there (a recording, notes in
  its section, something linked to it by hand, or a chat of yours during it).
- Chats: Today's conversations (split at chat_gap_minutes). Every conversation is counted; only ones you wrote in
  get time: chat_reply_minutes per message of yours, at least chat_min_minutes.
- Pull requests: the activity the collectors record on each PR (who did what, when). Your events on one PR within
  pr_gap_minutes of each other are one sitting: on someone else's PR a review (pr_review_minutes, plus per comment
  and per vote), on yours an update (opening, pushes, replies). PRs without recorded activity are only counted.

Overlaps are never counted twice: the day's time is the union of its blocks (a meeting's window, and each estimate
placed from its start); time in chats and PRs during meetings is reported on its own.

Rows for a day are rebuilt when anything they come from changes (a fingerprint of the items, the day's links and
daily note, and the settings that split conversations and sittings).
"""
from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta

from ..users import OWNER
from .day import CHAT_LINE, _iso, conversations

RULES = "1"  # how rows are worked out from items; a new value rebuilds every stored day
DEFAULTS = {
    "work_days": [1, 2, 3, 4, 5],       # ISO weekdays: 1 Monday ... 7 Sunday
    "work_start": "09:00",
    "work_end": "17:00",
    "week_start": "monday",             # or "sunday"
    "meetings_count": "all",            # "all" not cancelled or declined; "evidence": only with a sign you were there
    "meeting_default_minutes": 30,      # a recorded meeting without a transcript or calendar times
    "chat_reply_minutes": 2,            # per message of yours in a conversation
    "chat_min_minutes": 5,              # at least this for a conversation you wrote in
    "pr_gap_minutes": 30,               # your PR events further apart than this are separate sittings
    "pr_review_minutes": 15,            # a sitting on someone else's PR: reading it ...
    "pr_comment_minutes": 3,            # ... plus each comment you write (also on your own PRs)
    "pr_vote_minutes": 2,               # ... plus each vote (approve, wait, reject)
    "pr_open_minutes": 15,              # opening a PR of yours (writing it up)
    "pr_push_minutes": 10,              # each push to a PR of yours
}
MINUTE_KEYS = [k for k in DEFAULTS if k.endswith("_minutes")]

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    user_id INTEGER NOT NULL,
    id      TEXT NOT NULL,
    day     TEXT NOT NULL,
    kind    TEXT NOT NULL,            -- meeting, chat, pr_review, pr_own, pr_merged, pr_touched
    item_id TEXT NOT NULL DEFAULT '',
    start   REAL NOT NULL,
    end     REAL NOT NULL,            -- = start when not known
    title   TEXT NOT NULL DEFAULT '',
    people  TEXT NOT NULL DEFAULT '[]',
    engaged INTEGER NOT NULL DEFAULT 0,  -- you took part (wrote, voted, pushed); meetings: a sign you were there
    counts  TEXT NOT NULL DEFAULT '{}',  -- what the minutes are worked out from
    basis   TEXT NOT NULL DEFAULT 'estimated',  -- recorded, scheduled or estimated
    PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS activities_day ON activities (user_id, day, start);
CREATE TABLE IF NOT EXISTS activity_days (
    user_id     INTEGER NOT NULL,
    day         TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    built       REAL NOT NULL,
    PRIMARY KEY (user_id, day)
);
"""
VTT_TIME = re.compile(r"(\d+):(\d\d):(\d\d)(?:[.,]\d+)?\s*-->\s*(\d+):(\d\d):(\d\d)")


def validate(value: dict, current: dict) -> dict:
    """Settings › Time, checked; returns the whole set with the change merged in. Raises ValueError."""
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError(f"metrics settings are: {', '.join(DEFAULTS)}")
    out = {**DEFAULTS, **(current or {}), **value}
    days = out["work_days"]
    if not isinstance(days, list) or not all(isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 7 for d in days):
        raise ValueError("work_days must be weekdays 1 (Monday) to 7 (Sunday)")
    out["work_days"] = sorted(set(days))
    for k in ("work_start", "work_end"):
        if not isinstance(out[k], str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", out[k]):
            raise ValueError(f"{k} must be a time like 09:00")
    if out["work_end"] <= out["work_start"]:
        raise ValueError("work hours must end after they start")
    if out["week_start"] not in ("monday", "sunday"):
        raise ValueError("week_start must be monday or sunday")
    if out["meetings_count"] not in ("all", "evidence"):
        raise ValueError("meetings_count must be all or evidence")
    for k in MINUTE_KEYS:
        v = out[k]
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= 1440:
            raise ValueError(f"{k} must be 0-1440 minutes")
    if out["pr_gap_minutes"] < 1 or out["chat_min_minutes"] < 0:
        raise ValueError("pr_gap_minutes must be at least 1")
    return out


def _transcript_minutes(body_tail: str) -> float | None:
    """A WebVTT transcript's length: its last cue's end."""
    ends = VTT_TIME.findall(body_tail or "")
    if not ends:
        return None
    h, m, s = (int(x) for x in ends[-1][3:])
    return (h * 3600 + m * 60 + s) / 60 or None


def _union(blocks: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out = []
    for s, e in sorted(b for b in blocks if b[1] > b[0]):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _length(blocks) -> float:
    return sum(e - s for s, e in blocks)


def _clip(blocks, lo, hi) -> list[tuple[float, float]]:
    return [(max(s, lo), min(e, hi)) for s, e in blocks if min(e, hi) > max(s, lo)]


class Metrics:
    def __init__(self, db, day, tz, user: int = OWNER, now=time.time):
        self.db, self.day, self.tz, self.user, self.now = db, day, tz, user, now
        with db.lock:
            db.conn.executescript(SCHEMA)
            db.conn.commit()

    def settings(self) -> dict:
        s = self.db.settings(self.user)
        return {**DEFAULTS, **(s.get("metrics") or {})}

    # ------------------------------------------------------------ stored rows

    def _fingerprint(self, day: str) -> str:
        s = self.db.settings(self.user)
        with self.db.lock:
            items = self.db.conn.execute("SELECT count(*), max(received) FROM items WHERE user_id = ?",
                                         (self.user,)).fetchone()
            links = self.db.conn.execute("SELECT count(*), max(created) FROM day_links WHERE user_id = ? AND day = ?",
                                         (self.user, day)).fetchone()
        daily = self.day.daily(day) if self.day.notes else None
        return "|".join(str(x) for x in (RULES, s.get("chat_gap_minutes"), (s.get("metrics") or {}).get("pr_gap_minutes"),
                                         *items, *links, (daily or {}).get("modified"),
                                         sorted(self.day.priorities.owners) if self.day.priorities else ""))

    def rows(self, day: str) -> list[dict]:
        """The day's activities, rebuilt first if anything they come from changed."""
        fp = self._fingerprint(day)
        with self.db.lock:
            have = self.db.conn.execute("SELECT fingerprint FROM activity_days WHERE user_id = ? AND day = ?",
                                        (self.user, day)).fetchone()
        if not have or have[0] != fp:
            built = self._build(day)
            with self.db.lock:
                self.db.conn.execute("DELETE FROM activities WHERE user_id = ? AND day = ?", (self.user, day))
                self.db.conn.executemany(
                    "INSERT OR REPLACE INTO activities (user_id, id, day, kind, item_id, start, end, title, people, "
                    "engaged, counts, basis) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(self.user, r["id"], day, r["kind"], r.get("item_id", ""), r["start"], r["end"], r.get("title", ""),
                      json.dumps(r.get("people", [])), int(r.get("engaged", False)), json.dumps(r.get("counts", {})),
                      r.get("basis", "estimated")) for r in built])
                self.db.conn.execute("INSERT OR REPLACE INTO activity_days (user_id, day, fingerprint, built) "
                                     "VALUES (?, ?, ?, ?)", (self.user, day, fp, time.time()))
                self.db.conn.commit()
        with self.db.lock:
            rows = self.db.conn.execute("SELECT * FROM activities WHERE user_id = ? AND day = ? ORDER BY start",
                                        (self.user, day)).fetchall()
        return [dict(r) | {"people": json.loads(r["people"]), "counts": json.loads(r["counts"])} for r in rows]

    def _at(self, day: str, hm: str) -> float:
        d = date.fromisoformat(day)
        return datetime(d.year, d.month, d.day, int(hm[:2]), int(hm[3:]), tzinfo=self.tz).timestamp()

    def _build(self, day: str) -> list[dict]:
        g = self.day.gather(day)
        owners = g.owners
        out = []
        # meetings: calendar events (with their recordings) and recordings without one
        linked_to = {}
        for target in g.links.values():
            linked_to[target] = linked_to.get(target, 0) + 1
        for ev in g.events + [o for o in g.own if o.get("recordings")]:
            if ev.get("all_day"):
                continue
            recs = ev.get("recordings") or []
            recorded = None
            for rec in recs:
                if rec.get("transcript_id"):
                    with self.db.lock:
                        tail = self.db.conn.execute("SELECT substr(body, -2000) FROM items WHERE user_id = ? AND "
                                                    "item_id = ?", (self.user, rec["transcript_id"])).fetchone()
                    recorded = _transcript_minutes(tail[0] if tail else "") or recorded
            if ev["type"] == "section":
                start = self._at(day, recs[0]["time"])
                end, basis = start, "estimated"
            else:
                start = _iso(ev["start"], self.tz).timestamp()
                end = _iso(ev["end"], self.tz).timestamp()
                basis = "scheduled" if ev["type"] == "event" and end > start else "estimated"
            if recorded:
                end, basis = start + recorded * 60, "recorded"
            heading = (g.keymap or {}).get(ev["key"])
            evidence = (["recorded"] if recs else []) + (["notes"] if heading and (g.sections or {}).get(heading, "").strip() else []) \
                + (["linked"] if linked_to.get(ev["key"]) else []) + (["notes"] if ev["type"] == "section" else [])
            out.append({"id": f"meeting:{ev['key']}", "kind": "meeting", "item_id": ev.get("item_id") or "",
                        "start": start, "end": max(start, end), "title": ev["title"], "people": ev.get("people") or [],
                        "engaged": bool(evidence), "basis": basis,
                        "counts": {"evidence": sorted(set(evidence)), "response": ev.get("response") or ""}})
        # chats: one row per conversation; yours when you wrote in it
        gap = int(self.db.settings(self.user).get("chat_gap_minutes") or 30)
        for c in self.day._chat_days(day):
            title = re.sub(r"\s*\(\d{4}-\d\d-\d\d\)$", "", c["title"])
            for part in conversations(CHAT_LINE.findall(c["body"] or ""), gap):
                mine = sum(1 for _, who in part if who.strip().lower() in owners)
                people = sorted({who.strip() for _, who in part if who.strip().lower() not in owners})
                out.append({"id": f"chat:{c['item_id']}:{part[0][0]}", "kind": "chat", "item_id": c["item_id"],
                            "start": self._at(day, part[0][0]), "end": self._at(day, part[-1][0]), "title": title,
                            "people": people, "engaged": mine > 0, "basis": "estimated",
                            "counts": {"messages": len(part), "mine": mine}})
        out += self._prs(day, g.t0, g.t1)
        return out

    def _prs(self, day: str, t0: float, t1: float) -> list[dict]:
        gap = float(self.settings()["pr_gap_minutes"]) * 60
        with self.db.lock:
            prs = self.db.conn.execute("SELECT item_id, title, container, metadata, occurred FROM items WHERE "
                                       "user_id = ? AND kind = 'pull_request' AND occurred >= ?",
                                       (self.user, t0)).fetchall()
        out = []
        for pr in prs:
            meta = json.loads(pr["metadata"] or "{}")
            activity = meta.get("activity")
            if not isinstance(activity, list):
                if pr["occurred"] < t1:  # no activity recorded (an older collector): only counted
                    out.append({"id": f"pr:{pr['item_id']}:touched", "kind": "pr_touched", "item_id": pr["item_id"],
                                "start": pr["occurred"], "end": pr["occurred"], "title": pr["title"],
                                "engaged": False, "counts": {}})
                continue
            events = []
            for e in activity:
                at = _iso(e.get("at"), self.tz) if isinstance(e, dict) else None
                if at and t0 <= at.timestamp() < t1:
                    events.append((at.timestamp(), e))
            if not events:
                continue
            own = any(isinstance(e, dict) and e.get("me") and e.get("what") == "opened" for e in activity)
            kind = "pr_own" if own else "pr_review"
            mine = sorted((t, e) for t, e in events if e.get("me"))
            sittings = []
            for t, e in mine:
                if not sittings or t - sittings[-1][-1][0] > gap:
                    sittings.append([])
                sittings[-1].append((t, e))
            for s in sittings:
                counts = {}
                for _, e in s:
                    counts[e.get("what", "")] = counts.get(e.get("what", ""), 0) + 1
                out.append({"id": f"pr:{pr['item_id']}:{int(s[0][0])}", "kind": kind, "item_id": pr["item_id"],
                            "start": s[0][0], "end": s[-1][0], "title": pr["title"], "engaged": True,
                            "counts": {k: v for k, v in counts.items() if k in ("opened", "comment", "vote", "push")},
                            "people": sorted({e.get("who", "") for _, e in events if not e.get("me") and e.get("who")})})
            if own:
                merged = [t for t, e in events if e.get("what") == "merged"]
                if merged:
                    out.append({"id": f"pr:{pr['item_id']}:merged", "kind": "pr_merged", "item_id": pr["item_id"],
                                "start": merged[0], "end": merged[0], "title": pr["title"], "engaged": False,
                                "counts": {}})
        return out

    # ------------------------------------------------------------ minutes, worked out when asked

    def _minutes(self, r: dict, st: dict) -> float:
        c = r["counts"]
        if r["kind"] == "meeting":
            return (r["end"] - r["start"]) / 60 if r["end"] > r["start"] else float(st["meeting_default_minutes"])
        if r["kind"] == "chat":
            return max(float(st["chat_min_minutes"]), c.get("mine", 0) * st["chat_reply_minutes"]) if r["engaged"] else 0
        if r["kind"] == "pr_review":
            return st["pr_review_minutes"] + c.get("comment", 0) * st["pr_comment_minutes"] + \
                c.get("vote", 0) * st["pr_vote_minutes"]
        if r["kind"] == "pr_own":
            return c.get("opened", 0) * st["pr_open_minutes"] + c.get("push", 0) * st["pr_push_minutes"] + \
                c.get("comment", 0) * st["pr_comment_minutes"] + c.get("vote", 0) * st["pr_vote_minutes"]
        return 0

    def day_summary(self, day: str, st: dict | None = None) -> dict:
        date.fromisoformat(day)
        st = st or self.settings()
        rows = self.rows(day)
        d = date.fromisoformat(day)
        workday = d.isoweekday() in st["work_days"]
        w0, w1 = self._at(day, st["work_start"]), self._at(day, st["work_end"])
        # meetings that count: never declined; with "evidence", only those with a sign you were there
        my_chats = [(r["start"], r["end"]) for r in rows if r["kind"] == "chat" and r["engaged"]]
        counted = []
        for r in rows:
            if r["kind"] != "meeting" or r["counts"].get("response") == "declined":
                continue
            end = r["end"] if r["end"] > r["start"] else r["start"] + self._minutes(r, st) * 60
            evidence = list(r["counts"].get("evidence") or [])
            if any(s < end and e >= r["start"] for s, e in my_chats):
                evidence.append("chat")
            if st["meetings_count"] == "evidence" and not evidence:
                continue
            counted.append((r, end))
        blocks, by_kind = [], {"meetings": [], "chats": [], "prs": []}
        for r, end in counted:
            b = {"kind": "meeting", "start": r["start"], "end": end, "minutes": (end - r["start"]) / 60,
                 "title": r["title"], "basis": r["basis"]}
            blocks.append(b)
            by_kind["meetings"].append(b)
        for r in rows:
            if r["kind"] in ("chat", "pr_review", "pr_own") and r["engaged"]:
                m = self._minutes(r, st)
                if m <= 0:
                    continue
                b = {"kind": "chat" if r["kind"] == "chat" else "pr", "start": r["start"], "end": r["start"] + m * 60,
                     "minutes": m, "title": r["title"], "basis": "estimated", "item_id": r["item_id"]}
                blocks.append(b)
                by_kind["chats" if r["kind"] == "chat" else "prs"].append(b)
        meet_union = _union([(b["start"], b["end"]) for b in by_kind["meetings"]])
        all_union = _union([(b["start"], b["end"]) for b in blocks])
        total = _length(all_union) / 60
        inside = _length(_clip(all_union, w0, w1)) / 60 if workday else 0
        during = sum(_length(_clip(meet_union, b["start"], b["end"])) for b in by_kind["chats"] + by_kind["prs"]) / 60
        free = None
        if workday:
            end = min(w1, self.now()) if d == datetime.fromtimestamp(self.now(), self.tz).date() else w1
            if end > w0:
                cursor, longest = w0, 0.0
                for s, e in _clip(all_union, w0, end):
                    longest = max(longest, s - cursor)
                    cursor = max(cursor, e)
                free = round(max(longest, end - cursor) / 60)
        hm = lambda t: datetime.fromtimestamp(t, self.tz).strftime("%H:%M")
        chats = [r for r in rows if r["kind"] == "chat"]
        reviews = {r["item_id"] for r in rows if r["kind"] == "pr_review"}
        owns = [r for r in rows if r["kind"] == "pr_own"]
        mins = lambda k: round(sum(b["minutes"] for b in by_kind[k]))
        return {
            "day": day, "workday": workday, "work": {"start": st["work_start"], "end": st["work_end"]},
            "minutes": {"meetings": round(_length(meet_union) / 60), "chats": mins("chats"), "prs": mins("prs"),
                        "total": round(total), "outside_hours": round(total - inside), "during_meetings": round(during),
                        "longest_free": free},
            "counts": {"meetings": len(counted), "meetings_on_calendar": sum(1 for r in rows if r["kind"] == "meeting"),
                       "conversations": len(chats), "conversations_yours": sum(1 for r in chats if r["engaged"]),
                       "replies": sum(r["counts"].get("mine", 0) for r in chats),
                       "messages": sum(r["counts"].get("messages", 0) for r in chats),
                       "prs_reviewed": len(reviews),
                       "pr_comments": sum(r["counts"].get("comment", 0) for r in rows if r["kind"] in ("pr_review", "pr_own")),
                       "pr_votes": sum(r["counts"].get("vote", 0) for r in rows if r["kind"] in ("pr_review", "pr_own")),
                       "prs_opened": sum(r["counts"].get("opened", 0) for r in owns),
                       "pushes": sum(r["counts"].get("push", 0) for r in owns),
                       "prs_merged": sum(1 for r in rows if r["kind"] == "pr_merged"),
                       "prs_without_activity": sum(1 for r in rows if r["kind"] == "pr_touched")},
            "blocks": [{**{k: v for k, v in b.items() if k not in ("start", "end")}, "start": hm(b["start"]),
                        "end": hm(b["end"]), "minutes": round(b["minutes"])}
                       for b in sorted(blocks, key=lambda b: b["start"])],
        }

    def week(self, any_day: str) -> dict:
        st = self.settings()
        d = date.fromisoformat(any_day)
        first = d - timedelta(days=(d.isoweekday() - (1 if st["week_start"] == "monday" else 7)) % 7)
        today = datetime.fromtimestamp(self.now(), self.tz).date()
        days = [self.day_summary((first + timedelta(days=i)).isoformat(), st) if first + timedelta(days=i) <= today
                else {"day": (first + timedelta(days=i)).isoformat(), "future": True} for i in range(7)]
        done = [x for x in days if not x.get("future")]
        add = lambda part, k: sum((x[part].get(k) or 0) for x in done)
        top = {}
        for x in done:
            for b in x["blocks"]:
                key = (b["kind"], b["title"])
                top[key] = top.get(key, 0) + b["minutes"]
        return {"start": first.isoformat(), "end": (first + timedelta(days=6)).isoformat(), "settings": st,
                "days": days,
                "minutes": {k: add("minutes", k) for k in ("meetings", "chats", "prs", "total", "outside_hours",
                                                            "during_meetings")},
                "counts": {k: add("counts", k) for k in (done[0]["counts"] if done else {})},
                "top": [{"kind": k, "title": t, "minutes": m} for (k, t), m in
                        sorted(top.items(), key=lambda kv: -kv[1])[:12]]}
