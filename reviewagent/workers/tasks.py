"""RQ 任务 — 把 webhook 入的 job 实际执行.

启动方式（另起终端）:
    rq worker review-v2 --url redis://127.0.0.1:63790/2

支持的命令:
    /describe  → update_mr_title + description
    /improve   → MR summary 评论 + 行内可 Apply 的代码建议

每个命令的具体逻辑在 `reviewagent/commands/<name>.py`；本模块只负责：
    1. 入队（按 Note Hook / MR Hook 命令字符串分发）
    2. RQ 任务函数 — 调命令的 run() 并把异常转换成 failed telemetry
"""
from __future__ import annotations

from typing import Any

import redis
from rq import Queue, Retry, get_current_job

from reviewagent.config import config
from reviewagent.logging_setup import logger, setup_logging
from reviewagent.review.manifest import manifest_for_active, verify_job
from reviewagent.review.run_status import publish_run_status
from reviewagent.telemetry.store import get_store
from reviewagent.webhook.locks import locks

# RQ worker 进程启动时配置日志 (文件轮转 + stderr)
# main.py 只覆盖 webhook (uvicorn) 路径; worker 走这里
setup_logging()


# ---------- Redis / Queue ----------
_redis_conn: redis.Redis | None = None


def get_redis() -> redis.Redis:
    global _redis_conn
    if _redis_conn is None:
        _redis_conn = redis.from_url(config.redis_url)
    return _redis_conn


def get_queue() -> Queue:
    return Queue(config.rq_queue_name, connection=get_redis())


# ---------- 同 MR 的重复入队防护 ----------
#
# ⚠️ 2026-11-24 生产事故 (MR 1291, project 7):
#   11:27:37 GitLab push → 入队 job A
#   11:31:08 GitLab 又 push → 入队 job B   ← A 还在跑 (32 分钟)
#   B 抢 per-MR 锁失败, 等满 300s → chain.lock_timeout 放弃
#   A 跑完释放锁 → 第三次拿锁 → sweep 把 B 那条 running 当"孤儿"标 failed
#   → UI 上出现一条误导的 failed (错误信息说 "work-horse killed", 其实它活着)
#
# 根因: 同一 MR 在**前一个任务还在跑**时又被 push → 起了两个 chain job.
# 修法: 入队前检查该 MR 是否已有 queued/started 的 chain job, 有就跳过
#       (最新代码已经在仓库里, 前一个任务会拿到最新的 diff —— 增量检视
#        本来就是拿仓库当前状态, 不需要每个 push 都重跑一遍).

def _active_chain_job_for_mr(
    project_id: int, mr_iid: int, *, connection: redis.Redis | None = None
) -> str | None:
    """查该 MR 是否已有活跃 (queued/started/deferred/scheduled) 的 chain job.

    Returns: job_id (活跃的) 或 None (没有活跃的).

    ⚠️ 用 RQ 自己的 queue.get_jobs() —— 不要手写 SCAN + Job.fetch:
       job hash 里存的是 **pickle 的二进制**, Job.fetch 要 HGETALL 整个 hash;
       连接若是 decode_responses=True 会 UnicodeDecodeError.
       生产 get_redis() 是默认 decode_responses=False (二进制安全), 但这里
       走 RQ 官方 API 更稳 (RQ 自己处理序列化).
    """
    conn = connection or get_redis()
    queue = Queue(config.rq_queue_name, connection=conn)
    wanted = "reviewagent.workers.tasks.run_mr_chain"
    # JobStatus.QUEUED → "jobstatus.queued"; 取最后一段
    active_statuses = {"queued", "started", "deferred", "scheduled"}
    try:
        jobs = queue.get_jobs()
    except Exception as e:  # noqa: BLE001 - 反序列化失败不能挡住入队
        logger.warning("active_chain_job_for_mr: get_jobs failed (non-fatal): {}", e)
        return None
    for job in jobs:
        try:
            if job.func_name != wanted:
                continue
            status = str(job.get_status()).lower().split(".")[-1]
            if status not in active_statuses:
                continue
            kwargs = job.kwargs or {}
        except Exception:  # noqa: BLE001 - 单个 job 读失败跳过
            continue
        if kwargs.get("project_id") == project_id and kwargs.get("mr_iid") == mr_iid:
            return job.id
    return None


