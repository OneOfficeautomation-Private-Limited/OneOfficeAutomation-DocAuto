"""The Docling reader for DocFlow: a small service that answers plug-in contract 2.0 (runtime http) with Docling.

It reads Word (.docx), Excel (.xlsx), PowerPoint (.pptx), HTML and Outlook (.msg) files, with Docling's slim
install (docling-slim with the Office, HTML, Markdown and e-mail formats): no PyTorch and no AI models, so it runs
offline and on any CPU. PDFs and images stay with DocFlow's own readers.

    GET  /health -> {"ok": true, "name": "docling-host", "version": "<docling-slim version>", "formats": [...]}
    POST /read   multipart: file (with its extension in the file name), documentId, languages, capabilities
                 -> a model v2 document (mapping.py); 400/415/422 with {"error": {"code", "message"}}

Run:  uvicorn app:app --host 127.0.0.1 --port 8087     (see README.md; DocFlow's DOCLING_HOST_URL points here)
An optional key: set DOCLING_HOST_TOKEN here and the Docling reader's key in DocFlow to the same value.
"""
from __future__ import annotations

import hmac
import io
import os
from importlib.metadata import version
from pathlib import Path
from typing import Optional

from docling.datamodel.base_models import InputFormat
from docling.document_converter import DocumentConverter
from fastapi import FastAPI, File, Form, Header, UploadFile
from fastapi.responses import JSONResponse

try:
    from docling.datamodel.base_models import DocumentStream
except ImportError:  # pragma: no cover - older Docling
    from docling_core.types.io import DocumentStream

from mapping import to_model_v2

FORMATS = {".docx": InputFormat.DOCX, ".xlsx": InputFormat.XLSX, ".pptx": InputFormat.PPTX,
           ".html": InputFormat.HTML, ".htm": InputFormat.HTML, ".msg": InputFormat.EMAIL}
MAX_MB = float(os.environ.get("DOCLING_HOST_MAX_MB") or 100)

app = FastAPI(title="DocFlow Docling reader", version=version("docling-slim"))
converter = DocumentConverter(allowed_formats=sorted(set(FORMATS.values()), key=lambda f: f.value))


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _authorised(authorization: Optional[str]) -> bool:
    token = os.environ.get("DOCLING_HOST_TOKEN")
    return not token or hmac.compare_digest(authorization or "", f"Bearer {token}")


@app.get("/health")
def health(authorization: Optional[str] = Header(default=None)):
    if not _authorised(authorization):
        return _error(401, "AUTH_FAILED", "invalid token")
    return {"ok": True, "name": "docling-host", "version": version("docling-slim"), "formats": sorted(FORMATS)}


@app.post("/read")
async def read(file: Optional[UploadFile] = File(default=None), documentId: str = Form(""), languages: str = Form(""),
               capabilities: str = Form(""), authorization: Optional[str] = Header(default=None)):
    if not _authorised(authorization):
        return _error(401, "AUTH_FAILED", "invalid token")
    if file is None:
        return _error(400, "INVALID_INPUT", "send the file itself (field 'file'): this reader does not read page images")
    name = file.filename or "document"
    if Path(name).suffix.lower() not in FORMATS:
        return _error(415, "UNSUPPORTED_CAPABILITY", f"this reader reads {', '.join(sorted(FORMATS))} files, not '{name}'")
    data = await file.read()
    if len(data) > MAX_MB * 1024 * 1024:
        return _error(413, "INVALID_INPUT", f"the file is larger than {MAX_MB:g} MB")
    try:
        res = converter.convert(DocumentStream(name=name, stream=io.BytesIO(data)), raises_on_error=False)
    except Exception as e:     # a broken file
        return _error(422, "INVALID_INPUT", f"Docling could not read the file: {type(e).__name__}: {e}"[:500])
    if res.document is None or str(getattr(res.status, "value", res.status)).lower() not in ("success",
                                                                                            "partial_success"):
        errors = "; ".join(str(getattr(e, "error_message", e)) for e in (getattr(res, "errors", None) or []))
        return _error(422, "INVALID_INPUT", f"Docling could not read the file ({res.status}) {errors}"[:500])
    langs = [l.strip() for l in languages.split(",") if l.strip()]
    return to_model_v2(res.document.iterate_items(), documentId or "document", languages=langs)
