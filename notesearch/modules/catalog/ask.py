"""The catalog module's tools for Ask (notesearch/hub/ask.py), which call the search server's catalog routes as the
person. The text is the same as the MCP tools give (tools.py)."""
from .. import AskTool
from . import tools


def _source(label, r: dict) -> str:
    return label({"type": "catalog", "title": f"{r.get('kind', 'catalog')}: {r.get('id', '')}", "url": r.get("url") or "",
                  "catalog_id": r.get("id", ""), "project": r.get("project") or "",
                  "note_id": "", "section_id": "", "date": ""})


def search(get, label, a):
    r = get("catalog/search", q=a.get("query", ""), kind=a.get("kind"), project=a.get("project"), limit=10, facets=1,
            **{k: a[k] for k in ("pii", "documented", "stale", "observed", "http_method", "entry_kind") if k in a})
    for h in r.get("results", []):
        h["id"] = f"[{_source(label, h)}] {h['id']}"
    return tools.fmt_search(r), f"{r.get('total', 0)} catalog match(es) for “{a.get('query', '')}”"


def node(get, label, a):
    r = get("catalog/node", id=a.get("node_id") or a.get("id"), project=a.get("project"))
    return f"[{_source(label, r)}] " + tools.fmt_node(r)[:6000], f"read {r['id']}"


def neighbors(get, label, a):
    r = get("catalog/neighbors", id=a.get("node_id") or a.get("id"), direction=a.get("direction") or "both",
            types=a.get("types"), depth=a.get("depth") or 1)
    return tools.fmt_neighbors(r)[:6000], f"{len(r['results'])} neighbour(s) of {r['start']}"


def impact(get, label, a):
    r = get("catalog/impact", id=a.get("node_id") or a.get("id"), depth=a.get("depth"),
            inferred="0" if a.get("include_inferred") is False else None,
            observed="0" if a.get("include_observed") is False else None)
    return tools.fmt_impact(r)[:8000], f"impact of {r['start']['id']}: {r['total']} affected"


def changes(get, label, a):
    r = get("catalog/changes", project=a.get("project"), since=a.get("since"), limit=a.get("limit") or 20)
    return tools.fmt_changes(r), f"{len(r['changes'])} catalog change(s)"


TOOLS = {
    "catalog_search": AskTool("Search the project catalog (services, tables, fields, endpoints, events, topics, queues, "
                              "consumers, ownership, changes) by words and attributes. args: query, kind, project, pii, "
                              "documented, stale, observed, http_method, entry_kind", search),
    "catalog_node": AskTool("One catalog node with its relationships, owners and source link. args: node_id, project",
                            node),
    "catalog_neighbors": AskTool("Nodes linked to a catalog node. args: node_id, direction (out/in/both), types, depth",
                                 neighbors),
    "catalog_impact": AskTool("What depends on a catalog node (impact analysis), with paths and certainty. args: node_id, "
                              "depth, include_inferred, include_observed", impact),
    "catalog_changes": AskTool("Catalog changes by project and date. args: project, since (YYYY-MM-DD), limit", changes),
}
