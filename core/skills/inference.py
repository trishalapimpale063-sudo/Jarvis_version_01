"""
core/skills/inference.py — turn one demonstration into a draft skill the user can review.

The draft is built by rules first, so it exists even with no AI model at all:
    * the app most of the work happened in becomes the skill's application, opened with the normal open_app tool;
    * every click becomes a step aimed at the control's UI Automation name / role / visible text; a position inside the
      window is kept only for a control that had no name and no text at all (and the review says so);
    * every piece of typed text becomes a PARAMETER named after the field it went into ("To" -> recipient, "Subject" ->
      subject, "Type a message" -> message ...), so the skill works for other values;
    * a later click on something that contains a typed value (a search result, a contact) is aimed at the parameter,
      not at the old value;
    * a click on CONTENT rather than on the app's furniture (a chat message, a list row, a file: anything right-clicked
      or double-clicked, any list item, any longer piece of text) becomes a parameter too, {item}, whose default is what
      was clicked in the lesson. "Delete this message" can then be run on another message by saying which;
    * Send / Delete / Submit / Pay buttons, Enter after a message and the Delete key are marked irreversible, and the
      skill then always asks before it runs;
    * a window that opened during the lesson (a Save dialog) becomes an expected intermediate state.

Then ONE optional model call names things better. The model sees a sanitised outline only: control roles and names with
every typed value replaced by its parameter name, numbers and e-mail addresses masked, no window titles, no screenshots.
It may rename parameters, describe steps and add risk marks; it can never add, remove or reorder steps.
"""
from __future__ import annotations

import json
import re
from typing import Callable, Optional

from core.permissions import CONSEQUENTIAL
from core.skills.schema import Parameter, Skill, Step, Target, _NAME_RE, placeholders, slug

SHELL_PROCESSES = {"startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe", "shellexperiencehost.exe",
                   "searchui.exe", "lockapp.exe"}
SHELL_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland"}
APP_LABELS = {"notepad": "Notepad", "chrome": "Chrome", "msedge": "Microsoft Edge", "firefox": "Firefox", "winword": "Word",
              "excel": "Excel", "powerpnt": "PowerPoint", "explorer": "File Explorer", "whatsapp": "WhatsApp", "whatsapp.root": "WhatsApp", "slack": "Slack",
              "outlook": "Outlook", "olk": "Outlook", "ms-teams": "Microsoft Teams", "teams": "Microsoft Teams", "code": "VS Code",
              "mspaint": "Paint", "calc": "Calculator", "calculatorapp": "Calculator", "spotify": "Spotify", "telegram": "Telegram",
              "discord": "Discord", "acrord32": "Adobe Acrobat", "acrobat": "Adobe Acrobat", "onenote": "OneNote", "zoom": "Zoom",
              "thunderbird": "Thunderbird", "wordpad": "WordPad", "windowsterminal": "Terminal", "cmd": "Command Prompt"}
_PARAM_RULES = [
    (re.compile(r"\b(?:to|recipients?|contacts?|send\s+to)\b", re.I), "recipient"),
    (re.compile(r"\bsubject\b", re.I), "subject"),
    (re.compile(r"\b(?:type\s+a\s+message|message|compose|reply|chat\s*input|body|write\s+a)\b", re.I), "message"),
    (re.compile(r"\b(?:file\s*name|save\s+as|filename)\b", re.I), "file_name"),
    (re.compile(r"\b(?:search|find|look\s*up|filter)\b", re.I), "search_query"),
    (re.compile(r"\b(?:address\s+and\s+search\s+bar|address\s+bar|url|web\s+address)\b", re.I), "url"),
    (re.compile(r"\be-?mail\b", re.I), "email"),
    (re.compile(r"\bdate\b", re.I), "date"),
    (re.compile(r"\btime\b", re.I), "time"),
    (re.compile(r"\b(?:amount|quantity|qty|price)\b", re.I), "amount"),
    (re.compile(r"\bname\b", re.I), "name"),
    (re.compile(r"\b(?:text\s+editor|document|editor|text\s+area|rich\s*edit)\b", re.I), "text"),
]
_MESSAGE_PARAMS = {"message", "text", "body", "reply"}
_LIST_ROLES = {"ListItem", "DataItem", "TreeItem"}
_FURNITURE_ROLES = {"Button", "MenuItem", "TabItem", "Edit", "ComboBox", "CheckBox", "RadioButton", "SplitButton", "MenuBar",
                    "ToolBar", "Menu", "TitleBar", "ScrollBar", "Slider", "Window"}


