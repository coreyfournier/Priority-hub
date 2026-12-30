"""GitHub: pull requests and issues you are involved in (author, assignee, reviewer, commenter, mentioned), with
their latest comments. Each run first lists the repositories your token can see; pull requests, issues and code are
collected only from the ones chosen in Admin › Repositories.

Token: a fine-grained personal access token with read access to Issues, Pull requests and Metadata on the
repositories (or organizations) you want, or a classic token with the "repo" scope. If your organization uses SAML
single sign-on, authorize the token for it (Settings > Developer settings > tokens > Configure SSO).
For GitHub Enterprise Server set api_url to https://<host>/api/v3.
"""
import urllib.parse
from datetime import timedelta

from . import code
from .base import CollectError, HTTPError, http, parse_time, utc_now

MAX_SEARCH_RESULTS = 1000  # GitHub search returns at most 1,000 results per query


def run(ctx) -> None:
    s, sec = ctx.settings, ctx.secrets
    if not sec.get("token"):
        raise CollectError("set token (a GitHub personal access token) on the Admin page")
    api = (s.get("api_url") or "https://api.github.com").rstrip("/")
    headers = {"Authorization": f"Bearer {sec['token']}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    try:
        login = http("GET", f"{api}/user", headers=headers)["login"]
    except HTTPError as e:
        if e.code == 401:
            raise CollectError("GitHub rejected the token (expired or revoked?)")
        raise
    notes, problems = [], []
    found = None
    # step 1: list the repositories, so they can be chosen on the Admin page
    if s.get("discover_repos", True):
        try:
            found = _discover(ctx, api, headers)
            notes.append(f"{found} repositories found")
        except CollectError as e:
            problems.append(f"listing repositories failed: {e}")
    # step 2: pull requests and issues, from the chosen repositories only
    keys, newly = code.chosen(ctx)
    if keys is not None and not keys:
        ctx.note = _nothing_found(ctx, s) if found == 0 else code.waiting_note(found)
        if problems:
            raise CollectError("; ".join(problems))
        return
    kinds = [k for k, on in (("pr", s.get("pull_requests", True)), ("issue", s.get("issues", True))) if on]
    orgs = s.get("orgs") or [""]
    latest = ctx.since("updated")
    # a repository chosen since the last run gets its history too
    since = utc_now() - timedelta(days=int(s.get("days_back", 90))) if newly else latest
    names = _Names(ctx, api, headers)
    for kind in kinds:
        for org in orgs:
            q = f"involves:{login} is:{kind} updated:>={since.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            if org:
                q += f" org:{org}"
            if s.get("extra_query"):
                q += f" {s['extra_query']}"
            for item in _search(api, headers, q):
                latest = max(latest, parse_time(item["updated_at"]))
                if keys is not None and _repo_key(item).lower() not in keys:
                    continue  # not chosen
                _emit(ctx, api, headers, item, kind, int(s.get("max_comments", 20)), names, login)
    ctx.set_cursor("updated", latest)
    code.remember_chosen(ctx, keys)
    if s.get("index_code", True):
        synced = code.sync_all(ctx, lambda r: _head(api, headers, r), lambda r, c: _archive(api, headers, r, c))
        if synced:
            notes.append(f"code updated for {len(synced)} repositories")
    if notes:
        ctx.log("; ".join(notes))
    if problems:
        raise CollectError("; ".join(problems))


def _discover(ctx, api: str, headers: dict) -> int:
    """Report every repository the token can see (optionally only in the listed orgs) to the hub's catalog.

    Two lists are read: the repositories you have access to (yours, collaborations, your teams'), and each listed
    org's own repository list, which also has repositories you see only as an org member (e.g. "internal" ones)."""
    org_names = ctx.settings.get("orgs") or []
    orgs = {o.lower() for o in org_names}
    found: dict[str, dict] = {}
    ctx.seen_owners = {}  # every repository owner the token can see, for a useful message when none match
    ctx.org_problems = []

    def add(r: dict) -> None:
        owner = (r.get("owner") or {}).get("login", "")
        if r["full_name"] not in found and not (orgs and owner.lower() not in orgs):
            found[r["full_name"]] = {
                "key": f"github:{r['full_name']}", "full_name": r["full_name"], "name": r["name"],
                "web_url": r.get("html_url", ""), "default_branch": r.get("default_branch", ""),
                "archived": r.get("archived", False), "fork": r.get("fork", False),
                "description": r.get("description") or "", "pushed_at": r.get("pushed_at") or ""}

    def pages(path: str, params: dict):
        for page in range(1, 51):
            batch = http("GET", f"{api}{path}", headers=headers, params={**params, "per_page": "100", "page": str(page)})
            yield from batch
            if len(batch) < 100:
                return

    for r in pages("/user/repos", {"affiliation": "owner,collaborator,organization_member", "sort": "full_name"}):
        owner = (r.get("owner") or {}).get("login", "")
        ctx.seen_owners[owner] = ctx.seen_owners.get(owner, 0) + 1
        add(r)
    for org in org_names:
        try:
            for r in pages(f"/orgs/{urllib.parse.quote(org)}/repos", {"type": "all", "sort": "full_name"}):
                add(r)
        except HTTPError as e:
            if e.code not in (401, 403, 404):
                raise
            reason = e.json().get("message") or f"HTTP {e.code}"
            ctx.org_problems.append(f"{org}: GitHub refused its repository list ({e.code}: {reason})")
    repos = list(found.values())
    for i in range(0, len(repos), 500):
        ctx.call("repos", {"connector": ctx.name, "repos": repos[i:i + 500]})
    return len(repos)


def _nothing_found(ctx, s: dict) -> str:
    """Why no repositories were found, from what the token can see."""
    seen = getattr(ctx, "seen_owners", {}) or {}
    orgs = ", ".join(s.get("orgs") or [])
    problems = getattr(ctx, "org_problems", []) or []
    if problems:
        # the org itself said no: usually it doesn't allow this kind of token, or the token isn't authorized for it
        return ("; ".join(problems) + ". The organization may not allow classic tokens (use a fine-grained token it "
                "has approved), or the token isn't authorized for its single sign-on (Configure SSO).")
    if not seen:
        return ("The token can see no repositories at all. For an organization with single sign-on, authorize the "
                "token for it (GitHub › Settings › Developer settings › tokens › Configure SSO); a fine-grained token "
                "may still be waiting for the organization's approval.")
    owners = ", ".join(f"{o} ({n})" for o, n in sorted(seen.items(), key=lambda x: -x[1])[:8])
    return (f"The token can see {sum(seen.values())} repositories, but none owned by {orgs}. Owners it can see: "
            f"{owners}. Fix the org name in this connector, or authorize the token for that organization "
            "(Configure SSO).")


def _head(api: str, headers: dict, repo: dict) -> str:
    branch = urllib.parse.quote(repo["branch"], safe="")
    try:
        return http("GET", f"{api}/repos/{repo['full_name']}/commits/{branch}", headers=headers)["sha"]
    except HTTPError as e:
        if e.code in (404, 422):
            raise CollectError(f"branch {repo['branch']} not found in {repo['full_name']}")
        raise


def _archive(api: str, headers: dict, repo: dict, commit: str) -> tuple[str, dict]:
    return f"{api}/repos/{repo['full_name']}/tarball/{commit}", headers


def _search(api: str, headers: dict, q: str):
    page, seen = 1, 0
    while seen < MAX_SEARCH_RESULTS:
        try:
            r = http("GET", f"{api}/search/issues", headers=headers,
                     params={"q": q, "sort": "updated", "order": "asc", "per_page": "100", "page": str(page)})
        except HTTPError as e:
            if e.code == 422:  # e.g. an org the token cannot see
                body = e.json()
                detail = "; ".join(x.get("message", "") for x in body.get("errors") or [] if x.get("message"))
                hint = (" Check the org names in this connector's settings (as in github.com/<org>/<repo>) and that "
                        "the token has access to them." if "cannot be searched" in detail else "")
                raise CollectError(f"GitHub search refused the query ({q}): {detail or body.get('message', '')}.{hint}")
            raise
        items = r.get("items", [])
        for it in items:
            yield it
        seen += len(items)
        if len(items) < 100:
            return
        page += 1


class _Names:
    """GitHub login -> the person's display name (cached in the connector's state), so people match the names used
    in notes and the owner's own login is recognized."""

    def __init__(self, ctx, api, headers):
        self.cache = ctx.state.setdefault("names", {})
        self.api, self.headers = api, headers

    def __call__(self, login: str) -> str:
        if not login:
            return ""
        if login not in self.cache:
            try:
                self.cache[login] = http("GET", f"{self.api}/users/{login}", headers=self.headers,
                                         retries=1).get("name") or login
            except CollectError:
                return login
        return self.cache[login]


def _repo_key(it: dict) -> str:
    return "github:" + it["repository_url"].split("/repos/", 1)[-1]


MAX_ACTIVITY = 300  # the latest events kept per pull request


def _activity(api, headers, repo: str, number: int, it: dict, comments: list, login: str, name) -> list[dict]:
    """A pull request's events with their times, for the time metrics: opened, comments (on the PR and on its code),
    review votes, pushed commits, merged. me: whether you did it."""
    events = []

    def add(at, who_login, what):
        if at:
            events.append({"at": at, "who": name(who_login or ""), "me": bool(who_login) and who_login == login,
                           "what": what})

    add(it.get("created_at"), (it.get("user") or {}).get("login"), "opened")
    for c in comments:
        add(c.get("created_at"), (c.get("user") or {}).get("login"), "comment")
    base = f"{api}/repos/{repo}/pulls/{number}"
    for path, kind in (("reviews", "review"), ("comments", "comment"), ("commits", "push")):
        try:
            rows = http("GET", f"{base}/{path}", headers=headers, params={"per_page": "100"}, retries=1)
        except CollectError:
            continue  # this part of the activity isn't readable: the rest still counts
        for r in rows if isinstance(rows, list) else []:
            if kind == "review":
                state = (r.get("state") or "").upper()
                if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                    add(r.get("submitted_at"), (r.get("user") or {}).get("login"), "vote")
                elif state == "COMMENTED" and (r.get("body") or "").strip():
                    add(r.get("submitted_at"), (r.get("user") or {}).get("login"), "comment")
            elif kind == "push":
                c = r.get("commit") or {}
                add((c.get("committer") or c.get("author") or {}).get("date"), (r.get("author") or {}).get("login"),
                    "push")
            else:
                add(r.get("created_at"), (r.get("user") or {}).get("login"), "comment")
    merged = (it.get("pull_request") or {}).get("merged_at")
    if merged:
        add(merged, "", "merged")
    events.sort(key=lambda e: e["at"])
    return events[-MAX_ACTIVITY:]


def _emit(ctx, api, headers, it: dict, kind: str, max_comments: int, name=lambda login: login,
          login: str = "") -> None:
    repo = it["repository_url"].split("/repos/", 1)[-1]  # owner/name
    number = it["number"]
    author = name((it.get("user") or {}).get("login", ""))
    assignees = [name(a.get("login", "")) for a in it.get("assignees") or []]
    labels = [l.get("name", "") for l in it.get("labels") or []]
    state = it.get("state", "")
    pr = it.get("pull_request") or {}
    if pr.get("merged_at"):
        state = "merged"
    lines = [f"{'Pull request' if kind == 'pr' else 'Issue'} · {state} · {repo}#{number}",
             f"Opened by {author}" + (f" · Assigned to {', '.join(assignees)}" if assignees else ""),
             f"Labels: {', '.join(labels)}" if labels else "", "", it.get("body") or ""]
    people = {author, *assignees}
    comments = []
    if it.get("comments") and (max_comments > 0 or kind == "pr"):
        comments = http("GET", it["comments_url"], headers=headers, params={"per_page": "100"})
    if comments and max_comments > 0:
        lines.append("\n## Comments")
        for c in comments[-max_comments:]:
            who = name((c.get("user") or {}).get("login", ""))
            people.add(who)
            lines.append(f"\n**{who}** ({c.get('created_at', '')[:10]}):\n{c.get('body') or ''}")
    ctx.emit({
        "id": it["html_url"], "kind": "pull_request" if kind == "pr" else "work_item",
        "title": f"{'PR' if kind == 'pr' else 'Issue'} {repo}#{number}: {it.get('title', '')}",
        "body": "\n".join(lines)[:100_000], "format": "markdown", "url": it["html_url"], "container": repo,
        "people": sorted(p for p in people if p), "occurred": it.get("updated_at") or it.get("created_at"),
        "modified": it.get("updated_at"),
        "metadata": {"state": state, "labels": labels, "repo": f"github:{repo}",
                     **({"activity": _activity(api, headers, repo, number, it, comments, login, name)}
                        if kind == "pr" and login else {})},
    })
