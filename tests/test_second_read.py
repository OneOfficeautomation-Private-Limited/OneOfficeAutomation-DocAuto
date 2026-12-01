"""4.2: when the rules leave fields to a person, another engine (local AI, by choice) reads the document again
(DOCAUTO_SECOND_READ). Its value is taken only for those fields and only when it is found on the page; confident values
never change; both readings are kept in the value history."""
import io

import pytest

from conftest import make_config
from docauto.models import ExtractedField, FieldDef, FieldSchema
from docauto.pipeline import DocumentService, ProcessOptions
from docauto.provider import Capability, ExtractionProvider, ProviderInfo

LINES = ["ACME Trading Co. LLC", "Tax Invoice", "Invoice Number: INV-2026-0042", "Total: 11,500.00", "Our ref PO-778"]
SCHEMA = FieldSchema(name="Invoice", fields=[FieldDef(name="invoice_number", label="Invoice Number", required=True),
                                             FieldDef(name="total", type="currency", label="Total", required=True),
                                             FieldDef(name="po_number", label="PO Number", required=True)])


def _pdf(lines):
    pytest.importorskip("reportlab")
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for t in lines:
        c.drawString(60, y, t)
        y -= 22
    c.showPage()
    c.save()
    return buf.getvalue()


class SecondAI(ExtractionProvider):
    """An AI engine that reads the PO number right, and gets the two values the rules read wrong."""
    model = "qwen3:8b"

    def __init__(self, po="PO-778"):
        self.po, self.calls = po, 0

    def extract(self, req):
        self.calls += 1
        f = lambda n, v, raw: ExtractedField(name=n, value=v, rawText=raw, confidence=0.97, providerId=self.info.id)
        return [f("invoice_number", "INV-9999", "INV-9999"), f("total", 99.0, "99.00"), f("po_number", self.po, self.po)]


def _service(monkeypatch, engine="second-ai", po="PO-778"):
    monkeypatch.setenv("DOCAUTO_SECOND_READ", engine)
    svc = DocumentService(make_config())
    ai = SecondAI(po)
    svc.registry.register(ai, ProviderInfo(id="second-ai", displayName="", version="1", vendor="", tier=3, kind="extraction",
                                           capabilities=[Capability.EXTRACT_SCHEMA], languages=["*"], runsLocally=True,
                                           optionPack="tier3_ai"), {"config": {}})
    return svc, ai


def _read(svc):
    return svc.process_bytes(_pdf(LINES), "inv.pdf", ProcessOptions(schema=SCHEMA, extractionProvider="builtin-rules",
                                                                    strictProvider=True))


def test_a_field_the_rules_left_empty_is_taken_from_the_second_reading_when_it_is_on_the_page(monkeypatch):
    svc, ai = _service(monkeypatch)
    res = _read(svc)
    got = {f.name: f for f in res.fields}
    assert ai.calls == 1
    assert got["po_number"].value == "PO-778" and got["po_number"].providerId == "second-ai" and got["po_number"].grounded
    assert got["invoice_number"].value == "INV-2026-0042" and got["invoice_number"].providerId == "builtin-rules"
    assert got["total"].value == 11500.0                                   # read with confidence: never changed
    assert any(w.startswith("read again by qwen3:8b: took 1 of 1") for w in res.warnings)
    steps = [s for s in res.provenance.steps if s.stage == "extract"]
    assert [s.providerId for s in steps] == ["builtin-rules", "second-ai"] and steps[1].model == "qwen3:8b"
    po = [e for e in svc.store.value_events(res.documentId) if e["field"] == "po_number"]
    assert [(e["event"], e["engine"]) for e in po] == [("read", "builtin-rules"), ("re-read", "second-ai")]
    others = [e["event"] for e in svc.store.value_events(res.documentId) if e["field"] == "invoice_number"]
    assert others == ["read"]


def test_a_second_value_not_found_on_the_page_is_not_taken(monkeypatch):
    svc, ai = _service(monkeypatch, po="PO-12345")
    res = _read(svc)
    assert {f.name: f.value for f in res.fields}["po_number"] in (None, "")
    assert res.review.required
    assert any(w.startswith("read again by qwen3:8b: took 0 of 1") for w in res.warnings)


def test_no_second_reading_when_the_setting_is_off_or_nothing_is_left_for_a_person(monkeypatch):
    svc, ai = _service(monkeypatch, engine="")
    _read(svc)
    assert ai.calls == 0
    svc, ai = _service(monkeypatch)
    svc.process_bytes(_pdf(LINES[:4] + ["PO Number: PO-778"]), "inv.pdf",
                      ProcessOptions(schema=SCHEMA, extractionProvider="builtin-rules", strictProvider=True))
    assert ai.calls == 0                                                    # the rules read everything


def test_an_engine_that_may_not_run_is_named(monkeypatch):
    svc, ai = _service(monkeypatch, engine="no-such-engine")
    res = _read(svc)
    assert ai.calls == 0 and any(w.startswith("not read again by no-such-engine") for w in res.warnings)
