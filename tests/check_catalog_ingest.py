"""Catalog ingestion: the collector's uploader sends the crawler's output to the hub, which keeps it as nodes, edges,
ownership areas and changes (the handoff's acceptance checks, on made-up projects).

1. Consumers of a topic: declared ones from every project (purpose or "undocumented", subscription or the unresolved
   setting), Observed ones marked as telemetry, Azure subscriptions with no declared consumer, events carried.
2. Undocumented consumers per project (the rollup); documented ones aren't listed.
3. Who writes a table: endpoints and hosted services, with the operation; the same table name in two services stays
   two tables.
4. An inferred Cosmos write says "inferred".
5. Ownership areas; no email address anywhere.
6. Source links pinned to the commit; a project without a repository gets none.
7. Deltas: stored once, as changes; one without changes isn't; a first crawl is counts only.
8. Uploading again sends nothing and changes nothing; a re-enriched project (same commit, new hash) is sent again.
9. A PR crawl folder is refused; a project with another schemaVersion is skipped and keeps what it had; a project gone
   from the manifest goes (its changes stay).
"""
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HUB_PUBLISHED_DIR=str(ROOT / "pub"), CODE_LOCAL_DIR=str(ROOT / "local"))
os.environ.pop("PRIORITYHUB_MODULES", None)

import uvicorn  # noqa: E402

from notesearch import modules  # noqa: E402
from notesearch.collect import catalog as uploader  # noqa: E402
from notesearch.collect.base import CollectError  # noqa: E402
from notesearch.hub.app import Publisher, build_app, start_modules  # noqa: E402
from notesearch.hub.repositories import open_repositories  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


# ------------------------------------------------------------------ made-up crawler output

from catalog_fixture import billing, legacy, orders  # noqa: E402

out = ROOT / "catalog"
enriched, deltas = out / "enriched", out / "deltas"
enriched.mkdir(parents=True)
deltas.mkdir()


def write_all(projects: dict, manifest_extra: dict | None = None, as_list: bool = False):
    entries = []  # the crawler's contract keys projects by name; an older shape listed them
    for name, (doc, commit, version) in projects.items():
        (enriched / f"{name}.json").write_text(json.dumps(doc))
        entries.append({"name": name, "provider": "GitHub" if doc.get("repository") else "Unknown",
                        "remoteUrl": (doc.get("repository") or {}).get("remoteUrl"), "branch": "main",
                        "commit": commit, "commitDate": "2026-12-01T12:00:00Z" if commit else None,
                        "crawledAt": "2026-12-02T08:00:00Z", "schemaVersion": version, "file": f"{name}.json",
                        **(manifest_extra or {}).get(name, {})})
    listed = entries if as_list else {x["name"]: x for x in entries}
    (enriched / "catalog-manifest.json").write_text(json.dumps({"schemaVersion": "1", "projects": listed}))


write_all({"orders-service": (orders, "a" * 40, "1"), "billing-service": (billing, None, "1"),
           "legacy-service": (legacy, "c" * 40, "1")})
(deltas / "orders-service.delta.json").write_text(json.dumps({
    "schemaVersion": "1", "project": "orders-service", "fromCommit": "9" * 40, "toCommit": "a" * 40,
    "crawledAt": "2026-12-02T08:00:00Z", "hasChanges": True,
    "summary": {"nodes": {"added": 1, "removed": 0, "changed": 0}, "relationships": {"added": 1, "removed": 0, "changed": 0}},
    "nodes": {"added": [{"id": "orders-service.dbo.Orders", "kind": "table"}]}}))
(deltas / "orders-service.delta.md").write_text("Added table Orders.")
(deltas / "legacy-service.delta.json").write_text(json.dumps({"project": "legacy-service", "fromCommit": "c" * 40,
                                                              "toCommit": "c" * 40, "hasChanges": False}))

# ------------------------------------------------------------------ a hub, served for the uploader

