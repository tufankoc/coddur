from __future__ import annotations

from pathlib import Path

from coddur.config import load_config
from coddur.orchestrator import (
    build_aider_command,
    build_aider_env,
    build_external_advisor_packet,
)
from coddur.store import TaskStore


def test_load_profiles_and_default() -> None:
    cfg = load_config()
    assert cfg.default_profile == "hybrid_27b_14b"
    prof = cfg.get_profile()
    assert prof.architect_model == "qwen3.8-27b-heretic-abliterated-uncensored"
    assert prof.editor_model == "qwen2.5-coder-14b-instruct"
    assert cfg.lmstudio.auto_vram_swap is False


def test_build_aider_command_architect_and_test() -> None:
    cfg = load_config()
    prof = cfg.get_profile("hybrid_27b_14b")
    cmd = build_aider_command(
        goal="CLI aracını oluştur",
        profile=prof,
        test_cmd="pytest -q",
        aider_bin="/usr/local/bin/aider",
    )
    assert "--architect" in cmd
    assert "openai/qwen3.8-27b-heretic-abliterated-uncensored" in cmd
    assert "openai/qwen2.5-coder-14b-instruct" in cmd
    assert "openai/qwen/qwen3-4b-2507" in cmd
    assert "--auto-test" in cmd
    assert "pytest -q" in cmd
    assert cmd[-2:] == ["--message", "CLI aracını oluştur"]


def test_build_aider_env_points_to_lmstudio() -> None:
    cfg = load_config()
    env = build_aider_env(cfg)
    assert env["OPENAI_API_BASE"].endswith("/v1")
    assert env["OPENAI_API_KEY"] == "lm-studio"


def test_store_lifecycle(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "coddur.db")
    task = store.create_task(
        goal="İlk görev",
        profile="fast_8gb",
        workspace=str(tmp_path / "ws"),
        test_cmd="pytest",
    )
    assert task["status"] == "queued"
    store.append_log(task["id"], "Başladı")
    store.update_status(task["id"], "completed")
    loaded = store.get_task(task["id"])
    assert loaded is not None
    assert loaded["status"] == "completed"
    assert loaded["logs"][0]["msg"] == "Başladı"


def test_external_advisor_packet() -> None:
    pkt = build_external_advisor_packet("Hedef X", ["hata 1", "hata 2"], "/tmp/ws")
    assert "Hedef X" in pkt
    assert "hata 2" in pkt


def test_updater_syncs_and_falls_back_offline(tmp_path: Path) -> None:
    import subprocess
    from coddur.updater import sync_from_github

    remote = tmp_path / "remote.git"
    work_a = tmp_path / "work_a"
    work_b = tmp_path / "work_b"

    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(work_a)], check=True, capture_output=True)
    for key, val in [("user.email", "test@local"), ("user.name", "Test")]:
        subprocess.run(["git", "-C", str(work_a), "config", key, val], check=True)
    (work_a / "a.txt").write_text("v1", encoding="utf-8")
    subprocess.run(["git", "-C", str(work_a), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work_a), "commit", "-m", "v1"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work_a), "branch", "-M", "main"], check=True)
    subprocess.run(["git", "-C", str(work_a), "push", "-u", "origin", "main"], check=True, capture_output=True)

    subprocess.run(["git", "clone", "-b", "main", str(remote), str(work_b)], check=True, capture_output=True)

    # work_a yeni commit push eder
    (work_a / "a.txt").write_text("v2", encoding="utf-8")
    subprocess.run(["git", "-C", str(work_a), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work_a), "commit", "-m", "v2"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work_a), "push", "origin", "main"], check=True, capture_output=True)

    # work_b günceli çeker
    res = sync_from_github(repo_dir=work_b, branch="main", sync_deps=False)
    assert res.updated is True
    assert res.offline is False
    assert (work_b / "a.txt").read_text(encoding="utf-8") == "v2"

    # Remote erişilemezse (internetsiz simülasyon) hata fırlatmadan yerel sürümle devam eder
    res_off = sync_from_github(repo_dir=work_b, remote="olmayan_remote", branch="main")
    assert res_off.offline is True
    assert res_off.updated is False

