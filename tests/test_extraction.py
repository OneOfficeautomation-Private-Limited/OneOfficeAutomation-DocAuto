"""Built-in rules extractor, coercion, safe rule evaluation, scoring."""
import pytest

from docauto.extraction import RULES_INFO, RulesExtractor, coerce, safe_eval
from docauto.models import BBox, DocumentResult, FieldDef, FieldSchema, KeyValue, Line, Page
from docauto.provider import ExtractRequest
from docauto.scoring import score


def doc_from_lines(*lines, conf=0.95, kvs=()):
    p = Page(pageNumber=1, width=100, height=100,
             lines=[Line(text=t, bbox=BBox(x=0, y=i / 20, w=0.5, h=0.04), confidence=conf) for i, t in enumerate(lines)],
             keyValuePairs=list(kvs))
    d = DocumentResult(documentId="d", pages=[p]); d.rebuild_text()
    return d


def extractor():
    e = RulesExtractor(); e.info = RULES_INFO
    return e


@pytest.mark.parametrize("raw,t,expected", [
    ("1,234.50 SAR", "currency", 1234.5), ("١٬٢٣٤", "number", None), ("12,5", "number", 12.5),
    ("15/10/2026", "date", "2026-10-15"), ("2026-01-31", "date", "2026-01-31"), ("نعم", "boolean", True),
    ("٣٠٠", "number", 300.0),
    # separators: OCR reading a comma as a dot, European style, 3-decimal Gulf currencies
    ("6.257.13", "currency", 6257.13), ("1.500,00", "currency", 1500.0), ("1,234,567", "number", 1234567.0),
    ("1.234.567", "number", 1234567.0), ("1,234.567 KWD", "currency", 1234.567), ("11,500", "currency", 11500.0),
])
def test_coerce(raw, t, expected):
    val, ok = coerce(raw, t)
    if expected is None:
        return
    assert ok and val == expected


def test_specific_label_wins_and_word_boundaries():
    d = doc_from_lines("Supplier VAT No: 300123456700003", "Subtotal: 100.00", "VAT 15%: 15.00", "Total: 115.00")
    s = FieldSchema(name="inv", fields=[FieldDef(name="vat_amount", type="currency", label="VAT 15%", aliases=["VAT"]),
                                        FieldDef(name="total", type="currency", label="Total"),
                                        FieldDef(name="subtotal", type="currency")])
    got = {f.name: f.value for f in extractor().extract(ExtractRequest(document=d, schema=s))}
    assert got == {"vat_amount": 15.0, "total": 115.0, "subtotal": 100.0}


def test_fuzzy_label_and_kv_priority():
    d = doc_from_lines("Subtota]: 10,000.00", kvs=[KeyValue(key="Invoice No", value="X-9", confidence=0.9)])
    s = FieldSchema(name="i", fields=[FieldDef(name="subtotal", type="currency"),
                                      FieldDef(name="invoice_no", label="Invoice No")])
    got = {f.name: f for f in extractor().extract(ExtractRequest(document=d, schema=s))}
    assert got["subtotal"].value == 10000.0
    assert got["invoice_no"].value == "X-9"


def test_value_on_next_line_and_arabic_label():
    d = doc_from_lines("الإجمالي", "1,150.00")
    s = FieldSchema(name="i", fields=[FieldDef(name="total", type="currency", label="Total / الإجمالي")])
    assert extractor().extract(ExtractRequest(document=d, schema=s))[0].value == 1150.0


def test_regex_field_split_by_ocr_space():
    d = doc_from_lines("Supplier VAT No: 35075291 7034233", "Qty 3 1500")
    s = FieldSchema(name="i", fields=[FieldDef(name="supplier_vat", label="Supplier VAT No", regex=r"3\d{14}")])
    assert extractor().extract(ExtractRequest(document=d, schema=s))[0].value == "350752917034233"


