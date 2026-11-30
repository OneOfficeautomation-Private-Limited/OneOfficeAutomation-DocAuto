"""Recognising document types page by page and splitting mixed files into parts."""
from __future__ import annotations

import io
import re
from typing import Optional

from .definitions import DocType


# ================================================================== classification & split
class _PageText:
    """A page's text as an engine's classify() reads it (it uses .text only)."""
    def __init__(self, text: str):
        self.text = text


def classify_page(text: str, doctypes: list[DocType]) -> tuple[Optional[str], float, dict[str, float]]:
    low = text.lower()
    scores = {}
    for dt in doctypes:
        s = 0.0
        for term, w in dt.recognition_terms():
            t = term.lower().strip()
            if len(t) >= 2 and re.search(r"(?<![\w])" + re.escape(t) + r"(?![\w])", low):
                s += w
        scores[dt.id] = round(s, 2)
    if not scores:
        return None, 0.0, {}
    best = max(scores, key=scores.get)
    return best, scores[best], scores


def start_anchor(dt: DocType) -> Optional[str]:
    req = next((f for f in dt.fields if f.required and f.type != "table"), None)
    if not req or not req.label:
        return None
    return req.label.split("/")[0].strip().lower()


def split_pages(pages_text: list[str], doctypes: list[DocType], min_score: float, split: bool,
                labels: Optional[list[tuple[Optional[str], float]]] = None) -> list[dict]:
    """Group pages into documents: [{doctype, pages:[1..], score}]. doctype None = unclassified. `labels`: each page's
    type and score as an engine recognised them (3.4.0); without them, the words on the page."""
    by_id = {d.id: d for d in doctypes}
    segs: list[dict] = []
    for i, txt in enumerate(pages_text, 1):
        if labels is not None:
            dt_id, score = labels[i - 1]
        else:
            dt_id, score, _ = classify_page(txt, doctypes)
            if score < min_score:
                dt_id = None
        anchor = start_anchor(by_id[dt_id]) if dt_id else None
        starts_new = bool(anchor and anchor in txt.lower())
        cur = segs[-1] if segs else None
        if not split:
            if cur is None:
                segs.append({"doctype": dt_id, "pages": [i], "score": score})
            else:
                cur["pages"].append(i)
                if score > cur["score"]:
                    cur["doctype"], cur["score"] = dt_id, score
            continue
        if cur and (dt_id == cur["doctype"] or (dt_id is None and cur["doctype"] is not None and not starts_new)) \
                and not (starts_new and cur.get("anchored")):
            cur["pages"].append(i)
            cur["anchored"] = cur.get("anchored") or starts_new
        else:
            segs.append({"doctype": dt_id, "pages": [i], "score": score, "anchored": starts_new})
    for s in segs:
        s.pop("anchored", None)
    return segs


def _plain(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def parts_from_segments(segments: list, count: int, names: dict[str, str], min_conf: float,
                        split: bool) -> list[dict]:
    """A recognise-and-split service's parts as the flow's parts [{doctype, pages, score}] (3.4.0). A part's type is
    matched to the process's types by name (case, spaces and signs ignored); below `min_conf` it fits none. Pages
    the service left out become parts of their own with no type; a page in two parts stays in the first. `split`
    False: one part for the whole file, as the most confident type."""
    plain = {_plain(n): i for n, i in names.items()}
    taken: set[int] = set()
    out: list[dict] = []
    for s in segments:
        pages = [p for p in sorted(set(int(x) for x in s.pages)) if 1 <= p <= count and p not in taken]
        if not pages:
            continue
        taken.update(pages)
        conf = 1.0 if s.confidence is None else float(s.confidence)
        dt = names.get(s.label or "") or plain.get(_plain(s.label or "")) if s.label else None
        out.append({"doctype": dt if dt and conf >= min_conf else None, "pages": pages, "score": round(conf, 3)})
    rest = [p for p in range(1, count + 1) if p not in taken]
    for p in rest:
        if out and out[-1]["doctype"] is None and out[-1]["pages"][-1] == p - 1 and out[-1].get("rest"):
            out[-1]["pages"].append(p)
        else:
            out.append({"doctype": None, "pages": [p], "score": 0.0, "rest": True})
    out.sort(key=lambda s: s["pages"][0])
    for s in out:
        s.pop("rest", None)
    if not split and out:
        best = max(out, key=lambda s: (s["doctype"] is not None, s["score"]))
        return [{"doctype": best["doctype"], "pages": list(range(1, count + 1)), "score": best["score"]}]
    return out


def extract_pages(data: bytes, mime: str, pages: list[int]) -> tuple[bytes, str]:
    """Return a new file containing only `pages` (1-based) of the original."""
    if mime == "application/pdf":
        import pypdfium2 as pdfium

        from ..preprocess import PDFIUM_LOCK
        with PDFIUM_LOCK:   # PDFium is not thread-safe
            src = pdfium.PdfDocument(data)
            out = pdfium.PdfDocument.new()
            try:
                out.import_pages(src, [p - 1 for p in pages])
                buf = io.BytesIO()
                out.save(buf)
            finally:
                out.close()
                src.close()
        return buf.getvalue(), ".pdf"
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    frames = []
    for p in pages:
        img.seek(p - 1)
        frames.append(img.copy().convert("RGB"))
    buf = io.BytesIO()
    if len(frames) == 1:
        frames[0].save(buf, format="PNG")
        return buf.getvalue(), ".png"
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    return buf.getvalue(), ".tif"
