from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.core.engine import TransferEngine
from app.core.planner import pack_batches, run_preflight
from app.database import Database
from app.models import (
    CreateTaskRequest,
    ItemStatus,
    ProviderType,
    ShareFile,
    TargetType,
    TaskStatus,
)
from app.providers.mock_source import GiB, MiB, MockSourceProvider, MockTargetProvider


def test_pack_batches_respects_budget():
    files = [
        ShareFile(file_id="1", name="a.bin", path="/a.bin", size=600 * MiB),
        ShareFile(file_id="2", name="b.bin", path="/b.bin", size=500 * MiB),
        ShareFile(file_id="3", name="c.bin", path="/c.bin", size=400 * MiB),
        ShareFile(file_id="4", name="d.bin", path="/d.bin", size=300 * MiB),
    ]
    batches = pack_batches(files, max_batch_bytes=1000 * MiB)
    assert len(batches) == 2
    assert all(b.total_bytes <= 1000 * MiB for b in batches)
    assert sum(len(b.items) for b in batches) == 4


@pytest.mark.asyncio
async def test_preflight_detects_oversized_file():
    source = MockSourceProvider(
        total_bytes=10 * GiB, initial_used=6 * GiB, chunk_delay=0.0
    )  # 4 GiB free
    target = MockTargetProvider(total_bytes=100 * GiB, initial_used=0)

    report_skip = await run_preflight(
        source, target, share_url="https://pan.baidu.com/s/oversized", skip_oversized=True
    )
    assert report_skip.can_proceed is True
    assert len(report_skip.oversized_files) == 1
    assert len(report_skip.warnings) == 1

    report_strict = await run_preflight(
        source, target, share_url="https://pan.baidu.com/s/oversized", skip_oversized=False
    )
    assert report_strict.can_proceed is False
    assert len(report_strict.errors) == 1


@pytest.mark.asyncio
async def test_sliding_window_engine_completes_and_purges_quota(tmp_path: Path):
    db = Database(db_path=tmp_path / "test.db")
    engine = TransferEngine(db)
    source = MockSourceProvider(
        total_bytes=10 * GiB, initial_used=6 * GiB, chunk_delay=0.0
    )  # 4 GiB free
    target = MockTargetProvider(total_bytes=100 * GiB, initial_used=0)

    req = CreateTaskRequest(
        name="Test Sliding Transfer",
        source_provider=ProviderType.MOCK,
        target_provider=TargetType.MOCK_GDRIVE,
        share_url="https://pan.baidu.com/s/demo",
    )
    task = await engine.create_and_start_task(req, source, target)

    # Wait for background task to complete
    for _ in range(100):
        current = db.get_task(task.id)
        assert current is not None
        if current.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            break
        await asyncio.sleep(0.1)

    final_task = db.get_task(task.id)
    assert final_task is not None
    assert final_task.status == TaskStatus.COMPLETED
    assert final_task.completed_files == final_task.total_files
    assert all(item.status == ItemStatus.PURGED for item in final_task.items)
    # Source quota must be restored back to initial_used (6 GiB) after purging temp files
    quota_after = await source.get_quota()
    assert quota_after.used_bytes == 6 * GiB
    # Target quota should have received all transferred bytes
    target_quota_after = await target.get_quota()
    assert target_quota_after.used_bytes == final_task.total_bytes
