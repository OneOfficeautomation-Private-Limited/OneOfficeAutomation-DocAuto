"""Docling's document as DocFlow's model v2 (plug-in contract 2.0). Standard library only, so it is tested without
Docling: it reads items the way Docling gives them (iterate_items() pairs; each item's label, text, provenance and,
for tables, data.table_cells), not Docling's classes.

What a document becomes, page by page in reading order:
- a title or section header: a title block and its line (DocFlow writes it as a Markdown heading);
- text, list items, captions and other text: one line per line of text;
- a table: the table and its cells, and one line per row (the row's cells side by side) inside a table block, so
  DocFlow finds values in rows as it does on a scanned page, writes the table in its place in the Markdown, and points
  the row's words at the cells.
Office files have no page images: pages are text-only (DocFlow lays the lines out and leaves boxes out of model v2).
PowerPoint slides keep their slide number as the page when Docling gives one.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

TITLE_LABELS = {"title", "section_header"}
SKIP_LABELS = {"picture", "chart", "page_header", "page_footer", "key_value_region", "form", "formula"}


def _label(item: Any) -> str:
    lab = getattr(item, "label", "")
    return str(getattr(lab, "value", lab) or "").lower()


def _page(item: Any) -> int:
    prov = getattr(item, "prov", None) or []
    try:
        return int(getattr(prov[0], "page_no", 1) or 1) if prov else 1
    except (TypeError, ValueError):
        return 1


def _cells(item: Any) -> list[dict]:
    data = getattr(item, "data", None)
    out = []
    for c in getattr(data, "table_cells", None) or []:
        out.append({"row": int(getattr(c, "start_row_offset_idx", 0)), "col": int(getattr(c, "start_col_offset_idx", 0)),
                    "rowSpan": int(getattr(c, "row_span", 1) or 1), "colSpan": int(getattr(c, "col_span", 1) or 1),
                    "text": str(getattr(c, "text", "") or "").strip(),
                    "header": bool(getattr(c, "column_header", False) or getattr(c, "row_header", False))})
    return out


def to_model_v2(items: Iterable[tuple[Any, int]], document_id: str, engine: str = "docling",
                languages: Optional[list[str]] = None) -> dict:
    """Model v2 (schemaVersion 2.0) of Docling's items, as plain JSON."""
    pages: dict[int, dict[str, int]] = {}       # page -> counters (l, b, t)
    elements: list[dict] = []

    def counters(n: int) -> dict[str, int]:
        return pages.setdefault(n, {"l": 0, "b": 0, "t": 0})

    def line(n: int, text: str, parent: Optional[str]) -> None:
        k = counters(n)
        e = {"id": f"p{n}.l{k['l']}", "kind": "line", "page": n, "text": text, "engine": engine, "confidence": 1.0}
        if parent:
            e["parent"] = parent
        elements.append(e)
        k["l"] += 1

    def block(n: int, kind: str, text: str) -> str:
        k = counters(n)
        bid = f"p{n}.b{k['b']}"
        elements.append({"id": bid, "kind": "block", "page": n, "text": text, "blockType": kind, "engine": engine})
        k["b"] += 1
        return bid

    for item, _level in items:
        label, n = _label(item), _page(item)
        if label in SKIP_LABELS:
            continue
        if label == "table" or getattr(item, "data", None) is not None and getattr(item.data, "table_cells", None):
            cells = _cells(item)
            if not cells:
                continue
            k = counters(n)
            tid = f"p{n}.t{k['t']}"
            k["t"] += 1
            rows = max(c["row"] + c["rowSpan"] for c in cells)
            cols = max(c["col"] + c["colSpan"] for c in cells)
            elements.append({"id": tid, "kind": "table", "page": n, "text": "", "rows": rows, "cols": cols,
                             "engine": engine})
            seen = set()
            for c in cells:
                if (c["row"], c["col"]) in seen:
                    continue
                seen.add((c["row"], c["col"]))
                elements.append({"id": f"{tid}.r{c['row']}c{c['col']}", "kind": "cell", "page": n, "text": c["text"],
                                 "parent": tid, "row": c["row"], "col": c["col"], "rowSpan": c["rowSpan"],
                                 "colSpan": c["colSpan"], "header": c["header"], "engine": engine,
                                 "confidence": 1.0})
            bid = block(n, "table", "")
            for r in range(rows):
                text = " ".join(c["text"] for c in sorted((c for c in cells if c["row"] == r), key=lambda c: c["col"])
                                if c["text"])
                if text:
                    line(n, text, bid)
            continue
        text = str(getattr(item, "text", "") or "").strip()
        if not text:
            continue
        if label in TITLE_LABELS:
            line(n, text, block(n, "title", text))
            continue
        for part in text.splitlines():
            if part.strip():
                line(n, part.strip(), None)
    numbers = sorted(pages) or [1]
    return {"schemaVersion": "2.0", "documentId": document_id, "languages": languages or [],
            "pages": [{"number": n, "width": 1, "height": 1, "textOnly": True, "engine": engine} for n in numbers],
            "elements": elements, "markdown": "", "fields": []}
