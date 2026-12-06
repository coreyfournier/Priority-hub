"""Zoom: cloud recording transcripts and AI Companion meeting summaries.

Two ways to sign in, set by "auth":
- "user" (default): a Zoom Marketplace "General app" you create for your own account (if your Zoom admin allows it),
  with redirect URL http://localhost:<redirect_port>/zoom/callback and scopes cloud_recording:read:list_user_recordings
  and meeting:read:summary (names vary slightly by app type). The Admin page shows a sign-in link; open it in a
  browser on the machine that runs this collector, because Zoom sends you back to localhost there.
- "s2s": a Server-to-Server OAuth app (account_id, client_id, client_secret), which a Zoom admin creates.

Transcripts need cloud recording with "Create audio transcript" turned on in Zoom's settings.
"""
import http.server
import secrets as pysecrets
import threading
import time
import urllib.parse
from datetime import date, timedelta

from .base import CollectError, HTTPError, NeedsSignIn, basic, http, iso, parse_time, utc_now

API = "https://api.zoom.us/v2"
OAUTH = "https://zoom.us/oauth"
_listeners: dict[int, threading.Thread] = {}


def _store(auth: dict, tok: dict) -> str:
    auth["access"] = tok["access_token"]
    auth["expires"] = time.time() + int(tok.get("expires_in", 3600))
    if tok.get("refresh_token"):
        auth["refresh"] = tok["refresh_token"]
    return auth["access"]


def token(ctx) -> str:
    s, sec = ctx.settings, ctx.secrets
    if not s.get("client_id") or not sec.get("client_secret"):
        raise CollectError("set client_id and client_secret for the Zoom app on the Admin page")
    auth = ctx.state.setdefault("auth", {})
    if auth.get("access") and auth.get("expires", 0) > time.time() + 120:
        return auth["access"]
    cred = basic(s["client_id"], sec["client_secret"])
    if s.get("auth") == "s2s":
        if not s.get("account_id"):
            raise CollectError("set account_id for the Server-to-Server app")
        return _store(auth, http("POST", f"{OAUTH}/token", headers={"Authorization": cred},
                                 form={"grant_type": "account_credentials", "account_id": s["account_id"]}))
    redirect = f"http://localhost:{int(s.get('redirect_port', 8768))}/zoom/callback"
    if auth.get("refresh"):
        try:
            return _store(auth, http("POST", f"{OAUTH}/token", headers={"Authorization": cred},
                                     form={"grant_type": "refresh_token", "refresh_token": auth["refresh"]}))
        except HTTPError as e:
            if e.code not in (400, 401):
                raise
            auth.pop("refresh", None)
    if auth.get("code"):
        code = auth.pop("code")
        return _store(auth, http("POST", f"{OAUTH}/token", headers={"Authorization": cred},
                                 form={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect}))
    state = auth.get("oauth_state") or pysecrets.token_urlsafe(16)
    auth["oauth_state"] = state
    _listen(int(s.get("redirect_port", 8768)), auth, state)
    url = f"{OAUTH}/authorize?" + urllib.parse.urlencode(
        {"response_type": "code", "client_id": s["client_id"], "redirect_uri": redirect, "state": state})
    raise NeedsSignIn({"message": "Open the sign-in link in a browser on the computer that runs this collector "
                                  f"({ctx.state.get('_collector', 'the collector')}).", "url": url, "code": "",
                       "expires": time.time() + 900})


def _listen(port: int, auth: dict, expected_state: str) -> None:
    """A one-shot localhost listener that catches Zoom's redirect and keeps the code for the next run."""
    if port in _listeners and _listeners[port].is_alive():
        return

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            ok = q.get("state", [""])[0] == expected_state and q.get("code")
            if ok:
                auth["code"] = q["code"][0]
            body = (b"Signed in to Zoom. You can close this tab." if ok else b"Sign-in failed: unexpected response.")
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body)
            if ok:
                threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, *a):
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    except OSError as e:
        raise CollectError(f"cannot listen on localhost:{port} for the Zoom sign-in ({e}); change redirect_port")
    server.timeout = 5
    t = threading.Thread(target=server.serve_forever, name=f"zoom-callback-{port}", daemon=True)
    t.start()
    threading.Timer(900, server.shutdown).start()
    _listeners[port] = t


