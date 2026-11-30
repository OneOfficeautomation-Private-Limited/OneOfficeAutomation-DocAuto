"""Plug-ins that run as their own service, called over HTTP (plug-in contract 2.0, 4.0; ADR-003 section 3, ARC-5).

A plug-in whose manifest says `"runtime": "http"` is not imported: DocFlow calls its service at `endpoint` (from the
engine's settings, else the manifest). Heavy engines (Docling, PaddleOCR, local vision models) can then run in their
own container or on a GPU machine, and a service that is down marks only its own plug-in unavailable.

The service answers (contract 2.0, readers):

    GET  {endpoint}/health   -> 200 {"ok": true, "name": "...", "version": "..."}
    POST {endpoint}/read     multipart: file (the original file) or pages (one PNG per page), and the form fields
                             documentId, languages (comma separated), capabilities (comma separated)
                             -> 200 a document: model v2 (schemaVersion "2.0", see docauto/document_v2.py) or
                                DocumentResult 1.0; or {"document": <either>}
                             errors: 4xx/5xx with {"error": {"code", "message"}}; 401/403 bad key, 429 busy

An optional `apiKey` credential is sent as `Authorization: Bearer <key>`. Other kinds (/classify, /extract,
/check) follow the same pattern when a plug-in needs them.
"""
from __future__ import annotations

import io
import logging
from typing import Any, Optional

import httpx

from .errors import AuthFailed, ProviderError, ProviderTimeout, RateLimited
from .filetypes import extension_for
from .models import DocumentResult
from .provider import HealthStatus, OcrProvider, RecognizeRequest

log = logging.getLogger("docauto.plugin_http")
HTTP_KINDS = ("reader",)        # plug-in kinds that can run as a service so far


class HttpReader(OcrProvider):
    """A reader plug-in running as its own service."""

    def init(self, ctx) -> None:
        super().init(ctx)
        cfg = ctx.config or {}
        self.endpoint = str(cfg.get("endpoint") or "").rstrip("/")
        try:
            self.timeout = float(cfg.get("timeoutSeconds") or 300)
        except (TypeError, ValueError):
            self.timeout = 300.0
        self.api_key = (ctx.credentials or {}).get("apiKey") or ""

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def health_check(self) -> HealthStatus:
        if not self.endpoint:
            return HealthStatus(False, "the service address (endpoint) is not set")
        try:
            r = httpx.get(f"{self.endpoint}/health", headers=self._headers(), timeout=5)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        except Exception as e:
            return HealthStatus(False, f"the service at {self.endpoint} does not answer ({type(e).__name__})")
        if r.status_code != 200 or body.get("ok") is False:
            return HealthStatus(False, f"the service at {self.endpoint} answered HTTP {r.status_code}")
        name = " ".join(str(body[k]) for k in ("name", "version") if body.get(k))
        return HealthStatus(True, f"{self.endpoint}" + (f" ({name})" if name else ""))

    def recognize(self, req: RecognizeRequest) -> DocumentResult:
        data = {"documentId": req.document_id, "languages": ",".join(req.languages),
                "capabilities": ",".join(c.value for c in req.capabilities)}
        if req.source_bytes:
            name = "document" + extension_for(req.mime_type or "")      # the service tells the type by it
            files: list[tuple[str, Any]] = [("file", (name, req.source_bytes,
                                                      req.mime_type or "application/octet-stream"))]
        else:
            files = []
            for i, img in enumerate(req.pages, 1):
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                files.append(("pages", (f"page-{i}.png", buf.getvalue(), "image/png")))
        try:
            r = httpx.post(f"{self.endpoint}/read", data=data, files=files, headers=self._headers(),
                           timeout=self.timeout)
        except httpx.TimeoutException as e:
            raise ProviderTimeout(f"no answer within {self.timeout:g} s ({e})", self.info.id)
        except httpx.HTTPError as e:
            raise ProviderError(f"the service at {self.endpoint} could not be reached: {e}", self.info.id)
        if r.status_code in (401, 403):
            raise AuthFailed(_message(r), self.info.id)
        if r.status_code == 429:
            raise RateLimited(_message(r), self.info.id)
        if r.status_code >= 400:
            raise ProviderError(f"HTTP {r.status_code}: {_message(r)}", self.info.id)
        return document_from_reply(r.json(), req.document_id)


def _message(r: httpx.Response) -> str:
    try:
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "")[:300]
    except Exception:
        pass
    return r.text[:300]


def document_from_reply(body: Any, document_id: Optional[str] = None) -> DocumentResult:
    """A reader service's answer as a DocumentResult: model v2 is converted (document_v2.from_v2), 1.0 read as is."""
    if isinstance(body, dict) and isinstance(body.get("document"), dict):
        body = body["document"]
    if not isinstance(body, dict):
        raise ProviderError("the service's answer is not a document")
    if document_id and not body.get("documentId"):
        body = {**body, "documentId": document_id}
    if str(body.get("schemaVersion")) == "2.0":
        from .document_v2 import DocumentV2, from_v2
        doc = from_v2(DocumentV2.model_validate(body))
    else:
        doc = DocumentResult.model_validate(body)
    if document_id:
        doc.documentId = document_id
    if not doc.text:
        doc.rebuild_text()
    return doc
