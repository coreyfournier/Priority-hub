"""Catalog queries over the published snapshot (in the search server): search by words and attributes, a node with
its links and owners, neighbours, impact analysis, and changes. Every query is for one person and sees only the
organizations in their scope (notesearch/access.py); attribute kinds their scope hides are left out.

Impact analysis follows what depends on a node, downstream, by rules per relationship (IMPACT below): a table's
readers and writers, a field's table and the endpoints exposing it, an event's topics and contract consumers, a
topic's consumers, a consumer's entry point, what an entry point writes, what a service produces to. Each hit carries
its path, and every hop says how it is known; inferred and observed hops can be left out, and a path that includes
one is marked, never presented as fact. Depth and size are capped by the catalog_max_depth and catalog_max_nodes
settings (Settings > System).
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path

from ... import access
from ...core import QueryError
from .repos.snapshot import SqliteCatalogSnapshot
from .summaries import how, owner_text, owners_for

CATALOG_DIR = Path(os.environ.get("HUB_PUBLISHED_DIR", "/hub-published")) / "catalog"
DEFAULTS = {"catalog_max_depth": 4, "catalog_max_nodes": 200}
KINDS = ("service", "table", "field", "endpoint", "event", "topic", "queue", "consumer", "entry", "cosmos", "azure",
         "dependency", "datastore", "setting", "label", "rollup", "change")
RESOLUTIONS = ("Exact", "Inference", "Observed")
_lock = threading.RLock()
_open = {"id": None, "db": None}


# ------------------------------------------------------------------ the snapshot

def _db() -> SqliteCatalogSnapshot:
    with _lock:
        try:
            snap = (CATALOG_DIR / "CURRENT").read_text().strip()
        except (FileNotFoundError, NotADirectoryError):
            raise QueryError("No catalog has been uploaded yet (see the collector's catalog upload).", 503)
        if _open["id"] != snap:
            old = _open["db"]
            _open.update(id=snap, db=SqliteCatalogSnapshot(CATALOG_DIR / "snapshots" / snap / "catalog.db"))
            if old:
                old.close()
        return _open["db"]


def limits() -> dict:
    s = {**DEFAULTS, **{k: v for k, v in _db().settings().items() if k in DEFAULTS}}
    return {k: int(v) for k, v in s.items()}


def _orgs(user: int, org=None) -> tuple[access.Scope, list[int]]:
    scope = access.scope(user)
    orgs = list(scope.orgs)
    if org not in (None, ""):
        want = str(org).strip().lower()
        orgs = [o for o in orgs if str(o) == want or scope.org_names.get(o, "").lower() == want]
        if not orgs:
            raise QueryError(f"You aren't in an organization {org!r}.", 404)
    return scope, orgs


# ------------------------------------------------------------------ what a person may see

def _visible_node(n: dict, scope: access.Scope) -> dict:
    """A node as this person may see it: attribute kinds their scope hides are left out (nothing is hidden today)."""
    out = {**n, "org_name": scope.org_names.get(n["org"], "")}
    if scope.hidden:
        a = dict(out["attrs"])
        if not scope.shows("pii"):
            a.pop("pii", None)
            a["fields"] = [{k: v for k, v in f.items() if k != "pii"} for f in a.get("fields", [])]
        if not scope.shows("runtime"):
            for k in ("observed", "subscriptions", "environments"):
                a.pop(k, None)
        out["attrs"] = a
        out["summary"] = out.get("description") or ""  # summaries mix every kind of attribute
    return out


def _visible_edges(edges: list[dict], scope: access.Scope) -> list[dict]:
    if scope.shows("runtime"):
        return edges
    return [e for e in edges if e["resolution"] != "Observed"]


# ------------------------------------------------------------------ search

def _match(query: str) -> str:
    """Words as an FTS5 query: each term must appear (a term with dots or dashes is a phrase); OR between terms in
    capitals gives alternatives; a trailing * matches a prefix."""
    parts = re.findall(r'"([^"]+)"|(\S+)', query or "")
    out = []
    for quoted, word in parts:
        if word == "OR":
            out.append("OR")
            continue
        t = (quoted or word).replace('"', "")
        prefix = t.endswith("*")
        t = t.rstrip("*")
        if not t.strip():
            continue
        out.append(f'"{t}"' + ("*" if prefix else ""))
    return " ".join(out)


def _attr_ok(n: dict, f: dict) -> bool:
    a = n["attrs"]
    if f.get("pii") is not None and bool(a.get("pii")) != f["pii"]:
        return False
    if f.get("documented") is not None and (n["kind"] != "consumer" or bool(a.get("documented")) != f["documented"]):
        return False
    if f.get("stale") is not None and bool(a.get("stale")) != f["stale"]:
        return False
    if f.get("observed") is not None and bool(a.get("observed")) != f["observed"]:
        return False
    if f.get("http_method") and (a.get("httpMethod") or "").upper() != f["http_method"].upper():
        return False
    if f.get("entry_kind") and a.get("entryKind") != f["entry_kind"]:
        return False
    if f.get("environment") and f["environment"] not in (a.get("environments") or []) \
            and a.get("environment") != f["environment"]:
        return False
    if f.get("vertical") and a.get("vertical") != f["vertical"]:
        return False
    return True


def search(query: str = "", kind: str | None = None, project: str | None = None, limit: int = 20, *, user: int,
           org=None, facets: bool = False, **filters) -> dict:
    """Nodes matching words and/or filters (kind, project, and attribute filters: pii, documented, stale, observed,
    http_method, entry_kind, environment, vertical), best first. facets: counts per kind and project."""
    scope, orgs = _orgs(user, org)
    kinds = [k.strip() for k in (kind or "").split(",") if k.strip()]
    if bad := [k for k in kinds if k not in KINDS]:
        raise QueryError(f"Unknown kind {bad[0]!r}; one of: {', '.join(KINDS)}.")
    projects = [p.strip() for p in (project or "").split(",") if p.strip()]
    limit = max(1, min(int(limit), 100))
    db = _db()
    match = _match(query)
    with _lock:
        if match:
            try:
                hits = db.search(orgs, match, kinds, projects, 500)
            except ValueError as e:
                raise QueryError(f"Can't search for that: {e}")
        else:
            if not kinds and not projects:
                raise QueryError("Give words to search for, or a kind or project to list.")
            hits = [{"org_id": n["org"], "project": n["project"], "id": n["id"], "kind": n["kind"], "rank": 0}
                    for p in (projects or [x["name"] for x in db.projects(orgs)])
                    for n in db.project_nodes(orgs, p, kinds or list(KINDS))]
            hits += [{"org_id": n["org"], "project": "", "id": n["id"], "kind": n["kind"], "rank": 0}
                     for n in db.project_nodes(orgs, "", kinds or ["topic", "queue"])] if not projects else []
        rows = {(n["org"], n["project"], n["id"]): n for n in db.nodes(orgs, list({h["id"] for h in hits}))}
        changes = {}
        if any(h["kind"] == "change" for h in hits):
            for c in db.changes(orgs, [], "", 1000):
                changes[(c["org"], c["project"], f"change:{c['key']}")] = c
    results, counted = [], []
    for h in hits:
        key = (h["org_id"], h["project"], h["id"])
        if h["kind"] == "change":
            c = changes.get(key)
            if c:
                counted.append(("change", c["project"]))
                results.append({"id": h["id"], "kind": "change", "project": c["project"], "org": c["org"],
                                "org_name": scope.org_names.get(c["org"], ""), "name": f"{c['project']} change",
                                "date": c["date"], "summary": c["summary"][:600]})
            continue
        n = rows.get(key)
        if not n or not _attr_ok(n, filters):
            continue
        counted.append((n["kind"], n["project"]))
        n = _visible_node(n, scope)
        results.append({"id": n["id"], "kind": n["kind"], "project": n["project"], "org": n["org"],
                        "org_name": n["org_name"], "name": n["name"], "url": n["url"],
                        "source": f"{n['source_file']}:{n['source_line']}" if n.get("source_line") else n.get("source_file"),
                        "summary": n["summary"]})
    out = {"results": results[:limit], "total": len(results)}
    if facets:
        by = lambda i: sorted(((k, sum(1 for c in counted if c[i] == k)) for k in {c[i] for c in counted}),
                              key=lambda kv: (-kv[1], kv[0]))
        out["facets"] = {"kind": by(0), "project": [kv for kv in by(1) if kv[0]]}
    return out


# ------------------------------------------------------------------ one node

def _find(db, orgs, node_id: str, project: str | None = None) -> list[dict]:
    rows = db.nodes(orgs, [node_id])
    if not rows and not node_id.startswith(("topic:", "queue:", "service:")):
        rows = db.nodes(orgs, [f"topic:{node_id}", f"queue:{node_id}", f"service:{node_id}"])
    if project:
        rows = [r for r in rows if r["project"] in (project, "")]
    if not rows:
        raise QueryError(f"No catalog node {node_id!r}. catalog_search finds ids.", 404)
    return rows


def _owners(db, orgs, n: dict) -> str:
    if not n["project"]:
        return ""
    return owner_text(owners_for(n.get("source_file"), db.areas(orgs, n["project"])))


def _edge_view(e: dict, other: str, names: dict) -> dict:
    return {"type": e["type"], "node": other, "name": names.get(other, other), "project": e["project"],
            "how": how(e), "resolution": e["resolution"], "confidence": e["confidence"], "evidence": e["evidence"],
            "environment": e["environment"],
            **{k: e["props"][k] for k in ("consumer", "subscription", "operation", "purpose", "reason", "setting",
                                          "mechanism", "messageType") if e["props"].get(k)}}


def node(node_id: str, project: str | None = None, *, user: int, org=None, edges_per_type: int = 25) -> dict:
    """A node with its attributes, owners (from the most specific ownership area of its source), link, and its edges
    grouped by type and direction."""
    scope, orgs = _orgs(user, org)
    db = _db()
    with _lock:
        rows = _find(db, orgs, node_id, project)
        n = rows[0]
        ids = [n["id"]]
        out_e = _visible_edges(db.edges(orgs, ids, "out"), scope)
        in_e = _visible_edges(db.edges(orgs, ids, "in"), scope)
        names = {x["id"]: x["name"] for x in db.nodes(orgs, list({e["to_id"] for e in out_e} | {e["from_id"] for e in in_e}))}
        owners = _owners(db, orgs, n) if scope.shows("ownership") else ""
    groups: dict[str, list] = {}
    for e in out_e:
        groups.setdefault(f"{e['type']} →", []).append(_edge_view(e, e["to_id"], names))
    for e in in_e:
        groups.setdefault(f"← {e['type']}", []).append(_edge_view(e, e["from_id"], names))
    v = _visible_node(n, scope)
    return {**{k: v[k] for k in ("id", "kind", "project", "org", "org_name", "name", "description", "attrs",
                                  "source_file", "source_line", "url", "summary")},
            "owners": owners, "also_in": [r["project"] for r in rows[1:] if r["project"]],
            "edges": {k: g[:edges_per_type] for k, g in groups.items()},
            "edge_counts": {k: len(g) for k, g in groups.items()}}


# ------------------------------------------------------------------ traversal

def _allowed(e: dict, inferred: bool, observed: bool) -> bool:
    return not ((e["resolution"] == "Inference" and not inferred) or (e["resolution"] == "Observed" and not observed))


def neighbors(node_id: str, direction: str = "both", types: str | None = None, depth: int = 1, *, user: int,
              org=None, include_inferred: bool = True, include_observed: bool = True) -> dict:
    """Nodes reachable in up to depth hops along edges of the given types, in the given direction (out, in, both)."""
    if direction not in ("out", "in", "both"):
        raise QueryError("direction is out, in or both.")
    scope, orgs = _orgs(user, org)
    cap = limits()
    depth = max(1, min(int(depth), cap["catalog_max_depth"]))
    type_list = [t.strip() for t in (types or "").split(",") if t.strip()] or None
    db = _db()
    with _lock:
        start = _find(db, orgs, node_id)[0]
        seen, frontier, found = {start["id"]}, [start["id"]], []
        for level in range(1, depth + 1):
            nxt = []
            for d in ("out", "in"):
                if direction not in (d, "both"):
                    continue
                for e in _visible_edges(db.edges(orgs, frontier, d, type_list), scope):
                    if not _allowed(e, include_inferred, include_observed):
                        continue
                    other = e["to_id"] if d == "out" else e["from_id"]
                    if other in seen:
                        continue
                    seen.add(other)
                    nxt.append(other)
                    found.append({"node": other, "depth": level, "via": e["type"], "direction": d,
                                  "from": e["from_id"] if d == "out" else e["to_id"], "how": how(e),
                                  "resolution": e["resolution"]})
                    if len(found) >= cap["catalog_max_nodes"]:
                        break
            frontier = nxt
            if not frontier or len(found) >= cap["catalog_max_nodes"]:
                break
        info = {x["id"]: x for x in db.nodes(orgs, [f["node"] for f in found])}
    for f in found:
        x = info.get(f["node"])
        f.update(kind=x["kind"] if x else "external", name=x["name"] if x else f["node"],
                 project=x["project"] if x else "")
    return {"start": start["id"], "results": found, "capped": len(found) >= cap["catalog_max_nodes"],
            "max_depth": cap["catalog_max_depth"]}


# what depends on a node: (direction from it, edge type, label for the hit)
IMPACT = {
    "table": [("in", "READS", "reads it"), ("in", "WRITES", "writes it")],
    "cosmos": [("in", "READS", "reads it"), ("in", "WRITES", "writes it")],
    "field": [("in", "HAS_FIELD", "its table"), ("in", "EXPOSES", "exposes it")],
    "event": [("out", "CARRIED_ON", "carries it"), ("in", "CONSUMES_CONTRACT", "consumes the contract")],
    "topic": [("in", "CONSUMES_FROM", "consumes from it"), ("in", "REFERENCES", "refers to it")],
    "queue": [("in", "CONSUMES_FROM", "consumes from it"), ("in", "REFERENCES", "refers to it")],
    "entry": [("out", "WRITES", "it writes")],
    "endpoint": [("out", "WRITES", "it writes")],
    "service": [("out", "PRODUCES_TO", "it produces to")],
}
FOLLOW_FROM_WRITERS = False  # a writer is affected by a table change, but what it writes next isn't downstream of it


def impact(node_id: str, depth: int | None = None, *, user: int, org=None, include_inferred: bool = True,
           include_observed: bool = True) -> dict:
    """What depends on a node, downstream, grouped by project with owners; each hit with its path."""
    scope, orgs = _orgs(user, org)
    cap = limits()
    depth = max(1, min(int(depth or cap["catalog_max_depth"]), cap["catalog_max_depth"]))
    db = _db()
    with _lock:
        start = _find(db, orgs, node_id)[0]
        kinds = {start["id"]: start["kind"]}
        paths = {start["id"]: []}
        frontier, hits, capped = [start["id"]], [], False
        for level in range(1, depth + 1):
            nxt = []
            for cur in frontier:
                for d, etype, label in IMPACT.get(kinds.get(cur, ""), []):
                    for e in _visible_edges(db.edges(orgs, [cur], d, [etype]), scope):
                        if not _allowed(e, include_inferred, include_observed):
                            continue
                        targets = [e["to_id"] if d == "out" else e["from_id"]]
                        # a consumer edge names the consumer: it, not just its service, is affected
                        if etype in ("CONSUMES_FROM", "CONSUMES_CONTRACT") and e["props"].get("consumer"):
                            targets = [e["props"]["consumer"]]
                        for t in targets:
                            if t in paths:
                                continue
                            hop = {"type": etype, "from": cur, "to": t, "how": how(e), "resolution": e["resolution"]}
                            paths[t] = paths[cur] + [hop]
                            hits.append({"node": t, "depth": level, "relation": label or etype.lower()})
                            if not (label == "writes it" and not FOLLOW_FROM_WRITERS):
                                nxt.append(t)
                            if len(hits) >= cap["catalog_max_nodes"]:
                                capped = True
                                break
                        if capped:
                            break
                    if capped:
                        break
                if capped:
                    break
            if nxt:
                for x in db.nodes(orgs, nxt):
                    kinds.setdefault(x["id"], x["kind"])
                # a consumer leads to its entry point (same file and method), which leads to what it writes
                for cid in [t for t in nxt if kinds.get(t) == "consumer"]:
                    c = next((x for x in db.nodes(orgs, [cid])), None)
                    if not c:
                        continue
                    for ent in db.project_nodes(orgs, c["project"], ["entry"]):
                        a = ent["attrs"]
                        if ent["source_file"] == c["source_file"] and \
                                c["attrs"].get("method") == f"{a.get('entryClass')}.{a.get('entryMethod')}" \
                                and ent["id"] not in paths:
                            paths[ent["id"]] = paths[cid] + [{"type": "RUNS", "from": cid, "to": ent["id"],
                                                              "how": "same file and method", "resolution": "Exact"}]
                            kinds[ent["id"]] = "entry"
                            hits.append({"node": ent["id"], "depth": level, "relation": "its entry point"})
                            nxt.append(ent["id"])
            frontier = nxt
            if not frontier or capped:
                break
        info = {x["id"]: x for x in db.nodes(orgs, [h["node"] for h in hits])}
        owners_cache: dict[str, list] = {}

        def owners(x):
            if not scope.shows("ownership") or not x or not x["project"]:
                return ""
            if x["project"] not in owners_cache:
                owners_cache[x["project"]] = db.areas(orgs, x["project"])
            return owner_text(owners_for(x.get("source_file"), owners_cache[x["project"]]))

        by_project: dict[str, list] = {}
        for h in hits:
            x = info.get(h["node"])
            path = paths[h["node"]]
            weakest = "Observed" if any(p["resolution"] == "Observed" for p in path) else \
                "Inference" if any(p["resolution"] == "Inference" for p in path) else "Exact"
            by_project.setdefault(x["project"] if x else "(outside the catalog)", []).append({
                **h, "kind": x["kind"] if x else "external", "name": x["name"] if x else h["node"],
                "url": x["url"] if x else "", "owners": owners(x), "certainty": weakest, "path": path})
    return {"start": {"id": start["id"], "kind": start["kind"], "name": start["name"], "project": start["project"]},
            "projects": by_project, "total": len(hits), "capped": capped, "depth": depth,
            "max_depth": cap["catalog_max_depth"], "max_nodes": cap["catalog_max_nodes"]}


# ------------------------------------------------------------------ projects

def projects(*, user: int, org=None) -> dict:
    """The crawled projects with their node counts per kind, and the shared topics and queues (project "")."""
    scope, orgs = _orgs(user, org)
    db = _db()
    with _lock:
        rows = db.projects(orgs)
        counts = db.kind_counts(orgs)
    by: dict[tuple, dict] = {}
    for c in counts:
        by.setdefault((c["org"], c["project"]), {})[c["kind"]] = c["n"]
    out = [{"name": r["name"], "org": r["org_id"], "org_name": scope.org_names.get(r["org_id"], ""),
            "service": f"service:{r['name']}", "branch": r["branch"], "commit": r["commit_id"][:12],
            "commit_date": r["commit_date"], "crawled_at": r["crawled_at"], "remote_url": r["remote_url"],
            "errors": r["errors"], "kinds": by.get((r["org_id"], r["name"]), {})} for r in rows]
    shared = {}
    for (o, p), k in by.items():
        if not p:
            for kind, n in k.items():
                shared[kind] = shared.get(kind, 0) + n
    return {"projects": out, "shared": shared}


# ------------------------------------------------------------------ changes

def changes(project: str | None = None, since: str | None = None, limit: int = 20, *, user: int, org=None) -> dict:
    scope, orgs = _orgs(user, org)
    projects = [p.strip() for p in (project or "").split(",") if p.strip()]
    if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", since):
        raise QueryError("since is a date, YYYY-MM-DD.")
    with _lock:
        rows = _db().changes(orgs, projects, since or "", max(1, min(int(limit), 100)))
    return {"changes": [{**r, "org_name": scope.org_names.get(r["org"], "")} for r in rows]}
