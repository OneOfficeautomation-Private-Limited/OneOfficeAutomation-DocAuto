"""Files read as files (4.0, ING-1): text, CSV, JSON, Markdown and e-mail by the built-in reader; Word, Excel,
PowerPoint, HTML and Outlook by the Docling reader service (here a fake service built with hosts/docling/mapping.py).
They have no page images: their lines are laid out on a text-only page, values are found by their text, and model v2
gives evidence and Markdown offsets without boxes."""
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import ROOT, SAMPLES, make_config
from docauto.filetypes import FILE_TYPES, is_file_document, mime_for
from docauto.models import BBox, DocumentResult, Line, Page
from docauto.preprocess import ingest, sniff_mime
from docauto.provider import ProviderContext, RecognizeRequest
from docauto.textfiles import TEXT_FILES_INFO, TextFileReader, html_to_text, lay_out_text
from test_document_v2 import assert_v2

V1, V2 = "/api/docs/v1", "/api/docs/v2"
INVOICE = ("ACME Trading Co. LLC\nTax Invoice\nInvoice Number: INV-2026-0042\nInvoice Date: 15/10/2026\n"
           "Supplier VAT No: 300123456700003\nSubtotal: 10,000.00\nVAT 15%: 1,500.00\nTotal: 11,500.00 SAR\n")
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

spec = importlib.util.spec_from_file_location("docling_mapping", ROOT / "hosts" / "docling" / "mapping.py")
mapping = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mapping)


def reader():
    r = TextFileReader()
    r.info = TEXT_FILES_INFO
    r.init(ProviderContext(config={}, credentials={}))
    return r


def read(data: bytes, mime: str) -> DocumentResult:
    doc = reader().recognize(RecognizeRequest("d", [], ["en"], source_bytes=data, mime_type=mime))
    lay_out_text(doc)
    return doc


# ------------------------------------------------------------------ file types
@pytest.mark.parametrize("ext", sorted(FILE_TYPES))
def test_file_types_are_known_and_have_no_page_images(ext):
    mime = FILE_TYPES[ext]
    assert mime_for(f"Invoice{ext.upper()}") == mime and is_file_document(mime)
    assert sniff_mime(b"PK\x03\x04 or text", f"a{ext}") == mime
    assert ingest(b"some bytes", f"a{ext}").images == []


def test_pdf_and_images_are_unchanged():
    assert sniff_mime(b"%PDF-1.7", "a.docx") == "application/pdf"      # the bytes win over the name
    assert not is_file_document("application/pdf") and not is_file_document("image/png")


# ------------------------------------------------------------------ the built-in reader
def test_text_file():
    doc = read(INVOICE.encode("utf-8"), "text/plain")
    p = doc.pages[0]
    assert p.textOnly and [l.text for l in p.lines][2] == "Invoice Number: INV-2026-0042"
    assert all(l.confidence == 1.0 for l in p.lines) and "Total: 11,500.00 SAR" in doc.text


def test_markdown_headings_become_titles():
    doc = read(b"# Gulf Office\n\nInvoice Number: INV-9\n", "text/markdown")
    p = doc.pages[0]
    assert p.blocks[0].type == "title" and p.lines[p.blocks[0].lineIndexes[0]].text == "Gulf Office"


def test_csv_is_a_table_and_its_rows_are_lines():
    doc = read("Item;Qty;Amount\nPaper;40;600,00\nToner;4;1.400,00\n".encode("utf-8"), "text/csv")
    p = doc.pages[0]
    t = p.tables[0]
    assert t.to_matrix() == [["Item", "Qty", "Amount"], ["Paper", "40", "600,00"], ["Toner", "4", "1.400,00"]]
    assert t.cells[0].isHeader and [l.text for l in p.lines] == ["Item Qty Amount", "Paper 40 600,00", "Toner 4 1.400,00"]
    assert p.blocks[0].type == "table" and t.bbox is not None                  # laid out over its rows


