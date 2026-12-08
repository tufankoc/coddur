from __future__ import annotations

"""İzole Git Worktree Yöneticisi.

Agora `crates/agora-core/src/worktree.rs` (`valid_branch` + görev başına izole
worktree) kurallarından Python'a port edilmiştir.

Önemli: Worktree kapatılırken önce ajanın ürettiği tüm değişiklikler commit'lenir
ve ana çalışma dizinine geri birleştirilir. Böylece "zincir çalıştı ama ortada
hiçbir çıktı yok" durumu oluşmaz; birleştirme çakışırsa worktree ve dal korunur.
"""

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple


def valid_branch(branch: str) -> bool:
    """Git `check-ref-format` kurallarına göre branch adını doğrular (Agora port)."""
    if not branch or branch == "HEAD":
        return False
    if branch.startswith("-") or branch.endswith("."):
        return False
    if ".." in branch or "@{" in branch:
        return False
    forbidden = set(" ~^:?*[\\")
    if any(ord(c) < 32 or ord(c) == 127 or c in forbidden for c in branch):
        return False
    parts = branch.split("/")
    return all(bool(p) and not p.startswith(".") and not p.endswith(".lock") for p in parts)


@dataclass
class TaskWorktree:
    repo_root: Path
    worktree_path: Path
    branch: str
    base_branch: str = "HEAD"


def _git(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _current_branch(repo: Path) -> str:
    res = _git(repo, "rev-parse", "--abbrev-ref", "HEAD", timeout=10)
    return res.stdout.strip() if res.returncode == 0 else "HEAD"


def create_task_worktree(repo_root: Path, task_id: str) -> TaskWorktree:
    """Ana dalı kirletmeden görev için ayrı `git worktree` ve `coddur/<task_id>` dalı açar."""
    branch = f"coddur/{task_id}"
    if not valid_branch(branch):
        raise ValueError(f"Geçersiz branch adı: {branch}")

    base_branch = _current_branch(repo_root)

    # Repo'da en az 1 commit yoksa worktree açılamaz; mevcut dizini kullan
    has_head = _git(repo_root, "rev-parse", "--verify", "HEAD", timeout=10)
    if has_head.returncode != 0:
        return TaskWorktree(repo_root=repo_root, worktree_path=repo_root, branch="HEAD", base_branch=base_branch)

    wt_dir = repo_root.parent / f".coddur-wt-{repo_root.name}-{task_id}"
    if wt_dir.exists():
        return TaskWorktree(repo_root=repo_root, worktree_path=wt_dir, branch=branch, base_branch=base_branch)

    res = _git(repo_root, "worktree", "add", "-b", branch, str(wt_dir))
    if res.returncode != 0:
        raise RuntimeError(f"Git worktree oluşturulamadı: {res.stderr.strip()}")
    return TaskWorktree(repo_root=repo_root, worktree_path=wt_dir, branch=branch, base_branch=base_branch)


def finalize_task_worktree(wt: TaskWorktree, task_id: str) -> Tuple[bool, str]:
    """Worktree'deki tüm değişiklikleri commit'ler ve ana dala birleştirir.

    Dönüş: `(birleştirildi_mi, kullanıcıya_gösterilecek_mesaj)`.
    Birleştirme başarısızsa worktree silinmemelidir.
    """
    if wt.worktree_path == wt.repo_root:
        return True, "Worktree kullanılmadı (doğrudan çalışma dizininde çalışıldı)."

    wt_path = wt.worktree_path

    # 1) Ajanın bıraktığı (özellikle doğrudan API kodlayıcının commit'lemediği) dosyaları commit'le
    status = _git(wt_path, "status", "--porcelain", timeout=20)
    if status.returncode != 0:
        return False, f"Worktree durumu okunamadı: {status.stderr.strip()}"
    if status.stdout.strip():
        # -A ile her şeyi al ama bağımlılık/önbellek klasörlerini asla commit'leme.
        _git(
            wt_path,
            "add",
            "-A",
            "--",
            ".",
            ":(exclude)node_modules",
            ":(exclude).venv",
            ":(exclude)venv",
            ":(exclude)__pycache__",
            ":(exclude).pytest_cache",
            ":(exclude).mypy_cache",
            ":(exclude).ruff_cache",
            ":(exclude).next",
            ":(exclude).turbo",
            timeout=60,
        )
        commit = _git(wt_path, "commit", "-m", f"coddur: görev {task_id} çıktısı", timeout=60)
        combined = f"{commit.stdout}\n{commit.stderr}".lower()
        if commit.returncode != 0 and "nothing to commit" not in combined:
            return False, f"Worktree commit başarısız: {commit.stderr.strip() or commit.stdout.strip()}"

    # 2) Ana çalışma dizinine geri birleştir
    current = _current_branch(wt.repo_root)
    if wt.base_branch not in ("", "HEAD") and current != wt.base_branch:
        return (
            False,
            f"Ana dizin `{current}` dalında; görev `{wt.base_branch}` dalından açılmıştı. "
            f"Çıktı `{wt.branch}` dalında güvende. Elle birleştirin: git merge {wt.branch}",
        )

    merge = _git(wt.repo_root, "merge", "--no-edit", wt.branch, timeout=120)
    if merge.returncode != 0:
        _git(wt.repo_root, "merge", "--abort", timeout=30)
        return (
            False,
            f"Otomatik birleştirme çakıştı; çıktı `{wt.branch}` dalında korunuyor. "
            f"Elle çözün: git merge {wt.branch} ({merge.stdout.strip() or merge.stderr.strip()})",
        )

    return True, f"Görev çıktısı ana dala birleştirildi: `{wt.branch}` -> `{current}`"


def cleanup_task_worktree(wt: TaskWorktree, keep_branch: bool = True) -> None:
    """Worktree klasörünü temizler (varsayılan olarak üretilen dalı korur)."""
    if wt.worktree_path == wt.repo_root:
        return
    _git(wt.repo_root, "worktree", "remove", "--force", str(wt.worktree_path), timeout=60)
    if not keep_branch and wt.branch != "HEAD":
        _git(wt.repo_root, "branch", "-D", wt.branch, timeout=20)
