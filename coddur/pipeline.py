from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, Field

from coddur.config import ROOT_DIR

DEFAULT_AGENTS_PATH = ROOT_DIR / "config" / "default_agents.yaml"

BudgetTier = Literal["free_local", "expensive_escalation"]
ProviderKind = Literal["lmstudio", "openai_compatible"]


class AgentStage(BaseModel):
    role: str
    label: str
    enabled: bool = True
    provider: ProviderKind = "lmstudio"
    model: str
    editor_model: Optional[str] = None
    weak_model: Optional[str] = None
    api_base: Optional[str] = None
    api_key_env: Optional[str] = None
    budget_tier: BudgetTier = "free_local"
    max_calls_per_run: int = 10
    escalate_after_failures: int = 3
    system_prompt: str = ""


class ProjectConfig(BaseModel):
    id: str = ""
    name: str
    repo_url: str = ""
    branch: str = "main"
    workspace: str = ""
    test_cmd: str = "pytest -q"
    target_host: str = "local"  # "local" veya "windows_5060"
    max_fix_cycles: int = 4
    pipeline: List[AgentStage] = Field(default_factory=list)


def load_default_pipeline(path: Path = DEFAULT_AGENTS_PATH) -> List[AgentStage]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = raw.get("default_pipeline", [])
    return [AgentStage.model_validate(item) for item in items]


def merge_pipeline_with_defaults(
    custom_stages: Optional[List[Dict]] = None,
    defaults: Optional[List[AgentStage]] = None,
) -> List[AgentStage]:
    """Projeye özel ajan/prompt verilmezse varsayılanı kullanır; verilenleri üstüne yazar."""
    base = [s.model_copy(deep=True) for s in (defaults or load_default_pipeline())]
    if not custom_stages:
        return base

    by_role = {s.role: s for s in base}
    merged: List[AgentStage] = []
    seen = set()

    for item in custom_stages:
        role = item.get("role", "")
        if role in by_role:
            base_data = by_role[role].model_dump()
            for k, v in item.items():
                if v is not None and (k != "system_prompt" or str(v).strip() != ""):
                    base_data[k] = v
            merged.append(AgentStage.model_validate(base_data))
            seen.add(role)
        else:
            merged.append(AgentStage.model_validate(item))
            seen.add(role)

    for stage in base:
        if stage.role not in seen:
            merged.append(stage)
    return merged