def test_json_values_are_lines():
    doc = read(json.dumps({"invoice": {"number": "INV-7", "lines": [{"amount": 10}]}}).encode(), "application/json")
    assert [l.text for l in doc.pages[0].lines] == ["invoice.number: INV-7", "invoice.lines[0].amount: 10"]
    bad = read(b"{not json", "application/json")
    assert bad.pages[0].lines[0].text == "{not json" and "Not valid JSON" in bad.warnings[0]


def eml(html: bool = True) -> bytes:
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "billing@acme.example", "ap@oneoffice.example", "Invoice INV-2026-0042"
    m["Date"] = "Mon, 30 Nov 2026 10:00:00 +0530"
    m.set_content(INVOICE)
    if html:
        m.add_alternative("<html><body><p>" + INVOICE.replace("\n", "</p><p>") + "</p><table><tr><td>Paper</td>"
                          "<td>600.00</td></tr></table></body></html>", subtype="html")
    m.add_attachment(b"%PDF-1.7", maintype="application", subtype="pdf", filename="INV-2026-0042.pdf")
    return bytes(m)


def test_email_headers_body_and_a_note_on_attachments():
    doc = read(eml(), "message/rfc822")
    texts = [l.text for l in doc.pages[0].lines]
    assert texts[:2] == ["From: billing@acme.example", "To: ap@oneoffice.example"]
    assert "Subject: Invoice INV-2026-0042" in texts and "Invoice Number: INV-2026-0042" in texts
    assert "INV-2026-0042.pdf (application/pdf)" in doc.warnings[0]
    assert html_to_text("<p>a</p><table><tr><td>x</td><td>y</td></tr></table><script>no</script>").split() == ["a", "x", "y"]


def test_text_in_another_encoding():
    doc = read("Rechnung Nr. 7\nBetrag: 1.000,00 €\n".encode("cp1252"), "text/plain")
    assert doc.pages[0].lines[1].text == "Betrag: 1.000,00 €"


# ------------------------------------------------------------------ the layout
def test_layout_puts_lines_in_reading_order_and_words_in_their_place():
    doc = read(b"Invoice Number: INV-7\nTotal: 1,150.00\n", "text/plain")
    p = doc.pages[0]
    a, b = p.lines
    assert a.bbox.y < b.bbox.y and all(0 <= v <= 1 for l in p.lines for v in (l.bbox.x, l.bbox.y, l.bbox.w, l.bbox.h))
    words = [p.words[i] for i in a.wordIndexes]
    assert [w.text for w in words] == ["Invoice", "Number:", "INV-7"] and words[0].bbox.x < words[2].bbox.x
    before = [l.bbox for l in p.lines]
    lay_out_text(doc)                                                       # done once
    assert [l.bbox for l in p.lines] == before


def test_pages_read_from_images_keep_their_boxes():
    page = Page(pageNumber=1, width=1, height=1, lines=[Line(text="x", bbox=BBox(x=0.5, y=0.5, w=0.1, h=0.02))])
    doc = DocumentResult(documentId="d", pages=[page])
    lay_out_text(doc)
    assert not page.textOnly and page.lines[0].bbox.x == 0.5 and not page.words


# ------------------------------------------------------------------ the Docling mapping (without Docling)
def item(label, text="", page=None, cells=None):
    prov = [SimpleNamespace(page_no=page)] if page else []
    data = SimpleNamespace(table_cells=[SimpleNamespace(start_row_offset_idx=r, start_col_offset_idx=c, row_span=1,
                                                        col_span=1, text=t, column_header=r == 0, row_header=False)
                                        for r, c, t in cells]) if cells else None
    return SimpleNamespace(label=SimpleNamespace(value=label), text=text, prov=prov, data=data)


DOCLING_ITEMS = [
    (item("section_header", "ACME Trading Co."), 1), (item("text", "Invoice Number: INV-2026-0042"), 2),
    (item("text", "Invoice Date: 15/10/2026\nSupplier VAT No: 300123456700003"), 2),
    (item("table", cells=[(0, 0, "Item"), (0, 1, "Amount"), (1, 0, "Paper"), (1, 1, "10,000.00")]), 2),
    (item("picture"), 2), (item("text", "Subtotal: 10,000.00"), 2), (item("list_item", "VAT 15%: 1,500.00"), 3),
    (item("text", "Total: 11,500.00 SAR"), 2)]


