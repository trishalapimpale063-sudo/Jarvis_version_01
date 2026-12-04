"""Verify and store local project deliverables under a single host-owned directory."""

import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import tempfile
import time

from core.diag_log import redact


def safe_text(text):
    return redact(text)


class PreviewCheck(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = set()
        self.ids = set()
        self.links = []
        self.restricted = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {
            "script",
            "iframe",
            "object",
            "embed",
            "base",
            "form",
            "link",
            "svg",
            "img",
        }:
            raise ValueError("Active or external preview element")
        if any(k.startswith("on") or k in {"src", "srcdoc", "action"} for k in attrs):
            raise ValueError("Active preview attribute")
        if "href" in attrs:
            href = attrs["href"] or ""
            if not href.startswith("#"):
                raise ValueError("Only in-document navigation is allowed")
            self.links.append(href[1:])
        if tag == "meta":
            equiv = (attrs.get("http-equiv") or "").lower()
            if equiv and equiv != "content-security-policy":
                raise ValueError("Unexpected page directive")
            if equiv:
                rules = {
                    tuple(piece.strip().split())
                    for piece in attrs.get("content", "").split(";")
                }
                self.restricted = rules == {
                    ("default-src", "'none'"),
                    ("style-src", "'unsafe-inline'"),
                    ("base-uri", "'none'"),
                    ("form-action", "'none'"),
                }
        self.tags.add(tag)
        if "id" in attrs:
            self.ids.add(attrs["id"])

    def verify(self, raw):
        self.feed(raw)
        self.close()
        if (
            not self.restricted
            or not {"html", "main", "h1", "style", "details", "nav"} <= self.tags
            or not self.links
            or set(self.links) - self.ids
        ):
            raise ValueError("Preview failed document or navigation checks")


def atomic(path, data):
    if path.parent.resolve() != path.parent or path.resolve() != path:
        raise ValueError("Redirected output path")
    stage = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            stage = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(stage, path)
    finally:
        if stage:
            stage.unlink(missing_ok=True)


def publish(folder, name, text, producer):
    if not re.fullmatch(r"(?:interface\.html|report\.md|[a-z]+\.json)", name):
        raise ValueError("Unsupported project output")
    raw = safe_text(text).encode("utf-8")
    if not 0 < len(raw) <= 2_000_000:
        raise ValueError("Output exceeds the project file budget")
    path = folder / name
    if path.exists() and path.read_bytes() != raw:
        raise ValueError(
            "An existing deliverable differs. Start a new task for a new version."
        )
    ext = path.suffix[1:]
    if ext == "html":
        PreviewCheck().verify(raw.decode())
    elif ext == "json":
        json.loads(raw)
    elif not raw.startswith(b"# "):
        raise ValueError("Missing report heading")
    atomic(path, raw)
    check = path.read_bytes()
    if check != raw:
        raise ValueError("File readback failed")
    return {
        "id": folder.name + "/" + name,
        "task": folder.name,
        "producer": producer,
        "ref": name,
        "format": ext,
        "sha256": hashlib.sha256(check).hexdigest(),
        "bytes": len(check),
        "created": time.time(),
        "version": 1,
        "verified": True,
    }


def checked(folder, row):
    path = folder / row["ref"]
    return (
        path.parent == folder
        and path.resolve() == path
        and path.is_file()
        and path.stat().st_size == row["bytes"]
        and hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
    )
