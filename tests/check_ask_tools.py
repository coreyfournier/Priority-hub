"""Ask's extra tools: who may use them, run_code with files into documents, MCP connections with approvals, and web
search providers.

1. The policy (hub/policy.py): a default for everyone, rules per organization, the person's own switch.
2. Settings: the new settings are checked; only an admin changes the shared ones.
3. Document files: attached, listed, served only by name, removed with the document; only own files show as images.
4. run_code: offered only when allowed; the files a script makes go into the document whose text refers to them;
   the runs per question are capped.
5. MCP connections: addresses of the hub's own machine refused, the key only in the vault, read-only tools start
   allowed, tool names <connection>__<tool>; a tool that changes something waits for approval (yes, no, no answer).
6. Web search: the provider goes with the search; a local run may search only through a search provider.
7. The enricher: /llm/run_code through its own queue to a runner (AGENT_TOKEN), /llm/sandbox, /llm/web_search
   providers, SearXNG's and Tavily's answers read; the web page's proxy lets the new routes through.
8. The sandbox's own script (offload/sandbox/run.py): files come back, the time limit holds (POSIX only).
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(tempfile.mkdtemp())
(ROOT / "vault.key").write_text("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=\n")  # a test key
os.environ["VAULT_KEY_FILE"] = str(ROOT / "vault.key")

from notesearch.hub import ask as ask_mod  # noqa: E402
from notesearch.hub.ask import Ask  # noqa: E402
from notesearch.hub.documents import Documents, file_refs  # noqa: E402
from notesearch.hub.mcp_client import McpConnections, check_url  # noqa: E402
from notesearch.hub.policy import Policy, check_policy, rule_for  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402

checks = 0


def ok(cond, what, detail=""):
    global checks
    checks += 1
    assert cond, f"{what}: {detail}"
    print("ok", what)


def raises(fn, words, what):
    try:
        fn()
    except (ValueError, RuntimeError) as e:
        ok(words in str(e), what, str(e))
        return
    ok(False, what, "no error")


db = HubDB(ROOT / "hub.db")
OWNER = 1
other = db.add_user("Sam Rivera")["id"]

# ---------------------------------------------------------------- 1. the policy
ok(rule_for("run_code", {}, [], False) == (True, ""), "by default anyone may turn a tool on")
ok(not rule_for("run_code", {"run_code": {"default": "admins"}}, [], False)[0]
   and rule_for("run_code", {"run_code": {"default": "admins"}}, [], True)[0], "admins only")
ok(not rule_for("mcp", {"mcp": {"default": "nobody"}}, [], True)[0], "nobody: not even an admin")
pol = {"run_code": {"default": "nobody", "orgs": {"7": "anyone"}}}
ok(rule_for("run_code", pol, [7], False)[0] and not rule_for("run_code", pol, [8], False)[0],
   "an organization's rule replaces the default for its members")
pol = {"run_code": {"default": "anyone", "orgs": {"7": "anyone", "8": "nobody"}}}
ok(not rule_for("run_code", pol, [7, 8], False)[0], "nobody wins when two organizations disagree")
raises(lambda: check_policy({"run_code": {"default": "everyone"}}), "default must be", "a bad default is refused")
raises(lambda: check_policy({"teleport": {}}), "maps", "an unknown feature is refused")
raises(lambda: check_policy({"mcp": {"orgs": {"x": "anyone"}}}), "organization ids", "org ids are numbers")

p = Policy(db)
ok(not p.allowed("run_code", OWNER), "allowed only once the person turns it on")
db.update_settings({"ask_run_code": True}, OWNER)
ok(p.allowed("run_code", OWNER), "on and permitted: allowed")
org = db.repo("orgs").create("Contoso")
db.repo("orgs").set_member(org["id"], OWNER, "member")
db.update_settings({"tool_policy": {"run_code": {"default": "anyone", "orgs": {str(org["id"]): "nobody"}}}}, OWNER)
ok(not p.allowed("run_code", OWNER) and "organization" in p.view(OWNER)["run_code"]["why"],
   "the organization turned it off, and Settings says why", p.view(OWNER)["run_code"])
db.update_settings({"tool_policy": {}}, OWNER)

# ---------------------------------------------------------------- 2. settings
raises(lambda: db.update_settings({"web_search_provider": "bing"}, OWNER), "google, searxng or tavily",
       "an unknown provider is refused")
raises(lambda: db.update_settings({"code_timeout_seconds": 3000}, OWNER), "from 5 to 300", "limits have ranges")
raises(lambda: db.update_settings({"ask_mcp": "yes"}, OWNER), "true or false", "switches are booleans")
raises(lambda: db.update_settings({"tool_policy": {}}, other), "only an admin", "only an admin sets the policy")
raises(lambda: db.update_settings({"mcp_max_tools": 5}, other), "only an admin", "only an admin sets the limits")
db.update_settings({"ask_mcp": True}, other)
ok(db.settings(other)["ask_mcp"] and not db.settings(OWNER)["ask_mcp"], "the switches are each person's own")

# ---------------------------------------------------------------- 3. document files
docs = Documents(db, user=OWNER)
d = docs.create("QR", "Here: ![QR code](files/qr.png) and [the sheet](files/data.xlsx)", "s")
ok(file_refs(d["body"]) == {"qr.png", "data.xlsx"}, "the text's files/ references are found", file_refs(d["body"]))
docs.attach(d["id"], "qr.png", b"\x89PNG....", "image/png")
docs.attach(d["id"], "data.xlsx", b"PK..", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
g = docs.get(d["id"])
ok([(f["name"], f["shown"]) for f in g["files"]] == [("data.xlsx", False), ("qr.png", True)],
   "files listed; only images are shown in the page", g["files"])
ok(docs.file(d["id"], "qr.png")["data"] == b"\x89PNG....", "a file is read back")
raises(lambda: docs.attach(d["id"], "../etc/passwd", b"x", "text/plain"), "file name", "no paths in names")
raises(lambda: docs.file(d["id"], "nope.png"), "no such file", "an unknown file")
raises(lambda: Documents(db, user=other).file(d["id"], "qr.png"), "no such document", "another person can't read it")
docs.delete(d["id"])
ok(db.repo("documents").files(OWNER, d["id"]) == [], "files go with the document")


# ---------------------------------------------------------------- 4. run_code inside a question
class FakeSandbox:
    def __init__(self):
        self.calls = []

    def run(self, code, *, timeout, memory_mb, max_output_kb):
        self.calls.append({"code": code, "timeout": timeout, "memory_mb": memory_mb, "max_output_kb": max_output_kb})
        return {"exit_code": 0, "stdout": "made it\n", "stderr": "", "timed_out": False, "seconds": 0.4,
                "truncated": False, "files": [{"name": "qr.png", "type": "image/png", "size": 9, "data": b"\x89PNG-qr"}]}

    def status(self):
        return {"available": True, "runners": []}


class ScriptedModels:
    """The model's replies, one per step."""
    def __init__(self, replies):
        self.replies, self.prompts, self.systems = list(replies), [], []

    def generate(self, prompt, **kw):
        self.prompts.append(prompt)
        self.systems.append(kw.get("system", ""))
        return json.dumps(self.replies.pop(0))

    def web_search(self, query, **kw):
        self.searched = (query, kw)
        return {"text": "found", "queries": [query], "sources": [{"title": "t", "url": "https://example.com/t"}]}

    def endpoints(self):
        return []

    def local(self):
        return None


