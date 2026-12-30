"""Fetch a URL from a note and extract its text, but only when the content is public.

- Only http(s) to public internet addresses: every host (including each redirect) is resolved first and refused if any
  address is private, loopback, link-local or otherwise not globally routable. This keeps the fetcher off the home
  network. (A host could still change its DNS answer between the check and the connection; for personal notes this
  residual risk is accepted.)
- A page that asks for a login is not read: HTTP 401/403/407, a redirect to a sign-in host or path, a password field,
  or a sign-in title or prompt.
- Only HTML, plain text and PDF, within size, time and redirect limits.
"""
import io
import ipaddress
import re
import socket
import urllib.robotparser
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import httpx

USER_AGENT = "NoteSearchLinkReader/1.0 (personal note indexer)"
MAX_REDIRECTS = 5
MIN_CONTENT_CHARS = 200

LOGIN_HOST_PARTS = ("login.microsoftonline.com", "login.live.com", "login.windows.net", "accounts.google.com",
                    "id.atlassian.com", "auth.atlassian.com", "okta.com", "oktapreview.com", "auth0.com",
                    "onelogin.com", "login.salesforce.com", "duosecurity.com", "pingone.com", "b2clogin.com",
                    # apps that always need a sign-in; some (Azure DevOps) answer anonymous requests with HTTP 500
                    "dev.azure.com", "visualstudio.com", "sharepoint.com", "portal.azure.com", "teams.microsoft.com",
                    "app.slack.com", "office.com", "office365.com", "outlook.com", "app.powerbi.com")
LOGIN_HOST_PREFIXES = ("login.", "signin.", "sso.", "auth.", "accounts.", "idp.", "id.")
LOGIN_PATH = re.compile(r"/(log-?in|sign-?in|sso|oauth2?|saml2?|authorize|auth/realms|session/new|users/sign_in|"
                        r"account/login|login\.\w+)(/|\?|$|\.)", re.I)
LOGIN_TITLE = re.compile(r"\b(sign|log)[\s-]?in\b|\blogin\b|\bauthenticat|\bsingle sign-on\b", re.I)
PASSWORD_FIELD = re.compile(r"<input\b[^>]*type\s*=\s*[\"']?password", re.I)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


