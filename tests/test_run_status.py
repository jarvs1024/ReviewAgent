from __future__ import annotations

from typing import Any

import pytest

from reviewagent.review.run_status import (
    LEGACY_STATUS_STUB,
    STATUS_HEADER,
    build_run_summary,
    publish_run_status,
)

DASHBOARD = "http://10.20.65.25:8090/code-review"


def _run(
    *, command: str, status: str, duration_ms: int | None = 1000,
    run_id: int | None = 1, error: str | None = None,
) -> dict[str, Any]:
    return {
        "command": command,
        "status": status,
        "duration_ms": duration_ms,
        "run_id": run_id,
        "error": error,
    }


def test_build_run_summary_success_and_failure_with_guidance() -> None:
    lines = build_run_summary(
        [
            _run(command="improve", status="failed", run_id=12,
                 duration_ms=2300, error="LLM timeout"),
            _run(command="describe", status="success", run_id=11, duration_ms=1250),
        ],
        dashboard_url=DASHBOARD,
        mr_iid=1316,
    )

    assert lines[0].startswith("> 🧪 **最近一次检视**：❌ 存在失败")
    # describe 排在 improve 前
    assert lines[0].index("describe 成功（1.2s）") < lines[0].index("improve 失败")
    assert "improve 失败（LLM timeout · 2.3s）" in lines[0]
    assert "run 11 / 12" in lines[0]
    assert lines[1] == f"> 🔧 失败详情与重试：[检视看板]({DASHBOARD})（按 MR !1316 检索）"


def test_build_run_summary_no_guidance_without_dashboard_url() -> None:
    lines = build_run_summary(
        [_run(command="improve", status="failed", error="boom")],
        dashboard_url="",
        mr_iid=1316,
    )
    assert len(lines) == 1
    assert "检视看板" not in lines[0]


def test_build_run_summary_all_skipped() -> None:
    lines = build_run_summary(
        [_run(command="describe", status="skipped", run_id=3, duration_ms=2900,
              error="already_described")],
        mr_iid=9,
    )
    assert lines[0].startswith("> 🧪 **最近一次检视**：⏭ 已跳过")
    assert "describe 跳过（already_described · 2.9s）" in lines[0]


def test_build_run_summary_mixed_skipped_and_success_is_completed() -> None:
    lines = build_run_summary(
        [
            _run(command="describe", status="skipped", error="already_described"),
            _run(command="improve", status="success", duration_ms=1315560),
        ],
    )
    assert lines[0].startswith("> 🧪 **最近一次检视**：✅ 已完成")
    assert "improve 成功（1315.6s）" in lines[0]


def test_build_run_summary_empty_runs_returns_empty() -> None:
    assert build_run_summary([]) == []


def test_build_run_summary_sanitizes_and_truncates_reason() -> None:
    secret = "glpat-abcdefghijklmnop"
    lines = build_run_summary(
        [
            _run(
                command="improve", status="failed",
                error=(
                    "Authorization: Bearer abc123 token=xyz password: hunter2 "
                    f"secret=abc api_key=def {secret} " + "x" * 500
                ),
            )
        ],
    )
    line = lines[0]
    assert "abc123" not in line
    assert "xyz" not in line
    assert "hunter2" not in line
    assert secret not in line
    assert "***" in line
    # 原因截断到 80 字符
    assert "x" * 81 not in line


def test_publish_run_status_delegates_to_overview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_publish_overview(**kwargs: Any) -> int:
        calls.append(kwargs)
        return 101

    monkeypatch.setattr(
        "reviewagent.commands._common.publish_overview", fake_publish_overview,
    )

    note_id = publish_run_status(
        project_id=1,
        mr_iid=2,
        entries=[{"command": "improve", "status": "failed"}],
        head_sha="abcdef1234567890",
    )

    assert note_id == 101
    assert calls == [
        {
            "project_id": 1,
            "mr_iid": 2,
            "head_sha": "abcdef1234567890",
            "run_late_detect": False,
            "pre_reconcile": False,
            "gitlab": None,
        }
    ]


def test_publish_run_status_is_non_fatal_when_overview_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_publish_overview(**_kwargs: Any) -> int:
        raise RuntimeError("gitlab down")

    monkeypatch.setattr(
        "reviewagent.commands._common.publish_overview", broken_publish_overview,
    )

    assert publish_run_status(project_id=1, mr_iid=2) is None


def test_publish_overview_stubs_legacy_status_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reviewagent.commands import _common

    class _FakeGitLab:
        def __init__(self) -> None:
            self.posted: list[str] = []
            self.updated: list[tuple[int, str]] = []
            self.notes = [
                {"id": 7, "body": "unrelated"},
                {"id": 9, "body": f"{STATUS_HEADER}\nold table"},
            ]

        def list_mr_notes(self, _project_id: int, _mr_iid: int):
            return self.notes

        def post_mr_comment(self, _project_id: int, _mr_iid: int, body: str) -> int:
            self.posted.append(body)
            return 101

        def update_mr_comment(
            self, _project_id: int, _mr_iid: int, note_id: int, body: str,
        ) -> bool:
            self.updated.append((note_id, body))
            return True

    monkeypatch.setattr(
        _common, "build_overview_body", lambda **_kwargs: "## 检视汇总\nnew",
    )
    gitlab = _FakeGitLab()

    note_id = _common.publish_overview(
        project_id=1, mr_iid=2, pre_reconcile=False, gitlab=gitlab,
    )

    assert note_id == 101
    assert gitlab.posted == ["## 检视汇总\nnew"]
    assert gitlab.updated == [(9, LEGACY_STATUS_STUB)]
