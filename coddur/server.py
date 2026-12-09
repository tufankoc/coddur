from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from coddur.app_runner import get_app_status, start_app, stop_app
from coddur.config import (
    DEFAULT_DATA_DIR,
    DEFAULT_WORKSPACES_DIR,
    ROOT_DIR,
    load_config,
)
from coddur.directives import CONTINUITY_RULES
from coddur.engine import (
    TODO_PLAN_TEMPLATE,
    WORKER_ROLES,
    PipelineEngine,
    recover_stale_tasks,
)
from coddur.followup import create_followup_if_needed, recover_pending_followups
from coddur.image_gen import GENERATED_DIR, generate_image, get_image_status, install_image_models
from coddur.orchestrator import CoddurOrchestrator, build_external_advisor_packet
from coddur.pipeline import (
    apply_preset,
    load_default_pipeline,
    load_presets,
    merge_pipeline_with_defaults,
    migrate_project_pipelines,
)
from coddur.project_map import refresh_project_map
from coddur.providers import (
    delete_provider_secret,
    provider_status,
    write_provider_secret,
)
from coddur.remote import WindowsNodeController
from coddur.store import TaskStore
from coddur.updater import get_version_info, sync_from_github

WEB_DIR = ROOT_DIR / "web"


class CreateProjectRequest(BaseModel):
    repo_url: str = ""
    name: str = ""
    description: str = ""
    brief: str = ""
    branch: str = "main"
    workspace: Optional[str] = None
    test_cmd: str = "auto"
    target_host: str = "windows_5060"  # "local" | "windows_5060"
    max_fix_cycles: int = 4
    auto_repeat: int = 0
    test_notes: str = ""
    pipeline: Optional[List[Dict[str, Any]]] = None


class UpdateProjectRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    brief: Optional[str] = None
    repo_url: Optional[str] = None
    branch: Optional[str] = None
    test_cmd: Optional[str] = None
    target_host: Optional[str] = None
    max_fix_cycles: Optional[int] = None
    auto_repeat: Optional[int] = None
    test_notes: Optional[str] = None


class RunProjectRequest(BaseModel):
    goal: str = ""
    target_host: Optional[str] = None
    start_immediately: bool = True
    # Ana ekrandaki hızlı model seçimleri (ör. NVIDIA) kayıtlı pipeline'ı ezsin.
    pipeline: Optional[List[Dict[str, Any]]] = None


class LMModelActionRequest(BaseModel):
    model: Optional[str] = None
    target: str = "auto"  # "auto" | "local" | "windows_5060"


class LMSettingsRequest(BaseModel):
    auto_vram_swap: bool


class ImageGenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=2)
    mode: str = "normal"  # "auto" | "normal" (FLUX.1-schnell) | "uncensored"
    model: str = ""  # isteğe bağlı: models/image altındaki belirli dosya adı
    width: int = 1024
    height: int = 1024
    negative_prompt: str = ""
    unload_llm_first: bool = True


class UpdatePipelineRequest(BaseModel):
    pipeline: List[Dict[str, Any]]


class ProviderKeyRequest(BaseModel):
    api_key: str = Field(..., min_length=8)


class TaskExtraPromptRequest(BaseModel):
    prompt: str = Field(..., min_length=2)
    resume_if_finished: bool = True


class CreateTaskRequest(BaseModel):
    goal: str = Field(..., min_length=3)
    project_id: str = ""
    repo_url: str = ""
    profile: Optional[str] = None
    workspace: Optional[str] = None
    test_cmd: str = "auto"
    mode: str = "pipeline"  # "pipeline" (yazılım) | "research" (araştırma/rapor) | "single_aider"
    target_host: str = "local"  # "local" | "windows_5060"
    pipeline: Optional[List[Dict[str, Any]]] = None
    start_immediately: bool = False