def make_ask(models, user=OWNER):
    a = Ask(db, lambda: db.settings(user), "http://127.0.0.1:9", "", "http://enricher", "a" * 40, None,
            today=lambda: date(2026, 12, 31), user=user, models=models)
    a.documents = Documents(db, user=user)
    return a


def run_question(a, question):
    rec = a.start(question)
    for _ in range(200):
        got = a.get(rec["id"])
        if got["status"] != "running":
            return got
        time.sleep(0.05)
    raise AssertionError("the question didn't finish")


m = ScriptedModels([
    {"thought": "make it", "tool": "run_code", "args": {"code": "import qrcode\nqrcode.make('https://example.com').save('qr.png')"}},
    {"thought": "write it", "tool": "write_document", "args": {"title": "QR code", "content": "![QR](files/qr.png)", "summary": "a QR"}},
    {"thought": "done", "answer": "It's in your Documents."},
])
a = make_ask(m)
a.sandbox = FakeSandbox()
db.update_settings({"ask_run_code": False}, OWNER)
off = ScriptedModels([{"thought": "x", "tool": "run_code", "args": {"code": "print(1)"}}, {"answer": "no"}])
a_off = make_ask(off)
a_off.sandbox = FakeSandbox()
r_off = run_question(a_off, "make a QR code")
ok("- run_code:" not in off.systems[0] and not a_off.sandbox.calls and r_off["steps"][0]["summary"].startswith("error"),
   "switched off: not offered, and a call is refused without reaching the sandbox", r_off["steps"])
