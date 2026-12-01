"""4.2 (PAR-3): AI engines read the page itself. Claude and Gemini get a PDF as the PDF; a value an engine sees on the
page but in no line of the text is cited by its page, kept as "read from the page image", and always checked by a
person; an engine that does not see the pages cannot do that (the hallucination guard applies as before)."""
import json
from types import SimpleNamespace

import httpx
from PIL import Image

from conftest import load_option
from docauto.grounding import HALLUCINATION, IMAGE_ONLY, ground_document
from docauto.models import BBox, DocumentResult, ExtractedField, FieldDef, FieldSchema, Line, Page
from docauto.provider import Capability, ExtractRequest, ProviderContext, ProviderInfo
from docauto.scoring import score

llm = load_option("tier3_ai/llm_openai_compatible/provider.py")
claude = load_option("tier3_ai/claude/provider.py")
gemini = load_option("tier3_ai/gemini/provider.py")

SCHEMA = FieldSchema(name="Invoice", fields=[FieldDef(name="invoice_number", required=True), FieldDef(name="signed_by")])
PDF = b"%PDF-1.7\n% a small test file\n"


def doc():
    p = Page(pageNumber=1, width=1, height=1, lines=[Line(text="Invoice Number: INV-7", bbox=BBox(x=0.1, y=0.1, w=0.4, h=0.02),
                                                          confidence=0.96)])
    d = DocumentResult(documentId="d", pages=[p]); d.rebuild_text()
    return d


ANSWER = {"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.95, "page": None},
                     "signed_by": {"value": "J. Doe", "lines": [], "confidence": 0.9, "page": 1}}}


def test_a_value_seen_only_on_the_page_is_kept_cited_by_its_page_and_checked_by_a_person():
    d = doc()
    _, index = llm.build_prompt(d, SCHEMA, images=True)
    got = {f.name: f for f in llm.parse_llm_fields(json.dumps(ANSWER), SCHEMA, index, d, "claude", images=True)}
    s = got["signed_by"]
    assert (s.value, s.page, s.groundedBy, s.grounded) == ("J. Doe", 1, "image", False)
    assert IMAGE_ONLY in s.validation.errors and HALLUCINATION not in s.validation.errors and s.confidence <= 0.6
    d.fields = list(got.values())
    ground_document(d, SCHEMA, ai=True)                       # not in the text: still from the image, not made up
    s = d.fields[1]
    assert (s.groundedBy, s.page) == ("image", 1) and HALLUCINATION not in s.validation.errors
    score(d, SCHEMA, 0.85, 0.8)
    assert any(r.field == "signed_by" and r.message.startswith("Read from the page image") for r in d.review.reasons)


def test_an_engine_that_does_not_see_the_pages_cannot_cite_one_and_a_page_out_of_range_is_ignored():
    d = doc()
    _, index = llm.build_prompt(d, SCHEMA)
    got = {f.name: f for f in llm.parse_llm_fields(json.dumps(ANSWER), SCHEMA, index, d, "llm-local")}
    assert HALLUCINATION in got["signed_by"].validation.errors and got["signed_by"].groundedBy is None
    far = {"fields": {"signed_by": {"value": "J. Doe", "lines": [], "confidence": 0.9, "page": 7}}}
    got = {f.name: f for f in llm.parse_llm_fields(json.dumps(far), SCHEMA, index, d, "claude", images=True)}
    assert HALLUCINATION in got["signed_by"].validation.errors


def test_a_value_from_the_image_that_is_in_the_text_after_all_counts_as_read():
    d = doc()
    d.fields = [ExtractedField(name="invoice_number", value="INV-7", page=1, groundedBy="image", confidence=0.6, providerId="claude")]
    d.fields[0].validation.errors.append(IMAGE_ONLY)
    d.fields[0].validation.passed = False
    ground_document(d, SCHEMA, ai=True)
    assert (d.fields[0].grounded, d.fields[0].groundedBy) == (True, "ocr") and IMAGE_ONLY not in d.fields[0].validation.errors


def test_the_prompt_asks_for_a_page_only_when_the_engine_sees_the_pages():
    assert '"page": <its page number>' in llm.build_prompt(doc(), SCHEMA, images=True)[0]
    assert '"page": <its page number>' not in llm.build_prompt(doc(), SCHEMA)[0]


# ------------------------------------------------------------------ Claude and Gemini get the PDF itself
class FakeClaude:
    def __init__(self):
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason="end_turn", stop_details=None, content=[SimpleNamespace(type="text", text=json.dumps(ANSWER))])


def claude_engine(**cfg):
    p = claude.ClaudeExtractionProvider()
    p.info = ProviderInfo(id="claude", displayName="", version="1", vendor="", tier=3, kind="extraction",
                          capabilities=[Capability.EXTRACT_SCHEMA], languages=["*"], runsLocally=False)
    p.init(ProviderContext(config=cfg, credentials={"apiKey": "k"}))
    p._client = FakeClaude()
    return p


def test_claude_gets_a_pdf_as_a_document_and_pictures_otherwise():
    page = Image.new("RGB", (40, 30), "white")
    p = claude_engine()
    out = {f.name: f for f in p.extract(ExtractRequest(document=doc(), schema=SCHEMA, images=[page], source_bytes=PDF,
                                                       mime_type="application/pdf"))}
    kinds = [c["type"] for c in p._client.calls[0]["messages"][0]["content"]]
    assert kinds == ["document", "text"] and out["signed_by"].groundedBy == "image"
    doc_part = p._client.calls[0]["messages"][0]["content"][0]["source"]
    assert doc_part["media_type"] == "application/pdf"
    p = claude_engine()
    p.extract(ExtractRequest(document=doc(), schema=SCHEMA, images=[page], source_bytes=b"\x89PNG", mime_type="image/png"))
    assert [c["type"] for c in p._client.calls[0]["messages"][0]["content"]] == ["image", "text"]
    p = claude_engine(sendFile=False)
    p.extract(ExtractRequest(document=doc(), schema=SCHEMA, images=[page], source_bytes=PDF, mime_type="application/pdf"))
    assert [c["type"] for c in p._client.calls[0]["messages"][0]["content"]] == ["image", "text"]
    p = claude_engine(sendImages=False)                       # it sees no page: the PDF is not sent either
    out = {f.name: f for f in p.extract(ExtractRequest(document=doc(), schema=SCHEMA, images=[page], source_bytes=PDF,
                                                       mime_type="application/pdf"))}
    assert [c["type"] for c in p._client.calls[0]["messages"][0]["content"]] == ["text"]
    assert HALLUCINATION in out["signed_by"].validation.errors


def test_gemini_gets_a_pdf_inline(monkeypatch):
    calls = []

    def post(url, json=None, headers=None, timeout=None):
        calls.append(json)
        body = {"candidates": [{"content": {"parts": [{"text": __import__("json").dumps(ANSWER)}]}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(gemini.httpx, "post", post)
    p = gemini.GeminiProvider()
    p.info = ProviderInfo(id="gemini", displayName="", version="1", vendor="", tier=3, kind="extraction",
                          capabilities=[Capability.EXTRACT_SCHEMA], languages=["*"], runsLocally=False)
    p.init(ProviderContext(config={}, credentials={"apiKey": "k"}))
    out = {f.name: f for f in p.extract(ExtractRequest(document=doc(), schema=SCHEMA, source_bytes=PDF, mime_type="application/pdf"))}
    parts = calls[0]["contents"][0]["parts"]
    assert parts[0]["inline_data"]["mime_type"] == "application/pdf" and "text" in parts[1]
    assert out["signed_by"].groundedBy == "image"