def get_weekly_queue() -> Queue:
    """周报专用队列 — 与 review 命令队列 (improve/describe/suggestion) 物理隔离, 互不阻塞.

    周报 job 含两次 opencode LLM 调用, 可能跑数分钟; 放进独立队列 + 独立 worker
    后, 即使周报卡住也不会拖慢其他功能模块. Redis / opencode / 模型 / SQLite 共享.
    """
    return Queue(config.rq_weekly_queue_name, connection=get_redis())


# ---------- 入队辅助（按命令） ----------
def _manifest_kwargs() -> dict[str, str]:
    """计算入队 manifest 的扁平指纹字段（RQ job 函数只接受扁平 kwargs）."""
    manifest = manifest_for_active(
        cfg=config,
        # 与 commands/_common.py 的模型选择保持一致
        model=(
            config.qodercli_model
            if config.llm_provider == "qodercli"
            else config.opencode_model
        ),
        provider=config.llm_provider,
    )
    return {
        "profile": manifest["profile"],
        "profile_fingerprint": manifest["profile_fingerprint"],
        "config_fingerprint": manifest["config_fingerprint"],
        "ruleset_fingerprint": manifest["ruleset_fingerprint"],
        "dynamic_rules_fingerprint": manifest["dynamic_rules_fingerprint"],
    }


def _enqueue(
    command: str,
    *,
    project_id: int,
    mr_iid: int,
    triggered_by: str,
    actor_username: str,
) -> str:
    """内部 — 把命令对应的 rq 函数入队 (含重试 + 运行指纹)."""
    q = get_queue()
    job = q.enqueue(
        f"reviewagent.workers.tasks.run_{command}",
        project_id=project_id,
        mr_iid=mr_iid,
        triggered_by=triggered_by,
        actor_username=actor_username,
        **_manifest_kwargs(),
        job_timeout=config.rq_worker_timeout,
        result_ttl=3600,
        failure_ttl=86400,
        retry=Retry(max=2, interval=10),
    )
    return job.id


def enqueue_describe(
    *, project_id: int, mr_iid: int, triggered_by: str, actor_username: str,
) -> str:
    return _enqueue(
        "describe",
        project_id=project_id, mr_iid=mr_iid,
        triggered_by=triggered_by, actor_username=actor_username,
    )


def enqueue_improve(
    *, project_id: int, mr_iid: int, triggered_by: str, actor_username: str,
) -> str:
    return _enqueue(
        "improve",
        project_id=project_id, mr_iid=mr_iid,
        triggered_by=triggered_by, actor_username=actor_username,
    )


# 命令 → 入队函数 映射表（供 router 集中调度，避免重复 if/elif）
COMMAND_ENQUEUERS = {
    "describe": enqueue_describe,
    "improve": enqueue_improve,
}


def enqueue_suggestion_action(
    *,
    action: str,
    project_id: int,
    mr_iid: int,
    suggestion_note_id: str,
    actor_username: str,
    reason: str,
    file_path: str = "",
    target_line: int = 0,
) -> str:
    """入队 /adopt 或 /dismiss 命令 (针对单个 inline suggestion).

    file_path / target_line: 可选, 给 process_adopt / process_dismiss 用作
    note_id 查不到的 fallback (Fix C). 当 webhook 的 DiffNote 同时给出
    position (discussion 是行内 thread 时), 用它们做兜底匹配.
    """
    if action not in ("adopt", "dismiss"):
        raise ValueError(f"unsupported action: {action}")
    q = get_queue()
    job = q.enqueue(
        "reviewagent.workers.tasks.run_suggestion_action",
        action=action,
        project_id=project_id,
        mr_iid=mr_iid,
        suggestion_note_id=suggestion_note_id,
        actor_username=actor_username,
        reason=reason,
        file_path=file_path,
        target_line=target_line,
        **_manifest_kwargs(),
        job_timeout=120,
        result_ttl=3600,
        failure_ttl=86400,
        retry=Retry(max=2, interval=10),
    )
    return job.id