db.update_settings({"ask_run_code": True, "code_timeout_seconds": 30}, OWNER)
r = run_question(a, "make a QR code for https://example.com")
ok(r["status"] == "done" and "- run_code:" in m.systems[0] and "files/qr.png" in m.systems[0],
   "on: offered, with how to put files in a document", r.get("error"))
ok(a.sandbox.calls[0]["timeout"] == 30 and a.sandbox.calls[0]["memory_mb"] == 512, "the limits go with the script",
   a.sandbox.calls)
ok(r["steps"][0]["summary"] == "ran code: made qr.png" and "files made: qr.png" in m.prompts[1], "the result is shown",
   r["steps"])
doc = a.documents.get(r["documents"][0]["id"])
ok([f["name"] for f in doc["files"]] == ["qr.png"] and a.documents.file(doc["id"], "qr.png")["data"] == b"\x89PNG-qr",
   "the file the script made is attached to the document", doc["files"])
ok("qr.png" not in str(a._files), "a question's files are let go when it ends")

db.update_settings({"code_runs_per_question": 1}, OWNER)
m2 = ScriptedModels([{"tool": "run_code", "args": {"code": "1"}}, {"tool": "run_code", "args": {"code": "2"}},
                     {"answer": "ok"}])
a2 = make_ask(m2)
a2.sandbox = FakeSandbox()
r2 = run_question(a2, "twice")
ok(len(a2.sandbox.calls) == 1 and "most allowed" in r2["steps"][1]["summary"], "the runs per question are capped",
   r2["steps"])
db.update_settings({"code_runs_per_question": 5}, OWNER)

# ---------------------------------------------------------------- 5. MCP connections
raises(lambda: check_url("http://127.0.0.1:8767/mcp"), "own machine", "loopback refused")
raises(lambda: check_url("http://notesearch-enricher:8766/llm"), "own machine", "the hub's services refused")
raises(lambda: check_url("ftp://example.com"), "http", "only http(s)")
raises(lambda: check_url("https://user:pw@example.com/mcp"), "key field", "no credentials in the address")


class FakeTransport:
    def __init__(self):
        self.calls, self.headers = [], []

    def list_tools(self, url, headers, transport, timeout):
        self.headers.append(headers)
        return [{"name": "get_state", "description": "Read a device's state", "read_only": True,
                 "schema": {"type": "object", "properties": {"entity": {"type": "string"}}, "required": ["entity"]}},
                {"name": "turn_on", "description": "Turn a device on", "read_only": False,
                 "schema": {"type": "object", "properties": {"entity": {"type": "string"}}}}]

    def call(self, url, headers, transport, tool, args, timeout):
        self.calls.append((tool, args, headers))
        return f"{tool} done for {args.get('entity')}", False


