"""
core/skills/engine.py — the Desktop Skill Engine's front door.

Used by the desktop_skill tool (voice, typed chat, task engine), by core/command_router.py (typed and spoken commands
that need no model) and by the Settings → Desktop Skills page.

    discover(request)   1. a native JARVIS tool?   2. a plugin / integration?   3. a learned skill?   4. new → offer Teach Mode
    teach_start(task)   refuses to record something JARVIS already knows (unless told "teach anyway")
    teach_stop()        demonstration → draft skill → shown to the user for review
    correct(change)     "rename parameter text to note", "step 4 sends", "remove step 3", "call it Save a note" ...
    approve()           only now does the skill become runnable (saved, versioned, noted in memory)
    run(name, values)   asks first when a step cannot be undone (always, whatever confirm_actions says), then runs and verifies
    stop()              stops a run at once; during Teach Mode it finishes the lesson
"""
from __future__ import annotations

import difflib
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from core.skills import inference
from core.skills.schema import Skill, missing_values, placeholders, resolve_values, slug, validate
from core.skills.store import SkillStore

# Requests JARVIS can already do with an existing tool. Checked against the live tool list, so a tool that is not
# loaded does not count. These are deliberately about *kinds* of jobs, not exact phrasings (the command router does those).
CAPABILITY_HINTS: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"\b(?:whatsapp|telegram|discord|signal)\b.*\b(?:send|message|text|msg|tell|reply)\b|"
                r"\b(?:send|message|text|msg|tell|reply)\b.*\b(?:whatsapp|telegram|discord|signal)\b", re.I), "send_message", "send messages"),
    (re.compile(r"\b(?:e-?mails?|gmail|inbox|outlook\s+mail)\b", re.I), "email_control", "e-mail"),
    (re.compile(r"\b(?:play|pause|resume|skip|queue)\b.*\b(?:song|music|spotify|youtube|video|track|playlist)\b|"
                r"\b(?:spotify|youtube)\b.*\b(?:play|pause|resume)\b", re.I), "play_media", "play music and videos"),
    (re.compile(r"\b(?:search|look\s+up)\b.*\b(?:the\s+web|internet|online|on\s+google)\b|^(?:please\s+)?google\s+(?!sheets|docs|drive|slides|forms|calendar|meet)\w+", re.I),
     "web_search", "search the web"),
    (re.compile(r"\b(?:files?|folders?|pdfs?|documents?|downloads)\b.*\b(?:find|search|open|move|copy|rename|delete|create|zip|organi[sz]e)\b|"
                r"\b(?:find|search|open|move|copy|rename|delete|create|zip|organi[sz]e)\b.*\b(?:files?|folders?|pdfs?|downloads)\b", re.I),
     "file_controller", "work with files and folders"),
    (re.compile(r"\b(?:volume|brightness|wi-?fi|bluetooth|shut\s*down|restart|reboot|lock\s+(?:the\s+)?(?:pc|screen|computer)|screenshot|night\s+light|dark\s+mode)\b", re.I),
     "computer_settings", "change PC settings"),
    (re.compile(r"\b(?:remind|reminder|alarm|timer)\b", re.I), "reminder", "set reminders"),
    (re.compile(r"\b(?:weather|forecast|temperature)\b", re.I), "weather_report", "check the weather"),
    (re.compile(r"\b(?:open|go\s+to|visit|browse)\b.*\b(?:website|site|url|web\s*page|\.com|\.org|\.in)\b", re.I), "browser_control", "use websites"),
    (re.compile(r"^(?:please\s+)?(?:open|launch|start)\s+(?:the\s+|my\s+)?[\w .+-]{2,30}?(?:\s+app)?$", re.I), "open_app", "open apps"),
    (re.compile(r"\b(?:minimi[sz]e|maximi[sz]e|switch\s+to|close)\b.*\bwindows?\b", re.I), "windows_control", "manage windows"),
    (re.compile(r"\bair\s*(?:cursor|mouse)\b", re.I), "air_cursor", "Air Cursor"),
    (re.compile(r"\b(?:flights?)\b", re.I), "flight_finder", "find flights"),
    (re.compile(r"\b(?:cpu|ram|battery|disk\s+space|system\s+status)\b", re.I), "system_status", "check the PC's health"),
]
# Teach Mode switches itself off when the user has stopped showing things (it once stayed on for eleven minutes).
IDLE_FINISH_S = 75.0            # some actions were seen, then nothing for this long: finish and show the draft
IDLE_CANCEL_S = 180.0
IDLE_POLL_S = 2.0           # nothing at all was seen for this long: cancel
# While the user is demonstrating, JARVIS must not operate the PC itself or grab the screen.
_TEACH_ALLOWED = {"desktop_skill", "save_memory", "recall_memory", "manage_memory", "mute_assistant", "shutdown_jarvis",
                  "close_answer_box", "close_camera", "web_search", "weather_report", "system_status", "reminder",
                  "manage_schedule", "manage_monitor", "air_cursor", "flight_finder", "search_files", "find_file", "find_folder"}
