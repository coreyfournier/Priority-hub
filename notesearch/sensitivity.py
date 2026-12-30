"""Sensitive content: notes, chats and mail that shouldn't pop up on a shared screen (HR matters, layoffs, someone's
pay or health, legal disputes). Such a document is blurred in the web UI until you click to show it.

Two passes, so the model reads only a small share of everything:
1. Words (free): a document that has none of WORDS is never sensitive and never checked.
2. A small model (the enricher's "sensitivity" step) reads the passages around those words and says whether they are
   about a sensitive matter or only use the words in passing ("terminate the instance", "an alert fired").

Until the model has read a document with words, it counts as sensitive ("unchecked"): a wrong blur costs one click.
Your own marks (sensitive / not sensitive, kept by the hub) always win and are never checked again.

The enricher and the indexer both use excerpt(), so a verdict is used only for the text it was given (fp).
"""
import hashlib
import re

WORDS_VERSION = "3"  # change when WORDS, PROMPT or SKIPPED changes: every document is scanned and checked again
WORDS = re.compile(r"\b(?:" + "|".join([
    # people and HR
    r"hr", r"human resources", r"employee relations", r"people (?:team|partner)", r"hrbp",
    r"pip", r"performance (?:improvement plan|plan|review|issues?|concerns?|problems?|management)",
    r"disciplin\w*", r"written warning", r"final warning", r"misconduct",
    r"complain\w*", r"grievances?", r"(?:low|poor|weak|high|top|strong)[- ]?performers?", r"under-?perform\w*",
    r"perform(?:ance|ing) (?:poorly|badly|issues?|problems?)", r"not pulling (?:their|his|her) (?:own )?weight",
    r"skat(?:e|es|ing) by", r"slack(?:er|ers|ing)", r"lazy", r"incompeten\w*", r"toxic", r"attitude problem",
    r"behaviou?r(?:al)? (?:issues?|problems?)", r"reported (?:him|her|them )?to (?:hr|my manager|their manager|his manager|her manager)",
    r"(?:has|have|had) been reported", r"manag(?:e|ed|ing) (?:him|her|them) out", r"coaching plan", r"harass\w*", r"discriminat\w*", r"retaliat\w*", r"hostile",
    r"investigat\w*", r"whistle-?blow\w*", r"terminat\w*", r"let (?:him|her|them) go", r"letting (?:him|her|them) go",
    r"(?:was|got|be|being) fired", r"dismiss(?:al|ed)", r"resign\w*", r"notice period", r"exit interview",
    r"counter-?offers?", r"background check", r"demot\w*",
    # layoffs and reorganisation
    r"lay-?offs?", r"laid off", r"lay (?:off|people off|them off)", r"rif", r"reduction in force", r"downsiz\w*",
    r"headcount (?:cut|reduction)s?", r"restructur\w*", r"re-?org\w*", r"severance", r"redundanc\w*",
    r"job cuts?", r"position (?:eliminated|elimination)",
    # pay
    r"salar(?:y|ies)", r"compensation", r"comp (?:band|review|adjustment|increase|plan)s?", r"pay (?:raise|rise|cut|band|increase)s?",
    r"bonus(?:es)?", r"equity (?:grant|refresh)", r"stock grant", r"merit increase", r"promotions?", r"promoted",
    # health and personal
    r"medical", r"diagnos\w*", r"fmla", r"disabilit\w*", r"sick leave", r"medical leave", r"leave of absence",
    r"maternity", r"paternity", r"parental leave", r"mental health", r"therap(?:y|ist)", r"pregnan\w*",
    r"bereavement", r"divorce", r"rehab",
    # legal
    r"lawsuits?", r"litigation", r"legal hold", r"attorney", r"lawyers?", r"settlement agreement", r"subpoena",
    r"immigration", r"visa",
]) + r")\b", re.I)

CATEGORIES = {"hr": "HR / personnel", "layoffs": "Layoffs / reorg", "pay": "Pay", "health": "Health / personal",
              "legal": "Legal"}
