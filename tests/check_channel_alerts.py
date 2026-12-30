"""Teams alert channels: a post counts in Focus only as an alert still firing (one resolved later drops out), one item
per channel, ranked high while fresh; other channel chatter never counts. The channels are filled into the Teams
agent reads them from the hub (/ingest/v1/agent-config) every run, so the prompt never changes with them."""
import tempfile
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities, active_alerts
from notesearch.hub.store import HubDB, clean_item

n_ok = 0


def ok(cond, what, detail=""):
    global n_ok
    assert cond, f"{what}: {detail}"
    n_ok += 1
    print("ok", what)


T = date.today()
day = lambda n: (T - timedelta(days=n)).isoformat()
tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
db.save_connector("teams-agent", {"type": "push"})
ME = "Jordan Lee"


def post(cid, name, n_days_ago, lines, container="Teams channel", people=("Monitor Bot",)):
    db.upsert("teams-agent", [clean_item({"id": f"{cid}|{day(n_days_ago)}", "kind": "chat", "title": f"{name} ({day(n_days_ago)})",
                                         "body": "\n".join(lines), "people": list(people), "container": container,
                                         "occurred": f"{day(n_days_ago)}T15:00:00+00:00"})])


# the parser: fired then resolved drops out; curly and straight quotes; unnamed failures count; chatter doesn't
firing, names = active_alerts([
    "08:00 Monitor Bot: Alert 'Ledger Sync Lag' was fired",
    "  Severity: Sev2",
    "08:05 Monitor Bot: Alert ‘Export Endpoints Failure’ was fired",
    "09:00 Monitor Bot: Alert 'Ledger Sync Lag' was resolved",
    "09:10 Sam Rivera: looking into the export one",
    "09:20 Deploy Bot: Nightly job failed on step 3"])
ok(names == ["Export Endpoints Failure"], "resolved alert drops out, curly quotes read", names)
ok(len(firing) == 2 and "Nightly job failed" in firing[1], "an unnamed failure counts", firing)
ok(active_alerts(["10:00 Sam Rivera: thanks all, see you tomorrow"]) == ([], []), "chatter is not an alert")

# today: one alert still firing (mixed quotes, as Azure Monitor sends them) in an alerts channel
post("alerts", "Alerts - Example", 0, [
    "07:10 Azure Monitor: Alert 'Balance Endpoints Failure’ was fired",
    "  Urgent action required",
    "  Severity: Sev1",
    "07:40 Azure Monitor: Alert 'Queue Depth' was fired",
    "08:15 Azure Monitor: Alert 'Queue Depth' was resolved"])
# yesterday in the same channel: superseded by today's item (one item per channel)
post("alerts", "Alerts - Example", 1, ["06:00 Azure Monitor: Alert 'Old One' was fired"])
# a channel where everything fired was resolved
post("quiet", "Alerts - Quiet", 0, ["07:00 Azure Monitor: Alert 'Disk Space' was fired",
                                    "07:30 Azure Monitor: Alert 'Disk Space' was resolved"])
# a channel with a request in it (not an alert): channels only ever give alerts
post("talk", "Platform Announcements", 0, ["10:00 Sam Rivera: can you all please review the new runbook?"])
# an alert you already answered in the channel
post("handled", "Alerts - Handled", 0, ["07:00 Azure Monitor: Alert 'Cache Miss Rate' was fired",
                                        "07:20 Jordan Lee: on it, failing over now"])
# an old alert (three days ago) ranks low
post("old", "Alerts - Old", 3, ["07:00 Azure Monitor: Alert 'Cert Expiry' was fired"])
# the same request in a small group chat still counts as before (chats are unchanged)
post("dm", "Chat with Sam Rivera", 0, ["10:00 Sam Rivera: can you review the runbook?"], container="Teams chat",
     people=(ME, "Sam Rivera"))

p = Priorities(db, db.settings, "", "", "http://enricher", "t", [ME, "Jordan"], today=lambda: T)
items = p.list()["items"]
by = {i["title"]: i for i in items}
alert = [i for i in items if "Balance Endpoints Failure" in i["title"]]
ok(len(alert) == 1 and alert[0]["title"] == "Alert: Balance Endpoints Failure · Alerts - Example", "fired alert in Focus, titled by the alert",
   [i["title"] for i in items])
a = alert[0]
ok(a["band"] == "P1" and a["reasons"] == ["1 alert firing in the Alerts - Example channel"], "ranked high while fresh", (a["band"], a["reasons"]))
ok(a["detail"] == "Alerts - Example · from Azure Monitor" and a["extra"]["alerts"] == ["Balance Endpoints Failure"], "detail and names", a)
ok(not any("Old One" in t or "Queue Depth" in t for t in by), "one item per channel (latest day); resolved alert not named")
ok(not any("Alerts - Quiet" in t for t in by), "all resolved: no item")
ok(not any("Platform Announcements" in t for t in by), "a request in a channel is not an alert")
ok(not any("Alerts - Handled" in t for t in by), "an alert you answered in the channel drops out")
old = [i for i in items if "Cert Expiry" in i["title"]]
ok(old and old[0]["band"] in ("P3", "P4") and "3 days ago" in old[0]["reasons"][0], "an old alert ranks low", old and (old[0]["band"], old[0]["reasons"]))
ok(any(t.startswith("Chat with Sam Rivera") for t in by), "chats unchanged", list(by))

# the setting: validated, and filled into the Teams agent's prompt
for bad in (["has \"quotes\""], ["{TIME_ZONE}"], "Alerts", [""], ["x" * 81]):
    try:
        db.update_settings({"teams_channels": bad}); raise SystemExit(f"accepted {bad!r}")
    except ValueError:
        pass
ok(True, "bad channel names refused")
pub = Publisher(db, None, tmp / "pub"); pub.notes = NoteStore(tmp / "notes", ZoneInfo("Europe/London"), on_change=pub.notes_changed)
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40)); A = {"Authorization": "Bearer " + "a" * 40}
teams = lambda r: next(x for x in r["agents"] if x["id"] == "teams")
I = {"Authorization": "Bearer " + "i" * 40}
r = c.get("/admin/agents", headers=A).json()
before = teams(r)["prompt"]
ok("{HUB_URL}/ingest/v1/agent-config" in before and r["teams_channels"] == [], "the prompt reads the list from the hub")
ok(c.get("/ingest/v1/agent-config", headers=I).json() == {"teams_channels": []}, "no channels yet")
ok(c.get("/ingest/v1/agent-config", headers=A).status_code == 401, "agent config needs the collectors' token")
ok(c.patch("/admin/settings", headers=A, json={"teams_channels": ["Alerts - Example", " Alerts - Other "]}).status_code == 200, "saved")
ok(c.get("/ingest/v1/agent-config", headers=I).json() == {"teams_channels": ["Alerts - Example", "Alerts - Other"]},
   "the agent gets the new list")
r = c.get("/admin/agents", headers=A).json()
ok(teams(r)["prompt"] == before and r["teams_channels"] == ["Alerts - Example", "Alerts - Other"],
   "the prompt doesn't change with the list; the page shows it")
print(f"{n_ok} checks: ALL CHANNEL ALERT CHECKS PASSED")
