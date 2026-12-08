"""Azure DevOps: work items you are assigned to or created, and pull requests you created or review.

Each run first lists the repositories; pull requests and code are collected only from the ones chosen in
Admin › Repositories. Work items belong to projects, not repositories, so they are collected either way.

Uses a personal access token with Work Items (Read) and Code (Read) scopes.
"""
import html
import urllib.parse
from datetime import timedelta

from . import code
from .base import CollectError, HTTPError, basic, http, iso, parse_time, utc_now

API_VERSION = "7.1"
FIELDS = ["System.Id", "System.Title", "System.WorkItemType", "System.State", "System.AssignedTo",
          "System.CreatedBy", "System.ChangedDate", "System.TeamProject", "System.Description",
          "Microsoft.VSTS.Common.AcceptanceCriteria", "System.Tags", "Microsoft.VSTS.Common.Priority",
          "Microsoft.VSTS.Scheduling.DueDate", "Microsoft.VSTS.Scheduling.TargetDate", "System.IterationPath"]


def _who(value) -> str:
    return value.get("displayName", "") if isinstance(value, dict) else str(value or "")


def run(ctx) -> None:
    s, sec = ctx.settings, ctx.secrets
    if not s.get("org_url") or not sec.get("pat"):
        raise CollectError("set org_url (e.g. https://dev.azure.com/yourorg) and pat")
    org = s["org_url"].rstrip("/")
    headers = {"Authorization": basic("", sec["pat"])}
    me = http("GET", f"{org}/_apis/connectionData", headers=headers, params={"api-version": "7.1-preview"})
    my_id = (me.get("authenticatedUser") or {}).get("id")
    # step 1: list the repositories, so they can be chosen on the Admin page
    found, problem = None, ""
    if s.get("discover_repos", True):
        try:
            found = _discover(ctx, org, headers)
        except CollectError as e:
            problem = f"listing repositories failed: {e}"
    since = ctx.since("changes")
    started = utc_now()
    if s.get("work_items", True):
        _work_items(ctx, org, headers, since)
    # step 2: pull requests and code, from the chosen repositories only
    keys, newly = code.chosen(ctx)
    if keys is not None and not keys:
        ctx.note = code.waiting_note(found)
    elif s.get("pull_requests", True) and my_id:
        # a repository chosen since the last run gets its history too
        pr_since = utc_now() - timedelta(days=int(s.get("days_back", 90))) if newly else since
        _pull_requests(ctx, org, headers, pr_since, my_id, keys)
    ctx.set_cursor("changes", started)
    code.remember_chosen(ctx, keys)
    if s.get("index_code", True):
        code.sync_all(ctx, lambda r: _head(org, headers, r), lambda r, c: _archive(org, headers, r, c))
    if problem:
        raise CollectError(f"work items were collected, but {problem}")


def _org_name(org: str) -> str:
    return org.rstrip("/").rsplit("/", 1)[-1]


def _discover(ctx, org, headers) -> int:
    r = http("GET", f"{org}/_apis/git/repositories", headers=headers, params={"api-version": API_VERSION})
    projects = {p.lower() for p in ctx.settings.get("projects") or []}
    found = []
    for repo in r.get("value", []):
        project = (repo.get("project") or {}).get("name", "")
        if projects and project.lower() not in projects:
            continue
        full = f"{_org_name(org)}/{project}/{repo['name']}"
        found.append({"key": f"ado:{full}", "full_name": full, "name": repo["name"], "web_url": repo.get("webUrl", ""),
                      "default_branch": (repo.get("defaultBranch") or "").replace("refs/heads/", ""),
                      "archived": bool(repo.get("isDisabled")), "fork": bool(repo.get("isFork")),
                      "external": {"id": repo["id"], "project": project}})
    for i in range(0, len(found), 500):
        ctx.call("repos", {"connector": ctx.name, "repos": found[i:i + 500]})
    return len(found)


