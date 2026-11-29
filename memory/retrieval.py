"""
memory/retrieval.py — bring back only what is relevant, and keep the store honest.

Four separate things stay separate: the current conversation, long-term facts, session summaries, and earlier messages
fetched for a reference such as "that project". Everything here reads the files; nothing is invented, and no network or
model is used. Matching is by words with forgiveness for spelling and word forms, not by embeddings, so a query that
shares no words with a fact will not find it.
"""
from __future__ import annotations

import difflib
import math
import re
from datetime import datetime

from memory import memory_manager as mm

_STOP = {"the", "a", "an", "is", "are", "was", "were", "my", "me", "i", "you", "your", "of", "to", "in", "on", "for", "and", "or", "what", "who",
         "do", "did", "does", "that", "this", "it", "about", "with", "at", "be", "have", "has", "had", "tell", "please", "can", "could", "from",
         "know", "remember", "kya", "hai", "ka", "ki", "ke", "mera", "meri", "mere"}
_ALIASES = {"sister": {"sibling", "behen", "bahan"}, "brother": {"sibling", "bhai"}, "mother": {"mom", "mum", "maa", "mummy"}, "father": {"dad", "papa", "pita"},
            "wife": {"spouse", "partner"}, "husband": {"spouse", "partner"}, "job": {"work", "profession", "occupation"}, "birthday": {"born", "bday"},
            "college": {"university", "school"}, "song": {"music", "track"}, "project": {"app", "repo", "codebase"}, "favorite": {"favourite", "like", "likes", "prefer", "prefers", "preference"}}
_CATEGORY_WEIGHT = {"identity": 1.15, "relationships": 1.1, "projects": 1.1, "preferences": 1.05}
_ANTONYM_MARKS = re.compile(r"\b(not|never|no longer|doesn'?t|don'?t|hates?|dislikes?)\b", re.I)


