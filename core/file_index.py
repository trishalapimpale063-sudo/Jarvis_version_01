"""
core/file_index.py — find any file or folder on the WHOLE PC from a word or two of its name.

The old finder stopped after 1,000 folders, only looked in the home folder and needed one unbroken
substring. This one:
  * indexes every fixed drive in the background (user folders first, so results appear within seconds),
  * matches ALL words of the query anywhere in the name ("resume final" finds Resume_Final_2024.pdf,
    "ResumeFinal.docx", "final-resume (1).pdf"),
  * understands type words ("pdf", "excel", "photo", "video" …),
  * falls back to near matches (typos: "recipt" → Receipt.pdf),
  * ranks word-start matches, Desktop/Documents/Downloads and recent files higher,
  * uses voidtools Everything (es.exe) when it is installed, for instant NTFS-wide results.
"""
from __future__ import annotations

import difflib
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass

_WIN = platform.system() == "Windows"
MAX_ENTRIES = 4_000_000

# Folders that are never worth indexing, wherever they are …
_SKIP_ANYWHERE = {"node_modules", ".git", "__pycache__", "site-packages", "dist-packages", ".cache", "appdata", "$recycle.bin",
                  "system volume information", "msocache", "config.msi", ".gradle", ".m2", ".npm", ".nuget", "venv", ".venv"}
# … and system folders that are only "system" when they sit directly at the top of a drive.
# (A user's own "D:\\dev" or "Backup\\Windows" folder must stay searchable.)
_SKIP_AT_WIN_ROOT = {"windows", "winsxs", "program files", "program files (x86)", "programdata", "recovery", "perflogs"}
_SKIP_AT_UNIX_ROOT = {"proc", "sys", "dev", "snap", "run", "boot", "lost+found"}


def _skip_dir(low: str, parent: str) -> bool:
    if low in _SKIP_ANYWHERE or low.startswith("$"):
        return True
    p = parent.rstrip("\\/") or parent
    at_root = os.path.dirname(parent) == parent or (len(p) == 2 and p[1] == ":")
    if at_root:
        return low in (_SKIP_AT_WIN_ROOT if _WIN else _SKIP_AT_UNIX_ROOT)
    if not _WIN and low == "library" and os.path.normpath(parent) == os.path.normpath(os.path.expanduser("~")):
        return True                                           # macOS ~/Library
    return False


SKIP_EXT = {".dll", ".sys", ".mui", ".cat", ".manifest", ".tmp", ".pyc", ".pyo", ".etl", ".dat", ".cab", ".msi",
            ".msu", ".lib", ".obj", ".pdb", ".so", ".o", ".class", ".lnk", ".ini", ".db", ".lock", ".ds_store"}

TYPE_GROUPS = {
    "pdf": {".pdf"}, "word": {".doc", ".docx", ".rtf", ".odt"}, "docx": {".docx", ".doc"}, "doc": {".doc", ".docx"},
    "excel": {".xls", ".xlsx", ".csv", ".ods"}, "xlsx": {".xlsx", ".xls"}, "spreadsheet": {".xls", ".xlsx", ".csv", ".ods"},
    "ppt": {".ppt", ".pptx"}, "pptx": {".pptx", ".ppt"}, "powerpoint": {".ppt", ".pptx"}, "presentation": {".ppt", ".pptx"},
    "txt": {".txt", ".md"}, "text": {".txt", ".md"},
    "image": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic", ".tif", ".tiff", ".svg"},
    "photo": {".jpg", ".jpeg", ".png", ".heic", ".webp"}, "picture": {".jpg", ".jpeg", ".png", ".heic", ".webp", ".gif"},
    "video": {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".flv"},
    "audio": {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"}, "music": {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"},
    "mp3": {".mp3"}, "zip": {".zip", ".rar", ".7z"}, "archive": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "document": {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".ppt", ".pptx", ".xls", ".xlsx", ".csv"},
    "code": {".py", ".js", ".ts", ".java", ".c", ".cpp", ".cs", ".html", ".css", ".json"},
}
_STOP = {"file", "files", "named", "called", "the", "my", "a", "an", "of", "in", "on", "with", "name", "folder", "please",
         "search", "find", "for", "from", "pc", "computer", "laptop", "device", "that", "has", "containing", "is", "it", "one"}


@dataclass
class Hit:
    path: str
    name: str
    is_dir: bool = False
    size: int = 0
    mtime: float = 0.0
    score: float = 0.0

    @property
    def folder(self) -> str:
        return os.path.dirname(self.path)


