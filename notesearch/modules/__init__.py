"""Modules: features that plug into Priority Hub and can be left out (code search, the catalog, ...).

A module is a package with a MODULE object, a subclass of Module. It is found in this package (notesearch/modules/<id>)
or, for a package installed on its own, through the Python entry point group "priorityhub.modules". PRIORITYHUB_MODULES
picks which run (a comma-separated list of ids; unset or empty: every installed module; "none": none). The hub and the
search server read the same variable, so both run the same modules.

What a module can give, every part optional:

| Where | Hook | What |
|---|---|---|
| hub (the writer) | hub_start(hub) | open its store; hub is a HubContext |
| | hub_routes(hub) | Starlette routes: collectors under /ingest/v1/..., the UI under /admin/... or /<id>/... |
| | hub_publish(out) | called by the publisher's loop; write a snapshot when something changed |
| | collector_config(connector, user) | extra keys for a connector's settings sent to collectors |
| | repo_details(org, repos) | adds its fields to the repository list's rows for the Settings page (code: files) |
| search server | mcp_tools(mcp, tools) | register MCP tools (tools is a ServerContext) |
| | mcp_instructions | a sentence about its tools, added to the MCP server's instructions |
| | rest_routes(tools) | routes under /api/v1 |
| hub (Ask) | ask_tools() | tools for the Ask agent: {name: AskTool} |
| web UI | ui_script, nav | ui/<file> in the module's package, served at /modules/<id>.js; menu entries |
| Settings | settings | its limits and switches: shared settings (an admin's), shown and changed in Settings > System |

A module keeps its data in its own store, through its own repositories (a repos/ package, like the core), and never
reads another module's tables. Modules talk through the core (the repository list, users) or through `uses`: another
module's MODULE object, when that module runs.
"""
from __future__ import annotations

import importlib
import logging
import os
import pkgutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("notesearch.modules")

ENTRY_POINTS = "priorityhub.modules"


@dataclass
class HubContext:
    """What the hub gives a module."""
    data: Path                    # the hub's data folder (each module keeps its files in data/<id>/ or as before)
    db: object                    # HubDB: users, settings
    repositories: object          # the core's repository list (hub/repositories.py)
    wake: Callable[[], None]      # ask the publisher to look again soon
    user_of: Callable = None      # request -> user id (set by build_app)
    body_json: Callable = None    # async request -> dict, ValueError when it isn't JSON
    err: Callable = None          # (message, status=400) -> JSONResponse


@dataclass
class ServerContext:
    """What the search server gives a module: for MCP tools user and call, for REST routes the rest."""
    user: Callable = None          # MCP Context -> user id
    call: Callable = None          # call(fn, *args, **kwargs): runs a query, turning QueryError into a tool error
    request_user: Callable = None  # Starlette request -> user id
    json: Callable = None          # wraps a handler returning a dict into a JSON route (QueryError -> its status)
    int: Callable = None           # int(value, name, default): a whole-number parameter, QueryError when it isn't
    flag: Callable = None          # flag(value) -> bool: "1", "true", "yes", "on"


@dataclass
class AskTool:
    """A tool for the Ask agent. run(get, label, args) -> (text for the model, short note for the step list), where
    get(path, **params) calls the search server's /api/v1 as the person, and label(source) numbers a source."""
    description: str
    run: Callable


@dataclass
class Setting:
    """A whole-number setting a module reads (a limit, say). Shared by everyone, so only an admin changes it; shown in
    Settings > System with its range. The hub validates it; a module that runs in the search server gets the value
    through its snapshot."""
    key: str
    default: int
    minimum: int
    maximum: int
    label: str


@dataclass
class NavEntry:
    view: str
    label: str
    after: str = ""               # the menu entry it goes after (a data-view), or last


