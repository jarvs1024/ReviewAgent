"""`reviewagent/review/runner.py` + ImproveCommand 薄壳门面回归测试."""
from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace

import pytest

from reviewagent.commands.improve import ImproveCommand
from reviewagent.config import current
from reviewagent.review.runner import Callbacks, RunContext, run


def test_new_without_init_can_resolve_dependencies():
    cmd = ImproveCommand.__new__(ImproveCommand)
    cmd.project_id, cmd.mr_iid = 1, 2
    cmd.repo_context = ""
    cmd.ws = SimpleNamespace(worktree=None, diff_file=None)
    profile, rule_set, policy = cmd._lazy_deps()
    assert profile.name == "ssd-python-autotest"
    assert rule_set.verbatim_body
    assert policy.keywords()


def _callbacks(**overrides) -> Callbacks:
    kwargs = dict(
        split_diff=lambda diff_file, files: {},
        diff_line_map=lambda: {},
        read_lines=lambda fp: [],
        read_line_count=lambda fp, ws: -1,
        stat_bytes=lambda fp: -1,
        blob_sha=lambda fp, ws: None,
        head_sha=lambda: None,
        new_files=lambda diff_file: set(),
        collect_cross_refs=lambda files, diff_by_file, worktree: {},
        build_chunk_prompt=lambda *a, **kw: "",
        build_batch_prompt=lambda *a, **kw: "",
        call_chunk=lambda prompt, ws, fp: None,
        build_user_prompt=lambda: "",
        super_call_agent=lambda ws: {},
        set_token_summary=lambda p, c, m, cost: None,
        budget_fn=lambda diff_lines: 0,
    )
    kwargs.update(overrides)
    return Callbacks(**kwargs)


def _ctx(tmp_path: Path, *, diff_line_map, cfg=None, **callback_overrides) -> RunContext:
    diff_file = tmp_path / ".diff"
    diff_file.write_text("", encoding="utf-8")
    return RunContext(
        project_id=34, mr_iid=999,
        ws=SimpleNamespace(worktree=tmp_path, diff_file=diff_file),
        repo_context="",
        cfg=cfg or dataclasses.replace(current(), review_exclude_extensions=()),
        profile=SimpleNamespace(
            name="test-profile", language="fake", scoring={}, rule_keys={},
            fingerprint="profile-fp",
        ),
        rule_set=SimpleNamespace(verbatim_body="", fingerprint="ruleset-fp"),
        dynamic_rules=None,
        policy=SimpleNamespace(),
        callbacks=_callbacks(diff_line_map=diff_line_map, **callback_overrides),
    )


def test_run_empty_diff_returns_skip_summary(tmp_path):
    ctx = _ctx(tmp_path, diff_line_map=lambda: {})
    result = run(ctx)
    assert result == {
        "summary_md": "## 改进总览\n\n无代码文件变更，跳过检视。",
        "suggestions": [],
    }
    assert ctx.review_mode == "business"


def test_run_test_only_diff_reports_skipped_paths(tmp_path):
    cfg = dataclasses.replace(
        current(),
        review_exclude_extensions=(),
        improve_review_mode="auto",
        improve_skip_test_paths=("tests/",),
    )
    ctx = _ctx(
        tmp_path,
        diff_line_map=lambda: {"tests/test_x.py": {1}},
        cfg=cfg,
        split_diff=lambda diff_file, files: {fp: "" for fp in files},
    )
    result = run(ctx)
    assert result == {
        "summary_md": (
            "## 改进总览\n\n> ⏭️ 以下 1 个测试/配置文件跳过检视: tests/test_x.py"
        ),
        "suggestions": [],
    }
    assert ctx.review_mode == "test"


