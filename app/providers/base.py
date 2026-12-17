from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from app.models import QuotaInfo, SavedFileHandle, ShareFile


class SourceProvider(ABC):
    """Abstract interface for source netdisks (Baidu, Quark, Mock, etc.)."""

    @abstractmethod
    async def get_quota(self) -> QuotaInfo:
        """Return total and used quota in bytes for the authenticated source account."""

    @abstractmethod
    async def list_share_files(
        self, share_url: str, password: str | None = None
    ) -> list[ShareFile]:
        """Parse a share link and return a flat list of files (excluding directories)."""

    @abstractmethod
    async def save_to_temp(
        self,
        share_url: str,
        password: str | None,
        files: list[ShareFile],
        temp_dir: str,
    ) -> list[SavedFileHandle]:
        """Save the specified files from the share link into the user's temp directory."""

    @abstractmethod
    async def stream_file(
        self, handle: SavedFileHandle, chunk_size: int
    ) -> AsyncIterator[bytes]:
        """Yield file bytes sequentially as an async stream without full disk buffering."""

    @abstractmethod
    async def delete_and_purge(self, handles: list[SavedFileHandle]) -> None:
        """Delete temporary files AND purge them from recycle bin to immediately free quota."""


class TargetProvider(ABC):
    """Abstract interface for target cloud storage (Google Drive, Mock)."""

    @abstractmethod
    async def get_quota(self) -> QuotaInfo:
        """Return total and used quota in bytes for the target account."""

    @abstractmethod
    async def ensure_folder(self, path: str, parent_id: str = "root") -> str:
        """Create nested folders if needed and return the leaf folder ID."""

    @abstractmethod
    async def upload_stream(
        self,
        file_name: str,
        total_size: int,
        parent_folder_id: str,
        stream: AsyncIterator[bytes],
        on_progress=None,
    ) -> str:
        """Upload a byte stream using resumable upload and return the created file ID."""
