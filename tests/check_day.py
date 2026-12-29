"""The Day page: calendar events with their recorded meetings matched, everything else of the day in time order, and
the daily note's per-meeting sections (created on first write, saved one at a time, conflicts refused)."""
import json
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app
from notesearch.hub.day import Day
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB, clean_item
from notesearch import web

TZ = ZoneInfo("Europe/London")
D = date(2026, 12, 7)
DAY = D.isoformat()
at = lambda hh, mm: datetime(D.year, D.month, D.day, hh, mm, tzinfo=TZ)
root = Path(tempfile.mkdtemp())
db = HubDB(root / "hub.db")
for c in ("teams-agent", "zoom-agent", "mail", "ado"):
    db.save_connector(c, {"type": "push"})


def put(connector, **it):
    db.upsert(connector, [clean_item(it)])


cal = lambda h, m, h2, m2, title, **meta: put("teams-agent", id=f"ev-{title}", kind="meeting", title=title, container="Calendar",
                                               body=f"When: {at(h, m).isoformat()} to {at(h2, m2).isoformat()}\nOrganizer: Priya",
                                               people=["Jordan Lee", "Priya Shah"], occurred=at(h, m).isoformat(),
                                               metadata={"start": at(h, m).isoformat(), "end": at(h2, m2).isoformat(),
                                                         "join_url": "https://zoom.us/j/1", **meta})
cal(9, 0, 9, 30, "Risk standup")
cal(14, 0, 15, 0, "Access issues review")
cal(16, 0, 16, 30, "Cancelled sync", cancelled=True)
for n in (1, 2):  # the same event sent again under another id (an agent whose event ids aren't stable): shown once
    put("teams-agent", id=f"ev-risk-copy{n}", kind="meeting", title="Risk standup", container="Calendar",
        body=f"When: {at(9, 0).isoformat()} to {at(9, 30).isoformat()}", occurred=at(9, 0).isoformat(),
        metadata={"start": at(9, 0).isoformat(), "end": at(9, 30).isoformat(), "join_url": "https://zoom.us/j/1"})
put("zoom-agent", id="z1|summary", kind="meeting", title="Summary: Access Issues", container="Zoom AI summary",
    body="Sam explained the PIM groups. Next steps: Jordan to file a ticket.", occurred=at(14, 2).isoformat())
put("zoom-agent", id="z1|transcript", kind="transcript", title="Access Issues", container="Zoom", format="vtt",
    body="WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nSam: hello", occurred=at(14, 2).isoformat())
put("zoom-agent", id="z2|summary", kind="meeting", title="Summary: Quick call with Dana", container="Zoom AI summary",
    body="Dana asked about the release.", occurred=at(11, 15).isoformat())
put("teams-agent", id=f"chat1|{DAY}", kind="chat", title=f"Chat with Dana ({DAY})", container="Teams chat",
    body="10:05 Dana Fox: can you look?\n10:07 Jordan Lee: yes\n10:30 Dana Fox: thanks", people=["Jordan Lee", "Dana Fox"],
    occurred=at(10, 5).isoformat())
put("mail", id="m1", kind="email", title="Budget approval", body="From: Priya Shah\nTo: Jordan Lee\n\nPlease approve.",
    occurred=at(8, 40).isoformat())
put("ado", id="pr1", kind="pull_request", title="PR 12: fix retries", container="Payments", occurred=at(13, 0).isoformat())
put("mail", id="old", kind="email", title="Yesterday's email", body="From: X\n\nhi", occurred=(at(8, 0) - timedelta(days=1)).isoformat())

notes = NoteStore(root / "notes", TZ)
pr = Priorities(db, db.settings, "", "", "", "", ["Jordan Lee"], today=lambda: D)
pr.next_steps = lambda days=30, mine_only=False: {"items": [
    {"key": "s1", "text": "File a ticket for PIM access", "meeting": "Summary: Access Issues", "date": DAY, "owner": "Jordan",
     "mine": True, "due": None, "note_id": "zoom-agent:abc", "section_id": "zoom-agent:abc/intro~1",
     "quote": "I'll file that ticket today."}]}
pr.set_state("item:x", {"done": True}, "Reply to Dana")
pr.add_note("item:x", "Replied with the release date", "Reply to Dana")
pr.set_state("item:y", {"duplicate": True}, "Reply to Dana again")  # closed as a duplicate: not work done that day
with db.lock:  # as if done and noted that afternoon
    db.conn.execute("UPDATE priority_state SET done_at = ? WHERE key IN ('item:x', 'item:y')", (at(16, 45).timestamp(),))
    db.conn.execute("UPDATE priority_notes SET created = ? WHERE key = 'item:x'", (at(16, 44).timestamp(),))
    db.conn.commit()
dayp = Day(db, notes, pr, TZ)  # no search server here: Note Station notes are left out
pub = Publisher(db, None, root / "pub")
pub.notes = notes
c = TestClient(build_app(db, notes, pub, "a" * 40, "i" * 40, priorities=pr, day=dayp))
A = {"Authorization": "Bearer " + "a" * 40}

