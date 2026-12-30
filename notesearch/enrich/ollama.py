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
INTERACTIVE = {"ask"}   # purposes someone is waiting on: their jobs go ahead of background work on the GPU agent
# Local models run every request at one context size (the endpoint's "context", shown in Settings): Ollama reloads a
# model whenever the size changes, which took 6-7 s a time when summaries (4096) and link summaries (6144) alternated,
# and Home Assistant's Ollama integration asks for 8192 too. A prompt too long for it is cut in the middle (see fit).
LOCAL_CONTEXT = 8192
CONTEXT_RANGE = (2048, 131072)


def fit(prompt: str, system: str, max_tokens: int, context: int, images: int = 0) -> str:
    """The prompt cut in the middle to fit the context, keeping its start (title, text) and end (the instructions).
    Tokens are counted cautiously at 3 characters each; an image takes about 1000."""
    room = (context - max_tokens - 256 - 1000 * images) * 3 - len(system or "")
    if len(prompt) <= room:
        return prompt
    mark = "\n\n… (cut to fit) …\n\n"
    keep = max(room, 2000) - len(mark)
    tail = min(keep // 4, 3000)
    return prompt[:keep - tail] + mark + prompt[-tail:]


AGENT_JOB_TRIES = 3     # a job its agent lost this many times (the PC crashes on it?) fails instead of going round again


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

    def served_model(self, model: str, cloud_model: str = "") -> str:
        """The model this endpoint runs for a request (a cloud endpoint has its own, or the request's cloud_model)."""
        return model

    @property
    def local(self) -> bool:
        return self.kind in ("ollama", "agent")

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

    def __init__(self, name: str, url: str, token: str = "", num_thread: int | None = None,
                 context: int | None = None):
        super().__init__(name)
        self.context = context or LOCAL_CONTEXT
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
        prompt = fit(prompt, system, max_tokens, self.context, len(images or []))
        options = {"temperature": 0.2, "num_ctx": self.context, "num_predict": max_tokens, "repeat_penalty": 1.15}
        if self.num_thread:
            options["num_thread"] = self.num_thread
        # think: False - a thinking model (qwen3.5, gemma4) would spend the short answer budget thinking and return
        # nothing; models that don't think ignore it
        body = {"model": model, "prompt": prompt, "system": system, "stream": False, "think": False, "options": options}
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
        return {**super().describe(), "url": self.url, "token_set": bool(self.token), "num_thread": self.num_thread,
                "context": self.context}


# ---------------------------------------------------------------- remote agents that pull jobs

@dataclass
class Job:
    id: str
    payload: dict
    submitter: str = "enricher"   # who asked: the enricher, or another project through the broker API
    purpose: str = ""             # what for, e.g. "summaries"
    created: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.time)
    claimed_by: str | None = None
    claimed_at: float | None = None
    response: str | None = None
    error: str | None = None
    lost: int = 0                 # times its agent asked for new work without having answered it
    served: str = ""              # the model that answered, as the agent reports it (an agent on Basalt runs its own)
    urgent: bool = False          # someone is waiting on it (Ask): queued ahead of background work
    done: threading.Event = field(default_factory=threading.Event)