WINDOW = 300        # characters kept on each side of a word
MAX_EXCERPT = 3500  # characters the model reads at most

# Credentials (tokens, keys, passwords, client ids) are found by their shape alone, with no model: a match blurs the
# document at once, whatever its kind and even with the model's check turned off. A change here needs a new
# CREDENTIALS_VERSION: every document is scanned again, and the model's verdicts stay.
CREDENTIALS_VERSION = "1"
CREDENTIALS = "credentials"  # the category, and the scan's mark in place of a fingerprint
_VALUE = r"[\"'`]?([A-Za-z0-9][A-Za-z0-9._~+/=-]{15,})"  # a token-like value: 16+ characters, no spaces or ${...}
_LABELLED = [
    # a label, then ":", "=" or "is", then the value ("Client ID: ...", "api_key = ...", "Bearer Token: ...")
    re.compile(r"\b(?:(?:bearer|access|refresh|id|auth|sas)[ _-]?token|token|api[ _-]?key|apikey|secret(?:[ _-]?key)?|"
               r"client[ _-]?(?:id|secret)|app(?:lication)?[ _-]?(?:id|secret)|subscription[ _-]?key|"
               r"account[ _-]?key|access[ _-]?key(?:[ _-]?id)?|private[ _-]?key|pat|personal access token)"
               r"[\"'`]?\s*(?:[:=]|=>|\bis\b)\s*" + _VALUE, re.I),
    re.compile(r"\bbearer\s+" + _VALUE, re.I),  # Authorization: Bearer ...
    re.compile(r"\b(?:password|passwd|pwd|passcode)[\"'`]?\s*(?:[:=]|\bis\b)\s*[\"'`]?(\S{6,})", re.I),
]
_KNOWN = re.compile("|".join([  # shapes that are credentials with no label
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY",
    r"\bgh[pousr]_[A-Za-z0-9]{30,}", r"\bgithub_pat_[A-Za-z0-9_]{30,}", r"\bglpat-[A-Za-z0-9_-]{20,}",
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}", r"\bxox[abposr]-[A-Za-z0-9-]{10,}",
    r"\bAIza[0-9A-Za-z_-]{35}", r"\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}",  # a JWT
    r"\b(?:AccountKey|SharedAccessKey)=[^;\s]{8,}", r"\bsig=[A-Za-z0-9%+/=]{20,}",
    r"\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s@/]{4,}@[\w.-]+",  # user:password@host in a link
]))
_PLACEHOLDER = re.compile(r"(?i).*(?:your|here|example|placeholder|redacted|xxxx|\*\*\*|<|>|\.\.\.).*")


def _real(value: str) -> bool:
    """Whether a labelled value looks like a real secret: letters and digits or symbols, not a word or placeholder."""
    v = value.strip("\"'`.,;:)]}")
    if len(set(v)) < 5 or _PLACEHOLDER.fullmatch(v):
        return False
    return bool(re.search(r"[A-Za-z]", v)) and bool(re.search(r"[^A-Za-z]", v))


def credentials(title: str, text: str) -> bool:
    """Whether the document holds a token, key, password or client id."""
    s = f"{title or ''}\n{text or ''}"
    return bool(_KNOWN.search(s)) or any(_real(m.group(1)) for pat in _LABELLED for m in pat.finditer(s))


# Work tracking and code are never checked (their words are about systems, not people): pull requests, work items and
# Claude artifacts. Your own marks still count on them.
SKIPPED_KINDS = {"pull_request", "work_item"}
SKIPPED_CONTAINERS = {"Claude artifact"}


def checked(category: str, container: str) -> bool:
    """Whether a document of this kind (documents.category) and container (documents.notebook) is checked at all."""
    return category not in SKIPPED_KINDS and container not in SKIPPED_CONTAINERS