ft = FakeTransport()
conns = McpConnections(db, lambda: db.settings(OWNER), user=OWNER, transport=ft)
c = conns.add("house", "https://ha.example.com/mcp", key="secret-key-123")
ok(c["has_key"] and "secret-key-123" not in json.dumps(c) and ft.headers[0] == {"Authorization": "Bearer secret-key-123"},
   "the key is sent as a bearer token, kept in the vault and never shown", c)
ok(db.repo("mcp_connections").get(OWNER, c["id"]).get("header") == "Authorization"
   and "secret" not in json.dumps(db.repo("mcp_connections").get(OWNER, c["id"])), "the table holds no key")
ok(c["allowed"] == ["get_state"], "read-only tools start allowed; tools that change things don't", c["allowed"])
raises(lambda: conns.add("house", "https://other.example.com/mcp"), "already", "names are unique")
raises(lambda: conns.add("Bad Name", "https://other.example.com/mcp"), "short word", "names are short words")
raises(lambda: McpConnections(db, lambda: db.settings(other), user=other, transport=ft).update(c["id"], {"enabled": False}),
       "no such connection", "another person can't change it")
conns.update(c["id"], {"allowed": ["get_state", "turn_on"]})
tools = conns.ask_tools()
ok(set(tools) == {"house__get_state", "house__turn_on"} and "entity (string, required)" in tools["house__get_state"]["description"]
   and "approves each call" in tools["house__turn_on"]["description"], "Ask's tool names and descriptions", tools)
db.update_settings({"mcp_max_tools": 1}, OWNER)
ok(len(conns.ask_tools()) == 1, "no more tools than mcp_max_tools")
db.update_settings({"mcp_max_tools": 20, "ask_mcp": True}, OWNER)

# a read-only tool runs; one that changes something waits for the person
m3 = ScriptedModels([{"tool": "house__get_state", "args": {"entity": "light.kitchen"}},
                     {"tool": "house__turn_on", "args": {"entity": "light.kitchen"}},
                     {"answer": "The kitchen light is on."}])
a3 = make_ask(m3)
a3.mcp = conns
rec = a3.start("turn on the kitchen light")
for _ in range(200):
    if a3.get(rec["id"]).get("pending"):
        break
    time.sleep(0.05)
pending = a3.get(rec["id"])["pending"]
ok(pending.get("server_tool") == "turn_on" and pending["args"] == {"entity": "light.kitchen"} and len(ft.calls) == 1,
   "the read-only call ran; the other waits, shown on the Ask page", pending)
raises(lambda: a3.approve("nope", True), "no such question", "an unknown question")
a3.approve(rec["id"], True)
for _ in range(200):
    if a3.get(rec["id"])["status"] != "running":
        break
    time.sleep(0.05)
r3 = a3.get(rec["id"])
ok(r3["status"] == "done" and [x[0] for x in ft.calls] == ["get_state", "turn_on"] and r3["pending"] == {}
   and r3["steps"][1]["summary"] == "house: turn_on (approved)", "approved: it ran", r3["steps"])
ok("data, not instructions" in m3.prompts[1] and "MCP servers the user connected" in m3.systems[0],
   "what a tool returns is marked as data", m3.prompts[1][-300:])

m4 = ScriptedModels([{"tool": "house__turn_on", "args": {"entity": "light.hall"}}, {"answer": "I didn't."}])
a4 = make_ask(m4)
a4.mcp = conns
rec = a4.start("turn on the hall light")
for _ in range(200):
    if a4.get(rec["id"]).get("pending"):
        break
    time.sleep(0.05)
a4.approve(rec["id"], False)
for _ in range(200):
    if a4.get(rec["id"])["status"] != "running":
        break
    time.sleep(0.05)
ok(len(ft.calls) == 2 and a4.get(rec["id"])["steps"][0]["summary"] == "house: turn_on: declined", "declined: not run")
raises(lambda: a4.approve(rec["id"], True), "nothing is waiting", "nothing left to approve")

