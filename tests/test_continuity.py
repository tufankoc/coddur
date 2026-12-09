"""Proje sürekliliği ve çoklu-LLM TODO planı regresyon testleri.

Kullanıcı kuralı: projeler asla silinmez, mevcut projenin üzerine eklenerek
devam edilir; "silip baştan yapalım" son çaredir. Baş Komutan farklı rollere /
modellere TODO dağıtırken JSON şablonu kullanır.
"""

from pathlib import Path

import pytest


def test_destructive_commands_are_blocked() -> None:
    from coddur.safety import check_command_safety

    blocked = [
        "git reset --hard origin/main",
        "git reset --soft HEAD~1",
        "git restore .",
        "git clean -fdx",
        "git checkout -- .",
        "rm -rf src",
        "rm -fr src",
        "rm -r -f src",
        "Remove-Item -Recurse -Force .\\src",
        "rd /s /q build",
        "del /s /q *.py",
        "find . -name '*.tmp' -delete",
    ]
    for command in blocked:
        risk = check_command_safety(command)
        assert not risk.allowed, command
        assert "engellendi" in risk.reason.lower()

    # Zararsız komutlar serbest kalmalı.
    assert check_command_safety("pytest -q").allowed
    assert check_command_safety("npm test").allowed
    assert check_command_safety("python -m compileall -q .").allowed


def test_directives_template_contains_continuity_rules(tmp_path: Path) -> None:
    from coddur.directives import CONTINUITY_RULES, ensure_directives, load_directives

    assert "NEVER delete the project" in CONTINUITY_RULES
    assert "silme son çaredir" in CONTINUITY_RULES.lower()

    paths = ensure_directives(tmp_path, "demo", "- gereksinim")
    text = paths["instructions"].read_text(encoding="utf-8")
    assert "Değişmez Kurallar" in text
    assert "git reset --hard" in text
    assert "asla silme" in text

    # Mevcut direktif dosyası asla ezilmez.
    paths["instructions"].write_text("# kullanıcı notu\n", encoding="utf-8")
    ensure_directives(tmp_path, "demo", "- gereksinim")
    assert paths["instructions"].read_text(encoding="utf-8") == "# kullanıcı notu\n"

    block = load_directives(tmp_path)
    assert "kullanıcı notu" in block


def test_json_plan_supports_models_and_dependencies() -> None:
    from coddur.engine import parse_commander_todos

    plan = """
    ```json
    {"todos": [
      {"role": "coder", "title": "Write app.py", "prompt": "Create add(a,b)",
       "model": "qwen2.5-coder-14b-instruct", "depends_on": []},
      {"role": "tester", "title": "Add pytest tests", "prompt": "Two tests",
       "model": "gemma-4-12b-qat", "depends_on": [1]}
    ]}
    ```
    """
    todos = parse_commander_todos(plan, "fallback")
    assert [t["assigned_to"] for t in todos] == ["coder", "tester"]
    assert todos[0]["model"] == "qwen2.5-coder-14b-instruct"
    assert todos[1]["depends_on"] == ["1"]
    assert todos[0]["title"] == "Write app.py"


def test_legacy_line_plan_still_works() -> None:
    from coddur.engine import parse_commander_todos

    plan = "1. [coder] Fix login | PROMPT: Patch auth.py only\n2. [researcher] Read docs"
    todos = parse_commander_todos(plan, "fallback")
    assert todos[0]["assigned_to"] == "coder"
    assert todos[0]["custom_prompt"] == "Patch auth.py only"
    assert todos[1]["assigned_to"] == "researcher"


def test_file_header_status_annotations_are_stripped(tmp_path: Path) -> None:
    from coddur.direct_coder import apply_file_blocks, parse_file_blocks

    reply = (
        "### FILE: app.py (Updated)\n```python\nprint(1)\n```\n"
        "### FILE: test_app.py (new)\n```python\nprint(2)\n```\n"
        "### FILE: notes.py (partial)\n```python\nprint(3)\n```"
    )
    blocks = parse_file_blocks(reply)
    assert [rel for rel, _ in blocks] == ["app.py", "test_app.py"]

    workspace = tmp_path / "ws"
    workspace.mkdir()
    written = apply_file_blocks(
        workspace,
        blocks + [(".coddur/INSTRUCTIONS.md", "ezildi\n")],
    )
    assert written == ["app.py", "test_app.py"]
    assert (workspace / "app.py").read_text(encoding="utf-8").strip() == "print(1)"
    # Kullanıcıya ait kalıcı direktif dosyası ajan tarafından ezilemez.
    assert not (workspace / ".coddur" / "INSTRUCTIONS.md").exists()