class AgentQueue:
    """The job broker: AI jobs waiting for remote agents (the GPU PC), from the enricher and from other projects.

    It lives on the NAS, which is always on, so work can be queued while the PC sleeps; agents pull from it. The
    System page lists every job with its place and what holds it up, and can cancel jobs, clear the queue or pause it.
    """

    def __init__(self, events=None):
        self.cond = threading.Condition()
        self.pending: deque[Job] = deque()
        self.jobs: dict[str, Job] = {}
        self.agents: dict[str, float] = {}  # agent name -> last check-in (monotonic)
        self.polls: dict[str, int] = {}  # agent name -> its newest claim; older ones still waiting get nothing
        self.completed = 0
        self.cancelled = 0
        self.paused = False  # agents get no jobs; the enricher's agent endpoint counts as unavailable
        self.events = events  # wake.Events: check-ins after a silence, for the System page
        self.waker = None     # wake.Waker: what the PC is doing, for the reasons a job waits
        # what each agent last said about itself (version, loaded models, GPU) and its work today
        self.info: dict[str, dict] = {}
        self.work: dict[str, dict] = {}

    def _event(self, text: str) -> None:
        if self.events is not None:
            self.events.add(text)

    def _checked_in(self, agent: str, info: dict | None = None) -> None:
        """Under self.cond. Notes an agent's check-in and logs one that comes back after a silence."""
        now = time.monotonic()
        last = self.agents.get(agent)
        if last is None or now - last >= AGENT_STALE:
            self._event(f"agent {agent} checked in" + (" (first time since the enricher started)"
                                                      if last is None else ""))
        self.agents[agent] = now
        if info:
            self.info[agent] = {k: info[k] for k in ("version", "models", "gpu", "ollama", "engine", "woke")
                                if k in info}

    def _count(self, agent: str, job: Job) -> None:
        today = time.strftime("%Y-%m-%d")
        w = self.work.get(agent)
        if not w or w["day"] != today:
            w = self.work[agent] = {"day": today, "jobs": 0, "failed": 0, "seconds": 0.0}
        w["jobs"] += 1
        w["failed"] += bool(job.error)
        took = time.monotonic() - (job.claimed_at or time.monotonic())
        w["seconds"] += took
        w["last"] = {"model": job.served or job.payload.get("model"), "seconds": round(took, 1), "at": time.time(),
                     "failed": bool(job.error), "submitter": job.submitter}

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

    def claim(self, agent: str, wait: float, info: dict | None = None) -> dict | None:
        """Called by an agent (long poll): returns the next job, or None after `wait` seconds. info is what the
        agent says about itself (newer agents send it)."""
        deadline = time.monotonic() + wait
        with self.cond:
            self._checked_in(agent, info)
            poll = self.polls[agent] = self.polls.get(agent, 0) + 1
            self._take_back(agent)
            self.cond.notify_all()  # an older claim of this agent (its connection broke) stops waiting
            while not self.pending or self.paused:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(remaining)
                if self.polls[agent] != poll:
                    return None  # nobody is listening to this one any more: a job given here would be lost
                self.agents[agent] = time.monotonic()
            job = self.pending.popleft()
            job.claimed_by, job.claimed_at = agent, time.monotonic()
            return {"id": job.id, **job.payload}

    def _take_back(self, agent: str) -> None:
        """Under self.cond. An agent runs one job at a time and reports it before asking for the next, so a job it
        still has when it asks was lost on the way (the connection broke, the agent restarted): back to the front of
        the queue, instead of holding everything up until it times out."""
        for job in [j for j in self.jobs.values() if j.claimed_by == agent and not j.done.is_set()]:
            job.lost += 1
            if job.lost >= AGENT_JOB_TRIES:
                job.error = f"lost {job.lost} times without an answer"
                self._event(f"gave up on a {job.payload.get('model')} job agent {agent} lost {job.lost} times")
                job.done.set()
                continue
            job.claimed_by = job.claimed_at = None
            self.pending.appendleft(job)
            self._event(f"agent {agent} lost a {job.payload.get('model')} job; it is queued again")

    def complete(self, agent: str, job_id: str, response: str | None, error: str | None, model: str = "") -> bool:
        """An agent's answer. model: the model that answered, when the agent says (older agents don't)."""
        with self.cond:
            self.agents[agent] = time.monotonic()
            job = self.jobs.get(job_id)
            if not job or job.done.is_set():  # unknown, or cancelled while it ran
                return False
            if job in self.pending:  # taken back, but the answer made it after all
                self.pending.remove(job)
            job.response, job.error = response, error
            job.served = model[:80] if isinstance(model, str) else ""
            self.completed += 1
            self._count(agent, job)
        job.done.set()
        return True

    # ------------------------------------------------------------ control (the System page)

    def cancel(self, job_id: str, why: str = "cancelled") -> bool:
        """Ends a job: a queued one never runs; a running one's answer is thrown away (the PC still finishes it)."""
        with self.cond:
            job = self.jobs.get(job_id)
            if not job or job.done.is_set():
                return False
            if job in self.pending:
                self.pending.remove(job)
            job.error = why
            self.cancelled += 1
        job.done.set()
        return True

    def clear(self, submitter: str | None = None) -> int:
        """Cancels every queued job (or one submitter's); running jobs are left to finish."""
        with self.cond:
            ids = [j.id for j in self.pending if submitter is None or j.submitter == submitter]
        n = sum(self.cancel(i, "cleared from the queue") for i in ids)
        if n:
            self._event(f"cleared {n} queued job(s)" + (f" from {submitter}" if submitter else ""))
        return n

    def pause(self, paused: bool) -> None:
        with self.cond:
            changed = paused != self.paused
            self.paused = paused
            self.cond.notify_all()
        if changed:
            self._event("queue paused: agents get no jobs, the enricher's AI work falls back" if paused
                        else "queue resumed")

    # ------------------------------------------------------------ submitting

    def run(self, payload: dict, timeout: float, submitter: str = "enricher", purpose: str = "",
            hold=None, meta: dict | None = None, urgent: bool = False) -> str:
        """Queues a job and waits for its answer. hold (the broker's jobs): called while no agent is there; True
        means the PC is being woken, so keep waiting instead of giving up. meta, when given, gets "model": the model
        the agent says answered ("" if it didn't say). urgent (someone is waiting on it, e.g. Ask): it goes ahead of
        background work, behind other urgent jobs."""
        job = Job(uuid.uuid4().hex, payload, submitter=submitter[:40], purpose=purpose[:40], urgent=urgent)
        with self.cond:
            self.jobs[job.id] = job
            if urgent:
                ahead = sum(1 for j in self.pending if j.urgent)
                self.pending.insert(ahead, job)
            else:
                self.pending.append(job)
            self.cond.notify_all()
        try:
            started = time.monotonic()
            while not job.done.wait(5):
                if time.monotonic() - started > timeout:
                    raise Unreachable("agent did not finish in time")
                if job.claimed_at is None and not self.alive() and not (hold and hold()):
                    raise Unreachable("no agent is taking jobs")
            if job.error:
                if job.claimed_by is None or job.error.startswith(("cancelled", "cleared")):
                    raise Unreachable(f"job {job.error}")
                raise OllamaError(f"agent {job.claimed_by}: {job.error}")
            if meta is not None:
                meta["model"] = job.served
            return job.response or ""
        finally:
            with self.cond:
                self.jobs.pop(job.id, None)
                if job in self.pending:
                    self.pending.remove(job)

    # ------------------------------------------------------------ observing

    def _blocked(self, position: int) -> str:
        """Under self.cond: why a queued job at this position isn't running yet."""
        if self.paused:
            return "the queue is paused"
        now = time.monotonic()
        alive = any(now - t < AGENT_STALE for t in self.agents.values()) or any(
            j.claimed_at for j in self.jobs.values())
        if not alive:
            state = self.waker.state() if self.waker else "off"
            return {"waking": "the GPU PC is waking up", "asleep": "the GPU PC is asleep",
                    "no answer": "the GPU PC didn't answer the last wake"}.get(state, "no GPU PC is checking in")
        running = sum(1 for j in self.jobs.values() if j.claimed_at is not None)
        if position:
            return f"behind {position} queued job(s)" + (f" and {running} running" if running else "")
        return f"next; waiting for the {running} running job(s) to finish" if running else "next; about to be taken"

    def list_jobs(self) -> list[dict]:
        now = time.monotonic()
        with self.cond:
            out = []
            for j in self.jobs.values():
                if j.done.is_set():
                    continue
                queued = j.claimed_at is None
                position = list(self.pending).index(j) if queued and j in self.pending else None
                out.append({"id": j.id, "submitter": j.submitter, "purpose": j.purpose,
                            "model": j.payload.get("model"), "state": "queued" if queued else "running",
                            "position": position, "waited_seconds": round(now - j.created),
                            "running_seconds": None if queued else round(now - j.claimed_at),
                            "agent": j.claimed_by,
                            "blocked_by": self._blocked(position or 0) if queued else None})
        return sorted(out, key=lambda x: (x["state"] != "running", x["position"] or 0))

    def describe(self) -> dict:
        now = time.monotonic()
        with self.cond:
            running = [j for j in self.jobs.values() if j.claimed_at is not None and not j.done.is_set()]
            return {"agents": {a: round(now - t) for a, t in self.agents.items()},
                    "pending_jobs": len(self.pending), "running_jobs": len(running),
                    "completed_jobs": self.completed, "cancelled_jobs": self.cancelled, "paused": self.paused,
                    "agent_details": {a: {"seen_seconds_ago": round(now - t), **self.info.get(a, {}),
                                          "today": {k: (round(v) if k == "seconds" else v)
                                                    for k, v in self.work.get(a, {}).items()
                                                    if k != "day"} if self.work.get(a, {}).get("day")
                                          == time.strftime("%Y-%m-%d") else {"jobs": 0, "failed": 0, "seconds": 0},
                                          "running": [{"model": j.payload.get("model"), "submitter": j.submitter,
                                                       "seconds": round(now - j.claimed_at)}
                                                      for j in running if j.claimed_by == a]}
                                      for a, t in self.agents.items()}}


