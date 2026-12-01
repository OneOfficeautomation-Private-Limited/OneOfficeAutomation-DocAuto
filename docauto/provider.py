"""Engine option contract. Every option pack (Tier 1/2/3) implements these classes.

A provider is *pure mapping*: call the engine, map to DocumentResult. Routing,
retries, policy and metering are handled by the core service.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from PIL import Image

from .models import Classification, DocumentResult, ExtractedField, FieldSchema


class Capability(str, Enum):
    OCR_PRINTED = "ocr_printed"
    OCR_HANDWRITING = "ocr_handwriting"
    SCREEN_OCR = "screen_ocr"
    LAYOUT = "layout"
    TABLES = "tables"
    KEY_VALUE = "key_value"
    SELECTION_MARKS = "selection_marks"
    BARCODES = "barcodes"
    CLASSIFY = "classify"
    SPLIT = "split"                      # 3.4.0: a cloud service recognises and splits a whole file at once
    EXTRACT_SCHEMA = "extract_schema"
    PREBUILT_MODELS = "prebuilt_models"
    SEARCHABLE_PDF = "searchable_pdf"
    FILE_TEXT = "file_text"              # 4.0: reads a file as a file (Office, HTML, text, e-mail), not page images


# ---------------------------------------------------------------- plug-in contract 2.0 (4.0, ADR-003, ARC-2)
CONTRACT_VERSION = "2.0"
#: the six kinds of plug-in. Readers turn a file into a document, classifiers say what a file or its parts are,
#: extractors read fields, checks judge them, sources bring files in and destinations deliver results.
PLUGIN_KINDS = ("source", "reader", "classifier", "extractor", "check", "destination")
#: a plug-in kind as the engine kind the pipeline and API v1 use (contract 1.0 manifests name these directly)
ENGINE_KIND = {"reader": "ocr", "classifier": "classify", "extractor": "extraction"}
PLUGIN_KIND = {v: k for k, v in ENGINE_KIND.items()}
RUNTIMES = ("inprocess", "http")       # inside DocFlow, or a separate service called over HTTP (plugin_http.py)
DOCUMENT_JSON = "application/vnd.oneoffice.document+json"   # a read document (model v2; v1 inside DocFlow)
FIELDS_JSON = "application/vnd.oneoffice.fields+json"       # the fields an extractor read
PARTS_JSON = "application/vnd.oneoffice.parts+json"         # a file's parts and types, from a classifier
DEFAULT_OUTPUTS = {"reader": [DOCUMENT_JSON], "extractor": [FIELDS_JSON], "classifier": [PARTS_JSON]}


@dataclass
class ProviderInfo:
    id: str
    displayName: str
    version: str
    vendor: str
    tier: int
    kind: str                       # engine kind: "ocr" | "classify" | "extraction" (see pluginKind)
    capabilities: list[Capability]
    languages: list[str]
    runsLocally: bool
    regions: list[str] = field(default_factory=list)
    creditCostPerPage: dict[str, float] = field(default_factory=dict)   # credits per costUnit, by capability
    supportedMimeTypes: list[str] = field(default_factory=list)
    maxPagesPerRequest: Optional[int] = None
    credentialTypes: list[str] = field(default_factory=list)
    optionPack: str = ""            # tier1_opensource | tier2_cloud | tier3_ai
    # contract 2.0 (4.0); a contract 1.0 manifest gets them worked out from the fields above
    pluginKind: str = ""            # one of PLUGIN_KINDS
    contractVersion: str = "1.0"
    runtime: str = "inprocess"      # one of RUNTIMES
    offline: Optional[bool] = None  # needs no internet (default: runsLocally)
    inputs: list[str] = field(default_factory=list)    # media types it takes
    outputs: list[str] = field(default_factory=list)   # media types it gives
    configSchema: dict[str, Any] = field(default_factory=dict)   # its settings, as JSON Schema
    costUnit: str = "page"
    license: str = ""
    masksPersonalData: bool = False   # it masks personal data itself (the AI gateway): DocFlow does not mask before it

    def __post_init__(self) -> None:
        if not self.pluginKind:
            self.pluginKind = PLUGIN_KIND.get(self.kind, self.kind)
        if self.offline is None:
            self.offline = self.runsLocally
        if not self.inputs:
            self.inputs = ([DOCUMENT_JSON] if self.pluginKind == "extractor" else list(self.supportedMimeTypes))
        if not self.outputs:
            self.outputs = list(DEFAULT_OUTPUTS.get(self.pluginKind, []))
        if not self.supportedMimeTypes and self.pluginKind in ("reader", "classifier"):
            self.supportedMimeTypes = [i for i in self.inputs if not i.startswith("application/vnd.oneoffice")]
        if not self.configSchema:
            self.configSchema = {"type": "object", "properties": {}}

    def cost(self, capabilities: list[Capability]) -> float:
        if not capabilities:
            return min(self.creditCostPerPage.values(), default=0.0)
        return max((self.creditCostPerPage.get(c.value, 0.0) for c in capabilities), default=0.0)

    def supports_languages(self, langs: list[str]) -> bool:
        """An engine that reads at least one of the languages may be used (it reads what it can; one that reads more
        of them is preferred, see coverage)."""
        if not langs or "*" in self.languages:
            return True
        return any(l in self.languages for l in langs)

    def coverage(self, langs: list[str]) -> float:
        """The share of the languages this engine reads (1.0: all of them, or no languages asked for)."""
        if not langs or "*" in self.languages:
            return 1.0
        return sum(1 for l in langs if l in self.languages) / len(langs)

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["capabilities"] = [c.value for c in self.capabilities]
        return d


@dataclass
class ProviderContext:
    config: dict[str, Any]
    credentials: dict[str, Any]
    tenant_id: str = "default"
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("docauto.provider"))


@dataclass
class RecognizeRequest:
    document_id: str
    pages: list[Image.Image]
    languages: list[str] = field(default_factory=list)
    capabilities: list[Capability] = field(default_factory=lambda: [Capability.OCR_PRINTED])
    options: dict[str, Any] = field(default_factory=dict)
    source_bytes: Optional[bytes] = None   # original file (cloud engines prefer native PDF)
    mime_type: Optional[str] = None


@dataclass
class HealthStatus:
    ok: bool
    message: str = ""


class BaseProvider:
    """Common lifecycle. Option packs subclass OcrProvider or ExtractionProvider."""

    info: ProviderInfo  # set by registry from manifest.json

    def init(self, ctx: ProviderContext) -> None:
        self.ctx = ctx

    def health_check(self) -> HealthStatus:
        return HealthStatus(True, "ok")

    def dispose(self) -> None:
        pass


@dataclass
class Segment:
    """One part of a file as a recognise-and-split service sees it: its type (the service's own name for it; None:
    none of them), its pages (1-based) and the service's confidence (None: the service gives none)."""
    label: Optional[str]
    pages: list[int]
    confidence: Optional[float] = None