# ---------- 周报（含 opencode LLM 调用） ----------
def enqueue_weekly_report(
    *,
    week_offset: int = 0,
    output_dir: str | None = None,
    push: bool = False,
    project_id: int | None = None,
) -> str:
    """把整份周报（含 opencode LLM 变更摘要 / 质量扫描）作为 1 个 RQ job 入队.

    像 improve 一样: cron 只负责 fire-and-forget, 真正的采集 + LLM 调用 + 推送
    都发生在 RQ worker 内 (worker 已能调 opencode). 带 Retry, 失败自动重试 2 次.

    入队到独立的周报队列 (get_weekly_queue), 不与 improve/describe 主队列争抢.
    """
    q = get_weekly_queue()
    job = q.enqueue(
        "reviewagent.workers.tasks.run_weekly_report_job",
        week_offset=week_offset,
        output_dir=output_dir,
        push=push,
        project_id=project_id,
        **_manifest_kwargs(),
        job_timeout=config.rq_worker_timeout * 2,  # 含两次 LLM 调用
        result_ttl=3600,
        failure_ttl=86400,
        retry=Retry(max=2, interval=30),
    )
    logger.info(
        "weekly_report.enqueued job={} week_offset={} push={}",
        job.id, week_offset, push,
    )
    return job.id


def run_weekly_report_job(
    *,
    week_offset: int = 0,
    output_dir: str | None = None,
    push: bool = False,
    project_id: int | None = None,
    profile: str = "",
    profile_fingerprint: str = "",
    config_fingerprint: str = "",
    ruleset_fingerprint: str = "",
    dynamic_rules_fingerprint: str = "",
) -> dict[str, Any]:
    """RQ job 体 — 在 worker 内跑整份周报 (含 opencode LLM 调用).

    不直接 pickle WeeklyReportConfig, 而是按 env 重建 (与 improve worker 一致),
    支持可选的 project_id 覆盖.

    运行指纹校验必须最先执行（先于 reporting 模块 import / 任何副作用）：
    周报只读当前 data_dir 的 telemetry，场景错配时不能混入其他 profile 的历史.
    """
    _verify_job_manifest(
        profile=profile,
        profile_fingerprint=profile_fingerprint,
        config_fingerprint=config_fingerprint,
        ruleset_fingerprint=ruleset_fingerprint,
        dynamic_rules_fingerprint=dynamic_rules_fingerprint,
    )
    from pathlib import Path

    from reviewagent.reporting.config import WeeklyReportConfig
    from reviewagent.reporting.runner import run_weekly_job

    cfg = WeeklyReportConfig.from_env()
    if project_id is not None:
        # 用 dataclasses.replace 只覆盖 target_project_id, 避免手动重建遗漏字段
        import dataclasses as _dc
        cfg = _dc.replace(cfg, target_project_id=project_id)

    logger.info(
        "worker.run_weekly_report_job week_offset={} push={} project_id={}",
        week_offset, push, project_id,
    )
    return run_weekly_job(
        cfg=cfg,
        week_offset=week_offset,
        output_dir=Path(output_dir) if output_dir else None,
        push=push,
    )


# ---------- MR 命令链 ----------
def enqueue_mr_chain(
    *,
    commands: tuple[str, ...],
    project_id: int,
    mr_iid: int,
    triggered_by: str,
    actor_username: str,
    resume_round: int = 0,
    bypass_dedup: bool = False,
) -> list[str]:
    """把 command 列表变成单个 RQ chain job（并行执行，同 MR 锁保护）.

    设计:
    - 单 job 内并行执行所有命令 (describe + improve 无数据依赖)
    - 失败隔离: 某命令失败不影响其他命令
    - 不同 MR 并行: 多 worker 各自处理不同 MR 的 chain job
    - 重试: 瞬态失败自动重试 2 次 (interval=10s)

    返回: [job_id] (单元素列表) 或 [] (被去重跳过)
    """
    # ⚠️ 2026-11-24: 同一 MR 在前一个任务还在跑时又被 push → 起两个 chain job,
    #    后一个必然抢锁超时, 并让 sweep 把前一个的 running 误标成 failed.
    #    这里在**入队前**去重: 已有活跃 job 就跳过 (增量检视拿的是仓库当前状态).
    if not bypass_dedup:
        try:
            active_job = _active_chain_job_for_mr(project_id, mr_iid)
        except Exception as e:  # noqa: BLE001 - 去重失败不能挡住正常入队
            logger.warning("chain.dedup_check failed (non-fatal): {}", e)
            active_job = None
        if active_job:
            logger.info(
                "chain.enqueue_skipped_duplicate commands={} project={} mr={} "
                "active_job={}",
                list(commands), project_id, mr_iid, active_job,
            )
            return []

    q = get_queue()
    job = q.enqueue(
        "reviewagent.workers.tasks.run_mr_chain",
        commands=list(commands),
        project_id=project_id,
        mr_iid=mr_iid,
        triggered_by=triggered_by,
        actor_username=actor_username,
        resume_round=resume_round,
        **_manifest_kwargs(),
        # 并行后 timeout 不再乘以命令数 — 取最慢命令 + 300s buffer + 600s 等锁余量
        job_timeout=config.rq_worker_timeout + 300 + 600,
        result_ttl=3600,
        failure_ttl=86400,
        retry=Retry(max=2, interval=10),
    )
    logger.info(
        "chain.enqueued commands={} project={} mr={} job={}",
        list(commands), project_id, mr_iid, job.id,
    )
    return [job.id]