def _is_content_click(role: str, label: str, button: str, double: bool) -> bool:
    """True when the click picked out a piece of the user's content, not a control of the app."""
    if not label or role in _FURNITURE_ROLES or CONSEQUENTIAL.search(label):
        return False
    if role in _LIST_ROLES:
        return True
    if button == "right" or double:
        return True
    return len(label.split()) >= 3
_DIALOG_CLASSES = {"#32770"}


def app_label(process: str, title: str = "") -> str:
    stem = re.sub(r"\.exe$", "", (process or "").lower())
    if stem == "applicationframehost" and title:
        return title.split(" - ")[-1].strip()[:40] or "the app"
    return APP_LABELS.get(stem, stem.replace("_", " ").title() if stem else "the app")


def _is_shell(win: dict) -> bool:
    return (win.get("process") or "").lower() in SHELL_PROCESSES or win.get("class") in SHELL_CLASSES


def _param_name(element: dict, used: set[str]) -> str:
    label = " ".join(str(element.get(k) or "") for k in ("name", "automation_id"))
    base = ""
    for rx, nm in _PARAM_RULES:
        if rx.search(label):
            base = nm
            break
    if not base:
        role = (element.get("role") or "").lower()
        base = "text" if role in ("document", "edit", "") else slug(role)
    name, n = base, 2
    while name in used:
        name, n = f"{base}_{n}", n + 1
    used.add(name)
    return name


def _risk(label: str) -> str:
    m = CONSEQUENTIAL.search(label or "")
    return f"'{m.group(0).lower()}' cannot be undone" if m else ""


def _contains_ci(hay: str, needle: str) -> bool:
    return bool(needle) and len(needle) >= 2 and needle.lower() in (hay or "").lower()


