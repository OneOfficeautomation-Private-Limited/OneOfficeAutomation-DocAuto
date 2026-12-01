"""API v2, first part (DocFlow 4.0): stored documents in model v2, the JSON Schemas and the plug-ins. Read only.

Base path /api/docs/v2, beside API v1, which is unchanged. The draft of the whole API v2 is
docs/integration/document-intelligence/api-v2.yaml in the platform repository; jobs, review and the rest follow.
Same service token and tenant as v1.
"""
from __future__ import annotations

from typing import Callable, Optional

from fastapi import Depends, FastAPI, HTTPException, Query

from .. import history
from ..document_v2 import ElementKind, document_json_schema, to_v2, values_json_schema
from ..models import FieldSchema
from ..provider import CONTRACT_VERSION, PLUGIN_KINDS
from ..registry import manifest_notes

API2 = "/api/docs/v2"
PARTS = {"elements", "markdown"}          # large, so only when asked for
KINDS = set(ElementKind.__args__)


def _list(values: list[str]) -> set[str]:
    """?include=elements&include=markdown and ?include=elements,markdown both work."""
    return {p.strip() for v in values for p in v.split(",") if p.strip()}


def _type_of(svc, docflow: Callable, doc_id: str) -> tuple[Optional[FieldSchema], Optional[str], Optional[str],
                                                            Optional[str]]:
    """(fields, type id, type name, type version) of a stored document: its DocFlow document type, else the v1
    schema it was read with, else nothing."""
    meta = svc.store.doc_row(doc_id) or {}
    if meta.get("doctype_id"):
        try:
            dt = docflow().doctype(meta["doctype_id"])
            return dt.schema(), dt.id, dt.name, str(dt.version)
        except Exception:   # the type was deleted since: the document is still shown
            pass
    sid = svc.store.document_schema_id(doc_id)
    schema = svc.store.get_schema(sid) if sid else None
    return (schema, sid, schema.name, None) if schema else (None, None, None, None)


def register(app: FastAPI, auth: Callable, service: Callable, docflow: Callable) -> None:
    """Add the v2 routes to the app (auth, service and docflow are API v1's, so tenants and tokens are shared)."""

    @app.get(f"{API2}/documents/{{doc_id}}", tags=["v2"])
    def get_document_v2(doc_id: str,
                        include: list[str] = Query(default=[], description="elements, markdown (left out by default)"),
                        kinds: list[str] = Query(default=[], description="only these element kinds, e.g. line,table"),
                        _: str = Depends(auth)):
        """A stored document in model v2: fields with evidence, inferred, confidence, checks and provenance; with
        include=elements,markdown also every element read and the Markdown with offsets."""
        want, only = _list(include), _list(kinds)
        if want - PARTS:
            raise HTTPException(400, f"include can be {', '.join(sorted(PARTS))}; not {', '.join(sorted(want - PARTS))}")
        if only - KINDS:
            raise HTTPException(400, f"unknown element kind: {', '.join(sorted(only - KINDS))}")
        svc = service()
        res = svc.store.get_result(doc_id)
        if not res:
            raise HTTPException(404, "result not available (unknown document or still processing)")
        schema, type_id, type_name, type_version = _type_of(svc, docflow, doc_id)
        doc = to_v2(res, schema, type_id, type_name, type_version)
        out = doc.model_dump(mode="json", exclude={"elements", "markdown"})
        if "elements" in want:
            out["elements"] = [e.model_dump(mode="json", exclude_none=True) for e in doc.elements
                               if not only or e.kind in only]
        if "markdown" in want:
            out["markdown"] = doc.markdown
        return out

    @app.get(f"{API2}/documents/{{doc_id}}/history", tags=["v2"])
    def get_document_history_v2(doc_id: str, field: Optional[str] = Query(default=None, description="one field only"),
                                _: str = Depends(auth)):
        """A document's history (4.1, TRU-6): every value as it was read (engine, model, confidence, page), filled by
        a lookup, corrected or approved by a person, oldest first; and the engine calls made for it (reading,
        recognising, extracting: model, pages, credits). A document read before 4.1 has its history worked out from
        the stored result (derived: true)."""
        out = history.history(service().store, doc_id, field)
        if out is None:
            raise HTTPException(404, "unknown document")
        return out

    @app.get(f"{API2}/schemas/document", tags=["v2"])
    def document_schema_v2(_: str = Depends(auth)):
        """JSON Schema of model v2 (schemaVersion 2.0)."""
        return document_json_schema()

    @app.get(f"{API2}/types/{{type_id}}/schema", tags=["v2"])
    def type_schema_v2(type_id: str, _: str = Depends(auth)):
        """JSON Schema of one document type's values ({field name: value}): a DocFlow document type by id, or a
        v1 schema by id."""
        svc = service()
        try:
            dt = docflow().doctype(type_id)
            return values_json_schema(dt.schema(), dt.id, str(dt.version))
        except HTTPException:
            raise
        except Exception:
            pass
        schema = svc.store.get_schema(type_id)
        if not schema:
            raise HTTPException(404, "unknown document type")
        return values_json_schema(schema, type_id)

    @app.get(f"{API2}/plugins", tags=["v2"])
    def plugins_v2(kind: list[str] = Query(default=[], description="only these kinds, e.g. reader,extractor"),
                   _: str = Depends(auth)):
        """Every plug-in this DocFlow knows, by kind (plug-in contract 2.0): where it runs, whether it works offline,
        its licence, what it takes and gives, its cost unit, its settings as JSON Schema, and whether it is ready."""
        wanted = _list(kind)
        if wanted - set(PLUGIN_KINDS):
            raise HTTPException(400, f"kind can be {', '.join(PLUGIN_KINDS)}")
        order = {k: i for i, k in enumerate(PLUGIN_KINDS)}
        service().registry.recheck_http()          # plug-ins running as a service: their state now
        out = []
        for p in sorted(service().registry.providers.values(),
                        key=lambda p: (order.get(p.info.pluginKind, 99), p.info.tier, p.info.id)):
            i = p.info
            if wanted and i.pluginKind not in wanted:
                continue
            out.append({"id": i.id, "name": i.displayName, "kind": i.pluginKind, "engineKind": i.kind,
                        "version": i.version, "vendor": i.vendor, "contractVersion": i.contractVersion,
                        "runtime": i.runtime, "offline": i.offline, "runsLocally": i.runsLocally,
                        "license": i.license, "optionPack": i.optionPack,
                        "capabilities": [c.value for c in i.capabilities], "languages": i.languages,
                        "inputs": i.inputs, "outputs": i.outputs, "costUnit": i.costUnit,
                        "costPerUnit": i.creditCostPerPage, "configSchema": i.configSchema,
                        "masksPersonalData": i.masksPersonalData,
                        # 4.0, for the console's plug-in list: a service's address, when it was last checked, and
                        # the manifest's notes (how to start it)
                        "endpoint": getattr(p.instance, "endpoint", None) if i.runtime == "http" else None,
                        "checkedAt": service().registry.checked_at.get(i.id), "notes": manifest_notes(p.path),
                        "available": p.available, "reason": p.reason})
        return {"contractVersion": CONTRACT_VERSION, "kinds": list(PLUGIN_KINDS), "plugins": out}