_TEACH_SCREEN_LOOKS = {"screen_process", "observe_screen", "answer_question", "inspect_page", "get_active_window"}
_TEACH_SETTINGS_OK = {"volume_up", "volume_down", "volume_set", "mute", "unmute", "brightness_up", "brightness_down"}
_STOPWORDS = set("a an the to on in at of for and or with my me please can could you jarvis how do i it this that is be from into by".split())
_PRE = r"^(?:(?:hey|ok|okay)\s+)?(?:jarvis[,.\s]+)?(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"


@dataclass
class Discovery:
    kind: str                       # native | plugin | skill | unknown
    tool: str = ""
    args: dict = field(default_factory=dict)
    skill: Optional[Skill] = None
    values: dict = field(default_factory=dict)
    label: str = ""
    message: str = ""


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOPWORDS and len(w) > 1]


def trigger_regex(trigger: str) -> Optional[re.Pattern]:
    """'send {message} to {recipient} on slack' -> a regex with named groups. None for triggers too vague to trust."""
    t = re.sub(r"\s+", " ", (trigger or "").strip().lower()).strip(" .!?")
    literal = re.sub(r"\{[a-z0-9_]+\}", " ", t)
    if not t or len(re.findall(r"[a-z0-9]+", literal)) < 2 or not _words(literal):
        return None

    def lit(s: str) -> str:
        return r"\s+".join(re.escape(w) for w in s.split(" ")) if s.strip() else (r"\s+" if s else "")

    parts, pos, seen = [], 0, set()
    for m in re.finditer(r"\{([a-z][a-z0-9_]*)\}", t):
        parts.append(lit(t[pos:m.start()]))
        name = m.group(1)
        parts.append(f"(?P<{name}>.+?)" if name not in seen else f"(?P={name})")
        seen.add(name)
        pos = m.end()
    parts.append(lit(t[pos:]))
    try:
        return re.compile(_PRE + "".join(parts) + r"[.!?]*$", re.I)
    except re.error:
        return None