def _uuid(u: str) -> str:
    """Zoom meeting UUIDs that start with / or contain // must be encoded twice."""
    once = urllib.parse.quote(u, safe="")
    return urllib.parse.quote(once, safe="") if u.startswith("/") or "//" in u else once


def run(ctx) -> None:
    tok = token(ctx)
    headers = {"Authorization": f"Bearer {tok}"}
    since = ctx.since("recordings")
    done = ctx.state.setdefault("done", {})
    start_day, today = since.date(), utc_now().date()
    summary_note = ""
    while start_day <= today:
        end_day = min(start_day + timedelta(days=29), today)
        params = {"from": start_day.isoformat(), "to": end_day.isoformat(), "page_size": "300"}
        while True:
            r = http("GET", f"{API}/users/me/recordings", headers=headers, params=params)
            for m in r.get("meetings", []):
                summary_note = _meeting(ctx, m, headers, done) or summary_note
            if not r.get("next_page_token"):
                break
            params["next_page_token"] = r["next_page_token"]
        start_day = end_day + timedelta(days=1)
    # look back two days each run: transcripts are ready a while after the meeting ends
    ctx.set_cursor("recordings", utc_now() - timedelta(days=2))
    if summary_note:
        raise CollectError(summary_note)


def _meeting(ctx, m: dict, headers: dict, done: dict) -> str:
    uuid, topic = m.get("uuid", ""), m.get("topic") or "Zoom meeting"
    files = [f for f in m.get("recording_files") or []
             if f.get("file_type") == "TRANSCRIPT" or f.get("recording_type") == "audio_transcript"]
    note = ""
    for f in files:
        key = f"{uuid}|{f.get('id')}"
        if done.get(key) == f.get("recording_end"):
            continue
        if f.get("status") not in (None, "completed"):
            continue
        vtt = http("GET", f["download_url"], headers=headers, raw=True).decode("utf-8", "replace")
        ctx.emit({
            "id": f"{uuid}|transcript", "kind": "transcript", "title": topic, "body": vtt, "format": "vtt",
            "url": m.get("share_url") or "", "container": "Zoom", "people": [], "occurred": m.get("start_time"),
            "metadata": {"meeting_id": m.get("id"), "duration_minutes": m.get("duration")},
        })
        done[key] = f.get("recording_end")
    if ctx.settings.get("summaries") and f"{uuid}|summary" not in done:
        try:
            s = http("GET", f"{API}/meetings/{_uuid(uuid)}/meeting_summary", headers=headers, retries=1)
        except HTTPError as e:
            if e.code in (400, 404):
                done[f"{uuid}|summary"] = "none"
                return ""
            if e.code in (401, 403):
                return "meeting summaries: the Zoom app lacks the meeting summary permission (transcripts still work)"
            raise
        parts = [s.get("summary_overview") or ""]
        for d in s.get("summary_details") or []:
            parts.append(f"{d.get('label', '')}\n{d.get('summary', '')}".strip())
        if s.get("next_steps"):
            parts.append("Next steps:\n" + "\n".join(f"- {x}" for x in s["next_steps"]))
        text = "\n\n".join(p for p in parts if p)
        if text:
            ctx.emit({
                "id": f"{uuid}|summary", "kind": "meeting", "title": f"Summary: {s.get('meeting_topic') or topic}",
                "body": text, "format": "text", "url": m.get("share_url") or "", "container": "Zoom AI summary",
                "people": [], "occurred": m.get("start_time"), "metadata": {"meeting_id": m.get("id")},
            })
        done[f"{uuid}|summary"] = iso(utc_now())
    return note
