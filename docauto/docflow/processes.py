"""Document types and processes: create, change, check and delete them."""
from __future__ import annotations

import json
from typing import Optional

from .. import folders
from ..config import env_number
from ..errors import InvalidInput
from ..models import FieldDef
from ..pipeline import ProcessOptions
from ..words import CURRENCIES
from .definitions import ClassifySettings, Delivery, DocType, EngineChoice, Flow, INBOX_ID, Intake, ReviewSettings, _field_name_ok, _now, _slug
from .library import INVOICE_TOTAL_CHECK, LIBRARY, OLD_CURRENCIES, OLD_INVOICE_CHECK, OLD_PAYMENT, OLD_SAUDI_REGEX


class ProcessesPart:
    """Document types and processes: create, change, check and delete them."""

    # ---------------------------------------------------------------- setup
    def _seed(self) -> None:
        if not self.store.df_list("doctype"):
            for cat, lib in LIBRARY.items():
                self.save_doctype(DocType(id=cat, name=lib["name"], description=lib["description"], category=cat,
                                          keywords=lib["keywords"], checks=lib["checks"],
                                          fields=[FieldDef.model_validate(f) for f in lib["fields"]]), new=True)
        elif not self.store.meta_get("df.library.fallbacks"):
            self._upgrade_fallbacks()
        self.store.meta_set("df.library.fallbacks", "1")
        if not self.store.meta_get("df.library.global"):
            self._upgrade_global()
            self.store.meta_set("df.library.global", "1")
        raw = self.store.df_get("flow", INBOX_ID)
        if raw:
            inbox = Flow.model_validate_json(raw)
            if inbox.name == "Smart Inbox":  # brand rename (v3.1)
                inbox.name = "One Inbox"
                self.store.df_save("flow", INBOX_ID, inbox.name, inbox.model_dump_json(), inbox.status)
        else:
            self.save_flow(Flow(id=INBOX_ID, name="One Inbox", isInbox=True, status="live",
                                description="Drop any document: it is recognised, split and extracted automatically.",
                                classify=ClassifySettings(mode="auto", split=True)), new=True)

    def _upgrade_fallbacks(self) -> None:
        """Once: built-in document types seeded before field fallbacks existed get the library's (the invoice
        supplier and receipt merchant read from the page heading). A fallback set or removed later is kept."""
        for cat, lib in LIBRARY.items():
            raw = self.store.df_get("doctype", cat)
            if not raw:
                continue
            dt, changed = DocType.model_validate_json(raw), False
            for f in dt.fields:
                want = next((x.get("fallback") for x in lib["fields"] if x["name"] == f.name), None)
                if want and f.fallback is None and f.type == "string":
                    f.fallback, changed = want, True
            if changed:
                self.save_doctype(dt)

    def offered_languages(self) -> list[str]:
        """The languages a document type with none of its own is read in: those offered on this server."""
        from .. import languages as langs
        return langs.offered(self.svc.config, self.svc.registry)

    def _upgrade_global(self) -> None:
        """Once (DocFlow 3.3): built-in types seeded with Saudi-only defaults become global. Only values still exactly
        as seeded change: the Saudi VAT / IBAN / ID patterns are removed, the five-currency list grows and keeps
        other codes, payment methods grow, the invoice total check allows missing tax, discounts and charges. Library
        types the install does not have yet (credit note, delivery note, utility bill, contract, other) are added."""
        for cat, lib in LIBRARY.items():
            raw = self.store.df_get("doctype", cat)
            if not raw:
                if self.store.df_list("doctype"):
                    self.save_doctype(DocType(id=cat, name=lib["name"], description=lib["description"], category=cat,
                                              keywords=lib["keywords"], checks=lib["checks"],
                                              fields=[FieldDef.model_validate(f) for f in lib["fields"]]), new=True)
                continue
            dt, changed = DocType.model_validate_json(raw), False
            have = {f.name for f in dt.fields}
            for f in dt.fields:
                if f.regex in OLD_SAUDI_REGEX:
                    f.regex, changed = None, True
                if f.type == "enum" and f.enumValues == OLD_CURRENCIES:
                    f.enumValues, f.allowOther, changed = list(CURRENCIES), True, True
                if f.type == "enum" and f.enumValues == OLD_PAYMENT:
                    want = next((x for x in lib["fields"] if x["name"] == f.name), None)
                    if want:
                        f.enumValues, f.allowOther, changed = list(want["enumValues"]), True, True
                if cat == "invoice" and f.name == "subtotal" and f.required:
                    f.required, changed = False, True
            if cat == "invoice" and OLD_INVOICE_CHECK in dt.checks:
                dt.checks = [INVOICE_TOTAL_CHECK if c == OLD_INVOICE_CHECK else c for c in dt.checks]
                for x in lib["fields"]:   # the check reads discount and other charges: add them when missing
                    if x["name"] in ("discount", "other_charges") and x["name"] not in have:
                        dt.fields.insert(max(0, len(dt.fields) - 2), FieldDef.model_validate(x))
                changed = True
            if changed:
                self.save_doctype(dt)

    # ---------------------------------------------------------------- doc types
    def doctypes(self) -> list[DocType]:
        return [DocType.model_validate_json(b) for b in self.store.df_list("doctype")]

    def doctype(self, dt_id: str) -> DocType:
        b = self.store.df_get("doctype", dt_id)
        if not b:
            raise InvalidInput(f"unknown document type '{dt_id}'")
        return DocType.model_validate_json(b)

    def _check_fields(self, fields: list[FieldDef]) -> None:
        # a type may be saved with no fields yet (a draft); it only recognises documents until fields are added
        seen = set()
        for f in fields:
            if not _field_name_ok(f.name):
                raise InvalidInput(f"field name '{f.name}' must use letters (any script), digits and underscore, "
                                   "and not start with a digit")
            if f.name in seen:
                raise InvalidInput(f"duplicate field '{f.name}'")
            seen.add(f.name)

    def save_doctype(self, dt: DocType, new: bool = False) -> DocType:
        if not dt.name.strip():
            raise InvalidInput("name is required")
        self._check_fields(dt.fields)
        with self._lock:
            if new:
                base = dt.id or _slug(dt.name, "doctype")
                dt.id, n = base, 2
                while self.store.df_get("doctype", dt.id):
                    dt.id, n = f"{base}-{n}", n + 1
                dt.createdAt, dt.version = _now(), 1
            dt.updatedAt = _now()
            self.store.df_save("doctype", dt.id, dt.name, dt.model_dump_json())
        return dt

    def update_doctype(self, dt_id: str, patch: dict) -> DocType:
        cur = self.doctype(dt_id)
        data = cur.model_dump()
        data.update({k: v for k, v in patch.items() if k not in ("id", "createdAt", "updatedAt", "version")})
        new = DocType.model_validate(data)
        if new.model_dump(exclude={"updatedAt", "learning"}) != cur.model_dump(exclude={"updatedAt", "learning"}):
            new.version = cur.version + 1
        return self.save_doctype(new)

    def delete_doctype(self, dt_id: str) -> None:
        self.doctype(dt_id)
        users = [f.name for f in self.flows() if dt_id in f.docTypes]
        if users:
            raise InvalidInput(f"used by flow(s): {', '.join(users)}")
        self.store.df_delete("doctype", dt_id)

    # ---------------------------------------------------------------- flows
    def flows(self) -> list[Flow]:
        out = [Flow.model_validate_json(b) for b in self.store.df_list("flow")]
        return sorted(out, key=lambda f: (not f.isInbox, f.name.lower()))

    def flow(self, flow_id: str) -> Flow:
        b = self.store.df_get("flow", flow_id)
        if not b:
            raise InvalidInput(f"unknown flow '{flow_id}'")
        return Flow.model_validate_json(b)

    @staticmethod
    def _folder_uses(fl: Flow) -> list[tuple[str, str, str]]:
        """The folders a process uses: (what, label, path) for its watched folder and its folder / Excel results."""
        out = [("watched", "Watched folder", fl.intake.inputFolder)] if fl.intake.inputFolder else []
        out += [("results", f"Delivery '{d.name or d.type}'", str(d.params["path"]))
                for d in fl.deliveries if d.type in ("folder", "excel") and d.params.get("path")]
        return out

    def _check_folders(self, fl: Flow, before: Optional[Flow]) -> None:
        """A new or changed folder must be one of the folders processes may use (when the administrator listed any).
        A folder the saved process already had is not checked again: the process can still be edited, while the
        watcher and the deliveries leave a folder outside the list alone."""
        rs = folders.roots(self.tenant)
        if not rs:
            return
        had = {(what, folders.real(p)) for what, _, p in self._folder_uses(before)} if before else set()
        for what, label, p in self._folder_uses(fl):
            if (what, folders.real(p)) not in had and folders.inside(p, rs) is None:
                raise InvalidInput(f"{label}: '{p}' is not one of the folders processes may use. Choose a folder "
                                   "from the list (an administrator sets it in Settings > Document Automation)")

    def _check_flow(self, fl: Flow) -> None:
        if not fl.name.strip():
            raise InvalidInput("name is required")
        if not fl.isInbox and not fl.docTypes:
            raise InvalidInput("choose at least one document type")
        for d in fl.docTypes:
            self.doctype(d)
        for t in (fl.review.fieldConfidence, fl.review.documentConfidence):
            if not 0 <= t <= 1:
                raise InvalidInput("confidence thresholds must be between 0 and 1")
        for name, t in fl.review.fieldThresholds.items():
            if not _field_name_ok(name):
                raise InvalidInput(f"field threshold: '{name}' is not a field name")
            if not 0 <= t <= 1:
                raise InvalidInput(f"field threshold for '{name}' must be between 0 and 1")
        for i, r in enumerate(fl.rules):
            r.id = r.id or f"r{i + 1}"
            if r.type == "lookup" and r.params.get("table") and r.params.get("whereColumn") and self.store.ref_get(r.params["table"])                     and r.params["whereColumn"] not in (self.store.ref_get(r.params["table"]).get("columns") or []):
                raise InvalidInput(f"rule '{r.name or r.type}': reference table has no column '{r.params['whereColumn']}'")
            if r.type == "lookup" and r.params.get("table") and not self.store.ref_get(r.params["table"]):
                raise InvalidInput(f"rule '{r.name or r.type}': reference table '{r.params['table']}' not found")
        for i, d in enumerate(fl.deliveries):
            d.id = d.id or f"d{i + 1}"
            if d.type == "start_bot" and d.params.get("platform"):  # the Command Center starts it: needs the bot, not an address
                if not str(d.params.get("bot", "")).strip():
                    raise InvalidInput(f"delivery '{d.name or d.type}': choose the bot to start")
            elif d.type in ("webhook", "start_bot") and not str(d.params.get("url", "")).startswith(("http://", "https://")):
                raise InvalidInput(f"delivery '{d.name or d.type}': URL must start with http:// or https://")
            if d.type in ("folder", "excel") and not d.params.get("path"):
                raise InvalidInput(f"delivery '{d.name or d.type}': path is required")
            if d.type == "email" and not [a for a in d.params.get("to") or [] if str(a).strip()]:
                raise InvalidInput(f"delivery '{d.name or d.type}': give at least one address or person to send to")
            if d.type == "cloud_storage":
                need = {"s3": ("bucket", "accessKey"), "azure_blob": ("container",), "http_put": ("url",)}.get(d.params.get("provider"))
                if need is None:
                    raise InvalidInput(f"delivery '{d.name or d.type}': choose S3, Azure Blob or a web address")
                missing = [k for k in need if not str(d.params.get(k) or "").strip()]
                if missing:
                    raise InvalidInput(f"delivery '{d.name or d.type}': {', '.join(missing)} is required")
                addr = str(d.params.get("container") or d.params.get("url") or d.params.get("endpoint") or "https://")
                if not addr.startswith(("http://", "https://")):
                    raise InvalidInput(f"delivery '{d.name or d.type}': the address must start with https://")

    def save_flow(self, fl: Flow, new: bool = False, check_folders: bool = True) -> Flow:
        self._check_flow(fl)
        if check_folders:
            b = None if new or not fl.id else self.store.df_get("flow", fl.id)
            self._check_folders(fl, Flow.model_validate_json(b) if b else None)
        with self._lock:
            if new:
                base = fl.id or _slug(fl.name, "flow")
                fl.id, n = base, 2
                # not the id of a process that exists, nor of a deleted one whose documents are kept
                while self.store.df_get("flow", fl.id) or self.store.instance_documents(fl.id, None, 1):
                    fl.id, n = f"{base}-{n}", n + 1
                fl.createdAt, fl.version = _now(), 1
            fl.updatedAt = _now()
            self.store.df_save("flow", fl.id, fl.name, fl.model_dump_json(), fl.status)
        return fl

    def update_flow(self, flow_id: str, patch: dict) -> Flow:
        cur = self.flow(flow_id)
        data = cur.model_dump()
        data.update({k: v for k, v in patch.items() if k not in ("id", "isInbox", "createdAt", "updatedAt", "version")})
        new = Flow.model_validate(data)
        # going live or offline is no new version of the process: the same design runs (RU-071, 17 Dec 2026: a process
        # put live showed "version 3" later, with no change made by anyone)
        if new.model_dump(exclude={"updatedAt", "status"}) != cur.model_dump(exclude={"updatedAt", "status"}):
            new.version = cur.version + 1
        return self.save_flow(new)

    def delete_flow(self, flow_id: str) -> None:
        fl = self.flow(flow_id)
        if fl.isInbox:
            raise InvalidInput("the Smart Inbox cannot be deleted")
        self.store.df_delete("flow", flow_id)

    def flow_doctypes(self, fl: Flow) -> list[DocType]:
        return self.doctypes() if (fl.isInbox and not fl.docTypes) else [self.doctype(d) for d in fl.docTypes]

    # ---------------------------------------------------------------- intake
    def _options(self, fl: Flow, dt: Optional[DocType], source: str, **extra) -> ProcessOptions:
        instructions = None
        parts = []
        if dt and dt.learning.enabled:
            recent = self.store.corrections(dt.id, limit=int(env_number("DOCAUTO_CORRECTIONS_REMEMBERED", 8, 0, 100)))
            if recent:
                parts.append("Recent reviewer corrections for this document type (learn from them):\n" + "\n".join(
                    f"- {c['field']}: extracted {json.dumps(c['original'], ensure_ascii=False)}, corrected to "
                    f"{json.dumps(c['corrected'], ensure_ascii=False)}" for c in recent))
        if dt and dt.examples:
            parts.append(self._example_text(dt))
        instructions = "\n\n".join(p for p in parts if p) or None
        return ProcessOptions(
            ocrProvider=fl.engine.ocrProvider,
            extractionProvider=(fl.engine.extractionByType.get(dt.id) if dt else None) or fl.engine.extractionProvider,
            localOnly=self.over_budget(fl),
            dateOrder=dt.dateOrder if dt else None, decimalMark=dt.decimalMark if dt else None,
            languages=(dt.languages if dt else None) or self.offered_languages(), capabilities=self._capabilities(fl, dt),
            schema=dt.schema() if dt else None, instanceId=fl.id, instanceVersion=fl.version, source=source,
            doctypeId=dt.id if dt else None, fieldThreshold=fl.review.fieldConfidence,
            docThreshold=fl.review.documentConfidence, fieldThresholds=fl.review.fieldThresholds,
            einvoiceFirst=fl.intake.einvoiceFirst, einvoiceStandards=fl.intake.einvoiceStandards, instructions=instructions, maskPii=fl.engine.maskPii,
            cloudImages=fl.engine.allowImages, **extra)

    # ---------------------------------------------------------------- migration from v2 learning instances
    def migrate_instances(self) -> int:
        n = 0
        for body in self.store.list_instance_bodies():
            try:
                inst = json.loads(body)
            except ValueError:
                continue
            if self.store.df_get("flow", inst["id"]):
                continue
            dt = self.save_doctype(DocType(id=f"{inst['id']}-type", name=inst["name"], description=inst.get("description", ""),
                                           category=inst.get("documentType", "custom"),
                                           keywords=LIBRARY.get(inst.get("documentType", ""), {}).get("keywords", []),
                                           languages=inst.get("languages", ["en"]),
                                           fields=[FieldDef.model_validate(f) for f in inst.get("fields", [])],
                                           checks=inst.get("validation", [])), new=True)
            eng = inst.get("engine", {})
            self.save_flow(Flow(id=inst["id"], name=inst["name"], description=inst.get("description", ""), docTypes=[dt.id],
                                engine=EngineChoice(**{k: v for k, v in eng.items() if k in EngineChoice.model_fields}),
                                review=ReviewSettings(fieldConfidence=inst.get("fieldConfidence", 0.85),
                                                      documentConfidence=inst.get("documentConfidence", 0.8)),
                                intake=Intake(inputFolder=inst.get("folders", {}).get("inputFolder", "")),
                                deliveries=[Delivery(type="folder", name="Output folder",
                                                     params={"path": inst["folders"]["outputFolder"]},
                                                     on=["success", "validation", "validated", "invalid", "failed"])]
                                if inst.get("folders", {}).get("outputFolder") else [],
                                status="live" if inst.get("status") == "published" else "draft"), new=True,
                           check_folders=False)
            n += 1
        return n
