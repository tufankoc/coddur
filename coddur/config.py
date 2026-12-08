from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Literal

import yaml
from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "config" / "profiles.yaml"
DEFAULT_METADATA_PATH = ROOT_DIR / ".aider.model.metadata.json"
DEFAULT_DATA_DIR = ROOT_DIR / "data"
DEFAULT_WORKSPACES_DIR = ROOT_DIR / "workspaces"


class LMStudioSettings(BaseModel):
    base_url: str = "http://127.0.0.1:1234/v1"
    api_key: str = "lm-studio"
    auto_vram_swap: bool = False


class ProviderSettings(BaseModel):
    """OpenAI uyumlu bir model sağlayıcısı (yerel LM Studio, NVIDIA NIM, ...)."""

    label: str = ""
    base_url: str = ""
    api_key: str = ""
    api_key_env: str | None = None
    kind: Literal["local", "cloud"] = "cloud"
    free: bool = True
    default_model: str = ""
    max_rpm: int = 40
    context_window: int = 32768
    max_output_tokens: int = 8192
    fallback: str | None = None


class ModelProfile(BaseModel):
    label: str
    description: str = ""
    architect_mode: bool = True
    architect_model: str
    editor_model: str
    weak_model: str
    max_iterations: int = 5
    provider: str = "lmstudio"


class CoddurConfig(BaseModel):
    default_profile: str = "gemma_12b_coder"
    lmstudio: LMStudioSettings = Field(default_factory=LMStudioSettings)
    providers: Dict[str, ProviderSettings] = Field(default_factory=dict)
    profiles: Dict[str, ModelProfile] = Field(default_factory=dict)

    def get_profile(self, name: str | None = None) -> ModelProfile:
        key = name or self.default_profile
        if key not in self.profiles:
            raise KeyError(f"Bilinmeyen profil: {key}. Mevcut profiller: {list(self.profiles)}")
        return self.profiles[key]


def load_config(path: Path | None = None) -> CoddurConfig:
    cfg_path = path or Path(os.environ.get("CODDUR_CONFIG", str(DEFAULT_CONFIG_PATH)))
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cfg = CoddurConfig.model_validate(raw)

    # Ortam değişkeni önceliği (Mac -> Windows LAN veya özel port yönlendirmesi için)
    env_url = os.environ.get("LMSTUDIO_URL") or os.environ.get("OPENAI_API_BASE")
    if env_url:
        cfg.lmstudio.base_url = env_url.rstrip("/")
    env_key = os.environ.get("LMSTUDIO_API_KEY")
    if env_key:
        cfg.lmstudio.api_key = env_key
    return cfg