class SkillEngine:
    def __init__(self, store: Optional[SkillStore] = None, *, recorder_factory=None, runner_factory=None,
                 llm_call=None, use_llm: bool = True, memory_hook: Optional[bool] = None, notify=None, tool_names=None):
        self.store = store or SkillStore()
        self._recorder_factory = recorder_factory
        self._runner_factory = runner_factory
        self._llm_call = llm_call
        self.use_llm = use_llm
        self.memory_hook = (os.environ.get("JARVIS_SKILLS_MEMORY", "1") != "0") if memory_hook is None else memory_hook
        self._notify = notify
        self._tool_names = tool_names               # () -> set of tool names (tests); default: the live tool bus
        self.recorder = None
        self.teach_task = ""
        self.last_task = ""
        self._teach_started = 0.0
        self._stop = threading.Event()
        self._running: Optional[str] = None
        self._lock = threading.RLock()
        self._listeners: list[Callable[[dict], None]] = []
        self.last_message = ""

    # ── status for the UI ──────────────────────────────────────────────────
    def on_status(self, fn: Callable[[dict], None]) -> Callable[[], None]:
        self._listeners.append(fn)

        def off():
            try:
                self._listeners.remove(fn)
            except ValueError:
                pass
        return off

    def status(self) -> dict:
        d = self.store.get_draft()
        return {"teaching": bool(self.recorder and self.recorder.running), "task": self.teach_task,
                "events": self.recorder.event_count if self.recorder else 0, "running": self._running or "",
                "draft": d.name if d else "", "draft_id": d.id if d else "", "skills": len(self.store.all()),
                "message": self.last_message}

    def _emit(self, message: str = "") -> None:
        if message:
            self.last_message = message
        st = self.status()
        for fn in list(self._listeners):
            try:
                fn(st)
            except Exception:
                pass

    def _tell(self, title: str, text: str) -> None:
        """Something finished without the user waiting on a reply (hotkey, time limit, confirmed run)."""
        if self._notify:
            try:
                self._notify(title, text)
                return
            except Exception:
                pass
        try:
            from core import confirm
            confirm.report(title, True, text)
        except Exception:
            print(f"[Skills] {title}: {text}")

    # ── what JARVIS already knows ──────────────────────────────────────────
    def _has_tool(self, name: str) -> bool:
        if self._tool_names is not None:
            return name in self._tool_names()
        from core.tool_bus import BUS
        if BUS.action_registry is None and not BUS.inline_decls:
            return True                               # tool bus not wired (headless use): trust the hint table
        return BUS.has(name)

    def _plugin_match(self, text: str) -> Optional[tuple[str, str]]:
        try:
            from core.tool_bus import BUS
            reg = BUS.plugin_registry
            decls = reg.get_tool_declarations() if reg is not None else []
        except Exception:
            decls = []
        req = set(_words(text))
        if not req:
            return None
        best = None
        for d in decls:
            name = d.get("name", "")
            name_words = set(_words(name.replace("_", " ")))
            desc_words = set(_words(d.get("description", "")))
            named = bool(name_words & req) and len(name_words & req) == len(name_words)
            overlap = len(req & (desc_words | name_words)) / len(req)
            score = (1.0 if named else 0.0) + overlap
            if (named or (overlap >= 0.6 and len(req & desc_words) >= 2)) and (best is None or score > best[0]):
                best = (score, name, (d.get("description") or "")[:80])
        return (best[1], best[2]) if best else None

    def discover(self, text: str) -> Discovery:
        text = (text or "").strip()
        if not text:
            return Discovery("unknown", message="Tell me what the task is first.")
        # 1. native tools: the deterministic command router, then the kinds of jobs the built-in tools cover
        try:
            from core.command_router import route
            r = route(text)
        except Exception:
            r = None
        if r and r[0] != "desktop_skill" and self._has_tool(r[0]):
            from core.tool_bus import BUS
            kind = "plugin" if (BUS.plugin_registry is not None and BUS.plugin_registry.has(r[0])) else "native"
            return Discovery(kind, tool=r[0], args=r[1], label=r[0].replace("_", " "),
                             message=f"I already know how to do that with my {r[0].replace('_', ' ')} tool, so there is nothing to teach.")
        for rx, tool, label in CAPABILITY_HINTS:
            if rx.search(text) and self._has_tool(tool):
                return Discovery("native", tool=tool, label=label,
                                 message=f"I can already {label} with my {tool.replace('_', ' ')} tool, so you do not need to show me.")
        # 2. plugins and integrations
        pm = self._plugin_match(text)
        if pm:
            return Discovery("plugin", tool=pm[0], label=pm[1],
                             message=f"The {pm[0].replace('_', ' ')} plugin already does that, so you do not need to show me.")
        # 3. learned skills
        hit = self.match_request(text, fuzzy=True)
        if hit:
            sk, values = hit
            return Discovery("skill", skill=sk, values=values, label=sk.name,
                             message=f"I learned that already as the skill '{sk.name}' (version {sk.version}).")
        # 4. new
        return Discovery("unknown", message="That is new to me: none of my tools, plugins or learned skills does it. "
                                            "Say 'start teach mode' and show me once, and I will learn it.")

    def match_request(self, text: str, fuzzy: bool = False) -> Optional[tuple[Skill, dict]]:
        t = re.sub(r"\s+", " ", (text or "").strip())
        if not t:
            return None
        skills = [s for s in self.store.all(include_disabled=False)]
        for sk in skills:
            for trig in sk.triggers:
                rx = trigger_regex(trig)
                m = rx.match(t) if rx else None
                if m:
                    vals = {k: v.strip(" \"'“”‘’") for k, v in m.groupdict().items() if v}
                    return sk, vals
        if not fuzzy:
            return None
        norm = " ".join(_words(t))
        best = None
        for sk in skills:
            for cand in [sk.name] + [re.sub(r"\{[a-z0-9_]+\}", " ", x) for x in sk.triggers]:
                c = " ".join(_words(cand))
                if not c:
                    continue
                r = difflib.SequenceMatcher(None, norm, c).ratio()
                if r >= 0.82 and (best is None or r > best[0]):
                    best = (r, sk)
        return (best[1], {}) if best else None

    # ── Teach Mode ─────────────────────────────────────────────────────────
    @property
    def teaching(self) -> bool:
        return bool(self.recorder and self.recorder.running)

    def teach_start(self, task: str = "", force: bool = False) -> str:
        with self._lock:
            task = (task or "").strip()
            if self.teaching:
                return f"Teach Mode is already on ({self.recorder.event_count} things seen so far). Say 'stop teach mode' when you are done."
            if self._running:
                return f"I am running the skill '{self._running}' right now. Say 'stop the skill' first."
            if task and not force:
                found = self.discover(task)
                if found.kind in ("native", "plugin"):
                    self.last_task = task
                    return (found.message + " Just ask me to do it. If you still want to show me your own way, say 'teach anyway'.")
                if found.kind == "skill":
                    self.last_task = task
                    return (found.message + " Ask me to run it, or say 'teach anyway' to show me again and make a new version.")
            if force and not task:
                task = self.last_task
            factory = self._recorder_factory
            if factory is None:
                from core.skills.recorder import Recorder
                factory = lambda **kw: Recorder(**kw)
            self.recorder = factory(on_stop_key=lambda: self._async_stop("Ctrl+Alt+X"), on_limit=lambda why: self._async_stop(why))
            if not self.recorder.start(task=task):
                err = getattr(self.recorder, "error", "") or "the mouse and keyboard could not be watched"
                self.recorder = None
                return f"Could not start Teach Mode: {err}"
            self.teach_task = task
            self.last_task = task or self.last_task
            self._teach_started = time.time()
            threading.Thread(target=self._idle_watch, args=(self.recorder,), daemon=True, name="teach-idle").start()
            msg = ("Teach Mode is on" + (f" for: {task}" if task else "") + ". Now do it yourself, once, at a normal pace, in the "
                   "app itself: I am watching your clicks and keys, not doing anything. I note the window and the names of the "
                   "controls; nothing typed into password fields, nothing inside JARVIS, no pictures. When you are done, say "
                   "'stop teach mode' or press Ctrl+Alt+X (I also stop by myself when nothing happens for a while).")
            self._emit(msg)
            return msg + "\n" + TEACH_ON_NOTE

    def _idle_watch(self, rec) -> None:
        """Finish the lesson when the user has clearly stopped; cancel it when nothing was ever shown."""
        while True:
            time.sleep(IDLE_POLL_S)
            if self.recorder is not rec or not getattr(rec, "running", False):
                return
            now = time.time()
            seen = int(getattr(rec, "event_count", 0) or 0)
            last = float(getattr(rec, "last_input_at", 0.0) or 0.0) or self._teach_started
            if seen and now - last > IDLE_FINISH_S:
                self._async_stop("nothing happened for a while")
                return
            if not seen and now - max(last, self._teach_started) > IDLE_CANCEL_S:
                self.teach_cancel()
                self._tell("Teach Mode", "Teach Mode switched itself off: I did not see any clicks or typing. "
                                         "Say 'start teach mode' when you are ready to show me.")
                return

    def _async_stop(self, why: str) -> None:
        def work():
            text = self.teach_stop(stopped_by=why)
            self._tell("Teach Mode", _short(text))
        threading.Thread(target=work, daemon=True, name="teach-stop").start()

    def teach_stop(self, stopped_by: str = "user") -> str:
        with self._lock:
            if not self.teaching:
                d = self.store.get_draft()
                return ("Teach Mode is not on." + (f" The draft '{d.name}' is still waiting for your review." if d else ""))
            rec, self.recorder = self.recorder, None
            task = self.teach_task
            self.teach_task = ""
        self._emit("Working out what you showed me…")
        demo = rec.stop(stopped_by=stopped_by)
        try:
            sk = inference.infer(demo, task=task, use_llm=self.use_llm, llm_call=self._llm_call)
        except ValueError as e:
            self._emit(str(e))
            return f"Teach Mode is off. {e}"
        except Exception as e:
            self._emit("Could not turn the lesson into a skill.")
            return f"Teach Mode is off, but I could not turn the lesson into a skill: {type(e).__name__}: {e}"
        self.store.save_draft(sk)
        msg = ("Teach Mode is off. Here is what I learned. Nothing is saved as a usable skill until you approve it.\n\n"
               + inference.describe(sk) + "\n\n" + _review_help())
        self._emit(f"Draft '{sk.name}' is ready for review.")
        return msg + "\n" + TEACH_DONE_NOTE

    def teach_cancel(self) -> str:
        with self._lock:
            if not self.teaching:
                return "Teach Mode is not on."
            rec, self.recorder = self.recorder, None
            self.teach_task = ""
        rec.stop(stopped_by="cancel")
        self._emit("Teach Mode cancelled. Nothing was kept.")
        return "Teach Mode cancelled. I kept nothing from that lesson."

    # ── review, corrections, approval ──────────────────────────────────────
    def draft(self) -> Optional[Skill]:
        return self.store.get_draft()

    def review(self, name: str = "") -> str:
        if name:
            sk = self.store.find(name)
            if sk:
                return inference.describe(sk)
        d = self.store.get_draft()
        if not d:
            return "There is no draft waiting for review. Say 'start teach mode' to teach me something new."
        problems = validate(d)
        return inference.describe(d) + ("\n\nStill to fix before I can save it: " + "; ".join(problems) if problems else "") + "\n\n" + _review_help()

    def correct(self, change, skill: str = "") -> str:
        """Change the draft (or start a new version of an approved skill). `change` is plain words or a dict from the UI."""
        with self._lock:
            if skill:
                base = self.store.find(skill)
                if not base:
                    return f"I have no skill called '{skill}'."
                d = Skill.from_dict(base.to_dict())
                d.status = "draft"
            else:
                d = self.store.get_draft()
            if not d:
                return "There is no draft to correct. Teach me something first, or name the skill to change."
            try:
                said = apply_corrections(d, change)
            except ValueError as e:
                return f"I did not change anything: {e}"
            if not said:
                return ("I did not understand that correction. Examples: 'rename parameter text to note', 'call it Save a note', "
                        "'remove step 3', 'step 5 sends', 'make recipient fixed as Bob', 'add trigger \"note {note}\"'.")
            d.sync_confirmation()
            self.store.save_draft(d)
            self._emit(f"Draft '{d.name}' changed.")
            return "Changed: " + "; ".join(said) + ".\n\n" + inference.describe(d) + "\n\nSay 'approve the skill' when it is right."

    def approve(self, skill_id: str = "") -> str:
        with self._lock:
            d = self.store.get_draft(skill_id)
            if not d:
                return "There is no draft waiting for approval."
            d.sync_confirmation()
            problems = validate(d)
            if problems:
                return "I cannot save it yet: " + "; ".join(problems) + "."
            d.status = "approved"
            existing = self.store.get(d.id)
            saved = self.store.save(d, change="corrected and approved" if existing else "taught and approved")
            self.store.drop_draft(d.id)
            self._remember(saved)
            msg = (f"Saved '{saved.name}' as version {saved.version}. Ask me for it any time"
                   + (f", for example: \"{saved.triggers[0]}\"" if saved.triggers else "") + "."
                   + (" I will always ask you before it runs, because it has a step that cannot be undone." if saved.needs_confirmation() else ""))
            self._emit(msg)
            return msg

    def discard(self, skill_id: str = "") -> str:
        d = self.store.get_draft(skill_id)
        if not d:
            return "There is no draft to discard."
        self.store.drop_draft(d.id)
        self._emit(f"Draft '{d.name}' discarded.")
        return f"Discarded the draft '{d.name}'. Nothing was saved."

    # ── memory (a pointer only: the skill itself always lives in the skill store) ──
    def _memory_key(self, sk: Skill) -> str:
        return f"learned_skill_{slug(sk.name, 30)}"

    def _remember(self, sk: Skill) -> None:
        if not self.memory_hook:
            return
        try:
            from memory.memory_manager import update_memory
            ask = sk.triggers[0] if sk.triggers else sk.name.lower()
            update_memory({"notes": {self._memory_key(sk): {"value": f"Learned desktop skill '{sk.name}' in {sk.app_label}: {sk.purpose[:120]} "
                                                                      f"Ask like \"{ask}\"; it runs with the desktop_skill tool."}}})
        except Exception as e:
            print(f"[Skills] memory note not written: {e}")

    def _forget(self, sk: Skill) -> None:
        if not self.memory_hook:
            return
        try:
            from memory.memory_manager import forget
            forget(self._memory_key(sk), "notes")
        except Exception:
            pass

    # ── library ────────────────────────────────────────────────────────────
    def list_text(self) -> str:
        skills = self.store.all()
        d = self.store.get_draft()
        if not skills:
            return "I have not learned any desktop skills yet." + (f" The draft '{d.name}' is waiting for review." if d else
                                                                 " Say 'start teach mode' and show me something.")
        rows = [f"• {s.name} — {s.app_label}, v{s.version}, {round(s.confidence * 100)}% sure"
                + (", asks first" if s.needs_confirmation() else "") + (" (disabled)" if s.status == "disabled" else "")
                + (f"; say \"{s.triggers[0]}\"" if s.triggers else "") for s in skills]
        return "Learned desktop skills:\n" + "\n".join(rows) + (f"\nDraft waiting for review: {d.name}" if d else "")

    def delete(self, name: str) -> str:
        sk = self.store.find(name)
        if not sk:
            return f"I have no skill called '{name}'."
        self.store.delete(sk.id)
        self._forget(sk)
        self._emit(f"Deleted '{sk.name}'.")
        return f"Deleted the skill '{sk.name}'. Its last version is archived in memory/skills/versions, so it can be restored."

    def set_enabled(self, name: str, on: bool) -> str:
        sk = self.store.find(name)
        if not sk:
            return f"I have no skill called '{name}'."
        self.store.set_status(sk.id, "approved" if on else "disabled")
        self._emit("")
        return f"'{sk.name}' is {'enabled' if on else 'disabled'}."

    def rollback(self, name: str, version: int = 0) -> str:
        sk = self.store.find(name)
        if not sk:
            return f"I have no skill called '{name}'."
        vs = self.store.versions(sk.id)
        if not vs:
            return f"'{sk.name}' has no earlier version."
        v = version or vs[-1]
        old = self.store.load_version(sk.id, v)
        if not old:
            return f"Version {v} of '{sk.name}' is not available."
        old.status = "approved"
        saved = self.store.save(old, change=f"rolled back to version {v}")
        return f"'{saved.name}' is back to how version {v} worked (now saved as version {saved.version})."

    # ── running ────────────────────────────────────────────────────────────
    def _runner(self):
        if self._runner_factory:
            return self._runner_factory(progress=lambda m: self._emit(m))
        from core.skills.runner import SkillRunner
        return SkillRunner(progress=lambda m: self._emit(m))

    def run(self, name: str = "", values: Optional[dict] = None, request: str = "") -> str:
        values = {k: str(v) for k, v in (values or {}).items() if v not in (None, "")}
        sk = self.store.find(name) if name else None
        extracted: dict = {}
        if sk is None and request:
            hit = self.match_request(request, fuzzy=True)
            if hit:
                sk, extracted = hit
        if sk is None:
            known = ", ".join(s.name for s in self.store.all(include_disabled=False)[:8])
            return (f"I have no learned skill called '{name or request}'." + (f" I know: {known}." if known else " I have not learned any yet."))
        if sk.status != "approved":
            return f"The skill '{sk.name}' is disabled. Say 'enable skill {sk.name}' first."
        if self.teaching:
            return "Teach Mode is on. Say 'stop teach mode' before I run a skill."
        if self._running:
            return f"I am already running '{self._running}'. Say 'stop the skill' first."
        if request and not extracted:
            hit = self.match_request(request)
            if hit and hit[0].id == sk.id:
                extracted = hit[1]
        vals = {**extracted, **values}
        unknown = set(vals) - {p.name for p in sk.parameters}
        for k in list(unknown):                       # a value given under a near name ("text" for "note") is kept only if unambiguous
            del vals[k]
        missing = missing_values(sk, vals)
        if missing:
            return (f"To run '{sk.name}' I need: " + ", ".join(missing) + f". Tell me, e.g. 'run skill {sk.name} with "
                    + "; ".join(f"{m}=…" for m in missing) + "'.\n[ASK_USER] Ask the user for "
                    + ("it" if len(missing) == 1 else "them") + ", then call desktop_skill again with the values.")
        if sk.needs_confirmation():
            from core import confirm
            from core.audit import fingerprint
            title = f"Run learned skill '{sk.name}'?"
            detail = confirmation_detail(sk, resolve_values(sk, vals))
            return confirm.request(key=f"skill:{sk.id}:{fingerprint(sk.id, vals)}", title=title, detail=detail,
                                   run=lambda: self.execute(sk, vals, confirmed=True), always=True)
        return self.execute(sk, vals, confirmed=False)

    def execute(self, sk: Skill, values: dict, confirmed: bool = False) -> str:
        with self._lock:
            if self._running:
                return f"I am already running '{self._running}'."
            self._running = sk.name
            self._stop.clear()
        self._emit(f"Running '{sk.name}'… (Ctrl+Alt+X or 'stop the skill' stops it)")
        runner = None
        try:
            runner = self._runner()
            res = runner.run(sk, values, self._stop, confirmed=confirmed)
        except Exception as e:
            from core.skills.runner import RunResult
            res = RunResult(False, "failed", f"Could not finish '{sk.name}': {type(e).__name__}: {e}")
        finally:
            with self._lock:
                self._running = None
        self.store.record_run(sk.id, res.ok, res.message)
        healed = list(getattr(runner, "healed", []) or [])
        if healed and res.ok and res.status == "success":      # only a run whose result was verified may propose a change
            try:
                from core.self_healing.skill_healing import propose_update
                note = propose_update(self.store, sk, healed)
                if note:
                    res.details.append(note)
            except Exception as e:
                print(f"[Skills] self-healing proposal not saved: {e}")
        self._emit(res.message)
        return res.text()

    def stop(self) -> str:
        if self.teaching:
            return self.teach_stop(stopped_by="stop command")
        if self._running:
            self._stop.set()
            return f"Stopping '{self._running}' now."
        return "Nothing is running: no skill and no Teach Mode."


