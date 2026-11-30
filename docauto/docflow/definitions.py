"""What a process and a document type are: the settings models and shared constants."""
from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from ..filetypes import FILE_MIMES, FOLDER_EXTENSIONS
from ..models import FieldDef, FieldSchema

log = logging.getLogger("docauto.docflow")
# 4.0: Office, HTML, text and e-mail files too, read as files (docauto.filetypes)
READABLE_MIME = {"application/pdf", "image/png", "image/jpeg", "image/tiff", "image/bmp", "image/webp", "application/xml",
                 "text/xml", *FILE_MIMES}
SUPPORTED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".xml", *FOLDER_EXTENSIONS}
INBOX_ID = "smart-inbox"


def teach_max_samples() -> int:
    """How many example files Teach from samples reads (DOCAUTO_TEACH_MAX_SAMPLES, 5 by default, 1 to 20)."""
    try:
        return max(1, min(20, int(os.environ.get("DOCAUTO_TEACH_MAX_SAMPLES") or 5)))
    except ValueError:
        return 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slug(name: str, fallback: str = "item") -> str:
    """An id from a name: Latin letters and digits joined by -. A name with none (another script, such as
    "فواتير الموردين") gets the fallback and a short random part, so two such names never share an id."""
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or f"{fallback}-{uuid.uuid4().hex[:8]}")[:40]


def _field_name_ok(name: str) -> bool:
    """A field name: letters of any script, digits and _, not starting with a digit (a Python identifier, so
    checks such as 'total >= subtotal' can use it)."""
    return bool(name) and name.isidentifier()


def _snake(label: str) -> str:
    s = re.sub(r"[^\w]+", "_", label).strip("_").lower()
    return s if s and (s[0].isalpha() or s[0] == "_") else ""


# ================================================================== models
class LearnedLabels(BaseModel):
    enabled: bool = True
    aliases: dict[str, list[str]] = Field(default_factory=dict)


class DocType(BaseModel):
    id: str = ""
    name: str
    description: str = ""
    category: str = "custom"           # invoice | purchase_order | receipt | bank_statement | id_document | custom
    languages: list[str] = Field(default_factory=list)   # empty: the languages offered on this server
    dateOrder: Optional[str] = None     # DMY | MDY | YMD: how numeric dates of this type are read (None: server setting)
    decimalMark: Optional[str] = None   # "." | ",": the decimal mark of this type's amounts (None: server setting)
    keywords: list[str] = Field(default_factory=list)   # words that identify this type on a page
    fields: list[FieldDef] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)     # cross-field expressions
    learning: LearnedLabels = Field(default_factory=LearnedLabels)
    # teaching examples: approved documents whose right values AI reading sees as examples (like labelled samples)
    examples: list[str] = Field(default_factory=list)
    version: int = 1
    createdAt: str = ""
    updatedAt: str = ""

    def schema(self) -> FieldSchema:
        learned = self.learning.aliases if self.learning.enabled else {}
        fields = []
        for f in self.fields:
            f2 = f.model_copy(deep=True)
            f2.aliases += [a for a in learned.get(f.name, []) if a not in f2.aliases]
            fields.append(f2)
        return FieldSchema(id=f"doctype:{self.id}", name=self.name, description=self.description,
                           documentLanguages=self.languages, fields=fields, validation=self.checks)

    def recognition_terms(self) -> list[tuple[str, float]]:
        """Weighted terms used to recognise this type on a page."""
        terms: list[tuple[str, float]] = [(k, 3.0) for k in self.keywords]
        terms += [(w, 1.5) for w in re.split(r"[\s/_-]+", self.name) if len(w) > 3]
        for f in self.fields:
            for part in (f.label or "").split("/"):
                if part.strip():
                    terms.append((part.strip(), 2.0 if f.required else 1.0))
            terms += [(a, 0.8) for a in f.aliases]
        return terms


class EngineChoice(BaseModel):
    option: Literal["tier1_opensource", "tier2_cloud", "tier3_ai"] = "tier1_opensource"
    ocrProvider: str = "auto"
    extractionProvider: str = "auto"
    capabilities: list[str] = Field(default_factory=lambda: ["ocr_printed"])
    # cloud AI models: mask IDs, IBANs, phones and e-mails in the text (None = the server/tenant setting, on).
    # Page images cannot be masked: with masking on they are only sent when allowImages is true.
    maskPii: Optional[bool] = None
    allowImages: bool = False
    # most to spend on cloud and AI engines in a calendar month (in the price currency, docauto.costs); once reached,
    # the process reads with the engines on this server until the month ends. None = no limit
    monthlyBudget: Optional[float] = None
    # an engine per document type of the process (doc type id -> extraction engine id); others use extractionProvider
    extractionByType: dict[str, str] = Field(default_factory=dict)


