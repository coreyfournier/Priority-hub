"""Code search over the hub's published code snapshot: code.db (the repository catalog and files, repos/code_snapshot.py)
and its search index (repos/code_index.py).

Read-only: code.db is opened straight from the published volume; the index is copied into a private local folder
first (Tantivy can't open an index on a read-only mount).
"""
import json
import os
import re
import shutil
import threading
import urllib.parse
from pathlib import Path

from .core import QueryError
from .repos.code_index import TantivyCodeSearch
from .repos.code_snapshot import SqliteCodeSnapshot

CODE_DIR = Path(os.environ.get("HUB_PUBLISHED_DIR", "/hub-published")) / "code"
LOCAL_DIR = Path(os.environ.get("CODE_LOCAL_DIR", "/tmp/notesearch-code"))  # private copies of the search index
_lock = threading.RLock()  # _db() is called while the lock is held
_open = {"id": None, "conn": None, "search": None}


def _snapshot() -> str:
    try:
        return (CODE_DIR / "CURRENT").read_text().strip()
    except (FileNotFoundError, NotADirectoryError):
        raise QueryError("No code has been indexed yet. Allow repositories in Admin > Repositories.", 503)


def _refresh() -> None:
    """Open the current snapshot: its code.db, and a local copy of its search index (when it has one)."""
    snap = _snapshot()
    if _open["id"] == snap:
        return
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    code = SqliteCodeSnapshot(CODE_DIR / "snapshots" / snap / "code.db")
    search = None
    index = CODE_DIR / "snapshots" / snap / "index"
    if index.is_dir():
        local = LOCAL_DIR / snap
        if not local.exists():
            tmp = LOCAL_DIR / f".{snap}"
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(index, tmp)
            tmp.rename(local)
        search = TantivyCodeSearch(local)
    old = _open["conn"]
    _open.update(id=snap, conn=code, search=search)
    if old:
        old.close()
    for p in LOCAL_DIR.iterdir():  # earlier copies
        if p.name != snap:
            shutil.rmtree(p, ignore_errors=True)


def _db() -> SqliteCodeSnapshot:
    with _lock:
        _refresh()
        return _open["conn"]


def _search_index() -> TantivyCodeSearch:
    with _lock:
        _refresh()
        if _open["search"] is None:
            raise QueryError("The code search index is being built; try again in a few minutes.", 503)
        return _open["search"]


def _path_filter(path: str | None):
    """The path filter: a piece of the path, * matching anything (case-insensitive)."""
    if not path:
        return lambda p: True
    rx = re.compile(".*".join(re.escape(part) for part in path.strip().split("*")), re.I)
    return lambda p: rx.search(p) is not None


def _boundaries(text: str) -> set[int]:
    """Where words start and end inside identifiers: camelCase, PascalCase, snake_case, kebab-case, digits, and
    acronyms (XMLParser: XML | Parser). className is class + Name; EmployeeSsn is Employee + Ssn."""
    out = {0, len(text)}
    for i in range(1, len(text)):
        a, b = text[i - 1], text[i]
        if a.isalnum() != b.isalnum() or a.isdigit() != b.isdigit():
            out.add(i)
        elif a.islower() and b.isupper():
            out.add(i)
        elif a.isupper() and b.isupper() and i + 1 < len(text) and text[i + 1].islower():
            out.add(i)
    return out


def word_match(term: str, text: str) -> bool:
    """term is one or more whole words of an identifier in text (case-insensitive): SSN in EmployeeSsn, ssn_last4 or
    SSN, UserBy in getUserById; not SSN in className, which is class + Name."""
    t, low = term.lower(), text.lower()
    start = low.find(t)
    if start < 0:
        return False
    bounds = None
    while start >= 0:
        if bounds is None:
            bounds = _boundaries(text)
        if start in bounds and start + len(t) in bounds:
            return True
        start = low.find(t, start + 1)
    return False


def _whole_words(row: dict, terms: list[str]) -> bool:
    """Every term is a whole word somewhere in the file (or its path)."""
    return all(word_match(t, row["path"]) or word_match(t, row["content"]) for t in terms)


