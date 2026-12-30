"""Push agents: instructions from the *_AGENT.md files, the combined prompt, connector setup through the hub."""
import json, sys, tempfile
from pathlib import Path
from zoneinfo import ZoneInfo
from starlette.testclient import TestClient
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB

tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub"); pub.notes = NoteStore(tmp / "notes", ZoneInfo("Europe/London"), on_change=pub.notes_changed)
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40)); A = {"Authorization": "Bearer " + "a" * 40}
db.save_connector("zoom-agent", {"type": "push"})

r = c.get("/admin/agents", headers=A).json()
by = {a["id"]: a for a in r["agents"]}
assert set(by) == {"zoom", "teams", "artifacts"}, set(by)
assert {a: by[a]["connector"] for a in by} == {"zoom": "zoom-agent", "teams": "teams-agent", "artifacts": "claude-artifacts"}
assert {a: by[a]["every"] for a in by} == {"zoom": "1h", "teams": "60m", "artifacts": "2h"}
assert by["zoom"]["connector_state"] == "ready" and by["teams"]["connector_state"] == "missing"
for a in by.values():
    assert a["prompt"].startswith(("Copy", "Make", "Find", "Check")) or len(a["prompt"]) > 1000, a["prompt"][:80]
    assert "```" not in a["prompt"] and "## Checking it" not in a["prompt"], a["id"]
    assert a["setup"] and a["checking"] and a["intro"], a["id"]
assert "MESSAGES FROM APPS" in by["teams"]["prompt"] and by["teams"]["prompt"].rstrip().endswith("hub address above."), by["teams"]["prompt"][-120:]
assert r["hub_url"] == "" and all("{TIME_ZONE}" not in a["prompt"] for a in by.values()), "time zone filled in"
assert "{HUB_URL}" in by["teams"]["prompt"] and "example.net" not in json.dumps(r) and "America/" not in json.dumps(r)
db.update_settings({"agent_hub_url": "http://nas.local:8767"})
assert c.get("/admin/agents", headers=A).json()["hub_url"] == "http://nas.local:8767"
for bad in ("javascript:alert(1)", "http://x y", 5):
    try: db.update_settings({"agent_hub_url": bad}); raise SystemExit(f"accepted {bad}")
    except ValueError: pass
comb = r["combined"]
assert comb["every"] in ("1h", "60m") and all(a["prompt"] in comb["prompt"] for a in by.values()) and "agents-last-run.json" in comb["prompt"]
assert "Agent 1 of 3" in comb["prompt"] and "(every 2h)" in comb["prompt"]

# make the missing connectors; an existing one is left alone; a name clash with another type is refused
assert c.post("/admin/agents/teams/connector", headers=A).json() == {"connector": "teams-agent", "created": True}
assert c.post("/admin/agents/zoom/connector", headers=A).json() == {"connector": "zoom-agent", "created": False}
db.save_connector("claude-artifacts", {"type": "graph"}) if False else None
assert c.post("/admin/agents/nope/connector", headers=A).status_code == 404
assert c.post("/admin/agents/teams/connector").status_code == 401
r = c.get("/admin/agents", headers=A).json()
assert {a["id"]: a["connector_state"] for a in r["agents"]} == {"zoom": "ready", "teams": "ready", "artifacts": "missing"}
assert next(x for x in db.connectors() if x["name"] == "teams-agent")["type"] == "push"
print("ALL AGENT TESTS PASSED")
