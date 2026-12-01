"""Document model v2 (DocFlow 4.0; ADR-003, requirements ARC-1, TRU-1, PAR-1).

One shape for every engine's output and for where every value came from:

* elements: a flat list of everything read on the pages (words, lines, blocks, tables, table cells, key-value pairs,
  barcodes), each with a stable id, its page, a box with corners from 0 to 1 ([x0, y0, x1, y1], origin top left),
  its text, its parent element, the engine that read it and the confidence the engine gave;
* markdown: the whole document as Markdown (a comment line per page, headings, paragraphs, tables), and on each
  element the [start, end] of its text in it, so a value can be cited without boxes and an AI model can quote it;
* fields: each value with its evidence (element ids), whether it is printed on the page or worked out (inferred),
  its confidence, the checks it failed and which engine and model read it (provenance).

Element ids are stable for a stored result: p<n>.l<i> line (the ids AI engines already cite, see build_prompt in
the AI option), p<n>.w<i> word, p<n>.b<i> block, p<n>.t<i> table, p<n>.t<i>.r<row>c<col> cell, p<n>.kv<i> key-value
pair, p<n>.code<i> barcode; n is the page number and i counts from 0 in the engine's order.

Offsets: for words, lines, cells, tables and barcodes markdown[start:end] is the element's text (in table cells '|'
is written '\\|' and line breaks as spaces, as Markdown tables need); for blocks and pages it is the span that
renders them. Lines inside a table are rendered as the table (no text twice): they have no offsets of their own
and their words point into the cells.

v2 is computed from the stored v1 DocumentResult when a document is read (to_v2), so documents stored by earlier
versions have it too and nothing is migrated. API v1 and the v1 model are unchanged. This module only converts: it
imports no service, store or API code (tests/test_architecture.py).
"""
from __future__ import annotations

import re
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from .grounding import HALLUCINATION, UNREADABLE, key
from .models import (Barcode, BBox, Block, Cell, Classification, DocumentResult, ExtractedField, FieldDef,
                     FieldSchema, KeyValue, Line, Page, ProvenanceStep, Review, Source, Table, Word)

SCHEMA_VERSION_V2 = "2.0"
SCHEMA_ID = "https://oneofficeautomation.com/schemas/docflow/document-v2.json"

Unit = Annotated[float, Field(ge=0, le=1)]
Box = Annotated[list[Unit], Field(min_length=4, max_length=4,
                                  description="x0, y0, x1, y1 from 0 to 1 of the page, origin top left")]
Span = Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=2, max_length=2,
                                                         description="start and end of the text in markdown")]
ElementKind = Literal["word", "line", "block", "table", "cell", "key_value", "checkbox", "signature", "barcode",
                      "figure", "web_element"]


class Element(BaseModel):
    """Something read on a page. Attributes after `engine` belong to one kind and are left out for the others."""
    model_config = ConfigDict(extra="forbid")
    id: str
    kind: ElementKind
    page: Optional[int] = None
    box: Optional[Box] = None
    text: str = ""
    offsets: Optional[Span] = None
    parent: Optional[str] = None
    confidence: Optional[Unit] = None
    engine: Optional[str] = None
    language: Optional[str] = None                       # line
    direction: Optional[Literal["ltr", "rtl"]] = None    # line
    handwritten: Optional[bool] = None                   # line
    blockType: Optional[str] = None                      # block: paragraph, title, header, footer, list, figure, table, other
    rows: Optional[int] = None                           # table
    cols: Optional[int] = None                           # table
    row: Optional[int] = None                            # cell
    col: Optional[int] = None                            # cell
    rowSpan: Optional[int] = None                        # cell
    colSpan: Optional[int] = None                        # cell
    header: Optional[bool] = None                        # cell
    key: Optional[str] = None                            # key_value
    value: Optional[str] = None                          # key_value
    keyBox: Optional[Box] = None                         # key_value
    valueBox: Optional[Box] = None                       # key_value
    codeType: Optional[str] = None                       # barcode: qr, ...
    locator: Optional[str] = None                        # web_element: page address and element path (later)


class PageV2(BaseModel):
    number: int = Field(description="page number, from 1")
    width: float
    height: float
    unit: str = "pixel"
    rotation: float = 0.0
    offsets: Optional[Span] = None
    engine: Optional[str] = None
    textOnly: bool = Field(False, description="a page of a file read as a file (Office, HTML, text, e-mail): no "
                                              "image, so its elements have no boxes; values are found by their text")


