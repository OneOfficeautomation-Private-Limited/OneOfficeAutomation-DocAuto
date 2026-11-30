"""Plug-in contract 2.0 (4.0, ADR-003, ARC-2 and ARC-10): every manifest is a valid contract 2.0 manifest, and every
plug-in of each kind keeps its contract on a sample - readers give a valid model v2 document, extractors read every
field of a fixed document, classifiers give parts within the file's pages. A new plug-in without a sample here fails
the build, so the contract cannot break unnoticed. Plug-ins that run as their own service (runtime http) are called
through /health and /read; one that is down is the only one marked unavailable."""
import json
import shutil
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import ROOT, SAMPLES, fixture_json, load_option, make_config
from docauto.document_v2 import from_v2, to_v2
from docauto.models import BBox, DocumentResult, FieldDef, FieldSchema, Line, Page, Word
from docauto.provider import (CONTRACT_VERSION, PLUGIN_KINDS, Capability, ExtractRequest, ProviderContext,
                              ProviderInfo, RecognizeRequest, Segment)
from docauto.registry import ProviderRegistry, check_manifest
from test_document_v2 import assert_v2

MANIFESTS = sorted((ROOT / "options").glob("*/*/manifest.json"))


def manifest(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def plugin_ids(kind: str) -> set[str]:
    ids = {manifest(p)["id"] for p in MANIFESTS if manifest(p)["kind"] == kind}
    return ids | {"reader": {"pdf-text", "text-files"}, "extractor": {"builtin-rules"}}.get(kind, set())


# ------------------------------------------------------------------ manifests
@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.parent.name)
def test_every_manifest_is_contract_2(path):
    m = manifest(path)
    check_manifest(m)                            # raises with what is wrong
    assert m["contractVersion"] == CONTRACT_VERSION and m["kind"] in PLUGIN_KINDS
    assert m["offline"] == m["runsLocally"]
    assert ("entrypoint" in m) if m["runtime"] == "inprocess" else (m["runtime"] == "http" and m["endpoint"])
    assert m["inputs"] and m["outputs"] and m["costUnit"] == "page" and m["license"]
    assert "creditCostPerPage" not in m and "supportedMimeTypes" not in m      # replaced, not duplicated
    for name, prop in m["configSchema"]["properties"].items():
        assert prop.get("type") in ("string", "number", "integer", "boolean", "array", "object"), name


def test_a_broken_manifest_says_what_is_wrong():
    with pytest.raises(ValueError, match="kind must be one of.*runtime must be one of.*configSchema"):
        check_manifest({"contractVersion": "2.0", "id": "x", "kind": "ocr", "runtime": "docker", "offline": True,
                        "inputs": [], "outputs": [], "configSchema": {"a": 1}, "costUnit": "page", "license": "MIT"})


def test_contract_1_manifests_still_load(tmp_path):
    folder = tmp_path / "options" / "tier1_opensource" / "old_reader"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({
        "id": "old-reader", "kind": "ocr", "entrypoint": "Old", "capabilities": ["ocr_printed"], "runsLocally": True,
        "creditCostPerPage": {"ocr_printed": 2}, "supportedMimeTypes": ["image/png"], "license": "MIT"}))
    (folder / "provider.py").write_text(
        "from docauto.provider import OcrProvider\nclass Old(OcrProvider):\n    pass\n")
    reg = ProviderRegistry({"options_dir": str(tmp_path / "options"), "option_packs": {"tier1_opensource": True}})
    reg.discover()
    p = reg.get("old-reader")
    assert p.available and p.info.kind == "ocr" and p.info.pluginKind == "reader"
    assert p.info.contractVersion == "1.0" and p.info.offline is True and p.info.inputs == ["image/png"]
    assert p.info.outputs == ["application/vnd.oneoffice.document+json"] and p.info.cost([]) == 2


def test_the_built_in_plug_ins_have_the_contract_fields():
    from docauto.builtin import PDF_TEXT_INFO
    from docauto.extraction import RULES_INFO
    assert (PDF_TEXT_INFO.pluginKind, PDF_TEXT_INFO.contractVersion, PDF_TEXT_INFO.offline) == ("reader", "2.0", True)
    assert PDF_TEXT_INFO.inputs == ["application/pdf"] and PDF_TEXT_INFO.license
    assert (RULES_INFO.pluginKind, RULES_INFO.outputs) == ("extractor", ["application/vnd.oneoffice.fields+json"])


