"""Web search providers besides Google's (which runs through Gemini, in ollama.py): the hub's Ask picks one in Settings.

- searxng: a SearXNG instance you run (offload/compose.yaml runs one beside the GPU agent). Free; it asks Google, Bing,
  DuckDuckGo and others itself. SEARXNG_URL names it; its JSON format must be on (offload/searxng/settings.yml).
- tavily: Tavily's search API (a free tier of about 1,000 searches a month). TAVILY_API_KEY holds the key.

Each returns what web_search on Gemini returns: {"text": what the pages say, "sources": [{title, url}], "queries"}.
The query is all that is sent.
"""
from __future__ import annotations

import os

import httpx

MAX_RESULTS = 8


def configured() -> dict:
    return {"searxng": bool(os.environ.get("SEARXNG_URL")), "tavily": bool(os.environ.get("TAVILY_API_KEY"))}


def _sources(results: list) -> tuple[str, list[dict]]:
    lines, sources, seen = [], [], set()
    for r in results:
        if not isinstance(r, dict):
            continue
        url = str(r.get("url") or "")
        if not url.startswith(("https://", "http://")) or url in seen:
            continue
        seen.add(url)
        title = " ".join(str(r.get("title") or url).split())[:200]
        snippet = " ".join(str(r.get("content") or "").split())[:500]
        lines.append(f"- {title}: {snippet}" if snippet else f"- {title}")
        sources.append({"title": title, "url": url})
        if len(sources) >= MAX_RESULTS:
            break
    return "\n".join(lines), sources


def searxng(query: str, url: str | None = None, timeout: float = 20) -> dict:
    base = (url or os.environ.get("SEARXNG_URL", "")).rstrip("/")
    if not base:
        raise RuntimeError("SearXNG isn't set up (SEARXNG_URL)")
    try:
        r = httpx.get(f"{base}/search", params={"q": query, "format": "json", "safesearch": 0}, timeout=timeout,
                      headers={"Accept": "application/json"}, trust_env=False)
    except httpx.HTTPError as e:
        raise RuntimeError(f"SearXNG couldn't be reached ({type(e).__name__})") from e
    if r.status_code == 403:
        raise RuntimeError("SearXNG refused the JSON format: turn it on in its settings.yml (search.formats)")
    if r.status_code != 200:
        raise RuntimeError(f"SearXNG answered HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError as e:
        raise RuntimeError("SearXNG didn't answer with JSON") from e
    text, sources = _sources(data.get("results") or [])
    answers = [a for a in data.get("answers") or [] if isinstance(a, str)]
    if answers:
        text = "\n".join(answers[:2]) + ("\n" + text if text else "")
    return {"text": text, "sources": sources, "queries": [query]}


def tavily(query: str, key: str | None = None, timeout: float = 30) -> dict:
    key = key or os.environ.get("TAVILY_API_KEY", "")
    if not key:
        raise RuntimeError("Tavily isn't set up (TAVILY_API_KEY)")
    try:
        r = httpx.post("https://api.tavily.com/search", json={"query": query, "max_results": MAX_RESULTS,
                                                               "search_depth": "basic", "include_answer": True},
                       headers={"Authorization": f"Bearer {key}"}, timeout=timeout, trust_env=False)
    except httpx.HTTPError as e:
        raise RuntimeError(f"Tavily couldn't be reached ({type(e).__name__})") from e
    if r.status_code in (401, 403):
        raise RuntimeError("Tavily refused the key")
    if r.status_code == 429 or r.status_code == 432:
        raise RuntimeError("Tavily's limit is used up for now (HTTP 429)")
    if r.status_code != 200:
        raise RuntimeError(f"Tavily answered HTTP {r.status_code}")
    data = r.json()
    text, sources = _sources(data.get("results") or [])
    if isinstance(data.get("answer"), str) and data["answer"].strip():
        text = data["answer"].strip() + ("\n" + text if text else "")
    return {"text": text, "sources": sources, "queries": [query]}
