"""Microsoft 365 through Microsoft Graph: Outlook mail and calendar, Teams chats, Teams meeting transcripts.

Sign-in: delegated (as you), with the device code flow. The Admin page shows "go to microsoft.com/devicelogin and
enter CODE"; the refresh token is then kept in this collector's state file, on the machine that runs it.

Needs an app registration in your organization's Microsoft Entra ID (client_id): Graph only issues tokens to
registered apps. Permissions (delegated): Mail.Read, Calendars.Read, Chat.Read (users can usually consent to these
themselves), and for transcripts OnlineMeetings.Read + OnlineMeetingTranscript.Read.All (admin consent required).
"""
import html
import json
import re
import time
import urllib.parse
from datetime import timedelta

from .base import CollectError, HTTPError, NeedsSignIn, html_text, http, iso, parse_time, trim_quoted, utc_now

GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
FOLDER_LABELS = {"inbox": "Inbox", "sentitems": "Sent Items", "archive": "Archive", "drafts": "Drafts"}
MAIL_FIELDS = ("id,internetMessageId,subject,from,toRecipients,ccRecipients,receivedDateTime,lastModifiedDateTime,"
               "body,webLink,conversationId")
EVENT_FIELDS = ("id,iCalUId,subject,start,end,organizer,attendees,body,onlineMeeting,webLink,isCancelled,"
                "lastModifiedDateTime")


def scopes(s: dict) -> str:
    wanted = ["offline_access", "User.Read"]
    if s.get("mail"):
        wanted.append("Mail.Read")
    if s.get("calendar") or s.get("transcripts"):
        wanted.append("Calendars.Read")
    if s.get("chats"):
        wanted.append("Chat.Read")
    if s.get("transcripts"):
        wanted += ["OnlineMeetings.Read", "OnlineMeetingTranscript.Read.All"]
    return " ".join(wanted)


def token(ctx) -> str:
    s = ctx.settings
    if not s.get("client_id"):
        raise CollectError("set client_id (your app registration's Application ID) on the Admin page")
    auth = ctx.state.setdefault("auth", {})
    scope = scopes(s)
    base = LOGIN.format(tenant=s.get("tenant") or "organizations")
    if auth.get("scope") != scope:  # permissions changed: sign in again
        auth.clear()
        auth["scope"] = scope
    if auth.get("access") and auth.get("expires", 0) > time.time() + 120:
        return auth["access"]
    if auth.get("refresh"):
        try:
            return _store(auth, http("POST", f"{base}/token", form={
                "client_id": s["client_id"], "grant_type": "refresh_token", "refresh_token": auth["refresh"],
                "scope": scope}))
        except HTTPError as e:
            if e.code not in (400, 401):
                raise
            auth.pop("refresh", None)  # expired or revoked: sign in again below
    dev = auth.get("device")
    if dev and dev["expires"] > time.time():
        try:
            tok = http("POST", f"{base}/token", form={
                "client_id": s["client_id"], "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": dev["device_code"]}, retries=0)
        except HTTPError as e:
            error = e.json().get("error", "")
            if error in ("authorization_pending", "slow_down"):
                raise NeedsSignIn(dev["prompt"])
            auth.pop("device", None)
            raise CollectError(f"sign-in did not complete ({error or e.code}): {e.json().get('error_description', '')[:200]}")
        auth.pop("device", None)
        return _store(auth, tok)
    r = http("POST", f"{base}/devicecode", form={"client_id": s["client_id"], "scope": scope})
    prompt = {"message": r.get("message") or f"Go to {r['verification_uri']} and enter {r['user_code']}",
              "url": r["verification_uri"], "code": r["user_code"], "expires": time.time() + int(r["expires_in"])}
    auth["device"] = {"device_code": r["device_code"], "expires": prompt["expires"], "prompt": prompt}
    raise NeedsSignIn(prompt)


def _store(auth: dict, tok: dict) -> str:
    auth["access"] = tok["access_token"]
    auth["expires"] = time.time() + int(tok.get("expires_in", 3600))
    if tok.get("refresh_token"):
        auth["refresh"] = tok["refresh_token"]
    return auth["access"]