def _matching_files(user: int, terms: list[str], repos: list[str], path: str | None, language: str | None,
                    need: int, accept=None) -> list[dict]:
    """Up to need files that really contain every term (in the path or the content), best first. The index finds
    candidates by trigrams, which can come from different places in a file: each is confirmed here."""
    search, code = _search_index(), _db()
    lowered = [t.lower() for t in terms]
    in_path = _path_filter(path)
    out, offset, batch = [], 0, max(need * 3, 60)
    while len(out) < need and offset < 5000:
        candidates = search.candidates(user, terms, repos, language, batch, offset)
        files = code.files_by_ids(user, [i for i, _ in candidates])
        for file_id, score in candidates:
            f = files.get(file_id)  # gone since the index was published
            if not f or not in_path(f["path"]):
                continue
            text, where = f["content"].lower(), f["path"].lower()
            if all(t in text or t in where for t in lowered) and (accept is None or accept(f)):
                out.append({**f, "score": score})
                if len(out) >= need:
                    break
        if len(candidates) < batch:
            break
        offset += batch
    return out


def _repo_dict(r) -> dict:
    d = dict(r)
    d["aliases"] = json.loads(d.get("aliases") or "[]")
    d["external"] = json.loads(d.get("external") or "{}")
    label = d["aliases"][0] if d["aliases"] else d["name"]
    d["label"] = f"{label} {d['version']}".strip() if d.get("version") else label
    return d


def repos(include_hidden: bool = False, *, user: int) -> list[dict]:
    """The user's catalog: searchable repositories (all when include_hidden), with what they said about them."""
    with _lock:
        rows = _db().repos(user)
    out = []
    for r in map(_repo_dict, rows):
        if not include_hidden and not r["searchable"]:
            continue
        out.append({k: r[k] for k in ("key", "label", "full_name", "host", "aliases", "description", "project",
                                      "version", "status", "same_as", "branch", "default_branch", "web_url",
                                      "indexed_commit", "files", "searchable", "index_code", "source_description")})
    return out


def _resolve(repo: str | None, user: int) -> list[str] | None:
    """Repository keys matching a name, alias, project or 'project version' (e.g. "transfer service v2")."""
    if not repo:
        return None
    want = repo.strip().lower()
    keys = []
    for r in repos(user=user):
        names = [r["key"], r["full_name"], r["full_name"].rsplit("/", 1)[-1], r["label"], *r["aliases"]]
        if r["project"]:
            names += [r["project"], f"{r['project']} {r['version']}".strip()]
        names = [n.lower() for n in names if n]
        if want in names or any(want in n for n in names):
            keys.append(r["key"])
    if not keys:
        raise QueryError(f"No searchable repository matches {repo!r}. list_repos shows the names and aliases.", 404)
    return keys


