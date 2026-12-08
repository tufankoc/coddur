from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
import urllib.request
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
    workspace_tree,
)
from coddur.memory import SageMemory
from coddur.orchestrator import build_aider_command
from coddur.pipeline import AgentStage
from coddur.providers import ProviderError, ResolvedProvider
from coddur.store import TaskStore
from coddur.worktree import cleanup_task_worktree, create_task_worktree, finalize_task_worktree


def _fake_png_bytes(width: int = 1024, height: int = 1024, pad: int = 4096) -> bytes:
    """Geçerli PNG başlığı + dolgu; görsel doğrulayıcıyı tatmin eden test çıktısı."""
    header = (
        b"\x89PNG\r\n\x1a\n"
        + (13).to_bytes(4, "big")
        + b"IHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )
    return header + b"\x00" * max(0, pad - len(header))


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


def test_append_user_prompt_records_agent_message(tmp_path: Path) -> None:
    """Canlı ek prompt eskiden `add_agent_message` yüzünden AttributeError veriyordu."""
    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(goal="a", profile="p", workspace=str(tmp_path / "ws"))

    entry = store.append_user_prompt(task["id"], "Butonu kırmızı yap")
    assert entry is not None and entry["prompt"] == "Butonu kırmızı yap"
    assert [p["prompt"] for p in store.get_user_prompts(task["id"])] == ["Butonu kırmızı yap"]
    messages = store.list_agent_messages(task_id=task["id"])
    assert messages[-1]["role"] == "user"
    assert messages[-1]["note"] == "live_steering"


def test_illustrator_splits_multiple_prompts_and_picks_mode() -> None:
    prompts = PipelineEngine._split_image_prompts(
        "Ev", "1. modern house exterior\n- warm interior living room"
    )
    assert prompts == ["modern house exterior", "warm interior living room"]
    assert PipelineEngine._split_image_prompts("Ev", "exterior || interior ;; aerial") == [
        "exterior",
        "interior",
        "aerial",
    ]
    assert PipelineEngine._split_image_prompts("Tek başlık", "") == ["Tek başlık"]
    assert PipelineEngine._image_mode_for("sansürsüz portre") == "uncensored"
    assert PipelineEngine._image_mode_for("+18 adult photos") == "uncensored"
    assert PipelineEngine._image_mode_for("normal manzara") == "normal"


def test_illustrator_step_generates_multiple_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coddur import engine as engine_module

    store = TaskStore(tmp_path / "t.db")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    task = store.create_task(goal="g", profile="p", workspace=str(workspace))
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))

    calls: list[tuple[str, str]] = []

    def fake_gen(prompt, mode, width, height, negative, out_dir, unload, model_id):
        calls.append((prompt, mode))
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"img{len(calls)}.png"
        path.write_bytes(_fake_png_bytes())
        return {
            "ok": True,
            "filename": path.name,
            "path": str(path),
            "mode": mode,
            "model": "fake-model",
            "model_kind": "checkpoint",
            "duration_ms": 1,
        }

    monkeypatch.setattr(engine_module, "generate_image", fake_gen)
    stage = AgentStage(role="illustrator", label="Ill", provider="lmstudio", model="m")
    step = {"title": "Ev görselleri", "custom_prompt": "exterior view\ninterior view"}

    produced = asyncio.run(engine._run_image_step(task["id"], workspace, stage, step, None))

    assert len(produced) == 2
    assert calls == [("exterior view", "normal"), ("interior view", "normal")]
    assert all((workspace / p).exists() for p in produced)


def test_minor_sexual_prompts_are_blocked_but_adults_allowed() -> None:
    assert image_gen.prompt_safety_block("nude child on the beach +18")
    assert image_gen.prompt_safety_block("teen girl lingerie")
    assert image_gen.prompt_safety_block("sexy girl")
    assert image_gen.prompt_safety_block("family having dinner in a modern house") == ""
    assert image_gen.prompt_safety_block("adult couple romantic portrait +18") == ""
    assert image_gen.prompt_safety_block("sexy woman +18") == ""
    assert image_gen.prompt_safety_block("modern 3D house exterior render") == ""


def test_partial_download_checkpoint_not_marked_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = tmp_path / "image"
    models.mkdir()
    install_log = tmp_path / "install.log"
    monkeypatch.setattr(image_gen, "MODELS_DIR", models)
    monkeypatch.setattr(image_gen, "INSTALL_LOG", install_log)

    checkpoint = models / "Juggernaut-XL_v9.safetensors"
    _fake_model(checkpoint, 60)
    install_log.write_text(
        "1 [1/2] Indiriliyor: Juggernaut-XL_v9.safetensors ...\n", encoding="utf-8"
    )
    assert image_gen.scan_image_models() == []  # yarım dosya hazır sayılmaz

    install_log.write_text(
        install_log.read_text(encoding="utf-8")
        + "2     Tamamlandi (5.7 GB): Juggernaut-XL_v9.safetensors\n",
        encoding="utf-8",
    )
    assert [m["id"] for m in image_gen.scan_image_models()] == ["Juggernaut-XL_v9.safetensors"]


