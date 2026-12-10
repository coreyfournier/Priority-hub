"""The Day page: one day as a timeline, built from every source, with the daily note written around it.

Entries (in time order): calendar events (with any recorded meeting matched to them: a Zoom AI summary and transcript
within MATCH_MINUTES of the start, the closest with the most similar title), recorded meetings without an event,
chats, emails, pull requests and work items, Focus items done and action notes written, next steps from the day's
meetings, and notes written in Note Station that day.

The daily note is a note in the Markdown store (front matter day: YYYY-MM-DD, notebook "Daily Notes"). It has a
"Day notes" section and one section per meeting, "## HH:MM · Title", and remembers which section belongs to which
calendar event (front matter "sections": {key: heading}), so comments stay with their meeting. A section is saved on
its own: changing one meeting's notes never touches another's, and a section changed elsewhere since it was opened is
refused with the current text (HTTP 409) rather than overwritten.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx

from .. import migrate, users
from ..users import OWNER

from .notes import NoteError, _front, _parse

log = logging.getLogger("notesearch.hub")

MATCH_MINUTES = 20
DAY_NOTES = "Day notes"
WHEN = re.compile(r"^When:\s*(\S+)\s+to\s+(\S+)", re.M)
CHAT_LINE = re.compile(r"^(\d\d:\d\d) ([^:]{1,80}): ", re.M)


def conversations(lines: list[tuple[str, str]], gap_minutes: int) -> list[list[tuple[str, str]]]:
    """A day's chat messages ((HH:MM, who), in order) in conversations: a new one after gap_minutes without a message."""
    out = []
    last = None
    for hm, who in lines:
        m = int(hm[:2]) * 60 + int(hm[3:])
        if last is None or m - last > gap_minutes:
            out.append([])
        out[-1].append((hm, who))
        last = m
    return out
_lock = threading.Lock()


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", (text or "").lower()) if w not in {"summary", "zoom", "meeting", "the", "and", "for"}}


def _similar(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def _iso(value, tz) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)


LINKS = """
CREATE TABLE IF NOT EXISTS day_links (
    user_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,   -- an imported item (a recording's summary or transcript, a chat day, an email, a PR ...)
    day     TEXT NOT NULL,
    target  TEXT NOT NULL,      -- the meeting's key, or "section:<heading>" for your own timed note, or "none"
    created REAL NOT NULL,
    PRIMARY KEY (user_id, item_id)
);
"""