class SplitProvider(BaseProvider):
    """A cloud service that recognises and splits a whole file (3.4.0): Azure Content Understanding, Google Document
    AI splitters and classifiers, Amazon Bedrock Data Automation. It sees the file itself, not its text."""

    def split(self, data: bytes, mime: str, page_count: int, labels: list[str],
              descriptions: Optional[dict[str, str]] = None, segment: bool = True) -> list[Segment]:
        """The file's parts. `labels` and `descriptions` are the process's types; `segment` False: the file is one
        document (one part for all of it)."""
        raise NotImplementedError  # pragma: no cover - interface


class OcrProvider(BaseProvider):
    def recognize(self, req: RecognizeRequest) -> DocumentResult:  # pragma: no cover - interface
        raise NotImplementedError


@dataclass
class ExtractRequest:
    document: DocumentResult
    schema: FieldSchema
    images: list[Image.Image] = field(default_factory=list)
    instructions: Optional[str] = None
    model: Optional[str] = None            # use this model instead of the engine's own (escalation)
    # 4.2 (PAR-3): the file as it came in, for engines that read it themselves (Claude and Gemini read a PDF)
    source_bytes: Optional[bytes] = None
    mime_type: Optional[str] = None


class ExtractionProvider(BaseProvider):
    def extract(self, req: ExtractRequest) -> list[ExtractedField]:  # pragma: no cover - interface
        raise NotImplementedError

    def classify(self, doc: DocumentResult, labels: list[str],
                 descriptions: Optional[dict[str, str]] = None) -> Classification:
        """One of `labels` (or "other"); `descriptions` gives each label's plain-words description (3.4.0)."""
        raise NotImplementedError
