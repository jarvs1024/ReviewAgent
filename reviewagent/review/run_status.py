"""检视运行状态 — 合并进「检视汇总」常驻评论, 不再单独发评论."""
from __future__ import annotations

import re
from typing import Any

from reviewagent.logging_setup import logger

# 旧版独立评论的锚点 — 仅用于存量评论的懒迁移.
STATUS_HEADER = "## 检视运行状态"
LEGACY_STATUS_STUB = "> ℹ️ 检视运行状态已合并至上方「检视汇总」。"
SUMMARY_PREFIX = "> 🧪 **最近一次检视**："

_STATUS_LABELS = {
    "success": "成功",
    "failed": "失败",
    "skipped": "跳过",
    "running": "运行中",
}

# 一行摘要里的原因最多展示 80 字符, 避免撑爆单行.
_REASON_LIMIT = 80


def _sanitize_error(error: Any, *, limit: int = _REASON_LIMIT) -> str:
    text = str(error or "").strip()
    if not text:
        return ""
    text = text.splitlines()[0]
    text = re.sub(r"(?i)(bearer\s+)\S+", r"\1***", text)
    text = re.sub(
        r"(?i)((?:token|password|secret|api[_-]?key)\s*[=:]\s*)\S+",
        r"\1***",
        text,
    )
    text = re.sub(r"\bglpat-[A-Za-z0-9_-]+\b", "***", text)
    text = text.replace("|", "\\|")
    return text[:limit]


def _format_duration(duration_ms: Any) -> str:
    try:
        seconds = float(duration_ms) / 1000
    except (TypeError, ValueError):
        return ""
    return f"{seconds:.1f}s"


def build_run_summary(
    runs: list[dict[str, Any]],
    *,
    dashboard_url: str = "",
    mr_iid: int = 0,
) -> list[str]:
    """把每命令最新一条 run 渲染成汇总评论底部的一行摘要.

    Args:
        runs: `latest_runs_by_command` 返回的 review_runs 行.
        dashboard_url: 检视看板地址; 为空或本轮无失败时不输出指引行.
        mr_iid: 用于失败指引文案中的 MR 号.

    Returns:
        markdown lines; 无 run 时返回空列表.
    """
    if not runs:
        return []

    order = {"describe": 0, "improve": 1}
    ordered = sorted(
        runs,
        key=lambda r: (order.get(str(r.get("command") or ""), 9), str(r.get("command") or "")),
    )
    statuses = {str(r.get("status") or "").lower() for r in ordered}
    if "failed" in statuses:
        verdict = "❌ 存在失败"
    elif statuses == {"skipped"}:
        verdict = "⏭ 已跳过"
    else:
        verdict = "✅ 已完成"

    parts = [verdict]
    run_ids: list[str] = []
    for r in ordered:
        command = str(r.get("command") or "unknown")
        status = str(r.get("status") or "").lower()
        seg = f"{command} {_STATUS_LABELS.get(status, status or 'unknown')}"
        inner: list[str] = []
        reason = _sanitize_error(r.get("error")) if status != "success" else ""
        if reason:
            inner.append(reason)
        duration = _format_duration(r.get("duration_ms"))
        if duration:
            inner.append(duration)
        if inner:
            seg += "（" + " · ".join(inner) + "）"
        parts.append(seg)
        if r.get("run_id") is not None:
            run_ids.append(str(r.get("run_id")))

    line = SUMMARY_PREFIX + " · ".join(parts)
    if run_ids:
        line += " · run " + " / ".join(run_ids)
    lines = [line]

    if "failed" in statuses and dashboard_url:
        lines.append(
            f"> 🔧 失败详情与重试：[检视看板]({dashboard_url})（按 MR !{mr_iid} 检索）"
        )
    return lines


def publish_run_status(
    *,
    project_id: int,
    mr_iid: int,
    entries: list[dict[str, Any]] | None = None,
    head_sha: str = "",
    gitlab: Any = None,
) -> int | str | None:
    """运行终态发布入口 — 触达一次「检视汇总」刷新, 不再创建独立状态评论.

    `entries` 保留仅为兼容既有调用点; 摘要内容统一从 telemetry DB 的
    `review_runs` 现算 (每命令最新一条), 不依赖 job 内临时拼装的结果.
    """
    try:
        from reviewagent.commands._common import publish_overview

        return publish_overview(
            project_id=project_id,
            mr_iid=mr_iid,
            head_sha=head_sha,
            run_late_detect=False,
            pre_reconcile=False,
            gitlab=gitlab,
        )
    except Exception as exc:  # noqa: BLE001 — 状态发布永远不影响主流程
        logger.warning(
            "run_status.publish_failed project={} mr={}: {}",
            project_id, mr_iid, exc,
        )
        return None
