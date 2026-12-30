"""The hub's model interface (hub/models.py) and the GPU agent's model as an Ask choice ("local:<model>").

- EnricherModels: the review_endpoint by default; a "local:" model goes to the GPU agent endpoint; a briefly busy
  provider is waited out, other errors stop at once; the endpoint list is cached.
- The enricher: Ask's jobs go ahead of background work on the agent; /llm/endpoints (LLM_TOKEN) says what the agent
  runs, without keys or addresses.
- Ask on a local model: limits that fit the agent's context, no web search, a retry on the same model (nothing goes
  to the cloud), and no question started while the agent is down.
"""
import json
import tempfile
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from starlette.testclient import TestClient

from notesearch.enrich import ollama as o
from notesearch.hub import ask as ask_mod
from notesearch.hub.ask import Ask
from notesearch.hub.models import EnricherModels, ModelError, is_local, local_name
from notesearch.hub.store import HubDB

n_ok = 0


def ok(cond, what, detail=""):
    global n_ok
    assert cond, f"{what}: {detail}"
    n_ok += 1
    print("ok", what)


# ---------------------------------------------------------------- EnricherModels against a stand-in enricher
posts, replies = [], []
state = {"endpoints": [{"name": "cloud", "type": "openai", "local": False, "healthy": True, "error": "",
                        "context": None, "model": "gemini-3.5-flash-lite"},
                       {"name": "gpu-agent", "type": "agent", "local": True, "healthy": True, "error": "",
                        "context": 16384, "model": "qwen4", "engine": "Basalt (ready)"}], "gets": 0}


