from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.config import settings
from app.models import ItemStatus, ProviderType, TargetType, TaskItemOut, TaskOut, TaskStatus


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Lightweight SQLite persistence for transfer tasks and per-file state."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or settings.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    source_provider TEXT NOT NULL,
                    target_provider TEXT NOT NULL,
                    share_url TEXT NOT NULL,
                    share_password TEXT,
                    status TEXT NOT NULL,
                    total_files INTEGER NOT NULL DEFAULT 0,
                    completed_files INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    transferred_bytes INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    batch_index INTEGER NOT NULL DEFAULT 0,
                    transferred_bytes INTEGER NOT NULL DEFAULT 0,
                    saved_fs_id TEXT,
                    target_file_id TEXT,
                    error_message TEXT,
                    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );
                """
            )

    def create_task(
        self,
        task_id: str,
        name: str,
        source_provider: ProviderType,
        target_provider: TargetType,
        share_url: str,
        share_password: str | None,
        total_files: int,
        total_bytes: int,
    ) -> None:
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, name, source_provider, target_provider, share_url, share_password,
                    status, total_files, completed_files, total_bytes, transferred_bytes,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?)
                """,
                (
                    task_id,
                    name,
                    source_provider.value,
                    target_provider.value,
                    share_url,
                    share_password,
                    TaskStatus.PENDING.value,
                    total_files,
                    total_bytes,
                    now,
                    now,
                ),
            )

    def add_task_items(
        self,
        task_id: str,
        items: list[tuple[str, str, str, int, ItemStatus, int]],
    ) -> None:
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO task_items (
                    task_id, file_id, name, path, size, status, batch_index
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (task_id, fid, name, path, size, status.value, batch_idx)
                    for fid, name, path, size, status, batch_idx in items
                ],
            )

    def update_task_status(
        self,
        task_id: str,
        status: TaskStatus,
        error_message: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (status.value, error_message, _utc_now(), task_id),
            )

    def update_task_progress(
        self,
        task_id: str,
        completed_files: int,
        transferred_bytes: int,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET completed_files = ?, transferred_bytes = ?, updated_at = ?
                WHERE id = ?
                """,
                (completed_files, transferred_bytes, _utc_now(), task_id),
            )

    def update_item(
        self,
        item_id: int,
        *,
        status: ItemStatus | None = None,
        transferred_bytes: int | None = None,
        saved_fs_id: str | None = None,
        target_file_id: str | None = None,
        error_message: str | None = None,
    ) -> None:
        fields: list[str] = []
        values: list[object] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status.value)
        if transferred_bytes is not None:
            fields.append("transferred_bytes = ?")
            values.append(transferred_bytes)
        if saved_fs_id is not None:
            fields.append("saved_fs_id = ?")
            values.append(saved_fs_id)
        if target_file_id is not None:
            fields.append("target_file_id = ?")
            values.append(target_file_id)
        if error_message is not None:
            fields.append("error_message = ?")
            values.append(error_message)
        if not fields:
            return
        values.append(item_id)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE task_items SET {', '.join(fields)} WHERE id = ?",
                values,
            )

    def list_tasks(self) -> list[TaskOut]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC"
            ).fetchall()
            return [self._row_to_task(row, items=[]) for row in rows]

    def get_task(self, task_id: str) -> TaskOut | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if not row:
                return None
            item_rows = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? ORDER BY batch_index, id",
                (task_id,),
            ).fetchall()
            items = [self._row_to_item(r) for r in item_rows]
            return self._row_to_task(row, items=items)

    def _row_to_task(self, row: sqlite3.Row, items: list[TaskItemOut]) -> TaskOut:
        return TaskOut(
            id=row["id"],
            name=row["name"],
            source_provider=ProviderType(row["source_provider"]),
            target_provider=TargetType(row["target_provider"]),
            share_url=row["share_url"],
            status=TaskStatus(row["status"]),
            total_files=row["total_files"],
            completed_files=row["completed_files"],
            total_bytes=row["total_bytes"],
            transferred_bytes=row["transferred_bytes"],
            error_message=row["error_message"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            items=items,
        )

    def _row_to_item(self, row: sqlite3.Row) -> TaskItemOut:
        return TaskItemOut(
            id=row["id"],
            task_id=row["task_id"],
            file_id=row["file_id"],
            name=row["name"],
            path=row["path"],
            size=row["size"],
            status=ItemStatus(row["status"]),
            batch_index=row["batch_index"],
            transferred_bytes=row["transferred_bytes"],
            saved_fs_id=row["saved_fs_id"],
            target_file_id=row["target_file_id"],
            error_message=row["error_message"],
        )