def excerpt(title: str, text: str) -> str:
    """The passages around sensitive words (merged where they overlap), or "" when there are none."""
    title, text = title or "", text or ""
    spans = []
    for m in WORDS.finditer(text):
        a, b = max(0, m.start() - WINDOW), min(len(text), m.end() + WINDOW)
        if spans and a <= spans[-1][1]:
            spans[-1][1] = b
        else:
            spans.append([a, b])
    if not spans:  # only the title has the words: its beginning shows what it's about
        return " ".join(text[:2 * WINDOW].split()) or "(no text)" if WORDS.search(title) else ""
    parts, used = [], 0
    for a, b in spans:
        part = " ".join(text[a:b].split())
        parts.append(("… " if a else "") + part + (" …" if b < len(text) else ""))
        used += len(part)
        if used >= MAX_EXCERPT:
            break
    return "\n\n".join(parts)[:MAX_EXCERPT] if parts else ""


def fingerprint(title: str, ex: str) -> str:
    return hashlib.sha256(f"{WORDS_VERSION}|{title or ''}|{ex}".encode()).hexdigest()[:20]


# The model sorts the passages into one label; a 3B model does this far better than a yes/no "is it sensitive?"
# (tried on made-up examples: yes/no flagged almost every alert and design review, or let real HR notes through;
# labels got them all). A change to this, to WORDS or to which documents are checked needs a new WORDS_VERSION, so
# every document is checked again.
SYSTEM = "You sort work notes into one label. Answer with the label only."

PROMPT = """Labels:
- hr: a person's performance or behaviour, criticism of a person, a complaint or report about a person, discipline, or someone being fired or resigning
- layoffs: layoffs or job cuts
- pay: a person's salary, raise, bonus or promotion
- health: a person's health, medical leave or family situation
- legal: a lawsuit or legal dispute
- work: systems, code, alerts, bugs, tests, data, products, customers, plans, budgets or hiring

Title: {title}

Passages:
{excerpt}

Which one label fits these passages best? Answer with one word: hr, layoffs, pay, health, legal or work."""

_VERDICT = re.compile(r"\bSENSITIVE\b\W*(hr|layoffs?|pay|health|legal)?\s*[:\-–]?\s*(.*)", re.I)


# the category, when the model gave only a reason ("SENSITIVE: criticism of employee performance")
_GUESS = [("layoffs", re.compile(r"layoff|lay off|job cut|redundan|reorg|restructur|severance|reduction in force", re.I)),
          ("pay", re.compile(r"salar|pay\b|bonus|compensation|equity|promotion|raise", re.I)),
          ("health", re.compile(r"health|medical|illness|pregnan|leave|family|personal situation|bereave", re.I)),
          ("legal", re.compile(r"legal|lawsuit|litigation|attorney|settlement|immigration|visa", re.I)),
          ("hr", re.compile(r"perform|employee|staff|personnel|\bhr\b|complain|discipl|leadership|manag|team member|"
                            r"conduct|harass|investigat|fired|terminat|resign|criticis", re.I))]


def verdict(answer: str) -> tuple[bool, str, str]:
    """The model's answer -> (sensitive, category, reason). Its label (hr, layoffs, pay, health, legal or work) comes
    first; an older-style "SENSITIVE <category>: why" / "OK" is read too. Anything else counts as sensitive."""
    line = next((l.strip() for l in (answer or "").splitlines() if l.strip()), "")
    first = re.match(r"^\W*([a-z]+)\b\W*(.*)", line, re.I)
    if first:
        word = first.group(1).lower()
        word = "layoffs" if word in ("layoff", "layoffs") else word
        if word in CATEGORIES:
            return True, word, " ".join(first.group(2).split())[:160]
        if word in ("work", "ok"):
            return False, "", ""
    m = _VERDICT.search(line)
    if m:
        cat = (m.group(1) or "").lower()
        cat = "layoffs" if cat.startswith("layoff") else cat
        reason = " ".join(m.group(2).split())[:160]
        if cat not in CATEGORIES:
            cat = next((c for c, pat in _GUESS if pat.search(reason)), "unsure")
        return True, cat, reason
    if re.match(r"^\W*(no|none|not sensitive)\b", line, re.I):
        return False, "", ""
    return True, "unsure", "the check gave no clear answer"
