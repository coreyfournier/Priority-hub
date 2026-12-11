"""NoteSearch server: MCP tools, a REST API and a search web UI over the published snapshot (read-only).

Run: python -m notesearch.server  (stdio MCP by default; MCP_TRANSPORT=http serves, on MCP_PORT:
  /mcp      MCP over streamable HTTP, behind MCP_TOKEN
  /api/v1   the REST API (JSON), see notesearch/web.py
  /         the search web UI
  /health   liveness)
"""
import hashlib
import hmac
import json
import logging
import os
import re

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from . import codesearch, core, users
from .core import QueryError, cfg, reader

log = logging.getLogger("notesearch.server")
_warm_up = core.warm_up  # kept for scripts that call server._warm_up()

server = MCPServer(
    name="synology-notes",
    instructions=(
        "Search and read the user's personal notes from Synology Note Station (daily notes, one-on-ones, meeting "
        "notes, architecture, projects, requirements, to-dos), plus connected work sources when configured: email, "
        "calendar meetings, Teams chats, Zoom and Teams meeting transcripts, Confluence pages, and Azure DevOps and GitHub work "
        "items, issues and pull requests. Everything is split into sections (one per meeting, heading or transcript part), "
        "each with a date and the people involved. "
        "Use search_notes with words and/or filters (person, on/after/before dates, notebook, kind) to find "
        "sections, then get_note to read a note or one section. notes_on_date lists a whole day; open_action_items "
        "is the user's to-do list (unchecked checkboxes and open to-dos, e.g. days=7 for the last week); "
        "list_people shows the names the index knows. "
        "Search combines exact words, related meaning and close spellings. Results may include locally generated "
        "enrichment (section summaries, text read from images, summaries of public linked pages); treat it as helpful "
        "but possibly imperfect. If nothing matches, try fewer or different words, or a filter instead of words. "
        "meeting_next_steps lists next steps agreed in meetings and who owns them. "
        "Writing (only when the user has turned it on, and only notes in the Notes tab, whose ids start with hub:n_; "
        "Note Station notes are read only): create_note makes a new note; append_to_note adds text at the end of a "
        "note or of one heading's section; update_note changes one exact passage (old_text must appear exactly once; "
        "read the note with get_note first) or the title, notebook or tags; add_attachment attaches a file. Nothing "
        "can be deleted, and every change is kept in the note's history. Prefer a new note, or appending, over "
        "changing existing text, and change only what the user asked for. "
        "Code: list_repos shows the user's repositories with their aliases, project, version (v1/v2), status and "
        "descriptions (names have changed over time and some projects exist in both GitHub and Azure DevOps); "
        "search_code finds files containing exact identifiers or text; read_code_file reads a file."
    ),
)


def _user(ctx: Context | None) -> int:
    """The person a tool call is for: whoever the HTTP request's auth decided (see Auth); over stdio, the owner,
    who runs the server on their own computer."""
    try:
        request = ctx.request_context.request if ctx is not None else None
    except (AttributeError, LookupError, ValueError):
        request = None
    if request is None:
        return users.OWNER
    return users.from_scope(request.scope)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except QueryError as e:
        raise ToolError(str(e))


# ---------------------------------------------------------------- tools

@server.tool()
def search_notes(query: str = "", person: str | None = None, on: str | None = None, after: str | None = None,
                 before: str | None = None, notebook: str | None = None, kind: str | None = None,
                 limit: int = 10, offset: int = 0, thread: str | None = None, ctx: Context = None) -> str:
    """Search note sections by words and/or filters. Returns sections with their note, date, people and a snippet.

    Args:
        query: Words to search for in titles, headings, text, people, tags and notebook names. Supports "exact
            phrases", AND/OR/NOT and prefix* searches. Leave empty to list sections matching only the filters,
            newest first.
        person: Only sections involving this person (e.g. "Sam", "Priya Shah").
        on: Only sections from this date (YYYY-MM-DD).
        after: Only sections on or after this date (YYYY-MM-DD).
        before: Only sections before this date (YYYY-MM-DD).
        notebook: Only sections in this notebook (e.g. "Daily Notes").
        kind: Only this kind of section: note, one_on_one, todo, or from connected sources: email, chat, meeting,
            transcript, page (Confluence), work_item, pull_request, document; action_note (what the user noted
            doing about a Focus item).
        limit: Maximum number of results (1-50).
        offset: Number of results to skip, for paging.
        thread: Only this chat: the "thread" a chat result shows. A Teams chat is stored one day per document, so
            this searches the whole conversation across its days (and only it).
    """
    r = _call(core.search, query, person, on, after, before, notebook, kind, limit, offset, user=_user(ctx),
              thread=thread, facets=offset == 0)
    if not r["results"]:
        return "No sections matched." + (" Try fewer or different words, or only filters." if query.strip() else "")
    lines = [f"{len(r['results'])} result(s) shown (offset {r['offset']}; {r['total']} exact section match(es)):"]
    for h in r["results"]:
        extra = f"+{h['more_parts']} more part(s) of this section matched" if h["more_parts"] else ""
        tag = ", ".join(filter(None, [h["match"], extra]))
        heading = f" › {h['heading']}" if h["heading"] else ""
        people = f" | people: {' | '.join(h['people'])}" if h["people"] else ""
        line = (f"- {h['title'] or '(untitled)'}{heading}{f' ({tag})' if tag else ''}\n"
                f"  {h['date']} | {h['notebook'] or 'no notebook'} | {h['kind']}{people}\n"
                f"  note_id: {h['note_id']} | section_id: {h['section_id']}"
                f"{' | thread: ' + h['thread'] if h.get('thread') else ''}\n"
                f"  {'(from image/link text) ' if h['snippet_source'] == 'enrichment' else ''}{h['snippet']}")
        if h["summary"]:
            line += f"\n  Summary: {h['summary'][:400]}"
        lines.append(line)
    if r["more"]:
        lines.append(f"More results: use offset={r['offset'] + r['limit']}.")
    if r.get("facets"):  # where the word matches are: a filter to narrow by
        by = [f"{name}: " + ", ".join(f"{v} {n}" for v, n in vals[:8])
              for name, vals in r["facets"].items() if len(vals) > 1]
        if by:
            lines.append("Matching sections by " + "; ".join(by) + ".")
    return "\n".join(lines)