def get(ctx, path: str, params: dict | None = None, headers: dict | None = None, raw: bool = False):
    url = path if path.startswith("https://") else GRAPH + path
    return http("GET", url, params=params, raw=raw,
                headers={"Authorization": f"Bearer {token(ctx)}", **(headers or {})})


def pages(ctx, path: str, params: dict | None = None, headers: dict | None = None, limit: int = 5000):
    r, n = get(ctx, path, params, headers), 0
    while True:
        for v in r.get("value", []):
            yield v
            n += 1
            if n >= limit:
                return
        nxt = r.get("@odata.nextLink")
        if not nxt:
            return
        r = get(ctx, nxt, headers=headers)


def _name(recipient: dict | None) -> str:
    addr = (recipient or {}).get("emailAddress") or {}
    return (addr.get("name") or addr.get("address") or "").strip()


def run(ctx) -> None:
    s = ctx.settings
    token(ctx)  # sign in first, so a pending sign-in is reported before anything else
    problems = []
    for feature, fn in (("mail", mail), ("calendar", calendar), ("chats", chats)):
        if s.get(feature):
            try:
                fn(ctx)
            except HTTPError as e:
                problems.append(f"{feature}: {_explain(e)}")
    if s.get("transcripts"):
        try:
            transcripts(ctx)
        except HTTPError as e:
            problems.append(f"transcripts: {_explain(e)}")
    if problems:
        raise CollectError("; ".join(problems))


def _explain(e: HTTPError) -> str:
    if e.code == 403:
        return "permission denied (the app needs this permission, and for transcripts an admin must consent)"
    if e.code == 401:
        return "not signed in or the token was rejected"
    return str(e)


# ---------------------------------------------------------------- mail

def mail(ctx) -> None:
    headers = {"Prefer": 'outlook.body-content-type="text"'}
    for folder in ctx.settings.get("mail_folders") or ["inbox"]:
        since = ctx.since(f"mail:{folder}")
        latest = since
        params = {"$filter": f"lastModifiedDateTime ge {iso(since)}", "$orderby": "lastModifiedDateTime asc",
                  "$top": "50", "$select": MAIL_FIELDS}
        for m in pages(ctx, f"/me/mailFolders/{urllib.parse.quote(folder)}/messages", params, headers):
            frm = _name(m.get("from"))
            to = [_name(r) for r in m.get("toRecipients") or []]
            cc = [_name(r) for r in m.get("ccRecipients") or []]
            text = trim_quoted((m.get("body") or {}).get("content") or "")
            head = [f"From: {frm}", f"To: {', '.join(to)}"] + ([f"Cc: {', '.join(cc)}"] if cc else [])
            ctx.emit({
                "id": m.get("internetMessageId") or m["id"], "kind": "email",
                "title": m.get("subject") or "(no subject)",
                "body": "\n".join(head) + f"\nDate: {m.get('receivedDateTime')}\n\n{text}"[:100_000],
                "format": "text", "url": m.get("webLink") or "",
                "container": FOLDER_LABELS.get(folder.lower(), folder), "people": [frm, *to, *cc],
                "occurred": m.get("receivedDateTime"), "modified": m.get("lastModifiedDateTime"),
                "metadata": {"conversation_id": m.get("conversationId")},
            })
            latest = max(latest, parse_time(m["lastModifiedDateTime"]))
        ctx.set_cursor(f"mail:{folder}", latest)


# ---------------------------------------------------------------- calendar

def _events(ctx):
    now = utc_now()
    start = now - timedelta(days=int(ctx.settings.get("days_back", 30)))
    params = {"startDateTime": iso(start), "endDateTime": iso(now + timedelta(days=14)), "$top": "100",
              "$select": EVENT_FIELDS}
    headers = {"Prefer": 'outlook.body-content-type="text", outlook.timezone="UTC"'}
    return [e for e in pages(ctx, "/me/calendarView", params, headers) if not e.get("isCancelled")]


def _event_time(e: dict, key: str) -> str:
    return (e.get(key) or {}).get("dateTime", "")[:19] + "Z"


