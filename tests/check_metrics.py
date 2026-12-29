"""Time metrics: meetings, chat conversations and PR sittings on one day, with the minutes worked out from the
settings, overlaps not counted twice, work hours, the longest free stretch, a week, and each person's own data.

The day (Monday 2026-11-30, work hours 09:00-17:00):
  09:00-09:30  Risk standup (calendar, accepted)       a chat of yours at 09:10 happens during it
  11:00-12:00  Design review (calendar)                recorded: the transcript runs 42 minutes
  13:00-14:00  Vendor demo (calendar, declined)        never counts
  14:00-14:10  review of someone's PR: 2 comments and an approval
  15:00-15:20  your own PR: opened, then a push
  16:00-16:30  Planning (calendar, no sign you were there)
  19:00        a chat of yours after hours (1 message)
  10:00        a chat you only read
"""
import json
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from notesearch import web
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.day import Day
from notesearch.hub.metrics import Metrics, _transcript_minutes
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB, clean_item

TZ = ZoneInfo("Europe/London")
D = date(2026, 11, 30)
DAY = D.isoformat()
at = lambda hh, mm: datetime(D.year, D.month, D.day, hh, mm, tzinfo=TZ)
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=TZ).timestamp()  # "now" is two days later: the day is over
root = Path(tempfile.mkdtemp())
db = HubDB(root / "hub.db")
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Robin', 0, ?)", (time.time(),))
db.conn.commit()
for c in ("teams-agent", "zoom-agent", "github"):
    db.save_connector(c, {"type": "push"})


def ok(cond, what):
    if not cond:
        raise SystemExit(f"FAILED: {what}")
    print("ok:", what)


def put(connector, user=1, **it):
    db.upsert(connector, [clean_item(it)], user)


def cal(h, m, h2, m2, title, response="accepted"):
    put("teams-agent", id=f"ev-{title}", kind="meeting", title=title, container="Calendar",
        body=f"When: {at(h, m).isoformat()} to {at(h2, m2).isoformat()}", people=["Jordan Lee", "Sam Rivera"],
        occurred=at(h, m).isoformat(),
        metadata={"start": at(h, m).isoformat(), "end": at(h2, m2).isoformat(), "my_response": response})


cal(9, 0, 9, 30, "Risk standup")
cal(11, 0, 12, 0, "Design review")
cal(13, 0, 14, 0, "Vendor demo", response="declined")
cal(16, 0, 16, 30, "Planning")
put("zoom-agent", id="z1|summary", kind="meeting", title="Summary: Design review", container="Zoom AI summary",
    body="We went through the design.", occurred=at(11, 1).isoformat())
put("zoom-agent", id="z1|transcript", kind="transcript", title="Design review", container="Zoom", format="vtt",
    body="WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nSam: hello\n\n00:41:50.000 --> 00:42:00.000\nSam: bye",
    occurred=at(11, 1).isoformat())
put("teams-agent", id=f"pod|{DAY}", kind="chat", title=f"Ledger Pod ({DAY})", container="Teams chat",
    body="09:10 Sam Rivera: did the job run?\n09:11 Jordan Lee: yes\n09:12 Jordan Lee: all green\n"
         "09:14 Jordan Lee: closing it\n19:00 Jordan Lee: one more thing", occurred=at(9, 10).isoformat())
put("teams-agent", id=f"news|{DAY}", kind="chat", title=f"Announcements ({DAY})", container="Teams chat",
    body="10:00 Priya Shah: office closed Friday", occurred=at(10, 0).isoformat())
ev = lambda h, m, who, what, me: {"at": at(h, m).isoformat(), "who": who, "what": what, "me": me}
put("github", id="pr-7", kind="pull_request", title="PR 7: faster ledger export", container="org/ledger",
    occurred=at(14, 30).isoformat(), metadata={"activity": [
        ev(8, 0, "Sam Rivera", "opened", False), ev(14, 0, "Jordan Lee", "comment", True),
        ev(14, 5, "Jordan Lee", "comment", True), ev(14, 5, "Jordan Lee", "vote", True),  # same minute: sorting never compares the events
        ev(14, 30, "Sam Rivera", "push", False)]})
put("github", id="pr-9", kind="pull_request", title="PR 9: retry transfers", container="org/ledger",
    occurred=at(16, 50).isoformat(), metadata={"activity": [
        ev(15, 0, "Jordan Lee", "opened", True), ev(15, 20, "Jordan Lee", "push", True),
        ev(16, 50, "", "merged", False)]})
put("github", id="pr-old", kind="pull_request", title="PR 3: old collector", container="org/ledger",
    occurred=at(12, 30).isoformat())  # no activity recorded: only counted
put("teams-agent", user=2, id=f"other|{DAY}", kind="chat", title=f"Robin's chat ({DAY})", container="Teams chat",
    body="09:00 Robin Park: hello\n09:05 Robin Park: anyone?", occurred=at(9, 0).isoformat())

services = {}


def svc(user):
    if user not in services:
        st = lambda: db.settings(user)
        notes = NoteStore(root / f"notes-{user}", TZ)
        pr = Priorities(db, st, "", "", "", "", ["Jordan Lee"] if user == 1 else ["Robin Park"], user=user)
        day = Day(db, notes, pr, TZ, user=user)
        services[user] = SimpleNamespace(notes=notes, reviews=None, priorities=pr, ask=None, day=day,
                                         metrics=Metrics(db, day, TZ, user=user, now=lambda: NOW))
    return services[user]


pub = Publisher(db, None, root / "pub", notes_for=lambda u: svc(u).notes)
c = TestClient(build_app(db, svc(1).notes, pub, "a" * 40, "i" * 40, for_user=svc))
A = {"Authorization": "Bearer " + "a" * 40}
A2 = {**A, "X-User-Id": "2"}

