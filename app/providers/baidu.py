from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlparse

import httpx

from app.models import QuotaInfo, SavedFileHandle, ShareFile
from app.providers.base import SourceProvider

PAN_BASE = "https://pan.baidu.com"
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DOWNLOAD_UA = "netdisk;2.2.51.6;netdisk;10.0.19041;PC;android-android"
FALLBACK_DOWNLOAD_UA = "netdisk;7.0.3.2;PC;PC-Windows;10.0.19041;WindowsBaiduYunGuanJia"


def extract_surl(share_url: str) -> tuple[str, str | None]:
    """Extract Baidu share surl (without leading '1') and optional pwd from URL."""
    parsed = urlparse(share_url.strip())
    qs = parse_qs(parsed.query)
    pwd = qs.get("pwd", [None])[0]

    if "surl" in qs and qs["surl"]:
        surl = qs["surl"][0]
        return (surl[1:] if surl.startswith("1") and len(surl) > 8 else surl), pwd

    match = re.search(r"/s/([A-Za-z0-9_-]+)", parsed.path)
    if not match:
        raise ValueError(f"无法从链接中解析百度网盘 surl: {share_url}")
    code = match.group(1)
    surl = code[1:] if code.startswith("1") else code
    return surl, pwd


class BaiduNetdiskProvider(SourceProvider):
    """Baidu Netdisk provider using user Cookie (BDUSS / STOKEN)."""

    def __init__(self, cookie: str, proxy_url: str | None = None) -> None:
        self.cookie = re.sub(r"[\r\n]+", " ", cookie).strip()
        self.proxy_url = proxy_url or None
        self._bdstoken: str | None = None
        self._share_ctx: dict[str, tuple[str, str, str]] = {}  # share_url -> (shareid, uk, bdclnd)

    def _web_headers(self, extra_cookie: str | None = None) -> dict[str, str]:
        cookie_val = self.cookie
        if extra_cookie:
            cookie_val = f"{cookie_val}; {extra_cookie}"
        return {
            "Cookie": cookie_val,
            "User-Agent": WEB_UA,
            "Referer": f"{PAN_BASE}/",
        }

    def _client(
        self, headers: dict[str, str] | None = None, timeout: float = 30.0
    ) -> httpx.AsyncClient:
        # Keep Baidu traffic direct (trust_env=False) so foreign VPN proxies don't trigger 403 or slow down downloads
        return httpx.AsyncClient(
            headers=headers or self._web_headers(),
            timeout=timeout,
            proxy=None,
            trust_env=False,
            follow_redirects=True,
        )

    async def _get_bdstoken(self, client: httpx.AsyncClient) -> str:
        if self._bdstoken:
            return self._bdstoken
        resp = await client.get(
            f"{PAN_BASE}/api/gettemplatevariable",
            params={"fields": json.dumps(["bdstoken"])},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("errno", -1) != 0:
            raise RuntimeError(f"获取百度网盘 bdstoken 失败 (请检查 Cookie 是否有效): {data}")
        token = data.get("result", {}).get("bdstoken")
        if not token:
            raise RuntimeError("未能获取 bdstoken，请确认 Cookie 包含有效的 BDUSS/STOKEN。")
        self._bdstoken = token
        return token

    async def get_quota(self) -> QuotaInfo:
        async with self._client() as client:
            resp = await client.get(f"{PAN_BASE}/api/quota", params={"checkfree": 1})
            resp.raise_for_status()
            data = resp.json()
            if data.get("errno", -1) != 0:
                raise RuntimeError(f"获取百度网盘容量失败: {data}")
            return QuotaInfo(total_bytes=int(data["total"]), used_bytes=int(data["used"]))

    async def _verify_and_init_share(
        self, client: httpx.AsyncClient, share_url: str, password: str | None
    ) -> tuple[str, str, str]:
        surl, url_pwd = extract_surl(share_url)
        pwd = password or url_pwd
        bdclnd_cookie = ""

        if pwd:
            bdstoken = await self._get_bdstoken(client)
            verify_resp = await client.post(
                f"{PAN_BASE}/share/verify",
                params={"surl": surl, "t": int(time.time() * 1000), "bdstoken": bdstoken},
                data={"pwd": pwd, "vcode": "", "vcode_str": ""},
                headers={
                    **self._web_headers(),
                    "Referer": f"{PAN_BASE}/share/init?surl={surl}",
                },
            )
            verify_resp.raise_for_status()
            vdata = verify_resp.json()
            if vdata.get("errno", -1) != 0:
                raise RuntimeError(f"提取码校验失败: {vdata}")
            randsk = vdata.get("randsk") or verify_resp.cookies.get("BDCLND", "")
            if randsk:
                bdclnd_cookie = f"BDCLND={randsk}"

        page_resp = await client.get(
            f"{PAN_BASE}/s/1{surl}",
            headers=self._web_headers(bdclnd_cookie),
        )
        page_resp.raise_for_status()
        html = page_resp.text

        shareid_match = re.search(r'"shareid"\s*:\s*(\d+)', html)
        uk_match = re.search(r'"share_uk"\s*:\s*"?(\d+)"?', html) or re.search(
            r'"uk"\s*:\s*(\d+)', html
        )
        if not shareid_match or not uk_match:
            raise RuntimeError("未能从分享页面解析 shareid / uk，可能链接已失效或触发验证码。")

        shareid = shareid_match.group(1)
        uk = uk_match.group(1)
        self._share_ctx[share_url] = (shareid, uk, bdclnd_cookie)
        return shareid, uk, bdclnd_cookie

    async def list_share_files(
        self, share_url: str, password: str | None = None
    ) -> list[ShareFile]:
        async with self._client() as client:
            shareid, uk, bdclnd = await self._verify_and_init_share(client, share_url, password)
            headers = self._web_headers(bdclnd)

            files: list[ShareFile] = []

            async def _walk(dir_path: str | None, is_root: bool) -> None:
                page = 1
                while True:
                    params: dict[str, object] = {
                        "shareid": shareid,
                        "uk": uk,
                        "page": page,
                        "num": 100,
                        "order": "name",
                        "desc": 0,
                        "web": 1,
                    }
                    if is_root:
                        params["root"] = 1
                    else:
                        params["dir"] = dir_path

                    resp = await client.get(f"{PAN_BASE}/share/list", params=params, headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                    if data.get("errno", -1) != 0:
                        raise RuntimeError(f"获取分享文件列表失败: {data}")

                    entries = data.get("list", [])
                    if not entries:
                        break

                    for entry in entries:
                        is_dir = int(entry.get("isdir", 0)) == 1
                        path = entry["path"]
                        if is_dir:
                            await _walk(path, is_root=False)
                        else:
                            files.append(
                                ShareFile(
                                    file_id=str(entry["fs_id"]),
                                    name=entry["server_filename"],
                                    path=path,
                                    size=int(entry.get("size", 0)),
                                    is_dir=False,
                                    md5=entry.get("md5"),
                                )
                            )

                    if len(entries) < 100:
                        break
                    page += 1

            await _walk(dir_path=None, is_root=True)
            return files

    async def _ensure_temp_dir(self, client: httpx.AsyncClient, temp_dir: str, bdstoken: str) -> None:
        resp = await client.post(
            f"{PAN_BASE}/api/create",
            params={"a": "commit", "bdstoken": bdstoken, "web": 1},
            data={"path": temp_dir, "isdir": 1, "block_list": "[]"},
        )
        resp.raise_for_status()

    async def save_to_temp(
        self,
        share_url: str,
        password: str | None,
        files: list[ShareFile],
        temp_dir: str,
    ) -> list[SavedFileHandle]:
        async with self._client() as client:
            bdstoken = await self._get_bdstoken(client)
            if share_url not in self._share_ctx:
                await self._verify_and_init_share(client, share_url, password)
            shareid, uk, bdclnd = self._share_ctx[share_url]

            await self._ensure_temp_dir(client, temp_dir, bdstoken)

            # Baidu /share/transfer works reliably in chunks of <= 50 fs_ids
            handles: list[SavedFileHandle] = []
            by_fid = {f.file_id: f for f in files}
            by_from_path = {f.path: f for f in files}
            by_name = {f.name: f for f in files}
            expected_to_path_to_fid: dict[str, str] = {}

            for i in range(0, len(files), 50):
                chunk_files = files[i : i + 50]
                fs_ids = [int(f.file_id) for f in chunk_files]
                resp = await client.post(
                    f"{PAN_BASE}/share/transfer",
                    params={
                        "shareid": shareid,
                        "from": uk,
                        "bdstoken": bdstoken,
                        "ondup": "newcopy",
                        "web": 1,
                    },
                    data={
                        "fsidlist": json.dumps(fs_ids),
                        "path": temp_dir,
                    },
                    headers=self._web_headers(bdclnd),
                )
                resp.raise_for_status()
                data = resp.json()
                if data.get("errno", -1) != 0:
                    raise RuntimeError(f"转存至百度网盘临时目录失败: {data}")

                for item in data.get("extra", {}).get("list", []):
                    from_fid = str(item.get("from_fs_id", ""))
                    from_path = item.get("from", "")
                    to_path = item.get("to", "")
                    to_fs_id = str(item.get("to_fs_id", ""))
                    matched = by_fid.get(from_fid) or by_from_path.get(from_path)
                    if matched and to_fs_id and to_fs_id != "0":
                        handles.append(
                            SavedFileHandle(
                                source_file_id=matched.file_id,
                                saved_path=to_path,
                                saved_fs_id=to_fs_id,
                                size=matched.size,
                            )
                        )
                    elif matched and to_path:
                        expected_to_path_to_fid[to_path] = matched.file_id

            if len(handles) < len(files):
                # Resolve missing to_fs_id by listing temp_dir (with brief retry for eventual consistency)
                existing_fids = {h.source_file_id for h in handles}
                for _attempt in range(3):
                    page = 1
                    entries: list[dict] = []
                    while True:
                        list_resp = await client.get(
                            f"{PAN_BASE}/api/list",
                            params={"dir": temp_dir, "web": 1, "num": 1000, "page": page},
                        )
                        list_resp.raise_for_status()
                        batch_entries = list_resp.json().get("list", [])
                        if not batch_entries:
                            break
                        entries.extend(batch_entries)
                        if len(batch_entries) < 1000:
                            break
                        page += 1

                    for entry in entries:
                        epath = entry.get("path", "")
                        ename = entry.get("server_filename", "")
                        fid = expected_to_path_to_fid.get(epath)
                        orig = by_fid.get(fid) if fid else by_name.get(ename)
                        if orig and orig.file_id not in existing_fids:
                            existing_fids.add(orig.file_id)
                            handles.append(
                                SavedFileHandle(
                                    source_file_id=orig.file_id,
                                    saved_path=epath,
                                    saved_fs_id=str(entry["fs_id"]),
                                    size=orig.size,
                                )
                            )
                    if len(handles) >= len(files):
                        break
                    await asyncio.sleep(1.0)
            return handles

    async def _resolve_download_url(
        self, client: httpx.AsyncClient, handle: SavedFileHandle
    ) -> tuple[str, str]:
        """Resolve a working download URL and User-Agent across Baidu download endpoints."""
        candidates: list[tuple[str, str]] = []

        # 1. Try /api/locatedownload (used by AList / modern clients)
        try:
            loc_resp = await client.get(
                f"{PAN_BASE}/api/locatedownload",
                params={"app_id": "250528", "ver": "4.0", "path": handle.saved_path},
                headers={"Cookie": self.cookie, "User-Agent": DOWNLOAD_UA},
            )
            if loc_resp.status_code == 200:
                ldata = loc_resp.json()
                for u in ldata.get("urls", []):
                    if u.get("url"):
                        candidates.append((u["url"], DOWNLOAD_UA))
                        break
        except Exception:
            pass

        # 2. Try official PCS download endpoint
        from urllib.parse import quote

        pcs_url = (
            "https://pcs.baidu.com/rest/2.0/pcs/file"
            f"?method=download&app_id=250528&path={quote(handle.saved_path)}"
        )
        candidates.append((pcs_url, DOWNLOAD_UA))

        # 3. Fallback to /api/filemetas?dlink=1
        try:
            meta_resp = await client.get(
                f"{PAN_BASE}/api/filemetas",
                params={"dlink": 1, "fsids": json.dumps([int(handle.saved_fs_id)])},
            )
            if meta_resp.status_code == 200:
                mdata = meta_resp.json()
                if mdata.get("errno", -1) == 0 and mdata.get("info"):
                    dlink = mdata["info"][0].get("dlink")
                    if dlink:
                        candidates.append((dlink, DOWNLOAD_UA))
                        candidates.append((dlink, FALLBACK_DOWNLOAD_UA))
        except Exception:
            pass

        if not candidates:
            raise RuntimeError("未能从百度网盘获取到任何可用的下载链接。")

        # Probe each candidate with a 1-byte Range request (if only 1 candidate from mock, still works)
        last_err = ""
        for url, ua in candidates:
            try:
                probe = await client.get(
                    url,
                    headers={"Cookie": self.cookie, "User-Agent": ua, "Range": "bytes=0-0"},
                )
                if probe.status_code in (200, 206):
                    return url, ua
                last_err = f"HTTP {probe.status_code} ({url[:60]}...): {probe.text[:160]}"
            except Exception as exc:
                last_err = str(exc)

        raise RuntimeError(f"所有百度网盘下载节点均返回拒绝: {last_err}")

    async def stream_file(
        self, handle: SavedFileHandle, chunk_size: int
    ) -> AsyncIterator[bytes]:
        dl_headers = {
            "Cookie": self.cookie,
            "User-Agent": DOWNLOAD_UA,
            "Referer": f"{PAN_BASE}/",
        }
        async with self._client(headers=dl_headers, timeout=180.0) as dl_client:
            dl_url, working_ua = await self._resolve_download_url(dl_client, handle)
            offset = 0
            while offset < handle.size:
                end = min(handle.size - 1, offset + chunk_size - 1)
                chunk_bytes = await self._fetch_range_with_retry(
                    dl_client, dl_url, offset, end, ua=working_ua
                )
                yield chunk_bytes
                offset += len(chunk_bytes)

    async def _fetch_range_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        start: int,
        end: int,
        retries: int = 3,
        ua: str = DOWNLOAD_UA,
    ) -> bytes:
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                resp = await client.get(
                    url,
                    headers={"Range": f"bytes={start}-{end}", "User-Agent": ua},
                )
                if resp.status_code in (200, 206):
                    return resp.content
                resp.raise_for_status()
            except Exception as exc:
                last_exc = exc
                await asyncio.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"下载分片 {start}-{end} 失败: {last_exc}")

    async def delete_and_purge(self, handles: list[SavedFileHandle]) -> None:
        if not handles:
            return
        async with self._client() as client:
            bdstoken = await self._get_bdstoken(client)
            paths = [h.saved_path for h in handles]
            del_resp = await client.post(
                f"{PAN_BASE}/api/filemanager",
                params={"opera": "delete", "async": 0, "onnest": "fail", "web": 1, "bdstoken": bdstoken},
                data={"filelist": json.dumps(paths)},
            )
            del_resp.raise_for_status()

            # Wait briefly for recycle bin index to reflect deleted items, then purge ONLY our fs_ids
            await asyncio.sleep(0.5)
            target_fs_ids = {int(h.saved_fs_id) for h in handles}
            rec_resp = await client.get(
                f"{PAN_BASE}/api/recycle/list",
                params={"num": 1000, "page": 1, "web": 1},
            )
            rec_resp.raise_for_status()
            recycle_items = rec_resp.json().get("list", [])
            purge_ids = [
                int(item["fs_id"])
                for item in recycle_items
                if int(item.get("fs_id", 0)) in target_fs_ids
            ]
            if purge_ids:
                purge_resp = await client.post(
                    f"{PAN_BASE}/api/recycle/delete",
                    params={"bdstoken": bdstoken, "web": 1},
                    data={"fidlist": json.dumps(purge_ids)},
                )
                purge_resp.raise_for_status()
