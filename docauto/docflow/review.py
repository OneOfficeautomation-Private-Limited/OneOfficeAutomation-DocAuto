"""Review by a person: the queue, corrections, learning from them, overdue reviews."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from .. import history
from ..config import env_number
from ..errors import InvalidInput
from ..models import DocumentResult, ReviewReason
from ..scoring import review_reasons
from .checks import UNCLASSIFIED, _flag_reasons, _merge_reasons, review_mode
from .definitions import DocType, LearnedLabels, ReviewSettings, log


class ReviewPart:
    """Review by a person: the queue, corrections, learning from them, overdue reviews."""

    def _review_reasons(self, res: DocumentResult, row: dict) -> list[ReviewReason]:
        """Why the document went to review. A result read before the reasons were kept is stated again by the
        scorer (docauto.scoring.review_reasons, which changes nothing) with its process's thresholds and rules."""
        if res.review.reasons or not res.review.required:
            return res.review.reasons
        flags = row.get("flags") or []
        try:
            fl = self.flow(row["flowId"]) if row.get("flowId") else None
            dt = self.doctype(row["doctype_id"]) if row.get("doctype_id") else None
        except InvalidInput:
            fl = dt = None
        if dt is None:
            return _merge_reasons([UNCLASSIFIED], _flag_reasons(flags))
        rv = fl.review if fl else ReviewSettings()
        return review_mode(rv.mode, _merge_reasons(_flag_reasons(flags), review_reasons(res, dt.schema(), rv.fieldConfidence,
                                                                                     rv.documentConfidence, rv.fieldThresholds)))

    def _example_text(self, dt: DocType) -> str:
        """The teaching examples as AI reading sees them: each approved document's right values (no page text)."""
        lines = []
        for doc_id in dt.examples[:10]:
            res = self.store.get_result(doc_id)
            if not res:
                continue
            vals = {f.name: f.value for f in res.fields if f.value not in (None, "", []) and f.type != "table"}
            if vals:
                lines.append("- " + json.dumps(vals, ensure_ascii=False, default=str))
        return ("Right values of approved documents of this type (examples of what to read):\n" + "\n".join(lines)) if lines else ""

    def add_example(self, dt_id: str, doc_id: str) -> DocType:
        """Make an approved document a teaching example of its type (at most 10; the oldest goes)."""
        dt = self.doctype(dt_id)
        row = self.store.doc_row(doc_id)
        if not row or row["status"] not in ("validated", "success"):
            raise InvalidInput("only a document that is done or approved can be a teaching example")
        if doc_id not in dt.examples:
            dt.examples = (dt.examples + [doc_id])[-10:]
            self.save_doctype(dt)
        return dt

    def remove_example(self, dt_id: str, doc_id: str) -> DocType:
        dt = self.doctype(dt_id)
        if doc_id in dt.examples:
            dt.examples = [d for d in dt.examples if d != doc_id]
            self.save_doctype(dt)
        return dt

    def accuracy(self, flow_id: str, limit: int = 500) -> dict:
        """How well a process reads, from its own reviewed documents: per field how often reviewers changed the value,
        the share of documents that needed no person, and what each review level would do: the share of fields that
        would go straight through, and how many of those a reviewer had to correct (errors that would slip by)."""
        fl = self.flow(flow_id)
        rows = self.store.instance_documents(flow_id, ["success", "validated", "invalid", "validation"], limit)
        finished = [r for r in rows if r["status"] in ("success", "validated")]
        straight = sum(1 for r in finished if r["status"] == "success")
        per: dict[str, dict] = {}
        points: list[tuple[float, bool]] = []
        reviewed = 0
        for r in rows:
            if r["status"] != "validated":
                continue
            res = self.store.get_result(r["id"])
            if not res:
                continue
            reviewed += 1
            for f in res.fields:
                if f.type == "table":
                    continue
                e = per.setdefault(f.name, {"name": f.name, "seen": 0, "corrected": 0})
                e["seen"] += 1
                e["corrected"] += 1 if f.corrected else 0
                if f.readConfidence is not None:
                    points.append((f.readConfidence, bool(f.corrected)))
        levels = []
        for t in (0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95, 0.99):
            auto = [c for conf, c in points if conf >= t]
            levels.append({"level": t, "straightThrough": round(len(auto) / len(points), 4) if points else None,
                           "wrongPassed": round(sum(auto) / len(auto), 4) if auto else None, "fields": len(auto)})
        labels = {}
        for dt in self.flow_doctypes(fl):
            labels.update({x.name: (x.label or x.name).split(" / ")[0] for x in dt.fields})
        fields = sorted(({**e, "label": labels.get(e["name"], e["name"]),
                          "correctedShare": round(e["corrected"] / e["seen"], 4) if e["seen"] else 0} for e in per.values()),
                        key=lambda x: -x["correctedShare"])
        return {"documents": len(rows), "finished": len(finished), "reviewed": reviewed,
                "straightThrough": round(straight / len(finished), 4) if finished else None,
                "reviewLevel": fl.review.fieldConfidence, "fields": fields, "levels": levels,
                "measured": len(points)}

    def review(self, doc_id: str, fields: dict, reviewer: str, action: str = "submit", note: str = "") -> dict:
        row = self.store.doc_row(doc_id)
        if not row:
            raise InvalidInput(f"unknown document '{doc_id}'")
        if row["status"] not in ("validation", "success", "validated", "invalid"):
            raise InvalidInput(f"document is '{row['status']}' and cannot be reviewed")
        res = self.svc.complete_review(doc_id, fields, reviewer, reject=(action == "invalid"))
        if note.strip() and res is not None:   # the reviewer's reason (why it was rejected, what was checked)
            res.warnings.append(("Rejected: " if action == "invalid" else "Reviewer note: ") + note.strip()[:500])
            self.store.save_result(res)
            history.record(self.store, doc_id, [{"field": None, "event": "note", "note": note.strip()[:500], "by": reviewer}])
        return {**self.document(doc_id), "nextDocumentId": self.store.next_for_validation(row.get("instance_id"))}

    def reclassify(self, doc_id: str, dt_id: str) -> dict:
        row = self.store.doc_row(doc_id)
        if not row:
            raise InvalidInput(f"unknown document '{doc_id}'")
        dt, fl = self.doctype(dt_id), self.flow(row["instance_id"])
        data, file_name, _ = self.store.file_bytes(doc_id)
        # 3.4.3: the old copy is "replaced" (not rejected): counts, lists and batches leave it out, and it names the new one
        self.store.set_doc_status(doc_id, "replaced", validated_by="reclassified")
        opt = self._options(fl, dt, row.get("source") or "upload", parentId=row.get("parent_id"), reuseFrom=doc_id)
        ids = self.svc.submit(data, file_name, opt, wait=True)
        self.store.set_doc_fields(doc_id, flags=json.dumps([{"rule": "reclassified", "type": "replaced", "action": "replaced",
                                                             "replacedBy": ids["documentId"],
                                                             "message": f"Type changed to {dt.name}: see the new document"}]))
        return self.document(ids["documentId"])

    def review_queue(self, flow_id: Optional[str]) -> list[dict]:
        flows = {f.id: f for f in self.flows()}
        dts = {d.id: d.name for d in self.doctypes()}
        out = []
        now = datetime.now(timezone.utc)
        for d in self.store.instance_documents(flow_id, ["validation"], limit=1000):
            fl = flows.get(d["instance_id"])
            age_h = (now - datetime.fromisoformat(d["created_at"])).total_seconds() / 3600
            sla = fl.review.slaHours if fl else 24
            out.append({**d, "flowId": d["instance_id"], "flowName": fl.name if fl else d["instance_id"],
                        "doctypeName": dts.get(d["doctype_id"], "Unclassified"), "ageHours": round(age_h, 2),
                        "slaHours": sla, "overdue": age_h > sla,
                        "flags": json.loads(d["flags"]) if d.get("flags") else []})
        return sorted(out, key=lambda x: (not x["overdue"], x["created_at"]))

    def _learn(self, dt_id: str, doc_id: str, corrections: list[dict]) -> None:
        from ..instances import find_label_for_value  # shared helper
        try:
            dt = self.doctype(dt_id)
        except InvalidInput:
            return
        if not dt.learning.enabled or not corrections:
            return
        res = self.store.get_result(doc_id)
        if not res:
            return
        changed = False
        for c in corrections:
            label = find_label_for_value(res, c["corrected"])
            if not label:
                continue
            fdef = next((f for f in dt.fields if f.name == c["field"]), None)
            known = {a.lower() for a in dt.learning.aliases.get(c["field"], [])}
            if fdef:
                known |= {a.lower() for a in fdef.aliases} | {p.strip().lower() for p in (fdef.label or "").split("/")}
            if label.lower() not in known:
                dt.learning.aliases.setdefault(c["field"], []).append(label)
                changed = True
        if changed:
            fresh = self.doctype(dt_id)
            fresh.learning.aliases = dt.learning.aliases
            self.save_doctype(fresh)

    def forget(self, dt_id: str, field: str, alias: str) -> LearnedLabels:
        dt = self.doctype(dt_id)
        if alias in dt.learning.aliases.get(field, []):
            dt.learning.aliases[field].remove(alias)
        self.save_doctype(dt)
        return dt.learning

    def check_sla(self) -> int:
        n = 0
        for fl in self.flows():
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=fl.review.slaHours)).isoformat()
            for d in self.store.overdue_reviews(fl.id, cutoff):
                if fl.review.slaWebhook:
                    try:
                        httpx.post(fl.review.slaWebhook, json={"event": "review.overdue", "flowId": fl.id,
                                                               "flowName": fl.name, "documentId": d["id"],
                                                               "fileName": d["file_name"], "receivedAt": d["created_at"],
                                                               "slaHours": fl.review.slaHours},
                                                               timeout=env_number("DOCAUTO_WEBHOOK_TIMEOUT", 15, 1, 600))
                    except httpx.HTTPError:
                        log.warning("SLA webhook failed for %s", d["id"])
                with self.store.tx():
                    self.store.set_doc_fields(d["id"], sla_notified=1)
                    self._event("review_overdue", d["id"], fl)
                n += 1
        return n