def test_docling_items_become_model_v2():
    from docauto.document_v2 import DocumentV2, from_v2, to_v2
    body = mapping.to_model_v2(DOCLING_ITEMS, "d9", languages=["en"])
    v2 = DocumentV2.model_validate(body)
    assert v2.pages[0].textOnly and v2.documentId == "d9"
    assert [e.text for e in v2.elements if e.kind == "line"] == [
        "ACME Trading Co.", "Invoice Number: INV-2026-0042", "Invoice Date: 15/10/2026",
        "Supplier VAT No: 300123456700003", "Item Amount", "Paper 10,000.00", "Subtotal: 10,000.00",
        "VAT 15%: 1,500.00", "Total: 11,500.00 SAR"]
    doc = from_v2(v2)
    lay_out_text(doc)
    again = to_v2(doc)
    assert_v2(again)
    md = again.markdown
    assert md.startswith("<!-- page 1 -->\n\n# ACME Trading Co.") and "| Item | Amount |" in md
    assert md.index("Supplier VAT") < md.index("| Item |") < md.index("Subtotal")   # the table in its place
    assert all(e.box is None for e in again.elements)                              # text-only: no boxes
    slides = mapping.to_model_v2([(item("title", "Q1", page=1), 1), (item("text", "Totals", page=2), 1)], "deck")
    assert [p["number"] for p in slides["pages"]] == [1, 2]


# ------------------------------------------------------------------ through the API
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DOCAUTO_FOLDER_WATCHER", "false")
    monkeypatch.delenv("DOCAUTO_API_TOKEN", raising=False)
    import docauto.api.app as appmod
    from docauto.pipeline import DocumentService
    appmod.set_service(DocumentService(make_config()))
    return TestClient(appmod.app)


def upload(client, name, data, mime, opts=None):
    r = client.post(f"{V1}/documents?wait=true", files={"file": (name, data, mime)},
                    data={"options": json.dumps(opts if opts is not None else {"schemaId": "supplier-invoice"})})
    assert r.status_code == 202, r.text
    return r.json()


def schema(client):
    assert client.post(f"{V1}/schemas", json=json.loads((SAMPLES / "invoice_schema.json").read_text(encoding="utf-8"))
                       ).status_code == 200


@pytest.mark.parametrize("name,data,mime", [("inv.txt", INVOICE.encode(), "text/plain"),
                                            ("inv.eml", eml(), "message/rfc822"),
                                            ("inv.md", ("# Invoice\n\n" + INVOICE).encode(), "text/markdown")])
def test_a_text_invoice_is_read_like_a_scan(client, name, data, mime):
    schema(client)
    r = upload(client, name, data, mime)
    assert r["status"] == "completed", r
    d = r["documentId"]
    fields = client.get(f"{V1}/documents/{d}/fields").json()["fields"]
    assert fields["invoice_number"] == "INV-2026-0042" and fields["total"] == 11500.0
    assert fields["invoice_date"] == "2026-10-15" and fields["vat_amount"] == 1500.0
    result = client.get(f"{V1}/documents/{d}/result").json()
    assert result["source"]["mimeType"] == mime and result["source"]["pageCount"] == 1
    assert [s["providerId"] for s in result["provenance"]["steps"] if s["stage"] == "digitize"] == ["text-files"]
    body = client.get(f"{V2}/documents/{d}", params={"include": "elements,markdown"}).json()
    s = client.get(f"{V2}/schemas/document").json()
    from test_document_v2 import _validate
    _validate(body, s, s)
    assert body["pages"][0]["textOnly"] and all("box" not in e for e in body["elements"])
    inv = next(f for f in body["fields"] if f["path"] == "invoice_number")
    els = {e["id"]: e for e in body["elements"]}
    assert inv["box"] is None and inv["evidence"] and "INV-2026-0042" in " ".join(els[e]["text"] for e in inv["evidence"])
    w = els[inv["evidence"][0]]
    assert body["markdown"][w["offsets"][0]:w["offsets"][1]] == w["text"]
    assert client.get(f"{V1}/documents/{d}/page/1.png").status_code == 404          # no page images


