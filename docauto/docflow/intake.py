"""Ways in: uploads and watched folders, and the folders a process may use."""
from __future__ import annotations

import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

from .. import folders
from ..config import env_number
from ..errors import InvalidInput, PolicyDenied
from ..intake_guard import REASONS
from .definitions import Flow, READABLE_MIME, SUPPORTED_EXT, log


class IntakePart:
    """Ways in: uploads and watched folders, and the folders a process may use."""

    def upload(self, flow_id: str, data: bytes, file_name: str, source: str = "upload", wait: bool = False,
               require_live: bool = False) -> dict:
        from ..preprocess import sniff_mime
        if sniff_mime(data, file_name) not in READABLE_MIME:   # refused here, whatever way it came in
            raise InvalidInput(f"'{file_name}' is not a file Document Automation reads: PDF, PNG, JPG, TIFF, BMP, WEBP "
                               "or an XML e-invoice")
        fl = self.flow(flow_id)
        if source == "upload" and not fl.intake.upload:
            raise InvalidInput(f"'{fl.name}' takes no uploads: its documents come from agents, e-mail or a folder")
        if require_live and fl.status != "live":
            raise InvalidInput(f"flow '{fl.name}' is a draft - set it live before bots or folders use it")
        types = self.flow_doctypes(fl)
        if not types:
            raise InvalidInput("no document types available - create one first")
        inv_type = self._einvoice_type(fl, types, data, file_name)
        if inv_type is not None:  # an e-invoice needs no recognising or splitting: it says what it is
            ids = self.svc.submit(data, file_name, self._options(fl, inv_type, source), wait=wait)
        elif fl.classify.mode == "single" or (len(types) == 1 and not fl.classify.split):
            ids = self.svc.submit(data, file_name, self._options(fl, types[0], source), wait=wait)
        else:
            opt = self._options(fl, None, source, role="batch", waitChildren=wait)
            ids = self.svc.submit(data, file_name, opt, wait=wait)
            if wait:
                # 3.4.3: a file that is one document of one type is answered with that document, not the batch
                kids = self.store.children(ids["documentId"])
                if len(kids) == 1:
                    batch = ids["documentId"]
                    return {**ids, **self.document(kids[0]["id"], brief=True), "documentId": kids[0]["id"], "batchId": batch}
        return {**ids, **self.document(ids["documentId"], brief=True)}

    # ---------------------------------------------------------------- quarantine (4.1, safe intake)
    @staticmethod
    def _held(r: dict, names: dict) -> dict:
        return {"id": r["id"], "flowId": r["flow_id"], "flowName": names.get(r["flow_id"]) if r["flow_id"] else None,
                "fileName": r["file_name"], "mimeType": r["mime_type"], "size": r["size"], "sha256": r["sha256"],
                "reason": r["reason"], "reasonText": REASONS.get(r["reason"], r["reason"]), "message": r["message"],
                "source": r["source"], "status": r["status"], "createdAt": r["created_at"],
                "decidedBy": r["decided_by"], "decidedAt": r["decided_at"], "documentId": r["document_id"]}

    def quarantine(self, flow_id: Optional[str] = None, status: str = "held") -> list[dict]:
        """Files held at intake (status held, released, deleted or all), newest first."""
        if status not in ("held", "released", "deleted", "all"):
            raise InvalidInput("status can be held, released, deleted or all")
        names = {f.id: f.name for f in self.flows()}
        return [self._held(r, names) for r in self.store.quarantine_list(flow_id, None if status == "all" else status)]

    def quarantine_item(self, qid: str) -> Optional[dict]:
        r = self.store.quarantine_get(qid)
        return self._held(r, {f.id: f.name for f in self.flows()}) if r else None

    def release(self, qid: str, who: str) -> dict:
        """Read a held file as it came in: into its process the way it came, or with the options it was sent with."""
        from ..pipeline import ProcessOptions

        def submit(item: dict, data: bytes) -> dict:
            if item["flow_id"]:   # the way it came in (a process that no longer takes uploads says so)
                return self.upload(item["flow_id"], data, item["file_name"], source=item["source"] or "upload")
            return self.svc.submit(data, item["file_name"], ProcessOptions.model_validate(item["options"] or {}))
        out = self.svc.release(qid, who, submit)
        return {**out, "quarantine": self.quarantine_item(qid)}

    def delete_quarantined(self, qid: str, who: str) -> dict:
        item = self.store.quarantine_get(qid)
        if not item or item["status"] != "held":
            raise InvalidInput("that file is no longer held in quarantine")
        self.store.quarantine_decide(qid, "deleted", who)
        return self.quarantine_item(qid)

    # ---------------------------------------------------------------- folders + SLA watcher
    def scan_folder(self, fl: Flow, require_live: bool = True) -> list[dict]:
        src = Path(fl.intake.inputFolder) if fl.intake.inputFolder else None
        if not src or not self.folder_allowed(str(src), fl):
            return []
        if not src.is_dir():
            return []
        done = src / (os.environ.get("DOCAUTO_PROCESSED_FOLDER") or "processed")
        done.mkdir(exist_ok=True)
        settle = env_number("DOCAUTO_FILE_SETTLE_SECONDS", 2, 0, 600)   # a file still being copied is left until then
        out = []
        for p in sorted(src.iterdir()):
            if not p.is_file() or p.suffix.lower() not in SUPPORTED_EXT or time.time() - p.stat().st_mtime < settle:
                continue
            try:
                data = p.read_bytes()
                target = done / p.name
                if target.exists():
                    target = done / f"{p.stem}_{uuid.uuid4().hex[:6]}{p.suffix}"
                shutil.move(str(p), str(target))
                out.append({"file": p.name, **self.upload(fl.id, data, p.name, source="folder", require_live=require_live)})
            except Exception as e:
                log.exception("folder intake failed for %s", p)
                out.append({"file": p.name, "error": str(e)})
        return out

    # ---------------------------------------------------------------- folders processes may use (3.2.0)
    def folder_allowed(self, path: str, fl: Optional[Flow] = None) -> bool:
        """May a process use this folder now? Says once in the log when a watched folder is outside the list."""
        if folders.allowed(path, self.tenant):
            return True
        if fl is not None and (fl.id, path) not in self._outside_said:
            self._outside_said.add((fl.id, path))
            log.warning("process %s: watched folder %s is not one of the folders processes may use; not read", fl.id, path)
        return False

    def folder_roots(self, value: Optional[str] = None) -> dict:
        """The folders processes may use (value: a list being edited, not saved yet), DocFlow's access to each, the
        processes using each, and the processes using a folder outside the list."""
        rs = folders.roots(self.tenant, value)
        uses = [(f, what, p) for f in self.flows() for what, _, p in self._folder_uses(f)]
        out = []
        for r in rs:
            by = {f.id: f.name for f, _, p in uses if folders.inside(p, [r]) is not None}
            out.append({"name": r.name, "path": r.path, "access": folders.access(r.path),
                        "usedBy": [{"id": k, "name": v} for k, v in by.items()]})
        outside = [{"id": f.id, "name": f.name, "use": what, "path": p}
                   for f, what, p in uses if rs and folders.inside(p, rs) is None]
        return {"limited": bool(rs), "roots": out, "outside": outside}

    def browse_folder(self, path: str, q: str = "") -> dict:
        """One folder inside the list: the folders in it (never files), how many files each would read straight away,
        and which process already watches each. Nothing outside the list is shown."""
        rs = folders.roots(self.tenant)
        if not rs:
            raise InvalidInput("No folders are listed for processes yet: an administrator adds them in Settings > "
                               "Document Automation")
        shown = os.path.normpath(path.strip()) if path.strip() else ""
        root = folders.inside(shown, rs) if shown and os.path.isabs(shown) else None
        if root is None:
            raise PolicyDenied(f"'{path}' is not one of the folders processes may use")
        if not os.path.isdir(shown):
            raise InvalidInput(f"Folder not found: {shown}")
        watched: dict[str, list[dict]] = {}
        for f in self.flows():
            if f.intake.inputFolder:
                watched.setdefault(folders.real(f.intake.inputFolder), []).append({"id": f.id, "name": f.name})
        subs, truncated = [], False
        try:
            with os.scandir(shown) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError as e:
            raise InvalidInput(f"DocFlow cannot open {shown}: {e.strerror or e}")
        for e in entries:
            try:
                if not e.is_dir() or folders.hidden(e):
                    continue
            except OSError:
                continue
            if q and q.casefold() not in e.name.casefold():   # only folders whose name has the words looked for
                continue
            sub = os.path.join(shown, e.name)
            if folders.inside(sub, [root]) is None:       # a link that points outside the allowed folder
                continue
            if len(subs) >= int(env_number("DOCAUTO_FOLDER_LIST_MAX", folders.MAX_FOLDERS, 10, 5000)):
                truncated = True
                break
            subs.append({"name": e.name, "path": sub, "waiting": folders.count_files(sub, SUPPORTED_EXT),
                         "watchedBy": watched.get(folders.real(sub), [])})
        at_root = folders.real(shown) == root.real
        return {"path": shown, "name": root.name if at_root else os.path.basename(shown),
                "root": {"name": root.name, "path": root.path},
                "parent": None if at_root else os.path.dirname(shown),
                "access": folders.access(shown), "waiting": folders.count_files(shown, SUPPORTED_EXT),
                "watchedBy": watched.get(folders.real(shown), []), "folders": subs, "truncated": truncated,
                "shownMax": int(env_number("DOCAUTO_FOLDER_LIST_MAX", folders.MAX_FOLDERS, 10, 5000))}

    def make_folder(self, parent: str, name: str) -> dict:
        """A new folder inside a folder processes may use; returns it as browse_folder does."""
        try:
            name = folders.check_name(name)
        except ValueError as e:
            raise InvalidInput(str(e))
        here = self.browse_folder(parent)                  # inside the list, exists
        target = os.path.join(here["path"], name)
        if os.path.exists(target):
            raise InvalidInput(f"There is already a folder or file named '{name}' in {here['path']}")
        try:
            os.mkdir(target)
        except OSError as e:
            raise InvalidInput(f"DocFlow cannot make the folder {target}: {e.strerror or e}")
        return self.browse_folder(target)