def enqueue_command_from_note(
    *,
    command: str,
    project_id: int,
    mr_iid: int,
    triggered_by: str,
    actor_username: str,
) -> str:
    """Note Hook 入队 — 单个命令，不串链."""
    fn = COMMAND_ENQUEUERS.get(command)
    if fn is None:
        logger.warning("workers.unsupported_command cmd={}", command)
        raise NotImplementedError(f"command not yet implemented: {command}")
    return fn(
        project_id=project_id, mr_iid=mr_iid,
        triggered_by=triggered_by, actor_username=actor_username,
    )


# ---------- RQ 任务执行（worker 直接 invoke） ----------
def _disable_retries_for_current_job() -> None:
    """把当前 RQ job 的 `retries_left` 清零 — 指纹错配是毒 job, 重试只会重复失败.

    取不到 job（非 worker 上下文 / import 失败 / 测试替身）时静默跳过：重试抑制
    失败不影响主流程，错误仍会照常向上抛。
    """
    try:
        import rq

        job = rq.get_current_job()
    except Exception as e:  # noqa: BLE001 — 拿不到 job 只影响重试抑制
        logger.warning("job.retries_clear skipped: {}", e)
        return
    if job is None:
        return
    try:
        job.retries_left = 0
    except Exception as e:  # noqa: BLE001
        logger.warning("job.retries_clear skipped: {}", e)


def _is_manifest_mismatch(exc: BaseException) -> bool:
    """是否 `verify_job` 产生的确定性指纹错配（消息含 "mismatch" / "fingerprint"）.

    `verify_job` 还会经由 `active_or_load()` / `active_rule_set()` / `current()`
    抛出文件 I/O、坏 REVIEW_PROFILE 等非确定性错误——那些重试是有意义的，
    不能当毒 job 处理。
    """
    if not isinstance(exc, RuntimeError):
        return False
    message = str(exc).lower()
    return "mismatch" in message or "fingerprint" in message


def _verify_job_manifest(
    *,
    profile: str,
    profile_fingerprint: str,
    config_fingerprint: str,
    ruleset_fingerprint: str,
    dynamic_rules_fingerprint: str,
) -> None:
    """校验运行指纹；仅确定性错配抑制重试，其余异常原样抛出（保留重试）."""
    try:
        verify_job({
            "profile": profile,
            "profile_fingerprint": profile_fingerprint,
            "config_fingerprint": config_fingerprint,
            "ruleset_fingerprint": ruleset_fingerprint,
            "dynamic_rules_fingerprint": dynamic_rules_fingerprint,
        })
    except Exception as exc:  # noqa: BLE001 — 原样 re-raise，只区分是否毒 job
        if _is_manifest_mismatch(exc):
            _disable_retries_for_current_job()
        raise


def _publish_status_non_fatal(
    *,
    project_id: int,
    mr_iid: int,
    entries: list[dict[str, Any]],
) -> None:
    try:
        publish_run_status(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=entries,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "run_status.non_fatal_wrapper project={} mr={}: {}",
            project_id, mr_iid, exc,
        )


def _status_entry(command: str, result: Any) -> dict[str, Any]:
    result = result if isinstance(result, dict) else {}
    return {
        "command": command,
        "status": result.get("status") or "success",
        "duration_ms": result.get("duration_ms"),
        "run_id": result.get("run_id"),
        "error": result.get("error") or result.get("reason"),
    }


