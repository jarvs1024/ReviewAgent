"""SQLite 持久化 — WAL 模式 + 薄 DAO.

表:
    mr_activity: MR 元信息快照（每次活动更新）
    review_runs: 每次检视任务执行记录
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from reviewagent.config import config
from reviewagent.gitlab.client import client as _gl
from reviewagent.logging_setup import logger
from reviewagent.telemetry.models import MRRecord, ReviewRun


# /adopt 校验失败仍写一行 action='adopted' 作为审计 (validation_status 区分),
# 但它不是一次真实采纳 — action_counts 统计必须排除, 否则 adopted 计数虚高.
_ADOPT_VALIDATION_FAILURES = frozenset({
    "same-head", "content-unavailable", "target-unchanged",
})


def is_effective_action(action: str, validation_status: str | None) -> bool:
    """判断一条 suggestion_action 是否代表一次真实生效的操作.

    action='adopted' 但校验失败 / 目标已是 dismissed|resolved|superseded 时不算采纳;
    重复 /adopt 一个已 applied 的建议 (already-applied) 仍计入 adopted.

    公开 API: API 层（时间线端点的 `effective` 列）必须与统计口径**同源** ——
    在 SQL 里重写一遍规则会随规则演进悄悄漂移。
    """
    if action != "adopted":
        return True
    status = (validation_status or "").strip()
    if status in _ADOPT_VALIDATION_FAILURES:
        return False
    if status.startswith("already-") and status != "already-applied":
        return False
    return True


#: 兼容别名（历史私有名，仍被多处引用）
_is_effective_action = is_effective_action


def _enrich_web_url(row: dict) -> dict:
    """给 MR dict 加 web_url 字段 (调 GitLab API 拿 path_with_namespace).

    失败时静默跳过 (不影响主体查询). 项目级缓存, 同一项目内多次调只打一次 API.
    """
    try:
        url = _gl.get_mr_web_url(row["project_id"], row["mr_iid"])
    except Exception as e:  # noqa: BLE001 — 不让 enrich 失败影响主路径
        logger.debug("store._enrich_web_url failed: {}", e)
        url = None
    if url:
        row["web_url"] = url
    return row


# ---------- DDL ----------
_DDL = """
CREATE TABLE IF NOT EXISTS mr_activity (
    project_id          INTEGER NOT NULL,
    mr_iid              INTEGER NOT NULL,
    title               TEXT,
    author_username     TEXT,
    author_sticky       TEXT,
    source_branch       TEXT,
    target_branch       TEXT,
    state               TEXT,
    created_at          TIMESTAMP,
    updated_at          TIMESTAMP,
    merged_at           TIMESTAMP,
    description_generated INTEGER DEFAULT 0,
    last_review_at      TIMESTAMP,
    last_activity_at    TIMESTAMP,
    no_more_review      INTEGER DEFAULT 0,   -- 已发送 max_review_calls 提示
    PRIMARY KEY (project_id, mr_iid)
);

CREATE TABLE IF NOT EXISTS review_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id          INTEGER NOT NULL,
    mr_iid              INTEGER NOT NULL,
    command             TEXT NOT NULL,
    triggered_by        TEXT NOT NULL,
    actor_username      TEXT,
    job_id              TEXT,          -- RQ job id, 用于把 run 精确归属到任务
    started_at          TIMESTAMP NOT NULL,
    finished_at         TIMESTAMP,
    status              TEXT NOT NULL,
    error               TEXT,
    model               TEXT,          -- 实际生效模型 (provider 回报; 未回报则 NULL)
    model_configured    TEXT,          -- 请求时配置模型 id (run 发起时的配置值)
    prompt_tokens       INTEGER DEFAULT 0,
    completion_tokens   INTEGER DEFAULT 0,
    total_tokens        INTEGER DEFAULT 0,
    duration_ms         INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_runs_project_mr ON review_runs(project_id, mr_iid);
CREATE INDEX IF NOT EXISTS idx_runs_started ON review_runs(started_at);
CREATE INDEX IF NOT EXISTS idx_mr_state ON mr_activity(state);

-- suggestion_actions: /adopt /dismiss 事件追踪
CREATE TABLE IF NOT EXISTS suggestion_actions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id          INTEGER NOT NULL,
    mr_iid              INTEGER NOT NULL,
    suggestion_note_id  TEXT NOT NULL,         -- GitLab discussion/note id (字符串)
    file_path           TEXT,
    target_line         INTEGER,
    action              TEXT NOT NULL,         -- 'adopted' | 'dismissed'
    actor_username      TEXT,
    reason              TEXT,
    validation_status   TEXT,                  -- /adopt: ok / target-unchanged / content-unavailable etc.
    adoption_source     TEXT,                  -- ui_apply / manual_change / adopt_command / unknown
    head_sha_posted     TEXT,                  -- /adopt: suggestion 发布时的 head_sha
    head_sha_current    TEXT,                  -- /adopt: 当前 head_sha
    created_at          TIMESTAMP NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actions_project_mr ON suggestion_actions(project_id, mr_iid);
CREATE INDEX IF NOT EXISTS idx_actions_suggestion ON suggestion_actions(suggestion_note_id);