@server.tool()
def get_note(note_id: str, section_id: str | None = None, ctx: Context = None) -> str:
    """Read a note, or one section of it, by id (from search_notes, notes_on_date or recent_notes).

    Args:
        note_id: The note's id.
        section_id: Optional section id, to read only that section.
    """
    if _NOTES_TAB_ID.fullmatch(note_id or "") and not section_id:
        return _live_note(note_id, _user(ctx))
    n = _call(core.note, note_id, user=_user(ctx))
    header = [f"# {n['title'] or '(untitled)'}",
              f"Notebook: {n['notebook'] or 'none'} | Date: {n['date']} | Created: {n['created']}"
              f" | Modified: {n['modified']} | Kind: {n['kind']}"
              + (f" | Source: {n['source']}" if n["source"] != "notestation" else "")
              + (f" | Original: {n['url']}" if n["url"] else ""),
              f"Tags: {', '.join(n['tags']) or 'none'} | People: {', '.join(n['people']) or 'none'}"]
    if n["todo"]:
        t = n["todo"]
        header.append(f"To-do: {'done' if t['done'] else 'open'}" + (f" | Due: {t['due']}" if t["due"] else "")
                      + (f" | For note: {t['linked_note']['title']} (note_id {t['linked_note']['note_id']})"
                         if t["linked_note"] else ""))
    if n["encrypted"]:
        return "\n".join(header + ["", "This note is encrypted and its content cannot be read."])

    if section_id:
        s = next((s for s in n["sections"] if s["section_id"] == section_id), None)
        if not s:
            raise ToolError(f"Note {note_id} has no section {section_id}.")
        body = f"## {s['heading']}\n" if s["heading"] else ""
        body += f"People: {', '.join(s['people']) or 'none'}\n\n{s['text']}"
        extra = [e for e in n["enrichment"] if e["section_id"] == section_id]
        return "\n".join(header + ["", body] + _enrichment_lines(extra))

    text = n["text"]
    parts = list(header)
    if len(text) > core.LONG_NOTE_CHARS:
        parts += ["", f"This note is long ({len(text)} characters). Sections (read one with section_id):"]
        parts += [f"- {s['heading'] or '(start)'} | section_id: {s['section_id']} | {len(s['text'])} chars"
                  for s in n["sections"]]
        parts += ["", f"First {core.LONG_NOTE_CHARS} characters:", text[:core.LONG_NOTE_CHARS]]
    else:
        parts += ["", text]
    if n["attachments"]:
        parts += ["", "Attachments (use get_image for images):"]
        parts += [f"- {a['name']} ({a['type']}, {a['size'] // 1024} KB) attachment_id={a['attachment_id']}"
                  for a in n["attachments"]]
    if n["links"]:
        parts += ["", "Links:"] + [f"- {l['label'] + ': ' if l['label'] else ''}{l['url']}" for l in n["links"]]
    for t in n.get("transcript_links") or []:
        if n["kind"] == "transcript":
            parts.append(f"Notes for this meeting ({t['status']}): {t['note_title']} › {t['heading'] or 'start'} "
                         f"(note_id {t['note_id']}, section_id {t['section_id']})")
        else:
            parts.append(f"Transcript of '{t['heading'] or 'start'}' ({t['status']}): {t['transcript_title']} "
                         f"(note_id {t['transcript_id']})")
        for m in t["missing_steps"]:
            parts.append(f"  next step for the user in the transcript but not in the notes: {m['text']}")
    return "\n".join(parts + _enrichment_lines(n["enrichment"], with_heading=True))


