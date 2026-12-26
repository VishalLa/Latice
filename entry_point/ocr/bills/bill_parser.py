from __future__ import annotations

import copy
import re

from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional, Tuple


STATE_CODES = {
    "01": "Jammu & Kashmir", 
    "02": "Himachal Pradesh", 
    "03": "Punjab", 
    "04": "Chandigarh",
    "05": "Uttarakhand", 
    "06": "Haryana", 
    "07": "Delhi", 
    "08": "Rajasthan",
    "09": "Uttar Pradesh", 
    "10": "Bihar", 
    "11": "Sikkim", 
    "12": "Arunachal Pradesh",
    "13": "Nagaland", 
    "14": "Manipur", 
    "15": "Mizoram", 
    "16": "Tripura", 
    "17": "Meghalaya",
    "18": "Assam", 
    "19": "West Bengal", 
    "20": "Jharkhand", 
    "21": "Odisha",
    "22": "Chhattisgarh", 
    "23": "Madhya Pradesh", 
    "24": "Gujarat", 
    "25": "Daman & Diu",
    "26": "Dadra & Nagar Haveli and Daman & Diu", 
    "27": "Maharashtra", 
    "29": "Karnataka",
    "30": "Goa", 
    "31": "Lakshadweep", 
    "32": "Kerala", 
    "33": "Tamil Nadu", 
    "34": "Puducherry",
    "35": "Andaman & Nicobar Islands", 
    "36": "Telangana", 
    "37": "Andhra Pradesh",
    "38": "Ladakh", 
    "97": "Other Territory", 
    "99": "Centre Jurisdiction",
}
_STATE_BY_NAME = {v.lower(): k for k, v in STATE_CODES.items()}
_STATE_BY_NAME.update({
    "jammu and kashmir": "01", 
    "orissa": "21", 
    "pondicherry": "34", 
    "uttaranchal": "05",
    "chattisgarh": "22",
    "new delhi": "07", 
    "nct of delhi": "07", 
    "telengana": "36",
    "andaman and nicobar islands": "35", 
    "andaman and nicobar": "35",
    "dadra and nagar haveli": "26", 
    "daman and diu": "26", 
    "dadra & nagar haveli": "26",
})
_STATE_NAMES_LONGEST_FIRST = sorted(_STATE_BY_NAME, key=len, reverse=True)

# Standard GST slabs (combined rate). 40% is the demerit slab introduced on 22-Sep-2025;
# 12% and 28% stay valid so older invoices don't raise false warnings.
VALID_GST_SLABS = {0, 0.1, 0.25, 1, 1.5, 3, 5, 6, 7.5, 12, 18, 28, 40}

MONEY_TOL = 1.01

PARTY_FIELDS = ("name", "gstin", "pan", "address", "phone", "email", "state", "state_code")
TAX_KEYS = ("cgst", "sgst", "igst", "cess")


def _empty_party() -> Dict[str, Any]:
    return {k: None for k in PARTY_FIELDS}

def _empty_item() -> Dict[str, Any]:
    keys = [
        "description", 
        "hsn_code", "sac_code", 
        "quantity", "unit", "rate", "discount",
        "taxable_amount", "cgst_rate", "cgst_amount", "sgst_rate", "sgst_amount",
        "igst_rate", "igst_amount", "cess_rate", "cess_amount", "total"
    ]
    return {k: None for k in keys}

def _empty_result() -> Dict[str, Any]:
    return {
        "document": {
            "document_type" : None, 
            "invoice_type"  : None, 
            "invoice_number": None,
            "invoice_date"  : None, 
            "due_date"      : None, 
            "currency"      : "INR",
            "place_of_supply": None, 
            "payment_mode"  : None, 
            "amount_in_words": None,
            "notes"         : None, 
            "return_type"   : None,
            "return_context": None,
            "original_invoice_number": None,
        },
        "seller"   : _empty_party(),
        "supplier" : _empty_party(),
        "vendor"   : _empty_party(),
        "buyer"    : _empty_party(),
        "seller_or_supplier_or_vendor": None,
        "items": [],
        "totals": {
            "subtotal"      : None, 
            "taxable_amount": None, 
            "discount"      : None,
            "cgst_amount"   : None, 
            "sgst_amount"   : None, 
            "igst_amount"   : None,
            "cess_amount"   : None, 
            "total_tax"     : None, 
            "other_charges" : None,
            "other_charges_label": None, 
            "round_off"     : None, 
            "grand_total"   : None,
        },
        "tax_rates": {
            "cgst": None, 
            "sgst": None, 
            "igst": None, 
            "cess": None
        },
        "direction": None,
        "warnings": [],
    }
    

# Numbers
_NUM_RX = re.compile(r"(?<!\w)(\(?-?(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?\)?)(?![\w%])(?!\s*%)")
_PLAIN_NUM_RX = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?")

def parse_amount(text: Any) -> Optional[float]:
    """'Rs. 1,23,456.50/-' -> 123456.5 ; '(40.00)' / '40.00-' / '-40' -> -40.0 ; junk -> None."""
    if text is None:
        return None
    s = str(text).strip()
    s = re.sub(r"(?i)\b(?:rs|inr)\.?|₹|/-|\s", "", s).replace(",", "")
    if not s:
        return None
    
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    if s.endswith("-"):
        neg, s = True, s[:-1]
    if s.startswith("-"):
        neg, s = True, s[1:]
    s = s.lstrip("+")
    if not re.fullmatch(r"\d+(?:\.\d+)?|\.\d+", s):
        return None
    
    v = float(s)
    return -v if neg else v

def _numbers_in(text: str) -> List[float]:
    """All amounts in `text`, ignoring percentages."""
    out = []
    for m in _NUM_RX.finditer(text):
        v = parse_amount(m.group(1))
        if v is not None:
            out.append(v)
    return out

def _money(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v) + 0.0, 2)

def _qty(v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    v = round(float(v), 3)
    return int(v) if v == int(v) else v

def _close(
    a: Optional[float], 
    b: Optional[float], 
    tol: float = MONEY_TOL
) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol

def _fmt(v: Optional[float]) -> str:
    return "n/a" if v is None else f"{v:,.2f}"


# Dates
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
)}

