from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from reviewagent.commands._common import BaseCommandError
from reviewagent.workers import tasks


class _FakeLock:
    def __init__(self, *, acquire_ok: bool = True) -> None:
        self.acquire_ok = acquire_ok
        self.events: list[str] = []

    def acquire(self, **_kwargs: Any) -> bool:
        self.events.append("acquire")
        return self.acquire_ok

    def release(self) -> None:
        self.events.append("release")


class _FakeLocks:
    def __init__(self, lock: _FakeLock) -> None:
        self.lock = lock

    def get_lock(self, _project_id: int, _mr_iid: int) -> _FakeLock:
        return self.lock


@pytest.fixture
def status_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def spy(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(tasks, "_publish_status_non_fatal", spy)
    return calls


@pytest.fixture
def worker_env(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeLock, list[dict[str, Any]]]:
    lock = _FakeLock()
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(tasks, "locks", _FakeLocks(lock))
    monkeypatch.setattr(tasks, "_verify_job_manifest", lambda **_kwargs: None)
    monkeypatch.setattr(
        tasks,
        "get_store",
        lambda: SimpleNamespace(
            sweep_orphaned_runs_for_mr=lambda **_kwargs: 0,
            mark_lock_timeout_runs_for_mr=lambda **_kwargs: 0,
        ),
    )
    monkeypatch.setattr(tasks, "_publish_status_non_fatal", lambda **kw: calls.append(kw))
    return lock, calls


def test_run_describe_publishes_success_with_run_metadata(
    worker_env: tuple[_FakeLock, list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock, calls = worker_env
    monkeypatch.setattr(
        tasks,
        "_run_command",
        lambda *_args, **_kwargs: {
            "status": "success",
            "duration_ms": 1200,
            "run_id": 31,
        },
    )

    result = tasks.run_describe(
        project_id=1,
        mr_iid=2,
        triggered_by="note",
        actor_username="alice",
    )

    assert result["run_id"] == 31
    assert calls == [
        {
            "project_id": 1,
            "mr_iid": 2,
            "entries": [
                {
                    "command": "describe",
                    "status": "success",
                    "duration_ms": 1200,
                    "run_id": 31,
                    "error": None,
                }
            ],
        }
    ]
    assert lock.events == ["acquire", "release"]


def test_run_describe_publishes_failure_and_reraises(
    worker_env: tuple[_FakeLock, list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock, calls = worker_env

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise BaseCommandError("LLM timeout", run_id=32, duration_ms=2300)

    monkeypatch.setattr(tasks, "_run_command", fail)

    with pytest.raises(BaseCommandError, match="LLM timeout"):
        tasks.run_describe(
            project_id=1,
            mr_iid=2,
            triggered_by="note",
            actor_username="alice",
        )

    assert calls[0]["entries"] == [
        {
            "command": "describe",
            "status": "failed",
            "duration_ms": 2300,
            "run_id": 32,
            "error": "LLM timeout",
        }
    ]
    assert lock.events == ["acquire", "release"]


def test_run_describe_publishes_lock_timeout(
    monkeypatch: pytest.MonkeyPatch, status_spy: list[dict[str, Any]]
) -> None:
    lock = _FakeLock(acquire_ok=False)
    monkeypatch.setattr(tasks, "locks", _FakeLocks(lock))
    monkeypatch.setattr(
        tasks, "_run_command", lambda *_args, **_kwargs: pytest.fail("must not run")
    )

    with pytest.raises(RuntimeError, match="per-MR lock timeout"):
        tasks.run_describe(
            project_id=1,
            mr_iid=2,
            triggered_by="note",
            actor_username="alice",
        )

    assert status_spy[0]["entries"][0]["status"] == "failed"
    assert "lock timeout" in status_spy[0]["entries"][0]["error"]
    assert lock.events == ["acquire"]


def test_single_command_chain_publishes_skipped_inner_status(
    worker_env: tuple[_FakeLock, list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lock, calls = worker_env
    monkeypatch.setattr(
        tasks,
        "_run_command",
        lambda *_args, **_kwargs: {
            "status": "skipped",
            "duration_ms": 5,
            "run_id": 41,
            "reason": "already_described",
        },
    )

    result = tasks.run_mr_chain(
        commands=["describe"],
        project_id=1,
        mr_iid=2,
        triggered_by="webhook",
        actor_username="alice",
    )

    assert result[0]["status"] == "success"
    assert calls[0]["entries"][0]["status"] == "skipped"
    assert calls[0]["entries"][0]["run_id"] == 41
    assert calls[0]["entries"][0]["error"] == "already_described"


def test_parallel_chain_publishes_one_ordered_aggregate(
    worker_env: tuple[_FakeLock, list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lock, calls = worker_env

    def run(command: str, **_kwargs: Any) -> dict[str, Any]:
        if command == "improve":
            raise BaseCommandError("improve failed", run_id=52, duration_ms=900)
        return {"status": "success", "duration_ms": 100, "run_id": 51}

    monkeypatch.setattr(tasks, "_run_command", run)

    result = tasks.run_mr_chain(
        commands=["describe", "improve"],
        project_id=1,
        mr_iid=2,
        triggered_by="webhook",
        actor_username="alice",
    )

    assert [item["command"] for item in result] == ["describe", "improve"]
    assert [item["status"] for item in result] == ["success", "failed"]
    assert len(calls) == 1
    assert calls[0]["entries"] == [
        {
            "command": "describe",
            "status": "success",
            "duration_ms": 100,
            "run_id": 51,
            "error": None,
        },
        {
            "command": "improve",
            "status": "failed",
            "duration_ms": 900,
            "error": "improve failed",
            "run_id": 52,
        },
    ]


def test_chain_lock_timeout_publishes_failure(
    worker_env: tuple[_FakeLock, list[dict[str, Any]]],
) -> None:
    lock, calls = worker_env
    lock.acquire_ok = False

    result = tasks.run_mr_chain(
        commands=["improve"],
        project_id=1,
        mr_iid=2,
        triggered_by="webhook",
        actor_username="alice",
    )

    assert result == [{"command": "lock", "status": "failed", "error": "lock_timeout"}]
    assert calls[0]["entries"] == [
        {
            "command": "chain",
            "status": "failed",
            "duration_ms": None,
            "run_id": None,
            "error": "lock_timeout",
        }
    ]


def test_chain_manifest_mismatch_publishes_failure_before_lock(
    monkeypatch: pytest.MonkeyPatch, status_spy: list[dict[str, Any]]
) -> None:
    class _MustNotLock:
        def get_lock(self, _project_id: int, _mr_iid: int) -> None:
            pytest.fail("lock must not be touched before manifest verification")

    def mismatch(**_kwargs: Any) -> None:
        raise RuntimeError("job.profile_mismatch: stale fingerprint")

    monkeypatch.setattr(tasks, "locks", _MustNotLock())
    monkeypatch.setattr(tasks, "_verify_job_manifest", mismatch)

    with pytest.raises(RuntimeError, match="job.profile_mismatch"):
        tasks.run_mr_chain(
            commands=["improve"],
            project_id=1,
            mr_iid=2,
            triggered_by="webhook",
            actor_username="alice",
        )

    assert status_spy[0]["entries"] == [
        {
            "command": "chain",
            "status": "failed",
            "duration_ms": None,
            "run_id": None,
            "error": "job.profile_mismatch: stale fingerprint",
        }
    ]