class Refused(Exception):
    """The link must not be read. reason is a short code such as login_required or private_address."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass
class Page:
    url: str
    final_url: str
    title: str
    text: str
    content_type: str
    redirects: list[str] = field(default_factory=list)


def check_public_host(host: str) -> None:
    if not host:
        raise Refused("bad_url", "no host")
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
        addresses = [literal]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except socket.gaierror as e:
            raise Refused("dns_failed", str(e))
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    for ip in addresses:
        if not ip.is_global:
            raise Refused("private_address", f"{host} resolves to {ip}")


def looks_like_login_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if any(h in host for h in LOGIN_HOST_PARTS) or host.startswith(LOGIN_HOST_PREFIXES):
        return True
    return bool(LOGIN_PATH.search(parts.path + ("?" + parts.query if parts.query else "")))


def _check_url(url: str, blocked_domains: list[str]) -> None:
    try:
        parts = urlsplit(url)
        parts.hostname, parts.port  # a stray "[" or a bad port only fails here
    except ValueError as e:  # e.g. "Invalid IPv6 URL": a malformed address in a note, not a failed batch
        raise Refused("bad_url", str(e)) from None
    if parts.scheme not in ("http", "https"):
        raise Refused("unsupported_scheme", parts.scheme)
    if parts.username or parts.password:
        raise Refused("login_required", "credentials in URL")
    host = (parts.hostname or "").lower()
    if any(host == d or host.endswith("." + d) for d in blocked_domains):
        raise Refused("blocked_domain", host)
    if looks_like_login_url(url):
        raise Refused("login_required", f"sign-in URL {host}")
    check_public_host(host)


class LinkReader:
    def __init__(self, timeout: float = 20, max_bytes: int = 5_000_000, respect_robots: bool = True,
                 blocked_domains: list[str] | None = None, user_agent: str = USER_AGENT):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.respect_robots = respect_robots
        self.blocked = [d.lower().lstrip(".") for d in (blocked_domains or [])]
        self.client = httpx.Client(follow_redirects=False, timeout=timeout, headers={"User-Agent": user_agent},
                                   trust_env=False)
        self.user_agent = user_agent
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def close(self):
        self.client.close()

    def _get(self, url: str) -> tuple[httpx.Response, bytes, list[str]]:
        """GET with manual redirects, checking every hop. Returns (response, body, hops)."""
        hops = []
        for _ in range(MAX_REDIRECTS + 1):
            _check_url(url, self.blocked)
            with self.client.stream("GET", url) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        raise Refused("bad_redirect")
                    hops.append(url)
                    url = urljoin(url, location)
                    continue
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > self.max_bytes:
                        raise Refused("too_large", f"over {self.max_bytes} bytes")
                return resp, bytes(body), hops
        raise Refused("too_many_redirects")

    def _allowed_by_robots(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            parser = None
            try:
                resp, body, _ = self._get(origin + "/robots.txt")
                if resp.status_code == 200:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(body.decode("utf-8", errors="replace").splitlines())
            except (Refused, httpx.HTTPError):
                parser = None
            self._robots[origin] = parser
        parser = self._robots[origin]
        return parser is None or parser.can_fetch(self.user_agent, url)

    def read(self, url: str) -> Page:
        _check_url(url, self.blocked)
        if self.respect_robots and not self._allowed_by_robots(url):
            raise Refused("robots_disallowed")
        try:
            resp, body, hops = self._get(url)
        except httpx.TimeoutException:
            raise Refused("timeout")
        except httpx.HTTPError as e:
            raise Refused("fetch_failed", type(e).__name__)
        final = str(resp.url)
        if resp.status_code in (401, 407):
            raise Refused("login_required", f"HTTP {resp.status_code}")
        if resp.status_code == 403:
            # either a login wall or a site that refuses automated readers; not public to us either way
            raise Refused("forbidden", "HTTP 403")
        if resp.status_code == 404 or resp.status_code == 410:
            raise Refused("not_found", f"HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise Refused("http_error", f"HTTP {resp.status_code}")
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype in ("text/html", "application/xhtml+xml") or (not ctype and body.lstrip()[:1] == b"<"):
            title, text = self._html(body, resp.encoding)
        elif ctype == "text/plain":
            title, text = "", body.decode(resp.encoding or "utf-8", errors="replace")
        elif ctype == "application/pdf":
            title, text = self._pdf(body)
        else:
            raise Refused("unsupported_type", ctype or "unknown")
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if len(text) < MIN_CONTENT_CHARS:
            # very short pages are usually sign-in screens or apps that need JavaScript
            if LOGIN_TITLE.search(f"{title}\n{text}"):
                raise Refused("login_required", "sign-in prompt")
            raise Refused("no_content", f"{len(text)} characters of text")
        return Page(url=url, final_url=final, title=title, text=text, content_type=ctype, redirects=hops)

    def _html(self, body: bytes, encoding: str | None) -> tuple[str, str]:
        import trafilatura

        html = body.decode(encoding or "utf-8", errors="replace")
        m = TITLE.search(html)
        title = " ".join(m.group(1).split()) if m else ""
        if PASSWORD_FIELD.search(html):
            raise Refused("login_required", "password field")
        if title and LOGIN_TITLE.search(title) and len(title) < 80:
            raise Refused("login_required", f"title {title!r}")
        text = trafilatura.extract(html, include_comments=False, include_tables=True, favor_precision=True) or ""
        return title, text

    @staticmethod
    def _pdf(body: bytes) -> tuple[str, str]:
        from pypdf import PdfReader

        try:
            reader = PdfReader(io.BytesIO(body))
            if reader.is_encrypted:
                raise Refused("login_required", "encrypted PDF")
            pages = [p.extract_text() or "" for p in reader.pages[:50]]
            title = (reader.metadata or {}).get("/Title", "") if reader.metadata else ""
        except Refused:
            raise
        except Exception as e:
            raise Refused("unreadable_pdf", type(e).__name__)
        return str(title or ""), "\n".join(pages)