# ------------------------------------------------------------------ readers: a file in, a valid model v2 document out
def _info(eid, kind="ocr"):
    return ProviderInfo(id=eid, displayName="", version="1", vendor="", tier=1, kind=kind,
                        capabilities=[Capability.OCR_PRINTED], languages=["*"], runsLocally=True)


def _tesseract():
    if shutil.which("tesseract") is None:
        pytest.skip("tesseract not installed")
    from PIL import Image
    mod = load_option("tier1_opensource/tesseract/provider.py")
    p = mod.TesseractProvider()
    p.info = _info("tesseract")
    p.init(ProviderContext(config={}, credentials={}))
    return p.recognize(RecognizeRequest("d", [Image.open(SAMPLES / "screen.png").convert("RGB")], ["en"]))


def _paddleocr():
    from PIL import Image
    mod = load_option("tier1_opensource/paddleocr/provider.py")
    p = mod.PaddleOcrProvider()
    p.info = _info("paddleocr")
    p.init(ProviderContext(config={}, credentials={}))
    p._lock = threading.Lock()

    class Engine:     # PaddleOCR 3.x answer shape
        def predict(self, arr):
            return [{"rec_polys": [[[100, 50], [500, 50], [500, 80], [100, 80]], [[100, 120], [420, 120], [420, 150], [100, 150]]],
                     "rec_texts": ["Invoice Number: INV-7", "Total: 1,150.00"], "rec_scores": [0.98, 0.95]}]

    p._engine = lambda lang: Engine()
    return p.recognize(RecognizeRequest("d", [Image.new("RGB", (1000, 1400), "white")], ["en"]))


def _pdf_text():
    from docauto.builtin import PdfTextProvider
    from docauto.preprocess import ingest
    data = (SAMPLES / "invoice_digital.pdf").read_bytes()
    p = PdfTextProvider()
    p.info = _info("pdf-text")
    p.init(ProviderContext(config={}, credentials={}))
    ing = ingest(data, "invoice_digital.pdf")
    return p.recognize(RecognizeRequest("d", ing.images, ["en"], source_bytes=data, mime_type="application/pdf"))


def _page_doc(page):
    d = DocumentResult(documentId="d", pages=[page])
    d.rebuild_text()
    return d


READERS = {
    "azure-di": lambda: load_option("tier2_cloud/azure_di/provider.py").map_azure(fixture_json("azure_layout.json"), "d"),
    "aws-textract": lambda: _page_doc(load_option("tier2_cloud/aws_textract/provider.py").map_textract_page(
        fixture_json("textract_blocks.json")["Blocks"], 1, 1000, 2000)),
    "google-docai": lambda: load_option("tier2_cloud/google_docai/provider.py").map_docai(
        fixture_json("docai_document.json"), "d"),
    "abbyy": lambda: _page_doc(load_option("tier2_cloud/abbyy_cloud/provider.py").map_abbyy_words(
        [{"text": "Total 5", "left": 10, "top": 20, "right": 110, "bottom": 40, "confidence": 80}], 1, 1000, 1000)),
    "tesseract": _tesseract,
    "paddleocr": _paddleocr,
    "pdf-text": _pdf_text,
    "text-files": lambda: _text_files(),
    "docling": lambda: _docling(),
}


def _text_files():
    from docauto.textfiles import TEXT_FILES_INFO, TextFileReader, lay_out_text
    p = TextFileReader()
    p.info = TEXT_FILES_INFO
    p.init(ProviderContext(config={}, credentials={}))
    doc = p.recognize(RecognizeRequest("d", [], ["en"], source_bytes=b"Invoice Number: INV-7\nTotal: 1,150.00\n",
                                       mime_type="text/plain"))
    lay_out_text(doc)
    return doc


