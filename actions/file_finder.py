"""
actions/file_finder.py — "find my XYZ pdf" across the whole PC, then confirm, then open.

Flow the user asked for:
    "search the Budget PDF on my PC"
      → whole-device search from even a small word of the name
      → shows the best matches (small popup + spoken) and ASKS "is this the one?"
      → only after the user confirms does it open the file (or shows it in Explorer).
"""
from __future__ import annotations

import os
import platform
import subprocess
import time

from core import file_index

_SYSTEM = platform.system()
_LAST: dict = {"query": "", "hits": [], "time": 0.0, "offered": 0}


def awaiting_confirmation() -> bool:
    """True right after a search, while 'yes', 'no' or a number means 'that file'."""
    return bool(_LAST["hits"]) and time.time() - float(_LAST["time"]) < 300


def _fmt_date(ts: float) -> str:
    return time.strftime("%d %b %Y", time.localtime(ts)) if ts else "unknown date"


def _line(i: int, h: file_index.Hit) -> str:
    kind = "folder" if h.is_dir else file_index.human_size(h.size)
    return f"{i}. {h.name} — in {h.folder} ({kind}, modified {_fmt_date(h.mtime)})"


def search_files_text(query: str, file_type: str = "", kind: str = "any", under: str = "", limit: int = 8, player=None) -> str:
    idx = file_index.INDEX
    if idx.state == "idle":
        idx.start()
    if idx.state == "scanning" and len(idx._items) < 300:
        idx.kick()                                        # never make a search wait for the quiet-start delay
        t_end = time.time() + 4.0                         # let the priority folders (Desktop/Documents/Downloads) fill
        while time.time() < t_end and len(idx._items) < 300 and idx.state == "scanning":
            time.sleep(0.2)
    res = idx.search(query, file_type=file_type, kind=kind, limit=limit, under=under)
    hits = res["hits"]
    note = ""
    if res["state"] == "scanning":
        note = f" The PC is still being indexed ({res['count']:,} items so far) — if this is not it, I can search again in a minute."
    if not hits:
        return (f"I searched {res['count']:,} items on this PC and found nothing matching \"{query}\"."
                f"{note} Ask the user for another word from the name, the file type, or roughly where it is.")
    _LAST.update(query=query, hits=hits, time=time.time(), offered=1)
    fn = getattr(player, "ui_event", None)
    if callable(fn):
        try:
            fn({"type": "files_show", "query": query, "hits": [
                {"path": h.path, "name": h.name, "folder": h.folder, "is_dir": h.is_dir,
                 "size": file_index.human_size(h.size) if not h.is_dir else "folder", "date": _fmt_date(h.mtime)} for h in hits[:8]]})
        except Exception:
            pass
    shown = hits[:5]
    return (f"Found {len(hits)} possible match(es) for \"{query}\" (searched {res['count']:,} items in {res['took']}s).{note}\n"
            + "\n".join(_line(i, h) for i, h in enumerate(shown, 1))
            + "\n[ASK_USER] Tell the user the best match (file name and which folder it is in) and ASK whether it is the one "
              "they were looking for. Do NOT open anything yet. If they say no, offer the next match. When they confirm, "
              "call open_found_file with that number.")


