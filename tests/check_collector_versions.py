"""The hub knows whether a collector on another computer, and each agent prompt installed with it, is up to date: the
collector reports its package's version and its prompts' fingerprints at every check-in, and Settings and the MCP
tools compare them with what the hub offers now."""
import tempfile
from pathlib import Path

from starlette.testclient import TestClient

from notesearch import collector_package
from notesearch.hub import agents as agent_docs
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB


def ok(cond, what):
    assert cond, what
    print("ok -", what)


root = Path(tempfile.mkdtemp())
db = HubDB(root / "hub.db")
notes = NoteStore(root / "notes", None)
c = TestClient(build_app(db, notes, Publisher(db, None, root / "pub"), "a" * 40, "i" * 40))
A, I = {"Authorization": "Bearer " + "a" * 40}, {"Authorization": "Bearer " + "i" * 40}
current = collector_package.current_version()
fp = {a["id"]: a["fingerprint"] for a in agent_docs.load()}
ok(len(current) == 12 and fp.get("teams") and len(fp["teams"]) == 12, "the package and each agent's prompt have a version")
ok(collector_package.prompt_fingerprint("a prompt\r\nline two\n\n") == collector_package.prompt_fingerprint("a prompt\nline two"),
   "a prompt's fingerprint ignores line endings and trailing space (PowerShell works out the same)")

def checkin(name, version, prompts=""):
    r = c.get("/ingest/v1/config", headers=I, params={"collector": name, "version": version, "prompts": prompts, "platform": "Windows 11"})
    assert r.status_code == 200, r.text

checkin("work-pc", "0123456789ab", f"teams=000000000000,zoom={fp['zoom']}")
checkin("laptop", current, f"teams={fp['teams']},artifacts=unknown")
checkin("fresh", current, f"teams={fp['teams']}")
checkin("nas", "2")
checkin("old-pc", "1")
r = c.get("/admin/agents", headers=A).json()
st = {x["name"]: x for x in r["collectors"]}
ok(r["package_version"] == current, "the hub says which package version it offers")
w = st["work-pc"]
ok(w["package"] == "outdated" and w["installed_version"] == "0123456789ab" and w["update_needed"], "an older package is behind")
ok(w["prompts"] == {"teams": "outdated", "zoom": "current"}, "each installed prompt: current or outdated")
ok("download the new one" in w["summary"] and "teams" in w["summary"] and "update-prompts.cmd" in w["summary"], w["summary"])
ok(st["laptop"]["package"] == "current" and st["laptop"]["prompts"]["artifacts"] == "unknown" and st["laptop"]["update_needed"],
   "a prompt installed before fingerprints were saved needs updating")
ok(not st["fresh"]["update_needed"] and st["fresh"]["summary"].endswith("(up to date)"), st["fresh"]["summary"])
ok(st["nas"]["package"] == "not a package" and not st["nas"]["update_needed"], "the hub's own collector isn't a package")
ok(st["old-pc"]["package"] == "outdated" and st["old-pc"]["update_needed"] and "from before versions" in st["old-pc"]["summary"],
   "a collector from before versions were kept is behind")
s = c.get("/admin", headers=A).json()
ok({x["name"]: x["status"]["update_needed"] for x in s["collectors"]} == {"work-pc": True, "laptop": True, "fresh": False, "nas": False, "old-pc": True},
   "Settings shows which collectors need an update")
checkin("work-pc", current, f"teams={fp['teams']},zoom={fp['zoom']}")
ok(not {x["name"]: x for x in c.get("/admin/agents", headers=A).json()["collectors"]}["work-pc"]["update_needed"],
   "after updating, its next check-in says it's up to date")
print("ALL COLLECTOR VERSION CHECKS PASSED")