def test_exact_pattern_match_lifts_a_correct_id_over_the_threshold():
    # local OCR line confidence ~0.93 -> 0.9 x 0.93 = 0.837, just under 0.85 without corroboration
    d = doc_from_lines("Invoice Number: INV-2026-0042", "PO: PO-77", conf=0.93)
    s = FieldSchema(name="i", fields=[FieldDef(name="invoice_number", label="Invoice Number", regex=r"INV-\d{4}-\d+"),
                                      FieldDef(name="po", label="PO", regex=r"PO-\d{4}")])
    d.fields = extractor().extract(ExtractRequest(document=d, schema=s))
    score(d, s, 0.85, 0.5)
    f = {x.name: x for x in d.fields}
    assert f["invoice_number"].confidence >= 0.85 and f["invoice_number"].validation.passed
    assert "does not match pattern" in f["po"].validation.errors            # no boost for a pattern miss
    assert d.review.required and not any("invoice_number" in w for w in d.warnings)


def test_safe_eval_rules_and_rejects_code():
    v = {"subtotal": 100.0, "vat": 15.0, "total": 115.0, "items": [{"amount": 60.0}, {"amount": 40.0}]}
    assert safe_eval("abs(subtotal + vat - total) < 0.01", v)
    assert safe_eval("sum(items.amount) == subtotal", v)
    with pytest.raises(ValueError):
        safe_eval("__import__('os').system('echo hi')", v)


def test_scoring_review_and_corroboration():
    d = doc_from_lines("Subtotal: 100.00", "VAT: 15.00", "Total: 115.00")
    s = FieldSchema(name="i", fields=[FieldDef(name="subtotal", type="currency", required=True),
                                      FieldDef(name="vat", type="currency"),
                                      FieldDef(name="total", type="currency", required=True),
                                      FieldDef(name="po_number", required=True)],
                    validation=["abs(subtotal + vat - total) < 0.01"])
    d.fields = extractor().extract(ExtractRequest(document=d, schema=s))
    score(d, s, 0.85, 0.5)
    f = {x.name: x for x in d.fields}
    assert f["total"].confidence > 0.95           # corroborated by the passing rule
    assert "required field missing" in f["po_number"].validation.errors
    assert d.review.required and any("po_number" in w for w in d.warnings)


def test_classify_keywords():
    d = doc_from_lines("TAX INVOICE", "Invoice number 1", "Total due")
    c = extractor().classify(d, ["invoice", "bank statement"])
    assert c.label == "invoice"


def test_a_near_miss_word_in_a_company_name_is_not_a_label():
    """'Supplies' is one letter from the label 'Supplier': in the middle of 'Globex Supplies Ltd' it is a word of the
    name, so the supplier comes from the heading, not as 'Ltd' (found in the OOA platform's test lab, 14 Nov 2026)."""
    d = doc_from_lines("Globex Supplies Ltd", "TAX INVOICE", "Invoice Number: GX-7781", "Total: 2,300.00")
    s = FieldSchema(name="inv", fields=[FieldDef(name="supplier_name", type="string", label="Supplier", aliases=["Vendor"],
                                                 fallback="header_company")])
    f = {x.name: x for x in extractor().extract(ExtractRequest(document=d, schema=s))}
    assert f["supplier_name"].value == "Globex Supplies Ltd"


def test_a_near_miss_label_still_counts_at_the_start_of_a_line_or_before_a_colon():
    d = doc_from_lines("Suppliar ACME Trading LLC", "Invoice Numbr: INV-9")
    s = FieldSchema(name="inv", fields=[FieldDef(name="supplier_name", type="string", label="Supplier"),
                                        FieldDef(name="invoice_number", type="string", label="Invoice Number")])
    f = {x.name: x.value for x in extractor().extract(ExtractRequest(document=d, schema=s))}
    assert f == {"supplier_name": "ACME Trading LLC", "invoice_number": "INV-9"}


# --- found by the benchmark on 50 external synthetic invoices (1 Dec 2026) ---------------------------------------------

def doc_from_placed(*placed, conf=0.95):
    """Lines in the order a PDF reader gives them, each (text, x, row): a right-aligned amount can come before its label."""
    p = Page(pageNumber=1, width=100, height=100,
             lines=[Line(text=t, bbox=BBox(x=x, y=row / 20, w=0.2, h=0.03), confidence=conf) for t, x, row in placed])
    d = DocumentResult(documentId="d", pages=[p]); d.rebuild_text()
    return d


