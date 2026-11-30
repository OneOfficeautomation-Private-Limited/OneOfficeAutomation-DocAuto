"""Files read as files, not as page images (4.0, requirement ING-1): text, CSV, JSON, Markdown and e-mail (the
built-in text reader, docauto/textfiles.py), and Word, Excel, PowerPoint, HTML and Outlook messages (the Docling
reader, a separate service: hosts/docling). They have no pages to look at, so DocFlow lays their lines out on a
"text-only" page (textfiles.lay_out_text) and finds values by their text."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

TEXT_TYPES = {
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".json": "application/json",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".eml": "message/rfc822",
}
OFFICE_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".html": "text/html",
    ".htm": "text/html",
    ".msg": "application/vnd.ms-outlook",
}
FILE_TYPES = {**TEXT_TYPES, **OFFICE_TYPES}
FILE_MIMES = set(FILE_TYPES.values())
FILE_EXTENSIONS = set(FILE_TYPES)
#: what a watched folder picks up: Office, HTML and e-mail files, but not plain text, CSV, JSON or Markdown, which
#: scan and export folders often hold without being documents (readme files, logs, exports); those come in by
#: upload, the API or mail
FOLDER_EXTENSIONS = set(OFFICE_TYPES) | {".eml"}


def mime_for(file_name: str) -> Optional[str]:
    """The media type of a file read as a file, from its name; None for any other file."""
    return FILE_TYPES.get(Path(file_name or "").suffix.lower())


def extension_for(mime: str) -> str:
    """A file name extension for one of these media types ("" when it is not one)."""
    return next((ext for ext, m in FILE_TYPES.items() if m == mime), "")


def is_file_document(mime: Optional[str]) -> bool:
    return mime in FILE_MIMES
