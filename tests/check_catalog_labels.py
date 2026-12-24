"""Service Bus labels in the catalog (made-up projects):

1. A subscription's filter rules are read: what it accepts (any label, some labels, nothing, or unknown), whether it
   filters on the label, and the filter in words. Rules absent mean unknown; [] means none (receives nothing).
2. SETS_LABEL makes a label node in its project; PRODUCES_TO with evidence masstransit-publish is kept as a producer.
3. A topic's summary lists the labels its producers set, labels no subscription accepts (per environment), where
   unreadable filters stop the check, and header-only labels where a subscription filters on sys.Label. A label that
   is the message type's name becomes the names of the events the topic carries.
4. The node view shows a SETS_LABEL edge's mechanism and message type.
"""
import os
import sys

sys.path[:0] = [os.getcwd()]

from notesearch.modules.catalog import ingest, labels, query, tools  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


def sub(rules, name="s", env="prod"):
    s = {"environment": env, "name": name, "status": "Active"}
    if rules is not None:
        s["rules"] = rules
    return labels.subscription(s)


sql = lambda e: {"name": "r", "filterType": "SqlFilter", "sqlExpression": e}
corr = lambda cf: {"name": "r", "filterType": "CorrelationFilter", "correlationFilter": cf}

# ------------------------------------------------------------------ 1. filter rules
ok(sub(None)["acceptsLabels"] == "unknown", "rules not pulled: unknown")
ok(sub([])["acceptsLabels"] == [] and "receives nothing" in sub([])["filter"], "no rules: nothing")
ok(sub([{"name": "$Default", "filterType": "TrueFilter"}])["acceptsLabels"] == ["*"], "a TrueFilter takes any label")
ok(sub([sql("1=1")])["acceptsLabels"] == ["*"], "1=1 takes any label")
ok(sub([{"filterType": "FalseFilter"}])["acceptsLabels"] == [], "a FalseFilter takes nothing")
s = sub([sql("sys.Label = 'OrderPlaced'")])
ok(s["acceptsLabels"] == ["OrderPlaced"] and s["filtersOnLabel"] and s["filter"] == "SqlFilter sys.Label = 'OrderPlaced'",
   "sys.Label equal to a label", s)
ok(sub([sql("sys.Label IN ('A', 'B')")])["acceptsLabels"] == ["A", "B"], "sys.Label IN a list")
ok(sub([sql("sys.Label='B' OR sys.Label = 'A'")])["acceptsLabels"] == ["A", "B"], "labels joined by OR")
ok(sub([sql("(sys.Subject = 'Sam''s')")])["acceptsLabels"] == ["Sam's"], "sys.Subject, brackets and an escaped quote")
s = sub([sql("Region = 'EU'")])
ok(s["acceptsLabels"] == "unknown" and not s["filtersOnLabel"], "other SQL: unknown, not on the label", s)
s = sub([sql("sys.Label = 'A' AND Region = 'EU'")])
ok(s["acceptsLabels"] == "unknown" and s["filtersOnLabel"], "SQL mixing the label with more: unknown, on the label", s)
s = sub([corr({"label": "A", "correlationId": None})])
ok(s["acceptsLabels"] == ["A"] and s["filter"] == "CorrelationFilter label=A", "a correlation filter on the label", s)
ok(sub([corr({"properties": {"Region": "EU"}})])["acceptsLabels"] == "unknown", "a correlation filter on other things")
ok(sub([sql("sys.Label = 'A'"), corr({"subject": "B"})])["acceptsLabels"] == ["A", "B"], "rules add up")
ok(sub([sql("Region = 'EU'"), {"filterType": "TrueFilter"}])["acceptsLabels"] == ["*"], "any label wins over unknown")
ok(sub([sql("Region = 'EU'"), sql("sys.Label = 'A'")])["acceptsLabels"] == "unknown", "unknown wins over a list")

