"""Service configuration (YAML) with ${ENV_VAR} substitution for secrets."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

_ENV = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")
_warned = False   # the warning about running without a config file is given once

DEFAULT_CONFIG: dict[str, Any] = {
    "deployment_profile": "onprem_airgapped",
    "option_packs": {"tier1_opensource": True, "tier2_cloud": False, "tier3_ai": False},
    "residency": {"allowed_regions": [], "allow_cross_border": False},
    "providers": {"allow": ["*"], "deny": [], "settings": {}},
    "defaults": {"screen_ocr": "tesseract", "document_ocr": "tesseract", "extraction": "builtin-rules"},
    "fallback": {"on_error": ["tesseract"], "low_confidence": {"threshold": 0.0, "escalate_to": None}},
    "human_review": {"field_confidence_threshold": 0.85, "document_confidence_threshold": 0.80},
    # database_url: None = DOCAUTO_DATABASE_URL, else an embedded PostgreSQL in <data_dir>/postgres (docauto.db).
    # 4.1.1: where data goes and how long it is kept follow DOCAUTO_DATA_DIR and DOCAUTO_RETENTION_DAYS without a
    # config file too (before, a DocFlow started without DOCAUTO_CONFIG used ./data whatever DOCAUTO_DATA_DIR said)
    "storage": {"data_dir": "${DOCAUTO_DATA_DIR:-./data}", "retention_days": "${DOCAUTO_RETENTION_DAYS:-30}",
                "database_url": None, "schema_prefix": None, "key_file": None, "tenant": "default"},
    "privacy": {"mask_pii": True},
    "languages": {"offered": ""},   # offered for document types; empty: what the OCR engines read (docauto.languages)
    "options_dir": None,
}


def env_number(key: str, default: float, low: float = 0, high: float = float("inf")) -> float:
    """A number setting from the environment (DOCAUTO_...), within [low, high]; the default when unset or wrong."""
    import os
    try:
        return max(low, min(high, float(os.environ.get(key) or default)))
    except ValueError:
        return default


def _subst(value: Any, env: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        out = _ENV.sub(lambda m: env.get(m.group(1)) or (m.group(2) or ""), value)
        if out != value:  # typed values coming from environment variables
            low = out.strip().lower()
            if low in ("true", "yes", "on"):
                return True
            if low in ("false", "no", "off"):
                return False
            if low in ("", "null", "none"):
                return None
        return out
    if isinstance(value, dict):
        return {k: _subst(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_subst(v, env) for v in value]
    return value


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | Path | None = None, env: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """env: the variables to substitute (default: the process environment; a tenant adds its own settings)."""
    path = path or os.environ.get("DOCAUTO_CONFIG")
    cfg = DEFAULT_CONFIG
    if path and Path(path).exists():
        with open(path, encoding="utf-8") as f:
            cfg = _merge(DEFAULT_CONFIG, yaml.safe_load(f) or {})
    else:
        global _warned
        if not _warned:   # once: the settings the config file reads from the environment do not apply
            _warned = True
            import logging
            logging.getLogger("docauto.config").warning(
                "no config file (%s): DocFlow runs on its built-in defaults, and the DOCAUTO_* settings the config file "
                "reads do not apply (only DOCAUTO_DATA_DIR and DOCAUTO_RETENTION_DAYS do). Set DOCAUTO_CONFIG to "
                "config/document-service.yaml", path or "DOCAUTO_CONFIG is not set")
    cfg = _subst(cfg, os.environ if env is None else env)
    if not cfg.get("options_dir"):
        cfg["options_dir"] = str(Path(__file__).resolve().parent.parent / "options")
    return cfg