def test_facade_merge_chunks_delegates(monkeypatch):
    from reviewagent.commands import improve as improve_module

    monkeypatch.setattr(
        improve_module, "config",
        dataclasses.replace(current(), improve_min_score=50),
    )
    results = [{
        "summary_md": "",
        "suggestions": [{
            "file": "a.py", "start_line": 3, "severity": "medium",
            "header": "h", "rationale": "why", "label": "potential bug",
        }],
    }]

    filtered = ImproveCommand._merge_chunks(results)
    assert filtered == {"summary_md": "## 改进总览\n\n未发现问题。", "suggestions": []}

    monkeypatch.setattr(
        ImproveCommand, "_score_suggestion", staticmethod(lambda s: 100),
    )
    kept = ImproveCommand._merge_chunks(results)
    assert kept["summary_md"] == (
        "## 改进总览\n\n- **`a.py`**L3 — **h** [MEDIUM/potential bug]: why"
    )
    assert [s["file"] for s in kept["suggestions"]] == ["a.py"]


def test_facade_budget_override_reaches_runner(tmp_path, monkeypatch):
    """门面注入的 `_full_source_budget_bytes` 覆盖必须经 Callbacks 抵达 runner.

    预算被替换成 1 字节 → 唯一文件必然超预算 → 不走基类整源码捷径, 走 strategy 路径.
    """
    from reviewagent.llm.base import LLMResult

    (tmp_path / "small.py").write_text("x = 1\n", encoding="utf-8")
    ws = SimpleNamespace(worktree=tmp_path, diff_file=tmp_path / ".diff")

    cmd = ImproveCommand.__new__(ImproveCommand)
    cmd.project_id, cmd.mr_iid = 34, 999
    cmd.ws = ws
    cmd.repo_context = ""
    cmd._last_oc_result = None

    monkeypatch.setattr(cmd, "_diff_line_map", lambda: {"small.py": {1}})
    monkeypatch.setattr(cmd, "_split_diff_by_file", lambda df, files: {fp: "" for fp in files})
    monkeypatch.setattr(
        cmd, "_collect_cross_file_refs_for_mr",
        lambda files, dbf, wt: {fp: [] for fp in files},
    )

    chunk_calls: list[str] = []

    def _fake_chunk(prompt, w, fp):
        chunk_calls.append(fp)
        return LLMResult(
            data={"summary_md": "", "suggestions": []},
            prompt_tokens=1, completion_tokens=1, model="test",
        )

    monkeypatch.setattr(cmd, "_call_chunk", _fake_chunk)

    def _no_base_prompt():
        raise AssertionError("超预算单文件不应走基类整源码路径")

    monkeypatch.setattr(cmd, "_build_user_prompt", _no_base_prompt)
    monkeypatch.setattr(cmd, "_full_source_budget_bytes", lambda n: 1)

    result = cmd._call_agent(ws)

    assert "summary_md" in result and "suggestions" in result
    assert len(chunk_calls) == 1


def test_failed_chunk_is_not_marked_reviewed(tmp_path, monkeypatch):
    """LLM 失败的 chunk 不写 reviewed_file_state.

    否则下一轮增量按"已检视 0 条"复用，一次 LLM 抖动就让该文件永久跳过检视。
    """
    from reviewagent.llm.base import LLMResult
    import reviewagent.telemetry.store as store_mod

    upserted: list[str] = []

    class _Store:
        def get_file_review_states(self, *_args):
            return {}

        def list_suggestions(self, **_kwargs):
            return []

        def upsert_file_review_state(self, **kwargs):
            upserted.append(kwargs["file_path"])

    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())

    def _fake_chunk(prompt, ws, fp):
        if fp == "a.py":
            raise RuntimeError("Control request timeout: initialize")
        return LLMResult(
            data={"summary_md": "", "suggestions": []},
            prompt_tokens=1, completion_tokens=1, model="test",
        )

    cfg = dataclasses.replace(
        current(),
        review_exclude_extensions=(),
        improve_batch_enabled=False,
        improve_parallel_workers=1,
    )
    ctx = _ctx(
        tmp_path,
        diff_line_map=lambda: {"a.py": {1}, "b.py": {2}},
        cfg=cfg,
        split_diff=lambda diff_file, files: {fp: "+x = 1\n" for fp in files},
        head_sha=lambda: "head-1",
        call_chunk=_fake_chunk,
    )
    ctx.policy = SimpleNamespace(
        score_suggestion=lambda s: 100,
        test_feature_density=lambda fp, n: 0.0,
    )

    result = run(ctx)

    assert upserted == ["b.py"]
    # 部分失败仍算 success, 但汇总必须注明, 否则与「未发现问题」无法区分
    assert "1/2 个分片调用失败" in result["summary_md"]