class FieldConfidence(BaseModel):
    value: Optional[Unit] = Field(None, description="the confidence decisions use (1 once a person confirmed it)")
    read: Optional[Unit] = Field(None, description="how sure the reading was, before any person confirmed it")
    calibrated: Optional[Unit] = Field(None, description="measured against reviewed documents (TRU-3): not yet")


class Finding(BaseModel):
    check: str = Field(description="on_page, answer_readable, required, pattern, choices, qr_match or check")
    passed: bool
    message: str = ""


class ProvenanceV2(BaseModel):
    step: str
    plugin: str
    pluginVersion: str = ""
    model: Optional[str] = None
    modelConnection: Optional[str] = None
    promptFingerprint: Optional[str] = None
    durationMs: Optional[int] = None
    pages: Optional[int] = None
    credits: Optional[float] = None
    fallbackFrom: Optional[str] = None
    selected: Optional[bool] = None


class FieldV2(BaseModel):
    path: str = Field(description="the field's name, or name[row].column for a table cell")
    name: str
    label: Optional[str] = None
    type: str = "string"
    value: Any = None
    raw: Optional[str] = Field(None, description="the text as printed or as the engine answered it")
    normalized: Any = Field(None, description="the value as results and deliveries write it (the field's write-as)")
    confidence: FieldConfidence = Field(default_factory=FieldConfidence)
    page: Optional[int] = None
    box: Optional[Box] = None
    evidence: list[str] = Field(default_factory=list, description="ids of the elements the value was read from")
    inferred: bool = Field(False, description="true when the value is worked out, not printed on the page")
    grounded: Optional[bool] = Field(None, description="found on the page; None when not checked")
    groundedBy: Optional[str] = Field(None, description="ocr (page words), qr (a QR code), einvoice-xml, or image (4.2: read from the page image by an AI engine, in no line of the text)")
    checks: list[Finding] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    corrected: bool = False
    originalValue: Any = None
    provenance: Optional[ProvenanceV2] = None


class DocumentV2(BaseModel):
    schemaVersion: Literal["2.0"] = SCHEMA_VERSION_V2
    documentId: str
    source: Source = Field(default_factory=Source)
    type: Optional[str] = Field(None, description="document type id (DocFlow) or schema id, when known")
    typeName: Optional[str] = None
    typeVersion: Optional[str] = None
    classification: Optional[Classification] = None
    languages: list[str] = Field(default_factory=list)
    pages: list[PageV2] = Field(default_factory=list)
    elements: list[Element] = Field(default_factory=list)
    markdown: str = ""
    fields: list[FieldV2] = Field(default_factory=list)
    confidence: Optional[Unit] = None
    review: Review = Field(default_factory=Review)
    provenance: list[ProvenanceV2] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    einvoice: Optional[dict[str, Any]] = None


def document_json_schema() -> dict:
    """The published JSON Schema of model v2."""
    s = DocumentV2.model_json_schema()
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": SCHEMA_ID,
            "title": "DocFlow document, model v2", **{k: v for k, v in s.items() if k != "title"}}


# ------------------------------------------------------------------ helpers
def _unit(v: Optional[float]) -> Optional[float]:
    return None if v is None else max(0.0, min(1.0, float(v)))


def _box(b: Optional[BBox]) -> Optional[list[float]]:
    if b is None:
        return None
    x0, y0 = _unit(b.x), _unit(b.y)
    x1, y1 = _unit(b.x + max(b.w, 0.0)), _unit(b.y + max(b.h, 0.0))
    return [round(x0, 6), round(y0, 6), round(max(x0, x1), 6), round(max(y0, y1), 6)]


def _centre_in(b: Optional[list[float]], area: Optional[list[float]], margin: float = 0.003) -> bool:
    if not b or not area:
        return False
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    return area[0] - margin <= cx <= area[2] + margin and area[1] - margin <= cy <= area[3] + margin


def _mostly_in(b: list[float], area: list[float]) -> bool:
    """The element's centre is in the area, or at least half of the element is."""
    if _centre_in(b, area):
        return True
    w, h = max(b[2] - b[0], 0.0), max(b[3] - b[1], 0.0)
    if w * h <= 0:
        return False
    ix = max(0.0, min(b[2], area[2]) - max(b[0], area[0]))
    iy = max(0.0, min(b[3], area[3]) - max(b[1], area[1]))
    return ix * iy >= 0.5 * w * h