# ═════════════════════════════════════════════════════════════════════════════
#  Corrections
# ═════════════════════════════════════════════════════════════════════════════
_C_RENAME_PARAM = re.compile(r"^(?:rename|call)\s+(?:the\s+)?(?:parameter|param|value|field)\s+\{?(?P<a>[\w ]+?)\}?\s+(?:to|as)?\s*\{?(?P<b>[\w ]+?)\}?$", re.I)
_C_NAME = re.compile(r"^(?:call|name|rename)\s+(?:it|the\s+skill|this\s+skill|this|the\s+draft)\s+(?:to\s+)?[\"'“]?(?P<n>.+?)[\"'”]?$", re.I)
_C_REMOVE = re.compile(r"^(?:remove|delete|drop|skip)\s+step\s+(?P<n>\d+)$", re.I)
_C_RISKY = re.compile(r"^step\s+(?P<n>\d+)\s+(?:sends|deletes|submits|pays|posts|publishes|is\s+irreversible|cannot\s+be\s+undone|needs\s+(?:a\s+)?confirmation|is\s+risky|is\s+dangerous)(?:\s+.*)?$", re.I)
_C_SAFE = re.compile(r"^step\s+(?P<n>\d+)\s+(?:is\s+safe|is\s+not\s+risky|can\s+be\s+undone|is\s+reversible|does\s+not\s+send)$", re.I)
_C_OPTIONAL = re.compile(r"^step\s+(?P<n>\d+)\s+is\s+optional$", re.I)
_C_FIXED = re.compile(r"^(?:make\s+)?\{?(?P<p>\w+)\}?\s+(?:fixed|constant|always)(?:\s+(?:as|to|=))?\s*[\"'“]?(?P<v>.*?)[\"'”]?$", re.I)
_C_DESC = re.compile(r"^(?:parameter\s+)?\{?(?P<p>\w+)\}?\s+(?:means|is\s+the)\s+(?P<d>.+)$", re.I)
_C_PURPOSE = re.compile(r"^(?:the\s+)?purpose\s+(?:is\s+)?(?:to\s+)?(?P<d>.+)$", re.I)
_C_TRIGGER = re.compile(r"^(?:add\s+(?:the\s+)?(?:trigger|phrase)|i\s+will\s+say|ask\s+for\s+it\s+(?:like|with))\s+[\"'“]?(?P<t>.+?)[\"'”]?$", re.I)
_C_APP = re.compile(r"^(?:the\s+)?app\s+(?:is|should\s+be)\s+(?P<a>.+)$", re.I)