def parse_query(query: str, file_type: str = "") -> tuple[list[str], set[str]]:
    """-> (word tokens, allowed extensions). Type words become extension filters."""
    words = re.findall(r"[^\W_]+(?:'[a-z]+)?", (query or "").lower(), re.U)
    exts: set[str] = set()
    ft = (file_type or "").lower().strip().lstrip(".")
    if ft:
        exts |= TYPE_GROUPS.get(ft, {"." + ft})
    tokens = []
    for w in words:
        if w in TYPE_GROUPS and (len(words) > 1 or not ft):
            exts |= TYPE_GROUPS[w]
            if len(words) == 1:
                tokens.append(w)                    # a lone type word ("pdf") means "any PDF"
            continue
        if w in _STOP:
            continue
        tokens.append(w)
    if len(words) == 1 and words[0] in TYPE_GROUPS:
        tokens = []
    return tokens, exts


def _roots() -> list[str]:
    home = os.path.expanduser("~")
    prio = [os.path.join(home, d) for d in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music", "OneDrive")]
    roots = [p for p in prio if os.path.isdir(p)]
    if _WIN:
        try:
            import ctypes
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            for i in range(26):
                if mask & (1 << i):
                    d = f"{chr(65 + i)}:\\"
                    if ctypes.windll.kernel32.GetDriveTypeW(d) == 3:        # fixed disks only
                        roots.append(d)
        except Exception:
            roots.append(os.path.splitdrive(home)[0] + "\\")
    else:
        roots += [home] + [p for p in ("/mnt", "/media", "/Volumes") if os.path.isdir(p)]
    seen, out = set(), []
    for r in roots:
        k = os.path.normcase(os.path.abspath(r))
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


class FileIndex:
    def __init__(self, roots: list[str] | None = None):
        self._roots_override = roots
        self._dirs: list[str] = []
        self._items: list[tuple] = []           # (name, dir_index, is_dir)
        self._lock = threading.Lock()
        self._go = threading.Event()
        self.state, self.started, self.finished, self.scanned = "idle", 0.0, 0.0, 0

    # ── indexing ────────────────────────────────────────────────────────────
    def start(self, delay: float = 0.0) -> None:
        if self.state == "scanning":
            return
        self.state, self.started = "scanning", time.time()
        threading.Thread(target=self._run, args=(delay,), daemon=True, name="FileIndex").start()

    def kick(self) -> None:
        """Start scanning NOW (a search arrived before the delayed background scan began)."""
        self._go.set()

    def _run(self, delay: float) -> None:
        if delay:
            self._go.wait(delay)               # kick() skips the quiet-start delay
        try:
            roots = self._roots_override if self._roots_override is not None else _roots()
            done = set()
            for root in roots:
                self._walk(root, done)
        except Exception as e:
            print(f"[FileIndex] scan error: {type(e).__name__}: {e}")
        self.state, self.finished = "ready", time.time()
        print(f"[FileIndex] ready: {len(self._items):,} entries in {self.finished - self.started:.0f}s")

    def _walk(self, root: str, done: set) -> None:
        stack = [root]
        while stack and len(self._items) < MAX_ENTRIES:
            cur = stack.pop()
            key = os.path.normcase(os.path.abspath(cur))
            if key in done:
                continue
            done.add(key)
            try:
                with os.scandir(cur) as it:
                    entries = list(it)
            except (PermissionError, FileNotFoundError, OSError):
                continue
            self.scanned += 1
            with self._lock:
                self._dirs.append(cur)
                di = len(self._dirs) - 1
            batch = []
            for e in entries:
                try:
                    name = e.name
                    low = name.lower()
                    if e.is_dir(follow_symlinks=False):
                        if _skip_dir(low, cur):
                            continue
                        stack.append(e.path)
                        batch.append((name, di, True))
                    else:
                        if os.path.splitext(low)[1] in SKIP_EXT:
                            continue
                        batch.append((name, di, False))
                except OSError:
                    continue
            self._items.extend(batch)

    # ── search ──────────────────────────────────────────────────────────────
    def _everything(self, tokens, exts, kind, limit) -> list[Hit]:
        exe = shutil.which("es") or shutil.which("es.exe")
        if not exe:
            return []
        q = list(tokens)
        if exts:
            q.append("ext:" + ";".join(e.lstrip(".") for e in sorted(exts)))
        if kind == "folder":
            q.append("/ad")
        try:
            out = subprocess.run([exe, "-n", str(limit * 6), "-sort", "date-modified-descending", *q], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=6,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        except Exception:
            return []
        return [Hit(path=p.strip(), name=os.path.basename(p.strip()), is_dir=os.path.isdir(p.strip()))
                for p in out.splitlines() if p.strip() and os.path.exists(p.strip())]

    def search(self, query: str, *, file_type: str = "", kind: str = "any", limit: int = 8, under: str = "") -> dict:
        t0 = time.time()
        tokens, exts = parse_query(query, file_type)
        info = {"hits": [], "count": len(self._items), "state": self.state, "tokens": tokens, "exts": sorted(exts), "took": 0.0}
        if not tokens and not exts:
            return info
        hits = self._everything(tokens, exts, kind, limit)
        if not hits:
            hits = self._scan(tokens, exts, kind, under.lower().strip())
            hits += self._fresh(tokens, exts, kind, under.lower().strip(), {h.path.lower() for h in hits})
        hits = self._finish(hits, tokens, limit)
        info.update(hits=hits, took=round(time.time() - t0, 2))
        return info

    def _fresh(self, tokens, exts, kind, under, known: set) -> list[Hit]:
        """The index is built once at start-up, so also look live in the folders where new files land."""
        if not tokens or self._roots_override is not None:
            return []
        out: list[Hit] = []
        home = os.path.expanduser("~")
        stack = [(os.path.join(home, d), 0) for d in ("Desktop", "Downloads", "Documents", "OneDrive")]
        seen = 0
        while stack and seen < 6000:
            cur, depth = stack.pop()
            try:
                with os.scandir(cur) as it:
                    entries = list(it)
            except OSError:
                continue
            for e in entries:
                seen += 1
                try:
                    isd = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                low = e.name.lower()
                if isd and depth < 2 and not _skip_dir(low, cur):
                    stack.append((e.path, depth + 1))
                if (kind == "folder" and not isd) or (kind == "file" and isd) or (exts and (isd or os.path.splitext(low)[1] not in exts)):
                    continue
                if all(t in low for t in tokens) and e.path.lower() not in known and (not under or under in cur.lower()):
                    out.append(Hit(path=e.path, name=e.name, is_dir=isd))
        return out

    def _scan(self, tokens, exts, kind, under) -> list[Hit]:
        items, dirs = self._items, self._dirs
        n = len(items)
        want_dir, want_file = kind == "folder", kind == "file"
        strong: list[tuple] = []
        seen: set[int] = set()
        for i in range(n):
            name, di, isd = items[i]
            if (want_dir and not isd) or (want_file and isd):
                continue
            ln = name.lower()
            if exts and (isd and not want_dir):
                continue                                    # a type filter (pdf, photo …) means files only
            if exts and not isd and os.path.splitext(ln)[1] not in exts:
                continue
            if tokens and not all(t in ln for t in tokens):
                continue
            strong.append((name, di, isd))
            seen.add(i)
            if len(strong) >= 4000:
                break
        cands = strong
        if len(cands) < 3 and tokens:                      # near matches: OR-match, then typos via trigrams
            weak = []
            for i in range(n):
                if i in seen:
                    continue                                # already an exact match
                name, di, isd = items[i]
                if (want_dir and not isd) or (want_file and isd):
                    continue
                ln = name.lower()
                if exts and (isd and not want_dir):
                    continue
                if exts and not isd and os.path.splitext(ln)[1] not in exts:
                    continue
                hit = sum(1 for t in tokens if t in ln)
                if not hit:
                    for t in tokens:
                        if len(t) >= 4:
                            grams = {t[k:k + 3] for k in range(len(t) - 2)}
                            if sum(1 for g in grams if g in ln) / len(grams) >= 0.7:
                                hit = 0.6
                                break
                if hit:
                    weak.append((name, di, isd))
                    if len(weak) >= 3000:
                        break
            cands = strong + weak
        out = []
        for name, di, isd in cands:
            d = dirs[di] if di < len(dirs) else ""
            if under and under not in d.lower():
                continue
            out.append(Hit(path=os.path.join(d, name), name=name, is_dir=isd))
        return out

    def _finish(self, hits: list[Hit], tokens: list[str], limit: int) -> list[Hit]:
        rx = [re.compile(r"(?<![a-z0-9])" + re.escape(t)) for t in tokens]
        joined = " ".join(tokens)
        for h in hits:
            ln = h.name.lower()
            stem = os.path.splitext(ln)[0]
            s = sum(3 if r.search(ln) else 1 for r in rx) + sum(2 for t in tokens if t in ln)
            norm_stem = re.sub(r"[\W_]+", " ", stem).strip()
            if joined and norm_stem == joined:
                s += 6
            if tokens and not all(t in ln for t in tokens):
                s -= 4 + 3 * (1 - difflib.SequenceMatcher(None, joined, norm_stem).ratio())
            s -= len(stem) * 0.02
            pl = h.path.lower().replace("\\", "/")
            if any(k in pl for k in ("/desktop/", "/documents/", "/downloads/", "/onedrive/")):
                s += 2
            h.score = s
        hits.sort(key=lambda h: h.score, reverse=True)
        top = hits[:max(limit * 3, 24)]
        now = time.time()
        for h in top:
            try:
                st = os.stat(h.path)
                h.size, h.mtime = st.st_size, st.st_mtime
                age = now - st.st_mtime
                h.score += 1.5 if age < 30 * 86400 else (0.5 if age < 365 * 86400 else 0)
            except OSError:
                h.score -= 100                                  # vanished since indexing
        top = [h for h in top if h.score > -50]
        top.sort(key=lambda h: h.score, reverse=True)
        return top[:limit]


INDEX = FileIndex()


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n} B"
