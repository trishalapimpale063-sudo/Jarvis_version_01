#web_search.py
import html
import json
import re
import sys
import time
import warnings
from pathlib import Path

import requests

def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR        = _get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


# Grounded search has its own quota per Gemini model. One fixed model name meant that when that model ran out, every
# search fell through to DuckDuckGo, which now often returns nothing or unrelated pages. The models are tried in the
# order the router has found to work, the one that answered is remembered, and one that refused is rested.
_GROUNDED_REST_SECONDS = 600.0
_grounded_rest: dict[str, float] = {}
_grounded_ok: list[str] = []
_GROUNDED_BUDGET_SECONDS = 28.0
_QUICK_SEARCH_BUDGET_SECONDS = 8.0


def _grounded_models() -> list[str]:
    order = list(_grounded_ok)
    try:
        from core import llm_router as router
        order += [m for m in router.pick_models("gemini", "fast", cached_only=True) if m not in order]
    except Exception:
        pass
    for m in ("gemini-2.5-flash", "gemini-flash-latest"):
        if m not in order:
            order.append(m)
    now = time.monotonic()
    rested = [m for m in order if now >= _grounded_rest.get(m, 0.0)]
    return rested[:6]


def _gemini_search(query: str, *, budget: float = _GROUNDED_BUDGET_SECONDS) -> str:
    from google import genai
    from google.genai import types

    key = _get_api_key()
    deadline, last = time.monotonic() + budget, None
    per_model = 5.0 if budget <= _QUICK_SEARCH_BUDGET_SECONDS else 20.0
    for model in _grounded_models():
        left = deadline - time.monotonic()
        if left < 3:
            break
        try:
            client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=int(min(left, per_model) * 1000)))
            response = client.models.generate_content(model=model, contents=query, config={"tools": [{"google_search": {}}]})
            text = "".join(p.text for p in (response.candidates[0].content.parts or []) if getattr(p, "text", None)).strip()
            if not text:
                raise ValueError("Gemini returned an empty response.")
            if model not in _grounded_ok:
                _grounded_ok.insert(0, model)
            return text
        except Exception as e:
            last = e
            _grounded_rest[model] = time.monotonic() + _GROUNDED_REST_SECONDS
            if model in _grounded_ok:
                _grounded_ok.remove(model)
            print(f"[WebSearch] grounded search on {model} failed: {type(e).__name__}: {str(e)[:80]}")
    raise last or TimeoutError("grounded search ran out of time")


_STOP = {"the", "a", "an", "of", "in", "on", "is", "are", "was", "what", "who", "how", "when", "where", "which", "to", "for", "and", "or", "does", "do", "did"}


def _relevant(query: str, results: list[dict]) -> list[dict]:
    """Drop results that share no meaningful word with the question (a search engine's "YouTube home page" filler)."""
    words = {w for w in re.findall(r"[\w']+", query.lower()) if len(w) > 2 and w not in _STOP}
    if not words:
        return results
    return [r for r in results if words & set(re.findall(r"[\w']+", f"{r.get('title', '')} {r.get('snippet', '')}".lower()))]


