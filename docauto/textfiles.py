"""The built-in reader for files read as files (4.0, ING-1), and the layout every such file gets.

TextFileReader reads text, CSV, JSON, Markdown and e-mail (.eml) files with Python's standard library only: nothing
to install, nothing leaves the server. Word, Excel, PowerPoint, HTML and Outlook (.msg) files are read by the Docling
reader, a separate service (hosts/docling), and come back in the same shape.

These files have no page images. lay_out_text() puts their lines on one "text-only" page per page of the file, in
reading order, each line a row and each word at its place in the line, so the rest of DocFlow (grounding, the rules
extractor, model v2's evidence and Markdown offsets) works as it does for scans. The boxes are only that layout:
model v2 leaves them out for text-only pages, and the page-image route has no pages for these files.
"""
from __future__ import annotations

import csv
import email
import email.policy
import io
import json
import re
from html.parser import HTMLParser
from typing import Any, Optional

from .errors import InvalidInput
from .filetypes import TEXT_TYPES
from .models import BBox, Block, Cell, DocumentResult, Line, Page, Table, Word
from .provider import Capability, OcrProvider, ProviderInfo, RecognizeRequest

MAX_LINES = 20000          # a longer file is read up to here, with a warning
_ZERO = BBox(x=0, y=0, w=0, h=0)

TEXT_FILES_INFO = ProviderInfo(
    id="text-files", displayName="Text, CSV, JSON, Markdown and e-mail files", version="1.0.0",
    vendor="Oneofficeautomation", tier=1, kind="ocr", capabilities=[Capability.FILE_TEXT, Capability.TABLES],
    languages=["*"], runsLocally=True, creditCostPerPage={"file_text": 0, "tables": 0},
    supportedMimeTypes=sorted(set(TEXT_TYPES.values())), optionPack="core", contractVersion="2.0",
    license="Included with DocFlow (Python's standard library)",
)


def decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("cp1252", errors="replace")


class _HtmlText(HTMLParser):
    """The text of an HTML e-mail body: one line per paragraph, row or list item; cells side by side."""
    BREAK = {"p", "br", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag in self.BREAK:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def html_to_text(html: str) -> str:
    p = _HtmlText()
    p.feed(html)
    p.close()
    return p.text()


class TextFileReader(OcrProvider):
    """Reads a text-like file (TEXT_TYPES) into one page of lines; CSV files also into a table."""

    def recognize(self, req: RecognizeRequest) -> DocumentResult:
        if req.source_bytes is None:
            raise InvalidInput("the text reader needs the file itself", self.info.id)
        mime = req.mime_type or "text/plain"
        page = Page(pageNumber=1, width=1, height=1, textOnly=True)
        doc = DocumentResult(documentId=req.document_id, pages=[page])
        if mime == "text/csv":
            self._csv(decode(req.source_bytes), page)
        elif mime == "application/json":
            self._json(decode(req.source_bytes), page, doc)
        elif mime == "message/rfc822":
            self._email(req.source_bytes, page, doc)
        elif mime == "text/markdown":
            self._lines(decode(req.source_bytes), page, markdown=True)
        else:
            self._lines(decode(req.source_bytes), page)
        if len(page.lines) > MAX_LINES:
            del page.lines[MAX_LINES:]
            doc.warnings.append(f"The file has more than {MAX_LINES} lines: only the first {MAX_LINES} were read")
        doc.rebuild_text()
        return doc

    @staticmethod
    def _add(page: Page, text: str, block: Optional[int] = None) -> None:
        text = text.rstrip()
        if not text.strip():
            return
        page.lines.append(Line(text=text, bbox=_ZERO, confidence=1.0))
        if block is not None:
            page.blocks[block].lineIndexes.append(len(page.lines) - 1)

    def _lines(self, text: str, page: Page, markdown: bool = False) -> None:
        for raw in text.splitlines():
            m = re.match(r"^\s{0,3}(#{1,6})\s+(.*)$", raw) if markdown else None
            if m:
                page.blocks.append(Block(type="title", text=m.group(2).strip()))
                self._add(page, m.group(2).strip(), len(page.blocks) - 1)
            else:
                self._add(page, raw)

    def _csv(self, text: str, page: Page) -> None:
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)][:MAX_LINES]
        if not rows:
            return
        cols = max(len(r) for r in rows)
        table = Table(rows=len(rows), cols=cols)
        page.blocks.append(Block(type="table"))
        b = len(page.blocks) - 1
        for ri, r in enumerate(rows):
            for ci, value in enumerate(r):
                table.cells.append(Cell(row=ri, col=ci, text=value.strip(), isHeader=ri == 0, confidence=1.0))
            self._add(page, " ".join(v.strip() for v in r if v.strip()), b)
        page.tables.append(table)

    def _json(self, text: str, page: Page, doc: DocumentResult) -> None:
        try:
            data = json.loads(text)
        except ValueError as e:
            doc.warnings.append(f"Not valid JSON ({e}): read as text")
            self._lines(text, page)
            return

        def walk(value: Any, path: str) -> None:
            if isinstance(value, dict):
                for k, v in value.items():
                    walk(v, f"{path}.{k}" if path else str(k))
            elif isinstance(value, list):
                for i, v in enumerate(value):
                    walk(v, f"{path}[{i}]")
            else:
                shown = "" if value is None else str(value).replace("\n", " ")
                self._add(page, f"{path}: {shown}" if path else shown)

        walk(data, "")

    def _email(self, data: bytes, page: Page, doc: DocumentResult) -> None:
        msg = email.message_from_bytes(data, policy=email.policy.default)
        for h in ("From", "To", "Cc", "Date", "Subject"):
            if msg.get(h):
                self._add(page, f"{h}: {str(msg.get(h)).strip()}")
        body = msg.get_body(preferencelist=("plain", "html"))
        if body is not None:
            content = body.get_content()
            if body.get_content_type() == "text/html":
                content = html_to_text(content)
            for raw in content.splitlines():
                self._add(page, raw)
        names = [f"{a.get_filename() or 'unnamed'} ({a.get_content_type()})" for a in msg.iter_attachments()]
        if names:
            doc.warnings.append("Attachments not read with the message (an e-mail with its attachments as one case "
                                "comes later): " + ", ".join(names))


