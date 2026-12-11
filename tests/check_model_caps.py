"""Per-model spending caps: Flash models share the overall limits only; other models have their own caps too."""
import json
import tempfile
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from notesearch.enrich import ollama as o
from notesearch.enrich.db import EnrichDB

n_ok = 0


def ok(cond, what, detail=""):
    global n_ok
    assert cond, f"{what}: {detail}"
    n_ok += 1
    print("ok", what)


seen = []


class Fake(BaseHTTPRequestHandler):
    def do_POST(self):  # every request: 100k tokens in, 20k out
        seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._send(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                               "usage": {"prompt_tokens": 100_000, "completion_tokens": 20_000}}))

    def do_GET(self):
        self._send(json.dumps({"data": []}))

    def _send(self, out):
        data = out.encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
tmp = Path(tempfile.mkdtemp())
edb = EnrichDB(tmp / "enrich.db")
meter = o.Meter(edb, lambda: date(2026, 12, 8))
pool = o.Ollama([{"name": "cloud", "type": "openai", "api_key": "k" * 30, "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                  "model": "gemini-3.5-flash-lite"}], meter=meter)
edb.update_cloud_settings({"daily_limit_usd": 50, "monthly_limit_usd": 100})

s = edb.cloud_settings()
ok(s["prices"]["gemini-3.1-pro-preview"] == [2.0, 12.0] and s["prices"]["gemini-pro-latest"] == [2.0, 12.0], "Pro prices", s["prices"])
ok(s["model_limits"]["gemini-3.1-pro-preview"] == [1.0, 4.0] and s["other_model_limit"] == [0.5, 2.0], "default caps")
ok(edb.model_cap("gemini-3.8-flash") is None and edb.model_cap("gemini-3.5-flash-lite") is None, "Flash models have no cap of their own")
ok(edb.model_cap("gemini-4-carbon") == [0.5, 2.0], "another model gets the default cap")

# Pro: 100k in at $2 + 20k out at $12 = $0.44 a request; the $1 daily cap stops it after the third
for _ in range(3):
    pool.generate_on("cloud", "hi", purpose="ask", model="gemini-3.1-pro-preview")
ok(abs(edb.spent("2026-12-08", "gemini-3.1-pro-preview") - 1.32) < 1e-9, "Pro spend recorded per model")
try:
    pool.generate_on("cloud", "hi", purpose="ask", model="gemini-3.1-pro-preview")
    ok(False, "Pro refused at its daily cap")
except o.OllamaError as e:
    ok("own daily limit of $1.00" in str(e), "Pro refused at its daily cap", e)
ok(pool.endpoints[0].check(), "the endpoint stays in service")
n = len(seen)
ok(pool.generate_on("cloud", "hi", purpose="ask", model="gemini-3.5-flash") == "ok" and len(seen) == n + 1,
   "Flash still runs (shares the overall limits only)")

# a raised cap lets it run again; removing a cap falls back to the default for other models
edb.update_cloud_settings({"model_limits": {"gemini-3.1-pro-preview": [5, 10]}})
ok(pool.generate_on("cloud", "hi", purpose="ask", model="gemini-3.1-pro-preview") == "ok", "a raised cap lets it run")
edb.update_cloud_settings({"model_limits": {"gemini-3.1-pro-preview": None}})
ok(edb.model_cap("gemini-3.1-pro-preview") == edb.cloud_settings()["other_model_limit"], "a removed cap falls back to the default for other models")

# the monthly cap: an unpriced other model ($2 / $12 too) with a small monthly cap
edb.update_cloud_settings({"model_limits": {"gemini-4-carbon": [10, 0.4]}})
pool.generate_on("cloud", "hi", purpose="ask", model="gemini-4-carbon")
try:
    pool.generate_on("cloud", "hi", purpose="ask", model="gemini-4-carbon")
    ok(False, "monthly cap")
except o.OllamaError as e:
    ok("own monthly limit of $0.40" in str(e), "monthly cap", e)

# the overall limits still count every model
ok(abs(edb.spent("2026-12-08") - (1.32 + edb.spent("2026-12-08", "gemini-3.5-flash") + 0.44 + 0.44)) < 1e-9,
   "every model counts toward the overall totals")

# validation and the admin route
for bad in ({"model_limits": {"gemini-3.8-flash": [1, 2]}}, {"model_limits": {"x": [1]}}, {"other_model_limit": [-1, 2]},
            {"model_limits": ["x"]}):
    try:
        edb.update_cloud_settings(bad)
        ok(False, f"refused {bad}")
    except ValueError:
        ok(True, f"refused {bad}")
print(f"{n_ok} checks: ALL MODEL CAP CHECKS PASSED")