def create_app() -> FastAPI:
    config = load_config()
    store = TaskStore(DEFAULT_DATA_DIR / "coddur.db")
    orchestrator = CoddurOrchestrator(config=config, store=store)
    engine = PipelineEngine(config=config, store=store)
    windows_node = WindowsNodeController()
    ws_clients: Dict[str, Set[WebSocket]] = {}
    active_worker_ref: Dict[str, Any] = {"task": None, "task_id": ""}
    launched_task_ids: Set[str] = set()

    async def _win_get(path: str, timeout: float = 3.5) -> Optional[Dict[str, Any]]:
        if os.name == "nt":
            return None
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.get(f"{windows_node.coddur_url}{path}")
                if r.status_code == 200:
                    return r.json()
        except Exception:
            return None
        return None

    async def _win_post(path: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 6.0) -> Optional[Dict[str, Any]]:
        if os.name == "nt":
            return None
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.post(f"{windows_node.coddur_url}{path}", json=payload or {})
                if r.status_code == 200:
                    return r.json()
        except Exception:
            return None
        return None

    async def _win_request(
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 6.0,
    ) -> Optional[Dict[str, Any]]:
        """Windows 5060 sunucusuna istek atar; yereldeysek veya erişilemezse None."""
        if os.name == "nt":
            return None
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.request(
                    method, f"{windows_node.coddur_url}{path}", json=payload
                )
                if r.status_code == 200:
                    return r.json()
        except Exception:
            return None
        return None

    app = FastAPI(title="Coddur — 5060 Hibrit Orkestratör", version="0.9.0")
    app.state.config = config
    app.state.store = store
    app.state.orchestrator = orchestrator
    app.state.engine = engine
    app.state.windows_node = windows_node

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.middleware("http")
    async def no_cache_ui(request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return response

    async def broadcast(task_id: str, line: str) -> None:
        dead: List[WebSocket] = []
        for ws in ws_clients.get(task_id, set()):
            try:
                await ws.send_json({"task_id": task_id, "msg": line})
            except Exception:
                dead.append(ws)
        for ws in dead:
            ws_clients.get(task_id, set()).discard(ws)

    def _is_worker_busy() -> bool:
        worker = active_worker_ref.get("task")
        return worker is not None and not worker.done()

    def _launch_local_task(task: Dict[str, Any]) -> None:
        task_id = str(task.get("id") or "")
        if not task_id or task_id in launched_task_ids:
            return
        # Aynı anda tek zincir çalışsın: aktif bir koşucu varsa yeni görev kuyrukta bekler.
        if launched_task_ids:
            return
        fresh = store.get_task(task_id)
        if not fresh or fresh["status"] not in ("queued", "interrupted"):
            return

        launched_task_ids.add(task_id)

        async def _run_and_drain_queue(first_task: Dict[str, Any]) -> None:
            current: Optional[Dict[str, Any]] = first_task
            try:
                while current:
                    current_id = str(current["id"])
                    active_worker_ref["task_id"] = current_id
                    try:
                        mode = current.get("metadata", {}).get("mode", "pipeline")
                        if mode == "single_aider":
                            await orchestrator.run_task(
                                current_id,
                                on_log=lambda line, tid=current_id: broadcast(tid, line),
                            )
                        else:
                            await engine.run_pipeline_task(
                                current_id,
                                on_log=lambda line, tid=current_id: broadcast(tid, line),
                            )
                    except Exception as exc:
                        store.append_log(current_id, f"[queue] Görev çöktü: {type(exc).__name__}: {exc}")
                        store.update_status(current_id, "failed", current_stage="queue-error")
                    finally:
                        launched_task_ids.discard(current_id)

                    # Otomatik devam: görev bitmeden gelen ve işlenmeyen ek promptlar ile
                    # proje ayarındaki otomatik tekrar sayısı yeni bir göreve dönüşür.
                    create_followup_if_needed(
                        store, store.get_task(current_id) or {}, config.default_profile
                    )

                    # Bitince kuyrukta ("queued") bekleyen sıradaki görevi otomatik başlat
                    queued = [t for t in reversed(store.list_tasks(limit=30)) if t["status"] == "queued"]
                    current = queued[0] if queued else None
                    if current:
                        if str(current["id"]) in launched_task_ids:
                            current = None
                        else:
                            launched_task_ids.add(str(current["id"]))
            finally:
                active_worker_ref["task"] = None
                active_worker_ref["task_id"] = ""
                # Yarış penceresi: görev bitişiyle kuyruk kontrolü arasında yeni görev
                # eklenmiş olabilir; aktif iş kalmadıysa hemen sürdür.
                queued = [t for t in reversed(store.list_tasks(limit=30)) if t["status"] == "queued"]
                if queued and not launched_task_ids:
                    _launch_local_task(queued[0])

        active_worker_ref["task"] = asyncio.create_task(_run_and_drain_queue(task))

    @app.on_event("startup")
    async def _startup_recovery() -> None:
        """Sunucu her açıldığında yarıda kalmış görevleri kurtar ve kuyruğu sürdür."""
        recovered = recover_stale_tasks(store)
        if recovered:
            print(f"[coddur] {recovered} yarıda kalmış görev 'interrupted' olarak işaretlendi.")
        migrated = migrate_project_pipelines(store)
        if migrated:
            print(f"[coddur] {migrated} proje pipeline'ı 8 GB VRAM'e uyarlandı.")
        recovered_prompts = recover_pending_followups(store, config.default_profile)
        if recovered_prompts:
            print(f"[coddur] {recovered_prompts} görev için işlenmemiş ek talimat kurtarıldı (devam görevi oluşturuldu).")
        queued = [t for t in reversed(store.list_tasks(limit=100)) if t["status"] == "queued"]
        if queued:
            print(f"[coddur] Kuyrukta bekleyen görev yeniden başlatılıyor: {queued[0]['id']}")
            _launch_local_task(queued[0])

    provider_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

    def cached_provider(name: str, ttl: float = 30.0) -> Dict[str, Any]:
        now = time.monotonic()
        hit = provider_cache.get(name)
        if hit and now - hit[0] < ttl:
            return hit[1]
        status = provider_status(config, name)
        provider_cache[name] = (now, status)
        return status

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/manifest.json")
    async def manifest() -> FileResponse:
        return FileResponse(WEB_DIR / "manifest.json")

    @app.get("/api/health")
    async def health() -> dict:
        lm_status = orchestrator.lmstudio.check_status()
        provider_summary: Dict[str, Dict[str, Any]] = {}
        for name in ("lmstudio", "nvidia"):
            st = await asyncio.to_thread(cached_provider, name)
            provider_summary[name] = {
                "label": st.get("label"),
                "key_set": st.get("key_set", False),
                "online": st.get("online", False),
                "models_count": len(st.get("models") or []),
                "free": st.get("free", True),
                "error": st.get("error"),
            }
        return {
            "ok": True,
            "version": get_version_info(),
            "aider_bin": orchestrator.is_aider_installed(),
            "default_profile": config.default_profile,
            "lmstudio": {
                "online": lm_status.online,
                "base_url": lm_status.base_url,
                "models_count": len(lm_status.models),
                "models": lm_status.models,
                "lms_cli_available": lm_status.lms_cli_available,
            },
            "providers": provider_summary,
        }

    # --- OpenAI uyumlu sağlayıcılar (NVIDIA NIM ücretsiz bulut) ---
    @app.get("/api/providers")
    async def list_providers() -> dict:
        names = list(dict.fromkeys([*config.providers.keys(), "lmstudio", "nvidia"]))
        statuses = await asyncio.gather(*(asyncio.to_thread(cached_provider, n) for n in names))
        return {"providers": list(statuses)}

    @app.get("/api/providers/{name}")
    async def get_provider(name: str) -> dict:
        return await asyncio.to_thread(cached_provider, name)

    @app.put("/api/providers/{name}/key")
    async def save_provider_key(name: str, req: ProviderKeyRequest) -> dict:
        if name == "lmstudio":
            raise HTTPException(status_code=400, detail="LM Studio anahtarı config/profiles.yaml üzerinden yönetilir.")
        key = req.api_key.strip()
        if name == "nvidia" and not key.startswith("nvapi-"):
            raise HTTPException(status_code=400, detail="NVIDIA anahtarı 'nvapi-' ile başlamalı.")
        write_provider_secret(name, key)
        provider_cache.pop(name, None)
        st = await asyncio.to_thread(provider_status, config, name)
        provider_cache[name] = (time.monotonic(), st)
        return {"ok": bool(st.get("online")), "status": st}

    @app.delete("/api/providers/{name}/key")
    async def remove_provider_key(name: str) -> dict:
        removed = delete_provider_secret(name)
        provider_cache.pop(name, None)
        return {"removed": removed}

    @app.post("/api/providers/{name}/test")
    async def test_provider(name: str) -> dict:
        provider_cache.pop(name, None)
        st = await asyncio.to_thread(provider_status, config, name)
        provider_cache[name] = (time.monotonic(), st)
        return st

    @app.get("/api/pipeline/presets")
    async def pipeline_presets() -> dict:
        defaults = load_default_pipeline()
        items: List[Dict[str, Any]] = []
        for preset in load_presets():
            try:
                stages = apply_preset(defaults, preset["id"])
            except KeyError:
                continue
            items.append(
                {
                    "id": preset["id"],
                    "label": preset["label"],
                    "description": preset["description"],
                    "target_host": preset["target_host"],
                    "stages": [s.model_dump() for s in stages],
                }
            )
        return {"presets": items}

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

    @app.get("/api/remote/windows/status")
    async def windows_status() -> dict:
        st = await asyncio.to_thread(windows_node.check_status)
        return st.__dict__

    @app.post("/api/remote/windows/wake")
    async def windows_wake() -> dict:
        return await asyncio.to_thread(windows_node.ensure_services_running)

    @app.get("/api/lmstudio/inventory")
    async def lmstudio_inventory(target: str = "auto") -> dict:
        local_inv = await asyncio.to_thread(orchestrator.lmstudio.get_detailed_inventory)
        local_inv["source"] = "local"
        local_inv["auto_vram_swap"] = config.lmstudio.auto_vram_swap
        if target == "local" or (target == "auto" and local_inv["online"]):
            return local_inv

        # Mac'te yerel LM Studio kapalıysa Windows 5060'taki canlı envanteri çek
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                r = await client.get(f"{windows_node.coddur_url}/api/lmstudio/inventory?target=local")
                if r.status_code == 200:
                    data = r.json()
                    data["source"] = "windows_5060"
                    return data
        except Exception:
            pass
        return local_inv

    @app.post("/api/lmstudio/load")
    async def lmstudio_load(req: LMModelActionRequest) -> dict:
        if not req.model:
            raise HTTPException(status_code=400, detail="Model ID gerekli")
        if req.target == "windows_5060" or (req.target == "auto" and not orchestrator.lmstudio.check_status().online):
            try:
                return await asyncio.to_thread(
                    windows_node.forward_task,
                    "/api/lmstudio/load",
                    {"model": req.model, "target": "local"},
                    120.0,
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Windows 5060 load hatası: {exc}") from exc
        ok, msg = await asyncio.to_thread(orchestrator.lmstudio.load_model, req.model)
        return {"ok": ok, "message": msg}

    @app.post("/api/lmstudio/unload")
    async def lmstudio_unload(req: LMModelActionRequest) -> dict:
        if req.target == "windows_5060" or (req.target == "auto" and not orchestrator.lmstudio.check_status().online):
            try:
                return await asyncio.to_thread(
                    windows_node.forward_task,
                    "/api/lmstudio/unload",
                    {"model": req.model, "target": "local"},
                    30.0,
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Windows 5060 unload hatası: {exc}") from exc
        ok, msg = await asyncio.to_thread(orchestrator.lmstudio.unload_model, req.model)
        return {"ok": ok, "message": msg}

    @app.patch("/api/lmstudio/settings")
    async def lmstudio_settings(req: LMSettingsRequest) -> dict:
        config.lmstudio.auto_vram_swap = req.auto_vram_swap
        return {"ok": True, "auto_vram_swap": config.lmstudio.auto_vram_swap}

    # --- Yerel Text-to-Image (FLUX.1-schnell Normal + Juggernaut-XL Sansürsüz) ---
    @app.get("/api/images/status")
    async def images_status(target: str = "auto") -> dict:
        if target != "local" and os.name != "nt":
            try:
                async with httpx.AsyncClient(timeout=6.0) as client:
                    r = await client.get(f"{windows_node.coddur_url}/api/images/status?target=local")
                    if r.status_code == 200:
                        data = r.json()
                        data["source"] = "windows_5060"
                        return data
            except Exception:
                pass
        data = await asyncio.to_thread(get_image_status)
        data["source"] = "local"
        return data

    @app.post("/api/images/generate")
    async def images_generate(req: ImageGenerateRequest) -> dict:
        mode = req.mode if req.mode in ("auto", "normal", "uncensored") else "normal"
        if os.name != "nt":
            # Windows PC açıksa üretimi oraya ilet; kapalıysa bu makinede denemek için hızlı kontrol
            remote_ok = False
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    r = await client.get(f"{windows_node.coddur_url}/api/health")
                    remote_ok = r.status_code == 200
            except Exception:
                remote_ok = False
            if remote_ok:
                try:
                    return await asyncio.to_thread(
                        windows_node.forward_task, "/api/images/generate", req.model_dump(), 320.0
                    )
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=f"Windows 5060 görsel üretim hatası: {exc}") from exc
            local_status = await asyncio.to_thread(get_image_status)
            if not local_status.get("engine_ready"):
                raise HTTPException(
                    status_code=503,
                    detail="Windows 5060 PC erişilemiyor ve bu makinede görsel motoru kurulu değil. "
                    "PC açıldığında tekrar deneyin.",
                )
        try:
            return await asyncio.to_thread(
                generate_image,
                req.prompt,
                mode,
                req.width,
                req.height,
                req.negative_prompt,
                None,
                req.unload_llm_first,
                req.model or None,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/images/install")
    async def images_install(target: str = "auto") -> dict:
        if target != "local" and os.name != "nt":
            try:
                return await asyncio.to_thread(
                    windows_node.forward_task, "/api/images/install?target=local", {}, 20.0
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=502, detail=f"Windows 5060 görsel model kurulumu başlatılamadı: {exc}"
                ) from exc
        try:
            return await asyncio.to_thread(install_image_models)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/images/file/{filename}")
    async def images_file(filename: str):
        safe_name = os.path.basename(filename)
        local_path = GENERATED_DIR / safe_name
        if local_path.exists():
            return FileResponse(local_path, media_type="image/png")
        if os.name != "nt":
            from fastapi.responses import Response
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.get(f"{windows_node.coddur_url}/api/images/file/{safe_name}")
                if r.status_code == 200:
                    return Response(content=r.content, media_type="image/png")
        raise HTTPException(status_code=404, detail="Görsel bulunamadı")

    @app.get("/api/docs")
    async def docs_lookup(library: str, topic: str = "") -> dict:
        """MCP/Context7 üzerinden bir kütüphanenin güncel dokümanını döndürür."""
        from coddur.mcp_client import gather_library_docs

        block = await gather_library_docs([(library, topic or library)])
        if not block:
            raise HTTPException(
                status_code=502,
                detail="Doküman alınamadı (MCP sunucusu/npx erişilemiyor olabilir).",
            )
        return {"library": library, "markdown": block}

    @app.get("/api/profiles")
    async def list_profiles() -> dict:
        return {
            "default": config.default_profile,
            "profiles": {k: v.model_dump() for k, v in config.profiles.items()},
        }

    @app.get("/api/pipeline/defaults")
    async def pipeline_defaults() -> dict:
        stages = load_default_pipeline()
        return {"pipeline": [s.model_dump() for s in stages]}

    @app.get("/api/pipeline/todo-template")
    async def pipeline_todo_template() -> dict:
        """Baş Komutan'ın JSON TODO planı şablonu ve süreklilik kuralları.

        Farklı roller/modeller aynı turda farklı TODO'ları üstlenebilir; bu
        uç nokta istemcilerin aynı şemayı kullanmasını sağlar.
        """
        return {
            "template": TODO_PLAN_TEMPLATE,
            "roles": list(WORKER_ROLES),
            "continuity_rules": CONTINUITY_RULES,
        }

    @app.get("/api/projects")
    async def list_projects() -> dict:
        local_projects = store.list_projects()
        remote_data = await _win_get("/api/projects")
        if not remote_data:
            return {"projects": local_projects}
        seen = {p["id"] for p in local_projects}
        merged = list(local_projects)
        for rp in remote_data.get("projects") or []:
            if rp.get("id") not in seen:
                rp = dict(rp)
                rp["remote_host"] = "windows_5060"
                merged.append(rp)
        merged.sort(key=lambda p: p.get("created_at") or "", reverse=True)
        return {"projects": merged}

    @app.post("/api/projects")
    async def create_project(req: CreateProjectRequest) -> dict:
        # Windows hedefli proje Windows'ta oluşturulmalı: workspace yolu ve
        # görevler orada yaşıyor. Aksi halde Mac'te kaydedilen proje kimliği
        # Windows tarafında bulunamaz.
        if req.target_host == "windows_5060" and os.name != "nt":
            payload = req.model_dump()
            payload["workspace"] = None
            try:
                remote = await asyncio.to_thread(
                    windows_node.forward_task, "/api/projects", payload
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=502, detail=f"Windows 5060 proje oluşturma hatası: {exc}"
                ) from exc
            remote["remote_host"] = "windows_5060"
            return remote

        inferred_name = req.name.strip()
        if not inferred_name:
            tail = req.repo_url.strip().rstrip("/").split("/")[-1]
            inferred_name = tail[:-4] if tail.endswith(".git") else (tail or "proje")
        tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
        ascii_name = inferred_name.translate(tr_map)
        slug = "".join(c if (c.isascii() and (c.isalnum() or c in "-_")) else "-" for c in ascii_name.lower()).strip("-") or "proje"
        workspace = req.workspace or str(DEFAULT_WORKSPACES_DIR / slug)
        merged = [s.model_dump() for s in merge_pipeline_with_defaults(req.pipeline)]
        return store.create_project(
            name=inferred_name,
            description=req.description,
            brief=req.brief,
            repo_url=req.repo_url.strip(),
            branch=req.branch,
            workspace=workspace,
            test_cmd=req.test_cmd,
            target_host=req.target_host,
            max_fix_cycles=req.max_fix_cycles,
            auto_repeat=req.auto_repeat,
            test_notes=req.test_notes,
            pipeline=merged,
        )

    @app.put("/api/projects/{project_id}")
    async def update_project(project_id: str, req: UpdateProjectRequest) -> dict:
        proj = store.get_project(project_id)
        if not proj:
            remote = await _win_request(
                "PUT", f"/api/projects/{project_id}", req.model_dump(exclude_none=True)
            )
            if remote:
                remote["remote_host"] = "windows_5060"
                return remote
            raise HTTPException(status_code=404, detail="Proje bulunamadı")
        store.update_project(project_id, **req.model_dump(exclude_none=True))
        return store.get_project(project_id) or {}

    @app.get("/api/projects/{project_id}/map")
    async def get_project_map(project_id: str) -> dict:
        proj = store.get_project(project_id)
        if not proj:
            remote = await _win_get(f"/api/projects/{project_id}/map", timeout=20.0)
            if remote:
                return remote
            raise HTTPException(status_code=404, detail="Proje bulunamadı")
        ws = Path(proj["workspace"]).expanduser().resolve()
        ws.mkdir(parents=True, exist_ok=True)
        md = await asyncio.to_thread(
            refresh_project_map,
            ws,
            project_name=proj["name"],
            repo_url=proj["repo_url"],
            description=proj.get("description", ""),
            branch=proj.get("branch", "main"),
        )
        return {"project_id": project_id, "path": str(ws / ".coddur" / "PROJECT_MAP.md"), "markdown": md}

    @app.put("/api/projects/{project_id}/pipeline")
    async def update_project_pipeline(project_id: str, req: UpdatePipelineRequest) -> dict:
        proj = store.get_project(project_id)
        if not proj:
            remote = await _win_request(
                "PUT", f"/api/projects/{project_id}/pipeline", req.model_dump()
            )
            if remote:
                remote["remote_host"] = "windows_5060"
                return remote
            raise HTTPException(status_code=404, detail="Proje bulunamadı")
        merged = [s.model_dump() for s in merge_pipeline_with_defaults(req.pipeline)]
        store.update_project_pipeline(project_id, merged)
        return {"ok": True, "project_id": project_id, "pipeline": merged}

    @app.get("/api/tasks")
    async def list_tasks() -> dict:
        local_tasks = store.list_tasks()
        remote_data = await _win_get("/api/tasks")
        if not remote_data:
            return {"tasks": local_tasks}
        seen = {t["id"] for t in local_tasks}
        merged = list(local_tasks)
        for rt in remote_data.get("tasks") or []:
            if rt.get("id") not in seen:
                rt = dict(rt)
                rt["remote_host"] = "windows_5060"
                merged.append(rt)
        merged.sort(key=lambda t: t.get("created_at") or "", reverse=True)
        return {"tasks": merged}

    @app.post("/api/tasks")
    async def create_task(req: CreateTaskRequest) -> dict:
        project = store.get_project(req.project_id) if req.project_id else None
        target_host = req.target_host or (project["target_host"] if project else "local")

        # Mac'ten Windows 5060 PC'ye uzaktan görev iletimi (zaten Windows'taysak doğrudan yerel çalışır!)
        if target_host == "windows_5060" and os.name != "nt":
            wake = await asyncio.to_thread(windows_node.ensure_services_running)
            if not wake.get("ok"):
                raise HTTPException(status_code=503, detail=wake.get("message", "Windows 5060 erişilemiyor"))
            forward_payload = req.model_dump()
            forward_payload["target_host"] = "local"
            forward_payload["workspace"] = None  # Windows kendi workspaces/<slug> yolunu oluştursun
            if project and not forward_payload.get("repo_url"):
                forward_payload["repo_url"] = project["repo_url"]
            if project and not forward_payload.get("test_cmd"):
                forward_payload["test_cmd"] = project["test_cmd"]
            if project and not forward_payload.get("pipeline"):
                forward_payload["pipeline"] = project["pipeline"]
            try:
                remote_task = await asyncio.to_thread(
                    windows_node.forward_task, "/api/tasks", forward_payload
                )
                return {"forwarded_to": windows_node.coddur_url, "task": remote_task}
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Windows 5060 iletim hatası: {exc}") from exc

        profile_name = req.profile or config.default_profile
        try:
            config.get_profile(profile_name)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        repo_url = (req.repo_url or (project["repo_url"] if project else "")).strip()
        if req.workspace:
            workspace = req.workspace
        elif project:
            workspace = project["workspace"]
        elif repo_url:
            tail = repo_url.rstrip("/").split("/")[-1]
            slug_raw = tail[:-4] if tail.endswith(".git") else tail
            slug = "".join(c if (c.isascii() and (c.isalnum() or c in "-_")) else "-" for c in slug_raw.lower()).strip("-") or "default"
            workspace = str(DEFAULT_WORKSPACES_DIR / slug)
        else:
            workspace = str(DEFAULT_WORKSPACES_DIR / "default")
        # Görev "auto" bırakıldıysa projenin açık test komutu kaybolmasın.
        req_test_cmd = (req.test_cmd or "").strip()
        project_test_cmd = str((project or {}).get("test_cmd") or "").strip()
        if not req_test_cmd or req_test_cmd.lower() == "auto":
            test_cmd = project_test_cmd or req_test_cmd or "auto"
        else:
            test_cmd = req_test_cmd
        merged_pipeline = [
            s.model_dump()
            for s in merge_pipeline_with_defaults(
                req.pipeline or (project["pipeline"] if project else None)
            )
        ]

        project_meta = project or {}
        task = store.create_task(
            goal=req.goal,
            profile=profile_name,
            workspace=workspace,
            test_cmd=test_cmd,
            project_id=req.project_id,
            metadata={
                "mode": req.mode,
                "repo_url": repo_url,
                "pipeline": merged_pipeline,
                "repeat_left": int(project_meta.get("auto_repeat") or 0),
                "test_notes": project_meta.get("test_notes") or "",
            },
        )

        if req.start_immediately and not _is_worker_busy():
            _launch_local_task(task)
        return task

    @app.post("/api/projects/{project_id}/run")
    async def run_project(project_id: str, req: RunProjectRequest) -> dict:
        proj = store.get_project(project_id)
        remote_project = False
        if not proj:
            remote_data = await _win_get("/api/projects")
            proj = next(
                (
                    p
                    for p in (remote_data or {}).get("projects", [])
                    if p.get("id") == project_id
                ),
                None,
            )
            remote_project = proj is not None
        if not proj:
            raise HTTPException(status_code=404, detail="Proje bulunamadı")
        if remote_project:
            proj = dict(proj)
            proj["target_host"] = "windows_5060"
        goal = (req.goal or proj.get("brief") or proj.get("description") or "").strip()
        if not goal:
            raise HTTPException(
                status_code=400,
                detail="Proje gereklilikleri (brief) boş. Önce proje açıklaması/gerekliliklerini girin.",
            )
        task_req = CreateTaskRequest(
            goal=goal,
            project_id=project_id,
            repo_url=proj.get("repo_url", ""),
            test_cmd=proj.get("test_cmd") or "auto",
            mode="pipeline",
            target_host=req.target_host or proj.get("target_host") or "local",
            pipeline=req.pipeline or proj.get("pipeline") or None,
            start_immediately=req.start_immediately,
        )
        created = await create_task(task_req)
        return {"project_id": project_id, "goal": goal, "task": created}

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> dict:
        task = store.get_task(task_id)
        if task:
            return task
        remote_task = await _win_get(f"/api/tasks/{task_id}")
        if remote_task:
            remote_task["remote_host"] = "windows_5060"
            return remote_task
        raise HTTPException(status_code=404, detail="Görev bulunamadı")

    @app.post("/api/tasks/{task_id}/start")
    async def start_task(task_id: str) -> dict:
        task = store.get_task(task_id)
        if task:
            if not _is_worker_busy():
                _launch_local_task(task)
            return {"started": True, "task_id": task_id}
        remote_res = await _win_post(f"/api/tasks/{task_id}/start")
        if remote_res:
            return remote_res
        raise HTTPException(status_code=404, detail="Görev bulunamadı")

    @app.post("/api/tasks/{task_id}/stop")
    async def stop_task(task_id: str) -> dict:
        stopped_orch = await orchestrator.stop_task(task_id)
        stopped_eng = engine.request_stop(task_id)
        if stopped_orch or stopped_eng:
            return {"stopped": True, "task_id": task_id}
        remote_res = await _win_post(f"/api/tasks/{task_id}/stop")
        if remote_res:
            return remote_res
        return {"stopped": False, "task_id": task_id}

    @app.post("/api/tasks/{task_id}/prompt")
    async def add_task_prompt(task_id: str, req: TaskExtraPromptRequest) -> dict:
        """Çalışan göreve canlı ek prompt enjekte eder; görev bitmişse aynı workspace'te devam turu açar."""
        clean = req.prompt.strip()
        if not clean:
            raise HTTPException(status_code=400, detail="Ek talimat boş olamaz.")

        task = store.get_task(task_id)
        if not task:
            remote_res = await _win_post(
                f"/api/tasks/{task_id}/prompt",
                req.model_dump(),
                timeout=12.0,
            )
            if remote_res:
                return remote_res
            raise HTTPException(status_code=404, detail="Görev bulunamadı")

        entry = store.append_user_prompt(task_id, clean)
        await broadcast(task_id, f"[user] Ek talimat: {clean}")

        status = task.get("status", "")
        is_active = active_worker_ref.get("task_id") == task_id and _is_worker_busy()
        # Kuyrukta bekleyen görev talimatı sonra işleyeceği için enjeksiyon güvenli.
        # "running" görünen ama gerçekte aktif olmayan (bitmek üzere olan) görev için
        # talimat kaybolmasın diye devam görevi açılır.
        if is_active or status == "queued" or not req.resume_if_finished:
            return {
                "ok": True,
                "mode": "injected_live",
                "task_id": task_id,
                "entry": entry,
                "message": "Ek talimat canlı göreve enjekte edildi — sıradaki adımda uygulanacak.",
            }

        # Görev bitmiş/durmuşsa aynı workspace + pipeline üzerinde devam görevi başlat
        result = create_followup_if_needed(
            store, store.get_task(task_id) or task, config.default_profile
        )
        if not result:
            return {
                "ok": True,
                "mode": "injected_live",
                "task_id": task_id,
                "entry": entry,
                "message": "Ek talimat kaydedildi.",
            }
        followup = result["task"]
        if not _is_worker_busy():
            _launch_local_task(followup)
        return {
            "ok": True,
            "mode": "started_followup",
            "task_id": followup["id"],
            "parent_task_id": task_id,
            "task": followup,
            "entry": entry,
            "message": f"Görev bitmişti — ek talimatla yeni devam görevi başlatıldı ({followup['id']}).",
        }

    @app.get("/api/tasks/{task_id}/messages")
    async def task_messages(task_id: str) -> dict:
        msgs = store.list_agent_messages(task_id=task_id)
        if msgs or store.get_task(task_id):
            return {"messages": msgs}
        remote_msgs = await _win_get(f"/api/tasks/{task_id}/messages")
        if remote_msgs:
            return remote_msgs
        return {"messages": []}

    @app.get("/api/tasks/{task_id}/mail")
    async def task_mail(task_id: str) -> dict:
        """Ajanlar arası mailbox: delegate sonuçları ve ajan mesajları."""
        task = store.get_task(task_id)
        if not task:
            remote_res = await _win_get(f"/api/tasks/{task_id}/mail")
            if remote_res:
                return remote_res
            raise HTTPException(status_code=404, detail="Görev bulunamadı")
        return {"mail": store.list_mail(task_id)}

    # --- Görevin uygulamasını başlat/durdur (web sitesi, API, statik vb.) ---
    @app.get("/api/tasks/{task_id}/app/status")
    async def task_app_status(task_id: str) -> dict:
        task = store.get_task(task_id)
        if not task:
            remote_res = await _win_get(f"/api/tasks/{task_id}/app/status")
            if remote_res:
                return remote_res
            raise HTTPException(status_code=404, detail="Görev bulunamadı")
        workspace = Path(task["workspace"]).expanduser().resolve()
        return await asyncio.to_thread(get_app_status, workspace)

    @app.post("/api/tasks/{task_id}/app/start")
    async def task_app_start(task_id: str) -> dict:
        task = store.get_task(task_id)
        if not task:
            # Görev Windows 5060'da çalışıyorsa başlatmayı oraya ilet.
            remote_res = await _win_post(f"/api/tasks/{task_id}/app/start", {}, timeout=900.0)
            if remote_res:
                return remote_res
            raise HTTPException(status_code=404, detail="Görev bulunamadı")
        workspace = Path(task["workspace"]).expanduser().resolve()
        try:
            res = await start_app(workspace)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if not res:
            raise HTTPException(
                status_code=400,
                detail="Bu çalışma dizininde başlatılacak uygulama bulunamadı "
                "(package.json, index.html veya main.py yok).",
            )
        return res

    @app.post("/api/tasks/{task_id}/app/stop")
    async def task_app_stop(task_id: str) -> dict:
        task = store.get_task(task_id)
        if not task:
            remote_res = await _win_post(f"/api/tasks/{task_id}/app/stop", {}, timeout=60.0)
            if remote_res:
                return remote_res
            raise HTTPException(status_code=404, detail="Görev bulunamadı")
        workspace = Path(task["workspace"]).expanduser().resolve()
        return await stop_app(workspace)

    # --- Klasör yapısı & dosya önizleme (ajanlar PROJECT_MAP'ten okur, insan da buradan görür) ---
    @app.get("/api/tasks/{task_id}/files")
    async def task_files(task_id: str, path: str = "", max_entries: int = 800) -> dict:
        task = store.get_task(task_id)
        if not task:
            remote_res = await _win_get(f"/api/tasks/{task_id}/files?path={quote(path)}&max_entries={max_entries}")
            if remote_res:
                return remote_res
            raise HTTPException(status_code=404, detail="Görev bulunamadı")

        workspace = Path(task["workspace"]).expanduser().resolve()
        target = (workspace / path).resolve() if path else workspace
        try:
            target.relative_to(workspace)
        except ValueError:
            raise HTTPException(status_code=400, detail="Geçersiz yol") from None
        if not target.exists():
            raise HTTPException(status_code=404, detail="Yol bulunamadı")

        if target.is_file():
            rel = str(target.relative_to(workspace))
            binary_suffixes = {
                ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
                ".tar", ".whl", ".so", ".dylib", ".dll", ".exe", ".bin", ".mp4", ".mp3",
                ".woff", ".woff2", ".ttf", ".otf", ".pyc",
            }
            if target.suffix.lower() in binary_suffixes:
                return {"path": rel, "type": "file", "binary": True, "size": target.stat().st_size, "content": ""}
            return {
                "path": rel,
                "type": "file",
                "binary": False,
                "size": target.stat().st_size,
                "content": target.read_text(encoding="utf-8", errors="replace")[:200_000],
            }

        ignore_dirs = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", "dist", "build", ".next"}
        entries: List[Dict[str, Any]] = []
        for item in sorted(target.rglob("*")):
            rel = item.relative_to(workspace)
            if any(part in ignore_dirs for part in rel.parts):
                continue
            is_dir = item.is_dir()
            entries.append(
                {
                    "path": str(rel),
                    "name": item.name,
                    "type": "dir" if is_dir else "file",
                    "depth": len(rel.parts),
                    "size": item.stat().st_size if item.is_file() else 0,
                }
            )
            if len(entries) >= max_entries:
                break
        return {"path": path, "type": "dir", "entries": entries}

    @app.get("/api/projects/{project_id}/messages")
    async def project_messages(project_id: str) -> dict:
        msgs = store.list_agent_messages(project_id=project_id)
        if msgs:
            return {"messages": msgs}
        remote_msgs = await _win_get(f"/api/projects/{project_id}/messages")
        if remote_msgs:
            return remote_msgs
        return {"messages": []}

    @app.get("/api/messages")
    async def all_messages() -> dict:
        local_msgs = store.list_agent_messages(limit=80)
        remote_data = await _win_get("/api/messages")
        if not remote_data:
            return {"messages": local_msgs}
        seen = {m.get("id") for m in local_msgs}
        merged = list(local_msgs)
        for rm in remote_data.get("messages") or []:
            if rm.get("id") not in seen:
                merged.append(rm)
        merged.sort(key=lambda m: m.get("created_at") or "", reverse=True)
        return {"messages": merged[:80]}

    @app.get("/api/tasks/{task_id}/advisor-packet")
    async def advisor_packet(task_id: str) -> dict:
        task = store.get_task(task_id)
        if not task:
            remote_pkt = await _win_get(f"/api/tasks/{task_id}/advisor-packet")
            if remote_pkt:
                return remote_pkt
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
        is_remote = store.get_task(task_id) is None and os.name != "nt"

        async def _relay_remote_logs() -> None:
            sent_count = 0
            while True:
                await asyncio.sleep(1.5)
                remote_task = await _win_get(f"/api/tasks/{task_id}", timeout=3.0)
                if not remote_task:
                    continue
                logs = remote_task.get("logs") or []
                if len(logs) > sent_count:
                    for entry in logs[sent_count:]:
                        await websocket.send_json({"task_id": task_id, "msg": entry.get("msg", "")})
                    sent_count = len(logs)
                if remote_task.get("status") in ("completed", "failed", "stopped") and sent_count >= len(logs):
                    break

        relay_task: Optional[asyncio.Task[Any]] = None
        if is_remote:
            relay_task = asyncio.create_task(_relay_remote_logs())
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            ws_clients.get(task_id, set()).discard(websocket)
        finally:
            if relay_task and not relay_task.done():
                relay_task.cancel()

    return app


app = create_app()


def main() -> None:
    host = os.environ.get("CODDUR_HOST", "0.0.0.0")
    port = int(os.environ.get("CODDUR_PORT", "8420"))
    uvicorn.run("coddur.server:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
