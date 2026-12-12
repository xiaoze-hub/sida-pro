"""决策假设与证据时间线 API（P1a, 2026-12-12）。

四个真实入口：
- `GET /api/decisions/hypotheses`          —— 假设最新态（system + 本人；`unknown` 单独隔离）
- `GET /api/decisions/hypotheses/timeline` —— 单条假设的只追加证据时间线
- `POST /api/decisions/hypotheses/track`   —— 用户把一条判断加入自己的跟踪（user:<id>）
- `POST /api/decisions/hypotheses/ai`      —— AI/参谋登记假设 + 正反证据（user:<id>）
- `POST /api/decisions/hypotheses/expire`  —— 管理员补跑到期扫描（幂等）

诚实口径：
- 首次可见时间缺失 → `visible_state=unknown`，**不拿写库时间冒充**；
- 绑定项（来源/快照/算法/运行/候选池版本）缺哪项由 `binding_missing` 明示；
- 没有证据不能确认/失效（落 `insufficient`），没有期限不能标到期；
- `unknown` scope（历史归属不可证）永不计入本人或系统统计，单独返回。
"""
from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.web.api.auth import get_current_user, require_admin
from src.web.models import User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["decisions"])


def _scopes_for(user: User) -> list[str]:
    from src.core.decision_hypothesis import SCOPE_SYSTEM, user_scope

    uid = getattr(user, "id", None)
    if not uid:
        return [SCOPE_SYSTEM]
    return [SCOPE_SYSTEM, user_scope(uid)]


