"""The enrichers. Each one lists its inputs from the notes snapshot and turns one input into a result.

An input is (key, input fingerprint, payload). The worker combines the input fingerprint with the enricher's name,
version and settings, and processes the input only when no result has that combined fingerprint.
"""
import datetime
import hashlib
import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .. import embedding, sensitivity
from ..textproc import normalize_url
from .links import LinkReader, Refused
from .ollama import Ollama, OllamaError

log = logging.getLogger("notesearch.enricher")


@dataclass
class Result:
    status: str = "done"  # done, skipped, failed
    reason: str = ""
    text: str = ""  # searchable text added to the index (may be empty)
    data: dict | None = None
    vector: bytes | None = None


@dataclass
class Input:
    key: str
    fp: str
    payload: dict


class Enricher:
    name = ""
    version = "1"
    batch = 1          # inputs per process_batch call
    uses_ollama = False

    def inputs(self, db, settings: dict, blobs: Path) -> list[Input]:
        raise NotImplementedError

    def process_batch(self, items: list[Input], settings: dict) -> list[Result]:
        return [self.process(i, settings) for i in items]

    def process(self, item: Input, settings: dict) -> Result:
        raise NotImplementedError

    def model(self, settings: dict) -> str | None:
        return settings.get("model") if self.uses_ollama else None

    def stale_after(self, settings: dict) -> float | None:
        """Seconds after which a finished result is redone even if nothing changed (None: never)."""
        return None


def _sections(db, min_chars: int = 0):
    return db.execute(
        "SELECT s.section_id, s.heading, s.text, s.fingerprint, d.title FROM sections s JOIN documents d USING (doc_id) "
        "WHERE length(s.text) >= ? ORDER BY d.modified DESC, s.seq", (min_chars,)).fetchall()


def _images(db, blobs: Path) -> list[Input]:
    seen = {}
    for row in db.execute("SELECT attachments FROM documents WHERE attachments != '{}'"):
        for att in json.loads(row[0]).values():
            md5 = att.get("md5")
            if att.get("type") == "image" and md5 and md5 not in seen and (blobs / md5).exists():
                seen[md5] = Input(md5, md5, {"path": str(blobs / md5), "name": att.get("name", "")})
    return list(seen.values())


