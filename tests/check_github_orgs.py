import json, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from notesearch.collect import base, github

mine = [{"full_name": "brynn_tc/tool", "name": "tool", "owner": {"login": "brynn_tc"}}]
org = [{"full_name": "tc-eng/api", "name": "api", "owner": {"login": "tc-eng"}, "default_branch": "main"},
       {"full_name": "tc-eng/web", "name": "web", "owner": {"login": "tc-eng"}}]
mode = {"org": "ok"}
class Fake(BaseHTTPRequestHandler):
    def _j(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        p = urlsplit(self.path).path
        if p == "/user": return self._j({"login": "me"})
        if p == "/user/repos": return self._j(mine)
        if p == "/orgs/tc-eng/repos":
            if mode["org"] == "forbid":
                return self._j({"message": "`tc-eng` forbids access via a personal access token (classic)."}, 403)
            return self._j(org)
        self._j({"items": []})
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"

def run():
    sent = []
    ctx = base.Context("gh", {"api_url": F, "orgs": ["tc-eng"], "discover_repos": True, "index_code": False}, {"token": "t"}, {},
                       lambda what, body: sent.extend(body.get("repos", [])) or {}, print)
    ctx.selected_repos, ctx.note = [], ""
    github.run(ctx)
    return ctx.note, sorted(r["full_name"] for r in sent)

note, sent = run()
assert sent == ["tc-eng/api", "tc-eng/web"] and "2 repositories found" in note, (note, sent)
print("org list ok:", note)
mine.append(org[0])  # also in the user's own list: reported once
note, sent = run()
assert sent == ["tc-eng/api", "tc-eng/web"], sent
print("no duplicates ok")
mine.pop(); mode["org"] = "forbid"
note, sent = run()
assert not sent and "forbids access via a personal access token (classic)" in note and "fine-grained" in note, note
print("refused:", note)
print("ALL ORG-LIST TESTS PASSED")
