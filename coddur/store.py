from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# Task logları JSON kolonunda tutulur; her satır tüm kolonu yeniden yazar.
# Uzun zincirlerde dosya/DB şişmesini önlemek için son N satır saklanır.
# Tam ajan konuşma izleri `agent_messages` tablosunda sınırsız kalır.
MAX_TASK_LOGS = 2000


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskStore:
    """Yerel SQLite proje, görev ve adım (Kanban) deposu.

    Arayüz bilinçli olarak sade tutuldu; ileride Supabase/Postgres backend'i
    eklendiğinde aynı metod imzalarıyla değiştirilebilir.
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    brief TEXT DEFAULT '',
                    repo_url TEXT DEFAULT '',
                    branch TEXT DEFAULT 'main',
                    workspace TEXT NOT NULL,
                    test_cmd TEXT DEFAULT '',
                    target_host TEXT DEFAULT 'local',
                    max_fix_cycles INTEGER DEFAULT 4,
                    auto_repeat INTEGER DEFAULT 0,
                    test_notes TEXT DEFAULT '',
                    pipeline TEXT DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    project_id TEXT DEFAULT '',
                    goal TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    test_cmd TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    current_stage TEXT DEFAULT '',
                    steps TEXT DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    logs TEXT DEFAULT '[]',
                    metadata TEXT DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    project_id TEXT DEFAULT '',
                    role TEXT NOT NULL,
                    label TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    response TEXT NOT NULL,
                    status TEXT NOT NULL,
                    duration_ms INTEGER DEFAULT 0,
                    note TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            # Hash zincirli denetim günlüğü: her kayıt öncekine bağlıdır (kurcalama tespiti).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS journal (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT DEFAULT '',
                    prev_hash TEXT DEFAULT '',
                    hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            # Ajanlar arası mailbox (delegate sonuçları, ajan mesajları).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_mail (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    subject TEXT DEFAULT '',
                    body TEXT NOT NULL,
                    status TEXT DEFAULT 'unread',
                    created_at TEXT NOT NULL
                )
                """
            )
            # Roster öğrenmesi: rollerin önceki görevlerden çıkardığı dersler.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS roster_learnings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_key TEXT NOT NULL,
                    role TEXT NOT NULL,
                    lesson TEXT NOT NULL,
                    score INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Eski şemadan gelen veritabanları için güvenli kolon ekleme
            pcols = {r["name"] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
            if "description" not in pcols:
                conn.execute("ALTER TABLE projects ADD COLUMN description TEXT DEFAULT ''")
            if "brief" not in pcols:
                conn.execute("ALTER TABLE projects ADD COLUMN brief TEXT DEFAULT ''")
            if "test_notes" not in pcols:
                conn.execute("ALTER TABLE projects ADD COLUMN test_notes TEXT DEFAULT ''")
            if "auto_repeat" not in pcols:
                conn.execute("ALTER TABLE projects ADD COLUMN auto_repeat INTEGER DEFAULT 0")
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            for col, ddl in [
                ("project_id", "TEXT DEFAULT ''"),
                ("current_stage", "TEXT DEFAULT ''"),
                ("steps", "TEXT DEFAULT '[]'"),
            ]:
                if col not in cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")

    # --- Projects ---
    def create_project(
        self,
        name: str,
        workspace: str,
        description: str = "",
        brief: str = "",
        repo_url: str = "",
        branch: str = "main",
        test_cmd: str = "pytest -q",
        target_host: str = "local",
        max_fix_cycles: int = 4,
        auto_repeat: int = 0,
        test_notes: str = "",
        pipeline: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        proj_id = uuid.uuid4().hex[:10]
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO projects
                    (id, name, description, brief, repo_url, branch, workspace, test_cmd, target_host,
                     max_fix_cycles, auto_repeat, test_notes, pipeline, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proj_id,
                    name,
                    description,
                    brief,
                    repo_url,
                    branch,
                    workspace,
                    test_cmd,
                    target_host,
                    max_fix_cycles,
                    auto_repeat,
                    test_notes,
                    json.dumps(pipeline or [], ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_project(proj_id)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return self._project_row_to_dict(row) if row else None

    def list_projects(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
        return [self._project_row_to_dict(r) for r in rows]

    def update_project(self, project_id: str, **fields: Any) -> None:
        allowed = {
            "name", "description", "brief", "repo_url", "branch", "workspace", "test_cmd",
            "target_host", "max_fix_cycles", "auto_repeat", "test_notes",
        }
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not updates:
            return
        sets = ", ".join(f"{k} = ?" for k in updates)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE projects SET {sets}, updated_at = ? WHERE id = ?",
                (*updates.values(), _utc_now(), project_id),
            )

    def update_project_pipeline(self, project_id: str, pipeline: List[Dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE projects SET pipeline = ?, updated_at = ? WHERE id = ?",
                (json.dumps(pipeline, ensure_ascii=False), _utc_now(), project_id),
            )

    @staticmethod
    def _project_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"] if "description" in row.keys() else "",
            "brief": row["brief"] if "brief" in row.keys() else "",
            "repo_url": row["repo_url"],
            "branch": row["branch"],
            "workspace": row["workspace"],
            "test_cmd": row["test_cmd"],
            "target_host": row["target_host"],
            "max_fix_cycles": row["max_fix_cycles"],
            "auto_repeat": row["auto_repeat"] if "auto_repeat" in row.keys() else 0,
            "test_notes": row["test_notes"] if "test_notes" in row.keys() else "",
            "pipeline": json.loads(row["pipeline"] or "[]"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # --- Tasks ---
    def create_task(
        self,
        goal: str,
        profile: str,
        workspace: str,
        test_cmd: str = "",
        project_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task_id = uuid.uuid4().hex[:10]
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks
                    (id, project_id, goal, profile, workspace, test_cmd, status, current_stage, steps, created_at, updated_at, logs, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    project_id,
                    goal,
                    profile,
                    workspace,
                    test_cmd,
                    "queued",
                    "",
                    "[]",
                    now,
                    now,
                    "[]",
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )
        return self.get_task(task_id)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._task_row_to_dict(row) if row else None

    def list_tasks(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._task_row_to_dict(r) for r in rows]

    def update_status(self, task_id: str, status: str, current_stage: Optional[str] = None) -> None:
        with self._connect() as conn:
            if current_stage is not None:
                conn.execute(
                    "UPDATE tasks SET status = ?, current_stage = ?, updated_at = ? WHERE id = ?",
                    (status, current_stage, _utc_now(), task_id),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    (status, _utc_now(), task_id),
                )

    def set_steps(self, task_id: str, steps: List[Dict[str, Any]]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET steps = ?, updated_at = ? WHERE id = ?",
                (json.dumps(steps, ensure_ascii=False), _utc_now(), task_id),
            )

    def update_task_metadata(self, task_id: str, updates: Dict[str, Any]) -> None:
        """Görev metadata'sındaki anahtarları günceller (ör. işlenen ek prompt sayısı)."""
        if not updates:
            return
        with self._connect() as conn:
            row = conn.execute("SELECT metadata FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return
            meta = json.loads(row["metadata"] or "{}")
            meta.update(updates)
            conn.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), _utc_now(), task_id),
            )

    def append_log(self, task_id: str, message: str) -> None:
        task = self.get_task(task_id)
        if not task:
            return
        logs = task["logs"]
        logs.append({"ts": _utc_now(), "msg": message})
        if len(logs) > MAX_TASK_LOGS:
            logs = logs[-MAX_TASK_LOGS:]
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET logs = ?, updated_at = ? WHERE id = ?",
                (json.dumps(logs, ensure_ascii=False), _utc_now(), task_id),
            )

    # --- Şeffaf Ajan Konuşma Odası (Project War Room / Trace) ---
    def record_agent_message(
        self,
        task_id: str,
        project_id: str,
        role: str,
        label: str,
        model: str,
        prompt: str,
        response: str,
        status: str = "ok",
        duration_ms: int = 0,
        note: str = "",
    ) -> Dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO agent_messages
                    (task_id, project_id, role, label, model, prompt, response, status, duration_ms, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    project_id,
                    role,
                    label,
                    model,
                    prompt[:12000],
                    response[:16000],
                    status,
                    duration_ms,
                    note,
                    now,
                ),
            )
            msg_id = int(cur.lastrowid or 0)
        return {
            "id": msg_id,
            "task_id": task_id,
            "project_id": project_id,
            "role": role,
            "label": label,
            "model": model,
            "prompt": prompt[:12000],
            "response": response[:16000],
            "status": status,
            "duration_ms": duration_ms,
            "note": note,
            "created_at": now,
        }

    def list_agent_messages(
        self,
        task_id: Optional[str] = None,
        project_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM agent_messages WHERE task_id = ? ORDER BY id ASC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            elif project_id:
                rows = conn.execute(
                    "SELECT * FROM agent_messages WHERE project_id = ? ORDER BY id DESC LIMIT ?",
                    (project_id, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = conn.execute(
                    "SELECT * FROM agent_messages ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                rows = list(reversed(rows))
        return [dict(r) for r in rows]

    def append_user_prompt(self, task_id: str, prompt: str) -> Optional[Dict[str, Any]]:
        """Çalışan veya bitmiş bir göreve kullanıcının canlı ek talimatını kaydeder."""
        clean = prompt.strip()
        if not clean:
            return None
        now = _utc_now()
        entry = {"id": uuid.uuid4().hex[:8], "prompt": clean, "created_at": now}
        with self._connect() as conn:
            row = conn.execute(
                "SELECT project_id, metadata FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if not row:
                return None
            meta = json.loads(row["metadata"] or "{}")
            prompts = list(meta.get("user_prompts") or [])
            prompts.append(entry)
            meta["user_prompts"] = prompts
            conn.execute(
                "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), now, task_id),
            )
            proj_id = row["project_id"] or ""
        self.append_log(task_id, f"[user] Ek talimat: {clean}")
        self.record_agent_message(
            task_id=task_id,
            project_id=proj_id,
            role="user",
            label="Kullanıcı Ek Talimatı",
            model="human",
            prompt=clean,
            response="Ajan kuyruğuna eklendi — bir sonraki adım/turda öncelikli uygulanacak.",
            status="ok",
            note="live_steering",
        )
        return entry

    def get_user_prompts(self, task_id: str) -> List[Dict[str, Any]]:
        task = self.get_task(task_id)
        if not task:
            return []
        return list((task.get("metadata") or {}).get("user_prompts") or [])

    # --- Hash zincirli denetim günlüğü (journal) ---
    @staticmethod
    def _journal_body(task_id: str, kind: str, payload: str) -> str:
        return json.dumps(
            {"task_id": task_id, "kind": kind, "payload": payload},
            ensure_ascii=False,
            sort_keys=True,
        )

    def append_journal(self, task_id: str, kind: str, payload: str = "") -> str:
        body = self._journal_body(task_id, kind, payload)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT hash FROM journal WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
            ).fetchone()
            prev = row["hash"] if row else ""
            digest = hashlib.sha256((prev + body).encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO journal (task_id, kind, payload, prev_hash, hash, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, kind, payload[:4000], prev, digest, _utc_now()),
            )
        return digest

    def verify_journal(self, task_id: str) -> bool:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM journal WHERE task_id = ? ORDER BY id ASC", (task_id,)
            ).fetchall()
        prev = ""
        for row in rows:
            if row["prev_hash"] != prev:
                return False
            body = self._journal_body(row["task_id"], row["kind"], row["payload"])
            if hashlib.sha256((prev + body).encode("utf-8")).hexdigest() != row["hash"]:
                return False
            prev = row["hash"]
        return True

    def journal_head(self, task_id: str) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT hash FROM journal WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
            ).fetchone()
        return row["hash"] if row else ""

    # --- Ajanlar arası mailbox ---
    def send_mail(
        self,
        task_id: str,
        sender: str,
        recipient: str,
        subject: str,
        body: str,
    ) -> Dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO agent_mail (task_id, sender, recipient, subject, body, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'unread', ?)",
                (task_id, sender, recipient, subject[:200], body[:8000], now),
            )
            mail_id = int(cur.lastrowid or 0)
        return {
            "id": mail_id,
            "task_id": task_id,
            "sender": sender,
            "recipient": recipient,
            "subject": subject[:200],
            "body": body[:8000],
            "status": "unread",
            "created_at": now,
        }

    def list_mail(
        self,
        task_id: str,
        recipient: Optional[str] = None,
        unread_only: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        query = "SELECT * FROM agent_mail WHERE task_id = ?"
        params: List[Any] = [task_id]
        if recipient:
            query += " AND recipient = ?"
            params.append(recipient)
        if unread_only:
            query += " AND status = 'unread'"
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in reversed(rows)]

    def mark_mail_read(self, mail_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE agent_mail SET status = 'read' WHERE id = ?", (mail_id,))

    # --- Roster öğrenmesi (roller deneyimden öğrenir) ---
    def learn_role(self, project_key: str, role: str, lesson: str) -> None:
        clean = " ".join((lesson or "").split())[:500]
        if not clean or not project_key:
            return
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM roster_learnings WHERE project_key = ? AND role = ? AND lesson = ?",
                (project_key, role, clean),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE roster_learnings SET score = score + 1, updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO roster_learnings (project_key, role, lesson, score, created_at, updated_at) "
                    "VALUES (?, ?, ?, 1, ?, ?)",
                    (project_key, role, clean, now, now),
                )

    def recall_role(self, project_key: str, role: str, limit: int = 4) -> List[Dict[str, Any]]:
        if not project_key:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT lesson, score FROM roster_learnings WHERE project_key = ? AND role = ? "
                "ORDER BY score DESC, updated_at DESC LIMIT ?",
                (project_key, role, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _task_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"] or "",
            "goal": row["goal"],
            "profile": row["profile"],
            "workspace": row["workspace"],
            "test_cmd": row["test_cmd"],
            "status": row["status"],
            "current_stage": row["current_stage"] or "",
            "steps": json.loads(row["steps"] or "[]"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "logs": json.loads(row["logs"] or "[]"),
            "metadata": json.loads(row["metadata"] or "{}"),
        }
