"""模拟盘 API 端点。"""

import logging
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.core.money import q2, to_dec
from src.core.paper_trading_engine import (
    ALL_MARKETS,
    ENGINE,
    compute_market_cash,
    market_allocations_or_default,
    normalize_allocations,
)
from src.core.portfolio_diagnostics import diagnose_paper_portfolio
from src.core.quant_adapters import available_backends
from src.core.timezone import beijing_now, to_beijing, to_utc
from src.web.api._scope import scoped
from src.web.api.auth import get_current_user, require_owner
from src.web.database import get_db
from src.web.models import (
    AppSettings,
    NotifyChannel,
    PaperTradingAccount,
    PaperTradingPosition,
    PaperTradingTrade,
    User,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _format_dt(dt: datetime | None) -> str:
    return to_beijing(dt).isoformat(timespec="seconds") if dt else ""


class ToggleBody(BaseModel):
    enabled: bool


class UpdateSettingsBody(BaseModel):
    excluded_markets: list[str] | None = None  # 兼容旧字段
    market_allocations: dict[str, float] | None = None  # {"CN":0.5,...}，合计 ≤ 1
    initial_capital: float | None = None  # 总资金（>0 时按差额增/减资）


def _user_scope_pos(acc: PaperTradingAccount) -> tuple:
    """账户归属过滤条件(持仓)。"""
    if acc.user_id is None:
        return (PaperTradingPosition.user_id.is_(None),)
    return (PaperTradingPosition.user_id == acc.user_id,)


def _user_scope_trade(acc: PaperTradingAccount) -> tuple:
    """账户归属过滤条件(交易)。"""
    if acc.user_id is None:
        return (PaperTradingTrade.user_id.is_(None),)
    return (PaperTradingTrade.user_id == acc.user_id,)


def _serialize_account_dict(
    acc: PaperTradingAccount,
    *,
    initial: float,
    cash: float,
    total_equity: float,
    total_pnl: float,
    unrealized: float,
    total_trades: int,
    winning_trades: int,
    max_dd: float,
    peak: float,
    market: str | None = None,
    ratio: float | None = None,
) -> dict:
    win_rate = (winning_trades / total_trades * 100) if total_trades > 0 else 0.0
    out = {
        "id": acc.id,
        "initial_capital": round(initial, 2),
        "current_capital": round(cash, 2),
        "total_equity": round(total_equity, 2),
        "total_pnl": round(total_pnl, 2),
        "unrealized_pnl": round(unrealized, 2),
        "total_trades": total_trades,
        "winning_trades": winning_trades,
        "win_rate": round(win_rate, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "peak_capital": round(peak, 2),
        "enabled": acc.enabled,
        "excluded_markets": acc.excluded_markets or [],
        "market_allocations": market_allocations_or_default(acc),
        "created_at": _format_dt(acc.created_at),
        "updated_at": _format_dt(acc.updated_at),
    }
    if market:
        out["market"] = market
        out["allocation_ratio"] = round(ratio or 0.0, 6)
    return out


def _build_curves(
    trades: list[PaperTradingTrade],
    base: float,
    total_equity_now: float,
    created: datetime | None,
) -> tuple[list[dict], list[dict] | None, float, float]:
    """同一批平仓记录生成权益、已实现盈亏两条曲线。仅权益包含当前持仓市值。"""
    by_date: dict[str, Decimal] = {}
    complete = True
    for t in trades:
        if not t.closed_at:
            complete = False
            continue
        date_str = to_beijing(t.closed_at).date().isoformat()
        by_date[date_str] = by_date.get(date_str, Decimal(0)) + to_dec(t.pnl)

    curve: list[dict] = []
    realized_curve: list[dict] = []
    running = Decimal(0)
    for date_str in sorted(by_date):
        running += by_date[date_str]
        realized_curve.append({"date": date_str, "pnl": float(q2(running))})
        curve.append({"date": date_str, "equity": float(q2(to_dec(base) + running))})

    today_str = beijing_now().date().isoformat()
    if curve and curve[-1]["date"] == today_str:
        curve[-1]["equity"] = round(total_equity_now, 2)
    else:
        curve.append({"date": today_str, "equity": round(total_equity_now, 2)})

    if len(curve) == 1 and created:
        start_str = to_beijing(created).date().isoformat()
        if start_str == today_str:
            start_str += " 00:00"
        curve.insert(0, {"date": start_str, "equity": round(base, 2)})

    peak = base
    max_dd = 0.0
    for pt in curve:
        eq = pt["equity"]
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = (peak - eq) / peak * 100
            if dd > max_dd:
                max_dd = dd
    # [] 表示没有平仓，None 表示有平仓缺少日期，禁止展示不完整累计值。
    return curve, realized_curve if complete else None, peak, max_dd


def _account_summary(db: Session, acc: PaperTradingAccount, market: str | None) -> dict:
    return _portfolio(db, acc, market, include_metrics=False)["account"]


def _portfolio(
    db: Session, acc: PaperTradingAccount, market: str | None, *, include_metrics: bool
) -> dict:
    """在用户与市场过滤后只取一次全量成交和持仓，供账户、曲线、策略绩效复用。"""
    pq = db.query(PaperTradingPosition).filter(
        PaperTradingPosition.status == "open", *_user_scope_pos(acc)
    )
    if market:
        pq = pq.filter(PaperTradingPosition.stock_market == market)
    open_positions = pq.all()
    positions_value = sum(
        (p.current_price or p.entry_price) * p.quantity for p in open_positions
    )
    unrealized = sum(p.unrealized_pnl or 0 for p in open_positions)
    initial, cash, realized = acc.initial_capital, acc.current_capital, acc.total_pnl
    count, winning = acc.total_trades, acc.winning_trades
    peak, max_dd = acc.peak_capital, acc.max_drawdown_pct
    ratio = None
    result: dict = {}
    if market or include_metrics:
        tq = db.query(PaperTradingTrade).filter(*_user_scope_trade(acc))
        if market:
            tq = tq.filter(PaperTradingTrade.stock_market == market)
        trades = tq.all()
        count = len(trades)
        winning = sum(1 for t in trades if t.pnl > 0)
        realized = float(sum((to_dec(t.pnl) for t in trades), Decimal(0)))
        if market:
            ratio = market_allocations_or_default(acc).get(market, 0.0)
            initial = acc.initial_capital * ratio
            open_cost = sum(p.entry_price * p.quantity for p in open_positions)
            cash = compute_market_cash(acc.initial_capital, ratio, realized, open_cost)
        equity, realized_curve, curve_peak, curve_dd = _build_curves(
            trades, initial, cash + positions_value, acc.created_at
        )
        if market:  # 全账户回撤沿用引擎维护值
            peak, max_dd = curve_peak, curve_dd
        if include_metrics:
            result.update(
                equity_curve=equity,
                realized_pnl_curve=realized_curve,
                open_positions=len(open_positions),
                strategy_performance=_strategy_performance(trades, open_positions),
            )
    result["account"] = _serialize_account_dict(
        acc,
        initial=initial,
        cash=cash,
        total_equity=cash + positions_value,
        total_pnl=float(q2(to_dec(realized))),
        unrealized=unrealized,
        total_trades=count,
        winning_trades=winning,
        max_dd=max_dd,
        peak=peak,
        market=market,
        ratio=ratio,
    )
    return result


def _strategy_performance(
    all_trades: list[PaperTradingTrade], open_positions: list[PaperTradingPosition]
) -> list[dict]:
    """按策略聚合当前用户所选市场的绩效（已平仓 + 持仓中）。"""
    strategy_stats: dict[str, dict] = {}
    for t in all_trades:
        code = t.strategy_code or "unknown"
        s = strategy_stats.setdefault(code, {
            "strategy_code": code,
            "total_trades": 0, "winning_trades": 0,
            "total_pnl": 0.0, "total_pnl_pct_sum": 0.0,
            "holding_days_sum": 0,
            "open_positions": 0, "unrealized_pnl": 0.0,
        })
        s["total_trades"] += 1
        s["total_pnl"] += t.pnl
        s["total_pnl_pct_sum"] += t.pnl_pct
        s["holding_days_sum"] += t.holding_days or 0
        if t.pnl > 0:
            s["winning_trades"] += 1

    for p in open_positions:
        code = p.strategy_code or "unknown"
        s = strategy_stats.setdefault(code, {
            "strategy_code": code,
            "total_trades": 0, "winning_trades": 0,
            "total_pnl": 0.0, "total_pnl_pct_sum": 0.0,
            "holding_days_sum": 0,
            "open_positions": 0, "unrealized_pnl": 0.0,
        })
        s["open_positions"] += 1
        s["unrealized_pnl"] += p.unrealized_pnl or 0

    strategy_perf = []
    for s in strategy_stats.values():
        n = s["total_trades"]
        strategy_perf.append({
            "strategy_code": s["strategy_code"],
            "total_trades": n,
            "winning_trades": s["winning_trades"],
            "win_rate": round(s["winning_trades"] / n * 100, 1) if n > 0 else 0,
            "total_pnl": round(s["total_pnl"], 2),
            "avg_pnl_pct": round(s["total_pnl_pct_sum"] / n, 2) if n > 0 else 0,
            "avg_holding_days": round(s["holding_days_sum"] / n, 1) if n > 0 else 0,
            "open_positions": s["open_positions"],
            "unrealized_pnl": round(s["unrealized_pnl"], 2),
        })
    strategy_perf.sort(key=lambda x: x["total_pnl"] + x["unrealized_pnl"], reverse=True)
    return strategy_perf


def _position_response(p: PaperTradingPosition) -> dict:
    holding_days = 0
    if p.opened_at:
        now = datetime.now(timezone.utc)
        opened = to_utc(p.opened_at)
        holding_days = max(0, (now - opened).days)
    return {
        "id": p.id,
        "stock_symbol": p.stock_symbol,
        "stock_market": p.stock_market,
        "stock_name": p.stock_name or "",
        "quantity": p.quantity,
        "entry_price": p.entry_price,
        "stop_loss": p.stop_loss,
        "target_price": p.target_price,
        "current_price": p.current_price,
        "unrealized_pnl": round(p.unrealized_pnl or 0, 2),
        "unrealized_pnl_pct": round(
            ((p.current_price - p.entry_price) / p.entry_price * 100)
            if p.current_price and p.entry_price > 0 else 0, 2
        ),
        "status": p.status,
        "signal_run_id": p.signal_run_id,
        "signal_snapshot_date": p.signal_snapshot_date or "",
        "signal_action": p.signal_action or "",
        "strategy_code": p.strategy_code or "",
        "holding_days": holding_days,
        "opened_at": _format_dt(p.opened_at),
        "closed_at": _format_dt(p.closed_at),
        "updated_at": _format_dt(p.updated_at),
    }


def _trade_response(t: PaperTradingTrade) -> dict:
    return {
        "id": t.id,
        "stock_symbol": t.stock_symbol,
        "stock_market": t.stock_market,
        "stock_name": t.stock_name or "",
        "quantity": t.quantity,
        "entry_price": t.entry_price,
        "exit_price": t.exit_price,
        "pnl": round(t.pnl, 2),
        "pnl_pct": round(t.pnl_pct, 2),
        "exit_reason": t.exit_reason,
        "signal_run_id": t.signal_run_id,
        "signal_snapshot_date": t.signal_snapshot_date or "",
        "strategy_code": t.strategy_code or "",
        "holding_days": t.holding_days or 0,
        "opened_at": _format_dt(t.opened_at),
        "closed_at": _format_dt(t.closed_at),
    }


@router.get("/account")
def get_account(
    market: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """当前用户的模拟盘账户(2026-09-08 T6: 每用户一份, 互不可见)。"""
    acc = ENGINE._get_or_create_account(db, user.id)
    return _account_summary(db, acc, market if market in ALL_MARKETS else None)


@router.get("/positions")
def list_positions(
    status: str = "open",
    market: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = db.query(PaperTradingPosition).filter(
        PaperTradingPosition.user_id == user.id
    )
    if status != "all":
        query = query.filter(PaperTradingPosition.status == status)
    if market in ALL_MARKETS:
        query = query.filter(PaperTradingPosition.stock_market == market)
    rows = query.order_by(PaperTradingPosition.opened_at.desc()).all()
    return [_position_response(p) for p in rows]


@router.get("/trades")
def list_trades(
    limit: int = 50,
    offset: int = 0,
    market: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    base = db.query(PaperTradingTrade).filter(PaperTradingTrade.user_id == user.id)
    if market in ALL_MARKETS:
        base = base.filter(PaperTradingTrade.stock_market == market)
    total = base.count()
    rows = (
        base.order_by(PaperTradingTrade.closed_at.desc(), PaperTradingTrade.id.desc())
        .offset(max(0, offset))
        .limit(max(1, min(limit, 200)))
        .all()
    )
    return {
        "total": total,
        "items": [_trade_response(t) for t in rows],
    }


@router.get("/metrics")
def get_metrics(
    market: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    acc = ENGINE._get_or_create_account(db, user.id)
    mkt = market if market in ALL_MARKETS else None

    return _portfolio(db, acc, mkt, include_metrics=True)


@router.get("/diagnostics")
def get_diagnostics(user: User = Depends(get_current_user)):
    """组合诊断(只读):集中度/市场与策略分布/风险提示。仅当前用户持仓。"""
    return diagnose_paper_portfolio(user_id=user.id)


@router.get("/backends")
def get_backends():
    """可用回测后端探测(builtin 永远可用;vectorbt/rqalpha/qlib 视安装情况)。"""
    return available_backends()


@router.post("/account/toggle")
def toggle_account(
    body: ToggleBody,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    acc = ENGINE._get_or_create_account(db, user.id)
    acc.enabled = body.enabled
    db.commit()
    db.refresh(acc)
    return _account_summary(db, acc, None)


@router.post("/account/reset")
def reset_account(user: User = Depends(get_current_user)):
    result = ENGINE.reset_account(user.id)
    if not result.get("ok"):
        raise HTTPException(500, "重置失败")
    return {"ok": True}


@router.post("/positions/{position_id}/close")
async def close_position(position_id: int, user: User = Depends(get_current_user)):
    result = await ENGINE.close_position_manual_async(position_id, user.id)
    if not result.get("ok"):
        raise HTTPException(400, result.get("error", "平仓失败"))
    return {"ok": True}


@router.post("/account/settings")
def update_settings(
    body: UpdateSettingsBody,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    acc = ENGINE._get_or_create_account(db, user.id)
    if not acc:
        raise HTTPException(404, "模拟盘账户不存在")

    if body.market_allocations is not None:
        alloc = normalize_allocations(body.market_allocations)
        total = sum(alloc.values())
        if total > 1.0 + 1e-9:
            raise HTTPException(400, f"投资比例合计不能超过 100%（当前 {round(total * 100)}%）")
        acc.market_allocations = alloc
        # 同步派生 excluded_markets（比例 0 即排除），兼容旧读取
        acc.excluded_markets = [m for m in ALL_MARKETS if alloc.get(m, 0.0) <= 0]
    elif body.excluded_markets is not None:
        valid = {"CN", "HK", "US"}
        acc.excluded_markets = [m for m in body.excluded_markets if m in valid]

    if body.initial_capital is not None and body.initial_capital > 0:
        delta = body.initial_capital - (acc.initial_capital or 0.0)
        acc.initial_capital = body.initial_capital
        acc.current_capital = (acc.current_capital or 0.0) + delta
        if acc.peak_capital is None or acc.current_capital > acc.peak_capital:
            acc.peak_capital = acc.current_capital

    db.commit()
    db.refresh(acc)
    return _account_summary(db, acc, None)


@router.post("/scan")
async def manual_scan(_owner: User = Depends(require_owner)):
    """手动触发一次模拟盘扫描（建仓 + 平仓检查）。

    P1(audit-20260915): 全账户扫描属高权限写操作, 仅 owner 可触发。
    """
    result = await ENGINE.scan_once()
    return result


# ---------------------------------------------------------------------------
# 跟单通知设置
# ---------------------------------------------------------------------------

_NOTIFY_KEYS = [
    "pt_notify_enabled",
    "pt_notify_channel_ids",
    "pt_notify_realtime",
    "pt_notify_premarket",
    "pt_notify_summary",
]

_NOTIFY_DEFAULTS = {
    "pt_notify_enabled": "false",
    "pt_notify_channel_ids": "",
    "pt_notify_realtime": "true",
    "pt_notify_premarket": "true",
    "pt_notify_summary": "true",
}


@router.get("/notify-settings")
def get_notify_settings(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """返回当前通知配置 + 可用渠道列表。

    C3(2026-09-09): 渠道列表按归属过滤(自己的 + 全局), 此前列全库渠道。
    """
    rows = db.query(AppSettings).filter(AppSettings.key.in_(_NOTIFY_KEYS)).all()
    settings = dict(_NOTIFY_DEFAULTS)
    for r in rows:
        settings[r.key] = r.value or _NOTIFY_DEFAULTS.get(r.key, "")

    channels = (
        scoped(db.query(NotifyChannel), user)
        .filter(NotifyChannel.enabled.is_(True))
        .all()
    )
    channel_list = [
        {"id": ch.id, "name": ch.name, "type": ch.type, "is_default": ch.is_default}
        for ch in channels
    ]

    return {"settings": settings, "channels": channel_list}


class NotifySettingsBody(BaseModel):
    pt_notify_enabled: str | None = None
    pt_notify_channel_ids: str | None = None
    pt_notify_realtime: str | None = None
    pt_notify_premarket: str | None = None
    pt_notify_summary: str | None = None


@router.post("/notify-settings")
def update_notify_settings(
    body: NotifySettingsBody,
    db: Session = Depends(get_db),
    _owner: User = Depends(require_owner),
):
    """更新通知配置(全局配置, 仅 owner)。"""
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    for key, value in updates.items():
        row = db.query(AppSettings).filter(AppSettings.key == key).first()
        if row:
            row.value = value
        else:
            db.add(AppSettings(key=key, value=value, description=f"模拟盘通知配置: {key}"))
    db.commit()
    return get_notify_settings(db)


@router.post("/notify-test")
async def test_notify():
    """发送测试通知。"""
    from src.core.paper_trading_notifier import send_test_notification
    result = await send_test_notification()
    if not result.get("success"):
        raise HTTPException(400, result.get("error", "发送失败"))
    return {"ok": True}


@router.post("/premarket-plan")
async def trigger_premarket_plan():
    """手动触发盘前计划通知。"""
    from src.core.paper_trading_notifier import send_premarket_plan
    await send_premarket_plan()
    return {"ok": True}


@router.post("/daily-summary")
async def trigger_daily_summary():
    """手动触发日终摘要通知。"""
    from src.core.paper_trading_notifier import send_daily_summary
    await send_daily_summary()
    return {"ok": True}
