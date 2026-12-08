from __future__ import annotations

"""Çalışma dizinindeki uygulamayı arka planda başlatır ve URL bildirir.

- Node (vite/next/npm start), Python (FastAPI/uvicorn, Flask, Streamlit) ve
  statik site (index.html) otomatik algılanır.
- Süreç, görev sonunda ölmesin diye yeni oturum/process grubunda başlatılır;
  çıktısı `.coddur/app.log`, durumu `.coddur/app.json` içinde tutulur.
- Aynı çalışma dizini için ikinci kez başlatılmaz (idempotent).
"""

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

STATE_DIR_NAME = ".coddur"
STATE_FILE_NAME = "app.json"
LOG_FILE_NAME = "app.log"


@dataclass
class RunningApp:
    workspace: Path
    command: List[str]
    port: int
    url: str
    proc: asyncio.subprocess.Process
    log_handle: Any = field(repr=False, default=None)


_ACTIVE: Dict[str, RunningApp] = {}
_REAPERS: set[asyncio.Task] = set()


# --- Yardımcılar ---


def _state_path(workspace: Path) -> Path:
    return workspace / STATE_DIR_NAME / STATE_FILE_NAME


def _log_path(workspace: Path) -> Path:
    return workspace / STATE_DIR_NAME / LOG_FILE_NAME


def lan_ip() -> str:
    """Ağ arayüzünün LAN IP'sini döndürür (paket göndermeden); olmazsa 127.0.0.1."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except Exception:
        return "127.0.0.1"


def find_free_port(preferred: int, tries: int = 20) -> int:
    for port in range(preferred, preferred + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    return preferred


def _npm() -> str:
    return "npm"


def _spawn_args(cmd: List[str]) -> List[str]:
    if os.name == "nt" and cmd and cmd[0].lower() in ("npm", "npx", "yarn", "pnpm"):
        return ["cmd.exe", "/c", *cmd]
    return cmd


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                timeout=8,
            ).stdout
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_state(workspace: Path) -> Dict[str, Any]:
    try:
        return json.loads(_state_path(workspace).read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _write_state(workspace: Path, data: Dict[str, Any]) -> None:
    path = _state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _clear_state(workspace: Path) -> None:
    try:
        _state_path(workspace).unlink()
    except FileNotFoundError:
        pass


def _python_exe(workspace: Path) -> str:
    """Projenin kendi venv'i varsa onu, yoksa Coddur'un Python'ını kullan."""
    for candidate in (
        workspace / ".venv" / "Scripts" / "python.exe",
        workspace / ".venv" / "bin" / "python",
    ):
        if candidate.exists():
            return str(candidate)
    if (workspace / "pyproject.toml").exists():
        return "uv run python"
    return sys.executable


# --- Uygulama algılama ---


def detect_app(workspace: Path) -> Optional[Dict[str, Any]]:
    """Çalıştırılabilir uygulamayı ve tahmini portu algılar."""
    pkg_path = workspace / "package.json"
    if pkg_path.exists():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace")) or {}
        except Exception:
            pkg = {}
        scripts = pkg.get("scripts") or {}
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        if "dev" in scripts:
            cmd = [_npm(), "run", "dev"]
            port = 5173 if "vite" in deps else 3000
            if "vite" in deps:
                cmd += ["--", "--host", "0.0.0.0", "--port", str(port)]
            return {"command": cmd, "port": port, "port_index": len(cmd) - 1 if "vite" in deps else None,
                    "label": "node", "needs_install": True}
        if "start" in scripts:
            return {"command": [_npm(), "start"], "port": 3000, "port_index": None,
                    "label": "node", "needs_install": True}
        if "preview" in scripts:
            return {"command": [_npm(), "run", "preview"], "port": 4173, "port_index": None,
                    "label": "node", "needs_install": True}

    python = _python_exe(workspace)
    py_cmd = python.split() if python.startswith("uv ") else [python]
    for pyfile in ("main.py", "app.py", "server.py"):
        path = workspace / pyfile
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        module = pyfile[:-3]
        if "FastAPI(" in text or "from fastapi" in text:
            app_var = "app" if re.search(r"^\s*app\s*=", text, re.M) else "application"
            cmd = [*py_cmd, "-m", "uvicorn", f"{module}:{app_var}", "--host", "0.0.0.0", "--port", "8000"]
            return {"command": cmd, "port": 8000, "port_index": len(cmd) - 1, "label": "fastapi"}
        if "streamlit" in text.lower():
            cmd = [*py_cmd, "-m", "streamlit", "run", pyfile, "--server.port", "8501", "--server.address", "0.0.0.0"]
            return {"command": cmd, "port": 8501, "port_index": len(cmd) - 3, "label": "streamlit"}
        return {"command": [*py_cmd, pyfile], "port": 8000, "port_index": None, "label": "python"}

    if (workspace / "index.html").exists():
        cmd = [sys.executable, "-m", "http.server", "8080", "--bind", "0.0.0.0", "--directory", str(workspace)]
        return {"command": cmd, "port": 8080, "port_index": 3, "label": "static"}

    return None


# --- Durum / başlat / durdur ---


