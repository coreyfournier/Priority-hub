"""Deterministic summaries of catalog nodes, filled from their attributes (no model): what search matches and what an
agent reads first. A clause whose value is empty is left out. Anything inferred or only seen in telemetry says so:
Inference and Observed are never presented as fact."""
from __future__ import annotations

from dataclasses import dataclass

TRANSPORT_LIST = 12  # names listed in a clause before "and N more"


@dataclass
class Context:
    project: str
    manifest: dict
    nodes: dict
    by_from: dict
    by_to: dict
    areas: list


def _src(n: dict) -> str:
    if not n.get("source_file"):
        return ""
    return n["source_file"] + (f":{n['source_line']}" if n.get("source_line") else "")


def _names(items, limit=TRANSPORT_LIST) -> str:
    items = list(dict.fromkeys(i for i in items if i))
    more = len(items) - limit
    return ", ".join(items[:limit]) + (f" and {more} more" if more > 0 else "")


def how(e: dict) -> str:
    """How an edge is known, in words."""
    r = e.get("resolution") or "Exact"
    if r == "Inference":
        c = e.get("confidence")
        return f"inferred{f', confidence {c}' if c is not None else ''}"
    if r == "Observed":
        return f"observed in telemetry{f' ({e['environment']})' if e.get('environment') else ''}"
    return e.get("evidence") or "from source"


def short(id_: str) -> str:
    return id_.split(":", 1)[1] if id_.startswith(("topic:", "queue:", "service:", "setting:")) else id_


def entry_label(id_: str, nodes: dict) -> str:
    n = nodes.get(id_)
    if n and n["kind"] == "endpoint":
        return n["name"]
    if n and n["kind"] == "entry":
        return n["name"]
    return id_


def owners_for(path: str | None, areas: list) -> dict | None:
    """The most specific ownership area for a path: the longest area path that is a whole-segment prefix, else /."""
    best, best_len = None, -1
    p = "/" + (path or "").strip("/")
    for a in areas:
        ap = "/" + a["path"].strip("/")
        if (ap == "/" or p == ap or p.startswith(ap.rstrip("/") + "/")) and len(ap) > best_len:
            best, best_len = a, len(ap)
    return best


def owner_text(a: dict | None) -> str:
    if not a:
        return ""
    people = ", ".join(f"{c.get('displayName') or c.get('personKey')} ({round((c.get('share') or 0) * 100)}%)"
                       for c in a["candidates"][:3])
    owners = ", ".join(a["codeowners"])
    return (f"Owners ({a['path']}, {a['confidence'] or 'unknown'} confidence): "
            + "; ".join(x for x in (f"CODEOWNERS {owners}" if owners else "", people) if x) + ".")


def summary(n: dict, c: Context) -> str:
    fn = KINDS.get(n["kind"])
    text = fn(n, c) if fn else f"{n['kind'].capitalize()} {n['name']} in {c.project}."
    return " ".join(text.split())


def _service(n, c):
    m, a = c.manifest, n["attrs"]
    count = lambda kind: sum(1 for x in c.nodes.values() if x["kind"] == kind)
    out = [e for e in c.by_from.get(n["id"], [])]
    consumes = [short(e["to_id"]) for e in out if e["type"] == "CONSUMES_FROM"]
    produces = [short(e["to_id"]) for e in out if e["type"] == "PRODUCES_TO"]
    root = owners_for("/", c.areas)
    return (f"Service {n['name']} (project {c.project}; {m.get('provider') or 'unknown host'} {m.get('remoteUrl') or ''}, "
            f"branch {m.get('branch') or '?'}, commit {(m.get('commit') or '')[:7] or 'none'}). {n['description']} "
            f"Declares {count('table')} tables, {count('endpoint')} endpoints, {count('event')} events."
            + (f" Consumes {_names(consumes)}." if consumes else "") + (f" Produces to {_names(produces)}." if produces else "")
            + (f" Vertical {a['vertical']}." if a.get("vertical") else "") + (" " + owner_text(root) if root else ""))


def _access(n, c, verb):
    rows = [e for e in c.by_to.get(n["id"], []) if e["type"] == verb]
    return "; ".join(f"{entry_label(e['from_id'], c.nodes)} via {e['props'].get('operation') or verb.lower()} ({how(e)})"
                     for e in rows[:15])


