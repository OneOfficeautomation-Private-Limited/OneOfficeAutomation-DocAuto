"""The rule engine: format, tax, date and cross-field checks, reference data and review modes."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..extraction import safe_eval
from ..models import DocumentResult, ExtractedField, ReviewReason
from .definitions import DocType, Flow, Rule
from .library import TAX_PRESETS


def _rates(v) -> list[float]:
    """Rates as fractions from a list or text ("15, 5" or "0.15"): numbers over 1 are percentages."""
    items = v if isinstance(v, list) else re.split(r"[,;\s]+", str(v or ""))
    out = []
    for x in items:
        try:
            f = float(str(x).strip().rstrip("%"))
        except ValueError:
            continue
        out.append(f / 100 if f > 1 else f)
    return out


def tax_problems(p: dict, vals: dict) -> list[tuple[str, str]]:
    """What a tax check finds: [(field, message)]. p: preset, rates, idPattern, idField, subtotalField, taxField,
    totalField, tolerance (absolute, default 0.05), tolerancePct (default 0.1 %)."""
    pre = TAX_PRESETS.get(str(p.get("preset") or "custom"), TAX_PRESETS["custom"])
    rates = _rates(p["rates"]) if p.get("rates") not in (None, "", []) else list(pre["rates"])
    if "rate" in p and not p.get("rates"):          # ksa_vat processes saved before 3.3 had a single rate
        rates = _rates([p["rate"]])
    id_pattern = p.get("idPattern") if p.get("idPattern") is not None else pre["idPattern"]
    idf = p.get("idField") or p.get("vatNumberField") or "supplier_vat"
    sub = p.get("subtotalField", "subtotal")
    tax = p.get("taxField") or p.get("vatField") or "vat_amount"
    tot = p.get("totalField", "total")
    tol_abs = float(p.get("tolerance", 0.05) or 0.05)
    tol_pct = float(p.get("tolerancePct", 0.001) or 0.001)
    out = []
    num = lambda k: vals.get(k) if isinstance(vals.get(k), (int, float)) and not isinstance(vals.get(k), bool) else None
    vn = re.sub(r"\s", "", str(vals.get(idf) or ""))
    if vn and id_pattern and not re.fullmatch(id_pattern, vn):
        out.append((idf, f"The tax id is not in the {pre['name']} format"))
    s, t, total = num(sub), num(tax), num(tot)
    if s is not None and t is not None and rates and s:
        if not any(abs(round(s * r, 2) - t) <= max(tol_abs, s * tol_pct) for r in rates):
            words = " or ".join(f"{r * 100:g}%" for r in rates)
            out.append((tax, f"Tax {t:,.2f} is not {words} of subtotal {s:,.2f}"))
    if s is not None and t is not None and total is not None:
        if abs(s + t - total) > max(tol_abs, abs(total) * tol_pct):
            out.append((tot, "Total does not equal subtotal + tax"))
    return out


def reply_reason(r) -> str:
    """3.4.3: why a receiver refused a delivery, from its reply (an error message, or the start of its text)."""
    try:
        b = r.json()
        e = b.get("error") if isinstance(b, dict) else None
        msg = (e.get("message") if isinstance(e, dict) else e) or (b.get("message") or b.get("detail") if isinstance(b, dict) else None)
        fix = e.get("suggestedFix") if isinstance(e, dict) else None
        text = " ".join(str(x).strip() for x in (msg, fix) if x)
    except Exception:
        try:
            text = str(getattr(r, "text", "") or "").strip()
        except Exception:
            text = ""
    text = re.sub(r"\s+", " ", text)[:300]
    return f": {text}" if text else ""


def date_problem(v, p: dict) -> Optional[str]:
    """A date check: notFuture, and notOlderThanDays / notLaterThanDays (from today). None when it passes."""
    if v in (None, ""):
        return None
    try:
        d = datetime.fromisoformat(str(v)[:10]).date()
    except ValueError:
        return "is not a date"
    today = datetime.now(timezone.utc).date()
    # a day of grace: a document dated today east of UTC is still tomorrow in UTC
    if p.get("notFuture") and d > today + timedelta(days=1):
        return "is in the future"
    older = p.get("notOlderThanDays")
    if older not in (None, "") and (today - d).days > int(older):
        return f"is more than {int(older)} days ago"
    later = p.get("notLaterThanDays")
    if later not in (None, "") and (d - today).days > int(later):
        return f"is more than {int(later)} days ahead"
    return None


# ================================================================== rules
def run_rules(store, flow: Flow, doctype: Optional[DocType], doc_id: str, result: DocumentResult,
              refs: "RefData") -> list[dict]:
    """Return flags: {rule, type, action, message, field?}. May enrich result fields (lookups)."""
    flags: list[dict] = []
    vals = {f.name: f.value for f in result.fields}
    by = {f.name: f for f in result.fields}

    def flag(rule: Rule, message: str, field: Optional[str] = None):
        flags.append({"rule": rule.name or rule.type, "type": rule.type, "action": rule.action,
                      "message": message, "field": field,
                      **({"routeTo": rule.params.get("routeTo")} if rule.action == "route" else {}),
                      **({"notify": rule.params.get("notify"), "requestedBy": rule.params.get("requestedBy")}
                         if rule.action == "notify" else {})})
        if field and field in by and rule.action not in ("warn", "notify"):
            by[field].validation.passed = False
            if message not in by[field].validation.errors:
                by[field].validation.errors.append(message)

    for r in flow.rules:
        if not r.enabled or (r.docTypes and (not doctype or doctype.id not in r.docTypes)):
            continue
        p = r.params
        try:
            if r.type == "duplicate":
                keys = [k for k in p.get("fields", []) if k]
                if keys and all(vals.get(k) not in (None, "") for k in keys):
                    key = "|".join(str(vals[k]).strip().lower() for k in keys)
                    other = store.dedupe_find(flow.id, key, doc_id)
                    if other:
                        flag(r, f"Possible duplicate of document {other[:8]} (same {', '.join(keys)})", keys[0])
                    store.dedupe_add(flow.id, key, doc_id)
            elif r.type == "lookup":
                field, table, col = p.get("field"), p.get("table"), p.get("column")
                v = vals.get(field)
                if field and table and col and v not in (None, ""):
                    row = refs.find(table, col, v)
                    wc, wv = str(p.get("whereColumn") or "").strip(), str(p.get("whereValue") or "").strip()
                    if row is None:
                        flag(r, p.get("message") or f"{field} '{v}' not found in {refs.name(table)}", field)
                    elif wc and str(row.get(wc, "")).strip().lower() != wv.lower():
                        # 3.4.3: the row must also have this value in a column (e.g. Status = active)
                        flag(r, f"{field} '{v}' is in {refs.name(table)}, but its {wc} is '{row.get(wc, '')}', not '{wv}'", field)
                    else:
                        for target, src in (p.get("enrich") or {}).items():
                            if src in row and row[src] not in (None, ""):
                                if target in by:
                                    if by[target].value in (None, ""):
                                        by[target].value, by[target].confidence = row[src], 1.0
                                        by[target].providerId = f"lookup:{table}"
                                    elif _same_text(by[target].value, row[src]) and by[target].validation.passed:
                                        by[target].confidence = 1.0   # the reference data confirms what was read
                                else:
                                    nf = ExtractedField(name=target, value=row[src], confidence=1.0,
                                                        providerId=f"lookup:{table}")
                                    result.fields.append(nf)
                                    by[target] = nf
            elif r.type in ("ksa_vat", "tax"):
                for field, message in tax_problems(p if r.type == "tax" else {"preset": "ksa", **p}, vals):
                    flag(r, message, field)
            elif r.type == "pattern":
                field, pattern = p.get("field"), str(p.get("pattern") or "")
                v = vals.get(field)
                if pattern and v not in (None, "") and not re.fullmatch(pattern, str(v).strip()):
                    flag(r, p.get("message") or f"{field} '{v}' is not in the expected format", field)
            elif r.type == "date_range":
                field = p.get("field")
                problem = date_problem(vals.get(field), p)
                if problem:
                    flag(r, p.get("message") or f"{field} {problem}", field)
            elif r.type == "threshold":
                field, op, limit = p.get("field"), p.get("op", ">"), float(p.get("value", 0))
                v = vals.get(field)
                if isinstance(v, (int, float)):
                    hi = float(p.get("value2", limit) or limit)
                    hit = {">": v > limit, ">=": v >= limit, "<": v < limit, "<=": v <= limit, "==": v == limit,
                           "!=": v != limit, "between": min(limit, hi) <= v <= max(limit, hi),
                           "outside": not (min(limit, hi) <= v <= max(limit, hi))}.get(op, False)
                    if hit:
                        flag(r, p.get("message") or f"{field} {v:,.2f} {op} {limit:,.2f}", field)
            elif r.type == "required":
                for field in p.get("fields", []):
                    if vals.get(field) in (None, "", []):
                        flag(r, f"{field} is required", field)
            elif r.type == "expression":
                expr = p.get("expression", "")
                if expr and not safe_eval(expr, vals):
                    flag(r, p.get("message") or f"Check failed: {expr}")
        except Exception as e:  # a broken rule must not break processing
            flag(r, f"Rule could not run: {type(e).__name__}: {e}")
            flags[-1]["action"] = "review"
    return flags


def _same_text(a: Any, b: Any) -> bool:
    return re.sub(r"\s+", " ", str(a)).strip().casefold() == re.sub(r"\s+", " ", str(b)).strip().casefold()


UNCLASSIFIED = ReviewReason(reason="unclassified", message="The document type was not recognised: choose it")


def _flag_reasons(flags: list[dict]) -> list[ReviewReason]:
    """The process's rules that sent the document to review (or rejected it), as review reasons."""
    return [ReviewReason(field=f.get("field"), reason="rule", rule=f.get("rule"), message=f.get("message", ""))
            for f in flags if f.get("action") not in ("warn", "notify", "route")]


