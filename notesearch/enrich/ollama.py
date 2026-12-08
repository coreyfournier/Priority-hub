"""AI endpoints for the enricher's language-model work, used in priority order.

Three kinds of endpoint, each answering the same generate() call:

- "agent": a remote machine (e.g. a PC with a GPU) that runs Ollama next to a small agent. The agent *pulls* jobs from
  the enricher over HTTP and posts results back, so the remote machine needs no open port and no firewall change.
  The endpoint counts as available while an agent has checked in within the last minute.
- "ollama": an Ollama server the enricher can call directly (the NAS's own).
- "openai": any cloud API with an OpenAI-style /chat/completions route; the default cloud fallback is Google's Gemini
  API (Flash-Lite). Inactive until an API key is configured, so no note text leaves the network before that.
- "anthropic": the Claude API, an optional alternative cloud fallback (also inactive without a key).

The pool tries endpoints in order and moves on when one is unavailable or fails to connect. Local endpoints run the
same model name, so their results are interchangeable; a cloud endpoint uses its own model.
"""
import base64
import contextvars
import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("notesearch.enricher")
HEALTH_RECHECK = 30     # seconds before an endpoint's health is checked again
AGENT_STALE = 60        # an agent that has not checked in for this long counts as gone
AGENT_JOB_TIMEOUT = 900


class OllamaError(Exception):
    pass


class Unreachable(OllamaError):
    """The endpoint could not be used right now; the pool tries the next one."""


