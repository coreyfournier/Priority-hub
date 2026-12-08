"""Chat summaries on the Today page: what the day's chats said up to now, and, on each later run, what changed since.

The first summary of a day reads every chat message received so far. A later one reads the previous summary and only
the messages received since (a chat day's lines are kept oldest first and only ever grow, so the summary remembers how
many lines of each chat it has read; messages that arrive late are still read the next time). The model returns the
whole picture again (topics, decisions, what's asked of the user, open questions) plus what changed: new topics, updates,
decisions reversed or replaced ("X was decided at 10:05, then dropped for Y at 14:20"), and things resolved.

Each summary is kept (chat_digests), so the day's earlier ones can be looked at again. The model runs through the
enricher's metered /llm/generate (purpose "digest") on the Ask model.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from datetime import date, datetime

import httpx

from .. import migrate, users
from ..users import OWNER
from .ask import _objects

log = logging.getLogger("notesearch.hub")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_digests (
    user_id  INTEGER NOT NULL,
    id       TEXT NOT NULL,
    day      TEXT NOT NULL,              -- YYYY-MM-DD
    prev_id  TEXT NOT NULL DEFAULT '',   -- the summary this one updates ('' = the day's first)
    status   TEXT NOT NULL,              -- running, done, failed
    upto     TEXT NOT NULL DEFAULT '',   -- HH:MM: the time it was asked for (the day's end for a past day)
    since    TEXT NOT NULL DEFAULT '',   -- HH:MM of the summary it updates
    seen     TEXT NOT NULL DEFAULT '{}', -- chat item id -> lines read so far (this one and the ones before)
    chats    TEXT NOT NULL DEFAULT '{}', -- label (C1, C2 ...) -> {item_id, title}
    result   TEXT NOT NULL DEFAULT '{}', -- {headline, changes, topics}
    new_messages INTEGER NOT NULL DEFAULT 0,
    model    TEXT NOT NULL DEFAULT '',
    error    TEXT NOT NULL DEFAULT '',
    created  REAL NOT NULL,
    finished REAL,
    PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS chat_digests_day ON chat_digests (user_id, day, created);
"""
MAX_INPUT = 400_000  # characters of chat sent at once; beyond this the oldest messages are left out (and said so)
LINE = re.compile(r"^(\d\d:\d\d) ")
STALE = 600  # a summary still "running" after this many seconds is treated as failed

SYSTEM = """You summarize a senior engineering leader's Teams chats for one day, so they can catch up in a minute.
Their name(s): %s. Lines are "HH:MM Sender: text"; indented lines belong to the message above (cards, code, quotes).
Each chat is labelled C1, C2, ...; refer to chats only by these labels.

Return JSON only:
{"headline": "one sentence: the most important thing right now",
 "changes": [{"type": "new | update | reversed | resolved", "topic": "<topic title>", "text": "what changed, with times"}],
 "topics": [{"title": "short topic name", "chats": ["C1"], "status": "new | updated | unchanged | resolved",
             "summary": "2-4 sentences: what it is about and where it stands now",
             "decisions": [{"text": "what was decided", "time": "HH:MM", "state": "current | reversed | replaced",
                            "replaced_by": "the later decision, when replaced", "why": "why it changed, if said"}],
             "for_me": ["what someone asked of the user or is waiting on them for, with who and by when"],
             "open": ["open questions or risks still unresolved"]}]}

Rules:
- Group by topic, not by chat: one topic can span chats, and one busy chat can hold several topics. Most important
  first. Leave out small talk, greetings and thanks.
- Decisions: record each with its time. When a later message changes an earlier decision, keep the earlier one with
  state "reversed" (dropped) or "replaced" (with replaced_by), and add the new one as "current".
- Use only what the messages say. Don't guess intentions; quote numbers, dates and names exactly.
%s"""
FIRST = """- This is the day's first summary: "changes" is an empty list and every topic's status is "new"."""
UPDATE = """- This UPDATES an earlier summary (made at %s, given below) with the messages received since. Return the whole
  picture again: carry every earlier topic forward (status "unchanged" if nothing new; "resolved" when the new messages
  close it), revise what moved ("updated"), and add new topics ("new").
- "changes" lists everything that moved since %s: new topics, updates, decisions reversed or replaced (say what it
  was, what it is now and when), and topics resolved. Be specific. Empty only if nothing of substance was said."""


def _messages(body: str) -> list[str]:
    """A chat day's messages, oldest first: each "HH:MM Sender: text" line with its indented lines."""
    out: list[str] = []
    for line in (body or "").splitlines():
        if LINE.match(line) or not out:
            out.append(line)
        else:
            out[-1] += "\n" + line
    return [m.rstrip() for m in out if m.strip()]