def test_single_file_reused_skips_llm(tmp_path, monkeypatch):
    """单文件内容未变时先走增量复用，不再触发基类全量 LLM 捷径。"""
    import reviewagent.telemetry.store as store_mod

    upserted: list[str] = []

    class _Store:
        def get_file_review_states(self, *_args):
            return {
                "a.py": {
                    "blob_sha": "blob-1",
                    "head_sha": "old-head",
                    "profile_fingerprint": "profile-fp",
                    "ruleset_fingerprint": "ruleset-fp",
                }
            }

        def list_suggestions(self, **_kwargs):
            return []

        def upsert_file_review_state(self, **kwargs):
            upserted.append(kwargs["file_path"])

    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())

    def _unexpected(*_args, **_kwargs):
        raise AssertionError("未变更的单文件不应调用 LLM 或采集跨文件引用")

    ctx = _ctx(
        tmp_path,
        diff_line_map=lambda: {"a.py": {1}},
        split_diff=lambda diff_file, files: {fp: "+x = 1\n" for fp in files},
        head_sha=lambda: "head-1",
        blob_sha=lambda fp, ws: "blob-1",
        collect_cross_refs=_unexpected,
        super_call_agent=_unexpected,
        call_chunk=_unexpected,
    )
    ctx.policy = SimpleNamespace(
        extract_symbols=lambda diff: ["x"],
        score_suggestion=lambda s: 100,
        test_feature_density=lambda fp, n: 0.0,
    )

    result = run(ctx)

    assert result["summary_md"] == "## 改进总览\n\n未发现问题。"
    assert upserted == ["a.py"]


def test_single_file_changed_uses_super_shortcut(tmp_path, monkeypatch):
    """单文件内容变化时仍保留原基类捷径，避免额外分片开销。"""
    import reviewagent.telemetry.store as store_mod

    class _Store:
        def get_file_review_states(self, *_args):
            return {
                "a.py": {
                    "blob_sha": "old-blob",
                    "head_sha": "old-head",
                    "profile_fingerprint": "profile-fp",
                    "ruleset_fingerprint": "ruleset-fp",
                }
            }

        def list_suggestions(self, **_kwargs):
            return []

    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())
    super_calls: list[object] = []

    def _super(ws):
        super_calls.append(ws)
        return {"summary_md": "## 改进总览\n\n未发现问题。", "suggestions": []}

    def _unexpected_chunk(*_args, **_kwargs):
        raise AssertionError("单文件捷径不应再进入分片路径")

    ctx = _ctx(
        tmp_path,
        diff_line_map=lambda: {"a.py": {1}},
        split_diff=lambda diff_file, files: {fp: "+x = 1\n" for fp in files},
        head_sha=lambda: "head-1",
        blob_sha=lambda fp, ws: "new-blob",
        super_call_agent=_super,
        call_chunk=_unexpected_chunk,
    )
    ctx.policy = SimpleNamespace(
        extract_symbols=lambda diff: ["x"],
        score_suggestion=lambda s: 100,
        test_feature_density=lambda fp, n: 0.0,
    )

    result = run(ctx)

    assert result["summary_md"] == "## 改进总览\n\n未发现问题。"
    assert super_calls == [ctx.ws]


