"""Turning the catalog crawler's output into the catalog module's rows: nodes, edges, ownership areas and changes.

The crawler's contract (output-contract.md and delta-schema.md in the crawler's repository) is the authority on
shapes; this reads only what search and traversal need, and ignores fields it doesn't know (adding fields is not a
breaking change). schemaVersion "1" only.

Ids are the crawler's, with three changes so every edge meets a node:
- a project's service is "service:<project>" (edges name the project bare);
- a transport is "topic:<name>" or "queue:<name>" (edges name it bare; the crawler's topics have no id);
- consumers, entry points ("entry:..."), Cosmos containers ("cosmos:...") and settings ("setting:...") become nodes of
  their own, made from the edges and the undocumented-consumer list.

A node belongs to one project, except a transport, which several projects declare and use: each project's declaration
is kept with that project, and transports() builds the shared view across projects.
"""
from __future__ import annotations

import re

from . import labels, summaries

SCHEMA_VERSIONS = ("1",)
TRANSPORT_EDGES = {"CONSUMES_FROM", "PRODUCES_TO", "CARRIED_ON", "REFERENCES"}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def no_email(value):
    """Names only, never email addresses (the crawler doesn't send any; this keeps it that way)."""
    if isinstance(value, str):
        return EMAIL.sub("[address removed]", value)
    if isinstance(value, list):
        return [no_email(v) for v in value]
    if isinstance(value, dict):
        return {k: no_email(v) for k, v in value.items()}
    return value


def web_url(repository: dict | None, commit: str | None, path: str | None, line: int | None) -> str:
    """A link to a source line, pinned to the indexed commit when there is one (permalinks don't drift)."""
    t = (repository or {}).get("webUrlTemplate")
    if not t or not path:
        return ""
    from urllib.parse import quote
    p = "/".join(quote(seg) for seg in str(path).split("/"))
    if commit:
        t = re.sub(r"/blob/[^/]+/", f"/blob/{commit}/", t) if "/blob/" in t else re.sub(r"version=GB[^&]+",
                                                                                        f"version=GC{commit}", t)
    if line:
        return t.replace("{path}", p).replace("{line}", str(line))
    return re.sub(r"(#L\{line\}|&line=\{line\})", "", t).replace("{path}", p)


def _transport_kind(name: str, topics: set, queues: set, props: dict) -> str:
    if name in queues and name not in topics:
        return "queue"
    if props.get("entity") == "queue" and name not in topics:
        return "queue"
    return "topic"


