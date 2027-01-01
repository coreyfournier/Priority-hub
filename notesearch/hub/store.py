"""hub.db: ingested items, connector settings and status, and hub settings. Only the hub writes it."""
import hashlib
import json

from ..users import OWNER, SYSTEM, scoped_id

# Kinds of ingested items; the indexer uses them as the section kind, so search can filter on them
KINDS = ("email", "chat", "meeting", "transcript", "page", "work_item", "pull_request", "document")
FORMATS = ("text", "html", "markdown", "vtt")
MAX_BODY_CHARS = 400_000

# Connector types, the settings each takes, and which settings are secrets (never returned by the API)
CONNECTOR_TYPES = {
    "graph": {
        "label": "Microsoft 365 (Outlook mail and calendar, Teams chats and meeting transcripts) through Graph",
        "settings": {"tenant": "organizations", "client_id": "", "mail": True, "mail_folders": ["inbox", "sentitems"],
                     "calendar": True, "chats": True, "transcripts": False, "days_back": 30},
        "secrets": [],
    },
    "outlook_com": {
        "label": "Outlook desktop on Windows (classic Outlook), mail and calendar; no app registration needed",
        "settings": {"mail_folders": ["Inbox", "Sent Items"], "calendar": True, "days_back": 30},
        "secrets": [],
    },
    "zoom": {
        "label": "Zoom cloud recording transcripts and AI Companion meeting summaries",
        "settings": {"auth": "user", "client_id": "", "account_id": "", "redirect_port": 8768, "summaries": True,
                     "days_back": 30},
        "secrets": ["client_secret"],
    },
    "transcript_folder": {
        "label": "A folder of transcript files (.vtt, .txt, .md, .docx), e.g. downloaded Zoom or Teams transcripts, and "
                 "PDF documents (text only; scanned PDFs are skipped)",
        "settings": {"path": "", "patterns": ["*.vtt", "*.txt", "*.md", "*.docx", "*.pdf"], "recursive": True,
                     "kind": "transcript"},
        "secrets": [],
    },
    "confluence": {
        "label": "Confluence Cloud pages (CQL search) with your email and API token",
        "settings": {"base_url": "", "email": "", "cql": "contributor = currentUser() OR watcher = currentUser()",
                     "days_back": 365},
        "secrets": ["api_token"],
    },
    "azure_devops": {
        "label": "Azure DevOps work items and pull requests with a personal access token",
        "settings": {"org_url": "", "projects": [], "work_items": True, "pull_requests": True, "days_back": 90,
                     "discover_repos": True, "index_code": True, "max_file_kb": 512, "max_archive_mb": 500,
                     "organization": 0},
        "secrets": ["pat"],
    },
    "github": {
        "label": "GitHub pull requests and issues you're involved in, with their latest comments",
        "settings": {"api_url": "https://api.github.com", "orgs": [], "pull_requests": True, "issues": True,
                     "max_comments": 20, "extra_query": "", "days_back": 90, "discover_repos": True,
                     "index_code": True, "max_file_kb": 512, "max_archive_mb": 500, "organization": 0},
        "secrets": ["token"],
    },
    # Nothing runs on a collector: an agent or script sends items to /ingest/v1/items under this connector's name
    "push": {
        "label": "Pushed by an agent or script (for example Claude with its Zoom connector); nothing to set up here",
        "settings": {},
        "secrets": [],
        "push": True,
    },
}

