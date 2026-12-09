from __future__ import annotations

from typing import Any

from reviewagent.review.run_status import (
    STATUS_HEADER,
    build_run_status_body,
    publish_run_status,
)


class _FakeGitLab:
    def __init__(self, *, notes: list[dict[str, Any]] | None = None) -> None:
        self.notes = list(notes or [])
        self.posted: list[tuple[int, int, str]] = []
        self.updated: list[tuple[int, int, int, str]] = []
        self.head_sha = "abcdef1234567890"

    def get_mr_diff_refs(self, _project_id: int, _mr_iid: int) -> dict[str, str]:
        return {"head_sha": self.head_sha}

    def list_mr_notes(self, _project_id: int, _mr_iid: int) -> list[dict[str, Any]]:
        return self.notes

    def post_mr_comment(self, project_id: int, mr_iid: int, body: str) -> int:
        self.posted.append((project_id, mr_iid, body))
        return 101

    def update_mr_comment(
        self, project_id: int, mr_iid: int, note_id: int, body: str
    ) -> bool:
        self.updated.append((project_id, mr_iid, note_id, body))
        return True


def test_build_run_status_body_renders_rows_and_summary() -> None:
    body = build_run_status_body(
        entries=[
            {
                "command": "describe",
                "status": "success",
                "duration_ms": 1250,
                "run_id": 11,
            },
            {
                "command": "improve",
                "status": "failed",
                "duration_ms": 2300,
                "run_id": 12,
                "error": "LLM timeout",
            },
        ],
        head_sha="abcdef1234567890",
    )

    assert body.startswith(STATUS_HEADER)
    assert "| describe | 成功 | 1.2s | 11 | — |" in body
    assert "| improve | 失败 | 2.3s | 12 | LLM timeout |" in body
    assert "本次检视存在失败" in body
    assert "HEAD `abcdef123456`" in body


def test_build_run_status_body_marks_all_skipped() -> None:
    body = build_run_status_body(
        entries=[{"command": "describe", "status": "skipped", "run_id": 3}]
    )

    assert "| describe | 跳过 |" in body
    assert "本次检视已跳过" in body


def test_build_run_status_body_sanitizes_error() -> None:
    secret = "glpat-abcdefghijklmnop"
    body = build_run_status_body(
        entries=[
            {
                "command": "improve",
                "status": "failed",
                "error": (
                    "Authorization: Bearer abc123 token=xyz password: hunter2 "
                    f"secret=abc api_key=def {secret} | detail\nsecond line"
                ),
            }
        ]
    )

    assert "abc123" not in body
    assert "xyz" not in body
    assert "hunter2" not in body
    assert "abc" not in body
    assert "def" not in body
    assert secret not in body
    assert "***" in body
    assert "\\| detail" in body
    assert "second line" not in body


def test_build_run_status_body_limits_reason_length() -> None:
    body = build_run_status_body(
        entries=[{"command": "improve", "status": "failed", "error": "x" * 1000}]
    )

    assert "x" * 300 in body
    assert "x" * 301 not in body


def test_publish_run_status_creates_comment_when_absent() -> None:
    gitlab = _FakeGitLab()

    note_id = publish_run_status(
        project_id=1,
        mr_iid=2,
        entries=[{"command": "improve", "status": "failed", "error": "boom"}],
        gitlab=gitlab,
    )

    assert note_id == 101
    assert gitlab.posted == [(1, 2, gitlab.posted[0][2])]
    assert gitlab.posted[0][2].startswith(STATUS_HEADER)
    assert "HEAD `abcdef123456`" in gitlab.posted[0][2]
    assert gitlab.updated == []


def test_publish_run_status_updates_existing_comment() -> None:
    gitlab = _FakeGitLab(
        notes=[
            {"id": 7, "body": "unrelated"},
            {"id": 9, "body": f"{STATUS_HEADER}\nold"},
        ]
    )

    note_id = publish_run_status(
        project_id=1,
        mr_iid=2,
        entries=[{"command": "improve", "status": "success", "run_id": 4}],
        gitlab=gitlab,
    )

    assert note_id == 9
    assert gitlab.posted == []
    assert len(gitlab.updated) == 1
    project_id, mr_iid, updated_id, body = gitlab.updated[0]
    assert (project_id, mr_iid, updated_id) == (1, 2, 9)
    assert "成功" in body
    assert "old" not in body


def test_publish_run_status_retry_success_replaces_previous_failure() -> None:
    gitlab = _FakeGitLab()
    publish_run_status(
        project_id=1,
        mr_iid=2,
        entries=[{"command": "improve", "status": "failed", "error": "boom"}],
        gitlab=gitlab,
    )
    gitlab.notes = [{"id": 101, "body": gitlab.posted[0][2]}]

    publish_run_status(
        project_id=1,
        mr_iid=2,
        entries=[{"command": "improve", "status": "success", "run_id": 5}],
        gitlab=gitlab,
    )

    assert len(gitlab.posted) == 1
    assert len(gitlab.updated) == 1
    assert "成功" in gitlab.updated[0][3]
    assert "boom" not in gitlab.updated[0][3]


def test_publish_run_status_is_non_fatal_on_gitlab_failure() -> None:
    class _BrokenGitLab(_FakeGitLab):
        def list_mr_notes(self, _project_id: int, _mr_iid: int):
            raise RuntimeError("gitlab down")

    assert publish_run_status(
        project_id=1,
        mr_iid=2,
        entries=[{"command": "improve", "status": "failed"}],
        gitlab=_BrokenGitLab(),
    ) is None


def test_publish_run_status_still_posts_when_head_lookup_fails() -> None:
    class _NoHeadGitLab(_FakeGitLab):
        def get_mr_diff_refs(self, _project_id: int, _mr_iid: int):
            raise RuntimeError("refs unavailable")

    gitlab = _NoHeadGitLab()
    assert publish_run_status(
        project_id=1,
        mr_iid=2,
        entries=[{"command": "improve", "status": "failed"}],
        gitlab=gitlab,
    ) == 101
    assert "HEAD" not in gitlab.posted[0][2]
