from __future__ import annotations

"""İzole Git Worktree Yöneticisi.

Agora `crates/agora-core/src/worktree.rs` (`valid_branch` + görev başına izole
worktree) kurallarından Python'a port edilmiştir.
"""

import subprocess
from dataclasses import dataclass
from pathlib import Path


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


def create_task_worktree(repo_root: Path, task_id: str) -> TaskWorktree:
    """Ana dalı kirletmeden görev için ayrı `git worktree` ve `coddur/<task_id>` dalı açar."""
    branch = f"coddur/{task_id}"
    if not valid_branch(branch):
        raise ValueError(f"Geçersiz branch adı: {branch}")

    # Repo'da en az 1 commit yoksa worktree açılamaz; mevcut dizini kullan
    has_head = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
    )
    if has_head.returncode != 0:
        return TaskWorktree(repo_root=repo_root, worktree_path=repo_root, branch="HEAD")

    wt_dir = repo_root.parent / f".coddur-wt-{repo_root.name}-{task_id}"
    if wt_dir.exists():
        return TaskWorktree(repo_root=repo_root, worktree_path=wt_dir, branch=branch)

    res = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "-b", branch, str(wt_dir)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Git worktree oluşturulamadı: {res.stderr.strip()}")
    return TaskWorktree(repo_root=repo_root, worktree_path=wt_dir, branch=branch)


def cleanup_task_worktree(wt: TaskWorktree, keep_branch: bool = True) -> None:
    """Worktree klasörünü temizler (varsayılan olarak üretilen dalı korur)."""
    if wt.worktree_path == wt.repo_root:
        return
    subprocess.run(
        ["git", "-C", str(wt.repo_root), "worktree", "remove", "--force", str(wt.worktree_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if not keep_branch and wt.branch != "HEAD":
        subprocess.run(
            ["git", "-C", str(wt.repo_root), "branch", "-D", wt.branch],
            capture_output=True,
            text=True,
            check=False,
        )
