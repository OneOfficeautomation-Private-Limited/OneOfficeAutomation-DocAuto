"""Built-in, offline extraction + classification (no AI required).

Strategy per field: key-value pairs -> regex -> 'Label: value' lines -> (optional) a fallback
that needs no label, e.g. the company name at the top of an invoice (FieldDef.fallback).
A value's OCR confidence is the confidence of the words that print the value, not of
the whole line: a poorly read label ('Subtotal:' at 0%) does not make a clearly read
amount doubtful. Tier 3 (LLM) extractors plug in through the same ExtractionProvider contract.
"""
from __future__ import annotations

import ast
import operator
import re
from datetime import datetime
from typing import Any, Optional

from .models import Classification, DocumentResult, ExtractedField, FieldDef, FieldSchema, Line, Page
from .provider import Capability, ExtractionProvider, ExtractRequest, ProviderInfo

_NUM = re.compile(r"[-+(]?\d[\d,\s'’\u00a0\u202f]*(?:[.,]\d+)*\)?-?")
_DIGIT_GAP = re.compile(r"(?<=\d) (?=\d)")
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def ascii_digits(s: str) -> str:
    """Digits of any script (Arabic-Indic, Persian, Devanagari, Bengali, Thai, full-width...) as 0-9."""
    import unicodedata
    return "".join(str(unicodedata.digit(c)) if c.isdigit() and not ("0" <= c <= "9") and unicodedata.digit(c, None) is not None
                   else c for c in s)


# month names in many languages (lower case, without the final dot) -> month number, for dates written with words
_MONTHS: dict[str, int] = {}
for _i, _names in enumerate([
    "january jan januar janvier enero ene janeiro gennaio gen januari ocak styczeń stycznia leden január januar",
    "february feb februar février fevrier febrero febr fevereiro fev febbraio februari şubat luty lutego únor február",
    "march mar märz mars marzo março marco maart mart marzec marca březen március",
    "april apr avril abril aprile april nisan kwiecień kwietnia duben április",
    "may mai mayo maio maggio mei mayıs maj května május",
    "june jun juni juin junio junho giugno haziran czerwiec czerwca červen június",
    "july jul juli juillet julio julho luglio temmuz lipiec lipca červenec július",
    "august aug august août aout agosto agosto augustus ağustos sierpień sierpnia srpen augusztus",
    "september sep sept september septembre septiembre setembro settembre eylül wrzesień września září szeptember",
    "october oct oktober octobre octubre outubro ottobre oktober ekim październik października říjen október",
    "november nov november novembre noviembre novembro novembre kasım listopad listopada november",
    "december dec dezember décembre decembre diciembre dic dezembro dez dicembre december aralık grudzień grudnia prosinec december",
]):
    for _n in _names.split():
        _MONTHS.setdefault(_n, _i + 1)
_ARABIC_MONTHS = {"يناير": 1, "كانون الثاني": 1, "فبراير": 2, "شباط": 2, "مارس": 3, "آذار": 3, "أبريل": 4, "ابريل": 4,
                  "نيسان": 4, "مايو": 5, "أيار": 5, "يونيو": 6, "حزيران": 6, "يوليو": 7, "تموز": 7, "أغسطس": 8, "آب": 8,
                  "سبتمبر": 9, "أيلول": 9, "أكتوبر": 10, "اكتوبر": 10, "تشرين الأول": 10, "نوفمبر": 11,
                  "تشرين الثاني": 11, "ديسمبر": 12, "كانون الأول": 12}


# the document being read: its document type's own date order and decimal mark (set by the pipeline for the time
# one document is processed; empty: the server's settings)
LOCALE: "contextvars.ContextVar[dict]" = __import__("contextvars").ContextVar("docauto_locale", default={})


def _date_order() -> str:
    """How a date with numbers only (03/04/2026) is read when both readings are possible: the document type's
    dateOrder, else DOCAUTO_DATE_ORDER: DMY (day first, the default), MDY (month first, as in the US) or YMD.
    A field's own format always wins."""
    import os
    v = (LOCALE.get().get("dateOrder") or os.environ.get("DOCAUTO_DATE_ORDER") or "DMY").strip().upper()
    return v if v in ("DMY", "MDY", "YMD") else "DMY"


def _words_date(v: str) -> Optional[str]:
    """A date written with a month name in any of the languages above, a CJK date (2026年10月15日) or a Korean one
    (2026년 10월 15일), as YYYY-MM-DD; None when it is none of these."""
    m = re.search(r"(\d{4})\s*[年년]\s*(\d{1,2})\s*[月월]\s*(\d{1,2})\s*[日일]?", v)
    if m:
        y, mo, d = map(int, m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}" if 1 <= mo <= 12 and 1 <= d <= 31 else None
    low = v.lower().replace(".", " ").replace(",", " ")
    for name, mo in _ARABIC_MONTHS.items():
        if name in v:
            nums = re.findall(r"\d{1,4}", v)
            days = [int(n) for n in nums if len(n) <= 2]
            years = [int(n) for n in nums if len(n) == 4]
            if days and years and 1 <= days[0] <= 31:
                return f"{years[0]:04d}-{mo:02d}-{days[0]:02d}"
    m = re.search(r"(\d{1,2})\s*(?:de\s+)?([^\W\d_]{3,})\s*(?:de\s+)?(\d{4})", low) or None
    if m and m.group(2) in _MONTHS:
        return f"{int(m.group(3)):04d}-{_MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}" if 1 <= int(m.group(1)) <= 31 else None
    m = re.search(r"([^\W\d_]{3,})\s+(\d{1,2})\s+(\d{4})", low)
    if m and m.group(1) in _MONTHS and 1 <= int(m.group(2)) <= 31:
        return f"{int(m.group(3)):04d}-{_MONTHS[m.group(1)]:02d}-{int(m.group(2)):02d}"
    return None