# ═════════════════════════════════════════════════════════════════════════════
#  Rules
# ═════════════════════════════════════════════════════════════════════════════
def infer(demo, *, task: str = "", use_llm: bool = True, llm_call: Optional[Callable[[str, str], str]] = None) -> Skill:
    d = demo.to_dict() if hasattr(demo, "to_dict") else dict(demo or {})
    events = [e for e in d.get("events") or [] if isinstance(e, dict)]
    task = (task or d.get("task") or "").strip()
    notes: list[str] = []

    skipped_shell = 0
    useful = []
    for e in events:
        win = e.get("window") or {}
        if _is_shell(win) and e.get("kind") != "focus":
            skipped_shell += 1
            continue
        if e.get("kind") == "focus" and _is_shell(win):
            continue
        useful.append(e)
    if skipped_shell:
        notes.append(f"I left out {skipped_shell} clicks or keys on the taskbar or Start menu; apps are opened with the normal open_app tool instead.")
    acts = [e for e in useful if e.get("kind") in ("click", "type", "key", "scroll", "drag")]
    if not acts:
        raise ValueError("I did not see any clicks or typing outside JARVIS during Teach Mode, so there is nothing to learn yet.")

    counts: dict[str, int] = {}
    titles: dict[str, str] = {}
    for e in acts:
        p = ((e.get("window") or {}).get("process") or "").lower()
        if p:
            counts[p] = counts.get(p, 0) + 1
            titles.setdefault(p, (e.get("window") or {}).get("title", ""))
    main_proc = max(counts, key=counts.get) if counts else ""
    labels = {p: app_label(p, titles.get(p, "")) for p in counts}
    main_label = labels.get(main_proc, "the app")

    steps: list[Step] = []
    params: list[Parameter] = []
    used: set[str] = set()
    examples: dict[str, str] = {}                      # param -> value seen in the lesson (never sent to a model)

    def add(step: Step) -> Step:
        step.id = len(steps) + 1
        steps.append(step)
        return step

    first_proc = ((acts[0].get("window") or {}).get("process") or main_proc).lower()
    add(Step(0, "launch", f"Open or switch to {labels.get(first_proc, main_label)}", app=labels.get(first_proc, main_label),
             target=Target(window_process=first_proc), expect={"window_process": first_proc, "timeout": 15}, wait_after=0.8))
    cur_proc = first_proc
    drags = coord_only = 0
    last_type: Optional[Step] = None

    for i, e in enumerate(useful):
        kind = e.get("kind")
        win = e.get("window") or {}
        proc = (win.get("process") or "").lower()
        if kind == "focus":
            if proc and proc != cur_proc and proc in counts:
                # another app the lesson worked in: switch to it the same way the lesson did
                add(Step(0, "focus", f"Switch to {labels[proc]}", app=labels[proc], target=Target(window_process=proc),
                         expect={"window_process": proc, "timeout": 10}))
                cur_proc = proc
            elif proc == cur_proc and win.get("class") in _DIALOG_CLASSES and steps:
                title = (win.get("title") or "").strip()
                if title and not any(_contains_ci(title, v) for v in examples.values()):
                    steps[-1].expect = {"window_process": proc, "window_title_contains": title[:40], "timeout": 8}
            continue
        if proc and proc != cur_proc:
            add(Step(0, "focus", f"Switch to {labels.get(proc, app_label(proc))}", app=labels.get(proc, app_label(proc)),
                     target=Target(window_process=proc), expect={"window_process": proc, "timeout": 10}))
            cur_proc = proc
        el = e.get("element") or {}
        if kind == "click":
            name = (el.get("name") or "").strip()
            near = (e.get("near_text") or "").strip()
            t = Target(name=name, role=el.get("role", ""), automation_id=el.get("automation_id", ""), class_name=el.get("class_name", ""),
                       text="" if name else near, window_process=proc, rel_x=float((e.get("rel") or [-1, -1])[0]),
                       rel_y=float((e.get("rel") or [-1, -1])[1]))
            if not t.semantic:
                t.allow_coordinates = True
                coord_only += 1
            verb = {"right": "Right-click", "middle": "Middle-click"}.get(e.get("button"), "Double-click" if e.get("double") else "Click")
            label = name or near
            what = t.describe()
            if (_is_content_click(t.role, label, e.get("button") or "left", bool(e.get("double")))
                    and not any(_contains_ci(label, v) for v in examples.values())):
                base, n = "item", 2
                pname = base
                while pname in used:
                    pname, n = f"{base}_{n}", n + 1
                used.add(pname)
                params.append(Parameter(pname, description="which one to act on: its text as it appears on screen",
                                        example=label[:200], default=label[:200], required=False))
                examples[pname] = label
                if name:
                    t.name = "{" + pname + "}"
                else:
                    t.text = "{" + pname + "}"
                what = f"the item matching {{{pname}}}"
            st = add(Step(0, "click", f"{verb} {what}", target=t, double=bool(e.get("double")), button=e.get("button") or "left",
                          expect={"window_process": proc}))
            why = _risk(f"{name} {near}")
            if why:
                st.irreversible, st.risk_reason = True, why
            last_type = None
        elif kind == "type":
            pname = _param_name(el, used)
            sensitive = bool(e.get("sensitive"))
            params.append(Parameter(pname, description=f"what to type into {('the ' + repr(el.get('name'))) if el.get('name') else 'the field'}",
                                    example="" if sensitive else str(e.get("text") or "")[:200], sensitive=sensitive))
            if not sensitive:
                examples[pname] = str(e.get("text") or "")
            else:
                notes.append(f"Step {len(steps) + 1} typed into a password field. I did not record what was typed; you will be asked for {{{pname}}} each time.")
            t = Target(name=(el.get("name") or "").strip(), role=el.get("role", ""), automation_id=el.get("automation_id", ""),
                       class_name=el.get("class_name", ""), window_process=proc)
            last_type = add(Step(0, "type", f"Type {{{pname}}}" + (f" into {t.describe()}" if t.semantic else ""), text="{" + pname + "}",
                                 target=t if t.semantic else None, expect={"window_process": proc}))
        elif kind == "key":
            keys = str(e.get("keys") or "")
            st = add(Step(0, "key", f"Press {keys.title()}", keys=keys, expect={"window_process": proc}))
            pname = next(iter(placeholders(last_type.text)), "") if last_type else ""
            if keys in ("enter", "ctrl+enter") and last_type and (pname in _MESSAGE_PARAMS or pname.startswith("message")):
                st.irreversible, st.risk_reason = True, "Enter after the message probably sends it"
            elif keys in ("delete", "shift+delete"):
                st.irreversible, st.risk_reason = True, "the Delete key removes the selection"
            last_type = None
        elif kind == "scroll":
            rel = e.get("rel") or [-1, -1]
            add(Step(0, "scroll", f"Scroll {'down' if int(e.get('amount', 0)) < 0 else 'up'} {abs(int(e.get('amount', 0)))} notches",
                     amount=int(e.get("amount", 0)), target=Target(window_process=proc, rel_x=float(rel[0]), rel_y=float(rel[1]), allow_coordinates=True),
                     expect={"window_process": proc}))
        elif kind == "drag":
            drags += 1

    # a later click on something holding a typed value is aimed at the parameter, not the old value
    for s in steps:
        if s.kind != "click" or not s.target:
            continue
        for pname, val in examples.items():
            if _contains_ci(s.target.name, val):
                s.target.name = "{" + pname + "}"
                s.description = f"Click the item matching {{{pname}}}" + (f" ({s.target.role.lower()})" if s.target.role else "")
                break
            if _contains_ci(s.target.text, val):
                s.target.text = "{" + pname + "}"
                s.description = f"Click the text matching {{{pname}}}"
                break
    if drags:
        notes.append(f"I saw {drags} drag(s) but do not replay drags; if one mattered, please do that part with a click instead.")
    if coord_only:
        notes.append(f"{coord_only} click(s) hit something with no name or text. Those are kept as a position in the window and are the most likely to break if the app changes.")

    name = _name_from_task(task) or f"{_first_verb(steps)} in {main_label}"
    sk = Skill(id=Skill.new_id(name), name=name, application=main_proc, app_label=main_label,
               purpose=(task[:1].upper() + task[1:]) if task else f"Repeat what was demonstrated in {main_label}.",
               parameters=params, steps=steps, notes=notes)
    sk.preconditions = [{"type": "screen_unlocked"}] + [{"type": "app_available", "app": labels[p], "process": p} for p in counts]
    sk.verification = [{"type": "window_process", "value": cur_proc}]
    if any(s.irreversible for s in steps):
        for p in params:
            if p.name in _MESSAGE_PARAMS or p.name.startswith("message"):
                sk.verification.append({"type": "text_visible", "value": "{" + p.name + "}", "optional": True})
                break
    if any(s.kind == "key" and s.keys == "ctrl+s" for s in steps) and any(p.name == "file_name" for p in params):
        sk.verification.append({"type": "window_title_contains", "value": "{file_name}", "optional": True})
    sk.expected_result = f"{main_label} is in front and the steps above have been carried out."
    sk.triggers = _triggers(task, examples, name)
    sk.confidence = _confidence(steps, coord_only, drags, any(p.sensitive for p in params))
    sk.ui_signature = ui_signature(d.get("states") or [], main_proc, examples)
    sk.sync_confirmation()
    if use_llm:
        _refine(sk, examples, llm_call, notes)
    sk.notes = notes
    sk.sync_confirmation()
    return sk