class AgentEndpoint(BaseEndpoint):
    kind = "agent"

    def __init__(self, name: str, queue: AgentQueue, context: int | None = None):
        super().__init__(name)
        self.queue = queue
        self.context = context or LOCAL_CONTEXT
        self._served = threading.local()  # per thread: the model the agent says ran the last request

    def served_model(self, model: str, cloud_model: str = "") -> str:
        """The model the agent reported (an agent on Basalt runs its one model whatever was asked), else the request's."""
        return getattr(self._served, "value", "") or model

    def check(self) -> bool:
        if self.queue.paused:
            return self._set_health(False, "the job queue is paused")
        return self._set_health(self.queue.alive(), "no agent has checked in within the last minute")

    def generate(self, model, prompt, system, images, max_tokens, context, purpose="", cloud_model="") -> str:
        prompt = fit(prompt, system, max_tokens, self.context, len(images or []))
        payload = {"model": model, "prompt": prompt, "system": system, "max_tokens": max_tokens, "context": self.context,
                   "think": False, "images": [base64.b64encode(i).decode() for i in images or []]}
        self._served.value = ""
        meta: dict = {}
        out = self.queue.run(payload, AGENT_JOB_TIMEOUT, purpose=purpose, meta=meta, urgent=purpose in INTERACTIVE)
        self._served.value = meta.get("model", "")
        self.requests += 1
        return out.strip()

    def describe(self) -> dict:
        return {**super().describe(), **self.queue.describe(), "context": self.context}