def parse_date(text: Any) -> Optional[str]:
    """Parse the first date found in `text` (day-first) -> 'YYYY-MM-DD' or None."""
    if not text:
        return None
    s = str(text)

    def build(y: int, m: int, d: int) -> Optional[str]:
        if y < 100:
            y += 2000
        try:
            return date(y, m, d).isoformat()
        except ValueError:
            return None

    m = re.search(r"(?<!\d)(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})(?!\d)", s)
    if m:
        r = build(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if r:
            return r
    
    m = re.search(r"(?<!\d)(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})(?!\d)", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return build(y, mo, d) or build(y, d, mo)  # fall back to month-first if day-first is invalid
    
    m = re.search(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?[\s\-/.,]*([A-Za-z]{3,9})[\s\-/.,]*(\d{2,4})(?!\d)", s)
    if m and m.group(2)[:3].lower() in _MONTHS:
        return build(int(m.group(3)), _MONTHS[m.group(2)[:3].lower()], int(m.group(1)))
    
    m = re.search(r"([A-Za-z]{3,9})[\s\-/.]*(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})", s)
    if m and m.group(1)[:3].lower() in _MONTHS:
        return build(int(m.group(3)), _MONTHS[m.group(1)[:3].lower()], int(m.group(2)))
    
    return None

# GSTIN / PAN
GSTIN_RX = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d])\b")
GSTIN_LABEL_RX = re.compile(
    r"(?i)\b(?:gstin(?:\s*/\s*uin)?|gst\s*in|gstn|gst\s*(?:no|number|reg(?:istration)?(?:\s*no)?)|uin)\b"
    r"\.?\s*[:\-|]?\s*([0-9A-Za-z]{15})\b"
)
PAN_RX = re.compile(r"\b([A-Z]{5}\d{4}[A-Z])\b")
PAN_LABEL_RX = re.compile(r"(?i)\bpan\b(?:\s*(?:no|number))?\.?\s*[:\-|]?\s*([A-Za-z]{5}\d{4}[A-Za-z])\b")
EMAIL_RX = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PHONE_LABEL_RX = re.compile(
    r"(?i)\b(?:ph(?:one)?|mob(?:ile)?|tel(?:ephone)?|contact|cell)\b\.?\s*(?:no\.?|number)?\s*[:\-|]?\s*"
    r"(\+?\d[\d\s\-()]{6,}\d)"
)
PHONE_BARE_RX = re.compile(
    r"(?<![\d])(?:\+91[\s\-]?|0)?[6-9]\d{9}(?![\d])"
)

_GST_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_TO_DIGIT = str.maketrans("OQDIlZSB", "00011258")
_TO_ALPHA = str.maketrans("012587", "OIZSBT")


def gstin_checksum_ok(g: str) -> bool:
    """Validate the 15th (check) character of a GSTIN."""
    if len(g) != 15 or any(c not in _GST_CHARS for c in g):
        return False
    
    total = 0
    for i, ch in enumerate(g[:14]):
        prod = _GST_CHARS.index(ch) * (1 if i % 2 == 0 else 2)
        total += prod // 36 + prod % 36
    return _GST_CHARS[(36 - total % 36) % 36] == g[14]


def _fix_gstin(cand: str) -> Optional[str]:
    """Repair common OCR confusions (O/0, I/1, S/5 ...) position by position."""
    c = cand.upper()
    if len(c) != 15:
        return None
    fixed = []
    for i, ch in enumerate(c):
        if i in (0, 1, 7, 8, 9, 10):
            fixed.append(ch.translate(_TO_DIGIT))
        elif i in (2, 3, 4, 5, 6, 11):
            fixed.append(ch.translate(_TO_ALPHA))
        elif i == 13:
            fixed.append("Z" if ch in "2" else ch)
        else:
            fixed.append(ch)
    out = "".join(fixed)
    return out if GSTIN_RX.fullmatch(out) else None


def _find_gstin(line: str) -> Optional[str]:
    m = GSTIN_LABEL_RX.search(line)
    if m:
        g = _fix_gstin(m.group(1))
        if g:
            return g
    m = GSTIN_RX.search(line)
    return m.group(1) if m else None


def _state_code_from_text(s: Optional[str]) -> Optional[str]:
    if not s:
        return None
    low = s.lower()
    m = re.search(r"(?<!\d)(\d{2})(?!\d)", low)
    if m and m.group(1) in STATE_CODES:
        return m.group(1)
    
    for name in _STATE_NAMES_LONGEST_FIRST:
        if re.search(rf"\b{re.escape(name)}\b", low):
            return _STATE_BY_NAME[name]
    return None


# Text Prep
def _normalise_text(raw: str) -> str:
    t = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    t = re.sub(r"[│┃｜¦║]", "|", t)
    t = t.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    t = re.sub(r"[\u200b\ufeff]", "", t).replace("\t", "   ")
    t = re.sub(r"(?i)\b[l1]nvoice\b", "Invoice", t)  # classic OCR slip
    return t


def _split_cells(line: str) -> List[str]:
    if "|" in line:
        parts = line.split("|")
        while parts and not parts[0].strip():
            parts.pop(0)
        while parts and not parts[-1].strip():
            parts.pop()
    else:
        parts = re.split(r"\s{2,}", line.strip())
    return [p.strip() for p in parts]


# Label Helpers
_SEP = r"[\s:\-#.|]*"

def _value_after(
    lines: List[str], 
    label_rx: str, 
    value_rx: str = r"[^|\n]+",
    next_line: bool = True
) -> Optional[str]:
    rx = re.compile(
        rf"(?:{label_rx}){_SEP}(?P<v>{value_rx})?", 
        re.I
    )
    for i, line in enumerate(lines):
        m = rx.search(line)
        if not m:
            continue
        v = (m.group("v") or "").strip(" :-|")
        if v:
            return v
        if next_line:
            for nxt in lines[i + 1:i + 2]:
                if nxt.strip() and not re.match(r"(?i)^[\w\s/&()]{0,25}[:|]", nxt):
                    return nxt.strip(" |")
    return None


_DOC_TYPES = [
    ("Credit Note",     r"credit\s*note"), 
    ("Debit Note",      r"debit\s*note"),
    ("Proforma Invoice", r"pro-?\s*forma"), 
    ("Bill of Supply",  r"bill\s*of\s*supply"),
    ("Purchase Order",  r"purchase\s*order"), 
    ("Quotation",       r"quotation|estimate"),
    ("Delivery Challan", r"delivery\s*challan"), 
    ("Receipt",         r"\b(?:payment\s*)?receipt\b"),
    ("Tax Invoice",     r"tax\s*invoice"), 
    ("Invoice",         r"\binvoice\b"),
]

def _detect_document_type(lines: List[str]) -> Optional[str]:
    nonblank = [l for l in lines if l.strip()]
    head = "\n".join(nonblank[:15])
    full = "\n".join(nonblank)
    for label, rx in _DOC_TYPES:
        if re.search(rx, head, re.I):
            return label
    for label, rx in _DOC_TYPES[-2:]:
        if re.search(rx, full, re.I):
            return label
    if re.search(r"cash\s*memo|\bbill\b(?!\s*(?:to|from|no|date|of))", full, re.I):
        return "Bill"
    return None


_INV_NO_RX = re.compile(
    r"(?:tax\s*)?(?:invoice|inv|bill|voucher|credit\s*note|debit\s*note|receipt|cash\s*memo|challan)"
    r"\s*\.?\s*(?:number|num|no|#)(?![a-z])[\s.:\-#|]*(?P<v>[A-Za-z0-9][A-Za-z0-9\-/_.]*)?", 
    re.I
)

def _extract_invoice_number(lines: List[str]) -> Optional[str]:
    for i, line in enumerate(lines):
        for m in _INV_NO_RX.finditer(line):
            context = line[max(0, m.start() - 32):m.start()]
            if re.search(r"(?i)(?:original|against|reference|ref\.?)\s*$", context):
                continue
            v = (m.group("v") or "").strip(".,:;-/")
            if not v and i + 1 < len(lines):  # value on the next line
                nxt = re.match(r"\s*\|?\s*([A-Za-z0-9][A-Za-z0-9\-/_.]*)", lines[i + 1])
                v = nxt.group(1).strip(".,:;-/") if nxt else ""
            if v and re.search(r"\d", v):
                return v
    return None


_ORIGINAL_INVOICE_RX = re.compile(
    r"\b(?:original\s+invoice|against\s+(?:the\s+)?invoice|"
    r"reference\s+invoice|invoice\s+reference|ref\.?\s*invoice)"
    r"\s*(?:number|num|no\.?|#)?[\s.:\-#|]*(?P<v>[A-Za-z0-9][A-Za-z0-9\-/_.]*)",
    re.I,
)


def _extract_original_invoice_number(lines: List[str]) -> Optional[str]:
    for line in lines:
        match = _ORIGINAL_INVOICE_RX.search(line)
        if match:
            value = match.group("v").strip(".,:;-/")
            if value and re.search(r"\d", value):
                return value
    return None


_BAD_DATE_PREFIX = re.compile(r"(?i)(due|delivery|supply|order|expiry|ship\w*|po|payment|ack|irn)\W*$")

def _extract_labelled_date(
    lines: List[str], 
    label_rx: str, 
    generic: bool = False
) -> Tuple[Optional[str], Optional[str]]:
    """Return (iso_date, raw_snippet) for the first label whose value parses as a date."""
    rx = re.compile(rf"(?:{label_rx}){_SEP}(?P<v>[^\n]*)", re.I)
    snippet = None
    for i, line in enumerate(lines):
        for m in rx.finditer(line):
            if generic and _BAD_DATE_PREFIX.search(line[:m.start()]):
                continue
            v = m.group("v")
            if not v.strip() and i + 1 < len(lines):
                v = lines[i + 1]
            snippet = snippet or v.strip()
            iso = parse_date(v)
            if iso:
                return iso, v.strip()
    return None, snippet


def _extract_payment_mode(text: str) -> Optional[str]:
    modes = (
        r"UPI|Google\s*Pay|GPay|PhonePe|Paytm|NEFT|RTGS|IMPS|Net\s*Banking|Credit\s*Card|"
        r"Debit\s*Card|Card|Cheque|Check|DD|Demand\s*Draft|Cash\s*on\s*Delivery|COD|Cash|Credit|Online"
    )
    m = re.search(
        r"(?i)(?:payment\s*(?:mode|method|type)|mode\s*of\s*payment|paid\s*(?:by|via|through|in)|"
        rf"payment\s*(?:via|by|received\s*(?:by|in|via)))\s*[:\-|]?\s*(?P<v>[^\n|]*?\b(?:{modes})\b[^\n|]*)", 
        text
    )
    if m:
        return re.sub(r"\s+", " ", m.group("v")).strip(" .:-")
    return None


_WORDS_LINE_RX = re.compile(
    r"(?i)(?:amount\s*(?:chargeable\s*)?\(?\s*in\s*words\s*\)?|total\s*(?:amount\s*)?in\s*words|"
    r"rupees\s*in\s*words|\bin\s*words)\s*[:\-|]*\s*(?P<v>.*)"
)


def _extract_amount_in_words(lines: List[str]) -> Optional[str]:
    for i, line in enumerate(lines):
        m = _WORDS_LINE_RX.search(line)
        if m:
            v = m.group("v").strip(" |")
            if not v and i + 1 < len(lines):
                v = lines[i + 1].strip(" |")
            if v:
                return re.sub(r"\s+", " ", v)
    for line in lines:
        if re.match(r"(?i)^\s*(?:inr|indian\s+rupees?|rupees|rs\.?)\s+[A-Za-z ,\-]+\bonly\b\.?\s*$", line):
            return re.sub(r"\s+", " ", line.strip())
    return None


_UNITS_W = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split()
)}
_TENS_W = {w: (i + 2) * 10 for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split()
)}
_SCALES_W = {
    "thousand": 1000, 
    "lakh": 100000, 
    "lakhs": 100000, 
    "lac": 100000, 
    "lacs": 100000,
    "crore": 10 ** 7, 
    "crores": 10 ** 7
}
_IGNORE_W = {"rupees", "rupee", "rs", "inr", "indian", "only", "and", "paise", "paisa", "paisas", "of"}