_STABLE_ROLES = {"Button", "MenuItem", "TabItem", "Edit", "ComboBox", "CheckBox", "RadioButton", "SplitButton", "MenuBar", "ToolBar"}


def ui_signature(states: list, process: str, examples: dict[str, str]) -> list:
    """Control names that should still be there next time (buttons, menus, fields; not list rows, which change)."""
    seen, out = set(), []
    for st in states:
        if (st.get("process") or "").lower() != (process or "").lower():
            continue
        for role, name in st.get("controls") or []:
            if role not in _STABLE_ROLES or not name or any(_contains_ci(name, v) for v in examples.values()):
                continue
            if (role, name) not in seen:
                seen.add((role, name))
                out.append([role, name])
    return out[:60]


def _first_verb(steps: list[Step]) -> str:
    for s in steps:
        if s.kind == "type":
            return "Type and submit"
    return "Repeat the clicks"


def _name_from_task(task: str) -> str:
    t = re.sub(r"^(?:how\s+to\s+|to\s+)", "", (task or "").strip(), flags=re.I).strip(" .!?")
    return (t[:1].upper() + t[1:])[:60] if t else ""


def _triggers(task: str, examples: dict[str, str], name: str) -> list[str]:
    out = []
    t = re.sub(r"^(?:how\s+to\s+|to\s+)", "", (task or "").strip(), flags=re.I).strip(" .!?").lower()
    if t:
        for pname, val in sorted(examples.items(), key=lambda kv: -len(kv[1])):
            if _contains_ci(t, val):
                t = re.sub(re.escape(val.lower()), "{" + pname + "}", t, count=1)
        out.append(t)
    n = name.lower().strip()
    if n and n not in out:
        out.append(n)
    return out[:6]


