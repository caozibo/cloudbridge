from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlparse

import httpx

from app.models import QuotaInfo, SavedFileHandle, ShareFile
from app.providers.base import SourceProvider

QUARK_API_BASE = "https://drive-pc.quark.cn/1/clouddrive"
QUARK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
QUARK_PC_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) quark-cloud-drive/2.5.20 "
    "Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 Safari/537.36 Channel/pckk_other_ch"
)


def extract_quark_pwd_id(share_url: str) -> tuple[str, str | None]:
    """Extract Quark share pwd_id and optional passcode from URL."""
    parsed = urlparse(share_url.strip())
    qs = parse_qs(parsed.query)
    pwd = qs.get("pwd", [None])[0]
    match = re.search(r"/s/([A-Za-z0-9]+)", parsed.path)
    if not match:
        raise ValueError(f"无法从链接中解析夸克网盘 pwd_id: {share_url}")
    return match.group(1), pwd


class QuarkNetdiskProvider(SourceProvider):
    """Quark Netdisk provider using user Cookie."""

    def __init__(self, cookie: str, proxy_url: str | None = None) -> None:
        self.cookie = re.sub(r"[\r\n]+", " ", cookie).strip()
        self.proxy_url = proxy_url or None
        # share_url -> (pwd_id, stoken, {fid: share_fid_token})
        self._share_ctx: dict[str, tuple[str, str, dict[str, str]]] = {}

    def _headers(self) -> dict[str, str]:
        return {
            "Cookie": self.cookie,
            "User-Agent": QUARK_UA,
            "Referer": "https://pan.quark.cn/",
            "Accept": "application/json, text/plain, */*",
        }

    def _client(
        self, headers: dict[str, str] | None = None, timeout: float = 30.0
    ) -> httpx.AsyncClient:
        # Keep Quark traffic direct (trust_env=False) so domestic CDN doesn't go through VPN
        return httpx.AsyncClient(
            headers=headers or self._headers(),
            timeout=timeout,
            proxy=None,
            trust_env=False,
            follow_redirects=True,
        )

    async def get_quota(self) -> QuotaInfo:
        async with self._client() as client:
            resp = await client.get(
                f"{QUARK_API_BASE}/member",
                params={"pr": "ucpro", "fr": "pc", "fetch_subscribe": "true", "_ch": "home"},
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("code", -1) != 0:
                raise RuntimeError(f"获取夸克网盘容量失败 (请检查 Cookie): {data}")
            info = data.get("data", {})
            return QuotaInfo(
                total_bytes=int(info.get("total_capacity", 0)),
                used_bytes=int(info.get("use_capacity", 0)),
            )

    async def _init_share_token(
        self, client: httpx.AsyncClient, share_url: str, password: str | None
    ) -> tuple[str, str, dict[str, str]]:
        pwd_id, url_pwd = extract_quark_pwd_id(share_url)
        passcode = password or url_pwd or ""
        resp = await client.post(
            f"{QUARK_API_BASE}/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json={"pwd_id": pwd_id, "passcode": passcode},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code", -1) != 0:
            raise RuntimeError(f"夸克分享链接校验失败: {data}")
        stoken = data.get("data", {}).get("stoken")
        if not stoken:
            raise RuntimeError("未能获取夸克分享 stoken。")
        ctx = (pwd_id, stoken, {})
        self._share_ctx[share_url] = ctx
        return ctx

    async def list_share_files(
        self, share_url: str, password: str | None = None
    ) -> list[ShareFile]:
        async with self._client() as client:
            pwd_id, stoken, token_map = await self._init_share_token(client, share_url, password)
            files: list[ShareFile] = []

            async def _walk(pdir_fid: str, rel_prefix: str) -> None:
                page = 1
                while True:
                    resp = await client.get(
                        f"{QUARK_API_BASE}/share/sharepage/detail",
                        params={
                            "pr": "ucpro",
                            "fr": "pc",
                            "pwd_id": pwd_id,
                            "stoken": stoken,
                            "pdir_fid": pdir_fid,
                            "force": 0,
                            "_page": page,
                            "_size": 100,
                            "_sort": "file_type:asc,updated_at:desc",
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    if data.get("code", -1) != 0:
                        raise RuntimeError(f"获取夸克分享列表失败: {data}")

                    entries = data.get("data", {}).get("list", [])
                    if not entries:
                        break

                    for entry in entries:
                        fid = str(entry["fid"])
                        name = entry["file_name"]
                        is_dir = bool(entry.get("dir", False)) or int(entry.get("file_type", 1)) == 0
                        full_path = f"{rel_prefix}/{name}"
                        if entry.get("share_fid_token"):
                            token_map[fid] = entry["share_fid_token"]

                        if is_dir:
                            await _walk(fid, full_path)
                        else:
                            files.append(
                                ShareFile(
                                    file_id=fid,
                                    name=name,
                                    path=full_path,
                                    size=int(entry.get("size", 0)),
                                    is_dir=False,
                                    md5=entry.get("md5"),
                                )
                            )

                    if len(entries) < 100:
                        break
                    page += 1

            await _walk("0", "")
            return files

    async def _ensure_dir_fid(
        self, client: httpx.AsyncClient, temp_dir: str
    ) -> str:
        parts = [p for p in temp_dir.strip("/").split("/") if p]
        parent_fid = "0"
        for part in parts:
            list_resp = await client.get(
                f"{QUARK_API_BASE}/file/sort",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "pdir_fid": parent_fid,
                    "_page": 1,
                    "_size": 100,
                    "_sort": "file_type:asc,updated_at:desc",
                },
            )
            list_resp.raise_for_status()
            existing = next(
                (
                    str(e["fid"])
                    for e in list_resp.json().get("data", {}).get("list", [])
                    if e.get("file_name") == part and (bool(e.get("dir")) or e.get("file_type") == 0)
                ),
                None,
            )
            if existing:
                parent_fid = existing
                continue

            create_resp = await client.post(
                f"{QUARK_API_BASE}/file",
                params={"pr": "ucpro", "fr": "pc"},
                json={
                    "pdir_fid": parent_fid,
                    "file_name": part,
                    "dir_path": "",
                    "dir_init_lock": False,
                },
            )
            create_resp.raise_for_status()
            cdata = create_resp.json()
            if cdata.get("code", -1) != 0:
                raise RuntimeError(f"创建夸克临时目录失败: {cdata}")
            parent_fid = str(cdata["data"]["fid"])
        return parent_fid

    async def _wait_task(self, client: httpx.AsyncClient, task_id: str) -> None:
        for retry_idx in range(30):
            resp = await client.get(
                f"{QUARK_API_BASE}/task",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "task_id": task_id,
                    "retry_index": retry_idx,
                },
            )
            resp.raise_for_status()
            tdata = resp.json().get("data", {})
            status = tdata.get("status")
            if status == 2:
                return
            if status == 3:
                raise RuntimeError(f"夸克异步任务失败: {tdata}")
            await asyncio.sleep(0.5)

    async def save_to_temp(
        self,
        share_url: str,
        password: str | None,
        files: list[ShareFile],
        temp_dir: str,
    ) -> list[SavedFileHandle]:
        async with self._client() as client:
            if share_url not in self._share_ctx:
                await self.list_share_files(share_url, password)
            pwd_id, stoken, token_map = self._share_ctx[share_url]

            to_pdir_fid = await self._ensure_dir_fid(client, temp_dir)

            for i in range(0, len(files), 50):
                chunk = files[i : i + 50]
                fid_list = [f.file_id for f in chunk]
                fid_token_list = [token_map.get(f.file_id, "") for f in chunk]
                resp = await client.post(
                    f"{QUARK_API_BASE}/share/sharepage/save",
                    params={"pr": "ucpro", "fr": "pc"},
                    json={
                        "fid_list": fid_list,
                        "fid_token_list": fid_token_list,
                        "to_pdir_fid": to_pdir_fid,
                        "pwd_id": pwd_id,
                        "stoken": stoken,
                        "pdir_fid": "0",
                        "scene": "link",
                    },
                )
                resp.raise_for_status()
                sdata = resp.json()
                if sdata.get("code", -1) != 0:
                    raise RuntimeError(f"转存至夸克临时目录失败: {sdata}")
                task_id = sdata.get("data", {}).get("task_id")
                if task_id:
                    await self._wait_task(client, str(task_id))

            # List saved directory to map exact fids
            by_name = {f.name: f for f in files}
            handles: list[SavedFileHandle] = []
            page = 1
            while True:
                list_resp = await client.get(
                    f"{QUARK_API_BASE}/file/sort",
                    params={
                        "pr": "ucpro",
                        "fr": "pc",
                        "pdir_fid": to_pdir_fid,
                        "_page": page,
                        "_size": 100,
                        "_sort": "file_type:asc,updated_at:desc",
                    },
                )
                list_resp.raise_for_status()
                entries = list_resp.json().get("data", {}).get("list", [])
                if not entries:
                    break
                for entry in entries:
                    fname = entry.get("file_name", "")
                    orig = by_name.get(fname)
                    if orig:
                        handles.append(
                            SavedFileHandle(
                                source_file_id=orig.file_id,
                                saved_path=f"{temp_dir.rstrip('/')}/{fname}",
                                saved_fs_id=str(entry["fid"]),
                                size=orig.size,
                            )
                        )
                if len(entries) < 100:
                    break
                page += 1

            return handles

    async def stream_file(
        self, handle: SavedFileHandle, chunk_size: int
    ) -> AsyncIterator[bytes]:
        async with self._client(timeout=180.0) as client:
            dl_resp = None
            for ua in (QUARK_PC_UA, QUARK_UA):
                dl_resp = await client.post(
                    f"{QUARK_API_BASE}/file/download",
                    params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
                    headers={**self._headers(), "User-Agent": ua},
                    json={"fids": [handle.saved_fs_id]},
                )
                if dl_resp.status_code < 400:
                    break
            assert dl_resp is not None
            if dl_resp.status_code >= 400:
                raise RuntimeError(
                    f"获取夸克下载直链失败 (HTTP {dl_resp.status_code}): {dl_resp.text[:300]}"
                )
            ddata = dl_resp.json()
            if ddata.get("code", -1) != 0 or not ddata.get("data"):
                raise RuntimeError(f"获取夸克下载直链失败: {ddata}")
            dl_url = ddata["data"][0].get("download_url")
            if not dl_url:
                raise RuntimeError("夸克未返回 download_url。")

            offset = 0
            while offset < handle.size:
                end = min(handle.size - 1, offset + chunk_size - 1)
                chunk = await self._fetch_range_with_retry(client, dl_url, offset, end)
                yield chunk
                offset += len(chunk)

    async def _fetch_range_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        start: int,
        end: int,
        retries: int = 3,
    ) -> bytes:
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                resp = await client.get(
                    url,
                    headers={"Range": f"bytes={start}-{end}"},
                )
                if resp.status_code in (200, 206):
                    return resp.content
                resp.raise_for_status()
            except Exception as exc:
                last_exc = exc
                await asyncio.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"夸克分片 {start}-{end} 下载失败: {last_exc}")

    async def delete_and_purge(self, handles: list[SavedFileHandle]) -> None:
        if not handles:
            return
        async with self._client() as client:
            target_fids = [h.saved_fs_id for h in handles]
            del_resp = await client.post(
                f"{QUARK_API_BASE}/file/delete",
                params={"pr": "ucpro", "fr": "pc"},
                json={"action_type": 2, "filelist": target_fids, "exclude_fids": []},
            )
            del_resp.raise_for_status()
            task_id = del_resp.json().get("data", {}).get("task_id")
            if task_id:
                await self._wait_task(client, str(task_id))

            await asyncio.sleep(0.3)
            rec_resp = await client.get(
                f"{QUARK_API_BASE}/file/recycle/list",
                params={"pr": "ucpro", "fr": "pc", "_page": 1, "_size": 100},
            )
            rec_resp.raise_for_status()
            recycle_items = rec_resp.json().get("data", {}).get("list", [])
            target_set = set(target_fids)
            purge_record_ids = [
                str(item["record_id"])
                for item in recycle_items
                if str(item.get("fid", "")) in target_set and item.get("record_id")
            ]
            if purge_record_ids:
                purge_resp = await client.post(
                    f"{QUARK_API_BASE}/file/recycle/remove",
                    params={"pr": "ucpro", "fr": "pc"},
                    json={"select_mode": 1, "record_ids": purge_record_ids},
                )
                if purge_resp.status_code >= 400:
                    raise RuntimeError(
                        f"清理夸克回收站失败 (HTTP {purge_resp.status_code}): {purge_resp.text[:200]}"
                    )
