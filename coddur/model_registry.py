from __future__ import annotations

"""Model kaydı: `config/models.yaml` üzerinden yetenek bazlı model seçimi.

"Ana model" kavramı yerine her model yetenekleriyle tanımlanır. Pipeline bir rol
için model isterken (ör. `reasoning`, `code`, `tts`) buradan en uygun adayı
seçebilir; donanım sınırı `max_vram_gb` ile verilir.
"""

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from coddur.config import ROOT_DIR

MODELS_CONFIG_PATH = ROOT_DIR / "config" / "models.yaml"

_SPEED_RANK = {"very_fast": 4, "fast": 3, "medium": 2, "slow": 1, "very_slow": 0}


@lru_cache(maxsize=4)
def _load(path_str: str) -> List[Dict[str, Any]]:
    path = Path(path_str)
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    models = raw.get("models") or []
    return [m for m in models if isinstance(m, dict)]


def load_models(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    return list(_load(str(path or MODELS_CONFIG_PATH)))


def models_with(capability: str, path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Bir yeteneği destekleyen modeller, kalite ve hız sırasına göre."""
    wanted = capability.strip().lower()
    found = [
        m
        for m in load_models(path)
        if wanted in [str(c).lower() for c in (m.get("capabilities") or [])]
    ]
    return sorted(
        found,
        key=lambda m: (
            -float(m.get("quality") or 0),
            -_SPEED_RANK.get(str(m.get("speed_class") or ""), 0),
        ),
    )


def best_model(
    capability: str,
    *,
    max_vram_gb: Optional[float] = None,
    role: Optional[str] = None,
    path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Yetenek (+ isteğe bağlı VRAM sınırı ve rol) için en iyi kayıtlı model."""
    for model in models_with(capability, path):
        if max_vram_gb is not None and float(model.get("vram_gb") or 0) > max_vram_gb:
            continue
        if role and role not in [str(r) for r in (model.get("roles") or [])]:
            continue
        return model
    return None


def get_model(model_id: str, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    wanted = (model_id or "").strip().lower()
    return next((m for m in load_models(path) if str(m.get("id", "")).lower() == wanted), None)