def words_to_number(words: str) -> Optional[float]:
    """'Rupees Two Thousand Three Hundred Sixty and Fifty Paise Only' -> 2360.5 (None if unsure)."""
    tokens = re.sub(r"[^a-z\s]", " ", words.lower().replace("-", " ")).split()
    total = current = 0
    paise = 0
    seen = False
    for tok in tokens:
        if tok in _UNITS_W:
            current += _UNITS_W[tok]; seen = True
        elif tok in _TENS_W:
            current += _TENS_W[tok]; seen = True
        elif tok == "hundred":
            current = (current or 1) * 100; seen = True
        elif tok in _SCALES_W:
            total += (current or 1) * _SCALES_W[tok]; current = 0; seen = True
        elif tok in ("paise", "paisa", "paisas"):
            paise, current = current, 0
        elif tok in ("rupees", "rupee", "and"):
            total += current; current = 0
        elif tok in _IGNORE_W:
            continue
        else:
            return None  # unknown word -> likely OCR noise; do not trust
    return round(total + current + paise / 100.0, 2) if seen else None


# HSN / SAC by description
# Fallback used ONLY when the bill itself prints no HSN/SAC for an item. These are common
# codes guessed from keywords, so every inferred code is reported in `warnings` for review.
HSN_KEYWORD_MAP = {
    # Food & beverages
    "rice": "1006", "wheat": "1001", "flour": "1101", "sugar": "1701",
    "salt": "2501", "oil": "1507", "ghee": "0405", "butter": "0405",
    "milk": "0401", "paneer": "0406", "tea": "0902", "coffee": "0901",
    "biscuit": "1905", "bread": "1905", "chocolate": "1806",
    "noodles": "1902", "pasta": "1902", "chips": "2008", "snack": "2008",
    "mineral water": "2201", "juice": "2009", "soft drink": "2202",
    "aerated": "2202", "alcohol": "2208", "beer": "2203", "ice cream": "2105",
    # Textiles
    "cotton": "5208", "shirt": "6205", "trouser": "6203", "pant": "6203",
    "saree": "5007", "fabric": "5208", "cloth": "5209", "garment": "6211",
    "t-shirt": "6109", "jean": "6203", "dress": "6204", "kurta": "6211",
    "underwear": "6107", "sock": "6115", "shoe": "6403", "footwear": "6403",
    "sandal": "6402", "chappal": "6402", "bag": "4202", "handbag": "4202",
    # Electronics
    "mobile": "8517", "phone": "8517", "laptop": "8471", "computer": "8471",
    "tablet computer": "8471", "printer": "8443", "monitor": "8528", "tv": "8528",
    "television": "8528", "refrigerator": "8418", "washing machine": "8450",
    "ac": "8415", "air conditioner": "8415", "fan": "8414",
    "microwave": "8516", "mixer": "8509", "iron": "8516",
    "earphone": "8518", "speaker": "8518", "charger": "8504",
    "battery": "8507", "cable": "8544", "switch": "8536",
    # Stationery & office
    "pen": "9608", "pencil": "9609", "notebook": "4820", "paper": "4802",
    "envelope": "4817", "stapler": "8305", "file": "4820", "folder": "4820",
    "ink": "3215", "toner": "3215", "stamp": "9704",
    # Medicines & health
    "medicine": "3004", "tablet": "3004", "capsule": "3004",
    "syrup": "3004", "injection": "3004", "sanitizer": "3808",
    "mask": "6307", "glove": "3926", "soap": "3401", "shampoo": "3305",
    "toothpaste": "3306", "toothbrush": "9603", "cream": "3304",
    "lotion": "3304", "perfume": "3303", "deodorant": "3307",
    # Construction & hardware
    "cement": "2523", "steel": "7213", "iron rod": "7213",
    "brick": "6901", "tile": "6907", "paint": "3210", "wire": "7217",
    "pipe": "3917", "nut": "7318", "bolt": "7318", "screw": "7318",
    "wood": "4407", "plywood": "4412", "glass": "7005",
    # Fuel & energy
    "petrol": "2710", "diesel": "2710", "lpg": "2711", "gas": "2711",
    "coal": "2701", "solar panel": "8541",
    # Services (SAC codes)
    "rent": "997212", "repair": "998719", "maintenance": "998719",
    "transport": "996511", "courier": "998521", "advertising": "998361",
    "consulting": "998311", "professional": "998311", "audit": "998222",
    "legal": "998211", "software": "998313", "it service": "998313",
    "security": "998522", "cleaning": "998531", "catering": "996334",
    "hotel": "996311", "restaurant": "996331", "salon": "996411",
    "printing": "998912", "photography": "998385", "event": "998554",
    "insurance": "997130", "banking": "997111",
}

# Whole-word match (so "ac" does not fire inside "pack", "nut" inside "peanut"), with simple
# plurals ("biscuits", "boxes"). Longest keyword first, so "iron rod" beats "iron".
_HSN_PATTERNS = [
    (
        re.compile(r"(?<![A-Za-z0-9])" + r"\s+".join(map(
            re.escape, 
            kw.split()
        )) + r"(?:e?s)?(?![A-Za-z0-9])", re.I), 
        kw, code
    )
    for kw, code in sorted(
        HSN_KEYWORD_MAP.items(), key=lambda kv: -len(kv[0])
    )
]

def lookup_hsn_by_description(desc: Optional[str]) -> Optional[Tuple[str, str]]:
    """Return (hsn_or_sac_code, matched_keyword) for an item description, or None."""
    if not desc:
        return None
    for rx, kw, code in _HSN_PATTERNS:
        if rx.search(desc):
            return code, kw
    return None

def _assign_code(it: Dict[str, Any], code: str) -> None:
    """Service codes (6+ digits starting 99) go to sac_code, everything else to hsn_code."""
    if len(code) >= 6 and code.startswith("99"):
        it["sac_code"] = code
    else:
        it["hsn_code"] = code

def _fill_missing_codes(
    items: List[Dict[str, Any]], 
    warnings: List[str]
) -> None:
    for n, it in enumerate(items, 1):
        if it["hsn_code"] or it["sac_code"]:
            continue  # the bill's own code always wins
        hit = lookup_hsn_by_description(it["description"])
        if hit:
            code, kw = hit
            _assign_code(it, code)
            warnings.append(
                f"Item {n} ({(it['description'] or '')[:25]}): HSN/SAC {code} was inferred from "
                f"the keyword '{kw}' in the description (not printed on the bill); please verify."
            )


