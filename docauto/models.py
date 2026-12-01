"""Normalized data contracts (DocumentResult 1.0, FieldSchema 1.0).

Every engine option maps its output into these models. Bots, the Validation
Station and the REST API only ever see these types, never vendor payloads.

Conventions:
* Coordinates are normalized 0-1 relative to page width/height, origin top-left.
* Confidence is 0-1 or None (never invented).
"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

SCHEMA_VERSION = "1.0"


class BBox(BaseModel):
    x: float
    y: float
    w: float
    h: float


class Word(BaseModel):
    text: str
    bbox: BBox
    confidence: Optional[float] = None


class Line(BaseModel):
    text: str
    bbox: BBox
    confidence: Optional[float] = None
    language: Optional[str] = None
    direction: Literal["ltr", "rtl"] = "ltr"
    handwritten: bool = False
    wordIndexes: list[int] = Field(default_factory=list)


class Block(BaseModel):
    type: Literal["paragraph", "title", "header", "footer", "list", "figure", "table", "other"] = "paragraph"
    text: str = ""
    bbox: Optional[BBox] = None
    lineIndexes: list[int] = Field(default_factory=list)


class Cell(BaseModel):
    row: int
    col: int
    rowSpan: int = 1
    colSpan: int = 1
    text: str = ""
    isHeader: bool = False
    bbox: Optional[BBox] = None
    confidence: Optional[float] = None


class Table(BaseModel):
    rows: int
    cols: int
    cells: list[Cell] = Field(default_factory=list)
    bbox: Optional[BBox] = None
    confidence: Optional[float] = None

    def to_matrix(self) -> list[list[str]]:
        grid = [["" for _ in range(self.cols)] for _ in range(self.rows)]
        for c in self.cells:
            if c.row < self.rows and c.col < self.cols:
                grid[c.row][c.col] = c.text
        return grid


class Barcode(BaseModel):
    """A machine-readable code found on the page (the core's OpenCV reader: QR codes)."""
    type: str = "qr"
    text: str = ""
    bbox: Optional[BBox] = None


class KeyValue(BaseModel):
    key: str
    value: str = ""
    keyBbox: Optional[BBox] = None
    valueBbox: Optional[BBox] = None
    confidence: Optional[float] = None


class Page(BaseModel):
    pageNumber: int
    width: float
    height: float
    unit: Literal["pixel", "point", "inch"] = "pixel"
    rotation: float = 0.0
    blocks: list[Block] = Field(default_factory=list)
    lines: list[Line] = Field(default_factory=list)
    words: list[Word] = Field(default_factory=list)
    tables: list[Table] = Field(default_factory=list)
    keyValuePairs: list[KeyValue] = Field(default_factory=list)
    barcodes: list[Barcode] = Field(default_factory=list)
    # 4.0: a page of a file read as a file (Office, HTML, text, e-mail): no image, and its boxes are only a layout
    # of the lines in reading order (docauto.textfiles.lay_out_text), so model v2 leaves them out
    textOnly: bool = False


class Classification(BaseModel):
    label: str
    confidence: Optional[float] = None
    candidates: list[dict[str, Any]] = Field(default_factory=list)


class FieldValidation(BaseModel):
    passed: bool = True
    errors: list[str] = Field(default_factory=list)


class Location(BaseModel):
    """Where a value was found on the pages (see docauto.grounding)."""
    page: Optional[int] = None
    bbox: Optional[BBox] = None
    grounded: bool = False


class RowLocation(Location):
    """One table row: the union of its cells, and each cell found."""
    row: int
    cells: dict[str, Location] = Field(default_factory=dict)


class ExtractedField(BaseModel):
    name: str
    type: str = "string"
    value: Any = None
    rawText: Optional[str] = None
    confidence: Optional[float] = None
    page: Optional[int] = None
    bbox: Optional[BBox] = None
    providerId: str = ""
    validation: FieldValidation = Field(default_factory=FieldValidation)
    corrected: bool = False
    originalValue: Any = None
    # grounding: True = the value was found on the page (page + bbox point at it), False = not found,
    # None = not checked (empty value, booleans). groundedBy: "ocr" (page words), "qr" (e-invoice QR code), "image" (4.2: from the page image by an AI engine),
    # "einvoice-xml" (the invoice's own XML, no page location)
    grounded: Optional[bool] = None
    groundedBy: Optional[str] = None
    readConfidence: Optional[float] = None   # how sure the reading was, kept when a reviewer confirms (accuracy)
    writeAs: Optional[str] = None     # the field's "write as" (FieldDef.output), kept so corrected values are written the same way
    notes: list[str] = Field(default_factory=list)   # soft notes (a value outside the choices, a pattern to check)
    rowLocations: Optional[list[RowLocation]] = None   # table fields: where each row and cell is

    def out(self) -> Any:
        """The value as results, exports and deliveries write it: by the field's "write as", else as read."""
        from .normalize import write_as
        w = write_as(self.value, self.type, self.writeAs)
        return self.value if w is None else w


class ReviewStatus(str, Enum):
    not_required = "not_required"
    pending = "pending"
    in_review = "in_review"
    completed = "completed"
    rejected = "rejected"


class ReviewReason(BaseModel):
    """Why a document goes to review, in plain words (docauto.scoring decides; DocFlow adds its rules).

    field: the field concerned, None for the whole document. reason: low_confidence | required_missing |
    validation | not_grounded | check_failed | document_confidence | rule | unclassified | prompt_injection.
    threshold/confidence:
    0-1, for the confidence reasons. fields: the fields a failed check names."""
    field: Optional[str] = None
    reason: str
    message: str = ""
    threshold: Optional[float] = None
    confidence: Optional[float] = None
    fields: list[str] = Field(default_factory=list)
    rule: Optional[str] = None


class Review(BaseModel):
    required: bool = False
    status: ReviewStatus = ReviewStatus.not_required
    reviewer: Optional[str] = None
    completedAt: Optional[datetime] = None
    reasons: list[ReviewReason] = Field(default_factory=list)


class ProvenanceStep(BaseModel):
    stage: Literal["preprocess", "digitize", "structure", "classify", "extract", "validate"]
    providerId: str
    providerVersion: str = ""
    durationMs: int = 0
    pages: int = 0
    credits: float = 0.0
    fallbackFrom: Optional[str] = None
    model: Optional[str] = None           # the engine's model (AI extraction)
    selected: Optional[bool] = None       # escalated extraction: whether this attempt's result was kept


class Provenance(BaseModel):
    steps: list[ProvenanceStep] = Field(default_factory=list)


class Source(BaseModel):
    fileName: Optional[str] = None
    mimeType: Optional[str] = None
    sha256: Optional[str] = None
    pageCount: Optional[int] = None


class InjectionFinding(BaseModel):
    """Text in a document addressed to an AI (docauto.injection, GOV-3). kind: instruction | chat_tokens |
    hidden_text | custom. text: the words found (hidden characters spelled out). element: the line, p<n>.l<i>.
    review: whether it sends the document to review (setting security.prompt_injection)."""
    kind: str
    text: str = ""
    page: Optional[int] = None
    element: Optional[str] = None
    review: bool = True


class DocumentResult(BaseModel):
    schemaVersion: str = SCHEMA_VERSION
    documentId: str
    source: Source = Field(default_factory=Source)
    text: str = ""
    languages: list[str] = Field(default_factory=list)
    classification: Optional[Classification] = None
    pages: list[Page] = Field(default_factory=list)
    fields: list[ExtractedField] = Field(default_factory=list)
    confidence: Optional[float] = None
    review: Review = Field(default_factory=Review)
    provenance: Provenance = Field(default_factory=Provenance)
    warnings: list[str] = Field(default_factory=list)
    raw: Optional[dict[str, Any]] = None
    einvoice: Optional[dict[str, Any]] = None   # e-invoice data read from XML or a QR code (docauto.einvoice)
    injection: list[InjectionFinding] = Field(default_factory=list)   # text addressed to an AI (GOV-3)

    def rebuild_text(self) -> None:
        self.text = "\f".join("\n".join(l.text for l in p.lines) for p in self.pages)

    def mean_line_confidence(self) -> Optional[float]:
        vals = [l.confidence for p in self.pages for l in p.lines if l.confidence is not None]
        return sum(vals) / len(vals) if vals else None


# ---------------------------------------------------------------- FieldSchema

FieldType = Literal["string", "number", "currency", "date", "boolean", "enum", "table", "object",
                    "datetime", "percentage", "email", "phone", "address", "checkbox", "signature", "multienum"]
# how a field is read: extract = copied as printed; infer = worked out from the whole document (AI reading only:
# a summary, "is it overdue?"); classify = one of enumValues picked to fit (AI reading only)
FieldMethod = Literal["extract", "infer", "classify"]


class FieldDef(BaseModel):
    name: str
    type: FieldType = "string"
    label: Optional[str] = None
    description: Optional[str] = None
    required: bool = False
    enumValues: list[str] = Field(default_factory=list)
    format: Optional[str] = None
    regex: Optional[str] = None
    aliases: list[str] = Field(default_factory=list)
    columns: list["FieldDef"] = Field(default_factory=list)
    confidenceThreshold: Optional[float] = None
    method: FieldMethod = "extract"
    enumDescriptions: dict[str, str] = Field(default_factory=dict)   # what each choice means (AI reading picks by it)
    allowOther: bool = False          # a value outside enumValues is kept with a note, not an error
    patternSeverity: Literal["error", "warn", "off"] = "error"   # what a failed regex does: review / note / nothing
    output: Optional[str] = None      # "write as": how the value is written in results (see docauto.normalize.write_as)
    # rules extractor: where to look when no label is printed. "header_company": the company name at the top of
    # page 1 (the issuer of an invoice or receipt), at modest confidence so a person checks it
    fallback: Optional[Literal["header_company"]] = None


class FieldSchema(BaseModel):
    id: Optional[str] = None
    name: str
    description: Optional[str] = None
    documentLanguages: list[str] = Field(default_factory=list)
    fields: list[FieldDef]
    validation: list[str] = Field(
        default_factory=list,
        description="Cross-field rules, Python-like expressions over field names, e.g. 'total >= subtotal'",
    )
