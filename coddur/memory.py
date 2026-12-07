from __future__ import annotations

"""SAGE-tarzı SQLite FTS5 Kalıcı Proje Hafızası.

WrongStack SAGE mimarisinden esinlenerek: proje içi keşifleri, hata çözümlerini
ve mimari kararları dosya/etiket çapalarıyla SQLite FTS5 üzerinde tutar;
her turda ilgili bağlamı ajanlara geri çağırır.
"""

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_ğüşıöçĞÜŞİÖÇ]{2,}", query)
    if not tokens:
        return ""
    unique = list(dict.fromkeys(tokens))[:12]
    return " OR ".join(f'"{t}"' for t in unique)


class SageMemory:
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
                CREATE TABLE IF NOT EXISTS memory_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    files TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    project_key,
                    kind,
                    title,
                    content,
                    files,
                    content='memory_entries',
                    content_rowid='id'
                )
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory_entries BEGIN
                    INSERT INTO memory_fts(rowid, project_key, kind, title, content, files)
                    VALUES (new.id, new.project_key, new.kind, new.title, new.content, new.files);
                END;
                """
            )

    def remember(
        self,
        project_key: str,
        kind: str,
        title: str,
        content: str,
        files: List[str] | None = None,
    ) -> int:
        files_str = ", ".join(files or [])
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO memory_entries (project_key, kind, title, content, files, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (project_key, kind, title.strip(), content.strip()[:4000], files_str, _utc_now()),
            )
            return int(cur.lastrowid or 0)

    def recall(self, project_key: str, query: str, limit: int = 5) -> List[Dict[str, str]]:
        fts_q = _sanitize_fts_query(query)
        with self._connect() as conn:
            if fts_q:
                rows = conn.execute(
                    """
                    SELECT e.kind, e.title, e.content, e.files, e.created_at
                    FROM memory_fts f
                    JOIN memory_entries e ON e.id = f.rowid
                    WHERE e.project_key = ? AND memory_fts MATCH ?
                    ORDER BY bm25(memory_fts)
                    LIMIT ?
                    """,
                    (project_key, fts_q, limit),
                ).fetchall()
                if rows:
                    return [dict(r) for r in rows]

            rows = conn.execute(
                """
                SELECT kind, title, content, files, created_at
                FROM memory_entries
                WHERE project_key = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (project_key, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def format_recall_block(self, project_key: str, query: str, limit: int = 5) -> str:
        items = self.recall(project_key, query, limit=limit)
        if not items:
            return ""
        lines = ["### Önceki Oturumlardan Proje Hafızası (SAGE FTS5)"]
        for it in items:
            files_part = f" [{it['files']}]" if it["files"] else ""
            lines.append(f"- ({it['kind']}) **{it['title']}**{files_part}: {it['content'][:350]}")
        return "\n".join(lines)
