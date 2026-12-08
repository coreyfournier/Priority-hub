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

WORDS_VERSION = "2"  # change when WORDS changes: the indexer scans every document again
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


SYSTEM = ("You check a person's work notes and messages for passages that would embarrass or hurt someone if they "
          "were seen on a shared screen during a meeting. Answer with one line only.")

PROMPT = """Title: {title}

Passages:
{excerpt}

Are these passages about any of these?
- hr: a named or identifiable person's performance problems or criticism of their work or leadership, discipline, a performance plan, a complaint, a report to HR, an investigation of a person, someone being fired or resigning
- layoffs: planned or possible layoffs, job cuts, or a reorganisation that affects people's jobs
- pay: a person's salary, raise, bonus, equity or promotion decision
- health: someone's health, medical leave, pregnancy or a family or personal situation
- legal: a lawsuit, legal dispute, settlement or immigration case
Ordinary work that only uses such words is not sensitive: an alert that fired, terminating a server, a code or design review, investigating a bug, a customer complaint about a product, a promotion in marketing, a background job.

Answer with exactly one line: OK if none apply, or SENSITIVE <category>: <a few words on why, without names>."""

_VERDICT = re.compile(r"\bSENSITIVE\b\W*(hr|layoffs?|pay|health|legal)?\s*[:\-–]?\s*(.*)", re.I)


# the category, when the model gave only a reason ("SENSITIVE: criticism of employee performance")
_GUESS = [("layoffs", re.compile(r"layoff|lay off|job cut|redundan|reorg|restructur|severance|reduction in force", re.I)),
          ("pay", re.compile(r"salar|pay\b|bonus|compensation|equity|promotion|raise", re.I)),
          ("health", re.compile(r"health|medical|illness|pregnan|leave|family|personal situation|bereave", re.I)),
          ("legal", re.compile(r"legal|lawsuit|litigation|attorney|settlement|immigration|visa", re.I)),
          ("hr", re.compile(r"perform|employee|staff|personnel|\bhr\b|complain|discipl|leadership|manag|team member|"
                            r"conduct|harass|investigat|fired|terminat|resign|criticis", re.I))]


def verdict(answer: str) -> tuple[bool, str, str]:
    """The model's one line -> (sensitive, category, reason). An answer that is neither counts as sensitive."""
    line = next((l.strip() for l in (answer or "").splitlines() if l.strip()), "")
    m = _VERDICT.search(line)
    if m:
        cat = (m.group(1) or "").lower()
        cat = "layoffs" if cat.startswith("layoff") else cat
        reason = " ".join(m.group(2).split())[:160]
        if cat not in CATEGORIES:
            cat = next((c for c, pat in _GUESS if pat.search(reason)), "unsure")
        return True, cat, reason
    if re.match(r"^\W*OK\b", line, re.I) or re.match(r"^\W*(no|none|not sensitive)\b", line, re.I):
        return False, "", ""
    return True, "unsure", "the check gave no clear answer"
