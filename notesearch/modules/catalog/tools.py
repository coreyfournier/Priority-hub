"""The catalog module in the search server: MCP tools (catalog_projects, catalog_search, catalog_node, catalog_neighbors, catalog_impact,
catalog_changes) and REST routes under /api/v1/catalog/."""
from mcp.server.mcpserver import Context
from starlette.routing import Route

from .. import ServerContext
from . import query

FILTERS = ("pii", "documented", "stale", "observed")


def _flags(get, flag) -> dict:
    """Attribute filters from text: "true"/"false" for the yes-no ones."""
    out = {}
    for k in FILTERS:
        v = get(k)
        if v not in (None, ""):
            out[k] = flag(v)
    for k in ("http_method", "entry_kind", "environment", "vertical"):
        if get(k):
            out[k] = get(k)
    return out


def fmt_search(r: dict) -> str:
    if not r["results"]:
        return "Nothing in the catalog matched. Try fewer words, an id, or a kind or project filter."
    lines = [f"{r['total']} match(es)."]
    if r.get("facets"):
        lines.append("By kind: " + ", ".join(f"{k} {n}" for k, n in r["facets"]["kind"])
                     + (" | by project: " + ", ".join(f"{k} {n}" for k, n in r["facets"]["project"][:12])
                        if r["facets"]["project"] else ""))
    for h in r["results"]:
        where = f"{h['project'] or 'shared'}" + (f", {h['org_name']}" if h.get("org_name") else "")
        lines.append(f"- [{h['kind']}] {h['id']} ({where})" + (f" | {h['url']}" if h.get("url") else "")
                     + f"\n  {h['summary'][:700]}")
    return "\n".join(lines)


def fmt_node(n: dict) -> str:
    lines = [f"[{n['kind']}] {n['id']} in {n['project'] or 'several projects'}"
             + (f" ({n['org_name']})" if n.get("org_name") else "") + (f" | {n['url']}" if n.get("url") else ""),
             n["summary"]]
    if n["owners"]:
        lines.append(n["owners"])
    if n["also_in"]:
        lines.append("Also declared in: " + ", ".join(n["also_in"]))
    for group, edges in n["edges"].items():
        total = n["edge_counts"][group]
        lines.append(f"{group} ({total}{', first ' + str(len(edges)) if total > len(edges) else ''}):")
        for e in edges:
            extra = ", ".join(f"{k} {e[k]}" for k in ("consumer", "subscription", "operation", "reason", "mechanism", "messageType")
                              if e.get(k))
            lines.append(f"  - {e['node']}" + (f" [{e['project']}]" if e.get("project") else "") + f" ({e['how']})"
                         + (f"; {extra}" if extra else ""))
    return "\n".join(lines)


def fmt_neighbors(r: dict) -> str:
    if not r["results"]:
        return f"No neighbours of {r['start']} along those edges."
    lines = [f"From {r['start']}" + (" (capped: raise catalog_max_nodes in Settings for more)" if r["capped"] else "")]
    for f in r["results"]:
        arrow = "→" if f["direction"] == "out" else "←"
        lines.append(f"- depth {f['depth']}: {f['from']} {arrow}{f['via']}{arrow} [{f['kind']}] {f['node']}"
                     + (f" ({f['project']})" if f["project"] else "") + f" — {f['how']}")
    return "\n".join(lines)


def fmt_impact(r: dict) -> str:
    s = r["start"]
    if not r["total"]:
        return f"Nothing in the catalog depends on [{s['kind']}] {s['id']} (within {r['depth']} hops)."
    lines = [f"Impact of changing [{s['kind']}] {s['id']} ({s['project'] or 'shared'}): {r['total']} affected, within "
             f"{r['depth']} hops" + (f"; capped at {r['max_nodes']} (catalog_max_nodes in Settings)" if r["capped"] else "")
             + ". Certainty is the weakest hop on the path: Exact (read from source), Inference (derived), Observed "
             "(seen in telemetry)."]
    for project, hits in sorted(r["projects"].items()):
        lines.append(f"\n## {project} ({len(hits)})")
        owners = {h["owners"] for h in hits if h["owners"]}
        for h in hits:
            path = " → ".join(f"{p['type']} ({p['how']})" for p in h["path"])
            lines.append(f"- [{h['kind']}] {h['node']}: {h['relation']}; certainty {h['certainty']}; path: {path}"
                         + (f" | {h['url']}" if h.get("url") else ""))
        if owners:
            lines.append("  " + " ".join(sorted(owners))[:600])
    return "\n".join(lines)