def apply_corrections(sk: Skill, change) -> list[str]:
    """Apply one correction (plain words) or several (dict from the Settings page). Returns what changed."""
    said: list[str] = []
    if isinstance(change, dict):
        if change.get("name"):
            sk.name = str(change["name"]).strip()[:60]
            said.append(f"name is now '{sk.name}'")
        if change.get("purpose"):
            sk.purpose = str(change["purpose"]).strip()[:240]
            said.append("purpose updated")
        renames = {str(k): str(v) for k, v in (change.get("rename_params") or {}).items() if str(k) != str(v)}
        if renames:
            _rename(sk, renames)
            said.append("renamed " + ", ".join(f"{a}→{b}" for a, b in renames.items()))
        for pname, desc in (change.get("param_descriptions") or {}).items():
            p = sk.param(pname)
            if p:
                p.description = str(desc)[:160]
        for pname, val in (change.get("defaults") or {}).items():
            p = sk.param(pname)
            if p:
                p.default = str(val)
                p.required = not bool(str(val))
        for sid, flag in (change.get("irreversible") or {}).items():
            st = sk.step(int(sid))
            if st:
                st.irreversible = bool(flag)
                st.risk_reason = st.risk_reason or ("marked by you" if flag else "")
        for sid, desc in (change.get("step_descriptions") or {}).items():
            st = sk.step(int(sid))
            if st and str(desc).strip():
                st.description = str(desc).strip()[:140]
        if change.get("triggers") is not None:
            names = {p.name for p in sk.parameters}
            trig = [str(t).strip().lower() for t in change["triggers"] if str(t).strip()]
            bad = [t for t in trig if not placeholders(t) <= names]
            if bad:
                raise ValueError(f"'{bad[0]}' uses a value the skill does not have")
            sk.triggers = trig
            said.append("triggers updated")
        removes = sorted({int(x) for x in change.get("remove_steps") or []}, reverse=True)
        for sid in removes:
            _remove_step(sk, sid)
        if removes:
            said.append("removed step(s) " + ", ".join(map(str, sorted(removes))))
        if change.get("irreversible") or change.get("defaults") or change.get("param_descriptions") or change.get("step_descriptions"):
            said.append("details updated")
        return said
    text = re.sub(r"\s+", " ", str(change or "").strip()).strip(" .!")
    for part in [p.strip() for p in re.split(r"\s*(?:;|\band then\b|\balso\b)\s*", text) if p.strip()]:
        m = _C_RENAME_PARAM.match(part)
        if m:
            a, b = slug(m.group("a")), slug(m.group("b"))
            if not sk.param(a):
                raise ValueError(f"there is no parameter called {a}")
            if sk.param(b):
                raise ValueError(f"there is already a parameter called {b}")
            _rename(sk, {a: b})
            said.append(f"parameter {a} is now {b}")
            continue
        m = _C_REMOVE.match(part)
        if m:
            _remove_step(sk, int(m.group("n")))
            said.append(f"removed step {m.group('n')}")
            continue
        m = _C_RISKY.match(part)
        if m:
            st = sk.step(int(m.group("n")))
            if not st:
                raise ValueError(f"there is no step {m.group('n')}")
            st.irreversible, st.risk_reason = True, "you said it cannot be undone"
            said.append(f"step {st.id} now asks for confirmation first")
            continue
        m = _C_SAFE.match(part)
        if m:
            st = sk.step(int(m.group("n")))
            if not st:
                raise ValueError(f"there is no step {m.group('n')}")
            st.irreversible, st.risk_reason = False, ""
            said.append(f"step {st.id} is marked safe")
            continue
        m = _C_OPTIONAL.match(part)
        if m:
            st = sk.step(int(m.group("n")))
            if not st:
                raise ValueError(f"there is no step {m.group('n')}")
            st.optional = True
            said.append(f"step {st.id} may be skipped if its control is missing")
            continue
        m = _C_TRIGGER.match(part)
        if m:
            t = m.group("t").strip().lower()
            if not placeholders(t) <= {p.name for p in sk.parameters}:
                raise ValueError(f"'{t}' uses a value the skill does not have")
            sk.triggers = [t] + [x for x in sk.triggers if x != t]
            said.append(f"you can ask \"{t}\"")
            continue
        m = _C_FIXED.match(part)
        if m and sk.param(slug(m.group("p"))):
            p = sk.param(slug(m.group("p")))
            p.default = m.group("v").strip() or p.example
            if not p.default:
                raise ValueError(f"tell me the fixed value for {p.name}")
            p.required = False
            said.append(f"{p.name} is always \"{p.default[:40]}\" unless you say otherwise")
            continue
        m = _C_NAME.match(part)
        if m:
            sk.name = m.group("n").strip()[:60]
            said.append(f"name is now '{sk.name}'")
            continue
        m = _C_PURPOSE.match(part)
        if m:
            sk.purpose = m.group("d").strip()[:240]
            sk.purpose = sk.purpose[:1].upper() + sk.purpose[1:]
            said.append("purpose updated")
            continue
        m = _C_DESC.match(part)
        if m and sk.param(slug(m.group("p"))):
            sk.param(slug(m.group("p"))).description = m.group("d").strip()[:160]
            said.append(f"{slug(m.group('p'))} described")
            continue
        m = _C_APP.match(part)
        if m:
            sk.app_label = m.group("a").strip()[:40]
            for s in sk.steps:
                if s.kind == "launch":
                    s.app = sk.app_label
                    s.description = f"Open or switch to {sk.app_label}"
            said.append(f"the app is opened as '{sk.app_label}'")
            continue
    return said