def _failed_entry(command: str, exc: BaseException) -> dict[str, Any]:
    return {
        "command": command,
        "status": "failed",
        "duration_ms": getattr(exc, "duration_ms", None),
        "run_id": getattr(exc, "run_id", None),
        "error": str(exc),
    }


def _run_command(
    command: str,
    *,
    project_id: int,
    mr_iid: int,
    triggered_by: str,
    actor_username: str,
    profile: str = "",
    profile_fingerprint: str = "",
    config_fingerprint: str = "",
    ruleset_fingerprint: str = "",
    dynamic_rules_fingerprint: str = "",
) -> dict[str, Any]:
    """共用的 RQ job 体，按 command 字符串 import + invoke.

    运行指纹校验必须在任何 store 读写 / 命令 import 之前：入队与执行环境
    （profile / 规则 / 配置）不一致时 job 直接失败，不做半截动作。缺字段的
    老 job（滚动升级）只记 WARNING 后继续。
    """
    _verify_job_manifest(
        profile=profile,
        profile_fingerprint=profile_fingerprint,
        config_fingerprint=config_fingerprint,
        ruleset_fingerprint=ruleset_fingerprint,
        dynamic_rules_fingerprint=dynamic_rules_fingerprint,
    )
    # 兜底: 清理全局超时孤儿 running (精确 per-MR sweep 在 run_mr_chain 锁后已处理主路径).
    # 用时间阈值 (rq_worker_timeout + buffer) 兜底单命令/无锁场景, 不会误清刚启动的 run.
    try:
        get_store().sweep_orphaned_runs(threshold_seconds=config.rq_worker_timeout + 300)
    except Exception as e:
        logger.warning("sweep_orphaned_runs failed (non-fatal): {}", e)
    if command == "describe":
        from reviewagent.commands.describe import DescribeCommand, DescribeError
        CommandCls, ErrCls = DescribeCommand, DescribeError
    elif command == "improve":
        from reviewagent.commands.improve import ImproveCommand, ImproveError
        CommandCls, ErrCls = ImproveCommand, ImproveError
    else:
        raise NotImplementedError(f"command not yet implemented: {command}")

    logger.info("worker.run_{} project={} mr={}", command, project_id, mr_iid)
    try:
        return CommandCls(
            project_id=project_id,
            mr_iid=mr_iid,
            triggered_by=triggered_by,
            actor_username=actor_username,
        ).run()
    except ErrCls as e:
        logger.error(
            "worker.run_{} failed project={} mr={} err={}",
            command, project_id, mr_iid, e,
        )
        raise


def run_describe(**kw) -> dict[str, Any]:
    return _run_locked("describe", **kw)


def run_improve(**kw) -> dict[str, Any]:
    return _run_locked("improve", **kw)


# per-MR 锁的阻塞等待上限（秒）—— 与链式路径一致。
_CHAIN_LOCK_BLOCKING_TIMEOUT = 300


def _run_locked(command: str, **kw: Any) -> dict[str, Any]:
    """单命令入口（note 路径）：先取 per-MR 链锁，再执行命令.

    Why (N9): 链式路径 `run_mr_chain` 已经持 per-MR 锁再跑命令；但 note 路径
    (`/describe` / `/improve` 评论) 走 RQ 单命令入口 —— 原来**不取锁**。
    cooldown 只挡「入队」不挡「执行」，排队中的 note 任务会与链式任务**重叠跑**；
    两个 describe 并发执行时，「GitLab 标题」与「telemetry 标题」的
    **最后写入者可能不同**（一个写完 GitLab 还没回写 telemetry，另一个就插进来）
    → telemetry 与 GitLab 的 MR 标题**永久漂移**（E2E `mr_activity` 审计报红、
    dashboard 显示旧标题）。

    锁与链式路径是**同一把**（per-MR）→ 链式路径必须继续直接调 `_run_command`；
    这把锁**不可重入**，再取一次会自锁。

    拿不到锁 → 拒绝执行（绝不能「裸跑」退回并发写的老路）。
    """
    project_id = kw["project_id"]
    mr_iid = kw["mr_iid"]
    lock = locks.get_lock(project_id, mr_iid)
    if not lock.acquire(blocking=True, blocking_timeout=_CHAIN_LOCK_BLOCKING_TIMEOUT):
        logger.warning(
            "cmd.lock_timeout command={} project={} mr={} — 拿不到 per-MR 锁, 放弃本次执行",
            command, project_id, mr_iid,
        )
        _publish_status_non_fatal(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=[_failed_entry(command, RuntimeError("per-MR lock timeout"))],
        )
        raise RuntimeError(
            f"per-MR lock timeout: command={command} project={project_id} mr={mr_iid}"
        )
    try:
        result = _run_command(command, **kw)
        _publish_status_non_fatal(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=[_status_entry(command, result)],
        )
        return result
    except Exception as exc:
        _publish_status_non_fatal(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=[_failed_entry(command, exc)],
        )
        raise
    finally:
        try:
            lock.release()
        except Exception as e:
            logger.warning(
                "cmd.lock_release failed command={} project={} mr={} err={}",
                command, project_id, mr_iid, e,
            )


