"""Safe intake (4.1, ING-4): every file is looked at before it is read. Too large is refused; programs, files that are
not what their name says, macros, archive bombs and archives inside, PDFs with a password or JavaScript and antivirus
hits are held in quarantine until a person releases or deletes them; the same file twice in a process goes to review."""
import io
import sys
import zipfile

import pytest
from fastapi.testclient import TestClient

from conftest import make_config
from docauto import intake_guard

V1 = "/api/docs/v1"
DF = f"{V1}/df"
S = intake_guard.settings({})


def pdf(lines=("Invoice Number: INV-1", "Total: 10.00"), encrypt=None):
    pytest.importorskip("reportlab")
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, encrypt=encrypt)
    y = 800
    for t in lines:
        c.drawString(60, y, t)
        y -= 22
    c.showPage()
    c.save()
    return buf.getvalue()


def office(extra=(), types="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", f'<Types><Override ContentType="{types}"/></Types>')
        z.writestr("word/document.xml", "<w:document/>")
        for name, data in extra:
            z.writestr(name, data)
    return buf.getvalue()


def verdict(data, name, **over):
    return intake_guard.inspect(data, name, {**S, **over})


def test_clean_files_pass():
    assert verdict(pdf(), "inv.pdf").action == "ok"
    assert verdict(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100, "scan.png").action == "ok"
    assert verdict(office(), "letter.docx").action == "ok"
    assert verdict(b"Invoice;Total\nINV-1;10.00\n", "list.csv").action == "ok"


def test_too_large_is_refused_not_kept():
    v = verdict(pdf(), "inv.pdf", max_file_mb=0.0001)
    assert v.action == "refuse" and v.code == "too_large" and "limit" in v.message


@pytest.mark.parametrize("data,name,code,words", [
    (b"MZ\x90\x00" + b"\x00" * 200, "invoice.pdf", "executable", "Windows program"),
    (b"\x7fELF\x02\x01" + b"\x00" * 200, "scan.png", "executable", "Linux program"),
    (b"#!/bin/sh\nrm -rf /\n", "notes.txt", "executable", "script"),
    (b"\x89PNG\r\n\x1a\n" + b"\x00" * 50, "invoice.pdf", "type_mismatch", "it is image/png"),
    (b"just some bytes", "photo.jpg", "type_mismatch", "it is not one"),
    (b"%PDF-1.7 not really", "letter.docx", "type_mismatch", "not an Office file"),
    (b"plain text", "mail.msg", "type_mismatch", "not an Outlook message"),
    (b"a\x00b\x00c" * 10, "list.csv", "type_mismatch", "not text"),
])
def test_programs_and_files_that_are_not_what_their_name_says_are_held(data, name, code, words):
    v = verdict(data, name)
    assert (v.action, v.code) == ("quarantine", code) and words in v.message


def test_macros_archive_bombs_and_archives_inside_are_held():
    assert verdict(office([("word/vbaProject.bin", b"vba")]), "letter.docx").code == "macros"
    assert verdict(office(types="application/vnd.ms-word.document.macroEnabled.main+xml"), "letter.docx").code == "macros"
    assert verdict(office(), "letter.docm").code == "macros"
    assert verdict(office([("word/embeddings/payload.zip", b"PK")]), "letter.docx").code == "nested_archive"
    assert verdict(office([(f"word/media/{i}.png", b"x") for i in range(8)]), "letter.docx",
                   max_archive_entries=5).code == "archive_bomb"
    bomb = office([("word/media/big.bin", b"\x00" * (11 * 1024 * 1024))])
    v = verdict(bomb, "letter.docx")
    assert v.code == "archive_bomb" and "packed" in v.message
    assert verdict(b"PK\x03\x04 broken", "letter.docx").action == "ok"      # cannot be opened: reading it says so
    assert verdict(b"%PDF-1.4 not a whole PDF", "a.pdf").action == "ok"
    assert verdict(office(), "data.zip.docx").action == "ok"


def test_pdfs_with_a_password_or_javascript_are_held():
    pytest.importorskip("reportlab")
    from reportlab.lib.pdfencrypt import StandardEncryption
    v = verdict(pdf(encrypt=StandardEncryption("open-sesame", "owner", canPrint=1)), "locked.pdf")
    assert (v.action, v.code) == ("quarantine", "password")
    script = pdf() + b"\n% /OpenAction << /S /JavaScript /JS (app.alert(1)) >>\n"
    assert verdict(script, "form.pdf").code == "active_content"
    assert verdict(script, "form.pdf", pdf_javascript="allow").action == "ok"


def test_the_antivirus_command_decides(tmp_path):
    av = tmp_path / "fake_av.py"
    av.write_text("import sys\nd = open(sys.argv[1], 'rb').read()\n"
                  "if b'EICAR-TEST' in d:\n    print('FOUND: Test.EICAR'); sys.exit(1)\n", encoding="utf-8")
    cmd = f'"{sys.executable}" "{av}" {{file}}'
    assert verdict(pdf(), "inv.pdf", scan_command=cmd).action == "ok"
    v = verdict(pdf(("EICAR-TEST",)) + b"\n%EICAR-TEST\n", "inv.pdf", scan_command=cmd)
    assert (v.code, v.action) == ("malware", "quarantine") and "FOUND: Test.EICAR" in v.message
    v = verdict(pdf(), "inv.pdf", scan_command=str(tmp_path / "no-such-scanner.exe") + " {file}")
    assert v.code == "scan_failed"


