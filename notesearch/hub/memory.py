"""Memory: short facts and preferences a person asked to be remembered ("remember that my team is Platform").

Ask sees them with every question and saves one only when the person's own question asks it to; other assistants
reach the same memories through the MCP server (remember, recall, forget). The person sees, changes and deletes them
in Settings › Memory. Nothing is saved from search results, web pages or tool output, only from what the person says.

Memory is on for everyone unless they turn it off (ask_memory) or the tool policy (hub/policy.py) does. The limits
(memory_max_entries, memory_max_chars, memory_prompt_chars) are shared settings an admin sees and changes.
"""
from __future__ import annotations

import re
import time
import uuid

from .documents import clean_text
from .policy import Policy
from ..users import OWNER

SOURCES = {"ask", "mcp", "settings"}
# what a question has to say for Ask to save or delete a memory: the person asked, not a page or tool result
ASKED_TO_REMEMBER = re.compile(r"\b(remember|memori[sz]e|keep in mind|don'?t forget|do not forget|note that|"
                               r"make a note|save (this|that)|for future reference|from now on|going forward)\b", re.I)
ASKED_TO_FORGET = re.compile(r"\b(forget|delete|remove|drop|no longer|not anymore|isn'?t true|outdated|"
                             r"remember|memor(y|ies))\b", re.I)


class MemoryRefused(ValueError):
    pass


class Memories:
    def __init__(self, db, settings_fn, user: int = OWNER, now=time.time):
        self.db, self.settings_fn, self.user, self.now = db, settings_fn, user, now
        self.repo = db.repo("memories")
        self.policy = Policy(db)
        self.on_change = lambda: None  # set by the hub: the person's open pages hear about it

    # ------------------------------------------------------------ who may

    def enabled(self) -> bool:
        return self.policy.allowed("memory", self.user, self.settings_fn())

    def why_off(self) -> str:
        """Why memory can't be used, in words for the person ("" when it can)."""
        s = self.settings_fn()
        ok, why = self.policy.permitted("memory", self.user, s)
        if not ok:
            return f"Memory isn't available: {why}." if why else "Memory isn't available."
        if not s.get("ask_memory"):
            return "Memory is turned off. Turn it on in Settings › Ask tools (Memory)."
        return ""

    def _require(self):
        why = self.why_off()
        if why:
            raise MemoryRefused(why)

    # ------------------------------------------------------------ reading

    def list(self, query: str = "", limit: int = 0) -> list[dict]:
        rows = self.repo.list(self.user)
        words = [w for w in re.findall(r"\w+", (query or "").lower()) if len(w) > 1]
        if words:
            scored = [(sum(w in r["text"].lower() for w in words), r) for r in rows]
            rows = [r for n, r in sorted(scored, key=lambda x: -x[0]) if n]
        return rows[:limit] if limit else rows

    def prompt_block(self) -> str:
        """For Ask's instructions: the memories, newest first, in what memory_prompt_chars allows ("" when off)."""
        if not self.enabled():
            return ""
        rows, room = self.repo.list(self.user), int(self.settings_fn().get("memory_prompt_chars", 4000))
        lines = []
        for r in rows:
            line = f"- [{r['id']}] {r['text']}"
            if len(line) + 1 > room:
                break
            room -= len(line) + 1
            lines.append(line)
        more = len(rows) - len(lines)
        return ("\n".join(lines) + (f"\n({more} more not shown: look with recall)" if more else "")) if rows else \
            "(nothing yet)"

    # ------------------------------------------------------------ changing

    def _clean(self, text: str) -> str:
        limit = int(self.settings_fn().get("memory_max_chars", 500))
        text = clean_text(text, 100_000)
        if not text:
            raise MemoryRefused("a memory can't be empty")
        if len(text) > limit:
            raise MemoryRefused(f"a memory is at most {limit} characters (this is {len(text)}); keep it to one short fact")
        return text

    def add(self, text: str, source: str = "settings", ask_id: str = "") -> dict:
        """Saves a memory (the same text again returns the one already kept)."""
        self._require()
        text = self._clean(text)
        for r in self.repo.list(self.user):
            if r["text"].casefold() == text.casefold():
                return {**r, "existing": True}
        limit = int(self.settings_fn().get("memory_max_entries", 100))
        if self.repo.count(self.user) >= limit:
            raise MemoryRefused(f"memory is full ({limit} entries, the limit in Settings): delete one in Settings › "
                              f"Memory, or change one that's out of date")
        m = {"id": uuid.uuid4().hex[:12], "text": text, "source": source if source in SOURCES else "settings",
             "ask_id": ask_id[:40], "created": self.now()}
        self.repo.add(self.user, m)
        self._changed()
        return self.repo.get(self.user, m["id"])

    def update(self, memory_id: str, text: str) -> dict:
        self._require()
        m = self._get(memory_id)
        self.repo.update(self.user, m["id"], self._clean(text), self.now())
        self._changed()
        return self.repo.get(self.user, m["id"])

    def delete(self, memory_id: str) -> dict:
        """Deleting is allowed even with memory turned off, so the person can always clear what's kept."""
        m = self._get(memory_id)
        self.repo.delete(self.user, m["id"])
        self._changed()
        return m

    def _get(self, memory_id: str) -> dict:
        m = self.repo.get(self.user, str(memory_id or "").strip().strip("[]"))
        if not m:
            raise MemoryRefused(f"no such memory: {memory_id}")
        return m

    def _changed(self):
        try:
            self.on_change()
        except Exception:
            pass