def lay_out_text(doc: DocumentResult) -> None:
    """Lay the lines of text-only pages out in reading order (see the module's description). Pages that were read
    from images keep their boxes; a page already laid out is left as it is."""
    for page in doc.pages:
        boxed = any(l.bbox.w > 0 or l.bbox.h > 0 for l in page.lines)
        if boxed:
            continue
        if not page.lines:
            page.textOnly = True
            continue
        page.textOnly = True
        n = len(page.lines)
        row = 1.0 / n
        widest = max(len(l.text) for l in page.lines) or 1
        for i, line in enumerate(page.lines):
            y, h = i * row + row * 0.1, row * 0.8
            line.bbox = BBox(x=0, y=y, w=max(len(line.text), 1) / widest, h=h)
            if line.wordIndexes:          # words given without boxes: put each where it is in the line
                at = 0
                for wi in line.wordIndexes:
                    w = page.words[wi]
                    pos = line.text.find(w.text, at)
                    pos = at if pos < 0 else pos
                    w.bbox = BBox(x=pos / widest, y=y, w=max(len(w.text), 1) / widest, h=h)
                    at = pos + len(w.text)
            else:
                for m in re.finditer(r"\S+", line.text):
                    line.wordIndexes.append(len(page.words))
                    page.words.append(Word(text=m.group(0), confidence=line.confidence,
                                           bbox=BBox(x=m.start() / widest, y=y, w=len(m.group(0)) / widest, h=h)))
        for b in page.blocks:
            boxes = [page.lines[i].bbox for i in b.lineIndexes if 0 <= i < n]
            if boxes and b.bbox is None:
                b.bbox = _union(boxes)
        for t, b in zip(page.tables, [b for b in page.blocks if b.type == "table"]):
            if (t.bbox is None or (t.bbox.w == 0 and t.bbox.h == 0)) and b.bbox is not None:
                t.bbox = b.bbox


def _union(boxes: list[BBox]) -> BBox:
    x0, y0 = min(b.x for b in boxes), min(b.y for b in boxes)
    x1, y1 = max(b.x + b.w for b in boxes), max(b.y + b.h for b in boxes)
    return BBox(x=x0, y=y0, w=x1 - x0, h=y1 - y0)
