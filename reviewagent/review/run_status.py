"""GitLab MR 检视运行状态评论."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from reviewagent.gitlab.client import GitLabClient
from reviewagent.logging_setup import logger

STATUS_HEADER = "## 检视运行状态"

_STATUS_LABELS = {
    "success": "成功",
    "failed": "失败",
    "skipped": "跳过",
    "running": "运行中",
}


def _sanitize_error(error: Any) -> str:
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
    return text[:300]


def _format_duration(duration_ms: Any) -> str:
    try:
        seconds = float(duration_ms) / 1000
    except (TypeError, ValueError):
        return "—"
    return f"{seconds:.1f}s"


def _timestamp() -> str:
    try:
        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S CST")
    except Exception:
        return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")


def build_run_status_body(
    *,
    entries: list[dict[str, Any]],
    head_sha: str = "",
) -> str:
    lines = [
        STATUS_HEADER,
        "",
        "| 命令 | 状态 | 耗时 | run_id | 说明 |",
        "|:---|:---|:---:|:---:|:---|",
    ]
    for entry in entries:
        command = str(entry.get("command") or "unknown").replace("|", "\\|")
        status = str(entry.get("status") or "unknown")
        label = _STATUS_LABELS.get(status, status)
        duration = _format_duration(entry.get("duration_ms"))
        run_id = str(entry.get("run_id") or "—")
        reason = _sanitize_error(entry.get("error")) or "—"
        lines.append(f"| {command} | {label} | {duration} | {run_id} | {reason} |")

    statuses = {str(entry.get("status") or "") for entry in entries}
    if "failed" in statuses:
        summary = "> **本次检视存在失败**"
    elif statuses and statuses <= {"skipped"}:
        summary = "> **本次检视已跳过**"
    else:
        summary = "> **本次检视已完成**"

    meta = [_timestamp()]
    if head_sha:
        meta.append(f"HEAD `{head_sha[:12]}`")
    lines.extend(["", summary, "", " · ".join(meta), ""])
    return "\n".join(lines)


def publish_run_status(
    *,
    project_id: int,
    mr_iid: int,
    entries: list[dict[str, Any]],
    head_sha: str = "",
    gitlab: GitLabClient | None = None,
) -> int | str | None:
    """创建或更新固定头部评论; 任何失败都不影响检视主流程."""
    try:
        gitlab = gitlab or GitLabClient()
        if not head_sha:
            try:
                refs = gitlab.get_mr_diff_refs(project_id, mr_iid)
                head_sha = refs.get("head_sha") or refs.get("start_sha") or ""
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "run_status.head_sha_fetch_failed project={} mr={}: {}",
                    project_id, mr_iid, exc,
                )
        body = build_run_status_body(entries=entries, head_sha=head_sha)
        notes = gitlab.list_mr_notes(project_id, mr_iid)
        for note in notes:
            if (note.get("body") or "").startswith(STATUS_HEADER):
                note_id = gitlab.update_mr_comment(
                    project_id, mr_iid, note["id"], body,
                )
                logger.info(
                    "run_status.updated project={} mr={} note_id={}",
                    project_id, mr_iid, note_id,
                )
                return note["id"]
        note_id = gitlab.post_mr_comment(project_id, mr_iid, body)
        logger.info(
            "run_status.created project={} mr={} note_id={}",
            project_id, mr_iid, note_id,
        )
        return note_id
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "run_status.publish_failed project={} mr={}: {}",
            project_id, mr_iid, exc,
        )
        return None
