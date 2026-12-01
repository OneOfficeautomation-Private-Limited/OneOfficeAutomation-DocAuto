"""Reading a file: recognising and splitting it, trying a process, testing engines."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from .. import einvoice, history, pii
from ..errors import DocAutoError, InvalidInput
from ..filetypes import is_file_document
from ..grounding import locations
from ..models import DocumentResult, ReviewReason, ReviewStatus
from ..pipeline import ProcessOptions
from ..provider import Capability
from ..scoring import review_reasons
from .checks import RefData, UNCLASSIFIED, _flag_reasons, _merge_reasons, review_mode, run_rules
from .definitions import DocType, Flow, READABLE_MIME, TRY_SOURCE, log
from .recognition import _PageText, extract_pages, parts_from_segments, split_pages


class ProcessingPart:
    """Reading a file: recognising and splitting it, trying a process, testing engines."""

    @staticmethod
    def _einvoice_type(fl: Flow, types: list[DocType], data: bytes, file_name: str) -> Optional[DocType]:
        """The process's type for an e-invoice (XML, or a PDF carrying one): a credit note type for credit notes
        when the process has one, else its invoice type; None when the file is no e-invoice."""
        if not fl.intake.einvoiceFirst:
            return None
        accepts = [t for t in types if t.category in ("invoice", "credit_note") or t.id in ("invoice", "credit_note")]
        if not accepts:
            return None
        from ..preprocess import sniff_mime
        inv = einvoice.read_file(data, sniff_mime(data, file_name), fl.intake.einvoiceStandards)
        if not inv:
            return None
        credit = inv.get("raw", {}).get("documentType") == "CreditNote"
        want = ("credit_note",) if credit else ("invoice",)
        return next((t for t in accepts if t.category in want or t.id in want), None) or \
            next((t for t in accepts if t.category == "invoice" or t.id == "invoice"), accepts[0])

    # ---------------------------------------------------------------- post-processing (inside the job)
    def _post_process(self, doc_id: str, result: DocumentResult, opt: ProcessOptions, status: str) -> Optional[str]:
        if not opt.instanceId:
            return None
        try:
            fl = self.flow(opt.instanceId)
        except InvalidInput:
            return None
        if opt.role == "batch":
            return self._split(fl, doc_id, result, opt)
        dt = None
        if opt.doctypeId:
            try:
                dt = self.doctype(opt.doctypeId)
            except InvalidInput:
                dt = None
        if dt is not None and fl.classify.checkType and fl.classify.mode == "single" and self._recogniser(opt) is not None:
            # 3.4.0: the recognise engine is asked whether it is this type (its description), or another document
            if self._splits(self._recogniser(opt)):
                parts = self._service_parts(self._recogniser(opt), [dt], doc_id, opt, result, len(result.pages) or 1, False)
                got = None if parts is None else [(parts[0]["doctype"], parts[0]["score"])]
            else:
                got = self._recognise_pages([result.text or ""], [dt], doc_id, opt, result)
            if got is not None and got[0][0] is None:
                result.warnings.append(f"Does not look like {dt.name}: the recognise engine did not take it for one")
                dt = None
        elif dt is not None and fl.classify.checkType and fl.classify.mode == "single" and dt.keywords:
            # the type's own recognition words (not its field labels: "Total" is on many kinds of document)
            low = (result.text or "").lower()
            if not any(re.search(r"(?<![\w])" + re.escape(k.lower().strip()) + r"(?![\w])", low) for k in dt.keywords if k.strip()):
                result.warnings.append(f"Does not look like {dt.name}: none of its recognition words is on it")
                dt = None
        if dt is None and opt.doctypeId:
            # 3.4.3: it is not the type it was read as, so that type's checks and missing values are no reasons
            # (its values stay, for a person who decides it is that type after all); text addressed to an AI on the
            # page still is (GOV-3)
            result.review.reasons = [r for r in result.review.reasons if r.reason == "prompt_injection"]
            result.warnings = [w for w in result.warnings if not w.startswith(("validation rule failed", "field '", "document confidence"))]
        if dt is None and fl.classify.whenNoType == "reject":
            result.review.required, result.review.status = False, ReviewStatus.not_required
            result.review.reasons = []
            result.warnings.append("Not one of this process's document types: rejected")
            self.store.save_result(result)
            self.store.set_doc_fields(doc_id, doctype_id=None, flags=json.dumps([{"rule": "classification", "type": "classify",
                                                                 "action": "reject", "message": "Document type not recognised"}]))
            return "invalid"
        if dt is None and fl.classify.whenNoType == "other":
            try:
                other = self.doctype("other")
            except InvalidInput:
                other = None
            if other is not None:
                # what was read as the wrong type goes: its fields and review notes do not belong to this document
                result.fields = []
                result.warnings = [w for w in result.warnings if not w.startswith(("field '", "document confidence"))]
                result.warnings.append("Not one of this process's document types: kept as Other document")
                result.review.required, result.review.status = False, ReviewStatus.not_required
                self.store.save_result(result)
                self.store.set_doc_fields(doc_id, doctype_id=other.id, flags="[]")
                return "success"
        if dt is None:
            result.review.required, result.review.status = True, ReviewStatus.pending
            result.warnings.append("Unclassified: choose the document type in One Desk")
            result.review.reasons = _merge_reasons(result.review.reasons, [UNCLASSIFIED])
            self.store.save_result(result)
            self.store.set_doc_fields(doc_id, doctype_id=None, flags=json.dumps([{"rule": "classification", "type": "classify",
                                                                 "action": "review", "message": "Document type not recognised"}]))
            return "validation"
        before = {f.name: f.value for f in result.fields}
        flags = run_rules(self.store, fl, dt, doc_id, result, RefData(self.store))
        # 4.1 (safe intake): the same file came into this process before (content hash); setting duplicate_files
        if self.svc.intake_settings["duplicate_files"] == "review" and opt.source != TRY_SOURCE:
            same = self.store.same_file(fl.id, doc_id)
            if same:
                flags.append({"rule": "Same file", "type": "duplicate_file", "action": "review",
                              "message": f"The same file came in before: {same['file_name']} on "
                                         f"{str(same['created_at'])[:10]} (document {same['id'][:8]})"})
        self.store.set_doc_fields(doc_id, flags=json.dumps(flags, ensure_ascii=False))
        # value history: what the process's lookups filled or replaced (4.1)
        history.record(self.store, doc_id, history.changed_events(before, result, "process checks", "from a lookup table"))
        # the scorer's decision again, now that lookups may have filled or confirmed values (it changes nothing)
        ft, dtt = self.svc._thresholds(opt)
        reasons = _merge_reasons(_flag_reasons(flags), review_reasons(result, opt.schema_ or dt.schema(), ft, dtt,
                                                                      opt.fieldThresholds))
        reasons = review_mode(fl.review.mode, reasons)
        result.review.reasons = reasons
        new = status
        trying = opt.source == TRY_SOURCE   # 3.4.1: a dry run tells nobody and sends nothing elsewhere
        for f in flags:
            if f["action"] == "notify" and not trying:
                self._notify(fl, doc_id, f)
        route = next((f for f in flags if f["action"] == "route" and f.get("routeTo")), None)
        if route and trying:
            result.warnings.append(f"Would be sent to process {route['routeTo']} because {route['rule']}: {route['message']}")
            route = None
            new = "invalid"
        if any(f["action"] == "reject" for f in flags):
            new = "invalid"
        elif new == "invalid" and trying:
            pass
        elif route:
            target = self._route(fl, doc_id, route)
            if not target:   # the process to send it to is gone: a person decides instead
                result.review.reasons = _merge_reasons(result.review.reasons, [ReviewReason(field=route.get("field"), reason="rule", rule=route["rule"],
                                                                                         message=route["message"] + " (the process to send it to does not exist)")])
                new = "validation"
            if target:
                result.warnings.append(f"Sent to process {target} because {route['rule']}: {route['message']}")
                result.review.required, result.review.status = False, ReviewStatus.not_required
                new = "invalid"
        elif reasons and status == "success":
            new = "validation"
        elif not reasons and status == "validation":
            new = "success"     # reference data confirmed the only doubtful values
            result.review.required, result.review.status = False, ReviewStatus.not_required
            result.warnings = [w for w in result.warnings if not w.endswith("needs review")]
        if flags:
            result.warnings.extend(f"{f['rule']}: {f['message']}" for f in flags if f["action"] not in ("warn", "notify"))
        if new == "validation":
            result.review.required, result.review.status = True, ReviewStatus.pending
        self.store.save_result(result)  # also persists lookup enrichment
        return new

    #: below this an AI engine's answer counts as "fits no type" (its own confidence, 0-1)
    RECOGNISE_MIN = 0.5

    def _recogniser(self, opt: ProcessOptions):
        """The engine that recognises document types (DOCAUTO_DEFAULT_CLASSIFY), when one is set and may run; None:
        the words on the page."""
        engine = (os.environ.get("DOCAUTO_DEFAULT_CLASSIFY") or "").strip()
        if not engine:
            return None
        try:
            found = [p for p in self.svc.router.candidates("extraction", [Capability.CLASSIFY], [], engine, "extraction", strict=True)
                     if p.info.runsLocally or not opt.localOnly]
        except DocAutoError as e:
            log.warning("recognise engine %s not used: %s", engine, e)
            return None
        return found[0] if found else None

    @staticmethod
    def _splits(prov) -> bool:
        """The recognise engine is a service that splits the whole file (it sees the file, not each page's text)."""
        return prov is not None and Capability.SPLIT in prov.info.capabilities

    def _service_parts(self, prov, types: list[DocType], doc_id: str, opt: ProcessOptions, result: DocumentResult,
                       count: int, split: bool) -> Optional[list[dict]]:
        """The file's parts as a recognise-and-split service sees them (3.4.0), or None to use the words on the page
        (the service failed: noted on the document). The service is sent the file itself."""
        data, _name, mime = self.store.file_bytes(doc_id)
        names = {dt.name: dt.id for dt in types}
        try:
            segments = prov.instance.split(data, mime, count, list(names), {dt.name: dt.description for dt in types},
                                           segment=split)
        except DocAutoError as e:
            result.warnings.append(f"Recognised by the words on the page: {prov.info.id} failed ({e})")
            return None
        self.svc._meter(None, doc_id, opt, prov, Capability.CLASSIFY, count, "classify", result)
        return parts_from_segments(segments, count, names, self.RECOGNISE_MIN, split)

    def _recognise_pages(self, texts: list[str], types: list[DocType], doc_id: str, opt: ProcessOptions,
                         result: DocumentResult) -> Optional[list[tuple[Optional[str], float]]]:
        """Each page's type as the recognise engine sees it, from every type's name and description (3.4.0), or
        None to use the words on the page (no engine set, it may not run, or it failed: noted on the document).
        A page with no text keeps the words' answer (nothing to recognise); a cloud AI engine sees masked text."""
        prov = self._recogniser(opt)
        if prov is None:
            if (os.environ.get("DOCAUTO_DEFAULT_CLASSIFY") or "").strip():
                result.warnings.append("Recognised by the words on the page: the recognise engine may not run here")
            return None
        names = {dt.name: dt.id for dt in types}
        descriptions = {dt.name: dt.description for dt in types}
        masks = self.svc._masks(prov, opt)
        out: list[tuple[Optional[str], float]] = []
        asked = 0
        try:
            for txt in texts:
                if not txt.strip():
                    out.append((None, 0.0))
                    continue
                shown = pii.PiiMasker().mask(txt) if masks else txt
                c = prov.instance.classify(_PageText(shown), list(names), descriptions)
                asked += 1
                dt_id = names.get(c.label)
                out.append((dt_id if dt_id and c.confidence >= self.RECOGNISE_MIN else None, round(float(c.confidence), 3)))
        except DocAutoError as e:
            result.warnings.append(f"Recognised by the words on the page: {prov.info.id} failed ({e})")
            return None
        if asked:
            self.svc._meter(None, doc_id, opt, prov, Capability.CLASSIFY, asked, "classify", result)
        return out

    def _split(self, fl: Flow, doc_id: str, result: DocumentResult, opt: ProcessOptions) -> str:
        types = self.flow_doctypes(fl)
        texts = ["\n".join(l.text for l in p.lines) for p in result.pages]
        prov = self._recogniser(opt)
        data, file_name, mime = self.store.file_bytes(doc_id)
        # 4.0: a file read as a file (Office, HTML, text, e-mail) cannot be cut into page ranges: it stays one
        # document, and the split services (which read PDFs and images) are not asked
        whole = is_file_document(mime)
        segs = self._service_parts(prov, types, doc_id, opt, result, len(texts), fl.classify.split) \
            if self._splits(prov) and not whole else None
        if segs is None:
            segs = split_pages(texts, types, fl.classify.minScore, fl.classify.split and not whole,
                               None if self._splits(prov) else self._recognise_pages(texts, types, doc_id, opt, result))
        stem, by_id = Path(file_name).stem, {d.id: d for d in types}
        for i, s in enumerate(segs, 1):
            dt = by_id.get(s["doctype"]) if s["doctype"] else None
            if len(segs) == 1:
                part, ext = data, Path(file_name).suffix
            else:
                part, ext = extract_pages(data, mime, s["pages"])
            label = (dt.name if dt else "unclassified").lower().replace(" ", "-")
            name = f"{stem}_{i}-{label}{ext}" if len(segs) > 1 else file_name
            child_opt = self._options(fl, dt, opt.source, parentId=doc_id, reuseFrom=doc_id, reusePages=s["pages"])
            self.svc.submit(part, name, child_opt, wait=opt.waitChildren)
        result.warnings.append(f"Split into {len(segs)} document(s): " + ", ".join(
            f"pages {s['pages'][0]}-{s['pages'][-1]} → {by_id[s['doctype']].name if s['doctype'] else 'unclassified'}"
            for s in segs))
        self.store.save_result(result)
        return "split"

    def resplit(self, batch_id: str, parts: list[dict], wait: bool = False) -> dict:
        """A person corrects how a scanned batch was split: parts [{"pages": [1, 2], "docType": id or None}]. The
        documents split from it before are removed (an approved one cannot be: the batch is then left as it is), and
        each part is read again as its type. Pages are numbered from 1; every part needs at least one page."""
        row = self.store.doc_row(batch_id)
        if not row or row["status"] != "split":
            raise InvalidInput("only a batch that was split can be split again")
        fl = self.flow(row["instance_id"])
        res = self.store.get_result(batch_id)
        count = len(res.pages) if res else 0
        seen: set[int] = set()
        clean = []
        for p in parts:
            pages = sorted({int(x) for x in (p.get("pages") or [])})
            if not pages or pages[0] < 1 or pages[-1] > count:
                raise InvalidInput(f"each part needs pages between 1 and {count}")
            if seen & set(pages):
                raise InvalidInput("a page can be in one part only")
            seen |= set(pages)
            dt = self.doctype(p["docType"]) if p.get("docType") else None
            clean.append((pages, dt))
        if not clean:
            raise InvalidInput("give at least one part")
        kids = self.store.children(batch_id)
        if any(k["status"] == "validated" for k in kids):
            raise InvalidInput("a part of this batch is already approved: it cannot be split again")
        for k in kids:
            self.store.delete_document(k["id"])
        data, file_name, mime = self.store.file_bytes(batch_id)
        stem = Path(file_name).stem
        made = []
        for i, (pages, dt) in enumerate(clean, 1):
            part, ext = extract_pages(data, mime, pages)
            label = (dt.name if dt else "unclassified").lower().replace(" ", "-")
            opt = self._options(fl, dt, row.get("source") or "upload", parentId=batch_id, reuseFrom=batch_id, reusePages=pages)
            made.append(self.svc.submit(part, f"{stem}_{i}-{label}{ext}", opt, wait=wait)["documentId"])
        if res:
            res.warnings.append("Split again by a person: " + ", ".join(
                f"pages {p[0]}-{p[-1]} → {dt.name if dt else 'unclassified'}" for p, dt in clean))
            self.store.save_result(res)
        return {"documentId": batch_id, "children": made}

    # ---------------------------------------------------------------- documents & review
    def document(self, doc_id: str, brief: bool = False) -> dict:
        row = self.store.doc_row(doc_id)
        if not row:
            raise InvalidInput(f"unknown document '{doc_id}'")
        row["flowId"] = row.pop("instance_id")
        row["flags"] = json.loads(row["flags"]) if row.get("flags") else []
        if brief:
            return {"status": row["status"], "flowId": row["flowId"], "doctypeId": row["doctype_id"]}
        res = self.store.get_result(doc_id)
        row["fields"] = {f.name: f.out() for f in res.fields} if res else {}
        row["confidence"] = {f.name: f.confidence for f in res.fields} if res else {}
        row["locations"] = locations(res) if res else {}      # where each value is on the pages (review highlight)
        row["einvoice"] = res.einvoice if res else None       # e-invoice XML / QR data and its checks
        row["reviewReasons"] = [r.model_dump() for r in self._review_reasons(res, row)] if res else []
        row["children"] = self.store.children(doc_id) if row["status"] == "split" else []
        if len(row["children"]) == 1:   # 3.4.3: the batch is one document: its results are that part's
            row["onlyPart"] = row["children"][0]["id"]
        row["error"] = self.store.last_job_error(doc_id)
        return row

    @staticmethod
    def _capabilities(fl: Flow, dt: Optional[DocType]) -> list[str]:
        """What the page reader is asked for. A process that names its own page engine and reads Ticked or Signed
        fields also asks for check boxes and signatures (Azure, Textract); the free engines are never excluded by it."""
        caps = list(fl.engine.capabilities or ["ocr_printed"])
        if dt and fl.engine.ocrProvider not in ("", "auto") and any(f.type in ("checkbox", "signature") for f in dt.fields) \
                and "selection_marks" not in caps:
            caps.append("selection_marks")
        return caps

    def try_document(self, flow_id: str, data: bytes, file_name: str) -> dict:
        """A dry run of a process (3.4.1): the document is read as the process would read it (its engines, checks and
        review settings) and then forgotten. Nothing is kept, sent to review, delivered, routed or told."""
        from ..preprocess import sniff_mime
        if sniff_mime(data, file_name) not in READABLE_MIME:
            raise InvalidInput(f"'{file_name}' is not a file Document Automation reads")
        fl = self.flow(flow_id)
        types = self.flow_doctypes(fl)
        if not types:
            raise InvalidInput("the process has no document type yet")
        dt = self._einvoice_type(fl, types, data, file_name) or types[0]
        note = None if len(types) == 1 or fl.classify.mode == "single" else \
            f"Read as {dt.name}: a try reads one document as the process's first type"
        ids = self.svc.submit(data, file_name, self._options(fl, dt, TRY_SOURCE), wait=True)
        doc_id = ids["documentId"]
        try:
            d = self.document(doc_id)
            res = self.store.get_result(doc_id)
            status = d["status"]
            would = [dv.name or dv.type for dv in fl.deliveries if dv.enabled and status in dv.on]
            return {"status": status, "doctypeId": d.get("doctype_id"), "doctypeName": dt.name, "fields": d["fields"],
                    "confidence": d["confidence"], "flags": d["flags"], "reviewReasons": d["reviewReasons"],
                    "warnings": (res.warnings if res else []) + ([note] if note else []), "deliveries": would,
                    "live": fl.status == "live", "error": d.get("error")}
        finally:
            self.store.delete_document(doc_id)

    # ---------------------------------------------------------------- teach from samples
    def test_engines(self, data: bytes, file_name: str, dt_id: str, engines: list[str], compare: str = "pages") -> dict:
        """Test lab: reads one document as a document type with each engine (no fallback to others), and forgets it
        again: nothing is filed in a process, sent to review or delivered. compare: "pages" (the engines read the
        page) or "fields" (3.4.2: the engines read the fields, from the same reading of the page)."""
        fields_compared = compare == "fields"
        dt = self.doctype(dt_id)
        runs = []
        for eng in (engines or ["auto"])[:2]:
            opt = ProcessOptions(**({"extractionProvider": eng or "auto"} if fields_compared else {"ocrProvider": eng or "auto"}),
                                 languages=dt.languages or ["en"], strictProvider=eng not in ("", "auto"), schema=dt.schema())
            t0 = time.time()
            try:
                res = self.svc.process_bytes(data, file_name, opt)
            except DocAutoError as e:
                runs.append({"engine": eng, "error": e.message})
                continue
            try:
                runs.append({"engine": eng, "ms": int((time.time() - t0) * 1000), "confidence": res.mean_line_confidence(),
                             "review": res.review.required,
                             "readBy": list(dict.fromkeys(s.providerId for s in res.provenance.steps
                                                          if s.stage == ("extract" if fields_compared else "digitize"))),
                             "fields": {f.name: {"value": f.value, "confidence": f.confidence, "passed": f.validation.passed,
                                                 "errors": f.validation.errors} for f in res.fields}})
            finally:
                self.store.delete_document(res.documentId)
        return {"docType": dt.id, "runs": runs,
                "fields": [{"name": f.name, "label": (f.label or f.name).split(" / ")[0], "required": f.required}
                           for f in dt.fields if f.type != "table"]}