def _terms(query: str) -> list[str]:
    terms = [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', query or "")]
    return [t for t in terms if t.strip()]


MAX_GROUPS = 16  # alternatives one query may expand to: (a OR b) (c OR d) is 4


def _groups(query: str) -> list[list[str]]:
    """The query as alternatives, each a list of terms that must all be in a file: "(a OR b) c" -> [[a, c], [b, c]].
    Words side by side must all match and bind tighter than OR, as in SQL: "a b OR c" is (a AND b) OR c; parentheses
    group. Only OR in capitals is the operator (AND in capitals is allowed and changes nothing); "quoted text" is
    always literal, with \" for a quote and \\ for a backslash inside it: "say \"hi\"" finds say "hi". Brackets that
    are part of code stay in the term: print(x), foo(), list[0]."""
    tokens = []  # ("(", None) | (")", None) | ("or", None) | ("term", text)
    depth = 0
    for quoted, word in re.findall(r'"((?:[^"\\]|\\.)*)"|(\S+)', query or ""):
        if word == "":
            quoted = re.sub(r'\\(.)', r'\1', quoted)  # \" is a quote, \\ a backslash
            if quoted.strip():
                tokens.append(("term", quoted))
            continue
        if word in ("OR", "|"):
            tokens.append(("or", None)); continue
        if word == "AND":
            continue
        while word.startswith("(") and word.count("(") > word.count(")"):  # opens a group
            tokens.append(("(", None)); depth += 1; word = word[1:]
        closes = 0
        while word.endswith(")") and depth > 0 and word.count(")") > word.count("("):  # closes one
            closes += 1; depth -= 1; word = word[:-1]
        if word:
            tokens.append(("term", word))
        tokens += [(")", None)] * closes
    pos = 0

    def peek():
        return tokens[pos][0] if pos < len(tokens) else None

    def expr():  # alternatives: and_part (OR and_part)*
        nonlocal pos
        out = and_part()
        while peek() == "or":
            pos += 1
            out = out + and_part()
        return out

    def and_part():  # side by side: every alternative of each part combined with every one of the next
        nonlocal pos
        out = [[]]
        while peek() in ("term", "("):
            if peek() == "term":
                part = [[tokens[pos][1]]]; pos += 1
            else:
                pos += 1
                part = expr()
                if peek() != ")":
                    raise QueryError("A parenthesis is not closed: add a ) after the alternatives.")
                pos += 1
            out = [a + b for a in out for b in part]
            if len(out) > MAX_GROUPS:
                raise QueryError(f"That query has more than {MAX_GROUPS} combinations: use fewer ORs.")
        if out == [[]]:
            raise QueryError("OR needs words on both sides, e.g. TransferService OR PaymentService.")
        return out

    if not tokens:
        return []
    groups = expr()
    if pos < len(tokens):
        raise QueryError("A ) has no ( to close." if peek() == ")" else "OR needs words on both sides.")
    seen, out = set(), []
    for g in groups:
        key = tuple(sorted({t.lower() for t in g}))
        if key not in seen:
            seen.add(key); out.append(g)
    return out


def _file_url(r: dict, path: str, line: int | None) -> str:
    base = r.get("web_url") or ""
    commit = r.get("indexed_commit") or r.get("branch") or r.get("default_branch")
    if r["host"] == "github" and base:
        return f"{base}/blob/{commit}/{urllib.parse.quote(path)}" + (f"#L{line}" if line else "")
    if r["host"] == "ado" and base:
        q = {"path": "/" + path, "version": f"GC{commit}"}
        if line:
            q.update(line=line, lineEnd=line, lineStartColumn=1, lineEndColumn=200, lineStyle="plain")
        return f"{base}?{urllib.parse.urlencode(q)}"
    return base


FACET_FILES = 300  # facets count at most this many matching files ("300+")


def _facets(user: int, groups: list[list[str]], catalog: dict, path: str | None, words_only: bool = False) -> dict:
    """Matching files counted per repository and per language, most first, over every searchable repository and
    language (so another one can be picked): {"repo": [[key, label, files]], "language": [[name, files]],
    "capped": bool}. A file matching several alternatives counts once."""
    rows, seen = [], set()
    for terms in groups:
        long_terms = [t for t in terms if len(t) >= 3]
        short = [t.lower() for t in terms if len(t) < 3]
        for r in _matching_files(user, long_terms, list(catalog), path, None, FACET_FILES,
                                 (lambda f, lt=long_terms: _whole_words(f, lt)) if words_only else None):
            if r["id"] not in seen and not (short and not all(t in r["content"].lower() for t in short)):
                seen.add(r["id"]); rows.append(r)
    by_repo, by_lang = {}, {}
    for r in rows[:FACET_FILES]:
        by_repo[r["repo"]] = by_repo.get(r["repo"], 0) + 1
        if r["language"]:
            by_lang[r["language"]] = by_lang.get(r["language"], 0) + 1
    most = lambda d: sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))
    return {"repo": [[k, catalog[k]["label"], n] for k, n in most(by_repo)],
            "language": [[k, n] for k, n in most(by_lang)], "capped": len(rows) >= FACET_FILES}


