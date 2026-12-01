from __future__ import annotations

import re
from typing import Optional

STATE_NAMES: dict[str, str] = {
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

_LEGACY_CODES = {"25": "26", "28": "37"}      

_ALIASES: dict[str, str] = {
    "jk": "01", "j&k": "01", "jammu and kashmir": "01", "jammu kashmir": "01",
    "hp": "02", "himachal": "02",
    "pb": "03",
    "ch": "04",
    "uk": "05", "uttaranchal": "05",
    "hr": "06",
    "dl": "07", "new delhi": "07", "nct of delhi": "07", "delhi ncr": "07",
    "rj": "08",
    "up": "09",
    "br": "10",
    "sk": "11",
    "ar": "12",
    "nl": "13",
    "mn": "14",
    "mz": "15",
    "tr": "16",
    "ml": "17",
    "as": "18",
    "wb": "19", "bengal": "19",
    "jh": "20",
    "od": "21", "or": "21", "orissa": "21",
    "cg": "22", "chattisgarh": "22",
    "mp": "23",
    "gj": "24",
    "dd": "26", "dn": "26", "daman and diu": "26", "daman diu": "26",
    "dadra and nagar haveli": "26", "dadra nagar haveli": "26",
    "mh": "27",
    "ka": "29",
    "ga": "30",
    "ld": "31",
    "kl": "32",
    "tn": "33", "tamilnadu": "33",
    "py": "34", "pondicherry": "34", "puducherry": "34",
    "an": "35", "andaman": "35", "andaman and nicobar": "35",
    "ts": "36", "tg": "36",
    "ap": "37",
    "la": "38",
}


def _key(text: str) -> str:
    t = text.lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


_NAME_TO_CODE: dict[str, str] = {_key(name): code for code, name in STATE_NAMES.items()}
_NAME_TO_CODE.update({_key(alias): code for alias, code in _ALIASES.items()})


def normalize_pos(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None

    m = re.match(r"^\s*(\d{2})\b", text) or re.search(r"\((\d{2})\)", text)
    if m:
        code = m.group(1)
        code = _LEGACY_CODES.get(code, code)
        return code if code in STATE_NAMES else None

    code = _NAME_TO_CODE.get(_key(text))
    if code:
        return code
    k = _key(re.sub(r"^\d{2}\s*[-–]?\s*", "", text))
    return _NAME_TO_CODE.get(k)


def pos_display(code: Optional[str]) -> str:
    if not code:
        return "Unknown"
    return f"{code}-{STATE_NAMES.get(code, 'Unknown')}"


def state_code_from_gstin(gstin: Optional[str]) -> Optional[str]:
    g = (gstin or "").strip().upper()
    if len(g) >= 2 and g[:2] in STATE_NAMES:
        return g[:2]
    return None