class Digests:
    def __init__(self, db, settings_fn, enricher_url: str, admin_token: str, tz, owner_names=(), user: int = OWNER):
        self.db, self.settings_fn, self.tz, self.user = db, settings_fn, tz, user
        self.enricher_url, self.admin_token = enricher_url.rstrip("/"), admin_token
        self.owner_names = list(owner_names)
        self.on_change = None  # called with "today" when a summary finishes
        with db.lock:
            migrate.add_users(db.conn, SCHEMA, ())
            db.conn.commit()

    # ------------------------------------------------------------ reading

    def _row(self, r) -> dict:
        d = dict(r)
        for k in ("seen", "chats", "result"):
            d[k] = json.loads(d[k] or "{}")
        d.pop("user_id", None)
        if d["status"] == "running" and time.time() - d["created"] > STALE:
            d["status"], d["error"] = "failed", "it took too long; try again"
        return d

    def list(self, day: str) -> list[dict]:
        """The day's summaries, newest first."""
        date.fromisoformat(day)
        with self.db.lock:
            rows = self.db.conn.execute("SELECT * FROM chat_digests WHERE user_id = ? AND day = ? ORDER BY created DESC "
                                        "LIMIT 30", (self.user, day)).fetchall()
        out = [self._row(r) for r in rows]
        for d in out:
            d.pop("seen", None)
        return out

    def get(self, digest_id: str) -> dict:
        with self.db.lock:
            r = self.db.conn.execute("SELECT * FROM chat_digests WHERE user_id = ? AND id = ?",
                                     (self.user, digest_id)).fetchone()
        if not r:
            raise KeyError(digest_id)
        return self._row(r)

    def _latest_done(self, day: str) -> dict | None:
        with self.db.lock:
            r = self.db.conn.execute("SELECT * FROM chat_digests WHERE user_id = ? AND day = ? AND status = 'done' "
                                     "ORDER BY created DESC LIMIT 1", (self.user, day)).fetchone()
        return self._row(r) if r else None

    def _chat_days(self, day: str) -> list[dict]:
        with self.db.lock:
            rows = self.db.conn.execute("SELECT item_id, title, body, container, received FROM items WHERE user_id = ? "
                                        "AND kind = 'chat' AND title LIKE ? ORDER BY occurred", (self.user, f"% ({day})")
                                        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ summarizing

    def start(self, day: str, fresh: bool = False) -> dict:
        """Summarize the day's chats so far: an update of the latest summary, or (fresh, or none yet) from scratch."""
        d = date.fromisoformat(day)
        with self.db.lock:
            running = self.db.conn.execute("SELECT * FROM chat_digests WHERE user_id = ? AND day = ? AND status = 'running' "
                                           "AND created > ?", (self.user, day, time.time() - STALE)).fetchone()
        if running:
            return self._row(running)  # one at a time: show the one already under way
        now = datetime.now(self.tz)
        upto = now.strftime("%H:%M") if d == now.date() else "24:00" if d < now.date() else "00:00"
        prev = None if fresh else self._latest_done(day)
        digest_id = uuid.uuid4().hex[:12]
        with self.db.lock:
            self.db.conn.execute("INSERT INTO chat_digests (user_id, id, day, prev_id, status, upto, since, created) "
                                 "VALUES (?, ?, ?, ?, 'running', ?, ?, ?)",
                                 (self.user, digest_id, day, prev["id"] if prev else "", upto,
                                  prev["upto"] if prev else "", time.time()))
            self.db.conn.commit()
        threading.Thread(target=self._run, args=(digest_id, prev), name=f"digest-{digest_id}", daemon=True).start()
        return self.get(digest_id)

    def _update(self, digest_id: str, **fields) -> None:
        for k in ("seen", "chats", "result"):
            if k in fields:
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        with self.db.lock:
            self.db.conn.execute(f"UPDATE chat_digests SET {', '.join(f'{k} = ?' for k in fields)} WHERE user_id = ? AND id = ?",
                                 (*fields.values(), self.user, digest_id))
            self.db.conn.commit()

    def _names(self) -> list[str]:
        return [n for n in self.settings_fn().get("my_names") or [] if n.strip()] or self.owner_names

    def gather(self, day: str, prev: dict | None) -> tuple[str, dict, dict, int]:
        """The chat text to send (only what the previous summary hasn't read), the chat labels, what's read, and how
        many new messages there are."""
        labels = dict((prev or {}).get("chats") or {})
        by_item = {v["item_id"]: k for k, v in labels.items()}
        seen = dict((prev or {}).get("seen") or {})
        names = {n.lower() for n in self._names()}
        parts, count = [], 0
        for c in self._chat_days(day):
            msgs = _messages(c["body"])
            start = min(int(seen.get(c["item_id"], 0)), len(msgs))
            new = msgs[start:]
            seen[c["item_id"]] = len(msgs)
            if not new:
                continue
            label = by_item.get(c["item_id"])
            if not label:
                label = f"C{len(labels) + 1}"
                labels[label] = {"item_id": c["item_id"],
                                 "title": re.sub(r"\s*\(\d{4}-\d\d-\d\d\)$", "", c["title"])}
                by_item[c["item_id"]] = label
            kind = "channel" if c["container"] == "Teams channel" else "chat"
            mine = lambda m: (re.match(r"^\d\d:\d\d ([^:]+):", m) or [None, ""])[1].strip().lower() in names
            text = "\n".join(re.sub(r"^(\d\d:\d\d) ([^:]+):", r"\1 \2 (you):", m, count=1) if mine(m) else m for m in new)
            parts.append(f"=== {label} · {labels[label]['title']} ({kind}){' · continued' if start else ''}\n{text}")
            count += len(new)
        body = "\n\n".join(parts)
        if len(body) > MAX_INPUT:
            body = "(the oldest messages were left out: too many for one summary)\n…" + body[-MAX_INPUT:]
        return body, labels, seen, count

    def _run(self, digest_id: str, prev: dict | None) -> None:
        d = self.get(digest_id)
        s = self.settings_fn()
        model = s.get("ask_model") or "gemini-3.5-flash"
        try:
            body, labels, seen, count = self.gather(d["day"], prev)
            if not count:
                result = dict(prev["result"]) if prev else {"headline": "", "topics": []}
                result["changes"] = []
                if prev:
                    for t in result.get("topics") or []:
                        t["status"] = "unchanged"
                self._update(digest_id, status="done", seen=seen, chats=labels, result=result, new_messages=0,
                             finished=time.time())
                return
            names = " / ".join(self._names()) or "the user"
            system = SYSTEM % (names, UPDATE % (prev["upto"], prev["upto"]) if prev else FIRST)
            prompt = f"Day: {d['day']}. Summary asked for at {d['upto']}.\n\n"
            if prev:
                prompt += ("Earlier summary (" + prev["upto"] + "):\n" + json.dumps(prev["result"], ensure_ascii=False)
                           + "\n\nMessages received since then:\n\n")
            else:
                prompt += "The day's messages so far:\n\n"
            prompt += body
            result = self._llm(prompt, system, model)
            result = self._clean(result, labels)
            self._update(digest_id, status="done", seen=seen, chats=labels, result=result, new_messages=count,
                         model=model, finished=time.time())
        except Exception as e:
            log.warning("chat summary %s failed: %s", digest_id, e)
            self._update(digest_id, status="failed", error=str(e)[:500], model=model, finished=time.time())
        finally:
            if self.on_change:
                try:
                    self.on_change("today")
                except Exception:
                    pass

    def _llm(self, prompt: str, system: str, model: str) -> dict:
        s = self.settings_fn()
        last = ""
        with httpx.Client(timeout=300, trust_env=False) as client:
            for attempt in range(3):
                r = client.post(f"{self.enricher_url}/llm/generate", headers=users.headers(self.user, self.admin_token),
                                json={"endpoint": s.get("review_endpoint", "cloud"), "model": model, "prompt": prompt,
                                      "system": system, "max_tokens": 12_000, "purpose": "digest", "json": True})
                if r.status_code < 400:
                    objs = [o for o in _objects(r.json().get("text") or "") if "topics" in o]
                    if objs:
                        return objs[-1]
                    last = "the model's reply wasn't a summary"
                    continue
                last = (r.json().get("error") if r.headers.get("content-type", "").startswith("application/json")
                        else r.text) or f"HTTP {r.status_code}"
                if not any(c in last for c in ("HTTP 429", "HTTP 503", "HTTP 500", "ReadTimeout")):
                    break
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"the AI model is not available: {str(last)[:300]}")

    @staticmethod
    def _clean(r: dict, labels: dict) -> dict:
        """Keep the shape the page expects, whatever else the model sent."""
        txt = lambda v, n=600: str(v or "").strip()[:n]
        lst = lambda v: [txt(x, 400) for x in v if txt(x)] if isinstance(v, list) else []
        topics = []
        for t in r.get("topics") or []:
            if not isinstance(t, dict) or not txt(t.get("title")):
                continue
            decisions = [{"text": txt(x.get("text")), "time": txt(x.get("time"), 5),
                          "state": x.get("state") if x.get("state") in ("current", "reversed", "replaced") else "current",
                          "replaced_by": txt(x.get("replaced_by")), "why": txt(x.get("why"))}
                         for x in t.get("decisions") or [] if isinstance(x, dict) and txt(x.get("text"))]
            topics.append({"title": txt(t["title"], 160), "chats": [c for c in t.get("chats") or [] if c in labels],
                           "status": t.get("status") if t.get("status") in ("new", "updated", "unchanged", "resolved") else "new",
                           "summary": txt(t.get("summary"), 1500), "decisions": decisions,
                           "for_me": lst(t.get("for_me")), "open": lst(t.get("open"))})
        changes = [{"type": c.get("type") if c.get("type") in ("new", "update", "reversed", "resolved") else "update",
                    "topic": txt(c.get("topic"), 160), "text": txt(c.get("text"), 800)}
                   for c in r.get("changes") or [] if isinstance(c, dict) and txt(c.get("text"))]
        return {"headline": txt(r.get("headline"), 400), "changes": changes, "topics": topics}
