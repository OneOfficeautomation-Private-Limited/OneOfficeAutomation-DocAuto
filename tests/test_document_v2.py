"""Document model v2 (4.0, ARC-1, TRU-1, PAR-1): every engine's output converts, validates against the published
JSON Schema, keeps stable element ids, puts every element's text at its offsets in the Markdown, and points each
value at the elements it was read from. API v2 routes are read only; API v1 is unchanged."""
import io
import json
import shutil

import pytest
from fastapi.testclient import TestClient

from conftest import SAMPLES, fixture_json, load_option, make_config
from docauto.document_v2 import DocumentV2, document_json_schema, to_v2, values_json_schema, _esc
from docauto.models import (BBox, Barcode, Block, Cell, DocumentResult, ExtractedField, FieldDef, FieldSchema, Line,
                            Page, ProvenanceStep, RowLocation, Location, Table, Word)

V2 = "/api/docs/v2"
V1 = "/api/docs/v1"
needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")


# ------------------------------------------------------------------ a small JSON Schema check (no new dependency)
def _validate(value, schema, root, path="$"):
    """The JSON Schema keywords pydantic writes: $ref, anyOf, type, properties, required, additionalProperties,
    items, enum, const, minimum, maximum, minItems, maxItems."""
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return _validate(value, root["$defs"][name], root, path)
    if "anyOf" in schema:
        errors = []
        for option in schema["anyOf"]:
            try:
                _validate(value, option, root, path)
                return
            except AssertionError as e:
                errors.append(str(e))
        raise AssertionError(f"{path}: no option of anyOf fits ({errors})")
    kinds = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict,
             "null": type(None)}
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = any(isinstance(value, kinds[t]) and not (t in ("integer", "number") and isinstance(value, bool))
                 for t in types)
        assert ok, f"{path}: {value!r} is not {types}"
    if "const" in schema:
        assert value == schema["const"], f"{path}: {value!r} != {schema['const']!r}"
    if "enum" in schema:
        assert value in schema["enum"], f"{path}: {value!r} not in {schema['enum']}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        assert value >= schema.get("minimum", value) and value <= schema.get("maximum", value), f"{path}: {value}"
    if isinstance(value, list):
        assert schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)), f"{path}: length"
        for i, v in enumerate(value):
            if "items" in schema:
                _validate(v, schema["items"], root, f"{path}[{i}]")
    if isinstance(value, dict):
        for k in schema.get("required", []):
            assert k in value, f"{path}: {k} missing"
        props = schema.get("properties", {})
        for k, v in value.items():
            if k in props:
                _validate(v, props[k], root, f"{path}.{k}")
            elif schema.get("additionalProperties") is False:
                raise AssertionError(f"{path}: {k} is not allowed")


def assert_v2(doc: DocumentV2):
    """The contract every converted document keeps."""
    out = json.loads(doc.model_dump_json(exclude_none=False))
    schema = document_json_schema()
    _validate(out, schema, schema)
    # elements are also published without their empty attributes (the API leaves them out)
    for e in doc.elements:
        _validate(e.model_dump(mode="json", exclude_none=True), schema["$defs"]["Element"], schema)
    ids = [e.id for e in doc.elements]
    assert len(ids) == len(set(ids)), "element ids are unique"
    known = set(ids)
    md = doc.markdown
    for e in doc.elements:
        assert e.parent is None or e.parent in known, f"{e.id}: parent {e.parent}"
        if e.box:
            assert e.box[0] <= e.box[2] and e.box[1] <= e.box[3], e.id
        if e.offsets:
            s, t = e.offsets
            assert 0 <= s <= t <= len(md), e.id
            if e.kind in ("line", "table", "barcode"):
                assert md[s:t] == e.text, (e.id, md[s:t], e.text)
            elif e.kind == "cell":
                assert md[s:t] == _esc(e.text), (e.id, md[s:t], e.text)
            elif e.kind == "word":
                assert md[s:t] in (e.text, _esc(e.text)), (e.id, md[s:t], e.text)
    for p in doc.pages:
        assert md[p.offsets[0]:].startswith(f"<!-- page {p.number} -->")
    for f in doc.fields:
        assert set(f.evidence) <= known, f"{f.path}: evidence {f.evidence}"
    return out


