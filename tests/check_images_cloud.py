"""Image descriptions run on the cloud endpoint only: the settings, the one-time move of stored settings, the request
the cloud endpoint sends (the image as a data URL), and that no local model is asked for."""
import json
import sqlite3
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from notesearch.enrich import ollama as o
from notesearch.enrich.db import DEFAULTS, EnrichDB
from notesearch.enrich.enrichers import ImageDescriptions, Input

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
tmp = Path(tempfile.mkdtemp())

# ---- defaults: a named endpoint and a cloud model, like next steps
d = DEFAULTS["image_descriptions"]
ok(d["endpoint"] == "cloud" and d["model"].startswith("gemini") and "cloud_model" not in d, "defaults", d)

# ---- the one-time move: a stored local model is dropped, a stored cloud model becomes the model
path = tmp / "enrich.db"
EnrichDB(path).conn.close()  # creates the schema
conn = sqlite3.connect(path)
conn.execute("DELETE FROM config WHERE name = '_migrated'")
conn.execute("INSERT OR REPLACE INTO config VALUES ('image_descriptions', ?)",
             (json.dumps({"enabled": True, "model": "moondream", "cloud_model": "gemini-3.5-flash"}),))
conn.commit()
conn.close()
edb = EnrichDB(path)
s = edb.settings("image_descriptions")
ok(s["model"] == "gemini-3.5-flash" and s["endpoint"] == "cloud" and s["enabled"] and "cloud_model" not in s,
   "a stored cloud model becomes the model", s)
edb.update_settings("image_descriptions", {"model": "gemini-3.6-flash"})
edb.conn.close()
s = EnrichDB(path).settings("image_descriptions")
ok(s["model"] == "gemini-3.6-flash", "a model chosen later survives the next start (the move runs once)", s)

path2 = tmp / "enrich2.db"
EnrichDB(path2).conn.close()
conn = sqlite3.connect(path2)
conn.execute("DELETE FROM config WHERE name = '_migrated'")
conn.execute("INSERT OR REPLACE INTO config VALUES ('image_descriptions', ?)",
             (json.dumps({"enabled": True, "model": "llava"}),))
conn.commit()
conn.close()
s = EnrichDB(path2).settings("image_descriptions")
ok(s["model"] == DEFAULTS["image_descriptions"]["model"] and s["enabled"], "a stored local model is dropped", s)

# ---- the enricher: no local model, the named endpoint, the image passed along
calls = []


class FakePool:
    def generate(self, *a, **kw):
        raise AssertionError("image descriptions must not use the local pool")

    def generate_on(self, endpoint, prompt, system="", **kw):
        calls.append((endpoint, prompt, kw))
        return "A bar chart of monthly sign-ups. It compares three regions over a year."


img = tmp / "chart.png"
img.write_bytes(PNG)
e = ImageDescriptions(FakePool())
settings = {**DEFAULTS["image_descriptions"], "enabled": True}
ok(e.model(settings) is None, "no local model to download or wake the GPU for")
r = e.process(Input("md5", "fp", {"path": str(img)}), settings)
ok(r.status == "done" and r.text.startswith("A bar chart"), "a description", r)
endpoint, prompt, kw = calls[0]
ok(endpoint == "cloud" and kw["images"] == [PNG] and kw["model"] == settings["model"]
   and kw["purpose"] == "image_descriptions", "sent to the cloud endpoint with the image", (endpoint, kw.keys()))
ok("80 words" in prompt and "don't copy the text" in prompt, "the prompt", prompt)

# ---- the cloud endpoint sends the image as an OpenAI-style data URL
seen = {}


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        data = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "A chart."}}],
                           "usage": {"prompt_tokens": 1100, "completion_tokens": 20}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
pool = o.Ollama([{"name": "cloud", "type": "openai", "api_key": "k",
                  "base_url": f"http://127.0.0.1:{srv.server_address[1]}"}])
out = pool.generate_on("cloud", "Describe this image.", images=[PNG], purpose="image_descriptions",
                       model="gemini-3.5-flash-lite")
content = seen["body"]["messages"][-1]["content"]
ok(out == "A chart." and content[0]["type"] == "image_url"
   and content[0]["image_url"]["url"].startswith("data:image/png;base64,")
   and content[-1] == {"type": "text", "text": "Describe this image."}, "image_url content", content)
ok(seen["body"]["model"] == "gemini-3.5-flash-lite", "the chosen cloud model", seen["body"]["model"])
ok(pool.used() == ("gemini-3.5-flash-lite", "cloud", False), "results name the cloud model", pool.used())
srv.shutdown()

print(f"ok: {checks} checks")
sys.exit(0)