def _rename(sk: Skill, renames: dict[str, str]) -> None:
    for a, b in renames.items():
        if not sk.param(a):
            raise ValueError(f"there is no parameter called {a}")
        if not re.match(r"^[a-z][a-z0-9_]{0,39}$", b):
            raise ValueError(f"'{b}' is not a usable name (lower-case letters, digits and _)")
    inference.rename_parameters(sk, renames)


def _remove_step(sk: Skill, sid: int) -> None:
    st = sk.step(sid)
    if not st:
        raise ValueError(f"there is no step {sid}")
    if st.kind == "launch" and sid == 1 and len(sk.steps) > 1:
        raise ValueError("step 1 opens the app; the rest depends on it")
    sk.steps.remove(st)
    used = set()
    for s in sk.steps:
        used |= placeholders(s.text) | placeholders(s.args) | (placeholders(s.target.name) | placeholders(s.target.text) if s.target else set())
    sk.parameters = [p for p in sk.parameters if p.name in used]
    names = {p.name for p in sk.parameters}
    sk.triggers = [t for t in sk.triggers if placeholders(t) <= names]
    sk.verification = [v for v in sk.verification if placeholders(v) <= names]
    sk.renumber()


def confirmation_detail(sk: Skill, values: dict) -> str:
    rows = [f"App: {sk.app_label}"]
    for p in sk.parameters:
        v = values.get(p.name, "")
        rows.append(f"{p.name}: {'••••' if p.sensitive else str(v)[:300]}")
    risky = sk.risky_steps
    if risky:
        rows.append("Cannot be undone: " + "; ".join(f"step {s.id} — {s.description} ({s.risk_reason or 'irreversible'})" for s in risky))
    rows.append("Stop at any time with Ctrl+Alt+X, the Stop button, or by moving the mouse.")
    return "\n".join(rows)


