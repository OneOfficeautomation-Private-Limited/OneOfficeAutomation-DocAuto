"""Value history (4.1, TRU-6): every value as read, filled, corrected and approved, with who and which engine and
model, oldest first; the document's engine calls; a history worked out for documents read before it was kept."""
import io
import json

import pytest
from fastapi.testclient import TestClient

from conftest import SAMPLES, make_config
from docauto import history
from docauto.models import DocumentResult, ExtractedField, ProvenanceStep

V1, V2 = "/api/docs/v1", "/api/docs/v2"
INVOICE = ["ACME Trading Co. LLC", "Tax Invoice", "Invoice Number: INV-2026-0042", "Invoice Date: 15/10/2026",
           "Supplier VAT No: 300123456700003", "Subtotal: 10,000.00", "VAT 15%: 1,500.00", "Total: 11,500.00 SAR"]


def _pdf(lines):
    pytest.importorskip("reportlab")
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for t in lines:
        c.setFont("Helvetica", 12)
        c.drawString(60, y, t)
        y -= 22
    c.showPage()
    c.save()
    return buf.getvalue()


@pytest.fixture
def client():
    import docauto.api.app as appmod
    from docauto.pipeline import DocumentService
    appmod.set_service(DocumentService(make_config()))
    return TestClient(appmod.app), appmod


def _read(c):
    schema = json.loads((SAMPLES / "invoice_schema.json").read_text(encoding="utf-8"))
    assert c.post(f"{V1}/schemas", json=schema).status_code == 200
    r = c.post(f"{V1}/documents?wait=true", files={"file": ("inv.pdf", _pdf(INVOICE), "application/pdf")},
               data={"options": json.dumps({"schemaId": "supplier-invoice"})})
    return r.json()["documentId"]


def test_what_was_read_then_corrected_and_approved_by_whom(client):
    c, appmod = client
    doc_id = _read(c)
    h = c.get(f"{V2}/documents/{doc_id}/history").json()
    assert h["documentId"] == doc_id and h["fileName"] == "inv.pdf" and not h["derived"]
    reads = {e["field"]: e for e in h["values"] if e["event"] == "read"}
    assert reads["invoice_number"]["value"] == "INV-2026-0042" and reads["invoice_number"]["engine"] == "builtin-rules"
    assert reads["total"]["value"] == 11500.0 and reads["total"]["page"] == 1 and reads["total"]["grounded"] is True
    assert 0 < reads["total"]["confidence"] <= 1 and reads["total"]["at"]
    assert any(k["step"] == "extract_schema" and k["engine"] == "builtin-rules" and not k["ai"] for k in h["calls"])

    r = c.post(f"{V1}/reviews/{doc_id}/complete", json={"reviewer": "maria", "fields": {
        "invoice_number": "INV-2026-0043", "total": 11500.0}})
    assert r.status_code == 200
    after = c.get(f"{V2}/documents/{doc_id}/history").json()["values"]
    review = [e for e in after if e["event"] in ("corrected", "approved")]
    assert {(e["field"], e["event"], e["by"]) for e in review} == {("invoice_number", "corrected", "maria"),
                                                                    ("total", "approved", "maria")}
    fix = next(e for e in review if e["event"] == "corrected")
    assert fix["previous"] == "INV-2026-0042" and fix["value"] == "INV-2026-0043"
    assert [e["event"] for e in after].index("read") < [e["event"] for e in after].index("corrected")   # oldest first

    one = c.get(f"{V2}/documents/{doc_id}/history", params={"field": "invoice_number"}).json()["values"]
    assert [e["event"] for e in one] == ["read", "corrected"]
    assert c.get(f"{V2}/documents/nope/history").status_code == 404


def test_a_rejection_and_the_reviewers_note_are_kept(client):
    c, appmod = client
    flows = c.get(f"{V1}/df/flows").json()
    inbox = next(f for f in flows if f.get("isInbox"))
    r = c.post(f"{V1}/df/flows/{inbox['id']}/documents", params={"wait": "true"},
               files=[("files", ("inv.pdf", _pdf(INVOICE), "application/pdf"))])
    doc_id = r.json()["documents"][0]["documentId"]
    meta = c.get(f"{V1}/df/documents/{doc_id}").json()
    if meta.get("children"):
        doc_id = meta["children"][0]["id"]
    c.post(f"{V1}/df/documents/{doc_id}/review", json={"reviewer": "omar", "action": "invalid", "note": "Duplicate of INV-41"})
    events = c.get(f"{V2}/documents/{doc_id}/history").json()["values"]
    assert {"event": "rejected", "by": "omar"}.items() <= next(e for e in events if e["event"] == "rejected").items()
    assert next(e for e in events if e["event"] == "note")["note"] == "Duplicate of INV-41"
    assert not any(e["event"] == "approved" for e in events)        # rejected values are not approved


def test_a_document_read_before_the_history_was_kept_gets_one_worked_out(client):
    c, appmod = client
    doc_id = _read(c)
    store = appmod.service().store
    store._exec("DELETE FROM value_events WHERE document_id=?", (doc_id,))      # as a document read by 4.0
    h = c.get(f"{V2}/documents/{doc_id}/history").json()
    assert h["derived"] and {e["event"] for e in h["values"]} == {"read"} and all(e["derived"] for e in h["values"])
    # a review now: what was read goes in first, then the review
    c.post(f"{V1}/reviews/{doc_id}/complete", json={"reviewer": "maria", "fields": {"total": 11600.0}})
    h = c.get(f"{V2}/documents/{doc_id}/history").json()
    assert not h["derived"]
    total = [e for e in h["values"] if e["field"] == "total"]
    assert [e["event"] for e in total] == ["read", "corrected"] and total[0]["value"] == 11500.0
    assert "before value history" in total[0]["note"]


def test_deleting_a_document_deletes_its_history(client):
    c, appmod = client
    doc_id = _read(c)
    store = appmod.service().store
    assert store.value_events(doc_id)
    store.delete_document(doc_id)
    assert store.value_events(doc_id) == []


def test_derived_history_of_a_stored_result():
    res = DocumentResult(documentId="d", fields=[
        ExtractedField(name="total", value=110.0, originalValue=100.0, corrected=True, readConfidence=0.7,
                       confidence=1.0, providerId="llm-local", page=1),
        ExtractedField(name="number", value="A-1", confidence=1.0, readConfidence=0.95, providerId="llm-local")])
    res.provenance.steps.append(ProvenanceStep(stage="extract", providerId="llm-local", model="qwen3:8b"))
    res.review.status, res.review.reviewer = "completed", "lee"
    rows = history.derived(res)
    assert [(r["field"], r["event"]) for r in rows] == [("total", "read"), ("number", "read"), ("total", "corrected"),
                                                         ("number", "approved")]
    assert rows[0]["value"] == "100.0" and rows[0]["confidence"] == 0.7 and rows[0]["model"] == "qwen3:8b"


def test_values_a_lookup_filled_are_recorded():
    res = DocumentResult(documentId="d", fields=[ExtractedField(name="supplier_code", value="S-9", confidence=1.0),
                                                 ExtractedField(name="total", value=1.0)])
    rows = history.changed_events({"supplier_code": None, "total": 1.0}, res, "process checks", "from a lookup table")
    assert [(r["field"], r["event"], r["previous"], r["value"]) for r in rows] == [("supplier_code", "filled", None, '"S-9"')]
