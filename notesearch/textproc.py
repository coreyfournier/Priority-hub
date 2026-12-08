"""Turn note HTML into searchable sections, and find dates, people, links and checklist items in them."""
import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

MAX_SECTION_CHARS = 3000
PART_OVERLAP_CHARS = 300
MAX_HEADING_CHARS = 80


# ---------------------------------------------------------------- HTML to text

# Bump when the conversion changes: hub items stored as HTML (Claude artifacts, pages) are indexed again, once.
# 2: stylesheets, scripts and the page head are left out; whitespace as a browser shows it; in-page links dropped.
HTML_TEXT_VERSION = "2"


class _HTMLToText(HTMLParser):
    BLOCK_TAGS = {"div", "p", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "hr",
                  "section", "article", "header", "footer", "main", "aside", "nav", "table", "ul", "ol", "dl", "dt", "dd",
                  "figure", "figcaption", "details", "summary"}
    # never shown to a reader: stylesheets, scripts (often a page's data), the head, templates
    HIDDEN = {"style", "script", "head", "template", "noscript", "title"}

    def __init__(self, attachments=None):
        super().__init__(convert_charrefs=True)
        # Inline images reference attachments by their "ref" value
        self.by_ref = {att.get("ref"): (att_id, att) for att_id, att in (attachments or {}).items()}
        self.parts = []
        self.links = []  # (href, text)
        self._href = None
        self._link_text = []
        self._hidden = 0  # inside a hidden element (an unclosed one, e.g. a cut-off script, hides the rest)
        self._pre = 0     # inside <pre>: whitespace kept as written

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self._hidden += 1
            return
        if self._hidden:
            return
        attrs = dict(attrs)
        if tag == "pre":
            self._pre += 1
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")
        elif tag == "input" and "checkbox" in (attrs.get("class") or "") + (attrs.get("type") or ""):
            checked = "checked" in (attrs.get("class") or "") or "checked" in attrs
            self.parts.append("[x] " if checked else "[ ] ")
        elif tag == "img" and attrs.get("ref") in self.by_ref:
            att_id, att = self.by_ref[attrs["ref"]]
            self.parts.append(f"[image: {att.get('name')}, attachment_id={att_id}]")
        elif tag == "a":
            self._href = attrs.get("href")
            self._link_text = []
        elif tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self._hidden = max(0, self._hidden - 1)
            return
        if self._hidden:
            return
        if tag == "pre":
            self._pre = max(0, self._pre - 1)
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "section", "article", "table", "ul", "ol", "header"):
            self.parts.append("\n")
        if tag == "a" and self._href and self._href.lstrip().startswith(("#", "javascript:")):
            self._href = None
        if tag == "a" and self._href:
            text = " ".join("".join(self._link_text).split())
            self.links.append((self._href, text))
            if self._href not in text:
                self.parts.append(f" ({self._href})")
            self._href = None

    def handle_data(self, data):
        if self._hidden:
            return
        if not self._pre:  # as a browser shows it: runs of spaces and line breaks in the source are one space
            data = re.sub(r"[ \t\r\n]+", " ", data)
        self.parts.append(data.replace("\xa0", " "))
        if self._href:
            self._link_text.append(data)

    def text(self):
        lines = [line.rstrip() for line in "".join(self.parts).splitlines()]
        # a single leading space is left over from collapsed source whitespace; deeper indents come from <pre>
        lines = [l[1:] if l.startswith(" ") and not l.startswith("  ") else l for l in lines]
        lines = ["" if l.strip() in ("-", "|", "- |", "|  |") else l for l in lines]  # an empty bullet or cell row
        out, blank = [], 0
        for line in lines:
            blank = blank + 1 if not line.strip() else 0
            if blank <= 1:
                out.append(line)
        return "\n".join(out).strip()


def html_to_text(html: str, attachments: dict | None = None) -> str:
    return parse_html(html, attachments)[0]


