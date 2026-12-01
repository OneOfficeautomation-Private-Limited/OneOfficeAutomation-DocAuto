"""Insights and upkeep: spend, overview, export, field suggestions, retention."""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from .. import pii
from ..errors import InvalidInput
from ..injection import fence
from ..pipeline import ProcessOptions
from .definitions import Flow, _snake, log, teach_max_samples
from .library import LIBRARY
from .suggest import suggest_from_results


class InsightsPart:
    """Insights and upkeep: spend, overview, export, field suggestions, retention."""

    def month_spend(self, flow_id: str) -> float:
        """What the process's documents cost this calendar month on cloud and AI engines, in the price currency
        (pages at each engine's price: an estimate, not the vendor's bill)."""
        from .. import costs as costs_mod
        start = datetime.now(timezone.utc).strftime("%Y-%m-01")
        rows = self.store._all("SELECT u.provider_id, u.capability, u.model, SUM(u.pages) AS pages FROM usage u "
                               "JOIN documents d ON d.id = u.document_id WHERE d.instance_id=? AND u.runs_locally=0 "
                               "AND u.ts >= ? GROUP BY u.provider_id, u.capability, u.model", (flow_id, start))
        total = 0.0
        for r in rows:
            use = "extract" if str(r["capability"] or "").startswith(("extract", "classify")) else "ocr"
            price = costs_mod.price_per_1000(r["provider_id"], use, r["model"]) or 0.0
            total += (r["pages"] or 0) * price / 1000
        return round(total, 2)

    def over_budget(self, fl: Flow) -> bool:
        if fl.engine.monthlyBudget is None:
            return False
        try:
            return self.month_spend(fl.id) >= fl.engine.monthlyBudget
        except Exception:   # the spend cannot be worked out: the process keeps its engines
            log.exception("monthly spend of %s", fl.id)
            return False

    def suggest(self, files: list[tuple[bytes, str]]) -> dict:
        if not files:
            raise InvalidInput("upload 1 to 3 sample documents")
        results = []
        for data, name in files[:teach_max_samples()]:
            results.append(self.svc.process_bytes(data, name, ProcessOptions(languages=self.offered_languages())))
        proposal = suggest_from_results(results)
        llm = next((p for p in self.svc.registry.available("extraction")
                    if p.info.optionPack == "tier3_ai" and self.svc.policy.allows(p.info)
                    and hasattr(p.instance, "_chat")), None)
        if llm:
            try:
                proposal = self._ai_suggest(llm, results, proposal)
            except Exception as e:
                proposal["aiError"] = f"{type(e).__name__}: {e}"
        proposal["sampleText"] = [r.text[:3000] for r in results]
        return proposal

    def _ai_suggest(self, llm, results, base: dict) -> dict:
        if not llm.info.runsLocally and self.svc.mask_pii_default:   # cloud model: personal data masked first
            m = pii.PiiMasker()
            results = [m.mask_document(r) for r in results]
        prompt = ("You design data-extraction schemas. From the OCR text of sample documents below, propose the fields "
                  "a business would extract. Reply with JSON: {\"name\": str, \"category\": one of "
                  f"{list(LIBRARY) + ['custom']}, \"keywords\": [str], \"fields\": [{{\"name\": snake_case, \"type\": "
                  "string|number|currency|date|datetime|percentage|boolean|email|phone|address|enum|table, \"label\": \"the label as printed, in the document's language\", "
                  "\"required\": bool, \"columns\": [{\"name\", \"type\"}] for tables}]}.\n\n" +
                  fence("\n\n---\n\n".join(r.text[:6000] for r in results), "sample documents'"))
        data = json.loads(re.search(r"\{.*\}", llm.instance._chat(prompt), re.S).group(0))
        fields = []
        for f in data.get("fields", []):
            if _snake(f.get("name", "")):
                fields.append({"name": _snake(f["name"]), "type": f.get("type", "string") if f.get("type") in
                               ("string", "number", "currency", "date", "datetime", "percentage", "email", "phone",
                                "address", "enum", "table", "boolean") else "string",
                               "label": f.get("label"), "required": bool(f.get("required")), "aliases": [],
                               "columns": [{"name": _snake(c.get("name", "")) or "col", "type": c.get("type", "string")}
                                           for c in f.get("columns", [])] if f.get("type") == "table" else None,
                               "source": "AI suggestion"})
        return {**base, "name": data.get("name") or base["name"], "category": data.get("category", base["category"]),
                "keywords": data.get("keywords") or base["keywords"], "fields": fields or base["fields"],
                "method": f"ai:{llm.info.id}"}

    # ---------------------------------------------------------------- export & stats
    def export(self, flow_id: str, fmt: str = "csv", statuses: Optional[list[str]] = None) -> tuple[bytes, str, str]:
        fl = self.flow(flow_id)
        docs = self.store.instance_documents(flow_id, statuses or ["success", "validated"], limit=100000)
        rows, cols = [], []
        for d in docs:
            res = self.store.get_result(d["id"])
            vals = {f.name: f.out() for f in res.fields} if res else {}
            for k in vals:
                if k not in cols:
                    cols.append(k)
            rows.append((d, vals))
        head = ["document_id", "file_name", "doc_type", "status", "processed_at", "validated_by"] + cols
        table = [[d["id"], d["file_name"], d["doctype_id"] or "", d["status"], d["updated_at"], d["validated_by"] or ""] +
                 [json.dumps(v.get(c), ensure_ascii=False) if isinstance(v.get(c), (list, dict)) else
                  ("" if v.get(c) is None else v.get(c)) for c in cols] for d, v in rows]
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        if fmt == "xlsx":
            from openpyxl import Workbook
            wb = Workbook()
            ws = wb.active
            ws.title = "documents"
            ws.append(head)
            for r in table:
                ws.append(r)
            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", f"{fl.id}-{stamp}.xlsx"
        s = io.StringIO()
        w = csv.writer(s)
        w.writerow(head)
        w.writerows(table)
        return ("﻿" + s.getvalue()).encode("utf-8"), "text/csv; charset=utf-8", f"{fl.id}-{stamp}.csv"

    def overview(self, days: int = 14) -> dict:
        flows = self.flows()
        per = []
        for f in flows:
            st = self.store.instance_stats(f.id)
            per.append({"id": f.id, "name": f.name, "isInbox": f.isInbox, "status": f.status, "stats": st})
        q = self.review_queue(None)
        month = datetime.now(timezone.utc).strftime("%Y-%m-01")
        used = self.store.month_usage(month)
        # 3.4.3: a deleted process's documents are kept, but no longer counted or shown here
        live = [f.id for f in flows] + [json.loads(b).get("id", "") for b in self.store.list_instance_bodies()]
        return {"totals": self.store.instance_stats(None, days, only=live), "flows": per, "review": len(q),
                "pagesThisMonth": used["p"], "creditsThisMonth": used["cr"],
                "overdue": sum(1 for x in q if x["overdue"]), "doctypes": len(self.doctypes()),
                "recent": self.store.instance_documents(None, None, limit=12, only=live),
                "deliveryFailures": sum(1 for d in self.store.delivery_list(None, 200) if not d["ok"])}

    # ---------------------------------------------------------------- retention + housekeeping
    def enforce_retention(self, force: bool = False) -> int:
        """Delete documents older than storage.retention_days (DOCAUTO_RETENTION_DAYS; 0 = keep forever), at most
        once a day unless forced. Documents still in work and test-set files are kept. Returns how many went."""
        days = float(self.svc.config.get("storage", {}).get("retention_days") or 0)
        if days <= 0:
            return 0
        now = datetime.now(timezone.utc)
        last = self.store.meta_get("retention_last_run")
        if not force and last and now - datetime.fromisoformat(last) < timedelta(hours=23):
            return 0
        n = self.store.purge_documents((now - timedelta(days=days)).isoformat())
        self.store.quarantine_purge((now - timedelta(days=days)).isoformat())   # 4.1: held files too
        self.store.meta_set("retention_last_run", now.isoformat())
        if n:
            log.info("retention: deleted %d document(s) older than %g days (tenant %s)", n, days, self.tenant)
        return n