def test_generate_image_blocks_minor_sexual_prompt_before_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_gen, "find_sd_binary", lambda: Path("sd-cli.exe"))
    monkeypatch.setattr(
        image_gen,
        "resolve_image_model",
        lambda mode, model_id=None: {
            "kind": "checkpoint",
            "id": "x.safetensors",
            "name": "x",
            "path": "x.safetensors",
            "uncensored": True,
            "size_gb": 1.0,
        },
    )
    with pytest.raises(RuntimeError, match="engellendi"):
        image_gen.generate_image("nude child", "uncensored")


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
    store.set_steps(
        task["id"],
        [{"index": 1, "title": "İlk TODO", "status": "done", "proof": "src/a.py yazıldı"}],
    )
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))
    report = engine._write_task_report(
        task, workspace, workspace, base, ["İlk TODO"], "1 passed", "Son özet"
    )

    assert report is not None and report.exists()
    text = report.read_text(encoding="utf-8")
    assert "Coddur Görev Raporu" in text
    assert "İlk TODO" in text
    assert "src/a.py yazıldı" in text  # TODO kanıtı raporda görünür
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
        metadata={"mode": "pipeline", "auto_start_app": False},
    )
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))

    async def fake_chat(stage, prompt, counts, **kwargs):
        if stage.role == "translator":
            return "Create hello.py"
        if stage.role == "researcher":
            return "empty repo"
        if stage.role == "lead":
            return (
                "1. [illustrator] Ev görseli | PROMPT: modern house exterior || warm interior\n"
                "2. [coder] hello.py oluştur | PROMPT: create hello.py"
            )
        if stage.role == "acceptance":
            return "ACCEPTED"
        return "ok"

    async def fake_coder(task_id, run_dir, coder, instruction, test_cmd, on_log, **kwargs):
        (Path(run_dir) / "hello.py").write_text("print('hi')\n", encoding="utf-8")
        return 0

    def fake_image(prompt, mode, width, height, negative, out_dir, unload, model_id):
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{len(list(out_dir.glob('*.png'))) + 1}.png"
        path.write_bytes(_fake_png_bytes())
        return {
            "ok": True,
            "filename": path.name,
            "path": str(path),
            "mode": mode,
            "model": "fake",
            "model_kind": "checkpoint",
            "duration_ms": 1,
        }

    from coddur import engine as engine_module

    monkeypatch.setattr(engine, "_call_chat_stage", fake_chat)
    monkeypatch.setattr(engine, "_run_coder_step", fake_coder)
    monkeypatch.setattr(engine_module, "generate_image", fake_image)
    monkeypatch.setattr(
        engine_module,
        "get_image_status",
        lambda: {"models": {"available": [{"id": "fake-model", "ready": True}]}},
    )

    result = asyncio.run(engine.run_pipeline_task(task["id"]))

    assert result == "completed"
    assert (workspace / "hello.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert len(list((workspace / "assets" / "generated").glob("*.png"))) == 2
    assert store.get_task(task["id"])["status"] == "completed"
    assert (workspace / ".coddur" / "reports" / f"{task['id']}.md").exists()


def test_live_user_prompt_reenters_the_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Görev sürerken yazılan ek prompt bir sonraki turun Baş Komutan bağlamına girer."""
    store = TaskStore(tmp_path / "t.db")
    workspace = tmp_path / "ws"
    _init_repo(workspace)
    project = store.create_project(
        name="demo", workspace=str(workspace), brief="- başlık mavi olsun", test_cmd="auto"
    )
    task = store.create_task(
        goal="sayfa yap",
        profile="hybrid_27b_14b",
        workspace=str(workspace),
        project_id=project["id"],
        metadata={"mode": "pipeline", "auto_start_app": False},
    )
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))

    lead_prompts: list[str] = []
    injected = False

    async def fake_chat(stage, prompt, counts, **kwargs):
        nonlocal injected
        if stage.role == "researcher":
            return "repo"
        if stage.role == "lead":
            lead_prompts.append(prompt)
            if not injected:
                injected = True
                # Görev çalışırken kullanıcı yeni bir talimat gönderiyor
                store.append_user_prompt(task["id"], "Başlığı mavi yap")
            return "1. [coder] başlık | PROMPT: add heading"
        if stage.role == "acceptance":
            return "GAPS: still missing" if len(lead_prompts) < 2 else "ACCEPTED"
        return "ok"

    async def fake_coder(task_id, run_dir, coder, instruction, test_cmd, on_log, **kwargs):
        (Path(run_dir) / "index.html").write_text("<h1>hi</h1>\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(engine, "_call_chat_stage", fake_chat)
    monkeypatch.setattr(engine, "_run_coder_step", fake_coder)

    result = asyncio.run(engine.run_pipeline_task(task["id"]))

    assert result == "completed"
    assert len(lead_prompts) >= 2
    assert "USER LIVE ADDITIONAL PROMPTS" in lead_prompts[1]
    assert "Başlığı mavi yap" in lead_prompts[1]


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
        metadata={"mode": "pipeline", "auto_start_app": False},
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


def test_workspace_tree_is_compact_and_skips_noise(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.js").write_text("x", encoding="utf-8")
    tree = workspace_tree(tmp_path)
    assert "[src/]" in tree and "main.py" in tree
    assert "node_modules" not in tree


def test_project_test_notes_and_auto_repeat_roundtrip(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    proj = store.create_project(
        name="x",
        workspace=str(tmp_path / "ws"),
        test_notes="- giriş çalışmalı",
        auto_repeat=2,
        max_fix_cycles=6,
    )
    assert proj["test_notes"] == "- giriş çalışmalı"
    assert proj["auto_repeat"] == 2
    assert proj["max_fix_cycles"] == 6

    store.update_project(proj["id"], auto_repeat=1, test_notes="yeni talimat")
    fresh = store.get_project(proj["id"])
    assert fresh["auto_repeat"] == 1
    assert fresh["test_notes"] == "yeni talimat"


def test_app_runner_detects_node_and_static(tmp_path: Path) -> None:
    from coddur import app_runner

    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}, "devDependencies": {"vite": "^5"}}),
        encoding="utf-8",
    )
    spec = app_runner.detect_app(tmp_path)
    assert spec is not None
    assert spec["label"] == "node"
    assert spec["port"] == 5173
    assert "--host" in spec["command"]

    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<h1>merhaba</h1>", encoding="utf-8")
    static_spec = app_runner.detect_app(static_dir)
    assert static_spec is not None and static_spec["label"] == "static"


def test_app_runner_starts_serves_and_stops(tmp_path: Path) -> None:
    from coddur import app_runner

    (tmp_path / "index.html").write_text("<h1>merhaba</h1>", encoding="utf-8")

    async def scenario() -> None:
        started = await app_runner.start_app(tmp_path)
        try:
            assert started is not None and started["url"]
            port = started["port"]
            body = await asyncio.to_thread(
                lambda: urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode()
            )
            assert "merhaba" in body
            again = await app_runner.start_app(tmp_path)
            assert again is not None and again["port"] == port  # idempotent
            status = await asyncio.to_thread(app_runner.get_app_status, tmp_path)
            assert status["running"] is True
        finally:
            stopped = await app_runner.stop_app(tmp_path)
            assert stopped["stopped"] is True
        assert app_runner.get_app_status(tmp_path)["running"] is False

    asyncio.run(scenario())


def test_server_file_tree_and_preview_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from coddur import engine as engine_module
    from coddur import server

    monkeypatch.setattr(server, "DEFAULT_DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(server, "DEFAULT_WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(engine_module, "DEFAULT_DATA_DIR", tmp_path / "data")
    app = server.create_app()

    workspace = tmp_path / "project"
    (workspace / "src").mkdir(parents=True)
    (workspace / "index.html").write_text("merhaba", encoding="utf-8")
    (workspace / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")

    with TestClient(app) as client:
        project = client.post(
            "/api/projects", json={"name": "demo", "workspace": str(workspace)}
        ).json()
        task = client.post(
            "/api/tasks",
            json={
                "goal": "dosya ağacı",
                "project_id": project["id"],
                "workspace": str(workspace),
                "start_immediately": False,
            },
        ).json()

        listing = client.get(f"/api/tasks/{task['id']}/files")
        assert listing.status_code == 200
        paths = [entry["path"] for entry in listing.json()["entries"]]
        assert "index.html" in paths
        assert any(path.startswith("src") for path in paths)

        preview = client.get(f"/api/tasks/{task['id']}/files", params={"path": "index.html"})
        assert preview.status_code == 200
        assert preview.json()["content"] == "merhaba"

        traversal = client.get(f"/api/tasks/{task['id']}/files", params={"path": "../outside.txt"})
        assert traversal.status_code in (400, 404)


def test_library_hints_prefers_goal_and_filters_types(tmp_path: Path) -> None:
    from coddur.engine import library_hints

    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^19", "@types/react": "^19", "vite": "^5"}}),
        encoding="utf-8",
    )
    hints = library_hints(tmp_path, "React ile sayfa yap")
    assert hints[0] == "react"
    assert "vite" in hints
    assert not any("types" in hint for hint in hints)


def test_mcp_context7_config_and_disabled_gather(monkeypatch: pytest.MonkeyPatch) -> None:
    from coddur import mcp_client

    servers = mcp_client.load_mcp_servers()
    assert "context7" in servers
    assert servers["context7"].get("command")

    # Kapalı sunucu için süreç başlatılmaz ve boş döner (zincir doküman yüzünden durmaz).
    monkeypatch.setattr(mcp_client, "load_mcp_servers", lambda: {"context7": {"enabled": False}})
    assert asyncio.run(mcp_client.gather_library_docs([("react", "hooks")])) == ""


def test_detect_test_command_multi_platform(tmp_path: Path) -> None:
    from coddur.engine import detect_test_command

    cases = [
        ("pubspec.yaml", "name: x\n", "flutter test"),
        ("Package.swift", "// swift\n", "swift test"),
        ("go.mod", "module x\n", "go test ./..."),
        ("Cargo.toml", "[package]\n", "cargo test"),
        ("mix.exs", "defmodule X do\n", "mix test"),
    ]
    for i, (fname, content, expected) in enumerate(cases):
        project = tmp_path / f"p{i}"
        project.mkdir()
        (project / fname).write_text(content, encoding="utf-8")
        assert detect_test_command(project) == expected, fname


def test_app_run_hint_for_mobile(tmp_path: Path) -> None:
    from coddur.app_runner import run_hint

    (tmp_path / "pubspec.yaml").write_text("name: x\n", encoding="utf-8")
    assert "flutter run" in run_hint(tmp_path)


def test_detect_prepare_command_runs_once(tmp_path: Path) -> None:
    from coddur.engine import detect_prepare_command

    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    assert detect_prepare_command(tmp_path).startswith("npm install")
    (tmp_path / "node_modules").mkdir()
    assert detect_prepare_command(tmp_path) == ""


def test_truncated_reply_still_applies_complete_file_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Token limitinde kesilen yanıtın TAMAMLANMIŞ dosyaları yazılır, yarım dosya asla yazılmaz."""
    from coddur import direct_coder

    async def fake_chat(*args, **kwargs):
        return (
            "### FILE: good.py\n```python\nprint(1)\n```\n"
            "### FILE: bad.py\n```python\nprint('yarım')"
        )

    monkeypatch.setattr(direct_coder, "chat_completion", fake_chat)
    provider = ResolvedProvider(name="x", label="X", base_url="http://x", api_key="k")

    reply, written = asyncio.run(direct_edit(provider, "m", tmp_path, "dosya yaz"))

    assert written == ["good.py"]
    assert (tmp_path / "good.py").read_text().strip() == "print(1)"
    assert not (tmp_path / "bad.py").exists()
    assert reply.count("```") % 2 == 1  # yanıtın kesildiği bilgisi korunur


def test_update_task_metadata_merges_keys(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(
        goal="a", profile="p", workspace=str(tmp_path / "ws"), metadata={"x": 1}
    )
    store.update_task_metadata(task["id"], {"consumed_user_prompts": 2})
    meta = store.get_task(task["id"])["metadata"]
    assert meta["x"] == 1
    assert meta["consumed_user_prompts"] == 2


def test_detect_syntax_check_for_python(tmp_path: Path) -> None:
    from coddur.engine import detect_syntax_check

    assert detect_syntax_check(tmp_path) == ""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    cmd = detect_syntax_check(tmp_path)
    assert "compileall" in cmd


def test_skills_loader_selects_relevant_and_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coddur import skills

    lib = tmp_path / "lib"
    for name, desc in [
        ("tailwind-helper", "Tailwind CSS responsive design utilities"),
        ("docker-pro", "Docker container build and compose"),
        ("random-skill", "unrelated cooking recipes"),
    ]:
        folder = lib / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\nGövde: {name}\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(skills, "_CATALOG_CACHE", {})

    picked = skills.select_skills(
        "tailwind responsive tasarım", role="coder", limit=2, max_chars=1000, dirs=[str(lib)]
    )
    assert picked and picked[0]["name"] == "tailwind-helper"
    assert len(picked) <= 2
    block = skills.format_skills_block(picked)
    assert "RELEVANT SKILL PLAYBOOKS" in block
    assert "tailwind-helper" in block


def test_skills_loader_ignores_generic_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'web sitesi yap' gibi görevler reverse-engineer skill'ini yüklememeli."""
    from coddur import skills

    lib = tmp_path / "lib"
    for name, desc in [
        (
            "reverse-engineer-anything",
            "Reverse engineer native, managed, packaged, firmware and browser targets; "
            "build agent environments of web applications; decompile code; source repository analysis.",
        ),
        ("tailwind-patterns", "Tailwind CSS responsive styling and theme tokens"),
    ]:
        folder = lib / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\nGövde: {name}\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(skills, "_CATALOG_CACHE", {})

    picked = skills.select_skills(
        "React ile modern bir web sitesi yap; Tailwind kullan",
        role="coder",
        limit=2,
        max_chars=1000,
        dirs=[str(lib)],
    )
    names = [p["name"] for p in picked]
    assert "reverse-engineer-anything" not in names
    assert names and names[0] == "tailwind-patterns"


def test_ensure_illustrator_todos_injects_when_missing() -> None:
    """Lead illustrator atamazsa motor gerçek T2I TODO'larını eklemeli."""
    from coddur.engine import ensure_illustrator_todos

    todos = [
        {
            "assigned_to": "coder",
            "title": "20+ visual questions (each with 2 side-by-side portraits).",
            "custom_prompt": "",
        },
        {
            "assigned_to": "coder",
            "title": "Images: 20-24 distinct female portraits (adults 18-55), fully dressed.",
            "custom_prompt": "",
        },
        {
            "assigned_to": "coder",
            "title": "Metadata: JSON for each image.",
            "custom_prompt": "",
        },
    ]
    goal = (
        "ALL images generated by Coddur illustrator from the local T2I engine. "
        "At least 20 distinct female portraits, fully clothed."
    )
    out = ensure_illustrator_todos(todos, goal)
    roles = [t["assigned_to"] for t in out]
    assert roles.count("illustrator") == 4  # 20 görsel / TODO başına 6
    assert any("Metadata" in t["title"] for t in out)
    assert not any(t["title"].startswith("Images:") for t in out)
    prompts = "\n".join(t["custom_prompt"] for t in out if t["assigned_to"] == "illustrator")
    assert "adult woman" in prompts and "fully clothed" in prompts
    assert prompts.count("adult woman") == 20


def test_ensure_illustrator_todos_leaves_plain_projects_alone() -> None:
    from coddur.engine import ensure_illustrator_todos

    todos = [{"assigned_to": "coder", "title": "Build a CLI calculator", "custom_prompt": ""}]
    assert ensure_illustrator_todos(todos, "Build a CLI calculator in Python") == todos


def test_goal_needs_local_images_ignores_portrait_orientation() -> None:
    """ESP32/panel projelerinde 'portrait orientation' T2I sanılmamalı."""
    from coddur.engine import _goal_needs_local_images

    assert not _goal_needs_local_images(
        "ESP32 weather station with a 320x240 TFT display, portrait orientation support, "
        "and an image gallery that shows 10 images from the SD card."
    )
    assert not _goal_needs_local_images("Build a CLI calculator in Python")
    assert _goal_needs_local_images("Generate 20 portrait images with the illustrator agent")
    assert _goal_needs_local_images("TÜM görseller [illustrator] ajanıyla üretilecek")


def test_ensure_illustrator_todos_is_idempotent_with_existing_images() -> None:
    """Mevcut görseller sayılırsa yalnız eksik kadar üretim istenmeli."""
    from coddur.engine import ensure_illustrator_todos

    todos = [{"assigned_to": "coder", "title": "Build the survey UI", "custom_prompt": ""}]
    goal = "At least 20 distinct female portraits generated by the illustrator from local T2I."

    assert ensure_illustrator_todos(todos, goal, existing_images=20) == todos

    partial = ensure_illustrator_todos(todos, goal, existing_images=6)
    image_lines = sum(
        len(t["custom_prompt"].splitlines())
        for t in partial
        if t["assigned_to"] == "illustrator"
    )
    assert image_lines == 14


def test_parse_commander_todos_json_and_role_aliases() -> None:
    from coddur.engine import parse_commander_todos

    plan = (
        "Plan:\n```json\n"
        '{"todos": ['
        '{"role": "images", "title": "Portrait set", "prompt": "a portrait"},'
        '{"role": "developer", "title": "Build the survey app"}'
        "]}\n```"
    )
    todos = parse_commander_todos(plan, "fallback")
    assert [t["assigned_to"] for t in todos] == ["illustrator", "coder"]
    assert todos[0]["custom_prompt"] == "a portrait"


def test_parse_asset_specs_supports_json_lines() -> None:
    import json

    from coddur.engine import PipelineEngine

    custom = json.dumps({"prompt": "a red car", "attributes": {"color": "red"}})
    custom += "\n" + json.dumps({"prompt": "a blue car"})
    specs = PipelineEngine._parse_asset_specs("Cars", custom)
    assert [s["prompt"] for s in specs] == ["a red car", "a blue car"]
    assert specs[0]["attributes"]["color"] == "red"

    plain = PipelineEngine._parse_asset_specs("Ev", "exterior || interior")
    assert [s["prompt"] for s in plain] == ["exterior", "interior"]


def test_asset_probe_rejects_text_and_reads_png(tmp_path) -> None:
    from coddur.assets import probe_image, read_sidecar, validate_image, write_sidecar

    fake = tmp_path / "fake.png"
    fake.write_text("Generated Image Data")
    assert probe_image(fake) is None
    ok, reason = validate_image(fake)
    assert not ok and "görsel" in reason

    png = (
        b"\x89PNG\r\n\x1a\n"
        + (13).to_bytes(4, "big")
        + b"IHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )
    real = tmp_path / "real.png"
    real.write_bytes(png)
    info = probe_image(real)
    assert info and info["format"] == "png" and info["width"] == 1 and info["height"] == 1
    ok, _ = validate_image(real, min_width=1, min_height=1, min_bytes=1)
    assert ok

    side = write_sidecar(real, prompt="a cat", attributes={"age": 30}, root=tmp_path)
    assert side is not None and side.exists()
    data = read_sidecar(real)
    assert data and data["prompt"] == "a cat" and data["attributes"]["age"] == 30
    assert data["width"] == 1 and data["file"] == "real.png"


def test_parse_commander_todos_mcp_format() -> None:
    from coddur.engine import parse_commander_todos

    todos = parse_commander_todos(
        '1. [mcp] React dokümanı | MCP: context7/query-docs {"libraryId": "/react/react", "query": "hooks"}',
        "yedek",
    )
    assert todos[0]["assigned_to"] == "mcp"
    assert todos[0]["title"] == "React dokümanı"
    assert todos[0]["custom_prompt"].startswith("MCP: context7/query-docs")


def test_mcp_step_calls_fake_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coddur import engine as engine_module

    script = tmp_path / "fake_mcp.py"
    script.write_text(
        '''
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        args = msg["params"].get("arguments") or {}
        result = {"content": [{"type": "text", "text": "echo: " + str(args.get("text", ""))}]}
    else:
        result = {}
    if "id" in msg:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
''',
        encoding="utf-8",
    )

    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(goal="mcp", profile="p", workspace=str(tmp_path / "ws"))
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))
    monkeypatch.setattr(
        engine_module,
        "load_mcp_servers",
        lambda: {"fake": {"command": sys.executable, "args": [str(script)], "timeout": 20}},
    )

    out = asyncio.run(
        engine._run_mcp_step(task["id"], {"custom_prompt": 'MCP: fake/echo {"text": "merhaba"}'}, None)
    )
    assert out == "echo: merhaba"


def test_task_budget_stops_runaway_chain(tmp_path: Path) -> None:
    from coddur.engine import TaskBudgetExceeded

    engine = PipelineEngine(
        load_config(), TaskStore(tmp_path / "t.db"), memory=SageMemory(tmp_path / "sage.db")
    )
    engine._task_limits["t"] = {
        "started": time.monotonic(),
        "calls": 0,
        "max_calls": 2,
        "max_minutes": 60,
    }
    engine._check_task_budget("t")
    engine._check_task_budget("t")
    with pytest.raises(TaskBudgetExceeded):
        engine._check_task_budget("t")


def test_independent_verifier_blocks_on_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    _init_repo(workspace)
    engine = PipelineEngine(
        load_config(), TaskStore(tmp_path / "t.db"), memory=SageMemory(tmp_path / "sage.db")
    )
    verifier = AgentStage(role="verifier", label="V", provider="nvidia", model="m")

    async def fake_issues(stage, prompt, counts, **kwargs):
        return "ISSUES: eksik test"

    monkeypatch.setattr(engine, "_call_chat_stage", fake_issues)
    ok, verdict = asyncio.run(
        engine._independent_verification(
            verifier, "hedef", "", workspace, "1 passed", {}, "t", "", None, None
        )
    )
    assert ok is False
    assert "eksik test" in verdict

    async def fake_ok(stage, prompt, counts, **kwargs):
        return "VERIFIED"

    monkeypatch.setattr(engine, "_call_chat_stage", fake_ok)
    ok2, _ = asyncio.run(
        engine._independent_verification(
            verifier, "hedef", "", workspace, "1 passed", {}, "t", "", None, None
        )
    )
    assert ok2 is True


def test_journal_hash_chain_and_tamper_detection(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(goal="a", profile="p", workspace=str(tmp_path / "ws"))
    store.append_journal(task["id"], "task.started", "hedef")
    store.append_journal(task["id"], "cycle.test", "ok=True")
    assert store.verify_journal(task["id"]) is True
    assert store.journal_head(task["id"])

    with store._connect() as conn:
        conn.execute(
            "UPDATE journal SET payload = 'kurcalandi' WHERE task_id = ? AND kind = 'task.started'",
            (task["id"],),
        )
    assert store.verify_journal(task["id"]) is False


def test_directives_files_created_and_loaded(tmp_path: Path) -> None:
    from coddur.directives import append_memory, ensure_directives, load_directives

    workspace = tmp_path / "ws"
    workspace.mkdir()
    paths = ensure_directives(workspace, "demo", "- login olsun")
    assert paths["instructions"].exists()
    assert paths["memory"].exists()
    block = load_directives(workspace)
    assert "PROJECT DIRECTIVES" in block
    assert "login olsun" in block

    # Kullanıcı dosyayı düzenlerse bir sonraki okuma yeni içeriği görür
    paths["instructions"].write_text("# Kural\nHer zaman pytest çalıştır.\n", encoding="utf-8")
    assert "Her zaman pytest" in load_directives(workspace)

    append_memory(workspace, "görev 1 tamamlandı")
    assert "görev 1 tamamlandı" in load_directives(workspace)


def test_roster_learns_and_dedupes(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    store.learn_role("proj", "coder", "Hata: vite bulunamadı")
    store.learn_role("proj", "coder", "Hata: vite bulunamadı")
    store.learn_role("proj", "coder", "Hata: başka hata")

    items = store.recall_role("proj", "coder")
    assert len(items) == 2
    assert items[0]["score"] == 2  # tekrar eden ders güçlenir


def test_mailbox_send_list_and_read(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(goal="a", profile="p", workspace=str(tmp_path / "ws"))
    mail = store.send_mail(task["id"], "delegate:x", "lead", "Sonuç", "2/2 TODO tamam")

    unread = store.list_mail(task["id"], recipient="lead", unread_only=True)
    assert unread and unread[0]["id"] == mail["id"]
    store.mark_mail_read(mail["id"])
    assert store.list_mail(task["id"], unread_only=True) == []
    assert len(store.list_mail(task["id"])) == 1


def test_delegate_creates_child_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TaskStore(tmp_path / "t.db")
    workspace = tmp_path / "ws"
    _init_repo(workspace)
    parent = store.create_task(
        goal="büyük iş", profile="p", workspace=str(workspace), metadata={"delegation_depth": 0}
    )
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))
    calls: list[str] = []

    async def fake_run(child_id, on_log=None):
        calls.append(child_id)
        store.set_steps(
            child_id,
            [{"index": 1, "title": "alt iş", "status": "done", "done": True, "proof": "a.py"}],
        )
        store.update_status(child_id, "completed")
        return "completed"

    monkeypatch.setattr(engine, "run_pipeline_task", fake_run)
    stage = AgentStage(role="delegate", label="D", provider="lmstudio", model="m")
    summary = asyncio.run(
        engine._run_delegate_step(
            parent["id"],
            workspace,
            stage,
            {"title": "Alt görev", "custom_prompt": "küçük bir CLI yaz"},
            None,
        )
    )

    assert calls
    assert "Alt ajan" in summary
    child = store.get_task(calls[0])
    assert child is not None
    assert child["metadata"]["delegation_depth"] == 1
    assert child["metadata"]["auto_start_app"] is False
    mail = store.list_mail(parent["id"], recipient="lead")
    assert mail and "Alt ajan" in mail[-1]["body"]


def test_delegate_depth_cap(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    workspace = tmp_path / "ws"
    _init_repo(workspace)
    parent = store.create_task(
        goal="iş", profile="p", workspace=str(workspace), metadata={"delegation_depth": 2}
    )
    engine = PipelineEngine(load_config(), store, memory=SageMemory(tmp_path / "sage.db"))
    stage = AgentStage(role="delegate", label="D", provider="lmstudio", model="m")
    with pytest.raises(RuntimeError, match="derinli"):
        asyncio.run(
            engine._run_delegate_step(
                parent["id"], workspace, stage, {"title": "Alt", "custom_prompt": "x y z"}, None
            )
        )


def test_followup_recovers_unconsumed_prompts_once(tmp_path: Path) -> None:
    from coddur.followup import create_followup_if_needed, recover_pending_followups

    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(
        goal="site yap",
        profile="p",
        workspace=str(tmp_path / "ws"),
        metadata={
            "mode": "pipeline",
            "user_prompts": [{"prompt": "3d ekle"}, {"prompt": "mobil olsun"}],
            "consumed_user_prompts": 1,
            "repeat_left": 0,
        },
    )
    store.update_status(task["id"], "completed")

    result = create_followup_if_needed(store, store.get_task(task["id"]) or task, "p")
    assert result is not None
    assert result["pending_prompts"] == ["mobil olsun"]
    follow = result["task"]
    assert "mobil olsun" in follow["goal"]
    assert "3d ekle" not in follow["goal"]

    # Aynı talimat ikinci kez devam görevi doğurmaz
    assert create_followup_if_needed(store, store.get_task(task["id"]) or task, "p") is None
    assert recover_pending_followups(store, "p") == 0


def test_followup_repeat_is_created_once(tmp_path: Path) -> None:
    from coddur.followup import create_followup_if_needed

    store = TaskStore(tmp_path / "t.db")
    task = store.create_task(
        goal="iyileştir",
        profile="p",
        workspace=str(tmp_path / "ws"),
        metadata={"mode": "pipeline", "repeat_left": 2},
    )
    store.update_status(task["id"], "completed")

    first = create_followup_if_needed(store, store.get_task(task["id"]) or task, "p")
    assert first is not None and first["wants_repeat"] is True
    assert first["task"]["metadata"]["repeat_left"] == 1
    # Orijinal görevdeki tekrar hakkı tüketildi → tekrar tekrar görev açılmaz
    assert store.get_task(task["id"])["metadata"]["repeat_left"] == 0
    assert create_followup_if_needed(store, store.get_task(task["id"]) or task, "p") is None


def test_mailbox_and_delegate_regressions_are_wired() -> None:
    """delegate rolü varsayılan zincirde olmalı (group_todos_by_model onu coder'a katmasın)."""
    from coddur.pipeline import load_default_pipeline

    roles = [stage.role for stage in load_default_pipeline()]
    assert "delegate" in roles
    assert "verifier" in roles
    assert "mcp" in roles


def test_recover_pending_followups_caps_and_marks_older(tmp_path: Path) -> None:
    from coddur.followup import recover_pending_followups

    store = TaskStore(tmp_path / "t.db")
    older = store.create_task(
        goal="eski iş",
        profile="p",
        workspace=str(tmp_path / "ws"),
        metadata={"mode": "pipeline", "user_prompts": [{"prompt": "eski talimat"}], "consumed_user_prompts": 0},
    )
    newer = store.create_task(
        goal="yeni iş",
        profile="p",
        workspace=str(tmp_path / "ws"),
        metadata={"mode": "pipeline", "user_prompts": [{"prompt": "yeni talimat"}], "consumed_user_prompts": 0},
    )
    store.update_status(older["id"], "failed")
    store.update_status(newer["id"], "failed")

    assert recover_pending_followups(store, "p", max_followups=1) == 1
    goals = [t["goal"] for t in store.list_tasks()]
    assert any("yeni talimat" in g for g in goals)
    assert not any("eski talimat" in g for g in goals)
    assert store.get_task(older["id"])["metadata"]["consumed_user_prompts"] == 1


def test_clip_text_keeps_head_and_tail() -> None:
    from coddur.textutil import clip_text

    text = "BASLANGIC " + ("x" * 5000) + " SON"
    out = clip_text(text, 600)
    assert len(out) <= 800
    assert out.startswith("BASLANGIC")
    assert out.endswith("SON")
    assert "kırpıldı" in out
    assert clip_text("kısa", 600) == "kısa"


def test_provider_adapts_think_system_and_context() -> None:
    from coddur.providers import _adapt_request

    payload = {"messages": [], "max_tokens": 4096, "think": True}
    applied: set = set()
    note = _adapt_request(payload, [], 400, '{"error": "think is not supported"}', applied)
    assert note and "think" in str(note) and "think" not in payload

    messages = [
        {"role": "system", "content": "SEN SİSTEMSİN"},
        {"role": "user", "content": "merhaba"},
    ]
    applied.clear()
    adapted = _adapt_request({"max_tokens": 100}, messages, 400, "system role not supported", applied)
    assert isinstance(adapted, tuple) and adapted[0] == "system"
    merged = adapted[1]
    assert len(merged) == 1 and merged[0]["role"] == "user"
    assert "SEN SİSTEMSİN" in merged[0]["content"]

    applied.clear()
    payload = {"max_tokens": 4096}
    long_messages = [{"role": "user", "content": "a" * 1000} for _ in range(6)]
    note = _adapt_request(payload, long_messages, 422, "maximum context length exceeded", applied)
    assert payload["max_tokens"] == 2048 and note


def test_model_registry_selects_by_capability() -> None:
    from coddur.model_registry import best_model, get_model, models_with

    assert get_model("qwen-image-2.1-turbo")["capabilities"][0] == "image"
    tts = models_with("tts")
    assert tts and all("tts" in m["capabilities"] for m in tts)
    best = best_model("reasoning", max_vram_gb=8.0)
    assert best and best["vram_gb"] <= 8.0
    assert best_model("reasoning", max_vram_gb=8.0, role="lead") is not None


def test_qwen_image_command_shape(tmp_path) -> None:
    from coddur.image_gen import QWEN_IMAGE_FILES, build_sd_command

    entry = {
        "id": "qwen-image-2.1-turbo",
        "kind": "qwen_image",
        "variant": "turbo",
        "path": str(tmp_path / QWEN_IMAGE_FILES["turbo"]),
    }
    cmd = build_sd_command(
        sd_bin=tmp_path / "sd-cli",
        prompt="a cat",
        output_path=tmp_path / "out.png",
        mode="normal",
        width=1000,
        height=700,
        model_entry=entry,
    )
    joined = " ".join(cmd)
    assert "--diffusion-model" in cmd and "--llm" in cmd and "--vae" in cmd
    assert "qwen-image-2.1-turbo" in cmd
    assert "qwen-image-2.1-turbo" in joined
    assert QWEN_IMAGE_FILES["llm"] in joined and QWEN_IMAGE_FILES["vae"] in joined
    width = cmd[cmd.index("-W") + 1]
    height = cmd[cmd.index("-H") + 1]
    assert int(width) % 32 == 0 and int(height) % 32 == 0
    assert "--offload-to-cpu" in cmd


def test_tts_status_is_safe() -> None:
    from coddur.tts import tts_status

    status = tts_status()
    assert isinstance(status, dict)
    assert set(status) == {"available", "backends"}
    assert isinstance(status["backends"], list)


def test_narrator_stage_in_default_pipeline() -> None:
    from coddur.pipeline import load_default_pipeline

    roles = [s.role for s in load_default_pipeline()]
    assert "narrator" in roles
