"""The catalog module: detailed metadata about an organization's projects, from the catalog crawler (services, tables,
fields, endpoints, events, topics and queues, consumers, data access, ownership, and how they link), kept so that it
can be searched by its attributes and traversed for impact analysis.

The crawler runs elsewhere (on a computer with the repositories checked out) and is not changed; the collector's
uploader (notesearch/collect/catalog.py) sends its output after a successful crawl.

- ingest.py: the crawler's documents as nodes, edges, ownership areas and changes; summaries.py: their summaries
- hub.py: uploads and the catalog snapshot; repos/store.py: catalog.db
- query.py: projects, search, nodes, neighbours, impact analysis, changes (in the search server); tools.py: MCP tools and REST
  routes; ask.py: Ask's tools
- ui/catalog.js: the Catalog page (search, a node and its links, impact, changes), catalog sources in Ask, the
  quick search
"""
from .. import Module, NavEntry, Setting


class CatalogModule(Module):
    id = "catalog"
    title = "Catalog"
    uses = ("code",)  # a source link opens in the Code page when the code module runs
    ui_script = "catalog.js"
    nav = (NavEntry("catalog", "Catalog", after="people"),)
    settings = (Setting("catalog_max_depth", 4, 1, 8, "Catalog: hops impact analysis and neighbours follow at most"),
                Setting("catalog_max_nodes", 200, 10, 2000, "Catalog: nodes one traversal returns at most"))
    mcp_instructions = (
        "Catalog (the organization's projects: services, tables, fields, endpoints, events, topics and queues, "
        "consumers, data access, ownership): catalog_projects lists the projects; catalog_search finds nodes by words and attributes; catalog_node shows "
        "one with its relationships and owners; catalog_neighbors follows relationships; catalog_impact answers "
        "\"what breaks if this changes\" (downstream, with paths and certainty); catalog_changes lists what changed. "
        "Inference and Observed relationships are derived or seen in telemetry: say so, never present them as fact.")

    def __init__(self):
        self.hub = None

    def hub_start(self, hub):
        from .hub import CatalogHub
        self.hub = CatalogHub(hub)

    def hub_routes(self, hub):
        return self.hub.routes() if self.hub else []

    def hub_publish(self, out):
        if self.hub:
            self.hub.publish(out)

    def mcp_tools(self, mcp, tools):
        from .tools import register
        register(mcp, tools)

    def rest_routes(self, tools):
        from .tools import routes
        return routes(tools)

    def ask_tools(self):
        from .ask import TOOLS
        return TOOLS


MODULE = CatalogModule()
