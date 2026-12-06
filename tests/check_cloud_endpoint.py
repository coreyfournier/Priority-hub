"""Exercise OpenAICompatEndpoint and the admin validation against a fake local server (no real API calls)."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from notesearch.enrich import ollama as o
from notesearch.enrich.api import _validate_endpoints

state = {"status": 200, "seen": None, "body": None}


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        state["seen"] = (self.path, self.headers.get("Authorization"))
        state["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        code = state["queue"].pop(0) if state.get("queue") else state["status"]
        out = {"choices": [{"finish_reason": "stop", "message": {"content": "  A short summary.  "}}]}
        if code == 299:
            code, out = 200, {"choices": [{"finish_reason": "content_filter", "message": {"content": None}}]}
        data = json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}/v1"

# no key -> inactive, pool skips it
pool = o.Ollama([{"name": "cloud", "type": "openai", "base_url": base}])
assert not pool.available(), "no key must mean unavailable"
# env key fills it
pool = o.Ollama([{"name": "cloud", "type": "openai", "base_url": base, "model": "m1", "reasoning_effort": "low"}],
                cloud_key="k-env")
png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
assert pool.generate("qwen2.5:3b", "hello", "sys", images=[png], max_tokens=240) == "A short summary."
path, auth = state["seen"]
b = state["body"]
assert path == "/v1/chat/completions" and auth == "Bearer k-env", state["seen"]
assert b["model"] == "m1" and b["reasoning_effort"] == "low" and b["max_tokens"] == 2000
assert b["messages"][0] == {"role": "system", "content": "sys"}
parts = b["messages"][1]["content"]
assert parts[0]["image_url"]["url"].startswith("data:image/png;base64,") and parts[1]["text"] == "hello"
print("request shape ok")

# brief throttling: 429 then 503 then success -> retried inside, the caller never sees it
o.OpenAICompatEndpoint.RETRY_WAITS = (0, 0, 0)
state["status"], state["queue"] = 200, [429, 503]
assert pool.generate("x", "p") == "A short summary."
assert pool.available(), "throttling must not take the endpoint out of service"
print("429/503 retried ok")

# still throttled after the retries -> this request fails, but the endpoint stays available
state["status"], state["queue"] = 429, []
try:
    pool.generate("x", "p")
    raise AssertionError("expected failure")
except o.Unreachable:
    raise AssertionError("429 must not count as unreachable")
except o.OllamaError as e:
    assert "rate limited" in str(e), e
assert pool.available(), "a 429 must not mark the endpoint unavailable"
state["status"] = 200
assert pool.generate("x", "p") == "A short summary.", "the next request goes straight through"
print("persistent 429 ok:", "fails one request, keeps the endpoint")

# 401 -> unavailable for 10 minutes
pool = o.Ollama([{"name": "cloud", "type": "openai", "base_url": base, "api_key": "bad"}])
state["status"] = 401
try:
    pool.generate("x", "p")
except o.OllamaError:
    pass
assert not pool.available(), "rejected key must stay unavailable"
print("401 backoff ok")

# 400 -> plain error (not unreachable); content filter -> error
pool = o.Ollama([{"name": "cloud", "type": "openai", "base_url": base, "api_key": "k"}])
for code in (400, 299):
    state["status"] = code
    try:
        pool.generate("x", "p")
        raise AssertionError("expected failure")
    except o.Unreachable:
        raise AssertionError("must not be Unreachable")
    except o.OllamaError as e:
        print(f"HTTP {code} -> {e}")

# validation
cur = [{"name": "cloud", "type": "openai", "api_key": "secret", "base_url": "https://a.example/v1", "model": "m",
        "reasoning_effort": "low"}]
v = _validate_endpoints({"endpoints": [{"name": "cloud", "type": "openai", "model": "m2"}]}, cur)
assert v[0]["api_key"] == "secret" and v[0]["base_url"] == "https://a.example/v1" and v[0]["model"] == "m2", v
for bad in ({"base_url": "http://x"}, {"reasoning_effort": "max"}, {"model": 3}, {"effort": "low"}):
    try:
        _validate_endpoints({"endpoints": [{"name": "cloud", "type": "openai", **bad}]}, cur)
        raise AssertionError(f"accepted {bad}")
    except ValueError as e:
        print("rejected:", e)
print("ALL OK")