def run_suggestion_action(
    *,
    action: str,
    project_id: int,
    mr_iid: int,
    suggestion_note_id: str,
    actor_username: str,
    reason: str,
    file_path: str = "",
    target_line: int = 0,
    policy: Any = None,
    profile: str = "",
    profile_fingerprint: str = "",
    config_fingerprint: str = "",
    ruleset_fingerprint: str = "",
    dynamic_rules_fingerprint: str = "",
) -> dict[str, Any]:
    """处理 /adopt 或 /dismiss — 不调用 opencode, 直接 resolve discussion + record telemetry.

    file_path / target_line 透传给 process_*, 让其在 note_id 查不到时降级到
    file:line 兜底 (Fix C). `policy`（可选）仅透传给 /adopt 的采纳判定
    （多语言关键字注入），/dismiss 不消费关键字.

    运行指纹校验必须最先执行（先于任何 store / GitLab 副作用）：入队与执行
    环境的 profile / 规则 / 配置不一致时 job 直接失败，不做半截动作.
    """
    _verify_job_manifest(
        profile=profile,
        profile_fingerprint=profile_fingerprint,
        config_fingerprint=config_fingerprint,
        ruleset_fingerprint=ruleset_fingerprint,
        dynamic_rules_fingerprint=dynamic_rules_fingerprint,
    )
    from reviewagent.commands.suggestion_actions import process_adopt, process_dismiss
    logger.info(
        "worker.run_suggestion_action action={} project={} mr={} discussion={} actor={} file={} line={}",
        action, project_id, mr_iid, suggestion_note_id, actor_username,
        file_path or "-", target_line or 0,
    )
    if action == "adopt":
        return process_adopt(
            project_id=project_id,
            mr_iid=mr_iid,
            suggestion_note_id=suggestion_note_id,
            actor_username=actor_username,
            reason=reason,
            file_path=file_path,
            target_line=target_line,
            policy=policy,
        )
    elif action == "dismiss":
        return process_dismiss(
            project_id=project_id,
            mr_iid=mr_iid,
            suggestion_note_id=suggestion_note_id,
            actor_username=actor_username,
            reason=reason,
            file_path=file_path,
            target_line=target_line,
        )
    else:
        raise NotImplementedError(f"unsupported action: {action}")


def _improve_deadline_resume_needed(results: list[dict[str, Any]]) -> bool:
    """chain 结果里 improve 因时间上限被截断且有已完成分片 → 需要续跑."""
    for item in results:
        if item.get("command") != "improve":
            continue
        res = item.get("result")
        if not isinstance(res, dict):
            continue
        if res.get("status") == "success" and res.get("review_deadline_hit"):
            info = res.get("review_deadline_info") or {}
            if int(info.get("completed") or 0) > 0:
                return True
    return False


def _maybe_enqueue_resume_after_deadline(
    *,
    results: list[dict[str, Any]],
    project_id: int,
    mr_iid: int,
    triggered_by: str,
    actor_username: str,
    resume_round: int,
) -> str | None:
    if not _improve_deadline_resume_needed(results):
        return None
    max_rounds = int(getattr(config, "review_max_rounds", 2) or 2)
    total_rounds = resume_round + 1  # 含首轮: resume_round=0 即第 1 轮
    if total_rounds >= max_rounds:
        logger.info(
            "chain.resume_limit_reached project={} mr={} round={} max={}",
            project_id, mr_iid, total_rounds, max_rounds,
        )
        return None
    next_round = resume_round + 1  # 下一轮在 run_mr_chain 中的 resume_round 值
    job_ids = enqueue_mr_chain(
        commands=("improve",),
        project_id=project_id,
        mr_iid=mr_iid,
        triggered_by=triggered_by,
        actor_username=actor_username,
        resume_round=next_round,
        bypass_dedup=True,
    )
    job_id = job_ids[0] if job_ids else None
    logger.info(
        "chain.resume_enqueued project={} mr={} round={}/{} job={}",
        project_id, mr_iid, next_round + 1, max_rounds, job_id,
    )
    return job_id