def _image_type(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


class BaseEndpoint:
    kind = ""

    def __init__(self, name: str):
        self.name = name
        self.healthy: bool | None = None
        self.checked = 0.0
        self.last_error: str | None = None
        self.requests = 0
        self.pulling: str | None = None

    def check(self) -> bool:
        raise NotImplementedError

    def ensure_model(self, model: str) -> None:
        pass

    def generate(self, model, prompt, system, images, max_tokens, context, purpose="", cloud_model="") -> str:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def _set_health(self, ok: bool, error: str | None = None) -> bool:
        if ok != self.healthy:
            log.info("AI endpoint %s is %s", self.name, "available" if ok else f"unavailable ({error})")
        self.healthy, self.last_error, self.checked = ok, (None if ok else error), time.monotonic()
        return ok

    def describe(self) -> dict:
        return {"name": self.name, "type": self.kind, "healthy": self.healthy, "last_error": self.last_error,
                "requests": self.requests, "pulling": self.pulling}


# ---------------------------------------------------------------- Ollama over HTTP

class OllamaEndpoint(BaseEndpoint):
    kind = "ollama"

    def __init__(self, name: str, url: str, token: str = "", num_thread: int | None = None):
        super().__init__(name)
        self.url = url.rstrip("/")
        self.token = token
        self.num_thread = num_thread
        self.models: set[str] = set()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.client = httpx.Client(timeout=httpx.Timeout(900, connect=5), headers=headers, trust_env=False)

    def _call(self, method: str, path: str, timeout=None, **kwargs) -> httpx.Response:
        try:
            resp = self.client.request(method, f"{self.url}{path}", timeout=timeout or httpx.USE_CLIENT_DEFAULT,
                                       **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadError) as e:
            raise Unreachable(f"{self.name}: {type(e).__name__}") from e
        if resp.status_code in (401, 403):
            raise Unreachable(f"{self.name}: rejected the token (HTTP {resp.status_code})")
        if resp.status_code in (502, 503, 504):
            raise Unreachable(f"{self.name}: gateway error HTTP {resp.status_code}")
        return resp

    def check(self) -> bool:
        try:
            ok = self._call("GET", "/api/version", timeout=5).status_code == 200
            return self._set_health(ok, None if ok else "unexpected response")
        except OllamaError as e:
            return self._set_health(False, str(e))

    def ensure_model(self, model: str) -> None:
        if model in self.models:
            return
        tags = self._call("GET", "/api/tags", timeout=10).json().get("models", [])
        names = {m.get("name") for m in tags} | {m.get("model") for m in tags}
        if model not in names and f"{model}:latest" not in names:
            self.pulling = model
            log.info("downloading model %s on %s", model, self.name)
            try:
                resp = self._call("POST", "/api/pull", json={"model": model, "stream": False},
                                  timeout=httpx.Timeout(3600, connect=5))
                if resp.status_code != 200 or resp.json().get("status") != "success":
                    raise OllamaError(f"{self.name}: pulling {model} failed: {resp.text[:200]}")
            finally:
                self.pulling = None
        self.models.add(model)

    def generate(self, model, prompt, system, images, max_tokens, context, purpose="", cloud_model="") -> str:
        self.ensure_model(model)
        options = {"temperature": 0.2, "num_ctx": context, "num_predict": max_tokens, "repeat_penalty": 1.15}
        if self.num_thread:
            options["num_thread"] = self.num_thread
        body = {"model": model, "prompt": prompt, "system": system, "stream": False, "options": options}
        if images:
            body["images"] = [base64.b64encode(i).decode() for i in images]
        resp = self._call("POST", "/api/generate", json=body)
        if resp.status_code != 200:
            raise OllamaError(f"{self.name}: generate failed ({resp.status_code}): {resp.text[:200]}")
        self.requests += 1
        return (resp.json().get("response") or "").strip()

    def close(self) -> None:
        self.client.close()

    def describe(self) -> dict:
        return {**super().describe(), "url": self.url, "token_set": bool(self.token), "num_thread": self.num_thread}


# ---------------------------------------------------------------- remote agents that pull jobs

@dataclass
class Job:
    id: str
    payload: dict
    created: float = field(default_factory=time.monotonic)
    claimed_by: str | None = None
    claimed_at: float | None = None
    response: str | None = None
    error: str | None = None
    done: threading.Event = field(default_factory=threading.Event)


class AgentQueue:
    """Jobs waiting for remote agents. One queue serves every agent and every "agent" endpoint entry."""

    def __init__(self):
        self.cond = threading.Condition()
        self.pending: deque[Job] = deque()
        self.jobs: dict[str, Job] = {}
        self.agents: dict[str, float] = {}  # agent name -> last check-in (monotonic)
        self.completed = 0

    def last_seen(self) -> float | None:
        with self.cond:
            return max(self.agents.values()) if self.agents else None

    def alive(self) -> bool:
        """An agent checked in recently, or is busy with a job it claimed (long jobs don't count as silence)."""
        seen = self.last_seen()
        if seen is not None and time.monotonic() - seen < AGENT_STALE:
            return True
        with self.cond:
            return any(j.claimed_at and time.monotonic() - j.claimed_at < AGENT_JOB_TIMEOUT for j in self.jobs.values())

    def claim(self, agent: str, wait: float) -> dict | None:
        """Called by an agent (long poll): returns the next job, or None after `wait` seconds."""
        deadline = time.monotonic() + wait
        with self.cond:
            self.agents[agent] = time.monotonic()
            while not self.pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(remaining)
                self.agents[agent] = time.monotonic()
            job = self.pending.popleft()
            job.claimed_by, job.claimed_at = agent, time.monotonic()
            return {"id": job.id, **job.payload}

    def complete(self, agent: str, job_id: str, response: str | None, error: str | None) -> bool:
        with self.cond:
            self.agents[agent] = time.monotonic()
            job = self.jobs.get(job_id)
            if not job:
                return False
            job.response, job.error = response, error
            self.completed += 1
        job.done.set()
        return True

    def run(self, payload: dict, timeout: float) -> str:
        job = Job(uuid.uuid4().hex, payload)
        with self.cond:
            self.jobs[job.id] = job
            self.pending.append(job)
            self.cond.notify_all()
        try:
            started = time.monotonic()
            while not job.done.wait(5):
                if time.monotonic() - started > timeout:
                    raise Unreachable("agent did not finish in time")
                if job.claimed_at is None and not self.alive():
                    raise Unreachable("no agent is taking jobs")
            if job.error:
                raise OllamaError(f"agent {job.claimed_by}: {job.error}")
            return job.response or ""
        finally:
            with self.cond:
                self.jobs.pop(job.id, None)
                if job in self.pending:
                    self.pending.remove(job)

    def describe(self) -> dict:
        now = time.monotonic()
        with self.cond:
            return {"agents": {a: round(now - t) for a, t in self.agents.items()},
                    "pending_jobs": len(self.pending), "running_jobs": len(self.jobs) - len(self.pending),
                    "completed_jobs": self.completed}


class AgentEndpoint(BaseEndpoint):
    kind = "agent"

    def __init__(self, name: str, queue: AgentQueue):
        super().__init__(name)
        self.queue = queue

    def check(self) -> bool:
        return self._set_health(self.queue.alive(), "no agent has checked in within the last minute")

    def generate(self, model, prompt, system, images, max_tokens, context, purpose="", cloud_model="") -> str:
        payload = {"model": model, "prompt": prompt, "system": system, "max_tokens": max_tokens, "context": context,
                   "images": [base64.b64encode(i).decode() for i in images or []]}
        out = self.queue.run(payload, AGENT_JOB_TIMEOUT)
        self.requests += 1
        return out.strip()

    def describe(self) -> dict:
        return {**super().describe(), **self.queue.describe()}


# ---------------------------------------------------------------- Claude API (cloud fallback)

class AnthropicEndpoint(BaseEndpoint):
    kind = "anthropic"

    def __init__(self, name: str, api_key: str = "", model: str = "claude-opus-5-5", effort: str = "low"):
        super().__init__(name)
        self.api_key = api_key
        self.model = model
        self.effort = effort
        self.client = None
        if api_key:
            import anthropic
            self.client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=120)

    meter = None

    def check(self) -> bool:
        if not self.client:
            return self._set_health(False, "no API key configured")
        if self.meter and (reason := self.meter.blocked()):
            return self._set_health(False, reason)
        # no network call: a check would cost nothing but adds latency; failures mark the endpoint unhealthy
        if self.healthy is False and self.last_error and "limit" not in self.last_error \
                and time.monotonic() - self.checked < 600:
            return False
        return self._set_health(True)

    def generate(self, model, prompt, system, images, max_tokens, context, purpose="", cloud_model="") -> str:
        import anthropic

        content = [{"type": "image", "source": {"type": "base64", "media_type": _image_type(i),
                                                "data": base64.standard_b64encode(i).decode()}}
                   for i in images or []]
        content.append({"type": "text", "text": prompt})
        if self.meter and (reason := self.meter.model_blocked(self.model)):
            raise OllamaError(reason)
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=4000,  # room for thinking (always on) plus the short answer the prompt asks for
                system=system or anthropic.NOT_GIVEN,
                output_config={"effort": self.effort},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",  # on a refusal, the API re-runs the request on a fallback model
                messages=[{"role": "user", "content": content}],
            )
        except anthropic.AuthenticationError as e:
            self._set_health(False, "API key rejected")
            raise Unreachable(f"{self.name}: API key rejected") from e
        except anthropic.PermissionDeniedError as e:
            self._set_health(False, "permission denied")
            raise Unreachable(f"{self.name}: permission denied") from e
        except (anthropic.RateLimitError, anthropic.APIConnectionError, anthropic.InternalServerError) as e:
            raise Unreachable(f"{self.name}: {type(e).__name__}") from e
        except anthropic.APIStatusError as e:
            raise OllamaError(f"{self.name}: HTTP {e.status_code}: {e.message[:200]}") from e
        if self.meter:
            self.meter.record(self.name, self.model, purpose, response.usage.input_tokens,
                              response.usage.output_tokens)
        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            raise OllamaError(f"{self.name}: declined (category {category})")
        self.requests += 1
        return "".join(b.text for b in response.content if b.type == "text").strip()

    def describe(self) -> dict:
        return {**super().describe(), "model": self.model, "effort": self.effort, "api_key_set": bool(self.api_key)}