class Day:
    def __init__(self, db, notes, priorities, tz, search_url: str = "", search_token: str = "", user: int = OWNER):
        self.db, self.notes, self.priorities, self.tz, self.user = db, notes, priorities, tz, user
        self.search_url, self.search_token = search_url.rstrip("/"), search_token
        with db.lock:
            migrate.add_users(db.conn, LINKS, ("day_links",))
            db.conn.commit()

    def links(self, day: str) -> dict[str, str]:
        with self.db.lock:
            return dict(self.db.conn.execute("SELECT item_id, target FROM day_links WHERE user_id = ? AND day = ?",
                                             (self.user, day)).fetchall())

    def link(self, day: str, item_id: str, target: str) -> None:
        """Put an item with a meeting (target = its key), on its own ("none"), or back to automatic ("")."""
        date.fromisoformat(day)
        if not item_id or len(item_id) > 300 or len(target or "") > 300:
            raise NoteError("an item id and a target are needed")
        with self.db.lock:
            if not self.db.conn.execute("SELECT 1 FROM items WHERE user_id = ? AND item_id = ?",
                                        (self.user, item_id)).fetchone():
                raise NoteError("no such item", 404)
            if target:
                self.db.conn.execute("INSERT INTO day_links (user_id, item_id, day, target, created) VALUES (?, ?, ?, ?, ?) "
                                     "ON CONFLICT (user_id, item_id) DO UPDATE SET day = excluded.day, "
                                     "target = excluded.target, created = excluded.created",
                                     (self.user, item_id, day, target, time.time()))
            else:
                self.db.conn.execute("DELETE FROM day_links WHERE user_id = ? AND item_id = ?", (self.user, item_id))
            self.db.conn.commit()

    # ------------------------------------------------------------ the timeline

    def _items(self, start: float, end: float) -> list[dict]:
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT item_id, connector, kind, title, body, format, url, container, people, occurred, metadata "
                "FROM items WHERE user_id = ? AND occurred >= ? AND occurred < ? ORDER BY occurred",
                (self.user, start, end)).fetchall()
        return [dict(r) for r in rows]

    def _chat_days(self, day: str) -> list[dict]:
        with self.db.lock:
            rows = self.db.conn.execute("SELECT item_id, title, body, url, people FROM items WHERE user_id = ? AND "
                                        "kind = 'chat' AND title LIKE ?", (self.user, f"% ({day})")).fetchall()
        return [dict(r) for r in rows]

    def gather(self, day: str) -> SimpleNamespace:
        """The day's items sorted out: calendar events with their recordings matched, recordings without an event,
        your own timed notes, and the other entries (emails, PRs ...); with the daily note and the links made by hand.
        The Day page and the time metrics both start from this."""
        d = date.fromisoformat(day)
        start = datetime(d.year, d.month, d.day, tzinfo=self.tz)
        t0, t1 = start.timestamp(), (start + timedelta(days=1)).timestamp()
        owners = self.priorities.owners if self.priorities else set()
        entries, events, recorded = [], [], []
        for it in self._items(t0 - 3600, t1):
            meta = json.loads(it["metadata"] or "{}")
            at = datetime.fromtimestamp(it["occurred"], self.tz)
            if it["kind"] == "meeting" and it["container"] == "Calendar":
                if meta.get("cancelled") or at.timestamp() < t0:
                    continue
                s = _iso(meta.get("start"), self.tz) or at
                m = WHEN.search(it["body"] or "")
                e = _iso(meta.get("end"), self.tz) or (_iso(m.group(2), self.tz) if m else None) or s + timedelta(minutes=30)
                events.append({"type": "event", "key": it["item_id"], "item_id": it["item_id"], "title": it["title"],
                               "start": s.isoformat(), "end": e.isoformat(), "time": s.strftime("%H:%M"),
                               "all_day": bool(meta.get("all_day")), "location": meta.get("location") or "",
                               "join_url": meta.get("join_url") or "", "url": it["url"],
                               "response": meta.get("my_response") or "",
                               "people": json.loads(it["people"] or "[]"), "recordings": []})
            elif it["kind"] in ("meeting", "transcript") and at.timestamp() >= t0:
                recorded.append({"item_id": it["item_id"], "kind": it["kind"], "title": it["title"], "at": at,
                                 "url": it["url"], "connector": it["connector"],
                                 "summary": (it["body"] or "")[:4000] if it["kind"] == "meeting" else ""})
            elif it["kind"] == "email" and at.timestamp() >= t0:
                sender = (re.search(r"^From:\s*(.+)$", it["body"] or "", re.M) or [None, ""])[1].strip()
                entries.append({"type": "email", "time": at.strftime("%H:%M"), "title": it["title"], "item_id": it["item_id"],
                                "detail": sender, "url": it["url"], "mine": sender.lower() in owners})
            elif it["kind"] in ("pull_request", "work_item") and at.timestamp() >= t0:
                entries.append({"type": it["kind"], "time": at.strftime("%H:%M"), "title": it["title"],
                                "item_id": it["item_id"], "detail": it["container"], "url": it["url"]})
            elif it["kind"] == "document" and at.timestamp() >= t0:
                entries.append({"type": "document", "time": at.strftime("%H:%M"), "title": it["title"],
                                "item_id": it["item_id"], "detail": it["container"], "url": it["url"]})

        # recordings: a summary and a transcript of the same call are one meeting; match it to the calendar
        groups = []
        for r in sorted(recorded, key=lambda r: r["at"]):
            g = next((g for g in groups if abs((g["at"] - r["at"]).total_seconds()) <= 600
                      and (_similar(g["title"], r["title"]) > 0.3 or g["kind"] != r["kind"])), None)
            if g:
                g["parts"].append(r)
            else:
                groups.append({"at": r["at"], "title": r["title"], "kind": r["kind"], "parts": [r]})
        links = self.links(day)
        daily = self.daily(day)
        sections = self._sections(daily["body"]) if daily else {}
        keymap = (daily or {}).get("sections") or {}
        tied = set(keymap.values())
        own = [{"type": "section", "key": f"section:{h}", "heading": h, "notes": text, "recordings": [], "linked": [],
                "time": (re.match(r"(\d\d:\d\d)", h) or [None, ""])[1], "title": re.sub(r"^\d\d:\d\d\s*·\s*", "", h)}
               for h, text in sections.items() if h not in tied and h != DAY_NOTES]
        holders = {e["key"]: e for e in events} | {o["key"]: o for o in own}
        for g in groups:
            title = re.sub(r"^Summary:\s*", "", next((p["title"] for p in g["parts"] if p["kind"] == "meeting"), g["title"]))
            rec = {"title": title, "time": g["at"].strftime("%H:%M"),
                   "summary": next((p["summary"] for p in g["parts"] if p["summary"]), ""),
                   "summary_id": next((p["item_id"] for p in g["parts"] if p["kind"] == "meeting"), ""),
                   "transcript_id": next((p["item_id"] for p in g["parts"] if p["kind"] == "transcript"), ""),
                   "url": next((p["url"] for p in g["parts"] if p["url"]), ""), "next_steps": []}
            rec["item_ids"] = [p["item_id"] for p in g["parts"]]
            manual = next((links[i] for i in rec["item_ids"] if i in links), None)
            if manual and manual in holders:
                rec["linked_by_hand"] = True
                holders[manual]["recordings"].append(rec)
                continue
            best, score = None, 0.0
            for ev in (events if manual != "none" else []):
                gap = abs((_iso(ev["start"], self.tz) - g["at"]).total_seconds()) / 60
                inside = _iso(ev["start"], self.tz) - timedelta(minutes=5) <= g["at"] <= _iso(ev["end"], self.tz)
                if gap <= MATCH_MINUTES or inside:
                    s = _similar(ev["title"], title) + (1 - gap / (MATCH_MINUTES * 3)) + (0.5 if inside else 0)
                    if s > score:
                        best, score = ev, s
            if best:
                best["recordings"].append(rec)
            else:
                rec["linked_by_hand"] = manual == "none"
                events.append({"type": "recording", "key": rec["summary_id"] or rec["transcript_id"], "title": title,
                               "start": g["at"].isoformat(), "end": g["at"].isoformat(), "time": rec["time"],
                               "item_id": rec["summary_id"] or rec["transcript_id"], "recordings": [rec], "people": [],
                               "location": "", "join_url": "", "url": rec["url"], "all_day": False})
        return SimpleNamespace(d=d, t0=t0, t1=t1, owners=owners, entries=entries, events=events, own=own,
                               links=links, daily=daily, sections=sections, keymap=keymap, holders=holders)

    def build(self, day: str) -> dict:
        g = self.gather(day)
        d, t0, t1, owners, entries, events, own = g.d, g.t0, g.t1, g.owners, g.entries, g.events, g.own
        links, daily, sections, keymap, holders = g.links, g.daily, g.sections, g.keymap, g.holders

        # chats: one entry per conversation, at its first message. A chat that goes quiet for chat_gap_minutes starts
        # a new conversation, so a chat busy in the morning and again tonight shows at both times.
        gap = int(self.db.settings(self.user).get("chat_gap_minutes") or 30)
        for c in self._chat_days(day):
            lines = CHAT_LINE.findall(c["body"] or "")
            title = re.sub(r"\s*\(\d{4}-\d\d-\d\d\)$", "", c["title"])
            for part in conversations(lines, gap):
                mine = sum(1 for _, who in part if who.strip().lower() in owners)
                entries.append({"type": "chat", "time": part[0][0], "until": part[-1][0], "title": title,
                                "item_id": c["item_id"],
                                "detail": f"{len(part)} message{'s' if len(part) != 1 else ''}" + (f", {mine} yours" if mine else ""),
                                "url": c["url"]})

        # Focus: items done and action notes written that day
        if self.priorities:
            with self.db.lock:
                done = self.db.conn.execute("SELECT key, title, done_at FROM priority_state WHERE user_id = ? AND done = 1 "
                                            "AND closed_as = '' AND done_at >= ? AND done_at < ?", (self.user, t0, t1)).fetchall()
                acts = self.db.conn.execute("SELECT id, key, title, text, created FROM priority_notes WHERE user_id = ? "
                                            "AND created >= ? AND created < ?", (self.user, t0, t1)).fetchall()
            entries += [{"type": "done", "time": datetime.fromtimestamp(r["done_at"], self.tz).strftime("%H:%M"),
                         "title": r["title"] or r["key"], "key": r["key"]} for r in done]
            entries += [{"type": "action", "time": datetime.fromtimestamp(r["created"], self.tz).strftime("%H:%M"),
                         "title": r["title"] or r["key"], "detail": r["text"], "key": r["key"]} for r in acts]
            # next steps agreed in the day's meetings: with their meeting when it's on the page
            try:
                steps = [s for s in self.priorities.next_steps(days=max(2, (date.today() - d).days + 2))["items"]
                         if s.get("date") == day]
            except Exception:
                steps = []
            for s in steps:
                target = max((ev for ev in events for rec in ev["recordings"]),
                             key=lambda ev: max(_similar(rec["title"], s.get("meeting", "")) for rec in ev["recordings"]),
                             default=None)
                rec = None
                if target:
                    rec = max(target["recordings"], key=lambda r: _similar(r["title"], s.get("meeting", "")))
                    if _similar(rec["title"], s.get("meeting", "")) < 0.2:
                        rec = None
                step = {"text": s["text"], "owner": s.get("owner") or "", "mine": bool(s.get("mine")), "due": s.get("due"),
                        "key": s["key"], "quote": s.get("quote") or "", "note_id": s.get("note_id") or "",
                        "section_id": s.get("section_id") or ""}  # where it was said: the transcript part
                if rec:
                    rec["next_steps"].append(step)

        # notes written in Note Station that day (the search server's day listing; hub items are already above)
        written = []
        if self.search_url:
            try:
                r = httpx.get(f"{self.search_url}/api/v1/dates/{day}", timeout=20, trust_env=False,
                              headers=users.headers(self.user, self.search_token) if self.search_token else {})
                for n in r.json().get("notes", []):
                    nid = n.get("note_id") or ""
                    local = nid.split(".", 1)[1] if users.owner_of(nid) != users.OWNER else nid
                    if ":" in local and not local.startswith("hub:"):
                        continue  # ingested items, shown above
                    written.append({"type": "note", "title": n.get("title") or "(untitled)", "note_id": nid,
                                    "detail": n.get("notebook") or "",
                                    "daily": bool(re.match(r"daily\b", n.get("title") or "", re.I))})
            except Exception as e:
                log.warning("day %s: notes from the search server unavailable: %s", day, e)

        for ev in events:
            heading = keymap.get(ev["key"])
            ev["notes"] = sections.get(heading, "") if heading else ""
            ev["heading"] = heading or f"{ev['time']} · {ev['title']}"
            ev.setdefault("linked", [])
        holders = {e["key"]: e for e in events} | {o["key"]: o for o in own}
        # chats, emails, PRs ... linked by hand to a meeting show inside it
        rest = []
        for e in entries:
            target = links.get(e.get("item_id") or "")
            if target and target in holders:
                holders[target]["linked"].append(e)
            else:
                rest.append(e)
        timeline = sorted(events + rest + own, key=lambda e: (e.get("time") or "99:99", e["type"] != "event"))
        return {"day": day, "weekday": d.strftime("%A"), "daily_note": daily and {"id": daily["id"], "modified": daily["modified"]},
                "day_notes": sections.get(DAY_NOTES, ""), "timeline": timeline, "written": written,
                "targets": [{"key": e["key"], "label": f"{e['time']} · {e['title']}"}
                            for e in sorted(events + own, key=lambda e: e.get("time") or "")],
                "counts": {"events": sum(1 for e in events if e["type"] == "event"),
                           "recordings": sum(len(e["recordings"]) for e in events),
                           "chats": len({e["item_id"] for e in entries if e["type"] == "chat"}),
                           "emails": sum(1 for e in entries if e["type"] == "email")}}

    # ------------------------------------------------------------ the daily note

    def daily(self, day: str) -> dict | None:
        """The day's note in the Markdown store, or None."""
        for n in self.notes.list():
            if n.get("day") == day:
                return self.notes.get(n["id"])
        return None

    @staticmethod
    def _sections(body: str) -> dict[str, str]:
        """'## heading' -> its text (in order); text before the first heading counts as Day notes."""
        out, current, buf = {}, DAY_NOTES, []
        for line in (body or "").split("\n"):
            m = re.match(r"^##\s+(.+?)\s*$", line)
            if m:
                if buf or current != DAY_NOTES:
                    out[current] = "\n".join(buf).strip()
                current, buf = m.group(1), []
            else:
                buf.append(line)
        out[current] = "\n".join(buf).strip()
        return out

    @staticmethod
    def _compose(sections: dict[str, str]) -> str:
        def order(h):
            if h == DAY_NOTES:
                return (0, "")
            m = re.match(r"(\d\d:\d\d)", h)
            return (1, m.group(1) if m else "99:99")
        parts = []
        for h in sorted(sections, key=order):
            parts.append(f"## {h}\n\n{sections[h].strip()}\n" if sections[h].strip() or h != DAY_NOTES else f"## {h}\n")
        return "\n".join(parts).rstrip() + "\n"

    def save_section(self, day: str, key: str, heading: str, text: str, base_text: str | None) -> dict:
        """Write one section of the day's note (creating the note when needed). Refused with the current text when
        the section changed elsewhere since it was opened."""
        date.fromisoformat(day)
        heading = " ".join((heading or "").split())[:200]
        if key == DAY_NOTES:
            heading = DAY_NOTES
        if not heading or not key or len(key) > 300:
            raise NoteError("a section needs a key and a heading")
        if len(text or "") > 200_000:
            raise NoteError("that's too long for one section")
        with _lock:
            daily = self.daily(day)
            if daily is None:
                d = date.fromisoformat(day)
                created = self.notes.create({"title": f"Daily {d.month}/{d.day}/{str(d.year)[2:]}", "notebook": "Daily Notes",
                                             "body": f"## {DAY_NOTES}\n"})
                self._set_meta(created["id"], {"day": day, "sections": {}})
                daily = self.notes.get(created["id"])
            sections = self._sections(daily["body"])
            keymap = dict(daily.get("sections") or {})
            old = keymap.get(key) or (heading if key == DAY_NOTES or key.startswith("section:") else None)
            current = sections.get(old, "") if old else ""
            if base_text is not None and current.strip() != (base_text or "").strip() and current.strip() != (text or "").strip():
                raise _Conflict(current)
            if old and old != heading:
                sections = {(heading if h == old else h): v for h, v in sections.items()}
            sections[heading] = text or ""
            if key != DAY_NOTES and not key.startswith("section:"):
                keymap[key] = heading
            body = self._compose(sections)
            saved = self.notes.update(daily["id"], {"body": body, "base_modified": daily["modified"]})
            self._set_meta(daily["id"], {"day": day, "sections": keymap})
        return {"id": saved["id"], "modified": saved["modified"], "heading": heading, "text": sections[heading]}

    def _set_meta(self, note_id: str, extra: dict) -> None:
        """Front matter the note store doesn't edit itself (day, sections)."""
        path = self.notes.root / f"{note_id}.md"
        meta, body = _parse(path.read_text(encoding="utf-8"))
        meta.update(extra)
        path.write_text(_front(meta, body), encoding="utf-8")


class _Conflict(NoteError):
    def __init__(self, current: str):
        super().__init__("These notes were changed elsewhere since you opened them.", 409)
        self.current = current
