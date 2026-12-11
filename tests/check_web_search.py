"""Ask's web search: Gemini's Google Search tool on the cloud endpoint (native API, key in x-goog-api-key), metered per
search, offered to Ask only when the person turned it on, with the pages as citable sources."""
import json
import tempfile
from pathlib import Path

import httpx

from notesearch.enrich import ollama
from notesearch.enrich.db import EnrichDB
from notesearch.hub.ask import Ask
from notesearch.hub.store import HubDB

checks = 0


def ok(cond, what):
    global checks
    assert cond, what
    checks += 1


# ---------------------------------------------------------------- the enricher's call to Gemini
seen = {}
REPLY = {"candidates": [{"content": {"parts": [{"text": "thinking", "thought": True},
                                               {"text": "Example CDN offers bot scoring and device signals."}]},
                         "groundingMetadata": {"webSearchQueries": ["example cdn bot detection", "example cdn device signals"],
                                               "groundingChunks": [{"web": {"uri": "https://docs.example.com/bots", "title": "docs.example.com"}},
                                                                   {"web": {"uri": "https://docs.example.com/bots", "title": "dup"}},
                                                                   {"web": {"uri": "http://insecure.example.com", "title": "x"}},
                                                                   {"retrieved": {}}]}}],
         "usageMetadata": {"promptTokenCount": 100, "toolUsePromptTokenCount": 50, "candidatesTokenCount": 40,
                           "thoughtsTokenCount": 10}}


def handler(req: httpx.Request):
    seen["url"], seen["headers"], seen["body"] = str(req.url), req.headers, json.loads(req.content)
    return httpx.Response(200, json=REPLY)


tmp = Path(tempfile.mkdtemp())
edb = EnrichDB(tmp / "enrich.db")
meter = ollama.Meter(edb, lambda: __import__("datetime").date(2026, 12, 10))
e = ollama.OpenAICompatEndpoint("cloud", "KEY_" + "x" * 20, model="gemini-3.5-flash")
e.client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer KEY"})
e.meter = meter
r = e.web_search("example cdn bot detection features")
ok(seen["url"] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash:generateContent",
   f"the native API, not the OpenAI-compatible one {seen['url']}")
ok(seen["headers"].get("x-goog-api-key", "").startswith("KEY_") and "authorization" not in seen["headers"],
   "the key goes in x-goog-api-key and no Bearer header is sent")
ok(seen["body"]["tools"] == [{"google_search": {}}], "with the Google Search tool")
ok(r["text"] == "Example CDN offers bot scoring and device signals.", f"thoughts are left out {r['text']!r}")
ok(r["sources"] == [{"title": "docs.example.com", "url": "https://docs.example.com/bots"}], f"https pages, once {r['sources']}")
ok(r["queries"] == ["example cdn bot detection", "example cdn device signals"], "the searches it ran")
row = edb.conn.execute("SELECT u.operation, m.name AS model, u.input_tokens, u.output_tokens, u.cost_usd FROM usage u "
                       "JOIN models m ON m.id = u.model_id").fetchone()
p_in, p_out = edb.price("gemini-3.5-flash")
want = (150 * p_in + 50 * p_out) / 1e6 + 2 * ollama.SEARCH_USD
ok(row[0] == "web_search" and row[1] == "gemini-3.5-flash" and row[2] == 150 and row[3] == 50
   and abs(row[4] - want) < 1e-9, f"metered: tokens plus each search {tuple(row)} vs {want}")
other = ollama.OpenAICompatEndpoint("ds", "k", base_url="https://api.example.com/v1")
try:
    other.web_search("x")
    ok(False, "only Gemini searches")
except ollama.OllamaError as err:
    ok("Gemini" in str(err), "a non-Gemini endpoint refuses web search")
pool = ollama.Ollama([])
try:
    pool.web_search_on("cloud", "x")
    ok(False, "unknown endpoint")
except ollama.OllamaError:
    ok(True, "an unknown endpoint is refused")

# ---------------------------------------------------------------- Ask
db = HubDB(tmp / "hub.db")
ask = Ask(db, lambda: db.settings(1), "", "", "http://enricher", "a" * 40, user=1)


class FakeClient:
    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append((url, json))
        return httpx.Response(200, json={"text": "Bot scoring is available.", "queries": ["q"],
                                         "sources": [{"title": "docs.example.com", "url": "https://docs.example.com/bots"}]},
                              request=httpx.Request("POST", url))


fc = FakeClient()
try:
    ask._tool(fc, "web_search", {"query": "example cdn bot detection"}, {})
    ok(False, "off by default")
except RuntimeError as err:
    ok("turned off" in str(err) and not fc.calls, "web search is off by default and nothing is sent")
db.update_settings({"ask_web_search": True}, 1)
sources = {"S1": {"type": "note", "note_id": "n", "title": "t"}}
out, summary = ask._tool(fc, "web_search", {"query": "  example   cdn bot detection "}, sources)
ok(fc.calls[0][0] == "http://enricher/llm/web_search" and fc.calls[0][1]["query"] == "example cdn bot detection",
   f"sent to the enricher {fc.calls}")
ok(sources["S2"] == {"type": "web", "title": "docs.example.com", "url": "https://docs.example.com/bots", "date": ""}
   and "[S2] docs.example.com https://docs.example.com/bots" in out and "Bot scoring is available." in out,
   f"pages become citable sources {out}")
ok("1 page" in summary, summary)
try:
    db.update_settings({"ask_web_search": "yes"}, 1)
    ok(False, "must be a boolean")
except ValueError:
    ok(True, "the setting must be true or false")
print(f"{checks} checks: ALL WEB SEARCH CHECKS PASSED")