def words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[\w']+", (text or "").lower(), re.U):
        w = w.strip("'")
        if len(w) > 1 and w not in _STOP:
            out.append(w)
    return out


def _stem(w: str) -> str:
    for suf in ("ing", "ies", "es", "ed", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def _expand(q: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for w in q:
        out[w] = 1.0
        for head, group in _ALIASES.items():
            if w == head or w in group:
                for a in {head, *group}:
                    out.setdefault(a, 0.7)
    return out


def _recency(updated: str) -> float:
    try:
        days = max(0, (datetime.now() - datetime.strptime(updated[:10], "%Y-%m-%d")).days)
    except Exception:
        return 0.75
    return 0.7 + 0.3 * math.exp(-days / 120.0)


def _close_words(query: dict[str, float], vocabulary: set[str]) -> dict[str, set[str]]:
    """Near spellings, worked out once per query against the distinct words stored instead of once per fact."""
    out: dict[str, set[str]] = {}
    pool = [h for h in vocabulary if len(h) >= 4]
    for w in query:
        stem = _stem(w)
        if len(w) >= 5 and stem not in vocabulary:
            out[w] = {h for h in pool if abs(len(h) - len(stem)) <= 2 and difflib.SequenceMatcher(None, stem, h).ratio() >= 0.86}
    return out


def _score(query: dict[str, float], cat: str, key_stems: set[str], val_stems: set[str], updated: str, df: dict[str, int], total: int, close: dict[str, set[str]]) -> float:
    s = 0.0
    for w, weight in query.items():
        stem = _stem(w)
        idf = math.log(1 + total / (1 + df.get(stem, 0))) + 0.3
        if stem in key_stems:
            s += 3.0 * idf * weight
        elif stem in val_stems:
            s += 1.5 * idf * weight
        elif close.get(w) and close[w] & (key_stems | val_stems):
            s += 0.9 * idf * weight
    return s * _CATEGORY_WEIGHT.get(cat, 1.0) * _recency(updated)


def _facts(memory: dict | None = None) -> list[tuple[str, str, str, str]]:
    memory = memory if memory is not None else mm.load_memory()
    rows = []
    for cat, items in memory.items():
        if not isinstance(items, dict) or cat == "monitors":
            continue
        for key, entry in items.items():
            val = mm._entry_value(entry)
            if val:
                rows.append((cat, key, val, entry.get("updated", "") if isinstance(entry, dict) else ""))
    return rows


def retrieve(query: str, limit: int = 6, memory: dict | None = None) -> list[dict]:
    """The stored facts most relevant to `query`, best first. Empty when nothing matches: a miss is never padded."""
    q = _expand(words(query))
    if not q:
        return []
    rows = _facts(memory)
    df: dict[str, int] = {}
    stems = []
    for _c, k, v, _u in rows:
        ks, vs = set(map(_stem, words(k.replace("_", " ")))), set(map(_stem, words(v)))
        stems.append((ks, vs))
        for w in ks | vs:
            df[w] = df.get(w, 0) + 1
    close = _close_words(q, set(df))
    scored = [(_score(q, c, ks, vs, u, df, len(rows) or 1, close), c, k, v, u) for (c, k, v, u), (ks, vs) in zip(rows, stems)]
    scored = [x for x in scored if x[0] > 0.0]
    scored.sort(key=lambda x: (-x[0], x[2]))
    return [{"category": c, "key": k, "value": v, "updated": u, "score": round(s, 2)} for s, c, k, v, u in scored[:max(1, limit)]]


def relevant_block(query: str, limit: int = 6, max_chars: int = 900) -> str:
    """Facts for this request, for a prompt. '' when none apply."""
    lines, used = [], 0
    for r in retrieve(query, limit):
        line = f"- {r['category']}/{r['key'].replace('_', ' ')}: {r['value']}"
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def search_past_sessions(query: str, limit: int = 3, memory: dict | None = None) -> list[dict]:
    memory = memory if memory is not None else mm.load_memory()
    q = set(map(_stem, words(query)))
    rows = []
    for s in memory.get("session_archive") or []:
        if isinstance(s, dict) and q:
            hits = len(q & set(map(_stem, words(s.get("summary", "")))))
            if hits:
                rows.append((hits, s))
    rows.sort(key=lambda x: (-x[0], x[1].get("date", "")), reverse=False)
    return [s for _h, s in rows[:limit]]


def earlier_messages(query: str, limit: int = 4, skip_last: int = 14) -> list[dict]:
    """Older messages from the one persistent conversation that share words with `query` (the recent ones are already in context)."""
    try:
        from memory.conversation_manager import load_conversation
        msgs = load_conversation() or []
    except Exception:
        return []
    older = msgs[:-skip_last] if skip_last else msgs
    q = set(map(_stem, words(query)))
    if not q:
        return []
    scored = []
    for i, m in enumerate(older):
        if m.get("role") not in ("user", "assistant"):
            continue
        hits = len(q & set(map(_stem, words(str(m.get("content", ""))))))
        if hits >= min(2, len(q)):
            scored.append((hits, i, m))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [m for _h, _i, m in sorted(scored[:limit], key=lambda x: x[1])]


def context_for(query: str, include_history: bool = False) -> str:
    """Everything relevant to one request, each kind of memory labelled as what it is."""
    parts = []
    facts = relevant_block(query)
    if facts:
        parts.append("RELEVANT STORED FACTS\n" + facts)
    if include_history:
        past = search_past_sessions(query)
        if past:
            parts.append("EARLIER SESSION SUMMARIES\n" + "\n".join(f"- {s.get('date', '')}: {s.get('summary', '')}" for s in past))
        msgs = earlier_messages(query)
        if msgs:
            parts.append("EARLIER MESSAGES FROM THE CONVERSATION\n" + "\n".join(f"- {m['role']}: {str(m.get('content', ''))[:240]}" for m in msgs))
    return "\n\n".join(parts)


# ── keeping the store honest ─────────────────────────────────────────────────
def find_duplicates(memory: dict | None = None, threshold: float = 0.9) -> list[dict]:
    rows, out = _facts(memory), []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if len(a[2]) < 3 or len(b[2]) < 3:
                continue
            if a[2].strip().lower() == b[2].strip().lower() or difflib.SequenceMatcher(None, a[2].lower(), b[2].lower()).ratio() >= threshold:
                out.append({"a": f"{a[0]}/{a[1]}", "b": f"{b[0]}/{b[1]}", "value": a[2][:120]})
    return out


def _same_subject(k1: str, k2: str) -> bool:
    a, b = set(map(_stem, words(k1.replace("_", " ")))), set(map(_stem, words(k2.replace("_", " "))))
    return bool(a) and a == b


def find_conflicts(memory: dict | None = None) -> list[dict]:
    """The same subject stored twice with different values, or one value negating another."""
    rows, out = _facts(memory), []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if (a[0], a[1]) == (b[0], b[1]) or not _same_subject(a[1], b[1]):
                continue
            if a[2].strip().lower() != b[2].strip().lower():
                newer = a if a[3] >= b[3] else b
                out.append({"a": f"{a[0]}/{a[1]}={a[2][:80]}", "b": f"{b[0]}/{b[1]}={b[2][:80]}", "newer": f"{newer[0]}/{newer[1]}"})
    return out

