from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from typing import List

import httpx


@dataclass
class LMStudioStatus:
    online: bool
    base_url: str
    models: List[str]
    lms_cli_available: bool
    error: str | None = None


class LMStudioBridge:
    """LM Studio OpenAI API ve `lms` CLI köprüsü.

    Not: Varsayılan olarak VRAM'de çalışan diğer işlere (örn. reels worker)
    dokunmaz; `auto_vram_swap=True` verilmedikçe `lms unload/load` çağırmaz.
    """

    def __init__(self, base_url: str = "http://127.0.0.1:1234/v1", api_key: str = "lm-studio"):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def check_status(self, timeout: float = 3.0) -> LMStudioStatus:
        lms_ok = shutil.which("lms") is not None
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

    def ensure_model_loaded(self, model_id: str, auto_swap: bool = False) -> tuple[bool, str]:
        """`auto_swap=True` ise 8 GB VRAM için önceki modeli boşaltıp isteneni yükler."""
        if not auto_swap:
            return True, "auto_vram_swap kapalı — mevcut LM Studio oturumu korunuyor."
        if shutil.which("lms") is None:
            return False, "`lms` CLI bulunamadı; LM Studio modeli elle yüklenmeli."

        unload = subprocess.run(["lms", "unload", "--all"], capture_output=True, text=True)
        if unload.returncode != 0:
            return False, f"lms unload hatası: {unload.stderr.strip()}"

        load = subprocess.run(["lms", "load", model_id, "--yes"], capture_output=True, text=True)
        if load.returncode != 0:
            return False, f"lms load hatası ({model_id}): {load.stderr.strip()}"
        return True, f"Model VRAM'e yüklendi: {model_id}"