def _head(org, headers, repo) -> str:
    ext = repo.get("external") or {}
    base = f"{org}/{urllib.parse.quote(ext.get('project', ''))}/_apis/git/repositories/{ext.get('id')}"
    try:
        r = http("GET", f"{base}/stats/branches", headers=headers,
                 params={"name": repo["branch"], "api-version": API_VERSION})
    except HTTPError as e:
        if e.code == 404:
            raise CollectError(f"branch {repo['branch']} not found in {repo['full_name']}")
        raise
    return (r.get("commit") or {}).get("commitId", "")


def _archive(org, headers, repo, commit) -> tuple[str, dict]:
    ext = repo.get("external") or {}
    base = f"{org}/{urllib.parse.quote(ext.get('project', ''))}/_apis/git/repositories/{ext.get('id')}/items"
    params = urllib.parse.urlencode({"scopePath": "/", "recursionLevel": "full", "$format": "zip", "download": "true",
                                     "versionDescriptor.version": commit, "versionDescriptor.versionType": "commit",
                                     "api-version": API_VERSION})
    return f"{base}?{params}", {**headers, "Accept": "application/zip"}


def _work_items(ctx, org, headers, since) -> None:
    query = ("SELECT [System.Id] FROM WorkItems WHERE ([System.AssignedTo] = @Me OR [System.CreatedBy] = @Me) "
             f"AND [System.ChangedDate] >= '{since.date().isoformat()}' ORDER BY [System.ChangedDate] DESC")
    r = http("POST", f"{org}/_apis/wit/wiql", headers=headers, params={"api-version": API_VERSION, "$top": "2000"},
             json_body={"query": query})
    ids = [w["id"] for w in r.get("workItems", [])]
    for i in range(0, len(ids), 200):
        batch = http("POST", f"{org}/_apis/wit/workitemsbatch", headers=headers, params={"api-version": API_VERSION},
                     json_body={"ids": ids[i:i + 200], "fields": FIELDS})
        for w in batch.get("value", []):
            f = w.get("fields", {})
            project = f.get("System.TeamProject", "")
            wtype, state, assigned = f.get("System.WorkItemType", ""), f.get("System.State", ""), _who(
                f.get("System.AssignedTo"))
            head = (f"<p>{html.escape(wtype)} · {html.escape(state)} · Assigned to {html.escape(assigned or 'nobody')}"
                    f" · Tags: {html.escape(f.get('System.Tags', '') or 'none')}</p>")
            body = head + (f.get("System.Description") or "")
            if f.get("Microsoft.VSTS.Common.AcceptanceCriteria"):
                body += "<h3>Acceptance criteria</h3>" + f["Microsoft.VSTS.Common.AcceptanceCriteria"]
            ctx.emit({
                "id": str(w["id"]), "kind": "work_item", "title": f"{wtype} {w['id']}: {f.get('System.Title', '')}",
                "body": body, "format": "html",
                "url": f"{org}/{urllib.parse.quote(project)}/_workitems/edit/{w['id']}", "container": project,
                "people": [p for p in (assigned, _who(f.get("System.CreatedBy"))) if p],
                "occurred": f.get("System.ChangedDate") or iso(utc_now()),
                "metadata": {"state": state, "type": wtype, "assigned_to": assigned,
                             "priority": f.get("Microsoft.VSTS.Common.Priority"),
                             "due": f.get("Microsoft.VSTS.Scheduling.DueDate") or f.get("Microsoft.VSTS.Scheduling.TargetDate") or "",
                             "iteration": f.get("System.IterationPath", "")},
            })


MAX_ACTIVITY = 300  # the latest events kept per pull request