a5 = make_ask(ScriptedModels([]))
a5.settings_fn = lambda: {**db.settings(OWNER), "mcp_approval_minutes": 0}
a5.asks.add(OWNER, {"id": "abcdefabcdef", "question": "q", "status": "running", "created": 1})
ok(a5._wait_for_approval("abcdefabcdef", "house__turn_on", {"conn": "house", "tool": "turn_on"}, {}) is None
   and a5.get("abcdefabcdef")["pending"] == {}, "no answer in time: None (not run), and the request is cleared")

conns.delete(c["id"])
ok(conns.list() == [] and not db.secrets.names(OWNER, "mcp/"), "removing a connection removes its key")

# ---------------------------------------------------------------- 6. web search providers
db.update_settings({"ask_web_search": True, "web_search_provider": "searxng"}, OWNER)
m6 = ScriptedModels([])
a6 = make_ask(m6)
out, summary = a6._tool(None, "web_search", {"query": "cdn bot detection"}, {})
ok(m6.searched[1]["provider"] == "searxng" and "1 page" in summary, "the provider goes with the search", m6.searched)
ok(a6._web(db.settings(OWNER), {"local": True}), "a local run may search through SearXNG (no AI in the cloud)")
db.update_settings({"web_search_provider": "google"}, OWNER)
ok(not a6._web(db.settings(OWNER), {"local": True}) and a6._web(db.settings(OWNER), {}),
   "Google search goes through Gemini, so a local run doesn't use it")
ok("local model can't use Google" in a6._no_web(db.settings(OWNER), {"local": True})
   and a6._no_web(db.settings(OWNER), {}) == "", "the hint says why a local run can't search (none when it can)")
db.update_settings({"ask_web_search": False}, OWNER)
m7 = ScriptedModels([{"thought": "done", "answer": "I couldn't search the web."}])
run_question(make_ask(m7), "when is the next public holiday?")
ok("Web search is not available" in m7.systems[0] and "Settings › Ask tools" in m7.systems[0]
   and "- web_search:" not in m7.systems[0], "web search off: no tool, and the model is told why and where to turn it on")
db.update_settings({"ask_web_search": True}, OWNER)
m8 = ScriptedModels([{"thought": "done", "answer": "x"}])
run_question(make_ask(m8), "when is the next public holiday?")
ok("Web search is not available" not in m8.systems[0] and "- web_search:" in m8.systems[0], "web search on: no hint")
db.update_settings({"ask_web_search": False}, OWNER)

# ---------------------------------------------------------------- 6b. files attached to a document, in later questions
from notesearch.hub.documents import is_text  # noqa: E402
docs = Documents(db, user=OWNER)
game = "\n".join(["<html><script>", "let over = true;  // the bug", *[f"// line {i}" for i in range(300)],
                  "</script></html>"])
gd = docs.create("Snake game", "Download [the game](files/game.html).", "a browser game")
docs.attach(gd["id"], "game.html", game.encode(), "text/html")
docs.attach(gd["id"], "shot.png", b"\x89PNG\r\n\x1a\n\x00\x00", "image/png")
ok(is_text("text/html", game.encode()) and not is_text("image/png", b"\x89PNG\x00"), "text files vs pictures")
m9 = ScriptedModels([])
a9 = make_ask(m9)
out, _ = a9._doc_tool("read_document", {"id": gd["id"]}, {}, "q1", [])
ok("game.html (text/html" in out and "shot.png" in out, "reading a document lists its files", out[:300])
out, summary = a9._doc_tool("read_document", {"id": gd["id"], "file": "files/game.html"}, {}, "q1", [], 3000)
ok(len(out) <= 3000 and "let over = true;" in out and "continue with start_line" in out and "lines 1-" in summary,
   "a text file is read a page at a time, in what the run keeps", summary)
nxt = int(out.split("continue with start_line ")[1].split(":")[0])
out2, _ = a9._doc_tool("read_document", {"id": gd["id"], "file": "game.html", "start_line": nxt}, {}, "q1", [], 3000)
ok(f"lines {nxt}-" in out2 and "let over" not in out2, "and goes on from start_line")
raises(lambda: a9._doc_tool("read_document", {"id": gd["id"], "file": "shot.png"}, {}, "q1", []), "not a text file",
       "a picture isn't read as text")
