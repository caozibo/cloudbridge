from __future__ import annotations

from app.config import settings
from app.models import BatchPlan, PreflightReport, ShareFile
from app.providers.base import SourceProvider, TargetProvider


def _format_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{num} B"


def pack_batches(files: list[ShareFile], max_batch_bytes: int) -> list[BatchPlan]:
    """Group transferable files into batches using First-Fit Decreasing bin packing."""
    if max_batch_bytes <= 0 or not files:
        return []

    sorted_files = sorted(files, key=lambda f: f.size, reverse=True)
    bins: list[list[ShareFile]] = []
    bin_totals: list[int] = []

    for f in sorted_files:
        placed = False
        for i, current_total in enumerate(bin_totals):
            if current_total + f.size <= max_batch_bytes:
                bins[i].append(f)
                bin_totals[i] += f.size
                placed = True
                break
        if not placed:
            bins.append([f])
            bin_totals.append(f.size)

    return [
        BatchPlan(batch_index=idx, items=items, total_bytes=total)
        for idx, (items, total) in enumerate(zip(bins, bin_totals))
    ]


async def run_preflight(
    source: SourceProvider,
    target: TargetProvider,
    share_url: str,
    share_password: str | None = None,
    skip_oversized: bool = True,
) -> PreflightReport:
    """Check source/target quotas, detect oversized files, and compute sliding-window batches."""
    source_quota = await source.get_quota()
    target_quota = await target.get_quota()
    all_files = [
        f for f in await source.list_share_files(share_url, share_password) if not f.is_dir
    ]

    safe_source_budget = int(source_quota.free_bytes * settings.safety_margin_ratio)
    oversized: list[ShareFile] = []
    transferable: list[ShareFile] = []

    for f in all_files:
        if f.size > safe_source_budget:
            oversized.append(f)
        else:
            transferable.append(f)

    warnings: list[str] = []
    errors: list[str] = []

    if not all_files:
        errors.append("分享链接中未找到可转存的文件。")

    if oversized:
        names = ", ".join(f"{f.name} ({_format_bytes(f.size)})" for f in oversized[:3])
        extra = f" 等共 {len(oversized)} 个文件" if len(oversized) > 3 else ""
        msg = (
            f"检测到单文件超过源网盘安全可用空间 ({_format_bytes(safe_source_budget)}): "
            f"{names}{extra}。"
        )
        if skip_oversized:
            warnings.append(msg + " 已设置为自动跳过。")
        else:
            errors.append(msg + " 无法保存至源网盘。")

    transferable_bytes = sum(f.size for f in transferable)
    if transferable_bytes > target_quota.free_bytes:
        errors.append(
            f"Google Drive 剩余空间不足: 需要 {_format_bytes(transferable_bytes)}，"
            f"当前可用 {_format_bytes(target_quota.free_bytes)}。"
        )

    if not transferable and not errors:
        errors.append("没有符合条件的可转存文件。")

    batches = pack_batches(transferable, safe_source_budget)
    can_proceed = len(errors) == 0 and len(batches) > 0

    return PreflightReport(
        can_proceed=can_proceed,
        source_quota=source_quota,
        target_quota=target_quota,
        total_files=len(all_files),
        total_size_bytes=sum(f.size for f in all_files),
        transferable_count=len(transferable),
        transferable_bytes=transferable_bytes,
        oversized_files=oversized,
        batches=batches,
        warnings=warnings,
        errors=errors,
    )
