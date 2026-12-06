import json, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from notesearch.hub.store import HubDB
from notesearch.collect import base, github

# --- Run now in the hub
db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
db.save_connector("gh", {"type": "github", "runs_on": "work-pc"})
db.save_connector("zoom-agent", {"type": "push"})
db.save_connector("off", {"type": "github", "runs_on": "work-pc", "enabled": False})
assert db.config_for("work-pc")[0]["run_now"] is False
db.request_run("gh")
assert [c["run_now"] for c in db.config_for("work-pc")] == [True]
assert next(c for c in db.connectors() if c["name"] == "gh")["run_requested"]
for bad in ("zoom-agent", "off"):
    try:
        db.request_run(bad); raise AssertionError(bad)
    except ValueError as e:
        print("refused:", e)
try:
    db.request_run("nope"); raise AssertionError
except KeyError:
    pass
db.set_status("gh", "work-pc", True, "sent 0", 0, None)
assert db.config_for("work-pc")[0]["run_now"] is False and not next(c for c in db.connectors() if c["name"] == "gh")["run_requested"]
print("run now (hub) ok")

# --- the runner treats run_now as due
from notesearch.collect import runner
ran = []
runner.CONNECTORS["github"] = lambda ctx: ran.append(ctx.name)
class FakeHub:
    def config(self, name): return [{"name": "gh", "type": "github", "interval_minutes": 15, "settings": {}, "secrets": {}, "run_now": flag}]
    def send(self, *a): return {}
    def status(self, *a, **k): pass
class States:
    def __init__(self): self.s = {"gh": {"_run": {"last": 9e12}}}
    def load(self, n): return self.s[n]
    def save(self, *a): pass
st = States()
flag = False; runner.run_once(FakeHub(), "work-pc", st)
assert ran == [], "not due"
flag = True; runner.run_once(FakeHub(), "work-pc", st)
assert ran == ["gh"], ran
print("run now (collector) ok")

# --- GitHub: what the token can see when nothing matches the org
repos = []
class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        p = urlsplit(self.path).path
        body = {"login": "me"} if p == "/user" else repos if p == "/user/repos" else [] if p.startswith("/orgs/") else {"items": []}
        data = json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"
def run(orgs):
    ctx = base.Context("gh", {"api_url": F, "orgs": orgs, "discover_repos": True, "index_code": False}, {"token": "t"}, {},
                       lambda what, body: {}, print)
    ctx.selected_repos, ctx.note = [], ""
    github.run(ctx)
    return ctx.note
print(run(["contoso-engineering"]))
assert "can see no repositories at all" in run(["contoso-engineering"])
repos[:] = [{"full_name": f"{o}/r{i}", "name": f"r{i}", "owner": {"login": o}} for i, o in enumerate(["Contoso", "Contoso", "me"])]
n = run(["contoso-engineering"]); print(n)
assert "can see 3 repositories, but none owned by contoso-engineering" in n and "Contoso (2)" in n
assert "2 repositories found" in run(["contoso"]), "org names compare case-insensitively"
print("ALL RUN-NOW AND DIAGNOSTIC TESTS PASSED")
