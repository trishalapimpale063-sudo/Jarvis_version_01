"""Validated structured visual documents and local task data."""
from dataclasses import dataclass
import json
from math import isfinite
import re


@dataclass(frozen=True, slots=True)
class Visual:
    kind: str
    title: str
    labels: tuple[str, ...]
    links: tuple[tuple[int, int], ...] = ()
    values: tuple[float, ...] = ()
    explanation: str = ""

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, str) or len(raw) > 32_000:
            raise ValueError("Use a JSON document no larger than 32,000 characters.")
        raw = re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", raw.strip(), flags=re.I)
        try:
            doc = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ValueError("The visual needs valid JSON.") from exc
        if not isinstance(doc, dict):
            raise ValueError("Use a JSON object.")
        keys = {"kind", "title", "labels", "links", "values", "explanation"}
        if set(doc) - keys:
            raise ValueError("Unsupported field in visual document.")
        kind, title, labels = doc.get("kind"), doc.get("title"), doc.get("labels")
        if kind not in ("flowchart", "map", "chart"):
            raise ValueError("Kind must be flowchart, map, or chart.")
        if not isinstance(title, str) or not title.strip() or len(title) > 100:
            raise ValueError("Give the visual a title of 1–100 characters.")
        limit = 16 if kind == "chart" else 24
        if (not isinstance(labels, list) or not 1 <= len(labels) <= limit or
                any(not isinstance(x, str) or not x.strip() or len(x) > 52 for x in labels)):
            raise ValueError(f"Use 1–{limit} labels, each at most 52 characters.")
        explanation = doc.get("explanation", "")
        if not isinstance(explanation, str) or len(explanation) > 1800:
            raise ValueError("Explanation must be text of at most 1,800 characters.")
        values, links = doc.get("values", []), doc.get("links", [])
        if kind == "chart":
            if (not isinstance(values, list) or len(values) != len(labels) or links or
                    any(type(x) not in (int, float) or not -1e12 <= x <= 1e12 or not isfinite(x) for x in values)):
                raise ValueError("Each label needs one finite number within ±1 trillion. Charts do not use links.")
        else:
            if values or not isinstance(links, list) or len(links) > 48:
                raise ValueError("Diagrams can have up to 48 links and no values.")
            for link in links:
                if (not isinstance(link, list) or len(link) != 2 or
                        any(type(i) is not int or not 0 <= i < len(labels) for i in link) or link[0] == link[1]):
                    raise ValueError("A link needs two different, valid zero-based label indices.")
            if len({tuple(pair) for pair in links}) != len(links):
                raise ValueError("Remove duplicate links.")
        return cls(kind, title.strip(), tuple(labels), tuple(map(tuple, links)), tuple(values), explanation)


EXAMPLE = {'kind': 'flowchart', 'title': 'From request to result',
           'labels': ['Request', 'Plan and permissions', 'Execute and verify', 'Result'],
           'links': [[0, 1], [1, 2], [2, 3]],
           'explanation': 'Jarvis checks permissions before a planned action reaches the tool runtime.'}
