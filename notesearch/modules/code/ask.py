"""The code module's tools for Ask (notesearch/hub/ask.py), which call the search server's code routes as the person."""
from .. import AskTool


def _fmt(lines: list[str]) -> str:
    return "\n".join(lines) or "(nothing found)"


def _source(f: dict) -> dict:
    return {"type": "code", "repo": f["repo"], "repo_label": f["repo_label"], "path": f["path"], "url": f["url"],
            "title": f"{f['repo_label']}: {f['path']}"}


def search_code(get, label, a: dict):
    r = get("code/search", q=a.get("query", ""), repo=a.get("repo"), path=a.get("path"), language=a.get("language"),
            limit=8)
    lines = []
    for f in r.get("results", []):
        lab = label(_source(f))
        snip = "\n".join(f"      {sn['line']}: " + sn["text"].replace("\n", "\n      ") for sn in f["snippets"][:2])
        lines.append(f"[{lab}] {f['repo_label']}: {f['path']} ({f['language']})\n{snip[:1200]}")
    return _fmt(lines), f"{len(lines)} file(s) for “{a.get('query', '')}”"


def read_code_file(get, label, a: dict):
    f = get("code/file", repo=a.get("repo"), path=a.get("path"), start=a.get("start_line"), end=a.get("end_line"))
    lab = label(_source(f))
    return (f"[{lab}] {f['repo_label']}: {f['path']} lines {f['start']}-{f['end']} of {f['lines']}\n"
            f"{f['text'][:5500]}"), f"read {f['path']}"


def list_repos(get, label, a: dict):
    r = get("repos")
    lines = [f"- {x['label']} [{x['key']}] project {x['project']} {x['version']} status {x['status']}"
             f"{' aka ' + ', '.join(x['aliases']) if x['aliases'] else ''}: {x['description'] or x['source_description']}"
             for x in r.get("repos", [])]
    return _fmt(lines), f"{len(lines)} repositories"


TOOLS = {
    "search_code": AskTool("Search indexed code for files containing all terms (exact identifiers or text; OR in "
                           "capitals and parentheses for alternatives, e.g. (OrderService OR InvoiceService) retry). "
                           "args: query, repo (name/alias/project), path, language", search_code),
    "read_code_file": AskTool("Read a code file. args: repo, path, start_line, end_line", read_code_file),
    "list_repos": AskTool("The user's repositories with aliases, projects, versions and descriptions. args: none",
                          list_repos),
}
