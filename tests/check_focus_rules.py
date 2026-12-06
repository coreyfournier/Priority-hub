"""Focus rules found by reviewing a real list: answered chat days, chat names, small chats you're not in, weak
production words, procedural "escalate", old outages, duplicate next steps and group requests, "as soon as possible",
and the AI assessment reading every JSON object in the model's reply."""
import json
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from notesearch.hub import priority as pr_mod
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB, clean_item

T = date.today()
day = lambda n: (T - timedelta(days=n)).isoformat()
db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
db.save_connector("teams-agent", {"type": "push"})
ME, GROUP = "Jordan Lee", ["Jordan Lee", "A One", "B Two", "C Three", "D Four"]


def chat(cid, name, n_days_ago, lines, people):
    body = "\n".join(lines)
    db.upsert("teams-agent", [clean_item({"id": f"{cid}|{day(n_days_ago)}", "kind": "chat", "title": f"{name} ({day(n_days_ago)})",
                                         "body": body, "people": people,
                                         "occurred": f"{day(n_days_ago)}T15:00:00+00:00"})])


# 2. answered on a later day: you wrote in the same chat afterwards
chat("p2c", "Push-to-Card POD", 4, ["16:01 Mo Bell: Jordan Lee could you please confirm this is the space to move to?"], GROUP)
chat("p2c", "Push-to-Card POD", 3, ["09:00 Jordan Lee: moved it, thanks"], GROUP)
# 3. a chat's name isn't urgent wording (and a greeting tag is still a tag)
chat("pce", "Pay Calendar Escalations", 2, ["17:01 Jordan Lee: Sam can you tackle the last one?",
                                             "17:57 Sam Rivera: Hey Jordan, I can take a look."], ["Jordan Lee", "Sam Rivera"])
# 4. a small group chat between two others, you never joined in or were named
chat("mj", "Chat with Mo Bell, Jay Nash", 2, ["14:20 Mo Bell: hi Jay, can you give me access to the DevOps space?",
                                               "14:27 Jay Nash: Is there a ticket already?"], ["Jordan Lee", "Mo Bell", "Jay Nash"])
# ... but the same shape where you did join in still counts
chat("mk", "Chat with Mo Bell, Kim Ray", 1, ["14:24 Jordan Lee: I don't have access to many databases",
                                              "14:25 Kim Ray: can you list which ones you need?"], ["Jordan Lee", "Mo Bell", "Kim Ray"])
# 7. an outage mentioned three days ago
chat("ops", "Ops Room", 3, ["22:00 A One: Have you worked on that ledger incident before?"], GROUP)
# 8b. a request to the whole group on two days: one item
chat("pod", "Risk Pod", 2, ["10:00 B Two: could someone review my PR?"], GROUP)
chat("pod", "Risk Pod", 1, ["10:00 C Three: can anyone look at the flaky test?"], GROUP)

TODOS = [("t1", "Update access requirements doc. It's missing a prod definition."),
         ("t2", "There is an issue in prod with duplicate pay cycles"),
         ("t3", "Reach out to Sam directly to escalate when frustrated"),
         ("t4", "Book the Jira migration as soon as possible")]
STEPS = [("s1", "Get issue tracking into Jira as soon as possible", "Planning", 6),
         ("s2", "Get issue tracking into Jira as soon as possible.", "Planning", 6),
         ("s3", "Get everything into GitHub as soon as possible", "Planning", 6),
         ("s4", "Get all relevant materials into GitHub as soon as possible.", "Kickoff", 5),
         ("s5", "Add BrowserStack and Grafana to the access policy document.", "Access review", 3)]

p = Priorities(db, db.settings, "", "", "http://enricher", "t", [ME, "Jordan"], today=lambda: T)
p._todos = lambda: [{"key": k, "kind": "todo", "title": t, "detail": "", "date": day(1), "due": None, "people": [],
                     "note_id": "", "section_id": "", "url": "", "waiting": False, "text": "", "extra": {}} for k, t in TODOS]
