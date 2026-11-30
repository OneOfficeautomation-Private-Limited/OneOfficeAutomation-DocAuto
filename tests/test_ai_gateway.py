"""AI through One CommandCenter (4.0, ADR-002): the ooa-ai engine sends its calls to the Command Center's AI gateway
(POST /api/ai/v1/chat) with the shared prompt and answer parser, asks for the model by alias, and counts as local
when every alias it uses points at a local model. A fake Command Center answers here."""
import json

import httpx
import pytest

from conftest import load_option
from docauto.errors import AuthFailed, InvalidInput, PolicyDenied, ProviderError, ProviderTimeout, QuotaExceeded, RateLimited
from docauto.models import BBox, DocumentResult, FieldDef, FieldSchema, Line, Page
from docauto.provider import Capability, ExtractRequest, ProviderContext, ProviderInfo

mod = load_option("tier3_ai/ooa_gateway/provider.py")
SCHEMA = FieldSchema(name="Invoice", fields=[FieldDef(name="invoice_number"), FieldDef(name="total", type="currency")])
ANSWER = {"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.95},
                     "total": {"value": "1150.00", "lines": ["p1.l1"], "confidence": 0.9}}}


def doc():
    p = Page(pageNumber=1, width=1, height=1, lines=[
        Line(text="Invoice Number: INV-7", bbox=BBox(x=0.1, y=0.1, w=0.4, h=0.02), confidence=0.96),
        Line(text="Total: 1,150.00", bbox=BBox(x=0.5, y=0.3, w=0.4, h=0.02), confidence=0.9)])
    d = DocumentResult(documentId="doc-42", pages=[p])
    d.rebuild_text()
    return d


class CommandCenter:
    """The Command Center's AI gateway as DocFlow sees it."""

    def __init__(self, monkeypatch, health=None, replies=None, status=200, error=None):
        self.calls, self.health_body, self.status, self.error = [], health, status, error
        self.replies = list(replies or [json.dumps(ANSWER)])
        monkeypatch.setenv("DOCAUTO_PLATFORM_URL", "http://cc.example")
        monkeypatch.setenv("DOCAUTO_API_TOKEN", "svc-token-1")
        monkeypatch.setattr(mod.httpx, "get", self.get)
        monkeypatch.setattr(mod.httpx, "post", self.post)

    def get(self, url, headers=None, timeout=None):
        self.calls.append({"url": url, "headers": headers})
        body = self.health_body if self.health_body is not None else {"ok": True, "enabled": True, "aliases": [], "defaultConnection": "gpt"}
        return httpx.Response(self.status if self.status != 200 else 200, json=body, request=httpx.Request("GET", url))

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        req = httpx.Request("POST", url)
        if self.error == "timeout":
            raise httpx.ReadTimeout("slow", request=req)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": self.error or "X", "message": "refused"}}, request=req)
        text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return httpx.Response(200, json={"text": text, "connection": "gpt", "model": "gpt-x", "input_tokens": 10,
                                         "output_tokens": 5, "fallbackFrom": []}, request=req)


def engine(**config):
    p = mod.GatewayExtractionProvider()
    p.info = ProviderInfo(id="ooa-ai", displayName="", version="1", vendor="", tier=3, kind="extraction",
                          capabilities=[Capability.EXTRACT_SCHEMA, Capability.CLASSIFY], languages=["*"], runsLocally=False)
    p.init(ProviderContext(config=config, credentials={}, tenant_id="default"))
    return p


def test_reads_fields_through_the_gateway(monkeypatch):
    cc = CommandCenter(monkeypatch)
    out = {f.name: f for f in engine().extract(ExtractRequest(document=doc(), schema=SCHEMA))}
    assert out["invoice_number"].value == "INV-7" and out["total"].value == 1150.0
    assert out["invoice_number"].bbox is not None                      # grounded on the cited line
    call = cc.calls[0]
    assert call["url"] == "http://cc.example/api/ai/v1/chat"
    assert call["headers"] == {"X-OOA-Tenant": "default", "Authorization": "Bearer svc-token-1"}
    body = call["json"]
    assert (body["alias"], body["purpose"], body["json"], body["documentId"], body["pages"]) == ("document-extract", "extract", True, "doc-42", 1)
    assert body["messages"][0]["role"] == "system" and "[p1.l0] Invoice Number: INV-7" in body["messages"][1]["content"]


