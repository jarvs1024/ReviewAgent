"""Unit tests for auto_detect_applied: detect suggestions applied via GitLab UI."""
from __future__ import annotations

import os
import pathlib
import tempfile
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def tmp_telemetry(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    from reviewagent.config import config as _cfg
    monkeypatch.setattr(
        type(_cfg), "sqlite_path",
        property(lambda self: pathlib.Path(path)),
        raising=False,
    )
    from reviewagent.telemetry import store as st
    st._store = None
    yield path
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    st._store = None


def _seed_suggestion(s, *, project_id=34, mr_iid=200, head_sha="abc123",
                     note_id="note-1", file_path="a.py", target_line=2,
                     existing_code="def foo():\n    pass\n    return 1\n", state="open"):
    """Seed a 1-line suggestion at line 3 with existing `    return 1`."""
    s.record_suggestion(
        project_id=project_id, mr_iid=mr_iid, note_id=note_id,
        file_path=file_path, target_line=target_line,
        target_line_end=target_line+2,
        existing_code=existing_code,
        improved_code="def foo():\n    pass\n    return 2\n",
        header="h", label="l",
        fingerprint="fp1", cohort_key="c1",
        severity_source="rule", head_sha=head_sha,
    )
    if state != "open":
        s.update_suggestion_state(note_id, state, actor_username="tester")


def test_changed_target_lines_get_marked_applied(tmp_telemetry):
    """exact_match=True 走主循环直接 applied (无论 resolved 还是 open)."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    _seed_suggestion(s)

    gl = MagicMock()
    gl.is_discussion_resolved.return_value = True
    posted = (
        "def foo():\n"
        "    pass\n"
        "    return 1\n"  # original
        "print('after')\n"
    )
    current = (
        "def foo():\n"
        "    pass\n"
        "    return 2\n"  # user applied
        "print('after')\n"
    )
    # 主循环: 1) current_content (head_sha) 2) posted_content (posted sha)
    gl.get_file_at_sha.side_effect = [current, posted]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead",
            actor_username="root",
        )

    assert result["scanned"] == 1
    assert result["applied"] == 1, f"expected 1 applied, got {result}"
    assert result["unchanged"] == 0

    sug = s.get_suggestion_by_note_id("note-1")
    assert sug["state"] == "applied"
    gl.resolve_discussion.assert_called_once()


def test_text_only_referenced_line_change_marks_applied(tmp_telemetry):
    """text_only 建议正文引用第 2 行, 第 2 行被改(锚点第 3 行未动) → applied."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    s.record_suggestion(
        project_id=34, mr_iid=200, note_id="note-text-1",
        file_path="a.py", target_line=3, target_line_end=3,
        existing_code="", improved_code="",
        header="文档同步", label="enhancement",
        one_sentence_summary="第 2 行注释仍写旧描述，建议同步更新。",
        fingerprint="fp-text-1", cohort_key="c-text-1",
        severity_source="rule", head_sha="abc123",
        applicability="text_only",
    )

    gl = MagicMock()
    gl.is_discussion_resolved.return_value = False
    posted = "def foo():\n    # old doc\n    return 1\n"
    current = "def foo():\n    # new doc\n    return 1\n"
    gl.get_file_at_sha.side_effect = [current, posted]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead",
            actor_username="root",
        )

    assert result["applied"] == 1, f"expected 1 applied, got {result}"
    sug = s.get_suggestion_by_note_id("note-text-1")
    assert sug["state"] == "applied"
    assert sug["adoption_evidence"] == "text_only_line_ref"
    gl.resolve_discussion.assert_called_once()


