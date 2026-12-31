"""委派子 run（P1-1.1, 2026-10-25）。

**为什么委派不是"再开一个自由 agent"**：
自由 agent 会自己挑工具、自己定口径，父 run 拿到一堆无法归因的结论。
这里的 `delegate()` 走**同一条管线、同一套口径**，只换配方与问题，
子 run 带 `parent_run_id`、有**独立预算**，父 run 只汇总证据与缺口。

三条硬约束（写死在实现里，不靠调用方自觉）：
1. **不新增 chat 工具** —— 委派是内部能力，不是模型可选动作（注册表 77 是钉子）；
2. **子 run 预算独立** —— 子 run 的工具调用不扣父 run 的预算，否则一次委派就能把父吃穿；
3. **失败不自动重跑** —— 重跑会烧额度，而且用户可能已经看到半截答案（与 Durable Run 一致）。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Callable, Iterable
from src.core.timezone import db_now_naive

# 子 run 默认预算（工具调用次数）。比父 run 小：子任务范围窄，给太多等于鼓励它乱翻。
DEFAULT_CHILD_BUDGET = 6
logger = logging.getLogger(__name__)


def _new_run_id() -> str:
    return str(uuid.uuid4())


_FAILED = "子任务未能完成，请稍后重试"
_NO_EXECUTOR = "没有可用的执行体，子任务未执行"
_NO_DATA = "本项没有取得有效证据"
_PARTIAL_DATA = "本项部分证据未取得"
_NO_QUOTE = "本项缺少行情，请新建诊断刷新快照"
_PENDING = {"queued", "running", "paused"}


def _safe_error(msg: Any) -> str:
    """旧记录可能包含上游异常、请求标识等，展示时也只允许固定文案。"""
    return msg if msg in ("上游超时", _NO_EXECUTOR, _NO_DATA, _PARTIAL_DATA, _NO_QUOTE) else _FAILED


def queue_child(db, *, parent_run_id: str, user_id: str | None, recipe_id: str | None, question: str,
                fact_pack_id: str | None = None, dispatch_reason: str | None = None) -> str:
    """只加入当前事务。工作台在父任务/版本更新的同一事务中登记全部子任务。"""
    from src.db.models import CopilotRun

    run_id = _new_run_id()
    db.add(CopilotRun(
        run_id=run_id, user_id=user_id, recipe=recipe_id, question=(question or "")[:500],
        status="queued", tool_calls=0, parent_run_id=parent_run_id,
        fact_pack_id=fact_pack_id, dispatch_reason=dispatch_reason, created_at=db_now_naive(),
    ))
    return run_id


def create_child_run(db, *, parent_run_id: str, user_id: str | None, recipe_id: str, question: str,
                     budget: int | None = None, fact_pack_id: str | None = None,
                     dispatch_reason: str | None = None) -> dict:
    from src.db.models import CopilotRun

    if not db.query(CopilotRun.id).filter(
        CopilotRun.run_id == parent_run_id, CopilotRun.user_id == user_id,
    ).first():
        raise ValueError("父任务不存在")
    run_id = queue_child(db, parent_run_id=parent_run_id, user_id=user_id, recipe_id=recipe_id,
                         question=question, fact_pack_id=fact_pack_id, dispatch_reason=dispatch_reason)
    db.commit()
    return {"run_id": run_id, "recipe_id": recipe_id, "budget": _budget(budget), "status": "queued"}


def _budget(value: int | None) -> int:
    return DEFAULT_CHILD_BUDGET if value is None else max(1, int(value))


def delegate(
    db, *, parent_run_id: str, user_id: str | None, recipe_id: str, question: str,
    executor: Callable[..., Any] | None = None, budget: int | None = None,
    fact_pack: dict | None = None, dispatch_reason: str | None = None,
    child_id: str | None = None,
) -> dict:
    """只领取当前用户排队中的子任务。执行体必须接收已绑定的快照。"""
    from src.core.fact_pack import freeze_pack
    from src.db.models import CopilotRun

    pack_id = (fact_pack or {}).get("pack_id")
    if child_id is None:
        child_id = create_child_run(
            db, parent_run_id=parent_run_id, user_id=user_id, recipe_id=recipe_id,
            question=question, budget=budget, dispatch_reason=dispatch_reason,
        )["run_id"]
    scope = db.query(CopilotRun).filter(
        CopilotRun.run_id == child_id, CopilotRun.parent_run_id == parent_run_id,
        CopilotRun.user_id == user_id,
    )
    claimed = scope.filter(CopilotRun.status == "queued").update({
        CopilotRun.status: "running", CopilotRun.heartbeat_at: db_now_naive(),
        CopilotRun.fact_pack_id: pack_id, CopilotRun.dispatch_reason: dispatch_reason,
    }, synchronize_session=False)
    db.commit()
    if not claimed:
        raise ValueError("子任务不可执行")

    result = {}
    error = None
    try:
        if executor is None:
            error = _NO_EXECUTOR
        else:
            args = dict(run_id=child_id, recipe_id=recipe_id, question=question, budget=_budget(budget))
            if fact_pack is not None:
                args["fact_pack"] = freeze_pack(fact_pack)
            result = executor(**args)
            if not isinstance(result, dict) or not result:
                result, error = {}, _FAILED
            elif result.get("error") or result.get("status", "ok") not in {"ok", "succeeded"}:
                error = _safe_error(result.get("error"))
    except Exception as exc:
        logger.warning("子任务执行失败 %s (%s)", child_id, type(exc).__name__)
        error = _safe_error(str(exc))

    # 模型调用会在独立连接上写入轨迹。失败/取消/降级状态绝不能被外层成功覆盖。
    row = scope.populate_existing().first()
    if row is None:
        raise ValueError("子任务不存在")
    if row.status not in {"ok", "running", "succeeded"}:
        error = error or _safe_error(row.error)
    status = "cancelled" if row.status == "cancelled" else ("failed" if error else "ok")
    calls = int(result.get("tool_calls") or row.tool_calls or 0)
    elapsed = int(result.get("elapsed_ms") or row.elapsed_ms or 0)
    changed = scope.filter(CopilotRun.status == row.status).update({
        CopilotRun.status: status, CopilotRun.error: error,
        CopilotRun.tool_calls: calls, CopilotRun.elapsed_ms: elapsed or None,
        CopilotRun.finished_at: db_now_naive(),
    }, synchronize_session=False)
    db.commit()
    if not changed:
        raise ValueError("任务状态已变更")
    return {"run_id": child_id, "recipe_id": recipe_id, "status": status, "budget": _budget(budget),
            "tool_calls": calls, "elapsed_ms": elapsed, "error": error}


def _children(db, parent: Any) -> list[dict]:
    from src.db.models import CopilotRun

    state = parent.parallel_state or {}
    scope = db.query(CopilotRun).filter(
        CopilotRun.parent_run_id == parent.run_id, CopilotRun.user_id == parent.user_id,
    )
    # 当前版本只展示每个位置最近的尝试；旧失败仍可按轨迹审计。
    if state:
        ids = state.get("ids") or []
        by_id = {r.run_id: r for r in scope.filter(CopilotRun.run_id.in_(ids)).all()}
        rows = [by_id[i] for i in ids if i in by_id]
    else:
        rows = scope.order_by(CopilotRun.id.asc()).all()
    pack = state.get("pack") or {}
    children = []
    for row in rows:
        status = row.status
        if status in _PENDING and parent.status in ("failed", "partial", "cancelled"):
            status = "failed"
        error = None if status == "ok" or status in _PENDING else _safe_error(row.error)
        children.append({
            "run_id": row.run_id, "recipe_id": row.recipe, "status": status,
            "tool_calls": row.tool_calls, "elapsed_ms": row.elapsed_ms,
            "error": error, "question": (row.question or "")[:120],
            "fact_pack_id": row.fact_pack_id, "dispatch_reason": row.dispatch_reason,
            "as_of": pack.get("as_of") if row.fact_pack_id and row.fact_pack_id == pack.get("pack_id") else None,
            "conversation_id": row.conversation_id, "retryable": False,
        })
    return children


def children_of(db, parent_run_id: str) -> list[dict]:
    from src.db.models import CopilotRun

    parent = db.query(CopilotRun).filter(CopilotRun.run_id == parent_run_id).first()
    return _children(db, parent) if parent else []


def aggregate(db, parent_run_id: str, *, parent=None) -> dict:
    """按当前父任务声明的快照、预期标的、子版本及实际绑定交叉核对。"""
    from src.core.fact_pack import valid_snapshot
    from src.db.models import CopilotRun

    if parent is None:
        parent = db.query(CopilotRun).filter(CopilotRun.run_id == parent_run_id).first()
    kids = _children(db, parent) if parent else []
    state = (parent.parallel_state if parent else None) or {}
    pack = state.get("pack") or {}
    expected = set(state.get("symbols") or [])
    missing = sorted(set(pack.get("missing") or []) | (expected - set(pack.get("symbols") or {})))
    pack_id = parent.fact_pack_id if parent else None
    same = bool(kids and pack_id and pack_id == pack.get("pack_id") and valid_snapshot(pack)
                and pack.get("coverage_ok") and not missing and expected
                and len(kids) == len(state.get("items") or [])
                and all(k["fact_pack_id"] == pack_id for k in kids))
    ok = [k for k in kids if k["status"] == "ok"]
    pending = sum(k["status"] in _PENDING for k in kids)
    gaps = [f"{k['recipe_id'] or '子任务'} 未完成：{k['error'] or '执行中'}"
            for k in kids if k["status"] != "ok"]
    if missing:
        gaps.append("缺少快照行情：" + "、".join(missing))
    elif expected and not same and not pending:
        gaps.append("无法验证全部子任务共用完整快照")
    return {
        "available": bool(kids), "reason": "" if kids else "这轮没有委派子任务",
        "children": kids, "count": len(kids), "ok": len(ok),
        "tool_calls": sum(int(k.get("tool_calls") or 0) for k in kids),
        "failed": len(kids) - len(ok) - pending, "pending": pending, "gaps": gaps,
        "fact_pack_id": pack_id, "as_of": pack.get("as_of"), "missing": missing,
        "all_same_as_of": same,
    }


def delegate_many(
    db, *, parent_run_id: str, user_id: str | None, tasks: Iterable[tuple[str, str]],
    executor: Callable[..., Any] | None = None, budget: int | None = None,
    fact_pack: dict | None = None, child_ids: list[str] | None = None,
) -> dict:
    """按任务顺序串行委派，避免跨线程共享 session 和上游限流。"""
    out = []
    for i, (recipe_id, question) in enumerate(tasks):
        dispatch_reason = f"recipe:{recipe_id}" if recipe_id else None
        try:
            from src.harness.routing import route_for_request
            route = route_for_request(question)
            dispatch_reason = getattr(route, "reason", None) or dispatch_reason
        except Exception:
            logger.debug("未能预判子任务路由", exc_info=True)
        out.append(delegate(
            db, parent_run_id=parent_run_id, user_id=user_id,
            recipe_id=recipe_id, question=question, executor=executor, budget=budget,
            fact_pack=fact_pack, dispatch_reason=dispatch_reason,
            child_id=child_ids[i] if child_ids is not None else None,
        ))
    return {"children": out, "summary": aggregate(db, parent_run_id)}
