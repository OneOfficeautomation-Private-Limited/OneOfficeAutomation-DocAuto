"""Discovers and loads engine option packs from options/<pack>/<provider>/manifest.json.

Each provider folder is self-contained (manifest + provider.py), so a pack can be
shipped, licensed and installed separately from the core.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import connections
from .provider import (CONTRACT_VERSION, ENGINE_KIND, PLUGIN_KINDS, RUNTIMES, BaseProvider, Capability,
                       ProviderContext, ProviderInfo)

log = logging.getLogger("docauto.registry")


@dataclass
class RegisteredProvider:
    info: ProviderInfo
    instance: Optional[BaseProvider]
    available: bool
    reason: str = ""
    path: str = ""


def _utc_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def manifest_notes(path: str) -> str:
    """The notes of a plug-in's manifest (how to start a service, what it reads), or "" (4.0, the plug-in list)."""
    if not path:
        return ""
    try:
        m = json.loads((Path(path) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(m.get("notes") or "")


def check_manifest(m: dict) -> None:
    """Raise ValueError when a contract 2.0 manifest is not one (contract 1.0 manifests are read as they are)."""
    if str(m.get("contractVersion", "1.0")) != CONTRACT_VERSION:
        return
    problems = [f"'{k}' missing" for k in ("id", "kind", "runtime", "offline", "inputs", "outputs", "configSchema",
                                            "costUnit", "license") if k not in m]
    if m.get("kind") not in PLUGIN_KINDS:
        problems.append(f"kind must be one of {', '.join(PLUGIN_KINDS)}")
    if m.get("runtime") not in RUNTIMES:
        problems.append(f"runtime must be one of {', '.join(RUNTIMES)}")
    if m.get("runtime") == "inprocess" and "entrypoint" not in m:
        problems.append("'entrypoint' missing (the provider class)")
    schema = m.get("configSchema")
    if not (isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict)):
        problems.append("configSchema must be a JSON Schema object with properties")
    if not isinstance(m.get("inputs"), list) or not isinstance(m.get("outputs"), list):
        problems.append("inputs and outputs must be lists of media types")
    if problems:
        raise ValueError("; ".join(problems))


def _info_from_manifest(m: dict, pack: str) -> ProviderInfo:
    """Contract 2.0 manifests (contractVersion "2.0") name the plug-in kind in `kind` and their cost in
    `costUnit` + `costPerUnit`; contract 1.0 manifests name the engine kind (ocr | classify | extraction)."""
    check_manifest(m)
    v2 = str(m.get("contractVersion", "1.0")) == CONTRACT_VERSION
    plugin_kind = m["kind"] if v2 else ""
    engine_kind = ENGINE_KIND.get(plugin_kind, plugin_kind) if v2 else m.get("kind", "ocr")
    return ProviderInfo(
        id=m["id"], displayName=m.get("displayName", m["id"]), version=m.get("version", "0.0.0"),
        vendor=m.get("vendor", ""), tier=int(m.get("tier", 1)), kind=engine_kind,
        capabilities=[Capability(c) for c in m.get("capabilities", [])],
        languages=m.get("languages", ["*"]), runsLocally=bool(m.get("runsLocally", False)),
        regions=m.get("regions", []), creditCostPerPage=m.get("costPerUnit", m.get("creditCostPerPage", {})),
        supportedMimeTypes=m.get("supportedMimeTypes", []),
        maxPagesPerRequest=m.get("maxPagesPerRequest"), credentialTypes=m.get("credentialTypes", []),
        optionPack=pack, pluginKind=plugin_kind, contractVersion=CONTRACT_VERSION if v2 else "1.0",
        runtime=m.get("runtime", "inprocess"), offline=m.get("offline"), inputs=m.get("inputs", []),
        outputs=m.get("outputs", []), configSchema=m.get("configSchema", {}) if v2 else {},
        costUnit=m.get("costUnit", "page"), license=m.get("license", ""),
        masksPersonalData=bool(m.get("masksPersonalData", False)),
    )


class ProviderRegistry:
    def __init__(self, config: dict):
        self.config = config
        self.providers: dict[str, RegisteredProvider] = {}
        self.tenant = (config.get("storage") or {}).get("tenant") or "default"
        #: 3.4.0: the Model connections the Command Center has for the AI engines (read once per discovery)
        self.connections: dict[str, dict] = {}
        self._rechecked: dict[str, float] = {}
        #: 4.0: when each plug-in was last checked (UTC, ISO), for the plug-in list
        self.checked_at: dict[str, str] = {}

    def register(self, instance: BaseProvider, info: ProviderInfo, settings: dict | None = None) -> None:
        """Programmatic registration (built-ins and tests)."""
        instance.info = info
        settings = settings or {}
        instance.init(ProviderContext(config=settings.get("config", {}),
                                      credentials=settings.get("credentials", {})))
        self.providers[info.id] = RegisteredProvider(info, instance, True, path="builtin")

    def discover(self) -> None:
        root = Path(self.config["options_dir"])
        enabled_packs = {k for k, v in self.config.get("option_packs", {}).items() if v}
        found = []
        for manifest_path in sorted(root.glob("*/*/manifest.json")):
            try:
                found.append((manifest_path, json.loads(manifest_path.read_text(encoding="utf-8")).get("id")))
            except Exception:
                found.append((manifest_path, None))
        self.connections = connections.fetch(
            self.tenant, [i for p, i in found if i and p.parent.parent.name in enabled_packs])
        for manifest_path, _ in found:
            pack = manifest_path.parent.parent.name
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                info = _info_from_manifest(manifest, pack)
            except Exception as e:  # malformed manifest
                log.error("bad manifest %s: %s", manifest_path, e)
                continue
            if pack not in enabled_packs:
                self.providers[info.id] = RegisteredProvider(info, None, False,
                                                             f"option pack '{pack}' not enabled", str(manifest_path.parent))
                continue
            self._load(manifest, info, manifest_path.parent)

    def _load(self, manifest: dict, info: ProviderInfo, folder: Path) -> None:
        settings = self.config.get("providers", {}).get("settings", {}).get(info.id, {})
        if info.id in self.connections:   # the key (and model, address) from a Model connection, in memory only
            settings = connections.apply(info.id, settings, self.connections[info.id])
        try:
            if info.runtime == "http":   # a separate service (4.0): DocFlow only calls it, nothing is imported
                from .plugin_http import HTTP_KINDS, HttpReader
                if info.pluginKind not in HTTP_KINDS:
                    raise ValueError(f"runtime http is for {', '.join(HTTP_KINDS)} plug-ins so far, "
                                     f"not {info.pluginKind}")
                inst: BaseProvider = HttpReader()
                config = {"endpoint": manifest.get("endpoint"),     # the manifest's address unless one is set
                          **{k: v for k, v in settings.get("config", {}).items() if v not in (None, "")}}
            else:
                module_file = folder / manifest.get("module", "provider.py")
                spec = importlib.util.spec_from_file_location(f"docauto_option_{info.id.replace('-', '_')}",
                                                              module_file)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)  # type: ignore[union-attr]
                inst = getattr(module, manifest["entrypoint"])()
                config = settings.get("config", {})
            inst.info = info
            inst.init(ProviderContext(config=config, credentials=settings.get("credentials", {}),
                                      tenant_id=self.tenant))
            if info.runtime == "http":   # its service is asked when a file needs it, not at every start (recheck_http)
                self.providers[info.id] = RegisteredProvider(
                    info, inst, False, "not asked yet: the service is checked when a file needs it", str(folder))
                return
            health = inst.health_check()
            self.checked_at[info.id] = _utc_now()
            if info.id in self.connections and health.ok:
                health.message = f"{health.message} · key from {connections.describe(self.connections[info.id])}"
            self.providers[info.id] = RegisteredProvider(info, inst, health.ok, health.message, str(folder))
        except Exception as e:
            log.warning("provider %s unavailable: %s", info.id, e)
            self.providers[info.id] = RegisteredProvider(info, None, False, f"{type(e).__name__}: {e}", str(folder))

    def get(self, provider_id: str) -> Optional[RegisteredProvider]:
        return self.providers.get(provider_id)

    def recheck_http(self, every_s: float = 30.0) -> bool:
        """Ask the plug-in services that are not ready (not asked yet, or down) whether they are, at most every
        `every_s` seconds each; True when one became ready. A service started after DocFlow is used without a
        restart, and a service that is off does not slow DocFlow's start (4.0)."""
        back = False
        now = time.monotonic()
        for p in self.providers.values():
            if p.info.runtime != "http" or p.available or p.instance is None:
                continue
            if now - self._rechecked.get(p.info.id, -every_s) < every_s:
                continue
            self._rechecked[p.info.id] = now
            health = p.instance.health_check()
            self.checked_at[p.info.id] = _utc_now()
            if health.ok:
                p.available, p.reason, back = True, health.message, True
                log.info("plug-in %s is ready: %s", p.info.id, health.message)
            else:
                p.reason = health.message
        return back

    def available(self, kind: str | None = None) -> list[RegisteredProvider]:
        return [p for p in self.providers.values() if p.available and (kind is None or p.info.kind == kind)]

    def describe(self) -> list[dict]:
        return [{**p.info.to_dict(), "available": p.available, "reason": p.reason}
                for p in sorted(self.providers.values(), key=lambda p: (p.info.tier, p.info.id))]