def test_group_todos_uses_effective_model_not_editor_model() -> None:
    from coddur.engine import group_todos_by_model
    from coddur.pipeline import AgentStage

    stage = AgentStage(
        role="coder",
        label="Coder",
        model="small-model",
        editor_model="editor-model",
    )
    grouped = group_todos_by_model(
        [{"assigned_to": "coder", "title": "a"}], {"coder": stage}
    )
    assert grouped[0][1] == "small-model"


def test_unknown_plan_model_is_rejected(tmp_path: Path) -> None:
    from coddur.config import load_config
    from coddur.engine import PipelineEngine
    from coddur.memory import SageMemory
    from coddur.pipeline import AgentStage
    from coddur.store import TaskStore

    engine = PipelineEngine(
        load_config(),
        TaskStore(tmp_path / "tasks.db"),
        memory=SageMemory(tmp_path / "sage.db"),
    )
    stage = AgentStage(
        role="coder",
        label="Coder",
        provider="lmstudio",
        model="qwen2.5-coder-3b-instruct",
    )
    # Model uydurma engellenir; geçerli model kabul edilir.
    assert engine._validate_plan_model(stage, "gpt-4") == ""
    assert engine._validate_plan_model(stage, "") == ""
    assert (
        engine._validate_plan_model(stage, "qwen2.5-coder-3b-instruct")
        == "qwen2.5-coder-3b-instruct"
    )


def test_delegate_todos_are_capped_per_cycle() -> None:
    from coddur.engine import limit_delegate_todos

    todos = [
        {"assigned_to": "delegate", "title": "a"},
        {"assigned_to": "coder", "title": "b"},
        {"assigned_to": "delegate", "title": "c"},
    ]
    assert [t["title"] for t in limit_delegate_todos(todos, 1)] == ["a", "b"]
    assert [t["title"] for t in limit_delegate_todos(todos, 0)] == ["b"]


def test_task_inherits_project_test_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from coddur import engine as engine_module
    from coddur import server

    monkeypatch.setattr(server, "DEFAULT_DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(server, "DEFAULT_WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(engine_module, "DEFAULT_DATA_DIR", tmp_path / "data")
    app = server.create_app()

    with TestClient(app) as client:
        project = client.post(
            "/api/projects",
            json={
                "name": "demo",
                "workspace": str(tmp_path / "demo"),
                "test_cmd": "uv run pytest -q",
            },
        ).json()
        task = client.post(
            "/api/tasks",
            json={"goal": "testleri calistir", "project_id": project["id"]},
        ).json()
        # Görev varsayılan "auto" gönderilse bile projenin açık komutu korunur.
        assert task["test_cmd"] == "uv run pytest -q"

        explicit = client.post(
            "/api/tasks",
            json={
                "goal": "ozel komut",
                "project_id": project["id"],
                "test_cmd": "npm test",
            },
        ).json()
        assert explicit["test_cmd"] == "npm test"


def test_projects_cannot_be_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from coddur import engine as engine_module
    from coddur import server

    monkeypatch.setattr(server, "DEFAULT_DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(server, "DEFAULT_WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(engine_module, "DEFAULT_DATA_DIR", tmp_path / "data")
    app = server.create_app()

    with TestClient(app) as client:
        project = client.post(
            "/api/projects",
            json={"name": "kalici", "workspace": str(tmp_path / "kalici")},
        ).json()
        # Silme ucu yoktur: projeler kalıcıdır, üzerine eklenerek devam edilir.
        assert client.delete(f"/api/projects/{project['id']}").status_code in (404, 405)
        listing = client.get("/api/projects").json()["projects"]
        assert any(p["id"] == project["id"] for p in listing)


def test_todo_template_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from coddur import engine as engine_module
    from coddur import server

    monkeypatch.setattr(server, "DEFAULT_DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(server, "DEFAULT_WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(engine_module, "DEFAULT_DATA_DIR", tmp_path / "data")
    app = server.create_app()

    with TestClient(app) as client:
        data = client.get("/api/pipeline/todo-template").json()
    assert '"todos"' in data["template"]
    assert "coder" in data["roles"]
    assert "delegate" in data["roles"]
    assert "NEVER delete" in data["continuity_rules"]
