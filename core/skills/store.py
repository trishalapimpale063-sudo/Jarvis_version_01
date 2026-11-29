"""
core/skills/store.py — where learned skills live on this computer.

    memory/skills/skills.json            approved (and disabled) skills: the only ones that can run
    memory/skills/drafts.json            skills waiting for the user's review; never executable
    memory/skills/versions/<id>/vN.json  every earlier version of a skill, so a correction can be rolled back

Plain JSON written atomically through memory/safe_store.py (a damaged file is restored from its backup, never silently
emptied). It survives restarts of JARVIS and Windows, conversation resets and switching AI provider, because nothing here
is kept in a model or a chat. JARVIS_SKILLS_DIR moves the folder (the tests use a scratch folder).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from core.skills.schema import SCHEMA_VERSION, Skill

_lock = threading.RLock()


def _base() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent.parent


def default_dir() -> Path:
    env = os.environ.get("JARVIS_SKILLS_DIR")
    return Path(env) if env else _base() / "memory" / "skills"


def _valid(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("skills"), dict)


class SkillStore:
    def __init__(self, folder: Optional[Path] = None, log=print):
        self.dir = Path(folder) if folder else default_dir()
        self._log = log
        self._cache: dict[str, tuple[float, dict]] = {}

    # ── files ──────────────────────────────────────────────────────────────
    @property
    def skills_path(self) -> Path:
        return self.dir / "skills.json"

    @property
    def drafts_path(self) -> Path:
        return self.dir / "drafts.json"

    def _read(self, path: Path) -> dict:
        from memory import safe_store
        with _lock:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = -1.0
            hit = self._cache.get(str(path))
            if hit and hit[0] == mtime and mtime >= 0:
                return hit[1]
            data, where = safe_store.load(path, valid=_valid, log=lambda m: self._log(f"[Skills] {m}"))
            if data is None:
                data = {"schema_version": SCHEMA_VERSION, "skills": {}}
            self._cache[str(path)] = (mtime, data)
            return data

    def _write(self, path: Path, data: dict) -> None:
        from memory import safe_store
        with _lock:
            data["schema_version"] = SCHEMA_VERSION
            safe_store.save(path, data, valid=_valid)
            self._cache.pop(str(path), None)

    # ── approved skills ────────────────────────────────────────────────────
    def all(self, include_disabled: bool = True) -> list[Skill]:
        out = []
        for d in self._read(self.skills_path)["skills"].values():
            try:
                sk = Skill.from_dict(d)
            except Exception as e:                      # one bad record must not hide the others
                self._log(f"[Skills] skipped a damaged skill record: {e}")
                continue
            if include_disabled or sk.status == "approved":
                out.append(sk)
        return sorted(out, key=lambda s: s.name.lower())

    def get(self, skill_id: str) -> Optional[Skill]:
        d = self._read(self.skills_path)["skills"].get(skill_id)
        return Skill.from_dict(d) if d else None

    def find(self, name_or_id: str) -> Optional[Skill]:
        """By id, exact name, or the closest name (ignoring case and punctuation)."""
        q = (name_or_id or "").strip()
        if not q:
            return None
        hit = self.get(q)
        if hit:
            return hit
        from core.skills.schema import slug
        sq = slug(q)
        skills = self.all()
        for sk in skills:
            if slug(sk.name) == sq:
                return sk
        for sk in skills:
            if sq in slug(sk.name) or slug(sk.name) in sq:
                return sk
        return None

    def save(self, sk: Skill, change: str = "") -> Skill:
        """Store an approved skill. An existing one keeps its earlier version under versions/ and gets version + 1."""
        with _lock:
            data = self._read(self.skills_path)
            old = data["skills"].get(sk.id)
            if old:
                self._archive(old)
                sk.version = max(int(old.get("version", 1)) + 1, sk.version)
                sk.stats = old.get("stats") or sk.stats
                sk.created = old.get("created", sk.created)
            sk.updated = time.time()
            sk.history = (list(sk.history) + [{"version": sk.version, "at": time.strftime("%Y-%m-%d %H:%M"),
                                                 "change": (change or ("taught" if not old else "updated"))[:200]}])[-20:]
            data = json.loads(json.dumps(data))           # never mutate the cached copy in place
            data["skills"][sk.id] = sk.to_dict()
            self._write(self.skills_path, data)
            return sk

    def _archive(self, old: dict) -> None:
        try:
            folder = self.dir / "versions" / str(old.get("id"))
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"v{int(old.get('version', 1))}.json").write_text(json.dumps(old, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            self._log(f"[Skills] could not keep the previous version: {e}")

    def versions(self, skill_id: str) -> list[int]:
        folder = self.dir / "versions" / skill_id
        return sorted(int(p.stem[1:]) for p in folder.glob("v*.json") if p.stem[1:].isdigit()) if folder.exists() else []

    def load_version(self, skill_id: str, version: int) -> Optional[Skill]:
        p = self.dir / "versions" / skill_id / f"v{int(version)}.json"
        try:
            return Skill.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            return None

    def delete(self, skill_id: str) -> bool:
        """Removes a skill from the runnable list. Its last version is archived first, so nothing is lost for good."""
        with _lock:
            data = self._read(self.skills_path)
            old = data["skills"].get(skill_id)
            if not old:
                return False
            self._archive(old)
            data = json.loads(json.dumps(data))
            del data["skills"][skill_id]
            self._write(self.skills_path, data)
            return True

    def set_status(self, skill_id: str, status: str) -> Optional[Skill]:
        with _lock:
            data = json.loads(json.dumps(self._read(self.skills_path)))
            d = data["skills"].get(skill_id)
            if not d:
                return None
            d["status"] = status
            d["updated"] = time.time()
            self._write(self.skills_path, data)
            return Skill.from_dict(d)

    def record_run(self, skill_id: str, ok: bool, summary: str) -> None:
        with _lock:
            data = json.loads(json.dumps(self._read(self.skills_path)))
            d = data["skills"].get(skill_id)
            if not d:
                return
            st = d.setdefault("stats", {})
            st["runs"] = int(st.get("runs", 0)) + 1
            st["succeeded"] = int(st.get("succeeded", 0)) + (1 if ok else 0)
            st["last_run"] = time.time()
            st["last_result"] = summary[:160]
            self._write(self.skills_path, data)

    # ── drafts ─────────────────────────────────────────────────────────────
    def drafts(self) -> list[Skill]:
        return [Skill.from_dict(d) for d in self._read(self.drafts_path)["skills"].values()]

    def get_draft(self, skill_id: str = "") -> Optional[Skill]:
        ds = self._read(self.drafts_path)["skills"]
        if skill_id:
            d = ds.get(skill_id)
            return Skill.from_dict(d) if d else None
        if not ds:
            return None
        latest = max(ds.values(), key=lambda d: d.get("updated", 0))
        return Skill.from_dict(latest)

    def save_draft(self, sk: Skill) -> Skill:
        with _lock:
            sk.status = "draft"
            sk.updated = time.time()
            data = json.loads(json.dumps(self._read(self.drafts_path)))
            data["skills"][sk.id] = sk.to_dict()
            self._write(self.drafts_path, data)
            return sk

    def drop_draft(self, skill_id: str) -> bool:
        with _lock:
            data = json.loads(json.dumps(self._read(self.drafts_path)))
            if skill_id not in data["skills"]:
                return False
            del data["skills"][skill_id]
            self._write(self.drafts_path, data)
            return True

    def wipe(self) -> None:
        """Tests only."""
        with _lock:
            shutil.rmtree(self.dir, ignore_errors=True)
            self._cache.clear()
