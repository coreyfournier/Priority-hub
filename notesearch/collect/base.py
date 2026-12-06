"""Shared helpers for collectors: HTTP with retries, HTML to text, dates, and the context a connector runs in."""
import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

USER_AGENT = "NoteSearchCollector/1.0"


class CollectError(Exception):
    """A connector could not run; the message is shown on the Admin page."""


class NeedsSignIn(CollectError):
    """The connector is waiting for the user to sign in; prompt is shown on the Admin page."""

    def __init__(self, prompt: dict):
        super().__init__(prompt.get("message", "sign-in needed"))
        self.prompt = prompt


class HTTPError(CollectError):
    def __init__(self, code: int, body: str, url: str):
        host = urllib.parse.urlsplit(url).netloc
        super().__init__(f"HTTP {code} from {host}: {body[:300]}")
        self.code, self.body = code, body

    def json(self) -> dict:
        try:
            return json.loads(self.body)
        except ValueError:
            return {}


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def http(method: str, url: str, *, headers: dict | None = None, params: dict | None = None, json_body=None,
         form: dict | None = None, timeout: float = 60, raw: bool = False, retries: int = 4):
    """One HTTP request with retries on 429/5xx (honouring Retry-After) and network errors.
    Returns parsed JSON (or bytes when raw)."""
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    h = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode()
        h["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content = resp.read()
            if raw:
                return content
            return json.loads(content) if content.strip() else {}
        except urllib.error.HTTPError as e:
            content = e.read().decode("utf-8", "replace")
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                try:
                    wait = float(e.headers.get("Retry-After") or 0)
                except ValueError:
                    wait = 0
                time.sleep(min(max(wait, 2 ** attempt * 2), 60))
                continue
            raise HTTPError(e.code, content, url) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise CollectError(f"cannot reach {urllib.parse.urlsplit(url).netloc}: {e}") from None


# ---------------------------------------------------------------- text

class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote",
             "pre", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
            if tag == "li":
                self.out.append("- ")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data.replace("\xa0", " "))


def html_text(html: str) -> str:
    p = _Text()
    p.feed(html or "")
    lines = [re.sub(r"[ \t]+", " ", l).strip() for l in "".join(p.out).splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_QUOTE_START = re.compile(r"^(-{2,}\s*Original Message\s*-{2,}|From: .+|On .{6,120} wrote:|_{20,})\s*$",
                          re.I | re.M)


def trim_quoted(text: str, keep_min: int = 10) -> str:
    """Drop the quoted earlier messages below a reply, which are indexed as their own emails anyway."""
    m = None
    for m in _QUOTE_START.finditer(text):
        if m.start() >= keep_min:
            return text[:m.start()].rstrip()
    return text.strip()


# ---------------------------------------------------------------- dates

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> datetime:
    v = value.strip().replace("Z", "+00:00")
    # Graph sends up to 7 fractional digits, which fromisoformat (before 3.11) rejects
    v = re.sub(r"(\.\d{6})\d+", r"\1", v)
    dt = datetime.fromisoformat(v)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- the context a connector runs in

class Context:
    """What a connector gets: its settings and secrets, persistent state, and emit/delete to send items."""

    def __init__(self, name: str, settings: dict, secrets: dict, state: dict, sender, log):
        self.name, self.settings, self.secrets, self.state = name, settings, secrets, state
        self._send, self.log = sender, log
        self.buffer, self.sent, self.deleted = [], 0, 0

    def since(self, key: str, days_back_setting: str = "days_back") -> datetime:
        """The stored cursor for key, or days_back ago on the first run."""
        cursor = self.state.get("cursors", {}).get(key)
        if cursor:
            return parse_time(cursor)
        return utc_now() - timedelta(days=int(self.settings.get(days_back_setting, 30)))

    def set_cursor(self, key: str, value: datetime | str) -> None:
        self.flush()  # only move the cursor once everything before it was delivered
        self.state.setdefault("cursors", {})[key] = value if isinstance(value, str) else iso(value)

    def emit(self, item: dict) -> None:
        self.buffer.append(item)
        if len(self.buffer) >= 100:
            self.flush()

    def flush(self) -> None:
        if self.buffer:
            self._send("items", {"connector": self.name, "items": self.buffer})
            self.sent += len(self.buffer)
            self.buffer = []

    def call(self, what: str, body: dict) -> dict:
        """A direct call to the hub's ingest API (e.g. code/begin); returns its answer."""
        return self._send(what, body) or {}

    def delete(self, external_ids: list[str]) -> None:
        if external_ids:
            self.flush()
            self._send("delete", {"connector": self.name, "ids": external_ids})
            self.deleted += len(external_ids)