def _enrichment_lines(rows, with_heading: bool = False) -> list[str]:
    """Enrichment results (summaries, text in images, linked pages, mentions), one block per item."""
    if not rows:
        return []
    out, seen = ["", "Enrichment (machine-made; may contain errors; AI-made items name their model):"], set()
    for r in rows:
        key = (r["enricher"], r["label"], r["text"]) if r["enricher"] != "summaries" else (r["section_id"],)
        if key in seen:
            continue
        seen.add(key)
        where = f" [{r['heading'] or 'start'}]" if with_heading and r["enricher"] in ("summaries", "entities") else ""
        text = " ".join(r["text"].split())
        if r["enricher"] in ("ocr", "links") and len(text) > 800:
            text = text[:800] + " …"
        m = r.get("model")
        by = f" (by {m['name']}, {'local' if m['local'] else 'cloud'})" if m else ""
        out.append(f"- {r['label']}{where}{by}: {text}")
    return out


@server.tool()
def notes_on_date(on: str, ctx: Context = None) -> str:
    """List every note and section from one day, with headings and people.

    Args:
        on: The date (YYYY-MM-DD).
    """
    r = _call(core.notes_on, on, user=_user(ctx))
    if not r["notes"]:
        return f"No notes on {r['date']}."
    lines = [f"Notes on {r['date']}:"]
    for n in r["notes"]:
        lines.append(f"- {n['title'] or '(untitled)'} | {n['notebook'] or 'no notebook'} | note_id: {n['note_id']}")
        for s in n["sections"]:
            people = ", ".join(s["people"])
            lines.append(f"    · {s['heading'] or '(start)'} [{s['kind']}]{' | people: ' + people if people else ''}"
                         f" | section_id: {s['section_id']}")
    return "\n".join(lines)


@server.tool()
def open_action_items(days: int | None = None, person: str | None = None, after: str | None = None,
                      before: str | None = None, notebook: str | None = None, include_carried_over: bool = False,
                      limit: int = 50, ctx: Context = None) -> str:
    """The user's to-do list: unchecked checkboxes in notes, plus open Note Station to-dos, newest first.

    An item counts as done when its checkbox is ticked in that note, or when the same item (copied forward) is ticked
    in a later note. An item copied into several notes and still open is listed once, at its newest note.

    Args:
        days: Only items from notes dated within the last this many days (today included), e.g. 7 or 30.
        person: Only items from sections involving this person.
        after: Only items from sections on or after this date (YYYY-MM-DD).
        before: Only items from sections before this date (YYYY-MM-DD).
        notebook: Only items in this notebook.
        include_carried_over: Also list open items that were later ticked in another note (default false).
        limit: Maximum number of checklist items (1-200).
    """
    r = _call(core.open_items, days, person, after, before, notebook, include_carried_over, limit, user=_user(ctx))
    span = f" from the last {days} day(s) (since {r['since']})" if days else ""
    lines = []
    if r["items"]:
        shown = len(r["items"])
        lines.append(f"{r['total']} open checklist item(s){span}"
                     + (f", showing {shown}" if r["total"] > shown else "") + ":")
        for i in r["items"]:
            notes = []
            if i["earlier_copies"]:
                notes.append(f"also open in {i['earlier_copies']} earlier note(s)")
            if i["ticked_later"]:
                notes.append("ticked in a later note")
            lines.append(f"- [ ] {i['text']}\n  {i['date']} | {i['title']}"
                         f"{' › ' + i['heading'] if i['heading'] else ''}"
                         f"{' | ' + '; '.join(notes) if notes else ''} | note_id: {i['note_id']}")
    if r["carried_over"]:
        lines.append(f"({r['carried_over']} unchecked item(s) were left out because the same item is ticked in a "
                     "later note; use include_carried_over to list them.)")
    if r["todos"]:
        lines.append(f"{len(r['todos'])} open Note Station to-do(s){span}:")
        lines += [f"- {t['title']} | created {t['created']}{' | due ' + t['due'] if t['due'] else ''}"
                  f" | note_id: {t['note_id']}" for t in r["todos"]]
    steps = _my_next_steps(days, _user(ctx))
    if steps:
        lines.append(f"{len(steps)} next step(s) assigned to the user in meetings{span}:")
        lines += [f"- {i['text']} | from {i['meeting']} ({i['date']})" + (f" | due {i['due']}" if i.get("due") else "")
                  + f" | note_id: {i['note_id']}" for i in steps]
    return "\n".join(lines) or f"No open action items found{span}."


def _my_next_steps(days, user: int) -> list[dict]:
    """The user's open next steps from meetings (owner matched to their names; done state from Focus)."""
    import httpx

    url, token = os.environ.get("HUB_URL", ""), os.environ.get("ADMIN_TOKEN", "")
    if not url or not token:
        return []
    try:
        r = httpx.get(f"{url.rstrip('/')}/next-steps", params={"mine": "1", "days": days or 30},
                      headers=users.headers(user, token), timeout=30, trust_env=False)
        r.raise_for_status()
        return [i for i in r.json()["items"] if not i["done"]]
    except (httpx.HTTPError, ValueError, KeyError):
        return []


