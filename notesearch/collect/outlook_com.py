"""Outlook desktop (classic Outlook for Windows) through its automation interface: mail and calendar.

No app registration or sign-in: it reads what your Outlook profile already has. Runs only on Windows with classic
Outlook installed and pywin32 (py -m pip install pywin32). The new Outlook app has no automation interface.
"""
from datetime import datetime, timedelta, timezone

from .base import CollectError, iso, trim_quoted, utc_now

DEFAULT_FOLDERS = {"inbox": 6, "sent items": 5, "sent": 5, "drafts": 16, "deleted items": 3}
PR_INTERNET_MESSAGE_ID = "http://schemas.microsoft.com/mapi/proptag/0x1035001F"
OL_MAIL = 43
OL_APPOINTMENT = 26


def _outlook():
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        raise CollectError("Outlook desktop needs pywin32 on this PC: run  py -m pip install pywin32")
    pythoncom.CoInitialize()
    try:
        return win32com.client.Dispatch("Outlook.Application").GetNamespace("MAPI")
    except Exception as e:
        raise CollectError(f"could not open Outlook (is classic Outlook installed and set up?): {e}")


def _when(dt) -> datetime:
    """pywin32 returns Outlook times as local wall-clock times; attach the local time zone."""
    py = datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    return py.astimezone()


def _restrict_time(dt: datetime) -> str:
    return dt.astimezone().strftime("%m/%d/%Y %I:%M %p")


def _folder(ns, name: str):
    key = name.strip().lower()
    if key in DEFAULT_FOLDERS:
        return ns.GetDefaultFolder(DEFAULT_FOLDERS[key])
    root = ns.GetDefaultFolder(6).Parent
    for part in name.split("/"):
        try:
            root = root.Folders[part]
        except Exception:
            raise CollectError(f"Outlook has no folder {name!r}")
    return root


def _iterate(items):
    item = items.GetFirst()
    while item is not None:
        yield item
        item = items.GetNext()


def _split(names: str) -> list[str]:
    return [n.strip() for n in (names or "").split(";") if n.strip()]


def run(ctx) -> None:
    ns = _outlook()
    s = ctx.settings
    for folder_name in s.get("mail_folders") or ["Inbox"]:
        folder = _folder(ns, folder_name)
        since = ctx.since(f"mail:{folder_name}")
        latest = since
        items = folder.Items
        items.Sort("[ReceivedTime]", True)
        for it in _iterate(items.Restrict(f"[ReceivedTime] >= '{_restrict_time(since)}'")):
            if getattr(it, "Class", None) != OL_MAIL:
                continue
            received = _when(it.ReceivedTime)
            try:
                msg_id = it.PropertyAccessor.GetProperty(PR_INTERNET_MESSAGE_ID) or it.EntryID
            except Exception:
                msg_id = it.EntryID
            to, cc = _split(it.To), _split(it.CC)
            head = [f"From: {it.SenderName}", f"To: {', '.join(to)}"] + ([f"Cc: {', '.join(cc)}"] if cc else [])
            ctx.emit({
                "id": msg_id, "kind": "email", "title": it.Subject or "(no subject)",
                "body": ("\n".join(head) + f"\nDate: {iso(received)}\n\n" + trim_quoted(it.Body or ""))[:100_000],
                "format": "text", "url": "", "container": folder.Name, "people": [it.SenderName, *to, *cc],
                "occurred": iso(received), "metadata": {"conversation": getattr(it, "ConversationTopic", "")},
            })
            latest = max(latest, received)
        ctx.set_cursor(f"mail:{folder_name}", latest)

    if s.get("calendar"):
        now = utc_now()
        start = now - timedelta(days=int(s.get("days_back", 30)))
        items = ns.GetDefaultFolder(9).Items
        items.IncludeRecurrences = True
        items.Sort("[Start]")
        window = f"[Start] >= '{_restrict_time(start)}' AND [Start] <= '{_restrict_time(now + timedelta(days=14))}'"
        for it in _iterate(items.Restrict(window)):
            if getattr(it, "Class", None) != OL_APPOINTMENT:
                continue
            begin, end = _when(it.Start), _when(it.End)
            required, optional = _split(it.RequiredAttendees), _split(it.OptionalAttendees)
            head = [f"When: {iso(begin)} to {iso(end)} (UTC)", f"Organizer: {it.Organizer}",
                    f"Attendees: {', '.join(required + optional)}"]
            ctx.emit({
                "id": f"{it.GlobalAppointmentID}|{iso(begin)}", "kind": "meeting", "title": it.Subject or "(no subject)",
                "body": "\n".join(head) + "\n\n" + (it.Body or "").strip()[:50_000], "format": "text", "url": "",
                "container": "Calendar", "people": [it.Organizer, *required, *optional], "occurred": iso(begin),
                "metadata": {"location": getattr(it, "Location", "")},
            })
