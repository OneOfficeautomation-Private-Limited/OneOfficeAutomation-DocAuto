"""Tier 3 option: AI through One CommandCenter's AI gateway (DocFlow 4.0, ADR-002).

Reads fields and recognises document types with the same prompt, answer parser, line citations and grounding as the
other AI engines, but sends each call to the Command Center (POST {DOCAUTO_PLATFORM_URL}/api/ai/v1/chat, this
service's token) instead of to a vendor. The Command Center picks the model behind an alias (document-extract,
document-classify: set in One Model Connections), masks personal data, adds the organisation's guardrail prompt,
keeps budgets, falls back to another connection, and records every call (Insights, budgets, audit).

Ready only when DocFlow is connected to a Command Center whose gateway answers. When every alias it uses points at a
model on the customer's own network, the engine counts as local (no cloud opt-in needed). DocFlow does not mask
personal data itself for this engine: the gateway does. DocFlow on its own keeps the direct AI engines.
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import logging
from pathlib import Path
from typing import Any, Optional

import httpx

from docauto import events, recognise
from docauto.errors import (AuthFailed, InvalidInput, PolicyDenied, ProviderError, ProviderTimeout, QuotaExceeded,
                            RateLimited)
from docauto.models import Classification, DocumentResult, ExtractedField
from docauto.provider import ExtractionProvider, ExtractRequest, HealthStatus

log = logging.getLogger("docauto.ooa_gateway")


def _load_shared():
    path = Path(__file__).resolve().parent.parent / "llm_openai_compatible" / "provider.py"
    spec = importlib.util.spec_from_file_location("docauto_option_llm_shared_gw", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_llm = _load_shared()
CHAT = "/api/ai/v1/chat"
HEALTH = "/api/ai/v1/health"


def _number(v: Any, default: float) -> float:
    try:
        return float(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


class GatewayExtractionProvider(ExtractionProvider):
    def init(self, ctx):
        super().init(ctx)
        cfg = ctx.config or {}
        self.tenant = ctx.tenant_id or "default"
        self.alias_extract = str(cfg.get("aliasExtract") or "document-extract").strip()
        self.alias_classify = str(cfg.get("aliasClassify") or "document-classify").strip()
        self.send_images = bool(cfg.get("sendImages", False))
        self.max_images = int(_number(cfg.get("maxImages"), 3))
        self.timeout = _number(cfg.get("timeoutSeconds"), 180)
        self.temperature = _number(cfg.get("temperature"), 0)

    # ---- where the gateway is
    def _base(self) -> str:
        return events.platform_base(self.tenant)

    def _headers(self) -> dict[str, str]:
        return {"X-OOA-Tenant": self.tenant, **events.platform_auth()}

    def health_check(self) -> HealthStatus:
        base = self._base()
        if not base:
            return HealthStatus(False, "not connected to One CommandCenter (Command Center address, DOCAUTO_PLATFORM_URL)")
        try:
            r = httpx.get(base + HEALTH, headers=self._headers(), timeout=5)
        except httpx.HTTPError as e:
            return HealthStatus(False, f"the Command Center's AI gateway does not answer ({type(e).__name__})")
        if r.status_code in (401, 403):
            return HealthStatus(False, "the Command Center refused this service's token")
        if r.status_code != 200:
            return HealthStatus(False, f"the Command Center's AI gateway answered HTTP {r.status_code}")
        body = r.json()
        if not body.get("enabled", True):
            return HealthStatus(False, "AI is switched off in One CommandCenter")
        aliases = {a.get("alias"): a for a in body.get("aliases") or [] if isinstance(a, dict)}
        used = [self.alias_extract, self.alias_classify]
        # local when every alias this engine uses (or the default connection, for an alias not set) is local
        local = all(bool(aliases[a].get("local")) if a in aliases else bool(body.get("defaultLocal")) for a in used)
        self.info.runsLocally = local
        self.info.offline = local
        shown = ", ".join(f"{a} → {aliases[a].get('connection')}" if a in aliases else f"{a} → default "
                          f"({body.get('defaultConnection') or 'none'})" for a in used)
        return HealthStatus(True, f"through One CommandCenter: {shown}" + (" · local models" if local else ""))

    # ---- one call
    def _chat(self, alias: str, purpose: str, messages: list[dict], json_mode: bool, doc: Optional[DocumentResult]) -> str:
        base = self._base()
        if not base:
            raise ProviderError("not connected to One CommandCenter", self.info.id)
        body: dict[str, Any] = {"alias": alias, "purpose": purpose, "messages": messages, "json": json_mode,
                                "temperature": self.temperature, "timeoutSeconds": int(self.timeout)}
        if doc is not None:
            body["documentId"] = doc.documentId
            body["pages"] = len(doc.pages)
        try:
            r = httpx.post(base + CHAT, json=body, headers=self._headers(), timeout=self.timeout + 30)
        except httpx.TimeoutException as e:
            raise ProviderTimeout(f"no answer from One CommandCenter within {self.timeout + 30:g} s ({e})", self.info.id)
        except httpx.HTTPError as e:
            raise ProviderError(f"One CommandCenter could not be reached: {e}", self.info.id)
        if r.status_code >= 400:
            code, message = "", r.text[:300]
            try:
                err = r.json().get("error") or {}
                code, message = str(err.get("code") or ""), str(err.get("message") or message)
            except ValueError:
                pass
            if r.status_code == 401:
                raise AuthFailed(f"One CommandCenter refused this service's token: {message}", self.info.id)
            if code in ("AI.BUDGET_REACHED", "AI.CALL_LIMIT"):
                raise QuotaExceeded(message, self.info.id)
            if r.status_code == 429:
                raise RateLimited(message, self.info.id)
            if r.status_code == 403:
                raise PolicyDenied(message, self.info.id)
            if r.status_code in (400, 413):
                raise InvalidInput(f"{code}: {message}" if code else message, self.info.id)
            raise ProviderError(f"{code or 'HTTP ' + str(r.status_code)}: {message}", self.info.id)
        out = r.json()
        if out.get("fallbackFrom"):
            log.info("%s: the gateway fell back from %s to %s", self.info.id, out["fallbackFrom"], out.get("connection"))
        return str(out.get("text") or "")

    def _user(self, text: str, images) -> Any:
        if not (self.send_images and images):
            return text
        parts: list[dict] = [{"type": "text", "text": text}]
        for img in images[: self.max_images]:
            buf = io.BytesIO()
            im = img.copy()
            im.thumbnail((1600, 1600))
            im.convert("RGB").save(buf, format="JPEG", quality=85)
            parts.append({"type": "image", "media_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()})
        return parts

    def extract(self, req: ExtractRequest) -> list[ExtractedField]:
        sees = bool(self.send_images and req.images)   # 4.2: a model that sees the pages may cite a page
        prompt, index = _llm.build_prompt(req.document, req.schema, images=sees)
        if req.instructions:
            prompt = req.instructions + "\n\n" + prompt
        messages = [{"role": "system", "content": _llm.SYSTEM_PROMPT}, {"role": "user", "content": self._user(prompt, req.images)}]
        content = self._chat(self.alias_extract, "extract", messages, True, req.document)
        try:
            return _llm.parse_llm_fields(content, req.schema, index, req.document, self.info.id, images=sees)
        except (ValueError, json.JSONDecodeError):
            repair = [{"role": "system", "content": _llm.SYSTEM_PROMPT},
                      {"role": "user", "content": "Your previous reply was not valid JSON. Reply again with ONLY the JSON object.\n\n" + prompt}]
            try:
                return _llm.parse_llm_fields(self._chat(self.alias_extract, "extract", repair, True, req.document),
                                             req.schema, index, req.document, self.info.id, images=sees)
            except (ValueError, json.JSONDecodeError) as e:
                raise ProviderError(f"model returned invalid JSON twice: {e}", self.info.id)

    def classify(self, doc: DocumentResult, labels: list[str], descriptions: Optional[dict[str, str]] = None) -> Classification:
        question = recognise.question(list(labels), descriptions, doc.text) + "\n\nReply as {\"label\": \"...\", \"confidence\": 0..1}."
        content = self._chat(self.alias_classify, "classify", [{"role": "user", "content": question}], True,
                             doc if isinstance(doc, DocumentResult) else None)
        try:
            d = _llm._json_object(content, "label")
        except Exception as e:
            raise ProviderError(f"invalid classification output: {e}", self.info.id)
        label = d.get("label") if d.get("label") in labels else "other"
        return Classification(label=label, confidence=float(d.get("confidence") or 0.5))