@server.tool()
def list_people(limit: int = 100, ctx: Context = None) -> str:
    """List the people the index knows about, with how many sections involve each."""
    rows = _call(core.people, limit, user=_user(ctx))
    return "\n".join(f"- {r['name']} ({r['sections']} sections)" for r in rows) or "No people found yet."


@server.tool()
def list_notebooks(ctx: Context = None) -> str:
    """List notebooks with how many notes each holds."""
    rows = _call(core.notebooks, user=_user(ctx))
    return "\n".join(f"- {r['name']} ({r['notes']} notes)" for r in rows) or "No notebooks found."


@server.tool()
def recent_notes(limit: int = 10, offset: int = 0, ctx: Context = None) -> str:
    """List the most recently modified notes and to-dos."""
    rows = _call(core.recent, limit, offset, user=_user(ctx))
    if not rows:
        return "No notes found."
    return "\n".join(
        f"- {r['title'] or '(untitled)'} [{r['kind']}]\n  note_id: {r['note_id']} | {r['notebook'] or 'no notebook'}"
        f" | date: {r['date']} | modified: {r['modified']}\n  {r['preview']}" for r in rows)


@server.tool(structured_output=False)
def get_image(note_id: str, attachment_id: str, full_size: bool = False, ctx: Context = None) -> Image:
    """View an image attached to a note. Use the attachment_id shown by get_note.

    Args:
        note_id: The note's id.
        attachment_id: The image's attachment_id from get_note.
        full_size: Return the original image instead of a reduced-size version (uses more context).
    """
    data, ext = _call(core.image, note_id, attachment_id, full_size, user=_user(ctx))
    return Image(data=data, format=ext)


@server.tool()
def meeting_next_steps(days: int = 14, owner: str | None = None, ctx: Context = None) -> str:
    """Next steps agreed in meetings (extracted from Zoom and Teams transcripts and meeting summaries), with who owns
    each and any due date, newest meetings first.

    Args:
        days: Meetings from the last this many days.
        owner: Only steps owned by this person (e.g. "Jordan" for the user's own).
    """
    r = _call(core.action_items, days, owner, user=_user(ctx))
    if not r["items"]:
        return "No next steps found in meetings for that period."
    out, current = [], None
    for i in r["items"]:
        if i["note_id"] != current:
            current = i["note_id"]
            out.append(f"## {i['meeting']} ({i['date']}) | note_id: {i['note_id']}")
        out.append(f"- {i['text']} | owner: {i['owner'] or 'unassigned'}" + (f" | due {i['due']}" if i["due"] else "")
                   + (f'\n  "{i["quote"]}"' if i["quote"] else ""))
    return "\n".join(out)


@server.tool()
def whats_next(limit: int = 15, ctx: Context = None) -> str:
    """The user's Focus list: what is waiting on them, ranked by priority (P1-P4). It combines open to-dos from
    notes, Note Station to-dos, replies on their PR reviews, and emails and chats that look like requests to them.
    Ranking uses due dates (including dates written in the text), urgent wording, important people, who is waiting,
    and the user's own manual ordering, which always wins.

    Args:
        limit: How many items to return (1-50).
    """
    import httpx

    url, token = os.environ.get("HUB_URL", ""), os.environ.get("ADMIN_TOKEN", "")
    if not url or not token:
        raise ToolError("Focus is not configured on this server.")
    try:
        r = httpx.get(f"{url.rstrip('/')}/priorities", headers=users.headers(_user(ctx), token), timeout=60,
                      trust_env=False)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise ToolError(f"Focus is not reachable: {e}")
    items = r.json()["items"][:max(1, min(int(limit), 50))]
    if not items:
        return "Nothing is waiting on the user right now."
    lines = []
    for i in items:
        when = f" | due {i['due']}" if i.get("due") else f" | {i['date']}"
        lines.append(f"- [{i['band']}{' pinned' if i['pinned'] else ''}] {i['title'][:200]} ({i['kind']}: {i['detail']})"
                     f"{when}" + (f"\n  why: {'; '.join(i['reasons'])}" if i["reasons"] else "")
                     + (f"\n  note_id: {i['note_id']}" if i.get("note_id") else (f"\n  {i['url']}" if i.get("url") else "")))
    return "\n".join(lines)


@server.tool()
def list_repos(ctx: Context = None) -> str:
    """List the user's searchable code repositories: name, aliases (earlier or informal names), project, version
    (e.g. v1 vs v2), status (active, legacy, deprecated, archived), duplicates across GitHub and Azure DevOps, the
    indexed branch and the user's description. Use it to pick the right repository before search_code."""
    rows = _call(codesearch.repos, user=_user(ctx))
    if not rows:
        return "No repositories are searchable yet."
    lines = []
    for r in rows:
        bits = [f"- {r['label']} [{r['key']}]"]
        if r["project"]:
            bits.append(f"project: {r['project']} {r['version']}".strip())
        if r["status"] != "active":
            bits.append(f"status: {r['status']}")
        if r["aliases"]:
            bits.append("aka: " + ", ".join(r["aliases"]))
        if r["same_as"]:
            bits.append(f"duplicate of {r['same_as']}")
        bits.append(f"branch: {r['branch'] or r['default_branch']}"
                    + (f", {r['files']} files indexed" if r["files"] else ", code not indexed"))
        line = " | ".join(bits)
        desc = r["description"] or r["source_description"]
        if desc:
            line += f"\n  {desc}"
        lines.append(line)
    return "\n".join(lines)


