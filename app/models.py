from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pydantic import BaseModel, Field


class ProviderType(StrEnum):
    MOCK = "mock"
    BAIDU = "baidu"
    QUARK = "quark"


class TargetType(StrEnum):
    MOCK_GDRIVE = "mock_gdrive"
    GDRIVE = "gdrive"


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ItemStatus(StrEnum):
    PENDING = "pending"
    SAVED_TO_SOURCE = "saved_to_source"
    TRANSFERRING = "transferring"
    UPLOADED = "uploaded"
    PURGED = "purged"
    SKIPPED = "skipped"
    FAILED = "failed"


class ShareFile(BaseModel):
    file_id: str
    name: str
    path: str
    size: int
    is_dir: bool = False
    md5: str | None = None


class QuotaInfo(BaseModel):
    total_bytes: int
    used_bytes: int

    @property
    def free_bytes(self) -> int:
        return max(0, self.total_bytes - self.used_bytes)


class SavedFileHandle(BaseModel):
    source_file_id: str
    saved_path: str
    saved_fs_id: str
    size: int


class BatchPlan(BaseModel):
    batch_index: int
    items: list[ShareFile]
    total_bytes: int


class PreflightRequest(BaseModel):
    source_provider: ProviderType = ProviderType.MOCK
    target_provider: TargetType = TargetType.MOCK_GDRIVE
    share_url: str
    share_password: str | None = None
    source_cookie: str | None = None
    gdrive_token_json: str | None = None
    target_folder_id: str = "root"
    skip_oversized: bool = True
    proxy_url: str | None = None


class PreflightReport(BaseModel):
    can_proceed: bool
    source_quota: QuotaInfo
    target_quota: QuotaInfo
    total_files: int
    total_size_bytes: int
    transferable_count: int
    transferable_bytes: int
    oversized_files: list[ShareFile] = Field(default_factory=list)
    batches: list[BatchPlan] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class CreateTaskRequest(PreflightRequest):
    name: str | None = None


class TaskItemOut(BaseModel):
    id: int
    task_id: str
    file_id: str
    name: str
    path: str
    size: int
    status: ItemStatus
    batch_index: int
    transferred_bytes: int = 0
    saved_fs_id: str | None = None
    target_file_id: str | None = None
    error_message: str | None = None


class TaskOut(BaseModel):
    id: str
    name: str
    source_provider: ProviderType
    target_provider: TargetType
    share_url: str
    status: TaskStatus
    total_files: int
    completed_files: int
    total_bytes: int
    transferred_bytes: int
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime
    items: list[TaskItemOut] = Field(default_factory=list)
