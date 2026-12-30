"""Organizations: who manages them, where a connector's repositories go, and who sees an organization's code.

1. The first organization is the owner's, with the owner as its admin. A hub admin makes organizations and people;
   an organization's admins manage its members; a member can't; an organization keeps an admin.
2. A source-control connector collects for the organization its "organization" setting names, and for nothing when
   none is set (no default, so code never lands where nobody chose); saving one needs an organization the person is
   in; connectors from before are pinned once to where they collected. Its repositories go there, and only that
   organization's admins change them.
3. The hub publishes access.json (organizations and members); the search server's scopes come from it.
4. Code search: a person in two organizations sees both organizations' code, each result saying whose; the same
   repository in both is told apart, and reading a file that is in both asks which; someone in neither sees nothing.
"""
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HUB_PUBLISHED_DIR=str(ROOT / "pub"), CODE_LOCAL_DIR=str(ROOT / "local"))
os.environ.pop("PRIORITYHUB_MODULES", None)

from starlette.testclient import TestClient  # noqa: E402

from notesearch import access, modules  # noqa: E402
from notesearch.core import QueryError  # noqa: E402
from notesearch.hub.app import Publisher, build_app, start_modules  # noqa: E402
from notesearch.hub.repositories import open_repositories  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.modules.code import search as codesearch  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


db = HubDB(ROOT / "hub" / "hub.db")
repos = open_repositories(db)
pub = Publisher(db, None, ROOT / "pub", repos, modules=modules.enabled())
pub.hub = start_modules(pub.modules, ROOT / "hub", db, repos, pub)
store = modules.get("code").hub.store
client = TestClient(build_app(db, None, pub, "a" * 40, "i" * 40))
H = lambda user: {"Authorization": "Bearer " + "a" * 40, "X-User-Id": str(user)}
INGEST = {"Authorization": "Bearer " + "i" * 40}

# ------------------------------------------------------------------ 1. managing organizations

orgs = client.get("/admin/orgs", headers=H(1)).json()
ok([(o["id"], [(m["user"], m["role"]) for m in o["members"]]) for o in orgs["orgs"]] == [(1, [(1, "admin")])],
   "the first organization is the owner's, with the owner as its admin", orgs)
sam = client.post("/admin/users", headers=H(1), json={"name": "Sam Rivera"}).json()["id"]
priya = client.post("/admin/users", headers=H(1), json={"name": "Priya Shah"}).json()["id"]
ok(client.post("/admin/users", headers=H(sam), json={"name": "X"}).status_code == 403, "only a hub admin adds people")
contoso = client.post("/admin/orgs", headers=H(1), json={"name": "Contoso"}).json()["id"]
ok(client.post("/admin/orgs", headers=H(sam), json={"name": "Mine"}).status_code == 403,
   "only a hub admin makes organizations")
ok(client.put(f"/admin/orgs/{contoso}/members/{sam}", headers=H(1), json={"role": "admin"}).status_code == 200,
   "the hub admin adds an admin")
ok(client.put(f"/admin/orgs/{contoso}/members/{priya}", headers=H(sam), json={"role": "member"}).status_code == 200,
   "an organization's admin adds a member")
ok(client.put(f"/admin/orgs/1/members/{priya}", headers=H(sam), json={"role": "member"}).status_code == 403,
   "but not to an organization they don't manage")
ok(client.put(f"/admin/orgs/{contoso}/members/{sam}", headers=H(priya), json={"role": "member"}).status_code == 403,
   "a member can't change members")
ok(client.patch(f"/admin/orgs/{contoso}", headers=H(priya), json={"name": "Mine"}).status_code == 403,
   "or rename it")
ok(client.delete(f"/admin/orgs/{contoso}/members/1", headers=H(1)).status_code == 200,
   "the hub admin, who made it (and so was its admin), steps out")
ok(client.delete(f"/admin/orgs/{contoso}/members/{sam}", headers=H(sam)).status_code == 400,
   "an organization keeps an admin")
ok(client.put(f"/admin/orgs/1/members/{priya}", headers=H(1), json={"role": "member"}).status_code == 200,
   "Priya is in both organizations")
seen = client.get("/admin/orgs", headers=H(priya)).json()
ok(sorted(o["id"] for o in seen["orgs"]) == [1, contoso] and not any(o["admin"] for o in seen["orgs"]),
   "a member sees their organizations, managing none", seen)
ok([o["id"] for o in client.get("/admin/orgs", headers=H(sam)).json()["orgs"]] == [contoso], "Sam sees only Contoso")

# ------------------------------------------------------------------ 2. connectors collect for an organization

db.save_connector("gh", {"type": "github"}, 1)  # as from before the organization had to be chosen
db.save_connector("gh", {"type": "github", "settings": {"organization": contoso}}, sam)
app_repo = {"key": "github:acme/app", "full_name": "acme/app", "name": "app"}
r = client.post("/ingest/v1/repos", headers=INGEST, json={"connector": "gh", "repos": [app_repo]})  # the owner's
ok(r.status_code == 403 and "organization" in r.json()["error"] and repos.repo("github:acme/app", 1) is None,
   "a connector with no organization collects nothing (no default)", r.text)
ok(client.get("/ingest/v1/config?collector=nas", headers=INGEST).json()["connectors"][0]["selected_repos"] == [],
   "and its collector is given no repositories")
from notesearch.hub.repositories import pin_connector_orgs  # noqa: E402

ok(pin_connector_orgs(db) == 1 and pin_connector_orgs(db) == 0, "connectors from before are pinned once")
ok(next(c for c in db.connectors(1) if c["name"] == "gh")["settings"]["organization"] == 1,
   "to the organization they collected for")