def test_a_csv_of_line_items(client):
    r = upload(client, "lines.csv", b"Item,Qty,Amount\nPaper,40,600.00\nToner,4,1400.00\n", "text/csv", {})
    body = client.get(f"{V2}/documents/{r['documentId']}", params={"include": "markdown"}).json()
    assert "| Item | Qty | Amount |" in body["markdown"] and body["markdown"].count("Paper") == 1


def test_an_office_file_waits_for_the_docling_reader(client, monkeypatch):
    import docauto.plugin_http as ph

    def down(url, headers=None, timeout=None):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(ph.httpx, "get", down)       # the Docling reader service is not running
    r = upload(client, "inv.docx", b"PK\x03\x04", DOCX, {})
    assert r["status"] == "failed" and "no reader for" in r["error"]["message"] and "docling" in r["error"]["message"]


class DoclingHost:
    """The Docling reader as DocFlow sees it: /health, and /read answering with mapping.py's model v2."""

    def __init__(self, monkeypatch):
        import docauto.plugin_http as ph
        self.reads = []
        monkeypatch.setattr(ph.httpx, "get", lambda url, headers=None, timeout=None: httpx.Response(
            200, json={"ok": True, "name": "docling-host", "version": "2.155.0"}, request=httpx.Request("GET", url)))
        monkeypatch.setattr(ph.httpx, "post", self.post)

    def post(self, url, data=None, files=None, headers=None, timeout=None):
        self.reads.append({"url": url, "name": files[0][1][0], "mime": files[0][1][2]})
        return httpx.Response(200, json=mapping.to_model_v2(DOCLING_ITEMS, data["documentId"]),
                              request=httpx.Request("POST", url))


def test_a_word_invoice_through_the_docling_reader(client, monkeypatch):
    host = DoclingHost(monkeypatch)
    schema(client)
    r = upload(client, "invoice.docx", b"PK\x03\x04 a word file", DOCX)
    assert r["status"] == "completed", r
    assert host.reads[0] == {"url": "http://127.0.0.1:8087/read", "name": "document.docx", "mime": DOCX}
    d = r["documentId"]
    fields = client.get(f"{V1}/documents/{d}/fields").json()["fields"]
    assert fields["invoice_number"] == "INV-2026-0042" and fields["total"] == 11500.0
    body = client.get(f"{V2}/documents/{d}", params={"include": "markdown"}).json()
    assert body["pages"][0]["textOnly"] and "| Item | Amount |" in body["markdown"]
    plugins = {p["id"]: p for p in client.get(f"{V2}/plugins").json()["plugins"]}
    assert plugins["docling"]["available"] and plugins["docling"]["runtime"] == "http"
    assert plugins["text-files"]["kind"] == "reader" and "text/csv" in plugins["text-files"]["inputs"]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_docflow_files_a_text_invoice_whole(client):
    DF = f"{V1}/df"
    inbox = next(f for f in client.get(f"{DF}/flows").json() if f.get("isInbox"))
    r = client.post(f"{DF}/flows/{inbox['id']}/documents", params={"wait": "true"},
                    files=[("files", ("invoice.txt", INVOICE.encode(), "text/plain"))])
    assert r.status_code == 202, r.text
    doc_id = r.json()["documents"][0]["documentId"]
    meta = client.get(f"{DF}/documents/{doc_id}").json()
    if meta.get("children"):
        assert len(meta["children"]) == 1                                         # one document, not cut up
        meta = client.get(f"{DF}/documents/{meta['children'][0]['id']}").json()
    assert meta["doctype_id"] == "invoice" and meta["fields"]["total"] == 11500.0


def test_folders_and_intake_take_the_new_types():
    from docauto.docflow import READABLE_MIME, SUPPORTED_EXT
    assert {".docx", ".xlsx", ".pptx", ".html", ".htm", ".msg", ".eml"} <= SUPPORTED_EXT
    assert not {".txt", ".csv", ".json", ".md"} & SUPPORTED_EXT     # a readme or an export in a scan folder stays
    assert DOCX in READABLE_MIME and "message/rfc822" in READABLE_MIME and "text/plain" in READABLE_MIME
