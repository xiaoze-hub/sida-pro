"""收盘数据的「死人不报警」兜底(2026-12-12, P0)。

为什么需要它: 收盘对账只在调度器存活时才会尝试。调度器只跑在选主成功的 worker,
一旦 leader 进程退出、租约无人接手、或容器反复重启, 定时任务**一次都不会触发** ——
于是没有任何失败回执, 也就不会告警, 界面上的 /api/health 依然是 200。

判定与告警口径:
- 只在交易日、且已过 `GRACE`(默认 18:40 CST, 给收盘对账留出窗口)才判;
- 证据只看主库: 当日 `klines` 有效根数与宽度行是否齐全, 不看任务是否"跑过";
- 未收齐 → 每个交易日**只告警一次**(Redis NX 去重, 多 worker 不重复推);
- 读取失败 → 记为 unknown 并告警, 绝不把"读不到"当成"已收齐"。
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import date, datetime, time

from sqlalchemy import text

from src.core.trade_phase import cn_now
from src.core.trading_calendar import is_trading_day, prev_trading_day

logger = logging.getLogger(__name__)

GRACE = time(18, 40)
MIN_KLINES = 5000
CHECK_INTERVAL = 1800
DEDUPE_TTL = 86400


def required_day(now: datetime) -> date:
    """已过宽限期 → 今天; 未过 → 上一个交易日(昨天该收的)。"""
    local = cn_now(now)
    day = local.date()
    if not is_trading_day(day):
        return prev_trading_day(day)
    return day if local.time() >= GRACE else prev_trading_day(day)


def inspect(db, day: date) -> dict:
    """主库证据: 日K根数 + 宽度行家数。缺一项就算未收齐。"""
    try:
        from src.collectors.close_market import _bounds  # 与收盘采集同一交易日边界

        bars = db.execute(
            text("SELECT COUNT(DISTINCT symbol) FROM klines WHERE market='CN' AND period='1d' "
                 "AND adjust='qfq' AND source IN ('tq','tencent') AND ts=:lo"),
            _bounds(day),
        ).scalar() or 0
        breadth = db.execute(
            text("SELECT symbols, up_count, down_count FROM market_breadth_daily WHERE trade_date=:d"),
            {"d": day.isoformat()},
        ).first()
    except Exception as exc:  # noqa: BLE001 — 读不到不许当收齐
        return {"ok": False, "status": "unknown", "reason": type(exc).__name__, "day": day.isoformat()}
    counted = int(breadth[0]) if breadth and breadth[0] else 0
    consistent = bool(breadth) and counted >= MIN_KLINES
    return {
        "ok": bool(bars >= MIN_KLINES and consistent),
        "status": "complete" if bars >= MIN_KLINES and consistent else "missing",
        "klines": int(bars),
        "breadth_symbols": counted,
        "day": day.isoformat(),
    }


def _notify_once(day: date, state: dict) -> bool:
    """同一交易日只告警一次; Redis 不可用时宁可不发, 也不重复轰炸。"""
    try:
        import redis

        client = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                      socket_connect_timeout=2, socket_timeout=2)
        if not client.set(f"sida:close_watchdog:{day.isoformat()}", "1", nx=True, ex=DEDUPE_TTL):
            return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("[收盘看门狗] Redis 去重不可用, 本轮不推: %s", type(exc).__name__)
        return False
    try:
        from src.core.notify_center import push_notification
        from src.db.models import User
        from src.db.session import SessionLocal

        with SessionLocal() as db:
            owners = [u.id for u in db.query(User).filter(User.role == "owner", User.is_active.is_(True))]
        detail = (f"日K {state.get('klines')} 只 / 宽度 {state.get('breadth_symbols')} 只, "
                  f"状态 {state.get('status')}, 证据 {state.get('reason') or '主库读数'}")
        for uid in owners:
            push_notification(f"{day} 收盘数据未收齐", f"调度器可能没有运行。{detail}",
                              category="system", level="warning",
                              source="close_watchdog", user_id=uid)
        if not owners:
            logger.error("[收盘看门狗] 无有效 owner 可通知")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("[收盘看门狗] 通知失败: %s", type(exc).__name__)
        return False


def check(now: datetime | None = None) -> dict:
    from src.db.session import SessionLocal

    local = cn_now(now)
    day = required_day(local)
    if not is_trading_day(day):
        return {"skipped": "non_trading_day", "day": day.isoformat()}
    with SessionLocal() as db:
        state = inspect(db, day)
    if state["ok"]:
        return {**state, "notified": False}
    notified = _notify_once(day, state)
    logger.error("[收盘看门狗] %s 未收齐: %s notified=%s", day, state, notified)
    return {**state, "notified": notified}


def start_in_thread() -> None:
    """每个 worker 都起; 判定与去重保证不会重复告警。"""
    if (os.getenv("SIDA_CLOSE_WATCHDOG") or "").strip() == "0":
        return

    def loop() -> None:
        import time as _t

        _t.sleep(60)  # 避开启动高峰
        while True:
            try:
                check()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[收盘看门狗] 巡检异常: %s", type(exc).__name__)
            _t.sleep(CHECK_INTERVAL)

    threading.Thread(target=loop, daemon=True, name="close-watchdog").start()
    logger.info("[收盘看门狗] 已启动(%ss 一轮)", CHECK_INTERVAL)
