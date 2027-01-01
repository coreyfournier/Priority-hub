# Priority Hub

[![CI](https://github.com/coreyfournier/Priority-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/coreyfournier/Priority-hub/actions/workflows/ci.yml)

A self-hosted search, priority and question-answering layer over your own notes and work: meeting notes, to-dos,
meeting transcripts, Teams chats, email, Confluence pages, pull requests and code. It runs on a home NAS, keeps your
data there, and lets Claude (through MCP) or a web app search and reason over all of it.

> **Status: personal project, and an evolution.** Priority Hub began as a way to let Claude search Synology Note
> Station notes. Work sources, Focus, PR reviews, Ask and its own Markdown notes were added around that core, and Note
> Station is now optional; see [Notes](#notes).
> It is built and tested on one Synology NAS (DSM 7.2, x86-64) with one user. Expect rough edges.
>
> The project was called NoteSearch until it outgrew search; the code, containers and commands still use that name
> (`notesearch`).

## Goals

- **One place to find anything I wrote or was told.** Notes, transcripts, chats, email, pages, PRs and code, searched
  together, by words and by meaning, with filters for people, dates and notebooks.
- **Know what needs me next.** One ranked list of open to-dos, next steps from meetings and notes, messages waiting
  on a reply, PRs waiting on my review and automated reports that changed, with the reason each item is there.
- **Answers with sources.** Questions answered by an agent that searches step by step and cites the exact note
  section, message or file it used.
- **Private by default.** Data stays on the NAS, and every change to a note is kept in its history. Local models do
  most AI work; a cloud model is optional, metered, and has spending limits.
- **Works with what my company allows.** Where an API needs an app registration I can't get, a Claude agent with its
  own connectors (Teams, Zoom, Claude artifacts) pushes the data instead.

## What it does

| Area | What you get |
|---|---|
| **Search** | Hybrid search (BM25 words, phrases, and embeddings for meaning) over note sections and ingested items. Filters for person, notebook, dates and kind. Snippets also match text found in images and linked pages. |
| **Claude (MCP)** | MCP tools such as `search_notes`, `get_note`, `notes_on_date`, `open_action_items`, `meeting_next_steps`, `whats_next`, `search_code`, `read_code_file`, `list_repos` and `list_people`; your time (`my_metrics`), a whole day (`day_summary`), PRs and reviews (`pr_reviews`, `get_review`), a Focus item's background (`focus_item`), Ask's documents and earlier answers (`list_documents`, `read_document`, `ask_history`, `read_ask`); when you allow it, `update_focus_item` and `add_focus_note` (done, snooze, pin, priority, notes) and `create_note`, `append_to_note`, `update_note` and `add_attachment` for the Notes tab (never delete). |
| **Web app** | Focus, Ask, To-dos, Reviews, Search, Browse, People, Code and Settings. No build step; installable on a phone's home screen. |
| **Focus** | A ranked list (P1-P4) of what's waiting on you: to-dos, meeting next steps, chats and email that ask something of you, PR review replies, automated reports (with day and week changes), each with its reasons. Pin, snooze, reorder, mark done or close as a duplicate. |
| **Ask** | An agent that searches your notes, chats and code, cites sources, keeps history, and can be scoped to a Focus item, a message or a PR review. Writes documents. Each person can turn on three more tools: web search (Google through Gemini, a self-hosted SearXNG, or Tavily), **run code** (short Python scripts in a sandbox on the GPU machine; a QR code, a chart or a spreadsheet lands in the document) and the tools of **MCP servers** they connect (a tool that changes something waits for their approval). |
| **PR reviews** | Reviews GitHub and Azure DevOps pull requests using your review rules, the repo's own conventions and the context in your notes and chats. Checks its own findings, skips duplicates of existing comments, and posts only what you choose. Then watches for replies. |
| **Enrichment** | Text in images (OCR), people and organizations, section and link summaries, image descriptions, embeddings, and next steps extracted from meeting transcripts and from commitments in your recent notes. |
| **Work sources** | Collectors for Microsoft 365 (Graph), Outlook desktop, Zoom, Confluence, Azure DevOps, GitHub, folders of transcripts and PDFs, and a **push** type for agents and scripts. |

## How it works

```mermaid
flowchart TB
    subgraph IN["Sources"]
        direction LR
        NOTES["Notes tab<br/>Markdown notes in the hub"]
        NS[("Note Station files<br/>optional")]
        COL["Collectors<br/>NAS container, work PC"]
        AG["Claude push agents<br/>Teams, Zoom, artifacts"]
    end

    subgraph NAS["On the NAS (Docker)"]
        direction LR
        IDX["indexer<br/>builds the search index"]
        HUB["hub<br/>items, Focus, Ask, PR reviews"]
        ENR["enricher<br/>OCR, names, embeddings, summaries"]
        SRV["server<br/>MCP, web app, REST API"]
    end

    subgraph AI["AI models"]
        direction LR
        GPU["GPU agent, first<br/>Basalt (Qwen4) or Ollama"]
        FB["When it's away: a setting<br/>NAS Ollama and/or cloud"]
        CLOUD["Cloud model<br/>Ask, PR reviews, images; metered"]
    end

    subgraph TOOLS["Ask's tools, on the GPU machine (optional)"]
        direction LR
        SBX["sandbox runner<br/>a script per container, no network"]
        SX["SearXNG<br/>web search"]
    end
    MCPX["MCP servers<br/>each person's own"]

    USERS["Claude, browser, phone"]

    NOTES --> HUB
    NS -. "read-only, optional" .-> IDX
    COL -- "items" --> HUB
    AG -- "items" --> HUB
    HUB -- "sources snapshot" --> IDX
    IDX <-- "notes / enrichment snapshots" --> ENR
    IDX -- "search snapshot" --> SRV
    HUB -- "code snapshot" --> SRV
    ENR --> AI
    ENR -- "code jobs, searches" --> TOOLS
    HUB -. "Ask: tools you allowed" .-> MCPX
    USERS --> SRV
```

1. **Indexer:** builds the search index from what the hub publishes: your notes from the Notes tab and every item
   from collectors and agents. It splits them into sections, finds people, dates, to-dos and links, merges in
   enrichment, and publishes an immutable snapshot. It has no network. Optionally it also reads Synology Note
   Station's files directly, read-only and with no DSM login (see [Notes](#notes)).
2. **Enricher:** works only from published snapshots. CPU work (OCR, entities, embeddings) runs on the NAS.
   Background language-model work (summaries, link summaries, the sensitive check) goes first to the **GPU agent**: a
   PC or server with an NVIDIA GPU running Basalt (Qwen4-35B-A3B) or Ollama, which polls for jobs, so it opens no
   ports. When it's away, a setting (Settings › System) says where that work goes instead: the NAS's own Ollama, the
   cloud, both in either order, or the cloud only. The cloud model (Gemini by default) has daily and monthly spending
   limits; Ask, PR reviews, Focus summaries and image descriptions use it, and Ask can also run on the GPU agent
   (`local:qwen4`).
3. **Hub:** the writable side. It keeps your notes (Markdown, with history), and collectors and agents push items to
   it. It also stores connector settings, Focus state, PR reviews and Ask history, and publishes what should be
   searched as snapshots.
4. **Server:** read-only. Serves the MCP endpoint for Claude, the REST API and the web app from the published
   snapshots. It never writes and never calls out; admin actions are forwarded to the enricher and hub over a private
   network.

Design rules: every store has exactly one writer (notes: the hub); readers only open published snapshots; only the
indexer can read Note Station's files. Containers run read-only, with all capabilities dropped, and as a non-root user except the indexer, which
gets only the capability to read files.

More detail (the note store, search ranking, enrichment tracking, scoring rules, review pipeline, the Note Station
file format) is in
[ARCHITECTURE.md](ARCHITECTURE.md).

## Requirements

- A **Synology NAS** with DSM 7.2 and **Container Manager** (Docker Compose). Built on an AMD Ryzen V1500B (4 cores,
  8 threads); the NAS's local models need a few GB of free memory.
- Optional: **Note Station**, if you have notes there to search or to import into the Notes tab.
- Optional: a Windows PC with an **NVIDIA GPU** and Docker Desktop for fast local AI (`offload/`). Without it, local
  summaries on the NAS CPU take minutes each.
- Optional: a **Gemini API key** (paid tier, so requests aren't used for training) for the cloud model. Ask, PR
  reviews, Focus summaries and meeting next steps need it; search does not.
- Optional: a work PC with **Python 3.10+** for collectors that must run there (Outlook desktop, local folders).
- Optional: **Claude Code** with the Microsoft 365, Zoom or artifacts connectors, for the push agents.

## Setup

### 1. Get the code onto the NAS

Clone or copy this repository to a folder on the NAS, for example `/volume1/docker/notes`.

### 2. Create `.env`

In that folder, create `.env` with long random values (32+ characters each; for example `openssl rand -hex 24`):

```
MCP_TOKEN=...          # Claude's first token for /mcp (moved into Settings › Tokens on start; optional after)
ADMIN_TOKEN=...        # between the server and hub; never sent to the browser
ENRICHER_ADMIN_TOKEN=... # the enricher's settings, prices and keys (only the server and enricher hold it)
LLM_TOKEN=...          # the hub's model calls through the enricher, and nothing else there
INGEST_TOKEN=...       # collectors and push agents
AGENT_TOKEN=...        # GPU offload agents (leave empty to turn them off)
CLOUD_API_KEY=         # optional: Gemini API key for the cloud model
OWNER_NAMES=Your Name  # your names as they appear in notes and chats (comma-separated)
TZ=Europe/London       # your time zone
GELF_URL=              # optional: udp://host.docker.internal:12201 sends logs to a Graylog GELF UDP input
```

`.env` is in `.gitignore`. Keep it out of source control.

### 3. Build the images

Over SSH on the NAS, from the project folder:

```sh
docker build -t 127.0.0.1:5050/notesearch:latest .
docker build -t 127.0.0.1:5050/notesearch-enricher:latest -f Dockerfile.enricher .
```

The compose file names images in a local registry at `127.0.0.1:5050`. Building with those tags means no registry
is needed; to use one, run a `registry:2` container on that port and push the images to it.

### 4. Check the compose file for your NAS

[docker-compose.yml](docker-compose.yml) assumes:

- Note Station's files, if you use it, are at `/volume1/@SynoDrive/NoteStation` (the DSM default). Change the
  indexer's volume if not; without Note Station, turn off **Settings › Sources › Search Note Station notes**.
- 8 CPU threads: the enricher is pinned to `0-3` and Ollama to `4-7` with `cpuset`. Adjust these for your CPU.

### 5. Start it

First create the vault's key (see [The vault](#the-vault)), next to the compose file and outside `./data`:

```sh
mkdir -p secrets
python3 -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())" > secrets/vault.key
sudo chown 10001 secrets/vault.key && sudo chmod 600 secrets/vault.key   # the hub's user in the container
```

Keep a copy of `secrets/vault.key` somewhere else, such as a password manager. Then:

```sh
docker compose -p notes up -d
```

Or create a project in Container Manager pointing at the folder. Then:

- Open the web app at `http://<nas>:8765/`.
- Under **Settings › AI models**, check the models and endpoints. If background work may run on the NAS (Settings ›
  System), the NAS's Ollama downloads its models the first time they're used; it is slow (minutes per summary on a
  NAS CPU), so a GPU agent or the cloud is the better choice.
- The first index of a few hundred notes takes a minute; enrichment then continues in the background.

### 6. Connect Claude

The MCP endpoint is `http://<nas>:8765/mcp` with `Authorization: Bearer <token>`: MCP_TOKEN at first, or a token
made in **Settings › Tokens**, where each token says what it may do (Read, Edit, Send items), can be revoked, and
shows every change made with it. For Claude Code:

```sh
claude mcp add --transport http notes http://<nas>:8765/mcp --header "Authorization: Bearer <MCP_TOKEN>"
```

The web app and REST API are open on the network (`WEB_OPEN=1`) for use at home or over a VPN. Don't expose port 8765
to the internet; set `WEB_OPEN` to `0` to require the token everywhere.

**Signing in (optional).** To reach the web app through a reverse proxy, with each person signing in, use the
`signin` gate ([oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/)) with an OpenID Connect provider such as
Synology SSO Server. Register an app with the redirect URI `https://<site>/oauth2/callback`, then add to `.env`:

```sh
SSO_ISSUER_URL=https://sso.example.com/webman/sso    # the provider's issuer
SSO_CLIENT_ID=...                                      # from the provider's app
SSO_CLIENT_SECRET=...
SSO_REDIRECT_URL=https://hub.example.com/oauth2/callback
SSO_COOKIE_SECRET=...      # openssl rand -base64 32 | tr -- '+/' '-_'
SSO_GATE_SECRET=...        # openssl rand -hex 32
SSO_ADMIN_EMAIL=you@example.com   # the e-mail you (person 1) sign in with
SSO_ALLOWED_GROUPS=               # optional: only members of these provider groups may sign in
SSO_ISSUER_HOST=sso.example.com   # optional: the SSO server's name, when it runs on this same machine
WEB_OPEN=0
```

Start it with `docker compose --profile signin up -d` and point the reverse proxy at `127.0.0.1:4180`. People are
matched by the e-mail they sign in with. Someone new becomes a new person on their first sign-in, with nothing but
their own data until an admin adds them to an organization. An admin sets sign-in e-mails, and can turn adding new
people off, in Settings › Organizations. `/mcp` passes through the gate untouched and still needs a token.

### 7. Optional: GPU offload

On a computer with an NVIDIA GPU and Docker (Linux with the NVIDIA container toolkit, an Unraid server through
Komodo, or Windows with Docker Desktop and WSL2), copy [offload/](offload/), create `offload/.env` with `AGENT_TOKEN`
(same as the NAS) and `ENRICHER_URL=http://<nas>:8766`, and run `docker compose up -d` there. It shows up under
**Settings › AI models** and takes background AI work first while it's on.

- **Basalt** (`COMPOSE_PROFILES=basalt`, recommended on an RTX 50-series card): runs
  [Basalt](https://github.com/jesdga95/basalt) with Qwen4-35B-A3B, one much larger model for every local job, at
  about 240 tokens a second on a 16 GB card. It needs about 35 GB of disk (put `FAST_DIR` on an SSD or NVMe) and 12 GB
  of free RAM; the first start downloads the model and builds Basalt. Set the GPU endpoint's context in Settings ›
  AI models to Basalt's (`BASALT_CONTEXT`, 16384 by default).
- **Ollama** (without a profile): runs the smaller model each job names (set per task in Settings › AI models),
  for other cards.

Image descriptions always run on the cloud endpoint.
To try the model yourself, set `BASALT_PORT` (for example `8090`): Basalt's own page, with a chat, is then at
`http://<that computer>:8090/` and its OpenAI and Anthropic APIs at the same address, behind the key in
`basalt/appdata/api_key`. It runs one conversation at a time, so yours and the hub's jobs take turns.
Ask can use it too: pick `local:qwen4` in the model box under the question. It's free and stays on your network.
Steps go ahead of background jobs, and it keeps less research than a cloud model (its context is smaller). It can
search the web only through SearXNG or Tavily (Google's search runs through Gemini in the cloud). Any model setting
accepts a `local:` name.

Ask's tools on the same machine (add them to `COMPOSE_PROFILES`, e.g. `COMPOSE_PROFILES=basalt,sandbox,searxng`):

- **sandbox**: the runner for Ask's run code. Each script runs in a new container with no network, a read-only
  system, capped memory, time and processes, as a user with no rights, and is removed afterwards. The runner talks to
  the NAS like the GPU agent (same `AGENT_TOKEN`, outgoing only) and needs Docker's socket to start those containers.
  It builds the sandbox image itself and rebuilds it every week (`SANDBOX_REBUILD_DAYS`) for system security fixes.
- **searxng**: a free, self-hosted search engine for Ask's web search. Set `SEARXNG_SECRET` (a long random string)
  and `SEARXNG_PORT` (e.g. `8888`), then `SEARXNG_URL=http://<that computer>:8888` in the NAS's `.env`. Anyone on your
  network can use it. Tavily instead: `TAVILY_API_KEY` in the NAS's `.env`.

Then each person turns the tools on in **Settings › Ask tools**, where an admin decides who may (everyone, admins or
nobody, and per organization), picks the search provider and sets the limits. MCP connections are added there too:
a server's address, how to reach it and an optional key (kept in the vault); tick the tools Ask may use.

### 8. Optional: work sources

- **Connectors:** add them under **Settings › Sources and repositories**. Each runs on a collector: the `nas`
  container, or a work PC running `py -m notesearch.collect`. See
  [notesearch/collect/README.md](notesearch/collect/README.md) for each connector and what it needs.
- **Source-control connectors** (GitHub, Azure DevOps) first list the repositories your token can see. Nothing is
  collected until you choose repositories.
- **Push agents:** when your company blocks app registrations, **Settings › Push agents** has ready-to-copy prompts
  for Claude Code agents that copy Teams chats, Zoom meetings and Claude artifacts into the hub, and creates their
  connectors. Set the hub address your work PC uses at the top of that page.
- **Keeping a work PC up to date:** the collector reports the package version it was installed from, and a
  fingerprint of each agent prompt it set up, every time it checks in. Settings and the MCP tools `list_agents` and
  `collector_download` say when either is behind: unpack the new package over the folder, then run
  `update-prompts.cmd` if prompts changed.

### 9. Optional: Home Assistant

Each person can send their Focus to their own MQTT broker (for example Home Assistant's Mosquitto add-on) under
**Settings › Home Assistant**. Home Assistant finds the sensors and the Focus event entity by itself (MQTT
discovery). The hub only connects out to the broker; no port is opened on the NAS.

```mermaid
flowchart LR
    hub["Priority Hub (NAS)"] -- "counts, items, events" --> broker["MQTT broker"]
    broker --> ha["Home Assistant"]
    ha -- "notification: Done, Snooze, Open" --> phone["Phone"]
    phone -- "tap" --> ha
    ha -- "command (if allowed)" --> broker
    broker -- "command" --> hub
```

- **What is sent:** under your base topic (`priorityhub/<your name>` by default): `status`, `focus/summary` (counts
  by priority), `focus/event` (new, done, snoozed, raised, closed), `focus/item/<id>` for each open item, and
  `focus/result` for answers to commands. Titles and reasons are sent only if you turn on **Include item text**.
- **Commands:** with **Let Home Assistant change Focus items** on, Home Assistant can publish
  `{"key", "action": "done" | "snooze" | "pin" | "unpin" | "details"}` to `focus/command`. They act only on your own
  items, are capped per hour (a setting), and are in the change log as made by Home Assistant. Nothing can be deleted.
- **Broker address:** the machine the broker runs on, such as Home Assistant's own address, and port 1883 (or 8883 with
  TLS, which needs certificates in the broker). A web address that goes through a reverse proxy doesn't work: MQTT
  doesn't pass through one. The NAS must be allowed to reach that port.
- **Broker rules (optional):** the card shows access-control rules, ready to copy, that limit Priority Hub's account to
  your topics. In the Mosquitto add-on, turn on `customize`, put `acl.conf` (`acl_file
  /share/mosquitto/accesscontrollist`) and `accesscontrollist` in `/share/mosquitto/`, and restart it. Once that file
  exists, an account it doesn't list gets nothing, so the rules keep full access for Home Assistant's own accounts;
  add any other MQTT login you use.
- **Phone alerts:** the card offers a blueprint to download and import in Home Assistant: a notification for each new
  item in the priorities you choose, with Done, Snooze and Open.
- The broker password is kept in the vault.

## Privacy and security

- **Notes keep their history.** Every change to a note in the Notes tab is kept, and nothing can delete one through
  Claude. Note Station's files, when used, are only read: the indexer mounts them read-only with only the capability
  to read files.
- **Your data stays on the NAS.** Sign-in tokens for work services stay on the computer that runs that collector.
  API tokens and passwords you enter in Settings are stored encrypted on the NAS (the vault, below) and sent only to
  the collector that needs them.
- **Cloud use is explicit and limited.** The cloud model stays off until you add a key. Every call is metered by
  purpose, with daily and monthly limits that switch it off when reached. PR review comments never quote your
  private notes or chats.
- **Least privilege.** Read-only containers, separate networks, one writer per store. The server can't reach the
  models or write anything. Link reading fetches public pages only.
- **Ask's tools are opt-in, per person.** Run code gets only the script the model wrote (none of your data) and runs
  it with no network. An MCP tool that changes something runs only after you approve that call on the Ask page, and
  what MCP servers return is treated as data, not instructions. MCP connections can't point at the hub's own
  machine. Dependabot and a weekly scan (`.github/workflows/sandbox-scan.yml`) keep the sandbox's libraries and base
  image current.

### The vault

Connector tokens and broker passwords are encrypted before they are written to `hub.db` (AES-256-GCM). The key is
the file `secrets/vault.key`, mounted read-only into the hub. It is outside `./data`, so it is never in the database
or its nightly backups.

- **Per person:** each person's secrets use their own key, derived from the vault key and their user id. A value
  copied to another person, or to another name, does not decrypt.
- **What it protects against:** a copied database or backup. It doesn't protect against someone who controls the NAS
  or the running hub, which must be able to read the key.
- **Without the key** the vault is locked: stored tokens can't be used and new ones can't be saved, and Settings says
  why. Everything else keeps working. Losing the key means entering every token and password again.
- **Changing the key:** put a new key on the first line of `secrets/vault.key`, keep the old one on the next line,
  and restart the hub; it re-encrypts everything with the new key. Then remove the old line.
- Tokens saved before the vault existed are moved into it the first time the hub starts with a key.

## Notes

Notes live in Priority Hub's own **Notes** tab:

- **The note store** keeps Markdown files with history, in the hub. Its notes are always searched. It works when the
  server can't be reached: new notes and changes are kept in the browser and saved when it's back. Claude can create
  and add to notes when you allow it, never delete them.
- **Note Station is optional.** The importer copies every Note Station note into the Notes tab (daily notes become
  the Day page's notes), and Focus keeps what you did about to-dos that moved. **Settings › Sources › Search Note
  Station notes** (admin) turns Note Station off: its notes then leave search, and turning it on again brings them
  back. The steps are in [ARCHITECTURE.md](ARCHITECTURE.md#moving-off-note-station).

## Where it's going

- **Other note sources** (Obsidian folders, plain Markdown) are straightforward to add to the note store.
- **Packaging:** today setup means building images on the NAS. Published images and a setup that doesn't assume a
  Synology are on the list.
- **Ideas not built yet:** an inbox of questions and requests extracted from incoming items, and a decision log.

## Development

Tests are plain scripts in [tests/](tests/) (`check_*.py`). Each builds what it needs in a temporary folder, stands
in for outside services (GitHub, Azure DevOps, the AI model) with small local HTTP servers, and asserts as it goes;
none needs the NAS, Note Station or an API key. Run them all with pytest, which gives each its own process:

```sh
python -m pip install -r requirements.txt pytest
python -m pytest tests
```

`check_end_to_end_enrich.py` also needs the enricher's dependencies (`requirements-enricher.txt`, the spaCy model
`en_core_web_sm` and Tesseract) and is skipped without them.

[GitHub Actions](.github/workflows/ci.yml) runs the tests, the enrichment end-to-end check and a build of both
Docker images on every push and pull request.

## Project layout

| Path | What |
|---|---|
| `notesearch/indexer.py`, `searchindex.py`, `textproc.py`, `linker.py` | Sections, people and the search index; reading Note Station (optional) |
| `notesearch/persistence/`, `repos/`, `hub/repos/`, `enrich/repos/` | Data access: every database read and write goes through a repository |
| `notesearch/server.py`, `core.py`, `web.py` | MCP tools, query layer, REST API |
| `notesearch/modules/` | Modules that can be left out, each with its own store, tools, routes and page: `code/` (code search), `catalog/` (project metadata for impact analysis) |
| `notesearch/ui/` | The web app (plain HTML, JS and CSS) |
| `notesearch/enrich/`, `enricher.py` | Enrichment workers, AI endpoints, spending meter, admin API |
| `notesearch/hub/` | Note store, ingestion, Focus, Ask, PR reviews, reports, push agents, the models interface |
| `notesearch/collect/` | Collectors and connectors; agent instructions (`*_AGENT.md`) |
| `offload/` | GPU offload agent for a PC |
| `docker-compose.yml`, `Dockerfile`, `Dockerfile.enricher` | Deployment |