r = c.get(f"/day/{DAY}", headers=A).json()
types = [(e["type"], e.get("time"), e["title"][:22]) for e in r["timeline"]]
print("\n".join(f"  {t}" for t in types))
titles = [e["title"] for e in r["timeline"]]
assert "Cancelled sync" not in titles and "Yesterday's email" not in titles, titles
ev = {e["title"]: e for e in r["timeline"] if e["type"] == "event"}
assert sum(1 for e in r["timeline"] if e["type"] == "event" and e["title"] == "Risk standup") == 1, "a calendar event sent three times shows once"
acc = ev["Access issues review"]
assert len(acc["recordings"]) == 1, acc["recordings"]
rec = acc["recordings"][0]
assert rec["summary_id"] == "zoom-agent:" + rec["summary_id"].split(":")[1] and rec["transcript_id"] and "PIM" in rec["summary"], rec
assert rec["next_steps"] and rec["next_steps"][0]["text"] == "File a ticket for PIM access", rec
assert rec["next_steps"][0]["section_id"] == "zoom-agent:abc/intro~1" and rec["next_steps"][0]["quote"].startswith("I'll file"), "where it was said"
assert ev["Risk standup"]["recordings"] == [] and ev["Risk standup"]["join_url"] == "https://zoom.us/j/1"
unplanned = [e for e in r["timeline"] if e["type"] == "recording"]
assert len(unplanned) == 1 and unplanned[0]["title"] == "Quick call with Dana" and unplanned[0]["time"] == "11:15", unplanned
chat = next(e for e in r["timeline"] if e["type"] == "chat")
assert chat["title"] == "Chat with Dana" and chat["time"] == "10:05" and chat["detail"] == "3 messages, 1 yours", chat
assert [e["time"] for e in r["timeline"] if e.get("time")] == sorted(e["time"] for e in r["timeline"] if e.get("time")), "in time order"
kinds = {e["type"] for e in r["timeline"]}
assert {"event", "recording", "chat", "email", "pull_request", "done", "action"} <= kinds, kinds
assert [e["title"] for e in r["timeline"] if e["type"] == "done"] == ["Reply to Dana"], "a duplicate isn't logged as done"
assert r["daily_note"] is None and r["counts"]["events"] == 2 and r["counts"]["recordings"] == 2, r["counts"]

# notes on a meeting: the daily note is made on the first write, with a section per meeting
key = acc["key"]
s1 = c.put(f"/day/{DAY}/section", headers=A, json={"key": key, "heading": acc["heading"], "text": "Agreed to use PIM.", "base_text": ""}).json()
assert s1["heading"] == "14:00 · Access issues review", s1
c.put(f"/day/{DAY}/section", headers=A, json={"key": "Day notes", "heading": "Day notes", "text": "Focus on access.", "base_text": ""})
c.put(f"/day/{DAY}/section", headers=A, json={"key": ev["Risk standup"]["key"], "heading": ev["Risk standup"]["heading"],
                                             "text": "Nothing new.", "base_text": ""})
r = c.get(f"/day/{DAY}", headers=A).json()
note = notes.get(r["daily_note"]["id"])
print(note["body"])
assert note["title"] == "Daily 12/7/26" and note["notebook"] == "Daily Notes" and note["day"] == DAY, note
assert note["body"].index("## Day notes") < note["body"].index("## 09:00 · Risk standup") < note["body"].index("## 14:00 · Access issues review")
assert r["day_notes"] == "Focus on access." and {e["title"]: e for e in r["timeline"] if e["type"] == "event"}["Access issues review"]["notes"] == "Agreed to use PIM."

# changed elsewhere since it was opened: refused with the current text
x = c.put(f"/day/{DAY}/section", headers=A, json={"key": key, "heading": acc["heading"], "text": "Mine", "base_text": ""})
assert x.status_code == 409 and x.json()["current"] == "Agreed to use PIM.", x.json()
ok = c.put(f"/day/{DAY}/section", headers=A, json={"key": key, "heading": acc["heading"], "text": "Agreed to use PIM.\nTicket filed.",
                                                  "base_text": "Agreed to use PIM."})
assert ok.status_code == 200

# the meeting moved: its section follows (renamed), and other sections are untouched
put("teams-agent", id="ev-Access issues review", kind="meeting", title="Access issues review", container="Calendar", body="",
    occurred=at(15, 0).isoformat(), metadata={"start": at(15, 0).isoformat(), "end": at(16, 0).isoformat()})
r = c.get(f"/day/{DAY}", headers=A).json()
moved = {e["title"]: e for e in r["timeline"] if e["type"] == "event"}["Access issues review"]
assert moved["notes"].endswith("Ticket filed.") and moved["heading"] == "14:00 · Access issues review", moved
c.put(f"/day/{DAY}/section", headers=A, json={"key": key, "heading": "15:00 · Access issues review", "text": moved["notes"] + "\nMoved.",
                                             "base_text": moved["notes"]})
body = notes.get(r["daily_note"]["id"])["body"]
assert "## 15:00 · Access issues review" in body and "## 14:00" not in body and "Nothing new." in body, body

