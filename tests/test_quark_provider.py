from __future__ import annotations

import httpx
import pytest

from app.models import ShareFile
from app.providers.quark import QuarkNetdiskProvider, extract_quark_pwd_id


def test_extract_quark_pwd_id():
    pwd_id, pwd = extract_quark_pwd_id("https://pan.quark.cn/s/95b34f735c50?pwd=1234")
    assert pwd_id == "95b34f735c50"
    assert pwd == "1234"


@pytest.mark.asyncio
async def test_quark_provider_full_flow_with_mock_transport(monkeypatch):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)

        if path == "/1/clouddrive/member":
            return httpx.Response(
                200, json={"code": 0, "data": {"total_capacity": 10000, "use_capacity": 2000}}
            )

        if path == "/1/clouddrive/share/sharepage/token":
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "q_stoken"}})

        if path == "/1/clouddrive/share/sharepage/detail":
            pdir = request.url.params.get("pdir_fid")
            if pdir == "0":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "list": [
                                {"fid": "d1", "file_name": "course", "dir": True, "size": 0},
                                {"fid": "f1", "file_name": "intro.mp4", "dir": False, "size": 10, "share_fid_token": "t1"},
                            ]
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "f2", "file_name": "notes.pdf", "dir": False, "size": 5, "share_fid_token": "t2"},
                        ]
                    },
                },
            )

        if path == "/1/clouddrive/file/sort":
            pdir = request.url.params.get("pdir_fid")
            if pdir == "0":
                return httpx.Response(200, json={"code": 0, "data": {"list": []}})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "saved_f1", "file_name": "intro.mp4", "dir": False, "size": 10}
                        ]
                    },
                },
            )

        if path == "/1/clouddrive/file":
            return httpx.Response(200, json={"code": 0, "data": {"fid": "tmp_dir_fid"}})

        if path == "/1/clouddrive/share/sharepage/save":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "task_save_1"}})

        if path == "/1/clouddrive/task":
            return httpx.Response(200, json={"code": 0, "data": {"status": 2}})

        if path == "/1/clouddrive/file/download":
            return httpx.Response(
                200,
                json={"code": 0, "data": [{"download_url": "https://dl.quark.cn/file/saved_f1"}]},
            )

        if request.url.host == "dl.quark.cn":
            rng = request.headers.get("Range", "")
            if rng == "bytes=0-5":
                return httpx.Response(206, content=b"abcdef")
            if rng == "bytes=6-9":
                return httpx.Response(206, content=b"ghij")

        if path == "/1/clouddrive/file/delete":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "task_del_1"}})

        if path == "/1/clouddrive/file/recycle/list":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "saved_f1", "record_id": "rec_1"},
                            {"fid": "other_fid", "record_id": "rec_other"},
                        ]
                    },
                },
            )

        if path == "/1/clouddrive/file/recycle/remove":
            body = request.content.decode("utf-8")
            assert "rec_1" in body
            assert "rec_other" not in body
            return httpx.Response(200, json={"code": 0})

        return httpx.Response(404, json={"error": f"unhandled {request.url}"})

    transport = httpx.MockTransport(handler)
    provider = QuarkNetdiskProvider(cookie="ctoken=demo")
    monkeypatch.setattr(
        provider,
        "_client",
        lambda headers=None, timeout=30.0: httpx.AsyncClient(
            transport=transport, headers=headers or provider._headers(), timeout=timeout
        ),
    )

    quota = await provider.get_quota()
    assert quota.free_bytes == 8000

    files = await provider.list_share_files("https://pan.quark.cn/s/95b34f735c50")
    assert [f.path for f in files] == ["/course/notes.pdf", "/intro.mp4"]

    handles = await provider.save_to_temp(
        "https://pan.quark.cn/s/95b34f735c50",
        None,
        [ShareFile(file_id="f1", name="intro.mp4", path="/intro.mp4", size=10)],
        "/_tmp",
    )
    assert len(handles) == 1
    assert handles[0].saved_fs_id == "saved_f1"

    chunks = [c async for c in provider.stream_file(handles[0], chunk_size=6)]
    assert b"".join(chunks) == b"abcdefghij"

    await provider.delete_and_purge(handles)
    assert "/1/clouddrive/file/recycle/remove" in calls
