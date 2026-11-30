"""The Docling reader with real Docling (run in this folder's environment: python -m pytest test_host.py)."""
import io

import pytest
from fastapi.testclient import TestClient

import app as host


@pytest.fixture
def client():
    return TestClient(host.app)


def docx_bytes():
    import docx
    d = docx.Document()
    d.add_heading("ACME Trading Co.", level=1)
    d.add_paragraph("Invoice Number: INV-7")
    t = d.add_table(rows=3, cols=2)
    for r, row in enumerate([("Item", "Amount"), ("Paper", "600.00"), ("Toner", "550.00")]):
        for c, v in enumerate(row):
            t.cell(r, c).text = v
    d.add_paragraph("Total: 1,150.00 SAR")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def read(client, name, data):
    return client.post("/read", files={"file": (name, data, "application/octet-stream")}, data={"documentId": "d1"})


def test_health(client):
    body = client.get("/health").json()
    assert body["ok"] and ".docx" in body["formats"] and body["version"]


def test_word_file(client):
    r = read(client, "inv.docx", docx_bytes())
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["schemaVersion"] == "2.0" and doc["documentId"] == "d1" and doc["pages"][0]["textOnly"]
    lines = [e["text"] for e in doc["elements"] if e["kind"] == "line"]
    assert lines == ["ACME Trading Co.", "Invoice Number: INV-7", "Item Amount", "Paper 600.00", "Toner 550.00",
                     "Total: 1,150.00 SAR"]
    cells = {(e["row"], e["col"]): e for e in doc["elements"] if e["kind"] == "cell"}
    assert cells[(0, 0)]["header"] and cells[(2, 1)]["text"] == "550.00"
    blocks = [e["blockType"] for e in doc["elements"] if e["kind"] == "block"]
    assert blocks == ["title", "table"]


def test_html_excel_and_powerpoint(client):
    html = b"<html><body><h1>Gulf Office</h1><p>Invoice Number: INV-9</p><table><tr><th>Item</th><th>Amount</th></tr><tr><td>Paper</td><td>10.00</td></tr></table></body></html>"
    doc = read(client, "a.html", html).json()
    assert [e["text"] for e in doc["elements"] if e["kind"] == "line"] == ["Gulf Office", "Invoice Number: INV-9",
                                                                           "Item Amount", "Paper 10.00"]
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Item", "Qty", "Amount"])
    ws.append(["Paper", 40, 600])
    buf = io.BytesIO()
    wb.save(buf)
    doc = read(client, "lines.xlsx", buf.getvalue()).json()
    assert any(e["kind"] == "table" for e in doc["elements"]) and "Paper 40 600" in [
        e["text"] for e in doc["elements"] if e["kind"] == "line"]
    from pptx import Presentation
    prs = Presentation()
    for title in ("Quarterly report", "Totals"):
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = title
        s.placeholders[1].text = f"{title}: body"
    buf = io.BytesIO()
    prs.save(buf)
    doc = read(client, "deck.pptx", buf.getvalue()).json()
    texts = [e["text"] for e in doc["elements"] if e["kind"] == "line"]
    assert "Quarterly report" in texts and "Totals: body" in texts


def test_refusals(client, monkeypatch):
    assert read(client, "scan.pdf", b"%PDF-1.7").status_code == 415
    assert client.post("/read", data={"documentId": "x"}).status_code == 400
    assert read(client, "broken.docx", b"not a zip").status_code == 422
    monkeypatch.setenv("DOCLING_HOST_TOKEN", "s3")
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"Authorization": "Bearer s3"}).status_code == 200
