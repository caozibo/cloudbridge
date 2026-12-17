from pathlib import Path
from pydantic import BaseModel


class Settings(BaseModel):
    """Application settings."""

    app_name: str = "CloudBridge"
    data_dir: Path = Path("data")
    db_path: Path = Path("data/cloudbridge.db")
    client_secrets_path: Path = Path("data/client_secrets.json")
    gdrive_token_path: Path = Path("data/token.json")
    chunk_size_bytes: int = 32 * 1024 * 1024  # 32 MiB Google Drive resumable chunk
    max_concurrent_files: int = 3  # Concurrent file transfers within a batch
    safety_margin_ratio: float = 0.90  # Use at most 90% of free source quota per batch
    temp_dir_name: str = "/_cloudbridge_tmp"
    proxy_url: str | None = None


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