def test_run_raises_when_all_chunks_fail(tmp_path):
    """全部 chunk 失败 → 整体失败.

    Why: 失败 chunk 只是空结果占位, merge_chunks 会把它包装成「未发现问题」,
    run 记 success —— MR 1312 的 credit limit 故障就这样被静默吞掉过.
    """
    def _boom(prompt, ws, fp):
        raise RuntimeError("qoder-sdk reported error: credit usage limit")

    cfg = dataclasses.replace(
        current(),
        review_exclude_extensions=(),
        improve_batch_enabled=False,
        improve_parallel_workers=1,
    )
    ctx = _ctx(
        tmp_path,
        diff_line_map=lambda: {"a.py": {1}, "b.py": {2}},
        cfg=cfg,
        split_diff=lambda diff_file, files: {fp: "+x = 1\n" for fp in files},
        call_chunk=_boom,
    )
    ctx.policy = SimpleNamespace(
        score_suggestion=lambda s: 100,
        test_feature_density=lambda fp, n: 0.0,
    )

    with pytest.raises(RuntimeError, match="credit usage limit"):
        run(ctx)


def test_review_deadline_returns_completed_and_discards_unfinished(tmp_path, monkeypatch):
    """到达检视截止时间: 返回已完成分片结果，未完成分片丢弃且不写已检视状态."""
    import threading
    import time

    from reviewagent.llm.base import LLMResult
    import reviewagent.telemetry.store as store_mod

    upserted: list[str] = []

    class _Store:
        def get_file_review_states(self, *_args):
            return {}

        def list_suggestions(self, **_kwargs):
            return []

        def upsert_file_review_state(self, **kwargs):
            upserted.append(kwargs["file_path"])

    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())

    release = threading.Event()
    called: list[str] = []

    def _fake_chunk(prompt, ws, fp):
        called.append(fp)
        if fp == "a.py":
            return LLMResult(
                data={
                    "summary_md": "",
                    "suggestions": [{
                        "file": "a.py", "start_line": 1, "severity": "medium",
                        "header": "h", "rationale": "r", "label": "potential bug",
                    }],
                },
                prompt_tokens=1, completion_tokens=1, model="test",
            )
        if fp == "b.py":
            release.wait(timeout=2.0)
            return LLMResult(
                data={"summary_md": "", "suggestions": []},
                prompt_tokens=1, completion_tokens=1, model="test",
            )
        raise AssertionError(f"超时后不应再启动分片: {fp}")

    cfg = dataclasses.replace(
        current(),
        review_exclude_extensions=(),
        improve_batch_enabled=False,
        improve_parallel_workers=1,
    )
    ctx = _ctx(
        tmp_path,
        diff_line_map=lambda: {"a.py": {1}, "b.py": {2}, "c.py": {3}},
        cfg=cfg,
        split_diff=lambda diff_file, files: {fp: "+x = 1\n" for fp in files},
        head_sha=lambda: "head-1",
        call_chunk=_fake_chunk,
    )
    ctx.policy = SimpleNamespace(
        score_suggestion=lambda s: 100,
        test_feature_density=lambda fp, n: 0.0,
    )
    ctx.review_deadline = time.monotonic() + 0.2

    t0 = time.monotonic()
    result = run(ctx)
    elapsed = time.monotonic() - t0
    release.set()

    assert elapsed < 1.0
    assert called == ["a.py", "b.py"]
    assert upserted == ["a.py"]
    assert [s["file"] for s in result["suggestions"]] == ["a.py"]
    assert "已完成 1/3 个分片" in result["summary_md"]
    assert "其余 2 个分片未检视（已丢弃）" in result["summary_md"]
    assert result["_review_deadline_hit"] is True
    assert result["_review_deadline_info"]["completed"] == 1
    assert result["_review_deadline_info"]["discarded"] == 2


