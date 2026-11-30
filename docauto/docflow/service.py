"""DocFlowService: one service per tenant, made of one part per area (see the part modules)."""
from __future__ import annotations

import threading
import time
from typing import Optional

from .. import outbox
from ..config import env_number
from ..pipeline import DocumentService
from .definitions import log
from .delivery import DeliveryPart
from .insights import InsightsPart
from .intake import IntakePart
from .processes import ProcessesPart
from .processing import ProcessingPart
from .review import ReviewPart


class DocFlowService(ProcessesPart, IntakePart, ProcessingPart, ReviewPart, DeliveryPart, InsightsPart):
    def __init__(self, svc: DocumentService, tenant: str = "default"):
        self.svc = svc
        self.tenant = tenant              # the platform tenant: "Start a bot" deliveries call back as this tenant
        self.store = svc.store
        self._lock = threading.Lock()
        self._xlsx_lock = threading.Lock()
        self._stop = threading.Event()
        self._watcher: Optional[threading.Thread] = None
        self._last_poll: dict[str, float] = {}
        self._outside_said: set[tuple[str, str]] = set()   # watched folders outside the list, logged once each
        svc.post_processors.append(self._post_process)
        svc.listeners.append(self._on_event)
        self._seed()
        # deliveries and Command Center events go through the durable outbox (docauto.outbox)
        self.outbox = outbox.Sender(self.store, {"delivery": self._send_delivery_item, "event": self._send_event_item},
                                    on_sent=self._outbox_sent, on_failed=self._outbox_failed,
                                    name=f"docflow-outbox-{tenant}")
        self.outbox.start()
        from ..testsets import TestSets
        self.testsets = TestSets(self)
        self._maint = threading.Thread(target=self._maintenance_loop, name=f"docflow-maintenance-{tenant}",
                                       daemon=True)
        self._maint.start()

    def _maintenance_loop(self) -> None:
        self.testsets.mark_interrupted()
        while True:
            try:
                self.enforce_retention()
            except Exception:
                log.exception("retention failed")
            if self._stop.wait(3600):
                return

    def start_watcher(self, interval: Optional[float] = None) -> None:
        if self._watcher and self._watcher.is_alive():
            return
        interval = interval or env_number("DOCAUTO_WATCH_SECONDS", 5, 1, 3600)

        def loop():
            last_sla = 0.0
            while not self._stop.wait(interval):
                for fl in self.flows():
                    if fl.status != "live" or not fl.intake.inputFolder:
                        continue
                    if time.time() - self._last_poll.get(fl.id, 0) < max(5, fl.intake.pollSeconds):
                        continue
                    self._last_poll[fl.id] = time.time()
                    try:
                        self.scan_folder(fl)
                    except Exception:
                        log.exception("watcher failed for %s", fl.id)
                if time.time() - last_sla > 60:
                    last_sla = time.time()
                    try:
                        self.check_sla()
                    except Exception:
                        log.exception("SLA check failed")

        self._watcher = threading.Thread(target=loop, name="docflow-watcher", daemon=True)
        self._watcher.start()

    def stop_watcher(self) -> None:
        """Stop this DocFlow's background threads: folder watcher, outbox sender, housekeeping."""
        self._stop.set()
        self.outbox.stop()
