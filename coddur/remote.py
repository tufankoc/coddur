from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx


@dataclass
class RemoteNodeStatus:
    ssh_host: str
    reachable: bool
    lmstudio_online: bool
    coddur_online: bool
    coddur_url: str
    gpu_summary: str = ""
    error: Optional[str] = None


class WindowsNodeController:
    """Mac'ten aynı ağdaki Windows 5060 PC'yi kontrol eder ve gerektiğinde servisleri başlatır."""

    def __init__(
        self,
        ssh_host: Optional[str] = None,
        remote_ip: Optional[str] = None,
        coddur_port: int = 8420,
        remote_repo_dir: str = r"C:\Projects\coddur",
    ):
        self.ssh_host = (ssh_host or os.environ.get("WINDOWS_SSH_HOST") or "crawl@192.168.68.99").strip()
        inferred_ip = self.ssh_host.split("@")[-1]
        self.remote_ip = (remote_ip or os.environ.get("WINDOWS_IP") or inferred_ip).strip()
        self.coddur_port = coddur_port
        self.remote_repo_dir = remote_repo_dir
        self.coddur_url = f"http://{self.remote_ip}:{self.coddur_port}"

    def _ssh(self, remote_cmd: str, timeout: int = 8) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "ssh",
                "-o",
                "ConnectTimeout=4",
                "-o",
                "BatchMode=yes",
                self.ssh_host,
                remote_cmd,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def check_status(self) -> RemoteNodeStatus:
        """Salt-okunur durum denetimi: Windows'ta kendi üzerindeysek SSH atmadan yerel durumu döner."""
        if os.name == "nt":
            lm_ok = False
            gpu_line = ""
            try:
                with httpx.Client(timeout=2.0) as client:
                    lm_ok = client.get("http://127.0.0.1:1234/v1/models").status_code == 200
            except Exception:
                lm_ok = False
            try:
                nv = subprocess.run(
                    ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader"],
                    capture_output=True,
                    text=True,
                    timeout=4,
                )
                if nv.returncode == 0 and nv.stdout.strip():
                    gpu_line = nv.stdout.strip().splitlines()[0]
            except Exception:
                pass
            return RemoteNodeStatus(
                ssh_host="local-windows",
                reachable=True,
                lmstudio_online=lm_ok,
                coddur_online=True,
                coddur_url=f"http://127.0.0.1:{self.coddur_port}",
                gpu_summary=gpu_line,
            )

        coddur_ok = False
        try:
            with httpx.Client(timeout=2.5) as client:
                r = client.get(f"{self.coddur_url}/api/health")
                coddur_ok = r.status_code == 200
        except Exception:
            coddur_ok = False

        try:
            probe = self._ssh(
                "nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader "
                "& echo ===LM=== & curl -s --max-time 2 http://127.0.0.1:1234/v1/models",
                timeout=8,
            )
        except Exception as exc:
            return RemoteNodeStatus(
                ssh_host=self.ssh_host,
                reachable=False,
                lmstudio_online=False,
                coddur_online=coddur_ok,
                coddur_url=self.coddur_url,
                error=str(exc),
            )

        if probe.returncode != 0 and "===LM===" not in probe.stdout:
            return RemoteNodeStatus(
                ssh_host=self.ssh_host,
                reachable=False,
                lmstudio_online=False,
                coddur_online=coddur_ok,
                coddur_url=self.coddur_url,
                error=probe.stderr.strip() or "SSH erişilemedi",
            )

        parts = probe.stdout.split("===LM===")
        gpu_line = parts[0].strip().splitlines()[0] if parts and parts[0].strip() else ""
        lm_body = parts[1].strip() if len(parts) > 1 else ""
        lm_ok = '"data"' in lm_body

        return RemoteNodeStatus(
            ssh_host=self.ssh_host,
            reachable=True,
            lmstudio_online=lm_ok,
            coddur_online=coddur_ok,
            coddur_url=self.coddur_url,
            gpu_summary=gpu_line,
        )

    def ensure_services_running(
        self,
        start_lmstudio: bool = True,
        start_coddur: bool = True,
    ) -> Dict[str, Any]:
        """PC açıksa kapalı olan LM Studio ve/veya Coddur sunucusunu arka planda başlatır."""
        status = self.check_status()
        if not status.reachable:
            return {"ok": False, "message": f"Windows PC ({self.ssh_host}) erişilemiyor.", "status": status.__dict__}

        actions: list[str] = []
        if start_lmstudio and not status.lmstudio_online:
            self._ssh(
                r'if exist "%USERPROFILE%\.lmstudio\bin\lms.exe" ("%USERPROFILE%\.lmstudio\bin\lms.exe" server start) else (lms server start)',
                timeout=20,
            )
            actions.append("LM Studio sunucusu başlatıldı")

        if start_coddur and not status.coddur_online:
            # Windows OpenSSH oturumu kapanınca ölmemesi için Task Scheduler üzerinden başlat
            bat_path = rf"{self.remote_repo_dir}\scripts\start_windows.bat"
            sched_cmd = (
                f'schtasks /Create /F /TN "CoddurServer" /SC ONCE /ST 00:00 '
                f'/TR "cmd.exe /c \\"{bat_path}\\"" >nul 2>&1 & '
                f'schtasks /Run /TN "CoddurServer"'
            )
            self._ssh(sched_cmd, timeout=15)
            actions.append("Windows Coddur sunucusu Task Scheduler ile başlatıldı")

        if not actions:
            actions.append("Tüm servisler zaten çalışıyor")

        return {
            "ok": True,
            "actions": actions,
            "coddur_url": self.coddur_url,
        }

    def forward_task(self, endpoint: str, payload: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{self.coddur_url}{endpoint}", json=payload)
            resp.raise_for_status()
            return resp.json()