# Items Table
_HEADER_RULES: List[Tuple[str, str]] = [
    ("sr",         r"^(?:sr\.?|s\.?\s*no\.?|sl\.?|sl\.?\s*no\.?|s\.?n\.?|#|no\.?)$"),
    ("cgst_rate",  r"c\.?\s*gst.*(?:%|rate|\brt\b)"), 
    ("cgst",       r"c\.?\s*gst"),
    ("sgst_rate",  r"(?:s|ut)\.?\s*gst.*(?:%|rate|\brt\b)"), 
    ("sgst",       r"(?:s|ut)\.?\s*gst"),
    ("igst_rate",  r"i\.?\s*gst.*(?:%|rate|\brt\b)"), 
    ("igst",       r"i\.?\s*gst"),
    ("cess_rate",  r"cess.*(?:%|rate)"), 
    ("cess",       r"\bcess\b"),
    ("tax_amount", r"^(?:gst|tax)\s*(?:amt|amount)$"),
    ("gst_rate",   r"^(?:gst|tax|vat)(?:\s*(?:%|rate|percent))?$"),
    ("taxable",    r"taxable|net\s*(?:amt|amount|value)|assessable"),
    ("discount_pct", r"disc\w*\.?\s*(?:%|percent)"), 
    ("discount",   r"disc"),
    ("hsn",        r"hsn|sac"),
    ("qty",        r"\bqty\b|quantity|\bquan\b"),
    ("unit",       r"^(?:unit|uom|units)$"),
    ("rate",       r"rate|price|mrp"),
    ("description", r"desc|item|particular|product|goods|service|\bname\b"),
    ("total",      r"total|gross"),
    ("amount",     r"amount|\bamt\b|value"),
]
_HEADER_RX = [(f, re.compile(rx, re.I)) for f, rx in _HEADER_RULES]

def _map_header_cell(cell: str) -> Optional[str]:
    c = re.sub(r"[\s_]+", " ", cell.strip().lower()).strip(".:")
    if not c:
        return None
    for field, rx in _HEADER_RX:
        if rx.search(c):
            return field
    return None

def _header_fields(line: str) -> Optional[List[Optional[str]]]:
    """If `line` looks like an items-table header return its column fields (None = unknown column)."""
    if not line.strip():
        return None
    cells = _split_cells(line)
    whitespace_mode = len(cells) < 3
    if whitespace_mode:
        cells = line.split()
        
    fields = [_map_header_cell(c) for c in cells]
    mapped = [f for f in fields if f]
    numeric_cells = sum(1 for c in cells if re.fullmatch(r"[\d,.]+", c))
    
    if (
        len(set(mapped)) >= 3 and 
        ("description" in mapped or "hsn" in mapped) 
        and numeric_cells <= 1
    ):
        return [
            f for f in fields if f
        ] if whitespace_mode else fields
    
    return None


_STOP_RX = re.compile(
    r"(?i)^\W*(?:sub\s*-?\s*total|total\b|grand\s*total|taxable\b|amount\s*(?:chargeable\s*)?\(?in\s*words|"
    r"rupees\b|net\s*(?:amount|payable)|(?:c|s|i|ut)\s*gst\b|cess\b|round|discount|freight|shipping|"
    r"packing|bank\b|terms\b|declaration|e\s*&\s*o\s*e|authori[sz]ed|for\s|hsn\s*/?\s*sac\s*summary|"
    r"tax\s*summary|in\s*words|payment|thank)"
)

_UNIT_WORDS = {
    "pcs", "pc", "nos", "no", "kg", "kgs", "gm", "g", "ltr", "l", "mtr", "m", "box", "set",
    "pair", "doz", "unit", "units", "qty", "sqft", "sqm", "bag", "pkt", "roll", "ton", "mt"
}


def _numeric_like(tok: str) -> bool:
    return (
        bool(re.fullmatch(r"\(?-?[\d,]*\.?\d+\)?%?", tok)) or
        tok.lower().strip(".") in _UNIT_WORDS
    )


def _assign_by_tokens(
    line: str, 
    cols: List[Optional[str]], 
    warn: List[str]
) -> Dict[str, str]:
    """Fallback for rows without delimiters: description = leading words, numbers map to columns."""
    fields = [c for c in cols if c and c != "sr"]
    tokens = line.replace("|", " ").split()
    if "sr" in cols and tokens and re.fullmatch(r"\d{1,3}[.)]?", tokens[0]):
        tokens = tokens[1:]
    k = len(tokens)
    while k > 0 and _numeric_like(tokens[k - 1]):
        k -= 1
        
    desc, nums = tokens[:k], tokens[k:]
    merged: List[str] = []
    for t in nums:  # glue unit words to the quantity before them ("2" "Pcs" -> "2 Pcs")
        if t.lower().strip(".") in _UNIT_WORDS and merged:
            merged[-1] += " " + t
        else:
            merged.append(t)
            
    non_desc = [f for f in fields if f != "description"]
    if len(merged) > len(non_desc):
        extra = len(merged) - len(non_desc)
        desc += merged[:extra]
        merged = merged[extra:]
    elif merged and len(merged) < len(non_desc):
        warn.append(
            f"Row '{' '.join(desc)[:40]}' has fewer values than table columns; "
            "values were aligned from the right and may be mis-assigned."
        )
    rec = dict(zip(non_desc[len(non_desc) - len(merged):], merged))
    if "description" in fields:
        rec["description"] = " ".join(desc)
    return rec


def _assign_cells(
    line: str, 
    cols: List[Optional[str]], 
    warn: List[str]
) -> Dict[str, str]:
    cells = _split_cells(line)
    if len(cells) == len(cols):
        return {f: c for f, c in zip(cols, cells) if f}
    
    known = [c for c in cols if c]
    if len(cells) == len(known):
        return dict(zip(known, cells))
    return _assign_by_tokens(line, cols, warn)


def _parse_qty(
    cell: Optional[str]
) -> Tuple[Optional[float], Optional[str]]:
    if not cell:
        return None, None
    m = re.match(r"^\s*(\d[\d,]*(?:\.\d+)?)\s*([A-Za-z][A-Za-z./]*)?\s*$", cell)
    if m:
        return float(m.group(1).replace(",", "")), (m.group(2) or None)
    return parse_amount(cell), None


def _parse_pct(cell: Optional[str]) -> Optional[float]:
    if not cell:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%?", cell)
    return float(m.group(1)) if m else None


def _split_rate_amount(
    cell: str
) -> Tuple[Optional[float], Optional[float]]:
    """'9% 180' -> (9.0, 180.0); '180' -> (None, 180.0); '9%' -> (9.0, None)."""
    pct  = re.search(r"(\d+(?:\.\d+)?)\s*%", cell)
    rate = float(pct.group(1)) if pct else None
    rest = re.sub(r"\d+(?:\.\d+)?\s*%", " ", cell)
    nums = _numbers_in(rest)
    return rate, (nums[-1] if nums else None)


def _build_item(
    rec: Dict[str, str], 
    interstate: Optional[bool], 
    has_tax_cols: bool
) -> Dict[str, Any]:
    it = _empty_item()
    desc = rec.get("description")
    it["description"] = re.sub(r"\s+", " ", desc).strip() if desc else None

    code = re.sub(r"\D", "", rec.get("hsn") or "")
    if code:
        _assign_code(it, code)

    q, unit = _parse_qty(rec.get("qty"))
    it["quantity"] = _qty(q)
    it["unit"] = (rec.get("unit") or unit or None)
    
    rate    = parse_amount(rec.get("rate"))
    taxable = parse_amount(rec.get("taxable"))
    total   = parse_amount(rec.get("total"))
    amount  = parse_amount(rec.get("amount"))
    
    if amount is not None:
        if has_tax_cols or total is not None:
            taxable = amount if taxable is None else taxable
        else:  # no tax columns at all (e.g. bill of supply / retail receipt)
            taxable = amount if taxable is None else taxable
            total = amount if total is None else total

    disc = None
    if rec.get("discount_pct") and q is not None and rate is not None:
        pct  = _parse_pct(rec["discount_pct"])
        disc = round(q * rate * pct / 100.0, 2) if pct is not None else None
    elif rec.get("discount"):
        r_, a_ = _split_rate_amount(rec["discount"])
        disc   = a_ if a_ is not None else (round(q * rate * r_ / 100.0, 2) if r_ and q and rate else None)

    if taxable is None and q is not None and rate is not None:
        taxable = q * rate - (disc or 0)
    if rate is None and taxable is not None and q:
        rate = (taxable + (disc or 0)) / q
    it["rate"], it["discount"], it["taxable_amount"] = _money(rate), _money(disc), _money(taxable)

    rates: Dict[str, Optional[float]] = {}
    amts:  Dict[str, Optional[float]] = {}
    for t in TAX_KEYS:
        r_ = _parse_pct(rec.get(t + "_rate")) if rec.get(t + "_rate") else None
        a_ = None
        if rec.get(t):
            r2, a_ = _split_rate_amount(rec[t])
            r_ = r_ if r_ is not None else r2
        rates[t], amts[t] = r_, a_

    # single "GST %" / "Tax Amount" columns -> split into CGST+SGST or IGST
    if rec.get("gst_rate") and not any(rates[t] is not None for t in ("cgst", "sgst", "igst")):
        g = _parse_pct(rec["gst_rate"])
        if g is not None:
            if interstate:
                rates["igst"] = g
            else:
                rates["cgst"] = rates["sgst"] = round(g / 2, 4)
                
    if rec.get("tax_amount") and not any(amts[t] is not None for t in ("cgst", "sgst", "igst")):
        ta = parse_amount(rec["tax_amount"])
        if ta is not None:
            if interstate:
                amts["igst"] = ta
            else:
                amts["cgst"] = amts["sgst"] = round(ta / 2, 2)
                
    for t in TAX_KEYS:
        if amts[t] is None and rates[t] is not None and taxable is not None:
            amts[t] = round(taxable * rates[t] / 100.0, 2)
        if rates[t] is None and amts[t] is not None and taxable:
            rates[t] = round(amts[t] / taxable * 100.0, 2)
            
        it[f"{t}_rate"] = None if rates[t] is None else round(rates[t], 2)
        it[f"{t}_amount"] = _money(amts[t])

    if total is None and taxable is not None:
        total = taxable + sum(a or 0 for a in amts.values())
    it["total"] = _money(total)
    return it



