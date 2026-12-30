# Collectors: bringing work sources into NoteSearch

A collector pulls items from work systems and pushes them to the hub on the NAS. The hub publishes them to the
indexer, so they become searchable (search, MCP tools, the web UI) and get the usual enrichment (summaries, meaning
search, people). Two collectors are typical:

- **nas**: runs in the `notesearch-collector` container on the NAS. Good for cloud APIs (Confluence, Azure DevOps,
  Zoom, Microsoft Graph, GitHub) when your company allows sign-ins from the NAS.
- **work-pc**: runs on your work computer. Needed for Outlook desktop and local transcript folders. Also use it for
  Microsoft Graph if your company only allows sign-ins from managed devices.

Connectors are configured in the web UI under **Admin > Sources and connectors**. Each has a **runs on** field naming
the collector that runs it. Secrets (API tokens) are entered there too. Collectors fetch their settings from the
hub, so a work PC only needs the hub address and the collector token.

## Set up the collector on a work PC

Needs Python 3.10 or later; nothing else to install. Outlook desktop also needs `pywin32`.

1. Get a copy of this project on the PC (`git clone`, or download the repository as a zip).
2. In **Admin > Sources and connectors**, click **Set up a collector on another computer**. Save the token it shows
   in `%USERPROFILE%\.notesearch\token`.
3. From the project folder, run:

   ```
   py -m notesearch.collect --hub http://nas.local:8767 --name work-pc --token-file %USERPROFILE%\.notesearch\token
   ```

   It checks for due connectors every minute, and keeps its progress and sign-in tokens in
   `%USERPROFILE%\.notesearch\state` (only on that PC).