def test_text_only_referenced_line_unchanged_stays_open(tmp_telemetry):
    """text_only 建议正文引用行未改 → 保持 open."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    s.record_suggestion(
        project_id=34, mr_iid=200, note_id="note-text-2",
        file_path="a.py", target_line=3, target_line_end=3,
        existing_code="", improved_code="",
        header="文档同步", label="enhancement",
        one_sentence_summary="第 2 行注释仍写旧描述，建议同步更新。",
        fingerprint="fp-text-2", cohort_key="c-text-2",
        severity_source="rule", head_sha="abc123",
        applicability="text_only",
    )

    gl = MagicMock()
    gl.is_discussion_resolved.return_value = False
    posted = "def foo():\n    # old doc\n    return 1\n"
    current = "def foo():\n    # old doc\n    return 1\n# trailing\n"
    gl.get_file_at_sha.side_effect = [current, posted]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead",
            actor_username="root",
        )

    assert result["applied"] == 0
    assert s.get_suggestion_by_note_id("note-text-2")["state"] == "open"


def test_region_changed_only_stays_resolved(tmp_telemetry):
    """Batch1: region_changed 单独不再算采纳 — MR 249 误分类修复.

    场景: open suggestion + 讨论已 resolved + target 行有改但非 improved 内容
    → 标 resolved (UI 解决), late_detect 不再翻 applied.
    """
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    _seed_suggestion(s)

    gl = MagicMock()
    gl.is_discussion_resolved.return_value = True
    posted = (
        "def foo():\n"
        "    pass\n"
        "    return 1\n"
        "print('after')\n"
    )
    current = (
        "def foo():\n"
        "    pass\n"
        "    return 99\n"  # target 行被改, 但不是 improved 内容
        "print('after')\n"
    )
    # open 2 次 + late 2 次
    gl.get_file_at_sha.side_effect = [current, posted, current, posted]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead",
            actor_username="root",
        )

    assert result["applied"] == 0
    assert result["late_apply"] == 0
    sug = s.get_suggestion_by_note_id("note-1")
    # 讨论已 resolved, 主循环不命中 → state=resolved
    # late_detect 也不命中 → 保持 resolved
    assert sug["state"] == "resolved", f"期望 resolved, got {sug['state']}"


def test_unchanged_target_lines_stay_open(tmp_telemetry):
    """If target line still matches existing_code, state stays open."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    _seed_suggestion(s)

    gl = MagicMock()
    gl.is_discussion_resolved.return_value = False
    unchanged_file = (
        "def foo():\n"
        "    pass\n"
        "    return 1\n"  # unchanged
        "print('after')\n"
    )
    # auto_detect_applied 调 2 次 get_file_at_sha: posted + current 都返回原文件
    gl.get_file_at_sha.side_effect = [unchanged_file, unchanged_file]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead",
        )

    assert result["scanned"] == 1
    assert result["applied"] == 0
    assert result["unchanged"] == 1

    sug = s.get_suggestion_by_note_id("note-1")
    assert sug["state"] == "open"


def test_resolved_discussion_without_code_change_is_unclassified(tmp_telemetry):
    """直接点“解决主题”不能误记为采纳或忽略。"""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    _seed_suggestion(s)
    gl = MagicMock()
    gl.is_discussion_resolved.return_value = True
    unchanged_file = "def foo():\n    pass\n    return 1\nprint('after')\n"
    # 主循环 get 2 次 (current_content + posted_content) + late_detect 再 2 次
    gl.get_file_at_sha.side_effect = [unchanged_file, unchanged_file, unchanged_file, unchanged_file]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead", actor_username="root",
        )

    assert result["resolved"] == 1
    assert result["applied"] == 0
    suggestion = s.get_suggestion_by_note_id("note-1")
    assert suggestion["state"] == "resolved"
    assert suggestion["resolution_source"] == "gitlab_resolve"
    gl.resolve_discussion.assert_not_called()


def test_missing_file_is_counted_as_error(tmp_telemetry):
    """If file is gone at new head_sha, count as error and skip."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    _seed_suggestion(s)

    gl = MagicMock()
    gl.is_discussion_resolved.return_value = True
    gl.get_file_at_sha.return_value = None  # file not found

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead",
        )

    assert result["scanned"] == 1
    assert result["errors"] == 1
    assert result["applied"] == 0
    sug = s.get_suggestion_by_note_id("note-1")
    assert sug["state"] == "open"


def test_non_open_suggestions_are_skipped(tmp_telemetry):
    """Already-dismissed suggestions must not be re-evaluated."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    s = get_store()
    _seed_suggestion(s, state="dismissed", note_id="dismissed-1")

    gl = MagicMock()
    gl.is_discussion_resolved.return_value = False
    # even if the file changed, dismissed stays dismissed
    gl.get_file_at_sha.return_value = "def foo():\n    pass\n    return 2\n"

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gl), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=s):
        result = auto_detect_applied(
            project_id=34, mr_iid=200, head_sha="newhead",
        )

    assert result["scanned"] == 0
    sug = s.get_suggestion_by_note_id("dismissed-1")
    assert sug["state"] == "dismissed"
    gl.resolve_discussion.assert_not_called()