@router.get("/hypotheses")
def list_hypotheses(
    status: str | None = Query(None, description="open/confirmed/invalidated/insufficient/expired"),
    kind: str | None = Query(None, description="信号类型，如 resonance3 / ai_view"),
    symbol: str | None = Query(None, description="6 位代码"),
    include_unknown: bool = Query(False, description="是否附带历史未归属(隔离)列表"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
):
    """假设最新态分页。默认只返回 system + 本人 scope；unknown 永远单列。"""
    from src.core.decision_hypothesis import list_hypotheses as _list, summary

    from src.db.session import get_read_engine

    eng = get_read_engine()
    scopes = _scopes_for(user)
    page = _list(
        eng,
        scopes=scopes,
        status=status,
        signal_kind=kind,
        symbol=symbol,
        limit=limit,
        offset=offset,
    )
    page["summary"] = summary(eng, scopes=scopes)
    if not include_unknown:
        page["unknown"] = {
            "available": page.get("unknown", {}).get("available", True),
            "total": page.get("unknown", {}).get("total", 0),
            "items": [],
            "note": "历史归属不可证的假设已隔离（默认不展开，传 include_unknown=true 查看）",
        }
    page["scopes"] = scopes
    return page


@router.get("/hypotheses/timeline")
def hypothesis_timeline(
    key: str = Query(..., description="假设键：signal_kind|symbol|YYYYMMDD"),
    scope: str | None = Query(None, description="system / user:<id>；缺省优先 system，再回退本人"),
    limit: int = Query(500, ge=1, le=2000),
    user: User = Depends(get_current_user),
):
    """单条假设 + 只追加证据事件（首次/修订/正证据/反证据/确认/失效/证据不足/到期）。"""
    from src.core.decision_hypothesis import SCOPE_SYSTEM, get_timeline, user_scope

    from src.db.session import get_read_engine

    eng = get_read_engine()
    allowed = _scopes_for(user)
    candidates = [scope] if scope else [SCOPE_SYSTEM, user_scope(user.id)]
    for cand in candidates:
        if cand not in allowed:
            raise HTTPException(status_code=403, detail="无权查看该归属的假设")
    for cand in candidates:
        out = get_timeline(eng, key=key, scope=cand, limit=limit)
        if out.get("hypothesis"):
            out["scope_used"] = cand
            return out
    return {
        "available": True,
        "hypothesis": None,
        "events": [],
        "note": "未找到该假设（system 与本人 scope 均无）",
        "scope_used": None,
    }


class TrackBody(BaseModel):
    signal_kind: str = Field(..., min_length=1, max_length=64)
    symbol: str = Field(..., min_length=1, max_length=16)
    trade_date: str | None = Field(None, description="YYYYMMDD / YYYY-MM-DD；缺省=今日")
    deadline: str | None = Field(None, description="期限（ISO 日期）；缺省=无期限(不能标到期)")
    reason: str | None = Field(None, max_length=500)


@router.post("/hypotheses/track")
def track_hypothesis(body: TrackBody, user: User = Depends(get_current_user)):
    """用户选择跟踪一条判断：写 user:<id> scope 的首次证据（可见时间=现在）。"""
    from src.core.decision_hypothesis import HypothesisError, track_for_user

    from src.db.session import get_write_engine

    try:
        out = track_for_user(
            get_write_engine(),
            user_id=user.id,
            signal_kind=body.signal_kind,
            symbol=body.symbol,
            trade_date=body.trade_date,
            deadline=body.deadline,
            reason=body.reason or "",
        )
    except HypothesisError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not out.get("available"):
        raise HTTPException(status_code=503, detail="证据日志未就绪（迁移 261 未跑）")
    return out


class AiHypothesisBody(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=16)
    trade_date: str | None = None
    direction: Literal["long", "short"]
    supporting: list[str] = Field(default_factory=list, max_length=30)
    counter: list[str] = Field(default_factory=list, max_length=30)
    reason: str = Field("", max_length=500)
    deadline: str | None = Field(None, description="ISO 日期；缺省=无期限(不能标到期)")
    snapshot: dict[str, Any] = Field(default_factory=dict)
    algorithm: str = Field("ai_assistant.v1", max_length=64)
    run_id: str = Field("", max_length=64)
    pool_version: str = Field("", max_length=64)


@router.post("/hypotheses/ai")
def register_ai_hypothesis(body: AiHypothesisBody, user: User = Depends(get_current_user)):
    """AI/参谋登记决策假设（user:<id> scope）：正反证据必须分开给，不许只报结论。"""
    from src.core.decision_hypothesis import HypothesisError, observe_ai_decision, user_scope

    from src.db.session import get_write_engine

    if not body.supporting and not body.counter:
        raise HTTPException(status_code=400, detail="至少给一条正证据或反证据；无证据不得登记假设")
    try:
        out = observe_ai_decision(
            get_write_engine(),
            symbol=body.symbol,
            trade_date=body.trade_date,
            direction=body.direction,
            supporting=body.supporting,
            counter=body.counter,
            source="ai_assistant",
            reason=body.reason,
            deadline=body.deadline,
            snapshot=body.snapshot,
            algorithm=body.algorithm,
            run_id=body.run_id,
            pool_version=body.pool_version,
            scope=user_scope(user.id),
        )
    except HypothesisError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if out is None:
        raise HTTPException(status_code=503, detail="证据日志未就绪（迁移 261 未跑）")
    out["scope"] = user_scope(user.id)
    return out


class ReconcileBody(BaseModel):
    signal_kind: str = Field(..., min_length=1, max_length=64)
    symbol: str = Field(..., min_length=1, max_length=16)
    trade_date: str = Field(..., description="信号基准日 YYYYMMDD / YYYY-MM-DD")
    outcome: Literal["confirmed", "invalidated"]
    reason: str = Field(..., min_length=1, max_length=500, description="凭哪条真实结果确认/失效")
    evidence: list[str] = Field(default_factory=list, max_length=20, description="支撑该结论的实测证据")
    scope: str = Field("system", description="system / user:<id>（默认系统账本）")
    snapshot: dict[str, Any] = Field(default_factory=dict)
    as_of: str | None = Field(None, description="结果日（ISO/YYYYMMDD）")
    run_id: str = Field("", max_length=64)
    pool_version: str = Field("", max_length=64)


@router.post("/hypotheses/reconcile")
def reconcile_hypothesis(body: ReconcileBody, _: User = Depends(require_admin)):
    """按真实结果确认/失效（管理员/对账任务入口）。

    没有证据时不会盖章：状态机会把它落成 `insufficient`（证据不足），并保留事件。
    """
    from src.core.decision_hypothesis import HypothesisError, reconcile_outcome

    from src.db.session import get_write_engine

    try:
        out = reconcile_outcome(
            get_write_engine(),
            signal_kind=body.signal_kind,
            symbol=body.symbol,
            trade_date=body.trade_date,
            outcome=body.outcome,
            reason=body.reason,
            scope=body.scope,
            evidence=body.evidence,
            snapshot=body.snapshot,
            as_of=body.as_of,
            run_id=body.run_id,
            pool_version=body.pool_version,
        )
    except HypothesisError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not out.get("available"):
        raise HTTPException(status_code=503, detail="证据日志未就绪（迁移 261 未跑）")
    return out


class ExpireBody(BaseModel):
    as_of: str | None = Field(None, description="结算日（ISO/YYYYMMDD）；缺省=今日")
    limit: int = Field(500, ge=1, le=2000)


@router.post("/hypotheses/expire")
def expire_hypotheses(body: ExpireBody = Body(default=ExpireBody()), _: User = Depends(require_admin)):
    """管理员补跑到期扫描（只追加 `expired` 事件，幂等）。"""
    from src.core.decision_hypothesis import expire_due

    from src.db.session import get_write_engine

    out = expire_due(get_write_engine(), as_of=body.as_of, limit=body.limit)
    if not out.get("available"):
        raise HTTPException(status_code=503, detail="证据日志未就绪（迁移 261 未跑）")
    return out
