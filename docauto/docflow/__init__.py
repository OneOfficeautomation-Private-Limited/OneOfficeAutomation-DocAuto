"""Oneoffice DocFlow: the Document Automation component of the Oneoffice RPA platform.

Concepts
--------
* Doc Type   - a reusable definition of one kind of document: fields (form + table), labels in
               English/Arabic, keywords used to recognise it, consistency checks, learned labels.
* Doc Flow   - a business process that documents travel through:
               Intake -> Classify & split -> Extract -> Rules & lookups -> Review -> Deliver.
               A flow can accept one or many Doc Types; it chooses the engine option (1/2/3),
               review thresholds and SLA, rules, and where results are delivered.
* Smart Inbox - a built-in flow that accepts ANY document: every page is classified against all
               Doc Types, mixed batches are split, and each part is extracted with its own type.
* Review Desk - human review of documents flagged by confidence, checks or rules (with SLA).
* Reference Data - lookup tables (supplier master, PO list...) used by lookup rules.

Document statuses: queued, processing, success, validation (in Review Desk), validated, invalid,
failed, split (a batch that was split into child documents).

Since 4.0 this is a package: one module per area (see each module). Every name the
single module had is still importable from here."""
from __future__ import annotations

# the names the single module imported stay reachable from here (tests patch docauto.docflow.httpx)
import csv  # noqa: F401
import io  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import shutil  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
import uuid  # noqa: F401
from datetime import datetime, timedelta, timezone  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import Any, Literal, Optional  # noqa: F401

import httpx  # noqa: F401
from pydantic import BaseModel, Field  # noqa: F401

from .. import einvoice, events, folders, outbox, pii, scoring  # noqa: F401
from ..config import env_number  # noqa: F401
from ..errors import DocAutoError, InvalidInput, PolicyDenied  # noqa: F401
from ..extraction import coerce, safe_eval  # noqa: F401
from ..grounding import locations  # noqa: F401
from ..models import DocumentResult, ExtractedField, FieldDef, FieldSchema, ReviewReason, ReviewStatus  # noqa: F401
from ..pipeline import DocumentService, ProcessOptions  # noqa: F401
from ..provider import Capability  # noqa: F401
from ..scoring import review_reasons  # noqa: F401
from ..words import CURRENCIES, ISO_CURRENCIES, TAX_ID_WORDS, TAX_WORDS  # noqa: F401

from .definitions import (  # noqa: F401
    ClassifySettings,
    Delivery,
    DocType,
    EngineChoice,
    Flow,
    HELD,
    INBOX_ID,
    Intake,
    LearnedLabels,
    READABLE_MIME,
    ReviewSettings,
    Rule,
    SUPPORTED_EXT,
    TRY_SOURCE,
    VAULT_PREFIX,
    _field_name_ok,
    _now,
    _slug,
    _snake,
    log,
    teach_max_samples,
)
from .library import (  # noqa: F401
    INVOICE_TOTAL_CHECK,
    LIBRARY,
    LINE_ITEMS,
    OLD_CURRENCIES,
    OLD_INVOICE_CHECK,
    OLD_PAYMENT,
    OLD_SAUDI_REGEX,
    TAX_PRESETS,
    _cur,
    _f,
    library,
)
from .checks import (  # noqa: F401
    CONFIDENCE_ONLY,
    EVERY_DOCUMENT,
    RefData,
    UNCLASSIFIED,
    _flag_reasons,
    _merge_reasons,
    _rates,
    _same_text,
    date_problem,
    reply_reason,
    review_mode,
    run_rules,
    tax_problems,
)
from .files import (  # noqa: F401
    _ods_rows,
    _table_rows,
    document_markdown,
    parse_table_file,
)
from .recognition import (  # noqa: F401
    _PageText,
    _plain,
    classify_page,
    extract_pages,
    parts_from_segments,
    split_pages,
    start_anchor,
)
from .suggest import (  # noqa: F401
    _LABEL_VALUE,
    infer_type,
    suggest_from_results,
)
from .delivery import (  # noqa: F401
    platform_callback,
)
from .service import DocFlowService  # noqa: F401
