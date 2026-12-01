"""Safe intake (ING-4): every file is looked at before it is read, whatever way it came in (upload, folder, e-mail,
API, agents).

A file is refused (it is not kept) when it is too large, and held in quarantine (kept encrypted, with the reason,
until a person releases or deletes it) when it:
  - is a program (Windows, Linux or Mac executable, a script),
  - is not what its name says (named .pdf but not a PDF, an Office file that is not one, a text file with binary in it),
  - is an Office file with macros, an archive bomb (too many entries, too large unpacked, packed too tightly), or holds
    an archive inside it,
  - is a PDF that needs a password, or has JavaScript or a launch action (setting pdf_javascript),
  - is found by the antivirus command, or the antivirus command could not run (setting scan_command).
Settings: config security.intake (max_file_mb, max_unzipped_mb, max_archive_entries, pdf_javascript, scan_command,
scan_timeout_seconds, duplicate_files). The quarantine itself is store.quarantine_*; the API is df/quarantine.
"""
from __future__ import annotations

import io
import re
import shlex
import subprocess
import tempfile
import zipfile
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .errors import DocAutoError

#: the quarantine item a person released: its file is read without being held again (set around the release)
RELEASED: ContextVar[Optional[str]] = ContextVar("intake_released", default=None)

REASONS = {
    "executable": "It is a program, not a document",
    "type_mismatch": "It is not what its name says",
    "macros": "An Office file with macros",
    "archive_bomb": "An archive that unpacks to far more than it is",
    "nested_archive": "It holds an archive inside it",
    "password": "The PDF needs a password",
    "active_content": "The PDF has JavaScript or starts a program",
    "malware": "The antivirus found something",
    "scan_failed": "The antivirus could not check it",
}

_IMAGE_MAGIC = {
    "application/pdf": lambda d: b"%PDF-" in d[:1024],
    "image/png": lambda d: d[:8] == b"\x89PNG\r\n\x1a\n",
    "image/jpeg": lambda d: d[:3] == b"\xff\xd8\xff",
    "image/tiff": lambda d: d[:4] in (b"II*\x00", b"MM\x00*"),
    "image/bmp": lambda d: d[:2] == b"BM",
    "image/webp": lambda d: d[:4] == b"RIFF" and d[8:12] == b"WEBP",
}
_BY_EXT = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
           ".tif": "image/tiff", ".tiff": "image/tiff", ".bmp": "image/bmp", ".webp": "image/webp"}
_ZIP_OFFICE = {".docx", ".xlsx", ".pptx"}
_OLE = {".msg"}
_TEXT = {".txt", ".csv", ".json", ".md", ".markdown", ".eml", ".html", ".htm", ".xml"}
_MACRO_EXT = {".docm", ".xlsm", ".pptm", ".dotm", ".xltm", ".potm", ".xlsb"}
_ARCHIVES = (".zip", ".7z", ".rar", ".gz", ".tgz", ".tar", ".cab", ".iso", ".bz2", ".xz", ".arj", ".lzh")


@dataclass
class Verdict:
    action: str                 # ok | refuse | quarantine
    code: str = ""
    message: str = ""


OK = Verdict("ok")


class Quarantined(DocAutoError):
    """The file is held in quarantine (422): the answer names the item, so a person can release or delete it."""
    code = "QUARANTINED"

    def __init__(self, message: str, quarantine_id: str, reason: str):
        super().__init__(message)
        self.quarantine_id, self.reason = quarantine_id, reason

    def to_dict(self) -> dict:
        return {**super().to_dict(), "quarantineId": self.quarantine_id, "reason": self.reason}


def settings(config: dict) -> dict:
    sec = ((config or {}).get("security") or {}).get("intake") or {}

    def num(key, default):
        try:
            return float(sec.get(key) if sec.get(key) not in (None, "") else default)
        except (TypeError, ValueError):
            return float(default)
    return {"max_file_mb": num("max_file_mb", 50), "max_unzipped_mb": num("max_unzipped_mb", 500),
            "max_archive_entries": int(num("max_archive_entries", 10000)),
            "pdf_javascript": str(sec.get("pdf_javascript") or "quarantine").lower(),
            "scan_command": str(sec.get("scan_command") or "").strip(),
            "scan_timeout_seconds": num("scan_timeout_seconds", 120),
            "duplicate_files": str(sec.get("duplicate_files") or "review").lower()}


def _hold(code: str, detail: str = "") -> Verdict:
    return Verdict("quarantine", code, REASONS[code] + (f": {detail}" if detail else ""))