# ---------------------------------------------------------------- OpenAI-compatible cloud APIs

class OpenAICompatEndpoint(BaseEndpoint):
    """Any provider with an OpenAI-style /chat/completions API (Gemini, DeepSeek, Mistral, OpenAI, OpenRouter...).

    Inactive until an API key is configured. The default is Google's Gemini API, whose paid tier does not use
    requests to train models (its free tier does, so the key must belong to a project with billing turned on).
    """
    kind = "openai"
    DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
    DEFAULT_MODEL = "gemini-3.5-flash-lite"  # pinned: "-latest" aliases can change model without notice
    AUTH_BACKOFF = 600  # after a rejected key, wait this long before trying the endpoint again

    def __init__(self, name: str, api_key: str = "", base_url: str = DEFAULT_BASE_URL, model: str = DEFAULT_MODEL,
                 reasoning_effort: str = ""):
        super().__init__(name)
        self.api_key = api_key
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")
        self.model = model or self.DEFAULT_MODEL
        self.reasoning_effort = reasoning_effort
        self.client = httpx.Client(timeout=httpx.Timeout(300, connect=10), trust_env=False,
                                   headers={"Authorization": f"Bearer {api_key}"}) if api_key else None

    meter = None  # set by the pool: records spend and enforces the limits

    def check(self) -> bool:
        if not self.client:
            return self._set_health(False, "no API key configured")
        if self.meter and (reason := self.meter.blocked()):
            return self._set_health(False, reason)
        # no network call (it would add latency); a rejected key keeps the endpoint off for a while
        if self.healthy is False and self.last_error and "rejected" in self.last_error \
                and time.monotonic() - self.checked < self.AUTH_BACKOFF:
            return False
        return self._set_health(True)

    RETRY_WAITS = (2, 5, 10)  # seconds between retries on HTTP 429/503 (Retry-After wins when given)

    def generate(self, model, prompt, system, images, max_tokens, context, purpose="", cloud_model="",
                 json_mode=False) -> str:
        use_model = cloud_model or self.model
        if self.meter and (reason := self.meter.model_blocked(use_model)):
            raise OllamaError(reason)  # this model only: the endpoint stays in service for others
        content = [{"type": "image_url", "image_url": {
                       "url": f"data:{_image_type(i)};base64,{base64.standard_b64encode(i).decode()}"}}
                   for i in images or []]
        content.append({"type": "text", "text": prompt})
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": content}]
        # headroom for models that think before answering; the prompt itself asks for a short answer
        body = {"model": use_model, "messages": messages, "temperature": 0.2, "max_tokens": max(max_tokens, 2000)}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        # brief throttling (429) or overload (503) is common: wait and retry here, honouring Retry-After, rather
        # than failing the request and taking the endpoint out of service
        for attempt in range(len(self.RETRY_WAITS) + 1):
            try:
                resp = self.client.post(f"{self.base_url}/chat/completions", json=body)
            except httpx.HTTPError as e:
                raise Unreachable(f"{self.name}: {type(e).__name__}") from e
            if resp.status_code not in (429, 503) or attempt == len(self.RETRY_WAITS):
                break
            try:
                wait = float(resp.headers.get("Retry-After") or self.RETRY_WAITS[attempt])
            except ValueError:
                wait = self.RETRY_WAITS[attempt]
            log.info("%s: HTTP %s, retrying in %.0fs", self.name, resp.status_code, min(wait, 20))
            time.sleep(min(wait, 20))
        if resp.status_code in (401, 403):
            self._set_health(False, f"API key rejected (HTTP {resp.status_code})")
            raise Unreachable(f"{self.name}: API key rejected (HTTP {resp.status_code})")
        if resp.status_code == 429:
            # still throttled: fail this request, but the endpoint stays in service for the next one
            raise OllamaError(f"{self.name}: rate limited by the provider (HTTP 429) after retries; "
                              f"try again in a minute. {resp.text[:160]}")
        if resp.status_code >= 500:
            raise Unreachable(f"{self.name}: HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise OllamaError(f"{self.name}: HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            data = resp.json()
            choice = data["choices"][0]
        except (ValueError, KeyError, IndexError) as e:
            raise OllamaError(f"{self.name}: unexpected response: {resp.text[:200]}") from e
        if self.meter:
            usage = data.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            # thinking tokens are billed as output; total - prompt covers them where completion_tokens may not
            output_tokens = max(int(usage.get("completion_tokens") or 0),
                                int(usage.get("total_tokens") or 0) - prompt_tokens)
            self.meter.record(self.name, use_model, purpose, prompt_tokens, output_tokens)
        if choice.get("finish_reason") == "content_filter":
            raise OllamaError(f"{self.name}: declined by the provider's content filter")
        message = choice.get("message") or {}
        text = message.get("content") or ""
        if isinstance(text, list):  # some providers return content parts
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        self.requests += 1
        return text.strip()

    def close(self) -> None:
        if self.client:
            self.client.close()

    def describe(self) -> dict:
        return {**super().describe(), "base_url": self.base_url, "model": self.model,
                "reasoning_effort": self.reasoning_effort, "api_key_set": bool(self.api_key)}


# ---------------------------------------------------------------- the pool

def make_endpoint(cfg: dict, queue: AgentQueue, cloud_key: str = "") -> BaseEndpoint:
    kind = cfg.get("type", "ollama")
    if kind == "ollama":
        return OllamaEndpoint(cfg["name"], cfg["url"], cfg.get("token", ""), cfg.get("num_thread"))
    if kind == "agent":
        return AgentEndpoint(cfg["name"], queue)
    if kind == "anthropic":
        return AnthropicEndpoint(cfg["name"], cfg.get("api_key", ""), cfg.get("model") or "claude-opus-5-5",
                                 cfg.get("effort") or "low")
    if kind == "openai":
        return OpenAICompatEndpoint(cfg["name"], cfg.get("api_key") or cloud_key, cfg.get("base_url", ""),
                                    cfg.get("model", ""), cfg.get("reasoning_effort", ""))
    raise ValueError(f"unknown endpoint type {kind}")


# who a model call is for (set around a call made for the hub; 0 for the enricher's own work)
CURRENT_USER: contextvars.ContextVar[int] = contextvars.ContextVar("current_user", default=0)


def as_user(user: int, fn, *args, **kwargs):
    """Run fn with CURRENT_USER set, so its spending is recorded under that person."""
    token = CURRENT_USER.set(user)
    try:
        return fn(*args, **kwargs)
    finally:
        CURRENT_USER.reset(token)


class Meter:
    """Cloud spending: records each request's tokens and estimated cost, and blocks cloud endpoints at the limits."""

    def __init__(self, edb, today):
        self.edb = edb
        self.today = today  # () -> date in the local time zone

    def record(self, endpoint: str, model: str, operation: str, input_tokens: int, output_tokens: int) -> None:
        try:
            self.edb.record_usage(self.today().isoformat(), endpoint, model, operation, input_tokens, output_tokens,
                                  CURRENT_USER.get())
        except Exception:
            log.exception("could not record cloud usage")

    def blocked(self) -> str | None:
        """A reason when a spending limit is reached, else None."""
        settings = self.edb.cloud_settings()
        day = self.today()
        if self.edb.spent(day.isoformat()) >= settings["daily_limit_usd"]:
            return f"daily spending limit of ${settings['daily_limit_usd']:.2f} reached"
        if self.edb.spent(day.replace(day=1).isoformat()) >= settings["monthly_limit_usd"]:
            return f"monthly spending limit of ${settings['monthly_limit_usd']:.2f} reached"
        return None

    def model_blocked(self, model: str) -> str | None:
        """A reason when this model has its own cap and has reached it (Flash models have none)."""
        cap = self.edb.model_cap(model)
        if not cap:
            return None
        day = self.today()
        if self.edb.spent(day.isoformat(), model) >= cap[0]:
            return f"{model} has reached its own daily limit of ${cap[0]:.2f}; use a Flash model or wait until tomorrow"
        if self.edb.spent(day.replace(day=1).isoformat(), model) >= cap[1]:
            return f"{model} has reached its own monthly limit of ${cap[1]:.2f}; use a Flash model"
        return None


class Ollama:
    """Endpoints in priority order (the name is historical: not all of them are Ollama)."""

    def __init__(self, endpoints: list[dict], cloud_key: str = "", meter: Meter | None = None):
        self._lock = threading.Lock()
        self.queue = AgentQueue()
        self.cloud_key = cloud_key
        self.meter = meter
        self.endpoints: list[BaseEndpoint] = []
        self.set_endpoints(endpoints)

    def set_endpoints(self, endpoints: list[dict]) -> None:
        new = [make_endpoint(e, self.queue, self.cloud_key) for e in endpoints]
        for e in new:
            if e.kind in ("openai", "anthropic"):
                e.meter = self.meter
        with self._lock:
            old, self.endpoints = self.endpoints, new
        for e in old:
            e.close()

    def _candidates(self) -> list[BaseEndpoint]:
        with self._lock:
            endpoints = list(self.endpoints)
        now = time.monotonic()
        out = []
        for e in endpoints:
            # agents and cloud endpoints are checked every time: both checks are cheap and change quickly
            if e.healthy is None or now - e.checked > HEALTH_RECHECK or e.kind in ("agent", "openai", "anthropic"):
                e.check()
            if e.healthy:
                out.append(e)
        return out

    def available(self) -> bool:
        return bool(self._candidates())

    @property
    def pulling(self) -> str | None:
        return next((f"{e.pulling} on {e.name}" for e in self.endpoints if e.pulling), None)

    def ensure_model(self, model: str) -> None:
        """Make sure the preferred available endpoint can run the model."""
        for e in self._candidates():
            try:
                e.ensure_model(model)
                return
            except Unreachable as err:
                e._set_health(False, str(err))
        raise OllamaError("no AI endpoint is available")

    def generate(self, model: str, prompt: str, system: str = "", images: list[bytes] | None = None,
                 max_tokens: int = 300, context: int = 4096, purpose: str = "", cloud_model: str = "") -> str:
        """Run on the first available endpoint. purpose names the operation (for spend tracking); cloud_model
        overrides a cloud endpoint's model for this request."""
        errors = []
        for e in self._candidates():
            try:
                return e.generate(model, prompt, system, images, max_tokens, context, purpose=purpose,
                                  cloud_model=cloud_model)
            except Unreachable as err:
                # e.g. the PC went to sleep mid-request: skip it and retry on the next endpoint
                e._set_health(False, str(err))
                log.warning("AI endpoint %s failed (%s); trying the next one", e.name, err)
                errors.append(str(err))
        raise OllamaError("no AI endpoint could run the request" + (f": {'; '.join(errors)}" if errors else ""))

    def generate_on(self, endpoint: str, prompt: str, system: str = "", max_tokens: int = 4000, purpose: str = "",
                    model: str = "", json_mode: bool = False) -> str:
        """Run on one named endpoint (e.g. the cloud one for PR reviews, which small local models can't do well).
        Respects the spending limits like any other cloud request."""
        e = next((x for x in self.endpoints if x.name == endpoint), None)
        if e is None:
            raise OllamaError(f"no AI endpoint named {endpoint}")
        if not e.check():
            raise Unreachable(f"{endpoint} is unavailable: {e.last_error or 'not ready'}")
        kwargs = {"purpose": purpose, "cloud_model": model}
        if e.kind == "openai":
            kwargs["json_mode"] = json_mode
        return e.generate(model, prompt, system, None, max_tokens, 32768, **kwargs)

    def describe(self) -> list[dict]:
        return [e.describe() for e in self.endpoints]
