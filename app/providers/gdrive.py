from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from app.models import QuotaInfo
from app.providers.base import TargetProvider

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
GDRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]


class GoogleDriveProvider(TargetProvider):
    """Google Drive target using OAuth2 credentials and async Resumable Upload."""

    def __init__(self, token_json: str, proxy_url: str | None = None) -> None:
        info = json.loads(token_json)
        self.creds = Credentials.from_authorized_user_info(info, scopes=GDRIVE_SCOPES)
        self.proxy_url = proxy_url or None
        self._folder_cache: dict[tuple[str, str], str] = {}
        self._folder_lock = asyncio.Lock()

    def _get_access_token(self) -> str:
        if not self.creds.valid:
            if self.creds.expired and self.creds.refresh_token:
                self.creds.refresh(Request())
            else:
                raise RuntimeError("Google Drive OAuth token is invalid or expired.")
        if not self.creds.token:
            raise RuntimeError("Missing Google Drive access token.")
        return self.creds.token

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._get_access_token()}"}

    def _client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, proxy=self.proxy_url)

    async def get_quota(self) -> QuotaInfo:
        async with self._client(30.0) as client:
            resp = await client.get(
                f"{DRIVE_API_BASE}/about",
                params={"fields": "storageQuota"},
                headers=self._auth_headers(),
            )
            resp.raise_for_status()
            quota = resp.json().get("storageQuota", {})
            limit = int(quota.get("limit", 15 * 1024**3))
            usage = int(quota.get("usage", 0))
            return QuotaInfo(total_bytes=limit, used_bytes=usage)

    async def ensure_folder(self, path: str, parent_id: str = "root") -> str:
        async with self._folder_lock:
            parts = [p for p in path.strip("/").split("/") if p]
            current_parent = parent_id
            async with self._client(30.0) as client:
                for part in parts:
                    cache_key = (current_parent, part)
                    if cache_key in self._folder_cache:
                        current_parent = self._folder_cache[cache_key]
                        continue

                    escaped = part.replace("'", "\\'")
                    q = (
                        f"name = '{escaped}' and '{current_parent}' in parents "
                        "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
                    )
                    resp = await client.get(
                        f"{DRIVE_API_BASE}/files",
                        params={"q": q, "fields": "files(id, name)", "pageSize": 1},
                        headers=self._auth_headers(),
                    )
                    resp.raise_for_status()
                    existing = resp.json().get("files", [])
                    if existing:
                        folder_id = existing[0]["id"]
                    else:
                        create_resp = await client.post(
                            f"{DRIVE_API_BASE}/files",
                            headers={**self._auth_headers(), "Content-Type": "application/json"},
                            json={
                                "name": part,
                                "mimeType": "application/vnd.google-apps.folder",
                                "parents": [current_parent],
                            },
                        )
                        create_resp.raise_for_status()
                        folder_id = create_resp.json()["id"]

                    self._folder_cache[cache_key] = folder_id
                    current_parent = folder_id
            return current_parent

    async def upload_stream(
        self,
        file_name: str,
        total_size: int,
        parent_folder_id: str,
        stream: AsyncIterator[bytes],
        on_progress=None,
    ) -> str:
        async with self._client(120.0) as client:
            # 1. Initiate resumable upload session
            init_resp = await client.post(
                f"{DRIVE_UPLOAD_BASE}/files",
                params={"uploadType": "resumable"},
                headers={
                    **self._auth_headers(),
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(total_size),
                },
                json={"name": file_name, "parents": [parent_folder_id]},
            )
            init_resp.raise_for_status()
            upload_uri = init_resp.headers["Location"]

            # 2. Stream chunks via Content-Range PUT requests
            offset = 0
            async for chunk in stream:
                if not chunk:
                    continue
                end = offset + len(chunk) - 1
                put_resp = await client.put(
                    upload_uri,
                    headers={
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end}/{total_size}",
                    },
                    content=chunk,
                )
                if put_resp.status_code not in (200, 201, 308):
                    put_resp.raise_for_status()

                offset += len(chunk)
                if on_progress:
                    await on_progress(offset)

                if put_resp.status_code in (200, 201):
                    return put_resp.json()["id"]

            raise RuntimeError(f"Resumable upload ended before completion for {file_name}")
