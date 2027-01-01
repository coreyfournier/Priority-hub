"""Admin REST API of the enricher. Every route except /health needs 'Authorization: Bearer <ADMIN_TOKEN>' (the
enricher's admin token: settings, prices, keys), apart from /agent/* (AGENT_TOKEN), POST and GET /broker/jobs (also
BROKER_TOKEN: other projects' AI jobs for the GPU PC), /llm/* (also LLM_TOKEN: model calls only, for the hub) and
/setup/cloud-key (a one-time code from POST /setup/code).

Code jobs (the hub's run_code) have their own queue: POST /llm/run_code queues a script, the sandbox runner on the GPU
machine takes it from /agent/sandbox/claim and answers on /agent/sandbox/result (AGENT_TOKEN). The GPU agent never
sees them, and the runner never sees AI jobs."""
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from datetime import datetime, timedelta
from html import escape as html_escape
from pathlib import Path

import httpx

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .. import users
from .db import DEFAULTS, EnrichDB
from . import websearch
from .ollama import CONTEXT_RANGE, AgentQueue, OllamaError, Unreachable, as_user
from .worker import Worker


ENDPOINT_FIELDS = {
    "ollama": {"name", "type", "url", "token", "num_thread", "context"},
    "agent": {"name", "type", "context"},
    "anthropic": {"name", "type", "api_key", "model", "effort"},
    "openai": {"name", "type", "api_key", "base_url", "model", "reasoning_effort"},
}
SECRET_FIELDS = ("token", "api_key")
SETUP_CODE_SECONDS = 1800
log = logging.getLogger("notesearch.enricher")

SETUP_FORM = """<h1>Cloud API key</h1>
<p>Paste the Google Gemini API key. It is stored on the NAS for the enricher's cloud fallback and is never shown
again. This page works once.</p>
<form method="post" action="/setup/cloud-key" autocomplete="off">
  <input type="hidden" name="code" value="{code}">
  <input type="password" name="api_key" placeholder="API key" required minlength="20" autofocus
         autocapitalize="off" autocorrect="off" spellcheck="false">
  <button type="submit">Save key</button>
</form>"""