def _clean(text: str) -> str:
    """Drop empty bullets and filler lines small models sometimes add ("- -", "No decisions or actions listed")."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if re.fullmatch(r"[-*•\s]*", stripped):
            continue
        if re.fullmatch(r"[-*•\s]*(no (specific |explicit )?(decisions|action items|actions)[^.]*\.?)", stripped, re.I):
            continue
        lines.append(line.rstrip())
    return "\n".join(lines).strip()


def _words(text: str, max_words: int) -> str:
    words = text.split()
    return " ".join(words[:max_words]) + (" …" if len(words) > max_words else "")


# ---------------------------------------------------------------- entities (spaCy)

class Entities(Enricher):
    name = "entities"
    batch = 50
    LABELS = {"PERSON": "People", "ORG": "Organizations", "PRODUCT": "Products", "GPE": "Places", "EVENT": "Events",
              "LAW": "Laws", "WORK_OF_ART": "Works"}

    def __init__(self):
        self._nlp = None

    def inputs(self, db, settings, blobs):
        return [Input(r["section_id"], r["fingerprint"], {"text": f"{r['heading']}\n{r['text']}"})
                for r in _sections(db) if r["text"].strip()]

    def process_batch(self, items, settings):
        if self._nlp is None:
            import spacy
            self._nlp = spacy.load("en_core_web_sm", disable=["lemmatizer"])
        wanted = set(settings["labels"])
        results = []
        for doc in self._nlp.pipe((i.payload["text"][:100_000] for i in items), batch_size=16):
            found: dict[str, list[str]] = {}
            for ent in doc.ents:
                name = " ".join(ent.text.split()).strip(" .,:;-'\"")
                if ent.label_ in wanted and len(name) >= 2 and not name.isdigit():
                    found.setdefault(ent.label_, [])
                    if name not in found[ent.label_]:
                        found[ent.label_].append(name)
            text = "; ".join(f"{self.LABELS.get(k, k)}: {', '.join(v)}" for k, v in found.items())
            results.append(Result(text=text, data=found))
        return results


# ---------------------------------------------------------------- OCR (Tesseract)

class OCR(Enricher):
    name = "ocr"
    batch = 4

    def inputs(self, db, settings, blobs):
        return _images(db, blobs)

    def process(self, item, settings):
        try:
            out = subprocess.run(["tesseract", item.payload["path"], "stdout", "-l", settings["languages"]],
                                 capture_output=True, timeout=180)
        except subprocess.TimeoutExpired:
            return Result("failed", "timeout")
        if out.returncode != 0:
            return Result("failed", "tesseract_error", data={"stderr": out.stderr.decode(errors="replace")[-300:]})
        text = re.sub(r"[ \t]+", " ", out.stdout.decode(errors="replace"))
        text = "\n".join(line.strip() for line in text.splitlines() if len(line.strip()) > 1)
        if len(text) < settings["min_chars"]:
            return Result("done", "no_text")
        return Result(text=text[:20_000])


# ---------------------------------------------------------------- embeddings (fastembed)

class Embeddings(Enricher):
    name = "embeddings"
    batch = 32

    def inputs(self, db, settings, blobs):
        return [Input(r["section_id"], r["fingerprint"] + r["title"],
                      {"text": "\n".join(filter(None, [r["title"], r["heading"], r["text"]]))})
                for r in _sections(db)]

    def process_batch(self, items, settings):
        vectors = embedding.embed_passages([i.payload["text"] for i in items], settings["model"])
        return [Result(vector=embedding.to_blob(v), data={"model": settings["model"]}) for v in vectors]


# ---------------------------------------------------------------- summaries (Ollama)

SUMMARY_SYSTEM = ("You summarize personal work notes for later search. Be factual and brief. Use only what the text "
                  "says; never invent names, numbers or decisions.")


class Summaries(Enricher):
    name = "summaries"
    uses_ollama = True

    def __init__(self, ollama: Ollama):
        self.ollama = ollama

    def inputs(self, db, settings, blobs):
        return [Input(r["section_id"], r["fingerprint"], {"title": r["title"], "heading": r["heading"], "text": r["text"]})
                for r in _sections(db, settings["min_chars"])]

    def process(self, item, settings):
        p = item.payload
        prompt = (f"Note title: {p['title']}\nSection: {p['heading'] or '(none)'}\n\n{p['text']}\n\n"
                  f"Summarize this section in at most {settings['max_words']} words. Then list any decisions and action "
                  f"items as short '- ' bullets (omit the list if there are none). Plain text only.")
        try:
            text = self.ollama.generate(settings["model"], prompt, SUMMARY_SYSTEM, max_tokens=settings["max_words"] * 3,
                                        purpose="summaries", cloud_model=settings.get("cloud_model", ""))
        except (OllamaError, Exception) as e:
            return Result("failed", type(e).__name__, data={"error": str(e)[:300]})
        text = _clean(text)
        return Result(text=text) if text else Result("failed", "empty_response")


# ---------------------------------------------------------------- links (public pages only)

class Links(Enricher):
    name = "links"
    batch = 3

    def __init__(self, ollama: Ollama):
        self.ollama = ollama
        self.reader = None
        self._reader_settings = None

    def model(self, settings):
        return settings["model"] if settings.get("summarize") else None

    def stale_after(self, settings):
        return settings["refetch_days"] * 86400

    def inputs(self, db, settings, blobs):
        # one fetch per page however it was written (links indexed before URLs were normalized included)
        urls = sorted({normalize_url(r[0]) for r in db.execute("SELECT DISTINCT url FROM links")})
        return [Input(u, u, {"url": u}) for u in urls]

    def _get_reader(self, settings):
        key = (settings["timeout_seconds"], settings["max_bytes"], settings["respect_robots_txt"],
               tuple(settings["blocked_domains"]), settings["user_agent"])
        if self.reader is None or self._reader_settings != key:
            if self.reader:
                self.reader.close()
            self.reader = LinkReader(timeout=settings["timeout_seconds"], max_bytes=settings["max_bytes"],
                                     respect_robots=settings["respect_robots_txt"],
                                     blocked_domains=settings["blocked_domains"], user_agent=settings["user_agent"])
            self._reader_settings = key
        return self.reader

    def process(self, item, settings):
        url = item.payload["url"]
        try:
            page = self._get_reader(settings).read(url)
        except Refused as e:
            transient = e.reason in ("timeout", "fetch_failed", "dns_failed", "http_error")
            return Result("failed" if transient else "skipped", e.reason, data={"detail": e.detail})
        summary = ""
        if settings.get("summarize"):
            prompt = (f"Web page title: {page.title}\nURL: {page.final_url}\n\n{page.text[:12000]}\n\n"
                      f"In at most {settings['max_words']} words, say what this page is and its key points. Plain text.")
            try:
                summary = self.ollama.generate(settings["model"], prompt, SUMMARY_SYSTEM,
                                               max_tokens=settings["max_words"] * 3, context=6144,
                                               purpose="links", cloud_model=settings.get("cloud_model", ""))
            except Exception as e:
                return Result("failed", "summary_failed", data={"error": str(e)[:300]})
        excerpt = page.text[:1500]
        text = "\n".join(filter(None, [page.title, summary or excerpt]))
        return Result(text=text, data={"title": page.title, "final_url": page.final_url, "summary": summary,
                                       "excerpt": excerpt, "content_type": page.content_type,
                                       "fetched": time.time()})


# ---------------------------------------------------------------- image descriptions (Ollama vision)

class ImageDescriptions(Enricher):
    name = "image_descriptions"
    uses_ollama = True
    # 2: a short prompt. Small vision models (moondream) answer a long, multi-part instruction with nothing at all
    # (one end-of-text token), and invent details when asked for specifics; "Describe this image." works. The text
    # in an image is already captured by OCR.
    version = "2"
    PROMPT = "Describe this image."

    def __init__(self, ollama: Ollama):
        self.ollama = ollama

    def inputs(self, db, settings, blobs):
        return _images(db, blobs)

    @staticmethod
    def _trim(text: str, max_words: int) -> str:
        """At most max_words words, ending at a full sentence when one ends in the last half."""
        words = text.split()
        if len(words) <= max_words:
            return " ".join(words)
        cut = " ".join(words[:max_words])
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("."))
        return cut[:end + 1] if end > len(cut) // 2 else cut + "…"

    def process(self, item, settings):
        try:
            data = Path(item.payload["path"]).read_bytes()
            text = self.ollama.generate(settings["model"], self.PROMPT, images=[data],
                                        max_tokens=settings["max_words"] * 3, purpose="image_descriptions",
                                        cloud_model=settings.get("cloud_model", ""))
        except Exception as e:
            return Result("failed", type(e).__name__, data={"error": str(e)[:300]})
        text = self._trim(text or "", settings["max_words"])
        return Result(text=text) if text else Result("failed", "empty_response")


# ---------------------------------------------------------------- next steps from meetings (cloud model)

NEXT_STEPS_SYSTEM = """You extract next steps from a meeting transcript or meeting summary for a busy engineering leader.
List every concrete next step, action item, follow-up or commitment agreed in the meeting. For each, give:
- "text": the task, as a short imperative sentence that makes sense on its own (include what system or document)
- "owner": the person responsible, by the name used in the meeting (resolve "I'll" to the speaker's name); null if
  nobody was named
- "due": a date (YYYY-MM-DD) if one was stated or clearly implied relative to the meeting date; else null
- "quote": a short exact quote (at most 20 words) from the text that supports it
Don't include things that were only discussed and not agreed. Return JSON only: {"next_steps": [...]}"""
_NEXT_STEPS_HINT = re.compile(r"next steps?|action items?|follow[- ]ups?|to-?dos?|takeaways", re.I)

NOTE_STEPS_SYSTEM = """You find commitments in a note the user wrote for themselves (a busy engineering leader).
List each concrete thing the user, or someone together with them, said they will do or must get done, written as plain
text: "I will…", "Sam and I will name someone", "need to send…", "by Monday…". For each, give:
- "text": the task, as a short imperative sentence that makes sense on its own (include who or what it's about)
- "owner": "me" when the writer is responsible or shares it ("I", "we", "Sam and I"); otherwise the person named
- "due": a date (YYYY-MM-DD) if one was stated or clearly implied, read relative to the note's date ("by Monday" is
  the first Monday after it); else null
- "quote": a short exact quote (at most 20 words) from the note that supports it
Leave out checkbox lines ("- [ ]", "[x]"), which are tracked already, things already done, ideas, questions, and other
people's plans that don't involve the user. Most notes have none: then return {"next_steps": []}.
Return JSON only: {"next_steps": [...]}"""
# a note is read for commitments only when it has wording like this, and only while it is recent
_COMMITMENT = re.compile(
    r"\b(?:i|we)(?:'ll| will| need to| have to| must| should| owe| promised)\b|\b(?:and|&) i will\b|"
    r"\bby (?:mon|tue|wed|thu|fri|sat|sun|tomorrow|next week|end of|eod|eow|the end)|\bneeds? to\b|\bfollow[- ]up\b|"
    r"\b(?:due|deadline)\b", re.I)
NOTE_DAYS = 45


class NextSteps(Enricher):
    """Next steps and who owns them, per meeting transcript (and meeting summaries that list next steps)."""
    name = "next_steps"
    version = "1"

    def __init__(self, ollama: Ollama):
        self.ollama = ollama

    def model(self, settings):
        return None  # runs on the named cloud endpoint, not on local Ollama

    def inputs(self, db, settings, blobs):
        rows = db.execute("SELECT doc_id, title, text, category, meeting_date FROM documents WHERE category IN "
                          "('transcript', 'meeting') AND length(text) >= 200").fetchall()
        out = []
        for r in rows:
            if r["category"] == "meeting" and not _NEXT_STEPS_HINT.search(r["text"]):
                continue  # calendar invites without next steps
            fp = hashlib.sha256(r["text"].encode()).hexdigest()[:20]
            out.append(Input(r["doc_id"], fp, {"title": r["title"], "text": r["text"], "date": r["meeting_date"]}))
        # the user's own recent notes that read like a commitment ("Sam and I will name someone… by Monday")
        since = (datetime.date.today() - datetime.timedelta(days=NOTE_DAYS)).isoformat()
        for r in db.execute("SELECT doc_id, title, text, meeting_date FROM documents WHERE category = 'note' AND "
                            "meeting_date >= ? AND length(text) >= 20", (since,)).fetchall():
            if not _COMMITMENT.search(r["text"]):
                continue
            fp = hashlib.sha256(r["text"].encode()).hexdigest()[:20]
            out.append(Input(r["doc_id"], fp, {"title": r["title"], "text": r["text"], "date": r["meeting_date"],
                                               "note": True}))
        return out

    def process(self, item, settings):
        p = item.payload
        text = p["text"]
        if len(text) > settings["max_chars"]:
            text = text[:settings["max_chars"]] + "\n… (transcript truncated)"
        if p.get("note"):
            day = datetime.date.fromisoformat(p["date"]) if p.get("date") else None
            prompt = f"Note: {p['title']}\nWritten on: {p['date']}{day.strftime(' (%A)') if day else ''}\n\n{text}"
            system = NOTE_STEPS_SYSTEM
        else:
            prompt = f"Meeting: {p['title']}\nMeeting date: {p['date']}\n\n{text}"
            system = NEXT_STEPS_SYSTEM
        try:
            raw = self.ollama.generate_on(settings["endpoint"], prompt, system, max_tokens=4000,
                                          purpose="next_steps", model=settings["model"], json_mode=True)
        except Exception as e:
            return Result("failed", type(e).__name__, data={"error": str(e)[:300]})
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            found = json.loads(m.group(0) if m else raw).get("next_steps", [])
        except (ValueError, AttributeError):
            return Result("failed", "invalid_json", data={"error": raw[:300]})
        steps = []
        for s_ in found[:settings["max_items"]]:
            if not isinstance(s_, dict) or not isinstance(s_.get("text"), str) or not s_["text"].strip():
                continue
            due = s_.get("due") if isinstance(s_.get("due"), str) and re.fullmatch(r"\d{4}-\d\d-\d\d", s_.get("due") or "") else None
            steps.append({"text": s_["text"].strip()[:400],
                          "owner": s_["owner"].strip()[:120] if isinstance(s_.get("owner"), str) and s_["owner"].strip() else None,
                          "due": due, "quote": str(s_.get("quote") or "")[:300]})
        if not steps:
            return Result("done", "none_found", data={"steps": []})
        text = "Next steps:\n" + "\n".join(f"- {x['text']}" + (f" ({x['owner']})" if x["owner"] else "")
                                          + (f", due {x['due']}" if x["due"] else "") for x in steps)
        return Result(text=text, data={"steps": steps})


# ---------------------------------------------------------------- sensitive content (Ollama)

class Sensitivity(Enricher):
    """Whether a document is about a sensitive matter (see notesearch/sensitivity.py). Only documents with sensitive
    words are read, and only the passages around them; the result is "sensitive" or "clear" (never searchable)."""
    name = "sensitivity"
    uses_ollama = True

    def __init__(self, ollama: Ollama):
        self.ollama = ollama

    def inputs(self, db, settings, blobs):
        out = []
        for r in db.execute("SELECT doc_id, title, text, category, notebook FROM documents WHERE encrypted = 0 "
                            "ORDER BY modified DESC"):
            if not sensitivity.checked(r["category"], r["notebook"]) or sensitivity.credentials(r["title"], r["text"]):
                continue  # credentials are blurred by the index without the model
            ex = sensitivity.excerpt(r["title"], r["text"])
            if ex:
                fp = sensitivity.fingerprint(r["title"], ex)
                out.append(Input(r["doc_id"], fp, {"title": r["title"], "excerpt": ex, "fp": fp}))
        return out

    def process(self, item, settings):
        p = item.payload
        prompt = sensitivity.PROMPT.format(title=p["title"] or "(untitled)", excerpt=p["excerpt"])
        try:
            answer = self.ollama.generate(settings["model"], prompt, sensitivity.SYSTEM, max_tokens=60,
                                          purpose="sensitivity", cloud_model=settings.get("cloud_model", ""))
        except Exception as e:
            return Result("failed", type(e).__name__, data={"error": str(e)[:300]})  # stays hidden until checked
        flagged, category, reason = sensitivity.verdict(answer)
        return Result(text="sensitive" if flagged else "clear",
                      data={"fp": p["fp"], "category": category, "reason": reason})


def build(ollama: Ollama) -> dict[str, Enricher]:
    """All enrichers, in the order the worker visits them (cheap ones first)."""
    items = [Entities(), OCR(), Embeddings(), Links(ollama), Sensitivity(ollama), Summaries(ollama),
             ImageDescriptions(ollama), NextSteps(ollama)]
    return {e.name: e for e in items}
