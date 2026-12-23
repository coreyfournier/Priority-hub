"""The code module in the search server: its MCP tools (list_repos, search_code, read_code_file) and REST routes
(/api/v1/repos, /api/v1/code/search, /api/v1/code/file)."""
from mcp.server.mcpserver import Context
from starlette.routing import Route

from .. import ServerContext
from . import search as codesearch


def register(mcp, tools: ServerContext) -> None:
    @mcp.tool()
    def list_repos(ctx: Context = None) -> str:
        """List the user's searchable code repositories: name, aliases (earlier or informal names), project, version
        (e.g. v1 vs v2), status (active, legacy, deprecated, archived), duplicates across GitHub and Azure DevOps, the
        indexed branch and the user's description. Use it to pick the right repository before search_code. When the
        user is in more than one organization, each repository says which one it belongs to."""
        rows = tools.call(codesearch.repos, user=tools.user(ctx))
        if not rows:
            return "No repositories are searchable yet."
        several = len({r["org"] for r in rows}) > 1
        lines = []
        for r in rows:
            bits = [f"- {r['label']} [{r['key']}]"] + ([f"organization: {r['org_name'] or r['org']}"] if several else [])
            if r["project"]:
                bits.append(f"project: {r['project']} {r['version']}".strip())
            if r["status"] != "active":
                bits.append(f"status: {r['status']}")
            if r["aliases"]:
                bits.append("aka: " + ", ".join(r["aliases"]))
            if r["same_as"]:
                bits.append(f"duplicate of {r['same_as']}")
            bits.append(f"branch: {r['branch'] or r['default_branch']}"
                        + (f", {r['files']} files indexed" if r["files"] else ", code not indexed"))
            line = " | ".join(bits)
            desc = r["description"] or r["source_description"]
            if desc:
                line += f"\n  {desc}"
            lines.append(line)
        return "\n".join(lines)

    @mcp.tool()
    def search_code(query: str, repo: str | None = None, path: str | None = None, language: str | None = None,
                    limit: int = 10, whole_words: bool = False, org: str | None = None, ctx: Context = None) -> str:
        """Search the indexed code of the user's repositories for files containing all the given terms (exact
        substrings, case-insensitive; each term needs 3+ characters; "quote phrases"; OR in capitals and parentheses
        for alternatives: "(TransferService OR PaymentService) Retry"). Good for identifiers, config keys,
        error messages and SQL. Returns files with matching lines and links. Files where each term is a whole word of an
        identifier (SSN in EmployeeSsn or ssn_last4) come first; files where it is only inside a word (SSN in className)
        are marked "partial match". A term also matches the file's path ("Transfer/TransferService" finds
        src/Transfer/TransferService.cs); such files say "Matched by the file path" and show the start of the file.

        Args:
            query: Terms that must all appear in a file, e.g. "TransferService FailOpen". Alternatives with OR (in
                capitals): "TransferService OR PaymentService"; words side by side bind tighter than OR, and
                parentheses group: "(TransferService OR PaymentService) FailOpen". Quote text to search it literally,
                OR and brackets included: "OR", "(legacy"; inside quotes write \\" for a quote and \\\\ for a backslash.
            repo: Optional repository: name, alias, project or "project v2" (see list_repos).
            path: Optional part of the file path, e.g. "src/Payments" or ".sql".
            language: Optional language, e.g. C#, TypeScript, Python, SQL.
            limit: Maximum number of files (1-50).
            whole_words: Only files where each term is a whole word of an identifier (leave out partial matches).
            org: Optional organization (name or id), when the user is in more than one.
        """
        r = tools.call(codesearch.search, query, repo, path, language, limit, user=tools.user(ctx),
                       whole_words=whole_words, org=org)
        if not r["results"]:
            return "No files matched. Try fewer terms, a different spelling of the identifier, or no repository filter."
        out = []
        for h in r["results"]:
            meta = ", ".join(x for x in (h["project"] and f"{h['project']} {h['version']}".strip(),
                                         h["status"] != "active" and h["status"], h["language"]) if x)
            out.append(f"## {h['repo_label']}: {h['path']}" + (f" ({meta})" if meta else "")
                       + ("\nMatched by the file path: " + ", ".join(h["in_path"]) if h.get("in_path") else "")
                       + (f"\n{h['matches']} matching line(s)" if h["matches"] or not h.get("in_path")
                          else " (not in the file's text; the start of the file is shown)")
                       + (" (partial match: inside a word)" if h.get("match") == "partial" else "")
                       + (f" | {h['url']}" if h["url"] else ""))
            for sn in h["snippets"]:
                numbered = "\n".join(f"{sn['line'] + i:>5}  {t}" for i, t in enumerate(sn["text"].split("\n")))
                out.append("```\n" + numbered + "\n```")
        return "\n".join(out)

    @mcp.tool()
    def read_code_file(repo: str, path: str, start_line: int | None = None, end_line: int | None = None,
                       org: str | None = None, ctx: Context = None) -> str:
        """Read a file (or a range of lines) from an indexed repository, e.g. after search_code.

        Args:
            repo: Repository name, alias or key (see list_repos).
            path: The file's path in the repository.
            start_line: Optional first line.
            end_line: Optional last line.
            org: Optional organization (name or id), when the repository is in more than one of the user's.
        """
        f = tools.call(codesearch.read_file, repo, path, start_line, end_line, user=tools.user(ctx), org=org)
        numbered = "\n".join(f"{f['start'] + i:>5}  {t}" for i, t in enumerate(f["text"].split("\n")))
        return (f"{f['repo_label']}: {f['path']} (lines {f['start']}-{f['end']} of {f['lines']}) | {f['url']}\n"
                f"```{(f['language'] or '').lower()}\n{numbered}\n```")


def routes(tools: ServerContext) -> list:
    def code_search(request):
        p = request.query_params
        return codesearch.search(p.get("q", ""), p.get("repo") or None, p.get("path") or None,
                                 p.get("language") or None, tools.int(p.get("limit"), "limit", 20),
                                 user=tools.request_user(request), facets=tools.flag(p.get("facets")),
                                 whole_words=tools.flag(p.get("words")), org=p.get("org") or None)

    def code_file(request):
        p = request.query_params
        return codesearch.read_file(p.get("repo", ""), p.get("path", ""), tools.int(p.get("start"), "start", None),
                                    tools.int(p.get("end"), "end", None), user=tools.request_user(request),
                                    org=p.get("org") or None)

    def repos(request):
        return {"repos": codesearch.repos(user=tools.request_user(request))}

    return [Route("/code/search", tools.json(code_search)),
            Route("/code/file", tools.json(code_file)),
            Route("/repos", tools.json(repos))]