def _confidence(steps: list[Step], coord_only: int, drags: int, sensitive: bool) -> float:
    c = 0.9 - 0.15 * coord_only - 0.1 * drags - (0.05 if sensitive else 0.0)
    clicks = [s for s in steps if s.kind == "click"]
    if clicks and all(not s.target.semantic for s in clicks):
        c = min(c, 0.3)
    return round(max(0.1, min(0.95, c)), 2)


# ═════════════════════════════════════════════════════════════════════════════
#  One model call: better names, never new steps
# ═════════════════════════════════════════════════════════════════════════════
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_DIGITS = re.compile(r"\d{3,}")
_SYSTEM = """You name and describe a desktop skill that a user taught by demonstration. Reply with ONE JSON object only:
{"name": "<short imperative name, max 6 words>", "purpose": "<one sentence>",
 "triggers": ["<how the user would ask for it, with {parameter} slots>", ...],
 "parameters": {"<current name>": {"name": "<better snake_case name>", "description": "<what the value is>"}},
 "steps": {"<step number>": "<one short description>"},
 "expected_result": "<what is true when it worked>", "risky_steps": [<numbers of steps that send, delete, pay, submit or publish>]}
Rules: keep every step; you cannot add, remove or reorder steps. Parameter names: lower-case letters, digits and _.
Use only {parameter} names from your parameters map in triggers. Values in the outline are placeholders, never real data."""


def sanitize(text: str, examples: dict[str, str], limit: int = 50) -> str:
    s = str(text or "")
    for pname, val in sorted(examples.items(), key=lambda kv: -len(kv[1] or "")):
        if val and len(val) >= 2:
            s = re.sub(re.escape(val), "{" + pname + "}", s, flags=re.I)
    s = _EMAIL.sub("<email>", s)
    s = _DIGITS.sub("<number>", s)
    return s[:limit]


def outline(sk: Skill, examples: dict[str, str]) -> dict:
    """What a model may see: structure only."""
    steps = []
    for s in sk.steps:
        row: dict = {"n": s.id, "kind": s.kind}
        if s.kind in ("launch", "focus"):
            row["app"] = sanitize(s.app, examples)
        if s.target and s.kind in ("click", "type"):
            label = s.target.name or s.target.text
            # Only the app's own furniture (buttons, menus, field labels) is named; list rows, documents and free text
            # can hold people's names or message content, so the model sees their role only.
            if not (s.target.role in _STABLE_ROLES or placeholders(label) and sanitize(label, examples) == label):
                label = "<item>" if label else ""
            row["target"] = {"role": s.target.role, "name": sanitize(label, examples)}
        if s.kind == "type":
            row["types"] = sorted(placeholders(s.text))
        if s.kind == "key":
            row["keys"] = s.keys
        if s.kind == "scroll":
            row["amount"] = s.amount
        steps.append(row)
    return {"application": sk.application, "app": sk.app_label,
            "parameters": [{"name": p.name, "chars": len(p.example or ""), "sensitive": p.sensitive} for p in sk.parameters],
            "steps": steps}


def _default_llm(system: str, prompt: str) -> str:
    from core import llm_router as router
    res = router.chat([{"role": "system", "content": system}, {"role": "user", "content": prompt}], task="extract")
    return res.text