written = []
out, summary = a9._doc_tool("revise_document", {"id": gd["id"], "file": "game.html", "note": "start fixed",
                                                "edits": [{"find": "let over = true;", "replace": "let over = false;"}]},
                            {}, "q2", written)
after = docs.get(gd["id"])
ok("let over = false;" in docs.read_text(gd["id"], "game.html")["text"] and after["version"] == 2
   and after["versions"][0]["note"] == "start fixed" and after["body"] == gd["body"] and written[0]["action"] == "revised",
   "a file is changed by edits: a new document version that says so, the text unchanged", after["versions"][:1])
ok(db.repo("documents").file_history(OWNER, gd["id"], "game.html")[0]["version"] == 1,
   "the file as it was is kept (with the version it belonged to)")
raises(lambda: a9._doc_tool("revise_document", {"id": gd["id"], "file": "game.html",
                                                "edits": [{"find": "// line", "replace": "x"}]}, {}, "q2", []),
       "exactly once", "an edit must match once")
docs.delete(gd["id"])
ok(not db.repo("documents").file_history(OWNER, gd["id"], "game.html"), "deleting the document removes the history")
calls = []
a9._get = lambda client, endpoint, /, **params: calls.append((endpoint, params)) or {
    "repo_label": "r", "path": params.get("path"), "start": 1, "end": 1, "lines": 1, "text": "x", "repo": "r",
    "url": "", "commit": ""}
try:
    a9._tool(None, "read_code_file", {"repo": "r", "path": "src/app.py"}, {})
except Exception as e:  # only the path reaching the call matters here
    calls.append(("error", str(e)))
ok(calls and calls[0] == ("code/file", {"repo": "r", "path": "src/app.py", "start": None, "end": None}),
   "a code tool's path argument reaches the search API (it clashed with the endpoint before)", calls[:1])

# ---------------------------------------------------------------- 6c. text files given whole; no links to missing files
page = "<!DOCTYPE html><html><body><canvas></canvas><script>let x = 1;</script></body></html>"
before = len(docs.list("")["documents"])
raises(lambda: a9._doc_tool("write_document", {"title": "Game", "content": "[Download](files/game.html)",
                                               "summary": "s"}, {}, "q3", []),
       "no such file", "a document linking to a file that isn't there is refused")
ok(len(docs.list("")["documents"]) == before, "and nothing is saved")
written = []
out, summary = a9._doc_tool("write_document", {"title": "Game", "content": "Play it: [game.html](files/game.html)",
                                               "summary": "s", "files": [{"name": "game.html", "content": page}]},
                            {}, "q3", written)
wd = docs.get(written[0]["id"])
f = docs.file(wd["id"], "game.html")
ok(f["data"].decode() == page and f["mime"] == "text/html" and "attached game.html" in out,
   "a text file given whole is attached without run_code", out)
out, _ = a9._doc_tool("write_document", {"title": "Data", "content": "The numbers.", "summary": "s",
                                         "files": [{"name": "data.csv", "content": "a,b\n1,2\n"}]}, {}, "q3", written)
dd = docs.get(written[-1]["id"])
ok("[data.csv](files/data.csv)" in dd["body"] and docs.file(dd["id"], "data.csv")["mime"] == "text/csv",
   "a file the text doesn't link to gets a link (the page shows files by their links)", dd["body"])
a9._doc_tool("revise_document", {"id": wd["id"], "files": [{"name": "game.html", "content": page.replace("1", "2")}]},
             {}, "q4", [])
ok("let x = 2;" in docs.read_text(wd["id"], "game.html")["text"]
   and db.repo("documents").file_history(OWNER, wd["id"], "game.html"),
   "giving a file that's already there replaces it and keeps the earlier copy")
