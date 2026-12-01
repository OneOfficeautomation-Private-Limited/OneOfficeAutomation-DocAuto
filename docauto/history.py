"""Value history (TRU-6): every value of a document, as it was read, filled by a check, corrected and approved.

Kept as rows that are only ever added (store.value_events), one per field and step:
  read       the value an engine read (engine, model, confidence, page, whether it was found on the page)
  re-read    read again (the document processed a second time)
  filled     a process's lookup filled or replaced it (the rule's table)
  corrected  a person changed it (the value before, the value after, who)
  approved   a person approved it as it was (who)
  rejected   a person rejected the document (whole document, with their reason)
  note       a reviewer's note (whole document)
With the document's engine calls (the usage rows: reading, recognising, extracting; model, pages, credits) this is
the document's history (GET /api/docs/v2/documents/{id}/history). A document read before 4.1 has no rows: its
history is worked out from the stored result once (marked derived), so the screen is never empty.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from .models import DocumentResult

EVENTS = ("read", "re-read", "filled", "corrected", "approved", "rejected", "note")
MAX_VALUE = 4000     # characters of a value kept per row (a large table is cut, with a note)


def _value(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= MAX_VALUE else s[:MAX_VALUE]


def _model_of(result: DocumentResult, provider_id: str) -> Optional[str]:
    """The model the field's engine used (the last extract or escalate step of that engine)."""
    for s in reversed(result.provenance.steps):
        if s.providerId == provider_id and s.stage in ("extract", "escalate") and s.model:
            return s.model
    return None


def read_events(result: DocumentResult, again: bool = False, reread: Iterable[str] = ()) -> list[dict]:
    """One read (or re-read) row per field of a freshly processed result; reread: fields a second engine read again
    (4.2), re-read even on a first reading."""
    out = []
    reread = set(reread)
    for f in result.fields:
        note = None
        if f.groundedBy == "image":   # 4.2: read from the page image, in no line of the text
            note = "read from the page image"
        elif f.grounded is False:
            note = "not found on the page"
        elif f.validation.errors:
            note = "; ".join(f.validation.errors)[:300]
        out.append({"field": f.name, "event": "re-read" if again or f.name in reread else "read", "value": _value(f.value),
                    "confidence": f.confidence, "engine": f.providerId or None, "model": _model_of(result, f.providerId),
                    "page": f.page, "grounded": f.grounded, "note": note})
    return out


def changed_events(before: dict[str, Any], result: DocumentResult, by: str, note: str) -> list[dict]:
    """Rows for values a step changed (before: name -> value as it was)."""
    out = []
    for f in result.fields:
        old = before.get(f.name)
        if f.name not in before or _value(old) != _value(f.value):
            out.append({"field": f.name, "event": "filled", "value": _value(f.value), "previous": _value(old),
                        "confidence": f.confidence, "by": by, "note": note})
    return out


def review_events(before: dict[str, Any], fields: dict[str, Any], corrected: set[str], reviewer: str,
                  reject: bool) -> list[dict]:
    """Rows for a person's review: each field they sent back, corrected (the names the review took as changed) or
    approved; then the document's outcome."""
    out = []
    for name, value in fields.items():
        if name not in before:
            continue
        if name in corrected:
            out.append({"field": name, "event": "corrected", "value": _value(value), "previous": _value(before[name]),
                        "confidence": 1.0, "by": reviewer})
        elif not reject:
            out.append({"field": name, "event": "approved", "value": _value(value), "confidence": 1.0, "by": reviewer})
    if reject:
        out.append({"field": None, "event": "rejected", "by": reviewer})
    return out


def derived(result: DocumentResult) -> list[dict]:
    """A history worked out from a stored result that has no rows (read before 4.1): what was read, then what the
    reviewer did. Marked derived; times are the review's, when known."""
    read_at = None
    out = []
    for f in result.fields:
        first = f.originalValue if f.corrected else f.value
        out.append({"field": f.name, "event": "read", "value": _value(first),
                    "confidence": f.readConfidence if f.readConfidence is not None else f.confidence,
                    "engine": f.providerId or None, "model": _model_of(result, f.providerId), "page": f.page,
                    "grounded": f.grounded, "at": read_at, "derived": True})
    rv = result.review
    done = str(rv.status.value if hasattr(rv.status, "value") else rv.status)
    if done in ("completed", "rejected") and rv.reviewer:
        at = rv.completedAt.isoformat() if rv.completedAt else None
        for f in result.fields:
            if f.corrected:
                out.append({"field": f.name, "event": "corrected", "value": _value(f.value),
                            "previous": _value(f.originalValue), "by": rv.reviewer, "at": at, "derived": True})
            elif done == "completed":
                out.append({"field": f.name, "event": "approved", "value": _value(f.value), "by": rv.reviewer, "at": at,
                            "derived": True})
        if done == "rejected":
            out.append({"field": None, "event": "rejected", "by": rv.reviewer, "at": at, "derived": True})
    return out


def _decode(v: Optional[str]) -> Any:
    if v is None:
        return None
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return v   # cut at MAX_VALUE: kept as text


def history(store, doc_id: str, field: Optional[str] = None) -> Optional[dict]:
    """The document's history: values (oldest first) and engine calls. None for an unknown document."""
    row = store.doc_row(doc_id)
    if not row:
        return None
    rows = store.value_events(doc_id)
    derived_rows = False
    if not rows:
        res = store.get_result(doc_id)
        rows, derived_rows = (derived(res) if res else []), True
    values = []
    for r in rows:
        if field and r.get("field") != field:
            continue
        values.append({k: v for k, v in {
            "field": r.get("field"), "event": r.get("event"), "value": _decode(r.get("value")),
            "previous": _decode(r.get("previous")), "confidence": r.get("confidence"), "by": r.get("by"),
            "engine": r.get("engine"), "model": r.get("model"), "page": r.get("page"), "grounded": r.get("grounded"),
            "note": r.get("note"), "at": r.get("at"), "derived": r.get("derived") or None}.items()
            if v is not None or k in ("value", "at")})
    calls = [{"step": u["capability"], "engine": u["provider_id"], "model": u.get("model"), "pages": u["pages"],
              "credits": u["credits"], "runsLocally": bool(u["runs_locally"]), "ai": u.get("option_pack") == "tier3_ai",
              "at": u["ts"]} for u in store.document_usage(doc_id)]
    return {"documentId": doc_id, "fileName": row.get("file_name"), "status": row.get("status"),
            "derived": derived_rows and bool(values), "values": values, "calls": calls}


def record(store, doc_id: str, events: Iterable[dict]) -> None:
    """Add rows (never fails the step that called it: the history is a record, not part of the work)."""
    rows = [e for e in events if e.get("event") in EVENTS]
    if not rows:
        return
    try:
        store.add_value_events(doc_id, rows)
    except Exception:   # noqa: BLE001 - a lost history row must not lose the document
        import logging
        logging.getLogger("docauto.history").exception("value history of %s not recorded", doc_id)