def calendar(ctx) -> None:
    for e in _events(ctx):
        attendees = [_name(a) for a in e.get("attendees") or []]
        organizer = _name(e.get("organizer"))
        join = (e.get("onlineMeeting") or {}).get("joinUrl", "")
        head = [f"When: {_event_time(e, 'start')} to {_event_time(e, 'end')} (UTC)", f"Organizer: {organizer}",
                f"Attendees: {', '.join(attendees)}"]
        ctx.emit({
            "id": e["id"], "kind": "meeting", "title": e.get("subject") or "(no subject)",
            "body": "\n".join(head) + "\n\n" + ((e.get("body") or {}).get("content") or "").strip(),
            "format": "text", "url": e.get("webLink") or "", "container": "Calendar",
            "people": [organizer, *attendees], "occurred": _event_time(e, "start"),
            "modified": e.get("lastModifiedDateTime") or _event_time(e, "start"),
            "metadata": {"join_url": join, "ical_uid": e.get("iCalUId")},
        })


# ---------------------------------------------------------------- Teams chats

_ATTACHMENT_TAG = re.compile(r'<attachment\s+id="([^"]+)"\s*>\s*</attachment>', re.I)
_IMG = re.compile(r"<img\b[^>]*>", re.I)


def _card_text(node, out: list) -> None:
    """The text an Adaptive Card (or a hero/thumbnail card) shows, in reading order: headings and text blocks,
    facts as "Label: value", table rows as "cell | cell", and image alt text."""
    if isinstance(node, list):
        for x in node:
            _card_text(x, out)
        return
    if not isinstance(node, dict):
        return
    kind = node.get("type", "")
    if kind == "FactSet":
        out += [f"{f.get('title', '')}: {f.get('value', '')}".strip(": ") for f in node.get("facts") or []]
        return
    if kind == "TableRow":
        cells = []
        for c in node.get("cells") or []:
            sub = []
            _card_text(c, sub)
            cells.append(" ".join(sub))
        out.append(" | ".join(cells))
        return
    if kind == "Image" and node.get("altText"):
        out.append(f"[image: {node['altText']}]")
    for key in ("title", "subtitle", "text"):
        if isinstance(node.get(key), str) and node[key].strip() and kind not in ("Action.OpenUrl", "Action.Submit"):
            out.append(node[key].strip())
    for key in ("body", "items", "columns", "rows", "facts", "inlines"):
        if key in node and kind != "FactSet":
            _card_text(node[key], out)


def attachment_text(a: dict) -> str:
    """What a chat message's attachment shows, as text: a quoted or forwarded message, a card, or a shared file."""
    kind = (a.get("contentType") or "").lower()
    content = a.get("content")
    if isinstance(content, str) and content[:1] in "{[":
        try:
            content = json.loads(content)
        except ValueError:
            pass
    if kind == "messagereference" and isinstance(content, dict):  # a reply quoting another message
        who = ((content.get("messageSender") or {}).get("user") or {}).get("displayName") or "someone"
        return f"> {who}: {html_text(content.get('messagePreview') or '')}"
    if "forward" in kind and isinstance(content, dict):  # a forwarded message: its original text
        original = content.get("originalMessageContent") or content.get("messagePreview") or ""
        who = (((content.get("originalMessageContext") or {}).get("sender") or {}).get("user") or {}).get("displayName") \
            or ((content.get("messageSender") or {}).get("user") or {}).get("displayName") or ""
        return f"[forwarded{' from ' + who if who else ''}] {html_text(original)}".strip()
    if kind.startswith("application/vnd.microsoft.card") and isinstance(content, (dict, list)):
        lines: list[str] = []
        _card_text(content, lines)
        return "\n".join(l for l in lines if l) or "[card]"
    if kind == "reference" or a.get("contentUrl"):  # a file shared in the chat
        name = a.get("name") or (a.get("contentUrl") or "").rsplit("/", 1)[-1] or "file"
        return f"[file: {name}]"
    if isinstance(content, str) and content.strip():
        return html_text(content)
    return f"[{a.get('name') or kind or 'attachment'}]"