def search_files(parameters=None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    query = str(p.get("query") or p.get("name") or "").strip()
    if not query and not p.get("file_type"):
        return "Tell me (part of) the file name to look for."
    try:
        return search_files_text(query, file_type=str(p.get("file_type") or p.get("extension") or ""),
                                 kind=str(p.get("kind") or "any").lower(), under=str(p.get("where") or p.get("path") or ""),
                                 limit=int(p.get("limit") or 8), player=player)
    except Exception as e:
        print(f"[file_finder] error: {type(e).__name__}: {e}")
        return f"File search failed: {type(e).__name__}: {e}"


def _open_path(path: str) -> None:
    if _SYSTEM == "Windows":
        os.startfile(path)                               # type: ignore[attr-defined]
    elif _SYSTEM == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def _reveal(path: str) -> None:
    if _SYSTEM == "Windows":
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    elif _SYSTEM == "Darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


def open_found_file(parameters=None, response=None, player=None, session_memory=None) -> str:
    p = parameters or {}
    path = str(p.get("path") or "").strip()
    if str(p.get("action") or "").lower().strip() == "next":
        hits, n = _LAST["hits"], int(_LAST.get("offered") or 1) + 1
        if not hits:
            return "I have no search results — search for the file first."
        if n > len(hits):
            return "[ASK_USER] That was the last match. Ask the user for another word from the name, the file type or where it might be."
        _LAST.update(offered=n, time=time.time())
        return f"{_line(n, hits[n - 1])}\n[ASK_USER] Offer this one and ask whether it is the file they want. If yes, call open_found_file with index {n}."
    if not path:
        try:
            idx = int(p.get("index") or _LAST.get("offered") or 1)
        except (TypeError, ValueError):
            idx = 1
        hits = _LAST["hits"]
        if not hits:
            return "I have no search results to open — search for the file first."
        if not 1 <= idx <= len(hits):
            return f"Please pick a number between 1 and {len(hits)}."
        path = hits[idx - 1].path
    if not os.path.exists(path):
        return f"That file is no longer at {path}. Search again."
    action = str(p.get("action") or "open").lower()
    try:
        _reveal(path) if action in ("show", "reveal", "folder") else _open_path(path)
    except Exception as e:
        return f"Could not open it: {type(e).__name__}: {e}"
    name = os.path.basename(path)
    if action in ("show", "reveal", "folder"):
        return f"Showing {name} in File Explorer (folder: {os.path.dirname(path)})."
    if _SYSTEM == "Windows":
        try:
            from core import computer_observer as co
            stem = os.path.splitext(name)[0].lower()[:25]
            end = time.time() + 7
            while time.time() < end:
                for w in co.list_windows(visible_only=True, skip_system=False):
                    if stem and stem in (w.title or "").lower():
                        return f"Opened {name}; its window ('{w.title}') is open on screen."
                time.sleep(0.6)
        except Exception:
            pass
        return f"Opened {name} with its default app (I could not see the window yet — it may still be loading)."
    return f"Opened {name}."


TOOLS = [
    {
        "name": "search_files",
        "description": (
            "Searches the WHOLE computer (all drives) for a file or folder from part of its name — even one small word of a long "
            "name. Use for EVERY 'search / find / locate the XYZ file / PDF / document / folder on my PC' request. It returns the "
            "best matches and you must then ASK the user whether it is the one they meant before opening. file_type narrows it "
            "(pdf, docx, excel, ppt, image, video, music …)."),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "The word(s) the user remembers from the name, e.g. 'budget' or 'resume final'."},
                "file_type": {"type": "STRING", "description": "Optional: pdf | docx | excel | ppt | image | video | music | zip | any extension."},
                "kind": {"type": "STRING", "description": "file | folder | any (default any)."},
                "where": {"type": "STRING", "description": "Optional folder hint such as 'Downloads' or 'D:'."},
            },
            "required": ["query"],
        },
        "handler": search_files,
    },
    {
        "name": "open_found_file",
        "description": (
            "Opens a file from the LAST search_files results — only AFTER the user confirmed it is the right one. "
            "index = the number from the list (1 = best match). action = open (default), show (reveal in File Explorer) or "
            "next (the user said no: offer the next match instead of opening anything)."),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "index": {"type": "INTEGER", "description": "Number from the last search results (1-based)."},
                "path": {"type": "STRING", "description": "Full path (only if the user gave one)."},
                "action": {"type": "STRING", "description": "open (default), show, or next."},
            },
            "required": [],
        },
        "handler": open_found_file,
    },
]