def test_chunk_checkpoint_saved_and_reused_on_retry(tmp_path, monkeypatch):
    """已完成分片落盘；同 head/blob 重试直接复用 checkpoint，不再调 LLM."""
    from reviewagent.llm.base import LLMResult
    import reviewagent.telemetry.store as store_mod

    saved: dict[str, dict] = {}
    upserted_files: list[str] = []

    class _Store:
        def get_file_review_states(self, *_args):
            return {}

        def list_suggestions(self, **_kwargs):
            return []

        def upsert_file_review_state(self, **kwargs):
            upserted_files.append(kwargs["file_path"])

        def get_improve_checkpoints(self, *, project_id, mr_iid, head_sha):
            return dict(saved)

        def upsert_improve_checkpoint(self, **kwargs):
            saved[kwargs["group_hash"]] = {
                "context_fingerprint": kwargs["context_fingerprint"],
                "result": kwargs["result"],
                "prompt_tokens": kwargs["prompt_tokens"],
                "completion_tokens": kwargs["completion_tokens"],
                "cost_credits": kwargs["cost_credits"],
                "model": kwargs["model"],
            }

    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())

    calls: list[str] = []

    def _fake_chunk(prompt, ws, fp):
        calls.append(fp)
        return LLMResult(
            data={
                "summary_md": "",
                "suggestions": [{
                    "file": fp, "start_line": 1, "severity": "medium",
                    "header": "h", "rationale": "r", "label": "potential bug",
                }],
            },
            prompt_tokens=3, completion_tokens=4, model="test",
        )

    cfg = dataclasses.replace(
        current(),
        review_exclude_extensions=(),
        improve_batch_enabled=False,
        improve_parallel_workers=1,
    )

    def _make_ctx():
        ctx = _ctx(
            tmp_path,
            diff_line_map=lambda: {"a.py": {1}, "b.py": {1}},
            cfg=cfg,
            split_diff=lambda diff_file, files: {fp: "+x = 1\n" for fp in files},
            head_sha=lambda: "head-1",
            call_chunk=_fake_chunk,
        )
        ctx.policy = SimpleNamespace(
            score_suggestion=lambda s: 100,
            test_feature_density=lambda fp, n: 0.0,
        )
        return ctx

    result1 = run(_make_ctx())
    assert calls == ["a.py", "b.py"]
    assert len(saved) == 2
    assert sorted(
        chk["result"]["suggestions"][0]["file"] for chk in saved.values()
    ) == ["a.py", "b.py"]
    assert sorted(s["file"] for s in result1["suggestions"]) == ["a.py", "b.py"]

    # 重试 (例如上一轮发布前进程被杀): 已落盘分片直接复用, 不重新调 LLM
    result2 = run(_make_ctx())
    assert calls == ["a.py", "b.py"]
    assert sorted(s["file"] for s in result2["suggestions"]) == ["a.py", "b.py"]
    assert upserted_files == ["a.py", "b.py", "a.py", "b.py"]


def test_checkpoint_store_roundtrip(tmp_path):
    """Store checkpoint 增/查/删."""
    from reviewagent.telemetry.store import Store

    store = Store(tmp_path / "t.db")
    store.upsert_improve_checkpoint(
        project_id=7, mr_iid=1, head_sha="h1", group_hash="g1",
        files=["a.py"],
        context_fingerprint="ctx1",
        result={"summary_md": "", "suggestions": [{"file": "a.py"}]},
        prompt_tokens=2, completion_tokens=3, cost_credits=0.5, model="m",
    )
    got = store.get_improve_checkpoints(project_id=7, mr_iid=1, head_sha="h1")
    assert set(got) == {"g1"}
    assert got["g1"]["result"]["suggestions"][0]["file"] == "a.py"
    assert got["g1"]["context_fingerprint"] == "ctx1"
    assert got["g1"]["prompt_tokens"] == 2

    assert store.delete_improve_checkpoints(project_id=7, mr_iid=1) == 1
    assert store.get_improve_checkpoints(project_id=7, mr_iid=1, head_sha="h1") == {}