def run_mr_chain(
    *,
    commands: list[str],
    project_id: int,
    mr_iid: int,
    triggered_by: str,
    actor_username: str,
    resume_round: int = 0,
    profile: str = "",
    profile_fingerprint: str = "",
    config_fingerprint: str = "",
    ruleset_fingerprint: str = "",
    dynamic_rules_fingerprint: str = "",
) -> list[dict[str, Any]]:
    """执行命令链 — 多命令并行 (describe + improve 无数据依赖), 单命令直接跑.

    并行安全性:
    - describe 写 title+description, improve 写 suggestions+comment, 互不干扰
    - 每个命令独立创建 GitLabClient / LLMResult, 无共享状态
    - telemetry store 用 check_same_thread=False + 每次新建连接, 线程安全
    - chain lock 仍持有整个期间, 防止同 MR 的其他 chain job 并发

    失败语义:
    - 指纹错配是 job 级失败: 在取锁 / store sweep 之前抛 `RuntimeError`（fail
      fast，且不保留重试）——不做任何锁或 store 副作用。
    - 命令执行失败仍是 per-command 的: 某命令失败不影响其他命令执行.
    返回: 每个命令的执行结果列表 (按原始命令顺序).

    并发保护: 同 MR 的多个 chain job (来自多次 Apply / push) 共享一把 Redis
    锁, 强制串行执行. 避免:
      - V{N} 版本号 race condition (基于 runs 计数, 并发读会跳号或重复)
      - inline_posted / summary placeholder 互相覆盖 (都发到 GitLab 同一 MR 评论)
      - dedup_at_line 读到中间态 head_sha (前一个 chain 还没 finish_run, 但已
        emit_run_started; 后一个 chain 算 V{N} 时把前一个当已完成)
    """
    # 阻塞锁: 等到拿到锁才执行. blocking_timeout=300 (5 分钟) 兜底防 worker 卡死.
    # 不同 MR 并行: 锁 key 包含 project_id + mr_iid, 互不阻塞.
    # redis-py 8.x 签名: acquire(blocking=True, blocking_timeout=...)
    manifest_kwargs = dict(
        profile=profile,
        profile_fingerprint=profile_fingerprint,
        config_fingerprint=config_fingerprint,
        ruleset_fingerprint=ruleset_fingerprint,
        dynamic_rules_fingerprint=dynamic_rules_fingerprint,
    )
    # 链入口先校验指纹（先于取锁 / 孤儿清理）：错配时不做任何锁或 store 副作用。
    # `_run_command` 内部仍会再校验一次（防御纵深：直接调用路径同样受保护）。
    try:
        _verify_job_manifest(**manifest_kwargs)
    except Exception as exc:
        _publish_status_non_fatal(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=[_failed_entry("chain", exc)],
        )
        raise
    lock = locks.get_lock(project_id, mr_iid)
    if not lock.acquire(blocking=True, blocking_timeout=_CHAIN_LOCK_BLOCKING_TIMEOUT):
        logger.warning(
            "chain.lock_timeout project={} mr={} — 释放锁失败/超时, 放弃本次 chain",
            project_id, mr_iid,
        )
        # ⚠️ 2026-12-14 (MR 1319): 只收尾**本 job 自己**的 run 记录.
        #    等锁超时的 chain 在拿锁前没有 run 记录, 旧实现按"最新 running"标记
        #    实际踩的是持锁链正在跑的记录 → 看板假 skipped. 现按 job_id 精确归属;
        #    直调 (无 rq 上下文) 时 job_id=None, 该函数不做任何标记.
        try:
            _job = get_current_job()
            get_store().mark_lock_timeout_runs_for_mr(
                project_id=project_id, mr_iid=mr_iid,
                wait_seconds=_CHAIN_LOCK_BLOCKING_TIMEOUT,
                job_id=_job.id if _job else None,
            )
        except Exception as e:  # noqa: BLE001 - 标记失败不能挡住返回
            logger.warning("mark_lock_timeout_runs_for_mr failed (non-fatal): {}", e)
        _publish_status_non_fatal(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=[_failed_entry("chain", RuntimeError("lock_timeout"))],
        )
        return [{"command": "lock", "status": "failed", "error": "lock_timeout"}]
    resume_results: list[dict[str, Any]] = []
    try:
        # 进程外根治假 running: 拿到 per-MR 链锁 ⇒ 此刻该 MR 绝无存活 chain,
        # 任何遗留 running 都是上次 work-horse 被强杀的孤儿, 精确清掉 (无时间阈值误判).
        try:
            get_store().sweep_orphaned_runs_for_mr(project_id=project_id, mr_iid=mr_iid)
        except Exception as e:
            logger.warning("sweep_orphaned_runs_for_mr failed (non-fatal): {}", e)

        parallel = len(commands) > 1
        logger.info(
            "chain.lock_acquired project={} mr={} commands={} mode={}",
            project_id, mr_iid, list(commands),
            "parallel" if parallel else "serial",
        )

        if not parallel:
            # 单命令 — 直接执行
            cmd = commands[0]
            try:
                result = _run_command(
                    cmd,
                    project_id=project_id,
                    mr_iid=mr_iid,
                    triggered_by=triggered_by,
                    actor_username=actor_username,
                    **manifest_kwargs,
                )
                _publish_status_non_fatal(
                    project_id=project_id,
                    mr_iid=mr_iid,
                    entries=[_status_entry(cmd, result)],
                )
                resume_results = [{"command": cmd, "status": "success", "result": result}]
                return resume_results
            except Exception as e:
                logger.error(
                    "chain.run_{} failed project={} mr={} err={}",
                    cmd, project_id, mr_iid, e,
                )
                _publish_status_non_fatal(
                    project_id=project_id,
                    mr_iid=mr_iid,
                    entries=[_failed_entry(cmd, e)],
                )
                return [{"command": cmd, "status": "failed", "error": str(e)}]

        # 多命令 — 并行执行 (describe + improve 无数据依赖, 可同时跑)
        from concurrent.futures import ThreadPoolExecutor, as_completed

        results_map: dict[str, dict[str, Any]] = {}
        status_entries_map: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=len(commands)) as pool:
            futures = {
                pool.submit(
                    _run_command, cmd,
                    project_id=project_id,
                    mr_iid=mr_iid,
                    triggered_by=triggered_by,
                    actor_username=actor_username,
                    **manifest_kwargs,
                ): cmd
                for cmd in commands
            }
            for future in as_completed(futures):
                cmd = futures[future]
                try:
                    result = future.result()
                    results_map[cmd] = {
                        "command": cmd, "status": "success", "result": result,
                    }
                    status_entries_map[cmd] = _status_entry(cmd, result)
                except Exception as e:
                    logger.error(
                        "chain.run_{} failed project={} mr={} err={}",
                        cmd, project_id, mr_iid, e,
                    )
                    results_map[cmd] = {
                        "command": cmd, "status": "failed", "error": str(e),
                    }
                    status_entries_map[cmd] = _failed_entry(cmd, e)

        # 按原始命令顺序返回
        ordered_results = [results_map[cmd] for cmd in commands]
        _publish_status_non_fatal(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=[status_entries_map[cmd] for cmd in commands],
        )
        resume_results = ordered_results
        return ordered_results
    except Exception as exc:
        _publish_status_non_fatal(
            project_id=project_id,
            mr_iid=mr_iid,
            entries=[_failed_entry("chain", exc)],
        )
        raise
    finally:
        try:
            lock.release()
        except Exception as e:
            logger.warning("chain.lock_release failed project={} mr={} err={}",
                           project_id, mr_iid, e)
        if resume_results:
            try:
                _maybe_enqueue_resume_after_deadline(
                    results=resume_results,
                    project_id=project_id,
                    mr_iid=mr_iid,
                    triggered_by=triggered_by,
                    actor_username=actor_username,
                    resume_round=resume_round,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "chain.resume_enqueue_failed (non-fatal) project={} mr={} err={}",
                    project_id, mr_iid, e,
                )