def _esc(s: str) -> str:
    return s.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _tokens(s: str) -> list[str]:
    return [t for t in (key(x) for x in s.split()) if t]


class _Md:
    """Markdown written piece by piece; add() returns the absolute [start, end] of each piece."""

    def __init__(self, base: int = 0):
        self.parts: list[str] = []
        self.base = self.pos = base

    def add(self, s: str) -> list[int]:
        start = self.pos
        self.parts.append(s)
        self.pos += len(s)
        return [start, self.pos]

    def text(self) -> str:
        return "".join(self.parts)


def _check_name(error: str) -> str:
    if error == HALLUCINATION:
        return "on_page"
    if error == UNREADABLE:
        return "answer_readable"
    if error == "required field missing":
        return "required"
    if error == "does not match pattern":
        return "pattern"
    if error.startswith("value not in "):
        return "choices"
    if error.startswith("QR code says "):
        return "qr_match"
    return "check"


# ------------------------------------------------------------------ conversion
class _Converter:
    def __init__(self, doc: DocumentResult):
        self.doc = doc
        steps = doc.provenance.steps
        digitize = [s.providerId for s in steps if s.stage == "digitize"]
        structure = [s.providerId for s in steps if s.stage == "structure"]
        self.reader = digitize[-1] if digitize else None
        self.structurer = structure[-1] if structure else self.reader
        self.elements: list[Element] = []
        self.pages: list[PageV2] = []
        self.md = _Md()
        # per page, for evidence: [(id, box)] of words, lines and barcodes
        self.words: dict[int, list[tuple[str, list[float]]]] = {}
        self.lines: dict[int, list[tuple[str, list[float]]]] = {}
        self.codes: dict[int, list[tuple[str, list[float]]]] = {}
        self.text_pages: set[int] = set()     # text-only pages: their boxes are a layout, left out of model v2

    # ---- pages and elements
    def run(self) -> None:
        for k, p in enumerate(self.doc.pages):
            if k:
                self.md.add("\n\n")
            self._page(p)

    def _page(self, p: Page) -> None:
        n, md = p.pageNumber, self.md
        pfx = f"p{n}"
        page_start = md.add(f"<!-- page {n} -->")[0]
        lboxes = [_box(l.bbox) for l in p.lines]
        word_line: dict[int, int] = {}
        for i, l in enumerate(p.lines):
            for wi in l.wordIndexes:
                if 0 <= wi < len(p.words):
                    word_line.setdefault(wi, i)
        line_block: dict[int, int] = {}
        for bi, b in enumerate(p.blocks):
            for li in b.lineIndexes:
                if 0 <= li < len(p.lines):
                    line_block.setdefault(li, bi)
        for bi, b in enumerate(p.blocks):   # blocks given without their lines (Azure paragraphs): by place and words
            bbox = _box(b.bbox)
            if b.lineIndexes or bbox is None:
                continue
            block_tokens = set(_tokens(b.text))
            for i, l in enumerate(p.lines):
                toks = _tokens(l.text)
                if (i not in line_block and _centre_in(lboxes[i], bbox) and toks
                        and sum(1 for x in toks if x in block_tokens) >= 0.8 * len(toks)):
                    line_block[i] = bi
        # a table takes the place of the lines it covers: centre inside its box and most words among its cells
        line_table: dict[int, int] = {}
        for ti, t in enumerate(p.tables):
            tbox = _box(t.bbox)
            if tbox is None or not t.cells:
                continue
            cell_tokens = set(_tokens(" ".join(c.text for c in t.cells)))
            for i, l in enumerate(p.lines):
                if i in line_table or not _centre_in(lboxes[i], tbox):
                    continue
                toks = _tokens(l.text)
                if toks and sum(1 for x in toks if x in cell_tokens) >= 0.8 * len(toks):
                    line_table[i] = ti

        line_off: dict[int, list[int]] = {}
        block_off: dict[int, list[int]] = {}
        table_out: dict[int, tuple[list[int], str, dict[int, list[int]]]] = {}
        done: set[int] = set()
        in_para = False
        for i, l in enumerate(p.lines):
            if i in done:
                continue
            if i in line_table:
                ti = line_table[i]
                if ti not in table_out:
                    table_out[ti] = self._table(p.tables[ti])
                done.add(i)
                in_para = False
                continue
            if i in line_block:
                bi = line_block[i]
                b = p.blocks[bi]
                members = [li for li in (b.lineIndexes or range(len(p.lines)))
                           if 0 <= li < len(p.lines) and li not in done and li not in line_table
                           and line_block.get(li) == bi]
                md.add("\n\n")
                start = md.pos
                if b.type == "title":
                    md.add("# ")
                for k, li in enumerate(members):
                    if k:
                        md.add(" " if b.type == "title" else "\n")
                    line_off[li] = md.add(p.lines[li].text)
                block_off[bi] = [start, md.pos]
                done.update(members)
                in_para = False
                continue
            md.add("\n" if in_para else "\n\n")
            in_para = True
            line_off[i] = md.add(l.text)
            done.add(i)
        for ti, t in enumerate(p.tables):     # tables with no box, or that covered no line: after the text
            if ti not in table_out:
                table_out[ti] = self._table(t)
        code_off: dict[int, list[int]] = {}
        for ci, c in enumerate(p.barcodes):
            md.add("\n\n" + ("QR code" if c.type == "qr" else f"Barcode ({c.type})") + ": ")
            code_off[ci] = md.add(c.text)
        self.pages.append(PageV2(number=n, width=p.width, height=p.height, unit=p.unit, rotation=p.rotation,
                                 offsets=[page_start, md.pos], engine=self.reader, textOnly=p.textOnly))
        if p.textOnly:
            self.text_pages.add(n)

        # elements
        els = self.elements
        for i, l in enumerate(p.lines):
            parent = (f"{pfx}.b{line_block[i]}" if i in line_block and i not in line_table
                      else f"{pfx}.t{line_table[i]}" if i in line_table else None)
            els.append(Element(id=f"{pfx}.l{i}", kind="line", page=n, box=lboxes[i], text=l.text,
                               offsets=line_off.get(i), parent=parent, confidence=_unit(l.confidence),
                               engine=self.reader, language=l.language, direction=l.direction,
                               handwritten=l.handwritten or None))
        cell_cursor: dict[tuple[int, int], int] = {}
        for wi, w in enumerate(p.words):
            wbox = _box(w.bbox)
            li = word_line.get(wi)
            off = None
            if li is not None and li in line_off:
                off = self._find_word(p.lines[li].text, w.text, line_off[li][0], ("l", li), cell_cursor)
            elif li is not None and li in line_table:
                # the word is written in the table: in the cell under it, else the first cell that has it
                ti = line_table[li]
                t, rendered = p.tables[ti], table_out[ti][2]
                under = [ci for ci, c in enumerate(t.cells) if ci in rendered and _centre_in(wbox, _box(c.bbox), 0.0)]
                for ci in under + [ci for ci in range(len(t.cells)) if ci in rendered and ci not in under]:
                    off = self._find_word(_esc(t.cells[ci].text), _esc(w.text), rendered[ci][0], ("c", ti, ci),
                                          cell_cursor)
                    if off:
                        break
            els.append(Element(id=f"{pfx}.w{wi}", kind="word", page=n, box=wbox, text=w.text, offsets=off,
                               parent=f"{pfx}.l{li}" if li is not None else None, confidence=_unit(w.confidence),
                               engine=self.reader))
        for bi, b in enumerate(p.blocks):
            els.append(Element(id=f"{pfx}.b{bi}", kind="block", page=n, box=_box(b.bbox), text=b.text,
                               offsets=block_off.get(bi), engine=self.reader, blockType=b.type))
        for ti, t in enumerate(p.tables):
            toff, ttext, cells = table_out[ti]
            tid = f"{pfx}.t{ti}"
            els.append(Element(id=tid, kind="table", page=n, box=_box(t.bbox), text=ttext, offsets=toff or None,
                               confidence=_unit(t.confidence), engine=self.structurer, rows=t.rows, cols=t.cols))
            seen: set[tuple[int, int]] = set()
            for ci, c in enumerate(t.cells):
                cid = f"{tid}.r{c.row}c{c.col}" + (f".{ci}" if (c.row, c.col) in seen else "")   # stays unique
                seen.add((c.row, c.col))
                els.append(Element(id=cid, kind="cell", page=n, box=_box(c.bbox), text=c.text, offsets=cells.get(ci),
                                   parent=tid, confidence=_unit(c.confidence), engine=self.structurer, row=c.row,
                                   col=c.col, rowSpan=c.rowSpan, colSpan=c.colSpan, header=c.isHeader or None))
        for ki, kv in enumerate(p.keyValuePairs):
            kb, vb = _box(kv.keyBbox), _box(kv.valueBbox)
            both = [b for b in (kb, vb) if b]
            box = ([min(b[0] for b in both), min(b[1] for b in both), max(b[2] for b in both),
                    max(b[3] for b in both)] if both else None)
            els.append(Element(id=f"{pfx}.kv{ki}", kind="key_value", page=n, box=box,
                               text=f"{kv.key} {kv.value}".strip(), confidence=_unit(kv.confidence),
                               engine=self.structurer, key=kv.key, value=kv.value, keyBox=kb, valueBox=vb))
        for ci, c in enumerate(p.barcodes):
            els.append(Element(id=f"{pfx}.code{ci}", kind="barcode", page=n, box=_box(c.bbox), text=c.text,
                               offsets=code_off.get(ci), engine="core", codeType=c.type))
        if p.textOnly:
            start = len(els) - (len(p.lines) + len(p.words) + len(p.blocks) + len(p.tables)
                                + sum(len(t.cells) for t in p.tables) + len(p.keyValuePairs) + len(p.barcodes))
            for e in els[start:]:
                e.box = e.keyBox = e.valueBox = None
        self.words[n] = [(f"{pfx}.w{wi}", b) for wi, w in enumerate(p.words) if (b := _box(w.bbox))]
        self.lines[n] = [(f"{pfx}.l{i}", b) for i, b in enumerate(lboxes) if b]
        self.codes[n] = [(f"{pfx}.code{ci}", _box(c.bbox)) for ci, c in enumerate(p.barcodes)]

    @staticmethod
    def _find_word(container: str, word: str, base: int, cursor_key: tuple, cursors: dict) -> Optional[list[int]]:
        if not word:
            return None
        at = container.find(word, cursors.get(cursor_key, 0))
        if at < 0:
            return None
        cursors[cursor_key] = at + len(word)
        return [base + at, base + at + len(word)]

    def _table(self, t) -> tuple[list[int], str, dict[int, list[int]]]:
        """Write a table as a Markdown table: ([start, end], its text, {cell index: [start, end]})."""
        if t.rows <= 0 or t.cols <= 0:
            return [], "", {}
        grid: list[list[Optional[int]]] = [[None] * t.cols for _ in range(t.rows)]
        for ci, c in enumerate(t.cells):
            if 0 <= c.row < t.rows and 0 <= c.col < t.cols and grid[c.row][c.col] is None:
                grid[c.row][c.col] = ci
        self.md.add("\n\n")
        tb = _Md(self.md.pos)
        cells: dict[int, list[int]] = {}
        for r in range(t.rows):
            if r:
                tb.add("\n")
            tb.add("|")
            for col in range(t.cols):
                tb.add(" ")
                ci = grid[r][col]
                if ci is not None:
                    cells[ci] = tb.add(_esc(t.cells[ci].text))
                tb.add(" |")
            if r == 0:
                tb.add("\n|" + " --- |" * t.cols)
        text = tb.text()
        off = self.md.add(text)
        return off, text, cells

    # ---- fields
    def evidence(self, page: Optional[int], bbox: Optional[BBox], by: Optional[str] = None) -> list[str]:
        """The smallest elements under a value's box: words, else lines; a QR code for values it confirmed."""
        area = _box(bbox)
        if page is None or area is None:
            return []
        if by == "qr":
            found = [i for i, b in self.codes.get(page, []) if b and _mostly_in(b, area)]
            if found:
                return found
        pool = self.words.get(page) or self.lines.get(page) or []
        return [i for i, b in pool if _mostly_in(b, area)]