def _wikipedia_search(query: str, max_results: int = 4) -> list[dict]:
    """Last text fallback: free, keyless, and good for the factual questions that make up most searches."""
    r = requests.get("https://en.wikipedia.org/w/api.php", timeout=8, headers={"User-Agent": "JarvisDesktopAssistant/1.0"},
                     params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": max_results})
    r.raise_for_status()
    out = []
    for hit in ((r.json() or {}).get("query") or {}).get("search") or []:
        title = hit.get("title", "")
        out.append({"title": title, "snippet": html.unescape(re.sub(r"<[^>]+>", "", hit.get("snippet", ""))),
                    "url": "https://en.wikipedia.org/wiki/" + title.replace(" ", "_")})
    return out


def _ddg_search(query: str, max_results: int = 6) -> list[dict]:
    results = []
    try:
        from core import egress
        egress.require_network("DuckDuckGo search")    # native client: the audit hook cannot see it
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with DDGS() as ddgs:
                for r in ddgs.text(query, max_results=max_results):
                    results.append({
                        "title":   r.get("title",  ""),
                        "snippet": r.get("body",   ""),
                        "url":     r.get("href",   ""),
                    })
    except Exception as e:
        print(f"[WebSearch] DuckDuckGo text search failed: {type(e).__name__}: {str(e)[:80]}")
    results = _relevant(query, results)
    if not results:
        try:
            results = _relevant(query, _wikipedia_search(query, min(max_results, 4)))
        except Exception as e:
            print(f"[WebSearch] Wikipedia fallback failed: {type(e).__name__}: {str(e)[:80]}")
    return results


def _google_news_rss(query: str, max_results: int = 8) -> list[dict]:
    """Headlines without a key or a quota."""
    import xml.etree.ElementTree as ET
    r = requests.get("https://news.google.com/rss/search", params={"q": query, "hl": "en", "gl": "IN", "ceid": "IN:en"}, timeout=8)
    r.raise_for_status()
    out = []
    for item in ET.fromstring(r.content).findall(".//item")[:max_results]:
        title = (item.findtext("title") or "").strip()
        source = (item.findtext("source") or "").strip()
        if source and title.endswith(f" - {source}"):
            title = title[: -len(source) - 3]
        if title:
            out.append({"title": title, "snippet": "", "url": (item.findtext("link") or "").strip(), "source": source})
    return out


def _ddg_news(query: str, max_results: int = 8) -> list[dict]:
    """News search — returns actual articles, not website homepages. DuckDuckGo first, then Google News' feed."""
    results = []
    try:
        from core import egress
        egress.require_network("DuckDuckGo search")    # native client: the audit hook cannot see it
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with DDGS() as ddgs:
                for r in ddgs.news(query, max_results=max_results):
                    results.append({
                        "title":   r.get("title",  ""),
                        "snippet": r.get("body",   ""),
                        "url":     r.get("url",    ""),
                        "source":  r.get("source", ""),
                    })
    except Exception as e:
        print(f"[WebSearch] DuckDuckGo news failed: {type(e).__name__}: {str(e)[:80]}")
    if not results:
        try:
            results = _google_news_rss(query, max_results)
        except Exception as e:
            print(f"[WebSearch] Google News feed failed: {type(e).__name__}: {str(e)[:80]}")
    if not results:
        results = _ddg_search(query, max_results=max_results)
    return results


def _format_ddg(query: str, results: list[dict]) -> str:
    if not results:
        return f"No results found for: {query}"

    lines = [f"Search results for: {query}\n"]
    for i, r in enumerate(results, 1):
        if r.get("title"):   lines.append(f"{i}. {r['title']}")
        if r.get("snippet"): lines.append(f"   {r['snippet']}")
        if r.get("url"):     lines.append(f"   Source: {r['url']}")
        lines.append("")
    return "\n".join(lines).strip()


def _format_news(query: str, results: list[dict]) -> str:
    if not results:
        return f"No news found for: {query}"

    lines = [f"Latest news: {query}\n"]
    for i, r in enumerate(results, 1):
        title = r.get("title", "")
        if not title:
            continue
        src = f"  [{r['source']}]" if r.get("source") else ""
        lines.append(f"{i}. {title}{src}")
        if r.get("snippet"):
            lines.append(f"   {r['snippet'][:140]}")
        if r.get("url"):
            lines.append(f"   {r['url']}")
        lines.append("")
    return "\n".join(lines).strip()


# ── Briefing helper ────────────────────────────────────────────────────────────

# ── Modes ──────────────────────────────────────────────────────────────────────

def _search(query: str) -> str:
    """Default search — Gemini grounded, DDG fallback."""
    try:
        return _gemini_search(query, budget=_QUICK_SEARCH_BUDGET_SECONDS)
    except Exception as e:
        print(f"[WebSearch] ⚠️ Gemini failed ({e}) — trying DDG...")
        results = _ddg_search(query)
        return _format_ddg(query, results)


def _news(query: str) -> str:
    """
    Runs Gemini grounded search AND DDG news in parallel.
    Returns whichever delivers a valid result first; cancels the other.
    """
    import threading

    gemini_query = f"latest news today: {query}" if query else "top world news today"
    ddg_query    = query if query else "world news today"

    result_box  = [None]   # first valid result lands here
    lock        = threading.Lock()
    done_evt    = threading.Event()
    failures    = [0]

    def _store(r: str) -> None:
        if r and len(r) > 60:
            with lock:
                if result_box[0] is None:
                    result_box[0] = r
            done_evt.set()
        else:
            with lock:
                failures[0] += 1
                if failures[0] >= 2:   # both failed — unblock caller
                    done_evt.set()

    def _try_gemini():
        try:
            _store(_gemini_search(gemini_query))
        except Exception as e:
            print(f"[WebSearch] ⚠️ Gemini news failed ({e})")
            _store("")

    def _try_ddg():
        try:
            results = _ddg_news(ddg_query, max_results=8)
            _store(_format_news(ddg_query, results))
        except Exception as e:
            print(f"[WebSearch] ⚠️ DDG news failed ({e})")
            _store("")

    threading.Thread(target=_try_gemini, daemon=True).start()
    threading.Thread(target=_try_ddg,    daemon=True).start()

    done_evt.wait(timeout=10.0)
    return result_box[0] or f"No news found for: {query}"


def _research(query: str) -> str:
    """
    Deep dive — asks Gemini for a comprehensive answer with context.
    Falls back to a wider DDG fetch.
    """
    research_query = (
        f"Comprehensive, detailed explanation of: {query}. "
        "Include background context, key facts, current state, and important nuances."
    )
    try:
        return _gemini_search(research_query)
    except Exception as e:
        print(f"[WebSearch] ⚠️ Research Gemini failed ({e}) — DDG fallback...")
        results = _ddg_search(query, max_results=10)
        return _format_ddg(query, results)


def _price(query: str) -> str:
    """Product price lookup — searches for current market prices."""
    price_query = f"current price of {query} — how much does it cost today"
    try:
        return _gemini_search(price_query, budget=_QUICK_SEARCH_BUDGET_SECONDS)
    except Exception as e:
        print(f"[WebSearch] ⚠️ Price Gemini failed ({e}) — DDG fallback...")
        results = _ddg_search(f"{query} price buy", max_results=6)
        return _format_ddg(query, results)


def _compare(items: list[str], aspect: str) -> str:
    query = (
        f"Compare {', '.join(items)} in terms of {aspect}. "
        "Give specific facts and data."
    )
    try:
        return _gemini_search(query)
    except Exception as e:
        print(f"[WebSearch] ⚠️ Gemini compare failed: {e} — falling back to DDG")

    all_results: dict[str, list] = {}
    for item in items:
        try:
            all_results[item] = _ddg_search(f"{item} {aspect}", max_results=3)
        except Exception:
            all_results[item] = []

    lines = [f"Comparison — {aspect.upper()}", "─" * 40]
    for item in items:
        lines.append(f"\n▸ {item}")
        for r in all_results.get(item, [])[:2]:
            if r.get("snippet"):
                lines.append(f"  • {r['snippet']}")
            if r.get("url"):
                lines.append(f"    {r['url']}")
    return "\n".join(lines)


# ── Public entry point ─────────────────────────────────────────────────────────

def web_search(
    parameters:     dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    query  = params.get("query", "").strip()
    mode   = params.get("mode",  "search").lower().strip()
    items  = params.get("items", [])
    aspect = params.get("aspect", "general").strip() or "general"

    if not query and not items:
        return "Please provide a search query."

    if items and mode not in ("compare",):
        mode = "compare"

    if player:
        player.write_log(f"[Search:{mode}] {query or ', '.join(items)}")

    print(f"[WebSearch] 🔍 mode={mode!r}  query={query!r}")

    try:
        if mode == "compare" and items:
            return _compare(items, aspect)
        if mode == "news":
            return _news(query)
        if mode == "research":
            return _research(query)
        if mode == "price":
            return _price(query)
        return _search(query)

    except Exception as e:
        print(f"[WebSearch] ❌ All backends failed: {e}")
        return f"Search failed: {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "web_search",
    "description": "Searches the web. Use for ANY question about current facts, events, prices, or topics — always prefer this over guessing. Modes: 'search' (default), 'news' (latest headlines on a topic), 'research' (deep comprehensive answer), 'price' (product cost lookup), 'compare' (side-by-side comparison of items).",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query": {
                "type": "STRING",
                "description": "Search query or topic"
            },
            "mode": {
                "type": "STRING",
                "description": "search | news | research | price | compare"
            },
            "items": {
                "type": "ARRAY",
                "items": {
                    "type": "STRING"
                },
                "description": "Items to compare (compare mode)"
            },
            "aspect": {
                "type": "STRING",
                "description": "Comparison aspect: price | specs | reviews | features"
            }
        },
        "required": [
            "query"
        ]
    },
    "handler": web_search,
}