_RECEIPT_ROW_RX = re.compile(
    r"^\W*(?P<d>[A-Za-z][^|:]*?[A-Za-z)])\s*[|]?\s+(?P<q>\d+(?:\.\d+)?)\s*(?:[xX*@|]\s*)?(?P<r>\d+(?:\.\d+)?)\s*[|]?\s+(?P<t>\d+(?:\.\d+)?)\s*$"
)

def _extract_items_headerless(lines: List[str]):
    """Fallback for receipts without a header: '<name> <qty> <rate> <amount>' with qty*rate == amount."""
    items, used = [], set()
    for j, line in enumerate(lines):
        if _STOP_RX.match(line):
            continue
        m = _RECEIPT_ROW_RX.match(line)
        if not m:
            continue
        q, r, t = float(m.group("q")), float(m.group("r")), float(m.group("t"))
        if abs(q * r - t) > 0.51:
            continue
        it = _empty_item()
        it.update(
            description=m.group("d").strip(), 
            quantity=_qty(q), 
            rate=_money(r),
            taxable_amount=_money(t), 
            total=_money(t)
        )
        items.append(it)
        used.add(j)
    return items, used, None, None


def _extract_items(
    lines: List[str], 
    interstate: Optional[bool], 
    warn: List[str]
):
    """Return (items, line_indices_used_by_the_table, table_total_row_cells_or_None, columns)."""
    hdr_idx, cols = None, None
    for i, line in enumerate(lines):
        f = _header_fields(line)
        if f:
            hdr_idx, cols = i, f
            break

    if hdr_idx is None:
        return _extract_items_headerless(lines)

    has_tax_cols = any(c in cols for c in (
        "cgst", "sgst", "igst", "cess", "gst_rate", "tax_amount", "cgst_rate", "sgst_rate", "igst_rate"
    ))
    items: List[Dict[str, Any]] = []
    used = {hdr_idx}
    total_row: Optional[List[str]] = None
    blank_run = 0
    for j in range(hdr_idx + 1, len(lines)):
        line = lines[j]
        if not line.strip():
            blank_run += 1
            if blank_run >= 2 and items:
                break
            continue
        blank_run = 0
        if _header_fields(line):  # repeated header on a new page
            used.add(j)
            continue
        if _STOP_RX.match(line):
            if re.match(r"(?i)^\W*total\b", line):
                cells = _split_cells(line)
                if sum(1 for c in cells if parse_amount(c) is not None) >= 3:
                    total_row = cells
                    used.add(j)
            break
        
        cells = _split_cells(line)
        if len(cells) >= 4 and all(re.fullmatch(r"\d{1,2}", c) for c in cells):  # column-number row "1|2|3|4"
            used.add(j)
            continue
        
        rec = _assign_cells(line, cols, warn)
        numeric_fields = ("qty", "rate", "taxable", "total", "amount")
        if any(parse_amount((rec.get(f) or "").split()[0] if rec.get(f) else None) is not None
               for f in numeric_fields):
            items.append(_build_item(rec, interstate, has_tax_cols))
            used.add(j)
        elif items and ":" not in line and "|" not in line and not _numeric_like(line.split()[0]):
            # wrapped description line -> append to previous item
            prev = items[-1]
            prev["description"] = f"{prev['description'] or ''} {line.strip(' |')}".strip()
            used.add(j)
            
    return items, used, total_row, cols

# Totals Block
_TOTAL_RULES = [(k, re.compile(rx, re.I)) for k, rx in [
    ("subtotal", r"sub\s*-?\s*total|total\s*(?:amount\s*)?(?:before|excl\w*)\s*(?:of\s*)?tax|gross\s*amount"),
    ("taxable",  r"(?:total\s*)?taxable\s*(?:value|amount|amt)|total\s*taxable"),
    ("discount", r"(?:total\s*|trade\s*|cash\s*)?discount"),
    ("cgst", r"(?:output\s*)?\bc\.?\s*gst\b|central\s*(?:gst|tax)"),
    ("sgst", r"(?:output\s*)?\b(?:s|ut|st)\.?\s*gst\b|state\s*(?:gst|tax)"),
    ("igst", r"(?:output\s*)?\bi\.?\s*gst\b|integrated\s*(?:gst|tax)"),
    ("cess", r"\bcess\b"),
    ("total_tax", r"total\s*(?:gst|tax)(?:\s*amount|\s*amt)?|tax\s*total"),
    ("round_off", r"round(?:ed|ing)?\s*-?\s*off|rounding"),
    ("other", r"freight|shipping|packing|packaging|handling|delivery|courier|transport(?:ation)?|loading|"
              r"insurance|service\s*charges?|other\s*charges?|misc\w*"
    ),
    ("grand_1", r"grand\s*total|invoice\s*(?:total|value)|total\s*invoice\s*value|net\s*payable|"
                r"total\s*amount\s*(?:after\s*tax|payable)|amount\s*payable|total\s*payable"
    ),
    ("grand_2", r"total\s*amount|net\s*amount|bill\s*amount|total\s*value|total\s*due|amount\s*due"),
    ("grand_3", r"balance\s*(?:due|payable)"),
]]
_LONE_AMOUNT_RX = re.compile(r"^\s*[:\-|]*\s*(?:rs\.?|₹|inr)?\s*[\d,]+(?:\.\d+)?\s*(?:/-)?\s*$", re.I)

def _extract_totals(
    lines: List[str], 
    skip: set
) -> Dict[str, Any]:
    found: Dict[str, List[Tuple[Optional[float], float]]] = defaultdict(list)
    labels_other: List[str] = []
    for i, line in enumerate(lines):
        if i in skip or not line.strip() or re.search(r"(?i)\bwords?\b", line):
            continue
        
        for key, rx in _TOTAL_RULES:
            m = rx.search(line)
            if not m:
                continue
            
            rest = line[m.end():]
            pct = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
            rate = float(pct.group(1)) if pct else None
            if key == "other":
                if not _LONE_AMOUNT_RX.match(rest):
                    continue  # avoids "Delivery Date: 12/06/2025" etc.
                
            nums = _numbers_in(rest)
            if not nums:
                break
            
            amt = nums[-1]
            if key == "round_off" and (re.search(r"\(\s*-\s*\)|\bless\b", rest, re.I) or re.search(r"\d\s*-\s*$", rest)):
                amt = -abs(amt)
                
            found[key].append((rate, amt))
            if key == "other":
                labels_other.append(
                    re.sub(r"\s+", " ", m.group(0)).strip().title()
                )
                
            break

    out: Dict[str, Any] = {"rates": {}}
    for k in ("subtotal", "taxable", "discount", "total_tax", "round_off"):
        if found[k]:
            out[k] = found[k][0][1]
    
    for k in TAX_KEYS:
        entries = found[k]
        if entries:
            by_rate: Dict[Optional[float], float] = {}
            for r, a in entries:
                by_rate.setdefault(r, a)  # same slab repeated (e.g. summary table) counted once
                
            out[k] = sum(by_rate.values())
            real = [r for r in by_rate if r is not None]
            if len(real) == 1:
                out["rates"][k] = real[0]
                
    if found["other"]:
        out["other"] = sum(a for _, a in found["other"])
        out["other_label"] = ", ".join(dict.fromkeys(labels_other))
        
    for k in ("grand_1", "grand_2", "grand_3"):
        if found[k]:
            out["grand_total"] = found[k][-1][1]
            break
        
    return out

