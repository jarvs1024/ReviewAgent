from __future__ import annotations

import json
import re
from typing import Any

from reviewagent.review.publishing import build_agent_copy_block


def _entry(
    *,
    note_id: str = "abc123",
    kind: str = "inline",
    applicability: str = "replace",
    existing: str = "old_line\n",
    improved: str = "new_line\n",
    rule_keys: Any = ["R-OTHER:null_safety"],
    start: int = 152,
    severity: str = "medium",
) -> dict[str, Any]:
    return {
        "note_id": note_id,
        "kind": kind,
        "raw": {
            "file": "a/b.py",
            "start_line": start,
            "existing_code": existing,
            "improved_code": improved,
            "rule_keys": rule_keys,
            "severity": severity,
        },
        "normalised": {
            "file": "a/b.py",
            "new_line": start,
            "severity": severity,
            "label": "potential bug",
            "header": "初始 Tries 为 None 时崩溃",
            "rationale": "L126 已显式判定",
            "applicability": applicability,
            "improved_code": improved,
        },
    }


def _parse_payload(block: str) -> dict[str, Any]:
    match = re.search(r"(`{3,})json\n(.+)\n\1\s*$", block)
    assert match, block
    raw = match.group(2)
    assert "\n" not in raw, "payload must be a single line"
    return json.loads(raw)


def test_block_is_single_line_json_with_copy_hint() -> None:
    block = build_agent_copy_block(
        [_entry()], project_id=7, mr_iid=1316, head_sha="4e11441dabc",
    )
    assert block.startswith("> 📋 **一键复制给 Agent**")
    doc = _parse_payload(block)
    assert doc["schema"] == "reviewagent.suggestions/v1"
    assert doc["mr"] == {"project_id": 7, "mr_iid": 1316, "head_sha": "4e11441dabc"}
    assert doc["count"] == 1
    item = doc["suggestions"][0]
    assert item["note_id"] == "abc123"
    assert item["file"] == "a/b.py"
    assert (item["start_line"], item["end_line"]) == (152, 152)
    assert item["severity"] == "MEDIUM"
    assert item["rule_keys"] == ["R-OTHER:null_safety"]
    assert item["existing_code"] == "old_line"
    assert item["improved_code"] == "new_line"
    assert item["applicability"] == "replace"
    assert "/adopt <note_id>" in doc["instructions"]


def test_end_line_spans_existing_code_lines() -> None:
    entry = _entry(existing="l1\nl2\nl3\n", start=10)
    doc = _parse_payload(
        build_agent_copy_block([entry], project_id=1, mr_iid=2)
    )
    assert doc["suggestions"][0]["end_line"] == 12


def test_applicability_delete_and_text_only_passthrough() -> None:
    entries = [
        _entry(note_id="d", applicability="delete", improved=""),
        _entry(note_id="t", applicability="text_only", kind="general", improved=""),
    ]
    doc = _parse_payload(build_agent_copy_block(entries, project_id=1, mr_iid=2))
    assert [s["applicability"] for s in doc["suggestions"]] == ["delete", "text_only"]
    assert doc["suggestions"][1]["kind"] == "general"


def test_fence_expands_beyond_backticks_in_content() -> None:
    entry = _entry(improved="```python\nx = 1\n```\n")
    block = build_agent_copy_block([entry], project_id=1, mr_iid=2)
    fence = re.search(r"^(`{3,})json$", block, re.MULTILINE).group(1)
    assert len(fence) >= 4
    _parse_payload(block)


def test_long_fields_are_truncated_and_flagged() -> None:
    entry = _entry(existing="x" * 9000)
    entry["normalised"]["rationale"] = "y" * 3000
    doc = _parse_payload(build_agent_copy_block([entry], project_id=1, mr_iid=2))
    assert doc["truncated"] is True
    item = doc["suggestions"][0]
    assert len(item["existing_code"]) <= 8100
    assert item["rationale"].endswith("…")


def test_total_size_cap_omits_tail_suggestions() -> None:
    entries = [
        _entry(note_id=f"n{i}", existing="z" * 7900) for i in range(20)
    ]
    doc = _parse_payload(build_agent_copy_block(entries, project_id=1, mr_iid=2))
    assert doc["omitted"] > 0
    assert doc["count"] == len(doc["suggestions"])
    assert len(doc["suggestions"]) + doc["omitted"] == 20


def test_empty_posted_returns_empty_string() -> None:
    assert build_agent_copy_block([], project_id=1, mr_iid=2) == ""


def test_rule_keys_string_and_missing_are_normalised() -> None:
    doc = _parse_payload(
        build_agent_copy_block(
            [_entry(rule_keys="R-ONE"), _entry(note_id="b", rule_keys=None)],
            project_id=1, mr_iid=2,
        )
    )
    assert doc["suggestions"][0]["rule_keys"] == ["R-ONE"]
    assert doc["suggestions"][1]["rule_keys"] == []