def test_page_images_go_as_image_parts(monkeypatch):
    from PIL import Image
    cc = CommandCenter(monkeypatch)
    engine(sendImages=True, aliasExtract="vision-read").extract(
        ExtractRequest(document=doc(), schema=SCHEMA, images=[Image.new("RGB", (40, 30), "white")]))
    body = cc.calls[0]["json"]
    parts = body["messages"][1]["content"]
    assert body["alias"] == "vision-read" and parts[0]["type"] == "text"
    assert parts[1]["type"] == "image" and parts[1]["media_type"] == "image/jpeg" and "url" not in parts[1]


def test_recognises_a_type_with_its_alias(monkeypatch):
    cc = CommandCenter(monkeypatch, replies=['{"label": "Receipt", "confidence": 0.8}'])
    c = engine().classify(doc(), ["Invoice", "Receipt"], {"Receipt": "Proof of a payment."})
    assert c.label == "Receipt" and c.confidence == 0.8
    assert cc.calls[0]["json"]["alias"] == "document-classify" and cc.calls[0]["json"]["purpose"] == "classify"


def test_a_reply_that_is_not_json_is_asked_again(monkeypatch):
    cc = CommandCenter(monkeypatch, replies=["sorry, here you go", json.dumps(ANSWER)])
    out = engine().extract(ExtractRequest(document=doc(), schema=SCHEMA))
    assert out[0].value == "INV-7" and len(cc.calls) == 2
    assert cc.calls[1]["json"]["messages"][1]["content"].startswith("Your previous reply was not valid JSON")


@pytest.mark.parametrize("status,code,error", [
    (401, "CR.UNAUTHENTICATED", AuthFailed), (429, "AI.BUDGET_REACHED", QuotaExceeded), (429, "AI.CALL_LIMIT", QuotaExceeded),
    (429, "AI.RATE_LIMITED", RateLimited), (403, "AI.DISABLED", PolicyDenied), (413, "AI.TOO_LARGE", InvalidInput),
    (400, "CR.BAD_INPUT", InvalidInput), (502, "AI.SERVER_ERROR", ProviderError)])
def test_gateway_errors_are_mapped(monkeypatch, status, code, error):
    CommandCenter(monkeypatch, status=status, error=code)
    with pytest.raises(error):
        engine().extract(ExtractRequest(document=doc(), schema=SCHEMA))


def test_a_time_out_and_no_command_center(monkeypatch):
    CommandCenter(monkeypatch, error="timeout")
    with pytest.raises(ProviderTimeout):
        engine().extract(ExtractRequest(document=doc(), schema=SCHEMA))
    monkeypatch.delenv("DOCAUTO_PLATFORM_URL")
    e = engine()
    assert not e.health_check().ok and "not connected" in e.health_check().message
    with pytest.raises(ProviderError):
        e.extract(ExtractRequest(document=doc(), schema=SCHEMA))


@pytest.mark.parametrize("aliases,default_local,local", [
    ([{"alias": "document-extract", "connection": "ollama", "local": True},
      {"alias": "document-classify", "connection": "ollama", "local": True}], False, True),
    ([{"alias": "document-extract", "connection": "ollama", "local": True}], False, False),      # classify: cloud default
    ([{"alias": "document-extract", "connection": "ollama", "local": True}], True, True),       # ...or a local default
    ([], False, False)])
def test_ready_and_local_from_the_gateways_aliases(monkeypatch, aliases, default_local, local):
    CommandCenter(monkeypatch, health={"ok": True, "enabled": True, "aliases": aliases, "defaultConnection": "gpt",
                                       "defaultLocal": default_local})
    e = engine()
    h = e.health_check()
    assert h.ok and "through One CommandCenter" in h.message
    assert e.info.runsLocally is local and e.info.offline is local


@pytest.mark.parametrize("status,health,why", [(401, None, "refused this service's token"),
                                               (200, {"ok": True, "enabled": False}, "AI is switched off"),
                                               (404, {}, "HTTP 404")])
def test_not_ready(monkeypatch, status, health, why):
    CommandCenter(monkeypatch, health=health, status=status)
    h = engine().health_check()
    assert not h.ok and why in h.message


def test_docflow_does_not_mask_for_it_the_gateway_does():
    from conftest import make_config
    from docauto.pipeline import DocumentService, ProcessOptions
    svc = DocumentService(make_config())
    p = svc.registry.get("ooa-ai")
    assert p is not None and p.info.masksPersonalData and p.info.pluginKind == "extractor"
    assert not p.available and "not connected" in p.reason                  # no Command Center in the tests
    assert svc._masks(p, ProcessOptions()) is False
    assert svc._masks(svc.registry.get("claude"), ProcessOptions(maskPii=True)) is True
