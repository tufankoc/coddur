from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskStore:
    """Yerel SQLite görev deposu.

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
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    test_cmd TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    logs TEXT DEFAULT '[]',
                    metadata TEXT DEFAULT '{}'
                )
                """
            )

    def create_task(
        self,
        goal: str,
        profile: str,
        workspace: str,
        test_cmd: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        task_id = uuid.uuid4().hex[:10]
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (id, goal, profile, workspace, test_cmd, status, created_at, updated_at, logs, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    goal,
                    profile,
                    workspace,
                    test_cmd,
                    "queued",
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
        return self._row_to_dict(row) if row else None

    def list_tasks(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def update_status(self, task_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (status, _utc_now(), task_id),
            )

    def append_log(self, task_id: str, message: str) -> None:
        task = self.get_task(task_id)
        if not task:
            return
        logs = task["logs"]
        logs.append({"ts": _utc_now(), "msg": message})
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET logs = ?, updated_at = ? WHERE id = ?",
                (json.dumps(logs, ensure_ascii=False), _utc_now(), task_id),
            )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "goal": row["goal"],
            "profile": row["profile"],
            "workspace": row["workspace"],
            "test_cmd": row["test_cmd"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "logs": json.loads(row["logs"] or "[]"),
            "metadata": json.loads(row["metadata"] or "{}"),
        }
