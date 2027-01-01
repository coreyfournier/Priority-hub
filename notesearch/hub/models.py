"""The AI models the hub uses, behind one interface.

Features (Ask, Focus, reports, chat summaries, PR reviews) ask a Models object for text or a web search; they don't
know where the model runs. EnricherModels sends each call to the enricher, which picks the endpoint, meters the
spend and enforces the limits. Another implementation (a provider called directly, a fake in tests) can be put in its
place without touching the features.

A model name "local:<model>" means the GPU agent (the PC or NAS running Basalt or Ollama that pulls jobs): the call
goes to the first agent endpoint instead of the cloud, costs nothing and stays on your hardware. Any model setting
can use it.
"""
from __future__ import annotations

import time
from typing import Protocol

import httpx

from .. import users

LOCAL = "local:"
# errors worth waiting out: the provider is briefly busy or slow
TRANSIENT = ("HTTP 429", "HTTP 503", "HTTP 500", "ReadTimeout", "ConnectError", "RemoteProtocolError")


class ModelError(RuntimeError):
    """The model couldn't answer: unavailable, a spending limit, a provider error. The text says why."""


def is_local(model: str) -> bool:
    return (model or "").startswith(LOCAL)


def local_name(model: str) -> str:
    """The model part of "local:<model>" ("" for the agent's own)."""
    return model[len(LOCAL):] if is_local(model) else model


class Models(Protocol):
    def generate(self, prompt: str, *, model: str = "", endpoint: str = "", system: str = "",
                 max_tokens: int = 4000, purpose: str = "other", json: bool = False, retries: int = 0,
                 timeout: float = 300) -> str:
        """One model call; the reply's text. endpoint "": the review_endpoint setting (a "local:" model: the GPU
        agent). retries: times to wait out a briefly busy provider. Raises ModelError."""
        ...

    def web_search(self, query: str, *, model: str = "", endpoint: str = "", provider: str = "google",
                   timeout: float = 180) -> dict:
        """{"text", "queries", "sources": [{"title", "url"}]}. provider: google (Gemini's Google Search on the model's
        endpoint, metered), searxng (the self-hosted metasearch) or tavily. Raises ModelError."""
        ...

    def search_providers(self) -> dict:
        """Which web search providers the enricher can use: {"google": bool, "searxng": bool, "tavily": bool}."""
        ...

    def endpoints(self) -> list[dict]:
        """The endpoints: name, type, local, healthy, error, context (local ones) and model (a GPU agent's)."""
        ...

    def local(self) -> dict | None:
        """The GPU agent endpoint (as in endpoints()), or None when there isn't one."""
        ...


class EnricherModels:
    """Models through the enricher's /llm/* API (LLM_TOKEN), on behalf of one person (whose spending it is)."""

    ENDPOINTS_TTL = 20  # seconds the endpoint list is kept (the Ask page and each Ask question read it)

    def __init__(self, url: str, token: str, user: int, settings_fn=None, sleep=time.sleep):
        self.url, self.token, self.user = (url or "").rstrip("/"), token, user
        self.settings_fn = settings_fn or (lambda: {})
        self.sleep = sleep
        self._endpoints: tuple[float, list[dict]] = (0.0, [])

    def _headers(self) -> dict:
        return users.headers(self.user, self.token)

    def _post(self, path: str, body: dict, timeout: float) -> httpx.Response:
        try:
            return httpx.post(f"{self.url}{path}", headers=self._headers(), json=body, timeout=timeout,
                              trust_env=False)
        except httpx.HTTPError as e:
            raise ModelError(f"the enricher didn't answer ({type(e).__name__})") from e

    @staticmethod
    def _error(r: httpx.Response) -> str:
        try:
            return str(r.json().get("error") or r.text)
        except ValueError:
            return r.text or f"HTTP {r.status_code}"

    def _route(self, model: str, endpoint: str) -> tuple[str, str]:
        if is_local(model):
            agent = self.local()
            if not agent:
                raise ModelError("there is no GPU agent endpoint for a local: model")
            return agent["name"], local_name(model)
        return endpoint or self.settings_fn().get("review_endpoint", "cloud"), model

    def generate(self, prompt: str, *, model: str = "", endpoint: str = "", system: str = "",
                 max_tokens: int = 4000, purpose: str = "other", json: bool = False, retries: int = 0,
                 timeout: float = 300) -> str:
        endpoint, model = self._route(model, endpoint)
        body = {"endpoint": endpoint, "model": model, "prompt": prompt, "system": system, "max_tokens": max_tokens,
                "purpose": purpose, "json": json}
        for attempt in range(retries + 1):
            try:
                r = self._post("/llm/generate", body, timeout)
            except ModelError as e:
                error = str(e)
            else:
                if r.status_code < 400:
                    return r.json().get("text") or ""
                error = self._error(r)
            if attempt < retries and any(c in error for c in TRANSIENT):
                self.sleep(5 * (attempt + 1))
                continue
            raise ModelError(error[:500])
        raise ModelError("the AI model is not available")

    def web_search(self, query: str, *, model: str = "", endpoint: str = "", provider: str = "google",
                   timeout: float = 180) -> dict:
        if provider == "google":
            endpoint, model = self._route(model, endpoint)
        r = self._post("/llm/web_search", {"endpoint": endpoint, "model": model, "query": query,
                                           "provider": provider}, timeout)
        if r.status_code >= 400:
            raise ModelError(self._error(r)[:300])
        return r.json()

    def search_providers(self) -> dict:
        try:
            r = httpx.get(f"{self.url}/llm/web_search", headers=self._headers(), timeout=10, trust_env=False)
            got = r.json().get("providers", {}) if r.status_code < 400 else {}
        except (httpx.HTTPError, ValueError):
            got = {}
        return {k: bool(got.get(k)) for k in ("google", "searxng", "tavily")}

    def endpoints(self) -> list[dict]:
        at, cached = self._endpoints
        if time.monotonic() - at < self.ENDPOINTS_TTL:
            return cached
        try:
            r = httpx.get(f"{self.url}/llm/endpoints", headers=self._headers(), timeout=15, trust_env=False)
            got = r.json().get("endpoints", []) if r.status_code < 400 else []
        except (httpx.HTTPError, ValueError):
            got = []
        got = [e for e in got if isinstance(e, dict) and e.get("name")]
        self._endpoints = (time.monotonic(), got)
        return got

    def local(self) -> dict | None:
        return next((e for e in self.endpoints() if e.get("type") == "agent"), None)