def doc_of(page: Page, fields=(), steps=()) -> DocumentResult:
    d = DocumentResult(documentId="d", pages=[page], fields=list(fields),
                       provenance={"steps": [ProvenanceStep(stage="digitize", providerId="tesseract"), *steps]})
    d.rebuild_text()
    return d


def words_line(texts, x, y, h=0.02, cw=0.012):
    """Words laid out left to right from (x, y), and the line over them."""
    words, cx = [], x
    for t in texts:
        words.append(Word(text=t, bbox=BBox(x=cx, y=y, w=cw * len(t), h=h), confidence=0.9))
        cx += cw * (len(t) + 1)
    return words, Line(text=" ".join(texts), bbox=BBox(x=x, y=y, w=cx - x - cw, h=h), confidence=0.9)


def page_with(lines_words, **extra) -> Page:
    words, lines = [], []
    for ws, l in lines_words:
        l.wordIndexes = list(range(len(words), len(words) + len(ws)))
        words += ws
        lines.append(l)
    return Page(pageNumber=1, width=1000, height=1400, words=words, lines=lines, **extra)


# ------------------------------------------------------------------ every engine's sample output
def _engine_docs():
    azure = load_option("tier2_cloud/azure_di/provider.py").map_azure(fixture_json("azure_layout.json"), "az")
    tx = load_option("tier2_cloud/aws_textract/provider.py")
    textract = DocumentResult(documentId="tx", pages=[tx.map_textract_page(
        fixture_json("textract_blocks.json")["Blocks"], 1, 1000, 2000)])
    textract.rebuild_text()
    docai = load_option("tier2_cloud/google_docai/provider.py").map_docai(fixture_json("docai_document.json"), "ga")
    abbyy = DocumentResult(documentId="ab", pages=[load_option("tier2_cloud/abbyy_cloud/provider.py").map_abbyy_words(
        [{"text": "Total 5", "left": 10, "top": 20, "right": 110, "bottom": 40, "confidence": 80}], 1, 1000, 1000)])
    abbyy.rebuild_text()
    return {"azure-di": azure, "aws-textract": textract, "google-docai": docai, "abbyy": abbyy}


@pytest.mark.parametrize("engine", ["azure-di", "aws-textract", "google-docai", "abbyy"])
def test_every_engine_sample_converts_and_validates(engine):
    d = _engine_docs()[engine]
    v2 = to_v2(d)
    assert_v2(v2)
    assert v2.schemaVersion == "2.0" and v2.documentId == d.documentId
    kinds = {e.kind for e in v2.elements}
    assert "line" in kinds
    lines = [e for e in v2.elements if e.kind == "line"]
    assert [e.text for e in lines] == [l.text for p in d.pages for l in p.lines]
    assert [e.id for e in lines][:2] == [f"p{d.pages[0].pageNumber}.l0", f"p{d.pages[0].pageNumber}.l1"][:len(lines)]


def test_azure_sample_has_title_table_and_key_values():
    v2 = to_v2(_engine_docs()["azure-di"])
    by_kind = {}
    for e in v2.elements:
        by_kind.setdefault(e.kind, []).append(e)
    assert by_kind["block"][0].blockType == "title" and "# " in v2.markdown
    assert by_kind["table"][0].rows == 2 and "| Item | Amount |" in v2.markdown
    assert [c.id for c in by_kind["cell"]][:2] == ["p1.t0.r0c0", "p1.t0.r0c1"]
    kv = by_kind["key_value"][0]
    assert kv.key == "Total:" and kv.value == "115.00" and kv.keyBox and kv.valueBox


@needs_tesseract
def test_tesseract_and_text_layer_output_convert(samples):
    from PIL import Image
    from docauto.provider import Capability, ProviderContext, RecognizeRequest
    mod = load_option("tier1_opensource/tesseract/provider.py")
    prov = mod.TesseractProvider()
    prov.info = type("I", (), {"id": "tesseract"})()
    prov.init(ProviderContext(config={}, credentials={}))
    img = Image.open(samples / "screen.png").convert("RGB")
    d = prov.recognize(RecognizeRequest("d", [img], ["en"], [Capability.SCREEN_OCR]))
    v2 = to_v2(d)
    assert_v2(v2)
    words = [e for e in v2.elements if e.kind == "word"]
    assert words and sum(1 for w in words if w.offsets) >= 0.9 * len(words)   # nearly every word is cited


