# CloudBridge (网盘滑动窗口转存工具)

将百度网盘、夸克网盘等分享链接中的文件，在**源网盘剩余空间不足以一次性保存全部文件**的情况下，通过「分批转存 → 流式边下边传 → 校验 → 彻底删除释放配额」的滑动窗口方式，自动转存至 Google Drive。

## 核心特性

- **前置容量预检**：自动比对分享链接文件列表、源网盘剩余空间、Google Drive 剩余空间，提前拦截超出单文件上限的不可转存文件。
- **滑动窗口分批调度**：基于贪心装箱算法（Bin Packing），在源网盘安全配额内自动凑批（支持单文件或小文件批量转存）。
- **流式边下边传（Zero-Disk Buffering）**：通过 `httpx` 异步流式读取 + Google Drive Resumable Upload 分片上传，不占用本地大量硬盘空间。
- **彻底清理配额**：上传校验完成后自动删除源网盘临时文件并清理回收站，防止配额泄漏。
- **SQLite 状态持久化**：记录每个文件的状态机（`PENDING` → `SAVED_TO_SOURCE` → `TRANSFERRING` → `UPLOADED` → `PURGED`），支持断线恢复与残留清理。
- **内置演示模式（Mock）**：无需配置真实网盘 Cookie 即可在 Web UI 中完整体验预检、分批、流式进度与配额动态释放。

## 快速开始

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux/macOS
# source .venv/bin/activate

pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

打开浏览器访问 `http://127.0.0.1:8000`。

## 运行测试

```bash
pytest
```
