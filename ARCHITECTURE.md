# NoteSearch architecture

NoteSearch (Priority Hub) lets Claude and a web app search and read your notes and work through MCP. Notes live in
the hub's note store (Markdown files with history, the Notes tab). Work sources (Outlook mail and calendar, Teams
chats and transcripts, Zoom transcripts, Confluence, Azure DevOps, GitHub) are pulled in by collectors and push
agents through the hub. The indexer builds one search index over all of it, and the enricher adds context: text in
images, people and organizations, summaries, meaning-based search and the content of public links. Synology Note
Station is an optional extra source: the indexer can read its files directly (read-only, no DSM login), and an
importer moves its notes into the note store.

## Containers

```
 Note Station files ──read-only──► [indexer]     no network · root with read-only file privilege
 /volume1/@SynoDrive/NoteStation        │ publishes snapshots
                                        ▼
                         published volume: notes snapshot (notes.db + Tantivy index + vectors) and image blobs
                           ▲            │ read-only                         │ read-only
                           │            ▼                                   ▼
            enrichment     │      [enricher] ◄── admin REST API        [server] ◄── Claude (MCP, bearer token)
            snapshot  ─────┘        │  network: public web only          non-root · read-only · no raw notes
                                    ▼ AI jobs, in priority order
           1. [offload agent] on a GPU computer (Basalt or Ollama): pulls jobs (outgoing connections only)
           2. when it's away, as Settings › System says: [ollama] on the NAS (private network, no published
              ports) and/or the cloud API (Gemini; inactive until an API key is configured)
           Ask, PR reviews, Focus summaries and image descriptions use the cloud API; Ask can use the agent

 [collector] nas (container) ─┐  pull Graph, Zoom, Confluence, Azure DevOps, GitHub, Outlook desktop, folders
 [collector] work-pc ─────────┼──► [hub] ingest API (INGEST_TOKEN) · note store (Markdown) · connector settings
                              │      │ publishes hub snapshot (sources.db): ingested items and the notes
                              │      ▼ read-only
                              └─ indexer reads it, and Note Station's files when that source is on
```

| Container | Network | Reads | Writes | Runs as |
|---|---|---|---|---|
| indexer | none | hub snapshot, enrichment snapshot, Note Station files (read-only, optional) | notes snapshots, image blobs | root, only `DAC_READ_SEARCH` |
| server (MCP, REST API, web UI) | port 8765 | notes snapshots (read-only) | nothing | `app` (uid 10001) |
| enricher | public web, ollama | notes snapshots, image blobs (read-only) | enrich.db, enrichment snapshots | `app` |
| ollama | private network (internet only to download models) | its model volume | its model volume | image default |
| offload agent + Basalt or Ollama (GPU computer, `offload/`) | outgoing only: to the enricher and to download models | AI jobs from the enricher | nothing on the NAS | `nobody` (agent) |
| hub | port 8767 (collectors), `admin` network (server), `ingest` network | its own data | hub.db, notes folder, hub snapshots | `app` |
| collector (NAS) | `ingest` network: the hub and the internet | settings from the hub | items to the hub; its state volume | `app` |
| collector (work PC, `notesearch.collect`) | outgoing: the hub and the work services | Outlook, local folders, work APIs | items to the hub; state in the user profile | the user |

Rules that hold across the design:

- Only the indexer can read raw notes. A compromised server or enricher sees what the index contains, never the
  raw files or their version history, and cannot change notes.
- Every store has exactly one writer. Readers only ever open published snapshots.
- The server never writes and never calls out. Configuration changes go to the enricher's admin API.

### Logs to Graylog

Every service logs to stderr (`docker logs`, Container Manager). With `GELF_URL=udp://host.docker.internal:12201` in
`.env`, the server, enricher, hub and NAS collector also send each record to a Graylog "GELF UDP" input
(`notesearch/logs.py`, no extra library). Graylog's `source` is the service (`notesearch-hub`, `notesearch-enricher`,
`notesearch-mcp`, `notesearch-collector`; `LOG_SOURCE` overrides it), and every message has `app: priority-hub`,
`service`, `logger`, `level_name`, `thread`, `file`, `line` and `function`; an exception's traceback is the full message.
Sending is UDP and never blocks or fails a service. uvicorn's errors go to Graylog too; its access lines stay on stderr.
The indexer has no network, so its logs stay on stderr.

## Users

Every person's data is kept apart, so more people can use one hub later without converting anything. For now there
is one person, the owner (user 1, an admin), and every request is theirs. Signing in comes later.

- **Where a request's user comes from:** the server's auth (`notesearch/server.py`) decides and puts it in the
  request (`notesearch/users.py`). The MCP token and the open web UI (`WEB_OPEN`) are the owner's. Behind the
  optional sign-in gate (oauth2-proxy, the `signin` profile), the gate sends `Basic <e-mail>:SSO_GATE_SECRET` and
  the server asks the hub (`POST /sign-in`, internal only) whose sign-in e-mail that is; an unknown e-mail becomes a
  new person unless the shared setting `signin_create_people` is off. `SSO_ADMIN_EMAIL` links the owner once, so the
  first sign-in can't take over person 1. The gate never opens `/mcp`. Internal services
  call each other with `ADMIN_TOKEN` and `X-User-Id`; the header counts only with an internal token, never from a
  browser. The enricher has tokens of its own: `ENRICHER_ADMIN_TOKEN` for its settings (held by the enricher and the
  server, which forwards the Settings pages) and `LLM_TOKEN` for model calls only (held by the hub). So the hub, which
  only calls models there, can't change endpoints, prices, caps or keys. All three are required and must differ.
  The collectors' `INGEST_TOKEN` is the owner's.
- **Storage:** every per-person table has a `user_id` column, and every query filters on it: hub.db (items,
  connectors and their status, settings, reviews and rules, Focus state and notes, questions, Day links, reports),
  code.db (files, by organization: see "Organizations") and the search index (documents,
  sections, people, notebooks, and a `user_id` field in Tantivy). A PR review's events and threads, and a section's
  links, belong to their parent row. The query layer (`core.py`, `modules/code/search.py`) takes `user=` as a required
  keyword, so a caller can't leave it out.
- **Ids:** ids must be unique across people. The owner's are unchanged from before users (so nothing was renamed or
  reprocessed); everyone else's start with `u<id>.` (an ingested item `u2.github:…`).
- **Settings:** each person's own, except the ones shared by everyone (`SYSTEM_SETTINGS`: which models and endpoint
  run, how often PRs are checked, the hub's address), which are stored under user 0 and only an admin changes. The
  enricher's settings (models, endpoints, spending limits) and storage are the admin's too. The UI marks shared
  settings "Shared" and hides the admin's sections from everyone else.
- **Note Station:** one Note Station folder holds every DSM account's items (`<uid>_<id>`). `NOTE_STATION_USERS`
  (`1026=1,1031=2`) says whose account is whose; empty means every item is the owner's. Items of an account nobody
  was given are left out of the index.
- **Per-person work:** the hub makes each person's services (new notes, PR reviews, Focus, Ask, the Day page) when
  first needed, and runs their background work (watching PRs, reading reports, Focus notifications) for each. The
  owner's new notes stay in `hub-data/notes`; everyone else's go in `hub-data/users/<id>/notes`. Transcripts are
  linked only to their owner's notes, and people found in one person's notes never tag another's.