def _page(body: str, status: int = 200) -> Response:
    html = ("<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, "
            "initial-scale=1'><title>NoteSearch setup</title><style>body{font:16px/1.5 system-ui,sans-serif;"
            "max-width:520px;margin:40px auto;padding:0 18px}input,button{font:inherit;width:100%;padding:12px;"
            "margin:8px 0;border-radius:8px;border:1px solid #bbb;box-sizing:border-box}button{background:#3457d5;"
            "color:#fff;border:0}</style></head><body>" + body + "</body></html>")
    return Response(html, status, media_type="text/html", headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"})


def _validate_endpoints(body, current: list[dict]) -> list[dict]:
    """Check a new endpoint list. Omitted secrets (token, api_key) keep the stored value of the same-named endpoint."""
    endpoints = body.get("endpoints") if isinstance(body, dict) else None
    if not isinstance(endpoints, list) or not endpoints:
        raise ValueError('body must be {"endpoints": [{"name": ..., "type": ...}, ...]} in priority order')
    known = {e["name"]: e for e in current}
    out, names = [], set()
    for e in endpoints:
        if not isinstance(e, dict) or not isinstance(e.get("name"), str) or not e["name"]:
            raise ValueError("each endpoint needs a name")
        name, kind = e["name"], e.get("type", "ollama")
        if name in names:
            raise ValueError(f"duplicate endpoint name {name}")
        names.add(name)
        if kind not in ENDPOINT_FIELDS:
            raise ValueError(f"{name}: type must be one of {', '.join(ENDPOINT_FIELDS)}")
        unknown = set(e) - ENDPOINT_FIELDS[kind]
        if unknown:
            raise ValueError(f"{name}: unknown fields for type {kind}: {', '.join(sorted(unknown))}")
        clean = {"name": name, "type": kind}
        for secret in SECRET_FIELDS:
            if secret in ENDPOINT_FIELDS[kind]:
                value = e.get(secret, known.get(name, {}).get(secret, ""))
                if not isinstance(value, str):
                    raise ValueError(f"{name}: {secret} must be a string")
                clean[secret] = value
        if kind == "ollama":
            url = e.get("url")
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                raise ValueError(f"{name}: url must start with http:// or https://")
            clean["url"] = url.rstrip("/")
            num_thread = e.get("num_thread")
            if num_thread is not None and (not isinstance(num_thread, int) or isinstance(num_thread, bool)
                                           or num_thread < 1):
                raise ValueError(f"{name}: num_thread must be a positive whole number")
            clean["num_thread"] = num_thread
        if kind in ("ollama", "agent"):  # one context size for every request: see ollama.LOCAL_CONTEXT
            context = e.get("context", known.get(name, {}).get("context"))
            lo, hi = CONTEXT_RANGE
            if context is not None and (not isinstance(context, int) or isinstance(context, bool)
                                        or not lo <= context <= hi):
                raise ValueError(f"{name}: context must be a whole number of tokens from {lo} to {hi}")
            clean["context"] = context
        if kind == "anthropic":
            for key in ("model", "effort"):
                if key in e and not isinstance(e[key], str):
                    raise ValueError(f"{name}: {key} must be a string")
            clean["model"] = e.get("model") or known.get(name, {}).get("model") or "claude-opus-5-5"
            clean["effort"] = e.get("effort") or known.get(name, {}).get("effort") or "low"
            if clean["effort"] not in ("low", "medium", "high", "xhigh", "max"):
                raise ValueError(f"{name}: effort must be low, medium, high, xhigh or max")
        if kind == "openai":
            prev = known.get(name, {}) if known.get(name, {}).get("type") == "openai" else {}
            for key in ("base_url", "model", "reasoning_effort"):
                if key in e and not isinstance(e[key], str):
                    raise ValueError(f"{name}: {key} must be a string")
                clean[key] = e[key] if key in e else prev.get(key, "")
            if clean["base_url"] and not clean["base_url"].startswith("https://"):
                raise ValueError(f"{name}: base_url must start with https:// (the API key would otherwise be sent "
                                 "unencrypted)")
            clean["base_url"] = clean["base_url"].rstrip("/")
            if clean["reasoning_effort"] not in ("", "none", "minimal", "low", "medium", "high"):
                raise ValueError(f"{name}: reasoning_effort must be empty, none, minimal, low, medium or high")
        out.append(clean)
    return out


def _agent_info(info: dict | None) -> dict | None:
    """What an agent says about itself, trimmed to small, known fields (it is shown on the System page)."""
    if not info:
        return None
    out = {}
    for key in ("version", "gpu", "ollama", "engine"):
        if isinstance(info.get(key), str):
            out[key] = info[key][:120]
    if isinstance(info.get("woke"), bool):
        out["woke"] = info["woke"]
    models = info.get("models")
    if isinstance(models, list):
        out["models"] = [{"name": str(m.get("name", ""))[:80],
                          "vram_mb": int(m["vram_mb"]) if isinstance(m.get("vram_mb"), (int, float)) else None}
                         for m in models[:8] if isinstance(m, dict)]
    return out


CODE_LIMITS = {"timeout": (5, 300), "memory_mb": (128, 4096), "max_output_kb": (64, 20480)}
MAX_CODE = 60_000


def build_app(edb: EnrichDB, worker: Worker, token: str, default_endpoints: list[dict],
              agent_token: str = "", today=None, broker_token: str = "", llm_token: str = "",
              sandbox: AgentQueue | None = None) -> Starlette:
    today = today or (lambda: datetime.now().date())
    sandbox = sandbox or AgentQueue()  # code jobs for the sandbox runner (a queue of its own)
    expected = f"Bearer {token}".encode()
    expected_llm = f"Bearer {llm_token}".encode() if llm_token else None
    expected_agent = f"Bearer {agent_token}".encode() if agent_token else None
    expected_broker = f"Bearer {broker_token}".encode() if broker_token else None

    def _known(name: str):
        if name not in DEFAULTS:
            return JSONResponse({"error": f"unknown enricher {name}", "enrichers": list(DEFAULTS)}, 404)
        return None

    async def health(request: Request):
        return JSONResponse({"status": "ok"})

    async def get_config(request: Request):
        return JSONResponse(edb.all_settings())

    async def patch_enricher(request: Request):
        name = request.path_params["name"]
        if err := _known(name):
            return err
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            settings = edb.update_settings(name, body)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        worker.wake.set()
        return JSONResponse({name: settings})

    async def get_ollama(request: Request):
        await run_in_threadpool(worker.ollama.available)  # refresh health, so an idle enricher shows real states
        return JSONResponse({"endpoints": worker.ollama.describe()})

    async def put_ollama(request: Request):
        try:
            endpoints = _validate_endpoints(await request.json(), edb.ollama_endpoints(default_endpoints))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        edb.set_ollama_endpoints(endpoints)
        worker.ollama.set_endpoints(endpoints)
        worker.wake.set()
        return JSONResponse({"endpoints": worker.ollama.describe()})

    async def patch_endpoint(request: Request):
        """Change some fields of one endpoint, e.g. {"model": "..."} or {"api_key": "..."}; the rest stays as stored."""
        name = request.path_params["name"]
        try:
            changes = await request.json()
            if not isinstance(changes, dict) or "name" in changes or "type" in changes:
                raise ValueError("body must be a JSON object of fields to change (not name or type)")
            current = edb.ollama_endpoints(default_endpoints)
            if not any(e["name"] == name for e in current):
                return JSONResponse({"error": f"no endpoint named {name}"}, 404)
            updated = [{**e, **changes} if e["name"] == name else e for e in current]
            endpoints = _validate_endpoints({"endpoints": updated}, current)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        edb.set_ollama_endpoints(endpoints)
        worker.ollama.set_endpoints(endpoints)
        worker.wake.set()
        return JSONResponse({"endpoints": worker.ollama.describe()})

    def _month_start():
        return today().replace(day=1)

    async def get_storage(request):
        from .. import storage
        roots = {"Enricher data (enrich.db)": Path(os.environ.get("DATA_DIR", "/data")), "Enrichment published": worker.out_dir}
        if request.query_params.get("measure") == "1":
            return JSONResponse(await run_in_threadpool(storage.measure, roots))
        return JSONResponse(storage.last(roots) or {})

    async def get_cloud(request: Request):
        day = today()
        rows = edb.usage_rows((day - timedelta(days=31)).isoformat())
        month = _month_start().isoformat()
        by_op = {}
        for r in rows:
            if r["day"] >= month:
                k = (r["operation"], r["model"])
                agg = by_op.setdefault(k, {"operation": r["operation"], "model": r["model"], "requests": 0,
                                           "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
                for f in ("requests", "input_tokens", "output_tokens", "cost_usd"):
                    agg[f] += r[f]
        daily, by_model = {}, {}
        for r in rows:
            daily[r["day"]] = daily.get(r["day"], 0.0) + r["cost_usd"]
            m = by_model.setdefault(r["model"], {"today_usd": 0.0, "month_usd": 0.0})
            if r["day"] == day.isoformat():
                m["today_usd"] += r["cost_usd"]
            if r["day"] >= month:
                m["month_usd"] += r["cost_usd"]
        meter = worker.ollama.meter
        return JSONResponse({
            "settings": edb.cloud_settings(),
            "spent_today_usd": edb.spent(day.isoformat()),
            "spent_month_usd": edb.spent(month),
            "blocked": meter.blocked() if meter else None,
            "this_month_by_operation": sorted(by_op.values(), key=lambda a: -a["cost_usd"]),
            "daily_usd": [{"day": d, "cost_usd": c} for d, c in sorted(daily.items())],
            "by_model": by_model,
        })

    async def get_cloud_monthly(request: Request):
        """Spending by month: the month as a whole and each person's part (user 0: work for everyone, such as links),
        with each person's models and operations. ?months=1..24 (default 12), counting this month."""
        try:
            months = max(1, min(24, int(request.query_params.get("months") or 12)))
        except ValueError:
            return JSONResponse({"error": "months must be a number from 1 to 24"}, 400)
        first = _month_start()
        for _ in range(months - 1):
            first = (first - timedelta(days=1)).replace(day=1)
        out: dict[str, dict] = {}
        for r in edb.usage_by_month(first.isoformat()):
            m = out.setdefault(r["month"], {"month": r["month"], "cost_usd": 0.0, "requests": 0, "people": {}})
            p = m["people"].setdefault(r["user_id"], {"user_id": r["user_id"], "cost_usd": 0.0, "requests": 0,
                                                      "input_tokens": 0, "output_tokens": 0, "by_model": {},
                                                      "by_operation": {}})
            m["cost_usd"] += r["cost_usd"]
            m["requests"] += r["requests"]
            for f in ("cost_usd", "requests", "input_tokens", "output_tokens"):
                p[f] += r[f]
            for group, name in (("by_model", r["model"]), ("by_operation", r["operation"])):
                g = p[group].setdefault(name, {"name": name, "cost_usd": 0.0, "requests": 0})
                g["cost_usd"] += r["cost_usd"]
                g["requests"] += r["requests"]
        result = []
        for m in sorted(out.values(), key=lambda m: m["month"], reverse=True):
            people = sorted(m["people"].values(), key=lambda p: -p["cost_usd"])
            for p in people:
                for group in ("by_model", "by_operation"):
                    p[group] = sorted(p[group].values(), key=lambda g: -g["cost_usd"])
            result.append({**m, "people": people})
        return JSONResponse({"months": result, "since": first.isoformat()})

    async def patch_cloud(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            settings = edb.update_cloud_settings(body)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        worker.wake.set()
        return JSONResponse({"settings": settings})

    model_cache = {"at": 0.0, "models": []}

    async def cloud_models(request: Request):
        """Models the first cloud endpoint's account can use (cached for an hour)."""
        if time.time() - model_cache["at"] > 3600 or not model_cache["models"]:
            cloud = next((e for e in worker.ollama.endpoints if e.kind == "openai" and getattr(e, "api_key", "")),
                         None)
            if not cloud:
                return JSONResponse({"models": [], "error": "no cloud endpoint with an API key"})
            try:
                async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                    resp = await client.get(f"{cloud.base_url}/models",
                                            headers={"Authorization": f"Bearer {cloud.api_key}"})
                resp.raise_for_status()
                ids = sorted({m["id"].removeprefix("models/") for m in resp.json().get("data", [])})
            except Exception as e:
                return JSONResponse({"models": [], "error": f"could not list models: {type(e).__name__}"})
            # text models only: leave out speech, image, embedding and live-audio variants
            skip = ("tts", "image", "embedding", "audio", "live", "veo", "imagen", "aqa", "robotics", "computer-use")
            model_cache.update(at=time.time(), models=[m for m in ids if m.startswith(("gemini", "gpt", "claude",
                               "deepseek", "mistral")) and not any(x in m for x in skip)])
        return JSONResponse({"models": model_cache["models"]})

    async def llm_generate(request: Request):
        """One model call for other NoteSearch services (the hub's PR reviews), on a named endpoint, metered."""
        try:
            b = await request.json()
            if not isinstance(b, dict) or not isinstance(b.get("prompt"), str) or not b["prompt"]:
                raise ValueError("prompt is required")
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        user = users.parse(request.headers.get(users.HEADER)) or 0  # whose spending (the hub says)
        try:
            text = await run_in_threadpool(
                as_user, user,
                worker.ollama.generate_on, str(b.get("endpoint") or "cloud"), b["prompt"], str(b.get("system") or ""),
                int(b.get("max_tokens") or 4000), str(b.get("purpose") or "other")[:40], str(b.get("model") or ""),
                bool(b.get("json")))
        except Exception as e:  # unavailable endpoint, spending limit, provider error
            return JSONResponse({"error": str(e)[:500]}, 503)
        return JSONResponse({"text": text})

    async def llm_endpoints(request: Request):
        """The AI endpoints as the hub may see them (for choosing a local model): no keys or addresses."""
        return JSONResponse({"endpoints": await run_in_threadpool(worker.ollama.summary)})

    async def llm_web_search(request: Request):
        """A web search for the hub's Ask: Google (Gemini's Google Search tool, on a named endpoint, metered), SearXNG or
        Tavily (websearch.py), as the request's provider says."""
        try:
            b = await request.json()
            if not isinstance(b, dict) or not isinstance(b.get("query"), str) or not b["query"].strip():
                raise ValueError("query is required")
            if len(b["query"]) > 2000:
                raise ValueError("query is too long")
            provider = str(b.get("provider") or "google")
            if provider not in ("google", "searxng", "tavily"):
                raise ValueError("provider must be google, searxng or tavily")
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        user = users.parse(request.headers.get(users.HEADER)) or 0
        try:
            if provider == "searxng":
                r = await run_in_threadpool(websearch.searxng, b["query"].strip())
            elif provider == "tavily":
                r = await run_in_threadpool(websearch.tavily, b["query"].strip())
            else:
                r = await run_in_threadpool(as_user, user, worker.ollama.web_search_on,
                                            str(b.get("endpoint") or "cloud"), b["query"].strip(),
                                            str(b.get("model") or ""))
        except Exception as e:  # unavailable endpoint, not Gemini, spending limit, provider error
            return JSONResponse({"error": str(e)[:500]}, 503)
        return JSONResponse(r)

    async def llm_search_providers(request: Request):
        """Which web search providers can be used: Google (a Gemini endpoint with a key), SearXNG, Tavily."""
        google = any(hasattr(e, "web_search") and getattr(e, "api_key", "")
                     and str(getattr(e, "base_url", "")).startswith("https://generativelanguage.googleapis.com/")
                     for e in worker.ollama.endpoints)
        return JSONResponse({"providers": {"google": google, **websearch.configured()}})

    async def llm_run_code(request: Request):
        """A Python script for the sandbox runner (the hub's run_code). Waits for the answer."""
        try:
            b = await request.json()
            if not isinstance(b, dict) or not isinstance(b.get("code"), str) or not b["code"].strip():
                raise ValueError("code is required")
            if len(b["code"]) > MAX_CODE:
                raise ValueError(f"code is longer than {MAX_CODE} characters")
            limits = {}
            for k, (lo, hi) in CODE_LIMITS.items():
                v = b.get(k)
                if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                    raise ValueError(f"{k} must be a whole number from {lo} to {hi}")
                limits[k] = v
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        user = users.parse(request.headers.get(users.HEADER)) or 0
        payload = {"kind": "python", "model": "python", "code": b["code"], **limits}
        try:
            raw = await run_in_threadpool(sandbox.run, payload, limits["timeout"] + 90, f"hub user {user}", "run_code",
                                          None, None, True)
        except Unreachable as e:
            msg = "no sandbox runner is taking jobs" if "no agent" in str(e) else str(e)
            return JSONResponse({"error": msg}, 503)
        except OllamaError as e:
            return JSONResponse({"error": str(e)[:500]}, 502)
        try:
            return JSONResponse(json.loads(raw))
        except ValueError:
            return JSONResponse({"error": "the sandbox runner sent an answer that isn't JSON"}, 502)

    async def llm_sandbox(request: Request):
        """Whether a sandbox runner is checking in, and what it says about itself (no addresses)."""
        d = sandbox.describe()
        return JSONResponse({"available": sandbox.alive(),
                             "runners": [{"name": n, **{k: v for k, v in info.items() if k != "running"}}
                                         for n, info in d["agent_details"].items()],
                             "pending": d["pending_jobs"], "running": d["running_jobs"]})

    async def sandbox_claim(request: Request):
        """Long poll for the sandbox runner: the next code job, or 204."""
        try:
            body = await request.json()
        except ValueError:
            body = {}
        runner = str(body.get("name") or request.client.host)[:64]
        info = body.get("info") if isinstance(body.get("info"), dict) else None
        if info:  # what the runner says about itself: its version and when its image was built
            info = {k: str(v)[:120] for k, v in info.items() if k in ("version", "engine")}
        job = await run_in_threadpool(sandbox.claim, runner, 25, info)
        return JSONResponse(job) if job else Response(status_code=204)

    async def sandbox_result(request: Request):
        body = await request.json()
        runner = str(body.get("name") or request.client.host)[:64]
        result = body.get("result")
        response = json.dumps(result) if isinstance(result, dict) else None
        ok = sandbox.complete(runner, str(body.get("id")), response, body.get("error"), "python")
        return JSONResponse({"accepted": ok}, 200 if ok else 404)

    async def agent_claim(request: Request):
        """Long poll for remote agents: returns the next AI job, or 204 when none arrived within ~25 seconds."""
        try:
            body = await request.json()
        except ValueError:
            body = {}
        agent = str(body.get("name") or request.client.host)[:64]
        info = body.get("info") if isinstance(body.get("info"), dict) else None
        job = await run_in_threadpool(worker.ollama.queue.claim, agent, 25, _agent_info(info))
        return JSONResponse(job) if job else Response(status_code=204)

    async def agent_result(request: Request):
        body = await request.json()
        agent = str(body.get("name") or request.client.host)[:64]
        model = body.get("model") if isinstance(body.get("model"), str) else ""
        ok = worker.ollama.queue.complete(agent, str(body.get("id")), body.get("response"), body.get("error"), model)
        return JSONResponse({"accepted": ok}, 200 if ok else 404)

    async def get_wake(request: Request):
        waker = getattr(worker.ollama, "waker", None)
        return JSONResponse(waker.describe() if waker else {"state": "off", "settings": edb.wake_settings()})

    async def patch_wake(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            edb.update_wake_settings(body)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        worker.wake.set()
        return await get_wake(request)

    async def wake_now(request: Request):
        waker = getattr(worker.ollama, "waker", None)
        error = waker.wake_now() if waker else "waking is not available"
        if error:
            return JSONResponse({"error": error}, 400)
        return JSONResponse({"sent": True})

    # ------------------------------------------------------------ the job broker (ollama.AgentQueue)

    async def broker_submit(request: Request):
        """Another project's AI job for the GPU PC: waits for the answer (wakes the PC if needed). BROKER_TOKEN."""
        try:
            b = await request.json()
            if not isinstance(b, dict):
                raise ValueError("body must be a JSON object")
            for key in ("model", "prompt", "submitter"):
                if not isinstance(b.get(key), str) or not b[key].strip():
                    raise ValueError(f"{key} is required")
            images = b.get("images") or []
            if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
                raise ValueError("images must be a list of base64 strings")
            max_tokens = int(b.get("max_tokens") or 300)
            context = int(b.get("context") or 4096)
            timeout = min(float(b.get("timeout_seconds") or 900), 3600)
        except (ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, 400)
        queue = worker.ollama.queue
        if not worker.ollama.has_agent():
            return JSONResponse({"error": "no agent endpoint is set up"}, 503)
        payload = {"model": b["model"][:120], "prompt": b["prompt"], "system": str(b.get("system") or ""),
                   "max_tokens": max(1, min(max_tokens, 8192)), "context": max(512, min(context, 131072)),
                   "images": images[:8]}
        waker = getattr(worker.ollama, "waker", None)
        hold = (lambda: not queue.paused and waker.hold()) if waker else None
        started = time.monotonic()
        try:
            text = await run_in_threadpool(queue.run, payload, timeout, b["submitter"].strip(),
                                           str(b.get("purpose") or ""), hold)
        except Exception as e:  # no agent, cancelled, timed out, the agent's error
            return JSONResponse({"error": str(e)[:500]}, 503)
        return JSONResponse({"text": text, "seconds": round(time.monotonic() - started, 1)})

    async def broker_jobs(request: Request):
        q = worker.ollama.queue
        return JSONResponse({"jobs": q.list_jobs(), "paused": q.paused})

    async def broker_cancel(request: Request):
        ok = worker.ollama.queue.cancel(request.path_params["id"])
        return JSONResponse({"cancelled": ok}, 200 if ok else 404)

    async def broker_clear(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        submitter = body.get("submitter") if isinstance(body, dict) else None
        return JSONResponse({"cleared": worker.ollama.queue.clear(submitter if isinstance(submitter, str) else None)})

    async def broker_pause(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("paused"), bool):
                raise ValueError
        except ValueError:
            return JSONResponse({"error": 'body must be {"paused": true|false}'}, 400)
        worker.ollama.queue.pause(body["paused"])
        worker.wake.set()
        return JSONResponse({"paused": body["paused"]})

    def gpu() -> dict:
        """The GPU PC as the System page shows it: wake state, what its agents said, recent events."""
        waker = getattr(worker.ollama, "waker", None)
        queue = worker.ollama.queue
        return {"wake": waker.describe() if waker else None,
                "has_agent_endpoint": worker.ollama.has_agent() if hasattr(worker.ollama, "has_agent") else False,
                **queue.describe(), "jobs": queue.list_jobs(),
                "events": worker.ollama.events.list() if hasattr(worker.ollama, "events") else []}

    async def status(request: Request):
        out = {}
        for name in DEFAULTS:
            settings = edb.settings(name)
            out[name] = {"enabled": settings["enabled"], "model": settings.get("model"), **edb.counts(name),
                         **worker.status[name]}
        return JSONResponse({
            "enrichers": out,
            "ollama": {"available": worker.ollama.available(), "pulling": worker.ollama.pulling,
                       "endpoints": worker.ollama.describe()},
            "notes_snapshot": worker.snapshot_id,
            "gpu": await run_in_threadpool(gpu),
            "last_publish_seconds_ago": None if getattr(worker, "last_publish", None) is None
            else round(time.monotonic() - worker.last_publish),
        })

    async def reprocess(request: Request):
        name = request.path_params["name"]
        if err := _known(name):
            return err
        n = edb.reprocess(name)
        worker.wake.set()
        return JSONResponse({"enricher": name, "marked_for_reprocessing": n})

    async def purge(request: Request):
        name = request.path_params["name"]
        if err := _known(name):
            return err
        n = edb.purge(name)
        worker.wake.set()
        return JSONResponse({"enricher": name, "deleted_results": n})

    async def items(request: Request):
        q = request.query_params
        enricher = q.get("enricher")
        if enricher and (err := _known(enricher)):
            return err
        try:
            limit, offset = min(int(q.get("limit", 50)), 500), int(q.get("offset", 0))
        except ValueError:
            return JSONResponse({"error": "limit and offset must be numbers"}, 400)
        return JSONResponse(edb.items(enricher, q.get("status"), limit, offset))

    # ------------------------------------------------------------ one-time page to enter the cloud API key
    # An admin creates a code (POST /setup/code, admin token); the page /setup/cloud-key?code=... then accepts the
    # key once, from any browser on the network, so the key never has to pass through chat, email or a file.
    key_drop = {"code": None, "expires": 0.0, "failures": 0}

    async def setup_code(request: Request):
        key_drop.update(code=secrets.token_urlsafe(12), expires=time.time() + SETUP_CODE_SECONDS, failures=0)
        return JSONResponse({"code": key_drop["code"], "expires_in_seconds": SETUP_CODE_SECONDS,
                             "path": f"/setup/cloud-key?code={key_drop['code']}"})

    def _code_ok(code: str) -> bool:
        if not key_drop["code"] or time.time() > key_drop["expires"]:
            return False
        if hmac.compare_digest(code.encode(), key_drop["code"].encode()):
            return True
        key_drop["failures"] += 1
        if key_drop["failures"] >= 5:
            key_drop["code"] = None  # too many wrong codes: the admin has to create a new one
        return False

    async def setup_page(request: Request):
        code = request.query_params.get("code", "")
        if request.method == "GET":
            if not _code_ok(code):
                return _page("This link has expired or was already used. Ask for a new one.", 403)
            return _page(SETUP_FORM.replace("{code}", html_escape(code)))
        form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace"))
        code = (form.get("code") or [""])[0]
        key = (form.get("api_key") or [""])[0].strip()
        if not _code_ok(code):
            return _page("This link has expired or was already used. Ask for a new one.", 403)
        if not re.fullmatch(r"[A-Za-z0-9_\-.]{20,200}", key):
            return _page("That doesn't look like an API key (expected 20-200 letters, digits, '-', '_' or '.'). "
                         "<a href='?code=" + html_escape(code) + "'>Try again</a>.", 400)
        key_drop["code"] = None  # single use
        current = edb.ollama_endpoints(default_endpoints)
        updated = [{**e, "api_key": key} if e.get("type") == "openai" else e for e in current]
        if not any(e.get("type") == "openai" for e in updated):
            cloud = next((e for e in default_endpoints if e.get("type") == "openai"), None)
            if cloud:
                updated.append({**cloud, "api_key": key})
        endpoints = _validate_endpoints({"endpoints": updated}, current)
        edb.set_ollama_endpoints(endpoints)
        worker.ollama.set_endpoints(endpoints)
        worker.wake.set()
        log.info("cloud API key set through the one-time setup page")
        return _page(f"Saved. The key ending in <b>…{html_escape(key[-4:])}</b> is now used by the cloud endpoint. "
                     "You can close this page.")

    app = Starlette(routes=[
        Route("/health", health),
        Route("/setup/code", setup_code, methods=["POST"]),
        Route("/setup/cloud-key", setup_page, methods=["GET", "POST"]),
        Route("/config", get_config),
        Route("/config/enrichers/{name}", patch_enricher, methods=["PATCH"]),
        Route("/config/ollama", get_ollama, methods=["GET"]),
        Route("/config/ollama", put_ollama, methods=["PUT"]),
        Route("/config/endpoints/{name}", patch_endpoint, methods=["PATCH"]),
        Route("/cloud", get_cloud, methods=["GET"]),
        Route("/storage", get_storage, methods=["GET"]),
        Route("/cloud", patch_cloud, methods=["PATCH"]),
        Route("/cloud/models", cloud_models, methods=["GET"]),
        Route("/cloud/monthly", get_cloud_monthly, methods=["GET"]),
        Route("/llm/generate", llm_generate, methods=["POST"]),
        Route("/llm/web_search", llm_web_search, methods=["POST"]),
        Route("/llm/web_search", llm_search_providers, methods=["GET"]),
        Route("/llm/run_code", llm_run_code, methods=["POST"]),
        Route("/llm/sandbox", llm_sandbox, methods=["GET"]),
        Route("/llm/endpoints", llm_endpoints, methods=["GET"]),
        Route("/status", status),
        Route("/enrichers/{name}/reprocess", reprocess, methods=["POST"]),
        Route("/enrichers/{name}/purge", purge, methods=["POST"]),
        Route("/items", items),
        Route("/config/wake", get_wake, methods=["GET"]),
        Route("/config/wake", patch_wake, methods=["PATCH"]),
        Route("/wake", wake_now, methods=["POST"]),
        Route("/broker/jobs", broker_submit, methods=["POST"]),
        Route("/broker/jobs", broker_jobs, methods=["GET"]),
        Route("/broker/jobs/{id:str}", broker_cancel, methods=["DELETE"]),
        Route("/broker/clear", broker_clear, methods=["POST"]),
        Route("/broker/pause", broker_pause, methods=["POST"]),
        Route("/agent/claim", agent_claim, methods=["POST"]),
        Route("/agent/result", agent_result, methods=["POST"]),
        Route("/agent/sandbox/claim", sandbox_claim, methods=["POST"]),
        Route("/agent/sandbox/result", sandbox_result, methods=["POST"]),
    ])

    async def auth(scope, receive, send):
        # /setup/cloud-key checks its own one-time code instead of the admin token
        if scope["type"] == "http" and scope["path"] not in ("/health", "/setup/cloud-key"):
            given = dict(scope["headers"]).get(b"authorization", b"")
            if scope["path"].startswith("/agent/"):
                # agents get their own token: it can take AI jobs and return results, nothing else
                ok = expected_agent is not None and hmac.compare_digest(given, expected_agent)
            elif scope["path"] == "/broker/jobs" and scope["method"] in ("GET", "POST") and expected_broker \
                    and hmac.compare_digest(given, expected_broker):
                ok = True  # other projects: submit jobs and see the queue, nothing else
            elif scope["path"].startswith("/llm/") and expected_llm and hmac.compare_digest(given, expected_llm):
                ok = True  # the hub: model calls (metered, within the limits), nothing else
            else:
                ok = hmac.compare_digest(given, expected)
            if not ok:
                return await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
        await app(scope, receive, send)

    return auth