def fmt_changes(r: dict) -> str:
    if not r["changes"]:
        return "No catalog changes in that range."
    return "\n".join(f"- {c['date'][:10]} {c['project']}: {c['summary'][:500]}" for c in r["changes"])


def fmt_projects(r: dict) -> str:
    if not r["projects"]:
        return "No projects in the catalog yet."
    lines = [f"{len(r['projects'])} project(s):"]
    for p in r["projects"]:
        k = ", ".join(f"{n} {kind}" for kind, n in sorted(p["kinds"].items()) if kind not in ("rollup", "change"))
        lines.append(f"- {p['name']} ({p['service']}){' [' + p['org_name'] + ']' if p['org_name'] else ''}: {k}; "
                     f"crawled {p['crawled_at'][:10]} at {p['commit'] or '?'}")
    if r["shared"]:
        lines.append("Shared topics and queues: " + ", ".join(f"{n} {k}" for k, n in sorted(r["shared"].items())))
    return "\n".join(lines)


def register(mcp, tools: ServerContext) -> None:
    @mcp.tool()
    def catalog_projects(org: str | None = None, ctx: Context = None) -> str:
        """The projects in the catalog: each one's service id (for catalog_node or catalog_impact), what it holds
        (tables, endpoints, events, consumers, ...) and when it was last crawled.

        Args:
            org: Optional organization (name or id).
        """
        return fmt_projects(tools.call(query.projects, user=tools.user(ctx), org=org))

    @mcp.tool()
    def catalog_search(query: str = "", kind: str | None = None, project: str | None = None, pii: bool | None = None,
                       documented: bool | None = None, stale: bool | None = None, observed: bool | None = None,
                       http_method: str | None = None, entry_kind: str | None = None, environment: str | None = None,
                       org: str | None = None, limit: int = 15, ctx: Context = None) -> str:
        """Search the catalog of the user's organizations' projects (services, tables, fields, endpoints, events,
        topics, queues, consumers, entry points, Cosmos containers, settings, ownership, changes) by words and
        attributes. Each result has an id (use catalog_node or catalog_impact on it) and a summary that says what
        writes, reads, consumes or produces it. Inferred and telemetry-only facts are marked.

        Args:
            query: Words, ids or names, e.g. "sbt-order-events", "Orders written by", "CustomerEmail". OR between
                words for alternatives; word* for a prefix. May be empty when filtering.
            kind: One or more (comma separated): service, table, field, endpoint, event, topic, queue, consumer, entry,
                cosmos, azure, dependency, datastore, setting, rollup (per-project gaps: undocumented consumers,
                unresolved settings, stale transports), change.
            project: Project name(s), comma separated.
            pii: Only tables/fields with (true) or without (false) PII.
            documented: Consumers with (true) or without (false) a purpose comment.
            stale: Topics/queues declared in source but missing in Azure.
            observed: Topics/queues seen in telemetry.
            http_method: Endpoints by method, e.g. POST.
            entry_kind: Entry points by kind: http, function, consumer, hosted, processor.
            environment: e.g. prod.
            org: Organization name or id, when the user is in more than one.
            limit: Maximum results (1-100).
        """
        filters = {k: v for k, v in (("pii", pii), ("documented", documented), ("stale", stale), ("observed", observed),
                                     ("http_method", http_method), ("entry_kind", entry_kind),
                                     ("environment", environment)) if v is not None}
        return fmt_search(tools.call(query_search, query, kind, project, limit, user=tools.user(ctx), org=org,
                                     facets=True, **filters))

    @mcp.tool()
    def catalog_node(node_id: str, project: str | None = None, org: str | None = None, ctx: Context = None) -> str:
        """One catalog node: its summary, attributes, owners (from the most specific ownership area of its source
        file), source link, and every relationship in and out, each saying how it is known.

        Args:
            node_id: An id from catalog_search (e.g. "orders-service.dbo.Orders", "topic:sbt-order-events"), or a
                project or topic name.
            project: Optional project, when the id is declared in several.
            org: Optional organization (name or id).
        """
        return fmt_node(tools.call(query.node, node_id, project, user=tools.user(ctx), org=org))

    @mcp.tool()
    def catalog_neighbors(node_id: str, direction: str = "both", types: str | None = None, depth: int = 1,
                          include_inferred: bool = True, include_observed: bool = True, org: str | None = None,
                          ctx: Context = None) -> str:
        """Nodes linked to a catalog node, up to depth hops, along relationships of the given types.

        Args:
            node_id: The node's id.
            direction: out (what it points to), in (what points to it) or both.
            types: Relationship types, comma separated: CONSUMES_FROM, PRODUCES_TO, REFERENCES, CONSUMES_CONTRACT,
                CARRIED_ON, EXPOSES, WRITES, READS, HAS_FIELD. Empty: all.
            depth: Hops (capped by catalog_max_depth in Settings).
            include_inferred: Follow derived (Inference) relationships.
            include_observed: Follow relationships seen only in telemetry.
            org: Optional organization (name or id).
        """
        return fmt_neighbors(tools.call(query.neighbors, node_id, direction, types, depth, user=tools.user(ctx), org=org,
                                        include_inferred=include_inferred, include_observed=include_observed))

    @mcp.tool()
    def catalog_impact(node_id: str, depth: int | None = None, include_inferred: bool = True,
                       include_observed: bool = True, org: str | None = None, ctx: Context = None) -> str:
        """Impact analysis: what depends on a catalog node, downstream, grouped by project with owners. Follows a
        table's readers and writers, a field's table and the endpoints exposing it, an event's topics and contract
        consumers, a topic's consumers, a consumer's entry point, what an entry point writes, and what a service
        produces to. Each affected node comes with its path and the certainty of its weakest hop.

        Args:
            node_id: The node to change, e.g. a table, field, event, topic or service id (catalog_search finds it).
            depth: Hops to follow (default and cap: catalog_max_depth in Settings).
            include_inferred: Follow derived (Inference) relationships.
            include_observed: Follow relationships seen only in telemetry.
            org: Optional organization (name or id).
        """
        return fmt_impact(tools.call(query.impact, node_id, depth, user=tools.user(ctx), org=org,
                                     include_inferred=include_inferred, include_observed=include_observed))

    @mcp.tool()
    def catalog_changes(project: str | None = None, since: str | None = None, limit: int = 20, org: str | None = None,
                        ctx: Context = None) -> str:
        """What changed in the catalog: one entry per crawl that changed a project (nodes and relationships added,
        removed, changed), newest first.

        Args:
            project: Project name(s), comma separated.
            since: Only changes on or after this date (YYYY-MM-DD).
            limit: Maximum entries (1-100).
            org: Optional organization (name or id).
        """
        return fmt_changes(tools.call(query.changes, project, since, limit, user=tools.user(ctx), org=org))


