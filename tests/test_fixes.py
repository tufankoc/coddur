from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from coddur import image_gen
from coddur import store as store_module
from coddur.config import load_config
from coddur.direct_coder import apply_file_blocks, direct_edit
from coddur.engine import (
    PipelineEngine,
    aider_file_candidates,
    git_head,
    recover_stale_tasks,
    workspace_has_changes,
)
from coddur.memory import SageMemory
from coddur.orchestrator import build_aider_command
from coddur.providers import ProviderError, ResolvedProvider
from coddur.store import TaskStore
from coddur.worktree import cleanup_task_worktree, create_task_worktree, finalize_task_worktree


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    for key, val in [("user.email", "t@local"), ("user.name", "T")]:
        subprocess.run(["git", "-C", str(path), "config", key, val], check=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


def test_worktree_output_is_committed_and_merged_back(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base = git_head(repo)

    wt = create_task_worktree(repo, "task77")
    assert wt.worktree_path != repo
    (wt.worktree_path / "feature.py").write_text("print('feature')\n", encoding="utf-8")
    assert workspace_has_changes(wt.worktree_path, base) is True

    merged, message = finalize_task_worktree(wt, "task77")
    assert merged is True, message
    cleanup_task_worktree(wt, keep_branch=True)

    # Kritik regresyon: eskiden worktree silinince üretilen dosya da kayboluyordu.
    assert (repo / "feature.py").read_text(encoding="utf-8") == "print('feature')\n"
    assert not wt.worktree_path.exists()
    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "coddur/task77"],
        capture_output=True,
        text=True,
    ).stdout
    assert "coddur/task77" in branches


def test_workspace_has_changes_detects_untracked_and_commits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base = git_head(repo)
    assert workspace_has_changes(repo, base) is False

    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert workspace_has_changes(repo, base) is True

    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "new"], check=True, capture_output=True)
    assert workspace_has_changes(repo, base) is True


def test_recover_stale_tasks_unsticks_previous_running_task(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    running = store.create_task(goal="a", profile="p", workspace=str(tmp_path / "ws"))
    queued = store.create_task(goal="b", profile="p", workspace=str(tmp_path / "ws"))
    store.update_status(running["id"], "running")

    assert recover_stale_tasks(store) == 1
    assert store.get_task(running["id"])["status"] == "interrupted"
    assert store.get_task(queued["id"])["status"] == "queued"
    logs = store.get_task(running["id"])["logs"]
    assert any("interrupted" in entry["msg"] for entry in logs)


def _fake_model(path: Path, size_mb: int = 60) -> None:
    with open(path, "wb") as fh:
        fh.seek(size_mb * 1024 * 1024)
        fh.write(b"\0")


def test_normal_mode_falls_back_to_uncensored_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models = tmp_path / "image"
    models.mkdir()
    _fake_model(models / "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors")
    _fake_model(models / "clip_l.safetensors")  # FLUX parçası: checkpoint sayılmamalı
    monkeypatch.setattr(image_gen, "MODELS_DIR", models)

    scanned = image_gen.scan_image_models()
    ids = [m["id"] for m in scanned]
    assert "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors" in ids
    assert "clip_l.safetensors" not in ids

    # FLUX yok: "normal" mod artık eldeki sansürsüz checkpoint'i kullanır.
    normal = image_gen.resolve_image_model("normal")
    assert normal is not None and normal["kind"] == "checkpoint"
    uncensored = image_gen.resolve_image_model("uncensored")
    assert uncensored is not None and uncensored["uncensored"] is True

    cmd = image_gen.build_sd_command(Path("sd-cli.exe"), "manzara", tmp_path / "o.png", mode="normal")
    assert "-m" in cmd
    assert any("Juggernaut" in part for part in cmd)

    # Belirli model isteği ada göre çözülür.
    explicit = image_gen.resolve_image_model("normal", "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors")
    assert explicit is not None and explicit["id"].startswith("Juggernaut")
    assert "install_running" in image_gen.get_image_status()


def test_missing_models_auto_start_install_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_gen, "_on_windows", lambda: True)
    monkeypatch.setattr(image_gen, "find_sd_binary", lambda: None)
    monkeypatch.setattr(image_gen, "install_in_progress", lambda: False)
    started: list[bool] = []
    monkeypatch.setattr(
        image_gen,
        "install_image_models",
        lambda: started.append(True) or {"started": True, "message": "Model indirmesi arka planda başlatıldı."},
    )

    with pytest.raises(RuntimeError) as exc:
        image_gen.generate_image("test")

    assert started == [True]
    assert "başlatıldı" in str(exc.value)


def test_aider_command_receives_chat_files() -> None:
    cfg = load_config()
    cmd = build_aider_command(
        goal="düzelt",
        profile=cfg.get_profile(),
        aider_bin="aider",
        files=["main.py", "tests/test_main.py"],
    )
    assert cmd[-4:] == ["main.py", "tests/test_main.py", "--message", "düzelt"]