def _table(n, c):
    a = n["attrs"]
    fields = ", ".join(f"{f['name']} {f.get('dataType') or ''}{'?' if f.get('nullable') else ''}"
                       f"{' [PII]' if f.get('pii') else ''}" for f in a.get("fields", [])[:40])
    w, r = _access(n, c, "WRITES"), _access(n, c, "READS")
    return (f"Table {a.get('schema') or 'dbo'}.{n['name']} in {a.get('serviceName') or c.project} ({_src(n)}). "
            f"{n['description']} " + (f"Fields: {fields}. " if fields else "") + (f"Written by: {w}. " if w else "")
            + (f"Read by: {r}." if r else ""))


def _field(n, c):
    a = n["attrs"]
    return (f"Field {a.get('tableName')}.{n['name']} ({a.get('dataType') or '?'}{', PII' if a.get('pii') else ''}) in "
            f"{c.project}. {n['description']}")


def _endpoint(n, c):
    out = c.by_from.get(n["id"], [])
    writes = _names(short(e["to_id"]) for e in out if e["type"] == "WRITES")
    reads = _names(short(e["to_id"]) for e in out if e["type"] == "READS")
    exposes = _names(c.nodes.get(e["to_id"], {}).get("name", e["to_id"]) for e in out if e["type"] == "EXPOSES")
    return (f"{n['name']} in {c.project} ({_src(n)}). {n['description']} " + (f"Writes {writes}. " if writes else "")
            + (f"Reads {reads}. " if reads else "") + (f"Returns or accepts fields: {exposes}." if exposes else ""))


def _event(n, c):
    a = n["attrs"]
    fields = ", ".join(f"{f['name']} {f.get('dataType') or ''}" for f in a.get("fields", [])[:30])
    on = _names(f"{short(e['to_id'])} ({how(e)})" for e in c.by_from.get(n["id"], []) if e["type"] == "CARRIED_ON")
    by = _names(e["props"].get("consumer") or short(e["from_id"]) for e in c.by_to.get(n["id"], [])
                if e["type"] == "CONSUMES_CONTRACT")
    return (f"Event {n['name']} ({a.get('clrNamespace') or ''}) in {c.project} ({_src(n)}), {len(a.get('fields', []))} fields"
            + (f": {fields}" if fields else "") + f". {n['description']} " + (f"Carried on {on}. " if on else "")
            + (f"Consumed by {by}." if by else ""))


def _consumer(n, c):
    a = n["attrs"]
    edges = [e for e in c.by_from.get(f"service:{c.project}", []) if e["props"].get("consumer") == n["id"]]
    consumes = "; ".join(f"{e['props'].get('entity') or 'topic'} {short(e['to_id'])}"
                         + (f" subscription {e['props']['subscription']}" if e["props"].get("subscription") else
                            f" (subscription unresolved: {e['props'].get('subscriptionReason') or e['props'].get('subscriptionSetting') or 'unknown'})"
                            if e["type"] == "CONSUMES_FROM" else "") + f" ({how(e)})" for e in edges)
    entry = next((x for x in c.nodes.values() if x["kind"] == "entry" and x["source_file"] == n["source_file"]
                  and a.get("method") == f"{x['attrs'].get('entryClass')}.{x['attrs'].get('entryMethod')}"), None)
    writes = _names(short(e["to_id"]) for e in c.by_from.get(entry["id"], []) if e["type"] == "WRITES") if entry else ""
    reads = _names(short(e["to_id"]) for e in c.by_from.get(entry["id"], []) if e["type"] == "READS") if entry else ""
    purpose = a.get("purpose") or "UNDOCUMENTED (no purpose comment)"
    return (f"Consumer {n['id']} ({a.get('consumerKind') or 'consumer'}) in {c.project}"
            + (f", {a['method']}" if a.get("method") else "") + f" at {_src(n)}. " + (f"Consumes {consumes}. " if consumes else "")
            + f"Purpose: {purpose}. " + (f"Writes {writes}. " if writes else "") + (f"Reads {reads}. " if reads else "")
            + owner_text(owners_for(n["source_file"], c.areas)))