client.post("/ingest/v1/repos", headers=INGEST, json={"connector": "gh", "repos": [app_repo]})
ok(repos.repo("github:acme/app", 1) is not None, "the owner's connector, once set: its organization")
put = lambda user, name, body: client.put(f"/admin/connectors/{name}", headers=H(user), json=body)
r = put(sam, "gh2", {"type": "github"})
ok(r.status_code == 400 and "organization" in r.json()["error"], "saving a code connector needs an organization", r.text)
ok(put(sam, "gh2", {"type": "github", "settings": {"organization": 1}}).status_code == 400,
   "and one the person is in (Sam isn't in the first)")
ok(put(sam, "gh2", {"type": "github", "settings": {"organization": contoso}}).status_code == 200, "Contoso, his: saved")
ok(put(sam, "gh2", {"enabled": False}).status_code == 200, "a later change keeps the organization already set")
ok(put(sam, "zm", {"type": "zoom"}).status_code == 200, "other connectors need none")
# Sam's connector, through a token of his own (ingest permission)
from notesearch.hub.tokens import Tokens  # noqa: E402

_, token = Tokens(db).create(sam, "collector", ["ingest"])
sams = {"Authorization": f"Bearer {token}"}
ok(client.post("/ingest/v1/repos", headers=sams, json={"connector": "gh", "repos": [app_repo]}).status_code == 200,
   "Sam's collector lists his repositories")
ok(repos.repo("github:acme/app", contoso)["connector_user"] == sam, "Sam's connector: Contoso, as its setting says")
ok(client.patch("/admin/repos", headers=H(priya), json={"org": contoso, "keys": ["github:acme/app"],
                                                         "changes": {"searchable": True}}).status_code == 403,
   "a member can't choose an organization's repositories")
ok(client.patch("/admin/repos", headers=H(sam), json={"keys": ["github:acme/app"],
                                                       "changes": {"searchable": True}}).status_code == 200,
   "its admin can (the organization worked out from the one they manage)")
client.patch("/admin/repos", headers=H(1), json={"org": 1, "keys": ["github:acme/app"], "changes": {"searchable": True}})
cfg = client.get("/ingest/v1/config?collector=nas", headers=sams).json()["connectors"]
ok(cfg[0]["selected_repos"] == ["github:acme/app"] and [r["key"] for r in cfg[0]["code_repos"]] == ["github:acme/app"],
   "Sam's collector gets Contoso's chosen repositories and their code to fetch", cfg)
listed = client.get("/admin/repos", headers=H(priya)).json()
ok(sorted((r["org"], r["org_name"], r["can_edit"], r["mine"]) for r in listed["repos"])
   == [(1, "My organization", False, False), (contoso, "Contoso", False, False)],
   "Priya sees both organizations' repositories, changing neither", listed)

# Sam's code, and the owner's, of the same repository
for org, user, content in ((contoso, sam, "def contosoOnly(): pass\nsharedName = 2\n"),
                           (1, 1, "def ownersOnly(): pass\nsharedName = 1\n")):
    s = store.begin(org, "gh", "github:acme/app", "c1", user)
    store.add_files(s, [{"path": "app.py", "language": "Python", "content": content}], user)
    store.end(s, "", user)
ok(store.index_ready.wait(60), "the index is ready")

# ------------------------------------------------------------------ 3. the access file

pub._publish_access()
modules.get("code").hub_publish(pub.out)
doc = json.loads((ROOT / "pub" / access.ACCESS_FILE).read_text())
ok(sorted(map(tuple, doc["members"])) == sorted([(1, 1, "admin"), (contoso, sam, "admin"), (contoso, priya, "member"),
                                                 (1, priya, "member")]), "access.json carries the members", doc)
ok(access.scope(priya).orgs == (1, contoso) and access.scope(sam).orgs == (contoso,), "scopes come from it")
ok(access.scope(1).manages(contoso), "the hub admin manages every organization")
mtime = (ROOT / "pub" / access.ACCESS_FILE).stat().st_mtime_ns
time.sleep(0.01)
pub._publish_access()
ok((ROOT / "pub" / access.ACCESS_FILE).stat().st_mtime_ns == mtime, "written again only when it changed")

# ------------------------------------------------------------------ 4. code search by organization

found = lambda q, user, **k: sorted((r["org"], r["path"]) for r in codesearch.search(q, user=user, **k)["results"])
ok(found("sharedName", priya) == [(1, "app.py"), (contoso, "app.py")], "Priya sees both organizations' code")
ok(found("sharedName", sam) == [(contoso, "app.py")] and found("ownersOnly", sam) == [], "Sam sees only Contoso's")
ok(found("sharedName", priya, org="Contoso") == [(contoso, "app.py")], "one organization, by name")
hit = codesearch.search("contosoOnly", user=priya)["results"][0]
ok(hit["org_name"] == "Contoso" and hit["repo"] == f"{contoso}:github:acme/app",
   "a repository in both organizations is named with its organization", hit)
try:
    codesearch.read_file("app", "app.py", user=priya)
    ok(False, "a file in both organizations asks which")
except QueryError as e:
    ok(e.status == 409 and "Contoso" in str(e), "a file in both organizations asks which", str(e))
ok("contosoOnly" in codesearch.read_file("app", "app.py", user=priya, org=str(contoso))["text"], "and org says which")
ok(codesearch.read_file("app", "app.py", user=sam)["org"] == contoso, "Sam has only one")
nobody = db.add_user("Robin Park")["id"]
pub._publish_access()
ok(codesearch.repos(user=nobody) == [], "someone in no organization sees no code")

print(f"organizations: {checks} checks passed")
