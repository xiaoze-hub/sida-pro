"""数智参谋 Durable Run 运行时（P0-0.1，2026-10-25）。

**要解决的真问题**：`copilot_runs` 只有 `status`，没有心跳。进程重启 / 容器发布 /
worker 崩溃后，库里会留下永久 `running` 的"幽灵运行"——用户看到"正在分析"卡在那，
既不会失败也不会重试，也没人去收尸。

**状态机（兼容历史词汇，不重命名）**：
```
queued ──start──> running ──ok/degraded──> 终态
                     │  └──error/timeout/cancelled──> 终态
                     └──pause──> paused ──resume──> running
```
历史数据里 `status` 实际写的是 `ok / degraded / error`（见 `trace._infer_status`），
计划书里写的是 `succeeded / failed`。**两者都算终态，都认**，不迁移存量数据 ——
改词汇的代价是历史轨迹全部变成未知状态，收益为零。

**接管判据**：仅对启用心跳的任务，`heartbeat_at` 超过 120s 未更新视为中断；
没有心跳的前台和历史记录不能据此判断。

**为什么不自动重跑**：重跑会消耗额度、且用户可能已经看到半截答案。
这里只把状态改成 `failed` 并写明"可重试"，**重试由用户点**（幂等入口在
`POST /history/{id}/retry` 的同一套语义里）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, or_
from typing import Iterable
from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

# ── 状态词汇 ─────────────────────────────────────────────────────────────
QUEUED = "queued"
RUNNING = "running"
PAUSED = "paused"

#: 终态（含历史词汇 ok/degraded/error —— 不改存量数据，两种都认）
TERMINAL_STATES: frozenset[str] = frozenset(
    {"ok", "partial", "degraded", "error", "succeeded", "failed", "cancelled"}
)

#: 活跃态（需要心跳、可能被接管）
ACTIVE_STATES: frozenset[str] = frozenset({QUEUED, RUNNING, PAUSED})

#: 合法迁移；不在表里的一律拒绝（防止 ok→running 这种把结果改回去的操作）
TRANSITIONS: dict[str, frozenset[str]] = {
    QUEUED: frozenset({RUNNING, "failed", "cancelled"}),
    RUNNING: frozenset({PAUSED, "ok", "partial", "degraded", "error", "succeeded", "failed", "cancelled"}),
    PAUSED: frozenset({RUNNING, "failed", "cancelled"}),
}

#: 心跳间隔与接管阈值（秒）
HEARTBEAT_INTERVAL_S = 30
STALE_AFTER_S = 120
#: 从未有过心跳的 queued 行的接管阈值（秒）：排队等并发位是正常的，给足宽限
QUEUED_STALE_AFTER_S = 900


def is_terminal(status: str | None) -> bool:
    return (status or "") in TERMINAL_STATES


def is_active(status: str | None) -> bool:
    return (status or "") in ACTIVE_STATES


def can_transition(src: str | None, dst: str) -> bool:
    """状态机校验。终态不可再变（除了幂等写同一个终态）。"""
    if not src:
        return dst in (QUEUED, RUNNING)
    if src == dst:
        return True
    if is_terminal(src):
        return False
    return dst in TRANSITIONS.get(src, frozenset())


def stale_cutoff(now: datetime | None = None, *, stale_after_s: int = STALE_AFTER_S) -> datetime:
    return (now or db_now_naive()) - timedelta(seconds=stale_after_s)


def takeover_error(now: datetime | None = None) -> str:
    """接管时写进 `error` 的说明 —— 用户要能看懂发生了什么。"""
    return (
        f"运行中断：心跳超过 {STALE_AFTER_S}s 未更新（进程重启或任务被终止）。"
        "结果不完整，可点「重试」重新执行。"
    )


def parallel_terminal_status(ok: int, total: int) -> str:
    if not ok:
        return "failed"
    return "ok" if ok == total else "partial"


def _reap_parallel_children(db, parent, now: datetime | None) -> list[str]:
    """父任务已由本事务接管。保留已完成项，立即释放尚未取得首个心跳的排队项。"""
    from src.db.models import CopilotRun

    ids = (parent.parallel_state or {}).get("ids") or []
    children = db.query(CopilotRun).filter(
        CopilotRun.parent_run_id == parent.run_id, CopilotRun.user_id == parent.user_id,
        CopilotRun.run_id.in_(ids),
    )
    pending = children.filter(CopilotRun.status.in_(tuple(ACTIVE_STATES)))
    interrupted = [child.run_id for child in pending.with_for_update().all()]
    if interrupted:
        pending.update({
            CopilotRun.status: "failed", CopilotRun.error: takeover_error(now),
            CopilotRun.finished_at: now or db_now_naive(),
        }, synchronize_session=False)
    status = parallel_terminal_status(children.filter(CopilotRun.status == "ok").count(), len(ids))
    if status != "failed":
        db.query(CopilotRun).filter(
            CopilotRun.run_id == parent.run_id, CopilotRun.user_id == parent.user_id,
            CopilotRun.parallel_revision == parent.parallel_revision, CopilotRun.status == "failed",
        ).update({
            CopilotRun.status: status, CopilotRun.error: None if status == "ok" else takeover_error(now),
        }, synchronize_session=False)
    return interrupted


def reap_stale_runs(
    db,
    *,
    now: datetime | None = None,
    stale_after_s: int = STALE_AFTER_S,
    queued_stale_after_s: int = QUEUED_STALE_AFTER_S,
    dry_run: bool = False,
) -> list[str]:
    """接管心跳超时的活跃 run，返回接管列表。并行父任务按已完成子项结算。

    **为什么按心跳而不是按进程**：多 worker 部署时，"这个进程还活着"不代表
    "它负责的那个 run 还在跑"。心跳是 run 级的事实。

    无心跳的前台流式请求和历史记录无法区分：它们不参与自动接管。
    唯一的例外是**从未有过心跳的 queued 行**：提交后到真正入槽之间进程被杀，
    `heartbeat_at` 永远是 NULL，只按心跳判会把它当成活口永久占用并发配额。
    这类行按 `created_at` 超时接管（阈值远大于心跳阈值，避免误杀排队中的任务）。
    更新时再次按同一条件校验，防止读取候选后另一进程刚刷新心跳或完成时被误改。
    """
    from src.db.models import CopilotRun

    cutoff = stale_cutoff(now, stale_after_s=stale_after_s)
    # 「入槽前就崩」的 queued 行从来没有心跳：不能只靠 heartbeat_at 判活口，
    # 否则它们永久 queued、被并发上限算作占用，用户之后每次提交都 429。
    # 用 created_at 兜底，并给一个远大于心跳阈值的宽限（排队等并发位是正常的）。
    queued_cutoff = (now or db_now_naive()) - timedelta(seconds=queued_stale_after_s)
    stale_filter = or_(
        and_(CopilotRun.heartbeat_at.is_not(None), CopilotRun.heartbeat_at < cutoff),
        and_(
            CopilotRun.heartbeat_at.is_(None),
            CopilotRun.status == QUEUED,
            CopilotRun.created_at < queued_cutoff,
        ),
    )
    rows: Iterable[CopilotRun] = (
        db.query(CopilotRun)
        .filter(CopilotRun.status.in_(tuple(ACTIVE_STATES)))
        .filter(stale_filter)
        .all()
    )

    reaped: list[str] = []
    for row in rows:
        if not can_transition(row.status, "failed"):
            continue
        if dry_run:
            reaped.append(row.run_id)
            continue
        count = (
            db.query(CopilotRun)
            .filter(CopilotRun.run_id == row.run_id, CopilotRun.status.in_(tuple(ACTIVE_STATES)))
            .filter(stale_filter)
            .update({
                CopilotRun.status: "failed",
                CopilotRun.error: takeover_error(now),
                CopilotRun.finished_at: now or db_now_naive(),
            }, synchronize_session=False)
        )
        if count:
            reaped.append(row.run_id)
            if getattr(row, "parallel_revision", None) and row.recipe == "parallel" and row.user_id:
                reaped.extend(_reap_parallel_children(db, row, now))

    if reaped and not dry_run:
        try:
            db.commit()
        except Exception:
            from src.core.db_safe import safe_rollback

            safe_rollback(db)
            raise
        logger.warning("[copilot_runtime] 接管 %d 个中断 run: %s", len(reaped), reaped[:10])
    return reaped


def reap_heartbeat_runs() -> None:
    """调度器调用：独立会话定期检查有心跳的后台运行。"""
    from src.db.session import SessionLocal

    db = SessionLocal()
    try:
        reap_stale_runs(db)
    except Exception:
        logger.warning("[copilot_runtime] 定期检查失败", exc_info=True)
    finally:
        db.close()


def heartbeat(db, run_id: str, *, now: datetime | None = None) -> bool:
    """刷新心跳。终端 run 不再刷（返回 False，不报错）。"""
    from src.db.models import CopilotRun

    row = db.query(CopilotRun).filter(CopilotRun.run_id == run_id).first()
    if row is None or is_terminal(row.status):
        return False
    row.heartbeat_at = now or db_now_naive()
    db.commit()
    return True
