"""Suggesting document type fields from sample documents."""
from __future__ import annotations

import re

from ..extraction import coerce
from ..models import DocumentResult, FieldDef
from ..words import ISO_CURRENCIES
from .definitions import DocType, _snake
from .library import LIBRARY
from .recognition import classify_page


# ================================================================== teach from samples
# "Label: value" in any script: a label starts with a letter and has letters, digits and a few signs
_LABEL_VALUE = re.compile(r"^\s*([^\W\d_][\w .%#/()'&-]{1,38}?)\s*[:：]\s*(.+?)\s*$")


def infer_type(values: list[str]) -> str:
    vals = [v for v in values if v]
    if not vals:
        return "string"
    if all(coerce(v, "date")[1] and re.search(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}", v) for v in vals):
        return "date"
    cur = r"(?:\b(?:" + "|".join(ISO_CURRENCIES) + r")\b|R\$|Rs\.?|[$€£¥₹﷼₩₺₽₪₫₦₱฿]|ر\.س|kr|zł|Kč|CHF)"
    if all(re.fullmatch(cur + r"?\s*-?\d[\d,]*(\.\d+)?\s*" + cur + "?", v.strip()) for v in vals):
        has_dec = any(re.search(r"[.,]\d{2}\b", v) for v in vals)
        return "currency" if has_dec or any(re.search(cur, v) for v in vals) else "number"
    return "string"


def suggest_from_results(results: list[DocumentResult]) -> dict:
    """Heuristic proposal of a Doc Type from OCR results of a few samples (no AI needed)."""
    found: dict[str, dict] = {}
    texts = []
    for r in results:
        texts.append(r.text)
        for p in r.pages:
            for line in p.lines:
                m = _LABEL_VALUE.match(line.text)
                if not m:
                    continue
                label, value = m.group(1).strip(), m.group(2).strip()
                if re.fullmatch(r"[\d\s.,/-]+", label):
                    continue
                key = label.lower()
                e = found.setdefault(key, {"label": label, "values": [], "count": 0})
                e["values"].append(value)
                e["count"] += 1
    # category guess
    best_cat, best_score = "custom", 0.0
    joined = "\n".join(texts)
    for cat, lib in LIBRARY.items():
        dt = DocType(name=lib["name"], keywords=lib["keywords"], fields=[FieldDef.model_validate(f) for f in lib["fields"]])
        _, s, _ = classify_page(joined, [dt])
        if s > best_score:
            best_cat, best_score = cat, s
    fields, used = [], set()
    for e in sorted(found.values(), key=lambda x: -x["count"]):
        name = _snake(e["label"]) or f"field_{len(fields) + 1}"
        if name in used:
            continue
        used.add(name)
        fields.append({"name": name, "type": infer_type(e["values"]), "label": e["label"], "aliases": [],
                       "required": e["count"] >= len(results), "samples": e["values"][:3], "source": "found on samples"})
    # merge with library template when the category is recognised
    if best_cat != "custom" and best_score >= 3:
        for f in LIBRARY[best_cat]["fields"]:
            labels = [p.strip().lower() for p in (f.get("label") or "").split("/")] + [a.lower() for a in f.get("aliases", [])]
            match = next((x for x in fields if x["label"].lower() in labels), None)
            if match:
                match.update({"name": f["name"], "type": f["type"], "label": f["label"], "aliases": f.get("aliases", []),
                              **({"regex": f["regex"]} if f.get("regex") else {}),
                              **({"columns": f["columns"]} if f.get("columns") else {})})
                match["source"] = "found on samples · matched template"
            elif f["name"] not in used:
                fields.append({**f, "samples": [], "source": f"{LIBRARY[best_cat]['name']} template (not seen on samples)",
                               "suggestOff": True})
                used.add(f["name"])
    langs = sorted({l.language for r in results for p in r.pages for l in p.lines if l.language})
    # title lines (short, no 'label: value') near the top identify the document type
    titles = []
    for r in results[:1]:
        for line in [l for p in r.pages[:1] for l in p.lines][:4]:
            t = line.text.strip()
            if 3 <= len(t) <= 40 and ":" not in t and not re.search(r"\d", t):
                titles.append(t)
    return {"category": best_cat, "categoryScore": best_score,
            "name": LIBRARY[best_cat]["name"] if best_cat != "custom" else "New document type",
            "languages": langs or ["en"], "keywords": LIBRARY.get(best_cat, {}).get("keywords", []) or titles[1:3] or titles[:1],
            "checks": LIBRARY.get(best_cat, {}).get("checks", []), "fields": fields, "method": "rules"}