def build(manifest: dict, doc: dict) -> dict:
    """One project's rows: {"project": row, "nodes": [...], "edges": [...], "areas": [...]}."""
    project = str(manifest.get("name") or doc.get("projectName") or "")
    if not project:
        raise ValueError("a project needs a name")
    repo = doc.get("repository") or {}
    commit = manifest.get("commit")
    nodes: dict[str, dict] = {}

    def node(id_, kind, name="", description="", source_file=None, source_line=None, **attrs):
        n = nodes.setdefault(id_, {"id": id_, "kind": kind, "project": project, "name": name or id_,
                                   "description": "", "attrs": {}, "source_file": None, "source_line": None})
        n["description"] = n["description"] or (description or "")
        n["source_file"] = n["source_file"] or source_file
        n["source_line"] = n["source_line"] or source_line
        n["attrs"].update({k: v for k, v in attrs.items() if v not in (None, "", [], {})})
        return n

    service_id = f"service:{project}"
    svc = (doc.get("services") or [{}])[0] or {}
    node(service_id, "service", svc.get("name") or project, svc.get("description"),
         framework=svc.get("framework"), repoSource=svc.get("repoSource"), provider=manifest.get("provider"),
         remoteUrl=manifest.get("remoteUrl"), branch=manifest.get("branch"), commit=commit,
         collections=[c.get("name") for c in doc.get("apiCollections") or [] if c.get("name")])

    topics = {str(t.get("name")) for t in doc.get("topics") or [] if t.get("name")}
    queues = {str(q.get("name")) for q in doc.get("queues") or [] if q.get("name")}
    for kind, items in (("topic", doc.get("topics") or []), ("queue", doc.get("queues") or [])):
        for t in items:
            if t.get("name"):
                node(f"{kind}:{t['name']}", kind, t["name"], namespace=t.get("namespace"), observed=t.get("observed"),
                     stale=t.get("stale"), testOnly=t.get("testOnly"), evidence=t.get("evidence"),
                     environments=t.get("environments"),
                     subscriptions=[labels.subscription(s) for s in t.get("subscriptions") or [] if isinstance(s, dict)]
                     if t.get("subscriptions") is not None else None)

    tables = {}
    for t in doc.get("tables") or []:
        if not t.get("id"):
            continue
        tables[(t.get("serviceName"), t.get("name"))] = t["id"]
        node(t["id"], "table", t.get("name"), t.get("description"), t.get("sourceFile"), t.get("sourceLine"),
             schema=t.get("schema"), serviceName=t.get("serviceName"), fields=[])
    for f in doc.get("fields") or []:
        if not f.get("id"):
            continue
        table = tables.get((f["id"].split(".", 1)[0], f.get("tableName")))
        info = {k: f.get(k) for k in ("name", "dataType", "nullable", "pii", "sourceOfTruth", "tags", "description")}
        node(f["id"], "field", f.get("name"), f.get("description"), f.get("sourceFile"), f.get("sourceLine"),
             tableName=f.get("tableName"), dataType=f.get("dataType"), nullable=f.get("nullable"), pii=f.get("pii"),
             sourceOfTruth=f.get("sourceOfTruth"), tags=f.get("tags"), table=table)
        if table:
            nodes[table]["attrs"].setdefault("fields", []).append(info)
            if f.get("pii"):
                nodes[table]["attrs"]["pii"] = True
    for e in doc.get("endpoints") or []:
        if e.get("id"):
            node(e["id"], "endpoint", f"{e.get('httpMethod', '')} {e.get('route', '')}".strip(), e.get("description"),
                 e.get("sourceFile"), e.get("sourceLine"), httpMethod=e.get("httpMethod"), route=e.get("route"),
                 operationId=e.get("operationId"), collectionName=e.get("collectionName"))
    for ev in doc.get("events") or []:
        if ev.get("id"):
            node(ev["id"], "event", ev.get("name"), ev.get("description"), ev.get("sourceFile"), ev.get("sourceLine"),
                 clrNamespace=ev.get("clrNamespace"), discoveredBy=ev.get("discoveredBy"),
                 fields=[{k: x.get(k) for k in ("name", "dataType", "nullable")} for x in ev.get("fields") or []])
    for a in doc.get("azureResources") or []:
        if a.get("name"):
            node(f"{a.get('type')}:{a['name']}", "azure", a["name"], "", a.get("sourceFile"), None,
                 type=a.get("type"), environment=a.get("environment"))
    for d in doc.get("dependencies") or []:
        if d.get("target"):
            node(d.get("id") or f"{project}->{d.get('kind')}:{d['target']}", "dependency", d["target"], "",
                 d.get("sourceFile"), d.get("sourceLine"), dependencyKind=d.get("kind"), evidence=d.get("evidence"))
    for s in doc.get("dataStores") or []:
        key = s.get("azureResourceId") or s.get("connectionStringKey")
        if key:
            node(f"{s.get('type')}:{key}", "datastore", key, "", type=s.get("type"))
    undocumented = {str(c.get("id")) for c in doc.get("undocumentedConsumers") or [] if c.get("id")}
    for c in doc.get("undocumentedConsumers") or []:
        if c.get("id"):
            node(c["id"], "consumer", c["id"].rsplit(":", 1)[-1], "", c.get("sourceFile"), c.get("sourceLine"),
                 consumerKind=c.get("kind"), documented=False)

    def end(id_, props):
        if id_ == project:
            return service_id
        if id_.startswith(("entry:", "cosmos:", "setting:", "topic:", "queue:", "service:", "label:")) or id_ in nodes:
            return id_
        return None

    edges = []
    for r in doc.get("relationships") or []:
        t, frm, to, props = r.get("type"), str(r.get("fromNodeId") or ""), str(r.get("toNodeId") or ""), \
            dict(r.get("properties") or {})
        if not t or not frm or not to:
            continue
        frm_id = end(frm, props) or frm
        to_id = end(to, props)
        if to_id is None:
            if t in TRANSPORT_EDGES and not to.startswith("setting:"):
                kind = _transport_kind(to, topics, queues, props)
                to_id = f"{kind}:{to}"
                node(to_id, kind, to)  # a transport named only by an edge (CARRIED_ON can be the only mention)
            else:
                to_id = to
        if t == "SETS_LABEL" and to_id.startswith("label:"):  # a label this project sets on the messages it sends
            lab = node(to_id, "label", to_id.split(":", 1)[1], "", props.get("file") or props.get("sourceFile"),
                       props.get("line") or props.get("sourceLine"))
            ms = lab["attrs"].setdefault("mechanisms", [])
            if props.get("mechanism") and props["mechanism"] not in ms:
                ms.append(props["mechanism"])
            if props.get("perMessageType"):
                lab["attrs"]["perMessageType"] = True
        if t == "REFERENCES" and to.startswith("setting:"):
            node(to_id, "setting", to.split(":", 1)[1], reason=props.get("reason"))
        for id_ in (frm_id, to_id):
            if id_.startswith("entry:"):
                p = props
                node(id_, "entry", f"{p.get('entryKind', '')} {p.get('entryClass', '')}.{p.get('entryMethod', '')}".strip(),
                     "", p.get("entryFile"), None, entryKind=p.get("entryKind"), entryClass=p.get("entryClass"),
                     entryMethod=p.get("entryMethod"), trigger=p.get("trigger"))
            elif id_.startswith("cosmos:"):
                node(id_, "cosmos", id_.split("/", 1)[-1], container=props.get("container"),
                     database=props.get("database"))
        if props.get("consumer"):
            cid = str(props["consumer"])
            node(cid, "consumer", cid.rsplit(":", 1)[-1], "", props.get("sourceFile"), props.get("sourceLine"),
                 consumerKind=cid.split(":")[1] if cid.count(":") >= 2 else None, method=props.get("method"),
                 function=props.get("function"), purpose=props.get("purpose"))
            # the crawler's undocumentedConsumers list is the authority on what lacks a purpose
            nodes[cid]["attrs"]["documented"] = cid not in undocumented
            nodes[cid]["attrs"].setdefault("topics", [])
            if t in ("CONSUMES_FROM", "CONSUMES_CONTRACT") and to_id not in nodes[cid]["attrs"]["topics"]:
                nodes[cid]["attrs"]["topics"].append(to_id)
        disc = "|".join(f"{k}={props[k]}" for k in ("consumer", "entryFile", "entryMethod", "function", "environment")
                        if props.get(k))
        edges.append({"type": t, "from_id": frm_id, "to_id": to_id, "discriminator": disc,
                      "resolution": r.get("resolutionMethod") or "Exact", "confidence": r.get("confidence"),
                      "evidence": props.get("evidence") or "", "environment": props.get("environment") or "",
                      "props": no_email(props)})
    # fields belong to their table: a traversal from a field reaches it
    for n in list(nodes.values()):
        if n["kind"] == "field" and n["attrs"].get("table"):
            edges.append({"type": "HAS_FIELD", "from_id": n["attrs"]["table"], "to_id": n["id"], "discriminator": "",
                          "resolution": "Exact", "confidence": None, "evidence": "catalog-model", "environment": "",
                          "props": {}})

    own = doc.get("ownership") or {}
    areas = [{"path": a.get("path") or "/", "kind": a.get("kind") or "", "commits": a.get("commits") or 0,
              "confidence": a.get("confidence") or "", "top_team": a.get("topTeam") or "",
              "codeowners": no_email(a.get("codeOwners") or []), "candidates": no_email(a.get("candidates") or []),
              "evidence": no_email(a.get("evidence") or [])} for a in own.get("areas") or []]
    nodes[service_id]["attrs"].update({k: v for k, v in (("vertical", own.get("vertical")),
                                                          ("historyFrom", own.get("historyFrom")),
                                                          ("historyTo", own.get("historyTo"))) if v})

    # a summary for each node (and its link), now that every edge is known
    by_from, by_to = {}, {}
    for e in edges:
        by_from.setdefault(e["from_id"], []).append(e)
        by_to.setdefault(e["to_id"], []).append(e)
    ctx = summaries.Context(project, manifest, nodes, by_from, by_to, areas)
    for n in nodes.values():
        n["url"] = web_url(repo, commit, n["source_file"], n["source_line"])
        n["summary"] = summaries.summary(n, ctx)
    rollup = summaries.rollup(ctx)
    nodes[rollup["id"]] = rollup
    row = {"name": project, "provider": manifest.get("provider") or repo.get("provider") or "",
           "remote_url": manifest.get("remoteUrl") or repo.get("remoteUrl") or "", "branch": manifest.get("branch") or "",
           "commit": commit or "", "commit_date": manifest.get("commitDate") or "",
           "crawled_at": manifest.get("crawledAt") or "", "schema_version": str(manifest.get("schemaVersion") or ""),
           "web_url_template": repo.get("webUrlTemplate") or "", "errors": len(doc.get("errors") or [])}
    return {"project": row, "nodes": list(nodes.values()), "edges": edges, "areas": areas}