INVOICE = FieldSchema(name="inv", fields=[
    FieldDef(name="invoice_number", type="string", label="Invoice No", aliases=["Invoice Number"]),
    FieldDef(name="invoice_date", type="date", label="Invoice Date"),
    FieldDef(name="due_date", type="date", label="Due Date"),
    FieldDef(name="po_number", type="string", label="PO Number"),
    FieldDef(name="supplier_vat", type="string", label="Tax ID", aliases=["VAT No"]),
    FieldDef(name="subtotal", type="currency", label="Subtotal"),
    FieldDef(name="discount", type="currency", label="Discount"),
    FieldDef(name="other_charges", type="currency", label="Other charges", aliases=["Shipping"]),
    FieldDef(name="vat_amount", type="currency", label="VAT", aliases=["GST"]),
    FieldDef(name="total", type="currency", label="Total"),
])


def test_a_value_stops_at_the_next_fields_label_and_a_dot_ends_a_label():
    d = doc_from_lines("Invoice No. IN-2026-0031 Invoice Date 2026-08-10", "Due Date 2026-09-24 PO Number PO-14247")
    got = {f.name: f.value for f in extractor().extract(ExtractRequest(document=d, schema=INVOICE))}
    assert got["invoice_number"] == "IN-2026-0031"
    assert got["invoice_date"] == "2026-08-10"
    assert got["due_date"] == "2026-09-24"
    assert got["po_number"] == "PO-14247"


def test_another_fields_label_inside_a_value_does_not_cut_it():
    """'GST' is the VAT amount's label, but inside 'NZ-GST-4471' it is part of the tax id."""
    d = doc_from_lines("Tax ID: NZ-GST-4471")
    got = {f.name: f.value for f in extractor().extract(ExtractRequest(document=d, schema=INVOICE))}
    assert got["supplier_vat"] == "NZ-GST-4471"


def test_right_aligned_amounts_read_before_their_labels_belong_to_their_own_row():
    """The reader gives 'n662.60' then 'Subtotal': the amount is on the label's row, not the line after the label
    (which is the next field's amount). A rate after the label ('GST (19.00%)') is not the amount."""
    d = doc_from_placed(("n662.60", 0.8, 10), ("Subtotal", 0.5, 10), ("n16.57", 0.8, 11), ("Discount", 0.5, 11),
                        ("n15.00", 0.8, 12), ("Shipping / fees", 0.5, 12), ("n116.29", 0.8, 13), ("GST (19.00%)", 0.5, 13),
                        ("n777.32", 0.8, 14), ("TOTAL DUE", 0.5, 14))
    got = {f.name: f.value for f in extractor().extract(ExtractRequest(document=d, schema=INVOICE))}
    assert got["subtotal"] == 662.6
    assert got["discount"] == 16.57
    assert got["other_charges"] == 15.0
    assert got["vat_amount"] == 116.29
    assert got["total"] == 777.32


def test_an_amount_label_inside_an_item_description_is_not_the_amount():
    """'Shipping Carton 60L' is an item: neither the next line nor the row beside it is the shipping charge."""
    d = doc_from_placed(("9 EACH n3.48 n31.32", 0.1, 8), ("Shipping Carton 60L", 0.1, 9), ("n397.67", 0.8, 10),
                        ("Subtotal", 0.5, 10), ("n22.00", 0.8, 11), ("Shipping / fees", 0.5, 11))
    got = {f.name: f.value for f in extractor().extract(ExtractRequest(document=d, schema=INVOICE))}
    assert got["subtotal"] == 397.67
    assert got["other_charges"] == 22.0


@pytest.mark.parametrize("text,amount", [
    ("n1,234.50", True), ("USD 1,234.50", True), ("1.234,50 €", True), ("15.00", True),
    ("Net 15 days", False), ("Carton 60L", False), ("12% of 100", False), ("Room 12 Floor 3", False),
])
def test_an_amount_is_a_number_on_its_own(text, amount):
    from docauto.extraction import _amount_like
    assert _amount_like(text) is amount


# --- the supplier from the page heading, confirmed on the page (4.1) ---------------------------------------------------