def _review_help() -> str:
    return ("Correct it in plain words, e.g. 'rename parameter text to note', 'call it Save a note', 'remove step 3', "
            "'step 5 sends', 'make recipient fixed as Bob', 'add trigger \"save note {note}\"'. "
            "Then say 'approve the skill' to save it, or 'discard the draft'. You can also do this in Settings → Desktop Skills.")


def _short(text: str, limit: int = 300) -> str:
    first = (text or "").split("\n\n")
    head = first[0]
    if len(first) > 1 and first[1].startswith("Skill:"):
        head += " " + first[1].splitlines()[0]
    return head[:limit]


# Lines for the voice model only (never shown to the user: core/brain.clean_tool_text drops them).
TEACH_ON_NOTE = ("[TEACH_MODE] The user is about to demonstrate with their OWN hands. Say ONE short sentence: you are watching, "
                 "they should do the task now and say 'stop teach mode' when finished. Then stay quiet. Call NO tool while they "
                 "work: do not open apps, do not look at the screen, do not help. When they say they are done, finished, "
                 "that is it, or stop, call desktop_skill with action=teach_stop.")
TEACH_DONE_NOTE = ("[TEACH_MODE] Tell the user briefly: the skill's name, how many steps you noted and which values it needs. "
                   "Do not read every step aloud (the full list is on screen). Ask if it is right; if they say yes, save it, "
                   "approve or okay, call desktop_skill action=approve; if they correct something, action=correct with their words.")