def _provenance(doc: DocumentResult) -> tuple[list[ProvenanceV2], dict[str, ProvenanceV2]]:
    out, extract = [], {}
    for s in doc.provenance.steps:
        pv = ProvenanceV2(step=s.stage, plugin=s.providerId, pluginVersion=s.providerVersion, model=s.model,
                          durationMs=s.durationMs, pages=s.pages, credits=s.credits, fallbackFrom=s.fallbackFrom,
                          selected=s.selected)
        out.append(pv)
        # the extraction that read each engine's values: the kept attempt when the document was escalated
        if s.stage == "extract" and (s.selected is not False or s.providerId not in extract):
            extract[s.providerId] = pv
    return out, extract


def _normalized(f: ExtractedField) -> Any:
    try:
        return f.out()
    except Exception:
        return f.value


def _field(f: ExtractedField, fd: Optional[FieldDef], conv: _Converter,
           extract: dict[str, ProvenanceV2]) -> list[FieldV2]:
    inferred = bool(fd is not None and fd.method != "extract")
    prov = extract.get(f.providerId) or (ProvenanceV2(step="extract", plugin=f.providerId) if f.providerId else None)
    rows = f.rowLocations or []
    if rows:
        ev: list[str] = []
        for r in rows:
            for e in conv.evidence(r.page, r.bbox):
                if e not in ev:
                    ev.append(e)
    else:
        ev = [] if inferred else conv.evidence(f.page, f.bbox, f.groundedBy)
    top = FieldV2(path=f.name, name=f.name, label=fd.label if fd else None, type=f.type, value=f.value,
                  raw=f.rawText, normalized=_normalized(f),
                  confidence=FieldConfidence(value=_unit(f.confidence),
                                             read=_unit(f.readConfidence if f.readConfidence is not None
                                                        else f.confidence)),
                  page=f.page, box=None if f.page in conv.text_pages else _box(f.bbox), evidence=ev,
                  inferred=inferred, grounded=f.grounded,
                  groundedBy=f.groundedBy,
                  checks=[Finding(check=_check_name(e), passed=False, message=e) for e in f.validation.errors],
                  notes=list(f.notes), corrected=f.corrected, originalValue=f.originalValue, provenance=prov)
    out = [top]
    if isinstance(f.value, list) and (f.type == "table" or rows):
        col_types = {c.name: c.type for c in fd.columns} if fd else {}
        by_row = {r.row: r for r in rows}
        for ri, row in enumerate(f.value):
            if not isinstance(row, dict):
                continue
            loc_row = by_row.get(ri)
            for col, val in row.items():
                loc = loc_row.cells.get(col) if loc_row else None
                out.append(FieldV2(path=f"{f.name}[{ri}].{col}", name=f.name, type=col_types.get(col, "string"),
                                   value=val, normalized=val, page=loc.page if loc else None,
                                   box=_box(loc.bbox) if loc and loc.page not in conv.text_pages else None,
                                   evidence=conv.evidence(loc.page, loc.bbox) if loc and not inferred else [],
                                   inferred=inferred, grounded=loc.grounded if loc else None,
                                   groundedBy="ocr" if loc and loc.grounded else None, provenance=prov))
    return out


