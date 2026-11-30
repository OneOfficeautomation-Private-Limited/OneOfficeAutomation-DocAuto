"""Files around a document: its Markdown text and reference tables read from CSV, Excel or ODS."""
from __future__ import annotations

import csv
import io
import json
from typing import Optional

from ..errors import InvalidInput
from ..models import DocumentResult


def document_markdown(res: DocumentResult, body: Optional[dict] = None) -> str:
    """A read document as Markdown: its name and type, the values read, then each page's text with its tables as
    Markdown tables. A Knowledge base's indexing agent (Knowledge Q&A, Build index) reads these files."""
    body = body or {}
    out = [f"# {body.get('fileName') or getattr(res, 'fileName', None) or res.documentId}", ""]
    if body.get("docTypeName"):
        out += [f"Document type: {body['docTypeName']}", ""]
    vals = [(f.name, f.out()) for f in res.fields if f.value not in (None, "", []) and f.type != "table"]
    if vals:
        out += ["## Values read", ""] + [f"- **{n}**: {v}" for n, v in vals] + [""]
    for p in res.pages:
        out += [f"## Page {p.pageNumber}", ""] + [l.text for l in p.lines] + [""]
        for t in p.tables:
            rows = [[c.text.replace("|", "/").replace("\n", " ") for c in sorted(r, key=lambda c: c.col)]
                    for r in _table_rows(t)]
            if rows:
                out += ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])] + \
                       ["| " + " | ".join(r) + " |" for r in rows[1:]] + [""]
    return "\n".join(out)


def _table_rows(t) -> list[list]:
    rows: dict[int, list] = {}
    for c in getattr(t, "cells", []):
        rows.setdefault(c.row, []).append(c)
    return [rows[k] for k in sorted(rows)]


def parse_table_file(data: bytes, file_name: str, header_row: int = 1) -> tuple[list[str], list[dict]]:
    """A reference table from CSV / TSV / text (any of , ; tab | as separator), Excel (.xlsx, .xlsm), OpenDocument
    (.ods) or JSON (a list of objects, or {"rows": [...]}). header_row: the row with the column names (1 = the first;
    0 = none: the columns are named col1, col2...)."""
    low = file_name.lower()
    if low.endswith(".json"):
        try:
            obj = json.loads(data.decode("utf-8-sig"))
        except ValueError as e:
            raise InvalidInput(f"the JSON file cannot be read: {e}")
        items = obj.get("rows", obj.get("data")) if isinstance(obj, dict) else obj
        if not isinstance(items, list) or not all(isinstance(x, dict) for x in items) or not items:
            raise InvalidInput("a JSON table is a list of objects, one per row")
        head = list(dict.fromkeys(k for x in items for k in x))
        return head, [{h: ("" if x.get(h) is None else str(x.get(h))) for h in head} for x in items]
    if low.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.active
        rows = [[("" if c is None else str(c)).strip() for c in r] for r in ws.iter_rows(values_only=True)]
    elif low.endswith(".ods"):
        rows = _ods_rows(data)
    else:
        text = data.decode("utf-8-sig", errors="replace")
        try:
            # the separator from the rows from the heading row on (a title line above it has none)
            sample = "\n".join(text.splitlines()[max(0, header_row - 1):][:30])[:4000]
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|") if sample.strip() else csv.excel
        except csv.Error:
            dialect = csv.excel_tab if "\t" in text[:2000] else csv.excel
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), dialect)]
    rows = [r for r in rows if any(r)]
    if not rows:
        raise InvalidInput("the file is empty")
    if header_row <= 0:
        width = max(len(r) for r in rows)
        head = [f"col{i + 1}" for i in range(width)]
        return head, [dict(zip(head, r)) for r in rows]
    if header_row > len(rows):
        raise InvalidInput(f"the file has {len(rows)} rows, so row {header_row} cannot hold the column names")
    head = [h or f"col{i + 1}" for i, h in enumerate(rows[header_row - 1])]
    return head, [dict(zip(head, r)) for r in rows[header_row:]]


def _ods_rows(data: bytes) -> list[list[str]]:
    """The first sheet of an OpenDocument spreadsheet, read with the standard library (zip + XML)."""
    import xml.etree.ElementTree as ETree
    import zipfile
    ns = {"table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0", "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0"}
    try:
        root = ETree.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("content.xml"))
    except (zipfile.BadZipFile, KeyError, ETree.ParseError):
        raise InvalidInput("the .ods file cannot be read")
    sheet = root.find(".//table:table", ns)
    rows = []
    for tr in (sheet.findall(".//table:table-row", ns) if sheet is not None else []):
        row = []
        for tc in tr.findall("table:table-cell", ns):
            n = int(tc.get("{%s}number-columns-repeated" % ns["table"], "1"))
            text = " ".join("".join(p.itertext()) for p in tc.findall("text:p", ns)).strip()
            row.extend([text] * min(n, 200))
        while row and not row[-1]:
            row.pop()
        rows.append(row)
    return rows