def query_search(q, kind, project, limit, **kw):
    return query.search(q, kind, project, limit, **kw)


def routes(tools: ServerContext) -> list:
    def search(request):
        p = request.query_params
        return query.search(p.get("q", ""), p.get("kind") or None, p.get("project") or None,
                            tools.int(p.get("limit"), "limit", 20), user=tools.request_user(request),
                            org=p.get("org") or None, facets=tools.flag(p.get("facets")), **_flags(p.get, tools.flag))

    def node(request):
        p = request.query_params
        return query.node(p.get("id", ""), p.get("project") or None, user=tools.request_user(request),
                          org=p.get("org") or None)

    def neighbors(request):
        p = request.query_params
        return query.neighbors(p.get("id", ""), p.get("direction") or "both", p.get("types") or None,
                               tools.int(p.get("depth"), "depth", 1), user=tools.request_user(request),
                               org=p.get("org") or None, include_inferred=p.get("inferred") != "0",
                               include_observed=p.get("observed") != "0")

    def impact(request):
        p = request.query_params
        return query.impact(p.get("id", ""), tools.int(p.get("depth"), "depth", None), user=tools.request_user(request),
                            org=p.get("org") or None, include_inferred=p.get("inferred") != "0",
                            include_observed=p.get("observed") != "0")

    def projects(request):
        return query.projects(user=tools.request_user(request), org=request.query_params.get("org") or None)

    def changes(request):
        p = request.query_params
        return query.changes(p.get("project") or None, p.get("since") or None, tools.int(p.get("limit"), "limit", 20),
                             user=tools.request_user(request), org=p.get("org") or None)

    return [Route("/catalog/search", tools.json(search)), Route("/catalog/node", tools.json(node)),
            Route("/catalog/neighbors", tools.json(neighbors)), Route("/catalog/impact", tools.json(impact)),
            Route("/catalog/changes", tools.json(changes)), Route("/catalog/projects", tools.json(projects))]
