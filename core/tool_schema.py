"""Validate the JSON schema vocabulary used in desktop declarations before dispatch."""
import math
import re


def validate(value, spec, path="arguments", depth=0, allow_refs=False):
    if "const" in spec and (type(value) is not type(spec["const"]) or value != spec["const"]):
        return f"{path} must match its declared constant."
    if depth > 32:
        return f"{path} is nested too deeply."
    if allow_refs and isinstance(value, str) and re.fullmatch(r"\{step_\d+\}", value):
        return None
    kind = str(spec.get("type", "")).lower()
    types = {"string": str, "integer": int, "number": (float, int), "boolean": bool, "array": list, "object": dict}
    if kind in types and (not isinstance(value, types[kind]) or (kind in ("number", "integer") and isinstance(value, bool))):
        return f"{path} must be {kind}."
    if "enum" in spec and not any(type(value) is type(candidate) and value == candidate for candidate in spec["enum"]):
        return f"{path} has an unsupported value."
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return f"{path} must be finite."
        if value < spec.get("minimum", -math.inf) or value > spec.get("maximum", math.inf):
            return f"{path} is outside the allowed range."
    if isinstance(value, str):
        if not spec.get("minLength", 0) <= len(value) <= spec.get("maxLength", math.inf):
            return f"{path} has an invalid length."
        if "pattern" in spec and not re.search(spec["pattern"], value):
            return f"{path} does not match the required format."
    if isinstance(value, list):
        if not spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", math.inf):
            return f"{path} has an invalid item count."
        for i, item in enumerate(value):
            error = validate(item, spec.get("items", {}), f"{path}[{i}]", depth+1, allow_refs)
            if error:
                return error
    if isinstance(value, dict):
        props = spec.get("properties", {})
        for key in spec.get("required", ()):
            if key not in value:
                return f"{path} needs {key}."
        for key, required in spec.get("dependentRequired", {}).items():
            if key in value and not all(other in value for other in required):
                return f"{path}.{key} needs {', '.join(required)}."
        for key, item in value.items():
            if not isinstance(key, str):
                return f"{path} has a non-string key."
            extra = spec.get("additionalProperties", not props)
            if key not in props and extra is False:
                return f"{path}.{key} is unexpected."
            error = validate(item, props.get(key, extra if isinstance(extra, dict) else {}), f"{path}.{key}", depth+1, allow_refs)
            if error:
                return error
    return None
