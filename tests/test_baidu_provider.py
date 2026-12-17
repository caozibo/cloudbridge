from __future__ import annotations

import json
import httpx
import pytest

from app.models import SavedFileHandle, ShareFile
from app.providers.baidu import BaiduNetdiskProvider, extract_surl


def test_extract_surl_variants():
    surl, pwd = extract_surl("https://pan.baidu.com/s/1abcDEF_12?pwd=xy99")
    assert surl == "abcDEF_12"
    assert pwd == "xy99"

    surl2, pwd2 = extract_surl("https://pan.baidu.com/share/init?surl=1xyz123456")
    assert surl2 == "xyz123456"
    assert pwd2 is None


@pytest.mark.asyncio
async def test_baidu_provider_full_flow_with_mock_transport(monkeypatch):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)

        if path == "/api/quota":
            return httpx.Response(200, json={"errno": 0, "total": 10000, "used": 2500})

        if path == "/api/gettemplatevariable":
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": "tok123"}})

        if path == "/share/verify":
            return httpx.Response(200, json={"errno": 0, "randsk": "rand_cookie"})

        if path == "/s/1abcDEF":
            html = '<script>locals.mset({"shareid": 9988, "share_uk": "7766"});</script>'
            return httpx.Response(200, text=html)

        if path == "/share/list":
            if request.url.params.get("root") == "1":
                return httpx.Response(
                    200,
                    json={
                        "errno": 0,
                        "list": [
                            {"fs_id": 10, "server_filename": "docs", "path": "/docs", "isdir": 1, "size": 0},
                            {"fs_id": 11, "server_filename": "video.mp4", "path": "/video.mp4", "isdir": 0, "size": 10},
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "list": [
                        {"fs_id": 12, "server_filename": "note.pdf", "path": "/docs/note.pdf", "isdir": 0, "size": 5},
                    ],
                },
            )

        if path == "/api/create":
            return httpx.Response(200, json={"errno": 0})

        if path == "/share/transfer":
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "extra": {
                        "list": [
                            {"from_fs_id": 11, "to": "/_tmp/video.mp4", "to_fs_id": 5011},
                        ]
                    },
                },
            )

        if path == "/api/filemetas":
            return httpx.Response(
                200,
                json={"errno": 0, "info": [{"dlink": "https://d.pcs.baidu.com/file/5011"}]},
            )

        if request.url.host == "d.pcs.baidu.com":
            rng = request.headers.get("Range", "")
            if rng == "bytes=0-0":
                return httpx.Response(206, content=b"0")
            if rng == "bytes=0-5":
                return httpx.Response(206, content=b"012345")
            if rng == "bytes=6-9":
                return httpx.Response(206, content=b"6789")

        if path == "/api/filemanager":
            return httpx.Response(200, json={"errno": 0})

        if path == "/api/recycle/list":
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "list": [
                        {"fs_id": 5011, "server_filename": "video.mp4"},
                        {"fs_id": 9999, "server_filename": "unrelated.txt"},
                    ],
                },
            )

        if path == "/api/recycle/delete":
            body = request.content.decode("utf-8")
            assert "5011" in body
            assert "9999" not in body  # Must NOT purge unrelated recycle bin items!
            return httpx.Response(200, json={"errno": 0})

        return httpx.Response(404, json={"error": f"unhandled {request.url}"})

    transport = httpx.MockTransport(handler)
    provider = BaiduNetdiskProvider(cookie="BDUSS=demo; STOKEN=demo")
    monkeypatch.setattr(
        provider,
        "_client",
        lambda headers=None, timeout=30.0: httpx.AsyncClient(
            transport=transport, headers=headers or provider._web_headers(), timeout=timeout
        ),
    )

    quota = await provider.get_quota()
    assert quota.free_bytes == 7500

    files = await provider.list_share_files("https://pan.baidu.com/s/1abcDEF", password="abcd")
    assert [f.path for f in files] == ["/docs/note.pdf", "/video.mp4"]

    handles = await provider.save_to_temp(
        "https://pan.baidu.com/s/1abcDEF",
        "abcd",
        [ShareFile(file_id="11", name="video.mp4", path="/video.mp4", size=10)],
        "/_tmp",
    )
    assert len(handles) == 1
    assert handles[0].saved_fs_id == "5011"

    chunks = [c async for c in provider.stream_file(handles[0], chunk_size=6)]
    assert b"".join(chunks) == b"0123456789"

    await provider.delete_and_purge(handles)
    assert "/api/recycle/delete" in calls
