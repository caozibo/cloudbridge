from __future__ import annotations

import asyncio
import posixpath
import uuid

from app.config import settings
from app.core.planner import run_preflight
from app.database import Database
from app.models import (
    CreateTaskRequest,
    ItemStatus,
    SavedFileHandle,
    ShareFile,
    TaskOut,
    TaskStatus,
)
from app.providers.base import SourceProvider, TargetProvider


class TransferEngine:
    """Executes sliding-window transfers: Save Batch -> Stream to Target -> Purge Source."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._running_tasks: dict[str, asyncio.Task[None]] = {}

    async def create_and_start_task(
        self,
        req: CreateTaskRequest,
        source: SourceProvider,
        target: TargetProvider,
    ) -> TaskOut:
        report = await run_preflight(
            source=source,
            target=target,
            share_url=req.share_url,
            share_password=req.share_password,
            skip_oversized=req.skip_oversized,
        )
        if not report.can_proceed:
            raise ValueError("; ".join(report.errors) or "Preflight check failed.")

        task_id = uuid.uuid4().hex[:12]
        task_name = req.name or f"Transfer {task_id}"

        self.db.create_task(
            task_id=task_id,
            name=task_name,
            source_provider=req.source_provider,
            target_provider=req.target_provider,
            share_url=req.share_url,
            share_password=req.share_password,
            total_files=report.transferable_count,
            total_bytes=report.transferable_bytes,
        )

        item_rows: list[tuple[str, str, str, int, ItemStatus, int]] = []
        for batch in report.batches:
            for f in batch.items:
                item_rows.append(
                    (f.file_id, f.name, f.path, f.size, ItemStatus.PENDING, batch.batch_index)
                )
        for f in report.oversized_files:
            item_rows.append((f.file_id, f.name, f.path, f.size, ItemStatus.SKIPPED, -1))

        self.db.add_task_items(task_id, item_rows)

        bg_task = asyncio.create_task(
            self._execute_task(
                task_id=task_id,
                share_url=req.share_url,
                share_password=req.share_password,
                target_folder_id=req.target_folder_id,
                source=source,
                target=target,
            )
        )
        self._running_tasks[task_id] = bg_task
        bg_task.add_done_callback(lambda _: self._running_tasks.pop(task_id, None))

        task = self.db.get_task(task_id)
        assert task is not None
        return task

    def cancel_task(self, task_id: str) -> bool:
        bg_task = self._running_tasks.get(task_id)
        if bg_task and not bg_task.done():
            bg_task.cancel()
            return True
        return False

    async def _execute_task(
        self,
        task_id: str,
        share_url: str,
        share_password: str | None,
        target_folder_id: str,
        source: SourceProvider,
        target: TargetProvider,
    ) -> None:
        self.db.update_task_status(task_id, TaskStatus.RUNNING)
        task = self.db.get_task(task_id)
        if not task:
            return

        # Group pending items by batch_index
        batches: dict[int, list] = {}
        for item in task.items:
            if item.status == ItemStatus.PENDING:
                batches.setdefault(item.batch_index, []).append(item)

        completed_files = 0
        total_transferred_before_current = 0
        temp_dir = f"{settings.temp_dir_name}/{task_id}"

        try:
            for batch_idx in sorted(batches.keys()):
                batch_items = batches[batch_idx]
                share_files = [
                    ShareFile(file_id=i.file_id, name=i.name, path=i.path, size=i.size)
                    for i in batch_items
                ]

                # 1. Verify source free quota before saving batch
                quota = await source.get_quota()
                batch_size = sum(i.size for i in batch_items)
                if batch_size > quota.free_bytes:
                    raise RuntimeError(
                        f"Batch {batch_idx} requires {batch_size} bytes, "
                        f"but source only has {quota.free_bytes} bytes free."
                    )

                # 2. Save batch to source temp folder
                handles: list[SavedFileHandle] = await source.save_to_temp(
                    share_url=share_url,
                    password=share_password,
                    files=share_files,
                    temp_dir=temp_dir,
                )
                handle_by_fid = {h.source_file_id: h for h in handles}

                for item in batch_items:
                    handle = handle_by_fid.get(item.file_id)
                    if not handle:
                        raise RuntimeError(
                            f"转存至临时目录后未找到文件 {item.name} (file_id={item.file_id})"
                        )
                    self.db.update_item(
                        item.id,
                        status=ItemStatus.SAVED_TO_SOURCE,
                        saved_fs_id=handle.saved_fs_id,
                    )

                # 3. Stream files concurrently within batch, then always purge temp files
                transfer_failed = False
                sem = asyncio.Semaphore(settings.max_concurrent_files)
                in_flight_bytes: dict[int, int] = {}

                async def _transfer_one(item) -> None:
                    nonlocal completed_files, total_transferred_before_current
                    handle = handle_by_fid[item.file_id]
                    async with sem:
                        self.db.update_item(item.id, status=ItemStatus.TRANSFERRING)
                        in_flight_bytes[item.id] = 0

                        rel_dir = posixpath.dirname(item.path).lstrip("/")
                        dest_folder_id = target_folder_id
                        if rel_dir:
                            dest_folder_id = await target.ensure_folder(
                                rel_dir, parent_id=target_folder_id
                            )

                        async def _on_progress(uploaded: int, _item_id: int = item.id) -> None:
                            in_flight_bytes[_item_id] = uploaded
                            self.db.update_item(_item_id, transferred_bytes=uploaded)
                            self.db.update_task_progress(
                                task_id,
                                completed_files,
                                total_transferred_before_current + sum(in_flight_bytes.values()),
                            )

                        target_file_id = await target.upload_stream(
                            file_name=item.name,
                            total_size=item.size,
                            parent_folder_id=dest_folder_id,
                            stream=source.stream_file(handle, settings.chunk_size_bytes),
                            on_progress=_on_progress,
                        )

                        in_flight_bytes.pop(item.id, None)
                        completed_files += 1
                        total_transferred_before_current += item.size
                        self.db.update_item(
                            item.id,
                            status=ItemStatus.UPLOADED,
                            transferred_bytes=item.size,
                            target_file_id=target_file_id,
                        )
                        self.db.update_task_progress(
                            task_id,
                            completed_files,
                            total_transferred_before_current + sum(in_flight_bytes.values()),
                        )

                try:
                    await asyncio.gather(*(_transfer_one(item) for item in batch_items))
                except Exception:
                    transfer_failed = True
                    raise
                finally:
                    # 4. Always delete & purge recycle bin to release source quota
                    if handles:
                        try:
                            await source.delete_and_purge(handles)
                            for item in batch_items:
                                current_task = self.db.get_task(task_id)
                                if current_task:
                                    matched = next(
                                        (x for x in current_task.items if x.id == item.id), None
                                    )
                                    if matched and matched.status == ItemStatus.UPLOADED:
                                        self.db.update_item(item.id, status=ItemStatus.PURGED)
                        except Exception:
                            if not transfer_failed:
                                raise

            self.db.update_task_status(task_id, TaskStatus.COMPLETED)
        except asyncio.CancelledError:
            self.db.update_task_status(task_id, TaskStatus.CANCELLED, "Cancelled by user")
            raise
        except Exception as exc:
            self.db.update_task_status(task_id, TaskStatus.FAILED, str(exc))