def test_improve_publish_propagates_deadline_marker_and_cleans_checkpoints(monkeypatch):
    from reviewagent.commands import improve as improve_module
    from reviewagent.commands.improve import ImproveCommand
    import reviewagent.telemetry.store as store_mod

    cmd = ImproveCommand.__new__(ImproveCommand)
    cmd.project_id, cmd.mr_iid = 34, 999
    cmd.gitlab = None
    monkeypatch.setattr(cmd, "_lazy_deps", lambda: (None, None, None))
    monkeypatch.setattr(
        improve_module, "_publish_impl",
        lambda *a, **kw: {"suggestion_count": 0},
    )
    cleaned: list[dict] = []

    class _Store:
        def delete_improve_checkpoints(self, **kwargs):
            cleaned.append(kwargs)

    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())

    out = cmd._publish({
        "summary_md": "",
        "suggestions": [],
        "_review_deadline_hit": True,
        "_review_deadline_info": {"completed": 1, "total": 3, "discarded": 2},
    })

    assert out["review_deadline_hit"] is True
    assert out["review_deadline_info"]["discarded"] == 2
    assert cleaned == [{"project_id": 34, "mr_iid": 999}]


def test_maybe_enqueue_resume_after_deadline_respects_max_rounds(monkeypatch):
    from reviewagent.workers import tasks

    enqueued: list[dict] = []

    def _fake_enqueue(**kwargs):
        enqueued.append(kwargs)
        return ["job-r1"]

    monkeypatch.setattr(tasks, "enqueue_mr_chain", _fake_enqueue)

    results = [{
        "command": "improve", "status": "success",
        "result": {
            "status": "success",
            "review_deadline_hit": True,
            "review_deadline_info": {"completed": 2, "total": 5, "discarded": 3},
        },
    }]

    # round 0 → 入队第 1 轮续跑
    job = tasks._maybe_enqueue_resume_after_deadline(
        results=results, project_id=7, mr_iid=1320,
        triggered_by="webhook", actor_username="u", resume_round=0,
    )
    assert job == "job-r1"
    assert enqueued[-1]["resume_round"] == 1
    assert enqueued[-1]["bypass_dedup"] is True
    assert enqueued[-1]["commands"] == ("improve",)

    # round 1 → 入队第 2 轮续跑
    tasks._maybe_enqueue_resume_after_deadline(
        results=results, project_id=7, mr_iid=1320,
        triggered_by="webhook", actor_username="u", resume_round=1,
    )
    assert enqueued[-1]["resume_round"] == 2

    # round 2 → 达到 max=2 不再续跑
    before = len(enqueued)
    assert tasks._maybe_enqueue_resume_after_deadline(
        results=results, project_id=7, mr_iid=1320,
        triggered_by="webhook", actor_username="u", resume_round=2,
    ) is None
    assert len(enqueued) == before

    # 无进度 (completed=0) / 未超时 → 不续跑
    no_progress = [{
        "command": "improve", "status": "success",
        "result": {
            "status": "success", "review_deadline_hit": True,
            "review_deadline_info": {"completed": 0, "total": 5},
        },
    }]
    assert tasks._maybe_enqueue_resume_after_deadline(
        results=no_progress, project_id=7, mr_iid=1320,
        triggered_by="webhook", actor_username="u", resume_round=0,
    ) is None
    assert tasks._maybe_enqueue_resume_after_deadline(
        results=[{"command": "improve", "status": "success", "result": {"status": "success"}}],
        project_id=7, mr_iid=1320, triggered_by="webhook", actor_username="u",
        resume_round=0,
    ) is None


def test_call_chunk_caps_timeout_to_remaining_deadline(monkeypatch):
    """_call_chunk 的 LLM 超时必须按检视剩余时间收紧，保证到点及时退出."""
    import time

    from reviewagent.commands import improve as improve_module

    cmd = ImproveCommand.__new__(ImproveCommand)
    cmd.project_id, cmd.mr_iid = 34, 999
    cmd._review_deadline = time.monotonic() + 30
    captured: dict = {}

    class _Client:
        def run(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                prompt_tokens=1, completion_tokens=1, model="m", cost_credits=0.0,
            )

    monkeypatch.setattr(improve_module, "get_client", lambda: _Client())
    cmd._call_chunk("p", SimpleNamespace(worktree="."), "a.py")
    assert 1 <= captured["timeout"] <= 30

    cmd._review_deadline = time.monotonic() - 1
    with pytest.raises(TimeoutError, match="review deadline exceeded"):
        cmd._call_chunk("p", SimpleNamespace(worktree="."), "a.py")