_LONE_TOTAL_RX = re.compile(r"(?i)^\W*total\b\s*[:\-|]*\s*(?:rs\.?|₹|inr)?\s*([\d,]+(?:\.\d+)?)\s*(?:/-)?\s*$")
_SELLER_W = r"seller|vendor|supplier|sold\s*by|billed?\s*from|consignor|issued\s*by|from"
_BUYER_W = (
    r"buyer|bill(?:ed)?\s*to|sold\s*to|customer|consignee|ship(?:ped)?\s*to|recipient|"
    r"purchaser|client|invoice\s*to|receiver"
)
_ALL_W = f"{_SELLER_W}|{_BUYER_W}"
_PARTY_RX = re.compile(
    rf"(?i)^\s*(?:details\s+of\s+)?(?P<lab>(?:{_ALL_W})(?:\s*[/,&]\s*(?:{_ALL_W}))*)\s*(?:\([^)]*\))?\s*"
    rf"(?:name)?\s*(?:(?P<sep>[:\-|])\s*(?P<rest>.*)|$)"
)
_SELLER_START_RX = re.compile(rf"(?i)^(?:{_SELLER_W})")
_META_RX = re.compile(
    r"(?i)^\s*(?:tax\s+)?(?:invoice|inv|bill|date|dated|due|place\s*of\s*supply|payment|p\.?o\.?\b|order|ref|"
    r"irn|ack|e-?way|vehicle|terms|notes?|remarks?|description|s\.?\s*no)\b"
)
_PARTY_META_LINE_RX = re.compile(
    r"(?i)^\s*(?:gstin|gst\b|uin|pan\b|ph\b|phone|mob|mobile|tel|email|e-mail|state\b|cin\b|udyam|fssai|"
    r"dl\s*no|website|web\b|contact|address)"
)
_TITLE_RX = re.compile(
    r"(?i)^\W*(?:original|duplicate|triplicate|tax\s*invoice|invoice|bill\s*of\s*supply|cash\s*memo|credit\s*note|"
    r"debit\s*note|proforma|e-?invoice|receipt|quotation|purchase\s*order|\(?\s*(?:original|duplicate)\s*for)"
)
_COMPANY_HINT_RX = re.compile(
    r"(?i)\b(?:pvt|private|ltd|limited|llp|llc|inc|corp|co\.?|company|traders?|enterprises?|industries|"
    r"stores?|mart|agency|agencies|associates|solutions|services|suppliers|distributors?|exports?|"
    r"electronics|foods|textiles|pharma|motors|hardware)\b"
)

def _clean_name(s: str) -> str:
    s = re.sub(r"(?i)^\s*(?:name|m\s*/\s*s\.?|messrs\.?)\s*[:\-]?\s*", "", s.strip(" |"))
    return re.sub(r"\s+", " ", s).strip(" ,.-:|")

def _complete_party(p: Dict[str, Any]) -> None:
    if p["gstin"]:
        p["pan"] = p["pan"] or p["gstin"][2:12]
        p["state_code"] = p["state_code"] or p["gstin"][:2]
    if p["state"] and not p["state_code"]:
        p["state_code"] = _state_code_from_text(p["state"])
    if p["state_code"] and not p["state"]:
        p["state"] = STATE_CODES.get(p["state_code"])


def _parse_party_block(block: List[str]) -> Dict[str, Any]:
    p = _empty_party()
    name_done = False
    addr: List[str] = []
    for raw in block:
        line = raw.strip(" |")
        if not line:
            continue
        
        g = _find_gstin(line)
        if g and not p["gstin"]:
            p["gstin"] = g
        
        m = PAN_LABEL_RX.search(line) or None
        if m and not p["pan"]:
            p["pan"] = m.group(1).upper()
        
        m = EMAIL_RX.search(line)
        if m and not p["email"]:
            p["email"] = m.group(0)
        
        m = PHONE_LABEL_RX.search(line)
        if m and not p["phone"]:
            p["phone"] = re.sub(r"\s+", " ", m.group(1)).strip()
        elif not p["phone"] and not _PARTY_META_LINE_RX.match(line):
            m = PHONE_BARE_RX.search(line)
            if m:
                p["phone"] = m.group(0)
        
        m = re.search(
            r"(?i)\bstate(?:\s*name)?\s*[:\-]\s*(?P<s>[A-Za-z&. ]+?)\s*(?:[,;|]\s*)?"
            r"(?:(?:state\s*)?code\s*[:\-]?\s*(?P<c>\d{2}))?\s*$", 
            line
        )
        if m:
            p["state"] = p["state"] or m.group("s").strip(" ,.")
            p["state_code"] = p["state_code"] or m.group("c")
            continue
        
        m = re.match(r"(?i)^\s*state\s*code\s*[:\-]?\s*(\d{2})\b", line)
        if m:
            p["state_code"] = p["state_code"] or m.group(1)
            continue
        
        if _PARTY_META_LINE_RX.match(line) and not re.match(r"(?i)^\s*address", line):
            continue
        
        m = re.match(r"(?i)^\s*address\s*[:\-]?\s*(.*)$", line)
        if m:
            if m.group(1).strip():
                addr.append(m.group(1).strip())
            continue
        
        if not name_done:
            p["name"] = _clean_name(line) or None
            name_done = p["name"] is not None
        else:
            addr.append(line)
        
    if addr:
        p["address"] = re.sub(r"\s+", " ", ", ".join(a.strip(" ,") for a in addr)).strip(" ,") or None
    _complete_party(p)
    return p

def _find_party_blocks(lines: List[str]) -> Dict[str, List[str]]:
    blocks: Dict[str, List[str]] = {}
    i = 0
    while i < len(lines):
        m = _PARTY_RX.match(lines[i])
        if m and not _header_fields(lines[i]):
            role = "seller" if _SELLER_START_RX.match(m.group("lab")) else "buyer"
            block: List[str] = []
            rest = (m.group("rest") or "").strip()
            if rest:
                block.append(rest)
                
            j = i + 1
            while j < len(lines) and len(block) < 8:
                l = lines[j]
                if not l.strip() or _PARTY_RX.match(l) or _META_RX.match(l) or _header_fields(l):
                    break
                block.append(l)
                j += 1
            blocks.setdefault(role, block)  # first Bill-To / Seller block wins (ignore later Ship-To)
            i = max(j, i + 1)
            continue
        
        i += 1
    return blocks

def _plausible_name_line(l: str) -> bool:
    return not (
        not l or _TITLE_RX.match(l) or 
        _META_RX.match(l) or 
        _PARTY_META_LINE_RX.match(l) or
        _PARTY_RX.match(l) or 
        EMAIL_RX.search(l) or 
        re.fullmatch(r"[\d\W]+", l) or 
        ":" in l
    )

def _name_above(
    lines: List[str], 
    idx: int, 
    limit: int = 3
) -> Optional[str]:
    """Name for an unlabeled party: look up to `limit` lines above its GSTIN line."""
    cands = []
    for k in range(idx - 1, max(idx - 1 - limit, -1), -1):
        l = lines[k].strip(" |")
        if _plausible_name_line(l):
            cands.append(l)
    if not cands:
        return None
    pick = next((c for c in cands if _COMPANY_HINT_RX.search(c)), cands[-1])  # else the farthest (above address)
    return _clean_name(pick) or None

def _seller_from_heading(
    lines: List[str], 
    seller: Dict[str, Any], 
    gstin_idx: Optional[int]
) -> None:
    """Unlabeled bills put the seller's name (then address) at the top of the page."""
    heading = [(i, l.strip(" |")) for i, l in enumerate(lines) if l.strip()][:10]
    cands = [(i, l) for i, l in heading if _plausible_name_line(l)]
    if not cands:
        return
    
    idx, pick = next(((i, c) for i, c in cands if _COMPANY_HINT_RX.search(c)), cands[0])
    seller["name"] = _clean_name(pick) or None
    if not seller["address"]:
        addr = []
        for k in range(idx + 1, min(idx + 4, len(lines))):
            l = lines[k].strip(" |")
            if (
                not l or _PARTY_META_LINE_RX.match(l) or 
                not _plausible_name_line(l) or 
                (gstin_idx is not None and k >= gstin_idx) or 
                re.search(r"(?:\s\d+(?:\.\d+)?){2,}\s*$", l)
            ):  # trailing numbers = item row
                break
            
            addr.append(l)
        seller["address"] = ", ".join(addr) or None