def _docling():
    """The Docling reader runs as a service: its answer (hosts/docling/mapping.py) through DocFlow's HTTP reader."""
    import importlib.util
    from unittest import mock
    from docauto.plugin_http import HttpReader
    from docauto.textfiles import lay_out_text
    spec = importlib.util.spec_from_file_location("docling_mapping", ROOT / "hosts" / "docling" / "mapping.py")
    mapping = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mapping)
    from test_file_documents import DOCLING_ITEMS
    answer = mapping.to_model_v2(DOCLING_ITEMS, "d")
    p = HttpReader()
    p.info = _info("docling")
    p.init(ProviderContext(config={"endpoint": "http://127.0.0.1:8087"}, credentials={}))
    with mock.patch("docauto.plugin_http.httpx.post", lambda *a, **k: httpx.Response(
            200, json=answer, request=httpx.Request("POST", "http://127.0.0.1:8087/read"))):
        doc = p.recognize(RecognizeRequest("d", [], ["en"], source_bytes=b"PK",
                                           mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document"))
    lay_out_text(doc)
    return doc


def test_every_reader_has_a_contract_sample():
    assert set(READERS) == plugin_ids("reader"), "add a sample for each new reader to READERS"


@pytest.mark.parametrize("rid", sorted(READERS))
def test_reader_gives_a_valid_model_v2_document(rid):
    doc = READERS[rid]()
    assert doc.pages and doc.text
    v2 = to_v2(doc)
    assert_v2(v2)
    assert [e for e in v2.elements if e.kind == "line"], "a reader gives lines"
    # and back: what a reader service answers in model v2 becomes the same document again (a text-only page is laid
    # out again, as the pipeline does)
    from docauto.textfiles import lay_out_text
    back = from_v2(v2)
    lay_out_text(back)
    again = to_v2(back)
    assert [(e.id, e.kind, e.text, e.parent) for e in again.elements] == [(e.id, e.kind, e.text, e.parent)
                                                                         for e in v2.elements]
    for a, b in zip(again.elements, v2.elements):
        assert (a.box is None) == (b.box is None) and (a.box is None or max(abs(x - y) for x, y in zip(a.box, b.box)) < 1e-5)
    assert again.markdown == v2.markdown


# ------------------------------------------------------------------ extractors: every field of a fixed document
SCHEMA = FieldSchema(name="Invoice", fields=[FieldDef(name="invoice_number"), FieldDef(name="total", type="currency")])
ANSWER = {"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.95},
                     "total": {"value": "1150.00", "lines": ["p1.l1"], "confidence": 0.9}}}


def fixed_document():
    words = [Word(text=t, bbox=BBox(x=x, y=y, w=0.1, h=0.02), confidence=0.95)
             for t, x, y in (("Invoice", 0.1, 0.1), ("Number:", 0.22, 0.1), ("INV-7", 0.34, 0.1),
                             ("Total:", 0.1, 0.3), ("1,150.00", 0.22, 0.3))]
    page = Page(pageNumber=1, width=1, height=1, words=words, lines=[
        Line(text="Invoice Number: INV-7", bbox=BBox(x=0.1, y=0.1, w=0.34, h=0.02), confidence=0.96, wordIndexes=[0, 1, 2]),
        Line(text="Total: 1,150.00", bbox=BBox(x=0.1, y=0.3, w=0.22, h=0.02), confidence=0.9, wordIndexes=[3, 4])])
    return _page_doc(page)


def _openai_compatible(eid):
    def run(monkeypatch):
        mod = load_option("tier3_ai/llm_openai_compatible/provider.py")
        monkeypatch.setattr(mod.httpx, "post", lambda url, json=None, headers=None, timeout=None: httpx.Response(
            200, json={"choices": [{"message": {"content": globals()["json"].dumps(ANSWER)}}]},
            request=httpx.Request("POST", url)))
        p = mod.LlmExtractionProvider()
        p.info = _info(eid, "extraction")
        p.init(ProviderContext(config={"baseUrl": "http://127.0.0.1:1/v1", "model": "m"}, credentials={}))
        return p
    return run


def _gemini(monkeypatch):
    import test_direct_ai_engines as t
    t.fake_post(monkeypatch, t.gemini, t.gemini_reply(ANSWER))
    return t.make(t.gemini, "GeminiProvider", "gemini", {"model": "gemini-2.5-flash"}, {"apiKey": "k"})


def _azure_openai(monkeypatch):
    import test_direct_ai_engines as t
    t.fake_post(monkeypatch, t.azure, {"choices": [{"message": {"content": json.dumps(ANSWER)}}]})
    return t.make(t.azure, "AzureOpenAIProvider", "azure-openai", {"endpoint": "https://a", "deployment": "d"},
                  {"apiKey": "k"})


def _bedrock(monkeypatch):
    import test_direct_ai_engines as t
    return t.bedrock_with(monkeypatch, t.FakeBedrock(ANSWER))


def _claude(monkeypatch):
    import test_claude_option as t
    return t.provider(t.FakeClient(ANSWER))


def _rules(monkeypatch):
    from docauto.extraction import RULES_INFO, RulesExtractor
    p = RulesExtractor()
    p.info = RULES_INFO
    p.init(ProviderContext(config={}, credentials={}))
    return p


def _ooa_ai(monkeypatch):
    import test_ai_gateway as t
    t.CommandCenter(monkeypatch, replies=[json.dumps(ANSWER)])
    return t.engine()


EXTRACTORS = {"llm-cloud": _openai_compatible("llm-cloud"), "llm-local": _openai_compatible("llm-local"),
              "gemini": _gemini, "azure-openai": _azure_openai, "bedrock": _bedrock, "claude": _claude,
              "builtin-rules": _rules, "ooa-ai": _ooa_ai}


def test_every_extractor_has_a_contract_sample():
    assert set(EXTRACTORS) == plugin_ids("extractor"), "add a sample for each new extractor to EXTRACTORS"


@pytest.mark.parametrize("eid", sorted(EXTRACTORS))
def test_extractor_reads_every_field_of_the_fixed_document(eid, monkeypatch):
    p = EXTRACTORS[eid](monkeypatch)
    doc = fixed_document()
    fields = p.extract(ExtractRequest(document=doc, schema=SCHEMA))
    by = {f.name: f for f in fields}
    assert sorted(by) == ["invoice_number", "total"] and len(fields) == 2     # each field once
    assert by["invoice_number"].value == "INV-7" and by["total"].value == 1150.0
    for f in fields:
        assert f.confidence is None or 0 <= f.confidence <= 1
    doc.fields = fields
    v2 = to_v2(doc, SCHEMA)
    assert_v2(v2)
    assert {f.path: f.evidence for f in v2.fields}["invoice_number"]            # the value points at its words


# ------------------------------------------------------------------ classifiers: parts within the file's pages
def _azure_cu(monkeypatch):
    import test_cloud_split as t
    t.FakeAzure.calls, t.FakeAzure.analyzers = [], set()
    monkeypatch.setattr(t.azure.httpx, "Client", t.FakeAzure)
    return t.make(t.azure, "AzureContentUnderstandingProvider", "azure-content-understanding",
                  {"endpoint": "https://acme.services.ai.azure.com/"}, {"apiKey": "k"})


def _google_split(monkeypatch):
    import test_cloud_split as t
    p = t.make(t.google, "GoogleSplitProvider", "google-docai-split", {"projectId": "p", "location": "eu", "processorId": "a"}, {})
    monkeypatch.setattr(p, "_process", lambda data, mime: {"entities": [
        {"type": "invoice", "confidence": 0.97, "pageAnchor": {"pageRefs": [{}, {"page": "1"}]}},
        {"type": "purchase_order", "confidence": 0.9, "pageAnchor": {"pageRefs": [{"page": "2"}]}}]})
    return p


def _aws_bda(monkeypatch):
    import test_cloud_split as t
    reply = {"outputSegments": [
        {"customOutputStatus": "MATCH", "customOutput": json.dumps({
            "matched_blueprint": {"arn": "a", "name": "Invoice", "confidence": 0.96}, "split_document": {"page_indices": [0, 1]}})},
        {"customOutputStatus": "NO_MATCH", "standardOutput": json.dumps({"metadata": {"start_page_index": 2, "end_page_index": 3}})}]}
    return t.bda(monkeypatch, t.FakeBda(reply))


CLASSIFIERS = {"azure-content-understanding": _azure_cu, "google-docai-split": _google_split, "aws-bda": _aws_bda}


def test_every_classifier_has_a_contract_sample():
    assert set(CLASSIFIERS) == plugin_ids("classifier"), "add a sample for each new classifier to CLASSIFIERS"


@pytest.mark.parametrize("cid", sorted(CLASSIFIERS))
def test_classifier_gives_parts_within_the_files_pages(cid, monkeypatch):
    p = CLASSIFIERS[cid](monkeypatch)
    parts = p.split(b"%PDF-1.7", "application/pdf", 4, ["Invoice", "Purchase order"],
                    {"Invoice": "A bill from a supplier.", "Purchase order": "An order to a supplier."})
    assert parts and all(isinstance(s, Segment) for s in parts)
    pages = [n for s in parts for n in s.pages]
    assert all(1 <= n <= 4 for n in pages) and len(pages) == len(set(pages))       # inside the file, once each
    assert all(s.confidence is None or 0 <= s.confidence <= 1 for s in parts)


# ------------------------------------------------------------------ runtime http: a plug-in as its own service
class Host:
    """A reader service as the contract describes it; `down` makes it unreachable."""

    def __init__(self, monkeypatch, answer, down=False, status=200):
        import docauto.plugin_http as ph
        self.calls, self.answer, self.down, self.status = [], answer, down, status
        monkeypatch.setattr(ph.httpx, "get", self.get)
        monkeypatch.setattr(ph.httpx, "post", self.post)

    def get(self, url, headers=None, timeout=None):
        if self.down:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"ok": True, "name": "docling-serve", "version": "1.0"},
                              request=httpx.Request("GET", url))

    def post(self, url, data=None, files=None, headers=None, timeout=None):
        self.calls.append({"url": url, "data": data, "files": files, "headers": headers})
        if self.down:
            raise httpx.ConnectError("refused")
        if self.status >= 400:
            return httpx.Response(self.status, json={"error": {"code": "X", "message": "busy"}},
                                  request=httpx.Request("POST", url))
        return httpx.Response(200, json=self.answer, request=httpx.Request("POST", url))