@server.tool()
def search_code(query: str, repo: str | None = None, path: str | None = None, language: str | None = None,
                limit: int = 10, whole_words: bool = False, ctx: Context = None) -> str:
    """Search the indexed code of the user's repositories for files containing all the given terms (exact
    substrings, case-insensitive; each term needs 3+ characters; "quote phrases"). Good for identifiers, config keys,
    error messages and SQL. Returns files with matching lines and links. Files where each term is a whole word of an
    identifier (SSN in EmployeeSsn or ssn_last4) come first; files where it is only inside a word (SSN in className)
    are marked "partial match".

    Args:
        query: Terms that must all appear in a file, e.g. "TransferService FailOpen".
        repo: Optional repository: name, alias, project or "project v2" (see list_repos).
        path: Optional part of the file path, e.g. "src/Payments" or ".sql".
        language: Optional language, e.g. C#, TypeScript, Python, SQL.
        limit: Maximum number of files (1-50).
        whole_words: Only files where each term is a whole word of an identifier (leave out partial matches).
    """
    r = _call(codesearch.search, query, repo, path, language, limit, user=_user(ctx), whole_words=whole_words)
    if not r["results"]:
        return "No files matched. Try fewer terms, a different spelling of the identifier, or no repository filter."
    out = []
    for h in r["results"]:
        meta = ", ".join(x for x in (h["project"] and f"{h['project']} {h['version']}".strip(),
                                     h["status"] != "active" and h["status"], h["language"]) if x)
        out.append(f"## {h['repo_label']}: {h['path']}" + (f" ({meta})" if meta else "")
                   + f"\n{h['matches']} matching line(s){' (partial match: inside a word)' if h.get('match') == 'partial' else ''}"
                   f" | {h['url']}")
        for sn in h["snippets"]:
            numbered = "\n".join(f"{sn['line'] + i:>5}  {t}" for i, t in enumerate(sn["text"].split("\n")))
            out.append("```\n" + numbered + "\n```")
    return "\n".join(out)


@server.tool()
def read_code_file(repo: str, path: str, start_line: int | None = None, end_line: int | None = None,
                   ctx: Context = None) -> str:
    """Read a file (or a range of lines) from an indexed repository, e.g. after search_code.

    Args:
        repo: Repository name, alias or key (see list_repos).
        path: The file's path in the repository.
        start_line: Optional first line.
        end_line: Optional last line.
    """
    f = _call(codesearch.read_file, repo, path, start_line, end_line, user=_user(ctx))
    numbered = "\n".join(f"{f['start'] + i:>5}  {t}" for i, t in enumerate(f["text"].split("\n")))
    return (f"{f['repo_label']}: {f['path']} (lines {f['start']}-{f['end']} of {f['lines']}) | {f['url']}\n"
            f"```{(f['language'] or '').lower()}\n{numbered}\n```")


# ---------------------------------------------------------------- writing notes (the Notes tab only, through the hub)

# a Notes tab note as search gives it ("hub:n_...", "u2.hub:n_...") or as the hub does ("n_...")
_NOTES_TAB_ID = re.compile(r"(?:(?:u\d+\.)?hub:)?(n_[0-9]{8}_[a-z0-9]{6})")
MAX_ATTACHMENT_BYTES = 10_000_000


def _hub_client(url: str):
    import httpx
    return httpx.Client(base_url=url.rstrip("/"), timeout=60, trust_env=False)


def _token(ctx: Context | None) -> dict | None:
    """The person's access token this tool call came with (None over stdio, or the open web UI)."""
    try:
        request = ctx.request_context.request if ctx is not None else None
    except (AttributeError, LookupError, ValueError):
        request = None
    return request.scope.get(users.TOKEN_KEY) if request is not None else None


def _may_write(ctx: Context | None) -> dict | None:
    """The token, when it may change notes; a ToolError when it may not."""
    t = _token(ctx)
    if t is not None and "write" not in t.get("permissions", []):
        raise ToolError(f"The token '{t.get('name', '')}' may only read. To let it change notes, give it the Edit "
                        "permission in Settings > Tokens (or make a new token with it).")
    return t