# ------------------------------------------------------------------ ids, offsets, tables, blocks, codes
def test_ids_are_stable_across_reads():
    d = _engine_docs()["azure-di"]
    a = [e.id for e in to_v2(d).elements]
    b = [e.id for e in to_v2(DocumentResult.model_validate_json(d.model_dump_json())).elements]
    assert a == b


def test_table_takes_the_place_of_its_lines_and_words_point_into_cells():
    head = words_line(["Invoice", "INV-7"], 0.1, 0.1)
    row1 = words_line(["Item", "Amount"], 0.1, 0.3)
    row2 = words_line(["Paper", "600.00"], 0.1, 0.33)
    tail = words_line(["Total:", "600.00"], 0.1, 0.5)
    cells = [Cell(row=0, col=0, text="Item", isHeader=True, bbox=BBox(x=0.1, y=0.3, w=0.05, h=0.02)),
             Cell(row=0, col=1, text="Amount", isHeader=True, bbox=BBox(x=0.16, y=0.3, w=0.08, h=0.02)),
             Cell(row=1, col=0, text="Paper", bbox=BBox(x=0.1, y=0.33, w=0.06, h=0.02)),
             Cell(row=1, col=1, text="600.00", bbox=BBox(x=0.172, y=0.33, w=0.08, h=0.02))]
    table = Table(rows=2, cols=2, cells=cells, bbox=BBox(x=0.09, y=0.29, w=0.3, h=0.07))
    p = page_with([head, row1, row2, tail], tables=[table])
    v2 = to_v2(doc_of(p))
    assert_v2(v2)
    md = v2.markdown
    assert md == ("<!-- page 1 -->\n\nInvoice INV-7\n\n| Item | Amount |\n| --- | --- |\n| Paper | 600.00 |"
                  "\n\nTotal: 600.00")
    el = {e.id: e for e in v2.elements}
    assert el["p1.l1"].offsets is None and el["p1.l1"].parent == "p1.t0"     # rendered as the table
    assert el["p1.l3"].offsets is not None
    paper = next(e for e in v2.elements if e.kind == "word" and e.text == "Paper")
    assert md[paper.offsets[0]:paper.offsets[1]] == "Paper" and el["p1.t0.r1c0"].offsets[0] == paper.offsets[0]
    assert md.count("Paper") == 1


def test_a_table_does_not_swallow_lines_that_are_not_in_it():
    note = words_line(["Thank", "you"], 0.1, 0.31)
    cells = [Cell(row=0, col=0, text="Item"), Cell(row=0, col=1, text="Amount")]
    table = Table(rows=1, cols=2, cells=cells, bbox=BBox(x=0.05, y=0.2, w=0.6, h=0.3))
    v2 = to_v2(doc_of(page_with([note], tables=[table])))
    assert_v2(v2)
    assert "Thank you" in v2.markdown and "| Item | Amount |" in v2.markdown


def test_title_block_is_a_heading_and_pipes_are_escaped_in_cells():
    title = words_line(["ACME", "Trading"], 0.1, 0.05)
    body = words_line(["Invoice", "INV-7"], 0.1, 0.1)
    p = page_with([title, body], blocks=[Block(type="title", text="ACME Trading", lineIndexes=[0]),
                                          Block(type="paragraph", text="Invoice INV-7", lineIndexes=[1])],
                  tables=[Table(rows=1, cols=1, cells=[Cell(row=0, col=0, text="a|b\nc")])])
    v2 = to_v2(doc_of(p))
    assert_v2(v2)
    assert v2.markdown.startswith("<!-- page 1 -->\n\n# ACME Trading\n\nInvoice INV-7")
    assert "| a\\|b c |" in v2.markdown
    el = {e.id: e for e in v2.elements}
    assert el["p1.l0"].parent == "p1.b0" and el["p1.b0"].blockType == "title"


