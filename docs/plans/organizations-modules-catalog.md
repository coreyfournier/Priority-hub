# Plan: organizations, modules, and the catalog

Status: phases 1-4 built and deployed 2026-12-22; phase 5 built 2026-12-22 (not deployed). Each phase ships on its own.

## Decisions

- **Organizations.** A hub admin adds people. A person can belong to several organizations, with a role in each
  (admin or member). Every key includes the organization, so equal names in two organizations never merge, and impact
  analysis never crosses from one organization to another. Being an admin of one organization says nothing about
  another.
- **Access.** For now a member sees everything in their organizations. The design must allow restricting by
  resource (for example a repository) and by kind of attribute (for example PII flags or ownership) without changing
  callers.
- **Code** comes from the existing GitHub and Azure DevOps connectors. Each source-control connector gets an
  organization setting: its code goes to that organization, and its PRs, issues and review requests stay personal.
- **The catalog crawler** runs on the work computer, keeps its own credentials, and does not change. An uploader in
  the collector runs after it in the same scheduled task, only when the crawler exits with 0.
- **Notes stay about notes.** The catalog is not added to `search_notes`. It has its own tools and page.
- **Modules.** Code and catalog are modules: packages in this repository, found through entry points, each of which
  can be left out. The interface is general enough for other kinds of business data (project management, for
  example).

## Phase 1: the module framework, with code moved into it

A module is a package `notesearch/modules/<id>/` that gives the core:

| Part | Meaning |
|---|---|
| `id`, `title`, `version`, `requires`, `uses` | Modules it needs, and modules it works with when they are present |
| store | Its own database, through its own repositories (the repository rule still holds), keyed by organization |
| hub routes | Ingest under `/hub/ingest/<id>/...` and admin under `/hub/<id>/...` |
| publish | A snapshot in `hub-published/modules/<id>/`, through the existing `CURRENT` mechanism (code keeps `hub-published/code/` so no compose change is needed) |
| reader | Opens the snapshot read-only in the search server |
| MCP and Ask tools | Registered when the module loads; existing names stay (`search_code`, `read_code_file`, `list_repos`) |
| REST routes | Under `/api/v1/<id>/...` (existing code paths stay) |
| settings | Each with a default and limits, shown in Settings |
| access resources | What can be restricted: `code.repo`, `catalog.project`, catalog attribute kinds `pii`, `ownership`, `runtime`, `setting-names` |
| UI | `ui/modules/<id>.js` plus menu entries; the menu is built from `GET /api/v1/modules` |

- Discovery: Python entry points in the group `priorityhub.modules`; a system setting turns each module on or off.
- `app.js` exposes a small API for module scripts: register a view, `h`, `go`, `send`, the reading pane, crumbs.
- Cross-module links are typed references (`code:repo:<key>`, `catalog:table:<id>`); each module resolves its own.
  With code present, a catalog source link opens in the Code page; without it, at GitHub or Azure DevOps.
- **The repository list is the core's** (`hub/repositories.py`), because connectors choose repositories from it for
  PRs and issues, and PRs, reviews and the catalog all refer to repositories. The code module keeps files, the code
  index, code search and the Code page. Its table stays in code.db until phase 2, which rebuilds it keyed by
  organization in hub.db anyway (one migration instead of two); the code-indexing columns then move to a table of
  the code module's own.
- Check: the existing tests pass unchanged in behaviour; `tests/check_repositories.py` still finds no SQL outside
  repositories.

## Phase 2: organizations and access scopes

- `hub.db`: organizations, and members (organization, user, role). Existing data becomes organization 1 with the
  owner as its admin. An Organizations page in Settings where an admin adds and removes people.
- `notesearch/access.py`: turns a user and a kind of resource into a scope: their organizations, an optional
  allow-list of resources, and the attribute kinds they may not see. Today: all their organizations, everything.
  Module queries take the scope instead of `user=`. Restricting later is a grants table and checks in the readers.
- Code module: `repos` and `files` keyed by organization; repository settings become organization settings; existing
  rows are copied across on start-up, and nothing is downloaded again.
- Results from several organizations show which organization each came from; tools and pages get an optional
  organization filter; a name that matches in more than one organization asks which one.

## Phase 3: catalog ingest

- Uploader: `notesearch.collect catalog` reads the configured `enriched/` and `deltas/` folders and sends what
  changed (begin, files, end, as code sync does).
- The hub refuses PR crawl output (`base.json` or `head.json`), accepts only `schemaVersion` "1", writes only when a
  project's commit or the enriched file's SHA-256 changed, and stores each delta once (key: project and `toCommit`,
  or `crawledAt` when there is no commit).
- `catalog.db`: projects, nodes (id, kind, project, name, description, attributes, source file and line), edges
  (type, from, to, discriminator, resolution method, confidence, evidence, environment, properties), changes,
  ownership areas. Edges indexed both ways; traversal is one recursive query.
- Topics and queues are combined across projects by name; a topic named only by a `CARRIED_ON` edge gets a node.
- A search index over deterministic summaries (no LLM), with exact fields for the filters.
- Projects matched to repositories by `remoteUrl` when the repository list has them.
- Privacy: no email addresses stored or guessed; unmapped git author names are plain text only.

## Phase 4: catalog tools

| Tool | Purpose |
|---|---|
| `catalog_search` | Words plus attribute filters (kind, project, environment, resolution method, evidence, store, entry kind, HTTP method, PII, documented, stale, observed, owner), with counts per value |
| `catalog_node` | A node with attributes, owners from its most specific area, source link, edges grouped by type and direction |
| `catalog_neighbors` | One or more hops by edge type and direction |
| `catalog_impact` | What depends on a node, each hit with its path and the evidence for each hop; Inference and Observed hops marked; grouped by project and owner |
| `catalog_changes` | Changes by project and date |
| `catalog_projects` | The crawled projects with counts per kind and when each was crawled |

Impact rules (examples): table → writers and readers → the endpoints and consumers behind them → their projects;
event → topics it travels on → consumers → what they write; field → its table or the endpoints exposing it.
Maximum depth and maximum nodes are settings. The same tools go to Ask and to REST under `/api/v1/catalog/`.

## Phase 5: Catalog page

Search with facets; a node view (attributes, owners, source link, edges by type); an Impact view grouped by project,
each hit with its hops, path, and an inference or observed badge (Exact has none); a Changes view. Built as a list
rather than an indented tree, since a node can be reached along several paths. A diagram can follow later.

## Tests

Made-up services and names only. The handoff note's acceptance checks are run by hand against real crawl output,
outside the repository.