HUB_DEFAULTS = {
    "index_note_station": True,  # Note Station's notes are read and searched (off: left out, and removed from search)
    "mcp_write_notes": False,  # Claude may create notes and add to them through the MCP tools (never delete)
    "mcp_focus_actions": False,  # Claude may mark Focus items done, snooze, pin or prioritize them, and add notes to them
    "mcp_writes_per_hour": 60,
    # Home Assistant over MQTT (hub/mqtt.py): each person's own broker; the password is in the vault (mqtt/password)
    "mqtt_host": "",           # empty: off
    "mqtt_port": 8883,
    "mqtt_tls": True,
    "mqtt_username": "",
    "mqtt_base_topic": "",     # empty: priorityhub/<your name>
    "mqtt_include_text": False,  # titles and reasons on MQTT (they end up in Home Assistant's history)
    "mqtt_commands": False,    # Home Assistant may mark items done, snooze, pin and unpin them
    "mqtt_commands_per_hour": 30,  # the most changes Claude may make through the MCP tools in an hour (notes, Focus, reviews)
    "index_connectors": {},    # connector name -> bool (default True: ingested items are searched)
    # PR reviews: which AI endpoint and models (the enricher's spend limits apply)
    "review_endpoint": "cloud",
    "review_model": "gemini-3.5-flash",
    "planner_model": "gemini-3.5-flash-lite",
    "coding_endpoint": "",     # a coding model reviews can choose instead (its endpoint; "" = review_endpoint)
    "coding_model": "",        # "" = no coding model offered
    "watch_minutes": 5,
    # what a PR review searches for context, by default (each review can change it)
    "review_sources": {"notes": True, "messages": True, "work": True, "code": True},
    # how the web UI shows times and dates (all devices)
    "display": {"time": "12h", "date": "short", "slash": "on"},  # slash: the / key jumps to search
    "chat_gap_minutes": 30,
    "metrics": {},             # Settings › Time: work hours, week start, which meetings count, the estimates (hub/metrics.py)    # Today: a chat goes quiet this long, and what follows is a new conversation (entry)        # how often posted reviews are checked for replies
    "notify_webhook": "",      # optional: POSTs new review activity (Teams workflow / Slack: {"text"}; ntfy: plain)
    # Focus (priorities)
    "priority_days": 30,           # open to-dos from notes dated within this many days
    "priority_request_days": 7,    # emails and chats that look like requests, from this many days
    "vip_people": [],              # people whose involvement raises priority
    "urgent_words": [],            # extra words that mark something urgent
    "priority_ai": False,          # ask the planner model to rate urgency and importance (cached, metered)
    "priority_summary": True,
    "focus_notify_details": False,  # put titles in those alerts (off: only the band and what kind of item it is)
    "focus_notify": ["P1", "P2"],  # announce new Focus items in these bands (through notify_webhook)      # summarize a chat or email when you open it in Focus (planner model, cached, metered)
    # automated reports in Teams chats: text their first line contains; each is read once (planner model, metered)
    "report_watch": ["Anomaly Report"],
    "report_day_pct": 10,          # a number changing this much vs the prior day's report is called to your attention
    "report_week_pct": 20,         # ... or this much vs the report a week earlier
    "ask_model": "gemini-3.5-flash",   # the Ask agent's model (on review_endpoint; metered)
    "ask_max_steps": 8,                # tool calls per question before it must answer
    "ask_web_search": False,           # let Ask search the public web (the provider below; your own choice)
    # Ask's extra tools (hub/policy.py, hub/sandbox.py, hub/mcp_client.py): each person turns them on for themselves,
    # where tool_policy lets them
    "ask_run_code": False,             # Ask may run short Python scripts in the sandbox (no network; files go to documents)
    "ask_mcp": False,                  # Ask may use the MCP connections you add (Settings › Ask tools)
    "ask_memory": True,                # Ask (and assistants through MCP) keep what you ask them to remember (hub/memory.py); on unless you turn it off
    "tool_policy": {},                 # feature -> {"default": anyone|admins|nobody, "orgs": {org id: anyone|nobody}}
    "web_search_provider": "google",   # google (Gemini, metered), searxng (self-hosted, free) or tavily (free tier)
    "code_timeout_seconds": 60,        # how long one run_code script may run
    "code_memory_mb": 512,             # its memory
    "code_max_output_kb": 5120,        # the files and output it may return, in all
    "code_runs_per_question": 5,       # run_code calls in one question
    "mcp_max_connections": 10,         # MCP connections each person may add
    "mcp_max_tools": 20,               # MCP tools offered to Ask in one question (each costs context)
    "mcp_call_timeout": 60,            # seconds one MCP tool call may take
    "mcp_approval_minutes": 10,        # how long Ask waits for you to approve a tool that changes something
    "memory_max_entries": 100,         # memories each person may keep
    "memory_max_chars": 500,           # the length of one memory
    "memory_prompt_chars": 4000,       # how much of them goes with each question (newest first; the rest by recall)
    "agent_hub_url": "",           # the hub's address as the push agents' computer reaches it (filled into their prompts)
    "teams_channels": [],          # Teams channels the Teams agent copies (alert channels: only alerts count in Focus)
    "my_names": [],                # names meetings use for you (next steps owned by these are yours); empty: OWNER_NAMES
    "signin_create_people": True,  # someone signing in (through the sign-in gate) with an unknown e-mail becomes a new person
}
# settings shared by everyone (stored under user 0): which models and endpoints run, and how the hub is reached.
# Only an admin changes them. Every other setting is each person's own.
# whole-number settings: key -> (minimum, maximum); modules add theirs
INT_RANGES: dict[str, tuple[int, int]] = {
    "code_timeout_seconds": (5, 300), "code_memory_mb": (128, 4096), "code_max_output_kb": (64, 20480),
    "code_runs_per_question": (1, 20), "mcp_max_connections": (0, 50), "mcp_max_tools": (1, 60),
    "mcp_call_timeout": (5, 300), "mcp_approval_minutes": (1, 60),
    "memory_max_entries": (1, 1000), "memory_max_chars": (50, 2000), "memory_prompt_chars": (0, 20000),
}
SYSTEM_SETTINGS = {"review_endpoint", "review_model", "planner_model", "ask_model", "ask_max_steps", "watch_minutes",
                   "agent_hub_url", "coding_endpoint", "coding_model", "index_note_station",
                   "signin_create_people", "tool_policy", "web_search_provider", *INT_RANGES}