def test_qr_code_is_an_element_and_evidence_for_what_it_confirmed():
    line = words_line(["Total:", "1,150.00"], 0.1, 0.5)
    code = Barcode(type="qr", text="AQVBQ01FIExMQw==", bbox=BBox(x=0.7, y=0.05, w=0.15, h=0.1))
    total = ExtractedField(name="total", type="currency", value=1150.0, page=1, providerId="builtin-rules",
                           bbox=BBox(x=0.7, y=0.05, w=0.15, h=0.1), grounded=True, groundedBy="qr")
    v2 = to_v2(doc_of(page_with([line], barcodes=[code]), [total]))
    assert_v2(v2)
    assert "QR code: AQVBQ01FIExMQw==" in v2.markdown
    assert v2.fields[0].evidence == ["p1.code0"] and v2.fields[0].groundedBy == "qr"


# ------------------------------------------------------------------ fields: evidence, inferred, confidence, checks
def test_evidence_points_at_the_words_of_the_value():
    l0 = words_line(["Invoice", "Number:", "INV-7"], 0.1, 0.1)
    l1 = words_line(["Total:", "1,150.00"], 0.1, 0.3)
    inv_word = l0[0][2]
    fields = [ExtractedField(name="invoice_number", value="INV-7", page=1, bbox=inv_word.bbox, confidence=0.9,
                             providerId="builtin-rules", grounded=True, groundedBy="ocr"),
              ExtractedField(name="total", type="currency", value=1150.0, page=1, bbox=l1[0][1].bbox,
                             confidence=0.8, providerId="builtin-rules", grounded=True, groundedBy="ocr"),
              ExtractedField(name="supplier", value=None, confidence=0.0, providerId="builtin-rules")]
    steps = [ProvenanceStep(stage="extract", providerId="builtin-rules", providerVersion="1.0.0", durationMs=5)]
    v2 = to_v2(doc_of(page_with([l0, l1]), fields, steps))
    assert_v2(v2)
    f = {x.path: x for x in v2.fields}
    assert f["invoice_number"].evidence == ["p1.w2"]
    assert f["total"].evidence == ["p1.w4"]
    assert f["supplier"].evidence == [] and f["supplier"].value is None
    assert f["total"].provenance.plugin == "builtin-rules" and f["total"].provenance.pluginVersion == "1.0.0"
    for e in f["invoice_number"].evidence:
        w = next(x for x in v2.elements if x.id == e)
        assert v2.markdown[w.offsets[0]:w.offsets[1]] == "INV-7"


def test_ai_cited_lines_become_evidence():
    """An AI engine cites line ids (p1.l0); its value's box is those lines, so the evidence is their words."""
    mod = load_option("tier3_ai/llm_openai_compatible/provider.py")
    l0 = words_line(["Invoice", "Number:", "INV-7"], 0.1, 0.1)
    l1 = words_line(["Total:", "1,150.00"], 0.1, 0.3)
    d = doc_of(page_with([l0, l1]))
    schema = FieldSchema(name="Invoice", fields=[FieldDef(name="invoice_number"), FieldDef(name="total", type="currency")])
    _, index = mod.build_prompt(d, schema)
    d.fields = mod.parse_llm_fields(json.dumps({"fields": {
        "invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.9},
        "total": {"value": "1150.00", "lines": [["p1.l1"]], "confidence": 0.9}}}), schema, index, d, "llm-local")
    d.provenance.steps.append(ProvenanceStep(stage="extract", providerId="llm-local", model="gpt-oss:20b"))
    v2 = to_v2(d, schema)
    assert_v2(v2)
    f = {x.path: x for x in v2.fields}
    assert f["invoice_number"].evidence == ["p1.w0", "p1.w1", "p1.w2"]
    assert f["total"].evidence == ["p1.w3", "p1.w4"]
    assert f["total"].provenance.model == "gpt-oss:20b"
    assert all(e.split(".")[1].startswith("w") for e in f["total"].evidence)


