"""The code module: each chosen repository's code, fetched by the GitHub and Azure DevOps connectors, kept in code.db and
a search index where any piece of three or more characters can be found (which suits identifiers), and searched
through search_code, read_code_file and list_repos, the REST API, Ask and the Code page.

Which repositories are chosen, and what is known about them, is the core's repository list (hub/repositories.py);
this module keeps their files.

- hub.py: the store, the collectors' code sync, publishing the code snapshot
- search.py: code search over the published snapshot (in the search server)
- tools.py: MCP tools and REST routes; ask.py: Ask's tools
- ui/code.js: the Code page, code in the quick search, code files opened from Ask
"""
from .. import Module, NavEntry


class CodeModule(Module):
    id = "code"
    title = "Code"
    ui_script = "code.js"
    nav = (NavEntry("code", "Code", after="people"),)
    mcp_instructions = (
        "Code: list_repos shows the user's repositories with their aliases, project, version (v1/v2), status and "
        "descriptions (names have changed over time and some projects exist in both GitHub and Azure DevOps); "
        "search_code finds files containing exact identifiers or text (OR and parentheses for alternatives); "
        "read_code_file reads a file.")

    def __init__(self):
        self.hub = None  # hub.CodeHub, once the hub started it

    # the hub
    def hub_start(self, hub):
        from .hub import CodeHub
        self.hub = CodeHub(hub)

    def hub_routes(self, hub):
        return self.hub.routes() if self.hub else []

    def hub_publish(self, out):
        if self.hub:
            self.hub.publish(out)

    def collector_config(self, connector, user):
        if self.hub and connector.get("type") in ("github", "azure_devops"):
            return {"code_repos": self.hub.code_repos(connector, user)}
        return {}

    def repo_details(self, org, repos):
        if self.hub:
            state = self.hub.store.state(org)
            for r in repos:
                s = state.get(r["key"], {})
                r.update({k: s.get(k, d) for k, d in (("indexed_commit", ""), ("indexed_branch", ""),
                          ("indexed_at", None), ("files", 0), ("bytes", 0), ("code_message", ""))})

    # the search server
    def mcp_tools(self, mcp, tools):
        from .tools import register
        register(mcp, tools)

    def rest_routes(self, tools):
        from .tools import routes
        return routes(tools)

    # Ask
    def ask_tools(self):
        from .ask import TOOLS
        return TOOLS


MODULE = CodeModule()
