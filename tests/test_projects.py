from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coddur.config import load_config
from coddur.engine import PipelineEngine
from coddur.pipeline import AgentStage
from coddur.store import TaskStore


def _engine(tmp_path: Path) -> PipelineEngine:
    return PipelineEngine(load_config(), TaskStore(tmp_path / "t.db"))


def test_project_brief_roundtrip(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "t.db")
    proj = store.create_project(
        name="demo",
        workspace=str(tmp_path / "ws"),
        description="kısa",
        brief="- login\n- tests",
    )
    assert proj["brief"] == "- login\n- tests"
    store.update_project(proj["id"], brief="- login\n- logout\n- tests")
    assert store.get_project(proj["id"])["brief"].endswith("- tests")
    assert store.get_project(proj["id"])["brief"].startswith("- login")


def test_acceptance_reviewer_accepts_and_reports_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)
    lead = AgentStage(role="lead", label="Lead", provider="nvidia", model="m")
    (tmp_path / "main.py").write_text("print('ok')\n")

    async def fake_accept(stage, prompt, counts, **kwargs):
        assert "PROJECT REQUIREMENTS" in prompt
        assert "main.py" in prompt
        return "ACCEPTED"

    monkeypatch.setattr(engine, "_call_chat_stage", fake_accept)
    accepted, review = asyncio.run(
        engine._project_acceptance(
            lead, "- build main.py", tmp_path, "1 passed", ["build main.py"], {}, "t", "", None, None
        )
    )
    assert accepted is True

    async def fake_gaps(stage, prompt, counts, **kwargs):
        return "GAPS:\n- missing logout endpoint\n- no tests for it"

    monkeypatch.setattr(engine, "_call_chat_stage", fake_gaps)
    accepted, review = asyncio.run(
        engine._project_acceptance(
            lead, "- build main.py\n- logout", tmp_path, "1 passed", [], {}, "t", "", None, None
        )
    )
    assert accepted is False
    assert "missing logout" in review


def test_acceptance_is_skipped_without_brief(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine(tmp_path)
    lead = AgentStage(role="lead", label="Lead", provider="nvidia", model="m")

    async def boom(*args, **kwargs):
        raise AssertionError("should not be called")

    monkeypatch.setattr(engine, "_call_chat_stage", boom)
    accepted, _ = asyncio.run(
        engine._project_acceptance(lead, "   ", tmp_path, "", [], {}, "t", "", None, None)
    )
    assert accepted is True