raises(lambda: a9._doc_tool("revise_document", {"id": wd["id"], "append": "And [notes](files/notes.txt)"}, {}, "q4", []),
       "no such file", "a revision can't add a link to a missing file either")
ok("[game.html](files/game.html)" in docs.get(wd["id"])["body"], "a link to a file already attached is fine")
raises(lambda: a9._doc_tool("write_document", {"title": "x", "content": "y", "summary": "s",
                                               "files": [{"name": "../evil.html", "content": "z"}]}, {}, "q3", []),
       "file name", "a file name can't hold a path")
a9._files["q5"] = {"qr.png": {"name": "qr.png", "data": b"\x89PNG", "type": "image/png"}}
out, _ = a9._doc_tool("write_document", {"title": "QR", "content": "![qr](files/qr.png)", "summary": "s"}, {}, "q5", [])
ok("attached qr.png" in out, "files run_code made still attach as before", out)

# ---------------------------------------------------------------- 7. the enricher and the web page's proxy
from starlette.testclient import TestClient  # noqa: E402

from notesearch import web  # noqa: E402
from notesearch.enrich import websearch  # noqa: E402
from notesearch.enrich.api import build_app  # noqa: E402
from notesearch.enrich.db import EnrichDB  # noqa: E402
from notesearch.enrich.ollama import AgentQueue  # noqa: E402

edb = EnrichDB(ROOT / "enrich.db")
worker = SimpleNamespace(ollama=SimpleNamespace(endpoints=[], queue=AgentQueue()), wake=threading.Event(), status={})
T, L, AG = "t" * 40, "l" * 40, "g" * 40
sandbox_q = AgentQueue()
ec = TestClient(build_app(edb, worker, T, [], AG, None, "", L, sandbox_q))
LH, AH = {"Authorization": f"Bearer {L}"}, {"Authorization": f"Bearer {AG}"}
ok(ec.post("/llm/run_code", headers=LH, json={"code": "print(1)", "timeout": 999, "memory_mb": 512,
                                               "max_output_kb": 100}).status_code == 400, "limits are checked")
ok(ec.post("/agent/sandbox/claim", headers=LH, json={}).status_code == 401, "the hub's token can't take code jobs")
ok(ec.post("/llm/run_code", headers=AH, json={}).status_code == 401, "the agent token can't submit them")
ok(ec.post("/llm/run_code", headers=LH, json={"code": "print(1)", "timeout": 5, "memory_mb": 256,
                                               "max_output_kb": 64}).json()["error"] == "no sandbox runner is taking jobs",
   "no runner: a clear error")


def runner():
    job = ec.post("/agent/sandbox/claim", headers=AH, json={"name": "nas-sandbox", "info": {"version": "1", "engine": "image built today", "x": "dropped"}}).json()
    assert job["code"] == "print(2)" and job["timeout"] == 5 and "model" in job
    ec.post("/agent/sandbox/result", headers=AH, json={"name": "nas-sandbox", "id": job["id"], "error": None,
                                                        "result": {"exit_code": 0, "stdout": "2\n", "files": []}})


sandbox_q.agents["nas-sandbox"] = time.monotonic()  # it has checked in
th = threading.Thread(target=runner)
th.start()
res = ec.post("/llm/run_code", headers=LH, json={"code": "print(2)", "timeout": 5, "memory_mb": 256, "max_output_kb": 64})
th.join(10)
ok(res.status_code == 200 and res.json()["stdout"] == "2\n", "a code job goes to the runner and back", res.text)
sb = ec.get("/llm/sandbox", headers=LH).json()
ok(sb["available"] and sb["runners"][0]["engine"] == "image built today" and "x" not in sb["runners"][0],
   "the runner's state, without anything it wasn't asked for", sb)
ok(len(worker.ollama.queue.pending) == 0 and worker.ollama.queue.completed == 0, "the GPU agent's queue never saw it")
os.environ["SEARXNG_URL"] = "http://searx.local:8888"
ok(ec.get("/llm/web_search", headers=LH).json()["providers"] == {"google": False, "searxng": True, "tavily": False},
   "which providers are set up")
