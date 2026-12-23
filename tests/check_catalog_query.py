"""Catalog queries in the search server (made-up projects from catalog_fixture.py):

1. Search by words and attributes, with facets: a topic by name, undocumented consumers, PII tables, an endpoint by
   method; nothing for someone outside the organization.
2. A node with its relationships grouped, owners and link; a topic named bare resolves to its shared view.
3. Neighbours along relationship types.
4. Impact analysis: a field reaches its table, the endpoint exposing it and the table's writers; an event reaches the
   topic it travels on, its contract consumer, the topic's consumers, a consumer's entry point and what it writes,
   with paths and the certainty of the weakest hop; inferred and observed hops can be left out; the depth setting
   caps it.
5. Changes; the MCP tools, REST routes and Ask tools are there.
"""
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HUB_PUBLISHED_DIR=str(ROOT / "pub"), CODE_LOCAL_DIR=str(ROOT / "local"), MCP_TOKEN="m" * 40,
                  ADMIN_TOKEN="a" * 40)
os.environ.pop("PRIORITYHUB_MODULES", None)

from catalog_fixture import billing, orders  # noqa: E402

from notesearch import access, modules  # noqa: E402
from notesearch.core import QueryError  # noqa: E402
from notesearch.hub.app import Publisher, start_modules  # noqa: E402
from notesearch.hub.repositories import open_repositories  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.modules.catalog import query, tools  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


db = HubDB(ROOT / "hub" / "hub.db")
repos = open_repositories(db)
pub = Publisher(db, None, ROOT / "pub", repos, modules=modules.enabled())
pub.hub = start_modules(pub.modules, ROOT / "hub", db, repos, pub)
cat = modules.get("catalog")
outsider = db.add_user("Robin Park")["id"]
db.repo("orgs").set_member(db.repo("orgs").create("Fabrikam")["id"], outsider, "admin")


def upload(docs: dict, commits: dict):
    manifest = [{"name": n, "commit": commits.get(n), "commitDate": "2026-12-01T12:00:00Z", "schemaVersion": "1",
                 "sha256": str(hash(json.dumps(d, sort_keys=True))), "provider": "GitHub", "branch": "main"}
                for n, d in docs.items()]
    plan = cat.hub.begin(1, {"org": 1, "schemaVersion": "1", "projects": manifest,
                             "deltas": [{"project": "orders-service", "toCommit": "a" * 40, "hasChanges": True}]})
    for n in plan["projects"]:
        cat.hub.project(1, {"sync": plan["sync"], "manifest": next(m for m in manifest if m["name"] == n),
                            "document": docs[n]})
    for n in plan["deltas"]:
        cat.hub.delta(1, {"sync": plan["sync"], "delta": {"project": n, "fromCommit": "9" * 40, "toCommit": "a" * 40,
                                                          "hasChanges": True, "summary": {"nodes": {"added": 1}}},
                          "markdown": "Added table Orders."})
    cat.hub.end(1, {"sync": plan["sync"]})


def publish():
    pub._publish_access()
    cat.hub_publish(pub.out)


upload({"orders-service": orders, "billing-service": billing}, {"orders-service": "a" * 40})
publish()

# ------------------------------------------------------------------ 1. search

r = query.search("sbt-order-events", kind="topic", user=1, facets=True)
ok([h["id"] for h in r["results"]] == ["topic:sbt-order-events"] and r["results"][0]["project"] == "",
   "a topic by name: one shared result", r)
r = query.search("", kind="consumer", user=1, documented=False)
ok([h["id"] for h in r["results"]] == ["billing-service:function:Refunds"], "consumers lacking a purpose", r)
r = query.search("", kind="table", user=1, pii=True)
ok([h["id"] for h in r["results"]] == ["orders-service.dbo.Orders"], "tables with PII", r)
r = query.search("orders", user=1, http_method="POST", kind="endpoint")
ok([h["id"] for h in r["results"]] == ["orders-service.POST./orders"], "an endpoint by method", r)
r = query.search("Orders", user=1, facets=True)
ok(dict(r["facets"]["kind"]).get("table") == 2 and "orders-service" in dict(r["facets"]["project"]), "facets", r["facets"])
ok(query.search("Orders", user=outsider)["results"] == [], "someone in another organization sees nothing")
try:
    query.search("Orders", user=1, kind="nonsense")
    ok(False, "an unknown kind is refused")
except QueryError:
    ok(True, "")

# ------------------------------------------------------------------ 2. a node

n = query.node("orders-service.dbo.Orders", user=1)
ok(n["edge_counts"].get("← WRITES") == 2 and n["edge_counts"].get("HAS_FIELD →") == 1, "edges grouped", n["edge_counts"])
ok("CODEOWNERS @contoso/orders-team" in n["owners"] and n["url"].endswith("src/Data/Orders.cs#L12"), "owners and link", n)
t = query.node("sbt-order-events", user=1)
ok(t["id"] == "topic:sbt-order-events" and t["project"] == "" and set(t["also_in"]) == {"orders-service", "billing-service"},
   "a bare topic name resolves to its shared view", t)
ok(any(e["resolution"] == "Observed" for e in t["edges"]["← CONSUMES_FROM"]), "observed consumers listed with how", t["edges"])
try:
    query.node("orders-service.dbo.Orders", user=outsider)
    ok(False, "not for someone outside")
