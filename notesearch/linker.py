"""Link each meeting transcript to the note section where the user wrote about that meeting.

Candidates:
- transcripts attached to a note: that note's sections
- other transcripts (Zoom, Teams, folders): note sections dated the same day (or the day before or after)

Features, each from 0 to 1:
- people: the transcript's speakers (minus the user) who appear in the section's people
- heading: the section heading names a speaker (a "Sam" or "Sam 1:1" section), or shares words with the
  transcript's title ("Deploy pipeline sync" vs "CI Pipeline Migration Plan")
- terms: the transcript's most distinctive words found in the section
- meaning: cosine similarity of the transcript's and the section's embeddings, when both exist

Score = weighted mean of the available features, times 0.8 when the dates are a day apart.
- attached transcripts link to their note's best section (method "attached")
- other transcripts link automatically above AUTO_SCORE with a clear margin, or become suggestions above
  SUGGEST_SCORE

The user's decisions, published by the hub, always win: confirm (link) or reject (never link that pair).
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import date, timedelta

from . import store
from .users import OWNER

AUTO_SCORE = 0.5
AUTO_MARGIN = 0.1
SUGGEST_SCORE = 0.28
# topic (terms, meaning) outweighs people: sections often name people who were not in that meeting
WEIGHTS = {"people": 0.2, "heading": 0.25, "terms": 0.35, "meaning": 0.2}
STOP = set("""about above after again against all also and any are because been before being below between both but
call can could did does doing down during each few for from further had has have having her here hers him his how
into its it's itself just like more most need needs not now off once only other our ours out over own same she
should some such than that the their them then there these they this those through too under until very was were
what when where which while who whom why will with would you your yeah okay right think know going really thing
things want gonna kind sort mean well good sure because maybe something actually little lot get got make made see
said says say let let's one two three yes we're they're that's there's i'm you're don't can't it's what's meeting
sync plan notes transcript recording zoom teams great done good work today already probably important time
working experience person everybody level conversation team stuff guys folks basically literally obviously
definitely exactly totally pretty much many lots point question questions talk talking talked looking look
start started understand different able happen happening come came hear heard able""".split())
_WORD = re.compile(r"[a-z][a-z0-9\-]{3,}")
_SPEAKER = re.compile(r"^([A-Z][\w.'\-]+(?: [A-Z][\w.'\-]+){0,3}):\s+\S")
_SPEAKER_PREFIX = re.compile(r"^[A-Z][\w.'\-]+(?: [A-Z][\w.'\-]+){0,3}:\s+")
ONE_ON_ONE_WORDS = {"1", "on", "one", "with", "and", "chat", "sync", "call", "check", "in", "catch", "up"}


def _first(name: str) -> str:
    return (name or "").strip().split(" ")[0].lower()


def _words(text: str) -> list[str]:
    return [w for w in _WORD.findall((text or "").lower()) if w not in STOP]


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _vector(conn, section_ids: list[str]):
    import numpy as np
    rows = []
    for sid in section_ids:
        r = conn.execute("SELECT vector FROM vectors WHERE section_id = ?", (sid,)).fetchone()
        if r:
            rows.append(np.frombuffer(r[0], dtype=np.float32))
    if not rows:
        return None
    m = np.mean(np.vstack(rows), axis=0)
    return m / (np.linalg.norm(m) or 1.0)


def link_all(conn, overrides: list[dict], owner_names: list[str]) -> set[str]:
    """Recompute every transcript's links. Returns the ids of documents whose links changed (transcripts and
    notes), so their search entries can be refreshed.

    Each person's transcripts are matched only to their own notes. owner_names are the owner's (user 1); overrides
    carry the user_id of whoever made them."""
    old = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute(
        "SELECT transcript_id, section_id, status, round(score, 3) FROM transcript_links")}
    new: dict[tuple[str, str], tuple] = {}
    for (user,) in conn.execute("SELECT DISTINCT user_id FROM documents").fetchall():
        mine = [o for o in overrides if o.get("user_id", OWNER) == user]
        new.update(_link_user(conn, user, mine, owner_names if user == OWNER else []))
    conn.execute("DELETE FROM transcript_links")
    conn.executemany("INSERT INTO transcript_links VALUES (?, ?, ?, ?, ?, ?)",
                     [(k[0], k[1], round(v[0], 3), v[1], v[2], json.dumps({x: (round(y, 2) if isinstance(y, float) else y) for x, y in v[3].items()}))
                      for k, v in new.items()])
    changed = set()
    for k in set(old) | set(new):
        if old.get(k) != ((new[k][2], round(new[k][0], 3)) if k in new else None):
            changed.add(k[0])
            row = conn.execute("SELECT doc_id FROM sections WHERE section_id = ?", (k[1],)).fetchone()
            if row:
                changed.add(row[0])
    return changed


def _link_user(conn, user: int, overrides: list[dict], owner_names: list[str]) -> dict[tuple[str, str], tuple]:
    """One person's transcript links: (transcript_id, section_id) -> (score, method, status, details)."""
    owners = {o.lower() for o in owner_names} | {_first(o) for o in owner_names}
    rejected = {(o["transcript_id"], o["section_id"]) for o in overrides if o["action"] == "reject"}
    confirmed = {(o["transcript_id"], o["section_id"]) for o in overrides if o["action"] == "confirm"}
    # document frequency of words over note sections, for "distinctive" terms
    df, n_sections = Counter(), 0
    for (text,) in conn.execute("SELECT s.text FROM sections s JOIN documents d USING (doc_id) WHERE d.user_id = ? AND "
                                "d.category = 'note'", (user,)):
        df.update(set(_words(text)))
        n_sections += 1
    # names are not topics: they label every transcript line and appear in unrelated sections
    name_words = set()
    for (people,) in conn.execute("SELECT people FROM sections WHERE user_id = ?", (user,)):
        for n in json.loads(people or "[]"):
            name_words |= {w.lower() for w in re.findall(r"[A-Za-z]+", n)}
    name_words |= {w.lower() for o in owner_names for w in re.findall(r"[A-Za-z]+", o)}
    transcripts = conn.execute("SELECT doc_id, title, meeting_date FROM documents WHERE user_id = ? AND "
                               "category = 'transcript'", (user,)).fetchall()
    new: dict[tuple[str, str], tuple] = {}
    for t in transcripts:
        tid, title, tdate = t[0], t[1] or "", t[2]
        parts = conn.execute("SELECT section_id, text, people FROM sections WHERE doc_id = ? ORDER BY seq", (tid,)).fetchall()
        text = "\n".join(p[1] for p in parts)
        # who actually spoke (2+ lines), not everyone mentioned
        spoke = Counter(m.group(1).strip() for line in text.splitlines() if (m := _SPEAKER.match(line)))
        speakers = {_first(n) for n, c in spoke.items() if c >= 2} - owners - {""}
        said = "\n".join(_SPEAKER_PREFIX.sub("", line) for line in text.splitlines())
        stop_names = name_words | {w.lower() for n in spoke for w in re.findall(r"[A-Za-z]+", n)}
        counts = Counter(w for w in _words(said) if w not in stop_names)
        top = sorted(((c * math.log((n_sections + 1) / (df.get(w, 0) + 1)), w) for w, c in counts.items()),
                     reverse=True)[:30]
        title_words = set(_words(title))
        tvec = _vector(conn, [p[0] for p in parts])
        parent = tid.split(store.ATTACHED, 1)[0] if store.ATTACHED in tid else None
        if parent:
            cands = conn.execute("SELECT s.section_id, s.heading, s.text, s.people, s.meeting_date, s.kind FROM sections s "
                                 "WHERE s.user_id = ? AND s.doc_id = ? ORDER BY s.seq", (user, parent)).fetchall()
        else:
            d = date.fromisoformat(tdate) if tdate else None
            if not d:
                continue
            cands = conn.execute(
                "SELECT s.section_id, s.heading, s.text, s.people, s.meeting_date, s.kind FROM sections s JOIN documents "
                "doc USING (doc_id) WHERE doc.user_id = ? AND doc.category = 'note' AND s.meeting_date BETWEEN ? AND ?",
                (user, (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat())).fetchall()
        scored = []
        for c in cands:
            sid, heading, stext, speople, sdate, _kind = c
            if (tid, sid) in rejected:
                continue
            f = {}
            sp = {_first(n) for n in json.loads(speople or "[]")} - owners
            if speakers and sp:  # a section that names nobody is unknown, not evidence against it
                f["people"] = min(1.0, len(speakers & sp) / max(1, min(len(speakers), 3)))
            hw = set(_words(heading))
            head_tokens = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", heading or "")]
            head_names = {w for w in head_tokens if w in speakers}
            title_overlap = len(hw & title_words) / len(hw) if hw and title_words else 0.0
            if head_names and len([w for w in head_tokens if w not in ONE_ON_ONE_WORDS]) <= 2:
                f["heading"] = 1.0  # the heading is the person: "Sam", "Sam 1:1", "Priya Shah"
            elif head_names:
                f["heading"] = max(0.4, title_overlap)  # names a speaker among other words
            else:
                f["heading"] = title_overlap
            swords = set(_words(f"{heading}\n{stext}")) - stop_names
            total = sum(wt for wt, _ in top) or 1.0
            forward = min(1.0, 2 * sum(wt for wt, w in top if w in swords) / total)
            # and the other way: how much of the section's own vocabulary was said in the meeting
            sw = {w: math.log((n_sections + 1) / (df.get(w, 0) + 1)) for w in swords}
            backward = sum(v for w, v in sw.items() if w in counts) / (sum(sw.values()) or 1.0) if len(sw) >= 3 else 0.0
            f["terms"] = round(max(forward, backward), 3)
            if tvec is not None:
                svec = _vector(conn, [sid])
                if svec is not None:
                    f["meaning"] = max(0.0, min(1.0, (float(tvec @ svec) - 0.55) / 0.3))
            weight = sum(WEIGHTS[k] for k in f)
            score = sum(WEIGHTS[k] * v for k, v in f.items()) / weight
            if not parent and sdate != tdate:
                score *= 0.8
            scored.append((score, sid, f))
        scored.sort(key=lambda x: x[0], reverse=True)
        alternatives = [{"section_id": sid_, "score": round(sc, 3)} for sc, sid_, _ in scored[1:4]]
        chosen = []
        if parent and scored:
            chosen.append((scored[0], "attached", "auto"))
        elif scored:
            best = scored[0]
            margin = best[0] - (scored[1][0] if len(scored) > 1 else 0)
            if best[0] >= AUTO_SCORE and margin >= AUTO_MARGIN:
                chosen.append((best, "matched", "auto"))
            else:
                chosen += [(s, "matched", "suggested") for s in scored[:2] if s[0] >= SUGGEST_SCORE]
        for (score, sid, f), method, status in chosen:
            if any(k[0] == tid and new[k][2] == "confirmed" for k in new):
                break
            new[(tid, sid)] = (score, method, status, {**f, "alternatives": alternatives})
        for (ctid, csid) in confirmed:
            if ctid == tid:
                # the user's choice replaces the automatic ones for this transcript
                for k in [k for k in new if k[0] == tid]:
                    del new[k]
                exists = conn.execute("SELECT 1 FROM sections WHERE user_id = ? AND section_id = ?",
                                      (user, csid)).fetchone()
                if exists:
                    new[(tid, csid)] = (1.0, "user", "confirmed", {})
    return new