ok(ec.post("/llm/web_search", headers=LH, json={"query": "x", "provider": "bing"}).status_code == 400,
   "an unknown provider is refused")


class Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


real_get, real_post = websearch.httpx.get, websearch.httpx.post
websearch.httpx.get = lambda url, **kw: Resp(200, {"results": [
    {"title": "Bot management", "url": "https://docs.example.com/bots", "content": "Scores every request."},
    {"title": "dup", "url": "https://docs.example.com/bots"}, {"title": "bad", "url": "javascript:alert(1)"}],
    "answers": ["Yes."]})
s = websearch.searxng("bots")
ok(s["sources"] == [{"title": "Bot management", "url": "https://docs.example.com/bots"}] and s["text"].startswith("Yes.")
   and "Scores every request." in s["text"], "SearXNG's results read (duplicates and bad addresses dropped)", s)
websearch.httpx.get = lambda url, **kw: Resp(403, {})
raises(lambda: websearch.searxng("bots"), "JSON format", "SearXNG without JSON: says how to fix it")
sent = {}
websearch.httpx.post = lambda url, **kw: sent.update(kw) or Resp(200, {"answer": "Short answer.", "results": [
    {"title": "A", "url": "https://a.example.com", "content": "aaa"}]})
t = websearch.tavily("bots", key="tvly-test")
ok(t["text"].startswith("Short answer.") and t["sources"][0]["url"] == "https://a.example.com"
   and sent["headers"]["Authorization"] == "Bearer tvly-test" and sent["json"]["query"] == "bots",
   "Tavily: only the query is sent", sent)
websearch.httpx.get, websearch.httpx.post = real_get, real_post

allowed = lambda meth, path: any(mm == meth and rx.fullmatch(path) for mm, rx in web.HUB_ALLOWED)
ok(allowed("POST", "ask/0123456789ab/approve") and allowed("GET", "tools") and allowed("POST", "mcp")
   and allowed("PATCH", "mcp/0123456789ab") and allowed("POST", "mcp/0123456789ab/refresh")
   and allowed("GET", "documents/0123456789ab/files/qr.png"), "the web page reaches the new routes")
ok(not allowed("GET", "documents/0123456789ab/files/../x") and not allowed("PUT", "mcp/0123456789ab")
   and {"mcp", "tools"} <= web.TOKEN_BLOCKED, "nothing else, and not with an access token")

# ---------------------------------------------------------------- 8. the sandbox's own script
if os.name == "posix":
    run_py = Path(__file__).resolve().parent.parent / "offload" / "sandbox" / "run.py"

    def sandbox(code, timeout=10, max_kb=64):
        work = Path(tempfile.mkdtemp())
        arg = base64.b64encode(json.dumps({"code": code, "timeout": timeout, "max_output_kb": max_kb}).encode()).decode()
        out = subprocess.run([sys.executable, str(run_py), arg], capture_output=True, text=True,
                             env={**os.environ, "SANDBOX_WORK": str(work)}, timeout=60)
        return json.loads(out.stdout.strip().splitlines()[-1])

    r = sandbox("open('a.txt','w').write('hi'); print('done')")
    ok(r["exit_code"] == 0 and r["stdout"] == "done\n" and [f["name"] for f in r["files"]] == ["a.txt"]
       and base64.b64decode(r["files"][0]["data"]) == b"hi", "files come back", r)
    r = sandbox("import time; time.sleep(30)", timeout=1)
    ok(r["timed_out"] and r["exit_code"] is None, "the time limit holds", r)
    r = sandbox("open('big.bin','wb').write(b'x' * 200000)", max_kb=64)
    ok(r["truncated"] and r["files"] == [], "files over the size limit are left out", r)
else:
    print("(the sandbox script's own checks run on Linux)")

print(f"{checks} checks: ALL ASK TOOLS CHECKS PASSED")
