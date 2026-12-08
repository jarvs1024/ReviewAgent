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