def chat_text(msg: dict) -> str:
    """A chat message as text, keeping what Teams shows besides the typed text: images as [image], and each
    attachment (quoted reply, forwarded message, card, file) where it appears, or after the text. A message with no
    typed text but an attachment or image is still a message."""
    body = msg.get("body") or {}
    content = body.get("content") or ""
    atts = {a.get("id"): a for a in msg.get("attachments") or [] if isinstance(a, dict)}
    if (body.get("contentType") or "html").lower() == "html":
        def placed(m):
            a = atts.pop(m.group(1), None)
            return f"<div>{html.escape(attachment_text(a))}</div>" if a else ""
        content = _ATTACHMENT_TAG.sub(placed, content)
        content = _IMG.sub(lambda m: " [image] ", content)
        text = html_text(content)
    else:
        text = content.strip()
    rest = [attachment_text(a) for a in atts.values()]
    return "\n".join(x for x in [text, *rest] if x).strip()


def chats(ctx) -> None:
    since = ctx.since("chats")
    day_floor = since.replace(hour=0, minute=0, second=0, microsecond=0)
    started = utc_now()
    for chat in pages(ctx, "/me/chats", {"$expand": "members", "$top": "50"}):
        updated = chat.get("lastUpdatedDateTime")
        if updated and parse_time(updated) < since:
            continue
        members = [m.get("displayName") or "" for m in chat.get("members") or []]
        title = chat.get("topic") or "Chat with " + ", ".join(m for m in members if m)[:150]
        by_day: dict[str, list] = {}
        for msg in pages(ctx, f"/chats/{chat['id']}/messages", {"$top": "50"}, limit=2000):
            created = parse_time(msg["createdDateTime"])
            if created < day_floor:
                break  # messages come newest first
            if msg.get("messageType") != "message" or msg.get("deletedDateTime"):
                continue
            by_day.setdefault(created.date().isoformat(), []).append(msg)
        for day, msgs in by_day.items():
            msgs.sort(key=lambda m: m["createdDateTime"])
            lines, people = [], set()
            for m in msgs:
                sender = (((m.get("from") or {}).get("user") or {}).get("displayName")) or "Unknown"
                people.add(sender)
                text = chat_text(m)
                if text:
                    lines.append(f"{m['createdDateTime'][11:16]} {sender}: {text}")
            if lines:
                ctx.emit({
                    "id": f"{chat['id']}|{day}", "kind": "chat", "title": f"{title} ({day})",
                    "body": "\n".join(lines), "format": "text", "url": chat.get("webUrl") or "",
                    "container": "Teams chat", "people": sorted(people | {m for m in members if m}),
                    "occurred": msgs[0]["createdDateTime"], "modified": msgs[-1]["createdDateTime"],
                    "metadata": {"chat_id": chat["id"]},
                })
    ctx.set_cursor("chats", started)


# ---------------------------------------------------------------- Teams meeting transcripts

def transcripts(ctx) -> None:
    done = ctx.state.setdefault("transcripts_done", {})
    now = utc_now()
    for e in _events(ctx):
        join = (e.get("onlineMeeting") or {}).get("joinUrl")
        end = parse_time(_event_time(e, "end"))
        if not join or end > now or join in done:
            continue
        found = list(pages(ctx, "/me/onlineMeetings", {"$filter": f"JoinWebUrl eq '{join}'"}))
        count = 0
        for meeting in found:
            for t in pages(ctx, f"/me/onlineMeetings/{meeting['id']}/transcripts"):
                vtt = get(ctx, f"/me/onlineMeetings/{meeting['id']}/transcripts/{t['id']}/content",
                          {"$format": "text/vtt"}, raw=True).decode("utf-8", "replace")
                ctx.emit({
                    "id": t["id"], "kind": "transcript", "title": f"Transcript: {e.get('subject') or 'Teams meeting'}",
                    "body": vtt, "format": "vtt", "url": join, "container": "Teams meeting",
                    "people": [_name(a) for a in e.get("attendees") or []],
                    "occurred": t.get("createdDateTime") or _event_time(e, "start"),
                    "metadata": {"event_id": e["id"]},
                })
                count += 1
        # transcripts can take a while to appear; keep checking for a day after the meeting
        if count or now - end > timedelta(days=1):
            done[join] = iso(now)
    cutoff = iso(now - timedelta(days=int(ctx.settings.get("days_back", 30)) + 2))
    for k in [k for k, v in done.items() if v < cutoff]:
        del done[k]
