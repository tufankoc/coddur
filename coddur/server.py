from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Dict, List, Set

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from coddur.config import (
    DEFAULT_DATA_DIR,
    DEFAULT_WORKSPACES_DIR,
    ROOT_DIR,
    load_config,
)
from coddur.orchestrator import CoddurOrchestrator, build_external_advisor_packet
from coddur.store import TaskStore
from coddur.updater import get_version_info, sync_from_github

WEB_DIR = ROOT_DIR / "web"


class CreateTaskRequest(BaseModel):
    goal: str = Field(..., min_length=3)
    profile: str | None = None
    workspace: str | None = None
    test_cmd: str = ""
    start_immediately: bool = False


def create_app() -> FastAPI:
    config = load_config()
    store = TaskStore(DEFAULT_DATA_DIR / "coddur.db")
    orchestrator = CoddurOrchestrator(config=config, store=store)
    ws_clients: Dict[str, Set[WebSocket]] = {}

    app = FastAPI(title="Coddur — 5060 Hibrit Orkestratör", version="0.1.0")
    app.state.config = config
    app.state.store = store
    app.state.orchestrator = orchestrator

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    async def broadcast(task_id: str, line: str) -> None:
        dead: List[WebSocket] = []
        for ws in ws_clients.get(task_id, set()):
            try:
                await ws.send_json({"task_id": task_id, "msg": line})
            except Exception:
                dead.append(ws)
        for ws in dead:
            ws_clients.get(task_id, set()).discard(ws)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/manifest.json")
    async def manifest() -> FileResponse:
        return FileResponse(WEB_DIR / "manifest.json")

    @app.get("/api/health")
    async def health() -> dict:
        lm_status = orchestrator.lmstudio.check_status()
        return {
            "ok": True,
            "version": get_version_info(),
            "aider_bin": orchestrator.is_aider_installed(),
            "default_profile": config.default_profile,
            "lmstudio": {
                "online": lm_status.online,
                "base_url": lm_status.base_url,
                "models_count": len(lm_status.models),
                "lms_cli_available": lm_status.lms_cli_available,
            },
        }

    @app.post("/api/system/update")
    async def system_update() -> dict:
        res = sync_from_github(sync_deps=True)
        return {
            "updated": res.updated,
            "offline": res.offline,
            "old_commit": res.old_commit,
            "new_commit": res.new_commit,
            "message": res.message,
        }

    @app.get("/api/profiles")
    async def list_profiles() -> dict:
        return {
            "default": config.default_profile,
            "profiles": {k: v.model_dump() for k, v in config.profiles.items()},
        }

    @app.get("/api/tasks")
    async def list_tasks() -> dict:
        return {"tasks": store.list_tasks()}

    @app.post("/api/tasks")
    async def create_task(req: CreateTaskRequest) -> dict:
        profile_name = req.profile or config.default_profile
        try:
            config.get_profile(profile_name)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        workspace = req.workspace or str(DEFAULT_WORKSPACES_DIR / "default")
        task = store.create_task(
            goal=req.goal,
            profile=profile_name,
            workspace=workspace,
            test_cmd=req.test_cmd,
        )

        if req.start_immediately:
            asyncio.create_task(
                orchestrator.run_task(
                    task["id"],
                    on_log=lambda line: broadcast(task["id"], line),
                )
            )
        return task

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> dict:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Görev bulunamadı")
        return task

    @app.post("/api/tasks/{task_id}/start")
    async def start_task(task_id: str) -> dict:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Görev bulunamadı")
        asyncio.create_task(
            orchestrator.run_task(
                task_id,
                on_log=lambda line: broadcast(task_id, line),
            )
        )
        return {"started": True, "task_id": task_id}

    @app.post("/api/tasks/{task_id}/stop")
    async def stop_task(task_id: str) -> dict:
        stopped = await orchestrator.stop_task(task_id)
        return {"stopped": stopped, "task_id": task_id}

    @app.get("/api/tasks/{task_id}/advisor-packet")
    async def advisor_packet(task_id: str) -> dict:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Görev bulunamadı")
        recent = [entry["msg"] for entry in task["logs"]]
        return {
            "task_id": task_id,
            "packet": build_external_advisor_packet(task["goal"], recent, task["workspace"]),
        }

    @app.websocket("/ws/tasks/{task_id}")
    async def task_ws(websocket: WebSocket, task_id: str) -> None:
        await websocket.accept()
        ws_clients.setdefault(task_id, set()).add(websocket)
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            ws_clients.get(task_id, set()).discard(websocket)

    return app


app = create_app()


def main() -> None:
    host = os.environ.get("CODDUR_HOST", "0.0.0.0")
    port = int(os.environ.get("CODDUR_PORT", "8420"))
    uvicorn.run("coddur.server:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
