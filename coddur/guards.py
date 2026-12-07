from __future__ import annotations

"""Döngü / Tekrar Algılayıcı ve Deterministik Diff İnceleyici.

WrongStack `packages/core/src/core/agent-loop-detector.ts` (MIT) periyodik döngü
algoritması (`MIN_CYCLE_PERIOD=2..5`, `CYCLE_REPEATS=3`) ve Chimera diff inceleme
kurallarından Python'a uyarlanmıştır.
"""

import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Literal

MIN_CYCLE_PERIOD = 2
MAX_CYCLE_PERIOD = 5
CYCLE_REPEATS = 3


@dataclass
class LoopCheckResult:
    action: Literal["none", "steer", "cut"]
    reason: str = ""


class RepetitionGuard:
    """Ardışık tekrarları ve `fix -> fail -> fix -> fail` salınımlarını yakalar."""

    def __init__(self, max_consecutive: int = 3):
        self.max_consecutive = max_consecutive
        self._sigs: List[str] = []
        self._consecutive = 0

    @staticmethod
    def fingerprint(stage: str, error_or_diff: str) -> str:
        normalized = re.sub(r"\s+", " ", (error_or_diff or "").strip())[:800]
        digest = hashlib.sha1(f"{stage}:{normalized}".encode("utf-8")).hexdigest()[:12]
        return f"{stage}:{digest}"

    def _detect_cycle_period(self) -> int:
        sigs = self._sigs
        for period in range(MIN_CYCLE_PERIOD, MAX_CYCLE_PERIOD + 1):
            span = period * CYCLE_REPEATS
            if len(sigs) < span:
                break
            tail = sigs[-span:]
            if all(tail[i] == tail[i - period] for i in range(period, span)) and len(set(tail)) > 1:
                return period
        return 0

    def observe(self, stage: str, error_or_diff: str) -> LoopCheckResult:
        sig = self.fingerprint(stage, error_or_diff)
        if self._sigs and self._sigs[-1] == sig:
            self._consecutive += 1
        else:
            self._consecutive = 1
        self._sigs.append(sig)
        if len(self._sigs) > 30:
            self._sigs = self._sigs[-30:]

        if self._consecutive >= self.max_consecutive:
            return LoopCheckResult(
                action="cut",
                reason=f"Aynı hata/sonuç üst üste {self._consecutive} kez tekrarlandı ({sig}).",
            )
        if self._consecutive == self.max_consecutive - 1:
            return LoopCheckResult(
                action="steer",
                reason="Aynı yaklaşım tekrarlanıyor; farklı bir kök neden ve strateji dene.",
            )

        period = self._detect_cycle_period()
        if period > 0:
            return LoopCheckResult(
                action="cut",
                reason=f"{period} adımlı kısır döngü ({CYCLE_REPEATS} tekrar) tespit edildi.",
            )
        return LoopCheckResult(action="none")


@dataclass
class DiffReviewFinding:
    severity: Literal["high", "medium", "low"]
    message: str


_SECRET_PATTERNS = [
    re.compile(r"(?:AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{30,}|sbp_[A-Za-z0-9]{20,})"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]


def review_workspace_diff(workspace: Path) -> List[DiffReviewFinding]:
    """Chimera-tarzı hızlı deterministik diff incelemesi (gizli anahtar, çakışma işareti, dev silme)."""
    diff_proc = subprocess.run(
        ["git", "-C", str(workspace), "diff", "HEAD"],
        capture_output=True,
        text=True,
    )
    diff = diff_proc.stdout if diff_proc.returncode == 0 else ""
    findings: List[DiffReviewFinding] = []
    if not diff.strip():
        return findings

    added_lines = [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    removed_lines = [line[1:] for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")]

    for line in added_lines:
        for pat in _SECRET_PATTERNS:
            if pat.search(line):
                findings.append(DiffReviewFinding("high", "Diff içinde olası gizli anahtar / token tespit edildi."))
                break
        if any(marker in line for marker in ("<<<<<<<", ">>>>>>>")):
            findings.append(DiffReviewFinding("high", "Çözülmemiş git merge conflict işareti bulundu."))

    if len(removed_lines) > 300 and len(added_lines) < 20:
        findings.append(
            DiffReviewFinding(
                "medium",
                f"Olağandışı toplu silme: -{len(removed_lines)} / +{len(added_lines)} satır.",
            )
        )
    return findings
