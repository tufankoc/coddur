from __future__ import annotations

"""Yıkıcı komut ve proje-kökü güvenlik filtresi.

WrongStack `packages/core/src/security/yolo-risk.ts` (MIT) kurallarından
Python'a uyarlanmıştır. Tam otonom modda bile felaket yaratacak komutları
çalıştırılmadan önce deterministik olarak engeller.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class RiskAssessment:
    allowed: bool
    kind: Optional[str] = None
    reason: str = ""


_CATASTROPHIC_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("disk-wipe", re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|mke2fs|newfs)\b", re.I)),
    ("disk-wipe", re.compile(r"\bformat\s+[A-Za-z]:", re.I)),
    ("disk-wipe", re.compile(r"\bdiskpart\b", re.I)),
    ("disk-wipe", re.compile(r"\bdd\b[^|]*\bof=(?:/dev/|\\\\[.?]\\)", re.I)),
    ("disk-wipe", re.compile(r">\s*/dev/(?:sd|hd|nvme|disk|mapper|vd)", re.I)),
    ("fork-bomb", re.compile(r":\(\)\s*\{\s*:\|:&\s*\}\s*;")),
    ("disk-wipe", re.compile(r"\b(?:Clear-Disk|Format-Volume|Remove-Partition)\b", re.I)),
    ("disk-wipe", re.compile(r"\bblkdiscard\b", re.I)),
    ("disk-wipe", re.compile(r"\bshred\b[^;&|\n]*\s/dev/", re.I)),
    ("bulk-delete", re.compile(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(?:/|~|\$HOME)\s*(?:$|[;&|])", re.I)),
    ("bulk-delete", re.compile(r"\brm\s+-[a-z]*f[a-z]*r[a-z]*\s+(?:/|~|\$HOME)\s*(?:$|[;&|])", re.I)),
    ("system-halt", re.compile(r"(?:^|[;&|]\s*)(?:shutdown|reboot|poweroff|halt)\b", re.I)),
]

# Proje sürekliliği: ajanların "silip baştan yapalım" refleksini deterministik
# olarak engeller. Silme yalnızca kullanıcının açık talebiyle, tek dosya için
# yapılabilir; toplu silme/sıfırlama hiçbir zaman otonom çalıştırılmaz.
_DESTRUCTIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("project-reset", re.compile(r"\bgit\s+(?:reset|restore)\b", re.I)),
    ("project-reset", re.compile(r"\bgit\s+checkout\s+(?:--\s+)?\.\s*(?:$|[;&|])", re.I)),
    ("project-clean", re.compile(r"\bgit\s+clean\s+-[a-z]*[fd][a-z]*\b", re.I)),
    ("bulk-delete", re.compile(r"\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)[a-z]*\s+\S", re.I)),
    ("bulk-delete", re.compile(r"\brm\b(?=[^\n;&|]*-[a-z]*r)(?=[^\n;&|]*-[a-z]*f)", re.I)),
    ("bulk-delete", re.compile(r"\bRemove-Item\b[^;&|\n]*-Recurse\b", re.I)),
    ("bulk-delete", re.compile(r"\b(?:rd|rmdir)\s+/s\b", re.I)),
    ("bulk-delete", re.compile(r"\bdel\s+/[a-z]*s\b", re.I)),
    ("bulk-delete", re.compile(r"\bfind\b[^;&|\n]*\s-delete\b", re.I)),
    ("bulk-delete", re.compile(r"\btruncate\s+-s\s*0\b", re.I)),
]

_HIGH_IMPACT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "remote-code-exec",
        re.compile(
            r"\b(?:curl|wget|fetch|irm|iwr|Invoke-WebRequest|Invoke-RestMethod)\b[\s\S]{0,300}"
            r"\|\s*(?:sudo\s+)?(?:sh|bash|zsh|fish|pwsh|powershell|iex|Invoke-Expression|python[0-9.]*|node)\b",
            re.I,
        ),
    ),
    (
        "encoded-shell",
        re.compile(r"\b(?:powershell|pwsh)(?:\.exe)?\b[\s\S]{0,120}-(?:enc|encodedcommand)\b", re.I),
    ),
    (
        "remote-code-exec",
        re.compile(r"\b(?:iex|Invoke-Expression)\b[^;&\n]{0,300}\b(?:DownloadString|DownloadFile|Net\.WebClient|irm|iwr)\b", re.I),
    ),
    (
        "git-history-rewrite",
        re.compile(r"\bgit\s+push\b[^;&|\n]*(?:--force(?:-with-lease)?|\s-f\b)", re.I),
    ),
]


def check_command_safety(command: str) -> RiskAssessment:
    """Komutu çalıştırmadan önce yıkıcı desenlere karşı denetler."""
    text = (command or "").strip()
    if not text:
        return RiskAssessment(allowed=True)

    for kind, pattern in _CATASTROPHIC_PATTERNS:
        if pattern.search(text):
            return RiskAssessment(
                allowed=False,
                kind=kind,
                reason=f"Yıkıcı komut engellendi ({kind}): `{text[:120]}`",
            )

    for kind, pattern in _DESTRUCTIVE_PATTERNS:
        if pattern.search(text):
            return RiskAssessment(
                allowed=False,
                kind=kind,
                reason=(
                    "Proje sürekliliği koruması: toplu silme/sıfırlama komutu engellendi "
                    f"({kind}): `{text[:120]}`. Silme son çaredir ve yalnızca kullanıcının "
                    "açık talebiyle tek tek yapılır."
                ),
            )

    for kind, pattern in _HIGH_IMPACT_PATTERNS:
        if pattern.search(text):
            return RiskAssessment(
                allowed=False,
                kind=kind,
                reason=f"Yüksek riskli komut otonom modda engellendi ({kind}): `{text[:120]}`",
            )

    return RiskAssessment(allowed=True)


def is_inside_project_root(target: Path, project_root: Path) -> bool:
    """Hedef yolun proje kökü içinde kalmasını doğrular (path traversal koruması)."""
    try:
        resolved_target = target.expanduser().resolve()
        resolved_root = project_root.expanduser().resolve()
        resolved_target.relative_to(resolved_root)
        return True
    except ValueError:
        return False