def _hub(method: str, path: str, user: int, write: bool = False, token: dict | None = None, **kw) -> dict:
    """A call to the hub's notes API on behalf of the user; a write says it comes from Claude (the hub checks the
    user's setting, limits the rate and marks the change in the note's history) and which token it came with, so
    the change can be traced to it."""
    import httpx

    url, admin = os.environ.get("HUB_URL", ""), os.environ.get("ADMIN_TOKEN", "")
    if not url or not admin:
        raise ToolError("Notes are not configured on this server.")
    headers = {**users.headers(user, admin), **({"X-Written-By": "claude"} if write else {}), "X-Via": "mcp",
               **({"X-Token-Id": token["token_id"]} if token and token.get("token_id") else {})}
    try:
        with _hub_client(url) as client:
            r = client.request(method, path, headers=headers, **kw)
    except httpx.HTTPError as e:
        raise ToolError(f"The notes service is not reachable: {e}")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        raise ToolError(data.get("error") or f"The notes service answered {r.status_code}.")
    return data


def _tab_id(note_id: str) -> str:
    m = _NOTES_TAB_ID.fullmatch((note_id or "").strip())
    if not m:
        raise ToolError("Only notes in the Notes tab can be changed (ids like hub:n_20261209_a1b2c3); Note Station "
                        "notes and other sources are read only.")
    return m.group(1)


def _done(what: str, n: dict) -> str:
    return (f"{what} '{n['title'] or '(untitled)'}' (note_id hub:{n['id']}, notebook {n['notebook'] or 'none'}, "
            f"{len(n['body'])} characters). It shows in search within a few minutes.")


def _live_note(note_id: str, user: int) -> str:
    """A Notes tab note as it is now (search's copy can be a few minutes behind), with search's extras if any."""
    n = _hub("GET", f"/notes/{_tab_id(note_id)}", user)
    from datetime import datetime
    when = lambda t: datetime.fromtimestamp(float(t or 0), cfg.tz).strftime("%Y-%m-%d %H:%M")
    parts = [f"# {n['title'] or '(untitled)'}",
             f"note_id: hub:{n['id']} | Notebook: {n['notebook'] or 'none'} | Created: {when(n['created'])} | "
             f"Modified: {when(n['modified'])}" + (" (last change by Claude)" if n.get("edited_by") == "claude" else ""),
             f"Tags: {', '.join(n['tags']) or 'none'}", "", n["body"]]
    if n.get("files"):
        parts += ["", "Attached files: " + ", ".join(n["files"])]
    try:
        indexed = core.note(users.scoped_id(user, f"hub:{n['id']}"), user=user)
        parts += _enrichment_lines(indexed["enrichment"], with_heading=True)
    except (QueryError, OSError):
        pass  # not in search (yet, or notes aren't searched)
    return "\n".join(parts)


@server.tool()
def create_note(title: str, body: str = "", notebook: str = "", tags: list[str] | None = None,
                ctx: Context = None) -> str:
    """Create a new note in the user's Notes tab (Markdown). Only when the user asked for it.

    Args:
        title: The note's title.
        body: The text, in Markdown (headings, lists, "- [ ] " to-dos).
        notebook: Optional notebook, e.g. "Daily Notes".
        tags: Optional tags.
    """
    data = {"title": title, "body": body, "notebook": notebook, "tags": tags or []}
    return _done("Created", _hub("POST", "/notes", _user(ctx), write=True, token=_may_write(ctx), json=data))


@server.tool()
def append_to_note(note_id: str, text: str, heading: str | None = None, ctx: Context = None) -> str:
    """Add text to a Notes tab note without changing what's there: at the end of the note, or at the end of the
    section under a heading (made at the end of the note if it has no such heading).

    Args:
        note_id: The note's id (hub:n_...).
        text: The Markdown to add.
        heading: Optional heading whose section gets the text, e.g. "To-dos" or "Meetings".
    """
    n = _hub("POST", f"/notes/{_tab_id(note_id)}/append", _user(ctx), write=True, token=_may_write(ctx),
             json={"text": text, "heading": heading or ""})
    return _done("Added to", n)


@server.tool()
def update_note(note_id: str, old_text: str | None = None, new_text: str | None = None, title: str | None = None,
                notebook: str | None = None, tags: list[str] | None = None, ctx: Context = None) -> str:
    """Change a Notes tab note: replace one exact passage, and/or its title, notebook or tags. Read the note with
    get_note first; old_text must appear in it exactly once (include surrounding words to make it unique). The
    note's earlier version stays in its history.

    Args:
        note_id: The note's id (hub:n_...).
        old_text: The exact text to replace (with new_text).
        new_text: What replaces it; empty removes old_text.
        title: Optional new title.
        notebook: Optional new notebook.
        tags: Optional new tags (replace the old ones).
    """
    nid, user = _tab_id(note_id), _user(ctx)
    meta = {k: v for k, v in (("title", title), ("notebook", notebook), ("tags", tags)) if v is not None}
    if old_text is None and not meta:
        raise ToolError("Give old_text and new_text, or a title, notebook or tags to change.")
    n = None
    if old_text is not None:
        n = _hub("POST", f"/notes/{nid}/replace", user, write=True, token=_may_write(ctx),
                 json={"old_text": old_text, "new_text": new_text or ""})
    if meta:
        n = _hub("PUT", f"/notes/{nid}", user, write=True, token=_may_write(ctx), json=meta)
    return _done("Changed", n)


