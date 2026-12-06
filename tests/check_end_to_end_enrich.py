"""Local test of the enrichment loop: indexer -> enricher worker -> indexer merge -> server search."""
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1])
# reuse the fake notes from check_end_to_end.py
subprocess.run([sys.executable, str(Path(__file__).with_name("check_end_to_end.py")), str(ROOT)], check=True,
               capture_output=True)
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local-server"), ENRICH_DIR=str(ROOT / "enrich-published"),
                  OWNER_NAMES="Jordan Lee,Jordan", TZ="America/Chicago", MCP_TOKEN="x" * 40,
                  MODELS_DIR=str(ROOT.parent / "models"), EMBED_OFFLINE="0")
import logging  # noqa: E402
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

from notesearch import config, indexer  # noqa: E402
from notesearch.enrich import enrichers  # noqa: E402
from notesearch.enrich.db import EnrichDB  # noqa: E402
from notesearch.enrich.ollama import Ollama  # noqa: E402
from notesearch.enrich.worker import Worker  # noqa: E402
from notesearch.searchindex import SnapshotReader  # noqa: E402

cfg = config.load()
# add a note with a public link and a long section about databases (for meaning search)
from notesearch.notestation import encode_name  # noqa: E402
import json  # noqa: E402
nid = "1000001_LINK"
folder = cfg.notes_dir / nid
(folder / "version" / "text").mkdir(parents=True)
(folder / "basic.json").write_text(json.dumps({"basic": {"category": "note", "parent_id": "1000001_NBDAILY", "ctime": 1796300000}}))
(folder / "git_info.json").write_text("{}")
(folder / "metatext.json").write_text('{"metatext":{}}')
(folder / "version" / "text" / encode_name("title")).write_text(json.dumps("Storage research"))
(folder / "version" / "text" / encode_name("content")).write_text(json.dumps(
    "<div><b>Postgres vs Cosmos</b></div><div>Compared PostgreSQL and Azure Cosmos DB for the ledger service. "
    "Microsoft and Amazon both offer managed options. Taylor prefers fewer moving parts.</div>"
    "<div><a href=\"https://www.rfc-editor.org/rfc/rfc2119.txt\">RFC 2119</a></div>"
    "<div><a href=\"https://contoso.atlassian.net/wiki/spaces/PK/pages/1\">private page</a></div>"
    "<div><a href=\"http://192.168.1.20:5000/\">NAS admin</a></div>"))

ix = indexer.Indexer(cfg)
ix.sync()

edb = EnrichDB(ROOT / "enrich-data" / "enrich.db")
edb.update_settings("summaries", {"enabled": False})          # no Ollama locally
edb.update_settings("links", {"summarize": False})
ollama = Ollama([{"name": "nowhere", "url": "http://127.0.0.1:9"}])  # unreachable on purpose
worker = Worker(edb, enrichers.build(ollama), SnapshotReader(cfg.published_dir, ROOT / "local-enricher"), ollama,
                cfg.published_dir, ROOT / "enrich-published")
t = time.perf_counter()
for _ in range(3):
    worker._refresh_inputs()
    for name in worker.enrichers:
        worker._run_enricher(name)
worker._publish()
print(f"\nworker cycles took {time.perf_counter() - t:.1f}s")
for name in edb.all_settings():
    print(f"  {name:20} enabled={edb.settings(name)['enabled']!s:5} {edb.counts(name)} status={worker.status[name]}")
print("\nlink results:")
for it in edb.items("links", None, 10, 0):
    print(f"  {it['status']:8} {it['reason']:16} {it['key']}")

print("\nindexer merge published:", ix.sync())
from notesearch import server as srv  # noqa: E402
time.sleep(0.1)
print("\n=== word search 'microsoft' (entities + body)\n", srv.search_notes("microsoft", limit=3))
print("\n=== meaning search 'which database should we use'\n", srv.search_notes("which database should we use", limit=3))
print("\n=== link content search 'requirement levels' (text from RFC 2119)\n", srv.search_notes("requirement levels", limit=3))
print("\n=== get_note section\n", srv.get_note(nid, section_id=f"{nid}/postgres-vs-cosmos~1"))

# turning an enricher off removes its results from search
edb.update_settings("links", {"enabled": False})
worker._publish()
ix.sync()
time.sleep(2.1)
print("\n=== after turning links off: 'requirement levels'\n", srv.search_notes("requirement levels", limit=3))