- **Spending:** the enricher records whose each metered call was (`usage.user_id`): the person who asked, and for
  background enrichment the owner of the document (the worker sets the person around each batch, and a batch is one
  person's; images go to the first document that has them). 0 is work that isn't one person's, such as following
  links. Usage is one row per day, person, endpoint, model and operation, each call adding to its own row; months are
  added up when read (`GET /cloud/monthly`), so no shared running total is updated on every call. The limits are
  shared.
- **Converting:** on start-up, each table from before users is rebuilt with `user_id` (`notesearch/persistence/sqlite_migrate.py`): its
  rows become the owner's and shared settings move to user 0, in one transaction per module. The search index is
  rebuilt from scratch instead (its schema version changed); enrichment results are kept, so nothing is recomputed.

## Organizations

Shared data, such as code, belongs to an organization, so it is collected once and everyone in the organization
uses it (`hub/repos/orgs.py`, `notesearch/access.py`, Settings > Organizations).

- **Members:** a person can be in several organizations, as an admin or a member in each. A hub admin makes
  organizations and adds people; an organization's admins add and remove its members, choose its repositories and set
  their aliases, projects and branches. Being an admin of one organization says nothing about another. An
  organization keeps at least one admin.
- **What belongs to one:** the repository list (`hub/repositories.py`, in hub.db) and each module's data (the code
  module's files, code_state and index entries are keyed by organization). Notes, connectors, PRs, issues, review
  requests, Focus and settings stay each person's own.
- **Connectors:** a GitHub or Azure DevOps connector collects for the one organization its `organization` setting
  names. It must be set (saving refuses one the person isn't in); with none, it collects nothing. There is no default,
  so code never lands in an organization nobody chose, whose members would then see it. Connectors from before are
  pinned once at startup to the organization they collected for. The catalog uploader names its organization too
  (`--org`, required). The repositories it lists go there, its collector gets
  that organization's chosen ones, and the code it fetches is that organization's. Repository rows record whose
  connector found them, since connector names are only unique per person.
- **Scopes:** modules ask `access` for a person's scope instead of using their user id: the organizations they see,
  the ones they manage, and (empty for now) an allow-list of resources per kind and the kinds of attributes they may
  not see. Restricting someone to some repositories, or hiding attributes such as PII flags, fills those from grants
  without changing callers. The hub works scopes out from hub.db; the search server reads `access.json`, which the
  hub publishes (organizations, members, hub admins) whenever they change.
- **Code search:** covers every organization the person is in; each result says whose. The same repository in two
  organizations is told apart by its ref (`<org>:<key>`), and reading a file that is in both asks which (`org`).
- **From before organizations:** on start-up the hub moves code.db's per-person repository list to hub.db: the
  owner's rows to the first organization, anyone else's to an organization made for them with them as its admin.
  The code module then moves its files to those organizations and the indexing state to `code_state`.

## Access tokens and the change log

Each person makes tokens for their agents and integrations in Settings › Tokens (`notesearch/hub/tokens.py`, tables
`api_tokens` and `changes` in hub.db).

- **What a token may do** is chosen per token: **Read** (search and read: `/mcp`, `/api/v1`), **Edit** (Claude's
  note tools: create and change notes, never delete; needs Read) and **Send items** (`/ingest/v1/*`, for collectors
  and push agents). A token is its person's: everything it does is on their behalf. It can expire after 30, 90 or
  365 days, and be revoked.
- **Only a hash is kept.** A token is `ph_` + 43 random characters, shown once when it is made; the hub keeps its
  SHA-256. "Last used" is written at most once a minute per token.
- **Checking.** The hub checks tokens on `/ingest/`. The search/MCP server asks the hub (`POST /tokens/check`, with
  `ADMIN_TOKEN`) and remembers each answer for a minute, so a revoked token stops working within a minute; if the hub
  can't be reached, a token it said was good in the last ten minutes still works.
- **MCP_TOKEN moves in.** On start, the server gives the hub MCP_TOKEN's hash (`POST /tokens/import`) as the owner's
  token "Claude (MCP_TOKEN from .env)" with Read and Edit. From then on it is checked by the hub like any token, so it
  shows in Settings and can be revoked there; doing it again changes nothing and never un-revokes. MCP_TOKEN can then
  be left out of `.env`. INGEST_TOKEN still works from `.env` (as the owner's, with no token id).
- **Through the web proxy**, a request made with a token can't reach tokens, the change log, settings or the
  enricher's admin, and changes things only with Edit: a token can't make itself a stronger one.
- **Tracing.** The token goes with the change: the server sends `X-Token-Id` and `X-Via` (web, mcp, api) to the hub,
  trusted only with `ADMIN_TOKEN` like `X-User-Id`. Each note version keeps `edited_token` in its front matter (the
  history shows the token's name), ingested items keep `token_id`, and every change goes into `changes`: time,
  person, token, way, action (`note.create`, `note.append`, `items.upsert`, `token.revoke`, …) and record. Triggers
  refuse updates and deletes on `changes`, so the log can't be rewritten. Settings › Tokens shows each token's
  changes, and everyone's recent ones.

## Live updates

An open page learns that something changed without reloading, through Server-Sent Events. An event names only what
changed (`items`, `focus`, `notes`, `reviews`, `ask`, `today`, `index`, ...), never the data: the page asks for that
the usual way, so it can only ever see its own person's data.

```mermaid
sequenceDiagram
    participant P as Page (browser)
    participant S as Server :8765
    participant H as Hub :8767
    P->>S: GET /api/v1/events (stays open)
    S->>H: GET /events, ADMIN_TOKEN + X-User-Id
    Note over H: a change for that person: an ingested item, a note saved,<br/>a review finished, new Focus items
    H-->>S: data: {"topic": "items", "origin": ""}
    S-->>P: data: {"topic": "items", "origin": ""}
    Note over S: a new search snapshot in use
    S-->>P: data: {"topic": "index"}
    P->>S: the shown page's usual GETs (quietly, in place)
```

- **Hub** (`notesearch/hub/events.py`): each person's open streams. A successful POST, PUT, PATCH or DELETE is
  announced by the first part of its path; ingesting announces `items` only when something was added or changed;
  background work (a review's progress, new PR comments, new Focus items) announces through `on_change`. A stream
  that stops reading keeps at most 50 events.
- **Server** (`web._events`): one stream per page, carrying the hub's events for that person (reconnecting to the hub
  when it restarts) and `index` when the indexer publishes a new snapshot. Streams ping every 20 s, and gzip leaves
  `text/event-stream` alone.
- **Page:** `X-Client-Id` on its own changes, so it skips their events (it already shows them). It refreshes the shown
  page only when the event concerns it, and waits while you type, edit, select text or have touched the page in the
  last 15 s, or while it is hidden. A burst of events makes one refresh.

## Home Assistant over MQTT

Each person who sets a broker under **Settings › Home Assistant** gets a bridge in the hub (`notesearch/hub/mqtt.py`):
one connection with their own account and their password from the vault, publishing under their own base topic.
`Bridges` starts, restarts and stops them every 10 s to match each person's settings, and never lets two people use
one base topic.

```mermaid
flowchart LR
    change["Focus change: a page, Claude, a command,<br/>new messages, the 5-minute check"] --> ev["Events.publish(user, 'focus')"]
    ev --> pages["the person's open pages (SSE)"]
    ev --> bridge["the person's Bridge"]
    timer["every 5 minutes"] --> bridge
    bridge -- "compare with what was last published" --> pub["status, focus/summary,<br/>focus/item/&lt;id&gt;, focus/event"]
    cmd["focus/command"] --> bridge
    bridge -- "set_state, change log (via homeassistant)" --> focus["the person's Focus"]
```

- **One comparison makes every event:** the open list against what was last published gives `new` (not published
  before), `done` and `snoozed` (by the item's state), `closed` (it left Focus by itself) and `raised` (a higher band).
  The first comparison after the hub starts only records what is there.
- **Broker down:** nothing is published and nothing is forgotten; after reconnecting the same comparison sends what
  changed meanwhile, and the current state is published again (retained). Item topics left from before a restart are
  cleared when they come back from the broker.
- **Commands** run in the bridge's own thread, never in the MQTT client's: off unless the person allows them, only
  `done`, `snooze` (within 90 days), `pin`, `unpin` and `details`, only for that person's open or snoozed items,
  ignored when `sent` is more than 5 minutes old, capped per hour by a setting. Each change goes in the change log
  with `via = homeassistant`.
- **Text:** titles and reasons only when the person turns on **Include item text**; otherwise keys, priorities and
  kinds.

## The vault

Secrets (connector tokens, broker passwords) are encrypted in hub.db's `vault` table (`hub/repos/vault.py`) by
`hub/vault.py`: AES-256-GCM, a key per person derived with HKDF from the master key and the user id, and the user id
and the secret's name as associated data. The master key is a file outside the database (`VAULT_KEY_FILE`, mounted
read-only); each value records the id of the key that encrypted it, so a new first line in the key file re-encrypts
everything at start-up. Without a readable key the vault is locked: values stay stored, can't be read, and nothing
new can be saved. `connectors.secrets` remains only for values saved before the vault, which move in at start-up.

## Documents

Ask writes documents when asked for one (`notesearch/hub/documents.py`). Each person's documents are kept in hub.db
with every version (up to 50), browsed on the Documents page, previewed, printed to PDF by the browser, and downloaded
as Markdown, plain text or CSV.

```mermaid
flowchart LR
    A[Ask agent] -->|write_document / revise_document| C[clean_markdown]
    C --> D[(documents + document_versions<br/>hub.db, per person)]
    D --> P[Documents page<br/>DOM-built preview, Print / PDF]
    D --> X[Downloads<br/>.md .txt .csv as inert attachments]
    D -->|title, summary + current text| S[Search snapshot<br/>kind ai_document]
```

- **Tools:** `write_document` (title, Markdown, a summary of what it is and why, from the conversation),
  `revise_document` (whole text, find-and-replace edits that must match once, or text to add), `read_document`,
  `list_documents`. A follow-up in the same conversation is told which documents it wrote, so it can revise them.
- **Cleaning, on every save:** HTML tags and comments are removed outside code blocks (an unclosed tag is broken up),
  images from elsewhere become links (an image loads by itself and its address could carry data out), links keep
  only http(s), mailto and the document's own files, control and text-direction characters go, and an unclosed code
  block is closed. The page renders documents
  with the notes renderer, which builds elements from text and never inserts HTML.
- **Files** (table `document_files`): a document can carry up to 20 files of up to 10 MB, such as what Ask's
  `run_code` made. The text refers to them as `files/<name>`: `![alt](files/qr.png)` is shown, `[x](files/a.xlsx)`
  downloads. They are served by the hub (`GET /documents/{id}/files/{name}`): PNG, JPEG, GIF and WebP inline, anything
  else as an attachment of type `application/octet-stream`, always with `nosniff` and a CSP that allows nothing.
  In later questions Ask sees a document's files when it reads it: `read_document` with `file` returns a text file
  (HTML, code, CSV, JSON) a page of whole lines at a time, sized to what the run keeps of a tool result, and
  `revise_document` with `file` changes it by find-and-replace edits or whole text. A file revision keeps the file as
  it was in `document_file_history` (with the document version it belonged to, up to 50) and adds a document version
  whose note says what changed. A text file Ask writes itself (an HTML page, a script, a CSV) needs no sandbox:
  `write_document` and `revise_document` take `files`, a list of `{name, content}`, stored with a type from the
  extension; one the text doesn't link to gets a link added, and one that replaces a file keeps the old copy as above.
  Ask can't save a document whose text links to `files/<name>` when no such file is given, made by `run_code` in that
  question or already attached: the tool refuses and nothing is saved, so a download link never leads nowhere.
- **Downloads:** made from the cleaned text, sent with `Content-Disposition: attachment`, `nosniff` and
  `Content-Security-Policy: default-src 'none'; sandbox`. CSV cells starting with `= + - @` get a leading `'` so a
  spreadsheet doesn't run them as formulas.
- **Search:** the title, then the summary followed by the current version's full text, are published (as
  `ai_document`), so both what a document is about and what it says are found; a new version replaces the old text.
  A hit links to the document.

## Memory

Short facts and preferences a person asked to be remembered (`hub/memory.py`, table `memories` through
`repos/memories.py`). It is on for everyone unless they turn it off (`ask_memory`, Settings › Ask tools) or the tool
policy does (`memory` in `hub/policy.py`).

- **Ask** gets the memories with every question, newest first, up to `memory_prompt_chars`. It also gets `remember`,
  `recall` and `forget` tools. `remember` and `forget` work only when the person's own question asks for it
  ("remember…", "forget…"), so a search result, page or tool output can't plant or remove a memory.
- **Other assistants** use the MCP server's `remember`, `recall` and `forget` tools, which call the hub's
  `/memories` API. Saving and deleting need a token with Edit, count toward `mcp_writes_per_hour`, and are recorded
  in the change log.
- **Settings › Memory** lists every entry with who saved it, and lets the person add, change or delete one. Deleting
  works even with memory off, so a person can always clear what's kept.
- **Limits** are shared settings an admin changes in Settings › Ask tools: `memory_max_entries`,
  `memory_max_chars` and `memory_prompt_chars`. The same text is kept once.

## Chat summaries (Today)

`notesearch/hub/digest.py` summarizes the day's Teams chats and channels on demand, from the Today page's
**Chat summary** card. Summaries are kept per day in `chat_digests`.

```mermaid
sequenceDiagram
    participant U as Today page
    participant H as Hub (digest.py)
    participant E as Enricher /llm/generate
    U->>H: POST /day/{day}/digest
    H->>H: the latest summary of the day, and the chat lines it has read
    H->>E: earlier summary + only the messages received since (purpose "digest", Ask model)
    E-->>H: whole picture + what changed
    H-->>U: live update "today"; GET /day/{day}/digests
```

- **First of the day:** every message received so far, by chat (labelled C1, C2, …; your own lines marked).
- **Each later one:** the previous summary plus only the new messages. A chat day's lines only grow, so the summary
  remembers how many lines of each chat it read. Messages that arrive late, or that a failed summary missed, are
  read the next time. Nothing new means no model call.
- **What comes back:** a headline, topics (summary, decisions with times, what's asked of you, open questions), and
  on an update "changes" since the last one: new topics, updates, decisions reversed or replaced (the earlier
  decision stays, struck through, with what replaced it and why), and topics resolved.
- **Start over** summarizes the whole day again. Earlier summaries of the day stay viewable ("As of …").

## Sensitive content (blurred)

Notes, chats and mail that may be sensitive (HR matters, layoffs, someone's pay or health, legal disputes) are blurred
in the web UI until clicked, so a search during a shared screen doesn't show them. MCP and Ask still read everything;
only what the page shows changes.

```mermaid
flowchart LR
    D["document"] --> W{"sensitive words?<br/>(notesearch/sensitivity.py)"}
    W -- no --> C["not blurred"]
    W -- yes --> M["enricher step sensitivity:<br/>small model reads the passages around them"]
    M -- "work" --> C
    M -- "hr, layoffs, pay, health, legal" --> B["blurred"]
    W -- "yes, not read yet" --> B
    Y["your mark (hub)"] -. "wins either way" .-> B
    Y -.-> C
```

- **Words first:** a document without any of the words (HR, PIP, layoff, severance, salary, medical leave, lawsuit,
  complained, low performer, …) is never checked, and neither are pull requests, work items or Claude artifacts
  (their words are about systems; your own marks still count on them). With the words, the model reads only the
  passages around them (at most 3,500 characters) and sorts them into one label: `hr`, `layoffs`, `pay`, `health`,
  `legal` or `work`. A 3B model does this far better than a yes/no "is it sensitive?", which on made-up examples
  either flagged almost every alert and design review or let real HR notes through. Any label but `work` is
  sensitive; an answer that is no label counts as sensitive too.
- **Until it's read, it's blurred:** the indexer scans each changed document for the words (`sensitivity_scan`, with
  a fingerprint of the passages) and counts it sensitive ("not checked yet") until the model's verdict is for those
  same passages. A failed check is retried and stays blurred meanwhile. With the step turned off, only marks count.
- **Your marks:** "Mark sensitive" / "Not sensitive" in the note view (`PUT /hub/sensitivity`) are kept in the hub
  (`sensitivity_marks`), published with its snapshot, and win over the model. Undo hands it back to the model. A
  mark counts only on your own documents.
- **What the page gets:** `GET /api/v1/sensitive` lists your blurred documents (category, the model's reason, who
  decided) and the ones you cleared, from the indexer's `sensitive` table. The page loads it at start and again
  with each new index. It blurs anything that comes from one of them: search results, notes, Focus items, Today's
  rows, chat summary topics drawn from them, Ask answers that cite them, to-dos and the Notes tab. "Show" lasts until
  the page reloads.

## Time metrics

Where a person's days and weeks go (the My metrics page: one day and its week), estimated from what the hub already has
(`notesearch/hub/metrics.py`). Facts are stored, one row per occurrence in `activities`; minutes are worked out when a
page asks, from the person's Settings › Time, so a changed estimate applies to past weeks too.

```mermaid
flowchart LR
    I[items: calendar, recordings, chats, PRs with activity] --> G[Day.gather and the chat conversations]
    G --> A[(activities: one row per meeting, conversation, PR sitting)]
    S[Settings › Time: work hours, week start, which meetings count, estimates] --> M
    A --> M[minutes, overlaps merged, work hours]
    M --> T[My metrics page: the day and its week]
```

- **Meetings:** calendar events (with Today's recording matching) and recordings without one. A transcript's last cue
  gives the real length; otherwise the calendar's times; otherwise `meeting_default_minutes`. Declined and cancelled
  meetings never count. `meetings_count` `evidence` counts only meetings with a sign you were there: a recording,
  notes in its section, something linked to it, or a chat of yours during it.
- **Chats:** Today's conversations (split at `chat_gap_minutes`). All are counted; only ones you wrote in get time
  (`chat_reply_minutes` per message of yours, at least `chat_min_minutes`).
- **Pull requests:** the GitHub and Azure DevOps collectors record each PR's activity in `metadata.activity`
  (`{at, who, me, what}`: opened, comment, vote, push, merged). Your events on one PR within `pr_gap_minutes` are a
  sitting: a review on someone else's PR, an update on yours. PRs collected before this have no activity and are only
  counted.
- **No double counting:** the day's time is the union of its blocks (a meeting's window; each estimate placed from its
  start). Chats and PRs during meetings are reported separately. Time outside work hours and the longest free stretch
  within them come from the same blocks.
- **Kept current:** a day's rows are rebuilt when a fingerprint changes (the person's items, the day's links and daily
  note, the conversation and sitting gaps, the rules version `RULES`).

## Modules

Features that can be left out are modules (`notesearch/modules/`): today code search, next the catalog. A module is a
package with a `MODULE` object (a `Module` subclass), found in `notesearch/modules/<id>/` or, for a package installed
on its own, through the entry point group `priorityhub.modules`. `PRIORITYHUB_MODULES` picks which run: a
comma-separated list of ids; unset or empty runs every installed module, `none` runs none. The hub and the search
server read the same variable. A module whose required modules (`requires`) don't run is left out.

Every part of a module is optional:

| Where | Hook | What |
|---|---|---|
| hub | `hub_start(hub)` | opens its store; `hub` (a `HubContext`) has the data folder, hub.db, the repository list and a way to wake the publisher |
| | `hub_routes(hub)` | its routes; collectors' routes under `/ingest/` get the ingest token's check like the core's |
| | `hub_publish(out)` | runs in the publisher's loop; publishes its snapshot when something changed (`hub/snapshots.py`) |
| | `collector_config(connector, user)` | extra keys in a connector's settings for the collectors (the code module: `code_repos`) |
| search server | `mcp_tools(mcp, tools)`, `mcp_instructions` | its MCP tools, and a sentence about them in the server's instructions |
| | `rest_routes(tools)` | its routes under `/api/v1` |
| hub (Ask) | `ask_tools()` | tools for Ask, which calls the search server as the person |
| web UI | `ui_script`, `nav` | a script in its package's `ui/` folder, served at `/modules/<id>.js`, and its menu entries |

The page asks `GET /api/v1/modules` which modules run, adds their menu entries and loads their scripts before it
draws. A script adds itself through `Hub` in `app.js`: `Hub.view(name, fn)` for a page, `Hub.opener(type, fn)` for a
kind of source Ask cites, `Hub.quickSearch(fn)` for results in the quick search.

A module keeps its data in its own store through its own repositories (a `repos/` package, so the repository rule
holds) and never reads another module's tables. What modules share is the core's: users, settings and the repository
list. When the code module doesn't run, connectors still get their chosen repositories (`selected_repos`) for pull
requests and issues, and PR reviews still read a repository's project and description.

## Catalog (module)

Detailed metadata about an organization's projects, from the catalog crawler (`notesearch/modules/catalog/`):
services, tables and fields, endpoints, events, topics and queues with their Azure subscriptions, consumers, data
access, dependencies, ownership, and the relationships between them. The crawler runs on a computer with the
repositories checked out and is not changed; the collector's uploader (`notesearch/collect/catalog.py`) sends its
output after a successful crawl.

- **Upload:** begin (the manifest: projects with their commit and the SHA-256 of their enriched document, and the
  deltas on hand), each project the hub asks for, each delta it asks for, end. The hub asks for a project whose commit
  or hash changed and for a delta that holds changes, matches the manifest's commit and isn't stored. Uploading the
  same output again writes nothing. Only `schemaVersion` "1" is read; a project with another keeps what it had. A
  project missing from the manifest goes (its changes stay). PR crawls are refused, by the uploader and the hub.
- **Store** (`catalog.db`, one writer, published as a SQLite backup in `hub-published/catalog/`): projects, nodes,
  edges, ownership areas and changes, all keyed by organization. Node ids are the crawler's, except that a project's
  service is `service:<project>`, transports are `topic:<name>` / `queue:<name>`, and consumers, entry points, Cosmos
  containers and settings become nodes of their own, so every edge meets a node. Fields belong to their table
  (`HAS_FIELD`). Edges keep how they are known (`resolution`: Exact, Inference with a confidence, Observed) and their
  evidence, and are indexed both ways for traversal.
- **Topics and queues** are declared and used by several projects: each project's declaration is kept with it, and a
  shared view (project `''`) is rebuilt after each upload with the declared, observed and producing projects, the Azure
  subscriptions (and those no consumer declares) and the events carried.
- **Labels** (`labels.py`): each subscription's filter rules are read into what it accepts (any label, some labels,
  nothing, or unknown for SQL it can't read; rules absent are unknown, `[]` receives nothing). `SETS_LABEL` (project to
  `label:<value>`) makes label nodes; a topic's shared view lists the labels set by the projects that produce to it (a
  per-message-type label becomes the events the topic carries), labels no subscription accepts per environment, where
  unreadable filters stop that check, and header-only labels where a subscription filters on `sys.Label`. The crawler
  records labels per project, not per topic, so a project producing to several topics counts on each.
- **Search:** each node has a summary filled from its attributes by templates (`summaries.py`, no model); inferred and
  observed facts always say so. A full-text index (FTS5) covers summaries, names and identifiers; a per-project
  rollup lists undocumented consumers, unresolved settings and stale transports. Notes search doesn't include the
  catalog.
- **Privacy:** no email address is stored (any in the output is removed); git author names are text only and never
  matched to hub people.
- **Tools** (`query.py`, in the search server, over the snapshot; every query is scoped to the person's
  organizations): `catalog_projects` (the crawled projects with counts per kind), `catalog_search` (words plus kind, project and attribute filters: PII, documented, stale, observed,
  HTTP method, entry kind, environment; counts per kind and project), `catalog_node` (a node, its relationships in
  and out with how each is known, owners from the most specific ownership area of its source, link),
  `catalog_neighbors` (hops along chosen relationship types), `catalog_impact` and `catalog_changes`. The same are
  REST routes under `/api/v1/catalog/` and Ask tools.
- **Impact analysis** follows what depends on a node, downstream: a table's readers and writers (writers are
  affected but not followed further), a field's table and the endpoints exposing it, an event's topics and contract
  consumers, a topic's consumers (the named consumer, not only its service), a consumer's entry point (same file and
  method), what an entry point or endpoint writes, what a service produces to. Each hit has its path and the
  certainty of its weakest hop (Exact, Inference, Observed); inferred and observed hops can be left out. Results are
  grouped by project with owners.
- **The Catalog page** (`ui/catalog.js`, loaded only when the module runs): the projects with their counts and the
  latest changes; search with kind, project and attribute filters and counts per kind and project; a node page
  (summary, owners, source, attributes, relationships by type with how each is known; each related node opens the
  same way); "What depends on this?" (impact by project, with hops, certainty badges and the path to each hit, depth
  and inferred/observed switches); and a Changes list. Ask's catalog sources open the node page, and the quick
  search shows matching nodes.
- **Limits:** `catalog_max_depth` (1-8, default 4) and `catalog_max_nodes` (10-2000, default 200), in Settings >
  System. A module declares its settings (`Module.settings`); the hub validates them by range, and the catalog
  snapshot carries their values for the search server.
- **Scopes:** attribute kinds a scope hides (PII flags, runtime facts such as observed edges and subscriptions,
  ownership) are left out of what a query returns; none are hidden today.

## Data access (repositories)

No feature code writes SQL. Every database read and write goes through a repository: an interface (a
`typing.Protocol`) saying what a feature needs in its own terms, and an implementation per storage engine. Today
every implementation is SQLite; another engine (SQL Server, say) would add its own classes for the same interfaces
and be chosen in the one place each database picks its implementations. `tests/check_repositories.py` fails if SQL
appears anywhere else.

| Database | Interfaces and SQLite implementations | Chosen in |
|---|---|---|
| `hub.db` | `hub/repos/`: hub (items, connectors, settings, users), organizations, the repository list, Focus, reviews, Ask, documents, tokens and the change log, chat summaries, day links, activities, reports, items (read side) | `hub/repos/__init__.py` (`HubDB.repo(name)`) |
| `code.db` | `modules/code/repos/store.py` (the code module's files and indexing state), `modules/code/repos/snapshot.py` (read by code search; the snapshot adds the repository list) | `modules/code/hub.py` |
| search indexes | `repos/notes_search.py` (notes: written by the indexer, read by search), `modules/code/repos/index.py` (code: written by the hub, read by code search); Tantivy today | `indexer.py` and `searchindex.py`; `modules/code/hub.py` and `modules/code/search.py` |
| `enrich.db` | `enrich/repos/enrich.py` | `enrich/db.py` |
| `notes.db` | `repos/notes.py` (the indexer's working copy), `repos/notes_snapshot.py` (published copies) | `indexer.py`, `searchindex.py` |
| snapshots | `repos/sources_snapshot.py` (`sources.db`), `repos/enrich_snapshot.py` (`annotations.db`) | their writers and readers |

Rules: SQL, schema and engine-specific syntax (`INSERT OR ...`, `ON CONFLICT`, `PRAGMA`, `rowid`) and the search
engine's API live only in implementations; repositories hand back plain values (dicts, lists, numbers), never cursors or `sqlite3.Row`; and a
repository method commits before it returns, except the indexer's `notes.db`, which is one unit of work per sync
(`commit()` once at the end). SQLite plumbing shared by implementations (connections, schema migration, file copies,
table sizes) is in `notesearch/persistence/`.

The published snapshots (`notes.db`, `sources.db`, `annotations.db`, `code.db`) are SQLite files by design: written
once, then only read, by services that may have no network. They have interfaces like the rest, but a server
database would most likely replace only the writable stores (`hub.db`, `enrich.db`).

## Model calls (the models interface)

No feature calls a model service itself. Ask, Focus, reports, chat summaries and PR reviews ask a `Models` object
(`hub/models.py`, a `typing.Protocol`) for `generate`, `web_search` (with a provider: google, searxng or tavily), `search_providers`, `endpoints` and
`local`. They don't know where
the model runs. `EnricherModels` is today's implementation: each call goes to the enricher's `/llm/*` API with
`LLM_TOKEN`, for one person, and the enricher meters the spend and enforces the limits. It also holds the one retry
rule: a briefly busy provider (HTTP 429/500/503, a timeout) is waited out when the caller asks for retries, and
anything else (a spending limit, say) raises `ModelError` at once. The hub makes one per person (`Services._make`) and
gives it to every feature; another implementation (a provider called directly, a fake in tests) goes in that one
place.

A model name `local:<model>` (for example `local:qwen4`) means the GPU agent: the call goes to the first `agent`
endpoint instead of `review_endpoint`. It costs nothing and stays on your hardware. Any model setting accepts it.

## Snapshots

Tantivy readers need to create lock files, so they cannot open an index on a read-only mount. Writers therefore
publish snapshots:

1. The writer updates its private working copy (SQLite + Tantivy) in its own volume.
2. It copies the result to `published/snapshots/<id>/`, makes it world-readable, and atomically replaces
   `published/CURRENT` with the new id.
3. Readers watch `CURRENT`. When it changes they copy the snapshot into their own `/tmp` (tmpfs) and open it there.

Snapshots never change after publishing, so readers never see a half-written index. The last few are kept so a
reader copying an older one is not cut off. Image blobs are stored separately in `published/blobs/`, named by md5,
written once and never changed.

## Note Station file format (DSM 7.2.2, observed)

Each item is a folder `/volume1/@SynoDrive/NoteStation/<uid>_<id>/`:

- `basic.json`: `category` (`note`, `notebook`, `todo`), `parent_id` (notebook, or `<uid>_#00000000` for the root),
  `ctime`, `acl`.
- `version/text/<field>`: one JSON value per field. File names are the base64 of the field name with every
  lowercase letter and symbol written as `{ascii code}` (`title` → `{100}G{108}0{98}GU{61}`). Fields: `title`,
  `content` (HTML), `brief`, `tag` (list), `attachment` (map), `encrypt`, `recycle` (true = in trash),
  `parent_id` (original notebook of a trashed item), `link_id`, `latitude`, `longitude`, `preset` (default notebook).
- `version/.git/`: a git repository per item holding its version history.
- `metabinary/<encoded name>`: attachment files, named by the attachment's `md5` or `thumb` value.
- `metatext.json`: to-do details (`title`, `done`, `complete`, `due_date`, linked `note_id`).
- `git_info.json`: rewritten on every save. Its modification time is used to detect changes.

Note metadata also lives in DSM's PostgreSQL (`notestation` database), but NoteSearch does not need it.

## Indexer

Detects changes by polling file modification times (`basic.json`, `git_info.json`, `metatext.json`) every
`POLL_SECONDS`, which costs about 2 ms for 300 notes. Only changed items are reprocessed.

Processing per note:

- **Sections.** Notes are split at bold or heading lines that start a line. Long sections are cut into overlapping
  parts. Section ids are built from the note id, the heading and its occurrence, so links survive edits elsewhere.
- **Meeting date.** From a date in the title (`Daily 12/1/26`), otherwise the creation date in local time.
- **People, pass 1 (reliable signals).** One-on-one headings and titles (`X one on one`, `X one one one`, `X 1:1`,
  `1-1`, `1 on 1`, `1:1 with X`), titles in one-on-one notebooks, transcript speaker lines (`Sam 15:01:19`) and
  tags that look like full names. Names in `OWNER_NAMES` are excluded.
- **People, pass 2.** Any section that mentions a name found in pass 1 is tagged with it.
- **Section kind.** `one_on_one`, `note` or `todo`.
- **Attached files.** A transcript attached to a note (`.txt`, `.vtt`, `.srt`, `.docx`, `.md` in a timed-cue or
  "Speaker: text" format) and a PDF attached to a note each become a document of their own,
  `<note id>#att:<attachment id>`, re-created whenever the note changes. A PDF's text is read with `pypdf`
  (`notesearch/pdftext.py`), one `Page N` section per page that has text, up to 500 pages and 50 MB. There is no OCR,
  so a scanned PDF has no text and is left out. Password-protected and damaged PDFs are skipped and logged.
- **Links, checklist items, to-dos** are extracted and stored. Trashed items are not indexed. Encrypted notes are
  indexed by title only.
- **Enrichment merge.** Annotations from the enrichment snapshot for enabled enrichers are added to each section's
  searchable `enrichment` field, and embedding vectors are copied into the notes snapshot.

### Stores

`notes.db` (SQLite, source of truth, rebuildable from Note Station):

- `documents`: one row per item: source, category, title, notebook, tags, created, modified, meeting date,
  attachments, to-do details, content fingerprint, and for a chat its `thread`.
- **Chat threads:** a Teams chat is stored one document per day ("<chat> (YYYY-MM-DD)"). Its `thread`
  (`<connector>:<chat or channel id>`, from the item's metadata, set by the hub when it publishes) joins those days:
  search's `thread` filter (REST `thread=`, the MCP tool's `thread`, the UI's **Search this chat**) finds sections in
  that one conversation only, across all its days. A file shared in the chat that the Teams agent read (a `document` item with the
  chat's `chat_id` or `channel_id` in its metadata, Part A3 of `TEAMS_AGENT.md`) gets the same thread, so the filter
  finds what is inside the chat's files too. The agent finds each file with `sharepoint_search` (matching the chat's
  `contentUrl`, URL-decoded) and opens its `file:///` link with `read_resource`, since that tool doesn't take
  `https://` links. The filter goes through `notes.db`, so the Tantivy index has no
  thread field and needs no rebuild. Chats indexed before threads existed are read again once (`|thread` in the
  signature).
- `sections`: section id, document, order, heading, kind, meeting date, people, text, fingerprint.
- `links`: section, URL, link text.
- `people`: known names, where they were found, how often.

Tantivy index (derived from `notes.db`): one document per section with fields `section_id`, `doc_id`, `kind`,
`title`, `heading`, `body`, `people`, `notebook`, `tags`, `enrichment`, `date`, `modified`.

## Server: MCP, REST API and web UI

One container (`notesearch-mcp`, port 8765) serves three front doors over the same query layer:

| Path | What | Auth |
|---|---|---|
| `/mcp` | MCP over streamable HTTP, for Claude | always `Authorization: Bearer <token>`: a person's token with Read (Settings › Tokens; MCP_TOKEN is one, moved in from `.env`) |
| `/api/v1/...` | REST API, JSON, read-only | open when `WEB_OPEN=1` (LAN/VPN use), otherwise the same bearer token |
| `/` | search web UI (static files in `notesearch/ui/`, no build step) | as `/api/v1` |
| `/health` | liveness | open |

Code layout:

- `notesearch/core.py`: the query layer. Search, notes, days, to-dos, people, notebooks and images, returning
  plain data and raising `QueryError` (400, 404 or 503).
- `notesearch/server.py`: MCP tools that format `core` results as text for Claude, plus the HTTP app and auth.
- `notesearch/web.py`: the REST routes and the UI's static files.
- `notesearch/ui/`: `index.html`, `app.js`, `style.css`. A hash-routed single-page app. All note text is inserted as
  text nodes, never as HTML.

Search ranking fuses three lists by reciprocal rank fusion: word matches (BM25 with field boosts), phrase matches
(neighbouring query words side by side) and, when embeddings exist, meaning-based matches; typo-tolerant matches
follow. The query embedding is computed in the server with the same small model the enricher uses. When the words
match only enrichment text (a screenshot's OCR text, a linked page), the snippet comes from there and is marked.

MCP tools:

- `search_notes(query, person, on, after, before, notebook, kind, limit, offset)`: sections with title, heading,
  date, people, a highlighted snippet and any enrichment summary.
- `get_note(note_id, section_id)`: a whole note or one section, with its links, attachments and enrichments.
- `notes_on_date(date)`: everything from one day.
- `open_action_items(days, person, after, before, notebook, include_carried_over)`: the to-do list. Unchecked
  checklist items (checkbox before or after the text) and open Note Station to-dos. Items ticked in a later note are
  hidden, and items copied forward are listed once.
- `list_people`, `list_notebooks`, `recent_notes`, `get_image`.
- `list_agents`, `get_agent` (the push agents' instructions and prompts), `collector_download` (a signed link to the
  collector zip, valid 10 minutes, with the zip's and every file's sha256 and the install steps, so Claude installs or
  updates it with one download that never passes through the conversation; never the token). The link is
  `/download/collector.zip`, open without sign-in but checked: an HMAC over the hub address, time zone and expiry,
  keyed from `ADMIN_TOKEN`. The zip's entries carry a fixed date, so the same files make the same zip.
- Writing, for notes in the Notes tab only (Note Station notes are read only), through the hub's notes API. Off
  until the person turns on "Let Claude write notes" (`mcp_write_notes`); the MCP server marks each call
  `X-Written-By: claude`, and the hub checks the setting, allows the person's "changes an hour" setting (60 by default), refuses deletes and records
  `edited_by: claude` in the note's front matter, so its history shows which versions came from Claude.
  - `create_note(title, body, notebook, tags)`.
  - `append_to_note(note_id, text, heading)`: at the end of the note or of a heading's section; nothing else changes.
  - `update_note(note_id, old_text, new_text, title, notebook, tags)`: one exact passage, which must appear once
    (an edit from a stale copy fails), and/or the note's metadata.
  - `add_attachment(note_id, file_name, content, encoding, add_link, heading)`: text or base64, up to 10 MB.
  - `get_note` reads a Notes tab note live from the hub, so an edit starts from its current text.
- The hub's other pages, read through its API on the person's behalf (ADMIN_TOKEN + X-User-Id, like the note tools):
  - `my_metrics(period, day)`: time by day or week (`/metrics/{day|week}/{day}`): meetings, chats, PRs, outside
    working hours, during meetings, the longest free stretch, and the day's blocks.
  - `day_summary(day)`: the Today page (`/day/{day}`) as text, with the latest chat summary (`/day/{day}/digests`).
  - `pr_reviews(show)`: PRs waiting on your review (`/reviews/requests`), your open PRs and what they need
    (`/reviews/mine`), or reviews run here (`/reviews`); `get_review(review_id)` gives one review's findings.
  - `focus_item(key)`: why a Focus item ranks where it does, the chat or email behind it
    (`/priorities/context`) and your action notes; `whats_next` shows each item's key.
  - `list_documents`/`read_document` (documents Ask wrote) and `ask_history`/`read_ask` (earlier Ask answers).
- Changing Focus: `update_focus_item(key, action, until, priority)` (done, reopen, duplicate, snooze to a day at
  08:00, wake, pin, unpin, priority P1-P4 or auto) and `add_focus_note(key, text)`. Off until the person turns on
  "Let Claude change Focus items" (`mcp_focus_actions`); the hub checks it on `X-Written-By: claude` requests to
  `POST /priorities/state` and `POST /priorities/notes`, counts them in the same 60-an-hour limit as note changes
  and writes them to the change log (`focus.state`, `focus.note`). The token needs the Edit permission.

REST API (`GET`, JSON; `GET /api/v1` lists the endpoints):

- `/api/v1/search?q=&person=&on=&after=&before=&notebook=&kind=&limit=&offset=`
- `/api/v1/notes/{note_id}`, `/api/v1/notes/{note_id}/images/{attachment_id}?full=1`, `/api/v1/notes/recent`
- `/api/v1/dates/{YYYY-MM-DD}`, `/api/v1/todos?days=&person=&include_carried_over=`
- `/api/v1/people`, `/api/v1/notebooks`, `/api/v1/status`

Web UI views (each is a shareable URL such as `#/search?q=...&note=<id>&s=<section>`):

- **Search:** words plus filters for person, notebook, dates and kind. A note opens in a reading pane at the matching
  section, with images inline, checkboxes rendered and AI summaries and image text in collapsible boxes.
- **To-dos:** open items for 7, 14, 30 or 90 days or all time, grouped by day and filterable by person.
- **Browse:** notes for any day, plus recently changed notes.
- **People:** everyone mentioned, by number of sections.
- **Admin:** the model used for each operation (local Ollama model, plus an optional cloud model per operation), the
  AI endpoints in priority order with live health, the cloud model and API key (write-only), and cloud spend: today,
  this month, by operation and model, with daily and monthly limits and editable prices; and spending by month
  and person for the last 12 months (each person opens to their models and operations). The server forwards a fixed
  allow-list of admin calls to the enricher (`/api/v1/admin/...`), adding `ENRICHER_ADMIN_TOKEN` itself over a private
  `admin` network; the browser never sees the token.

Cloud spend is estimated from each response's token counts (thinking tokens count as output) and the price list in
enrich.db (`_cloud` config, `price_list`): rows of model, effective day, input and output USD per million tokens, edited
in Settings › Spending and prices. A model can have several rows; a call is charged at its model's row with the latest
effective day on or before the call's day, so an announced change (such as Gemini 3.6 Flash doubling on 2027-01-01) is
a row with a future date. Each call's cost is worked out when it is made and stored, so editing the list never changes
earlier days or months. Models with no row in effect count at $2 / $12 per million so they hit the limits early.
Google bills `gemini-3.5-flash` as Gemini 3.6 Flash, so the defaults give it 3.6 Flash's prices. When
the daily or monthly limit is reached, cloud endpoints report themselves unavailable and work falls back to local
models or waits. The default cloud model is pinned (`gemini-3.5-flash-lite`), because `-latest` aliases can change
model without notice.

Notes are written in the hub's note store (the Notes tab; see "Hub, collectors and the new note store"), never in
Note Station, whose files stay read only.

## Enricher

A worker that turns published notes into annotations, plus an admin REST API. It works only from published
snapshots and image blobs, never from raw notes.

### Enrichers

| Name | Input | Local tool | Default |
|---|---|---|---|
| `ocr` | image attachments | Tesseract | on |
| `entities` | sections | spaCy NER (people, organizations, products) | on |
| `embeddings` | sections and summaries | small embedding model (fastembed / ONNX) | on |
| `summaries` | sections longer than `min_chars` | 3B text model via Ollama | on |
| `links` | every URL in notes | fetch, extract main text, summarize via Ollama | on |
| `image_descriptions` | image attachments | the cloud endpoint only (like next steps): small local vision models got digits, dates and colours wrong, and a large one fills the GPU | off |
| `sensitivity` | documents with sensitive words: the passages around them | 3B text model via Ollama | on |

### Work tracking

Every input has a fingerprint: hash of the input content + enricher name + enricher version + model + settings.
`enrich.db` keeps one row per (enricher, input) with the fingerprint, status (`done`, `skipped`, `failed`), reason
and result. An item is processed when no row has its current fingerprint, so:

- **Turning an enricher on** starts a pass over all inputs from the beginning, skipping ones already done with the
  same fingerprint.
- **Changing a note, an enricher's settings or its model** changes the fingerprint, so those items are redone.
- **Turning an enricher off** stops its work immediately and drops its annotations from the next enrichment
  snapshot, which removes them from search. Its results stay in `enrich.db`, so turning it back on restores them
  without recomputing.
- **Purge** deletes an enricher's results for good.

Failed items are retried with backoff, up to a limit.

### Lanes and CPU

Enrichers run in three lanes, each its own thread, so slow AI work never holds up the fast CPU-only enrichers:
`cpu` (entities, ocr, embeddings), `links`, and `ai` (summaries, image_descriptions). Within a lane, enrichers take
60-second turns. A separate publisher thread publishes a new enrichment snapshot every 60 seconds while results
arrive, and within about 10 seconds when the set of enabled enrichers changes.

DSM's kernel does not support Docker's `cpus:` limit, so containers are pinned with `cpuset` (on the Ryzen V1500B,
threads 0-1, 2-3, 4-5 and 6-7 share physical cores): the enricher gets `0-3`, the NAS's Ollama `4-7`, and both have
low `cpu_shares` so the NAS's other apps win when the CPU is busy. Ollama runs with 4 threads: measured on this
NAS, 8 threads collapsed to 0.1 tokens/s next to a busy media server, while 4 and 6 performed the same.

Measured speeds (qwen2.5:3b, one ~780-token section summary): NAS CPU about 100 s; GTX 1650 GPU about 4-8 s.

### AI endpoints (summaries, link summaries, the sensitive check)

The enricher sends each language-model request to the first available endpoint in a configurable priority list
(`GET`/`PUT /config/ollama`), moving on when one is unavailable or fails to connect mid-request:

1. `agent` (default name `gpu-agent`): remote machines running `offload/` (Ollama or Basalt, plus a small agent).
   The agent long-polls `POST /agent/claim`, runs the job on its engine and posts `POST /agent/result`, so the remote
   machine opens no port and needs no firewall change. With Ollama it runs the model the job names; with Basalt
   (`COMPOSE_PROFILES=basalt`) it runs Basalt's one model (Qwen4-35B-A3B, images off) for every job, takes no jobs
   until Basalt has loaded it, and reports the model that ran, which is the model results are stamped with. It authenticates with `AGENT_TOKEN`, which can only take jobs
   and return results. The endpoint counts as available while an agent checked in within the last minute or is busy
   with a job it claimed; a claimed job times out after 15 minutes.
2. `ollama` (default name `nas`): the NAS's own Ollama, with `num_thread` 4.
3. `openai` (default name `cloud`): any cloud API with an OpenAI-style `/chat/completions` route. The default is
   Google's Gemini API (`gemini-flash-lite-latest`, `reasoning_effort` `low`): among the cheapest capable models,
   it reads images too, and on the **paid tier** Google does not use requests to improve its products. (The free
   tier does, so use a key from a Google Cloud project with billing turned on.) Inactive until an API key is set, so
   no note text leaves the network before that. Rate limits (429), connection errors and server errors move on to
   the next endpoint; a rejected key marks it unavailable for 10 minutes. Other providers work by changing
   `base_url` and `model` (for example DeepSeek `https://api.deepseek.com`, Mistral `https://api.mistral.ai/v1`,
   OpenAI `https://api.openai.com/v1`); `base_url` must be https.
4. `anthropic`: the Claude API through the official SDK. Supported but not in the default list.

Local endpoints run the same model name, so their results are interchangeable and switching never causes
reprocessing. Results from the cloud endpoint are stored under the same fingerprint as local ones.

To turn on the cloud fallback, either:

- put `CLOUD_API_KEY=<key>` in the NAS project's `.env` (Container Manager > Project > notes > Edit) and rebuild the
  project. Any `openai` endpoint without its own key uses it; or
- set it through the API (the key is stored in enrich.db and never returned by the API). `PUT` replaces the whole
  list, in priority order:

```sh
curl -X PUT -H "Authorization: Bearer $ENRICHER_ADMIN_TOKEN" -H "Content-Type: application/json" http://NAS:8766/config/ollama -d '{"endpoints": [
    {"name": "gpu-agent", "type": "agent"},
    {"name": "nas", "type": "ollama", "url": "http://ollama:11434", "num_thread": 4},
    {"name": "cloud", "type": "openai", "api_key": "AIza...",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "model": "gemini-flash-lite-latest", "reasoning_effort": "low"}]}'
```

Set a monthly budget alert on the Google Cloud billing account. At Flash-Lite prices (about $0.25 per million input
tokens and $1.50 per million output tokens in late 2026), redoing every summary and link summary from scratch costs
roughly a dollar; in normal use the cloud endpoint only runs when both the PC and the
NAS's Ollama are unavailable.

### Link reading: public content only

- URLs are resolved before fetching. Any address that is private, loopback, link-local or otherwise not public is
  refused, including after redirects. This keeps the fetcher off the home network.
- A page counts as needing a login, and is recorded as `skipped: login_required` and not indexed, when any of these
  is true: HTTP 401; a redirect to a sign-in host or path (Microsoft, Google, Okta, Auth0, Atlassian ID,
  `/login`, `/signin`, `/sso`, `/oauth`, `/saml`); a password field in the page; a title or main text that is a
  sign-in prompt. HTTP 403 is recorded as `skipped: forbidden` (a login wall or a site that refuses automated
  readers); it is not indexed either.
- Other skip reasons: `private_address`, `robots_disallowed`, `not_found`, `unsupported_type`, `no_content` (for
  example pages that need JavaScript), `too_large`, `blocked_domain`. Network errors and timeouts are `failed` and
  retried with backoff. The reader identifies itself with the `user_agent` setting, which by default contains
  nothing about the user.
- Only HTML, plain text and PDF are read, with size, time and redirect limits. Pages are re-checked after
  `refetch_days`.

### Enrichment snapshot

The enricher publishes `enrich-published/snapshots/<id>/annotations.db` the same way the indexer publishes notes
snapshots. It holds only results of enrichers that are turned on: `annotations(enricher, key, text, data, model_id)`
keyed by section id (summaries, entities), image md5 (ocr, image_descriptions) or URL (links), `models(id, name,
endpoint, local)`, and `vectors(key, model, vector)` for embeddings. When `CURRENT` changes, the indexer re-attaches
results to sections, stores them in `section_enrichment` and `vectors` in notes.db, and re-indexes only sections whose
enrichment changed.

Each AI-made result names the model that made it. enrich.db has a `models` table (one row per model and endpoint, such
as `gemini-3.5-flash-lite` on `cloud` or `qwen2.5:3b` on `gpu-agent`, with whether it runs on the user's own machines),
and `results.model_id` points at the row for the model that answered: the AI pool notes which endpoint and model served
each call, and the worker stamps the batch's results with it. The ids carry through the snapshot into notes.db
(`ai_models`, `section_enrichment.model_id`), so the reader shows "Made by gemini-3.5-flash-lite (cloud)" under a
result, search results show it on hover, and the MCP text says "(by …, local|cloud)". Results made before models were
recorded, and non-AI steps (OCR, entities, page text), name no model.

Meaning-based matches use cosine similarity with a cut-off (`SEMANTIC_MIN_SCORE`, default 0.62 for bge-small, where
related sections score about 0.65-0.8 and unrelated ones up to about 0.6).

### Admin API

Served by the enricher on its own port, protected by its admin token (`ENRICHER_ADMIN_TOKEN`;
separate from the MCP token).

- `GET /config`: all enrichers and their settings.
- `PATCH /config/enrichers/{name}`: `{"enabled": true|false, ...settings}`.
- `GET /status`: per enricher: enabled, pending, done, skipped (by reason), failed, last error, recent throughput.
- `POST /enrichers/{name}/reprocess`: redo every item, ignoring fingerprints.
- `POST /enrichers/{name}/purge`: delete the enricher's results.
- `GET /items?enricher=links&status=skipped`: inspect individual results.
- `GET /config/ollama`, `PUT /config/ollama`: the AI endpoint list in priority order (secrets are write-only).
- `POST /agent/claim`, `POST /agent/result`: for offload agents only, with `AGENT_TOKEN` instead of `ADMIN_TOKEN`.
  `POST /agent/sandbox/claim`, `POST /agent/sandbox/result`: the same for the sandbox runner, on the code-job queue.
- `POST /llm/run_code` (also `LLM_TOKEN`): a script for the sandbox runner, answered when it has run (503 when no
  runner is checking in). `GET /llm/sandbox`: whether a runner is there and when its image was built.
- `POST /llm/generate`, `POST /llm/web_search` (also `LLM_TOKEN`): one metered model call or web search for the hub
  (Ask, Focus, reports, digests, PR reviews), on a named endpoint, within the spending limits. `GET /llm/endpoints`
  (also `LLM_TOKEN`): each endpoint's name, type, health, a local one's context and the model a GPU agent runs, with
  no keys or addresses. `LLM_TOKEN` opens nothing else. On the GPU agent, jobs whose purpose someone is waiting on
  (`INTERACTIVE`: Ask) go ahead of background work, in their own order.
- `GET`/`PATCH /config/wake`, `POST /wake`: wake-on-LAN for the GPU PC (below).
- `POST /broker/jobs` (also `BROKER_TOKEN`): another project's AI job, answered when done. `GET /broker/jobs` (also
  `BROKER_TOKEN`): the queue. `DELETE /broker/jobs/{id}`, `POST /broker/clear`, `POST /broker/pause`: admin only.

### The GPU PC: job broker, waking and sleeping

The agent endpoint's queue (`AgentQueue` in `enrich/ollama.py`) is a small job broker. It lives in the enricher on
the NAS, which is always on, so jobs can wait while the PC sleeps; the PC's agent pulls them. Jobs come from the
enricher (summaries, the sensitive check, image descriptions) and, with `BROKER_TOKEN` set, from other projects
(`POST /broker/jobs` with `model`, `prompt`, `submitter`, optional `system`, `images`, `max_tokens`, `context`,
`purpose`, `timeout_seconds`; the call returns `{"text"}` when the job is done). Jobs run one at a time, oldest
first, and live in memory: a restart of the enricher drops them (the enricher's own work is simply redone). An agent
reports each job before asking for the next, so a job it still holds when it asks was lost on the way (a broken
connection, a restart): it goes back to the front of the queue, and fails after being lost 3 times.

Settings › System shows each job's place, who sent it and what holds it up (the queue is paused, the PC is asleep or
waking, or the jobs ahead of it), and can cancel a job, clear the queue or pause it. A paused queue gives the PC
nothing and makes the agent endpoint unavailable, so the enricher's work falls back.

```mermaid
sequenceDiagram
    participant W as Enricher worker (NAS)
    participant Q as Job queue (NAS)
    participant P as GPU PC (agent + Ollama)
    participant S as Sleep helper (PC)
    W->>W: AI work pending, no agent checking in
    W->>P: wake-on-LAN packet (again every minute)
    Note over W: holds the work up to wait_seconds
    P->>Q: claim (long poll), with its loaded models
    W->>Q: jobs
    Q->>P: one job at a time
    P->>Q: result
    P->>S: touches state/last-job
    S->>S: no job for 20 min: sleep
```

`enrich/wake.py` holds the wake settings (`mac`, `broadcast`, `wait_seconds`, `retry_minutes`, `fallback`, stored
in enrich.db as `_wake`). When AI work is waiting and no agent is checking in, the worker's AI lane sends a magic
packet and holds the work; if the PC hasn't checked in after `wait_seconds` (180), the work falls back and the next
wake is tried after `retry_minutes` (10). `fallback` says where background work runs without the PC: `nas` (the
NAS's own model, the default), `nas_cloud` (then the cloud if the NAS can't) or `cloud` (cloud first). Requests from
the hub (Ask, PR reviews) keep the endpoints' own order.

On the PC, `offload/install-windows.ps1` or `offload/install-linux.sh` installs `sleep-when-idle` (a scheduled task
or systemd service) that puts the PC to sleep after 20 minutes without a job, turns on wake-on-LAN for the wired
card, and prints the network-card and broadcast addresses for the System page. Windows' own sleep timer is turned
off so a long job is never cut short; a `state/stay-awake` file keeps the PC awake while someone uses it.

## Hub, collectors and the new note store

The hub (`notesearch/hub/`, container `notesearch-hub`) is the writable side:

- **Ingestion:** collectors push items to `POST /ingest/v1/items` with `INGEST_TOKEN`. Each item has an id (the
  source's own), a kind (email, chat, meeting, transcript, page, work_item, pull_request, document), a title, a body
  (text, html, markdown or vtt), a url, a container (folder, space, project), people and dates. Items are stored in
  hub.db, keyed by connector and source id. Unchanged items, detected by content hash, are skipped.
- **Connectors** are configured on the Admin page: a type, settings, write-only secrets, a schedule, and **runs on**
  (the collector that runs it). Collectors fetch their configuration (`GET /ingest/v1/config?collector=`), run due
  connectors, and report status and sign-in prompts back. Microsoft Graph device codes and Zoom sign-in links appear on
  the Admin page. Connector code is in `notesearch/collect/`, uses only the standard library (except
  `pypdf` for PDFs in a transcript folder, and `pywin32` for Outlook desktop), and runs in the NAS container or on a
  work PC (see `notesearch/collect/README.md`).
- **Publishing:** the hub writes `hub-published/snapshots/<id>/sources.db` with every document that should be
  searched. That is ingested items whose connector's "Searched" switch is on (the default), the Notes tab's
  notes, Ask's documents, and Focus notes. The indexer mounts it read-only at `/hub` and syncs it as a second
  source. Documents are tracked in `items` with category `hub`, added, replaced or deleted by signature, and stored as
  ordinary documents and sections:
  - **Transcripts** are split into parts of about 3,000 characters, with time stamps, and each speaker counts as a
    person in that part.
  - **New notes** (the Notes tab) are indexed as Note Station's are: a section per heading, where a short, mostly bold
    line counts as one; people from tags, 1:1 headings and names; the date in the title; checkboxes as to-dos. Their
    tags and files travel in the snapshot (`tags`, `attachments`), and each file is copied once to
    `hub-published/files/<md5>`: pictures go on to the enricher (OCR, descriptions) and attached PDFs and transcripts
    become documents of their own. `NOTE_VERSION` in `sources.py` reads every note again when the conversion changes.
  - **PDFs** from a folder connector arrive as `document` items in Markdown, one `## Page N` heading per page, so each
    page is a section.
  - **Everything else** is split by length.

  Each document's `url` links to the original, and search can filter by the new kinds.
- **Settings for the indexer** travel in the same snapshot (table `settings`). `note_station` is `off` when the
  shared setting `index_note_station` is off (Settings › Sources, admins only). The indexer then lists no Note Station
  items, so everything it indexed from Note Station is removed like deleted notes: documents, sections, notebooks and
  attached documents. It doesn't read the Note Station folder at all while off. Turned on again, every item is read
  again; enrichment is kept by the enricher, so that is quick.
- **The new note store** (`notesearch/hub/notes.py`) keeps one Markdown file per note under `hub-data/notes`, with
  front matter (title, notebook, tags, created, modified), attachments in `files/<id>/`, the last 50 versions in
  `.history/<id>/`, and deleted notes in `.trash/`. Saves carry the version they started from, so concurrent edits are
  refused instead of overwritten (HTTP 409). The Notes tab edits it through the server, which forwards an
  allow-list of hub calls with `ADMIN_TOKEN`.
- **Notes without the server** (the "notes on this device" part of `ui/app.js`, and `ui/sw.js`):
  - **Kept on the device:** every change in the editor is also kept in the browser (localStorage) until the server has
    it, so nothing typed is lost when the server or network is down, the page is left or the browser closes.
  - **Ids made by the page:** a new note gets its id in the page, in the server's `n_YYYYMMDD_xxxxxx` form, and is
    created with it (`POST /notes` with `id` and `created`). A note written offline keeps its id and link. Sending the
    same id again returns the existing note with `existed: true` (200), so a lost answer can't make a duplicate.
  - **Sync:** what's waiting is sent on load, when the browser comes online, and every 20 seconds while anything waits.
    A change saved over a version changed elsewhere gets the usual 409; the note then waits for a choice (Keep mine /
    Use theirs) instead of overwriting.
  - **Opening offline:** the service worker keeps the page's own files (network first, so new versions show up as
    before; never `api/`), so the app opens with the server down. The note list and the 30 notes opened lately are
    kept too. Pictures and files need the server. It needs HTTPS (or localhost) for the service worker.

**Repositories and code** (the core's repository list: `notesearch/hub/repositories.py`; the code module:
`notesearch/modules/code/`; the collectors' side: `notesearch/collect/code.py`): the hub's code.db holds the
repository list and the code of searchable repositories. The list is the core's (connectors, PR reviews and the
sources snapshot use it); the files, the code index, code search and the Code page are the code module's, which
can be left out (see "Modules").

- **Catalog:** discovered by the GitHub and Azure DevOps connectors, plus your settings: searchable (shown as
  "Collect"), index code, aliases, description, project, version, status, same-as and branch.
- **List first, then choose:** each run of a source-control connector first lists the repositories. New ones start
  not chosen. The hub sends each collector its chosen repositories (`selected_repos`, including duplicates whose
  "same as" primary is chosen). While none are chosen, the connector collects nothing tied to a repository and says
  so on the Admin page. Afterwards it collects pull requests, issues and code from chosen ones only. A repository
  chosen since the last run gets `days_back` of history. Azure DevOps work items belong to projects, so they are
  collected either way. A collector from before this (no `selected_repos`) collects everything; the snapshot still
  hides unchosen repositories.
- **Code:** one row per text file in code.db, and the code search index beside it (`modules/code/repos/index.py`, Tantivy, in
  `code-index/` next to code.db). Path and content are cut into lowercase trigrams, so any piece of 3+ characters is
  found (identifiers included); a search finds files holding every trigram of each term, ranked by BM25 with the path
  weighted 8 times the content, then keeps only files where each term really appears (trigrams can come together by
  chance). The hub keeps the index in step as files arrive and go, and rebuilds it from code.db when it was never
  built or doesn't hold the same number of files (a restart in the middle of a sync).
- **Collectors:** fetch a repository's branch as an archive when its head commit changed, and upload the files in a
  begin, files, end sync. The hub upserts the files (unchanged ones are not reindexed) and deletes files missing
  from the sync.
- **Publishing:** a code snapshot in `hub-published/code/` holds a SQLite backup of code.db, which the server opens
  read-only, and a copy of the search index, which it copies into its own `/tmp` first. Both serve `search_code`,
  `read_code_file`, `list_repos`, `/api/v1/code/*` and the Code tab.
- **PRs and issues:** ingested items that belong to a repository carry its key. The sources snapshot leaves out items
  from repositories that are not searchable, which makes it an allow-list. It adds the repository's label, project,
  version, status and aliases to the rest, so earlier names find them too.
- **Why not a separate code-search service:** Sourcebot (built on Zoekt) was considered. It would add three
  containers (Sourcebot, Postgres and Redis, with at least 4 GB) and need API keys created in its own UI. It remains
  an option for regex and symbol navigation later.

### Moving off Note Station

1. **Import:** `python -m notesearch.importer --from /notes --to /hub-data/notes` (with the hub stopped, since it
   writes into the Notes tab's folder). Each note becomes `<id>.md` with its notebook, tags, dates, attachments and
   linked to-dos, and keeps `source: notestation:<id>`. `.import-state.json` maps Note Station ids to note ids, so a
   rerun updates changed notes and leaves ones edited since alone. A daily note gets front matter `day:`, so the Day
   page uses it. That means a title like `Daily 12/9/26`, or just a date in a "Daily Notes" notebook. One note per
   day; a day that already has a Day page note keeps it.
2. **Focus carry-over, record:** to-do keys hash the section id, which changes when a note moves. Before switching,
   `POST /priorities/carry-over {"step": "record"}` lists the open to-dos Focus has state, a first-seen time or
   notes for, with each one's note and text.
3. **Switch:** turn off `index_note_station`, then wait for the indexer. The Notes tab's notes are always searched, so
   until then each imported note is found twice.
4. **Focus carry-over, apply:** `POST /priorities/carry-over {"step": "apply", "entries": [...]}` (`"dry_run": true`
   to preview). Each to-do is matched in its new note through `.import-state.json` and the same text, or by text alone
   when only one open to-do has it. Its state moves unless the new key has its own, and it keeps the earlier first-seen
   time so it isn't announced again. Its notes move too. The result lists what couldn't be matched; the move is in the
   change log. Claude can't call it.

## PR reviews

The hub reviews GitHub and Azure DevOps pull requests (`notesearch/hub/review.py`, the UI's Reviews tab).

**Start page.** Clicking Review (or "Review with Priority Hub" on a PR waiting on you) opens a page before anything runs
(`GET /reviews/prepare?pr_url=`):

- **Summary:** the PR's facts (files, lines added and removed, branches, comment threads, an earlier review of it) and a
  short neutral summary with the parts worth a close look, from the quick model (`POST /reviews/summary`, metered,
  made once per PR).
- **Rules and details:** the rules that apply to the repository, the repository's own instructions (`CLAUDE.md`,
  `AGENTS.md` and the like), the context to search, and a focus.
- **Model:** the review model, or the coding model when an admin has set one (`coding_model`, on `coding_endpoint`,
  or the review endpoint when that's empty).

The fetched PR is kept for 10 minutes, so the page and its summary fetch it once. A review started on the coding model
records it (`models.choice`, `models.review`, `models.endpoint`) and keeps using it for checking its findings, judging
replies and drafting answers, even if the setting changes later.

Each review runs as a background job:

1. **Fetch** the PR with the matching connector's token: title, description, changed files and diffs, existing
   discussion, and for Azure DevOps its linked work items. Azure DevOps diffs are computed from the before and after
   file contents.
2. **Plan:** a small model (`planner_model`) turns the PR into note searches, people and code identifiers.
3. **Gather:** the hub calls the server's REST API (`SEARCH_URL`) for matching note and source sections
   (meetings, transcripts, chats, email, pages), with their full text. It also gathers code from other repositories
   and the catalog's descriptions of related repositories in the same project.
4. **Review:** a stronger model (`review_model`) gets the review rules that apply (all repositories, a project, or a
   repository), the context labelled `[S#]`, and the diff with right-side line numbers. It returns JSON findings:
   file, line, severity, rule, a public comment, and a private rationale citing sources. Lines not in the diff are
   moved to file-level or general comments.
5. **Post:** only the findings the user selects, after editing. GitHub gets one review (inline comments, falling back
   to the review body). Azure DevOps gets one thread per comment. The ID of each posted comment is recorded.

Model calls go through the enricher's `POST /llm/generate` on a named endpoint (normally `cloud`), so the spending
meter and limits apply. The public comment text is instructed never to quote or name private notes, transcripts,
chats or who said what; that context only appears in the private rationale.

**Watching:** after posting, the review is watched every `watch_minutes` (default 5). The hub polls the PR for new
comments and records what changed in `review_events`:
- replies to the reviewer's own comments, linked to the finding
- other new comments
- resolved Azure DevOps threads
- merges and closures

Watching stops 3 days after a PR closes. Unread activity shows as a badge on the Reviews tab, and optionally goes to
`notify_webhook` (Teams workflow or Slack `{"text"}`, or ntfy plain text). Replies can be drafted from the same
context and posted into the right thread.

**Training data:** each review keeps the context it used (full text), the models and prompt version, every finding
the model returned, and what the reviewer did with each one:
- not posted, posted, or edited (with the final text)
- the reviewer's rating (up or down) and a note

It also keeps the conversation that followed, including the reviewer's replies and their drafts. `GET
/reviews/export` downloads it as JSON lines, one record per finding.

## Focus (priorities)

`notesearch/hub/priority.py` builds one ranked list of what is waiting on the user (the UI's Focus tab, the MCP tool
`whats_next`, `GET /api/v1/hub/priorities`). Candidates:
- open checklist items and Note Station to-dos, from the server's to-do API
- unanswered replies and comments on posted PR reviews
- emails and Teams chats from the last `priority_request_days` that look like requests to the user. Messages the
  user sent are ignored (`OWNER_NAMES`), and so are chats where the user wrote last.
- alerts in Teams alert channels: the Teams agent copies the channels named in `teams_channels` (Settings › Push
  agents; the agent reads the list from `/ingest/v1/agent-config` at the start of every run) as container
  "Teams channel". A channel post counts only as an alert that is still firing, for example
  "Alert '<name>' was fired", "urgent action required", a failure or an outage word. An alert resolved later the same
  day ("… was resolved") drops out, and so does anything before the user's own last post there. There is one item
  per channel, from its latest day, titled by the alerts. It scores 75 (P1) while a day old or less, then 15.

Each candidate gets a score from 0 to 100, with the reasons shown:
- **due date:** set on the item, or written in the text, such as "EOD", "tomorrow", "by Friday", "12/10", "Dec 9"
  or "next week", read relative to the day it was written
- **urgent wording,** or, when `priority_ai` is on, a Flash-Lite rating of urgency and importance (cached per item
  text, at most one call every 10 minutes, metered as "priority")
- **people** listed in `vip_people`
- **someone waiting** on a reply
- **age:** open to-dos slowly rise; old messages fade

Bands: P1 is 70 and up, P2 45, P3 25, otherwise P4. The user's actions are kept in `priority_state` and win over the
computed score:
- choosing a priority
- dragging or moving an item, which stores a score between its new neighbours
- pinning, snoozing until a date, or marking done
- closing as a duplicate (`closed_as = 'duplicate'`): it leaves Focus like a done item, but the Done tab labels it
  and the day's log doesn't count it as done; a duplicate doesn't close the item it was merged into (`same_as`)

**Focus notes** (`priority_notes`): what the user did about an item, written with Note on the item. They stay after
the item is done or leaves Focus, and are listed in Focus › Notes and read by Ask's `action_notes`. Each note is also
in the search snapshot as its own document, kind `action_note` (container "Focus notes"), titled with its item's
title. Search, Ask's `search_notes` and the MCP find it by words or meaning, and the `kind` filter can pick only these.
Adding or deleting a note publishes a new snapshot; notes are never edited, so the id and time are the signature.

**Worked out when things change, scored on read.** What each email or chat day says for Focus (a request? from whom?
does it name you? an alert or blocker?) is worked out once and stored in `focus_signals` (hub.db), with the item's
hash and a fingerprint of what it was read with (your names, the watched reports, `SIGNAL_RULES`): the hub does it in
the background as items arrive, and the list redoes only items that are new, changed or read under older settings or
rules. What depends on other messages (a chat answered on a later day, one item per alert channel) and on the clock
(due dates, age), the AI ratings and your own choices are applied each time the list is read. Automated reports keep
which version of each chat day they have looked through (`report_scans`), and merged next steps are kept until the
steps change.

**Alerts for new items.** Ingested messages wake the Focus check (`focus_watch`): it waits until no batch has come for
8 seconds, so one collector run gives one alert, then records what's new and announces the items in the `focus_notify`
bands. It also runs every 5 minutes for what changes without a message (due dates, to-dos, next steps). An alert goes to
`notify_webhook` (ntfy or a Teams workflow) and, as a desktop notification, to browsers that turned it on and have a page
open (https only). It names just the priority and the kind of item unless `focus_notify_details` is on. One that can't be
sent goes with the next check. How fast a message arrives depends on its collector: the Teams agent runs on a schedule.

## Next steps from meetings and notes

The enricher's `next_steps` step reads every meeting transcript, plus meeting summaries that mention next steps
(such as Zoom AI summaries). It extracts each agreed next step with:
- the step itself
- its owner, as named in the meeting ("I'll" resolved to the speaker)
- a due date, when one was stated or implied
- a supporting quote

It also reads the user's own recent notes (written in the last 45 days, `NOTE_DAYS`) for commitments. A note is sent
only when its wording looks like one (`_COMMITMENT`: "I will", "we'll", "need to", "must", "by Monday", "follow up",
"due"…), so most notes never reach the model. Notes use their own prompt (`NOTE_STEPS_SYSTEM`):
- the owner is "me" when the writer is responsible or shares the task ("Sam and I will…"); otherwise the person named
- due dates are read relative to the note's date ("by Monday" is the first Monday after it)
- checkbox lines (already tracked as to-dos), things already done, ideas, questions and other people's plans are
  left out

It runs on the named cloud endpoint with Flash-Lite (local 3B models can't follow long transcripts) and is metered
as "next_steps". The step is redone only when the transcript or note text, or the model, changes.

- **Indexer:** stores the steps in `action_items`, each tied to the transcript part containing its quote, and adds a
  "Next steps" block to the transcript's first part, so they're searchable and shown in the reader.
- **Server:** `GET /api/v1/action-items` and the MCP tool `meeting_next_steps` list all of them, with their owners.
- **Hub:** decides which are the user's by matching owners against `my_names` (default `OWNER_NAMES`): exact, first
  name, or full name; an owner of "me" (from a note) is always the user's. Those appear in Focus (with their due date, as "assigned to you in a meeting"), in the To-dos
  tab ("Assigned to you in meetings") and in `open_action_items`. Marking one done uses Focus's done state, so it
  clears everywhere. The To-dos tab's "Meeting next steps" view shows everyone's, grouped by meeting.

## Ask (agentic search)

`notesearch/hub/ask.py` answers questions in the UI's Ask tab with an agent loop on `ask_model` (default
`gemini-3.5-flash`, through the hub's models, which call the enricher's metered `/llm/generate`, purpose "ask").

- **Each step:** the model returns JSON with either a tool call or the final answer. It gets at most `ask_max_steps`
  (default 8) tool calls, then is told to answer.
- **Fast / Balanced / Deep** (`MODES`), picked above the question box, with an optional model that overrides the
  mode's default. A follow-up keeps its conversation's choice unless changed. The question records the model it ran on.

  | Mode | Default model | Steps | Each tool result | Research kept | Earlier turns | Answer |
  |---|---|---|---|---|---|---|
  | Fast | `planner_model` | 4 | 3,000 chars | 30,000 chars | 2 × 1,500 | 4,000 tokens |
  | Balanced | `ask_model` | `ask_max_steps` | 6,000 | 70,000 | 4 × 3,000 | 8,000 |
  | Deep | `review_model` | 16 | 12,000 | 200,000 | 8 × 6,000 | 16,000 |
- **The GPU agent's model** (`local:<model>`, offered in the model list when there is an agent endpoint, with its
  model and context): runs every step on the GPU agent (see "Model calls"), for free, and nothing goes to the cloud.
  Its context is much smaller, so the mode's limits are capped: 3,000 chars of each result, 2 × 1,500 of earlier
  turns, answers of up to 3,000 tokens, and research kept to what fits the agent's context (Settings › AI models)
  after the instructions and the answer: (context − 3,000 − 3,500) × 3 characters, at least 8,000 (about 30,000
  for a 16k context). Web search is offered only through SearXNG or Tavily (Google's runs through Gemini in the
  cloud), and an empty reply is retried on the same model instead of the quick-task model. A question isn't started while the agent is down; the page says it's unavailable.
- **Tools** are read-only, through the server's REST API, plus Focus from the hub:
  - `search_notes`, `read_note`, `notes_on_date`
  - `open_todos`, `meeting_next_steps`, `whats_next`
  - `search_code`, `read_code_file`, `list_repos`, `list_people`
  - `web_search`, `run_code` and the person's MCP tools: each only when allowed (below).
- **Citations:** every item a tool returns is labelled `[S#]` and recorded as a source (note and section, or code
  file). The answer must cite labels; only labels that were given are kept, and the UI turns them into links to the
  exact section or file.
- **Follow-ups** carry up to the last four questions and answers of the conversation, and their sources.
- **Scopes:** a question can be about the Focus list (`focus`), the to-dos (`todos`), one Focus chat or email
  (`msg:<key>`) or one Focus item (`task:<key>`). A scope adds its context to the system prompt. The **💡 Suggest**
  button on a Focus item starts a `task:` question ("How do I get this done?"). The model researches the item first,
  then gives the next step, a short plan, what is unclear and, when someone is waiting, a draft reply. The item is
  source S1. If the item already has a suggestion, the button opens it instead of asking again. The **Ask** button
  next to it opens the same `task:` conversation with an empty question box, for any question about the item.
- **Who may use the extra tools** (`hub/policy.py`): one check, `Policy.allowed(feature, user)`, for `web_search`,
  `run_code` and `mcp`. The shared setting `tool_policy` (admin only) gives each feature a default (anyone, admins or
  nobody) and optional rules per organization (anyone or nobody; a person in several gets nobody if any says so). On
  top, the person turns the feature on (`ask_web_search`, `ask_run_code`, `ask_mcp`; all off by default; Settings ›
  Ask tools). The tools a question gets are decided once when it starts. Limits are settings shown in the same page:
  `code_timeout_seconds`, `code_memory_mb`, `code_max_output_kb`, `code_runs_per_question`, `mcp_max_connections`,
  `mcp_max_tools`, `mcp_call_timeout`, `mcp_approval_minutes`.
- **Run code** (`run_code`, `hub/sandbox.py`): the model writes a short Python script; the hub sends only that to the
  enricher (`POST /llm/run_code`), which queues it on a queue of its own (not the GPU agent's). The sandbox runner on
  the GPU machine (`offload/runner`, outgoing connections only, `AGENT_TOKEN`) takes it and starts a new container from
  the sandbox image (`offload/sandbox`): network `none`, read-only system with small in-memory `/work` and `/tmp`,
  memory without swap, one CPU, 128 processes, the time limit, user 65534, every capability dropped,
  `no-new-privileges`, removed afterwards. The script goes in as an argument and the result comes back on the
  container's output (exit code, output, the files it saved, base64, within `code_max_output_kb`). The files are kept
  for the question; `write_document` and `revise_document` attach the ones their text refers to as `files/<name>`.
  The runner builds the image itself and rebuilds it every `SANDBOX_REBUILD_DAYS` (7) without the cache, for system
  security fixes; Dependabot bumps the pinned libraries and base images, and `.github/workflows/sandbox-scan.yml`
  builds, tries and Trivy-scans both images every week.
- **MCP tools** (`hub/mcp_client.py`, repository `mcp_connections`): each person's connections to remote MCP servers
  (streamable HTTP, or SSE for older ones), with an optional key sent in a header and kept in the vault
  (`mcp/<id>`). Addresses on the hub's own machine and its services are refused, and nothing is started on the hub.
  Adding or refreshing a connection reads its tools; read-only ones (the server's `readOnlyHint`) start allowed, the
  rest must be ticked. Ask sees allowed tools as `<connection>__<tool>`, at most `mcp_max_tools`. A tool that isn't
  read-only waits for approval: the question shows the call (`pending`) on the Ask page and waits up to
  `mcp_approval_minutes` for Approve or Decline (`POST /ask/{id}/approve`, from the web page only); no answer means
  it isn't run. Results are marked as data from an MCP server, not instructions.
- **Web search** (`web_search`): for what isn't in the user's data, such as a vendor's features or public
  documentation. The hub calls the enricher's `/llm/web_search` with the provider from `web_search_provider`:
  - `google`: Gemini's native `generateContent` with the Google Search tool on the cloud endpoint, using
    `ask_model` (the OpenAI-compatible API can't search);
  - `searxng`: a SearXNG instance (`SEARXNG_URL`; `offload/compose.yaml` runs one, profile `searxng`), free;
  - `tavily`: Tavily's API (`TAVILY_API_KEY`), a free tier.
  `GET /llm/web_search` says which are set up.
  - **What comes back:** a short summary of the pages, plus each page as a `web` source the answer cites like a note.
  - **Privacy:** the tool's description tells the model to write queries about the public topic only, never with
    names or details from the notes.
  - **Cost:** metered as operation "web_search": the model's tokens plus `SEARCH_USD` ($0.014) per search the model
    ran. Google's monthly free allowance isn't subtracted, so the spending limits err on the safe side.
- **Kept for improvement:** questions, steps, answers, sources, ratings and notes, downloadable as JSON lines from
  `/ask/export`.

Not yet built: an inbox of questions and requests extracted from incoming items, and a decision log.