def to_v2(doc: DocumentResult, schema: Optional[FieldSchema] = None, type_id: Optional[str] = None,
          type_name: Optional[str] = None, type_version: Optional[str] = None) -> DocumentV2:
    """Model v2 of a stored result. schema: the document type's fields (says which values are worked out rather
    than printed, and gives labels and column types); without it every value counts as read from the page."""
    conv = _Converter(doc)
    conv.run()
    steps, extract = _provenance(doc)
    defs = {f.name: f for f in schema.fields} if schema else {}
    fields: list[FieldV2] = []
    for f in doc.fields:
        fields += _field(f, defs.get(f.name), conv, extract)
    return DocumentV2(documentId=doc.documentId, source=doc.source, type=type_id,
                      typeName=type_name or (schema.name if schema else None), typeVersion=type_version,
                      classification=doc.classification, languages=doc.languages, pages=conv.pages,
                      elements=conv.elements, markdown=conv.md.text(), fields=fields,
                      confidence=_unit(doc.confidence), review=doc.review, provenance=steps,
                      warnings=doc.warnings, einvoice=doc.einvoice)


# ------------------------------------------------------------------ model v2 back to the stored shape
_BLOCK_TYPES = {"paragraph", "title", "header", "footer", "list", "figure", "table", "other"}
_STAGES = {"preprocess", "digitize", "structure", "classify", "extract", "validate"}