-- dismissed_patterns: 被忽略意见的「特征指纹」沉淀 (2026-11-24)
-- 用途: 下次检视时把「历史同类问题已被忽略」注入 prompt, 让 AI 别再提同类建议.
-- 粒度: pattern_fingerprint (L2 特征) —— 目录模式 + 规则键 + 标题词根;
--       cohort_key (L1 精确) —— 「同一个问题」, 用于当前 MR 内精确匹配.
-- ⚠️ 只记录「技术判断类」的忽略 (false_positive / preference) ——
--    out_of_scope / already_fixed 与 AI 判断能力无关, 记录只会污染 prompt.
CREATE TABLE IF NOT EXISTS dismissed_patterns (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id          INTEGER NOT NULL,
    mr_iid              INTEGER NOT NULL,   -- 仅当前 MR 的后续检视复用
    pattern_fingerprint TEXT NOT NULL,   -- L2 特征指纹 (24 hex)
    cohort_key          TEXT,              -- L1 精确指纹 (同一处代码)
    rule_key            TEXT,              -- 命中的规则键 (最强信号)
    file_path_pattern   TEXT,              -- 目录模式 (testcase/test_tcg/Locking/**)
    title_signature     TEXT,              -- 标题词根摘要
    severity            TEXT,
    dismissed_reason    TEXT,              -- 用户原始原因 (最重要)
    dismissal_kind      TEXT,              -- false_positive / preference / ...
    dismissed_by        TEXT,
    suggestion_note_id  TEXT,              -- 溯源: 原始 GitLab discussion
    original_title      TEXT,
    original_detail     TEXT,
    occurrence_count    INTEGER DEFAULT 1, -- 累计被 dismiss 次数
    created_at          TIMESTAMP NOT NULL,
    updated_at          TIMESTAMP,
    last_seen_at        TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_dp_pattern ON dismissed_patterns(project_id, pattern_fingerprint);
CREATE INDEX IF NOT EXISTS idx_dp_rule ON dismissed_patterns(project_id, rule_key);
CREATE INDEX IF NOT EXISTS idx_dp_cohort ON dismissed_patterns(project_id, cohort_key);
CREATE INDEX IF NOT EXISTS idx_dp_seen ON dismissed_patterns(project_id, last_seen_at);

-- suggestions: 记录 improve 发布的每条 suggestion (用于 /adopt 验证)
CREATE TABLE IF NOT EXISTS suggestions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id          INTEGER NOT NULL,
    mr_iid              INTEGER NOT NULL,
    note_id             TEXT NOT NULL,         -- GitLab discussion/note id (字符串)
    file_path           TEXT NOT NULL,
    target_line         INTEGER NOT NULL,
    target_line_end     INTEGER,               -- 多行替换时的结束行
    existing_code       TEXT,                  -- 原文 (用于 /adopt 验证匹配)
    improved_code       TEXT,
    header              TEXT,
    severity            TEXT,
    head_sha            TEXT NOT NULL,         -- 发布时的 head_sha
    state               TEXT DEFAULT 'open',   -- open / applied / dismissed / resolved / superseded
    applied_at          TIMESTAMP,
    adoption_source     TEXT,                  -- ui_apply / manual_change / adopt_command / unknown
    dismissed_at        TIMESTAMP,
    dismissed_by        TEXT,
    created_at          TIMESTAMP NOT NULL,
    updated_at          TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_sug_project_mr ON suggestions(project_id, mr_iid);
CREATE INDEX IF NOT EXISTS idx_sug_note_id ON suggestions(note_id);
CREATE INDEX IF NOT EXISTS idx_sug_state ON suggestions(state);

-- reviewed_file_state: 每个文件上次被检视时的内容指纹 + head_sha (V9 增量复用)
-- 用途: apply 到文件 A 后 push 新 commit → 只有 A 的 blob 变 → 仅重检 A, 复用 B/C/D.
-- (整 MR head_sha 复用在 apply 循环里收益为 0, 因为每次 push 都改 head)
CREATE TABLE IF NOT EXISTS reviewed_file_state (
    project_id      INTEGER NOT NULL,
    mr_iid          INTEGER NOT NULL,
    file_path       TEXT NOT NULL,
    blob_sha        TEXT,                  -- 文件内容指纹 (sha1 of raw bytes at head); NULL=未知
    head_sha        TEXT,                   -- 记录时的 MR head_sha
    suggestion_count INTEGER DEFAULT 0,    -- 该文件本轮产出的建议数 (0=无建议也记录, 避免重检空跑)
    profile_fingerprint TEXT,              -- 记录时的 profile 指纹; NULL=未知 (旧库/旧行)
    ruleset_fingerprint TEXT,              -- 记录时的 RuleSet 指纹; NULL=未知 (旧库/旧行)
    reviewed_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (project_id, mr_iid, file_path)
);

-- improve_chunk_checkpoints: 分片级断点 (超时/进程被杀后重试直接复用已完成分片, 不重复调 LLM)
-- 成功 publish 后按 (project_id, mr_iid) 删除; head_sha + context_fingerprint 不一致自动失效.
CREATE TABLE IF NOT EXISTS improve_chunk_checkpoints (
    project_id          INTEGER NOT NULL,
    mr_iid              INTEGER NOT NULL,
    head_sha            TEXT NOT NULL,
    group_hash          TEXT NOT NULL,
    files_json          TEXT,
    context_fingerprint TEXT NOT NULL,
    result_json         TEXT NOT NULL,
    prompt_tokens       INTEGER DEFAULT 0,
    completion_tokens   INTEGER DEFAULT 0,
    cost_credits        REAL DEFAULT 0,
    model               TEXT,
    created_at          TIMESTAMP NOT NULL,
    PRIMARY KEY (project_id, mr_iid, head_sha, group_hash)
);
"""



def _norm_iso(s: str | None) -> str | None:
    """归一化 ISO 时间字符串 — DB created_at 是 UTC "+00:00" 格式, SQLite 字符串
    比较走字典序, 跟 "+08:00" 等格式混用会错位. 统一转 UTC 后给 SQLite datetime() 比较."""
    if not s:
        return s
    try:
        from datetime import datetime, timezone as _tz
        norm = s.replace("Z", "+00:00") if s.endswith("Z") else s
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            # naive 当作 UTC (DB 写入路径都是 UTC)
            dt = dt.replace(tzinfo=_tz.utc)
        # 输出 SQLite datetime() 兼容的 "YYYY-MM-DD HH:MM:SS" UTC
        return dt.astimezone(_tz.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return s  # 解析失败就原样返回, 不让边界失效


# ---------- 单例 ----------
_store: "Store | None" = None


def get_store() -> "Store":
    global _store
    if _store is None:
        _store = Store(config.sqlite_path)
    return _store


# ---------- Store 类 ----------
class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        logger.info("telemetry.store init path={}", path)

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(_DDL)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(suggestions)")}
            migrations = {
                "applied_at": "ALTER TABLE suggestions ADD COLUMN applied_at TIMESTAMP",
                "dismissed_at": "ALTER TABLE suggestions ADD COLUMN dismissed_at TIMESTAMP",
                "dismissed_by": "ALTER TABLE suggestions ADD COLUMN dismissed_by TEXT",
                "dismissed_reason": "ALTER TABLE suggestions ADD COLUMN dismissed_reason TEXT",
                "rule_keys": "ALTER TABLE suggestions ADD COLUMN rule_keys TEXT",
                "one_sentence_summary": "ALTER TABLE suggestions ADD COLUMN one_sentence_summary TEXT",
                "importance": "ALTER TABLE suggestions ADD COLUMN importance INTEGER",
                "score": "ALTER TABLE suggestions ADD COLUMN score INTEGER",
                "fingerprint": "ALTER TABLE suggestions ADD COLUMN fingerprint TEXT",
                "cohort_key": "ALTER TABLE suggestions ADD COLUMN cohort_key TEXT",
                "severity_source": "ALTER TABLE suggestions ADD COLUMN severity_source TEXT",
                "label": "ALTER TABLE suggestions ADD COLUMN label TEXT",
                "posted_at": "ALTER TABLE suggestions ADD COLUMN posted_at TIMESTAMP",
    "adoption_source": "ALTER TABLE suggestions ADD COLUMN adoption_source TEXT",
                "resolved_at": "ALTER TABLE suggestions ADD COLUMN resolved_at TIMESTAMP",
                "resolved_by": "ALTER TABLE suggestions ADD COLUMN resolved_by TEXT",
                "resolution_source": "ALTER TABLE suggestions ADD COLUMN resolution_source TEXT",
                # Batch2/3: 同一问题跨多轮重复发布时, 用 cohort_generation 区分代际
                "cohort_generation": "ALTER TABLE suggestions ADD COLUMN cohort_generation INTEGER DEFAULT 1",
                # Batch2/3: 新 suggestion 取代旧 suggestion 时记录被取代的 note_id
                "supersedes_note_id": "ALTER TABLE suggestions ADD COLUMN supersedes_note_id TEXT",
                "superseded_at": "ALTER TABLE suggestions ADD COLUMN superseded_at TIMESTAMP",
                # Batch2: 采纳证据等级 (audit 字段, 写进 adoption_evidence)
                "adoption_evidence": "ALTER TABLE suggestions ADD COLUMN adoption_evidence TEXT",
                # Batch4: 关联到的 commit sha (Apply suggestion 时记录)
                "applied_commit_sha": "ALTER TABLE suggestions ADD COLUMN applied_commit_sha TEXT",
                # Batch5: 内容指纹 (existing_code normalize 后 hash), 不依赖 line,
                # 行号变化 (如 Apply docstring 后 +1) 仍能命中 dedup.
                "content_fingerprint": "ALTER TABLE suggestions ADD COLUMN content_fingerprint TEXT",
                # 建议的可 Apply 语义 (replace / delete / text_only) ——
                # 审计用: text_only 没有 Apply 按钮, delete 的 Apply 会删代码行.
                "applicability": "ALTER TABLE suggestions ADD COLUMN applicability TEXT",
            }
            for column, sql in migrations.items():
                if column not in columns:
                    conn.execute(sql)
            run_columns = {row[1] for row in conn.execute("PRAGMA table_info(review_runs)")}
            for column, sql in {
                "triggered_by": "ALTER TABLE review_runs ADD COLUMN triggered_by TEXT",
                "rule_keys_cited": "ALTER TABLE review_runs ADD COLUMN rule_keys_cited TEXT",
                "suggestion_count": "ALTER TABLE review_runs ADD COLUMN suggestion_count INTEGER DEFAULT 0",
                "cost_credits": "ALTER TABLE review_runs ADD COLUMN cost_credits REAL DEFAULT 0",
                # Batch: 记录 LLM provider (opencode / qodercli), 给 MR detail API 用
                "llm_provider": "ALTER TABLE review_runs ADD COLUMN llm_provider TEXT",
                # E8: model 一列历史上塞了两种语义 (配置 id vs provider 回报名),
                # 拆成 model(实际生效) + model_configured(请求时配置 id).
                "model_configured": "ALTER TABLE review_runs ADD COLUMN model_configured TEXT",
                # 2026-12-14 (MR 1319): run 归属到 RQ job, 供 lock_timeout 精确收尾.
                "job_id": "ALTER TABLE review_runs ADD COLUMN job_id TEXT",
            }.items():
                if column not in run_columns:
                    conn.execute(sql)
            action_columns = {row[1] for row in conn.execute("PRAGMA table_info(suggestion_actions)")}
            if "adoption_source" not in action_columns:
                conn.execute("ALTER TABLE suggestion_actions ADD COLUMN adoption_source TEXT")
            dismissed_pattern_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(dismissed_patterns)")
            }
            if "mr_iid" not in dismissed_pattern_columns:
                conn.execute("ALTER TABLE dismissed_patterns ADD COLUMN mr_iid INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dp_mr "
                "ON dismissed_patterns(project_id, mr_iid, pattern_fingerprint)"
            )
            # reviewed_file_state: Task 15 增量复用需感知 profile / RuleSet 变化.
            # 旧库缺列 → NULL（"未知 → 不因指纹拒绝复用"），升级后首次写入补全.
            file_state_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(reviewed_file_state)")
            }
            for column, sql in {
                "profile_fingerprint": (
                    "ALTER TABLE reviewed_file_state ADD COLUMN profile_fingerprint TEXT"
                ),
                "ruleset_fingerprint": (
                    "ALTER TABLE reviewed_file_state ADD COLUMN ruleset_fingerprint TEXT"
                ),
            }.items():
                if column not in file_state_columns:
                    conn.execute(sql)
            conn.execute(
                """
                UPDATE suggestion_actions
                SET adoption_source = CASE
                    WHEN action != 'adopted' THEN NULL
                    WHEN validation_status = 'gitlab-ui-apply' THEN 'ui_apply'
                    WHEN validation_status = 'ui-apply' THEN 'ui_apply'
                    WHEN validation_status = 'ok' THEN 'adopt_command'
                    ELSE 'unknown'
                END
                WHERE adoption_source IS NULL
                """
            )
            conn.execute(
                """
                UPDATE suggestions
                SET adoption_source = COALESCE(
                    (SELECT sa.adoption_source
                     FROM suggestion_actions sa
                     WHERE sa.suggestion_note_id = suggestions.note_id
                       AND sa.action = 'adopted'
                     ORDER BY sa.id DESC LIMIT 1),
                    'unknown'
                )
                WHERE state = 'applied' AND adoption_source IS NULL
                """
            )
            # mr_activity.last_activity_at — 任何 review / suggestion / action 触发后更新
            # dashboard 用 "MR 最后活动时间" (区别于 last_review_at = 上次触发 review).
            mr_columns = {row[1] for row in conn.execute("PRAGMA table_info(mr_activity)")}
            if "last_activity_at" not in mr_columns:
                conn.execute("ALTER TABLE mr_activity ADD COLUMN last_activity_at TIMESTAMP")
                # 新加列, 给所有现存 MR 回填 (MAX 语义, 不会回退)
                self._backfill_last_activity(conn)
            if "no_more_review" not in mr_columns:
                conn.execute(
                    "ALTER TABLE mr_activity ADD COLUMN no_more_review INTEGER DEFAULT 0"
                )
                # 旧实现把标记追加在 title 尾部 (污染采集数据) → 迁到独立列
                conn.execute(
                    "UPDATE mr_activity "
                    "SET no_more_review = 1, "
                    "    title = REPLACE(title, ' [no_more_review]', '') "
                    "WHERE title LIKE '%no_more_review%'"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sug_cohort ON suggestions(mr_iid, cohort_key)"
            )
            # Backfill content_fingerprint (2026-08 fix):
            # 之前 improve.py 用 normalised.get("existing_code") (恒 None) 算 fp
            # → 所有记录的 content_fingerprint 都是空串 hash (e3b0c442...),
            # content-based dedup 完全失效. 修复后从 existing_code 列回填.
            # 幂等: 回填后 fp ≠ empty_fp, 下次 init 查询返回 0 行.
            import hashlib as _bf_hash
            import re as _bf_re
            _empty_fp = _bf_hash.sha256(b"").hexdigest()[:16]
            _bf_rows = conn.execute(
                "SELECT id, existing_code FROM suggestions "
                "WHERE (content_fingerprint IS NULL OR content_fingerprint = ?) "
                "  AND existing_code IS NOT NULL AND existing_code != ''",
                [_empty_fp],
            ).fetchall()
            if _bf_rows:
                for _bf_r in _bf_rows:
                    _bf_norm = _bf_re.sub(r"\s+", " ", (_bf_r["existing_code"] or "").strip())
                    _bf_fp = _bf_hash.sha256(_bf_norm.encode("utf-8")).hexdigest()[:16]
                    conn.execute(
                        "UPDATE suggestions SET content_fingerprint=? WHERE id=?",
                        [_bf_fp, _bf_r["id"]],
                    )
                logger.info(
                    "telemetry.store backfill content_fingerprint rows={}",
                    len(_bf_rows),
                )
            # cohort_key 口径迁移 (2026-11):
            # 旧算法 = file+header, 同文件多处「同标题但不同位置」的独立问题会被
            # 误并成一个 cohort → 汇总少算、采纳率虚高. 新算法见 telemetry.cohort
            # (file+header+内容指纹), 需要回填存量行, 否则旧 MR 仍按旧口径聚合.
            # 用 user_version 一次性门控; 手工 `PRAGMA user_version=0` 可强制重跑.
            if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                from reviewagent.telemetry.cohort import cohort_key as _ck
                _ck_rows = conn.execute(
                    "SELECT id, file_path, header, existing_code, target_line, "
                    "       cohort_key FROM suggestions"
                ).fetchall()
                _ck_updated = 0
                for _ck_r in _ck_rows:
                    _ck_new = _ck(
                        _ck_r["file_path"], _ck_r["header"],
                        _ck_r["existing_code"], _ck_r["target_line"],
                    )
                    if _ck_new != _ck_r["cohort_key"]:
                        conn.execute(
                            "UPDATE suggestions SET cohort_key=? WHERE id=?",
                            [_ck_new, _ck_r["id"]],
                        )
                        _ck_updated += 1
                conn.execute("PRAGMA user_version = 1")
                if _ck_updated:
                    logger.info(
                        "telemetry.store backfill cohort_key rows={}", _ck_updated,
                    )

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(
            str(self.path),
            timeout=10,
            isolation_level=None,  # autocommit; 我们用显式 BEGIN
            check_same_thread=False,
        )
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.row_factory = sqlite3.Row
            yield conn
        finally:
            conn.close()

    def ping(self) -> None:
        """轻量探针：在真实连接上执行 `SELECT 1`（不写库；失败直接抛错）."""
        with self._conn() as conn:
            conn.execute("SELECT 1").fetchone()

    # ---------- MR ----------
    def upsert_mr(self, mr: MRRecord) -> None:
        """插入或更新 MR；保留已有 author_sticky（不被覆盖）."""
        with self._conn() as conn:
            conn.execute("BEGIN")
            try:
                conn.execute(
                    """
                    INSERT INTO mr_activity (
                        project_id, mr_iid, title, author_username,
                        source_branch, target_branch, state,
                        created_at, updated_at, merged_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(project_id, mr_iid) DO UPDATE SET
                        title = excluded.title,
                        source_branch = excluded.source_branch,
                        target_branch = excluded.target_branch,
                        state = excluded.state,
                        updated_at = excluded.updated_at,
                        merged_at = COALESCE(excluded.merged_at, mr_activity.merged_at)
                    """,
                    (
                        mr.project_id, mr.mr_iid, mr.title, mr.author_username,
                        mr.source_branch, mr.target_branch, mr.state,
                        _fmt_dt(mr.created_at), _fmt_dt(mr.updated_at), _fmt_dt(mr.merged_at),
                    ),
                )
                conn.execute(
                    """
                    UPDATE mr_activity
                    SET author_sticky = COALESCE(author_sticky, author_username)
                    WHERE project_id = ? AND mr_iid = ?
                    """,
                    (mr.project_id, mr.mr_iid),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def mark_description_generated(self, project_id: int, mr_iid: int) -> None:
        with self._conn() as conn:
            now = _fmt_dt(_utcnow())
            conn.execute(
                """
                UPDATE mr_activity
                SET description_generated = 1, last_review_at = ?, last_activity_at = ?
                WHERE project_id = ? AND mr_iid = ?
                """,
                (now, now, project_id, mr_iid),
            )

    def update_mr_title(self, project_id: int, mr_iid: int, title: str) -> None:
        """同步 MR 标题（/describe 改写 GitLab 标题后调用）.

        Why 需要这个方法: `mr_activity.title` 是在检视**开始前**写入的旧标题,
        而 `/describe` 随后把 GitLab 上的标题换成 LLM 生成的新标题却不回写 ——
        于是 telemetry 与 GitLab 永久漂移（dashboard 显示旧标题；
        同一 MR 第二次 describe 换个说法就对不上；E2E 的 mr_activity 审计持续报错）。

        未知 MR 静默跳过: 同步是尽力而为, 不能因为它把整个 describe 打断。
        """
        with self._conn() as conn:
            now = _fmt_dt(_utcnow())
            conn.execute(
                """
                UPDATE mr_activity
                SET title = ?, updated_at = ?, last_activity_at = ?
                WHERE project_id = ? AND mr_iid = ?
                """,
                (title, now, now, project_id, mr_iid),
            )

    def claim_no_more_review_notice(self, project_id: int, mr_iid: int) -> bool:
        """原子认领 "已达最大检视次数" 提示: 首次返回 True, 后续返回 False."""
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE mr_activity SET no_more_review = 1 "
                "WHERE project_id = ? AND mr_iid = ? "
                "AND COALESCE(no_more_review, 0) = 0",
                (project_id, mr_iid),
            )
            return cur.rowcount > 0

    def reset_no_more_review_notice(self, project_id: int, mr_iid: int) -> None:
        """释放认领 (提示发送失败时调用, 允许下次 push 重试)."""
        with self._conn() as conn:
            conn.execute(
                "UPDATE mr_activity SET no_more_review = 0 "
                "WHERE project_id = ? AND mr_iid = ?",
                (project_id, mr_iid),
            )

    def _backfill_last_activity(self, conn) -> None:
        """给所有 mr_activity 行回填 last_activity_at.

        SQL: last_activity_at = MAX(last_review_at, MAX(suggestions.created_at), MAX(suggestion_actions.created_at))
        没记录的子查询返回 NULL, SQLite MAX 忽略 NULL. MAX 语义保证不会回退.
        Migration 中新建列时调用一次; 测试 / 维护脚本可独立调用.
        """
        conn.execute(
            """
            UPDATE mr_activity SET last_activity_at = (
                SELECT MAX(t) FROM (
                    SELECT last_review_at AS t FROM mr_activity m2
                    WHERE m2.project_id = mr_activity.project_id AND m2.mr_iid = mr_activity.mr_iid
                    UNION ALL SELECT MAX(created_at) FROM suggestions
                    WHERE project_id = mr_activity.project_id AND mr_iid = mr_activity.mr_iid
                    UNION ALL SELECT MAX(created_at) FROM suggestion_actions
                    WHERE project_id = mr_activity.project_id AND mr_iid = mr_activity.mr_iid
                )
            )
            """
        )

    def backfill_last_activity_at(self) -> int:
        """公开入口: 给所有 MR 行回填 last_activity_at. 返回影响行数.

        用于:
        - 修复历史数据中 last_activity_at 缺失/异常
        - 测试
        - 维护脚本 (scripts/ops/)
        """
        with self._conn() as conn:
            self._backfill_last_activity(conn)
            return conn.execute("SELECT changes()").fetchone()[0]

    def touch_mr_activity(self, project_id: int, mr_iid: int, *, at: str | None = None) -> None:
        """更新 mr_activity.last_activity_at — 在 suggestion / action / run 完成后调用.

        Why: dashboard 需要 "MR 最后活动时间" (区别于 last_review_at = 上次触发 review).
        last_activity_at = MAX(自身, 新值, last_review_at, MAX(suggestions.created_at), MAX(suggestion_actions.created_at))
        用 MAX 保证单调递增: 写入时间早于已存在的 last_activity_at 不会回退.
        """
        ts = at or _fmt_dt(_utcnow())
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE mr_activity
                SET last_activity_at = (
                    SELECT MAX(t) FROM (
                        SELECT ? AS t
                        UNION ALL SELECT last_activity_at FROM mr_activity
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT last_review_at FROM mr_activity
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT MAX(created_at) FROM suggestions
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT MAX(created_at) FROM suggestion_actions
                            WHERE project_id = ? AND mr_iid = ?
                    )
                )
                WHERE project_id = ? AND mr_iid = ?
                """,
                (ts, project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid),
            )

    def get_mr(self, project_id: int, mr_iid: int) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM mr_activity WHERE project_id = ? AND mr_iid = ?",
                (project_id, mr_iid),
            ).fetchone()
        if not row:
            return None
        return _enrich_web_url(dict(row))

    def list_mrs(self, *, project_id: int | None = None, since: str | None = None,
                 until: str | None = None, state: str | None = None,
                 limit: int = 100) -> list[dict]:
        """列出 MR (按 project/时间/state 筛选), 用于周报窗口统计."""
        clauses, params = [], []
        if project_id is not None:
            clauses.append("project_id = ?"); params.append(project_id)
        if since:
            clauses.append("datetime(created_at) >= datetime(?)"); params.append(_norm_iso(since))
        if until:
            clauses.append("datetime(created_at) < datetime(?)"); params.append(_norm_iso(until))
        if state:
            clauses.append("state = ?"); params.append(state)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM mr_activity{where} ORDER BY created_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [_enrich_web_url(dict(r)) for r in rows]

    def mr_overview(self, *, project_id: int | None = None, since: str | None = None,
                    until: str | None = None) -> dict:
        """ReviewAgent 风格的 MR 概览: {total, opened, closed, merged, window_count}."""
        clauses, params = [], []
        if project_id is not None:
            clauses.append("project_id = ?"); params.append(project_id)
        if since:
            clauses.append("datetime(created_at) >= datetime(?)"); params.append(_norm_iso(since))
        if until:
            clauses.append("datetime(created_at) < datetime(?)"); params.append(_norm_iso(until))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT state, COUNT(*) AS n FROM mr_activity{where} GROUP BY state", params
            ).fetchall()
        counts = {"total": 0, "opened": 0, "closed": 0, "merged": 0}
        for r in rows:
            st = r["state"] or ""
            counts[st] = counts.get(st, 0) + r["n"]
            counts["total"] += r["n"]
        window_count = counts.get("opened", 0) + counts.get("closed", 0) + counts.get("merged", 0)
        return {**counts, "window_count": window_count}

    def rule_key_counts(self, *, project_id: int | None = None, since: str | None = None,
                       until: str | None = None, top_n: int = 5) -> list[tuple[str, int]]:
        """统计 suggestion 触发最多的规则 (按 rule_keys 拆分后计数)."""
        clauses, params = [], []
        if project_id is not None:
            clauses.append("s.project_id = ?"); params.append(project_id)
        if since:
            clauses.append("datetime(s.created_at) >= datetime(?)"); params.append(_norm_iso(since))
        if until:
            clauses.append("datetime(s.created_at) < datetime(?)"); params.append(_norm_iso(until))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT rule_keys FROM suggestions s{where}", params,
            ).fetchall()
        bucket: dict[str, int] = {}
        for r in rows:
            for k in (r["rule_keys"] or "").split(","):
                k = k.strip()
                if k:
                    bucket[k] = bucket.get(k, 0) + 1
        ranked = sorted(bucket.items(), key=lambda x: (-x[1], x[0]))
        return ranked[:top_n]

    # ---------- Review Run ----------
    def insert_run(self, run: ReviewRun) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO review_runs (
                    project_id, mr_iid, command, triggered_by, actor_username,
                    job_id, started_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.project_id, run.mr_iid, run.command, run.triggered_by,
                    run.actor_username, run.job_id,
                    _fmt_dt(run.started_at), run.status,
                ),
            )
            return cur.lastrowid

    def latest_runs_by_command(self, *, project_id: int, mr_iid: int) -> list[dict]:
        """每命令取最新一条 run — 供「检视汇总」渲染最近一次运行摘要."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY command ORDER BY started_at DESC, id DESC
                    ) AS _rn
                    FROM review_runs
                    WHERE project_id = ? AND mr_iid = ?
                ) WHERE _rn = 1
                """,
                (project_id, mr_iid),
            ).fetchall()
        return [dict(r) for r in rows]

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        error: str | None = None,
        model: str | None = None,
        model_configured: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_credits: float = 0.0,
        duration_ms: int = 0,
        llm_provider: str | None = None,
        rule_keys_cited: list[str] | None = None,
        suggestion_count: int = 0,
    ) -> None:
        with self._conn() as conn:
            now = _fmt_dt(_utcnow())
            conn.execute(
                """
                UPDATE review_runs
                SET finished_at = ?, status = ?, error = ?, model = ?, model_configured = ?,
                    prompt_tokens = ?, completion_tokens = ?, llm_provider = ?,
                    total_tokens = ?, cost_credits = ?, duration_ms = ?,
                    rule_keys_cited = ?, suggestion_count = ?
                WHERE id = ?
                """,
                (
                    now, status, error, model, model_configured,
                    prompt_tokens, completion_tokens, llm_provider,
                    prompt_tokens + completion_tokens, cost_credits, duration_ms,
                    ",".join(rule_keys_cited) if rule_keys_cited else None,
                    suggestion_count,
                    run_id,
                ),
            )
            # 同步 touch mr_activity.last_activity_at (按 MAX 取最大, 不会回退到旧时间)
            row = conn.execute(
                "SELECT project_id, mr_iid FROM review_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if row:
                pid, mid = row["project_id"], row["mr_iid"]
                conn.execute(
                    """
                    UPDATE mr_activity
                    SET last_activity_at = (
                        SELECT MAX(t) FROM (
                            SELECT ? AS t
                            UNION ALL SELECT last_activity_at FROM mr_activity
                                WHERE project_id = ? AND mr_iid = ?
                            UNION ALL SELECT last_review_at FROM mr_activity
                                WHERE project_id = ? AND mr_iid = ?
                            UNION ALL SELECT MAX(created_at) FROM suggestions
                                WHERE project_id = ? AND mr_iid = ?
                            UNION ALL SELECT MAX(created_at) FROM suggestion_actions
                                WHERE project_id = ? AND mr_iid = ?
                        )
                    )
                    WHERE project_id = ? AND mr_iid = ?
                    """,
                    (now, pid, mid, pid, mid, pid, mid, pid, mid, pid, mid),
                )

    # ---------- 孤儿 running 清理 (进程外, 根治 work-horse 强杀残留) ----------
    def _recover_orphan_run(
        self,
        conn,
        rid: int,
        started_at,
        now_iso: str,
        mark_status: str,
        reason: str,
    ) -> None:
        """把单条 running 记录标为终态 (原子 UPDATE, 仅当仍 running)."""
        dur = 0
        if started_at:
            try:
                dur = int(
                    (_utcnow() - datetime.fromisoformat(started_at)).total_seconds() * 1000
                )
            except Exception:
                dur = 0
        conn.execute(
            """
            UPDATE review_runs
            SET finished_at = ?, status = ?, error = ?, duration_ms = ?
            WHERE id = ? AND status = 'running'
            """,
            (now_iso, mark_status, reason, dur, rid),
        )

    def sweep_orphaned_runs(
        self, *, threshold_seconds: int, mark_status: str = "failed",
    ) -> int:
        """进程外清理全局孤儿 running 记录 (兜底网).

        用于 worker 启动 / 单命令入口等无法利用 per-MR 链锁精确判定的场景.
        凡是 started_at 早于 (now - threshold_seconds) 仍 running 的, 一律视为
        work-horse 被强杀 (SIGKILL/OOM/RQ 硬 SIGTERM) 后的孤儿, 标为终态.

        为何必须进程外: 命令内 `_common.py` 的 finally 安全网在 work-horse 被
        强杀时不执行 (信号直接终止进程, 不跑 finally), 导致 review_runs 永久
        停在 running. 只能由下一个存活进程 (本函数) 清理.

        Args:
            threshold_seconds: 超过该时长仍 running 即视为孤儿.
                建议 = rq_worker_timeout + buffer (如 1200 + 300).
            mark_status: 终态, 默认 failed (与 _common finally 一致, UI 兼容).

        Returns: 处理的记录数.
        """
        from datetime import timedelta

        cutoff = _utcnow() - timedelta(seconds=threshold_seconds)
        cutoff_iso = _fmt_dt(cutoff)
        now_iso = _fmt_dt(_utcnow())
        handled = 0
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, started_at FROM review_runs
                WHERE status = 'running' AND started_at < ?
                ORDER BY started_at
                """,
                (cutoff_iso,),
            ).fetchall()
            for r in rows:
                self._recover_orphan_run(
                    conn, r["id"], r["started_at"], now_iso, mark_status,
                    "orphaned: work-horse likely killed (SIGKILL/OOM/term), "
                    "auto-recovered by sweep",
                )
                handled += 1
        if handled:
            logger.warning("sweep_orphaned_runs: recovered %d orphan running runs", handled)
        return handled

    def sweep_orphaned_runs_for_mr(
        self, *, project_id: int, mr_iid: int, mark_status: str = "failed",
    ) -> int:
        """精确清理某 MR 的孤儿 running 记录 (链式主防线).

        调用时机: run_mr_chain 拿到 per-MR 链锁之后. 由于链锁排他,
        此刻该 MR 不可能有其它 chain 在跑, 任何遗留的 running 记录都必定是
        之前 work-horse 被强杀留下的孤儿 —— 无需时间阈值即可精确判定,
        因此"再次触发即立即清除", 没有阈值误判窗口.

        ⚠️ 2026-11-24: 锁超时放弃的那条 running 现在由调用方**主动**标记
           (mark_lock_timeout_runs_for_mr), 不会再流到这里 —— 否则会被误标成
           "work-horse killed" (实际上那个 work-horse 活着跑完了).

        Returns: 处理的记录数.
        """
        now_iso = _fmt_dt(_utcnow())
        handled = 0
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, started_at FROM review_runs
                WHERE project_id = ? AND mr_iid = ? AND status = 'running'
                ORDER BY started_at
                """,
                (project_id, mr_iid),
            ).fetchall()
            for r in rows:
                self._recover_orphan_run(
                    conn, r["id"], r["started_at"], now_iso, mark_status,
                    "orphaned: stale running cleared after per-MR lock acquired "
                    "(prior work-horse killed); auto-recovered by sweep",
                )
                handled += 1
        if handled:
            logger.warning(
                "sweep_orphaned_runs_for_mr: recovered %d orphan runs "
                "project=%s mr=%s", handled, project_id, mr_iid,
            )
        return handled

    def mark_lock_timeout_runs_for_mr(
        self, *, project_id: int, mr_iid: int, wait_seconds: int,
        job_id: str | None = None,
    ) -> int:
        """把**本 job** 因抢锁超时而放弃的 running 记录标成 skipped.

        ⚠️ 2026-12-14 (MR 1319): 等锁超时的 chain 在拿到锁之前**不会创建任何
           run 记录** (emit_run_started 在 BaseCommand.run 内, 而命令在拿锁后
           才执行). 旧实现按"该 MR 最新一条 running"标记, 实际标掉的是**持锁链
           正在跑**的记录 → 看板出现假 skipped; 真实任务随后被 RQ 超时杀掉,
           状态彻底失真. 现按 review_runs.job_id 精确归属:
           - 只标 job_id 与本次任务一致的行;
           - 未提供 job_id (脚本/直调) 时不做任何标记 —— 宁可留给 finish/sweep,
             也不再误标其他任务.

        Returns: 处理的记录数.
        """
        if not job_id:
            logger.info(
                "mark_lock_timeout_runs_for_mr: no job_id, skip project={} mr={}",
                project_id, mr_iid,
            )
            return 0
        now_iso = _fmt_dt(_utcnow())
        handled = 0
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, started_at FROM review_runs
                WHERE project_id = ? AND mr_iid = ? AND status = 'running'
                  AND job_id = ?
                ORDER BY started_at DESC, id DESC
                """,
                (project_id, mr_iid, job_id),
            ).fetchall()
            for r in rows:
                dur = 0
                if r["started_at"]:
                    try:
                        dur = int(
                            (_utcnow() - datetime.fromisoformat(
                                r["started_at"])).total_seconds() * 1000
                        )
                    except Exception:
                        dur = 0
                conn.execute(
                    """
                    UPDATE review_runs
                    SET finished_at = ?, status = 'skipped', error = ?, duration_ms = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (
                        now_iso,
                        f"lock_timeout: 等 per-MR 锁超过 {wait_seconds}s 未拿到 "
                        f"(该 MR 已有检视任务在跑), 本次放弃 "
                        f"(不是崩溃/被杀)",
                        dur,
                        r["id"],
                    ),
                )
                handled += 1
        if handled:
            logger.warning(
                "mark_lock_timeout_runs_for_mr: marked {} run(s) as skipped "
                "(lock_timeout) project={} mr={}",
                handled, project_id, mr_iid,
            )
        return handled

    def save_agent_output_fail(self, text: str, agent: str) -> None:
        """保存 agent 失败时的输出前 500 字符到 agent_failures 表（用于调试）."""
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_failures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    agent TEXT,
                    text_preview TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO agent_failures (agent, text_preview) VALUES (?, ?)",
                (agent, text[:500]),
            )

    # ---------- Suggestions (/adopt /dismiss 数据采集) ----------
    def record_suggestion(
        self,
        *,
        project_id: int,
        mr_iid: int,
        note_id: str,
        file_path: str,
        target_line: int,
        target_line_end: int | None = None,
        existing_code: str | None = None,
        improved_code: str | None = None,
        header: str | None = None,
        severity: str | None = None,
        head_sha: str,
        rule_keys: list[str] | None = None,
        one_sentence_summary: str | None = None,
        importance: int | None = None,
        label: str | None = None,
        fingerprint: str | None = None,
        content_fingerprint: str | None = None,
        cohort_key: str | None = None,
        severity_source: str | None = None,
        score: int | None = None,
        applicability: str | None = None,
    ) -> int:
        """记录 improve 发布的一条 inline suggestion (用于后续 /adopt 验证)."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO suggestions (
                    project_id, mr_iid, note_id, file_path,
                    target_line, target_line_end,
                    existing_code, improved_code,
                    header, severity, head_sha,
                    rule_keys, one_sentence_summary, importance, label,
                    fingerprint, content_fingerprint, cohort_key, severity_source, score, posted_at,
                    applicability,
                    state, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (
                    project_id, mr_iid, note_id, file_path,
                    target_line, target_line_end,
                    existing_code, improved_code,
                    header, severity, head_sha,
                    ",".join(rule_keys or []),
                    one_sentence_summary,
                    importance,
                    label,
                    fingerprint,
                    content_fingerprint,
                    cohort_key,
                    severity_source,
                    score,
                    _fmt_dt(_utcnow()),
                    applicability,
                    _fmt_dt(_utcnow()),
                ),
            )
            sug_id = int(cur.lastrowid or 0)
            # 同步 touch mr_activity.last_activity_at
            conn.execute(
                """
                UPDATE mr_activity
                SET last_activity_at = (
                    SELECT MAX(t) FROM (
                        SELECT ? AS t
                        UNION ALL SELECT last_activity_at FROM mr_activity
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT last_review_at FROM mr_activity
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT MAX(created_at) FROM suggestions
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT MAX(created_at) FROM suggestion_actions
                            WHERE project_id = ? AND mr_iid = ?
                    )
                )
                WHERE project_id = ? AND mr_iid = ?
                """,
                (_fmt_dt(_utcnow()), project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid),
            )
            return sug_id

    def suggestion_exists_by_fingerprint(
        self, project_id: int, mr_iid: int, fingerprint: str,
        head_sha: str = "",
    ) -> bool:
        """跨次去重: 同一 (project, mr, fingerprint) 已发布则返回 True.

        Z3+ 修复: 已处理状态 (applied/dismissed/resolved) 永远命中;
        state='open' 必须 head_sha 一致 (force-push 后残留 → 放行重新识别).
        跟 suggestion_exists_at_line 的处理逻辑保持一致, 防止 fingerprint
        维度因 head_sha 变化而误命中 (用户改代码后同一 header 不应被压制).
        """
        if not fingerprint:
            return False
        with self._conn() as conn:
            if head_sha:
                row = conn.execute(
                    "SELECT 1 FROM suggestions "
                    "WHERE project_id=? AND mr_iid=? AND fingerprint=? AND ("
                    "  state IN ('applied', 'dismissed', 'resolved')"
                    "  OR (state='open' AND head_sha=?)"
                    ") LIMIT 1",
                    (project_id, mr_iid, fingerprint, head_sha),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM suggestions "
                    "WHERE project_id=? AND mr_iid=? AND fingerprint=? LIMIT 1",
                    (project_id, mr_iid, fingerprint),
                ).fetchone()
            return row is not None

    def suggestion_exists_at_line(
        self,
        project_id: int,
        mr_iid: int,
        file_path: str,
        target_line: int,
        severity: str = "",  # 保留参数仅为向后兼容, 当前实现不再按 severity 过滤
        head_sha: str = "",
        line_tolerance: int = 0,
        rule_keys: str | None = None,  # 逗号分隔字符串, 命中任一即视为同规则 dedup
        existing_code: str = "",  # 用于 content fingerprint dedup (行号变化时仍能命中)
    ) -> bool:
        """跨次去重 (heuristic): 同 (file, line[±tolerance]) 已发布则返回 True.

        Z1+ + Z2+ 重构后的策略 (2026-08 dedup 审计发现命中率 0% 后修复):

        1. 已处理状态 (applied/dismissed/resolved) 永远命中 —
           不管 head_sha 怎么变 / rule_keys 是否重叠, 用户处理过的位置
           不再推送 (尊重用户的处理意图, 防止 V2/V3/V8/V9 反复重发).

        2. state='open' 必须 head_sha 一致 —
           force-push 后老 open 的 head_sha 跟当前 diff 不一致 → 视为残留,
           放行重新检视 (避免 force-push 后老 bug 复发).

        3. state='open' 的 rule_keys 维度 —
           已有建议 rule_keys 为空 (兼容旧数据) → 命中;
           或与新建议 rule_keys 任一重叠 → 命中.
           不重叠 → 放行 (避免误杀完全不同的规则).

        Why 之前 0% 命中率:
        - 老版本 head_sha 二次校验作用于 state IN (open, applied, ...) 全部,
          任何 push 都让 dedup 放行 → 同位置反复重发.
        - 老版本 rule_keys 维度严格要求重叠, LLM 每次给的 rule_keys 略变
          → line dedup 也漏过.

        Args:
            severity: 保留参数仅为向后兼容, 当前实现不再按 severity 过滤.
            line_tolerance: 默认 0, ±N 行容差.
            rule_keys: 逗号分隔字符串, 用于 open 状态的 rule_keys 维度 dedup.
        """
        del severity
        lo = target_line - max(0, line_tolerance)
        hi = target_line + max(0, line_tolerance)
        with self._conn() as conn:
            # 第一查: 已处理状态 (applied/dismissed/resolved) 永远命中.
            # 不看 head_sha / rule_keys — 用户处理过的位置不该被新 push 重置.
            processed_row = conn.execute(
                "SELECT 1 FROM suggestions "
                "WHERE project_id=? AND mr_iid=? "
                "  AND file_path=? AND target_line BETWEEN ? AND ? "
                "  AND state IN ('applied', 'dismissed', 'resolved') LIMIT 1",
                [project_id, mr_iid, file_path, lo, hi],
            ).fetchone()
            if processed_row is not None:
                return True
            # 第二查: state='open' 的 dedup 策略.
            # 没传 head_sha 时, 退回纯 (file, line, state=open) 兜底.
            #
            # 2026-08 MR1099 修复: 当 rule_keys 完全匹配时, 忽略 head_sha.
            # Why: 同一规则 + 同一位置 = 同一问题, 不管 head_sha 是否变化.
            # 如果代码已修复, _validate_suggestion 会失败 (existing_code 不匹配).
            # 如果代码变了但问题仍在, 仍是同一问题, 不该重复发.
            if rule_keys:
                rks = [rk.strip() for rk in rule_keys.split(",") if rk.strip()]
                if rks:
                    # 优先查: rule_keys 完全匹配 (忽略 head_sha).
                    # 语义: 同规则 + 同位置 = 同问题, 不管 commit 怎么变.
                    rk_exact_clauses = " AND (COALESCE(rule_keys,'')='' OR " + " OR ".join(
                        "(',' || COALESCE(rule_keys,'') || ',') LIKE ?"
                        for _ in rks
                    ) + ")"
                    rk_exact_params = [f"%,{rk},%" for rk in rks]
                    row = conn.execute(
                        "SELECT 1 FROM suggestions "
                        "WHERE project_id=? AND mr_iid=? "
                        "  AND file_path=? AND target_line BETWEEN ? AND ? "
                        "  AND state='open'" + rk_exact_clauses + " LIMIT 1",
                        [project_id, mr_iid, file_path, lo, hi] + rk_exact_params,
                    ).fetchone()
                    if row is not None:
                        return True
            # 第三查 (方案 A): 同 MR 有 state='applied' 且 applied_commit_sha == 当前 head_sha.
            # 语义: 当前 head_sha 是用户 Apply 某个 suggestion 触发的, 该 suggestion 所在 file:line
            # 的老 open suggestion 实际是 Apply 副作用, 视为同问题 → 命中 dedup.
            # 只在用户已处理过的位置生效, 不影响 force-push 真残留的重新识别.
            if head_sha:
                applied_by_commit = conn.execute(
                    "SELECT 1 FROM suggestions "
                    "WHERE project_id=? AND mr_iid=? "
                    "  AND file_path=? AND target_line BETWEEN ? AND ? "
                    "  AND state='applied' AND applied_commit_sha=? LIMIT 1",
                    [project_id, mr_iid, file_path, lo, hi, head_sha],
                ).fetchone()
                if applied_by_commit is not None:
                    return True
            # 第四查 (方案 B): content fingerprint 匹配 + 已处理状态.
            # 语义: existing_code normalize 后 hash, 行号变化 (如 Apply docstring 后 +1) 不影响.
            # 只查 applied/dismissed/resolved (用户已处理的位置不该重发);
            # state=open 不参与 (开放中位置留给 fingerprint dedup + head_sha 一致兜底).
            if existing_code:
                import hashlib as _cf_hash
                import re as _cf_re
                _code_norm = _cf_re.sub(r"\s+", " ", (existing_code or "").strip())
                _content_fp = _cf_hash.sha256(_code_norm.encode("utf-8")).hexdigest()[:16]
                content_match = conn.execute(
                    "SELECT 1 FROM suggestions "
                    "WHERE project_id=? AND mr_iid=? "
                    "  AND file_path=? AND content_fingerprint=? "
                    "  AND state IN ('applied', 'dismissed', 'resolved') LIMIT 1",
                    [project_id, mr_iid, file_path, _content_fp],
                ).fetchone()
                if content_match is not None:
                    return True
                # 第四查 b: content fingerprint + state='open' + 同 file:line.
                # Why (MR301): V2 LLM 不吐 rule_keys → 第二查整段跳过;
                #   head_sha 因 apply 变了 → 兜底 (第五查) 也漏. 但同位置
                #   existing_code 没变 (同一问题还在) → content_fingerprint
                #   命中 → 拦截重复发布. 只查同 file:line±tolerance, 避免
                #   同文件不同位置的同模式代码误杀.
                content_open_match = conn.execute(
                    "SELECT 1 FROM suggestions "
                    "WHERE project_id=? AND mr_iid=? "
                    "  AND file_path=? AND target_line BETWEEN ? AND ? "
                    "  AND state='open' AND content_fingerprint=? LIMIT 1",
                    [project_id, mr_iid, file_path, lo, hi, _content_fp],
                ).fetchone()
                if content_open_match is not None:
                    return True
            # 兜底: head_sha 一致 + rule_keys 重叠 (处理 force-push 后代码真变了的场景).
            open_sql = (
                "SELECT 1 FROM suggestions "
                "WHERE project_id=? AND mr_iid=? "
                "  AND file_path=? AND target_line BETWEEN ? AND ? "
                "  AND state='open'"
            )
            open_params: list = [project_id, mr_iid, file_path, lo, hi]
            if head_sha:
                open_sql += " AND head_sha=?"
                open_params.append(head_sha)
            # rule_keys 维度 (仅作用于 open 状态).
            if rule_keys:
                rks = [rk.strip() for rk in rule_keys.split(",") if rk.strip()]
                if rks:
                    rk_clauses = " AND (COALESCE(rule_keys,'')='' OR " + " OR ".join(
                        "(',' || COALESCE(rule_keys,'') || ',') LIKE ?"
                        for _ in rks
                    ) + ")"
                    rk_params = [f"%,{rk},%" for rk in rks]
                    open_sql += rk_clauses
                    open_params.extend(rk_params)
            row = conn.execute(open_sql + " LIMIT 1", open_params).fetchone()
        return row is not None

    def list_suggestion_headers(
        self, project_id: int, mr_iid: int
    ) -> list[dict[str, Any]]:
        """给 agent 看的"已发过建议"列表 (用于 prompt 注入, 避免 agent 重复提).

        只返回轻量级字段 (不返回完整 diff) 节省 token:
          - file, line (用于 agent 判断是否已覆盖)
          - header (用于 agent 判断是否是同类问题)
          - severity / state
          - existing_code_hash (fingerprint 前 8 位, 用于完全匹配判定)
        """
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT file_path, target_line, header, severity, state,
                       substr(fingerprint, 1, 8) AS fp_short
                FROM suggestions
                WHERE project_id = ? AND mr_iid = ?
                ORDER BY target_line, file_path
                """,
                (project_id, mr_iid),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_suggestion_by_note_id(self, note_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM suggestions WHERE note_id = ? ORDER BY id DESC LIMIT 1",
                (note_id,),
            ).fetchone()
            return dict(row) if row else None

    def find_open_suggestion_by_line(
        self,
        *,
        project_id: int,
        mr_iid: int,
        file_path: str,
        target_line: int,
        window: int = 3,
    ) -> dict | None:
        """找同 file:line 处 state='open' 的 suggestion, 容忍 ±window 行偏移.

        GitLab UI "Apply suggestion" 的 system DiffNote 报的行号偶尔会因 diff
        重排轻微偏移几行, 严格相等匹配容易漏掉; 加 window=3 兜底.
        """
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM suggestions
                WHERE project_id = ? AND mr_iid = ?
                  AND file_path = ?
                  AND state = 'open'
                  AND target_line BETWEEN ? AND ?
                ORDER BY ABS(target_line - ?) ASC, id DESC
                LIMIT 1
                """,
                (project_id, mr_iid, file_path,
                 target_line - window, target_line + window,
                 target_line),
            ).fetchone()
            return dict(row) if row else None

    def list_open_suggestions(
        self,
        *,
        project_id: int,
        mr_iid: int,
    ) -> list[dict]:
        """列出该 MR 全部 state=open 的 suggestions (给 auto_detect_applied 用).

        Returns: list of dict with note_id, file_path, target_line,
        target_line_end, existing_code, improved_code, head_sha, applicability,
        header, one_sentence_summary.
        """
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT note_id, file_path, target_line, target_line_end,
                       existing_code, improved_code, head_sha, applicability,
                       header, one_sentence_summary
                FROM suggestions
                WHERE project_id=? AND mr_iid=? AND state='open'
                ORDER BY id
                """,
                (project_id, mr_iid),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_resolved_suggestions(
        self,
        *,
        project_id: int,
        mr_iid: int,
    ) -> list[dict]:
        """列出该 MR 全部 state=resolved 且 resolution_source 在指定白名单内的
        suggestions (给 auto_detect_applied 的 late_detect 用).

        Why 限定白名单:
            - /adopt 流程虽然也会 resolve discussion, 但走的是 adoption_source='adopt_command'
              (或 'ui_apply'), 不应被覆盖回 applied (会丢失 /adopt 的语义).
            - /dismiss 流程走的 adoption_source='gitlab_resolve' 实际不会出现 (走
              gitlab_resolve 字段的是 bot 自己分类的"未分类") — /dismiss 状态是 dismissed,
              不会进 resolved 集合.
            - 真正需要 late_detect 重扫的是 bot 因"代码没匹配上 + 讨论已关"误分类的
              那批, 涉及两个来源:
                1. auto_detect_applied 自己标 gitlab_resolve 的 (用户在 UI 点 ✓ 但
                   head_sha 停在 push 前)
                2. publish_overview.pre_reconcile 标 publish_overview_reconcile 的
                   (webhook 漏发 + 用户在 UI 点 ✓ 但 bot 无 webhook 触发)
              (MR289 根因 #2 — 854 gather 是 publish_overview_reconcile, 之前 SQL
              漏扫, late_detect 永远不翻)

        Returns: list of dict with note_id, file_path, target_line,
        target_line_end, existing_code, improved_code, head_sha.
        """
        # 白名单: 只扫 bot 误分类的 resolved, 不覆盖 /adopt / ui_apply
        # MR289 根因 #2: 必须包含 publish_overview_reconcile (pre_reconcile 路径)
        resolution_sources = ("gitlab_resolve", "publish_overview_reconcile")
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT note_id, file_path, target_line, target_line_end,
                       existing_code, improved_code, head_sha, applicability
                FROM suggestions
                WHERE project_id=? AND mr_iid=?
                  AND state='resolved'
                  AND resolution_source IN {resolution_sources!r}
                ORDER BY id
                """,
                (project_id, mr_iid),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- dismissed_patterns (被忽略意见的跨轮次复用) ----------
    def upsert_dismissed_pattern(
        self,
        *,
        project_id: int,
        mr_iid: int,
        pattern_fingerprint: str,
        cohort_key: str | None = None,
        rule_key: str | None = None,
        file_path_pattern: str | None = None,
        title_signature: str | None = None,
        severity: str | None = None,
        dismissed_reason: str | None = None,
        dismissal_kind: str | None = None,
        dismissed_by: str | None = None,
        suggestion_note_id: str | None = None,
        original_title: str | None = None,
        original_detail: str | None = None,
    ) -> int:
        """沉淀一条「被忽略意见」的特征指纹.

        同一 pattern 再次被 dismiss → occurrence_count += 1 (不新增行),
        并刷新 reason/时间 —— 因为**多次**被忽略比一次更有说服力.

        Returns: dismissed_patterns.id
        """
        now = _fmt_dt(_utcnow())
        with self._conn() as conn:
            cur = conn.execute(
                """
                SELECT id, occurrence_count FROM dismissed_patterns
                WHERE project_id = ? AND mr_iid = ? AND pattern_fingerprint = ?
                """,
                (project_id, mr_iid, pattern_fingerprint),
            ).fetchone()
            if cur is not None:
                conn.execute(
                    """
                    UPDATE dismissed_patterns
                    SET occurrence_count = occurrence_count + 1,
                        last_seen_at = ?, updated_at = ?,
                        dismissed_reason = COALESCE(?, dismissed_reason),
                        dismissal_kind = COALESCE(?, dismissal_kind),
                        dismissed_by = COALESCE(?, dismissed_by),
                        cohort_key = COALESCE(?, cohort_key),
                        severity = COALESCE(?, severity)
                    WHERE id = ?
                    """,
                    (
                        now, now, dismissed_reason, dismissal_kind, dismissed_by,
                        cohort_key, severity, cur["id"],
                    ),
                )
                return int(cur["id"])
            cur2 = conn.execute(
                """
                INSERT INTO dismissed_patterns (
                    project_id, mr_iid, pattern_fingerprint, cohort_key, rule_key,
                    file_path_pattern, title_signature, severity,
                    dismissed_reason, dismissal_kind, dismissed_by,
                    suggestion_note_id, original_title, original_detail,
                    occurrence_count, created_at, updated_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    project_id, mr_iid, pattern_fingerprint, cohort_key, rule_key,
                    file_path_pattern, title_signature, severity,
                    dismissed_reason, dismissal_kind, dismissed_by,
                    suggestion_note_id, original_title, original_detail,
                    now, now, now,
                ),
            )
            return int(cur2.lastrowid)

    def list_dismissed_patterns(
        self,
        *,
        project_id: int,
        mr_iid: int,
        pattern_fingerprints: list[str] | None = None,
        rule_keys: list[str] | None = None,
        cohort_keys: list[str] | None = None,
        kinds: tuple[str, ...] | None = None,
        since: str | None = None,
        min_occurrences: int = 1,
        limit: int = 8,
    ) -> list[dict]:
        """检索历史「被忽略意见」, 供下次检视注入 prompt.

        始终限定当前 project_id + mr_iid；三个检索维度在 MR 内再做 OR 过滤:
          · pattern_fingerprints —— L2 特征指纹 (同类问题)
          · rule_keys            —— 规则键 (同一条规则反复被 dismiss)
          · cohort_keys          —— L1 精确指纹 (同一处代码)
        不传额外维度时返回该 MR 的全部历史忽略 (仍受 kinds / 时间 / 数量限制)。

        Args:
            since: ISO 时间下界 (只看最近的); None = 不限.
            min_occurrences: 至少被忽略这么多次才算.
            limit: 最多返回几条 (prompt 预算).
        """
        where = ["project_id = ?", "mr_iid = ?"]
        params: list[Any] = [project_id, mr_iid]
        or_parts: list[str] = []
        if pattern_fingerprints:
            marks = ",".join("?" for _ in pattern_fingerprints)
            or_parts.append(f"pattern_fingerprint IN ({marks})")
            params.extend(pattern_fingerprints)
        if rule_keys:
            marks = ",".join("?" for _ in rule_keys)
            or_parts.append(f"rule_key IN ({marks})")
            params.extend(rule_keys)
        if cohort_keys:
            marks = ",".join("?" for _ in cohort_keys)
            or_parts.append(f"cohort_key IN ({marks})")
            params.extend(cohort_keys)
        if or_parts:
            where.append("(" + " OR ".join(or_parts) + ")")
        if kinds:
            where.append("dismissal_kind IN (" + ",".join("?" for _ in kinds) + ")")
            params.extend(kinds)
        if since:
            where.append("(last_seen_at IS NULL OR last_seen_at >= ?)")
            params.append(since)
        where.append("occurrence_count >= ?")
        params.append(int(min_occurrences))
        sql = (
            "SELECT * FROM dismissed_patterns WHERE "
            + " AND ".join(where)
            + " ORDER BY occurrence_count DESC, last_seen_at DESC LIMIT ?"
        )
        params.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_dismissed_patterns(self, *, project_id: int) -> int:
        """统计某项目沉淀的 pattern 数 (可观测性)."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(occurrence_count), 0) AS s "
                "FROM dismissed_patterns WHERE project_id = ?",
                (project_id,),
            ).fetchone()
        return int(row["c"] or 0)

    def update_suggestion_state(
        self,
        note_id: str,
        state: str,
        *,
        actor_username: str | None = None,
        dismissed_reason: str | None = None,
        adoption_source: str | None = None,
        adoption_evidence: str | None = None,
        applied_commit_sha: str | None = None,
        expected_states: tuple[str, ...] | None = None,
    ) -> bool:
        """标记 suggestion 为 applied / dismissed / resolved / superseded.

        Batch1/4: 增加 adoption_evidence (采纳证据等级) + applied_commit_sha
        (关联 commit) 写库, 便于审计.

        Batch7 / MR264 修复: 增加 expected_states 原子化 state guard.
            传 expected_states 时, SQL WHERE 会带 state IN (...), 防止并发 race
            (用户在 UI /dismiss 时, pre_reconcile 的陈旧 snapshot 不再覆盖 dismissed).
            返回 bool: True = 实际更新, False = state 不在 expected 内 (并发修改, 跳过).

        Returns: bool, True if rowcount > 0
        """
        state_filter_sql = ""
        state_filter_params: tuple = ()
        if expected_states:
            placeholders = ",".join("?" for _ in expected_states)
            state_filter_sql = f" AND state IN ({placeholders})"
            state_filter_params = tuple(expected_states)

        with self._conn() as conn:
            cur = conn.execute(
                f"""
                UPDATE suggestions
                SET state = ?, updated_at = ?,
                    applied_at = CASE WHEN ? = 'applied' THEN ? ELSE applied_at END,
                    adoption_source = CASE WHEN ? = 'applied' AND ? IS NOT NULL
                                           THEN ? ELSE adoption_source END,
                    adoption_evidence = CASE WHEN ? = 'applied' AND ? IS NOT NULL
                                             THEN ? ELSE adoption_evidence END,
                    applied_commit_sha = CASE WHEN ? = 'applied' AND ? IS NOT NULL
                                              THEN ? ELSE applied_commit_sha END,
                    dismissed_at = CASE WHEN ? = 'dismissed' THEN ? ELSE dismissed_at END,
                    dismissed_by = CASE WHEN ? = 'dismissed' THEN ? ELSE dismissed_by END,
                    dismissed_reason = CASE WHEN ? = 'dismissed' AND ? IS NOT NULL
                                            THEN ? ELSE dismissed_reason END
                    ,resolved_at = CASE WHEN ? = 'resolved' THEN ? ELSE resolved_at END
                    ,resolved_by = CASE WHEN ? = 'resolved' THEN ? ELSE resolved_by END
                    ,resolution_source = CASE WHEN ? = 'resolved' AND ? IS NOT NULL
                                              THEN ? ELSE resolution_source END
                WHERE note_id = ?{state_filter_sql}
                """,
                (state, _fmt_dt(_utcnow()),
                 state, _fmt_dt(_utcnow()),
                 state, adoption_source, adoption_source,
                 state, adoption_evidence, adoption_evidence,
                 state, applied_commit_sha, applied_commit_sha,
                 state, _fmt_dt(_utcnow()),
                 state, actor_username,
                 state, dismissed_reason, dismissed_reason,
                 state, _fmt_dt(_utcnow()),
                 state, actor_username,
                 state, adoption_source, adoption_source,
                 note_id) + state_filter_params,
            )
            return cur.rowcount > 0

    def supersede_stale_open_suggestions(
        self,
        *,
        project_id: int,
        mr_iid: int,
        current_head_sha: str,
    ) -> list[str]:
        """把该 MR 上 head_sha != current_head_sha 的全部 state=open suggestions
        标记为 'superseded'.

        Why:
            用户 UI Apply suggestion / 新 push 后 head_sha 变化, 老 suggestions
            的 inline 行号 / 上下文可能已不再有效. 把它们标 superseded 而不是
            留 state=open, 避免:
              - /adopt 误以为这行还待应用, 触发 reconcile 失败
              - 前端 V{N} / 列表里看到一堆"仍 open"但实际已 outdated 的提示
              - 后续 improve 的 dedup_at_line 把它们当作"已发过"而漏掉新 bug

        Returns:
            superseded note_id 列表 (用于发一次性合并通知).

        边界: head_sha 为空时不操作 (前置校验失败的情况).
        """
        if not current_head_sha:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT note_id FROM suggestions "
                "WHERE project_id=? AND mr_iid=? AND state='open' "
                "AND head_sha != ?",
                (project_id, mr_iid, current_head_sha),
            ).fetchall()
            note_ids = [str(r["note_id"]) for r in rows]
            if not note_ids:
                return []
            # 批量更新: 按 note_id 逐条 update (note_id 是字符串 PK-ish, 写 IN 可能超长)
            conn.executemany(
                "UPDATE suggestions SET state='superseded', updated_at=? "
                "WHERE note_id=? AND state='open'",
                [(_fmt_dt(_utcnow()), nid) for nid in note_ids],
            )
            return note_ids

    def supersede_stale_in_cohort(
        self,
        *,
        project_id: int,
        mr_iid: int,
        cohort_key: str,
        keep_note_id: str,
    ) -> list[str]:
        """把同 cohort 里除 keep_note_id 外的所有 open/resolved 标 superseded.

        Why: UI Apply / push auto_detect 翻单条 state 后, 旧 round 留下的同 cohort
        note 仍 open, build_overview (cohort 归并) 会算 2 次.
        在 process_adopt / mark_suggestion_applied_by_diff 末尾调一次.
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT note_id FROM suggestions "
                "WHERE project_id=? AND mr_iid=? AND cohort_key=? "
                "AND note_id != ? AND state IN ('open', 'resolved', 'dismissed')",
                (project_id, mr_iid, cohort_key, keep_note_id),
            ).fetchall()
            note_ids = [str(r["note_id"]) for r in rows]
            if not note_ids:
                return []
            conn.executemany(
                "UPDATE suggestions SET state='superseded', updated_at=? "
                "WHERE note_id=?",
                [(_fmt_dt(_utcnow()), nid) for nid in note_ids],
            )
            return note_ids
    def update_suggestion_note_id(self, suggestion_id: int, new_note_id: str) -> None:
        """回填 note_id — Fix C: file:line 兜底命中后, 把真实 GitLab note_id 写回.

        Why: webhook /adopt 来时 improve 的 record_suggestion 还没 INSERT, file:line
        兜底命中后, 真实 note_id 跟 DB 占位 id 不一致. 这里把真实 note_id 写回,
        后续 /adopt 直接走 note_id 主路径, 不会再走兜底.
        """
        with self._conn() as conn:
            conn.execute(
                "UPDATE suggestions SET note_id=?, updated_at=? WHERE id=?",
                (new_note_id, _fmt_dt(_utcnow()), suggestion_id),
            )

    def list_suggestions(
        self, *, project_id: int | None = None, mr_iid: int | None = None,
        state: str | None = None, since: str | None = None,
        until: str | None = None, limit: int = 100, offset: int = 0,
    ) -> list[dict]:
        clauses, params = [], []
        for field, value in (("project_id", project_id), ("mr_iid", mr_iid), ("state", state)):
            if value is not None:
                clauses.append(f"{field} = ?"); params.append(value)
        if since:
            clauses.append("datetime(created_at) >= datetime(?)"); params.append(_norm_iso(since))
        if until:
            clauses.append("datetime(created_at) < datetime(?)"); params.append(_norm_iso(until))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM suggestions{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_reviewed_file_shas(self, project_id: int, mr_iid: int) -> dict[str, str]:
        """V8 增量检视: 返回 {file_path: head_sha} — 该文件上次被检视时的 head_sha.

        取每个 file_path 最新一条 suggestion 的 head_sha (不区分 state,
        因为 dismissed/applied 的文件内容可能没变, 仍可复用检视结果).
        无 suggestion 的文件不在结果中 → 调用方视为"首次检视".
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT file_path, head_sha FROM suggestions "
                "WHERE project_id=? AND mr_iid=? AND head_sha IS NOT NULL AND head_sha != '' "
                "AND id IN (SELECT MAX(id) FROM suggestions WHERE project_id=? AND mr_iid=? GROUP BY file_path)",
                (project_id, mr_iid, project_id, mr_iid),
            ).fetchall()
        return {row["file_path"]: row["head_sha"] for row in rows if row["head_sha"]}

    def upsert_file_review_state(
        self, *, project_id: int, mr_iid: int, file_path: str,
        blob_sha: str | None, head_sha: str | None, suggestion_count: int = 0,
        profile_fingerprint: str | None = None,
        ruleset_fingerprint: str | None = None,
    ) -> None:
        """V9 增量复用: 记录某文件本轮被检视时的内容指纹 + head_sha + 场景指纹.

        每个文件每轮 UPSERT 一行 (主键 project_id+mr_iid+file_path).
        即使本轮 0 建议也记录 (避免下一轮对"上次没产出建议"的文件重跑 LLM)。
        场景指纹让 planner 在 profile / RuleSet 变化时失效复用。
        """
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO reviewed_file_state
                    (project_id, mr_iid, file_path, blob_sha, head_sha, suggestion_count,
                     profile_fingerprint, ruleset_fingerprint, reviewed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, mr_iid, file_path) DO UPDATE SET
                    blob_sha=excluded.blob_sha,
                    head_sha=excluded.head_sha,
                    suggestion_count=excluded.suggestion_count,
                    profile_fingerprint=excluded.profile_fingerprint,
                    ruleset_fingerprint=excluded.ruleset_fingerprint,
                    reviewed_at=excluded.reviewed_at
                """,
                (project_id, mr_iid, file_path, blob_sha, head_sha,
                 suggestion_count, profile_fingerprint, ruleset_fingerprint,
                 _fmt_dt(_utcnow())),
            )

    def get_file_review_states(self, project_id: int, mr_iid: int) -> dict[str, dict[str, str | None]]:
        """V9: 返回 {file_path: {blob_sha, head_sha, suggestion_count, 指纹...}} — 每文件上次检视状态.

        复用决策: 当前文件 blob == 上次 blob → 内容未变 → 复用 (跨文件影响检测后).
        `profile_fingerprint` / `ruleset_fingerprint` 为 NULL 表示旧行未知 → 不因指纹拒绝复用.
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT file_path, blob_sha, head_sha, suggestion_count, "
                "profile_fingerprint, ruleset_fingerprint "
                "FROM reviewed_file_state WHERE project_id=? AND mr_iid=?",
                (project_id, mr_iid),
            ).fetchall()
        return {
            row["file_path"]: {
                "blob_sha": row["blob_sha"],
                "head_sha": row["head_sha"],
                "suggestion_count": row["suggestion_count"] or 0,
                "profile_fingerprint": row["profile_fingerprint"],
                "ruleset_fingerprint": row["ruleset_fingerprint"],
            }
            for row in rows
        }

    def upsert_improve_checkpoint(
        self, *, project_id: int, mr_iid: int, head_sha: str,
        group_hash: str, files: list[str] | None = None,
        context_fingerprint: str, result: dict[str, Any],
        prompt_tokens: int = 0, completion_tokens: int = 0,
        cost_credits: float = 0.0, model: str = "",
    ) -> None:
        """保存单个 improve 分片的 LLM 结果，供超时/被杀后的重试直接复用."""
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO improve_chunk_checkpoints
                    (project_id, mr_iid, head_sha, group_hash, files_json,
                     context_fingerprint, result_json, prompt_tokens,
                     completion_tokens, cost_credits, model, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, mr_iid, head_sha, group_hash) DO UPDATE SET
                    files_json=excluded.files_json,
                    context_fingerprint=excluded.context_fingerprint,
                    result_json=excluded.result_json,
                    prompt_tokens=excluded.prompt_tokens,
                    completion_tokens=excluded.completion_tokens,
                    cost_credits=excluded.cost_credits,
                    model=excluded.model,
                    created_at=excluded.created_at
                """,
                (
                    project_id, mr_iid, head_sha, group_hash,
                    json.dumps(files or [], ensure_ascii=False),
                    context_fingerprint,
                    json.dumps(result or {}, ensure_ascii=False),
                    int(prompt_tokens or 0), int(completion_tokens or 0),
                    float(cost_credits or 0.0), model or "",
                    _fmt_dt(_utcnow()),
                ),
            )

    def get_improve_checkpoints(
        self, *, project_id: int, mr_iid: int, head_sha: str,
    ) -> dict[str, dict[str, Any]]:
        """读取某 MR 当前 head 的已落盘分片结果，返回 {group_hash: checkpoint}."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT group_hash, files_json, context_fingerprint, result_json,
                       prompt_tokens, completion_tokens, cost_credits, model
                FROM improve_chunk_checkpoints
                WHERE project_id=? AND mr_iid=? AND head_sha=?
                """,
                (project_id, mr_iid, head_sha),
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                data = json.loads(row["result_json"] or "{}")
            except Exception:  # noqa: BLE001 - 坏数据当未命中, 下次重算
                continue
            result[row["group_hash"]] = {
                "context_fingerprint": row["context_fingerprint"],
                "result": data,
                "prompt_tokens": row["prompt_tokens"] or 0,
                "completion_tokens": row["completion_tokens"] or 0,
                "cost_credits": row["cost_credits"] or 0.0,
                "model": row["model"] or "",
            }
        return result

    def delete_improve_checkpoints(
        self, *, project_id: int, mr_iid: int, head_sha: str | None = None,
    ) -> int:
        """清理分片断点（publish 成功后调用）；head_sha=None 时清该 MR 全部."""
        with self._conn() as conn:
            if head_sha:
                cur = conn.execute(
                    "DELETE FROM improve_chunk_checkpoints "
                    "WHERE project_id=? AND mr_iid=? AND head_sha=?",
                    (project_id, mr_iid, head_sha),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM improve_chunk_checkpoints "
                    "WHERE project_id=? AND mr_iid=?",
                    (project_id, mr_iid),
                )
            return int(cur.rowcount or 0)

    def suggestion_stats(self, project_id: int, mr_iid: int) -> dict:
        """MR 级建议统计 —— 与「检视汇总」表**同源同口径**.

        D1 修复 (MR !9 真实场景实测):
            此前这里用原始 suggestions 表 GROUP BY state, 且
            adoption_rate = adopted / processed; 而检视汇总表
            (build_overview_body) 用 list_latest_by_cohort (同 cohort 只算最新一条)
            + adoption_rate = applied / grand_total.
            同一份数据能算出两个采纳率:
                MR !8  汇总表 7.1%  vs  /stats 25.0%
                MR !9  汇总表 20.0% vs  /stats 50.0%
                p31 项目级 周报 5.5% vs MR 级 API 50.0%   (差 9 倍)

            现在两边同源: 数据统一走 list_latest_by_cohort (该函数已排除
            superseded, 且保留"最新一条 + 全部 terminal state"), 采纳率统一为
            applied / total —— 与汇总表、周报 (suggestion_metrics) 一致.

        processed 字段保留不动: 它表达"已处理建议数" (applied+dismissed+resolved),
        与采纳率分母语义不同, 仍是有用信息.
        """
        latest = self.list_latest_by_cohort(project_id=project_id, mr_iid=mr_iid)
        states: dict[str, int] = {}
        severities: dict[str, int] = {}
        for row in latest:
            state = str(row.get("state") or "open")
            states[state] = states.get(state, 0) + 1
            severity = str(row.get("severity") or "").strip() or "unspecified"
            severities[severity] = severities.get(severity, 0) + 1

        with self._conn() as conn:
            actions = conn.execute(
                "SELECT action, validation_status, COUNT(*) AS n "
                "FROM suggestion_actions WHERE project_id=? AND mr_iid=? "
                "GROUP BY action, validation_status",
                (project_id, mr_iid),
            ).fetchall()
        action_counts: dict[str, int] = {}
        for row in actions:
            if _is_effective_action(row["action"], row["validation_status"]):
                action_counts[row["action"]] = (
                    action_counts.get(row["action"], 0) + row["n"]
                )
        total = sum(states.values())
        adopted = states.get("applied", 0)
        dismissed = states.get("dismissed", 0)
        resolved = states.get("resolved", 0)
        processed = adopted + dismissed + resolved
        return {
            "total": total, "state_counts": states,
            "action_counts": action_counts,
            "severity_counts": severities,
            "adopted": adopted, "dismissed": dismissed, "resolved": resolved,
            "processed": processed,
            "open": states.get("open", 0),
            # 与检视汇总表同口径: applied / 总建议数 (含 open).
            "adoption_rate": round(adopted / total * 100, 1) if total else 0.0,
        }

    def get_latest_in_cohort_excluding(
        self,
        *,
        project_id: int,
        mr_iid: int,
        cohort_key: str,
        exclude_note_id: str,
    ) -> dict | None:
        """获取该 cohort 下, 排除 exclude_note_id 后的最新一条 suggestion.

        Batch3: 用来判断同问题是否在历史记录里被 applied/dismissed, 决定是否要
        supersede 旧记录并 bump generation.
        """
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM suggestions
                WHERE project_id=? AND mr_iid=?
                  AND cohort_key=?
                  AND note_id != ?
                  AND COALESCE(state, 'open') != 'superseded'
                ORDER BY id DESC LIMIT 1
                """,
                (project_id, mr_iid, cohort_key, exclude_note_id),
            ).fetchone()
        return dict(row) if row else None

    def supersede_suggestion(
        self,
        old_note_id: str,
        new_note_id: str,
        generation: int,
    ) -> None:
        """标记旧 suggestion 为 superseded (由新 suggestion 取代).

        Batch3: 同一 cohort (同一问题) 跨多轮发布时, 把上一代标 superseded,
        并写 supersedes_note_id 反向链, 便于审计.
        """
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE suggestions
                SET state = 'superseded', superseded_at = ?,
                    supersedes_note_id = ?
                WHERE note_id = ?
                """,
                (_fmt_dt(_utcnow()), new_note_id, old_note_id),
            )
            # 新 suggestion 的 cohort_generation 已经在 record_suggestion 写,
            # 这里只更新 generation (新 suggestion 已是新 id).
            conn.execute(
                "UPDATE suggestions SET cohort_generation = ? WHERE note_id = ?",
                (generation, new_note_id),
            )

    def list_latest_by_cohort(
        self,
        *,
        project_id: int,
        mr_iid: int,
    ) -> list[dict]:
        """每个 cohort_key (fallback 到 note_id) 只返回最新一条, 排除 superseded.

        Batch2: 用于 build_overview_body 汇总 — 同问题被 V1/V2/V3 重复发布时,
        不再各自算一个状态, 只取最新一条参与统计.

        Batch6 / MR263 修正: 当 cohort 内存在多种**不同的 terminal state**
        (applied / dismissed / resolved 之间的冲突), 所有 terminal state 的 sibling
        都保留, 不按 id DESC 只取最新一条.

        MR299 修正: 旧版 SQL 只对 "多种 terminal 冲突" 做保留, 遗漏了
        "terminal + open 共存" 的 case — 用户对老版本做了 applied/resolved/dismissed
        后, 新一轮又发了同位置 open suggestion. 这种情况下:
          - 旧版本 terminal 应保留 (用户的明确动作不能丢)
          - 新版本 open 也应保留 (LLM 又发了新建议)
        新规则: 任何 terminal state 都保留 (不论 row_number).

        保留规则:
        - row_number=1 (最新一条): 永远保留 → 同 cohort 全 open 只留一条
        - 任何 terminal state (applied/dismissed/resolved): 全部保留 → 用户动作
          不被新一代 open 覆盖, 多种 terminal 冲突自然也满足此规则
        - superseded: WHERE 已排除
        """
        # terminal = user/bot 明确决定过的状态. open 不算 (待处理不算决定).
        terminal_states = ("applied", "dismissed", "resolved")
        placeholders = ",".join("?" for _ in terminal_states)
        sql = f"""
        WITH siblings AS (
            SELECT s.*,
                   COALESCE(NULLIF(s.cohort_key, ''), s.note_id) AS ck
            FROM suggestions s
            WHERE s.project_id = ? AND s.mr_iid = ?
              AND COALESCE(s.state, 'open') != 'superseded'
        ),
        ranked AS (
            SELECT s.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY s.project_id, s.mr_iid, s.ck
                       ORDER BY s.id DESC
                   ) AS row_number
            FROM siblings s
        )
        -- 保留规则 (修复 MR299 + 类似 case):
        --   1) row_number=1 (最新一条) 永远保留 → 同 cohort 全 open 只一条
        --   2) 任何 terminal state (applied/dismissed/resolved) 也保留 → 不论 row_number
        --      解决 "terminal + open 共存" 漏统计: 旧版本 applied/resolved 不能被
        --      新发布的 open 覆盖 (旧版本用户的明确动作不该丢失).
        -- 其他场景:
        --   - 同 cohort 全 open → 走 (1) 只留最新 (普通 dedup)
        --   - 同 cohort 多种 terminal (applied + dismissed 等) → 全保留 (用户动作不互盖)
        --   - 同 cohort supersede → 已 WHERE 排除
        SELECT * FROM ranked
        WHERE row_number = 1
           OR state IN ({placeholders})
        """
        # params 顺序: siblings WHERE (project_id, mr_iid), 终态 IN (terminal x3).
        params: list = [project_id, mr_iid] + list(terminal_states)
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_superseded_in_mr(self, *, project_id: int, mr_iid: int) -> int:
        """统计该 MR 已被显式 superseded 的 suggestions (用 supersede_suggestion)."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM suggestions "
                "WHERE project_id=? AND mr_iid=? AND state='superseded'",
                (project_id, mr_iid),
            ).fetchone()
        return int(row["n"]) if row else 0

    def count_hidden_by_cohort(self, *, project_id: int, mr_iid: int) -> int:
        """统计被 cohort 归并隐藏的旧记录数 (用于 build_overview_body 末注).

        "隐藏" = 在 `list_latest_by_cohort` 里**既不满足 row_number=1、也不是
        terminal state** 的记录. terminal (applied/dismissed/resolved) 会被保留并
        计入汇总表, 因此不能算「已被合并」— 否则提示语会和表格数字自相矛盾
        (如 3 条 applied 全保留, 却提示「2 条已被合并」).
        """
        sql = """
        WITH ranked AS (
            SELECT id, state, ROW_NUMBER() OVER (
                PARTITION BY project_id, mr_iid,
                             COALESCE(NULLIF(cohort_key, ''), note_id)
                ORDER BY id DESC
            ) AS row_number
            FROM suggestions
            WHERE project_id = ? AND mr_iid = ?
              AND COALESCE(state, 'open') != 'superseded'
        )
        SELECT COUNT(*) AS n FROM ranked
        WHERE row_number > 1
          AND COALESCE(state, 'open') NOT IN ('applied', 'dismissed', 'resolved')
        """
        with self._conn() as conn:
            row = conn.execute(sql, (project_id, mr_iid)).fetchone()
        return int(row["n"]) if row else 0

    def suggestion_metrics(self, *, project_id: int | None = None,
                           since: str | None = None, until: str | None = None) -> dict:
        suggestions = self.list_suggestions(project_id=project_id, since=since, until=until, limit=100000)
        by_state, by_severity = {}, {}
        for row in suggestions:
            by_state[row["state"]] = by_state.get(row["state"], 0) + 1
            severity = row.get("severity") or "unspecified"
            by_severity[severity] = by_severity.get(severity, 0) + 1
        actions = self.list_suggestion_actions(project_id=project_id, since=since, until=until, limit=100000)
        by_action: dict[str, int] = {}
        for row in actions:
            if _is_effective_action(row["action"], row.get("validation_status")):
                by_action[row["action"]] = by_action.get(row["action"], 0) + 1
        adopted = by_state.get("applied", 0)
        dismissed = by_state.get("dismissed", 0)
        resolved = by_state.get("resolved", 0)
        processed = adopted + dismissed + resolved
        total = len(suggestions)
        # 采纳率 = applied / total (含 open). 前端 renderer 期望 0~1 小数
        # (再 * 100 = %), 与 my-pr-agent reporting/renderer.py 一致.
        adoption_rate = round(adopted / total, 4) if total else 0.0
        return {
            "total": total,
            "state_counts": by_state,
            "severity_counts": by_severity,
            "action_counts": by_action,
            "adopted": adopted,
            "dismissed": dismissed,
            "resolved": resolved,
            "processed": processed,
            "adoption_rate": adoption_rate,
            # 兼容老前端: 直接给百分数字段
            "adoption_pct": round(adoption_rate * 100, 1),
        }

    def author_stats(
        self, *, project_id: int | None = None,
        since: str | None = None, until: str | None = None,
    ) -> list[dict]:
        """按 MR 作者聚合: MR 数 / 合并数 / 建议状态 / 最近一次命令分布.

        直接对全表 group by, 不受 /mrs 分页 limit 影响 (作者分布不再被 200 窗口截断).
        runs_by_command 口径 = 每个 MR 最近一次 run 的命令计数; 无 run 的 MR 归 '(unknown)'.
        """
        clauses, params = [], []
        if project_id is not None:
            clauses.append("m.project_id = ?"); params.append(project_id)
        if since:
            clauses.append("datetime(m.created_at) >= datetime(?)"); params.append(_norm_iso(since))
        if until:
            clauses.append("datetime(m.created_at) < datetime(?)"); params.append(_norm_iso(until))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        author_expr = (
            "COALESCE(NULLIF(m.author_sticky,''), NULLIF(m.author_username,''), 'unknown')"
        )
        with self._conn() as conn:
            mr_rows = conn.execute(
                f"SELECT {author_expr} AS author, COUNT(*) AS mrs, "
                "SUM(CASE WHEN m.state = 'merged' THEN 1 ELSE 0 END) AS merged "
                f"FROM mr_activity m{where} GROUP BY author",
                params,
            ).fetchall()
            sug_rows = conn.execute(
                "SELECT author, state, COUNT(*) AS n FROM ("
                f"SELECT {author_expr} AS author, COALESCE(s.state,'open') AS state "
                "FROM suggestions s JOIN mr_activity m "
                "ON m.project_id = s.project_id AND m.mr_iid = s.mr_iid"
                f"{where}) GROUP BY author, state",
                params,
            ).fetchall()
            cmd_rows = conn.execute(
                "WITH latest AS ("
                "SELECT project_id, mr_iid, command, ROW_NUMBER() OVER ("
                "PARTITION BY project_id, mr_iid "
                "ORDER BY COALESCE(finished_at, started_at) DESC, id DESC) AS rn "
                "FROM review_runs) "
                f"SELECT {author_expr} AS author, "
                "COALESCE(NULLIF(l.command,''), '(unknown)') AS command, COUNT(*) AS n "
                "FROM mr_activity m JOIN latest l "
                "ON l.project_id = m.project_id AND l.mr_iid = m.mr_iid AND l.rn = 1"
                f"{where} GROUP BY author, command",
                params,
            ).fetchall()
            no_run_rows = conn.execute(
                f"SELECT {author_expr} AS author, COUNT(*) AS n FROM mr_activity m "
                "WHERE NOT EXISTS (SELECT 1 FROM review_runs r "
                "WHERE r.project_id = m.project_id AND r.mr_iid = m.mr_iid)"
                + (" AND " + " AND ".join(clauses) if clauses else "")
                + " GROUP BY author",
                params,
            ).fetchall()

        out: dict[str, dict] = {}

        def _slot(author: str) -> dict:
            return out.setdefault(author, {
                "author": author, "mr_count": 0, "merged_count": 0,
                "suggestion_total": 0, "applied": 0, "dismissed": 0,
                "resolved": 0, "open": 0,
                "runs_by_command": {}, "adoption_rate": 0.0,
            })

        for r in mr_rows:
            slot = _slot(r["author"])
            slot["mr_count"] = int(r["mrs"])
            slot["merged_count"] = int(r["merged"] or 0)
        for r in sug_rows:
            slot = _slot(r["author"])
            n = int(r["n"])
            slot["suggestion_total"] += n
            state = r["state"]
            if state in ("applied", "dismissed", "resolved", "open"):
                slot[state] += n
        for r in cmd_rows:
            slot = _slot(r["author"])
            slot["runs_by_command"][r["command"]] = (
                slot["runs_by_command"].get(r["command"], 0) + int(r["n"])
            )
        for r in no_run_rows:
            slot = _slot(r["author"])
            slot["runs_by_command"]["(unknown)"] = (
                slot["runs_by_command"].get("(unknown)", 0) + int(r["n"])
            )
        for slot in out.values():
            total = slot["suggestion_total"]
            slot["adoption_rate"] = round(slot["applied"] / total, 4) if total else 0.0
        return sorted(out.values(), key=lambda x: (-x["mr_count"], x["author"]))

    @staticmethod
    def _dismissal_where(
        *, project_id=None, mr_iid=None, since=None, until=None, rule_key=None,
    ) -> tuple[str, list]:
        clauses = ["s.state = 'dismissed'"]
        params: list = []
        if project_id is not None: clauses.append("s.project_id = ?"); params.append(project_id)
        if mr_iid is not None: clauses.append("s.mr_iid = ?"); params.append(mr_iid)
        if since: clauses.append("datetime(s.dismissed_at) >= datetime(?)"); params.append(_norm_iso(since))
        if until: clauses.append("datetime(s.dismissed_at) < datetime(?)"); params.append(_norm_iso(until))
        if rule_key:
            clauses.append("(',' || COALESCE(s.rule_keys,'') || ',') LIKE ?")
            params.append(f"%,{rule_key},%")
        return " WHERE " + " AND ".join(clauses), params

    def list_dismissals(
        self, *, project_id=None, mr_iid=None, since=None, until=None,
        rule_key=None, limit=200, offset=0,
    ):
        where, params = self._dismissal_where(
            project_id=project_id, mr_iid=mr_iid, since=since, until=until,
            rule_key=rule_key,
        )
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT s.* FROM suggestions s{where} "
                "ORDER BY s.dismissed_at DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_dismissals(
        self, *, project_id=None, mr_iid=None, since=None, until=None,
        rule_key=None,
    ) -> int:
        """与 list_dismissals 同过滤条件的总数 (分页 total 用)."""
        where, params = self._dismissal_where(
            project_id=project_id, mr_iid=mr_iid, since=since, until=until,
            rule_key=rule_key,
        )
        with self._conn() as conn:
            return int(conn.execute(
                f"SELECT COUNT(*) AS n FROM suggestions s{where}", params,
            ).fetchone()["n"])

    def dismissals_by_rule(self, *, project_id=None, since=None):
        rows = self.list_dismissals(project_id=project_id, since=since, limit=10000)
        bucket = {}
        for row in rows:
            keys = [k.strip() for k in (row.get('rule_keys') or '').split(',') if k.strip()]
            if not keys: keys = ['(no_rule_key)']
            reason = (row.get('dismissed_reason') or '（未填写原因）').strip() or '（未填写原因）'
            for key in keys:
                slot = bucket.setdefault(key, {'rule_key': key, 'dismissal_count': 0, 'reasons': []})
                slot['dismissal_count'] += 1
                rs = next((r for r in slot['reasons'] if r['reason'] == reason), None)
                if rs: rs['count'] += 1
                else: slot['reasons'].append({'reason': reason, 'count': 1})
        for slot in bucket.values(): slot['reasons'].sort(key=lambda r: -r['count'])
        return sorted(bucket.values(), key=lambda r: -r['dismissal_count'])

    def distinct_rule_keys(self, *, project_id=None, mr_iid=None):
        with self._conn() as conn:
            clauses, params = [], []
            if project_id is not None: clauses.append('project_id = ?'); params.append(project_id)
            if mr_iid is not None: clauses.append('mr_iid = ?'); params.append(mr_iid)
            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            rows = conn.execute(
                f'SELECT rule_keys FROM suggestions{where} ORDER BY created_at DESC', params,
            ).fetchall()
        out = set()
        for r in rows:
            for k in (r['rule_keys'] or '').split(','):
                k = k.strip()
                if k: out.add(k)
        return sorted(out)

    def record_suggestion_action(
        self,
        *,
        project_id: int,
        mr_iid: int,
        suggestion_note_id: str,
        file_path: str | None = None,
        target_line: int | None = None,
        action: str,
        actor_username: str | None = None,
        reason: str | None = None,
        validation_status: str | None = None,
        adoption_source: str | None = None,
        head_sha_posted: str | None = None,
        head_sha_current: str | None = None,
    ) -> int:
        """记录 /adopt /dismiss 事件."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO suggestion_actions (
                    project_id, mr_iid, suggestion_note_id, file_path, target_line,
                    action, actor_username, reason,
                    validation_status, adoption_source, head_sha_posted, head_sha_current,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id, mr_iid, suggestion_note_id, file_path, target_line,
                    action, actor_username, reason,
                    validation_status, adoption_source, head_sha_posted, head_sha_current,
                    _fmt_dt(_utcnow()),
                ),
            )
            action_id = int(cur.lastrowid or 0)
            # 同步 touch mr_activity.last_activity_at
            conn.execute(
                """
                UPDATE mr_activity
                SET last_activity_at = (
                    SELECT MAX(t) FROM (
                        SELECT ? AS t
                        UNION ALL SELECT last_activity_at FROM mr_activity
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT last_review_at FROM mr_activity
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT MAX(created_at) FROM suggestions
                            WHERE project_id = ? AND mr_iid = ?
                        UNION ALL SELECT MAX(created_at) FROM suggestion_actions
                            WHERE project_id = ? AND mr_iid = ?
                    )
                )
                WHERE project_id = ? AND mr_iid = ?
                """,
                (_fmt_dt(_utcnow()), project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid,
                 project_id, mr_iid),
            )
            return action_id

    def list_suggestion_actions(
        self,
        *,
        project_id: int | None = None,
        mr_iid: int | None = None,
        action: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """列出 suggestion action 事件 (用于周报/dashboard)."""
        clauses: list[str] = []
        params: list = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if mr_iid is not None:
            clauses.append("mr_iid = ?")
            params.append(mr_iid)
        if action:
            clauses.append("action = ?")
            params.append(action)
        if since:
            clauses.append("created_at >= ?")
            params.append(since)
        if until:
            clauses.append("created_at < ?")
            params.append(until)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM suggestion_actions {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- 查询 (Phase 3 数据采集用) ----------
    @staticmethod
    def _run_where(
        *,
        project_id: int | None = None,
        mr_iid: int | None = None,
        since: str | None = None,
        until: str | None = None,
        command: str | None = None,
        status: str | None = None,
    ) -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if mr_iid is not None:
            clauses.append("mr_iid = ?")
            params.append(mr_iid)
        if since:
            clauses.append("datetime(started_at) >= datetime(?)")
            params.append(_norm_iso(since))
        if until:
            clauses.append("datetime(started_at) < datetime(?)")
            params.append(_norm_iso(until))
        if command:
            clauses.append("command = ?")
            params.append(command)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def list_runs(
        self,
        *,
        project_id: int | None = None,
        mr_iid: int | None = None,
        since: str | None = None,
        until: str | None = None,
        command: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """列出 run 记录，支持多种过滤.

        Args:
            project_id: 按项目过滤
            mr_iid: 按 MR 过滤 (需 project_id 同时)
            since: ISO 时间下界 (e.g. '2026-07-21' 或 '2026-07-21T00:00:00Z')
            until: ISO 时间上界
            command: describe/improve
            status: running/success/failed/timeout
            limit: 默认 100
            offset: 分页
        """
        where, params = self._run_where(
            project_id=project_id, mr_iid=mr_iid, since=since, until=until,
            command=command, status=status,
        )
        sql = (
            "SELECT * FROM review_runs" + where +
            " ORDER BY started_at DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def count_runs(
        self,
        *,
        project_id: int | None = None,
        mr_iid: int | None = None,
        since: str | None = None,
        until: str | None = None,
        command: str | None = None,
        status: str | None = None,
    ) -> int:
        """与 list_runs 同过滤条件的总数 (分页 total 用)."""
        where, params = self._run_where(
            project_id=project_id, mr_iid=mr_iid, since=since, until=until,
            command=command, status=status,
        )
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM review_runs" + where, params,
            ).fetchone()
        return int(row["n"])

    def summary(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
    ) -> dict:
        """聚合统计 — 命令维度 / 状态维度 / 性能维度.

        Returns:
            {
              "since": str, "until": str,
              "total_runs": int,
              "by_command": {cmd: {count, success, failed, avg_duration_ms, total_tokens}},
              "by_status": {status: count},
              "by_day": {YYYY-MM-DD: count},
              "top_mrs": [{project_id, mr_iid, runs}, ...]
            }
        """
        clauses: list[str] = []
        params: list = []
        if since:
            clauses.append("datetime(started_at) >= datetime(?)")
            params.append(_norm_iso(since))
        if until:
            clauses.append("datetime(started_at) < datetime(?)")
            params.append(_norm_iso(until))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        with self._conn() as conn:
            # 1. by_command — 一次 group by 出整体 + 各 status 计数
            by_command: dict[str, dict] = {}
            by_status: dict[str, int] = {}
            rows = conn.execute(
                f"SELECT command, COUNT(*) as n, "
                f"AVG(duration_ms) as avg_dur, "
                f"SUM(total_tokens) as tokens, "
                f"SUM(cost_credits) as credits "
                f"FROM review_runs {where} GROUP BY command",
                params,
            ).fetchall()
            for r in rows:
                cmd = r["command"]
                by_command[cmd] = {
                    "count": r["n"],
                    "success": 0, "failed": 0, "timeout": 0, "running": 0,
                    "avg_duration_ms": int(r["avg_dur"] or 0),
                    "total_tokens": int(r["tokens"] or 0),
                    "cost_credits": float(r["credits"] or 0.0),
                }
            rows = conn.execute(
                f"SELECT command, status, COUNT(*) as n "
                f"FROM review_runs {where} GROUP BY command, status",
                params,
            ).fetchall()
            for r in rows:
                cmd, st, n = r["command"], r["status"], r["n"]
                if cmd in by_command and st in by_command[cmd]:
                    by_command[cmd][st] = n
                by_status[st] = by_status.get(st, 0) + n

            # 2. by_day
            rows = conn.execute(
                f"SELECT substr(started_at, 1, 10) as day, COUNT(*) as n "
                f"FROM review_runs {where} GROUP BY day ORDER BY day",
                params,
            ).fetchall()
            by_day = {r["day"]: r["n"] for r in rows}

            # 3. top_mrs
            rows = conn.execute(
                f"SELECT project_id, mr_iid, COUNT(*) as runs "
                f"FROM review_runs {where} "
                f"GROUP BY project_id, mr_iid "
                f"ORDER BY runs DESC LIMIT 10",
                params,
            ).fetchall()
            top_mrs = [
                {"project_id": r["project_id"], "mr_iid": r["mr_iid"], "runs": r["runs"]}
                for r in rows
            ]

            # 4. total
            total = conn.execute(
                f"SELECT COUNT(*) as n FROM review_runs {where}", params
            ).fetchone()["n"]

        return {
            "since": since,
            "until": until,
            "total_runs": total,
            "by_command": by_command,
            "by_status": by_status,
            "by_day": by_day,
            "top_mrs": top_mrs,
        }


# ---------- 工具 ----------
def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()