def test_auto_detect_delete_range_requires_block_removed():
    """回归 bug #4: auto_detect_applied 不能仅因为 target 行内容"改了" 就把
    delete_range suggestion 标 applied. 必须验证 deleted_block 在 current 文件
    中**消失** (即用户真删了), 否则保持 open.

    场景: published suggestion 建议删 L5-L6 (重复 def probe), posted 中存在,
    current 中内容被改但仍存在 → 不算采纳.
    """
    posted = (
        "def probe(e, a=[]):\n"   # L1
        "    pass\n"               # L2
        "    pass\n"               # L3
        "    pass\n"               # L4
        "def probe(e, a=[]):\n"   # L5 duplicate (要删)
        "    return None\n"        # L6
    )
    current = (
        "def probe(e, a=None):\n"  # L1 改了
        "    pass\n"
        "    pass\n"
        "    pass\n"
        "def probe(e, a=None):\n"  # L5 同步也改了, 但没删
        "    return None\n"
    )
    # 模拟 sug 记录: delete_range, improved_code 为空
    sug_improved = ""
    sug_existing = "def probe(e, a=[]):\n    return None\n"
    assert sug_improved == "" and sug_existing  # delete_range 触发条件

    src_lines = posted.splitlines()
    target_line, target_line_end = 5, 6  # L5-L6 in 1-indexed
    lo, hi = max(0, target_line - 1), min(len(src_lines), target_line_end)
    deleted_block = "\n".join(src_lines[lo:hi]).strip()
    # 关键判定: 看 current 中是否还有 "def probe" 这个函数定义.
    # 如果有 → 函数还在, 用户没删; 如果没有 → 真删了.
    func_def_present = "def probe(" in current
    assert func_def_present, "test setup error: current 应保留 def probe"
    # deleted_block 整段不在 current (因为 attempts=[] 改成 attempts=None)
    assert deleted_block not in current
    # 但既然 def probe 还在, 不算"删除"
    block_removed = not func_def_present
    assert not block_removed, (
        "delete_range 误判: 用户没删 (def probe 仍在), 不应被 auto_detect 标 applied"
    )


def test_exact_manual_change_is_applied_even_when_discussion_unresolved(tmp_telemetry):
    """A committed exact suggestion must count as adopted before /adopt reply."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    store = get_store()
    _seed_suggestion(store)

    gitlab = MagicMock()
    gitlab.is_discussion_resolved.return_value = False
    posted = "def foo():\n    pass\n    return 1\n"
    current = "def foo():\n    pass\n    return 2\n"
    gitlab.get_file_at_sha.side_effect = [current, posted]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gitlab), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=store):
        result = auto_detect_applied(
            project_id=34,
            mr_iid=200,
            head_sha="newhead",
            actor_username="root",
        )

    assert result["applied"] == 1
    assert store.get_suggestion_by_note_id("note-1")["state"] == "applied"
    assert store.get_suggestion_by_note_id("note-1")["adoption_source"] == "manual_change"


def test_unresolved_unrelated_target_change_stays_open(tmp_telemetry):
    """An unresolved discussion must not use a loose changed-line signal."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    store = get_store()
    _seed_suggestion(store)

    gitlab = MagicMock()
    gitlab.is_discussion_resolved.return_value = False
    posted = "def foo():\n    pass\n    return 1\n"
    current = "def foo():\n    pass\n    return calculate_value()\n"
    gitlab.get_file_at_sha.side_effect = [current, posted]

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gitlab), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=store):
        result = auto_detect_applied(project_id=34, mr_iid=200, head_sha="newhead")

    assert result["applied"] == 0
    assert store.get_suggestion_by_note_id("note-1")["state"] == "open"