def http_options(tmp_path, endpoint="http://reader-host:5001"):
    folder = tmp_path / "options" / "tier1_opensource" / "remote_reader"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({
        "id": "remote-reader", "displayName": "A reader service", "version": "1.0.0", "contractVersion": "2.0",
        "kind": "reader", "runtime": "http", "endpoint": endpoint, "capabilities": ["ocr_printed", "layout"],
        "languages": ["*"], "runsLocally": True, "offline": True, "costUnit": "page", "costPerUnit": {"ocr_printed": 0},
        "license": "MIT", "inputs": ["application/pdf", "image/png"],
        "outputs": ["application/vnd.oneoffice.document+json"],
        "configSchema": {"type": "object", "properties": {"endpoint": {"type": "string"}}}}))
    return {"options_dir": str(tmp_path / "options"), "option_packs": {"tier1_opensource": True}}


def test_a_reader_service_answers_in_model_v2(tmp_path, monkeypatch):
    from PIL import Image
    v2 = to_v2(READERS["azure-di"]())
    host = Host(monkeypatch, {"document": json.loads(v2.model_dump_json())})
    reg = ProviderRegistry(http_options(tmp_path))
    reg.discover()
    p = reg.get("remote-reader")
    assert not p.available and "not asked yet" in p.reason and not host.calls     # nothing asked at start
    assert reg.recheck_http() is True
    assert p.available and "docling-serve 1.0" in p.reason and p.info.runtime == "http"
    doc = p.instance.recognize(RecognizeRequest("doc-9", [Image.new("RGB", (20, 20), "white")], ["en", "ar"]))
    assert doc.documentId == "doc-9" and doc.pages[0].lines[0].text == "Invoice Number: INV-1"
    assert doc.pages[0].tables[0].to_matrix() == [["Item", "Amount"], ["A", "100.00"]]
    call = host.calls[0]
    assert call["url"] == "http://reader-host:5001/read" and call["data"]["languages"] == "en,ar"
    assert call["files"][0][0] == "pages" and call["files"][0][1][2] == "image/png"


