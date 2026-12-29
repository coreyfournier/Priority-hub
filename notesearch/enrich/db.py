"""enrich.db: enricher settings and one result per (enricher, input). Only the enricher writes it."""
import hashlib
import json


# Defaults for every enricher. Settings other than "enabled" are part of each result's fingerprint, so changing them
# makes the enricher redo its work.
DEFAULTS = {
    "entities": {"enabled": True, "labels": ["PERSON", "ORG", "PRODUCT", "GPE", "EVENT", "LAW", "WORK_OF_ART"]},
    "ocr": {"enabled": True, "languages": "eng", "min_chars": 5},
    "embeddings": {"enabled": True, "model": "BAAI/bge-small-en-v1.5"},
    "links": {"enabled": True, "summarize": True, "model": "qwen2.5:3b", "cloud_model": "", "max_words": 80,
              "refetch_days": 30,
              "max_bytes": 5_000_000, "timeout_seconds": 20, "respect_robots_txt": True, "blocked_domains": [],
              "user_agent": "NoteSearchLinkReader/1.0 (personal note indexer)"},
    "summaries": {"enabled": True, "model": "qwen2.5:3b", "cloud_model": "", "min_chars": 1200, "max_words": 80},
    # which documents may be sensitive (HR, layoffs, pay, health, legal), so the web UI blurs them; small and local
    "sensitivity": {"enabled": True, "model": "qwen2.5:3b", "cloud_model": ""},
    # runs on a named endpoint, like next_steps: "model" is the cloud model. Small local vision models (moondream) got
    # digits, dates and colours wrong, and a large one leaves no room on a 16 GB GPU for anything else
    "image_descriptions": {"enabled": False, "endpoint": "cloud", "model": "gemini-3.5-flash-lite", "max_words": 80},
    # runs on a named endpoint (the cloud one: local 3B models can't follow long transcripts); "model" is the cloud model
    "next_steps": {"enabled": True, "endpoint": "cloud", "model": "gemini-3.5-flash-lite", "max_chars": 120_000,
                   "max_items": 40},
}
# "model" is the local (Ollama) model; "cloud_model" overrides the cloud endpoint's model for this operation ("" means
# the endpoint's own model). Which endpoint runs a request is decided at run time, so cloud_model is not fingerprinted.
# Settings that can be changed without redoing work
NON_FINGERPRINT_SETTINGS = {"enabled", "refetch_days", "timeout_seconds", "max_bytes", "respect_robots_txt",
                            "user_agent", "cloud_model", "endpoint"}

# Cloud spending: a price list of [model, effective day, input, output] (USD per million tokens), edited through the
# admin API, and the limits that switch the cloud endpoint off for the rest of the day or month when reached. A call is
# charged at its model's row with the latest effective day on or before the call's day; each call's cost is worked out
# when it is made and kept, so editing the list never changes earlier days or months. Unknown models use FALLBACK_PRICE.
# Flash models share the limits only. Every other model also has its own [daily, monthly] cap (model_limits, else
# other_model_limit), so an expensive model can't use up the whole budget; its spend still counts toward the totals.
ALWAYS = "2000-01-01"  # the effective day of a price with no start of its own
CLOUD_DEFAULTS = {
    "daily_limit_usd": 1.0,
    "monthly_limit_usd": 10.0,
    "price_list": [
        ["gemini-3.5-flash-lite", ALWAYS, 0.30, 2.50],
        # Google bills gemini-3.5-flash as Gemini 3.6 Flash (the name is served by the newer model), so it has no
        # price of its own on Google's pricing page; 3.6 and 3.8 Flash double on 2027-01-01
        ["gemini-3.5-flash", ALWAYS, 0.75, 3.75],
        ["gemini-3.5-flash", "2027-01-01", 1.50, 7.50],
        ["gemini-3.6-flash", ALWAYS, 0.75, 3.75],
        ["gemini-3.6-flash", "2027-01-01", 1.50, 7.50],
        ["gemini-3.8-flash", ALWAYS, 0.75, 3.75],
        ["gemini-3.8-flash", "2027-01-01", 1.50, 7.50],
        ["gemini-3.1-flash-lite", ALWAYS, 0.25, 1.50],
        ["gemini-2.5-flash-lite", ALWAYS, 0.10, 0.40],
        # Google's Standard price for prompts up to 200k tokens (longer prompts: $4 / $18); gemini-pro-latest is
        # an alias of 3.1 Pro preview
        ["gemini-3.1-pro-preview", ALWAYS, 2.00, 12.00],
        ["gemini-pro-latest", ALWAYS, 2.00, 12.00],
    ],
    "model_limits": {
        "gemini-3.1-pro-preview": [1.00, 4.00],
        "gemini-pro-latest": [1.00, 4.00],
    },
    "other_model_limit": [0.50, 2.00],
}


def is_flash(model: str) -> bool:
    """Flash models (and Flash-Lite) share the overall limits and have no cap of their own."""
    return "flash" in (model or "").lower()
FALLBACK_PRICE = [2.00, 12.00]  # deliberately high, so an unpriced model reaches the limits early
MAX_ATTEMPTS = 5



def fingerprint(enricher: str, version: str, settings: dict, input_fp: str) -> str:
    relevant = {k: v for k, v in settings.items() if k not in NON_FINGERPRINT_SETTINGS}
    raw = json.dumps([enricher, version, relevant, input_fp], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


# enrich.db's repository (enrich/repos/enrich.py). Imported last: it uses the names above.
from .repos.enrich import EnrichRepository, SqliteEnrichDB  # noqa: E402,F401

EnrichDB = SqliteEnrichDB  # the implementation in use
