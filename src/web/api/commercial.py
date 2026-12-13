# -*- coding: utf-8 -*-
"""P4a 商业漏斗与成本 API（2026-12-13）。

两组路由在 `src/web/app.py` 分开挂载，权限模型不同：

- `/api/telemetry/*`：**匿名可用**（落地页首访也要能归因）。只接受受控事件词表、
  每日每人去重；不接受客户端自称账号，登录态一律由服务端解析令牌。
- `/api/admin/commercial/*`：`require_owner` + 中间件 `manage_settings` 双保险；
  只读总览与定价/套餐写入都限 owner。

硬约束（与 `src/core/commercial_funnel.py` 同源）：
- API 与终端分面统计（surface=api|terminal|all），不悄悄混算；
- Key 不等于人：未绑定账号的密钥调用只计次数；
- 付费状态未知：不提供「已付款」推断字段，收入/毛利恒为 unknown；
- 未定价用量单独计数，成本不折成 0。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core import commercial_funnel as cf
from src.db.session import get_write_engine
from src.web.api._scope import allow_cross_user
from src.web.api.auth import decode_token, get_current_user, require_owner, token_from_request
from src.web.database import get_db, get_read_engine
from src.web.models import User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["commercial"])
admin_router = APIRouter(tags=["commercial-admin"])
_SLUG_RE = re.compile(r"^[a-z0-9_.\-]{1,24}$")


# ── 请求体 ─────────────────────────────────────────────────────────────────
class VisitIn(BaseModel):
    anon_id: str = Field(..., max_length=64)
    channel: str = Field(default="unknown", max_length=32)
    surface: str = Field(default="terminal", max_length=16)
    path: str = Field(default="", max_length=255)
    utm_source: str = Field(default="", max_length=64)
    utm_medium: str = Field(default="", max_length=64)
    utm_campaign: str = Field(default="", max_length=64)
    ref_code: str = Field(default="", max_length=64)


class EventItem(BaseModel):
    event: str = Field(..., max_length=32)
    feature: str = Field(default="", max_length=48)
    props: dict[str, Any] | None = None


class EventsIn(BaseModel):
    anon_id: str = Field(..., max_length=64)
    events: list[EventItem] = Field(default_factory=list, max_length=50)


class BindIn(BaseModel):
    anon_id: str = Field(..., max_length=64)


class ExperimentIn(BaseModel):
    anon_id: str = Field(..., max_length=64)
    experiment: str = Field(default=cf.EXPERIMENT_MAIN_INTENT, max_length=48)


class PriceIn(BaseModel):
    model_pattern: str = Field(..., max_length=100)
    input_per_mtok: float | None = Field(default=None, ge=0)
    output_per_mtok: float | None = Field(default=None, ge=0)
    currency: str = Field(default="CNY", max_length=8)
    is_active: bool = True
    note: str = Field(default="", max_length=255)


class PlanIn(BaseModel):
    plan_code: str = Field(..., max_length=24)
    name: str = Field(..., max_length=64)
    tier: str = Field(default="member", max_length=16)
    period_days: int = Field(default=30, ge=1, le=3660)
    price_cny: float | None = Field(default=None, ge=0)
    currency: str = Field(default="CNY", max_length=8)
    quota_daily_calls: int | None = Field(default=None, ge=0)
    quota_daily_tokens: int | None = Field(default=None, ge=0)
    active: bool = True
    note: str = Field(default="", max_length=255)


# ── 工具 ──────────────────────────────────────────────────────────────────
def _optional_user(request: Request, db: Session) -> User | None:
    """登录态可选的端点：有有效令牌就用真实账号，没有就按匿名处理。"""
    try:
        raw = token_from_request(request) or ""
        if not raw:
            return None
        payload = decode_token(raw)
        if not payload:
            return None
        uid = payload.get("sub") or payload.get("user_id")
        if not uid:
            return None
        u = db.query(User).filter(User.id == str(uid)).first()
        if u is None or not u.is_active:
            return None
        return u
    except Exception:  # noqa: BLE001
        return None


def _resolve_surface(value: str | None) -> str:
    v = str(value or "all").strip().lower()
    return v if v in ("all", "api", "terminal") else "all"


# ── 匿名遥测（无需登录）──────────────────────────────────────────────────
@router.post("/telemetry/visit")
def telemetry_visit(body: VisitIn) -> dict[str, Any]:
    """首访/复访上报。只记渠道与路径，不记内容、不绑定账号。"""
    try:
        out = cf.record_visit(
            get_write_engine(),
            anon_id=body.anon_id,
            channel=body.channel,
            surface=body.surface,
            path=body.path,
            utm_source=body.utm_source,
            utm_medium=body.utm_medium,
            utm_campaign=body.utm_campaign,
            ref_code=body.ref_code,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not out.get("ok"):
        raise HTTPException(503, "归因暂不可用")
    return out


@router.post("/telemetry/events")
def telemetry_events(body: EventsIn, request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    """漏斗事件上报。登录态由服务端解析，客户端不能自称账号。"""
    user = _optional_user(request, db)
    try:
        out = cf.record_events(
            get_write_engine(),
            anon_id=body.anon_id,
            user_id=(str(user.id) if user else None),
            events=[e.model_dump() for e in body.events],
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return out


@router.post("/telemetry/bind")
def telemetry_bind(body: BindIn, user: User = Depends(get_current_user)) -> dict[str, Any]:
    """账号**自愿**绑定本设备渠道来源。绑定不包含任何持仓/对话数据。"""
    try:
        out = cf.bind_account(get_write_engine(), user_id=user.id, anon_id=body.anon_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not out.get("ok"):
        reason = out.get("reason")
        if reason == "already_bound_other":
            raise HTTPException(409, "该设备已绑定其他账号，不能重复绑定")
        if reason == "visit_not_found":
            raise HTTPException(404, "未找到该设备的访问记录")
        raise HTTPException(503, "绑定暂不可用")
    return out


@router.post("/telemetry/experiment")
def telemetry_experiment(
    body: ExperimentIn, request: Request, db: Session = Depends(get_db)
) -> dict[str, Any]:
    """取主力意图价值实验分组（确定性哈希，同一设备稳定）。"""
    user = _optional_user(request, db)
    if user:
        person_key = cf.person_key_for_user(user.id)
        kind = "user"
    else:
        try:
            anon = cf.sanitize_anon_id(body.anon_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        person_key = f"anon:{anon}"
        kind = "anon"
    try:
        return cf.assign_experiment(
            get_write_engine(),
            experiment=body.experiment,
            person_key=person_key,
            person_kind=kind,
            user_id=(str(user.id) if user else None),
            anon_id=body.anon_id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# ── 管理面（owner）────────────────────────────────────────────────────────
@admin_router.get("/admin/commercial/overview")
@allow_cross_user  # owner-only 全局商业看板: 按设计跨账号聚合, 门禁=require_owner
def commercial_overview(
    days: int = Query(default=30, ge=1, le=366),
    surface: str = Query(default="all"),
    user: User = Depends(require_owner),
) -> dict[str, Any]:
    return cf.overview(get_read_engine(), days=days, surface=_resolve_surface(surface))


@admin_router.get("/admin/commercial/ledger")
@allow_cross_user  # owner-only 成本账本, 跨账号聚合; 不返回对话/持仓内容
def commercial_ledger(
    days: int = Query(default=30, ge=1, le=366),
    surface: str = Query(default="all"),
    limit: int = Query(default=200, ge=1, le=1000),
    user: User = Depends(require_owner),
) -> dict[str, Any]:
    return cf.cost_breakdown(get_read_engine(), days=days,
                             surface=_resolve_surface(surface), limit=limit)


@admin_router.get("/admin/commercial/experiment")
@allow_cross_user  # owner-only 实验汇总
def commercial_experiment(
    days: int = Query(default=30, ge=1, le=366),
    experiment: str = Query(default=cf.EXPERIMENT_MAIN_INTENT, max_length=48),
    user: User = Depends(require_owner),
) -> dict[str, Any]:
    return cf.experiment_summary(get_read_engine(), experiment=experiment, days=days)


@admin_router.post("/admin/commercial/refresh")
@allow_cross_user  # owner-only 重建派生事件/账本/KPI 快照; 只写本卡新表
def commercial_refresh(
    days: int = Query(default=30, ge=1, le=366),
    user: User = Depends(require_owner),
) -> dict[str, Any]:
    return cf.refresh(get_write_engine(), days=days)


@admin_router.get("/admin/commercial/pricing")
@allow_cross_user  # owner-only 模型定价清单
def list_pricing(user: User = Depends(require_owner)) -> dict[str, Any]:
    rows = []
    with get_read_engine().connect() as conn:
        for r in conn.execute(text(
            "SELECT id, model_pattern, input_per_mtok, output_per_mtok, currency, is_active, "
            "note, updated_by, updated_at FROM model_price ORDER BY model_pattern"
        )):
            rows.append({
                "id": r[0], "model_pattern": r[1],
                "input_per_mtok": (None if r[2] is None else float(r[2])),
                "output_per_mtok": (None if r[3] is None else float(r[3])),
                "currency": r[4], "is_active": bool(r[5]), "note": r[6] or "",
                "updated_by": r[7] or "",
                "updated_at": r[8].isoformat() if hasattr(r[8], "isoformat") else r[8],
            })
    return {"prices": rows,
            "note": "空表=全部未定价；未定价用量在成本账本里单独计数，不折成 0 元。"}


@admin_router.put("/admin/commercial/pricing")
@allow_cross_user  # owner-only 维护模型单价
def upsert_pricing(body: PriceIn, user: User = Depends(require_owner)) -> dict[str, Any]:
    pattern = body.model_pattern.strip().lower()
    if not pattern:
        raise HTTPException(400, "model_pattern 不能为空")
    if body.currency.upper() != "CNY":
        raise HTTPException(400, "目前只支持 CNY 定价；其它币种按未定价处理")
    eng = get_write_engine()
    with eng.begin() as conn:
        row = conn.execute(text("SELECT id FROM model_price WHERE model_pattern=:p"),
                           {"p": pattern}).first()
        if row:
            conn.execute(text(
                "UPDATE model_price SET input_per_mtok=:i, output_per_mtok=:o, currency=:c, "
                "is_active=:a, note=:n, updated_by=:u, updated_at=CURRENT_TIMESTAMP WHERE id=:id"
            ), {"i": body.input_per_mtok, "o": body.output_per_mtok, "c": body.currency.upper(),
                "a": body.is_active, "n": body.note, "u": user.username, "id": row[0]})
        else:
            conn.execute(text(
                "INSERT INTO model_price (model_pattern, input_per_mtok, output_per_mtok, currency, "
                "is_active, note, updated_by) VALUES (:p, :i, :o, :c, :a, :n, :u)"
            ), {"p": pattern, "i": body.input_per_mtok, "o": body.output_per_mtok,
                "c": body.currency.upper(), "a": body.is_active, "n": body.note,
                "u": user.username})
    return {"ok": True, "model_pattern": pattern,
            "note": "单价已保存；需执行一次刷新（POST /admin/commercial/refresh）才会进账本。"}


@admin_router.get("/admin/commercial/plans")
@allow_cross_user  # owner-only 套餐目录
def list_plans(user: User = Depends(require_owner)) -> dict[str, Any]:
    return cf.plan_economics(get_read_engine(), days=30)


@admin_router.put("/admin/commercial/plans")
@allow_cross_user  # owner-only 维护套餐目录（价格可留空=未定价）
def upsert_plan(body: PlanIn, user: User = Depends(require_owner)) -> dict[str, Any]:
    if not _SLUG_RE.match(body.plan_code):
        raise HTTPException(400, "plan_code 只允许小写字母/数字/._-，长度 1-24")
    if body.tier not in ("member", "pro", "owner", "guest", "free", "trial"):
        raise HTTPException(400, "tier 取值不合法")
    if body.currency.upper() != "CNY":
        raise HTTPException(400, "目前只支持 CNY 标价")
    eng = get_write_engine()
    with eng.begin() as conn:
        row = conn.execute(text("SELECT id FROM plan_catalog WHERE plan_code=:c"),
                           {"c": body.plan_code}).first()
        if row:
            conn.execute(text(
                "UPDATE plan_catalog SET name=:n, tier=:t, period_days=:d, price_cny=:p, "
                "currency=:cur, quota_daily_calls=:qc, quota_daily_tokens=:qt, active=:a, "
                "note=:note, updated_by=:u, updated_at=CURRENT_TIMESTAMP WHERE id=:id"
            ), {"n": body.name, "t": body.tier, "d": body.period_days, "p": body.price_cny,
                "cur": body.currency.upper(), "qc": body.quota_daily_calls,
                "qt": body.quota_daily_tokens, "a": body.active, "note": body.note,
                "u": user.username, "id": row[0]})
        else:
            conn.execute(text(
                "INSERT INTO plan_catalog (plan_code, name, tier, period_days, price_cny, currency, "
                "quota_daily_calls, quota_daily_tokens, active, note, updated_by) VALUES "
                "(:c, :n, :t, :d, :p, :cur, :qc, :qt, :a, :note, :u)"
            ), {"c": body.plan_code, "n": body.name, "t": body.tier, "d": body.period_days,
                "p": body.price_cny, "cur": body.currency.upper(),
                "qc": body.quota_daily_calls, "qt": body.quota_daily_tokens,
                "a": body.active, "note": body.note, "u": user.username})
    return {"ok": True, "plan_code": body.plan_code,
            "pricing_note": ("价格为未知：收入与毛利保持 unknown" if body.price_cny is None
                             else "标价已记录，但实际付款以支付渠道对账为准；本站不推断已付款")}


@admin_router.get("/admin/commercial/health")
@allow_cross_user  # owner-only 自检: 表是否存在 + 最近刷新快照日期
def commercial_health(user: User = Depends(require_owner)) -> dict[str, Any]:
    names = ("growth_visit", "funnel_event", "usage_cost_ledger", "model_price",
             "plan_catalog", "intent_value_assignment", "commercial_metrics_daily")
    eng = get_read_engine()
    from sqlalchemy import inspect as _inspect

    insp = _inspect(eng)
    tables = {n: insp.has_table(n) for n in names}
    latest = None
    if tables["commercial_metrics_daily"]:
        with eng.connect() as conn:
            latest = conn.execute(text(
                "SELECT CAST(MAX(day) AS VARCHAR(10)) FROM commercial_metrics_daily"
            )).scalar()
    return {"tables": tables, "latest_snapshot_day": (str(latest)[:10] if latest else None),
            "all_present": all(tables.values())}