def test_inferred_values_and_checks_and_review_confidence():
    l0 = words_line(["Due", "15/10/2026"], 0.1, 0.1)
    fields = [ExtractedField(name="overdue", type="boolean", value=True, confidence=0.8, providerId="llm-cloud"),
              ExtractedField(name="po_number", value="PO-1", confidence=0.4, providerId="llm-cloud", page=1,
                             bbox=l0[0][1].bbox, corrected=True, originalValue="P0-1", readConfidence=0.4,
                             validation={"passed": False, "errors": ["value not found in OCR text (possible "
                                                                     "hallucination)", "does not match pattern"]})]
    schema = FieldSchema(name="Bill", fields=[FieldDef(name="overdue", type="boolean", method="infer"),
                                              FieldDef(name="po_number", label="PO number")])
    fields[1].confidence = 1.0
    v2 = to_v2(doc_of(page_with([l0]), fields), schema, "bill", "Bill", "3")
    assert_v2(v2)
    f = {x.path: x for x in v2.fields}
    assert f["overdue"].inferred and f["overdue"].evidence == []
    assert not f["po_number"].inferred and f["po_number"].label == "PO number"
    assert [c.check for c in f["po_number"].checks] == ["on_page", "pattern"]
    assert f["po_number"].confidence.value == 1.0 and f["po_number"].confidence.read == 0.4
    assert f["po_number"].confidence.calibrated is None
    assert f["po_number"].corrected and f["po_number"].originalValue == "P0-1"
    assert (v2.type, v2.typeName, v2.typeVersion) == ("bill", "Bill", "3")


def test_table_field_has_a_path_and_evidence_per_cell():
    r = words_line(["Paper", "600.00"], 0.1, 0.33)
    p = page_with([r])
    w_paper, w_amount = p.words
    fld = ExtractedField(name="line_items", type="table", value=[{"description": "Paper", "amount": 600.0}],
                         providerId="builtin-rules",
                         rowLocations=[RowLocation(row=0, page=1, bbox=p.lines[0].bbox, grounded=True, cells={
                             "description": Location(page=1, bbox=w_paper.bbox, grounded=True),
                             "amount": Location(page=1, bbox=w_amount.bbox, grounded=True)})])
    schema = FieldSchema(name="Invoice", fields=[FieldDef(name="line_items", type="table", columns=[
        FieldDef(name="description"), FieldDef(name="amount", type="currency")])])
    v2 = to_v2(doc_of(p, [fld]), schema)
    assert_v2(v2)
    f = {x.path: x for x in v2.fields}
    assert f["line_items"].evidence == ["p1.w0", "p1.w1"]
    assert f["line_items[0].description"].evidence == ["p1.w0"] and f["line_items[0].amount"].evidence == ["p1.w1"]
    assert f["line_items[0].amount"].type == "currency" and f["line_items[0].amount"].value == 600.0


# ------------------------------------------------------------------ a document type's values as JSON Schema
def test_values_schema_of_a_type():
    schema = FieldSchema.model_validate_json((SAMPLES / "invoice_schema.json").read_text(encoding="utf-8"))
    s = values_json_schema(schema, "supplier-invoice")
    assert s["required"] == ["invoice_number", "invoice_date", "subtotal", "total"]
    assert s["properties"]["invoice_date"] == {"title": "Invoice Date / تاريخ الفاتورة", "type": ["string", "null"],
                                               "format": "date", "x-docflow": {"type": "date", "method": "extract",
                                                                               "required": True, "format": "%d/%m/%Y"}}
    assert s["properties"]["total"]["type"] == ["number", "null"]
    assert s["properties"]["invoice_number"]["pattern"] == "INV-\\d{4}-\\d+"
    good = {"invoice_number": "INV-2026-0042", "invoice_date": "2026-10-15", "subtotal": 10000.0, "total": 11500.0,
            "supplier_vat": None}
    _validate(good, s, s)
    with pytest.raises(AssertionError):
        _validate({**good, "total": "a lot"}, s, s)
    t = values_json_schema(FieldSchema(name="T", fields=[
        FieldDef(name="kind", type="enum", enumValues=["A", "B"]),
        FieldDef(name="tags", type="multienum", enumValues=["x"], allowOther=True),
        FieldDef(name="rows", type="table", columns=[FieldDef(name="qty", type="number")]),
        FieldDef(name="code", regex="(?i)^ab")]))
    assert t["properties"]["kind"]["enum"] == ["A", "B", None]
    assert "enum" not in t["properties"]["tags"]["items"]
    assert t["properties"]["rows"]["items"]["properties"]["qty"]["type"] == ["number", "null"]
    assert "x-pattern" in t["properties"]["code"] and "pattern" not in t["properties"]["code"]


# ------------------------------------------------------------------ API v2
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DOCAUTO_FOLDER_WATCHER", "false")
    monkeypatch.delenv("DOCAUTO_API_TOKEN", raising=False)
    import docauto.api.app as appmod
    from docauto.pipeline import DocumentService
    appmod.set_service(DocumentService(make_config()))
    return TestClient(appmod.app)


