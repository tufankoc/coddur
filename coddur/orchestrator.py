from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

from coddur.config import CoddurConfig, DEFAULT_METADATA_PATH, ModelProfile
from coddur.lmstudio import LMStudioBridge
from coddur.providers import ProviderError, resolve_provider
from coddur.store import TaskStore

LogCallback = Callable[[str], Awaitable[None]]


def _openai_model_name(model_id: str) -> str:
    return model_id if model_id.startswith("openai/") else f"openai/{model_id}"


def build_aider_command(
    goal: str,
    profile: ModelProfile,
    test_cmd: str = "",
    metadata_file: Path | None = None,
    aider_bin: str = "aider",
    api_base: str | None = None,
    files: List[str] | None = None,
) -> List[str]:
    """Verilen hedef ve model profili için tam Aider CLI komutunu üretir."""
    meta_path = metadata_file or DEFAULT_METADATA_PATH
    cmd: List[str] = [
        aider_bin,
        "--yes-always",
        "--no-check-update",
        "--no-analytics",
        "--no-show-model-warnings",
        "--auto-commits",
        "--model-metadata-file",
        str(meta_path),
    ]

    # litellm `OPENAI_API_BASE` ortam değişkenini tek başına dikkate almıyor;
    # OpenAI uyumlu bulut uç noktaları için açıkça geçilmesi gerekir.
    if api_base:
        cmd.extend(["--openai-api-base", api_base.rstrip("/")])

    if profile.architect_mode:
        cmd.extend(
            [
                "--architect",
                "--model",
                _openai_model_name(profile.architect_model),
                "--editor-model",
                _openai_model_name(profile.editor_model),
            ]
        )
    else:
        cmd.extend(["--model", _openai_model_name(profile.editor_model)])

    if profile.weak_model:
        cmd.extend(["--weak-model", _openai_model_name(profile.weak_model)])

    if test_cmd.strip():
        cmd.extend(["--auto-test", "--test-cmd", test_cmd.strip()])

    # Aider yalnızca sohbete eklenen dosyaları düzenleyebilir; dosya listesi
    # verilmezse model hiçbir şey değiştirmeden yanıt üretebiliyordu.
    if files:
        cmd.extend([f for f in files if f])

    cmd.extend(["--message", goal])
    return cmd


def build_aider_env(
    config: CoddurConfig,
    base_url: str | None = None,
    api_key: str | None = None,
) -> Dict[str, str]:
    """Aider için OpenAI-uyumlu endpoint ortam değişkenleri.

    `base_url` / `api_key` verilmezse LM Studio (yerel 5060) kullanılır; bulut
    sağlayıcıları (NVIDIA NIM vb.) için açıkça geçilir.
    """
    env = os.environ.copy()
    env["OPENAI_API_BASE"] = (base_url or config.lmstudio.base_url).rstrip("/")
    # Yeni OpenAI SDK / litellm sürümleri OPENAI_BASE_URL adını kullanıyor.
    env["OPENAI_BASE_URL"] = env["OPENAI_API_BASE"]
    env["OPENAI_API_KEY"] = api_key or config.lmstudio.api_key
    env["AIDER_ANALYTICS"] = "false"
    return env


def build_external_advisor_packet(goal: str, recent_logs: List[str], workspace: str) -> str:
    """İhtiyaç halinde DeepSeek / Qwen web arayüzüne tek tıkla kopyalanacak danışman paketi."""
    tail = "\n".join(recent_logs[-40:]) if recent_logs else "(henüz log yok)"
    return (
        "### CODDUR DIŞ DANIŞMAN PAKETİ\n"
        f"**Çalışma Dizini:** `{workspace}`\n\n"
        f"**Ana Hedef:**\n{goal}\n\n"
        f"**Son Çıktı / Hata Özeti:**\n```text\n{tail}\n```\n\n"
        "**İstenen Çıktı:**\n"
        "1. Kök neden veya mimari darboğazı net teşhis et.\n"
        "2. Yerel kodlayıcı (Aider + Qwen2.5-Coder) için doğrudan uygulanabilir, adım adım talimat ver.\n"
    )


class CoddurOrchestrator:
    """Aider tabanlı hibrit orkestrasyon yöneticisi."""

    def __init__(self, config: CoddurConfig, store: TaskStore):
        self.config = config
        self.store = store
        self.lmstudio = LMStudioBridge(
            base_url=config.lmstudio.base_url,
            api_key=config.lmstudio.api_key,
        )
        self._running_procs: Dict[str, asyncio.subprocess.Process] = {}

    def is_aider_installed(self) -> Optional[str]:
        return shutil.which("aider")

    async def run_task(
        self,
        task_id: str,
        on_log: Optional[LogCallback] = None,
    ) -> int:
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"Görev bulunamadı: {task_id}")

        aider_bin = self.is_aider_installed()
        if not aider_bin:
            msg = "HATA: `aider` kurulu değil. Kurmak için: uv tool install --python 3.12 aider-chat"
            self.store.append_log(task_id, msg)
            self.store.update_status(task_id, "failed")
            if on_log:
                await on_log(msg)
            return 127

        profile = self.config.get_profile(task["profile"])
        workspace = Path(task["workspace"]).expanduser().resolve()
        workspace.mkdir(parents=True, exist_ok=True)

        try:
            provider = resolve_provider(self.config, profile.provider)
        except ProviderError as exc:
            msg = f"HATA: {exc}"
            self.store.append_log(task_id, msg)
            self.store.update_status(task_id, "failed")
            if on_log:
                await on_log(msg)
            return 1

        # Çalışma dizini git reposu değilse güvenlik kemeri (rollback) için başlat
        if not (workspace / ".git").exists():
            init_proc = await asyncio.create_subprocess_exec(
                "git", "init", cwd=str(workspace)
            )
            await init_proc.wait()

        if provider.is_local and self.config.lmstudio.auto_vram_swap:
            ok, swap_msg = self.lmstudio.ensure_model_loaded(
                profile.architect_model, auto_swap=True
            )
            self.store.append_log(task_id, swap_msg)
            if on_log:
                await on_log(swap_msg)
            if not ok:
                self.store.update_status(task_id, "failed")
                return 1

        cmd = build_aider_command(
            goal=task["goal"],
            profile=profile,
            test_cmd=task["test_cmd"],
            aider_bin=aider_bin,
            api_base=provider.base_url,
        )
        env = build_aider_env(self.config, base_url=provider.base_url, api_key=provider.api_key)

        self.store.update_status(task_id, "running")
        start_msg = f"Başlatıldı [{task['profile']} • {provider.label}]: {' '.join(cmd[:-1])} <goal>"
        self.store.append_log(task_id, start_msg)
        if on_log:
            await on_log(start_msg)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workspace),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._running_procs[task_id] = proc

        try:
            assert proc.stdout is not None
            async for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    self.store.append_log(task_id, line)
                    if on_log:
                        await on_log(line)
            code = await proc.wait()
            self.store.update_status(task_id, "completed" if code == 0 else "failed")
            return code
        finally:
            self._running_procs.pop(task_id, None)

    async def stop_task(self, task_id: str) -> bool:
        proc = self._running_procs.get(task_id)
        if not proc:
            return False
        proc.terminate()
        self.store.update_status(task_id, "stopped")
        self.store.append_log(task_id, "Görev kullanıcı tarafından durduruldu.")
        return True
