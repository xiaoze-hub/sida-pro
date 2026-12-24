"""上海收盘对账。app_jobs 持久化每次尝试；判重还必须重验主库内容。"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from src.core.timezone import db_now_naive
from src.core.trade_phase import cn_now
from src.core.trading_calendar import is_trading_day, prev_trading_day

logger = logging.getLogger(__name__)
LOCKS = {"market": 12121600, "futures": 12121710}
LABELS = {"market": "日K及市场宽度", "futures": "股指期货"}
MAX_ATTEMPTS = 5


def due(now: datetime) -> tuple[date | None, tuple[str, ...]]:
    local = cn_now(now)
    day = local.date()
    if not is_trading_day(day) or local.time() < time(9, 15):
        return prev_trading_day(day), ("market", "futures")
    if local.time() < time(16):  # 交易中不要用盘中前复权序列修昨日
        return None, ()
    return day, ("market", "futures") if local.time() >= time(17, 10) else ("market",)


def _digest(db: Connection, step: str, day: date) -> str:
    # 明确时区边界；只哈希业务字段，不把重放时间算作数据变更。
    from src.collectors.close_market import _bounds

    digest = hashlib.sha256()
    if step == "market":
        rows = db.execute(text("""
            SELECT DISTINCT ON (symbol) symbol,open,high,low,close,volume,amount,quality_flag FROM klines
            WHERE market='CN' AND period='1d' AND adjust='qfq' AND source IN ('tq','tencent')
              AND ts=:lo ORDER BY symbol, CASE WHEN source='tq' THEN 0 ELSE 1 END
        """), _bounds(day))
        for row in rows:
            digest.update(repr(tuple(row)).encode())
        # 补齐前序缺日后，本日 ADL/分位等派生值也需重算，不能沿用旧成功。
        from src.collectors.market_breadth_series import DEFAULT_DAYS
        result = db.execute(text("SELECT * FROM market_breadth_daily WHERE trade_date<=:day "
                                 "ORDER BY trade_date DESC LIMIT :limit"),
                            {"day": day.isoformat(), "limit": DEFAULT_DAYS + 1})
    else:
        result = db.execute(text("SELECT * FROM index_futures_daily WHERE trade_date=:day ORDER BY product"),
                            {"day": day})
    for row in result.mappings():
        digest.update(repr({k: v for k, v in row.items() if k not in ("id", "updated_at", "created_at")}).encode())
    return digest.hexdigest()


def _notify(step: str, day: date, recovered: bool) -> None:
    try:
        from src.core.notify_center import push_notification
        from src.db.models import User
        from src.db.session import WriteSessionLocal

        with WriteSessionLocal() as db:
            owners = [u.id for u in db.query(User).filter(User.role == "owner", User.is_active.is_(True))]
        title = f"{day} {LABELS[step]}" + ("已恢复" if recovered else "未收全")
        for uid in owners:
            nid = push_notification(title, "主库已核验" if recovered else "不可作为当日完整数据，请检查盘后任务回执。",
                                    category="system", level="info" if recovered else "warning",
                                    source="close_readiness", user_id=uid)
            if nid is None:
                logger.error("收盘通知写入失败 step=%s", step)
        if not owners:
            logger.error("收盘告警无有效 owner step=%s", step)
    except Exception as exc:
        logger.error("收盘通知异常: %s", type(exc).__name__)


def _collect(step: str, day: date) -> dict:
    if step == "futures":
        from src.collectors.cffex_futures import sync_index_futures
        return sync_index_futures(day)
    from src.collectors.close_market import collect
    from src.core.klines_daily_refresh import _save_receipt, refresh_factors

    out = collect(day)
    _save_receipt(out)
    if out["status"] == "complete":
        result = refresh_factors({"coverage_receipt": out})
        out["factor_refresh"] = result["factor_refresh"]
    return out


def _locked(db: Connection, step: str, day: date, now: datetime) -> dict:
    prefix = f"close:{step}:{day}:"
    # 触发时刻不参与键：同一交易日目标的重放命中同一行，靠业务内容指纹判断是否真的完成。
    current = _digest(db, step, day)
    # 键按「交易日+第几次尝试」稳定编号；内容指纹只用于判定上次成功是否仍然成立。
    rows = db.execute(text("SELECT id,status,message,created_at FROM app_jobs WHERE id LIKE :k "
                           "ORDER BY created_at DESC, id DESC"), {"k": prefix + "%"}).mappings().all()
    last = rows[0] if rows else None
    previous: dict[str, Any] = json.loads(last["message"] or "{}") if last else {}
    attempt_no = 1
    key = prefix + "1"
    if last:
        age = (db_now_naive() - last["created_at"]).total_seconds()
        if last["status"] == "running":
            if age < 1800:
                return {"ok": False, "status": "cooldown"}
            db.execute(text("UPDATE app_jobs SET status='failed', error='interrupted' WHERE id=:id"),
                       {"id": last["id"]})  # 上次进程中断：如实记失败
        elif last["status"] == "succeeded":
            if previous.get("digest") == current:
                return {"ok": True, "status": "verified", "trade_date": day.isoformat()}
            attempt_no = int(previous.get("attempt", 0)) + 1
            previous = {}  # 回执指向旧内容 → 新尝试留下诊断，不能复用成功序号
        elif int(previous.get("attempt", 0)) >= MAX_ATTEMPTS and age < 3600:
            return {"ok": False, "status": "exhausted"}
        if last["status"] != "succeeded":
            attempt_no = int(previous.get("attempt", 0)) + 1
        key = prefix + str(attempt_no)
    meta: dict[str, Any] = {"started": now.isoformat(), "trade_date": day.isoformat(), "attempt": attempt_no}
    db.execute(text("""
        INSERT INTO app_jobs(id,kind,label,status,message,created_at,updated_at)
        VALUES(:id,:kind,:label,'running',:msg,:at,:at)
        ON CONFLICT(id) DO UPDATE SET status='running', message=EXCLUDED.message,
            error='', updated_at=EXCLUDED.updated_at, finished_at=NULL
    """), {"id": key, "kind": "index_futures_daily" if step == "futures" else "market_close_daily",
           "label": LABELS[step], "msg": json.dumps(meta), "at": db_now_naive()})
    db.commit()  # 先落 running 再调用，崩溃不静默；会话锁仍在，网络请求不持有事务
    try:
        out = _collect(step, day)
        ok = out.get("ok") is True and out.get("trade_date") == day.isoformat()
        meta["finished"] = cn_now().isoformat()
        meta.update({k: out[k] for k in ("expected_count", "valid_count", "directional_count", "amount_count",
                                         "breadth_count", "errors", "status", "missing_count",
                                         "missing_reasons", "missing_sample", "zero_trade", "inactive",
                                         "halted", "list_count", "amount_missing_count", "amount_missing_sample",
                                         "breadth_status", "exceptions", "factor_refresh", "universe_sha256") if k in out})
        if ok:
            # 采集后必须重算指纹: 存采集前的值会让下一次运行永远判"内容变了",
            # 于是每个交易日白跑一遍全市场采集(实测约 5.5k 标的)。
            db.rollback()  # 采集走独立连接, 先结束本连接旧事务才能读到新提交
            meta["digest"] = _digest(db, step, day)
    except Exception as exc:
        db.rollback()
        logger.error("收盘采集失败 date=%s step=%s type=%s", day, step, type(exc).__name__)
        ok = False
        meta["failure_type"] = type(exc).__name__
    meta["fails"] = 0 if ok else int(previous.get("fails", 0)) + 1
    db.execute(text("""
        UPDATE app_jobs SET status=:status, progress=100, message=:msg, error=:error,
            finished_at=:at, updated_at=:at WHERE id=:id
    """), {"id": key, "status": "succeeded" if ok else "failed", "msg": json.dumps(meta, ensure_ascii=False),
           "error": "" if ok else "close_unverified", "at": db_now_naive()})
    db.commit()
    # 只有进入失败、从失败恢复这两个边沿各通知一次。
    # 连续第二次失败才告警；仍坏着不重复；从失败恢复补一条。
    if (not ok and meta["fails"] == 2) or (ok and int(previous.get("fails", 0)) >= 2):
        _notify(step, day, ok)
    return {**meta, "ok": ok, "status": "succeeded" if ok else "failed"}


def attempt(step: str, now: datetime) -> dict:
    from src.db.session import engine

    day, steps = due(now)
    if not day or step not in steps:
        return {"ok": False, "status": "not_due"}
    key = {"key": LOCKS[step]}
    with engine.connect() as db:
        if not db.scalar(text("SELECT pg_try_advisory_lock(:key)"), key):
            return {"ok": False, "status": "busy"}
        try:
            return _locked(db, step, day, now)
        finally:
            try:
                db.rollback()
                if not db.scalar(text("SELECT pg_advisory_unlock(:key)"), key):
                    raise RuntimeError("close_lock_lost")
            except Exception:
                db.invalidate()  # 绝不把可能持有会话锁的连接还给池
                raise


def run_due(now: datetime | None = None) -> dict:
    from src.db.dialect import is_postgres

    if not is_postgres():
        return {"skipped": "requires_postgres"}
    local = cn_now(now)
    try:
        day, steps = due(local)
    except Exception:
        logger.error("收盘对账交易日历不可用")
        return {"ok": False, "status": "calendar_unverified"}
    result = {}
    for step in steps:
        try:
            result[step] = attempt(step, local)
        except Exception as exc:
            logger.error("收盘对账异常 step=%s type=%s", step, type(exc).__name__)
            result[step] = {"ok": False, "status": "unverified"}
        log = logger.info if result[step]["ok"] else logger.warning
        receipt = result[step]
        log("收盘对账 date=%s step=%s status=%s attempt=%s valid=%s expected=%s missing=%s reasons=%s type=%s",
            day, step, receipt.get("status"), receipt.get("attempt"), receipt.get("valid_count"),
            receipt.get("expected_count"), receipt.get("missing_count"), receipt.get("missing_reasons"),
            receipt.get("failure_type"))
    return result