# ---- through the API -------------------------------------------------------------------------------------------------

@pytest.fixture
def client():
    import docauto.api.app as appmod
    from docauto.pipeline import DocumentService
    appmod.set_service(DocumentService(make_config()))
    return TestClient(appmod.app)


def _inbox(c):
    return next(f for f in c.get(f"{DF}/flows").json() if f.get("isInbox"))["id"]


def _upload(c, flow, data, name):
    return c.post(f"{DF}/flows/{flow}/documents", params={"wait": "true"}, files=[("files", (name, data, "application/pdf"))])


def test_a_held_file_is_listed_then_released_or_deleted_by_a_person(client):
    c = client
    flow = _inbox(c)
    script = pdf(("Invoice Number: INV-77", "Total: 99.00")) + b"\n% /JavaScript\n"
    r = _upload(c, flow, script, "form.pdf")
    assert r.status_code == 422 and r.json()["code"] == "QUARANTINED" and r.json()["reason"] == "active_content"
    held = c.get(f"{DF}/quarantine").json()
    assert [h["fileName"] for h in held] == ["form.pdf"]
    item = held[0]
    assert item["reason"] == "active_content" and item["flowId"] == flow and item["status"] == "held"
    assert item["reasonText"] == "The PDF has JavaScript or starts a program" and item["size"] == len(script)

    out = c.post(f"{DF}/quarantine/{item['id']}/release", json={"reviewer": "admin"}).json()
    assert out["documentId"] and out["quarantine"]["status"] == "released" and out["quarantine"]["decidedBy"] == "admin"
    assert out["quarantine"]["documentId"] == out["documentId"]
    assert c.get(f"{DF}/quarantine").json() == []
    assert [h["status"] for h in c.get(f"{DF}/quarantine", params={"status": "all"}).json()] == ["released"]
    assert c.post(f"{DF}/quarantine/{item['id']}/release", json={}).status_code == 400     # once only

    _upload(c, flow, b"MZ\x90\x00" + b"\x00" * 64, "invoice.pdf")
    exe = c.get(f"{DF}/quarantine").json()[0]
    assert exe["reason"] == "executable"
    gone = c.delete(f"{DF}/quarantine/{exe['id']}").json()
    assert gone["status"] == "deleted"
    assert c.delete(f"{DF}/quarantine/{exe['id']}").status_code == 400
    assert c.get(f"{DF}/quarantine/nope").status_code == 404


def test_one_held_file_does_not_stop_the_others(client):
    c = client
    flow = _inbox(c)
    r = c.post(f"{DF}/flows/{flow}/documents", params={"wait": "true"}, files=[
        ("files", ("invoice.pdf", b"MZ\x90\x00" + b"\x00" * 64, "application/pdf")),
        ("files", ("good.pdf", pdf(), "application/pdf"))])
    assert r.status_code == 202
    held, good = r.json()["documents"]
    assert held["fileName"] == "invoice.pdf" and held["quarantined"]["reason"] == "executable"
    assert good["fileName"] == "good.pdf" and good["documentId"]


def test_the_api_answers_422_with_the_quarantine_item(client):
    r = client.post(f"{V1}/documents?wait=true", files={"file": ("invoice.pdf", b"MZ\x90\x00" + b"\x00" * 64, "application/pdf")})
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "QUARANTINED" and body["reason"] == "executable" and body["quarantineId"]
    assert "held in quarantine" in body["message"]
    item = client.get(f"{DF}/quarantine/{body['quarantineId']}").json()
    assert item["flowId"] is None and item["source"] == "api"


def test_a_dry_run_keeps_nothing_and_large_files_are_refused(client):
    c = client
    from docauto.api.app import service
    service().intake_settings["max_file_mb"] = 0.0001
    r = c.post(f"{V1}/documents?wait=true", files={"file": ("inv.pdf", pdf(), "application/pdf")})
    assert r.status_code == 400 and "limit" in r.json()["message"]
    assert c.get(f"{DF}/quarantine", params={"status": "all"}).json() == []


def test_the_same_file_twice_in_a_process_goes_to_review(client):
    c = client
    flow = _inbox(c)
    data = pdf(("ACME Trading", "Tax Invoice", "Invoice Number: INV-2026-0042", "Total: 11,500.00"))

    def doc_of(r):
        d = r.json()["documents"][0]["documentId"]
        meta = c.get(f"{DF}/documents/{d}").json()
        return c.get(f"{DF}/documents/{meta['children'][0]['id']}").json() if meta.get("children") else meta
    first = doc_of(_upload(c, flow, data, "a.pdf"))
    assert not any(f.get("type") == "duplicate_file" for f in first.get("flags") or [])
    second = doc_of(_upload(c, flow, data, "a-again.pdf"))
    same = [f for f in second.get("flags") or [] if f.get("type") == "duplicate_file"]
    assert same and "The same file came in before: a.pdf" in same[0]["message"]
    assert any(r["reason"] == "rule" and r["rule"] == "Same file" for r in second.get("reviewReasons") or [])