_DATE_FORMATS = ["%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d", "%Y.%m.%d",
                 "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%d/%m/%y", "%m/%d/%y", "%d.%m.%y", "%d-%m-%y"]


def _date_formats() -> list[str]:
    """The numeric date formats in the order DOCAUTO_DATE_ORDER asks (month first moves US formats ahead)."""
    order = _date_order()
    if order == "MDY":
        return ["%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%m.%d.%Y", "%Y/%m/%d", "%b %d, %Y", "%B %d, %Y", "%d %b %Y",
                "%d %B %Y", "%m/%d/%y", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y"]
    if order == "YMD":
        return ["%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%y/%m/%d", "%y-%m-%d"] + [f for f in _DATE_FORMATS if not f.startswith("%Y")]
    return _DATE_FORMATS


def _to_float(s: str) -> float:
    """Number with thousands/decimal separators in any common style.

    1,234.50 / 1.234,50 / 6.257.13 (OCR read a comma as a dot) -> the last separator is the decimal
    mark, unless it is followed by exactly three digits and every separator is the same
    (1,234,567). A single '.' is decimal; a single ',' before three digits is thousands.
    """
    s = re.sub(r"[\s'’\u00a0\u202f]", "", s).rstrip(",.")
    neg = False
    if s.startswith("(") and s.endswith(")"):          # (1,234.00): a negative amount in accounting style
        s, neg = s[1:-1], True
    elif s.endswith("-") and not s.startswith("-"):    # 1.234,00-: a trailing minus
        s, neg = s[:-1], True
    s = s.strip("()")
    value = _to_float_plain(s)
    return -value if neg else value


def _decimal_mark() -> str:
    """DOCAUTO_DECIMAL_MARK: auto (worked out from the number), "." or ",": a single separator before three digits
    (1.234 / 1,234) is a decimal mark or a thousands one by this setting."""
    import os
    v = (LOCALE.get().get("decimalMark") or os.environ.get("DOCAUTO_DECIMAL_MARK") or "auto").strip().lower()
    return v if v in (".", ",") else "auto"


def _to_float_plain(s: str) -> float:
    seps = [i for i, ch in enumerate(s) if ch in ".,"]
    if not seps:
        return float(s)
    mark = _decimal_mark()
    if mark != "auto" and len(seps) == 1:
        return float(s.replace(mark, ".")) if s[seps[0]] == mark else float(s.replace(s[seps[0]], ""))
    last, tail = seps[-1], len(s) - seps[-1] - 1
    if len(seps) == 1:
        return float(s.replace(",", "") if s[last] == "," and tail == 3 else s.replace(",", "."))
    if tail == 3 and len({s[i] for i in seps}) == 1:
        return float(re.sub(r"[.,]", "", s))
    return float(re.sub(r"[.,]", "", s[:last]) + "." + s[last + 1:])


def coerce(value: str, ftype: str, fmt: Optional[str] = None) -> tuple[Any, bool]:
    """Return (typed value, ok)."""
    v = ascii_digits((value or "").strip().translate(_AR_DIGITS)).replace("٫", ".").replace("٬", ",")
    if ftype in ("number", "currency"):
        m = _NUM.search(v)
        if not m:
            return value, False
        try:
            return _to_float(m.group(0)), True
        except ValueError:
            return value, False
    if ftype == "date":
        token = re.search(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}|\d{1,2}\s+\w+\s+\d{4}|\w+\s+\d{1,2},\s*\d{4}", v)
        cand = token.group(0) if token else v
        if not fmt and not re.fullmatch(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}", cand):
            words = _words_date(v)        # month names in many languages, CJK and Korean dates
            if words:
                return words, True
        for f in ([fmt] if fmt else []) + _date_formats():
            try:
                py_fmt = _py_date_format(f)
                return datetime.strptime(cand, py_fmt).date().isoformat(), True
            except (ValueError, TypeError):
                continue
        return value, False
    if ftype in ("boolean", "checkbox", "signature"):
        low = v.lower().strip("[]() ")
        # check boxes as engines write them: Azure ":selected:", Textract "[X]" / "SELECTED", symbols
        if low in YES_WORDS or v in ("☑", "☒", "✔", "✓", "[x]", "[X]", "(x)", ":selected:", "SELECTED", "[SIGNATURE]"):
            return True, True
        if low in NO_WORDS or v in ("☐", "[ ]", "( )", ":unselected:", "NOT_SELECTED"):
            return False, True
        if ftype == "signature" and v:
            return True, True     # a signature read as text (a name, initials) means signed
        return value, False
    if ftype == "percentage":
        m = _NUM.search(v)
        if not m:
            return value, False
        try:
            return _to_float(m.group(0)), True
        except ValueError:
            return value, False
    if ftype == "datetime":
        cand = re.sub(r"\s+", " ", v)
        for f in ([fmt] if fmt else []) + _DATETIME_FORMATS:
            try:
                py_fmt = _py_date_format(f)
                return datetime.strptime(cand, py_fmt).isoformat(timespec="minutes"), True
            except (ValueError, TypeError):
                continue
        d, ok = coerce(v, "date", None)
        return (d + "T00:00" if ok else value), ok
    if ftype == "email":
        m = re.search(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)*\.\w{2,}", v)
        return (m.group(0), True) if m else (value, False)
    if ftype == "phone":
        digits = re.sub(r"[^\d+]", "", v)
        return (v, True) if len(re.sub(r"\D", "", digits)) >= 5 else (value, False)
    if ftype == "multienum":
        parts = [x.strip() for x in re.split(r"[,;/،\n]", v) if x.strip()]
        return parts, bool(parts)
    return v, bool(v)


YES_WORDS = {"yes", "true", "y", "1", "x", "نعم", "ja", "oui", "si", "sí", "sim", "da", "evet", "haan", "हाँ", "是", "はい", "예", "ano", "tak", "kyllä", "ναι", "כן", "да"}
NO_WORDS = {"no", "false", "n", "0", "لا", "nein", "non", "não", "nao", "nee", "nie", "hayır", "नहीं", "否", "いいえ", "아니요", "ne", "ei", "όχι", "לא", "нет"}
_DATETIME_FORMATS = ["%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M",
                     "%m/%d/%Y %H:%M", "%d.%m.%Y %H:%M", "%d/%m/%Y %I:%M %p", "%m/%d/%Y %I:%M %p", "%d-%m-%Y %H:%M"]


def _py_date_format(f: str) -> str:
    """A date pattern in YYYY/MM/DD words (or already strptime %-style) as a strptime format."""
    if "%" in f:
        return f
    return (f.replace("YYYY", "%Y").replace("MMMM", "%B").replace("MMM", "%b").replace("MM", "%m").replace("DD", "%d")
            .replace("HH", "%H").replace("hh", "%I").replace("mm", "%M").replace("ss", "%S").replace("A", "%p"))


def _labels(f: FieldDef) -> list[str]:
    labels = [f.name.replace("_", " ")] + ([f.label] if f.label else []) + f.aliases
    out = []
    for l in labels:
        out.extend(p.strip() for p in l.split("/") if p.strip())
    return [l for l in out if l]


def _norm(s: str) -> str:
    return re.sub(r"[\s:_\-#.]+", " ", s.lower()).strip()


def label_matches(text: str, label: str) -> bool:
    """A printed caption (a table header cell) is this label: the same words, or a small OCR slip ('Descriptlon')."""
    a, b = _norm(text), _norm(label)
    if not a or not b:
        return False
    if a == b:
        return True
    from difflib import SequenceMatcher
    return len(b) >= 5 and SequenceMatcher(None, a, b).ratio() >= 0.85


def span_confidence(page: Page, line: Line, start: int, end: int) -> Optional[float]:
    """Mean OCR confidence of the words printing line.text[start:end] (the value, not its label). The line's own
    confidence when its words are not known or do not spell the line text."""
    words = [page.words[i] for i in line.wordIndexes if i < len(page.words)]
    if not words or " ".join(w.text for w in words) != line.text:
        return line.confidence
    pos, confs = 0, []
    for w in words:
        s, e = pos, pos + len(w.text)
        pos = e + 1
        if e > start and s < end and w.confidence is not None:
            confs.append(w.confidence)
    return round(sum(confs) / len(confs), 4) if confs else line.confidence


# the company name printed at the top of a page (FieldDef.fallback = "header_company")
_COMPANY = re.compile(r"(?i)(?<![\w])(?:llc|l\.l\.c\.?|ltd\.?|limited|co\.?|company|corp\.?|corporation|inc\.?|est\.?|"
                      r"establishment|trading|group|holding|industries|enterprises|gmbh|plc|llp|w\.?l\.?l\.?|fze|fzco|"
                      r"pvt\.?|s\.a\.?|s\.a\.s\.?|sas|sarl|s\.l\.?|s\.r\.l\.?|srl|s\.p\.a\.?|spa|ag|kg|ohg|b\.v\.?|bv|n\.v\.?|"
                      r"nv|oy|oyj|ab|a/s|aps|asa|k\.k\.?|pte\.?|pty\.?|sdn\.?\s?bhd\.?|bhd\.?|ltda\.?|s\.?\s?de\s?r\.?l\.?|"
                      r"sp\.\s?z\s?o\.?o\.?|s\.r\.o\.?|kft\.?|zrt\.?|a\.ş\.?|tbk\.?)(?![\w])|"
                      r"شركة|مؤسسة|مجموعة|المحدودة|للتجارة|株式会社|有限会社|合同会社|有限公司|股份有限公司|주식회사|ООО|ОАО|ПАО|АО|ЗАО")
_TITLE = re.compile(r"(?i)\b(?:tax\s+)?invoice\b|\breceipt\b|\bpurchase\s+order\b|\bcredit\s+note\b|\bdebit\s+note\b|"
                    r"\bquotation\b|\bstatement\b|\bdelivery\s+note\b|\brechnung\b|\bgutschrift\b|\bquittung\b|"
                    r"\blieferschein\b|\bbestellung\b|\bfacture\b|\bavoir\b|\bre[çc]u\b|\bbon\s+de\s+(?:commande|livraison)\b|"
                    r"\bfactura\b|\brecibo\b|\balbar[aá]n\b|\bfatura\b|\bnota\s+fiscal\b|\bfattura\b|\bricevuta\b|"
                    r"\bfactuur\b|\bfaktura\b|\bсчет\b|\bсчёт\b|\bнакладная\b|فاتورة|إيصال|ايصال|أمر\s+شراء|إشعار|"
                    r"发票|收据|請求書|領収書|納品書|청구서|영수증|चालान|रसीद")
_NOT_NAME = re.compile(r"(?i)@|www\.|https?:|\.com\b|\b(?:tel|phone|fax|mobile|e-?mail|p\.?\s?o\.?\s?box|street|st\.|road|"
                       r"rd\.|building|floor|district|city|vat|trn|page|telefon|t[ée]l[ée]phone|tel[ée]fono|telefone|"
                       r"stra(?:ß|ss)e|rue|calle|rua|via|ust|tva|iva|btw|gst|seite|página|pagina|iban)\b|"
                       r"هاتف|جوال|ص\.?\s?ب|شارع|الرقم الضريبي|سجل|电话|電話|地址|住所|전화|телефон|улица")
HEADER_TOP = 0.3          # the company line sits in the top 30% of page 1
#: an amount's label may end in one of these words before its colon ("Total due: 1180.00 INR" is the total)
AMOUNT_QUALIFIERS = {"due", "payable", "to pay", "now due"}
#: a number field's label ends in one of these, so its first words name the document ("Invoice number": "Invoice")
_NUMBER_WORDS = re.compile(r"\s*(?:number|no\.?|nr\.?|num|#)\s*$", re.IGNORECASE)
TITLE_NUMBER_CONFIDENCE = 0.85   # a heading "INVOICE INV-2001": the number is printed right after the document's name
TITLE_LINES = 15                 # looked for in the first lines of the first page only


def title_number(doc: DocumentResult, f: FieldDef) -> Optional[tuple[str, Page, Line]]:
    """A document number printed as a heading right after the document's name, with no label of its own:
    "INVOICE INV-2001", "Tax Invoice # 77-A", "CREDIT NOTE CN-12". The name comes from the field's own labels
    ("Invoice number" gives "Invoice"); the line holds nothing else, and the number has a digit and is no date or amount."""
    stems = {_NUMBER_WORDS.sub("", l).strip() for l in _labels(f) if _NUMBER_WORDS.search(l)}
    stems = [s for s in stems if len(s) >= 2]
    if not stems or not doc.pages:
        return None
    p = doc.pages[0]
    for line in p.lines[:TITLE_LINES]:
        for stem in stems:
            m = re.match(r"^\s*(?:tax\s+|commercial\s+)?" + re.escape(stem) + r"\s*[#:：]?\s*([A-Za-z0-9][\w\-/.]*)\s*$", line.text, re.IGNORECASE)
            if not m:
                continue
            raw = m.group(1).rstrip(".")
            if not re.search(r"\d", raw) or coerce(raw, "date")[1] or re.fullmatch(r"\d[\d,]*\.\d{2}", raw):
                continue
            return raw, p, line
    return None


HEADER_CONFIDENCE = 0.75  # at most: a guess from layout, so a person checks it unless e-invoice data confirms it
HEADER_CONFIRMED = 0.92   # 4.1: the same company confirmed elsewhere on the page (header_confirmed)
# e-mail and web domains that say nothing about who sent a document
_FREE_MAIL = {"gmail", "googlemail", "outlook", "hotmail", "live", "msn", "yahoo", "ymail", "icloud", "me", "aol",
              "proton", "protonmail", "zoho", "yandex", "mail", "gmx", "web", "qq", "163", "126", "sina", "rediffmail",
              "naver", "daum", "hanmail", "libero", "orange", "free", "wanadoo", "t-online", "seznam", "wp", "o2"}
_DOMAIN_WORDS = {"www", "mail", "email", "co", "com", "net", "org", "gov", "edu", "ac", "biz", "info", "invoice",
                 "invoices", "billing", "accounts", "finance", "ap", "ar", "sales", "shop", "store", "group", "my"}
_EMAIL_OR_WEB = re.compile(r"(?i)[\w.+-]+@((?:[\w-]+\.)+[a-z]{2,})|(?:https?://|www\.)((?:[\w-]+\.)+[a-z]{2,})")
# fields that name the other party (the buyer, where it is delivered): their block is not the issuer's
_PARTY = re.compile(r"(?i)customer|buyer|bill|ship|client|consignee|recipient|sold|deliver|purchaser")


def _name_words(text: str) -> list[str]:
    """The words of a company name that tell it apart: no legal form (Ltd, LLC, GmbH...), no 'the', 'and', '&'."""
    plain = _COMPANY.sub(" ", text or "")
    return [w for w in re.findall(r"[^\W_]+", plain.lower()) if len(w) >= 3 and w not in ("the", "and", "und", "des")]


def header_confirmed(page: Page, line: Line, others=()) -> Optional[str]:
    """How the company in a page heading is confirmed elsewhere on the page, or None: an e-mail or web domain made of
    its name ("billing@northstar.example" for Northstar Office Supplies Ltd; free mail like gmail does not count), or
    the name printed again on another line. Lines just after another party's label ("Bill to", "Customer") are left
    out: that block is the buyer's."""
    words = _name_words(line.text)
    if not words:
        return None
    joined = {"".join(words), "".join(words[:2])}
    party_labels = [l for l, g in others if g.type == "string" and _PARTY.search(g.name)]
    buyer_rows: set[int] = set()
    for i, other in enumerate(page.lines):
        if any(_find_label(other.text, l) for l in party_labels):
            buyer_rows.update(range(i, i + 5))
    name = " ".join(line.text.lower().split())
    for i, other in enumerate(page.lines):
        if other is line or i in buyer_rows:
            continue
        for m in _EMAIL_OR_WEB.finditer(other.text):
            labels = [x for x in (m.group(1) or m.group(2)).lower().split(".")[:-1] if x not in _DOMAIN_WORDS]
            if not labels or labels[0] in _FREE_MAIL:
                continue
            for lab in labels:
                parts = lab.split("-")
                flat = "".join(parts)
                # the name, a word of it, or a name shortened after its first word ("redwoodsafe" for Redwood
                # Safety Equipment)
                if (lab in joined or flat in joined or any(len(p) >= 4 and p in words for p in parts)
                        or (len(words[0]) >= 4 and flat.startswith(words[0]))):
                    return f"e-mail or web domain {(m.group(1) or m.group(2)).lower()}"
        if len(name) >= 6 and name in " ".join(other.text.lower().split()):
            return f"the name again on line {i + 1}"
    return None


def _find_label(text: str, label: str) -> Optional[tuple[int, int, bool]]:
    """Locate a label in a line as a whole word/phrase. Returns (start, end, fuzzy) or None."""
    pat = re.compile(r"(?<![\w])" + re.escape(label) + r"(?![\w])", re.IGNORECASE)
    m = pat.search(text)
    if m:
        return m.start(), m.end(), False
    if len(label) < 6:
        return None
    # fuzzy: compare token windows (handles OCR slips like 'Subtota]')
    from difflib import SequenceMatcher
    n = len(label.split())
    tokens = [(t.start(), t.end()) for t in re.finditer(r"\S+", text)]
    for k in range(len(tokens) - n + 1):
        s, e = tokens[k][0], tokens[k + n - 1][1]
        window = text[s:e].rstrip(":：")
        if re.search(r"[:：]", window):  # a label never spans the label/value separator
            continue
        if SequenceMatcher(None, window.lower(), label.lower()).ratio() >= 0.85:
            return s, e, True
    return None


def _amount_like(text: str, currency: bool = True) -> bool:
    """Is this text an amount, perhaps with a few words of its label and a currency marker around it (4.1)?
    Yes: "/ fees €9.00", "n662.60" (a PDF that printed ₹ as n), "GBP 1,476.00", "11,500.00 SAR", "DUE €275.98".
    No: a number inside other words ("Shipping Carton 60L", "Net 15 days Currency GBP"), a rate ("15%"), or, for
    money, a number glued to a Latin letter (a unit: "60L", "40W")."""
    v = ascii_digits((text or "").strip().translate(_AR_DIGITS))
    m = _NUM.search(v)
    if not m:
        return False
    pre, post = v[:m.start()].strip(), v[m.end():].strip()
    if pre and (len(pre.split()) > 3 or len(pre) > 25 or re.search(r"\d", pre)):
        return False
    if post:
        if len(post) > 4 or re.search(r"\d", post) or post.startswith("%"):
            return False
        if currency and re.match(r"[A-Za-z]", v[m.end():]):
            return False
    return True


def _other_label_at(text: str, others, at_start: bool) -> Optional[int]:
    """Where another field's label begins in a text with a value of that field after it, or None (4.1): "...
    Invoice Date 2026-01-12" (inside a value: at_start False) or "Discount n16.57" (a next line: at_start True). A
    text field's label counts only when it has two words or a colon after it, so "Total Office Supplies" stays a name."""
    best = None
    for label, g in others or ():
        # a label stands alone between spaces ("NZ-GST-9429048123456" is a tax id, not "GST" and an amount)
        for m in re.finditer(r"(?:(?<=\s)|^)" + re.escape(label) + r"(?=[\s:：.]|$)", text, re.IGNORECASE):
            before = text[:m.start()].strip(" :：#-\t.,;|")
            if at_start and before:
                break
            if not at_start and not before:
                continue
            tail = text[m.end():]
            rest = tail.lstrip(" :：#-\t.")
            if not rest:
                continue
            if g.type in ("string", "enum") and " " not in label.strip() and not tail.lstrip().startswith((":", "：")):
                continue
            if not coerce(rest, g.type, g.format)[1]:
                continue
            if g.type in ("currency", "number") and not _amount_like(rest, g.type == "currency"):
                continue
            if best is None or m.start() < best:
                best = m.start()
            break
    return best


def _same_row(page: Page, i: int, line: Line) -> list[Line]:
    """The page's other lines on the same visual row as line i (their middles within half a line's height), nearest
    first: a value a reader gave as a line of its own beside its label (4.1)."""
    b = line.bbox
    if b is None or b.h <= 0:
        return []
    mid, out = b.y + b.h / 2, []
    for j, other in enumerate(page.lines):
        o = other.bbox
        if j == i or o is None or o.h <= 0:
            continue
        if abs((o.y + o.h / 2) - mid) <= min(b.h, o.h) / 2 and (o.x >= b.x + b.w or o.x + o.w <= b.x):
            gap = o.x - (b.x + b.w) if o.x >= b.x + b.w else b.x - (o.x + o.w)
            out.append((gap, other))
    return [o for _, o in sorted(out, key=lambda t: t[0])]


class RulesExtractor(ExtractionProvider):
    """Deterministic extractor shipped with the core (works air-gapped)."""

    def extract(self, req: ExtractRequest) -> list[ExtractedField]:
        doc = req.document
        out = []
        # every field's labels, so a value stops where another field's label and value begin (4.1)
        labelled = [(l, g) for g in req.schema.fields if g.type != "table" and g.method == "extract" for l in _labels(g)]
        for f in req.schema.fields:
            if f.method != "extract":   # worked out / picked: AI reading only; the rules leave it empty
                out.append(ExtractedField(name=f.name, type=f.type, value=None, confidence=0.0, providerId=self.info.id,
                                          notes=["needs AI reading"]))
            elif f.type == "table":
                out.append(self._table(doc, f))
            else:
                out.append(self._scalar(doc, f, [(l, g) for l, g in labelled if g.name != f.name]))
        return out

    def _scalar(self, doc: DocumentResult, f: FieldDef, others: list = ()) -> ExtractedField:
        """One field. others: (label, field) of the type's other fields, so a value stops at the next field's label."""
        labels = _labels(f)
        nl = [_norm(l) for l in labels]
        # 1) key-value pairs from structure-capable engines
        for p in doc.pages:
            for kv in p.keyValuePairs:
                if _norm(kv.key) in nl or any(n and n in _norm(kv.key) for n in nl):
                    val, ok = coerce(kv.value, f.type, f.format)
                    if ok:
                        return self._field(f, val, kv.value, kv.confidence, p.pageNumber, kv.valueBbox, 0.95)
        # 2) explicit regex, if given, has priority over label heuristics
        if f.regex:
            m = re.search(f.regex, doc.text, re.IGNORECASE | re.MULTILINE)
            if m:
                raw = m.group(1) if m.groups() else m.group(0)
                val, ok = coerce(raw, f.type, f.format)
                if ok:
                    page, line = self._locate(doc, raw)
                    conf = None
                    if line:
                        at = line.text.find(raw)
                        conf = span_confidence(page, line, at, at + len(raw))
                    return self._field(f, val, raw, conf, page.pageNumber if page else None,
                                       line.bbox if line else None, 0.9)
            # OCR often splits long numbers with a space ("35075291 7034233"): retry per line without them
            for p in doc.pages:
                for line in p.lines:
                    joined = _DIGIT_GAP.sub("", line.text)
                    m = re.search(f.regex, joined, re.IGNORECASE) if joined != line.text else None
                    if m:
                        raw = m.group(1) if m.groups() else m.group(0)
                        val, ok = coerce(raw, f.type, f.format)
                        if ok:
                            return self._field(f, val, raw, line.confidence, p.pageNumber, line.bbox, 0.9)
        # 3) "Label: value" on the same line, or value on the next line.
        #    Most specific label wins (longest, at line start); tolerant to small OCR errors.
        matches = []
        for p in doc.pages:
            for i, line in enumerate(p.lines):
                for label in labels:
                    hit = _find_label(line.text, label)
                    if hit is None:
                        continue
                    start, end, fuzzy = hit
                    s = len(label) + (5 if line.text[:start].strip(" :#-") == "" else 0) - (3 if fuzzy else 0)
                    matches.append((s, p, i, line, start, end, fuzzy))
        matches.sort(key=lambda m: (m[6], -m[0]))  # exact label matches before fuzzy ones
        for _, p, i, line, start, end, fuzzy in matches:
            rest = line.text[end:]
            # a near-miss in the middle of a line, with no ':' after it, is a word, not a label
            # ("Globex Supplies Ltd" is a company name, not "Supplier: Ltd")
            if fuzzy and line.text[:start].strip(" :#-\t") and not re.match(r"\s*[:：]", rest):
                continue
            colon = re.search(r"[:：]", rest)
            if colon and re.search(r"[^\W\d_]{2,}", rest[:colon.start()]) and not (
                    f.type in ("currency", "number") and rest[:colon.start()].strip().lower() in AMOUNT_QUALIFIERS):
                continue  # the printed label is longer ("Supplier VAT No:" is not "Supplier:"; "Total due:" is "Total")
            after = rest.lstrip(" :：#-\t.")   # "Invoice No. GB-2026-0001": the "." ends the label
            if f.type in ("currency", "number"):   # "VAT 15%: 150.00", "GST (18%) 90.00": the amount, not the rate
                # also a rate alone after the label ("GST (19.00%)" with its amount elsewhere on the row)
                after = re.sub(r"^\(?\s*\d{1,2}(?:[.,]\d+)?\s*%\s*\)?\s*[:：=]?\s*(?=\S|$)", "", after)
            # "GB-2026-0001 Invoice Date 2026-01-12": the value stops where another field's label and value begin
            cut = _other_label_at(after, others, at_start=False)
            if cut is not None:
                after = after[:cut].rstrip(" ,;|-–\t")
            # an amount label followed by words with figures in them is a word in a description
            # ("Shipping Carton 60L" is an item, not the shipping charge): neither the row nor the next line is its value
            in_text = (f.type in ("currency", "number") and bool(after) and re.search(r"\d", after) is not None
                       and not _amount_like(after, f.type == "currency"))
            candidates = []   # (text, OCR confidence of the value's words, where it is)
            if after:
                at = line.text.find(after, end)
                at = at if at >= 0 else len(line.text) - len(after)
                candidates.append((after, span_confidence(p, line, at, at + len(after)), line.bbox))
            if not in_text and (not after or (f.type in ("currency", "number")
                                              and not _amount_like(after, f.type == "currency"))):
                # the value printed on the same row but read as a line of its own (a right-aligned amount the PDF
                # gives before its label: "n662.60" / "Subtotal", "n15.00" / "Shipping / fees"), nearest first;
                # before the next line (4.1)
                for other in _same_row(p, i, line):
                    if other.text.strip() and _other_label_at(other.text, others, at_start=True) is None:
                        candidates.append((other.text, other.confidence, other.bbox))
            if i + 1 < len(p.lines) and not in_text:
                nxt = p.lines[i + 1]
                # a next line that is another field's label and value ("Discount n16.57") is not this value
                if _other_label_at(nxt.text, others, at_start=True) is None:
                    candidates.append((nxt.text, nxt.confidence, nxt.bbox))
            for c, conf, box in candidates:
                # an amount is amount-like: not a number inside other words ("Shipping Carton 60L", "Net 15 days")
                if f.type in ("currency", "number") and not _amount_like(c, f.type == "currency"):
                    continue
                val, ok = coerce(c, f.type, f.format)
                if ok and (f.type != "enum" or not f.enumValues or f.allowOther or val in f.enumValues):
                    return self._field(f, val, c, conf, p.pageNumber, box, 0.75 if fuzzy else 0.9)
        # 4) enum without a label: a single allowed value printed anywhere (e.g. "Total: 11,500.00 SAR")
        if f.type == "enum" and f.enumValues:
            hits = {}
            for p in doc.pages:
                for line in p.lines:
                    for v in f.enumValues:
                        if v not in hits and re.search(r"(?<![\w])" + re.escape(v) + r"(?![\w])", line.text):
                            hits[v] = (p, line)
            if len(hits) == 1:
                v, (p, line) = next(iter(hits.items()))
                return self._field(f, v, line.text, line.confidence, p.pageNumber, line.bbox, 0.88)
        # 5) a number printed as a heading after the document's name, with no label ("INVOICE INV-2001")
        if f.type == "string":
            hit = title_number(doc, f)
            if hit:
                raw, p, line = hit
                conf = TITLE_NUMBER_CONFIDENCE * (line.confidence if line.confidence is not None else 0.95)
                return ExtractedField(name=f.name, type=f.type, value=raw, rawText=line.text, confidence=round(conf, 4),
                                      page=p.pageNumber, bbox=line.bbox, providerId=self.info.id)
        # 6) no label printed: a fallback the document type asks for

        if f.fallback == "header_company" and f.type == "string":
            hit = header_company(doc)
            if hit:
                p, line = hit
                # 4.1: confirmed elsewhere on the page (its e-mail or web domain, or the name again), a heading is no
                # longer only a guess from layout
                level = HEADER_CONFIRMED if header_confirmed(p, line, others) else HEADER_CONFIDENCE
                conf = level * (line.confidence if line.confidence is not None else 0.9)
                return ExtractedField(name=f.name, type=f.type, value=line.text.strip(), rawText=line.text,
                                      confidence=round(conf, 4), page=p.pageNumber, bbox=line.bbox,
                                      providerId=self.info.id)
        return ExtractedField(name=f.name, type=f.type, value=None, confidence=0.0, providerId=self.info.id)

    def _table(self, doc: DocumentResult, f: FieldDef) -> ExtractedField:
        col_names = [c.name for c in f.columns]
        for p in doc.pages:
            for t in p.tables:
                grid = t.to_matrix()
                if not grid:
                    continue
                mapping = {}
                for c in f.columns:
                    at = next((k for lbl in _labels(c) for k, h in enumerate(grid[0])
                               if k not in mapping.values() and label_matches(h, lbl)), None)
                    if at is not None:
                        mapping[c.name] = at
                if not mapping:
                    continue
                rows = []
                for r in grid[1:]:
                    row = {}
                    for c in f.columns:
                        if c.name in mapping:
                            row[c.name], _ = coerce(r[mapping[c.name]], c.type, c.format)
                    rows.append(row)
                return ExtractedField(name=f.name, type="table", value=rows, confidence=t.confidence or 0.8,
                                      page=p.pageNumber, bbox=t.bbox, providerId=self.info.id,
                                      rawText=f"{len(rows)} rows; columns {list(mapping)} of {col_names}")
        return ExtractedField(name=f.name, type="table", value=[], confidence=0.0, providerId=self.info.id)

    def _locate(self, doc: DocumentResult, raw: str) -> tuple[Optional[Page], Optional[Line]]:
        for p in doc.pages:
            for l in p.lines:
                if raw in l.text:
                    return p, l
        return None, None

    def _field(self, f, val, raw, ocr_conf, page, bbox, strategy_conf) -> ExtractedField:
        conf = strategy_conf * (ocr_conf if ocr_conf is not None else 0.9)
        return ExtractedField(name=f.name, type=f.type, value=val, rawText=raw, confidence=round(conf, 4),
                              page=page, bbox=bbox, providerId=self.info.id)

    def classify(self, doc: DocumentResult, labels: list[str]) -> Classification:
        text = doc.text.lower()
        scores = []
        for label in labels:
            words = [w for w in re.split(r"[\s_/|,]+", label.lower()) if len(w) > 2]
            hits = sum(text.count(w) for w in words)
            scores.append((label, hits))
        total = sum(s for _, s in scores) or 1
        scores.sort(key=lambda x: -x[1])
        cands = [{"label": l, "confidence": round(s / total, 4)} for l, s in scores]
        best = cands[0] if scores and scores[0][1] > 0 else {"label": "other", "confidence": 0.0}
        return Classification(label=best["label"], confidence=best["confidence"], candidates=cands)


def header_company(doc: DocumentResult) -> Optional[tuple[Page, Line]]:
    """The company name printed as the heading of page 1 (an invoice's issuer), or None.

    Looks only above the title ('Tax Invoice', 'فاتورة', 'Receipt'...) or, without a title, at the first lines in the
    top of the page, and stops at the first labelled line ('X: ...'). A candidate is mostly letters: no date, amount
    or ID, no address or contact line. The most prominent wins: a company suffix (LLC, Ltd, Co., Est., Trading,
    شركة, مؤسسة...), then the tallest text, then the topmost. Without a suffix only the first heading line is taken."""
    page = next((p for p in doc.pages if p.lines), None)
    if page is None:
        return None
    cands = []
    for l in sorted((l for l in page.lines if l.bbox.y < HEADER_TOP), key=lambda l: (l.bbox.y, l.bbox.x)):
        t = l.text.strip()
        if re.search(r"[:：]", t):
            break               # labelled data starts: the heading is over
        if _TITLE.search(t):
            if cands:
                break           # the issuer's name is printed above the document title
            continue
        letters, digits = sum(ch.isalpha() for ch in t), sum(ch.isdigit() for ch in t)
        # a heading name: mostly letters, a few digits allowed ("3M", "7-Eleven", "Studio 54"), up to 12 words
        if (letters < 2 or digits > 4 or letters < 0.5 * len(t.replace(" ", "")) or len(t.split()) > 12
                or _NOT_NAME.search(t)):
            continue
        cands.append(l)
    if not cands:
        return None
    best = max(cands, key=lambda l: (bool(_COMPANY.search(l.text)), round(l.bbox.h, 3), -l.bbox.y))
    if not _COMPANY.search(best.text) and best is not cands[0]:
        return None
    return page, best


RULES_INFO = ProviderInfo(
    id="builtin-rules", displayName="Built-in rules extractor", version="1.0.0", vendor="Oneofficeautomation",
    tier=1, kind="extraction", capabilities=[Capability.EXTRACT_SCHEMA, Capability.CLASSIFY],
    languages=["*"], runsLocally=True, creditCostPerPage={"extract_schema": 0, "classify": 0},
    optionPack="core", contractVersion="2.0", license="Included with DocFlow",
)


# ------------------------------------------------------------- validation rules

_ALLOWED_FUNCS = {"sum": sum, "round": round, "abs": abs, "len": len, "min": min, "max": max,
                  # value_or(x, default): x, or default when x is missing (checks that allow optional fields)
                  "value_or": lambda v, d=0: d if v in (None, "", []) else v}
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod, ast.USub: operator.neg, ast.UAdd: operator.pos,
        ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
        ast.Gt: operator.gt, ast.GtE: operator.ge}


def safe_eval(expr: str, names: dict[str, Any]) -> Any:
    """Evaluate arithmetic/comparison rules over field values without exec()."""

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.Name):
            if n.id not in names:
                raise NameError(n.id)
            return names[n.id]
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.BoolOp):
            vals = [ev(v) for v in n.values]
            return all(vals) if isinstance(n.op, ast.And) else any(vals)
        if isinstance(n, ast.Compare):
            left = ev(n.left)
            for op, comp in zip(n.ops, n.comparators):
                right = ev(comp)
                if type(op) not in _OPS or not _OPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _ALLOWED_FUNCS:
            return _ALLOWED_FUNCS[n.func.id](*[ev(a) for a in n.args])
        if isinstance(n, ast.Attribute):  # table column access: line_items.amount
            base = ev(n.value)
            if isinstance(base, list):
                return [r.get(n.attr) for r in base if isinstance(r, dict) and r.get(n.attr) is not None]
        raise ValueError(f"unsupported expression element: {type(n).__name__}")

    return ev(ast.parse(expr, mode="eval"))
