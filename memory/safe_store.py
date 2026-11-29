"""
memory/safe_store.py — a damaged file must never erase what it held.

Before this, a settings, memory or chat file that could not be read (a torn write, a disk error, a bad hand edit) was
treated as empty, and the very next save wrote that emptiness over it: every API key, every remembered fact, the whole
conversation, gone without a word.

Now:
    * a good file is copied to "<name>.bak" at most once a minute, just before it is replaced;
    * a file that cannot be read is moved aside as "<name>.corrupt-<time>" (never deleted), and the backup is used;
    * if there is no usable backup either, the caller is told the data is lost and the damaged copy is still on disk.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

BACKUP_EVERY_SECONDS = 60.0
KEEP_CORRUPT = 5
_lock = threading.RLock()


def backup_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _parse(path: Path, valid: Optional[Callable[[Any], bool]]) -> tuple[bool, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False, None
    return (True, data) if (valid is None or valid(data)) else (False, None)


def _quarantine(path: Path, log: Callable[[str], None]) -> Optional[Path]:
    """Move the unreadable file aside. It is evidence and may be repairable by hand, so it is never deleted here."""
    target = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
    n = 1
    while target.exists():
        target = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}-{n}")
        n += 1
    try:
        os.replace(path, target)
    except OSError as e:
        log(f"could not move the damaged file aside ({e}); leaving it in place")
        return None
    old = sorted(path.parent.glob(path.name + ".corrupt-*"), key=lambda p: p.stat().st_mtime)
    for extra in old[:-KEEP_CORRUPT]:
        try:
            extra.unlink()
        except OSError:
            pass
    return target


def load(path: Path, valid: Optional[Callable[[Any], bool]] = None, log: Callable[[str], None] = print) -> tuple[Any, str]:
    """-> (data, where it came from): 'main' | 'backup' | 'missing' | 'lost'. data is None for 'missing' and 'lost'."""
    path = Path(path)
    with _lock:
        if path.exists():
            ok, data = _parse(path, valid)
            if ok:
                return data, "main"
            kept = _quarantine(path, log)
            bak = backup_path(path)
            ok, data = _parse(bak, valid) if bak.exists() else (False, None)
            if ok:
                try:
                    shutil.copy2(bak, path)
                except OSError:
                    pass
                log(f"{path.name} was damaged. I restored it from the backup taken at "
                    f"{time.strftime('%H:%M on %d %b', time.localtime(bak.stat().st_mtime))}" + (f"; the damaged copy is kept as {kept.name}." if kept else "."))
                return data, "backup"
            log(f"{path.name} was damaged and there is no usable backup" + (f". The damaged copy is kept as {kept.name}." if kept else "."))
            return None, "lost"
        bak = backup_path(path)
        if bak.exists():                                   # the main file vanished (interrupted replace): the backup still counts
            ok, data = _parse(bak, valid)
            if ok:
                return data, "backup"
        return None, "missing"


def save(path: Path, data: Any, indent: int = 2, valid: Optional[Callable[[Any], bool]] = None) -> None:
    """Write atomically. The file being replaced becomes the backup if it is still good and the backup is stale."""
    path = Path(path)
    text = json.dumps(data, indent=indent, ensure_ascii=False)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            bak = backup_path(path)
            try:
                stale = not bak.exists() or time.time() - bak.stat().st_mtime >= BACKUP_EVERY_SECONDS
                if stale and _parse(path, valid)[0]:
                    shutil.copy2(path, bak)
            except OSError:
                pass
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:                         # antivirus or a sync tool holding the file for a moment
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
