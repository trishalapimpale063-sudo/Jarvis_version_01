"""Render specialist evidence as text or validated Visual Hub data. No action interpreter."""
import json
import math
import re
from urllib.parse import urlsplit


def words(value, limit=650):
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("<", "‹").replace(">", "›").split())[:limit]


def visual_spec(result):
    from ultimate.visual_spec import Visual
    for calc in result.get("calculations", []):
        data = calc.get("inputs", {})
        if not isinstance(data, dict):
            continue
        plan = data.get("host_plan", {})
        steps = plan.get("steps", []) if isinstance(plan, dict) else []
        if steps and len(steps) <= 24:
            positions = {row["step_id"]: i for i, row in enumerate(steps)}
            doc = {"kind": "flowchart", "title": "Proposed workflow",
                   "labels": [words(s["description"], 52) for s in steps],
                   "links": [[positions[p], i] for i, s in enumerate(steps) for p in s["depends_on"] if p in positions],
                   "explanation": "CHRONOS proposed these dependencies. Execution requires a separate authorized task."}
        elif data.get("spec_version") == "quantum-viz-1" and data.get("chart_type") in {"bar", "histogram"}:
            points = data.get("data", [])
            if not 1 <= len(points) <= 16:
                continue
            labels = [(str(p.get("category", "")) if "category" in p else
                       f"{p.get('bin_start')} – {p.get('bin_end')}")[:52] for p in points]
            doc = {"kind": "chart", "title": words(data.get("title"), 100), "labels": labels,
                   "values": [p.get("count") for p in points],
                   "explanation": words(data.get("data_kind", "") + " · " + data.get("provenance", ""))}
        elif calc.get("name") == "design_package" and isinstance(data.get("layout"), list):
            labels = [words(row.get("name") or row.get("title"), 52) for row in data["layout"] if isinstance(row, dict)]
            if not any(labels):
                continue
            doc = {"kind": "map", "title": "Proposed layout", "labels": [x for x in labels if x][:24]}
        else:
            doc = data.get("visual_hub") or data.get("hub") or data.get("visual_spec")
        if isinstance(doc, dict):
            try:
                Visual.parse(json.dumps(doc))
                return doc
            except (ValueError, TypeError):
                pass
    values, labels = [], []
    for calc in result.get("calculations", []):
        try:
            v = float(calc.get("value"))
            if not math.isfinite(v) or abs(v) > 1e12:
                continue
        except (ValueError, TypeError):
            continue
        labels.append(words(calc.get("name", "") + " " + str(calc.get("unit", "")), 52))
        values.append(v)
    if 1 <= len(values) <= 16 and len({c.get("unit") for c in result.get("calculations", [])}) == 1:
        doc = {"kind": "chart", "title": result["agent_id"].upper() + " calculation", "labels": labels,
               "values": values, "explanation": "Values returned for this task. Check the assumptions in the answer."}
        Visual.parse(json.dumps(doc))
        return doc


def answer(task, *, brief=False):
    findings, evidence, qualifications = [], [], []
    seen = set()
    measurements = {}
    def add(lines, text):
        text = words(text, 800)
        key = text.casefold().strip(". ")
        if key and key not in seen:
            lines.append(text)
            seen.add(key)

    for result in task["results"]:
        name = result["agent_id"].upper()
        add(findings, result["summary"])
        for row in result["findings"][:(2 if brief else 4)]:
            if isinstance(row, dict):
                msg = row.get("text", "")
                refs = row.get("source_ids", [])
                if msg and msg != result["summary"] and refs and not brief:
                    msg = msg + " [" + ", ".join(name + "/" + ref for ref in refs[:2]) + "]"
                add(findings, msg)
        for calc in result.get("calculations", []):
            value = calc.get("value")
            try:
                numeric = float(value)
            except (ValueError, TypeError):
                continue
            # Compare only identical units, assumptions and inputs.
            key = (calc.get("name"), calc.get("unit"), json.dumps(calc.get("inputs"), sort_keys=True))
            prior = measurements.get(key)
            if prior and prior[0] != name and not math.isclose(prior[1], numeric):
                add(qualifications, f"Unresolved disagreement on {key[0]}: {prior[0]} reported {prior[1]:g} and {name} reported {numeric:g} {key[1] or ''}.")
            measurements[key] = (name, numeric)
        if result["requires_confirmation"]:
            add(qualifications, name + " requests confirmation before further action.")
        if result["status"] != "completed":
            add(qualifications, name + " returned " + result["status"].replace("_", " ") + ".")
            for err in result.get("errors", [])[:3]:
                if isinstance(err, dict) and err.get("message"):
                    add(qualifications, name + " · " + str(err.get("code", "error")) + ": " + str(err["message"]))
        for text in result["limitations"][:2] + result["assumptions"][:2]:
            add(qualifications, text)
        for step in result["suggested_next_steps"][:3]:
            if isinstance(step, dict) and step.get("type") == "clarification_question":
                add(qualifications, step.get("objective", ""))
        for source in result["sources"]:
            if not isinstance(source, dict):
                continue
            url = source.get("url")
            try:
                link = url if isinstance(url, str) and urlsplit(url).scheme in {"http", "https"} and urlsplit(url).hostname else ""
            except ValueError:
                link = ""
            if source.get("kind") in {"task_input", "user_input"}:
                continue
            label = source.get("name") or source.get("title") or source.get("id")
            if label:
                add(evidence, name + "/" + str(source.get("id", "")) + " · " + str(label) + (" · " + link if link else ""))
    for error in task["errors"]:
        add(qualifications, error["message"])
    parts = []
    if task["status"] != "completed":
        parts.append("Task " + task["status"].replace("_", " ") + ".")
    if findings:
        parts.append("\n\n".join(findings))
    if qualifications:
        parts.append("\n".join(qualifications))
    if evidence and not brief:
        parts.append("Sources\n" + "\n".join(evidence[:10]))
    return "\n\n".join(parts)