def test_aider_file_candidates_prefers_mentioned_files(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# proje\n", encoding="utf-8")
    candidates = aider_file_candidates(tmp_path, "README.md dosyasını güncelle")
    assert candidates[0] == "README.md"


def test_append_log_caps_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "MAX_TASK_LOGS", 5)
    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(goal="a", profile="p", workspace=str(tmp_path / "ws"))
    for i in range(8):
        store.append_log(task["id"], f"satır {i}")
    logs = store.get_task(task["id"])["logs"]
    assert len(logs) == 5
    assert logs[-1]["msg"] == "satır 7"


def test_direct_edit_rejects_truncated_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coddur import direct_coder

    async def fake_chat(*args, **kwargs):
        return "### FILE: a.py\n```python\nprint('yarım')"

    monkeypatch.setattr(direct_coder, "chat_completion", fake_chat)
    provider = ResolvedProvider(name="x", label="X", base_url="http://x", api_key="k")
    with pytest.raises(ProviderError):
        asyncio.run(direct_edit(provider, "m", tmp_path, "dosya yaz"))
    assert not (tmp_path / "a.py").exists()


def test_apply_file_blocks_skips_identical_content(tmp_path: Path) -> None:
    assert apply_file_blocks(tmp_path, [("a.py", "x = 1\n")]) == ["a.py"]
    assert apply_file_blocks(tmp_path, [("a.py", "x = 1\n")]) == []


def test_task_report_is_written_and_recorded(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    workspace = tmp_path / "ws"
    _init_repo(workspace)
    base = git_head(workspace)
    (workspace / "README.md").write_text("değişti\n", encoding="utf-8")

    task = store.create_task(goal="Rapor testi", profile="p", workspace=str(workspace))
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))
    report = engine._write_task_report(
        task, workspace, workspace, base, ["İlk TODO"], "1 passed", "Son özet"
    )

    assert report is not None and report.exists()
    text = report.read_text(encoding="utf-8")
    assert "Coddur Görev Raporu" in text
    assert "İlk TODO" in text
    assert "README.md" in text  # commit edilmemiş değişiklik raporda görünür
    messages = store.list_agent_messages(task_id=task["id"])
    assert messages[-1]["role"] == "report"


def test_pipeline_end_to_end_merges_output_to_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Zincir uçtan uca: TODO -> kodlayıcı -> test -> kabul -> worktree ana dala birleşir."""
    store = TaskStore(tmp_path / "t.db")
    workspace = tmp_path / "ws"
    _init_repo(workspace)
    project = store.create_project(
        name="demo",
        workspace=str(workspace),
        brief="- hello.py dosyası print('hi') içersin",
        test_cmd="auto",
    )
    task = store.create_task(
        goal="hello.py ekle",
        profile="hybrid_27b_14b",
        workspace=str(workspace),
        project_id=project["id"],
        metadata={"mode": "pipeline"},
    )
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))

    async def fake_chat(stage, prompt, counts, **kwargs):
        if stage.role == "translator":
            return "Create hello.py"
        if stage.role == "researcher":
            return "empty repo"
        if stage.role == "lead":
            return "1. [coder] hello.py oluştur | PROMPT: create hello.py"
        if stage.role == "acceptance":
            return "ACCEPTED"
        return "ok"

    async def fake_coder(task_id, run_dir, coder, instruction, test_cmd, on_log, **kwargs):
        (Path(run_dir) / "hello.py").write_text("print('hi')\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(engine, "_call_chat_stage", fake_chat)
    monkeypatch.setattr(engine, "_run_coder_step", fake_coder)

    result = asyncio.run(engine.run_pipeline_task(task["id"]))

    assert result == "completed"
    assert (workspace / "hello.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert store.get_task(task["id"])["status"] == "completed"
    assert (workspace / ".coddur" / "reports" / f"{task['id']}.md").exists()


def test_coder_with_no_output_cannot_fake_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Kodlayıcı hiçbir dosya değiştirmezse 'testler geçti + ACCEPTED' bile görevi bitiremez."""
    store = TaskStore(tmp_path / "t.db")
    workspace = tmp_path / "ws"
    _init_repo(workspace)
    project = store.create_project(
        name="demo", workspace=str(workspace), brief="- bir şeyler yap", test_cmd="auto"
    )
    task = store.create_task(
        goal="bir şeyler yap",
        profile="hybrid_27b_14b",
        workspace=str(workspace),
        project_id=project["id"],
        metadata={"mode": "pipeline"},
    )
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))

    async def fake_chat(stage, prompt, counts, **kwargs):
        if stage.role == "translator":
            return "do something"
        if stage.role == "researcher":
            return "repo"
        if stage.role == "lead":
            return "1. [coder] bir şey yap | PROMPT: do it"
        if stage.role == "acceptance":
            return "ACCEPTED"  # hakem yanılıyor: gerçekte hiçbir değişiklik yok
        return "ok"

    async def fake_coder(task_id, run_dir, coder, instruction, test_cmd, on_log, **kwargs):
        return 0  # hiçbir dosya yazmaz

    monkeypatch.setattr(engine, "_call_chat_stage", fake_chat)
    monkeypatch.setattr(engine, "_run_coder_step", fake_coder)

    result = asyncio.run(engine.run_pipeline_task(task["id"]))
    assert result == "failed"
    fresh = store.get_task(task["id"])
    assert fresh["current_stage"] == "no-output"
    assert not (workspace / "hello.py").exists()