def item_id(connector: str, external_id: str, user: int = OWNER) -> str:
    return scoped_id(user, f"{connector}:{hashlib.sha1(external_id.encode()).hexdigest()[:20]}")


def _to_epoch(value, name: str) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        from datetime import datetime, timezone
        v = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(v)
        except ValueError:
            raise ValueError(f"{name} must be an ISO date-time or seconds since 1970, not {value!r}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise ValueError(f"{name} is required")


def clean_item(raw: dict) -> dict:
    """Validate one ingested item. Raises ValueError with a readable message."""
    if not isinstance(raw, dict):
        raise ValueError("each item must be an object")
    ext = raw.get("id")
    if not isinstance(ext, str) or not ext.strip():
        raise ValueError("item id (the source's own id) is required")
    kind = raw.get("kind", "document")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    fmt = raw.get("format", "text")
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    people = raw.get("people") or []
    if not isinstance(people, list) or not all(isinstance(p, str) for p in people):
        raise ValueError("people must be a list of names")
    occurred = _to_epoch(raw.get("occurred"), "occurred")
    modified = _to_epoch(raw.get("modified") or raw.get("occurred"), "modified")
    metadata = raw.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    out = {
        "external_id": ext.strip()[:500], "kind": kind, "format": fmt,
        "title": str(raw.get("title") or "")[:500], "body": str(raw.get("body") or "")[:MAX_BODY_CHARS],
        "url": str(raw.get("url") or "")[:2000], "container": str(raw.get("container") or "")[:200],
        "people": sorted({p.strip()[:120] for p in people if p.strip()})[:200],
        "occurred": occurred, "modified": modified, "metadata": metadata,
    }
    out["hash"] = hashlib.sha256(json.dumps({k: out[k] for k in sorted(out)}, sort_keys=True, default=str)
                                 .encode()).hexdigest()[:20]
    return out


# hub.db's repository (hub/repos/hub.py). Imported last: it uses the names above.
from .repos.hub import HubRepository, SqliteHub  # noqa: E402,F401

HubDB = SqliteHub  # the implementation in use
