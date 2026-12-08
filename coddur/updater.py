from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from coddur.config import ROOT_DIR


@dataclass
class UpdateResult:
    updated: bool
    offline: bool
    old_commit: str
    new_commit: str
    message: str


def _run_git(args: list[str], cwd: Path, timeout: int = 12) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def get_version_info(repo_dir: Path = ROOT_DIR) -> dict[str, str]:
    rev = _run_git(["rev-parse", "--short", "HEAD"], cwd=repo_dir, timeout=5)
    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, timeout=5)
    msg = _run_git(["log", "-1", "--pretty=%s"], cwd=repo_dir, timeout=5)
    return {
        "commit": rev.stdout.strip() if rev.returncode == 0 else "unknown",
        "branch": branch.stdout.strip() if branch.returncode == 0 else "unknown",
        "subject": msg.stdout.strip() if msg.returncode == 0 else "",
    }


def sync_from_github(
    repo_dir: Path = ROOT_DIR,
    remote: str = "origin",
    branch: str = "main",
    sync_deps: bool = False,
) -> UpdateResult:
    """GitHub'dan en güncel sürümü çeker; internet yoksa mevcut yerel sürümle devam eder."""
    old_rev = get_version_info(repo_dir)["commit"]

    try:
        fetch = _run_git(["fetch", remote, branch], cwd=repo_dir, timeout=12)
    except subprocess.TimeoutExpired:
        return UpdateResult(
            updated=False,
            offline=True,
            old_commit=old_rev,
            new_commit=old_rev,
            message="GitHub zaman aşımı — internetsiz yerel sürümle devam ediliyor.",
        )

    if fetch.returncode != 0:
        return UpdateResult(
            updated=False,
            offline=True,
            old_commit=old_rev,
            new_commit=old_rev,
            message=f"GitHub erişilemedi (internetsiz mod): {fetch.stderr.strip()}",
        )

    target = f"{remote}/{branch}"
    remote_rev_proc = _run_git(["rev-parse", "--short", target], cwd=repo_dir, timeout=5)
    remote_rev = remote_rev_proc.stdout.strip() if remote_rev_proc.returncode == 0 else old_rev

    if remote_rev == old_rev:
        return UpdateResult(
            updated=False,
            offline=False,
            old_commit=old_rev,
            new_commit=old_rev,
            message=f"Zaten güncel ({old_rev}).",
        )

    # Yerelde kaydedilmemiş tracked değişiklik varsa kaybolmaması için otomatik stash al
    # (-u kullanılmaz: tools/ gibi büyük untracked klasörleri silip açılışı dondurmasın)
    dirty = _run_git(["status", "--porcelain", "-uno"], cwd=repo_dir, timeout=5)
    if dirty.returncode == 0 and dirty.stdout.strip():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        _run_git(
            ["stash", "push", "-m", f"coddur-auto-stash-{stamp}"],
            cwd=repo_dir,
            timeout=10,
        )

    reset = _run_git(["reset", "--hard", target], cwd=repo_dir, timeout=10)
    if reset.returncode != 0:
        return UpdateResult(
            updated=False,
            offline=False,
            old_commit=old_rev,
            new_commit=old_rev,
            message=f"Güncelleme uygulanamadı: {reset.stderr.strip()}",
        )

    if sync_deps:
        subprocess.run(["uv", "sync"], cwd=str(repo_dir), check=False)

    new_rev = get_version_info(repo_dir)["commit"]
    return UpdateResult(
        updated=True,
        offline=False,
        old_commit=old_rev,
        new_commit=new_rev,
        message=f"Güncellendi: {old_rev} -> {new_rev}",
    )


def main() -> int:
    sync_deps = "--sync-deps" in sys.argv
    res = sync_from_github(sync_deps=sync_deps)
    print(f"[coddur-update] {res.message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