def change(manifest: dict, delta: dict, markdown: str) -> dict | None:
    """A delta as a dated change row, or None when it holds no changes."""
    if not delta.get("hasChanges"):
        return None
    project = str(delta.get("project") or manifest.get("name") or "")
    to_commit = delta.get("toCommit")
    key = f"{project}:{to_commit}" if to_commit else f"{project}:{delta.get('crawledAt') or manifest.get('crawledAt')}"
    date = manifest.get("commitDate") if to_commit and manifest.get("commit") == to_commit else None
    date = date or delta.get("crawledAt") or manifest.get("crawledAt") or ""
    return summaries.change(project, key, date, delta, markdown)


def transports(declared: list[dict], edges: list[dict], events: dict[str, str]) -> list[dict]:
    """The shared view of each topic and queue across projects: declared[] are each project's declarations (nodes),
    edges[] every edge that touches one, events {event id: name}. One node each, project ""."""
    out: dict[str, dict] = {}
    label_edges = [e for e in edges if e["type"] == "SETS_LABEL"]
    edges = [e for e in edges if e["type"] != "SETS_LABEL"]
    for n in declared:
        t = out.setdefault(n["id"], {"id": n["id"], "kind": n["kind"], "project": "", "name": n["name"],
                                     "description": "", "attrs": {"projects": []}, "source_file": None,
                                     "source_line": None, "url": ""})
        if n["project"] not in t["attrs"]["projects"]:
            t["attrs"]["projects"].append(n["project"])
        for k, v in n["attrs"].items():
            if k == "subscriptions":
                have = {(s.get("environment"), s.get("name")) for s in t["attrs"].get(k, [])}
                t["attrs"].setdefault(k, []).extend(s for s in v if (s.get("environment"), s.get("name")) not in have)
            elif k == "environments":
                t["attrs"][k] = sorted(set(t["attrs"].get(k, [])) | set(v))
            elif k in ("observed", "stale"):
                t["attrs"][k] = bool(t["attrs"].get(k)) or bool(v)
            else:
                t["attrs"].setdefault(k, v)
    for t in out.values():
        mine = [e for e in edges if t["id"] in (e["from_id"], e["to_id"])]
        if t["kind"] == "topic":
            producers = {e["project"] for e in mine if e["type"] == "PRODUCES_TO" and e["to_id"] == t["id"]}
            carried = [events.get(e["from_id"], e["from_id"]) for e in mine if e["type"] == "CARRIED_ON"]
            t["attrs"]["labels"] = labels.produced(label_edges, producers, carried)
            t["attrs"]["labelGaps"] = labels.gaps(t["attrs"].get("subscriptions") or [], t["attrs"]["labels"])
        t["summary"] = summaries.transport(t, mine, events)
    return list(out.values())