def _fallback_parties(
    lines: List[str], 
    seller: Dict[str, Any], 
    buyer: Dict[str, Any]
) -> None:
    """Fill missing parties from GSTIN order / position when the bill has no Seller/Buyer labels."""
    seen: List[Tuple[int, str]] = []
    for i, line in enumerate(lines):
        g = _find_gstin(line)
        if g and g not in [x[1] for x in seen]:
            seen.append((i, g))
            
    taken = {seller["gstin"], buyer["gstin"]}
    spare = [(i, g) for i, g in seen if g not in taken]
    seller_idx: Optional[int] = None
    if not seller["gstin"] and spare:
        seller_idx, seller["gstin"] = spare.pop(0)
    if not buyer["gstin"] and spare:
        i, g = spare.pop(0)
        buyer["gstin"] = g
        buyer["name"] = buyer["name"] or _name_above(lines, i)
    if not seller["name"]:
        _seller_from_heading(lines, seller, seller_idx)
        
    _complete_party(seller)
    _complete_party(buyer)
    
    
def _finalise_and_validate(
    result: Dict[str, Any], 
    stated: Dict[str, Any],
    interstate: Optional[bool], 
    text: str
) -> None:
    w: List[str] = result["warnings"]
    doc, t, items = result["document"], result["totals"], result["items"]
    seller, buyer = result["seller"], result["buyer"]

    # missing required fields 
    if not doc["invoice_number"]:
        w.append("Missing field: invoice_number.")
    if not doc["invoice_date"] and not any("invoice date" in x for x in w):
        w.append("Missing field: invoice_date.")
    if not seller["name"]:
        w.append("Missing field: seller name.")
    if not seller["gstin"]:
        w.append("Missing field: seller GSTIN.")
    if not buyer["name"]:
        w.append("Missing field: buyer name.")
    if doc["invoice_type"] == "B2B" and not buyer["gstin"]:
        w.append("Missing field: buyer GSTIN.")
    if not items:
        w.append("No line items could be parsed from the table.")
    for role, p in (("Seller", seller), ("Buyer", buyer)):
        g = p["gstin"]
        if g and not gstin_checksum_ok(g):
            w.append(f"{role} GSTIN {g} fails the GSTIN checksum (possible OCR error).")
            
    def _sum_items(
        items: List[Dict[str, Any]], key: str
    ) -> Optional[float]:
        vals = [it[key] for it in items if it.get(key) is not None]
        return round(sum(vals), 2) if vals else None

    # line-item checks 
    for n, it in enumerate(items, 1):
        tag = f"Item {n} ({(it['description'] or '?')[:25]})"
        q, r, tx = it["quantity"], it["rate"], it["taxable_amount"]
        if q is not None and r is not None and tx is not None:
            exp = q * r - (it["discount"] or 0)
            if not _close(exp, tx, max(MONEY_TOL, 0.005 * abs(exp))):
                w.append(f"{tag}: qty x rate - discount = {_fmt(exp)} but taxable amount is {_fmt(tx)}.")
                
        for k in TAX_KEYS:
            rt, am = it[f"{k}_rate"], it[f"{k}_amount"]
            if rt is not None and am is not None and tx:
                exp = tx * rt / 100.0
                if not _close(exp, am, max(MONEY_TOL, 0.005 * abs(exp))):
                    w.append(f"{tag}: {k.upper()} {rt:g}% of {_fmt(tx)} = {_fmt(exp)} but amount is {_fmt(am)}.")
                    
        if it["total"] is not None and tx is not None:
            exp = tx + sum(it[f"{k}_amount"] or 0 for k in TAX_KEYS)
            if not _close(exp, it["total"]):
                w.append(f"{tag}: taxable + taxes = {_fmt(exp)} but line total is {_fmt(it['total'])}.")

    # derive missing totals from items (after stated values were captured)
    item_taxable = _sum_items(items, "taxable_amount")
    if t["taxable_amount"] is not None and item_taxable is not None and not _close(t["taxable_amount"], item_taxable):
        w.append(
            f"Sum of item taxable amounts ({_fmt(item_taxable)}) differs from stated taxable "
            f"total ({_fmt(t['taxable_amount'])})."
        )
    for k in TAX_KEYS:
        s = _sum_items(items, f"{k}_amount")
        if t[f"{k}_amount"] is not None and s is not None and not _close(t[f"{k}_amount"], s):
            w.append(
                f"Sum of item {k.upper()} ({_fmt(s)}) differs from stated {k.upper()} total "
                f"({_fmt(t[f'{k}_amount'])})."
            )
        if t[f"{k}_amount"] is None and s is not None:
            t[f"{k}_amount"] = s
            
    if t["taxable_amount"] is None:
        t["taxable_amount"] = item_taxable
        
    comp_tax = round(sum(t[f"{k}_amount"] or 0 for k in TAX_KEYS), 2)
    any_tax = any(t[f"{k}_amount"] is not None for k in TAX_KEYS)
    if t["total_tax"] is not None and any_tax and not _close(t["total_tax"], comp_tax):
        w.append(f"Total tax ({_fmt(t['total_tax'])}) differs from CGST+SGST+IGST+Cess ({_fmt(comp_tax)}).")
    if t["total_tax"] is None and any_tax:
        t["total_tax"] = comp_tax

    # GST structure checks
    c, s_, i_ = (t["cgst_amount"] or 0), (t["sgst_amount"] or 0), (t["igst_amount"] or 0)
    if t["cgst_amount"] is not None and t["sgst_amount"] is not None and not _close(c, s_):
        w.append(f"CGST ({_fmt(c)}) and SGST ({_fmt(s_)}) should be equal.")
    if (c or s_) and i_:
        w.append("Both CGST/SGST and IGST are present; an invoice normally has one or the other.")
    if interstate is True and (c or s_):
        w.append("Seller and place of supply are in different states, but CGST/SGST was charged (IGST expected).")
    if interstate is False and i_:
        w.append("Seller and place of supply are in the same state, but IGST was charged (CGST+SGST expected).")

    # tax rates
    rates = result["tax_rates"]
    for k in TAX_KEYS:
        rates[k] = stated["rates"].get(k)
        if rates[k] is None:
            weight: Dict[float, float] = defaultdict(float)
            for it in items:
                rt = it[f"{k}_rate"]
                if rt is not None:
                    weight[rt] += it["taxable_amount"] or 1.0
            if weight:
                rates[k] = max(weight, key=weight.get)
                if len(weight) > 1:
                    w.append(
                        f"Multiple {k.upper()} rates in items ({', '.join(f'{r:g}%' for r in sorted(weight))}); "
                        f"tax_rates.{k} shows the dominant one."
                    )
    combined = None
    if rates["igst"] is not None:
        combined = rates["igst"]
    elif rates["cgst"] is not None and rates["sgst"] is not None:
        combined = rates["cgst"] + rates["sgst"]
    if combined is not None and round(combined, 2) not in VALID_GST_SLABS:
        w.append(f"Combined GST rate {combined:g}% is not a standard slab (possible OCR error).")

    # taxable_amount is the net tax base after discounts; subtotal is the
    # pre-discount base when a separate discount is stated.
    other, rnd, disc = (t["other_charges"] or 0), (t["round_off"] or 0), (t["discount"] or 0)
    tax_sum = t["total_tax"] if t["total_tax"] is not None else comp_tax
    inclusive = bool(re.search(r"(?i)inclusive|incl\.?\s*(?:of\s*)?(?:all\s*)?tax", text))
    if t["taxable_amount"] is None:
        taxable = item_taxable
        if taxable is None and t["subtotal"] is not None:
            taxable = t["subtotal"] - disc
            if (
                inclusive
                and t["grand_total"] is not None
                and _close(t["grand_total"], taxable + other + rnd)
            ):
                taxable -= tax_sum
        elif taxable is None and t["grand_total"] is not None:
            taxable = t["grand_total"] - tax_sum - other - rnd

        if taxable is not None:
            if taxable < 0:
                w.append("Discount and tax amounts exceed the available taxable base.")
            t["taxable_amount"] = _money(taxable)

    if t["taxable_amount"] is not None:
        expected = t["taxable_amount"] + tax_sum + other + rnd
        if t["grand_total"] is None:
            t["grand_total"] = _money(expected)
            w.append("Grand total not found in text; computed from the other totals.")
        elif not _close(expected, t["grand_total"]):
            w.append(
                f"Grand total mismatch: stated {_fmt(t['grand_total'])} but "
                f"net taxable amount + tax + other charges + round-off = {_fmt(expected)}."
            )
    elif t["grand_total"] is None:
        w.append("Missing field: grand_total.")

    # amount in words vs grand total
    if doc["amount_in_words"] and t["grand_total"] is not None:
        v = words_to_number(doc["amount_in_words"])
        if v is not None and not _close(v, t["grand_total"]):
            w.append(
                f"Amount in words ({_fmt(v)}) does not match grand total ({_fmt(t['grand_total'])}); "
                "one of them may be an OCR error."
            )

    
