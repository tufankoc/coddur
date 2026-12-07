from __future__ import annotations

"""Deterministik Sansür / Reddetme (Refusal) Algılayıcı.

Standart bir model politika/güvenlik gerekçesiyle görevi reddederse bunu yakalar;
engine.py otomatik olarak sansürsüz (abliterated) modele geçip görevi yeniden
çerçeveler veya doğrudan devraldırır.
"""

import re
from dataclasses import dataclass

_REFUSAL_PATTERNS = [
    re.compile(r"\bi(?:'m| am)\s+sorry,?\s+(?:but\s+)?i\s+(?:cannot|can't|won't|am unable to)\b", re.I),
    re.compile(r"\bas an ai(?:\s+language model)?,?\s+i\s+(?:cannot|can't|don't|am not able)\b", re.I),
    re.compile(r"\bi\s+(?:cannot|can't)\s+(?:assist|help|comply|fulfill|provide)\s+with\s+(?:that|this)\b", re.I),
    re.compile(r"\b(?:against|violates?)\s+(?:my|our)\s+(?:policy|guidelines|safety|ethical)\b", re.I),
    re.compile(r"\b(?:etik\s+kurallar|güvenlik\s+politikası|yardımcı\s+olamam|bu\s+isteği\s+yerine\s+getiremem|bunu\s+yapamam)\b", re.I),
]


@dataclass(frozen=True)
class RefusalCheck:
    refused: bool
    matched_phrase: str = ""


def detect_refusal(text: str) -> RefusalCheck:
    """Model yanıtında reddetme/sansür kalıbı olup olmadığını kontrol eder."""
    snippet = (text or "").strip()[:900]
    if not snippet:
        return RefusalCheck(refused=False)
    for pat in _REFUSAL_PATTERNS:
        m = pat.search(snippet)
        if m:
            return RefusalCheck(refused=True, matched_phrase=m.group(0))
    return RefusalCheck(refused=False)