def _entry(n, c):
    out = c.by_from.get(n["id"], [])
    w = _names(f"{short(e['to_id'])} ({how(e)})" for e in out if e["type"] == "WRITES")
    r = _names(f"{short(e['to_id'])} ({how(e)})" for e in out if e["type"] == "READS")
    return (f"Entry point {n['name']} in {c.project} ({n['source_file'] or ''}). " + (f"Writes {w}. " if w else "")
            + (f"Reads {r}." if r else ""))


def _cosmos(n, c):
    a = n["attrs"]
    w, r = _access(n, c, "WRITES"), _access(n, c, "READS")
    return (f"Cosmos container {a.get('container') or n['name']} (database {a.get('database') or '?'}) of {c.project}. "
            + (f"Written by: {w}. " if w else "") + (f"Read by: {r}." if r else ""))


def _transport_decl(n, c):
    return f"{n['kind'].capitalize()} {n['name']} as {c.project} declares it."


def _label(n, c):
    a = n["attrs"]
    how_set = ", ".join(a.get("mechanisms") or []) or "mechanism unknown"
    what = "the message type's name" if a.get("perMessageType") else n["name"]
    return f"Message label {what}, set in {c.project} ({how_set})."


def _plain(label):
    return lambda n, c: f"{label} {n['name']} in {c.project}. {n['description']}"


KINDS = {"service": _service, "table": _table, "field": _field, "endpoint": _endpoint, "event": _event,
         "consumer": _consumer, "entry": _entry, "cosmos": _cosmos, "topic": _transport_decl, "queue": _transport_decl,
         "azure": _plain("Azure resource"), "dependency": _plain("Dependency on"), "setting": _plain("Setting"),
         "datastore": _plain("Data store"), "label": _label}


def rollup(c: Context) -> dict:
    """One node per project for "which ... lack ..." questions: undocumented consumers, unresolved settings, stale
    transports."""
    undocumented = sorted(n["id"] for n in c.nodes.values() if n["kind"] == "consumer" and not n["attrs"].get("documented"))
    unresolved = sorted({f"{e['to_id'].split(':', 1)[1]} ({e['props'].get('reason') or 'unresolved'})"
                         for es in c.by_from.values() for e in es if e["to_id"].startswith("setting:")})
    stale = sorted(n["name"] for n in c.nodes.values() if n["kind"] in ("topic", "queue") and n["attrs"].get("stale"))
    text = (f"Catalog gaps in {c.project}. Undocumented consumers ({len(undocumented)}): {_names(undocumented, 50) or 'none'}. "
            f"Unresolved settings ({len(unresolved)}): {_names(unresolved, 50) or 'none'}. "
            f"Stale transports ({len(stale)}): {_names(stale, 50) or 'none'}.")
    return {"id": f"rollup:{c.project}", "kind": "rollup", "project": c.project, "name": f"{c.project} gaps",
            "description": "", "attrs": {"undocumented": undocumented, "unresolved": unresolved, "stale": stale},
            "source_file": None, "source_line": None, "url": "", "summary": text}


def _subscription(s: dict) -> str:
    f = f"; filter {s['filter']}" if s.get("filter") and not s["filter"].startswith("unknown") else ""
    return f"{s.get('environment') or '?'}/{s.get('name') or '?'} ({s.get('status') or '?'}{f})"


def _labels(a: dict) -> str:
    """What the topic's producers label their messages with, and where no subscription takes them."""
    got, g = a.get("labels") or [], a.get("labelGaps") or {}
    if not got:
        return ""
    def one(x):
        what = "a header named Subject or Label only" if x["mechanism"] == "header-only" else (
            "the message type's name" if x["label"] == "*" else x["label"])
        return f"{what} ({x['project']}{', ' + x['mechanism'] if x['mechanism'] and x['mechanism'] != 'header-only' else ''})"
    text = (f"Labels set by the projects that produce to it (the crawler records labels per project, not per topic): "
            f"{_names(dict.fromkeys(map(one, got)))}. ")
    if g.get("unaccepted"):
        text += "Labels no subscription accepts: " + "; ".join(f"{env}: {', '.join(v)}" for env, v in g["unaccepted"].items()) + ". "
    if g.get("unreadable"):
        text += ("Label check not possible in " + "; ".join(f"{env} (filters it can't read: {', '.join(v)})"
                                                         for env, v in g["unreadable"].items()) + ". ")
    if h := g.get("headerOnly"):
        text += (f"Header-only label from {', '.join(h['projects'])}: subscriptions filtering on sys.Label never see it "
                 f"({', '.join(h['subscriptions'])}). ")
    return text