def search(query: str, repo: str | None = None, path: str | None = None, language: str | None = None,
           limit: int = 20, context: int = 2, *, user: int, facets: bool = False, whole_words: bool = False) -> dict:
    """Files containing every term (case-insensitive; terms need 3+ characters), best first, with the matching
    lines. Files where each term is a whole word of an identifier (SSN in EmployeeSsn) come before files where it is
    only part of one (SSN in className), which are marked match: "partial"; whole_words leaves those out.
    OR and parentheses give alternatives (see _groups): a file matching any of them is found.
    facets: also {"facets": ...} (see _facets)."""
    groups = _groups(query)
    if not groups or any(not [t for t in g if len(t) >= 3] for g in groups):
        raise QueryError("Search for at least one word of 3 or more characters (e.g. a function or class name)"
                         + (" in each alternative." if len(groups) > 1 else "."))
    if len(groups) > 1:
        return _search_any(groups, repo, path, language, limit, context, user=user, facets=facets, whole_words=whole_words)
    terms = groups[0]
    long_terms = [t for t in terms if len(t) >= 3]
    limit = max(1, min(int(limit), 50))
    keys = _resolve(repo, user)
    catalog = {r["key"]: r for r in repos(user=user)}
    allowed = [k for k in (keys or catalog) if k in catalog]
    extra = {}
    if facets and catalog:
        with _lock:
            extra["facets"] = _facets(user, [terms], catalog, path, whole_words)
    if not allowed:
        return {"results": [], "total": 0, **extra}
    whole = lambda f: _whole_words(f, long_terms)
    with _lock:
        # whole-word files first, looked for on their own: files that only hold the term inside other words
        # (className for SSN) can be far more common and would crowd them out
        rows = _matching_files(user, long_terms, allowed, path, language, limit * 3, whole)
        for row in rows:
            row["whole"] = True
        if not whole_words and len(rows) < limit * 3:
            seen = {r["id"] for r in rows}
            rows += [{**r, "whole": False} for r in _matching_files(
                user, long_terms, allowed, path, language, limit * 3 - len(rows), lambda f: not whole(f))
                if r["id"] not in seen]
    lowered = [t.lower() for t in terms]
    results = []
    for row in rows:
        lines = row["content"].splitlines()
        if row["whole"]:  # the lines where a term is a whole word (not the className lines in a file with an ssn)
            hits = [i for i, line in enumerate(lines) if any(word_match(t, line) for t in long_terms)]
        else:
            hits = [i for i, line in enumerate(lines) if any(t in line.lower() for t in lowered)]
        if short := [t for t in lowered if len(t) < 3]:  # short terms are checked here, not by the index
            if not all(t in row["content"].lower() for t in short):
                continue
        text = row["content"].lower()
        in_path = [t for t in terms if t.lower() not in text]  # found in the file's path, not its text
        windows, last_end = [], -1
        if not hits:  # matched by its path only: the start of the file, so there is something to see
            windows.append({"start": 0, "end": min(len(lines), 2 * context + 1)})
        for i in hits:
            start, end = max(0, i - context), min(len(lines), i + context + 1)
            if start <= last_end and windows:
                windows[-1]["end"] = end
            else:
                windows.append({"start": start, "end": end})
            last_end = end
            if len(windows) >= 4:
                break
        r = catalog[row["repo"]]
        results.append({
            "repo": r["key"], "repo_label": r["label"], "project": r["project"], "version": r["version"],
            "status": r["status"], "path": row["path"], "language": row["language"],
            "url": _file_url(r, row["path"], hits[0] + 1 if hits else None),
            "matches": len(hits), "match": "word" if row["whole"] else "partial", "in_path": in_path,
            "snippets": [{"line": w["start"] + 1, "text": "\n".join(lines[w["start"]:w["end"]])} for w in windows],
        })
        if len(results) >= limit:
            break
    return {"results": results, "total": len(results), **extra}


def _search_any(groups: list[list[str]], repo, path, language, limit, context, *, user: int, facets: bool,
                whole_words: bool) -> dict:
    """search() for each alternative, merged: whole-word matches first, then the order the alternatives were written
    in; a file found by several shows the lines of all of them. Facets count each file once."""
    limit = max(1, min(int(limit), 50))
    found, order = {}, []  # (repo, path) -> result
    for n, terms in enumerate(groups):
        quote = lambda t: '"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"'  # each term searched as written
        for r in search(" ".join(quote(t) for t in terms), repo, path, language, limit, context,
                        user=user, whole_words=whole_words)["results"]:
            key = (r["repo"], r["path"])
            if key not in found:
                found[key] = {**r, "_rank": (r["match"] != "word", n, len(order))}
                order.append(key)
                continue
            have = found[key]  # found again: add the lines it shows that aren't there yet
            have["matches"] += r["matches"]
            if r["match"] == "word" and have["match"] != "word":
                have["match"], have["_rank"] = "word", (False, have["_rank"][1], have["_rank"][2])
            lines = {s["line"] for s in have["snippets"]}
            have["snippets"] = sorted(have["snippets"] + [s for s in r["snippets"] if s["line"] not in lines],
                                      key=lambda s: s["line"])[:6]
    results = sorted(found.values(), key=lambda r: r["_rank"])[:limit]
    for r in results:
        del r["_rank"]
    out = {"results": results, "total": len(results)}
    if facets:
        catalog = {r["key"]: r for r in repos(user=user)}
        if catalog:
            with _lock:
                out["facets"] = _facets(user, groups, catalog, path, whole_words)
    return out


def read_file(repo: str, path: str, start: int | None = None, end: int | None = None, *, user: int) -> dict:
    keys = _resolve(repo, user)
    with _lock:
        row = None
        for k in keys:
            row = _db().file(user, k, path.strip().lstrip("/"))
            if row:
                break
    if not row:
        raise QueryError(f"No file {path} in {repo}.", 404)
    lines = row["content"].splitlines()
    s = max(1, int(start or 1))
    e = min(len(lines), int(end or len(lines)))
    r = {x["key"]: x for x in repos(user=user)}[row["repo"]]
    return {"repo": r["key"], "repo_label": r["label"], "path": row["path"], "language": row["language"],
            "lines": len(lines), "start": s, "end": e, "text": "\n".join(lines[s - 1:e]),
            "url": _file_url(r, row["path"], s)}