# ---------------------------------------------------------------- Claude API (cloud fallback)

class AnthropicEndpoint(BaseEndpoint):
    kind = "anthropic"

    def served_model(self, model: str, cloud_model: str = "") -> str:
        return self.model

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

# Grounding with Google Search on Gemini 3 and later: billed per search the model runs, $14 per 1,000 after a monthly
# free allowance. The free allowance is not counted here, so the spending limits err on the safe side.
SEARCH_USD = 0.014
WEB_SEARCH_SYSTEM = ("Search the web and report what reliable sources say about the request: facts, product features, "
                     "documentation, versions and dates. Prefer official documentation. Be concise and factual; say "
                     "plainly when the sources don't settle it.")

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

    def served_model(self, model: str, cloud_model: str = "") -> str:
        return cloud_model or self.model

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
        resp = self._post(f"{self.base_url}/chat/completions", body)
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

    def _post(self, url: str, body: dict, headers: dict | None = None) -> httpx.Response:
        """POST, retrying brief throttling (429) or overload (503) with Retry-After, rather than failing the request and
        taking the endpoint out of service. Raises on any other failure; returns a 200 response. A header given as
        empty is left out (Gemini's native API takes its key in x-goog-api-key, not as a Bearer token)."""
        for attempt in range(len(self.RETRY_WAITS) + 1):
            try:
                req = self.client.build_request("POST", url, json=body)
                for k, v in (headers or {}).items():
                    if v:
                        req.headers[k] = v
                    else:
                        req.headers.pop(k, None)
                resp = self.client.send(req)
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
        return resp

    def web_search(self, query: str, model: str = "", purpose: str = "web_search") -> dict:
        """Search the public web with Gemini's Google Search tool: {"text": what the pages say, "sources": [{title,
        url}], "queries": [what was searched]}. Only on Google's Gemini API (its native API: the OpenAI-compatible one
        can't search). Metered: the model's tokens plus SEARCH_USD for each search it ran."""
        if not self.client:
            raise OllamaError(f"{self.name}: no API key configured")
        if not self.base_url.startswith("https://generativelanguage.googleapis.com/"):
            raise OllamaError(f"{self.name}: web search needs Google's Gemini API")
        use_model = model or self.model
        if self.meter and (reason := self.meter.blocked() or self.meter.model_blocked(use_model)):
            raise OllamaError(reason)
        native = self.base_url.removesuffix("/openai")
        body = {"contents": [{"role": "user", "parts": [{"text": query}]}], "tools": [{"google_search": {}}],
                "systemInstruction": {"parts": [{"text": WEB_SEARCH_SYSTEM}]},
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 3000}}
        resp = self._post(f"{native}/models/{use_model}:generateContent", body,
                          headers={"x-goog-api-key": self.api_key, "Authorization": ""})
        try:
            data = resp.json()
            cand = data["candidates"][0]
        except (ValueError, KeyError, IndexError) as e:
            raise OllamaError(f"{self.name}: unexpected response: {resp.text[:200]}") from e
        grounding = cand.get("groundingMetadata") or {}
        queries = [q for q in grounding.get("webSearchQueries") or [] if isinstance(q, str) and q.strip()]
        if self.meter:
            u = data.get("usageMetadata") or {}
            self.meter.record(self.name, use_model, purpose,
                              int(u.get("promptTokenCount") or 0) + int(u.get("toolUsePromptTokenCount") or 0),
                              int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0),
                              extra_usd=len(queries) * SEARCH_USD)
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or []
                       if isinstance(p, dict) and not p.get("thought"))
        sources, seen = [], set()
        for ch in grounding.get("groundingChunks") or []:
            web = ch.get("web") if isinstance(ch, dict) else None
            if isinstance(web, dict) and str(web.get("uri", "")).startswith("https://") and web["uri"] not in seen:
                seen.add(web["uri"])
                sources.append({"title": str(web.get("title") or web["uri"])[:200], "url": web["uri"]})
        self.requests += 1
        return {"text": text.strip(), "sources": sources[:10], "queries": queries}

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
        return OllamaEndpoint(cfg["name"], cfg["url"], cfg.get("token", ""), cfg.get("num_thread"), cfg.get("context"))
    if kind == "agent":
        return AgentEndpoint(cfg["name"], queue, cfg.get("context"))
    if kind == "anthropic":
        return AnthropicEndpoint(cfg["name"], cfg.get("api_key", ""), cfg.get("model") or "claude-opus-5-5",
                                 cfg.get("effort") or "low")
    if kind == "openai":
        return OpenAICompatEndpoint(cfg["name"], cfg.get("api_key") or cloud_key, cfg.get("base_url", ""),
                                    cfg.get("model", ""), cfg.get("reasoning_effort", ""))
    raise ValueError(f"unknown endpoint type {kind}")