def transport(t: dict, edges: list[dict], events: dict) -> str:
    a = t["attrs"]
    declared = [e for e in edges if e["type"] == "CONSUMES_FROM" and e["resolution"] != "Observed" and e["to_id"] == t["id"]]
    observed = [e for e in edges if e["type"] == "CONSUMES_FROM" and e["resolution"] == "Observed" and e["to_id"] == t["id"]]
    producers = [e for e in edges if e["type"] == "PRODUCES_TO" and e["to_id"] == t["id"]]
    carried = [e for e in edges if e["type"] == "CARRIED_ON" and e["to_id"] == t["id"]]
    used = {e["props"].get("subscription") for e in declared if e["props"].get("subscription")}
    subs = a.get("subscriptions") or []
    lonely = [s["name"] for s in subs if s.get("name") not in used]
    dc = "; ".join(f"{e['props'].get('consumer') or short(e['from_id'])} via subscription "
                   f"{e['props'].get('subscription') or 'unresolved setting ' + str(e['props'].get('subscriptionSetting') or '')}"
                   f" — purpose: {e['props'].get('purpose') or 'undocumented'} ({how(e)})" for e in declared)
    oc = "; ".join(f"{e['project'] if 'project' in e else short(e['from_id'])} ({e.get('environment') or '?'}, subscription "
                   f"{e['props'].get('subscription') or '?'}, last seen {e['props'].get('lastSeen') or '?'})" for e in observed)
    text = (f"{t['kind'].capitalize()} {t['name']} ({a.get('namespace') or 'namespace unknown'}; environments "
            f"{', '.join(a.get('environments') or []) or 'unknown'}; stale: {'yes' if a.get('stale') else 'no'}). "
            f"Declared in: {', '.join(a.get('projects') or [])}. "
            + (f"Declared consumers: {dc}. " if dc else "No declared consumers. ")
            + (f"Observed consumers (telemetry, sampled): {oc}. " if oc else "")
            + (f"Producers: {_names(short(e['from_id']) + ' (' + how(e) + ')' for e in producers)}. " if producers else "")
            + (f"Azure subscriptions: {_names(map(_subscription, subs))}. " if subs else "")
            + (f"Subscriptions with no declared consumer: {_names(lonely)}. " if lonely else "")
            + _labels(a)
            + (f"Events carried: {_names(events.get(e['from_id'], e['from_id']) + ' (' + how(e) + ')' for e in carried)}." if carried else ""))
    return " ".join(text.split())


def change(project: str, key: str, date: str, delta: dict, markdown: str) -> dict:
    s = delta.get("summary") or {}
    nodes, rels = s.get("nodes") or s, s.get("relationships") or {}
    count = lambda d, k: d.get(k) if isinstance(d.get(k), int) else len(d.get(k) or [])
    first = delta.get("fromCommit") is None
    head = (f"{project} {(delta.get('fromCommit') or 'initial')[:7]}→{(delta.get('toCommit') or 'no commit')[:7]}: "
            f"{count(nodes, 'added')} added, {count(nodes, 'removed')} removed, {count(nodes, 'changed')} changed; "
            f"relationships +{count(rels, 'added')} −{count(rels, 'removed')} ~{count(rels, 'changed')}.")
    ids = []
    for section in ("nodes", "relationships"):
        for verb in ("added", "removed", "changed"):
            for x in (delta.get(section) or {}).get(verb, []) if isinstance(delta.get(section), dict) else []:
                ids.append(str(x.get("id") or x.get("key") or x) if isinstance(x, dict) else str(x))
    body = ("Initial catalog: counts only." if first else (markdown or "").strip())[:20000]
    kinds = sorted({str(x.get("kind")) for section in ("nodes",) for verb in ("added", "removed", "changed")
                    for x in ((delta.get(section) or {}).get(verb, []) if isinstance(delta.get(section), dict) else [])
                    if isinstance(x, dict) and x.get("kind")})
    return {"key": key, "project": project, "from_commit": delta.get("fromCommit") or "",
            "to_commit": delta.get("toCommit") or "", "date": date, "kinds": kinds,
            "summary": head + ("" if first else " " + " ".join(ids[:400])), "body": body}
