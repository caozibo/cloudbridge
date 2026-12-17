from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from app.models import QuotaInfo, SavedFileHandle, ShareFile
from app.providers.base import SourceProvider, TargetProvider

MiB = 1024 * 1024
GiB = 1024 * MiB


class MockSourceProvider(SourceProvider):
    """Simulated source netdisk with tight free quota to demonstrate sliding-window transfers."""

    def __init__(
        self,
        total_bytes: int = 10 * GiB,
        initial_used: int = 6 * GiB,
        chunk_delay: float = 0.05,
    ) -> None:
        # Default: 10 GiB total, 6 GiB used -> only 4 GiB free!
        self.total_bytes = total_bytes
        self.used_bytes = initial_used
        self.chunk_delay = chunk_delay
        self._temp_files: dict[str, int] = {}

    async def get_quota(self) -> QuotaInfo:
        return QuotaInfo(total_bytes=self.total_bytes, used_bytes=self.used_bytes)

    async def list_share_files(
        self, share_url: str, password: str | None = None
    ) -> list[ShareFile]:
        # Simulate a share link containing 9.5 GiB across 6 files (including one optional oversized file if url contains "oversized")
        files = [
            ShareFile(file_id="f1", name="01_course_intro.mp4", path="/01_course_intro.mp4", size=1500 * MiB),
            ShareFile(file_id="f2", name="02_architecture.mp4", path="/02_architecture.mp4", size=1800 * MiB),
            ShareFile(file_id="f3", name="03_materials.zip", path="/docs/03_materials.zip", size=900 * MiB),
            ShareFile(file_id="f4", name="04_dataset_part1.tar", path="/data/04_dataset_part1.tar", size=2200 * MiB),
            ShareFile(file_id="f5", name="05_dataset_part2.tar", path="/data/05_dataset_part2.tar", size=2100 * MiB),
            ShareFile(file_id="f6", name="06_slides.pdf", path="/docs/06_slides.pdf", size=350 * MiB),
        ]
        if "oversized" in share_url.lower():
            files.append(
                ShareFile(
                    file_id="f_big",
                    name="99_huge_archive.iso",
                    path="/99_huge_archive.iso",
                    size=5 * GiB,
                )
            )
        return files

    async def save_to_temp(
        self,
        share_url: str,
        password: str | None,
        files: list[ShareFile],
        temp_dir: str,
    ) -> list[SavedFileHandle]:
        batch_size = sum(f.size for f in files)
        if self.used_bytes + batch_size > self.total_bytes:
            raise RuntimeError("Insufficient source netdisk quota for batch save")

        self.used_bytes += batch_size
        handles: list[SavedFileHandle] = []
        for f in files:
            fs_id = f"tmp_{f.file_id}"
            self._temp_files[fs_id] = f.size
            handles.append(
                SavedFileHandle(
                    source_file_id=f.file_id,
                    saved_path=f"{temp_dir.rstrip('/')}/{f.name}",
                    saved_fs_id=fs_id,
                    size=f.size,
                )
            )
        await asyncio.sleep(0.15)
        return handles

    async def stream_file(
        self, handle: SavedFileHandle, chunk_size: int
    ) -> AsyncIterator[bytes]:
        # Stream simulated chunks at fast pace (~8 MiB per 25ms) for responsive UI testing
        remaining = handle.size
        # Scale down sleep for large mock files so a 9 GiB demo completes in ~10 seconds
        sim_chunk = max(chunk_size, 64 * MiB)
        while remaining > 0:
            to_send = min(sim_chunk, remaining)
            if self.chunk_delay > 0:
                await asyncio.sleep(self.chunk_delay)
            yield b"\x00" * min(to_send, 1024)  # avoid allocating 64 MiB dummy buffers in RAM
            remaining -= to_send

    async def delete_and_purge(self, handles: list[SavedFileHandle]) -> None:
        for h in handles:
            size = self._temp_files.pop(h.saved_fs_id, 0)
            self.used_bytes = max(0, self.used_bytes - size)
        await asyncio.sleep(0.1)


class MockTargetProvider(TargetProvider):
    """Simulated Google Drive target."""

    def __init__(self, total_bytes: int = 100 * GiB, initial_used: int = 10 * GiB) -> None:
        self.total_bytes = total_bytes
        self.used_bytes = initial_used
        self._counter = 0

    async def get_quota(self) -> QuotaInfo:
        return QuotaInfo(total_bytes=self.total_bytes, used_bytes=self.used_bytes)

    async def ensure_folder(self, path: str, parent_id: str = "root") -> str:
        return f"mock_folder_{abs(hash((parent_id, path))) % 100000}"

    async def upload_stream(
        self,
        file_name: str,
        total_size: int,
        parent_folder_id: str,
        stream: AsyncIterator[bytes],
        on_progress=None,
    ) -> str:
        uploaded = 0
        # For MockSourceProvider, chunks represent logical size; track logical progress accurately
        async for chunk in stream:
            # MockSourceProvider yields 1 KiB placeholder per sim_chunk; handle both real & mock sizes
            step = max(len(chunk), min(64 * MiB, total_size - uploaded))
            uploaded = min(total_size, uploaded + step)
            if on_progress:
                await on_progress(uploaded)
        self.used_bytes += total_size
        self._counter += 1
        return f"mock_gdrive_file_{self._counter}"