_ENGINE: Optional[SkillEngine] = None
_engine_lock = threading.Lock()


def engine() -> SkillEngine:
    global _ENGINE
    with _engine_lock:
        if _ENGINE is None:
            _ENGINE = SkillEngine()
        return _ENGINE


def has_skills_or_draft() -> bool:
    """Cheap check for the command router."""
    e = _ENGINE
    if e is not None and (e.teaching or e._running):
        return True
    st = SkillStore() if e is None else e.store
    try:
        return st.skills_path.exists() or st.drafts_path.exists()
    except Exception:
        return False


def teach_gate(tool: str, args: Optional[dict] = None) -> Optional[str]:
    """While Teach Mode is recording, JARVIS must watch, not act. Returns what to tell the model instead of running `tool`,
    or None when the tool may run. Cheap: one attribute check when Teach Mode is off."""
    e = _ENGINE
    if e is None or not e.teaching:
        return None
    if tool in _TEACH_ALLOWED:
        return None
    action = str((args or {}).get("action") or "").lower().strip().replace(" ", "_")
    if tool == "computer_settings" and action in _TEACH_SETTINGS_OK:
        return None
    seen = e.recorder.event_count if e.recorder else 0
    if tool in _TEACH_SCREEN_LOOKS or (tool == "computer_control" and action in ("observe_screen", "screenshot", "")):
        return (f"Teach Mode is recording, so there is no need to look at the screen: the recorder is watching the user's own "
                f"clicks and keys ({seen} noted so far). Nothing is wrong.\n[TEACH_MODE] Do not call screen tools now. If the user "
                "asked whether you are watching, say yes in one short sentence. When they say they are done, call desktop_skill "
                "action=teach_stop.")
    return (f"Not run: Teach Mode is recording the user's own demonstration ({seen} actions noted so far), so I must not operate "
            f"the PC myself right now.\n[TEACH_MODE] Do not retry {tool}. If the user really wants you to do this instead of "
            "showing you, call desktop_skill action=teach_stop (or teach_cancel) first, then do it.")