def _bbox(box: Optional[list[float]]) -> BBox:
    if not box:
        return BBox(x=0, y=0, w=0, h=0)       # text without a place on a page (Office files, e-mails)
    return BBox(x=box[0], y=box[1], w=max(0.0, box[2] - box[0]), h=max(0.0, box[3] - box[1]))


def from_v2(d: DocumentV2) -> DocumentResult:
    """The DocumentResult 1.0 that the pipeline works on, from a model v2 document (4.0: what a reader plug-in
    running as its own service may answer, see docauto/plugin_http.py). Elements become page lines, words, blocks,
    tables and cells, key-value pairs and barcodes, with their links (parent ids) as word and line indexes; kinds
    with no place in 1.0 (checkbox, signature, figure, web_element) are left out; top-level fields are kept."""
    pages = {p.number: Page(pageNumber=p.number, width=p.width, height=p.height, unit=p.unit
                            if p.unit in ("pixel", "point", "inch") else "pixel", rotation=p.rotation,
                            textOnly=p.textOnly)
             for p in d.pages}

    def page(n: Optional[int]) -> Page:
        n = n or 1
        if n not in pages:
            pages[n] = Page(pageNumber=n, width=1, height=1)
        return pages[n]

    where: dict[str, tuple[int, int]] = {}       # element id -> (page, index in its list)
    words, lines, cells = [], [], []
    tables: dict[str, Any] = {}
    for e in d.elements:
        p = page(e.page)
        if e.kind == "line":
            where[e.id] = (p.pageNumber, len(p.lines))
            p.lines.append(Line(text=e.text, bbox=_bbox(e.box), confidence=e.confidence, language=e.language,
                                direction=e.direction or "ltr", handwritten=bool(e.handwritten)))
            lines.append(e)
        elif e.kind == "word":
            where[e.id] = (p.pageNumber, len(p.words))
            p.words.append(Word(text=e.text, bbox=_bbox(e.box), confidence=e.confidence))
            words.append(e)
        elif e.kind == "block":
            where[e.id] = (p.pageNumber, len(p.blocks))
            p.blocks.append(Block(type=e.blockType if e.blockType in _BLOCK_TYPES else "other", text=e.text,
                                  bbox=_bbox(e.box) if e.box else None))
        elif e.kind == "table":
            t = Table(rows=max(1, e.rows or 1), cols=max(1, e.cols or 1), bbox=_bbox(e.box) if e.box else None,
                      confidence=e.confidence)
            tables[e.id] = t
            p.tables.append(t)
        elif e.kind == "cell":
            cells.append(e)
        elif e.kind == "key_value":
            p.keyValuePairs.append(KeyValue(key=e.key or e.text, value=e.value or "", confidence=e.confidence,
                                            keyBbox=_bbox(e.keyBox) if e.keyBox else None,
                                            valueBbox=_bbox(e.valueBox) if e.valueBox else None))
        elif e.kind == "barcode":
            p.barcodes.append(Barcode(type=e.codeType or "qr", text=e.text, bbox=_bbox(e.box) if e.box else None))
    for e in cells:
        t = tables.get(e.parent or "")
        if t is not None and e.row is not None and e.col is not None:
            t.cells.append(Cell(row=e.row, col=e.col, rowSpan=e.rowSpan or 1, colSpan=e.colSpan or 1, text=e.text,
                                isHeader=bool(e.header), bbox=_bbox(e.box) if e.box else None,
                                confidence=e.confidence))
            t.rows, t.cols = max(t.rows, e.row + 1), max(t.cols, e.col + 1)
    for e in words:              # a word's line lists it
        if e.parent in where and e.id in where:
            (pn, li), (_, wi) = where[e.parent], where[e.id]
            pages[pn].lines[li].wordIndexes.append(wi)
    for e in lines:              # a line's block lists it
        if e.parent in where and e.id in where:
            (pn, bi), (_, li) = where[e.parent], where[e.id]
            if bi < len(pages[pn].blocks):
                pages[pn].blocks[bi].lineIndexes.append(li)
    # a text-only page: a table's rows (model v2 makes the table their parent) go back into the table's block, the
    # k-th table block for the k-th table, so the table is laid out over its rows again (textfiles.lay_out_text)
    for tid, t in tables.items():
        pg = next((pg for pg in pages.values() if any(x is t for x in pg.tables)), None)
        rows = [where[e.id][1] for e in lines if e.parent == tid and e.id in where]
        if pg is None or not pg.textOnly or not rows:
            continue
        k = next(i for i, x in enumerate(pg.tables) if x is t)
        blocks = [b for b in pg.blocks if b.type == "table"]
        if k < len(blocks):
            block = blocks[k]
        else:
            block = Block(type="table")
            pg.blocks.append(block)
        block.lineIndexes += [li for li in rows if li not in block.lineIndexes]
    fields = []
    for f in d.fields:
        if f.path != f.name:
            continue             # table cells: their values are in the table field's rows
        fields.append(ExtractedField(
            name=f.name, type=f.type, value=f.value, rawText=f.raw, confidence=f.confidence.value,
            page=f.page, bbox=_bbox(f.box) if f.box else None, providerId=f.provenance.plugin if f.provenance else "",
            validation={"passed": not any(not c.passed for c in f.checks),
                        "errors": [c.message for c in f.checks if not c.passed]},
            corrected=f.corrected, originalValue=f.originalValue, grounded=f.grounded, groundedBy=f.groundedBy,
            readConfidence=f.confidence.read if f.corrected else None, notes=list(f.notes)))
    steps = [ProvenanceStep(stage=s.step, providerId=s.plugin, providerVersion=s.pluginVersion or "",
                            durationMs=s.durationMs or 0, pages=s.pages or 0, credits=s.credits or 0.0,
                            fallbackFrom=s.fallbackFrom, model=s.model, selected=s.selected)
             for s in d.provenance if s.step in _STAGES]
    doc = DocumentResult(documentId=d.documentId, source=d.source, languages=d.languages,
                         classification=d.classification, pages=[pages[n] for n in sorted(pages)], fields=fields,
                         confidence=d.confidence, review=d.review, provenance={"steps": steps},
                         warnings=d.warnings, einvoice=d.einvoice)
    doc.rebuild_text()
    return doc