def _refine(sk: Skill, examples: dict[str, str], llm_call, notes: list[str]) -> None:
    from core.orchestrator import parse_plan
    payload = outline(sk, examples)
    prompt = "SKILL OUTLINE\n" + json.dumps(payload, ensure_ascii=False) + "\n\nJSON:"
    try:
        raw = (llm_call or _default_llm)(_SYSTEM, prompt)
    except Exception as e:
        notes.append(f"No AI model answered ({type(e).__name__}), so the names and descriptions are my own guesses.")
        return
    obj = parse_plan(raw) or {}
    if not obj:
        notes.append("The AI model's answer could not be read, so the names and descriptions are my own guesses.")
        return
    # parameters first: renames must stay valid and unique
    renames: dict[str, str] = {}
    pmap = obj.get("parameters") if isinstance(obj.get("parameters"), dict) else {}
    taken = {p.name for p in sk.parameters}
    for p in sk.parameters:
        spec = pmap.get(p.name) if isinstance(pmap.get(p.name), dict) else {}
        new = str(spec.get("name") or "").strip()
        if new and new != p.name and _NAME_RE.match(new) and new not in taken:
            taken.discard(p.name)
            taken.add(new)
            renames[p.name] = new
        desc = str(spec.get("description") or "").strip()
        if desc:
            p.description = desc[:160]
    if renames:
        rename_parameters(sk, renames)
        for old, new in renames.items():
            if old in examples:
                examples[new] = examples.pop(old)
    if isinstance(obj.get("name"), str) and obj["name"].strip():
        sk.name = obj["name"].strip()[:60]
    if isinstance(obj.get("purpose"), str) and obj["purpose"].strip():
        sk.purpose = obj["purpose"].strip()[:240]
    if isinstance(obj.get("expected_result"), str) and obj["expected_result"].strip():
        sk.expected_result = obj["expected_result"].strip()[:240]
    descs = obj.get("steps") if isinstance(obj.get("steps"), dict) else {}
    for s in sk.steps:
        dsc = descs.get(str(s.id))
        if isinstance(dsc, str) and dsc.strip():
            s.description = dsc.strip()[:140]
    names = {p.name for p in sk.parameters}
    trig = [str(t).strip().lower()[:120] for t in obj.get("triggers") or [] if isinstance(t, str)]
    good = [t for t in trig if t and placeholders(t) <= names]
    if good:
        sk.triggers = list(dict.fromkeys(good + sk.triggers))[:6]
    for n in obj.get("risky_steps") or []:
        try:
            st = sk.step(int(n))
        except (TypeError, ValueError):
            continue
        if st and not st.irreversible and st.kind in ("click", "key"):
            st.irreversible, st.risk_reason = True, "the AI review says this step sends or changes something for good"
    sk.confidence = round(min(0.95, sk.confidence + 0.03), 2)


def rename_parameters(sk: Skill, renames: dict[str, str]) -> None:
    """Rename parameters everywhere they are used (steps, targets, triggers, verification)."""
    if not renames:
        return
    rx = re.compile(r"\{(" + "|".join(re.escape(k) for k in renames) + r")\}")
    sub = lambda s: rx.sub(lambda m: "{" + renames[m.group(1)] + "}", s) if isinstance(s, str) else s

    def deep(v):
        if isinstance(v, str):
            return sub(v)
        if isinstance(v, dict):
            return {k: deep(x) for k, x in v.items()}
        if isinstance(v, list):
            return [deep(x) for x in v]
        return v
    for p in sk.parameters:
        if p.name in renames:
            p.name = renames[p.name]
    for s in sk.steps:
        s.text, s.keys, s.description = sub(s.text), sub(s.keys), sub(s.description)
        s.args = deep(s.args)
        if s.target:
            s.target.name, s.target.text = sub(s.target.name), sub(s.target.text)
    sk.triggers = [sub(t) for t in sk.triggers]
    sk.verification = deep(sk.verification)


# ═════════════════════════════════════════════════════════════════════════════
#  What the user is shown
# ═════════════════════════════════════════════════════════════════════════════
def describe(sk: Skill, show_examples: bool = True) -> str:
    head = f"Skill: {sk.name}  ({sk.status}, version {sk.version}, confidence {round(sk.confidence * 100)}%)"
    lines = [head, f"App: {sk.app_label} ({sk.application})" if sk.application else f"App: {sk.app_label}"]
    if sk.purpose:
        lines.append(f"Purpose: {sk.purpose}")
    if sk.parameters:
        lines.append("Values it needs:")
        for p in sk.parameters:
            ex = "" if (p.sensitive or not show_examples or not p.example or p.default == p.example) else f" (in the lesson: \"{p.example[:40]}\")"
            fixed = f" [used unless you name another: \"{p.default[:40]}\"]" if p.default else ""
            lines.append(f"  • {{{p.name}}} — {p.description or 'a value'}{ex}{fixed}{' [secret, asked each time]' if p.sensitive else ''}")
    lines.append("Steps:")
    for s in sk.steps:
        warn = f"   ⚠ {s.risk_reason or 'cannot be undone'} — I will ask before running this skill" if s.irreversible else ""
        pos = "   (position only)" if s.target and s.target.allow_coordinates and s.kind == "click" else ""
        lines.append(f"  {s.id}. {s.description}{pos}{warn}")
    if sk.verification:
        checks = [f"{v.get('type', '').replace('_', ' ')} {v.get('value', '')}".strip() for v in sk.verification]
        lines.append("Checks at the end: " + "; ".join(checks))
    if sk.triggers:
        lines.append("Ask for it like: " + " | ".join(f"\"{t}\"" for t in sk.triggers[:3]))
    for n in sk.notes:
        lines.append(f"Note: {n}")
    return "\n".join(lines)