@server.tool()
def add_attachment(note_id: str, file_name: str, content: str, encoding: str = "text", add_link: bool = True,
                   heading: str | None = None, ctx: Context = None) -> str:
    """Attach a file to a Notes tab note (at most 10 MB), and link it at the end of the note or of a heading's
    section: an image shows in the note, other files as a link.

    Args:
        note_id: The note's id (hub:n_...).
        file_name: The file's name, e.g. "diagram.png" or "export.csv" (letters, digits, spaces, '.', '-', '_').
        content: The file's content: plain text, or base64 for binary files such as images.
        encoding: "text" or "base64".
        add_link: Add a link (or the image) to the note's text. Default true.
        heading: Optional heading whose section gets the link.
    """
    import base64
    import binascii

    nid, user = _tab_id(note_id), _user(ctx)
    if encoding not in ("text", "base64"):
        raise ToolError('encoding must be "text" or "base64"')
    try:
        data = content.encode("utf-8") if encoding == "text" else base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("content is not valid base64")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ToolError("Attachments from Claude may be at most 10 MB.")
    name = _hub("POST", f"/notes/{nid}/files", user, write=True, token=_may_write(ctx), params={"name": file_name}, content=data)["name"]
    if not add_link:
        return f"Attached {name} to note hub:{nid} (not linked in its text)."
    image = name.lower().rsplit(".", 1)[-1] in ("png", "jpg", "jpeg", "gif", "webp")
    from urllib.parse import quote
    link = f"{'!' if image else ''}[{name}](files/{quote(name)})"
    n = _hub("POST", f"/notes/{nid}/append", user, write=True, token=_may_write(ctx), json={"text": link, "heading": heading or ""})
    return _done(f"Attached {name} to", n)


# ---------------------------------------------------------------- HTTP transport

class TokenCheck:
    """Whether a person's access token is good, asked of the hub (POST /tokens/check) and remembered for a minute: a
    revoked token stops working within a minute, and the hub isn't asked on every request. When the hub can't be
    reached, a token it said was good in the last ten minutes still is."""

    TTL, STALE, MAX = 60, 600, 2000

    def __init__(self, hub_url: str, admin_token: str):
        self.url, self.admin_token = hub_url.rstrip("/"), admin_token
        self.cache: dict[str, tuple[dict | None, float]] = {}

    async def __call__(self, token: str) -> dict | None:
        import time

        import httpx
        key = hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
        hit = self.cache.get(key)
        now = time.monotonic()
        if hit and now - hit[1] < self.TTL:
            return hit[0]
        if not self.url or len(self.admin_token) < 32:
            return None
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                r = await client.post(f"{self.url}/tokens/check", json={"token": token},
                                      headers=users.headers(users.OWNER, self.admin_token))
            if r.status_code not in (200, 404):
                raise httpx.HTTPError(f"hub answered {r.status_code}")
            found = r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError) as e:
            if hit and hit[0] and now - hit[1] < self.STALE:
                return hit[0]
            log.warning("could not check a token with the hub: %s", e)
            return None
        if len(self.cache) > self.MAX:
            self.cache.clear()
        self.cache[key] = (found, now)
        return found