PARTIES = FieldSchema(name="inv", fields=[
    FieldDef(name="supplier_name", type="string", label="Supplier", fallback="header_company"),
    FieldDef(name="customer_name", type="string", label="Bill to"),
    FieldDef(name="invoice_number", type="string", label="Invoice No"),
])


def supplier(*lines):
    got = {f.name: f for f in extractor().extract(ExtractRequest(document=doc_from_lines(*lines), schema=PARTIES))}
    return got["supplier_name"]


def test_a_heading_confirmed_by_its_own_mail_domain_is_no_longer_a_guess():
    s = supplier("Northstar Office Supplies Ltd", "14 Meridian Park, Bristol, UK", "billing@northstar.example",
                 "INVOICE", "Invoice No. IN-2026-0031")
    assert s.value == "Northstar Office Supplies Ltd" and s.confidence >= 0.85
    s = supplier("Contoso Supplies GmbH", "www.contoso-supplies.de", "RECHNUNG", "Invoice No: R-1")
    assert s.confidence >= 0.85
    s = supplier("Redwood Safety Equipment LLC", "55 Summit Avenue, Austin", "billing@redwoodsafe.example", "INVOICE")
    assert s.confidence >= 0.85                                     # a domain shortened after the first word


def test_a_heading_confirmed_by_the_name_printed_again():
    s = supplier("Acme Trading Co. LLC", "INVOICE", "Invoice No: IN-1", "Total: 10.00",
                 "Please pay Acme Trading Co. LLC within 30 days")
    assert s.confidence >= 0.85


@pytest.mark.parametrize("lines", [
    ("Northstar Office Supplies Ltd", "INVOICE", "Invoice No: IN-1", "northstar.supplies@gmail.com"),   # free mail
    ("Northstar Office Supplies Ltd", "INVOICE", "Invoice No: IN-1", "billing@acme.example"),          # another company
    ("Cobalt Foods & Distribution", "INVOICE", "Invoice No: IN-1", "Bill to", "Cobalt Foods & Distribution",
     "finance@cobaltfoods.example"),                                                                   # the buyer's block
    ("Northstar Office Supplies Ltd", "INVOICE", "Invoice No: IN-1"),                                  # nothing else
])
def test_a_heading_without_confirmation_stays_a_guess_for_a_person(lines):
    s = supplier(*lines)
    assert s.value and s.confidence < 0.85


# --- found by the real-user test pass (17 Dec 2026, RU-070) ------------------------------------------------------------

def test_a_number_printed_after_the_documents_name_and_a_total_due_are_read():
    """A clear PDF whose text layer has "INVOICE INV-2001" (no "Invoice number" label) and "Total due: 1180.00 INR"."""
    d = doc_from_lines("ACME Trading Co.", "INVOICE INV-2001", "Invoice Date: 2026-12-17", "Subtotal: 1000.00", "GST 18%: 180.00",
                       "Total due: 1180.00 INR")
    s = FieldSchema(name="inv", fields=[
        FieldDef(name="invoice_number", label="Invoice number", required=True, aliases=["Invoice No", "Invoice #"]),
        FieldDef(name="invoice_date", type="date", label="Invoice date"),
        FieldDef(name="subtotal", type="currency", label="Subtotal"),
        FieldDef(name="total", type="currency", label="Total", required=True, aliases=["Grand Total", "Amount Due"])])
    f = {x.name: x for x in extractor().extract(ExtractRequest(document=d, schema=s))}
    assert f["invoice_number"].value == "INV-2001"
    assert 0.5 < f["invoice_number"].confidence < 0.9          # a person still checks a number read without its label
    assert f["total"].value == 1180.0
    assert f["subtotal"].value == 1000.0


def test_a_heading_with_no_number_or_with_a_date_is_no_document_number():
    d = doc_from_lines("TAX INVOICE", "Invoice 2026-12-17", "Total tax: 18.00", "Total: 118.00")
    s = FieldSchema(name="inv", fields=[FieldDef(name="invoice_number", label="Invoice number"),
                                        FieldDef(name="total", type="currency", label="Total")])
    f = {x.name: x.value for x in extractor().extract(ExtractRequest(document=d, schema=s))}
    assert f == {"invoice_number": None, "total": 118.0}       # "Total tax:" is no total
