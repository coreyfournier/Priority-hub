"""The catalog module: detailed metadata about an organization's projects, from the catalog crawler (services, tables,
fields, endpoints, events, topics and queues, consumers, data access, ownership, and how they link), kept so that it
can be searched by its attributes and traversed for impact analysis.

The crawler runs elsewhere (on a computer with the repositories checked out) and is not changed; the collector's
uploader (notesearch/collect/catalog.py) sends its output after a successful crawl.

- ingest.py: the crawler's documents as nodes, edges, ownership areas and changes; summaries.py: their summaries
- hub.py: uploads and the catalog snapshot; repos/store.py: catalog.db
"""
from .. import Module


class CatalogModule(Module):
    id = "catalog"
    title = "Catalog"
    uses = ("code",)  # a source link opens in the Code page when the code module runs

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


MODULE = CatalogModule()