p.next_steps = lambda days=30, mine_only=False: {"items": [
    {"key": k, "text": t, "meeting": m, "date": day(n), "due": None, "note_id": "n", "section_id": "", "url": "", "quote": ""}
    for k, t, m, n in STEPS]}
p._review_activity = lambda: []

items = {i["title"]: i for i in p.list()["items"]}
chats = [t for t in items if "(" in t and t.endswith(")")]
print("\n".join(f"{i['band']} {i['score']:5} {i['title'][:60]:60} {'; '.join(i['reasons'])}" for i in items.values()))

assert not any(t.startswith("Push-to-Card POD") for t in chats), "answered on a later day"
pce = items[f"Pay Calendar Escalations ({day(2)})"]
assert not any("urgent" in r for r in pce["reasons"]), pce["reasons"]
assert f"Chat with Mo Bell, Jay Nash ({day(2)})" not in items, "small chat you weren't part of"
assert f"Chat with Mo Bell, Kim Ray ({day(1)})" in items, "small chat you were part of still counts"
ops = items[f"Ops Room ({day(3)})"]
assert ops["band"] == "P4" and "3 days ago" in ops["reasons"][0], ops
assert [t for t in chats if t.startswith("Risk Pod")] == [f"Risk Pod ({day(1)})"], "one group request item per chat"

def urgent(title):
    return [r for r in items[title]["reasons"] if r.startswith("urgent")]
assert not urgent(TODOS[0][1]), "a doc missing a prod definition isn't a production problem"
assert urgent(TODOS[1][1]) == ["urgent wording: production problem"], urgent(TODOS[1][1])
assert not urgent(TODOS[2][1]), "instructions to escalate aren't an escalation"
assert urgent(TODOS[3][1]) == ["urgent wording: as soon as possible"], urgent(TODOS[3][1])

steps = [i for i in items.values() if i["kind"] == "next_step"]
assert sorted(i["title"] for i in steps) == sorted([STEPS[0][1], STEPS[2][1], STEPS[4][1]]), [i["title"] for i in steps]
gh = items[STEPS[2][1]]
assert gh["extra"]["same_as"] == ["s4"] and "also in Kickoff" in gh["reasons"], gh
p.set_state("s4", {"done": True}, "dup")  # marking a duplicate done clears the merged item
assert STEPS[2][1] not in {i["title"] for i in p.list()["items"]}

# 1. the AI assessment reads every JSON object in the reply (one per item here)
class Resp:
    status_code = 200
    def __init__(self, text): self.text = text
    def json(self): return {"text": self.text}
sent = []
def fake_post(url, headers=None, json=None, timeout=None, trust_env=None):
    import json as j
    sent.append(json)
    n = json["prompt"].count("\n") + 5
    return Resp("\n".join(j.dumps({"n": k, "urgency": 4, "importance": 3, "due": None, "reason": "test"}) for k in range(1, n)))
pr_mod.httpx.post = fake_post
db.update_settings({"priority_ai": True})
listed = p.list()["items"]  # starts the assessment in the background (one batched call)
import time
for _ in range(100):
    with db.lock:
        stored = db.conn.execute("SELECT count(*) FROM priority_ai").fetchone()[0]
    if stored:
        break
    time.sleep(0.05)
assert len(sent) == 1 and stored >= len(listed), (len(sent), stored, len(listed))  # done items are rated too
rated = p.list()["items"]
assert all(any(r.startswith("AI: urgency 4/5, importance 3/5") for r in i["reasons"]) for i in rated if i["kind"] in ("todo", "next_step")), \
    [i["reasons"] for i in rated]
from notesearch.hub.priority import restates
assert restates("Apply APIM configuration details sent by Mark.", "Mark sent me the APIM configuration details. They need to be applied.")
assert not restates("Blocks the card service release; QA is waiting on it.", "Mark sent me the APIM configuration details.")
print("ALL FOCUS RULE CHECKS PASSED")