class Module:
    id: str = ""
    title: str = ""
    version: str = "1"
    requires: tuple[str, ...] = ()   # modules it can't run without
    uses: tuple[str, ...] = ()       # modules it works with when they run
    ui_script: str | None = None     # file in the package's ui/ folder
    mcp_instructions: str = ""
    nav: tuple[NavEntry, ...] = ()
    settings: tuple[Setting, ...] = ()
    package_dir: Path | None = None  # set when found

    def hub_start(self, hub: HubContext) -> None: ...
    def hub_routes(self, hub: HubContext) -> list: return []
    def hub_publish(self, out: Path) -> None: ...
    def collector_config(self, connector: dict, user: int) -> dict: return {}
    def repo_details(self, org: int, repos: list[dict]) -> None: ...

    def mcp_tools(self, mcp, tools: ServerContext) -> None: ...
    def rest_routes(self, tools: ServerContext) -> list: return []

    def ask_tools(self) -> dict[str, AskTool]: return {}

    def describe(self) -> dict:
        """What the web UI needs: its menu entries and script."""
        return {"id": self.id, "title": self.title, "version": self.version,
                "nav": [vars(n) for n in self.nav], "script": f"modules/{self.id}.js" if self.ui_script else None}


def _load(name: str, obj) -> Module | None:
    m = getattr(obj, "MODULE", obj)
    if not isinstance(m, Module) or not m.id:
        log.warning("%s has no MODULE: skipped", name)
        return None
    if m.package_dir is None and hasattr(obj, "__file__"):
        m.package_dir = Path(obj.__file__).parent
    return m


def installed() -> dict[str, Module]:
    """Every module that can be found, by id."""
    found: dict[str, Module] = {}
    for info in pkgutil.iter_modules(__path__, __name__ + "."):
        if not info.ispkg:
            continue
        try:
            m = _load(info.name, importlib.import_module(info.name))
        except Exception:
            log.exception("module %s could not be loaded", info.name)
            continue
        if m:
            found.setdefault(m.id, m)
    try:
        from importlib.metadata import entry_points
        for ep in entry_points(group=ENTRY_POINTS):
            try:
                m = _load(ep.name, ep.load())
            except Exception:
                log.exception("module %s could not be loaded", ep.name)
                continue
            if m:
                found.setdefault(m.id, m)
    except Exception:
        log.exception("listing installed modules failed")
    return found


def chosen(available: dict[str, Module], setting: str | None) -> list[Module]:
    """The modules to run: those the setting names (all when it is empty), without any whose required modules are
    missing, in a stable order (required modules first)."""
    setting = (setting or "").strip()
    if setting.lower() == "none":
        want = set()
    elif setting:
        want = {s.strip() for s in setting.split(",") if s.strip()}
        for missing in sorted(want - set(available)):
            log.warning("module %s is not installed", missing)
    else:
        want = set(available)
    picked = {i: available[i] for i in want if i in available}
    changed = True
    while changed:  # dropping one can leave another without what it needs
        changed = False
        for i, m in list(picked.items()):
            lacking = [r for r in m.requires if r not in picked]
            if lacking:
                log.warning("module %s needs %s: not started", i, ", ".join(lacking))
                del picked[i]
                changed = True
    out, done = [], set()

    def visit(m: Module):
        if m.id in done:
            return
        done.add(m.id)
        for r in m.requires:
            visit(picked[r])
        out.append(m)

    for i in sorted(picked):
        visit(picked[i])
    return out


_enabled: list[Module] | None = None


def enabled() -> list[Module]:
    """The modules this process runs (worked out once)."""
    global _enabled
    if _enabled is None:
        _enabled = chosen(installed(), os.environ.get("PRIORITYHUB_MODULES"))
        log.info("modules: %s", ", ".join(m.id for m in _enabled) or "none")
    return _enabled


def get(module_id: str) -> Module | None:
    return next((m for m in enabled() if m.id == module_id), None)


def set_enabled(modules: list[Module] | None) -> None:
    """For tests: run exactly these (None: work it out again)."""
    global _enabled
    _enabled = modules