# ------------------------------------------------------------------ a document type's values as JSON Schema
_SIMPLE = {"string": "string", "address": "string", "phone": "string", "email": "string", "number": "number",
           "currency": "number", "percentage": "number", "boolean": "boolean", "checkbox": "boolean",
           "signature": "boolean", "date": "string", "datetime": "string", "enum": "string", "object": "object"}


def _value_schema(f: FieldDef) -> dict:
    s: dict[str, Any] = {}
    if f.label:
        s["title"] = f.label
    if f.description:
        s["description"] = f.description
    if f.type == "table":
        s.update(type=["array", "null"], items={"type": "object", "properties": {
            c.name: _value_schema(c) for c in f.columns}})
    elif f.type == "multienum":
        s.update(type=["array", "null"], items={"type": "string", **({"enum": f.enumValues}
                                                                     if f.enumValues and not f.allowOther else {})})
    else:
        s["type"] = [_SIMPLE.get(f.type, "string"), "null"]
        if f.type == "enum" and f.enumValues and not f.allowOther:
            s["enum"] = [*f.enumValues, None]
        elif f.type == "enum" and f.enumValues:
            s["examples"] = f.enumValues
        if f.type == "date":
            s["format"] = "date"
        elif f.type == "email":
            s["format"] = "email"
        elif f.type == "datetime":
            s["pattern"] = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"
    if f.regex:
        # JSON Schema patterns are ECMA-262: Python-only syntax (inline flags, named groups) stays a hint
        python_only = "(?" in f.regex and not re.search(r"\(\?[:=!]", f.regex)
        s["x-pattern" if python_only else "pattern"] = f.regex
    s["x-docflow"] = {k: v for k, v in (("type", f.type), ("method", f.method), ("required", f.required or None),
                                         ("writeAs", f.output), ("format", f.format)) if v}
    return s


def values_json_schema(schema: FieldSchema, type_id: Optional[str] = None, version: Optional[str] = None) -> dict:
    """JSON Schema of one document type's values, as the fields endpoints return them ({name: value})."""
    out: dict[str, Any] = {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": schema.name,
                           "type": "object", "properties": {f.name: _value_schema(f) for f in schema.fields}}
    if schema.description:
        out["description"] = schema.description
    req = [f.name for f in schema.fields if f.required]
    if req:
        out["required"] = req
    meta = {k: v for k, v in (("type", type_id), ("version", version), ("checks", schema.validation or None)) if v}
    if meta:
        out["x-docflow"] = meta
    return out