def _pdf(lines):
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


INVOICE = ["ACME Trading Co. LLC", "Tax Invoice", "Invoice Number: INV-2026-0042", "Invoice Date: 15/10/2026",
           "Supplier VAT No: 300123456700003", "Subtotal: 10,000.00", "VAT 15%: 1,500.00", "Total: 11,500.00 SAR"]


def test_api_v2_document_with_a_v1_schema(client):
    schema = json.loads((SAMPLES / "invoice_schema.json").read_text(encoding="utf-8"))
    assert client.post(f"{V1}/schemas", json=schema).status_code == 200
    r = client.post(f"{V1}/documents?wait=true", files={"file": ("inv.pdf", _pdf(INVOICE), "application/pdf")},
                    data={"options": json.dumps({"schemaId": "supplier-invoice"})})
    doc_id = r.json()["documentId"]
    v1_before = client.get(f"{V1}/documents/{doc_id}/result").json()

    body = client.get(f"{V2}/documents/{doc_id}").json()
    assert body["schemaVersion"] == "2.0" and "elements" not in body and "markdown" not in body
    assert body["type"] == "supplier-invoice" and body["typeName"] == "Supplier Invoice"
    full = client.get(f"{V2}/documents/{doc_id}", params={"include": "elements,markdown"}).json()
    s = client.get(f"{V2}/schemas/document").json()
    _validate(full, s, s)
    els = {e["id"]: e for e in full["elements"]}
    inv = next(f for f in full["fields"] if f["path"] == "invoice_number")
    assert inv["value"] == "INV-2026-0042" and inv["evidence"]
    cited = " ".join(els[e]["text"] for e in inv["evidence"])
    assert "INV-2026-0042" in cited
    w = els[inv["evidence"][0]]
    assert full["markdown"][w["offsets"][0]:w["offsets"][1]] == w["text"]
    lines_only = client.get(f"{V2}/documents/{doc_id}", params=[("include", "elements"), ("kinds", "line")]).json()
    assert {e["kind"] for e in lines_only["elements"]} == {"line"}
    assert client.get(f"{V1}/documents/{doc_id}/result").json() == v1_before      # v1 unchanged by reading v2

    assert client.get(f"{V2}/types/supplier-invoice/schema").json()["title"] == "Supplier Invoice"


def test_api_v2_document_of_a_docflow_type(client):
    DF = f"{V1}/df"
    flows = client.get(f"{DF}/flows").json()
    inbox = next(f for f in flows if f.get("isInbox"))
    r = client.post(f"{DF}/flows/{inbox['id']}/documents", params={"wait": "true"},
                    files=[("files", ("inv.pdf", _pdf(INVOICE), "application/pdf"))])
    doc_id = r.json()["documents"][0]["documentId"]
    meta = client.get(f"{DF}/documents/{doc_id}").json()
    if meta.get("children"):            # the inbox may file the page as a part of the upload
        doc_id = meta["children"][0]["id"]
        meta = client.get(f"{DF}/documents/{doc_id}").json()
    body = client.get(f"{V2}/documents/{doc_id}").json()
    assert body["type"] == meta["doctype_id"] == "invoice" and body["typeVersion"]
    total = next(f for f in body["fields"] if f["path"] == "total")
    assert total["value"] == 11500.0 and total["evidence"] and total["provenance"]["plugin"]
    t = client.get(f"{V2}/types/invoice/schema").json()
    assert t["x-docflow"]["type"] == "invoice" and "total" in t["properties"]


def test_api_v2_errors(client):
    assert client.get(f"{V2}/documents/nope").status_code == 404
    assert client.get(f"{V2}/types/nope/schema").status_code == 404
    r = client.post(f"{V1}/documents?wait=true", files={"file": ("a.pdf", _pdf(["Hello"]), "application/pdf")})
    doc_id = r.json()["documentId"]
    assert client.get(f"{V2}/documents/{doc_id}", params={"include": "everything"}).status_code == 400
    assert client.get(f"{V2}/documents/{doc_id}", params={"include": "elements", "kinds": "line,shape"}).status_code == 400
    assert client.get(f"{V2}/documents/{doc_id}", params={"include": "markdown"}).json()["markdown"].endswith("Hello")