def test_a_reader_service_may_answer_model_v1_and_gets_the_file_itself(tmp_path, monkeypatch):
    v1 = json.loads(READERS["abbyy"]().model_dump_json())
    host = Host(monkeypatch, v1)
    reg = ProviderRegistry(http_options(tmp_path))
    reg.discover()
    doc = reg.get("remote-reader").instance.recognize(RecognizeRequest(
        "doc-1", [], ["en"], source_bytes=b"%PDF-1.7", mime_type="application/pdf"))
    assert doc.text == "Total 5" and host.calls[0]["files"] == [("file", ("document", b"%PDF-1.7", "application/pdf"))]
    reg.get("remote-reader").instance.recognize(RecognizeRequest(
        "doc-2", [], ["en"], source_bytes=b"PK", mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document"))
    assert host.calls[1]["files"][0][1][0] == "document.docx"           # the service tells the type by the name


def test_a_service_that_is_down_marks_only_its_plug_in_unavailable(tmp_path, monkeypatch):
    Host(monkeypatch, {}, down=True)
    cfg = http_options(tmp_path)
    reg = ProviderRegistry(cfg)
    reg.discover()
    assert reg.recheck_http() is False
    p = reg.get("remote-reader")
    assert not p.available and "does not answer" in p.reason
    from docauto.builtin import PDF_TEXT_INFO, PdfTextProvider
    reg.register(PdfTextProvider(), PDF_TEXT_INFO)
    assert [x.info.id for x in reg.available()] == ["pdf-text"]


@pytest.mark.parametrize("status,error", [(401, "AuthFailed"), (429, "RateLimited"), (500, "ProviderError")])
def test_a_reader_service_error_is_mapped(tmp_path, monkeypatch, status, error):
    import docauto.errors as errors
    Host(monkeypatch, {}, status=status)
    reg = ProviderRegistry(http_options(tmp_path))
    reg.discover()
    with pytest.raises(getattr(errors, error), match="busy"):
        reg.get("remote-reader").instance.recognize(RecognizeRequest("d", [], ["en"], source_bytes=b"x"))


def test_runtime_http_is_for_readers_so_far(tmp_path):
    cfg = http_options(tmp_path)
    path = Path(cfg["options_dir"]) / "tier1_opensource" / "remote_reader" / "manifest.json"
    m = json.loads(path.read_text())
    path.write_text(json.dumps({**m, "kind": "extractor"}))
    reg = ProviderRegistry(cfg)
    reg.discover()
    p = reg.get("remote-reader")
    assert not p.available and "runtime http is for reader plug-ins so far" in p.reason


# ------------------------------------------------------------------ GET /api/docs/v2/plugins
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DOCAUTO_FOLDER_WATCHER", "false")
    monkeypatch.delenv("DOCAUTO_API_TOKEN", raising=False)
    import docauto.api.app as appmod
    from docauto.pipeline import DocumentService
    appmod.set_service(DocumentService(make_config()))
    return TestClient(appmod.app)


def test_the_plug_in_list(client):
    body = client.get("/api/docs/v2/plugins").json()
    assert body["contractVersion"] == "2.0" and body["kinds"] == list(PLUGIN_KINDS)
    by = {p["id"]: p for p in body["plugins"]}
    assert set(by) >= plugin_ids("reader") | plugin_ids("extractor") | plugin_ids("classifier")
    assert by["tesseract"]["kind"] == "reader" and by["tesseract"]["engineKind"] == "ocr" and by["tesseract"]["offline"]
    assert by["azure-di"]["offline"] is False and by["azure-di"]["costPerUnit"]["layout"] == 5
    assert by["llm-local"]["configSchema"]["properties"]["reasoningEffort"]["enum"][1] == "off"
    assert by["builtin-rules"]["kind"] == "extractor" and by["pdf-text"]["license"]
    # 4.0, the console's plug-in list: a service's address and notes, when it was checked, who masks personal data
    assert by["docling"]["runtime"] == "http" and by["docling"]["endpoint"].startswith("http")
    assert "docling-host" in by["docling"]["notes"]
    assert by["tesseract"]["endpoint"] is None and by["tesseract"]["checkedAt"].endswith("Z")
    assert by["ooa-ai"]["masksPersonalData"] is True and by["tesseract"]["masksPersonalData"] is False
    kinds = [p["kind"] for p in body["plugins"]]
    assert kinds == sorted(kinds, key=PLUGIN_KINDS.index)                       # readers, then classifiers...
    readers = client.get("/api/docs/v2/plugins", params={"kind": "reader"}).json()["plugins"]
    assert readers and {p["kind"] for p in readers} == {"reader"}
    assert client.get("/api/docs/v2/plugins", params={"kind": "ocr"}).status_code == 400
    v1 = {p["id"]: p for p in client.get("/api/docs/v1/providers").json()["providers"]}
    assert v1["tesseract"]["kind"] == "ocr" and v1["claude"]["kind"] == "extraction"      # API v1 as before
