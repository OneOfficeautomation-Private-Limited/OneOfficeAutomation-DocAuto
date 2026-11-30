"""Events and deliveries: the outbox, webhooks, files, Excel, e-mail and the platform."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

import httpx

from .. import events, folders
from ..config import env_number
from ..errors import DocAutoError, InvalidInput
from .checks import reply_reason
from .definitions import Delivery, Flow, HELD, TRY_SOURCE, VAULT_PREFIX, log
from .files import document_markdown


# ================================================================== service
def platform_callback(tenant: str) -> tuple[str, dict]:
    """Where a platform "Start a bot" delivery goes: the Command Center (DOCAUTO_PLATFORM_URL; {tenant} is replaced in
    SaaS), authenticated with this service's own token, so no secret is stored in a process."""
    base = events.platform_base(tenant)
    if not base:
        raise RuntimeError("DOCAUTO_PLATFORM_URL is not set: DocFlow does not know where the Command Center is")
    return base + "/api/docflow-callback/start-bot", {"X-OOA-Tenant": tenant, **events.platform_auth()}


class DeliveryPart:
    """Events and deliveries: the outbox, webhooks, files, Excel, e-mail and the platform."""

    # ---------------------------------------------------------------- events: learning + delivery
    def _on_event(self, event: str, doc_id: str, **info) -> None:
        row = self.store.doc_row(doc_id)
        if not row or not row.get("instance_id") or row.get("source") == TRY_SOURCE:
            return
        status = info.get("status") or row["status"]
        if event == "validated" and status == "validated" and row.get("doctype_id"):
            self._learn(row["doctype_id"], doc_id, info.get("corrections") or [])
        if status in ("success", "validated", "invalid", "failed", "validation"):
            try:
                fl = self.flow(row["instance_id"])
            except InvalidInput:
                return
            platform = ({"success": "processed", "validation": "needs_review", "failed": "failed"} if event == "processed" else
                        {"validated": "approved", "invalid": "rejected"} if event == "validated" else {}).get(status)
            if platform:
                self._event(platform, doc_id, fl, status)
            self._queue_deliveries(fl, doc_id, status)

    def _event(self, event: str, doc_id: str, fl: Optional[Flow] = None, status: Optional[str] = None) -> None:
        """Queue an event for the OOA Command Center (docauto.events) in the outbox, in the caller's transaction.
        Nothing is queued without DOCAUTO_PLATFORM_URL. Never raises."""
        if not events.platform_base(self.tenant):
            return
        try:
            row = self.store.doc_row(doc_id)
            if not row or not row.get("instance_id"):
                return
            fl = fl or self.flow(row["instance_id"])
            res = self.store.get_result(doc_id)
            payload = events.body(event, doc_id, fl.id, fl.name, status or row["status"], row.get("file_name"),
                                  row.get("doctype_id"), {f.name: f.out() for f in res.fields} if res else {})
            self.store.outbox_add("event", payload, doc_id, fl.id, event, wake=self.outbox.wake)
        except Exception:
            log.exception("event %s for %s failed", event, doc_id)

    def _queue_deliveries(self, fl: Flow, doc_id: str, status: str) -> int:
        """Queue the flow's deliveries for this status in the outbox (sent by the background sender, with retries).
        The payload is taken now, so a later change does not alter what this status delivers."""
        n = 0
        for dv in fl.deliveries:
            if not dv.enabled or status not in dv.on:
                continue
            if fl.status != "live":   # 3.4.1: a draft reads, checks and reviews, but sends nothing (Send a test still does)
                self.store.delivery_log(fl.id, doc_id, dv.name or dv.type, dv.type, False, HELD)
                continue
            body = self.payload(fl, doc_id, status)
            self.store.outbox_add("delivery", {"flowId": fl.id, "flowName": fl.name, "status": status,
                                               "delivery": dv.model_dump(), "body": body},
                                  doc_id, fl.id, dv.name or dv.type, wake=self.outbox.wake)
            n += 1
        return n

    # ---------------------------------------------------------------- outbox handlers (sender thread)
    def _send_event_item(self, item: dict) -> tuple[bool, str, bool]:
        return events.send(self.tenant, item["payload"])

    def _send_delivery_item(self, item: dict) -> tuple[bool, str, bool]:
        p = item["payload"]
        return self._send_delivery(Delivery.model_validate(p["delivery"]), item["document_id"], p["status"], p["body"])

    def _outbox_sent(self, item: dict, detail: str) -> None:
        if item["kind"] == "delivery":
            dv = item["payload"]["delivery"]
            self.store.delivery_log(item["flow_id"], item["document_id"], dv.get("name") or dv["type"], dv["type"],
                                    True, detail)
            if dv["type"] != "start_bot":   # a delivery done: agents may go on from there ("Delivery done" trigger)
                try:
                    self._event("delivered", item["document_id"], self.flow(item["flow_id"]), item["payload"].get("status"))
                except InvalidInput:
                    pass

    def _outbox_failed(self, item: dict, detail: str) -> None:
        """After the last attempt: the delivery log says so and the Command Center hears "delivery_failed"."""
        if item["kind"] != "delivery":
            return
        dv = item["payload"]["delivery"]
        self.store.delivery_log(item["flow_id"], item["document_id"], dv.get("name") or dv["type"], dv["type"],
                                False, detail)
        try:
            fl = self.flow(item["flow_id"])
        except InvalidInput:
            return
        self._event("delivery_failed", item["document_id"], fl, item["payload"]["status"])

    def outbox_status(self, status: Optional[str] = None, limit: int = 100) -> list[dict]:
        return self.store.outbox_list(status, limit)

    def payload(self, fl: Flow, doc_id: str, status: str) -> dict:
        d = self.document(doc_id)
        dtn = None
        if d.get("doctype_id"):
            try:
                dtn = self.doctype(d["doctype_id"]).name
            except InvalidInput:
                pass
        return {"event": f"document.{status}", "flowId": fl.id, "flowName": fl.name, "flowVersion": d.get("instance_version"),
                "documentId": doc_id, "parentId": d.get("parent_id"), "fileName": d.get("file_name"),
                "docType": d.get("doctype_id"), "docTypeName": dtn, "status": status, "fields": d["fields"],
                "confidence": d["confidence"], "flags": d["flags"], "source": d.get("source"),
                "validatedBy": d.get("validated_by"), "processedAt": d.get("updated_at"),
                "fileUrl": f"/api/docs/v1/documents/{doc_id}/file"}

    def _deliver(self, fl: Flow, doc_id: str, status: str, only: Optional[str] = None) -> list[dict]:
        """Send the flow's deliveries now, once each, and log them (the "Test" button; processing uses the outbox)."""
        results = []
        for dv in fl.deliveries:
            if not dv.enabled or (only and dv.id != only) or (not only and status not in dv.on):
                continue
            try:
                ok, detail, _ = self._send_delivery(dv, doc_id, status, self.payload(fl, doc_id, status))
            except Exception as e:
                ok, detail = False, f"{type(e).__name__}: {e}"
            self.store.delivery_log(fl.id, doc_id, dv.name or dv.type, dv.type, ok, detail)
            results.append({"delivery": dv.name or dv.type, "type": dv.type, "ok": ok, "detail": detail})
        return results

    def _send_delivery(self, dv: Delivery, doc_id: str, status: str, body: dict) -> tuple[bool, str, bool]:
        """One attempt at one delivery. Returns (delivered, detail, worth retrying)."""
        try:
            if dv.type in ("webhook", "start_bot"):
                headers = {"Content-Type": "application/json"}
                url = dv.params.get("url", "")
                if dv.type == "start_bot":
                    body = {"bot": dv.params.get("bot", ""), "pool": dv.params.get("pool", ""),
                            "requestedBy": dv.params.get("requestedBy", ""), "input": body}
                    if dv.params.get("platform"):  # the OOA Command Center starts the bot (see platform_callback)
                        try:
                            url, extra = platform_callback(self.tenant)
                        except RuntimeError as e:
                            return False, str(e), False
                        headers.update(extra)
                if dv.params.get("authHeader"):
                    headers["Authorization"] = dv.params["authHeader"]
                extra = dv.params.get("headers") or {}
                if isinstance(extra, dict):   # own headers of a web address delivery (an API key header, a tenant id...)
                    for k, v in extra.items():
                        if not str(k).strip():
                            continue
                        v = str(v)
                        if v.startswith(VAULT_PREFIX):   # 3.4.1: a secret header value is a vault entry, read now, never kept
                            try:
                                v = str(self._platform("secret", {"requestedBy": dv.params.get("requestedBy", ""),
                                                                  "ref": v[len(VAULT_PREFIX):].strip()}).get("value") or "")
                            except Exception as e:   # not set up, refused or not reached: the receiver gets nothing
                                return False, f"header {k}: its vault entry could not be read ({e})", False
                        headers[str(k)] = v
                method = str(dv.params.get("method") or "POST").upper()
                if method not in ("POST", "PUT", "PATCH"):
                    method = "POST"
                try:
                    send = httpx.post if method == "POST" else (lambda *a, **k: httpx.request(method, *a, **k))
                    r = send(url, json=body, headers=headers, timeout=env_number("DOCAUTO_WEBHOOK_TIMEOUT", 15, 1, 600))
                except httpx.HTTPError as e:
                    return False, f"{type(e).__name__}: {e}", True
                ok = r.status_code < 300
                # 4xx other than timeout / too many requests: the receiver refused it, a retry will not help
                return ok, f"HTTP {r.status_code}" + ("" if ok else reply_reason(r)), not ok and not (400 <= r.status_code < 500
                                                                     and r.status_code not in (408, 429))
            if dv.type in ("folder", "excel") and not folders.allowed(str(dv.params.get("path", "")), self.tenant):
                return False, (f"'{dv.params.get('path')}' is not one of the folders processes may use: choose a folder "
                               "from the list in the process"), False
            if dv.type == "folder":
                folder = Path(dv.params["path"]) / status
                folder.mkdir(parents=True, exist_ok=True)
                stem = Path(body["fileName"] or doc_id).stem
                (folder / f"{stem}_{doc_id[:8]}.json").write_text(json.dumps(body, ensure_ascii=False, indent=2,
                                                                             default=str), encoding="utf-8")
                f = self.store.file_bytes(doc_id)
                if f:   # the original, decrypted: the folder is the customer's own output
                    (folder / f"{stem}_{doc_id[:8]}{Path(f[1]).suffix}").write_bytes(f[0])
                    if dv.params.get("saveText"):   # the whole document as text, for search and Knowledge bases
                        res = self.store.get_result(doc_id)
                        if res:
                            (folder / f"{stem}_{doc_id[:8]}.md").write_text(document_markdown(res, body), encoding="utf-8")
                    if dv.params.get("searchablePdf") and not f[1].lower().endswith(".xml"):
                        # a PDF whose text can be searched and copied (the page images with the text read under them)
                        try:
                            pdf = self.svc.searchable_pdf(f[0], f[1], self.offered_languages())
                            (folder / f"{stem}_{doc_id[:8]}_searchable.pdf").write_bytes(pdf)
                        except DocAutoError as e:   # no engine makes searchable PDFs here: the rest is delivered
                            log.warning("searchable PDF for %s not made: %s", doc_id, e)
                if status in ("validated", "invalid"):
                    for p in (Path(dv.params["path"]) / "validation").glob(f"{stem}_{doc_id[:8]}*"):
                        p.unlink(missing_ok=True)
                return True, str(folder), False
            if dv.type == "excel":
                self._append_excel(Path(dv.params["path"]), body)
                return True, dv.params["path"], False
            if dv.type in ("email", "cloud_storage"):
                return self._send_out(dv, doc_id, status, body)
            return False, f"unknown delivery type '{dv.type}'", False
        except OSError as e:   # folder offline, workbook open in Excel...: try again later
            return False, f"{type(e).__name__}: {e}", True
        except Exception as e:
            return False, f"{type(e).__name__}: {e}", False

    def _route(self, fl: Flow, doc_id: str, flag: dict) -> Optional[str]:
        """A failed check that sends the document to another process: the same file goes there as a new document.
        Returns that process's name, or None when it cannot be (missing, the same process: the check then reviews)."""
        try:
            target = self.flow(str(flag["routeTo"]))
        except InvalidInput:
            return None
        if target.id == fl.id:
            return None
        data, file_name, _ = self.store.file_bytes(doc_id)
        self.upload(target.id, data, file_name, source="routed")
        return target.name

    def _notify(self, fl: Flow, doc_id: str, flag: dict) -> None:
        """A failed check that tells people: a mail through the Command Center (never stops the document)."""
        to = [str(x).strip() for x in (flag.get("notify") or []) if str(x).strip()]
        if not to:
            return
        row = self.store.doc_row(doc_id) or {}
        try:
            self._platform("send-mail", {"requestedBy": flag.get("requestedBy") or "", "to": to,
                                         "subject": f"{fl.name}: {row.get('file_name') or doc_id}: {flag['rule']}",
                                         "body": f"{flag['message']}\n\nProcess: {fl.name}\nDocument: {row.get('file_name') or doc_id}"})
        except Exception as e:   # telling people is best effort: the document goes on
            log.warning("notify for %s failed: %s", doc_id, e)

    def _files(self, dv: Delivery, doc_id: str, body: dict) -> list[tuple[str, bytes, str]]:
        """The files a delivery sends: the original (decrypted), the results as JSON, and the text as Markdown, as its
        params ask (files: original, json, markdown; default original and json)."""
        want = dv.params.get("files") or ["original", "json"]
        stem = Path(body.get("fileName") or doc_id).stem
        out = []
        f = self.store.file_bytes(doc_id)
        if "original" in want and f:
            from ..preprocess import sniff_mime
            out.append((f"{stem}_{doc_id[:8]}{Path(f[1]).suffix}", f[0], sniff_mime(f[0], f[1])))
        if "json" in want:
            out.append((f"{stem}_{doc_id[:8]}.json", json.dumps(body, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
                        "application/json"))
        if "markdown" in want:
            res = self.store.get_result(doc_id)
            if res:
                out.append((f"{stem}_{doc_id[:8]}.md", document_markdown(res, body).encode("utf-8"), "text/markdown"))
        return out

    def _platform(self, path: str, payload: dict, timeout: float = 30) -> dict:
        """A call to the Command Center's DocFlow callbacks (this service's token, the tenant)."""
        base = events.platform_base(self.tenant)
        if not base:
            raise RuntimeError("DOCAUTO_PLATFORM_URL is not set: DocFlow does not know where the Command Center is")
        r = httpx.post(base + "/api/docflow-callback/" + path, json=payload, timeout=timeout,
                       headers={"X-OOA-Tenant": self.tenant, **events.platform_auth()})
        if r.status_code >= 300:
            raise RuntimeError(f"the Command Center refused ({r.status_code}): {r.text[:300]}")
        return r.json() if r.content else {}

    def _send_out(self, dv: Delivery, doc_id: str, status: str, body: dict) -> tuple[bool, str, bool]:
        """E-mail (sent by the Command Center) and cloud storage (uploaded from here) deliveries."""
        import base64
        from .. import storage_put
        files = self._files(dv, doc_id, body)
        try:
            if dv.type == "email":
                subject = str(dv.params.get("subject") or "{process}: {file} ({status})")
                for k, v in (("process", body.get("flowName") or ""), ("file", body.get("fileName") or doc_id),
                             ("status", status), ("type", body.get("docTypeName") or "")):
                    subject = subject.replace("{" + k + "}", str(v))
                lines = [f"{k}: {v}" for k, v in (body.get("fields") or {}).items() if not isinstance(v, (list, dict))]
                text = (str(dv.params.get("message")) + "\n\n" if dv.params.get("message") else "") + "\n".join(lines)
                self._platform("send-mail", {"requestedBy": dv.params.get("requestedBy", ""), "to": dv.params.get("to"),
                                             "subject": subject[:200], "body": text, "attachments": [
                                                 {"name": n, "contentType": t, "base64": base64.b64encode(b).decode()}
                                                 for n, b, t in files]})
                return True, "mail to " + ", ".join(map(str, dv.params.get("to") or [])), False
            secret = ""
            if dv.params.get("secretRef"):
                secret = str(self._platform("secret", {"requestedBy": dv.params.get("requestedBy", ""),
                                                       "ref": dv.params["secretRef"]}).get("value") or "")
            where = [storage_put.put_file(dv.params, n, b, t, secret, env_number("DOCAUTO_WEBHOOK_TIMEOUT", 60, 1, 600))
                     for n, b, t in files]
            return True, ", ".join(where), False
        except httpx.HTTPError as e:
            return False, f"{type(e).__name__}: {e}", True
        except RuntimeError as e:   # a 4xx answer is a refusal (wrong key, no access): trying again will not help
            return False, str(e), not re.search(r"\(4\d\d\)|HTTP 4\d\d", str(e))

    def _append_excel(self, path: Path, body: dict) -> None:
        from openpyxl import Workbook, load_workbook
        with self._xlsx_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            wb = load_workbook(path) if path.exists() else Workbook()
            sheet = re.sub(r"[\[\]:*?/\\]", "", body.get("docTypeName") or "Documents")[:31] or "Documents"
            fresh = sheet not in wb.sheetnames
            if fresh:
                ws = wb.create_sheet(sheet)
                if "Sheet" in wb.sheetnames and wb["Sheet"].max_row == 1 and wb["Sheet"].max_column == 1 \
                        and wb["Sheet"].cell(1, 1).value is None:
                    del wb["Sheet"]
            else:
                ws = wb[sheet]
            scal = {k: v for k, v in body["fields"].items() if not isinstance(v, (list, dict))}
            if fresh:
                head = ["document_id", "file_name", "status", "processed_at"] + list(scal)
                ws.append(head)
            else:
                head = [c.value for c in ws[1]]
            for k in scal:
                if k not in head:
                    head.append(k)
                    ws.cell(row=1, column=len(head), value=k)
            row = {"document_id": body["documentId"], "file_name": body["fileName"], "status": body["status"],
                   "processed_at": body["processedAt"], **scal}
            ws.append([row.get(h) for h in head])
            wb.save(path)

    def test_delivery(self, flow_id: str, delivery_id: str) -> list[dict]:
        fl = self.flow(flow_id)
        docs = self.store.instance_documents(flow_id, ["success", "validated"], limit=1)
        if not docs:
            raise InvalidInput("process at least one document in this flow first")
        return self._deliver(fl, docs[0]["id"], docs[0]["status"], only=delivery_id)
