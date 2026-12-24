"""Service Bus labels: which labels each topic subscription accepts (read from its filter rules), which labels the
projects that produce to a topic set (the crawler's SETS_LABEL relationships), and where the two don't meet.

A subscription's rules come from Azure (the crawler's --rules): rules absent means unknown, [] means Azure reported
none, and a subscription with no rules receives nothing. A message is copied to a subscription when any of its rules
matches, so what a subscription accepts is the union of its rules.

acceptsLabels is ["*"] (any label: a TrueFilter or 1=1), a list of labels (sys.Label or sys.Subject equal to or IN
literals, or a correlation filter on the label), [] (nothing), or "unknown" (any other SQL, or rules not pulled).
"""
from __future__ import annotations

import re

ANY = "*"
UNKNOWN = "unknown"
_LABEL = r"sys\.(?:label|subject)"
_LIT = r"'((?:[^']|'')*)'"
_EQ = re.compile(rf"^{_LABEL}\s*=\s*{_LIT}$", re.I)
_IN = re.compile(rf"^{_LABEL}\s+IN\s*\(\s*({_LIT}(?:\s*,\s*{_LIT})*)\s*\)$", re.I)
_OR = re.compile(r"\s+OR\s+", re.I)


def _unquote(s: str) -> str:
    return s.replace("''", "'")


def _strip(sql: str) -> str:
    sql = " ".join(sql.split())
    while sql.startswith("(") and sql.endswith(")") and sql.count("(") == 1:
        sql = sql[1:-1].strip()
    return sql


def _sql(sql: str):
    """The labels a SQL filter accepts: ANY, a set, or None when it can't be read."""
    s = _strip(sql or "")
    if re.fullmatch(r"1\s*=\s*1", s):
        return ANY
    if re.fullmatch(r"1\s*=\s*0", s):
        return set()
    out = set()
    for part in _OR.split(s):
        part = _strip(part)
        if m := _EQ.match(part):
            out.add(_unquote(m.group(1)))
        elif m := _IN.match(part):
            out |= {_unquote(x) for x in re.findall(_LIT, m.group(1))}
        else:
            return None
    return out


def _correlation_label(cf: dict):
    for k, v in (cf or {}).items():
        if k.lower() in ("label", "subject") and isinstance(v, str) and v:
            return v
    return None


def rule(r: dict) -> tuple:
    """One rule as (accepts, filters on the label, words): accepts is ANY, a set of labels, or None (unreadable)."""
    kind = str(r.get("filterType") or "")
    k = kind.lower()
    if "true" in k:
        return ANY, False, "TrueFilter"
    if "false" in k:
        return set(), False, "FalseFilter"
    if "correlation" in k:
        cf = r.get("correlationFilter") or {}
        label = _correlation_label(cf)
        words = "CorrelationFilter " + ", ".join(f"{a}={b}" for a, b in cf.items() if b not in (None, "", {}, []))
        return ({label} if label else None), bool(label), words.strip()
    sql = str(r.get("sqlExpression") or "")
    return _sql(sql), bool(re.search(_LABEL, sql, re.I)), f"{kind or 'SqlFilter'} {' '.join(sql.split())}".strip()


def subscription(s: dict) -> dict:
    """The subscription with its filter in words, acceptsLabels and filtersOnLabel added (rules kept as they came)."""
    rules = s.get("rules")
    if rules is None:
        return {**s, "filter": "unknown (rules not pulled)", "acceptsLabels": UNKNOWN, "filtersOnLabel": False}
    if not rules:
        return {**s, "filter": "no rules (receives nothing)", "acceptsLabels": [], "filtersOnLabel": False}
    read = [rule(r) for r in rules if isinstance(r, dict)]
    accepts: set | str = set()
    for a, _, _ in read:
        if a == ANY:
            accepts = ANY
            break
        if a is None:
            accepts = UNKNOWN
        elif accepts != UNKNOWN:
            accepts |= a
    return {**s, "filter": "; ".join(w for _, _, w in read),
            "acceptsLabels": [ANY] if accepts == ANY else (UNKNOWN if accepts == UNKNOWN else sorted(accepts)),
            "filtersOnLabel": any(on for _, on, _ in read)}


def produced(label_edges: list[dict], producers: set[str], carried: list[str]) -> list[dict]:
    """The labels set by the projects that produce to a topic: [{label, project, mechanism, perMessageType,
    messageType}]. A label that is the message type's name becomes the names of the events the topic carries."""
    out = []
    for e in label_edges:
        if e["project"] not in producers:
            continue
        p = e.get("props") or {}
        base = {"project": e["project"], "mechanism": p.get("mechanism") or "", "messageType": p.get("messageType") or "",
                "perMessageType": bool(p.get("perMessageType"))}
        if base["perMessageType"]:
            names = [n for n in carried if not base["messageType"] or n == base["messageType"]]
            out += [{**base, "label": n} for n in names] or [{**base, "label": ANY}]
        else:
            out.append({**base, "label": e["to_id"].split(":", 1)[1] if ":" in e["to_id"] else e["to_id"]})
    return out


def gaps(subs: list[dict], labels: list[dict]) -> dict:
    """Per environment: labels no subscription accepts, environments where unreadable filters stop the check, and
    header-only labels on a topic where a subscription filters on sys.Label."""
    real = sorted({x["label"] for x in labels if x["mechanism"] != "header-only" and x["label"] != ANY})
    missing, unreadable = {}, {}
    for env in sorted({s.get("environment") or "?" for s in subs}):
        mine = [s for s in subs if (s.get("environment") or "?") == env]
        bad = [s.get("name") or "?" for s in mine if s.get("acceptsLabels") == UNKNOWN]
        if bad:
            unreadable[env] = bad
            continue
        accepted = set().union(*(set(s.get("acceptsLabels") or []) for s in mine)) if mine else set()
        if ANY not in accepted and (m := [x for x in real if x not in accepted]):
            missing[env] = m
    header = sorted({x["project"] for x in labels if x["mechanism"] == "header-only"})
    on_label = [f"{s.get('environment') or '?'}/{s.get('name') or '?'}" for s in subs if s.get("filtersOnLabel")]
    return {"unaccepted": missing, "unreadable": unreadable,
            "headerOnly": {"projects": header, "subscriptions": on_label} if header and on_label else {}}