def parse_html(html: str, attachments: dict | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Return (plain text, [(href, link text)])."""
    parser = _HTMLToText(attachments)
    parser.feed(html or "")
    parser.close()
    return parser.text(), parser.links


# ---------------------------------------------------------------- sections

_HEAD = re.compile(r"<(h[1-6]|b|strong)\b[^>]*>(.*?)</\1\s*>", re.S | re.I)
_BOUNDARY = re.compile(r"</?(?:div|p|br|li|ul|ol|h[1-6]|tr|table|blockquote|pre|hr)\b[^>]*>", re.I)
_TAGS = re.compile(r"<[^>]+>")


def _blank(html_fragment: str) -> bool:
    return not _TAGS.sub("", html_fragment).replace("&nbsp;", "").replace("\xa0", "").strip()


def _heading_cuts(html: str) -> list[tuple[int, str]]:
    """Positions where a heading line starts, with the heading text.

    A heading is an h1-h6, or a short line (up to 80 characters) that is mostly bold, at the start of a line.
    """
    cuts = []
    for m in _HEAD.finditer(html):
        if cuts and m.start() < cuts[-1][2]:
            continue  # inside a line already taken as a heading
        line_start = 0
        for b in _BOUNDARY.finditer(html, max(0, m.start() - 4000), m.start()):
            line_start = b.end()
        if not _blank(html[line_start:m.start()]):
            continue
        nxt = _BOUNDARY.search(html, m.end())
        line_end = nxt.start() if nxt else len(html)
        line_text = html_to_text(html[m.start():line_end]).strip()
        bold_text = html_to_text(m.group(2)).strip()
        if not line_text or len(line_text) > MAX_HEADING_CHARS or not re.search(r"[A-Za-z0-9]", line_text):
            continue
        if not m.group(1).lower().startswith("h") and len(bold_text) < 0.5 * len(line_text):
            continue
        cuts.append((m.start(), line_text.rstrip(":").strip(), line_end))
    return [(pos, heading) for pos, heading, _ in cuts]


@dataclass
class Section:
    section_id: str
    seq: int
    heading: str
    text: str
    links: list[tuple[str, str]] = field(default_factory=list)
    people: set[str] = field(default_factory=set)  # reliable signals only (pass 1)
    one_on_one: bool = False

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.heading}\n{self.text}".encode()).hexdigest()[:16]


def _slug(heading: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")[:40].strip("-")
    return s or "intro"


def _split_long(text: str) -> list[str]:
    if len(text) <= MAX_SECTION_CHARS:
        return [text]
    parts, current = [], []
    size = 0
    for line in text.splitlines(keepends=True):
        if size + len(line) > MAX_SECTION_CHARS and current:
            parts.append("".join(current))
            # carry the tail of this part into the next one for context
            tail, tail_size = [], 0
            for prev in reversed(current):
                if tail_size + len(prev) > PART_OVERLAP_CHARS:
                    break
                tail.insert(0, prev)
                tail_size += len(prev)
            current, size = tail, tail_size
        current.append(line)
        size += len(line)
    if current:
        parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


def split_sections(doc_id: str, html: str, attachments: dict | None = None) -> list[Section]:
    cuts = _heading_cuts(html or "")
    chunks = []
    if not cuts or cuts[0][0] > 0:
        chunks.append(("", (html or "")[: cuts[0][0] if cuts else None]))
    for i, (pos, heading) in enumerate(cuts):
        end = cuts[i + 1][0] if i + 1 < len(cuts) else len(html)
        chunks.append((heading, html[pos:end]))

    sections, seen = [], {}
    for heading, chunk in chunks:
        text, links = parse_html(chunk, attachments)
        if not text.strip():
            continue
        slug = _slug(heading)
        seen[slug] = seen.get(slug, 0) + 1
        base_id = f"{doc_id}/{slug}~{seen[slug]}"
        parts = _split_long(text)
        for n, part in enumerate(parts, 1):
            sid = base_id if len(parts) == 1 else f"{base_id}.p{n}"
            part_links = [(h, t) for h, t in links if h in part or (t and t in part)] if len(parts) > 1 else links
            sections.append(Section(section_id=sid, seq=len(sections), heading=heading, text=part,
                                    links=part_links))
    return sections


# ---------------------------------------------------------------- dates

_TITLE_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b")


def meeting_date(title: str, ctime: int, tz: ZoneInfo) -> date:
    """The date in the title (e.g. 'Daily 12/1/26'), otherwise the creation date in local time."""
    m = _TITLE_DATE.search(title or "")
    if m:
        month, day, year = map(int, m.groups())
        year += 2000 if year < 100 else 0
        try:
            return date(year, month, day)
        except ValueError:
            pass
    return datetime.fromtimestamp(ctime or 0, tz).date()


# ---------------------------------------------------------------- people

_ONE_ON_ONE = r"(?:one[\s\-]*(?:on|one|to)[\s\-]*one|1\s*(?:[:/\-]|on)\s*1|1on1)"
_FORWARD = re.compile(rf"^\s*(?P<name>[A-Za-z][A-Za-z'.\- ]{{0,40}}?)[\s\-–—:,(]*\b{_ONE_ON_ONE}(?![\w])", re.I)
_REVERSE = re.compile(rf"^\s*{_ONE_ON_ONE}\s*(?:with\b|w/|[\-–—:])\s*(?P<name>[A-Za-z][A-Za-z'.\- ]{{0,40}})", re.I)
_SPEAKER = re.compile(r"^([A-Z][A-Za-z'.\-]+(?: [A-Z][A-Za-z'.\-]+){0,2})\s+\(?\d{1,2}:\d{2}(?::\d{2})?\)?\s*$", re.M)
_NAME_WORD = re.compile(r"^[A-Za-z][A-Za-z'\-]*\.?$")
_FULL_NAME_TAG = re.compile(r"^[A-Z][a-z'\-]+(?: [A-Z][a-z'\-]+){1,2}$")
_NOT_NAMES = {"daily", "weekly", "monthly", "team", "product", "engineering", "the", "my", "our", "meeting", "notes",
              "note", "sync", "call", "check", "in", "with", "and", "general", "standup", "stand", "up", "review"}
_TRAILING = {"meeting", "sync", "call", "notes", "chat", "checkin", "check-in"}


def clean_name(raw: str) -> str | None:
    words = [w for w in re.split(r"\s+", raw.strip(" .-:,()")) if w]
    while words and words[-1].lower() in _TRAILING:
        words.pop()
    if not 1 <= len(words) <= 3 or not all(_NAME_WORD.match(w) for w in words):
        return None
    if any(w.lower().strip(".") in _NOT_NAMES for w in words):
        return None
    if all(w.islower() for w in words):
        words = [w.capitalize() for w in words]
    if not words[0][0].isupper():
        return None
    return " ".join(words)


def one_on_one_name(text: str) -> str | None:
    """'Sam 1:1', 'Priya One one One', '1:1 with Sam' -> the person's name."""
    for pattern in (_FORWARD, _REVERSE):
        m = pattern.match(text or "")
        if m:
            name = clean_name(m.group("name"))
            if name:
                return name
    return None


def is_one_on_one_text(text: str) -> bool:
    return bool(re.search(rf"\b{_ONE_ON_ONE}(?![\w])", text or "", re.I))


def speakers(text: str) -> set[str]:
    return set(_SPEAKER.findall(text or ""))


def tag_people(tags: list[str]) -> set[str]:
    return {t.strip() for t in tags if _FULL_NAME_TAG.match(t.strip())}


def find_people(sections: list[Section], title: str, notebook: str, tags: list[str]) -> None:
    """Pass 1: record reliable person signals on each section (modifies sections)."""
    note_level = set(tag_people(tags))
    title_name = one_on_one_name(title)
    in_one_on_one_book = is_one_on_one_text(notebook)
    if in_one_on_one_book and not title_name:
        # titles in a one-on-one notebook are the person, possibly with a date or '1:1' after it
        stripped = re.sub(rf"\b{_ONE_ON_ONE}(?![\w])|\d{{1,2}}/\d{{1,2}}(/\d{{2,4}})?", " ", title or "", flags=re.I)
        title_name = clean_name(stripped)
    if title_name:
        note_level.add(title_name)
    for s in sections:
        s.people |= note_level
        name = one_on_one_name(s.heading)
        if name:
            s.people.add(name)
        s.people |= speakers(s.text)
        s.one_on_one = bool(in_one_on_one_book or title_name and is_one_on_one_text(title) or name)
        if in_one_on_one_book or (title_name and is_one_on_one_text(title)):
            s.one_on_one = True


def mention_pattern(known: set[str]) -> re.Pattern | None:
    names = sorted({n for n in known if len(n) >= 3}, key=len, reverse=True)
    if not names:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b")


def mentioned_people(text: str, pattern: re.Pattern | None) -> set[str]:
    return set(pattern.findall(text)) if pattern else set()


def without_owner(names: set[str], owner_names: set[str]) -> set[str]:
    owners = {o.lower() for o in owner_names}
    return {n for n in names if n.lower() not in owners}


# ---------------------------------------------------------------- links and checklist items

_BARE_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


_TRACKING = re.compile(r"^(utm_[a-z]+|fbclid|gclid|dclid|msclkid|mc_cid|mc_eid|igshid|si|ref_src|_hsenc|_hsmkt)$", re.I)


def normalize_url(url: str) -> str:
    """One spelling per page, so a link is fetched and summarized once wherever it appears: lower-case scheme and
    host, no default port, no #fragment (the server sends the same page), no tracking parameters, no trailing slash."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    url = (url or "").strip()
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        port = p.port
    except ValueError:
        return url
    if p.scheme.lower() not in ("http", "https") or not host:
        return url
    scheme = p.scheme.lower()
    netloc = host + (f":{port}" if port and not (scheme == "http" and port == 80 or scheme == "https" and port == 443) else "")
    if p.username:
        netloc = f"{p.username}{':' + p.password if p.password else ''}@{netloc}"
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)])
    path = p.path.rstrip("/") if len(p.path) > 1 else ""
    return urlunsplit((scheme, netloc, path, query, ""))


def section_links(section: Section) -> list[tuple[str, str]]:
    """Links from anchors plus bare URLs in the text, de-duplicated (by normalize_url), http(s) only."""
    found = {}
    for href, text in section.links:
        if href and href.lower().startswith(("http://", "https://")):
            found.setdefault(normalize_url(href), text)
    for url in _BARE_URL.findall(section.text):
        found.setdefault(normalize_url(url.rstrip(".,;:")), "")
    return list(found.items())


_CHECK = re.compile(r"^\s*(?:- )?\[( |x)\]\s*(.*)$", re.M)
_BOX = re.compile(r"\[( |x)\]")


def checklist_items(text: str) -> list[tuple[bool, str]]:
    """[(done, text)] for checklist lines.

    The usual form is a checkbox at the start of a line ("[ ] Call Sam"). A checkbox line with no text takes the
    text of the next line. A checkbox after the text ("Call Sam [ ]", "Asked[x]") applies to the text before it.
    Checkboxes with no text at all (empty boxes the editor leaves behind) are skipped.
    """
    items = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = _CHECK.match(line)
        if m:
            body = m.group(2).strip()
            if not body and i + 1 < len(lines) and not _BOX.search(lines[i + 1]):
                body = lines[i + 1].strip()
            # a second box later on the same line starts another item
            parts = _BOX.split(body)
            done = m.group(1) == "x"
            body = parts[0].strip()
            if body:
                items.append((done, body))
            for j in range(1, len(parts) - 1, 2):
                if parts[j + 1].strip():
                    items.append((parts[j] == "x", parts[j + 1].strip()))
            continue
        boxes = list(_BOX.finditer(line))
        if not boxes:
            continue
        start = 0
        for b in boxes:
            before = line[start:b.start()].strip().removeprefix("- ").strip()
            if before:
                items.append((b.group(1) == "x", before))
            start = b.end()
    return items
