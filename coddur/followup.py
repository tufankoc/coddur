from __future__ import annotations

"""Bitmiş görevlerden devam görevi üretme.

İki durum yeni bir görev doğurur:
  1. Görev bitmeden gönderilmiş ama işlenmemiş ek kullanıcı promptları,
  2. Proje ayarındaki otomatik tekrar hakkı (`repeat_left`).

Bu modül hem kuyruk çalıştırıcısı hem sunucu açılış kurtarması tarafından kullanılır;
böylece "enjekte edildi" denip kaybolan talimat kalmaz.
"""

from typing import Any, Dict, Optional

from coddur.store import TaskStore

FINISHED_STATUSES = ("completed", "failed", "stopped", "interrupted")


def pending_user_prompts(task: Dict[str, Any]) -> list[str]:
    meta = task.get("metadata") or {}
    prompts = meta.get("user_prompts") or []
    consumed = int(meta.get("consumed_user_prompts") or 0)
    result: list[str] = []
    for item in prompts[consumed:]:
        if isinstance(item, dict):
            text = str(item.get("prompt") or "").strip()
            if text:
                result.append(text)
    return result


def create_followup_if_needed(
    store: TaskStore,
    task: Dict[str, Any],
    default_profile: str,
    *,
    allow_repeat: bool = True,
) -> Optional[Dict[str, Any]]:
    """Gerekliyse devam görevini oluşturur ve özetini döndürür."""
    meta = task.get("metadata") or {}
    if meta.get("mode") == "single_aider":
        return None

    pending = pending_user_prompts(task)
    repeat_left = int(meta.get("repeat_left") or 0)
    wants_repeat = allow_repeat and task.get("status") == "completed" and repeat_left > 0
    if not pending and not wants_repeat:
        return None

    extra = ""
    if pending:
        extra = (
            "\n\nKULLANICI EK TALİMATLARI (görev bitmeden geldi, mutlaka uygula):\n"
            + "\n".join(f"- {p}" for p in pending)
        )
    follow_meta = {
        key: value
        for key, value in meta.items()
        if key not in ("user_prompts", "consumed_user_prompts")
    }
    follow_meta["repeat_left"] = max(0, repeat_left - 1) if wants_repeat else repeat_left

    follow = store.create_task(
        goal=(task.get("goal") or "") + extra,
        profile=task.get("profile") or default_profile,
        workspace=task.get("workspace") or "",
        test_cmd=task.get("test_cmd") or "",
        project_id=task.get("project_id") or "",
        metadata=follow_meta,
    )

    # Aynı talimat/tekrar her açılışta yeniden görev doğurmasın.
    store.update_task_metadata(
        str(task["id"]),
        {
            "consumed_user_prompts": len(meta.get("user_prompts") or []),
            "repeat_left": 0,
        },
    )
    reasons = []
    if pending:
        reasons.append(f"{len(pending)} işlenmemiş ek talimat")
    if wants_repeat:
        reasons.append(f"{repeat_left - 1} tekrar kaldı")
    store.append_log(
        str(task["id"]),
        f"[followup] Yeni görev kuyruğa eklendi: {follow['id']} ({', '.join(reasons)})",
    )
    return {
        "task": follow,
        "pending_prompts": pending,
        "repeat_left": repeat_left,
        "wants_repeat": wants_repeat,
    }


def recover_pending_followups(
    store: TaskStore,
    default_profile: str,
    limit: int = 200,
    max_followups: int = 1,
) -> int:
    """Sunucu açılışında bitmiş görevlerdeki işlenmemiş talimatları kurtarır.

    En yeni görev önce gelir; tek seferde en fazla `max_followups` zincir başlatılır.
    Daha eski yarım talimatlar her açılışta yeniden görev doğurmasın diye tüketildi
    işaretlenir ve loglanır (arayüzden istenirse yeniden gönderilebilir).
    """
    created = 0
    for task in store.list_tasks(limit=limit):
        if task.get("status") not in FINISHED_STATUSES:
            continue
        has_pending = bool(pending_user_prompts(task))
        meta = task.get("metadata") or {}
        has_repeat = int(meta.get("repeat_left") or 0) > 0
        if not has_pending and not has_repeat:
            continue

        if created < max_followups:
            if create_followup_if_needed(store, task, default_profile):
                created += 1
            continue

        if has_pending:
            store.update_task_metadata(
                str(task["id"]),
                {"consumed_user_prompts": len(meta.get("user_prompts") or [])},
            )
            store.append_log(
                str(task["id"]),
                "[followup] Daha yeni bir devam görevi olduğu için bu eski ek talimat "
                "otomatik başlatılmadı; istersen arayüzden yeniden gönder.",
            )
    return created