except QueryError as e:
    ok(e.status == 404, "not for someone outside")

# ------------------------------------------------------------------ 3. neighbours

r = query.neighbors("orders-service.Contoso.Events.OrderPlaced", "out", "CARRIED_ON", user=1)
ok([f["node"] for f in r["results"]] == ["topic:sbt-order-events"], "along one type", r)
r = query.neighbors("orders-service.dbo.Orders", "in", None, 2, user=1)
ok({f["node"] for f in r["results"]} >= {"orders-service.POST./orders",
                                          "entry:orders-service:src/Jobs/Sweeper.cs#Sweeper.ExecuteAsync"}, "inward", r)

# ------------------------------------------------------------------ 4. impact

flat = lambda r: {h["node"]: h for hs in r["projects"].values() for h in hs}
r = flat(query.impact("orders-service.Orders.CustomerEmail", user=1))
ok(r["orders-service.dbo.Orders"]["relation"] == "its table" and r["orders-service.POST./orders"]["relation"]
   in ("exposes it", "writes it"), "a field reaches its table and what exposes it", sorted(r))
ok("entry:orders-service:src/Jobs/Sweeper.cs#Sweeper.ExecuteAsync" in r, "and the table's writers", sorted(r))
ev = query.impact("orders-service.Contoso.Events.OrderPlaced", user=1)
r = flat(ev)
ok(r["topic:sbt-order-events"]["relation"] == "carries it", "an event reaches the topic it travels on", sorted(r))
ok("billing-service:masstransit-consumer:OrderPlacedConsumer" in r, "and its contract consumer")
ok({"billing-service:function:OrderBilling", "billing-service:function:Refunds"} <= set(r), "and the topic's consumers")
entry = "entry:billing-service:src/Functions/OrderBilling.cs#OrderBilling.Run"
ok(r[entry]["relation"] == "its entry point", "a consumer leads to its entry point", sorted(r))
inv = r["cosmos:billing-service/Invoices"]
ok(inv["certainty"] == "Inference" and [p["type"] for p in inv["path"]] == ["CARRIED_ON", "CONSUMES_FROM", "RUNS", "WRITES"],
   "what it writes, with the path and its weakest hop", inv)
ok(r["service:billing-service"]["certainty"] == "Observed", "an observed consumer is marked Observed", r["service:billing-service"])
text = tools.fmt_impact(ev)
ok("certainty Inference" in text and "## billing-service" in text, "the tool's text groups by project", text[:300])
r = flat(query.impact("orders-service.Contoso.Events.OrderPlaced", user=1, include_inferred=False, include_observed=False))
ok("cosmos:billing-service/Invoices" not in r and "service:billing-service" not in r,
   "inferred and observed hops left out when asked", sorted(r))
db.update_settings({"catalog_max_depth": 1})
publish()
r = query.impact("orders-service.Contoso.Events.OrderPlaced", user=1, depth=5)
ok(r["depth"] == 1 and r["max_depth"] == 1 and {h["depth"] for hs in r["projects"].values() for h in hs} == {1},
   "the depth setting caps it", r["depth"])
try:
    db.update_settings({"catalog_max_depth": 99})
    ok(False, "a setting outside its range is refused")
except ValueError:
    ok(True, "")

# ------------------------------------------------------------------ 5. changes and the tools

c = query.changes("orders-service", user=1)["changes"]
ok(len(c) == 1 and c[0]["date"].startswith("2026-12-01"), "changes by project", c)
ok(query.changes(user=outsider)["changes"] == [], "not someone else's")
pr = query.projects(user=1)
names_ = {p["name"]: p for p in pr["projects"]}
ok(set(names_) >= {"orders-service", "billing-service"} and names_["orders-service"]["service"] == "service:orders-service"
   and names_["orders-service"]["kinds"].get("table") == 1 and pr["shared"].get("topic", 0) >= 1, "projects with counts", pr)
ok(query.projects(user=outsider)["projects"] == [], "projects: not someone else's")
from notesearch import server  # noqa: E402
import asyncio  # noqa: E402

names = {t.name for t in asyncio.run(server.server.list_tools())}
ok({"catalog_projects", "catalog_search", "catalog_node", "catalog_neighbors", "catalog_impact", "catalog_changes"} <= names, "MCP tools")
from starlette.testclient import TestClient  # noqa: E402

web = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token="a" * 40))
got = web.get("/api/v1/catalog/impact", params={"id": "orders-service.Orders.CustomerEmail"})
ok(got.status_code == 200 and got.json()["total"] >= 2, "REST", got.text[:200])
got = web.get("/api/v1/catalog/projects")
ok(got.status_code == 200 and len(got.json()["projects"]) >= 2, "REST projects", got.text[:200])
got = web.get("/modules/catalog.js")
ok(got.status_code == 200 and "Hub.view(\"catalog\"" in got.text, "the Catalog page script is served", got.status_code)
from notesearch.hub import ask  # noqa: E402

ok({"catalog_search", "catalog_impact"} <= set(ask.module_tools()), "Ask tools")
ok(access.scope(1).orgs == (1,), "the owner's scope")

print(f"catalog query: {checks} checks passed")