def _activity(org, headers, project: str, pr: dict, my_id: str) -> list[dict]:
    """A pull request's events with their times, for the time metrics: opened, comments, votes, pushes, completed.
    Azure DevOps keeps votes and pushes as system threads (CodeReviewThreadType VoteUpdate / RefUpdate).
    me: whether you did it."""
    events = []

    def add(at, who: dict, what):
        if at:
            who = who if isinstance(who, dict) else {}
            events.append({"at": at, "who": who.get("displayName", ""), "me": bool(my_id) and who.get("id") == my_id,
                           "what": what})

    add(pr.get("creationDate"), pr.get("createdBy"), "opened")
    repo_id = (pr.get("repository") or {}).get("id")
    if repo_id:
        url = (f"{org}/{urllib.parse.quote(project)}/_apis/git/repositories/{repo_id}/pullRequests/"
               f"{pr['pullRequestId']}/threads")
        try:
            threads = http("GET", url, headers=headers, params={"api-version": API_VERSION}, retries=1).get("value", [])
        except CollectError:
            threads = []  # the activity isn't readable: opened and completed still count
        for th in threads:
            kind = ((th.get("properties") or {}).get("CodeReviewThreadType") or {}).get("$value", "")
            for c in th.get("comments") or []:
                if c.get("isDeleted"):
                    continue
                if c.get("commentType") == "text":
                    add(c.get("publishedDate"), c.get("author"), "comment")
                elif kind == "VoteUpdate":
                    add(c.get("publishedDate"), c.get("author"), "vote")
                elif kind == "RefUpdate":
                    add(c.get("publishedDate"), c.get("author"), "push")
    if pr.get("status") == "completed" and pr.get("closedDate"):
        add(pr["closedDate"], pr.get("closedBy") or {}, "merged")
    events.sort(key=lambda e: e["at"])
    return events[-MAX_ACTIVITY:]


def _pull_requests(ctx, org, headers, since, my_id, keys=None) -> None:
    projects = ctx.settings.get("projects") or [
        p["name"] for p in http("GET", f"{org}/_apis/projects", headers=headers,
                                params={"api-version": API_VERSION, "$top": "500"}).get("value", [])]
    seen = set()
    for project in projects:
        base = f"{org}/{urllib.parse.quote(project)}/_apis/git/pullrequests"
        for role in ("creatorId", "reviewerId"):
            r = http("GET", base, headers=headers, params={
                f"searchCriteria.{role}": my_id, "searchCriteria.status": "all", "$top": "200",
                "api-version": API_VERSION})
            for pr in r.get("value", []):
                pid = pr["pullRequestId"]
                when = pr.get("closedDate") or pr.get("creationDate")
                # an open PR is read every run: comments and votes don't change its dates
                if pid in seen or not when or (pr.get("status") != "active" and parse_time(when) < since):
                    continue
                seen.add(pid)
                repo = (pr.get("repository") or {}).get("name", "")
                if keys is not None and f"ado:{_org_name(org)}/{project}/{repo}".lower() not in keys:
                    continue  # not chosen
                reviewers = [_who(v) for v in pr.get("reviewers") or []]
                creator = _who(pr.get("createdBy"))
                src = (pr.get("sourceRefName") or "").replace("refs/heads/", "")
                dst = (pr.get("targetRefName") or "").replace("refs/heads/", "")
                activity = _activity(org, headers, project, pr, my_id)
                if activity:  # placed at its latest activity (Today, and what changed recently)
                    when = max(when, activity[-1]["at"], key=lambda v: parse_time(v))
                body = (f"{pr.get('status', '')} · {repo} · {src} -> {dst}\nBy {creator}\n"
                        f"Reviewers: {', '.join(reviewers) or 'none'}\n\n{pr.get('description') or ''}")
                ctx.emit({
                    "id": str(pid), "kind": "pull_request", "title": f"PR {pid}: {pr.get('title', '')}",
                    "body": body, "format": "markdown",
                    "url": f"{org}/{urllib.parse.quote(project)}/_git/{urllib.parse.quote(repo)}/pullrequest/{pid}",
                    "container": f"{project}/{repo}", "people": [p for p in [creator, *reviewers] if p],
                    "occurred": when,
                    "metadata": {"status": pr.get("status"), "repo": f"ado:{_org_name(org)}/{project}/{repo}",
                                 "activity": activity},
                })
