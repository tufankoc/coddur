from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, Field

from coddur.config import ROOT_DIR

DEFAULT_AGENTS_PATH = ROOT_DIR / "config" / "default_agents.yaml"
DEFAULT_PRESETS_PATH = ROOT_DIR / "config" / "pipeline_presets.yaml"

BudgetTier = Literal["free_local", "expensive_escalation"]
ProviderKind = Literal["lmstudio", "nvidia", "openai_compatible"]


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
    # Sağlayıcı çöktüğünde / kota dolduğunda düşülecek yedek ajan (ör. bulut -> yerel).
    fallback_provider: Optional[ProviderKind] = None
    fallback_model: Optional[str] = None
    max_tokens: Optional[int] = None
    # Nemotron vb. akıl yürütme modellerinde hızlı mod (chat_template_kwargs.thinking=false).
    disable_thinking: bool = False
    # Kod düzenleme motoru: auto = bulutta doğrudan API, yerelde Aider;
    # direct = her zaman doğrudan API (Aider gerekmez); aider = her zaman Aider.
    coder_engine: Literal["auto", "direct", "aider"] = "auto"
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


def load_presets(path: Path = DEFAULT_PRESETS_PATH) -> List[Dict]:
    """Hazır motor profilleri (tamamen yerel / NVIDIA bulut / hibrit)."""
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    presets: List[Dict] = []
    for key, item in (raw.get("presets") or {}).items():
        item = item or {}
        presets.append(
            {
                "id": key,
                "label": item.get("label", key),
                "description": item.get("description", ""),
                "target_host": item.get("target_host", "local"),
                "stages": item.get("stages") or {},
            }
        )
    return presets


def apply_preset(
    stages: List[AgentStage],
    preset_id: str,
    path: Path = DEFAULT_PRESETS_PATH,
) -> List[AgentStage]:
    """Profildeki sağlayıcı/model atamalarını mevcut ajan zincirine uygular."""
    preset = next((p for p in load_presets(path) if p["id"] == preset_id), None)
    if preset is None:
        raise KeyError(f"Bilinmeyen motor profili: {preset_id}")
    overrides: Dict = preset["stages"]
    result: List[AgentStage] = []
    for stage in stages:
        data = stage.model_dump()
        data.update(overrides.get(stage.role) or {})
        result.append(AgentStage.model_validate(data))
    return result
