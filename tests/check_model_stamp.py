"""AI results name the model that made them: the enricher's models table, results.model_id, the published snapshot,
the index (ai_models, section_enrichment.model_id), and what the reader, search and MCP text show."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
subprocess.run([sys.executable, str(Path(__file__).with_name("check_end_to_end.py")), str(ROOT)], check=True,
               capture_output=True)
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local-server"), ENRICH_DIR=str(ROOT / "enrich-published"),
                  OWNER_NAMES="Jordan Lee,Jordan", TZ="Europe/London", MCP_TOKEN="x" * 40)

from notesearch import config, core, indexer  # noqa: E402
from notesearch.repos import notes as store  # noqa: E402
from notesearch.enrich.db import EnrichDB  # noqa: E402
from notesearch.enrich.enrichers import Summaries  # noqa: E402
from notesearch.enrich.ollama import BaseEndpoint, Ollama  # noqa: E402
from notesearch.enrich.worker import Worker  # noqa: E402
from notesearch.searchindex import SnapshotReader  # noqa: E402
from notesearch.users import OWNER  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


class FakeEndpoint(BaseEndpoint):
    def __init__(self, name, kind, model=""):
        super().__init__(name)
        self.kind, self.model = kind, model

    def check(self):
        self.healthy = True
        return True

    def generate(self, model, prompt, system, images, max_tokens, context, purpose="", cloud_model=""):
        return "A short summary of the section."

    def served_model(self, model, cloud_model=""):
        return model if self.local else (cloud_model or self.model)


cfg = config.load()
ix = indexer.Indexer(cfg)
ix.sync()

# the pool records which endpoint and model answered
pool = Ollama([])
pool.endpoints = [FakeEndpoint("pc", "ollama")]
pool.reset_used()
ok(pool.used() is None, "nothing used yet")
pool.generate("qwen2.5:3b", "hi")
ok(pool.used() == ("qwen2.5:3b", "pc", True), "a local model", pool.used())
pool.endpoints = [FakeEndpoint("cloud", "openai", "gemini-test-lite")]
pool.generate("qwen2.5:3b", "hi")
ok(pool.used() == ("gemini-test-lite", "cloud", False), "a cloud endpoint runs its own model", pool.used())
pool.generate("qwen2.5:3b", "hi", cloud_model="gemini-test-pro")
ok(pool.used() == ("gemini-test-pro", "cloud", False), "or the request's cloud model", pool.used())

# models and endpoints are their own tables: one id each
edb = EnrichDB(ROOT / "enrich-data" / "enrich.db")
a = edb.model_id("qwen2.5:3b")
ok(edb.model_id("qwen2.5:3b") == a and edb.model_id("gemini-test-lite") != a, "one id per model")
pc = edb.endpoint_id("pc", True)
ok(edb.endpoint_id("pc") == pc and edb.endpoint_id("nas", True) != pc, "one id per endpoint")
ok({e["name"]: e["local"] for e in edb.endpoints()} == {"pc": 1, "nas": 1}, "local belongs to the endpoint")

# summaries made on the local endpoint are stamped with it
for name in edb.all_settings():
    edb.update_settings(name, {"enabled": name == "summaries"})
edb.update_settings("summaries", {"min_chars": 40})
pool.endpoints = [FakeEndpoint("pc", "ollama")]
worker = Worker(edb, {"summaries": Summaries(pool)}, SnapshotReader(cfg.published_dir, ROOT / "local-enricher"), pool,
                cfg.published_dir, ROOT / "enrich-published")
worker._refresh_inputs()
worker._run_enricher("summaries")
rows = edb.conn.execute("SELECT r.status, m.name, e.name, e.local FROM results r JOIN models m ON m.id = r.model_id "
                        "JOIN endpoints e ON e.id = r.endpoint_id WHERE r.enricher = 'summaries'").fetchall()
ok(rows and all(tuple(r) == ("done", "qwen2.5:3b", "pc", 1) for r in rows), "each result points at its model",
   [tuple(r) for r in rows])
worker._publish()

# the index copies the models and keeps the id on each result
ix.sync()
conn = store.connect(cfg.data_dir / "notes.db")
got = conn.execute("SELECT e.section_id, s.doc_id, m.name, p.local FROM section_enrichment e JOIN sections s "
                   "USING (section_id) JOIN ai_models m USING (model_id) JOIN ai_endpoints p USING (endpoint_id) "
                   "WHERE e.enricher = 'summaries'").fetchall()
ok(got and all(r["name"] == "qwen2.5:3b" and r["local"] == 1 for r in got), "the index joins to ai_models and ai_endpoints",
   [tuple(r) for r in got])
doc_id = got[0]["doc_id"]

# what readers see
core.reader._checked = 0
note = core.note(doc_id, user=OWNER)
summaries = [e for e in note["enrichment"] if e["enricher"] == "summaries"]
ok(summaries and summaries[0]["model"] == {"name": "qwen2.5:3b", "local": True}, "the note names the model", summaries[:1])
from notesearch import server as srv  # noqa: E402
text = srv.get_note(doc_id)
ok("(by qwen2.5:3b, local)" in text, "the MCP text names the model", text[-600:])

# an older enrichment snapshot without model ids still loads, with no model named
import sqlite3  # noqa: E402
snap = (ROOT / "enrich-published" / "CURRENT").read_text().strip()
db = sqlite3.connect(ROOT / "enrich-published" / "snapshots" / snap / "annotations.db")
db.executescript("ALTER TABLE annotations DROP COLUMN endpoint_id; ALTER TABLE annotations DROP COLUMN model_id; "
                 "DROP TABLE models; DROP TABLE endpoints;")
db.commit()
db.close()
ix._enrichment = None
ix._load_enrichment(snap)
ok(ix._model_of == {} and ix._ai_models == [], "an older snapshot: no models")

print(f"check_model_stamp: {checks} checks passed")