class Fake(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        state["gets"] += 1
        self._send(200, {"endpoints": state["endpoints"]})

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        posts.append((self.path, b, self.headers.get("X-User-Id")))
        out = replies.pop(0) if replies else {"text": "fine"}
        if isinstance(out, int):
            return self._send(out, {"error": f"cloud: HTTP {out} from the provider"})
        self._send(200, out)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"
slept = []
m = EnricherModels(F, "l" * 40, 2, lambda: {"review_endpoint": "cloud"}, sleep=slept.append)

ok(is_local("local:qwen4") and not is_local("gemini-3.5-flash") and local_name("local:qwen4") == "qwen4", "local: names")
ok(m.generate("hi", model="gemini-3.5-flash", purpose="ask", json=True) == "fine", "a reply's text")
path, body, user = posts[-1]
ok(path == "/llm/generate" and body["endpoint"] == "cloud" and body["model"] == "gemini-3.5-flash"
   and body["json"] is True and body["purpose"] == "ask" and user == "2", "the review endpoint, for this person", posts[-1])

m.generate("hi", model="local:qwen4")
ok(posts[-1][1]["endpoint"] == "gpu-agent" and posts[-1][1]["model"] == "qwen4", "local: goes to the GPU agent", posts[-1])

replies[:] = [503, 429, {"text": "after a wait"}]
ok(m.generate("hi", retries=3) == "after a wait" and slept == [5, 10], "a busy provider is waited out", slept)
replies[:] = [503]
try:
    m.generate("hi")
    ok(False, "no retries asked for")
except ModelError as e:
    ok("HTTP 503" in str(e), "no retries: the error at once", e)
replies[:] = [400, {"text": "never"}]
slept.clear()
try:
    m.generate("hi", retries=3)
    ok(False, "a spending limit isn't retried")
except ModelError as e:
    ok("HTTP 400" in str(e) and not slept and replies == [{"text": "never"}], "other errors stop at once", e)
replies.clear()

gets = state["gets"]
m.endpoints(); m.endpoints(); m.local()
ok(state["gets"] == gets, "the endpoint list is cached")

nobody = EnricherModels(F, "x", 1)
nobody._endpoints = (time.monotonic(), [state["endpoints"][0]])  # no agent endpoint
ok(nobody.local() is None, "no agent: no local model")
try:
    nobody.generate("hi", model="local:qwen4")
    ok(False, "local without an agent")
except ModelError as e:
    ok("no GPU agent" in str(e), "local: without an agent is refused", e)

down = EnricherModels("http://127.0.0.1:9", "x", 1, sleep=lambda s: None)
try:
    down.generate("hi", retries=1)
    ok(False, "unreachable enricher")
except ModelError as e:
    ok("didn't answer" in str(e), "an unreachable enricher is a ModelError", e)

# ---------------------------------------------------------------- the enricher: urgent jobs and the endpoint summary
q = o.AgentQueue()
done = {}


def submit(name, urgent):
    done[name] = q.run({"model": name}, 30, purpose="ask" if urgent else "summaries", urgent=urgent)


threads = []
for name, urgent in (("bg1", False), ("bg2", False), ("ask1", True), ("ask2", True)):
    t = threading.Thread(target=submit, args=(name, urgent), daemon=True); t.start(); threads.append(t)
    time.sleep(0.05)
order = []
for _ in range(4):
    job = q.claim("gpu-pc", 2, {"version": "3", "engine": "Basalt (ready)", "models": [{"name": "qwen4"}]})
    order.append(job["model"])
    q.complete("gpu-pc", job["id"], "out", None)
ok(order == ["ask1", "ask2", "bg1", "bg2"], "Ask's jobs go ahead of background work, in their own order", order)
for t in threads:
    t.join(5)

pool = o.Ollama([{"name": "gpu-agent", "type": "agent", "context": 16384},
                 {"name": "cloud", "type": "openai", "api_key": "k" * 30, "base_url": "https://api.example.com/v1",
                  "model": "gemini-3.5-flash-lite"}])
pool.queue.claim("gpu-pc", 0, {"version": "3", "engine": "Basalt (ready)", "models": [{"name": "qwen4", "vram_mb": None}]})
summary = pool.summary()
agent = next(e for e in summary if e["type"] == "agent")
ok(agent["name"] == "gpu-agent" and agent["healthy"] and agent["context"] == 16384 and agent["model"] == "qwen4"
   and agent["local"] and agent["engine"] == "Basalt (ready)", "the summary says what the agent runs", agent)
ok("k" * 30 not in json.dumps(summary) and "api.example.com" not in json.dumps(summary)
   and all(set(e) <= {"name", "type", "local", "healthy", "error", "context", "model", "engine"} for e in summary),
   "no keys or addresses in it", summary)
ok(o.INTERACTIVE == {"ask"}, "Ask is the interactive purpose")

from notesearch.enrich.api import build_app
from notesearch.enrich.db import EnrichDB


class Worker:
    ollama = pool
    wake = threading.Event()
    status = {}


L = "l" * 40
ec = TestClient(build_app(EnrichDB(Path(tempfile.mkdtemp()) / "e.db"), Worker(), "a" * 40, [], "", lambda: date.today(),
                          llm_token=L))
r = ec.get("/llm/endpoints", headers={"Authorization": f"Bearer {L}"})
ok(r.status_code == 200 and any(e["model"] == "qwen4" for e in r.json()["endpoints"]), "/llm/endpoints with LLM_TOKEN", r.text)
ok(ec.get("/llm/endpoints").status_code == 401, "and not without it")

# ---------------------------------------------------------------- Ask on a local model


class FakeModels:
    def __init__(self, agent):
        self.agent, self.calls, self.replies = agent, [], []

    def generate(self, prompt, **kw):
        self.calls.append(kw)
        return self.replies.pop(0) if self.replies else json.dumps({"answer": "From your notes [S1]."})

    def web_search(self, query, **kw):
        raise AssertionError("a local run never searches the web")

    def endpoints(self):
        return [self.agent] if self.agent else []

    def local(self):
        return self.agent


db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
db.update_settings({"ask_model": "model-ask", "planner_model": "model-small", "review_model": "model-big",
                    "ask_web_search": True})
fm = FakeModels(dict(state["endpoints"][1]))
ask = Ask(db, db.settings, "http://127.0.0.1:9", "", F, "a" * 40, None, today=lambda: date(2026, 12, 5), models=fm)

cloud = ask.mode("balanced")
ok(not cloud["local"] and cloud["transcript"] == ask_mod.MAX_TRANSCRIPT, "a cloud model keeps the usual limits")
run = ask.mode("balanced", "local:qwen4")
want = (16384 - 3000 - ask_mod.LOCAL_INSTRUCTIONS) * 3
ok(run["local"] and run["answer"] == 3000 and run["observation"] == 3000 and run["earlier"] == 2
   and run["transcript"] == want, "a local model keeps what fits its context", run)
ok(ask.mode("fast", "local:qwen4")["transcript"] == min(want, ask_mod.MODES["fast"]["transcript"]),
   "never more than the mode keeps")
fm.agent["context"] = 4096
ok(ask.mode("balanced", "local:qwen4")["transcript"] == ask_mod.LOCAL_MIN_TRANSCRIPT, "a tiny context: the minimum")
fm.agent["context"] = 16384

choice = ask.local_model()
ok(choice["model"] == "local:qwen4" and choice["available"] and choice["endpoint"] == "gpu-agent"
   and choice["context"] == 16384 and choice["transcript"] == want, "the Ask page's choice", choice)

reply = ask._llm(None, "Question: what did we decide?", run=run)
ok(reply.get("answer") and fm.calls[-1]["model"] == "local:qwen4" and fm.calls[-1]["max_tokens"] == 3000
   and fm.calls[-1]["purpose"] == "ask", "a step runs on the local model", fm.calls[-1])
captured = {}
real = fm.generate
fm.generate = lambda prompt, **kw: captured.update(kw) or real(prompt, **kw)
ask._llm(None, "q", run=run)
ok("web_search" not in captured["system"], "no web search offered on a local run")
ask._llm(None, "q", run=cloud)
ok("web_search" in captured["system"], "but offered on a cloud run (the setting is on)")
fm.generate = real

fm.calls.clear()
fm.replies = ["", json.dumps({"answer": "second try"})]
ok(ask._llm(None, "q", run=run)["answer"] == "second try" and [c["model"] for c in fm.calls] == ["local:qwen4"] * 2,
   "an empty reply is retried on the same local model, not the cloud", fm.calls)

fm.calls.clear()
fm.replies = ["", json.dumps({"answer": "planner"})]
ok(ask._llm(None, "q", run=cloud)["answer"] == "planner" and [c["model"] for c in fm.calls] == ["model-ask", "model-small"],
   "a cloud run still falls back to the quick-task model", fm.calls)

fm.agent["healthy"], fm.agent["error"] = False, "no agent has checked in within the last minute"
try:
    ask.start("What did we decide?", model="local:qwen4")
    ok(False, "the agent is down")
except ValueError as e:
    ok("isn't available right now" in str(e) and "checked in" in str(e), "no question while the agent is down", e)
fm.agent = None
try:
    ask.start("What did we decide?", model="local:qwen4")
    ok(False, "no agent")
except ValueError as e:
    ok("no GPU agent" in str(e), "no question without an agent", e)
ok(ask.local_model() is None, "no agent: no choice offered")
db.update_settings({"ask_model": "local:qwen4"})
try:
    ask.start("What did we decide?")
    ok(False, "the default model is local and there's no agent")
except ValueError as e:
    ok("no GPU agent" in str(e), "a local default model is checked too", e)

print(f"{n_ok} checks: ALL LOCAL MODEL CHECKS PASSED")
