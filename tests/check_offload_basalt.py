"""The offload agent on Basalt (a fake one here): it waits for the model to load before taking jobs, sends Basalt's
OpenAI-style request with its key and thinking off, and reports the model that ran, which the enricher then stamps on
the result instead of the model the job named."""
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from notesearch.enrich import ollama as o

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


state = {"loaded": False, "body": None, "auth": None}


class Basalt(BaseHTTPRequestHandler):
    def _send(self, out, code=200):
        data = json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._send({"status": "ok", "loaded": state["loaded"]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        state["auth"] = self.headers.get("Authorization")
        state["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if state["auth"] != "Bearer sekret":
            return self._send({"error": {"message": "invalid api key"}}, 401)
        self._send({"model": "qwen4", "choices": [{"finish_reason": "stop",
                                                   "message": {"role": "assistant", "content": " A summary. "}}]})

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), Basalt)
threading.Thread(target=srv.serve_forever, daemon=True).start()
key = Path(tempfile.mkdtemp()) / "api_key"
key.write_text("sekret\n")


def load_agent(engine: str):
    os.environ.update(ENRICHER_URL="http://127.0.0.1:9", AGENT_TOKEN="t", ENGINE=engine,
                      BASALT_URL=f"http://127.0.0.1:{srv.server_address[1]}", BASALT_KEY_FILE=str(key))
    spec = importlib.util.spec_from_file_location(f"agent_{engine.replace(',', '_') or 'none'}",
                                                  Path(__file__).resolve().parents[1] / "offload" / "agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---- which engine: compose passes its profile list
ok(load_agent("ollama").ENGINE == "ollama", "ollama")
ok(load_agent("").ENGINE == "ollama", "nothing set: ollama")
ok(load_agent("signin, Basalt").ENGINE == "basalt", "basalt anywhere in the profile list")
agent = load_agent("basalt")

# ---- no jobs until the model is in
ok(agent.ready() is False, "loading: not ready")
info = agent.info()
ok(info["engine"] == "Basalt (loading)" and info["models"] == [] and info["version"] == "3", "loading info", info)
state["loaded"] = True
ok(agent.ready() is True, "loaded: ready")
ok(agent.info()["engine"] == "Basalt (ready)" and agent.info()["models"][0]["name"] == "qwen4", "ready info")

# ---- a job
text, served = agent.run({"model": "qwen3.5:9b", "prompt": "Summarize this.", "system": "Be brief.",
                          "max_tokens": 240, "think": False, "images": []})
b = state["body"]
ok((text, served) == ("A summary.", "qwen4"), "answer and the model that ran", (text, served))
ok(state["auth"] == "Bearer sekret", "Basalt's key from the key file", state["auth"])
ok(b["model"] == "qwen4" and b["max_tokens"] == 240 and b["reasoning_effort"] == "none", "request", b)
ok(b["messages"] == [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Summarize this."}],
   "messages", b["messages"])
agent.run({"model": "x", "prompt": "p", "think": True})
ok("reasoning_effort" not in state["body"] and state["body"]["messages"] == [{"role": "user", "content": "p"}],
   "thinking allowed when the job doesn't turn it off; no empty system message", state["body"])

# ---- the enricher stamps the model the agent reports
pool = o.Ollama([{"name": "gpu", "type": "agent"}])
got = {}


def submit():
    pool.reset_used()
    got["out"] = pool.generate("qwen3.5:9b", "Summarize this.", purpose="summaries")
    got["used"] = pool.used()


q = pool.queue
q.claim("nas2-gpu", 0.1, {"version": "3", "engine": "Basalt (ready)"})  # checks in, so the endpoint is available
t = threading.Thread(target=submit)
t.start()
job = None
for _ in range(50):
    job = q.claim("nas2-gpu", 1, {"version": "3", "engine": "Basalt (ready)"})
    if job:
        break
ok(job and job["model"] == "qwen3.5:9b", "the job names the configured model", job)
ok(q.complete("nas2-gpu", job["id"], "A summary.", None, "qwen4"), "answer accepted")
t.join(10)
ok(got["out"] == "A summary." and got["used"] == ("qwen4", "gpu", True), "stamped with the model that ran", got)
d = q.describe()["agent_details"]["nas2-gpu"]
ok(d["engine"] == "Basalt (ready)" and d["today"]["last"]["model"] == "qwen4", "System page details", d)

# an older agent that doesn't say: the job's model, as before
t = threading.Thread(target=submit)
t.start()
for _ in range(50):
    job = q.claim("nas2-gpu", 1)
    if job:
        break
q.complete("nas2-gpu", job["id"], "Old.", None)
t.join(10)
ok(got["used"] == ("qwen3.5:9b", "gpu", True), "older agents: the job's model", got)

srv.shutdown()
print(f"ok: {checks} checks")
sys.exit(0)
