from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx


def _find_lms_bin() -> Optional[str]:
    direct = shutil.which("lms")
    if direct:
        return direct
    win_default = Path(os.environ.get("USERPROFILE", "")) / ".lmstudio" / "bin" / "lms.exe"
    if win_default.exists():
        return str(win_default)
    return None


@dataclass
class LMStudioStatus:
    online: bool
    base_url: str
    models: List[str]
    lms_cli_available: bool
    error: str | None = None


class LMStudioBridge:
    """LM Studio OpenAI API, `lms` CLI ve `nvidia-smi` GPU telemetri köprüsü."""

    def __init__(self, base_url: str = "http://127.0.0.1:1234/v1", api_key: str = "lm-studio"):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def check_status(self, timeout: float = 3.0) -> LMStudioStatus:
        lms_ok = _find_lms_bin() is not None
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.get(
                    f"{self.base_url}/models",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
                resp.raise_for_status()
                payload = resp.json()
                models = [item["id"] for item in payload.get("data", []) if "id" in item]
                return LMStudioStatus(
                    online=True,
                    base_url=self.base_url,
                    models=models,
                    lms_cli_available=lms_ok,
                )
        except Exception as exc:
            return LMStudioStatus(
                online=False,
                base_url=self.base_url,
                models=[],
                lms_cli_available=lms_ok,
                error=str(exc),
            )

    def get_gpu_telemetry(self) -> Dict[str, Any]:
        if not shutil.which("nvidia-smi"):
            return {"available": False}
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"available": False}
        parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
        if len(parts) < 5:
            return {"available": False}
        used = int(float(parts[1]))
        total = int(float(parts[2]))
        return {
            "available": True,
            "name": parts[0],
            "vram_used_mib": used,
            "vram_total_mib": total,
            "vram_pct": round((used / total) * 100, 1) if total else 0.0,
            "gpu_util_pct": int(float(parts[3])),
            "temp_c": int(float(parts[4])),
        }

    def get_detailed_inventory(self) -> Dict[str, Any]:
        """Diskteki tüm modeller, şu an VRAM'de yüklü olanlar ve canlı GPU metrikleri."""
        st = self.check_status()
        gpu = self.get_gpu_telemetry()
        lms_bin = _find_lms_bin()

        loaded_ids: set[str] = set()
        detailed_models: List[Dict[str, Any]] = []

        if lms_bin:
            ps = subprocess.run([lms_bin, "ps", "--json"], capture_output=True, text=True, timeout=8)
            if ps.returncode == 0 and ps.stdout.strip():
                try:
                    for item in json.loads(ps.stdout):
                        for k in ("identifier", "modelKey", "path"):
                            if item.get(k):
                                loaded_ids.add(str(item[k]))
                except Exception:
                    pass

            ls_res = subprocess.run([lms_bin, "ls", "--json"], capture_output=True, text=True, timeout=10)
            if ls_res.returncode == 0 and ls_res.stdout.strip():
                try:
                    for item in json.loads(ls_res.stdout):
                        mid = str(item.get("modelKey") or item.get("path") or "")
                        if not mid:
                            continue
                        size_bytes = int(item.get("sizeBytes") or 0)
                        detailed_models.append(
                            {
                                "id": mid,
                                "type": item.get("type", "llm"),
                                "architecture": item.get("architecture", ""),
                                "params": item.get("paramsString", ""),
                                "size_gb": round(size_bytes / (1024**3), 2) if size_bytes else 0.0,
                                "loaded": mid in loaded_ids or any(mid in x for x in loaded_ids),
                            }
                        )
                except Exception:
                    pass

        if not detailed_models and st.models:
            detailed_models = [
                {"id": m, "type": "llm", "architecture": "", "params": "", "size_gb": 0.0, "loaded": m in loaded_ids}
                for m in st.models
            ]

        return {
            "online": st.online,
            "base_url": st.base_url,
            "lms_cli_available": lms_bin is not None,
            "gpu": gpu,
            "models": detailed_models,
            "loaded_count": sum(1 for m in detailed_models if m["loaded"]),
            "error": st.error,
        }

    def load_model(self, model_id: str) -> tuple[bool, str]:
        lms_bin = _find_lms_bin()
        if not lms_bin:
            return False, "`lms` CLI bulunamadı."
        proc = subprocess.run([lms_bin, "load", model_id, "--yes"], capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            return False, f"Yükleme hatası ({model_id}): {proc.stderr.strip() or proc.stdout.strip()}"
        return True, f"Model VRAM'e yüklendi: {model_id}"

    def unload_model(self, model_id: Optional[str] = None) -> tuple[bool, str]:
        lms_bin = _find_lms_bin()
        if not lms_bin:
            return False, "`lms` CLI bulunamadı."
        args = [lms_bin, "unload", model_id] if model_id else [lms_bin, "unload", "--all"]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            return False, f"Boşaltma hatası: {proc.stderr.strip() or proc.stdout.strip()}"
        return True, f"Model boşaltıldı: {model_id or 'TÜMÜ'}"

    def ensure_model_loaded(self, model_id: str, auto_swap: bool = False) -> tuple[bool, str]:
        if not auto_swap:
            return True, "auto_vram_swap kapalı — mevcut LM Studio oturumu korunuyor."
        # Zaten VRAM'de yüklüyse gereksiz unload/load yapma
        inv = self.get_detailed_inventory()
        loaded_models = [m["id"] for m in inv.get("models", []) if m.get("loaded")]
        if any(model_id == m or model_id in m for m in loaded_models):
            return True, f"Model zaten VRAM'de yüklü (swap atlandı): {model_id}"
        ok, msg = self.unload_model(None)
        if not ok:
            return False, msg
        return self.load_model(model_id)