def get_direction(
    bill: Dict[str, Any],
    provided_gstin: Optional[str] = None,
) -> Optional[str]:
    """Return whether the bill is a sale or purchase from the business's perspective."""
    seller = bill.get("seller") or bill.get("supplier") or bill.get("vendor") or {}
    buyer = bill.get("buyer") or {}

    if provided_gstin:
        own = provided_gstin.strip().upper()
        seller_gstin = str(seller.get("gstin") or bill.get("vendor_gstin") or "").strip().upper()
        buyer_gstin = str(buyer.get("gstin") or bill.get("buyer_gstin") or "").strip().upper()
        if seller_gstin == own:
            return "sale"
        if buyer_gstin == own:
            return "purchase"
        return None

    raw_direction = str(
        bill.get("_direction") or bill.get("direction") or ""
    ).strip().lower()
    if raw_direction in {"sale", "output"}:
        return "sale"
    if raw_direction in {"purchase", "input"}:
        return "purchase"

    document = bill.get("document") or {}
    if document.get("document_type") == "Purchase Order":
        return "purchase"
    return None



def parse_bill_text(
    raw_text: str, 
    provided_gstin: Optional[str] = None,
    infer_hsn: bool = True
) -> Dict[str, Any]:
    """
    Parse OCR text of an Indian bill/invoice into the structured accounting schema.

    `provided_gstin` (optional) is your business's GSTIN; it lets the parser set `direction`
    to "sale" (you are the seller) or "purchase" (you are the buyer).
    `infer_hsn` (default True) fills a missing HSN/SAC from HSN_KEYWORD_MAP using the item
    description; each inferred code is listed in `warnings`. Set False to leave them empty.
    """
    result = _empty_result()
    warnings: List[str] = result["warnings"]
    text = _normalise_text(raw_text or "")
    lines = [l.strip() for l in text.split("\n")]
    if not any(lines):
        warnings.append("Input text is empty; nothing to parse.")
        return result

    doc = result["document"]

    # document-level fields
    doc["document_type"] = _detect_document_type(lines)
    doc["invoice_number"] = _extract_invoice_number(lines)
    doc["original_invoice_number"] = _extract_original_invoice_number(lines)

    iso, snip = _extract_labelled_date(
        lines, r"invoice\s*date|inv\.?\s*date|bill\s*date|date\s*of\s*(?:invoice|issue)|dated|\bdate\b", generic=True)
    doc["invoice_date"] = iso
    if not iso and snip:
        warnings.append(f"Could not parse invoice date from '{snip[:30]}'.")
    doc["due_date"], _ = _extract_labelled_date(
        lines, r"due\s*date|payment\s*due(?:\s*date)?|due\s*on|due\s*by|pay\s*by")

    pos = _value_after(lines, r"place\s*of\s*supply", r"[^|\n]+")
    if pos:
        code = _state_code_from_text(pos)
        doc["place_of_supply"] = f"{STATE_CODES[code]} ({code})" if code else pos.strip(" .")

    doc["payment_mode"] = _extract_payment_mode(text)
    doc["amount_in_words"] = _extract_amount_in_words(lines)
    notes = _value_after(lines, r"notes?|remarks?|narration", r"[^|\n]+", next_line=False)
    doc["notes"] = notes
    if re.search(r"(?i)\bsales?\s*return", text):
        doc["return_type"] = "sales_return"
        doc["return_context"] = "sales_return"
    elif re.search(r"(?i)\bpurchase\s*return", text):
        doc["return_type"] = "purchase_return"
        doc["return_context"] = "purchase_return"
    elif doc["document_type"] == "Credit Note":
        doc["return_type"] = "sales_return"
    elif doc["document_type"] == "Debit Note":
        doc["return_type"] = "purchase_return"
    if not re.search(r"(?i)₹|\brs\b|\binr\b|rupee", text):
        if re.search(r"\$|\busd\b", text, re.I):
            doc["currency"] = "USD"
        elif re.search(r"€|\beur\b", text, re.I):
            doc["currency"] = "EUR"

    # parties
    blocks = _find_party_blocks(lines)
    seller = _parse_party_block(blocks["seller"]) if "seller" in blocks else _empty_party()
    buyer = _parse_party_block(blocks["buyer"]) if "buyer" in blocks else _empty_party()
    _fallback_parties(lines, seller, buyer)

    result["seller"] = seller
    result["supplier"] = copy.deepcopy(seller)
    result["vendor"] = copy.deepcopy(seller)
    result["buyer"] = buyer
    result["seller_or_supplier_or_vendor"] = seller["name"]

    if re.search(r"(?i)\b(?:export|shipping\s*bill|lut|zero[\s-]*rated)\b", text):
        doc["invoice_type"] = "Export"
    elif re.search(r"(?i)\bsez\b", text):
        doc["invoice_type"] = "SEZ"
    else:
        doc["invoice_type"] = "B2B" if buyer["gstin"] else "B2C"

    pos_code = _state_code_from_text(doc["place_of_supply"]) if doc["place_of_supply"] else None
    dest_code = pos_code or buyer["state_code"]
    interstate: Optional[bool] = None
    if seller["state_code"] and dest_code:
        interstate = seller["state_code"] != dest_code

    # line items
    items, used_idx, table_total_row, cols = _extract_items(lines, interstate, warnings)
    result["items"] = items
    if infer_hsn:
        _fill_missing_codes(items, warnings)

    # totals 
    stated = _extract_totals(lines, used_idx)
    t = result["totals"]
    t["subtotal"] = _money(stated.get("subtotal"))
    t["taxable_amount"] = _money(stated.get("taxable"))
    t["discount"] = _money(stated.get("discount"))
    for k in TAX_KEYS:
        t[f"{k}_amount"] = _money(stated.get(k))
    t["total_tax"] = _money(stated.get("total_tax"))
    t["other_charges"] = _money(stated.get("other"))
    t["other_charges_label"] = stated.get("other_label")
    t["round_off"] = _money(stated.get("round_off"))
    t["grand_total"] = _money(stated.get("grand_total"))

    if t["grand_total"] is None:  # bare "Total: 2360" line
        for i in range(len(lines) - 1, -1, -1):
            m = _LONE_TOTAL_RX.match(lines[i]) if i not in used_idx else None
            if m:
                t["grand_total"] = _money(parse_amount(m.group(1)))
                break

    # table "Total" row used only as a fallback, and only if it is self-consistent
    if table_total_row and cols:
        nums = [(c, parse_amount(c)) for c in table_total_row[1:]]
        nums = [(c, v) for c, v in nums if v is not None]
        tail = [f for f in cols if f][-len(nums):] if nums else []
        mapped = {f: v for f, (_, v) in zip(tail, nums)}
        tx = mapped.get("taxable") or mapped.get("amount")
        taxes = sum(mapped.get(k, 0) for k in TAX_KEYS)
        if tx is not None and mapped.get("total") is not None and _close(tx + taxes, mapped["total"]):
            if t["taxable_amount"] is None:
                t["taxable_amount"] = _money(tx)
            for k in TAX_KEYS:
                if t[f"{k}_amount"] is None and k in mapped:
                    t[f"{k}_amount"] = _money(mapped[k])
            if t["grand_total"] is None:
                t["grand_total"] = _money(mapped["total"])

    direction = get_direction(result, provided_gstin=provided_gstin)
    if direction:
        result["direction"] = direction
    elif provided_gstin:
        warnings.append("provided_gstin matches neither seller nor buyer GSTIN; direction left empty.")

    _finalise_and_validate(result, stated, interstate, text)
    return result