# who a model call is for (set around a call made for the hub; 0 for the enricher's own work)
CURRENT_USER: contextvars.ContextVar[int] = contextvars.ContextVar("current_user", default=0)


# Set by the enrichment worker around background work: where it may run when no agent is there (wake.FALLBACKS).
# Unset (requests from the hub, e.g. Ask and PR reviews): the endpoints' own order.
FALLBACK: contextvars.ContextVar[str | None] = contextvars.ContextVar("fallback", default=None)
CLOUD_KINDS = ("openai", "anthropic")


def route(endpoints: list, fallback: str | None) -> list:
    """The endpoints background work may use, in the order to try them: agents always first."""
    if fallback == "nas":
        return [e for e in endpoints if e.kind not in CLOUD_KINDS]
    if fallback == "cloud_only":  # the PC's agents, then the cloud: the NAS's own model is never used
        return [e for e in endpoints if e.kind != "ollama"]
    if fallback == "cloud":
        rank = {"agent": 0, "openai": 1, "anthropic": 1}
        return sorted(endpoints, key=lambda e: rank.get(e.kind, 2))  # stable: keeps the order within each group
    return endpoints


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

    def record(self, endpoint: str, model: str, operation: str, input_tokens: int, output_tokens: int,
               extra_usd: float = 0.0) -> None:
        try:
            self.edb.record_usage(self.today().isoformat(), endpoint, model, operation, input_tokens, output_tokens,
                                  CURRENT_USER.get(), extra_usd=extra_usd)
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
        from .wake import Events
        self._lock = threading.Lock()
        self.events = Events()
        self.queue = AgentQueue(self.events)
        self.waker = None  # wake.Waker, set by the enricher when it starts
        self.cloud_key = cloud_key
        self.meter = meter
        self.endpoints: list[BaseEndpoint] = []
        self.set_endpoints(endpoints)
        self._used = threading.local()  # per thread: the last model that answered, for stamping results

    def reset_used(self) -> None:
        self._used.value = None

    def used(self) -> tuple[str, str, bool] | None:
        """(model, endpoint name, local) of the last successful generate on this thread since reset_used."""
        return getattr(self._used, "value", None)

    def _note_used(self, e: BaseEndpoint, model: str, cloud_model: str) -> None:
        self._used.value = (e.served_model(model, cloud_model), e.name, e.local)

    def has_agent(self) -> bool:
        with self._lock:
            return any(e.kind == "agent" for e in self.endpoints)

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
            endpoints = route(list(self.endpoints), FALLBACK.get())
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
                out = e.generate(model, prompt, system, images, max_tokens, context, purpose=purpose,
                                 cloud_model=cloud_model)
                self._note_used(e, model, cloud_model)
                return out
            except Unreachable as err:
                # e.g. the PC went to sleep mid-request: skip it and retry on the next endpoint
                e._set_health(False, str(err))
                log.warning("AI endpoint %s failed (%s); trying the next one", e.name, err)
                errors.append(str(err))
        raise OllamaError("no AI endpoint could run the request" + (f": {'; '.join(errors)}" if errors else ""))

    def generate_on(self, endpoint: str, prompt: str, system: str = "", max_tokens: int = 4000, purpose: str = "",
                    model: str = "", json_mode: bool = False, images: list[bytes] | None = None) -> str:
        """Run on one named endpoint (e.g. the cloud one for PR reviews, which small local models can't do well, and
        image descriptions). Respects the spending limits like any other cloud request."""
        e = next((x for x in self.endpoints if x.name == endpoint), None)
        if e is None:
            raise OllamaError(f"no AI endpoint named {endpoint}")
        if not e.check():
            raise Unreachable(f"{endpoint} is unavailable: {e.last_error or 'not ready'}")
        kwargs = {"purpose": purpose, "cloud_model": model}
        if e.kind == "openai":
            kwargs["json_mode"] = json_mode
        out = e.generate(model, prompt, system, images, max_tokens, 32768, **kwargs)
        self._note_used(e, model, model)
        return out

    def web_search_on(self, endpoint: str, query: str, model: str = "") -> dict:
        """Search the web on one named endpoint (Gemini only), within the spending limits."""
        e = next((x for x in self.endpoints if x.name == endpoint), None)
        if e is None:
            raise OllamaError(f"no AI endpoint named {endpoint}")
        if not hasattr(e, "web_search"):
            raise OllamaError(f"{endpoint} can't search the web (it needs Google's Gemini API)")
        if not e.check():
            raise Unreachable(f"{endpoint} is unavailable: {e.last_error or 'not ready'}")
        return e.web_search(query, model)

    def describe(self) -> list[dict]:
        return [e.describe() for e in self.endpoints]

    def summary(self) -> list[dict]:
        """What the hub may know of the endpoints (no keys, addresses or job lists): name, type, whether it is up,
        its context for a local one, and the model a GPU agent is running."""
        out = []
        for e in self.endpoints:
            e.check()
            d = {"name": e.name, "type": e.kind, "local": e.local, "healthy": bool(e.healthy),
                 "error": e.last_error or "", "context": getattr(e, "context", None) if e.local else None, "model": ""}
            if e.kind == "agent":
                info = e.queue.describe().get("agent_details", {})
                live = sorted(info.values(), key=lambda a: a.get("seen_seconds_ago", 1e9))
                d["model"] = next((m.get("name") or "" for a in live for m in a.get("models") or []), "")
                d["engine"] = next((a.get("engine") or "" for a in live if a.get("engine")), "")
            elif e.kind != "ollama":
                d["model"] = getattr(e, "model", "") or ""
            out.append(d)
        return out
