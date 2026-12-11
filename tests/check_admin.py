"""Local test of metering, limits, per-operation cloud models, the enricher admin routes and the server's admin proxy."""
import json
import sys
import tempfile
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from starlette.testclient import TestClient

from notesearch.enrich import ollama as o
from notesearch.enrich.api import build_app
from notesearch.enrich.db import EnrichDB

seen = []


class Fake(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        seen.append(body)
        out = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                          "usage": {"prompt_tokens": 100_000, "completion_tokens": 20_000, "total_tokens": 150_000}})
        self._send(out)

    def do_GET(self):
        self._send(json.dumps({"data": [{"id": "models/gemini-3.5-flash-lite"}, {"id": "models/gemini-3.5-flash"},
                                        {"id": "models/gemini-3.8-flash-lite-tts"}]}))

    def _send(self, out):
        data = out.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}/v1"

tmp = Path(tempfile.mkdtemp())
edb = EnrichDB(tmp / "enrich.db")
today = lambda: date(2026, 12, 5)
meter = o.Meter(edb, today)
endpoints = [{"name": "cloud", "type": "openai", "api_key": "k" * 30, "base_url": base, "model": "gemini-3.5-flash-lite",
              "reasoning_effort": "low"}]
pool = o.Ollama(endpoints, meter=meter)

# one request: 100k in, 50k out (total - prompt beats completion_tokens) at 0.30 / 2.50 per M = 0.03 + 0.125
assert pool.generate("qwen2.5:3b", "hi", purpose="summaries") == "ok"
assert seen[-1]["model"] == "gemini-3.5-flash-lite"
rows = edb.usage_rows("2026-12-01")
assert rows[0]["operation"] == "summaries" and rows[0]["output_tokens"] == 50_000, rows
assert abs(rows[0]["cost_usd"] - 0.155) < 1e-9, rows[0]["cost_usd"]
print("usage recorded:", round(rows[0]["cost_usd"], 4))

# per-operation cloud model override
pool.generate("qwen2.5:3b", "hi", purpose="links", cloud_model="gemini-3.5-flash")
assert seen[-1]["model"] == "gemini-3.5-flash"
print("cloud_model override ok (3.5 Flash at 3.6 Flash prices: 0.075 + 0.1875)")

# limits: daily 1.0 default; push over it
edb.update_cloud_settings({"daily_limit_usd": 0.4})  # spent: 0.155 + 0.2625
assert meter.blocked() and "daily" in meter.blocked(), meter.blocked()
try:
    pool.generate("x", "hi", purpose="summaries")
    raise AssertionError("should be blocked")
except o.OllamaError as e:
    assert "no AI endpoint" in str(e)
print("limit blocks:", meter.blocked())
edb.update_cloud_settings({"daily_limit_usd": 100, "monthly_limit_usd": 100})
assert not meter.blocked()
assert pool.available()
print("raising the limit re-enables the endpoint")


class Wake:
    def set(self):
        pass


class Worker:
    ollama = pool
    wake = Wake()
    status = {}


T = "a" * 40
H = {"Authorization": f"Bearer {T}"}
c = TestClient(build_app(edb, Worker(), T, endpoints, "", today))
r = c.get("/cloud", headers=H).json()
assert r["spent_today_usd"] > 0 and r["this_month_by_operation"], r
print("GET /cloud:", round(r["spent_month_usd"], 4), [x["operation"] for x in r["this_month_by_operation"]])
assert r["by_model"]["gemini-3.5-flash-lite"]["month_usd"] > 0 and "model_limits" in r["settings"], r["by_model"]
assert c.patch("/cloud", headers=H, json={"daily_limit_usd": -1}).status_code == 400
assert c.patch("/cloud", headers=H, json={"prices": {"gemini-3.5-flash": [1.5, 9]}}).status_code == 200
assert edb.price("gemini-3.5-flash") == [1.5, 9.0]
m = c.get("/cloud/models", headers=H).json()
assert m["models"] == ["gemini-3.5-flash", "gemini-3.5-flash-lite"], m
print("models:", m["models"])
edb.set_ollama_endpoints([{**endpoints[0], "base_url": "https://example.invalid/v1"}])
r = c.patch("/config/endpoints/cloud", headers=H, json={"model": "gemini-3.5-flash"})
assert r.status_code == 200, r.text
assert edb.ollama_endpoints(endpoints)[0]["model"] == "gemini-3.5-flash"
assert edb.ollama_endpoints(endpoints)[0]["api_key"] == "k" * 30, "key kept"
assert c.patch("/config/endpoints/cloud", headers=H, json={"type": "agent"}).status_code == 400
assert c.patch("/config/endpoints/nope", headers=H, json={"model": "x"}).status_code == 404
assert "kkkk" not in c.get("/config/ollama", headers=H).text, "key must not be returned"
r = c.patch("/config/endpoints/cloud", headers=H, json={"api_key": "NEWKEY_" + "x" * 30})
assert edb.ollama_endpoints(endpoints)[0]["api_key"].startswith("NEWKEY_")
assert c.patch("/config/enrichers/summaries", headers=H, json={"cloud_model": "gemini-3.5-flash"}).status_code == 200
assert c.get("/cloud", headers={}).status_code == 401
print("enricher admin routes ok")

# the server's proxy only forwards allowed paths
from notesearch import web
allowed = lambda m, p: any(mm == m and rx.fullmatch(p) for mm, rx in web.ADMIN_ALLOWED)
assert allowed("GET", "cloud") and allowed("PATCH", "config/endpoints/cloud") and allowed("GET", "cloud/models")
assert not allowed("PUT", "config/ollama") and not allowed("POST", "setup/code") and not allowed("POST", "enrichers/x/purge")
assert not allowed("GET", "agent/claim") and not allowed("GET", "items")
print("proxy allow-list ok")
print("ALL ADMIN TESTS PASSED")
