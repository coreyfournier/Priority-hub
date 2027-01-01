"""Enricher service: local enrichment worker plus its admin REST API.

Run: python -m notesearch.enricher
"""
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from . import config
from .enrich import enrichers
from .enrich.api import build_app
from .enrich.db import EnrichDB
from .enrich.ollama import Meter, Ollama, OpenAICompatEndpoint
from .enrich.worker import Worker
from .searchindex import SnapshotReader

log = logging.getLogger("notesearch.enricher")


def main() -> None:
    import uvicorn

    from . import logs
    logs.setup("enricher")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per Ollama/web request is too noisy
    cfg = config.load()
    token = os.environ.get("ADMIN_TOKEN", "")
    if len(token) < 32:
        raise SystemExit("ADMIN_TOKEN must be set to a random string of at least 32 characters")
    out_dir = Path(os.environ.get("ENRICH_OUT_DIR", "/enrich-published"))
    edb = EnrichDB(cfg.data_dir / "enrich.db")
    # Endpoints in priority order; the admin API (PUT /config/ollama) can change them, e.g. to put a GPU PC first
    # Default order: a remote GPU agent when one is checking in, then the NAS's own Ollama, then a cloud API
    # (Gemini Flash-Lite; inactive until an API key is set through PUT /config/ollama or CLOUD_API_KEY).
    default_endpoints = json.loads(os.environ["OLLAMA_ENDPOINTS"]) if os.environ.get("OLLAMA_ENDPOINTS") else [
        {"name": "gpu-agent", "type": "agent"},
        {"name": "nas", "type": "ollama", "url": os.environ.get("OLLAMA_URL", "http://ollama:11434"), "token": "",
         "num_thread": int(os.environ.get("OLLAMA_NUM_THREAD", "4"))},
        {"name": "cloud", "type": "openai", "api_key": os.environ.get("CLOUD_API_KEY", ""),
         "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
         "model": OpenAICompatEndpoint.DEFAULT_MODEL, "reasoning_effort": "low"},
    ]
    # CLOUD_API_KEY (optional) is used by any "openai" endpoint that has no key of its own
    today = lambda: datetime.now(cfg.tz).date()
    ollama = Ollama(edb.ollama_endpoints(default_endpoints), cloud_key=os.environ.get("CLOUD_API_KEY", ""),
                    meter=Meter(edb, today))
    from .enrich.wake import Waker  # wakes the GPU PC (wake-on-LAN) when AI work is waiting for it
    ollama.waker = Waker(edb.wake_settings, ollama.queue, ollama.events)
    reader = SnapshotReader(cfg.published_dir, cfg.local_dir)
    worker = Worker(edb, enrichers.build(ollama), reader, ollama, cfg.published_dir, out_dir)
    worker.start()
    from . import backup  # nightly consistent copies of enrich.db into <data>/backups
    backup.schedule([cfg.data_dir / "enrich.db"], cfg.data_dir / "backups")
    log.info("enricher started; enabled: %s", ", ".join(edb.enabled()))
    log.info("Ollama endpoints in priority order: %s", ", ".join(e["name"] for e in ollama.describe()))
    agent_token = os.environ.get("AGENT_TOKEN", "")
    if agent_token and len(agent_token) < 32:
        raise SystemExit("AGENT_TOKEN must be at least 32 characters (or empty to turn remote agents off)")
    broker_token = os.environ.get("BROKER_TOKEN", "")
    if broker_token and len(broker_token) < 32:
        raise SystemExit("BROKER_TOKEN must be at least 32 characters (or empty to turn job submission off)")
    llm_token = os.environ.get("LLM_TOKEN", "")  # model calls only (the hub); the admin token also works for them
    if len(llm_token) < 32 or llm_token == token:
        raise SystemExit("LLM_TOKEN must be at least 32 characters and differ from the enricher's ADMIN_TOKEN")
    from .enrich.ollama import AgentQueue
    sandbox = AgentQueue(ollama.events)  # code jobs (the hub's run_code) for the sandbox runner beside the GPU agent
    uvicorn.run(build_app(edb, worker, token, default_endpoints, agent_token, today, broker_token, llm_token,
                          sandbox), host=os.environ.get("ADMIN_HOST", "0.0.0.0"), port=int(os.environ.get("ADMIN_PORT", "8766")),
                log_level="warning", log_config=logs.uvicorn_config())


if __name__ == "__main__":
    main()