db = HubDB(ROOT / "hub" / "hub.db")
repos = open_repositories(db)
pub = Publisher(db, None, ROOT / "pub", repos, modules=modules.enabled())
pub.hub = start_modules(pub.modules, ROOT / "hub", db, repos, pub)
catalog = modules.get("catalog").hub
store = catalog.store
app = build_app(db, None, pub, "a" * 40, "i" * 40)
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
port = sock.getsockname()[1]
sock.close()
threading.Thread(target=lambda: uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning"), daemon=True).start()
HUB = f"http://127.0.0.1:{port}"
for _ in range(100):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        break
    except OSError:
        time.sleep(0.1)
TOKEN = "i" * 40

e, d = uploader.folders(None, str(enriched), str(deltas))
try:  # the organization is always named: no default that could put a catalog in the wrong one
    uploader.upload(HUB, TOKEN, e, d, None)
    ok(False, "an upload without an organization is refused")
except uploader.CollectError as x:
    ok("--org" in str(x), "an upload without an organization is refused, saying to name it", str(x))
got = uploader.upload(HUB, TOKEN, e, d, 1)
ok(got["projects"] == 3 and got["deltas"] == 1 and got["changes"] == 1, "everything sent the first time", got)

node = lambda id_, project="": json.loads(json.dumps(dict(store.conn.execute(
    "SELECT * FROM nodes WHERE org_id = 1 AND id = ? AND project = ?", (id_, project)).fetchone() or {})))
summary = lambda id_, project="": node(id_, project).get("summary", "")

# 1. a topic's consumers, across projects
t = summary("topic:sbt-order-events")
ok("billing-service:function:OrderBilling via subscription sbts-billing-orders-prod — purpose: Bills each placed order."
   in t, "a declared consumer with its subscription and purpose", t)
ok("billing-service:function:Refunds via subscription unresolved setting RefundsSubscription — purpose: undocumented"
   in t, "an unresolved subscription and a missing purpose say so", t)
ok("Observed consumers (telemetry, sampled): billing-service (prod" in t, "an observed consumer is marked as telemetry", t)
ok("Subscriptions with no declared consumer: sbts-audit-orders-prod" in t, "a subscription nobody declares", t)
ok("Events carried: OrderPlaced" in t and "environments prod, qa" in t and "orders-service, billing-service" in t,
   "events carried, environments and declaring projects combined", t)
ok(store.conn.execute("SELECT count(*) FROM search WHERE kind = 'topic'").fetchone()[0] == 1,
   "one search entry per topic, not one per project")

# 2. undocumented consumers
roll = node("rollup:billing-service", "billing-service")
ok(json.loads(roll["attrs"])["undocumented"] == ["billing-service:function:Refunds"],
   "the rollup lists undocumented consumers only", roll["attrs"])
ok(json.loads(roll["attrs"])["unresolved"] == ["BillingTopic (unresolved-setting)"], "and unresolved settings")

# 3. who writes a table
w = summary("orders-service.dbo.Orders", "orders-service")
ok("Written by: POST /orders via Add (call-graph); hosted Sweeper.ExecuteAsync via sql:UPDATE (call-graph)" in w,
   "writers with their operation", w)
ok("CustomerEmail string? [PII]" in w, "fields folded in, PII marked", w)
hits = store.conn.execute("SELECT project FROM search WHERE search MATCH 'Orders' AND kind = 'table' "
                          "ORDER BY project").fetchall()
ok([h[0] for h in hits] == ["billing-service", "orders-service"], "the same table name in two services: two tables")

# 4. inferred
c = summary("cosmos:billing-service/Invoices", "billing-service")
ok("inferred, confidence 0.5" in c, "an inferred write says so", c)

# 5. ownership and no emails
areas = store.conn.execute("SELECT path, confidence FROM areas WHERE project = 'orders-service' ORDER BY path").fetchall()
ok([tuple(a) for a in areas] == [("/", "High"), ("src/Jobs", "Medium")], "ownership areas", areas)
dump = "\n".join(str(tuple(r)) for t_ in ("nodes", "edges", "areas") for r in store.conn.execute(f"SELECT * FROM {t_}"))
ok("@example.com" not in dump, "no email address is stored")
ok("Owners (/, High confidence): CODEOWNERS @contoso/orders-team." in summary("service:orders-service", "orders-service"),
   "the service names its owners")

# 6. links
ok(node("orders-service.dbo.Orders", "orders-service")["url"]
   == f"https://github.com/contoso/orders-service/blob/{'a' * 40}/src/Data/Orders.cs#L12", "a permalink to the line")
ok(node("billing-service.dbo.Orders", "billing-service")["url"] == "", "no repository, no link")

# 7. deltas
rows = store.conn.execute("SELECT key, date, summary, body FROM changes").fetchall()
ok(len(rows) == 1 and rows[0][0] == f"orders-service:{'a' * 40}" and rows[0][1] == "2026-12-01T12:00:00Z"
   and "orders-service.dbo.Orders" in rows[0][2] and rows[0][3] == "Added table Orders.",
   "a change per delta, dated by the commit, its ids searchable", [tuple(r) for r in rows])

# 8. again: nothing
v = store.version
got = uploader.upload(HUB, TOKEN, e, d, 1)
ok(got["projects"] == 0 and got["deltas"] == 0 and store.version == v, "uploading again changes nothing", got)
write_all({"orders-service": (orders, "a" * 40, "1"), "billing-service": (billing, None, "1"),
           "legacy-service": (legacy, "c" * 40, "1")}, as_list=True)
got = uploader.upload(HUB, TOKEN, e, d, 1)
ok(got["projects"] == 0 and store.version == v, "a manifest listing its projects (the older shape) reads the same", got)
billing["topics"][0]["environments"] = ["qa", "dev"]  # re-enriched: same commit, new content
write_all({"orders-service": (orders, "a" * 40, "1"), "billing-service": (billing, None, "1"),
           "legacy-service": (legacy, "c" * 40, "1")})
got = uploader.upload(HUB, TOKEN, e, d, 1)
ok(got["projects"] == 1 and "dev" in summary("topic:sbt-order-events"), "a re-enriched project is sent again", got)

# 9. refused and skipped; a project gone
pr = ROOT / "pr"
pr.mkdir()
(pr / "base.json").write_text("{}")
(pr / "catalog-manifest.json").write_text("{}")
try:
    uploader.folders(None, str(pr), None)
    ok(False, "a PR crawl is refused")
except CollectError:
    ok(True, "a PR crawl is refused")
before = summary("service:orders-service", "orders-service")
orders["services"][0]["description"] = "Changed under a new schema."
write_all({"orders-service": (orders, "b" * 40, "2"), "billing-service": (billing, None, "1")})
got = uploader.upload(HUB, TOKEN, e, d, 1)
ok(got["skipped"] == ["orders-service"] and summary("service:orders-service", "orders-service") == before,
   "another schemaVersion is skipped and keeps what it had", got)
ok(got["removed"] == 1 and not node("service:legacy-service", "legacy-service"), "a project gone from the manifest goes")
ok(store.conn.execute("SELECT count(*) FROM changes WHERE project = 'orders-service'").fetchone()[0] == 1,
   "changes stay")

# publishing
pub.modules[[m.id for m in pub.modules].index("catalog")].hub_publish(pub.out)
ok((pub.out / "catalog" / "CURRENT").exists(), "the catalog snapshot is published")

print(f"catalog ingest: {checks} checks passed")