def _executable(data: bytes) -> Optional[str]:
    if data[:2] == b"MZ":
        return "a Windows program"
    if data[:4] == b"\x7fELF":
        return "a Linux program"
    if data[:4] in (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
        return "a Mac program"
    if data[:2] == b"#!":
        return "a script"
    return None


def _zip(data: bytes, s: dict, office: bool) -> Verdict:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        infos = z.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        return OK   # cannot be opened: not dangerous as such; reading it fails and says so, as before
    if len(infos) > s["max_archive_entries"]:
        return _hold("archive_bomb", f"{len(infos)} entries")
    total = sum(i.file_size for i in infos)
    if total > s["max_unzipped_mb"] * 1024 * 1024:
        return _hold("archive_bomb", f"{total // (1024 * 1024)} MB unpacked")
    for i in infos:
        if i.file_size > 10 * 1024 * 1024 and i.compress_size and i.file_size / i.compress_size > 200:
            return _hold("archive_bomb", f"{i.filename} is packed {i.file_size // i.compress_size} times")
    names = [i.filename.lower() for i in infos]
    if office:
        if "[content_types].xml" not in names:
            return _hold("type_mismatch", "an archive, not an Office file")
        if any(n.endswith("vbaproject.bin") or n.endswith("vbadata.xml") for n in names):
            return _hold("macros")
        try:
            types = z.read("[Content_Types].xml").decode("utf-8", "replace").lower()
        except (KeyError, zipfile.BadZipFile, OSError):
            types = ""
        if "macroenabled" in types or "vbaproject" in types:
            return _hold("macros")
    inner = next((n for n in names if n.endswith(_ARCHIVES)), None)
    if inner:
        return _hold("nested_archive", inner)
    return OK


def _pdf(data: bytes, s: dict) -> Verdict:
    try:
        import pypdfium2 as pdfium
        from .preprocess import PDFIUM_LOCK
        with PDFIUM_LOCK:
            pdfium.PdfDocument(data).close()
    except Exception as e:   # noqa: BLE001 - pdfium names the problem in its message
        text = str(e).lower()
        if "password" in text:
            return _hold("password")
        return OK   # cannot be opened: reading it fails and says so, as before
    if s["pdf_javascript"] != "allow" and re.search(rb"/(?:JavaScript|JS|Launch)\b", data):
        return _hold("active_content")
    return OK


def _scan(data: bytes, file_name: str, s: dict) -> Verdict:
    cmd = s["scan_command"]
    if not cmd:
        return OK
    suffix = Path(file_name or "").suffix[:10]
    with tempfile.TemporaryDirectory(prefix="docflow-scan-") as tmp:
        path = Path(tmp) / ("file" + suffix)
        path.write_bytes(data)
        try:
            args = [a.replace("{file}", str(path)) for a in shlex.split(cmd, posix=False)]
            args = [a[1:-1] if len(a) > 1 and a[0] == a[-1] == '"' else a for a in args]
            if not any(str(path) in a for a in args):
                args.append(str(path))
            r = subprocess.run(args, capture_output=True, timeout=s["scan_timeout_seconds"])
        except (OSError, subprocess.SubprocessError) as e:
            return _hold("scan_failed", str(e)[:200])
    if r.returncode == 0:
        return OK
    out = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
    tail = " ".join(out.split())[-200:]
    return _hold("malware", tail or f"exit code {r.returncode}")


def inspect(data: bytes, file_name: str, s: dict) -> Verdict:
    """What to do with a file before it is read: ok, refuse (too large) or quarantine (with the reason)."""
    if len(data) > s["max_file_mb"] * 1024 * 1024:
        return Verdict("refuse", "too_large", f"'{file_name}' is {len(data) / 1024 / 1024:.1f} MB; the limit is "
                                              f"{s['max_file_mb']:g} MB (setting security.intake.max_file_mb)")
    prog = _executable(data)
    if prog:
        return _hold("executable", prog)
    ext = Path(file_name or "").suffix.lower()
    if ext in _MACRO_EXT:
        return _hold("macros", f"a {ext} file")
    want = _BY_EXT.get(ext)
    if want and not _IMAGE_MAGIC[want](data):
        found = next((m for m, test in _IMAGE_MAGIC.items() if test(data)), None)
        return _hold("type_mismatch", f"named {ext}, but " + (f"it is {found}" if found else "it is not one"))
    if ext in _ZIP_OFFICE and data[:4] != b"PK\x03\x04":
        return _hold("type_mismatch", f"named {ext}, but it is not an Office file")
    if ext in _OLE and data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return _hold("type_mismatch", f"named {ext}, but it is not an Outlook message")
    if ext in _TEXT and b"\x00" in data[:8192] and not data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return _hold("type_mismatch", f"named {ext}, but it is not text")
    v = OK
    if data[:4] == b"PK\x03\x04":
        v = _zip(data, s, office=ext in _ZIP_OFFICE)
    elif b"%PDF-" in data[:1024]:
        v = _pdf(data, s)
    if v.action != "ok":
        return v
    return _scan(data, file_name, s)
