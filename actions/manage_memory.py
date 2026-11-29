"""
actions/manage_memory.py — correct, remove and inspect what JARVIS remembers.

recall_memory reads and save_memory adds. This is for "that's wrong, it's actually X", "forget that" and "what do you have stored twice?".
A deletion names one fact: when a request matches several, JARVIS asks instead of guessing.
"""
from __future__ import annotations

from memory import memory_manager as mm
from memory import retrieval


def _locate(query: str, category: str = "") -> list[dict]:
    memory = mm.load_memory()
    q = query.strip().lower().replace(" ", "_")
    exact = [{"category": c, "key": k} for c, items in memory.items() if isinstance(items, dict) and (not category or c == category)
             for k, e in items.items() if k.lower() == q and mm._entry_value(e)]
    if exact:
        return exact
    return [r for r in retrieval.retrieve(query, 5, memory) if not category or r["category"] == category]


def manage_memory(parameters: dict = None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    action = str(p.get("action") or "").lower().strip()
    query = str(p.get("query") or p.get("key") or "").strip()
    category = str(p.get("category") or "").strip()
    value = str(p.get("value") or "").strip()

    if action == "duplicates":
        rows = retrieval.find_duplicates()
        return "Stored twice:\n" + "\n".join(f"- {r['a']} and {r['b']}: {r['value']}" for r in rows) if rows else "Nothing is stored twice."
    if action == "conflicts":
        rows = retrieval.find_conflicts()
        return "These disagree:\n" + "\n".join(f"- {r['a']}  vs  {r['b']} (newer: {r['newer']})" for r in rows) if rows else "No stored facts disagree."
    if action == "search":
        rows = retrieval.retrieve(query, 8)
        return "\n".join(f"{r['category']}/{r['key']}: {r['value']}" for r in rows) if rows else f"Nothing stored about '{query}'."
    if action in ("correct", "forget"):
        if not query:
            return "Please specify which fact."
        hits = _locate(query, category)
        if not hits:
            return f"Nothing stored about '{query}', so nothing was changed."
        if len(hits) > 1:
            return (f"'{query}' matches several facts. [ASK_USER] Which one: " + "; ".join(f"{h['category']}/{h['key']}" for h in hits[:5]))
        cat, key = hits[0]["category"], hits[0]["key"]
        if action == "forget":
            return mm.forget(key, cat)
        if not value:
            return "Please specify the corrected value."
        mm.update_memory({cat: {key: {"value": value}}})
        return f"Corrected {cat}/{key}. It now says: {value}"
    return "Please specify action: search, correct, forget, duplicates or conflicts."


TOOL = {
    "name": "manage_memory",
    "description": "Corrects or deletes something remembered about the user, or finds facts stored twice or that disagree. Use when the user says a remembered fact is wrong or asks you to forget it.",
    "parameters": {"type": "OBJECT", "properties": {
        "action": {"type": "STRING", "description": "search | correct | forget | duplicates | conflicts"},
        "query": {"type": "STRING", "description": "The fact, in the user's words or its key"},
        "value": {"type": "STRING", "description": "correct: the right value"},
        "category": {"type": "STRING", "description": "Optional: identity, preferences, projects, relationships, wishes, notes"},
    }, "required": ["action"]},
    "handler": manage_memory,
}
