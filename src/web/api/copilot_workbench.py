"""参谋工作台写入型接口（2026-10-25）。

为什么单开一个模块而不是塞进 `src/web/api/copilot.py`：后者承担只读视图，
且 `src/web/api/chat.py` 有 2310 行硬护栏——所有"新增长期逻辑"一律落新文件。

本模块当前只做一件事：**让用户选择参谋用哪个模型**。

为什么不是"只加个下拉就好"：`chat.py` 的 `SendMessageBody` 没有 model 字段，
改它需要动 chat.py（行数护栏挡住）。但 chat.py 组装客户端时走的是
`get_model_for_scene(db, "chat", user=user)`——所以只要把"用户选中"这一层
做在解析器里（`user_ai_prefs` 表），选择就自然生效，chat.py 一行不用改。

越权防线：只能在**该用户已获授权**的模型里选。解析时按 `users.permissions.model_access`
校验，deny_all 直接失效、granted 只认 model_ids 内的模型。用户选不了自己没权限的模型。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.web.api.auth import get_current_user
from src.web.api.copilot_jobs import run_user_scope_ok
from src.web.database import get_db
from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/copilot", tags=["copilot-workbench"])

# 参谋对话固定走 chat 场景（与 chat.py 的 get_model_for_scene(db, "chat", ...) 一致）
SCENE = "chat"


class ModelChoiceBody(BaseModel):
    # None = 清除选择，回到"跟随场景绑定"
    model_id: int | None = None


def _visible_models(db: Session, user: Any) -> list[dict]:
    """该用户可选/可见的模型清单（与解析器同一套授权口径）。

    这里不返回 api_key / base_url —— 前端只需要展示与选择，凭证不出后端。
    """
    from src.core.ai_client import _get_model_access  # noqa: PLC2701
    from src.db.models import AIModel, AIService

    access = _get_model_access(user) or {}
    mode = str(access.get("mode") or "inherit")
    if mode == "deny_all":
        return []

    q = db.query(AIModel)
    if mode == "granted":
        ids = [int(i) for i in (access.get("model_ids") or []) if str(i).isdigit()]
        if not ids:
            return []
        q = q.filter(AIModel.id.in_(ids))

    rows = q.order_by(AIModel.is_default.desc(), AIModel.id.asc()).all()
    svc_names = {
        s.id: s.name
        for s in db.query(AIService).filter(
            AIService.id.in_({r.service_id for r in rows if r.service_id})
        )
    }
    return [
        {
            "id": r.id,
            "model": r.model,
            "service": svc_names.get(r.service_id) or "--",
            "is_default": bool(r.is_default),
        }
        for r in rows
    ]


def _current_selection(db: Session, user: Any) -> dict:
    """当前生效的模型 + 来源（pref / scene / default）。

    `source` 必须如实说：用户看到"跟随场景绑定"就不能实际在用某个偏好模型。
    """
    from src.core.ai_client import get_model_for_scene, resolve_scene_model_with_source

    resolved = resolve_scene_model_with_source(db, SCENE, user=user)
    if resolved is not None:
        return resolved

    # 兜底：解析器未给出结构化结果时，至少把模型名报出去（不猜来源）
    model = get_model_for_scene(db, SCENE, user=user)
    if model is None:
        return {"source": "none", "model_id": None, "model": None, "service": None}
    if isinstance(model, dict):
        return {
            "source": "byok",
            "model_id": None,
            "model": model.get("model"),
            "service": model.get("name"),
        }
    return {
        "source": "scene",
        "model_id": getattr(model, "id", None),
        "model": getattr(model, "model", None),
        "service": None,
    }


@router.get("/model")
def get_copilot_model(
    db: Session = Depends(get_db),
    user: Any = Depends(get_current_user),
) -> dict:
    """参谋页模型选择器数据：当前生效模型 + 来源 + 可选清单。"""
    return {
        "scene": SCENE,
        "current": _current_selection(db, user),
        "models": _visible_models(db, user),
    }


@router.put("/model")
def set_copilot_model(
    body: ModelChoiceBody,
    db: Session = Depends(get_db),
    user: Any = Depends(get_current_user),
) -> dict:
    """设置/清除本人在 chat 场景的模型选择。

    - `model_id=None` → 清除偏好，回到跟随场景绑定
    - 不在可见清单内 → 403（越权，不落库）
    - demo/guest → 403（与解析器一致：零授权）
    """
    from src.core.ai_client import _get_model_access  # noqa: PLC2701
    from src.core.copilot_model_prefs import clear_pref, set_pref

    uid = getattr(user, "id", None)
    if uid is None:
        raise HTTPException(status_code=401, detail="未登录")

    username = getattr(user, "username", None)
    role = getattr(user, "role", None)
    if username == "demo" or role == "guest":
        raise HTTPException(status_code=403, detail="访客账户不能选择模型")

    if body.model_id is None:
        clear_pref(db, uid, SCENE)
        return {"ok": True, "current": _current_selection(db, user)}

    allowed = {m["id"] for m in _visible_models(db, user)}
    if body.model_id not in allowed:
        access = _get_model_access(user) or {}
        raise HTTPException(
            status_code=403,
            detail=f"模型 {body.model_id} 不在你可用的模型范围内"
            f"（授权模式 {access.get('mode') or 'inherit'}）",
        )

    try:
        set_pref(db, uid, SCENE, int(body.model_id))
    except Exception as exc:  # noqa: BLE001 —— 写库失败必须回滚, 否则会话脏
        from src.core.db_safe import safe_rollback

        safe_rollback(db)
        logger.warning("保存模型偏好失败: %s", exc)
        raise HTTPException(status_code=500, detail="保存模型选择失败") from exc

    return {"ok": True, "current": _current_selection(db, user)}


# ──────────────── 并行诊断（多子 run） ────────────────
# 一个提问 → N 个子 run，每个子 run 一条轨迹（G1 可回放），预算各自独立。
#
# ⚠️ 为什么不是"勾选配方": 配方路由在 chat.py 内自动完成（route_for_request 只收工具白名单，
# 不收配方 id），要强制指定就得改 chat.py（2310 行护栏挡住）。所以这里**不假装**能选配方：
# 用户给 N 个子问题，每个子 run 自动路由，面板如实显示各自**实际命中**了哪个配方。


class ParallelItem(BaseModel):
    question: str


class ParallelBody(BaseModel):
    items: list[ParallelItem]
    budget: int | None = Field(default=None, ge=1)
    request_id: str | None = None


class ParallelRetryBody(BaseModel):
    revision: int


MAX_PARALLEL_ITEMS = 4
_PARENT_ERRORS = {
    "partial": "部分子任务未完成",
    "failed": "本轮诊断未能完成",
    "cancelled": "任务已取消",
}


def _child_executor(user_id: str):
    """工作台和真实聊天入口之间的适配器，快照不得在此丢失。"""
    def _run(*, run_id: str, recipe_id: str, question: str, budget: int | None,
             fact_pack: dict | None = None) -> dict:
        import asyncio
        import time

        from src.db.models import CopilotRun
        from src.db.session import SessionLocal
        from src.web.api import copilot_jobs
        from src.harness.context import CHILD_TOOL_LIMIT

        started = time.monotonic()
        token = CHILD_TOOL_LIMIT.set(budget)
        try:
            cid = asyncio.run(asyncio.wait_for(
                copilot_jobs.run_copilot_question(
                    user_id=user_id, conversation_id=None, question=question, run_id=run_id,
                    fact_pack=fact_pack,
                ),
                timeout=copilot_jobs.RUN_TIMEOUT_S,
            ))
        finally:
            CHILD_TOOL_LIMIT.reset(token)
        with SessionLocal() as db:
            row = db.query(CopilotRun).filter(
                CopilotRun.run_id == run_id, CopilotRun.user_id == user_id,
            ).one_or_none()
            if not row or not cid or row.status not in ("ok", "running", "succeeded"):
                return {"error": "子任务未能完成"}
            return {"tool_calls": int(row.tool_calls or 0),
                    "elapsed_ms": int((time.monotonic() - started) * 1000)}

    return _run


def _parent_query(db: Session, uid: str, run_id: str):
    from sqlalchemy.orm import undefer
    from src.db.models import CopilotRun

    return db.query(CopilotRun).options(undefer(CopilotRun.parallel_state)).filter(
        CopilotRun.run_id == run_id, CopilotRun.user_id == uid,
        CopilotRun.recipe == "parallel", CopilotRun.parent_run_id.is_(None),
    )


def _lock_submission(db: Session, uid: str) -> None:
    """串行化同一用户的配额检查与登记，跨 worker 不能靠内存锁。"""
    from src.db.models import CopilotRun, User

    if db.get_bind().dialect.name == "sqlite":
        # SQLite 忽略 FOR UPDATE。用不命中任何行的写语句取得写锁。
        db.query(CopilotRun).filter(
            CopilotRun.user_id == uid, CopilotRun.run_id.is_(None),
        ).update({CopilotRun.status: CopilotRun.status}, synchronize_session=False)
    else:
        db.query(User.id).filter(User.id == uid).with_for_update().one()


def _receipt(row: Any, *, body: ParallelBody | None = None, items: list[str] | None = None) -> dict:
    state = row.parallel_state or {}
    if body and (state.get("items") != items or state.get("budget") != body.budget):
        raise HTTPException(409, "本次提交标识已经用于其他问题")
    return {"run_id": row.run_id, "status": row.status, "count": len(state.get("items", []))}


def _register(db: Session, uid: str, parent_id: str, question: str) -> str:
    from src.core.delegate import queue_child

    return queue_child(db, parent_run_id=parent_id, user_id=uid, recipe_id=None, question=question)


@router.post("/parallel")
async def submit_parallel(
    body: ParallelBody,
    user: Any = Depends(get_current_user),
) -> dict:
    """同一用户、同一提交标识只创建一次父任务和子任务，独立提交用新标识。"""
    import uuid

    from sqlalchemy.exc import IntegrityError
    from src.core import copilot_quota as quota
    from src.db.models import CopilotRun
    from src.db.session import SessionLocal

    items = [i.question.strip() for i in body.items if i.question.strip()]
    if not items:
        raise HTTPException(400, "至少要一个子问题")
    if len(items) > MAX_PARALLEL_ITEMS:
        raise HTTPException(400, f"最多 {MAX_PARALLEL_ITEMS} 个子问题（当前 {len(items)} 个）")
    uid = str(getattr(user, "id", "") or "")
    if not uid:
        raise HTTPException(401, "未登录")
    key = (body.request_id or "").strip()
    if body.request_id is not None and not (1 <= len(key) <= 128):
        raise HTTPException(400, "提交标识无效")
    parent_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"sida/parallel/{uid}/{key}") if key else uuid.uuid4())
    with SessionLocal() as db:
        _lock_submission(db, uid)
        query = _parent_query(db, uid, parent_id)
        if key and (prior := query.first()):
            return _receipt(prior, body=body, items=items)
        try:
            quota.enforce_run_concurrency(db, user)
            ids = [_register(db, uid, parent_id, q) for q in items]
            db.add(CopilotRun(
                run_id=parent_id, user_id=uid, recipe="parallel", status="queued",
                question=f"并行诊断 · {len(items)} 个子任务", tool_calls=0,
                parallel_revision=1, parallel_state={"items": items, "ids": ids, "budget": body.budget},
            ))
            db.commit()
        except (IntegrityError, HTTPException) as exc:
            db.rollback()
            # 唯一键是最终仲裁；并发重放可能先遇到并发配额。
            if key and (prior := query.first()):
                return _receipt(prior, body=body, items=items)
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(409, "任务创建冲突，请重新提交") from exc
    _dispatch(uid, parent_id, 1)
    return {"run_id": parent_id, "status": "queued", "count": len(items)}


def _dispatch(uid: str, parent_id: str, revision: int) -> None:
    import asyncio

    asyncio.get_running_loop().run_in_executor(None, _run_parallel, uid, parent_id, revision)


def _heartbeat(stop: Any, uid: str, parent_id: str, revision: int, ids: list[str]) -> None:
    from src.core.copilot_runtime import HEARTBEAT_INTERVAL_S
    from src.db.models import CopilotRun
    from src.db.session import SessionLocal

    while not stop.wait(HEARTBEAT_INTERVAL_S):
        try:
            with SessionLocal() as db:
                now = db_now_naive()
                active = _parent_query(db, uid, parent_id).filter(
                    CopilotRun.parallel_revision == revision, CopilotRun.status == "running",
                ).update({CopilotRun.heartbeat_at: now}, synchronize_session=False)
                if not active:
                    return
                db.query(CopilotRun).filter(
                    CopilotRun.user_id == uid, CopilotRun.parent_run_id == parent_id,
                    CopilotRun.run_id.in_(ids), CopilotRun.status.in_(("queued", "running")),
                ).update({CopilotRun.heartbeat_at: now}, synchronize_session=False)
                db.commit()
        except Exception:
            logger.warning("更新并行诊断心跳失败", exc_info=True)


def _run_parallel(uid: str, parent_id: str, revision: int) -> None:
    import threading

    from src.core.copilot_runtime import parallel_terminal_status
    from src.core.delegate import delegate_many
    from src.core.fact_pack import build_pack
    from src.db.models import CopilotRun
    from src.db.session import SessionLocal
    from src.harness.pipeline import symbols_of

    with SessionLocal() as db:
        parent = _parent_query(db, uid, parent_id).filter(CopilotRun.parallel_revision == revision)
        claimed = parent.filter(CopilotRun.status == "queued").update(
            {CopilotRun.status: "running", CopilotRun.heartbeat_at: db_now_naive()}, synchronize_session=False,
        )
        db.commit()
        if not claimed:
            return
        running = parent.filter(CopilotRun.status == "running")
        row = running.first()
        if not row:
            return
        state = row.parallel_state
        ids = state["ids"]
        children = db.query(CopilotRun).filter(
            CopilotRun.user_id == uid, CopilotRun.parent_run_id == parent_id, CopilotRun.run_id.in_(ids),
        )
        pending = {r.run_id for r in children.filter(CopilotRun.status == "queued").all()}
        db.commit()
        stop = threading.Event()
        heartbeat = threading.Thread(target=_heartbeat, args=(stop, uid, parent_id, revision, ids), daemon=True)
        heartbeat.start()
        try:
            # 仅首次构造并持久化。恢复和重试均从父行读取，不再查行情、不再解析标的名称。
            if revision == 1:
                targets = [symbols_of(q, allow_names=True) for q in state["items"]]
                symbols = sorted({s for group in targets for s in group})
                pack = build_pack(symbols, market="CN") if symbols else None
                if symbols and not (pack or {}).get("pack_id"):
                    raise RuntimeError("无法构建共享事实包")
                state = dict(state, pack=pack, symbols=symbols, targets=targets)
                saved = running.update({
                    CopilotRun.parallel_state: state, CopilotRun.fact_pack_id: (pack or {}).get("pack_id"),
                }, synchronize_session=False)
                db.commit()
                if not saved:
                    return

            pack = state["pack"]
            execute = _child_executor(uid)
            targets = dict(zip(ids, state["targets"]))

            def checked_executor(**kwargs: Any) -> dict:
                # 用户取消、进程接管或新版本启动后，旧执行体不得再消费额度。
                if not running.count():
                    raise RuntimeError("任务已结束")
                db.commit()
                result = execute(**kwargs)
                if any(s not in (pack or {}).get("symbols", {}) for s in targets[kwargs["run_id"]]):
                    return {"error": "本项缺少行情，请新建诊断刷新快照"}
                return result

            delegate_many(
                db, parent_run_id=parent_id, user_id=uid,
                tasks=[("", q) for i, q in zip(ids, state["items"]) if i in pending],
                child_ids=[i for i in ids if i in pending],
                executor=checked_executor, budget=state["budget"], fact_pack=pack,
            )
        except Exception as exc:
            db.rollback()
            logger.warning("并行诊断执行失败 %s (%s)", parent_id, type(exc).__name__)
        finally:
            stop.set()
            heartbeat.join()
            # 先在同一事务内锁定仍有效的父版本，接管/取消后不改动任何子任务。
            if not running.update({CopilotRun.heartbeat_at: db_now_naive()}, synchronize_session=False):
                db.rollback()
                return
            children.filter(CopilotRun.status.in_(("queued", "running"))).update({
                CopilotRun.status: "failed", CopilotRun.error: "子任务未完成",
                CopilotRun.finished_at: db_now_naive(),
            }, synchronize_session=False)
            ok = children.filter(CopilotRun.status == "ok").count()
            status = parallel_terminal_status(ok, len(ids))
            running.update({
                CopilotRun.status: status, CopilotRun.error: _PARENT_ERRORS.get(status),
                CopilotRun.finished_at: db_now_naive(),
            }, synchronize_session=False)
            db.commit()


def _parallel_summary(db: Session, row: Any) -> tuple[dict, bool]:
    from src.core.delegate import aggregate
    from src.core.fact_pack import valid_snapshot

    summary = aggregate(db, row.run_id, parent=row)
    state = row.parallel_state or {}
    ids = state.get("ids") or []
    pack = state.get("pack")
    retryable = bool(
        row.parallel_revision and row.recipe == "parallel" and row.user_id
        and row.status in ("failed", "partial") and summary["failed"]
        and len(ids) == len(set(ids)) == len(state.get("items", [])) == len(state.get("targets", []))
        and ids == [c["run_id"] for c in summary["children"]]
        and (not state.get("symbols") or (valid_snapshot(pack) and pack["pack_id"] == row.fact_pack_id))
    )
    for i, child in enumerate(summary["children"]):
        child["retryable"] = bool(
            retryable and child["status"] != "ok"
            and not set(state["targets"][i]).intersection(summary["missing"])
        )
    return summary, any(c["retryable"] for c in summary["children"])


@router.post("/parallel/{run_id}/retry")
async def retry_parallel(run_id: str, body: ParallelRetryBody, user: Any = Depends(get_current_user)) -> dict:
    """原父任务按版本原子领取重试。成功项保留会话及原轨迹，失败项新建轨迹。"""
    from src.core import copilot_quota as quota
    from src.db.models import CopilotRun
    from src.db.session import SessionLocal

    uid = str(getattr(user, "id", "") or "")
    with SessionLocal() as db:
        _lock_submission(db, uid)
        query = _parent_query(db, uid, run_id)
        row = query.first()
        if not uid or not row:
            raise HTTPException(404, "任务不存在")
        if row.parallel_revision and 0 < body.revision < row.parallel_revision:
            return _receipt(row)
        summary, retryable = _parallel_summary(db, row)
        if not retryable or row.parallel_revision != body.revision:
            raise HTTPException(409, "本轮暂不可重试")
        quota.enforce_run_concurrency(db, user)
        state = row.parallel_state
        revision = row.parallel_revision + 1
        changed = query.filter(
            CopilotRun.parallel_revision == body.revision, CopilotRun.status.in_(("failed", "partial")),
        ).update({
            CopilotRun.parallel_revision: revision, CopilotRun.status: "queued",
            CopilotRun.error: None, CopilotRun.finished_at: None, CopilotRun.heartbeat_at: db_now_naive(),
        }, synchronize_session=False)
        if not changed:
            db.rollback()
            return _receipt(query.one())
        # 只替换本次可恢复的未完成项。
        ids = list(state["ids"])
        for i, child in enumerate(summary["children"]):
            if child["retryable"]:
                ids[i] = _register(db, uid, run_id, state["items"][i])
        row.parallel_state = dict(state, ids=ids)
        db.commit()
    _dispatch(uid, run_id, revision)
    return {"run_id": run_id, "status": "queued", "count": len(ids)}


@router.get("/parallel/{run_id}")
def get_parallel(
    run_id: str,
    db: Session = Depends(get_db),
    user: Any = Depends(get_current_user),
) -> dict:
    """按用户权限恢复最新进度。只返回快照标识和缺口，原始内容留在服务端。"""
    from src.db.models import CopilotRun

    row = db.query(CopilotRun).filter(CopilotRun.run_id == run_id).first()
    if row is None or not run_user_scope_ok(row, user):
        raise HTTPException(404, "任务不存在")
    summary, retryable = _parallel_summary(db, row)
    return {
        "run_id": run_id, "status": row.status,
        "error": _PARENT_ERRORS.get(row.status) or ("任务未完成" if row.error else None),
        "created_at": str(row.created_at or ""), "summary": summary,
        "retryable": retryable, "revision": row.parallel_revision or 0,
    }


# ──────────────── 治理可见化(事中口径, 只读) ────────────────
# 背景: 预算/白名单/Frozen Ring 现在全是**事后**才知道(CI 或跑完看轨迹)。
# 这里把"这一轮到底受什么约束"在运行时就摊开: 预算上限与实际用量、工具白名单条数、
# 哪些东西不在自动改动范围(Frozen Ring)。
#
# 只读, 不做拦截 —— 真正的拦在 chat.py 的 `_REQ_BUDGET` 与 frozen 守卫里, 这里只负责让人看得见。


@router.get("/runs/{run_id}/governance")
def get_run_governance(
    run_id: str,
    db: Session = Depends(get_db),
    user: Any = Depends(get_current_user),
) -> dict:
    """这一轮的治理现状：预算(上限/已用)、工具白名单、Frozen Ring、限流档位。

    数据来源都是既有事实（`CopilotRun` 行 + 配方 YAML），不新增埋点、不推测。
    缺值一律 `None`（前端显示 `--`），**不补 0** —— 没记到 ≠ 用了 0 次。
    """
    from src.db.models import CopilotRun
    from src.harness.recipes import load_recipes

    row = db.query(CopilotRun).filter(CopilotRun.run_id == run_id).first()
    if row is None or not run_user_scope_ok(row, user):
        raise HTTPException(status_code=404, detail="任务不存在")

    recipe = None
    recipe_id = (row.recipe or "").strip()
    if recipe_id:
        try:
            recipe = load_recipes().get(recipe_id)
        except Exception:  # noqa: BLE001 —— 配方读不出来不能把治理看板打死
            logger.debug("读取配方失败: %s", recipe_id, exc_info=True)

    max_calls = getattr(recipe, "max_tool_calls", None) if recipe is not None else None
    tools = list(getattr(recipe, "tools", None) or []) if recipe is not None else []
    used = row.tool_calls

    return {
        "run_id": run_id,
        "status": row.status,
        "recipe": recipe_id or None,
        "budget": {
            "max": int(max_calls) if isinstance(max_calls, int) else None,
            "used": int(used) if isinstance(used, int) else None,
            # 只有两边都有数才算余量；缺一边就是 None，绝不按 0 兜底
            "remaining": (
                int(max_calls) - int(used)
                if isinstance(max_calls, int) and isinstance(used, int)
                else None
            ),
        },
        "whitelist": {
            # 空列表 = 本轮没有配方级白名单（不代表"允许所有"，前端按"未限定"显示）
            "count": len(tools),
            "tools": tools,
        },
        "frozen_ring": {
            "guards": [
                "symbol_guard(标的核对)",
                "number_audit(数字审计)",
                "caliber.py(口径守卫)",
                "交易接口 403 守卫",
            ],
            "note": "以上四条属 Frozen Ring：只读可见，任何自动改动都不得覆盖",
        },
        "limits": {
            "max_tool_calls": int(max_calls) if isinstance(max_calls, int) else None,
            "recipe_tools_declared": len(tools),
        },
        # 事中拦截是**真发生了**才记：这里只回查审计里属于本 run 的记录，
        # 没被拦过就是空列表（不是"没拦"的能力声明）
        "interceptions": _interceptions_for_run(db, run_id, str(getattr(user, "id", ""))),
    }


def _interceptions_for_run(db: Session, run_id: str, user_id: str) -> list[dict]:
    """从审计里捞本 run 的拦截记录（预算超限 / 并发超限）。

    审计 detail 是 `run=<id> used=.. limit=..` 这种半结构化文本，按 `run=<id>` 前缀匹配。
    只查本人：审计表按 user_id 过滤，避免看到别人的拦截。
    """
    from src.db.models import AuditLog

    try:
        rows = (
            db.query(AuditLog)
            .filter(AuditLog.user_id == user_id)
            .filter(AuditLog.action.like("copilot_%"))
            .filter(AuditLog.detail.like(f"%run={run_id}%"))
            .order_by(AuditLog.id.desc())
            .limit(10)
            .all()
        )
    except Exception:  # noqa: BLE001 —— 审计查不出来不能把治理看板打死
        from src.core.db_safe import safe_rollback

        safe_rollback(db)
        logger.debug("查询拦截审计失败: run=%s", run_id, exc_info=True)
        return []
    return [
        {
            "action": r.action,
            "detail": r.detail or "",
            "created_at": str(getattr(r, "created_at", "") or ""),
        }
        for r in rows
    ]


@router.get("/governance/interceptions")
def list_interceptions(
    limit: int = 20,
    db: Session = Depends(get_db),
    user: Any = Depends(get_current_user),
) -> dict:
    """本人最近的**事中拦截**记录（预算超限 / 并发超限）。

    只回查已发生的事实：没有记录 = 没被拦过，不代表"不会拦"。
    """
    from src.db.models import AuditLog

    n = max(1, min(100, int(limit)))
    uid = str(getattr(user, "id", "") or "")
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.user_id == uid)
        .filter(AuditLog.action.like("copilot_%"))
        .order_by(AuditLog.id.desc())
        .limit(n)
        .all()
    )
    items = [
        {
            "action": r.action,
            "detail": r.detail or "",
            "created_at": str(getattr(r, "created_at", "") or ""),
        }
        for r in rows
    ]
    return {"count": len(items), "items": items}


# ──────────────── 会话去重（清理测试数据） ────────────────
# 背景：反复测试留下大量同名会话（"上证指数现在多少点" ×7），左栏像调试日志。
# 设计原则：
#   1. **默认 dry-run**：不传 apply 只回报"会删哪些"，绝不静默删数据；
#   2. **按标题分组，每组保留最新 keep 条**（keep>=1，不允许把整组删空）；
#   3. 只动本人会话；删除时连 ChatMessage 一起删（该表没有 FK 级联）；
#   4. 单次上限 MAX_DEDUPE_DELETE，防止一次误删太多 —— 超了就分批来。


class DedupeBody(BaseModel):
    apply: bool = False          # False = 只试运行
    keep: int = 1                # 每个同名组保留最新几条
    min_group: int = 2           # 至少几条才算"重复组"
    max_delete: int = 200        # 本次最多删多少条


@router.post("/conversations/dedupe")
def dedupe_conversations(
    body: DedupeBody,
    db: Session = Depends(get_db),
    user: Any = Depends(get_current_user),
) -> dict:
    """把同名会话去重（保留每组最新的 keep 条）。

    默认 `apply=False` 只出报告。真正删除时返回被删 id 列表，便于事后核对。
    """
    from src.db.models import ChatConversation, ChatMessage

    uid = getattr(user, "id", None)
    if uid is None:
        raise HTTPException(status_code=401, detail="未登录")

    keep = max(1, int(body.keep))
    min_group = max(2, int(body.min_group))
    max_delete = max(1, min(1000, int(body.max_delete)))

    rows = (
        db.query(ChatConversation)
        .filter(ChatConversation.user_id == uid)
        .order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc())
        .all()
    )

    groups: dict[str, list] = {}
    for r in rows:
        title = (r.title or "").strip()
        if not title:
            continue  # 无标题会话不参与（可能是刚建还没命名）
        groups.setdefault(title, []).append(r)

    plan: list[dict] = []
    doomed: list[int] = []
    for title, items in groups.items():
        if len(items) < min_group:
            continue
        # items 已按 updated_at 降序 → 前 keep 条是"最新"，其余删
        removals = items[keep:]
        if not removals:
            continue
        plan.append({"title": title[:60], "total": len(items), "remove": len(removals)})
        doomed.extend([r.id for r in removals])

    plan.sort(key=lambda x: -x["remove"])
    truncated = len(doomed) > max_delete
    doomed = doomed[:max_delete]

    if not body.apply:
        return {
            "apply": False,
            "groups": plan,
            "would_delete": len(doomed),
            "truncated": truncated,
            "note": "试运行：未删除任何数据。确认后传 apply=true 再执行一次",
        }

    if doomed:
        db.query(ChatMessage).filter(ChatMessage.conversation_id.in_(doomed)).delete(
            synchronize_session=False
        )
        db.query(ChatConversation).filter(ChatConversation.id.in_(doomed)).delete(  # scoped-check: allow — doomed 只来自本函数上方 rows(按 ChatConversation.user_id == uid 过滤)
            synchronize_session=False
        )
        db.commit()

    return {
        "apply": True,
        "groups": plan,
        "deleted": len(doomed),
        "deleted_ids": doomed,
        "truncated": truncated,
    }
