from __future__ import annotations

"""Bağlam kırpma yardımcıları.

Uzun bir çıktıyı yalnız sondan kesmek hata mesajının başını (traceback, komut,
dosya adı) kaybettirir. Buradaki `clip_text` baştan 2/3 + sondan 1/3 alır ve
araya kaç karakter atıldığını yazar; hem ajan promptlarında hem sağlayıcı
bağlam taşması kurtarmasında aynı kural geçerli olur.
"""


def clip_text(text: str, limit: int, head_ratio: float = 2 / 3, marker: str = "") -> str:
    """`text` en fazla `limit` karakter olacak şekilde baş+son kırpar."""
    text = text or ""
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * max(0.0, min(1.0, head_ratio)))
    tail = max(0, limit - head)
    omitted = len(text) - head - tail
    note = marker or f"...[{omitted} karakter kırpıldı; daha dar bir sorgu deneyin]..."
    if tail:
        return text[:head] + note + text[-tail:]
    return text[:head] + note
