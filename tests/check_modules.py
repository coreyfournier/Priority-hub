"""Modules (notesearch/modules): which run, and that each part of one plugs in, or stays out when it doesn't run.

1. Choosing: PRIORITYHUB_MODULES picks modules (empty: all; "none": none); one whose required module is missing is
   left out; required modules come first.
2. With the code module: its MCP tools, REST routes, menu entry and page script, hub routes, Ask tools and the
   collectors' code_repos are there.
3. Without it (PRIORITYHUB_MODULES=none): none of that, while the core's repository list still works (connectors still
   get their chosen repositories, the Admin page still lists them).
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HUB_PUBLISHED_DIR=str(ROOT / "pub"), CODE_LOCAL_DIR=str(ROOT / "local"), MCP_TOKEN="m" * 40,
                  ADMIN_TOKEN="a" * 40, DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local2"), NOTES_DIR=str(ROOT / "notes"), TZ="Europe/London")
os.environ.pop("PRIORITYHUB_MODULES", None)

from starlette.testclient import TestClient  # noqa: E402

from notesearch import modules  # noqa: E402
from notesearch.modules import Module, NavEntry  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


# ------------------------------------------------------------------ 1. choosing


class Fake(Module):
    def __init__(self, id, requires=()):
        self.id, self.requires = id, tuple(requires)


avail = {"code": Fake("code"), "catalog": Fake("catalog", ["graph"]), "graph": Fake("graph"),
         "pm": Fake("pm", ["missing"])}
ids = lambda setting: [m.id for m in modules.chosen(avail, setting)]
ok(ids("") == ["catalog", "code", "graph"] or ids("").index("graph") < ids("").index("catalog"),
   "all installed; a required module first", ids(""))
ok("pm" not in ids(""), "a module whose required module isn't installed is left out")
ok(ids("none") == [], "none")
ok(ids("code") == ["code"], "only the one named")
ok(ids("catalog") == [], "named, but its required module isn't chosen: left out")
ok(ids("code, nothing-like-this") == ["code"], "an unknown name is skipped")
ok("code" in modules.installed(), "the code module is found in notesearch/modules")
ok(Fake("x").describe()["script"] is None and Fake("x").ask_tools() == {}, "every part is optional")

# ------------------------------------------------------------------ 2. with the code module (the default)

code = modules.get("code")
ok(code is not None and [m.id for m in modules.enabled()] == ["catalog", "code"], "every installed module runs by default")
ok(code.describe() == {"id": "code", "title": "Code", "version": "1", "script": "modules/code.js",
                       "nav": [{"view": "code", "label": "Code", "after": "people"}]}, "what the page gets",
   code.describe())

from notesearch import server  # noqa: E402

app = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token="a" * 40))
ok([m["id"] for m in app.get("/api/v1/modules").json()["modules"]] == ["catalog", "code"], "the page learns which modules run")
js = app.get("/modules/code.js")
ok(js.status_code == 200 and "javascript" in js.headers["content-type"] and 'Hub.view("code"' in js.text,
   "the module's page script, from its package")
ok(app.get("/modules/nothing.js").status_code == 404, "no script for a module that doesn't run")
ok(app.get("/api/v1/code/search?q=anything").status_code == 503, "its REST routes (no code published yet)")
ok("Code: list_repos" in server.server.instructions, "its sentence in the MCP instructions")

from notesearch.hub import ask as ask_mod  # noqa: E402

ok({"search_code", "read_code_file", "list_repos"} <= set(ask_mod.module_tools()), "its Ask tools")

from notesearch.hub.app import Publisher, build_app, start_modules  # noqa: E402
from notesearch.hub.repositories import open_repositories  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402


def hub(mods):
    db = HubDB(ROOT / f"hub-{len(mods)}" / "hub.db")
    repos = open_repositories(db)
    pub = Publisher(db, None, ROOT / f"hub-pub-{len(mods)}", repos, modules=mods)
    pub.hub = start_modules(mods, ROOT / f"hub-{len(mods)}", db, repos, pub)
    db.save_connector("gh", {"type": "github", "settings": {"organization": 1}})
    repos.discovered(1, "gh", 1, [{"key": "github:acme/app", "full_name": "acme/app", "name": "app"}])
    repos.update(1, ["github:acme/app"], {"searchable": True})
    client = TestClient(build_app(db, None, pub, "a" * 40, "i" * 40))
    return client, pub


A, I = {"Authorization": "Bearer " + "a" * 40}, {"Authorization": "Bearer " + "i" * 40}
client, pub = hub(modules.enabled())
cfg = client.get("/ingest/v1/config?collector=nas", headers=I).json()["connectors"]
gh = next(c for c in cfg if c["name"] == "gh")
ok(gh["selected_repos"] == ["github:acme/app"], "the core sends the chosen repositories", gh)
ok([r["key"] for r in gh["code_repos"]] == ["github:acme/app"], "the code module adds which code to fetch", gh)
s = client.post("/ingest/v1/code/begin", headers=I, json={"connector": "gh", "key": "github:acme/app", "commit": "c1"})
ok(s.status_code == 200 and s.json()["sync"], "its collector routes", s.text)
code.hub_publish(pub.out)
ok(not (pub.out / "code" / "CURRENT").exists(), "not while a sync is open")
client.post("/ingest/v1/code/end", headers=I, json={"sync": s.json()["sync"]})
code.hub_publish(pub.out)
ok((pub.out / "code" / "CURRENT").exists(), "it publishes its snapshot from the publisher's loop")

# ------------------------------------------------------------------ 3. without it

client, pub = hub([])
cfg = client.get("/ingest/v1/config?collector=nas", headers=I).json()["connectors"]
gh = next(c for c in cfg if c["name"] == "gh")
ok(gh["selected_repos"] == ["github:acme/app"] and "code_repos" not in gh,
   "connectors still get their chosen repositories, and no code to fetch", gh)
ok(client.post("/ingest/v1/code/begin", headers=I, json={}).status_code in (404, 405), "no code sync routes")
ok([r["key"] for r in client.get("/admin/repos", headers=A).json()["repos"]] == ["github:acme/app"],
   "the Admin page still lists the repositories")

# the search server without it (a process of its own: the server registers its tools when it is imported)
probe = """
import json, os
from starlette.testclient import TestClient
from notesearch import server
from notesearch.hub import ask
import asyncio
tools = [t.name for t in asyncio.run(server.server.list_tools())]
app = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token="a" * 40))
print(json.dumps({"tools": tools, "modules": app.get("/api/v1/modules").json()["modules"],
                  "code": app.get("/api/v1/code/search?q=x").status_code, "script": app.get("/modules/code.js").status_code,
                  "ask": sorted(ask.module_tools()), "instructions": "list_repos" in server.server.instructions}))
"""
env = {**os.environ, "PRIORITYHUB_MODULES": "none", "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
out = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True, timeout=120)
ok(out.returncode == 0, "the server starts without modules", out.stderr[-2000:])
import json  # noqa: E402

got = json.loads(out.stdout.strip().splitlines()[-1])
ok(not {"search_code", "read_code_file", "list_repos"} & set(got["tools"]) and "search_notes" in got["tools"],
   "no code tools; the core's are there", got["tools"])
ok(got["modules"] == [] and got["script"] == 404 and got["ask"] == [] and not got["instructions"],
   "no menu entry, page script, Ask tools or instructions", got)
ok(got["code"] != 200, "no code REST routes", got["code"])

print(f"modules: {checks} checks passed")