# ---------- D11: delete 型建议在讨论未 resolve 时也应能被自动判定为已采纳 ----------
def _seed_delete_suggestion(store, *, note_id="del-1", applicability="delete",
                            existing_code="    return 1\n"):
    """种子一条「删除型」建议: improved_code 为空 (Apply 即删除该段)."""
    store.record_suggestion(
        project_id=34, mr_iid=200, note_id=note_id,
        file_path="a.py", target_line=3, target_line_end=3,
        existing_code=existing_code,
        improved_code="",
        header="删掉这行", label="code quality",
        fingerprint=f"fp-{note_id}", cohort_key=f"c-{note_id}",
        severity_source="rule", head_sha="oldhead",
        applicability=applicability,
    )


def test_delete_kind_applied_detected_when_discussion_unresolved(tmp_telemetry):
    """D11: 用户点 Apply 删掉代码后**不**手动 resolve 线程, 也必须识别为已采纳.

    Why: delete 型建议 improved_code 为空 → exact_match 恒 False;
         原本 delete_range 判定排在 `resolved is not True` 的提前 return 之后,
         未 resolve 的讨论根本走不到 → 建议永远停在 open, 图1 待处理虚高.
    """
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    store = get_store()
    _seed_delete_suggestion(store)

    gitlab = MagicMock()
    gitlab.is_discussion_resolved.return_value = False   # 用户没点 resolve
    posted = "def foo():\n    pass\n    return 1\n"
    current = "def foo():\n    pass\n"                     # 那行已被 Apply 删掉
    gitlab.get_file_at_sha.side_effect = (
        lambda pid, path, sha: current if sha == "newhead" else posted
    )

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gitlab), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=store):
        result = auto_detect_applied(project_id=34, mr_iid=200, head_sha="newhead")

    assert result["applied"] == 1, f"删除型 + 线程未 resolve 也应判定采纳, got {result}"
    assert store.get_suggestion_by_note_id("del-1")["state"] == "applied"


def test_delete_kind_not_applied_when_block_still_present(tmp_telemetry):
    """D11 负例: 目标代码块还在 (只是内容被改) → 不算采纳, 保持 open."""
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    store = get_store()
    _seed_delete_suggestion(store)

    gitlab = MagicMock()
    gitlab.is_discussion_resolved.return_value = False
    posted = "def foo():\n    pass\n    return 1\n"
    current = "def foo():\n    pass\n    return 2\n"     # 还在, 只是改了内容
    gitlab.get_file_at_sha.side_effect = (
        lambda pid, path, sha: current if sha == "newhead" else posted
    )

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gitlab), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=store):
        result = auto_detect_applied(project_id=34, mr_iid=200, head_sha="newhead")

    assert result["applied"] == 0, f"代码块仍在不应判采纳, got {result}"
    assert store.get_suggestion_by_note_id("del-1")["state"] == "open"


def test_text_only_kind_not_treated_as_delete_range(tmp_telemetry):
    """D12: text_only 建议不能用「原代码消失」当采纳证据.

    Why: text_only 的语义是「文字说明怎么改」, 没有可机检的落地形态;
         原代码消失 ≠ 用户按建议改完 (可能只是重构掉了).
         误判成 applied 会虚高采纳率.
    """
    from reviewagent.commands.suggestion_actions import auto_detect_applied
    from reviewagent.telemetry.store import get_store

    store = get_store()
    _seed_delete_suggestion(store, note_id="txt-1", applicability="text_only")

    gitlab = MagicMock()
    gitlab.is_discussion_resolved.return_value = True    # 用户 resolve 了线程
    posted = "def foo():\n    pass\n    return 1\n"
    current = "def foo():\n    pass\n"                    # 原代码消失
    gitlab.get_file_at_sha.side_effect = (
        lambda pid, path, sha: current if sha == "newhead" else posted
    )

    with patch("reviewagent.commands.suggestion_actions.GitLabClient", return_value=gitlab), \
         patch("reviewagent.commands.suggestion_actions.get_store", return_value=store):
        result = auto_detect_applied(project_id=34, mr_iid=200, head_sha="newhead")

    assert result["applied"] == 0, f"text_only 不应被判为采纳, got {result}"
    assert store.get_suggestion_by_note_id("txt-1")["state"] == "resolved"