# ------------------------------------------------------------------ 2. ingest
TOPIC = "sbt-order-events"
orders = {
    "projectName": "orders-service", "services": [{"name": "orders-service"}],
    "topics": [{"name": TOPIC, "namespace": "sb-contoso-001", "subscriptions": [
        {"environment": "prod", "name": "sbts-billing", "status": "Active", "rules": [sql("sys.Label = 'OrderPlaced'")]},
        {"environment": "prod", "name": "sbts-audit", "status": "Active",
         "rules": [sql("sys.Label IN ('OrderPlaced', 'OrderShipped')")]},
        {"environment": "qa", "name": "sbts-billing-qa", "status": "Active", "rules": [sql("Region = 'EU'")]}]}],
    "relationships": [
        {"type": "PRODUCES_TO", "fromNodeId": "orders-service", "toNodeId": TOPIC, "resolutionMethod": "Exact",
         "properties": {"evidence": "masstransit-publish", "sourceFile": "src/Publish.cs", "sourceLine": 9}},
        {"type": "SETS_LABEL", "fromNodeId": "orders-service", "toNodeId": "label:OrderCancelled",
         "resolutionMethod": "Exact", "properties": {"mechanism": "servicebus-subject", "file": "src/Send.cs", "line": 14}},
    ],
}
refunds = {
    "projectName": "refunds-service", "services": [{"name": "refunds-service"}],
    "relationships": [
        {"type": "PRODUCES_TO", "fromNodeId": "refunds-service", "toNodeId": TOPIC, "resolutionMethod": "Exact",
         "properties": {"evidence": "call-sender"}},
        {"type": "SETS_LABEL", "fromNodeId": "refunds-service", "toNodeId": "label:RefundIssued",
         "resolutionMethod": "Exact", "properties": {"mechanism": "header-only", "file": "src/Refunds.cs", "line": 3}},
    ],
}
shipping = {
    "projectName": "shipping-service", "services": [{"name": "shipping-service"}],
    "events": [{"id": "shipping-service.Contoso.Events.OrderShipped", "name": "OrderShipped"}],
    "relationships": [
        {"type": "PRODUCES_TO", "fromNodeId": "shipping-service", "toNodeId": TOPIC, "resolutionMethod": "Exact",
         "properties": {"evidence": "masstransit-publish"}},
        {"type": "CARRIED_ON", "fromNodeId": "shipping-service.Contoso.Events.OrderShipped", "toNodeId": TOPIC,
         "resolutionMethod": "Exact", "properties": {}},
        {"type": "SETS_LABEL", "fromNodeId": "shipping-service", "toNodeId": "label:*", "resolutionMethod": "Exact",
         "properties": {"mechanism": "masstransit-label", "perMessageType": True}},
    ],
}
built = {d["projectName"]: ingest.build({"name": d["projectName"]}, d) for d in (orders, refunds, shipping)}
nodes = [n for b in built.values() for n in b["nodes"]]
edges = [{**e, "project": name} for name, b in built.items() for e in b["edges"]]
lab = next((n for n in built["orders-service"]["nodes"] if n["id"] == "label:OrderCancelled"), None)
ok(lab and lab["kind"] == "label" and lab["attrs"]["mechanisms"] == ["servicebus-subject"]
   and lab["source_file"] == "src/Send.cs", "SETS_LABEL makes a label node in its project", lab)
ok("Message label OrderCancelled, set in orders-service (servicebus-subject)" in lab["summary"], "its summary", lab)
mt = [e for e in built["orders-service"]["edges"] if e["type"] == "PRODUCES_TO"]
ok(mt and mt[0]["to_id"] == f"topic:{TOPIC}" and mt[0]["evidence"] == "masstransit-publish",
   "a MassTransit publish is a producer", mt)

# ------------------------------------------------------------------ 3. the topic
declared = [n for n in nodes if n["kind"] in ("topic", "queue")]
events = {n["id"]: n["name"] for n in nodes if n["kind"] == "event"}
touching = [e for e in edges if e["to_id"].startswith(("topic:", "queue:")) or e["type"] == "SETS_LABEL"]
topic = next(t for t in ingest.transports(declared, touching, events) if t["id"] == f"topic:{TOPIC}")
text, g = topic["summary"], topic["attrs"]["labelGaps"]
ok("prod/sbts-billing (Active; filter SqlFilter sys.Label = 'OrderPlaced')" in text, "each subscription's filter", text)
ok(sorted(x["label"] for x in topic["attrs"]["labels"]) == ["OrderCancelled", "OrderShipped", "RefundIssued"],
   "the labels its producers set (a per-type label becomes the events it carries)", topic["attrs"]["labels"])
ok(g["unaccepted"] == {"prod": ["OrderCancelled"]}, "a label no subscription accepts, per environment", g)
ok("Labels no subscription accepts: prod: OrderCancelled" in text, "said in the summary", text)
ok(g["unreadable"] == {"qa": ["sbts-billing-qa"]} and "Label check not possible in qa" in text,
   "unreadable filters stop the check there, and say so", text)
ok(g["headerOnly"] == {"projects": ["refunds-service"], "subscriptions": ["prod/sbts-billing", "prod/sbts-audit"]}
   and "Header-only label from refunds-service" in text, "a header-only label where filters use sys.Label", g)
ok("the message type's name" not in text or "OrderShipped" in text, "a per-type label names the carried event", text)
open_topic = dict(orders, topics=[{"name": TOPIC, "subscriptions": [
    {"environment": "prod", "name": "sbts-all", "rules": [{"filterType": "TrueFilter"}]}]}])
b = ingest.build({"name": "orders-service"}, open_topic)
t = ingest.transports([n for n in b["nodes"] if n["kind"] == "topic"],
                      [{**e, "project": "orders-service"} for e in b["edges"]], {})[0]
ok(t["attrs"]["labelGaps"] == {"unaccepted": {}, "unreadable": {}, "headerOnly": {}},
   "a subscription taking any label leaves no gap", t["attrs"]["labelGaps"])

# ------------------------------------------------------------------ 4. the node view
e = next(e for e in built["orders-service"]["edges"] if e["type"] == "SETS_LABEL")
v = query._edge_view({**e, "project": "orders-service"}, e["to_id"], {})
ok(v.get("mechanism") == "servicebus-subject", "an edge view carries the mechanism", v)
line = tools.fmt_node({"kind": "service", "id": "service:orders-service", "project": "orders-service", "url": "",
                       "summary": "", "owners": "", "also_in": [], "edges": {"SETS_LABEL →": [v]},
                       "edge_counts": {"SETS_LABEL →": 1}})
ok("mechanism servicebus-subject" in line, "and catalog_node shows it", line)

print(f"catalog labels: {checks} checks passed")
