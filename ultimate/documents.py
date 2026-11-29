"""Bounded local excerpts of files explicitly selected by the user."""
from pathlib import Path
from zipfile import ZipFile

SUPPORTED_TEXT = {".txt", ".md", ".py", ".json", ".csv", ".tsv", ".log"}


def excerpt(path, limit=5200):
    path = Path(path)
    suffix = path.suffix.casefold()
    if not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError("Choose a local file smaller than 8 MB.")
    if suffix in SUPPORTED_TEXT:
        with path.open("r", encoding="utf-8-sig", errors="replace") as f:
            return f.read(limit)
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ValueError("PDF preview requires the optional pypdf package.") from None
        with path.open("rb") as f:
            reader = PdfReader(f)
            if reader.is_encrypted:
                raise ValueError("Password protected PDFs are not previewed.")
            out = ""
            for i, page in enumerate(reader.pages):
                if i >= 10 or len(out) >= limit:
                    break
                out += (page.extract_text() or "")[:limit] + "\n"
        return out[:limit].strip()
    if suffix == ".docx":
        try:
            from docx import Document
        except ImportError:
            raise ValueError("Word preview requires the optional python-docx package.") from None
        with ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > 512 or sum(info.file_size for info in members) > 12_000_000:
                raise ValueError("The document is too large after expansion.")
        doc = Document(path)
        out = ""
        for paragraph in doc.paragraphs[:400]:
            if len(out) >= limit:
                break
            out += paragraph.text[:limit] + "\n"
        return out[:limit].strip()
    raise ValueError("Use a text, Python, JSON, CSV, PDF, or Word file. Use chat attachments for images.")