4. To run it without a window, and the push agents (Teams, Zoom, artifacts) without an open Claude Code session, let
   Task Scheduler do it. From the project folder, in PowerShell:

   ```
   .\notesearch\collect\install-tasks.ps1 -Hub http://nas.local:8767 -TimeZone America/New_York
   ```

   This registers, for you only: the collector at log-on (restarted if it stops), and each agent every 1 to 2 hours
   on the model its instructions say (Sonnet; never the Claude Code default, Opus), skipped while the hub can't be
   reached. Options: `-Agents teams,zoom` for some agents only, `-Every 20` for another interval, `-Model haiku` for
   another model (kept when you run the script again without it), `-NoCollector` or `-NoAgents`, `-AllowedTools` to pass Claude Code
   the tools an agent needs (it can't stop to ask when it runs unattended), and `-Remove` to take everything away.
   Logs are in `%USERPROFILE%\.notesearch\logs`. Run it again after updating the project, to refresh the prompts.

The PC must reach the NAS on port 8767: at home, or over your VPN.

### Letting Claude install or update it

The MCP server offers the same package to Claude: `list_agents` and `get_agent` give each push agent's
instructions and prompt (hub address and time zone filled in), and `collector_download` gives a signed link to the
zip (valid 10 minutes), its sha256, every file's sha256 and the install steps. Ask Claude Code on the work PC to
"install or update the Priority Hub collector": it downloads the zip itself (the files never pass through the
conversation), checks the hash, unpacks it over the folder and runs `install-tasks.cmd` (first time) or
`update-prompts.cmd`. The link is signed with a key derived from the server's `ADMIN_TOKEN`, so the read-only server
checks it without storing anything; an altered or expired link is refused. The ingest token is never part of the package; you put it in
`%USERPROFILE%\.notesearch\token` yourself.

## Connectors

| Type | What it brings in | What you need |
|---|---|---|
| `outlook_com` | Mail (chosen folders) and calendar from classic Outlook desktop | Windows, classic Outlook, `py -m pip install pywin32`. No app registration. |
| `graph` | Outlook mail and calendar, Teams chats, Teams meeting transcripts | An app registration in your company's Microsoft Entra ID (below) |
| `zoom` | Cloud recording transcripts and AI Companion summaries | A Zoom app (below); cloud recording with audio transcripts turned on |
| `transcript_folder` | `.vtt`, `.txt`, `.md`, `.docx` transcripts saved in a folder, and PDF documents (their text, one section per page; scanned PDFs have no text and are skipped) | A folder path on the collector's computer. For PDFs: `*.pdf` in `patterns`, and on a work PC `py -m pip install pypdf` |
| `confluence` | Pages matching a CQL search (default: pages you contributed to or watch) | Your Atlassian email and an [API token](https://id.atlassian.com/manage-profile/security/api-tokens) |
| `azure_devops` | Work items assigned to or created by you; pull requests you created or review, with their activity (comments, votes, pushes, with times) for the time metrics | A personal access token with Work Items (Read) and Code (Read) |
| `github` | Pull requests and issues you authored, are assigned, review, commented on or were mentioned in, with their latest comments and, for pull requests, their activity (comments, reviews, commits, with times) for the time metrics; optionally limited to some organizations (`orgs`) | A personal access token: fine-grained with read access to Issues, Pull requests and Metadata, or classic with `repo`. If your org uses SAML SSO, authorize the token for it. |

### Microsoft Graph app registration

Microsoft only issues tokens to registered apps, and your company decides which apps users may approve. To try it
yourself (many companies allow this):

1. In the Entra admin center (entra.microsoft.com), go to App registrations > New registration. Name it, e.g.
   "NoteSearch collector", with accounts in this organizational directory only.
2. Under Authentication, set **Allow public client flows** to Yes (the collector signs in with a device code).
3. Under API permissions, add Microsoft Graph delegated permissions: `Mail.Read`, `Calendars.Read`, `Chat.Read`
   (and for meeting transcripts `OnlineMeetings.Read`, `OnlineMeetingTranscript.Read.All`, which need an admin's
   consent).
4. Copy the Application (client) ID into the connector's `client_id`. Set `tenant` to your directory (tenant) ID, or
   leave `organizations`.
5. On the connector's first run, the Admin page shows "go to microsoft.com/devicelogin and enter CODE". Sign in on
   any device. If you see "approval required" or "needs admin approval", your company doesn't let users approve the
   app: ask IT, or use `outlook_com` for mail and calendar.

### Zoom app

- **auth = user**: in the Zoom App Marketplace, Develop > Build App > General App (user-managed). Set the redirect URL
  to `http://localhost:8768/zoom/callback` and add the scopes for listing your cloud recordings and reading meeting
  summaries. Put the client ID and secret in the connector. The Admin page shows a sign-in link: open it **on the
  computer that runs the collector**, because Zoom sends you back to localhost there.
- **auth = s2s**: a Server-to-Server OAuth app created by a Zoom admin (account ID, client ID, client secret).

## Repositories and code

The `github` and `azure_devops` connectors also list the repositories your token can see and report them to
**Admin > Repositories**. Nothing about a repository is searched until you mark it **Searchable**. Then its pull
requests and issues are searched, and with **Index code** on, its code is downloaded and indexed. Per repository you
can set:

- **Branch to index:** empty means the host's default branch. Changing it re-indexes from that branch.
- **Aliases:** earlier or informal names. They are searchable and show up in results.
- **Project and version:** ties renamed or rewritten repositories together, e.g. Risk Engine v1 and v2.
- **Status:** active, legacy, deprecated or archived.
- **Same as:** one project that exists in both GitHub and Azure DevOps. Only the primary's code is indexed.
- **Description:** what it is and how it relates to the others. Claude sees it in `list_repos`.

Code sync downloads the branch as one archive (GitHub tarball or Azure DevOps zip) when its latest commit changed,
keeps text source files (skipping dependencies, build output, lock files, binaries, files over `max_file_kb`, and files
that look like secrets such as `.env` or private keys), and uploads them to the hub. Search is exact substring
matching (any 3+ characters, case-insensitive), which suits identifiers. Tokens need read access to code: GitHub
"Contents: read" (fine-grained) or `repo`, Azure DevOps "Code (Read)".

## The catalog (upload after a crawl)

The catalog crawler (a separate tool, run on a computer with the repositories checked out) writes enriched project
documents, a manifest and per-project deltas. Upload them after each successful crawl, in the same scheduled task,
so a failed crawl uploads nothing:

```
python scripts\crawl_changed.py --config crawl-config.json && py -m notesearch.collect catalog --hub http://nas.local:8767 --token-file %USERPROFILE%\.notesearch\token --config crawl-config.json --org 1
```

`--config` is the crawler's own runner config: the uploader reads its `enrichedDir` and `deltaDir` (or give
`--enriched` and `--deltas`). `--org` names the organization by id (required, and one you're an admin of; there is no default, so a catalog never lands in an organization nobody chose). Only what
changed is sent: a project whose commit or enriched file changed, and deltas the hub hasn't stored. A folder holding
a PR crawl (`base.json` or `head.json`) is refused.

## What gets stored, and where

- Items are stored in the hub's database on the NAS (`hub-data` volume), and searched unless you switch that
  connector's **Searched** box off. **Remove items** deletes a connector's items.
- Email bodies drop quoted earlier messages (each email is indexed on its own). Teams chats are grouped into one item
  per chat per day. Transcripts are split into parts, and every speaker counts as a person in the meeting.
- Sign-in tokens stay on the computer that runs the collector (`state` folder), not on the NAS. API tokens you enter in
  Admin are stored on the NAS and sent only to the collector that runs that connector.
