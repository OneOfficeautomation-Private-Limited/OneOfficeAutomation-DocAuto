"""The shared AI-answer parser (every AI engine uses it) with the odd answers models give (4.0).

granite4:tiny-h answered with a nested list of line ids in the offline-model screening and the whole document
failed. Each odd shape below must either be read or leave that one field empty, with a note, for review."""
import json

import pytest

from conftest import load_option
from docauto.models import BBox, DocumentResult, FieldDef, FieldSchema, Line, Page
from docauto.scoring import review_reasons

mod = load_option("tier3_ai/llm_openai_compatible/provider.py")

SCHEMA = FieldSchema(name="Invoice", fields=[
    FieldDef(name="invoice_number"),
    FieldDef(name="total", type="currency"),
    FieldDef(name="lines", type="table", columns=[FieldDef(name="item"), FieldDef(name="amount", type="currency")])])


def doc():
    p = Page(pageNumber=1, width=1, height=1, lines=[
        Line(text="Invoice Number: INV-7", bbox=BBox(x=0.1, y=0.1, w=0.4, h=0.02), confidence=0.96),
        Line(text="Total: 1,150.00", bbox=BBox(x=0.5, y=0.3, w=0.4, h=0.02), confidence=0.9),
        Line(text="Widget 1,150.00", bbox=BBox(x=0.1, y=0.2, w=0.6, h=0.02), confidence=0.9)])
    d = DocumentResult(documentId="d", pages=[p])
    d.rebuild_text()
    return d


def parse(reply, schema=SCHEMA):
    d = doc()
    _, index = mod.build_prompt(d, schema)
    content = reply if isinstance(reply, str) else json.dumps(reply)
    return {f.name: f for f in mod.parse_llm_fields(content, schema, index, d, "llm-local")}


def test_nested_list_of_line_ids_is_read():
    out = parse({"fields": {"invoice_number": {"value": "INV-7", "lines": [["p1.l0"], [["p1.l0"]]], "confidence": 0.9},
                            "total": {"value": "1150.00", "lines": [["p1.l1"]], "confidence": 0.9}}})
    assert out["invoice_number"].value == "INV-7" and out["invoice_number"].validation.passed
    assert out["invoice_number"].bbox.x == pytest.approx(0.1) and out["invoice_number"].page == 1
    assert out["total"].value == 1150.0 and out["total"].bbox.y == pytest.approx(0.3)


@pytest.mark.parametrize("lines", ["p1.l0", "p1.l0, p1.l1", [{"id": "p1.l0"}], {"lines": ["p1.l0"]}])
def test_line_ids_as_string_or_objects(lines):
    out = parse({"fields": {"invoice_number": {"value": "INV-7", "lines": lines, "confidence": 0.9}}})
    assert out["invoice_number"].page == 1 and out["invoice_number"].validation.passed


@pytest.mark.parametrize("lines", [[0, 1], [3.5], [None, True], [["p9.l9"]], 7, None])
def test_line_ids_that_say_nothing_are_ignored(lines):
    out = parse({"fields": {"invoice_number": {"value": "INV-7", "lines": lines, "confidence": 0.9}}})
    fld = out["invoice_number"]
    assert fld.value == "INV-7" and fld.page is None and fld.bbox is None
    # no line cited: the guard marks it for review until grounding finds it on the page
    assert "hallucination" in fld.validation.errors[0]


def test_missing_keys_and_missing_fields():
    out = parse({"fields": {"invoice_number": {"lines": ["p1.l0"]}, "total": {}}})
    assert out["invoice_number"].value is None and out["total"].value is None and out["lines"].value is None
    assert all(f.validation.passed for f in out.values())


def test_one_unreadable_field_does_not_fail_the_document():
    out = parse({"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.9},
                            "lines": {"value": "Widget 1150", "lines": ["p1.l2"], "confidence": 0.9}}})
    assert out["invoice_number"].value == "INV-7" and out["invoice_number"].validation.passed
    bad = out["lines"]
    assert bad.value is None and bad.confidence == 0.0
    assert mod.UNREADABLE in bad.validation.errors and not bad.validation.passed
    assert bad.notes and bad.notes[0].startswith(mod.UNREADABLE)
    d = doc()
    d.fields = list(out.values())
    reasons = [r for r in review_reasons(d, SCHEMA, 0.5, 0.0) if r.field == "lines"]
    assert reasons and reasons[0].reason == "validation"     # the document goes to review for it


def test_table_rows_as_lists_or_wrapped():
    out = parse({"fields": {"lines": {"value": [["Widget", 1150.0]], "lines": [["p1.l2"]], "confidence": 0.9}}})
    assert out["lines"].value == [{"item": "Widget", "amount": 1150.0}]
    out = parse({"fields": {"lines": {"value": {"rows": [{"item": "Widget", "amount": 1150.0}]}, "confidence": 0.9}}})
    assert out["lines"].value == [{"item": "Widget", "amount": 1150.0}]


def test_value_one_level_too_deep_and_number_as_confidence_text():
    out = parse({"fields": {"invoice_number": {"value": {"value": "INV-7"}, "lines": ["p1.l0"],
                                               "confidence": "high"}}})
    assert out["invoice_number"].value == "INV-7" and out["invoice_number"].validation.passed


def test_fields_given_as_a_list():
    out = parse({"fields": [{"name": "invoice_number", "value": "INV-7", "lines": ["p1.l0"], "confidence": 0.9},
                            "not an object", {"value": "no name"}]})
    assert out["invoice_number"].value == "INV-7"


def test_thinking_and_words_around_the_object():
    answer = json.dumps({"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.9}}})
    reply = ("<think>The shape is {\"fields\": ...}; the number {is} on line p1.l0.</think>\n"
             "Here it is: {not json}\n```json\n" + answer + "\n```\nHope this helps {:}")
    assert parse(reply)["invoice_number"].value == "INV-7"


def test_object_with_the_answer_wins_over_an_earlier_one():
    answer = json.dumps({"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.9}}})
    assert parse('Example: {"a": 1} then ' + answer)["invoice_number"].value == "INV-7"


def test_no_object_at_all_still_asks_again():
    with pytest.raises(ValueError):
        parse("I could not find these fields.")
