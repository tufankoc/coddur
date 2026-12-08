from __future__ import annotations

"""Minimal MCP (Model Context Protocol) stdio istemcisi.

Coddur ajanlarının güncel yazılım bilgisine erişmesi için kullanılır:
`config/mcp_servers.yaml` içinde tanımlı bir MCP sunucusunu (varsayılan:
Context7) başlatır, `tools/list` ve `tools/call` isteklerini JSON-RPC ile yürütür.

Kendi MCP sunucunuzu eklemek için YAML'a `command` + `args` yazmanız yeterli.
"""

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from coddur.config import ROOT_DIR

MCP_CONFIG_PATH = ROOT_DIR / "config" / "mcp_servers.yaml"


class MCPError(RuntimeError):
    """MCP sunucusu hata döndürdü veya bağlantı kurulamadı."""


def load_mcp_servers(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    cfg_path = path or MCP_CONFIG_PATH
    if not cfg_path.exists():
        return {}
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    servers = raw.get("mcp_servers") or {}
    return servers if isinstance(servers, dict) else {}


def _spawn_args(cmd: List[str]) -> List[str]:
    if os.name == "nt" and cmd:
        first = cmd[0].lower()
        if first in ("npx", "npm", "yarn", "pnpm", "uvx") or first.endswith((".cmd", ".bat")):
            return ["cmd.exe", "/c", *cmd]
    return cmd


class MCPStdioClient:
    """Tek bir stdio MCP sunucusuyla JSON-RPC konuşan hafif istemci."""

    def __init__(
        self,
        command: str,
        args: Optional[List[str]] = None,
        *,
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[Path] = None,
        timeout: float = 90.0,
    ) -> None:
        self.command = command
        self.args = args or []
        self.env = {**os.environ, **(env or {})}
        self.cwd = str(cwd) if cwd else None
        self.timeout = timeout
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._pending: Dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._stderr_lines: List[str] = []

    # --- yaşam döngüsü ---
    async def __aenter__(self) -> "MCPStdioClient":
        args = _spawn_args([self.command, *self.args])
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env,
            cwd=self.cwd,
            limit=8 * 1024 * 1024,  # doküman yanıtları 64 KiB'i kolayca aşar
        )
        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            await self._request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "coddur", "version": "0.6"},
                },
                timeout=max(self.timeout, 120.0),
            )
            await self._notify("notifications/initialized")
        except Exception:
            # Başlatma başarısızsa alt süreci sızdırma.
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._proc.kill()
        for task in (self._reader_task, self._stderr_task):
            if task:
                task.cancel()

    # --- I/O ---
    async def _send(self, payload: Dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            raise MCPError("MCP sunucusu başlatılmadı.")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()

    async def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def _request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
            )
            message = await asyncio.wait_for(future, timeout or self.timeout)
        finally:
            self._pending.pop(request_id, None)
        if "error" in message:
            raise MCPError(f"{method}: {message['error']}")
        return message.get("result") or {}

    async def _read_loop(self) -> None:
        assert self._proc and self._proc.stdout
        while True:
            try:
                line = await self._proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                continue
            if not line:
                return
            try:
                message = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and "id" in message:
                future = self._pending.get(message["id"])
                if future and not future.done():
                    future.set_result(message)

    async def _drain_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        while True:
            line = await self._proc.stderr.readline()
            if not line:
                return
            self._stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())
            if len(self._stderr_lines) > 50:
                self._stderr_lines = self._stderr_lines[-50:]

    # --- MCP araçları ---
    async def list_tools(self) -> List[Dict[str, Any]]:
        result = await self._request("tools/list", {})
        tools = result.get("tools") or []
        return tools if isinstance(tools, list) else []

    async def call_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
        timeout: Optional[float] = None,
    ) -> str:
        result = await self._request(
            "tools/call", {"name": name, "arguments": arguments}, timeout=timeout
        )
        text = _extract_text(result)
        if result.get("isError"):
            raise MCPError(f"{name} aracı hata verdi: {text[:300]}")
        return text


def _extract_text(result: Dict[str, Any]) -> str:
    content = result.get("content") or []
    if isinstance(content, str):
        return content
    parts: List[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
    return "\n".join(p for p in parts if p)


async def gather_library_docs(
    queries: List[Tuple[str, str]],
    *,
    server_name: str = "context7",
    per_library_chars: int = 5000,
    total_chars: int = 12000,
) -> str:
    """Birden çok kütüphane için güncel dokümanı tek MCP oturumunda toplar.

    Hata durumunda boş string döner; zincir asla doküman yüzünden durmaz.
    """
    if not queries:
        return ""
    cfg = load_mcp_servers().get(server_name) or {}
    if not cfg or cfg.get("enabled", True) is False:
        return ""
    command = cfg.get("command")
    if not command:
        return ""
    timeout = float(cfg.get("timeout") or 90.0)

    try:
        async with MCPStdioClient(
            str(command), [str(a) for a in (cfg.get("args") or [])], timeout=timeout
        ) as client:
            tools = await client.list_tools()
            names = [str(t.get("name") or "") for t in tools if t.get("name")]
            resolve_name = next((n for n in names if "resolve" in n.lower()), None)
            docs_name = next(
                (n for n in names if "docs" in n.lower() or "query" in n.lower()), None
            )
            if not resolve_name or not docs_name:
                return ""

            sections: List[str] = []
            for library, topic in queries:
                topic = (topic or library).strip()[:400]
                try:
                    resolved = await client.call_tool(
                        resolve_name, {"libraryName": library, "query": topic}, timeout=timeout
                    )
                except MCPError:
                    continue
                ids = re.findall(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?", resolved)
                if not ids:
                    continue
                library_id = ids[0]
                try:
                    docs = await client.call_tool(
                        docs_name, {"libraryId": library_id, "query": topic}, timeout=timeout
                    )
                except MCPError:
                    continue
                if docs.strip():
                    sections.append(f"### {library} ({library_id})\n{docs[:per_library_chars]}")
            return "\n\n".join(sections)[:total_chars]
    except Exception:
        return ""