class ClassifySettings(BaseModel):
    mode: Literal["single", "auto"] = "single"   # single: every document is the flow's (first) doc type
    split: bool = False                          # split mixed batches into one document per part
    minScore: float = 2.0                        # below this a page is 'unclassified' -> Review Desk
    # a document that fits none of the types: review (a person chooses the type), other (kept as an Other document,
    # its text and labelled values, and delivered), reject (marked invalid, with the reason)
    whenNoType: Literal["review", "other", "reject"] = "review"
    # single mode: check the document looks like the process's type (its recognition words score minScore or more);
    # one that does not is handled like a document that fits no type
    checkType: bool = False


class ReviewSettings(BaseModel):
    # 3.4.1: how much goes to a person. unsure: values under the confidence thresholds (as before); all: every
    # document, for a new process's first weeks; none: nothing for confidence alone (failed checks and missing or
    # invalid values still go)
    mode: Literal["unsure", "all", "none"] = "unsure"
    fieldConfidence: float = 0.85
    documentConfidence: float = 0.80
    fieldThresholds: dict[str, float] = Field(default_factory=dict)   # {field name: 0-1}, over fieldConfidence
    slaHours: float = 24
    slaWebhook: str = ""


class Rule(BaseModel):
    id: str = ""
    # ksa_vat is the "tax" check with the Saudi preset (kept for processes saved before 3.3)
    type: Literal["duplicate", "lookup", "ksa_vat", "tax", "threshold", "required", "expression", "pattern", "date_range"]
    name: str = ""
    enabled: bool = True
    # route: the document goes to another process (params routeTo) instead; notify: people hear of it (params notify:
    # addresses, user names, role:, team:) and the document goes on as with warn
    action: Literal["review", "reject", "warn", "route", "notify"] = "review"
    docTypes: list[str] = Field(default_factory=list)   # empty = all doc types of the flow
    params: dict[str, Any] = Field(default_factory=dict)


class Delivery(BaseModel):
    id: str = ""
    # email: sent by the Command Center (its mail settings); cloud_storage: files PUT to S3 / Azure Blob / a web address
    type: Literal["webhook", "folder", "excel", "start_bot", "email", "cloud_storage"]
    name: str = ""
    enabled: bool = True
    on: list[str] = Field(default_factory=lambda: ["success", "validated"])
    params: dict[str, Any] = Field(default_factory=dict)


class Intake(BaseModel):
    inputFolder: str = ""
    pollSeconds: int = 30
    # email inbox, read by the OOA Command Center (IMAP or Microsoft 365; secrets are its vault references)
    email: dict[str, Any] = Field(default_factory=dict)
    # e-invoices first: a UBL XML (alone or inside a PDF/A-3) is read instead of OCR, and a ZATCA / India GST
    # QR code on the page cross-checks the extracted fields. Only acts when such data is found.
    einvoiceFirst: bool = True
    einvoiceStandards: list[str] = Field(default_factory=list)   # e-invoice standards read (empty = every one)
    upload: bool = True   # people may add documents on the screens (agents, e-mail and folders are not affected)


class Flow(BaseModel):
    id: str = ""
    name: str
    description: str = ""
    folder: str = ""                                    # where it sits in the platform, e.g. "Finance / Accounts payable"
    docTypes: list[str] = Field(default_factory=list)   # Smart Inbox: empty = all doc types
    classify: ClassifySettings = Field(default_factory=ClassifySettings)
    engine: EngineChoice = Field(default_factory=EngineChoice)
    review: ReviewSettings = Field(default_factory=ReviewSettings)
    rules: list[Rule] = Field(default_factory=list)
    deliveries: list[Delivery] = Field(default_factory=list)
    intake: Intake = Field(default_factory=Intake)
    status: Literal["draft", "live"] = "draft"
    isInbox: bool = False
    version: int = 1
    createdAt: str = ""
    updatedAt: str = ""


#: a dry run of a process (3.4.1): read, checked and forgotten (no events, deliveries, routing or messages)
TRY_SOURCE = "try"
#: what the delivery log says for a delivery a draft process holds back (3.4.1)
HELD = "Held: this process is a draft"
#: a delivery header value read from the Command Center's vault at delivery time (3.4.1): "vault:folder/credential/attribute"
VAULT_PREFIX = "vault:"
