"""Tier 3 AI option: prompt building, grounding/hallucination guard, HTTP handling (mocked)."""
import json

import httpx
import pytest

from conftest import load_option
from docauto.errors import AuthFailed
from docauto.models import BBox, DocumentResult, FieldDef, FieldSchema, Line, Page
from docauto.provider import ExtractRequest, ProviderContext, ProviderInfo, Capability

mod = load_option("tier3_ai/llm_openai_compatible/provider.py")


def doc():
    p = Page(pageNumber=1, width=1, height=1, lines=[
        Line(text="Invoice Number: INV-7", bbox=BBox(x=0.1, y=0.1, w=0.4, h=0.02), confidence=0.96),
        Line(text="الإجمالي: 1,150.00", bbox=BBox(x=0.5, y=0.3, w=0.4, h=0.02), confidence=0.9)])
    d = DocumentResult(documentId="d", pages=[p]); d.rebuild_text()
    return d


SCHEMA = FieldSchema(name="Invoice", fields=[FieldDef(name="invoice_number"),
                                             FieldDef(name="total", type="currency"),
                                             FieldDef(name="supplier")])


def provider(monkeypatch, reply, status=200):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers})
        content = reply if isinstance(reply, str) else globals()["json"].dumps(reply)
        return httpx.Response(status, json={"choices": [{"message": {"content": content}}]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(mod.httpx, "post", fake_post)
    p = mod.LlmExtractionProvider()
    p.info = ProviderInfo(id="llm-cloud", displayName="", version="1", vendor="", tier=3, kind="extraction",
                          capabilities=[Capability.EXTRACT_SCHEMA], languages=["*"], runsLocally=False)
    p.init(ProviderContext(config={"baseUrl": "https://llm.example/v1", "model": "m"}, credentials={"apiKey": "k"}))
    return p, calls


def test_prompt_contains_line_ids():
    prompt, index = mod.build_prompt(doc(), SCHEMA)
    assert "[p1.l0] Invoice Number: INV-7" in prompt and "p1.l1" in index


def test_grounded_fields_and_hallucination_guard(monkeypatch):
    reply = {"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.95},
                        "total": {"value": "1150.00", "lines": ["p1.l1"], "confidence": 0.9},
                        "supplier": {"value": "Imaginary Corp", "lines": [], "confidence": 0.9}}}
    p, calls = provider(monkeypatch, reply)
    out = {f.name: f for f in p.extract(ExtractRequest(document=doc(), schema=SCHEMA))}
    assert calls[0]["headers"]["Authorization"] == "Bearer k"
    assert calls[0]["json"]["response_format"] == {"type": "json_object"}
    assert out["invoice_number"].value == "INV-7" and out["invoice_number"].bbox.x == pytest.approx(0.1)
    assert out["total"].value == 1150.0 and out["total"].page == 1
    assert out["supplier"].confidence < 0.5
    assert "hallucination" in out["supplier"].validation.errors[0]


def test_invalid_json_is_repaired(monkeypatch):
    replies = iter(["sorry, here you go", json.dumps({"fields": {"invoice_number": {"value": "INV-7",
                                                                                     "lines": ["p1.l0"]}}})])

    def fake_post(url, json=None, headers=None, timeout=None):
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]},
                              request=httpx.Request("POST", url))

    p, _ = provider(monkeypatch, "{}")
    monkeypatch.setattr(mod.httpx, "post", fake_post)
    out = p.extract(ExtractRequest(document=doc(), schema=SCHEMA))
    assert out[0].value == "INV-7"


def test_auth_error_mapped(monkeypatch):
    p, _ = provider(monkeypatch, "{}", status=401)
    with pytest.raises(AuthFailed):
        p.extract(ExtractRequest(document=doc(), schema=SCHEMA))


def test_the_prompt_reads_each_row_left_to_right_whatever_order_the_reader_gave():
    """4.1: a PDF reader may give a right-aligned amount before its label; in the prompt they share one line, label
    first, each with its own id, so the model takes the amount beside its label (external benchmark, 1 Dec 2026)."""
    def line(t, x, row, direction="ltr"):
        return Line(text=t, bbox=BBox(x=x, y=row / 20, w=0.2, h=0.03), confidence=0.99, direction=direction)
    p = Page(pageNumber=1, width=1, height=1, lines=[
        line("n662.60", 0.8, 10), line("Subtotal", 0.5, 10), line("n15.00", 0.8, 11), line("Shipping / fees", 0.5, 11),
        line("الإجمالي", 0.7, 12, "rtl"), line("1,150.00", 0.2, 12, "rtl")])
    d = DocumentResult(documentId="d", pages=[p]); d.rebuild_text()
    prompt, index = mod.build_prompt(d, SCHEMA)
    assert "\n[p1.l1] Subtotal | [p1.l0] n662.60\n[p1.l3] Shipping / fees | [p1.l2] n15.00\n" in prompt
    assert "[p1.l4] الإجمالي | [p1.l5] 1,150.00" in prompt          # right to left on an Arabic row
    assert set(index) == {f"p1.l{i}" for i in range(6)}
    p.textOnly = True                                                  # a file read as a file: as given, one per line
    prompt, _ = mod.build_prompt(d, SCHEMA)
    assert "[p1.l0] n662.60\n[p1.l1] Subtotal\n" in prompt


def test_tables_go_in_the_prompt_a_row_per_line_and_a_row_can_be_cited():
    """4.2: line items read row by row: each table row has an id the answer can cite, pointing at its cells' box."""
    from docauto.models import Cell, Table
    p = Page(pageNumber=1, width=1, height=1, lines=[Line(text="Invoice Number: INV-7", bbox=BBox(x=0.1, y=0.1, w=0.4, h=0.02), confidence=0.96)])
    cell = lambda r, c, t, x, head=False: Cell(row=r, col=c, text=t, isHeader=head, confidence=0.9,
                                               bbox=BBox(x=x, y=0.3 + r * 0.03, w=0.15, h=0.02))
    p.tables = [Table(rows=3, cols=3, cells=[cell(0, 0, "Description", 0.1, True), cell(0, 1, "Qty", 0.4, True), cell(0, 2, "Amount", 0.6, True),
                                             cell(1, 0, "RPA licence", 0.1), cell(1, 1, "2", 0.4), cell(1, 2, "8,000.00", 0.6),
                                             cell(2, 0, "Support | plan", 0.1), cell(2, 1, "1", 0.4), cell(2, 2, "2,000.00", 0.6)])]
    d = DocumentResult(documentId="d", pages=[p]); d.rebuild_text()
    schema = FieldSchema(name="Invoice", fields=[FieldDef(name="lines", type="table", columns=[FieldDef(name="description"), FieldDef(name="amount", type="currency")])])
    prompt, index = mod.build_prompt(d, schema)
    assert "[p1.t0.r0] | Description | Qty | Amount |\n| --- | --- | --- |\n[p1.t0.r1] | RPA licence | 2 | 8,000.00 |" in prompt
    assert "[p1.t0.r2] | Support \| plan | 1 | 2,000.00 |" in prompt
    page, row = index["p1.t0.r1"]
    assert row.text == "RPA licence | 2 | 8,000.00" and row.bbox.x == pytest.approx(0.1) and row.bbox.w == pytest.approx(0.65)
    assert mod._line_ids(["p1.t0.r1", "p1.t0.r9", "p1.l0"], index) == ["p1.t0.r1", "p1.l0"]