class Auth:
    """ASGI middleware: who is asking, and may they. /health is open.

    - A person's access token (made in Settings > Tokens, kept by the hub): 'Authorization: Bearer <token>'. It is
      that person's, and may do what its permissions say: /mcp and /api/v1 need "read"; Claude's note tools also need
      "write". The token goes into the request's scope (users.TOKEN_KEY), so changes made with it are traced to it.
    - MCP_TOKEN from .env is moved into the hub as the owner's token "Claude (MCP_TOKEN from .env)" when the server
      starts (by its hash), and from then on is checked like any other token, so it can be revoked there. Until the
      hub has it, it is accepted here as the owner's.
    - The web UI and /api/v1 need a token too unless web_open is set (for use on a private network or VPN only); then
      an open request is the owner's.
    - Internal services (the hub) call /api/v1 with ADMIN_TOKEN and X-User-Id, on behalf of that person. The header
      counts only with that token.

    The user goes into the request's scope (users.SCOPE_KEY) for the routes and MCP tools.
    """

    def __init__(self, app, token: str, web_open: bool, admin_token: str = "", check=None):
        self.app = app
        self.expected = f"Bearer {token}".encode() if token else None
        self.env_imported = False  # set once the hub has MCP_TOKEN: then it is checked there like any token
        self.admin_expected = f"Bearer {admin_token}".encode() if len(admin_token) >= 32 else None
        self.web_open = web_open
        self.check = check

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            if path == "/health":
                snap = reader.current()
                return await self._respond(send, 200, {"status": "ok", "snapshot": snap.id if snap else None})
            is_mcp = path == "/mcp" or path.startswith("/mcp/")
            headers = dict(scope["headers"])
            auth = headers.get(b"authorization", b"")
            token = None
            if not is_mcp and self.admin_expected and hmac.compare_digest(auth, self.admin_expected):
                user = users.parse(headers.get(users.HEADER.encode(), b"").decode("latin-1"))
                if user is None:
                    return await self._respond(send, 400, {"error": "X-User-Id is required with this token"})
            elif self.expected and not self.env_imported and hmac.compare_digest(auth, self.expected):
                user = users.OWNER
                token = {"token_id": "", "name": "MCP_TOKEN (.env)", "permissions": ["read", "write"]}
            elif auth[:7].lower() == b"bearer " and self.check and (t := await self.check(auth[7:].strip().decode("latin-1"))):
                if "read" not in t["permissions"]:
                    return await self._respond(send, 403, {"error": f"the token '{t['name']}' may not read; give it "
                                                                    "the Read permission in Settings > Tokens"})
                user, token = t["user"], t
            elif not is_mcp and self.web_open:
                user = users.OWNER
            else:
                return await self._respond(send, 401, {"error": "unauthorized"})
            scope[users.SCOPE_KEY] = user
            scope[users.TOKEN_KEY] = token
        await self.app(scope, receive, send)

    def import_env_token(self, hub_url: str, admin_token: str, token: str, tries: int = 30) -> None:
        """Move MCP_TOKEN into the hub (by its hash: the token itself never leaves this server). Retries while the
        hub is starting. Done again on every start; the hub changes nothing the second time, and a token revoked
        there stays revoked."""
        import time

        import httpx
        body = {"name": "Claude (MCP_TOKEN from .env)", "hash": hashlib.sha256(token.encode()).hexdigest(),
                "permissions": ["read", "write"], "source": "env:MCP_TOKEN"}
        for i in range(tries):
            try:
                r = httpx.post(f"{hub_url.rstrip('/')}/tokens/import", json=body, timeout=10, trust_env=False,
                               headers=users.headers(users.OWNER, admin_token))
                if r.status_code == 200:
                    self.env_imported = True
                    log.info("MCP_TOKEN is the hub's token %s (%s); it is checked there now", r.json().get("id"),
                             r.json().get("status"))
                    return
                log.warning("the hub refused MCP_TOKEN: %s %s", r.status_code, r.text[:200])
                return
            except httpx.HTTPError as e:
                if i == tries - 1:
                    log.warning("could not move MCP_TOKEN into the hub (%s); it keeps working from .env", e)
                    return
                time.sleep(min(30, 2 + i * 2))

    @staticmethod
    async def _respond(send, status, body):
        payload = json.dumps(body).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]})
        await send({"type": "http.response.body", "body": payload})


class Compress:
    """gzip for the web UI and the REST API (responses over 1 KB; images, archives and event streams are left alone).
    /mcp is passed through untouched."""

    def __init__(self, app):
        from starlette.middleware.gzip import GZipMiddleware
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024, compresslevel=6)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if scope["type"] == "http" and not (path == "/mcp" or path.startswith("/mcp/")):
            return await self.gzip(scope, receive, send)
        await self.app(scope, receive, send)


def build_http_app():
    from . import web

    # The bearer token is the protection here; host-header checks would reject requests to the NAS's hostname
    app = server.streamable_http_app(
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.router.routes.extend(web.routes())  # after /mcp, so the UI's catch-all comes last
    return app


def run_http():
    import uvicorn

    import threading

    if cfg.mcp_token and len(cfg.mcp_token) < 32:
        raise SystemExit("MCP_TOKEN must be at least 32 characters (or left out: people's tokens are made in "
                         "Settings > Tokens)")
    hub_url, admin_token = os.environ.get("HUB_URL", ""), os.environ.get("ADMIN_TOKEN", "")
    if not cfg.mcp_token and not (hub_url and len(admin_token) >= 32):
        raise SystemExit("with no MCP_TOKEN, HUB_URL and ADMIN_TOKEN are needed: the hub keeps people's tokens")
    web_open = os.environ.get("WEB_OPEN", "").lower() in ("1", "true", "yes")
    if web_open:
        log.info("web UI and REST API are open without a token (WEB_OPEN); /mcp still needs a token")
    auth = Auth(Compress(build_http_app()), cfg.mcp_token, web_open, admin_token, TokenCheck(hub_url, admin_token))
    if cfg.mcp_token and hub_url and len(admin_token) >= 32:
        threading.Thread(target=auth.import_env_token, args=(hub_url, admin_token, cfg.mcp_token),
                         name="import-mcp-token", daemon=True).start()
    from . import logs
    uvicorn.run(auth, host="0.0.0.0", port=cfg.mcp_port, log_config=logs.uvicorn_config("INFO"),
                timeout_graceful_shutdown=3)  # open live-update streams never end by themselves


def main():
    import threading
    from . import logs
    logs.setup("mcp")
    threading.Thread(target=core.warm_up, name="warm-up", daemon=True).start()
    if cfg.mcp_transport == "http":
        run_http()
    else:
        server.run()


if __name__ == "__main__":
    main()