ok(_transcript_minutes("00:41:50.000 --> 00:42:00.000\nbye") == 42, "a transcript's length is its last cue's end")

r = c.get(f"/metrics/day/{DAY}", headers=A).json()
m, n = r["minutes"], r["counts"]
print(json.dumps(r["blocks"], indent=1)[:1500])
ok(n["meetings"] == 3 and n["meetings_on_calendar"] == 4, "declined meetings never count (3 of 4)")
ok(m["meetings"] == 30 + 42 + 30, "meetings: the calendar's times, or the recording's real length (42 of 60)")
design = next(b for b in r["blocks"] if b["title"] == "Design review")
ok(design["basis"] == "recorded" and design["end"] == "11:42", "a recorded meeting ends when its recording does")
ok(n["conversations"] == 3 and n["conversations_yours"] == 2 and n["replies"] == 4 and n["messages"] == 6,
   "every conversation is counted; time only for the ones you wrote in")
ok(m["chats"] == 6 + 5, "chats: 2 minutes a reply, at least 5 a conversation (3 replies = 6, 1 reply = 5)")
ok(m["during_meetings"] == 6, "the 09:10 chat happened during the standup: reported, not added")
ok(n["prs_reviewed"] == 1 and n["pr_comments"] == 2 and n["pr_votes"] == 1, "PR review: comments and votes counted")
ok(n["prs_opened"] == 1 and n["pushes"] == 1 and n["prs_merged"] == 1, "your PR: opened, pushed and merged")
ok(n["prs_without_activity"] == 1, "a PR without recorded activity is only counted")
ok(m["prs"] == (15 + 2 * 3 + 2) + (15 + 10), "PR minutes: review 15 + 3 a comment + 2 a vote; yours 15 to open + 10 a push")
ok(m["total"] == 30 + 42 + 30 + 23 + 25 + 5, "the day's time is the union: the chat in the standup isn't counted twice")
ok(m["outside_hours"] == 5, "the 19:00 chat is outside work hours")
ok(m["longest_free"] == 138, "longest free stretch in work hours: 11:42 to 14:00")

# the settings change the minutes of days already stored
ok(c.patch("/admin/settings", headers=A, json={"metrics": {"meetings_count": "evidence", "chat_reply_minutes": 10}}).status_code == 200,
   "settings saved")
r = c.get(f"/metrics/day/{DAY}", headers=A).json()
ok(r["counts"]["meetings"] == 2 and r["minutes"]["meetings"] == 72,
   "evidence: Planning (no sign you were there) drops; the standup stays (your chat during it), and the recording")
ok(r["minutes"]["chats"] == 30 + 10 and r["settings"]["chat_reply_minutes"] == 10, "a new estimate applies to past days")
for bad in ({"work_start": "18:00"}, {"week_start": "friday"}, {"chat_min_minutes": -1}, {"meetings": "all"},
            {"work_days": [0]}):
    ok(c.patch("/admin/settings", headers=A, json={"metrics": bad}).status_code == 400, f"refused: {bad}")
ok(c.patch("/admin/settings", headers=A, json={"metrics": {"meetings_count": "all", "chat_reply_minutes": 2}}).status_code == 200,
   "back to the defaults")

# a new item changes the stored day
put("teams-agent", id=f"late|{DAY}", kind="chat", title=f"Late chat ({DAY})", container="Teams chat",
    body="20:00 Jordan Lee: shipped", occurred=at(20, 0).isoformat())
r = c.get(f"/metrics/day/{DAY}", headers=A).json()
ok(r["counts"]["conversations"] == 4 and r["minutes"]["outside_hours"] == 10, "a new chat is picked up (day rebuilt)")
built = db.conn.execute("SELECT built FROM activity_days WHERE user_id = 1 AND day = ?", (DAY,)).fetchone()[0]
c.get(f"/metrics/day/{DAY}", headers=A)
ok(db.conn.execute("SELECT built FROM activity_days WHERE user_id = 1 AND day = ?", (DAY,)).fetchone()[0] == built,
   "and not rebuilt when nothing changed")

# a week: Monday or Sunday first
w = c.get("/metrics/week/2026-12-02", headers=A).json()
ok(w["start"] == "2026-11-30" and w["end"] == "2026-12-06", "the week starts on Monday by default")
ok([x.get("future", False) for x in w["days"]] == [False, False, False, True, True, True, True], "days to come are empty")
ok(w["minutes"]["total"] == r["minutes"]["total"] and w["counts"]["conversations"] == 4, "the week adds its days up")
ok(w["top"][0]["title"] == "Design review", "where the time went, most first")
c.patch("/admin/settings", headers=A, json={"metrics": {"week_start": "sunday"}})
ok(c.get("/metrics/week/2026-12-02", headers=A).json()["start"] == "2026-11-29", "or on Sunday")

# each person's own
r2 = c.get(f"/metrics/day/{DAY}", headers=A2).json()
ok(r2["counts"]["conversations"] == 1 and r2["counts"]["conversations_yours"] == 1 and r2["counts"]["meetings"] == 0,
   "user 2 sees only their own chat")
ok(c.get(f"/metrics/month/{DAY}", headers=A).status_code == 404 and c.get("/metrics/day/2026-13-01", headers=A).status_code == 400,
   "by day or week only, with a real date")
allowed = lambda method, path: any(mm == method and rx.fullmatch(path) for mm, rx in web.HUB_ALLOWED)
ok(allowed("GET", f"metrics/day/{DAY}") and allowed("GET", f"metrics/week/{DAY}"), "the page can ask through the server")
print("ALL METRICS CHECKS PASSED")
