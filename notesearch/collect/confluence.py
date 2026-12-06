"""Confluence Cloud pages found by a CQL search, with your Atlassian email and an API token
(https://id.atlassian.com/manage-profile/security/api-tokens). Only pages you can see are returned.
"""
from .base import CollectError, basic, http, iso, parse_time, utc_now


def run(ctx) -> None:
    s, sec = ctx.settings, ctx.secrets
    if not s.get("base_url") or not s.get("email") or not sec.get("api_token"):
        raise CollectError("set base_url (e.g. https://yourcompany.atlassian.net), email and api_token")
    base = s["base_url"].rstrip("/")
    wiki = base if base.endswith("/wiki") else base + "/wiki"
    headers = {"Authorization": basic(s["email"], sec["api_token"])}
    since = ctx.since("pages")
    latest = since
    cql = (f"({s.get('cql') or 'type = page'}) AND type = page AND lastmodified >= "
           f"\"{since.strftime('%Y/%m/%d %H:%M')}\" ORDER BY lastmodified ASC")
    url = f"{wiki}/rest/api/content/search"
    params = {"cql": cql, "limit": "25", "expand": "body.storage,version,space,history"}
    pages = 0
    while url and pages < 400:
        r = http("GET", url, headers=headers, params=params)
        for p in r.get("results", []):
            version = p.get("version") or {}
            when = version.get("when") or iso(utc_now())
            people = [(version.get("by") or {}).get("displayName", ""),
                      ((p.get("history") or {}).get("createdBy") or {}).get("displayName", "")]
            ctx.emit({
                "id": p["id"], "kind": "page", "title": p.get("title") or "(untitled)",
                "body": ((p.get("body") or {}).get("storage") or {}).get("value", ""), "format": "html",
                "url": wiki + ((p.get("_links") or {}).get("webui") or ""),
                "container": (p.get("space") or {}).get("name") or "Confluence", "people": [x for x in people if x],
                "occurred": when, "modified": when, "metadata": {"space": (p.get("space") or {}).get("key")},
            })
            latest = max(latest, parse_time(when))
        nxt = (r.get("_links") or {}).get("next")
        url = ((r.get("_links") or {}).get("base") or wiki) + nxt if nxt else None
        params = None
        pages += 1
    ctx.set_cursor("pages", latest)