# a section of your own at a time (no event): shown on the timeline
c.put(f"/day/{DAY}/section", headers=A, json={"key": "section:17:30 · Call with Sam", "heading": "17:30 · Call with Sam", "text": "Talked budgets", "base_text": ""})
own = [e for e in c.get(f"/day/{DAY}", headers=A).json()["timeline"] if e["type"] == "section"]
assert own and own[0]["time"] == "17:30" and own[0]["notes"] == "Talked budgets", own

# linking by hand: a chat into a meeting, the unplanned call onto your own note, a matched recording detached
r = c.get(f"/day/{DAY}", headers=A).json()
tl = {(e["type"], e["title"]): e for e in r["timeline"]}
chat = tl[("chat", "Chat with Dana")]
standup = tl[("event", "Risk standup")]
call = tl[("recording", "Quick call with Dana")]
assert {t["label"] for t in r["targets"]} >= {"09:00 · Risk standup", "17:30 · Call with Sam"}, r["targets"]
assert c.put(f"/day/{DAY}/link", headers=A, json={"item_id": chat["item_id"], "target": standup["key"]}).status_code == 200
assert c.put(f"/day/{DAY}/link", headers=A, json={"item_id": call["recordings"][0]["item_ids"][0], "target": "section:17:30 · Call with Sam"}).status_code == 200
# the meeting moved to 15:00, so its 14:02 recording no longer matches by time: put it there by hand
stray = tl[("recording", "Access Issues")]
assert c.put(f"/day/{DAY}/link", headers=A, json={"item_id": stray["recordings"][0]["item_ids"][0], "target": tl[("event", "Access issues review")]["key"]}).status_code == 200
r = c.get(f"/day/{DAY}", headers=A).json()
tl = {(e["type"], e["title"]): e for e in r["timeline"]}
assert ("chat", "Chat with Dana") not in tl and [x["title"] for x in tl[("event", "Risk standup")]["linked"]] == ["Chat with Dana"]
assert ("recording", "Quick call with Dana") not in tl and tl[("section", "Call with Sam")]["recordings"][0]["linked_by_hand"]
acc = tl[("event", "Access issues review")]
assert ("recording", "Access Issues") not in tl and acc["recordings"][0]["linked_by_hand"] and acc["recordings"][0]["next_steps"], acc
# detach it ("none"): on its own again, and not matched automatically either
c.put(f"/day/{DAY}/link", headers=A, json={"item_id": stray["recordings"][0]["item_ids"][0], "target": "none"})
tl = {(e["type"], e["title"]): e for e in c.get(f"/day/{DAY}", headers=A).json()["timeline"]}
assert acc["key"] and tl[("event", "Access issues review")]["recordings"] == [] and ("recording", "Access Issues") in tl
assert c.put(f"/day/{DAY}/link", headers=A, json={"item_id": "nope", "target": "x"}).status_code == 404
# undo the chat's link: back on the timeline
c.put(f"/day/{DAY}/link", headers=A, json={"item_id": chat["item_id"], "target": ""})
tl = {(e["type"], e["title"]): e for e in c.get(f"/day/{DAY}", headers=A).json()["timeline"]}
assert ("chat", "Chat with Dana") in tl and tl[("event", "Risk standup")]["linked"] == []

allowed = lambda m, path: any(mm == m and rx.fullmatch(path) for mm, rx in web.HUB_ALLOWED)
assert allowed("GET", f"day/{DAY}") and allowed("PUT", f"day/{DAY}/section") and allowed("PUT", f"day/{DAY}/link") and not allowed("DELETE", f"day/{DAY}/section")
assert c.get("/day/not-a-day", headers=A).status_code == 400
# a chat busy in the morning and again in the evening: one entry per conversation (a gap of chat_gap_minutes)
put("teams-agent", id=f"pod|{DAY}", kind="chat", title=f"Ledger Pod ({DAY})", container="Teams chat",
    body="08:35 Sam Rivera: standup notes\n08:50 Jordan Lee: thanks\n21:10 Priya Shah: deploy is stuck\n21:15 Sam Rivera: looking",
    people=["Sam Rivera"], occurred=at(8, 35).isoformat())
day_of = lambda: [e for e in c.get(f"/day/{DAY}", headers=A).json()["timeline"] if e.get("title") == "Ledger Pod"]
pod = day_of()
assert [(e["time"], e["until"], e["detail"]) for e in pod] == [("08:35", "08:50", "2 messages, 1 yours"),
                                                              ("21:10", "21:15", "2 messages")], pod
assert c.get(f"/day/{DAY}", headers=A).json()["counts"]["chats"] == 2, "chats are counted once, however many conversations"
assert c.patch("/admin/settings", headers=A, json={"chat_gap_minutes": 1440}).status_code == 200
assert [(e["time"], e["until"]) for e in day_of()] == [("08:35", "21:15")], "a longer gap: one conversation"
assert c.patch("/admin/settings", headers=A, json={"chat_gap_minutes": 0}).status_code == 400
assert c.get("/me", headers=A).json()["chat_gap_minutes"] == 1440

print("ALL DAY CHECKS PASSED")