def get_app_status(workspace: Path) -> Dict[str, Any]:
    workspace = workspace.expanduser().resolve()
    running = _ACTIVE.get(str(workspace))
    if running and running.proc.returncode is None:
        return {
            "running": True,
            "url": running.url,
            "port": running.port,
            "pid": running.proc.pid,
            "command": running.command,
            "source": "memory",
        }
    state = _read_state(workspace)
    if state and _pid_alive(int(state.get("pid") or 0)):
        return {**state, "running": True, "source": "state"}
    if state:
        _clear_state(workspace)
    return {"running": False}


async def _wait_port(port: int, proc: asyncio.subprocess.Process, timeout: float = 25.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.returncode is not None:
            return False
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except OSError:
            await asyncio.sleep(0.4)
    return False


async def _reap(key: str, proc: asyncio.subprocess.Process) -> None:
    try:
        await proc.wait()
    finally:
        _ACTIVE.pop(key, None)


async def start_app(workspace: Path) -> Optional[Dict[str, Any]]:
    """Uygulamayı başlatır; başlatılacak bir şey yoksa None döner."""
    workspace = workspace.expanduser().resolve()
    key = str(workspace)

    existing = get_app_status(workspace)
    if existing.get("running"):
        return existing

    spec = detect_app(workspace)
    if not spec:
        return None

    port = find_free_port(int(spec["port"]))
    cmd = list(spec["command"])
    if spec.get("port_index") is not None and port != spec["port"]:
        cmd[int(spec["port_index"])] = str(port)

    log_path = _log_path(workspace)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = open(log_path, "ab")
    log_handle.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} başlatılıyor: {' '.join(cmd)} ===\n".encode())
    log_handle.flush()

    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    if spec.get("needs_install") and not (workspace / "node_modules").exists():
        log_handle.write(b"=== node_modules yok: npm install calisiyor ===\n")
        log_handle.flush()
        install = await asyncio.create_subprocess_exec(
            *_spawn_args([_npm(), "install"]),
            cwd=str(workspace),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log_handle,
            stderr=asyncio.subprocess.STDOUT,
            **kwargs,
        )
        try:
            await asyncio.wait_for(install.wait(), timeout=600)
        except asyncio.TimeoutError:
            install.kill()
            log_handle.close()
            raise RuntimeError("npm install 10 dakikada bitmedi; .coddur/app.log dosyasına bakın.")

    proc = await asyncio.create_subprocess_exec(
        *_spawn_args(cmd),
        cwd=str(workspace),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=log_handle,
        stderr=asyncio.subprocess.STDOUT,
        **kwargs,
    )

    ready = await _wait_port(port, proc, timeout=30 if spec["label"] != "node" else 60)
    if not ready:
        _kill_tree(proc.pid, proc)
        log_handle.close()
        tail = ""
        try:
            tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-8:])
        except Exception:
            pass
        raise RuntimeError(f"Uygulama {port} portunda açılmadı. Log:\n{tail or log_path}")

    url = f"http://{lan_ip()}:{port}"
    running = RunningApp(workspace=workspace, command=cmd, port=port, url=url, proc=proc, log_handle=log_handle)
    _ACTIVE[key] = running
    reaper = asyncio.create_task(_reap(key, proc))
    _REAPERS.add(reaper)
    reaper.add_done_callback(_REAPERS.discard)

    state = {
        "running": True,
        "url": url,
        "port": port,
        "pid": proc.pid,
        "command": cmd,
        "label": spec["label"],
        "log": str(log_path),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _write_state(workspace, state)
    return state


def _kill_tree(pid: int, proc: Optional[asyncio.subprocess.Process] = None) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=15,
            )
        except Exception:
            pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
        return
    except Exception:
        pass
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def run_hint(workspace: Path) -> str:
    """Otomatik başlatılamayan projeler (mobil vb.) için elle çalıştırma önerisi."""
    workspace = workspace.expanduser().resolve()
    if (workspace / "pubspec.yaml").exists():
        return "Flutter: `flutter run` (cihaz/emülatör) veya `flutter run -d chrome`."
    if (
        (workspace / "gradlew.bat").exists()
        or (workspace / "gradlew").exists()
        or (workspace / "build.gradle").exists()
    ):
        return "Android: emülatör/cihaz bağlayın, sonra `gradlew installDebug` (Windows: `gradlew.bat installDebug`)."
    if list(workspace.glob("*.xcodeproj")) or list(workspace.glob("*.xcworkspace")):
        return "iOS: Xcode + simülatör gerekir: `xcodebuild -scheme <şema> -destination 'platform=iOS Simulator' build`."
    return ""


async def stop_app(workspace: Path) -> Dict[str, Any]:
    workspace = workspace.expanduser().resolve()
    key = str(workspace)
    running = _ACTIVE.get(key)
    state = _read_state(workspace)
    pid = running.proc.pid if running else int(state.get("pid") or 0)

    if pid and _pid_alive(pid):
        _kill_tree(pid, running.proc if running else None)
        if running:
            try:
                await asyncio.wait_for(running.proc.wait(), timeout=12)
            except asyncio.TimeoutError:
                running.proc.kill()
    if running:
        _ACTIVE.pop(key, None)
        try:
            if running.log_handle:
                running.log_handle.close()
        except Exception:
            pass
    _clear_state(workspace)
    return {"stopped": bool(pid), "pid": pid}