def _merge_reasons(*groups: list[ReviewReason]) -> list[ReviewReason]:
    """Reasons in order, each once (a rule's message is also the field's validation error)."""
    out, seen = [], set()
    for r in (r for g in groups for r in g):
        k = (r.field, r.message.casefold())
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


class RefData:
    def __init__(self, store):
        self.store = store
        self._cache: dict[str, dict] = {}

    def table(self, ref_id: str) -> Optional[dict]:
        if ref_id not in self._cache:
            self._cache[ref_id] = self.store.ref_get(ref_id)
        return self._cache[ref_id]

    def name(self, ref_id: str) -> str:
        t = self.table(ref_id)
        return t["name"] if t else ref_id

    def find(self, ref_id: str, column: str, value: Any) -> Optional[dict]:
        t = self.table(ref_id)
        if not t:
            return None
        want = re.sub(r"\s+", " ", str(value)).strip().lower()
        for row in t["rows"]:
            if re.sub(r"\s+", " ", str(row.get(column, ""))).strip().lower() == want:
                return row
        return None

#: the reasons that are only about how sure an engine was (left out when a process reviews nothing for confidence)
CONFIDENCE_ONLY = ("low_confidence", "document_confidence")
EVERY_DOCUMENT = ReviewReason(reason="review_all", message="Every document is reviewed in this process")


def review_mode(mode: str, reasons: list) -> list:
    """The reasons for review as the process's review mode has them (3.4.1): all adds one when there is none;
    none drops the confidence-only ones."""
    if mode == "none":
        return [r for r in reasons if r.reason not in CONFIDENCE_ONLY]
    if mode == "all" and not reasons:
        return [EVERY_DOCUMENT]
    return reasons
