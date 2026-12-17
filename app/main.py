from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from google_auth_oauthlib.flow import Flow
from pydantic import BaseModel

from app.config import settings
from app.core.engine import TransferEngine
from app.core.planner import run_preflight
from app.database import Database
from app.models import (
    CreateTaskRequest,
    PreflightReport,
    PreflightRequest,
    ProviderType,
    TargetType,
    TaskOut,
)
from app.providers.baidu import BaiduNetdiskProvider
from app.providers.base import SourceProvider, TargetProvider
from app.providers.gdrive import GDRIVE_SCOPES, GoogleDriveProvider
from app.providers.mock_source import MockSourceProvider, MockTargetProvider
from app.providers.quark import QuarkNetdiskProvider

app = FastAPI(title="CloudBridge", version="0.1.0")

db = Database()
engine = TransferEngine(db)

# Shared mock instances so the Web UI can demonstrate live quota consumption & release
_mock_source = MockSourceProvider()
_mock_target = MockTargetProvider()
_oauth_flows: dict[str, Flow] = {}

# Allow http://127.0.0.1 callback for local OAuth2 development
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class RuntimeConfigIn(BaseModel):
    proxy_url: str | None = None


class ClientSecretsIn(BaseModel):
    client_secrets_json: str


def _effective_proxy(req: PreflightRequest | None = None) -> str | None:
    if req and req.proxy_url:
        return req.proxy_url.strip() or None
    return settings.proxy_url


def _build_source(req: PreflightRequest) -> SourceProvider:
    proxy_url = _effective_proxy(req)
    if req.source_provider == ProviderType.MOCK:
        return _mock_source
    if req.source_provider == ProviderType.BAIDU:
        if not req.source_cookie:
            raise HTTPException(status_code=400, detail="百度网盘需要填写 source_cookie。")
        return BaiduNetdiskProvider(req.source_cookie, proxy_url=proxy_url)
    if req.source_provider == ProviderType.QUARK:
        if not req.source_cookie:
            raise HTTPException(status_code=400, detail="夸克网盘需要填写 source_cookie。")
        return QuarkNetdiskProvider(req.source_cookie, proxy_url=proxy_url)
    raise HTTPException(status_code=400, detail=f"Unsupported source: {req.source_provider}")


def _build_target(req: PreflightRequest) -> TargetProvider:
    proxy_url = _effective_proxy(req)
    if req.target_provider == TargetType.MOCK_GDRIVE:
        return _mock_target
    if req.target_provider == TargetType.GDRIVE:
        token_json = req.gdrive_token_json
        if not token_json and settings.gdrive_token_path.exists():
            token_json = settings.gdrive_token_path.read_text(encoding="utf-8")
        if not token_json:
            raise HTTPException(
                status_code=400,
                detail="Google Drive 未授权：请先点击「一键授权 Google Drive」或手动粘贴 token.json。",
            )
        return GoogleDriveProvider(token_json, proxy_url=proxy_url)
    raise HTTPException(status_code=400, detail=f"Unsupported target: {req.target_provider}")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/gdrive/status")
async def gdrive_status() -> dict[str, object]:
    return {
        "has_client_secrets": settings.client_secrets_path.exists(),
        "has_token": settings.gdrive_token_path.exists(),
        "proxy_url": settings.proxy_url or "",
    }


@app.post("/api/settings")
async def update_settings(body: RuntimeConfigIn) -> dict[str, object]:
    settings.proxy_url = body.proxy_url.strip() if body.proxy_url else None
    if settings.proxy_url:
        os.environ["HTTP_PROXY"] = settings.proxy_url
        os.environ["HTTPS_PROXY"] = settings.proxy_url
    else:
        os.environ.pop("HTTP_PROXY", None)
        os.environ.pop("HTTPS_PROXY", None)
    return {"proxy_url": settings.proxy_url or ""}


@app.post("/api/gdrive/client-secrets")
async def save_client_secrets(body: ClientSecretsIn) -> dict[str, bool]:
    try:
        parsed = json.loads(body.client_secrets_json)
        if "installed" not in parsed and "web" not in parsed:
            raise ValueError("JSON 中缺少 'installed' 或 'web' 字段。")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无效的 client_secrets.json: {exc}") from exc

    settings.client_secrets_path.write_text(
        json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"saved": True}


@app.get("/api/gdrive/auth/url")
async def gdrive_auth_url(request: Request) -> dict[str, str]:
    if not settings.client_secrets_path.exists():
        raise HTTPException(status_code=400, detail="请先保存 Google Cloud client_secrets.json。")
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
    redirect_uri = str(request.url_for("gdrive_auth_callback"))
    flow = Flow.from_client_secrets_file(
        str(settings.client_secrets_path),
        scopes=GDRIVE_SCOPES,
        redirect_uri=redirect_uri,
    )
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    _oauth_flows[state] = flow
    return {"auth_url": auth_url}


@app.get("/api/gdrive/auth/callback")
async def gdrive_auth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    if error:
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;background:#0f172a;color:#fca5a5;padding:40px'>"
            f"<h2>Google 授权被拒绝或取消 ({error})</h2>"
            "<p>请在 Google 授权页点击「继续」后，<strong>务必勾选 Google Drive 权限复选框</strong>，再点「继续 / 允许」。</p>"
            "</body></html>",
            status_code=400,
        )

    flow = _oauth_flows.pop(state, None) if state else None
    if not flow or not code:
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;background:#0f172a;color:#fca5a5;padding:40px'>"
            "<h2>授权状态已过期或缺少授权码</h2><p>请关闭此窗口并在控制台重新点击「一键授权 Google Drive」。</p>"
            "</body></html>",
            status_code=400,
        )

    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
    try:
        flow.fetch_token(authorization_response=str(request.url))
    except Exception as exc:
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;background:#0f172a;color:#fca5a5;padding:40px'>"
            f"<h2>Google 授权交换 Token 失败</h2><pre>{exc}</pre>"
            "<p>如果是国内网络超时，请先在控制台填入 HTTP 代理并点「应用代理」，再重试授权。</p>"
            "</body></html>",
            status_code=500,
        )

    settings.gdrive_token_path.write_text(flow.credentials.to_json(), encoding="utf-8")
    return HTMLResponse(
        "<html><body style='font-family:sans-serif;background:#0f172a;color:#f1f5f9;padding:40px'>"
        "<h2>Google Drive 授权成功！</h2>"
        "<p>Token 已保存至本地 <code>data/token.json</code>，可以关闭此页面并回到控制台。</p>"
        "<script>if(window.opener){window.opener.postMessage('gdrive-authed','*');}</script>"
        "</body></html>"
    )


@app.post("/api/preflight", response_model=PreflightReport)
async def preflight(req: PreflightRequest) -> PreflightReport:
    source = _build_source(req)
    target = _build_target(req)
    try:
        return await run_preflight(
            source=source,
            target=target,
            share_url=req.share_url,
            share_password=req.share_password,
            skip_oversized=req.skip_oversized,
        )
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks", response_model=TaskOut)
async def create_task(req: CreateTaskRequest) -> TaskOut:
    source = _build_source(req)
    target = _build_target(req)
    try:
        return await engine.create_and_start_task(req=req, source=source, target=target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc


@app.get("/api/tasks", response_model=list[TaskOut])
async def list_tasks() -> list[TaskOut]:
    return db.list_tasks()


@app.get("/api/tasks/{task_id}", response_model=TaskOut)
async def get_task(task_id: str) -> TaskOut:
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str) -> dict[str, bool]:
    cancelled = engine.cancel_task(task_id)
    return {"cancelled": cancelled}
