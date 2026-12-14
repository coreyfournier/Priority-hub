import sys, tempfile, time
from datetime import date
from pathlib import Path
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB, clean_item

db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
db.update_settings({"my_names": ["Jordan Lee", "Jordan"]})
db.save_connector("teams", {"type": "push"})
def chat(i, lines):
    db.upsert("teams", [clean_item({"id": f"c{i}|2026-12-05", "kind": "chat", "title": f"Chat {i}", "body": "\n".join(lines), "occurred": time.time() - 3600})])
chat(1, ["09:00 Jordan Lee: morning", "09:10 Sam Lee: Jordan can you look at the cutover plan"])   # tagged, no request words
chat(2, ["09:00 Jordan Lee: morning", "09:10 Ann: could you send the deck?"])                    # a request, not tagged
chat(3, ["09:00 Jordan Lee: morning", "09:10 Bob: lunch was great"])                               # neither
pr = Priorities(db, db.settings, "", "", "", "", ["Jordan Lee"], today=lambda: date.today())
items = {i["title"]: i for i in pr._requests()}
assert set(items) == {"Chat 1", "Chat 2"}, items.keys()
assert items["Chat 1"]["extra"]["tagged_by"] == "Sam Lee" and items["Chat 2"]["extra"]["tagged_by"] == ""
listed = {i["title"]: i for i in pr.list()["items"]}
assert "Sam Lee tagged you" in listed["Chat 1"]["reasons"] and listed["Chat 1"]["score"] > listed["Chat 2"]["score"] - 1, listed["Chat 1"]
ctx = pr.context(listed["Chat 1"]["key"])
assert [(l["who"], l["tagged"]) for l in ctx["lines"]] == [("Jordan Lee", False), ("Sam Lee", True)], ctx["lines"]
print("tagged in Focus ok")
# group chats (more than 3 people): only when someone tags you, and judged on the tagging message only
group = ["Jordan Lee", "Ann", "Bob", "Casey", "Riley"]
db.upsert("teams", [clean_item({"id": "g1|2026-12-05", "kind": "chat", "title": "Big group", "people": group, "occurred": time.time() - 3600,
    "body": chr(10).join(["09:00 Jordan Lee: hi", "09:10 Casey: can't make scrum today, PR 23973 is waiting on Riley to re-review"])}),
    clean_item({"id": "g5|2026-12-05", "kind": "chat", "title": "Big group ask", "people": group, "occurred": time.time() - 3600,
    "body": chr(10).join(["09:00 Jordan Lee: hi", "11:51 Pat: Hi all, could you review the account recovery PRs today?"])}),
    clean_item({"id": "g3|2026-12-05", "kind": "chat", "title": "Big group blocker", "people": group, "occurred": time.time() - 3600,
    "body": chr(10).join(["09:00 Jordan Lee: hi", "09:10 Casey: the DevOps connection is blocking PR 23973 today"])}),
    clean_item({"id": "g4|2026-12-05", "kind": "chat", "title": "Big group outage", "people": group, "occurred": time.time() - 3600,
    "body": chr(10).join(["09:00 Jordan Lee: hi", "09:10 Riley: we have an outage on transfers, sev1 opened"])}),
    clean_item({"id": "g2|2026-12-05", "kind": "chat", "title": "Big group tagged", "people": group, "occurred": time.time() - 3600,
    "body": chr(10).join(["09:00 Jordan Lee: hi", "09:05 Ann: outage today, can someone look?", "09:10 Bob: Jordan could you approve the release notes?"])})])
reqs = {i["title"]: i for i in pr._requests()}
assert "Big group" not in reqs, "a group chat that doesn't tag you isn't in Focus"
g = reqs["Big group tagged"]
assert g["extra"]["tagged_by"] == "Bob" and g["text"] == "09:10 Bob: Jordan could you approve the release notes?" and g["detail"] == "From Bob", g
assert "Chat 2" in reqs, "small chats keep their request rule"
listed = {i["title"]: i for i in pr.list()["items"]}
blk, out = listed["Big group blocker"], listed["Big group outage"]
assert blk["band"] == "P4" and blk["reasons"] == ["blocker mentioned in a group chat (not addressed to you)"] and not blk["due"], blk
assert out["band"] == "P1" and out["reasons"] == ["outage reported by Riley in a group chat"] and not out["due"], out
ask = listed["Big group ask"]
assert ask["band"] == "P4" and ask["reasons"] == ["asked of the group, not you (Pat)"] and not ask["due"], ask
assert "someone is waiting on you" not in blk["reasons"] + out["reasons"] + ask["reasons"]
print("group chats ok: nothing -> left out, ask to the group -> P4, blocker -> P4 FYI, outage -> P1")
assert db.settings()["display"] == {"time": "12h", "date": "short", "slash": "on"}
db.update_settings({"display": {"time": "24h"}})
assert db.settings()["display"] == {"time": "24h", "date": "short", "slash": "on"}
for bad in ({"time": "13h"}, {"zone": "x"}, "12h"):
    try:
        db.update_settings({"display": bad}); raise AssertionError(bad)
    except ValueError:
        pass
print("ALL TAG + DISPLAY TESTS PASSED")
