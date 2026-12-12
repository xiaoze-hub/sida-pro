"""日 K 收盘突破观察。选择不是成交；判定只用事前冻结的阈值。"""
from __future__ import annotations

import hmac
import json
import math
from datetime import date, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from src.core import decision_hypothesis as journal
from src.core import market_fact_readiness as facts
from src.core.trading_calendar import next_trading_day

KIND = "chart_breakout"
ALGO = "chart.close_above_high.v1"
CHOICES = {"adopt": "采纳", "reject": "拒绝", "ignore": "忽略", "unknown": "未知"}
def proof_of(key: bytes, uid: Any, symbol: str, digest: str, receipt: dict[str, Any]) -> str:
    """证明 = 密钥(由 web 层注入的 JWT 密钥) + 本人 + 标的 + 摘要 + 回执。

    密钥必须来自**跨进程稳定**的配置：进程随机密钥在多 worker 下会让「读证据」与
    「提交选择」落到不同进程而永远 409。
    """
    return hmac.new(key, f"{uid}|{symbol}|{digest}|{receipt}".encode(), sha256).hexdigest()


def receipt(conn: Connection, day: date, now: datetime) -> dict[str, Any] | None:
    report = facts.assess_dataset(conn, "daily_k", as_of=now, purpose="market_overview", target=day)
    if (not report.decision_allowed or report.trade_date != day.isoformat()
            or not report.visible_at or not report.collected_at or report.revision is None):
        return None
    return {"collected_at": report.collected_at, "visible_at": report.visible_at, "revision": report.revision}


def recent(conn: Connection, scope: str, symbol: str) -> list[dict[str, Any]]:
    rows = conn.execute(text("""
        SELECT h.trade_date, h.status, h.status_reason, h.revision, h.deadline, h.event_count,
               e.snapshot_json, e.visible_at, e.id
        FROM decision_hypothesis h JOIN decision_evidence_event e ON e.hypothesis_id=h.id
        WHERE h.scope=:scope AND e.scope=h.scope AND h.signal_kind=:kind AND h.symbol=:symbol
          AND e.event_type IN ('first_seen','revised') AND e.source='chart_review'
        ORDER BY h.trade_date DESC, e.seq DESC LIMIT 2
    """), {"scope": scope, "kind": KIND, "symbol": symbol}).mappings()
    return [dict(row) | {"snapshot": json.loads(row["snapshot_json"])} for row in rows]


def _daily(conn: Connection, symbol: str, day: date) -> dict[str, float] | None:
    # 与收盘就绪度同源同日；缺该日或质量不合格即未知，不用相邻日的行替代停牌日。
    rows = conn.execute(text("""
        SELECT high, close FROM klines WHERE symbol=:s AND market='CN' AND period='1d'
        AND source='tq' AND adjust='qfq' AND ts >= :lo AND ts < :hi
        AND quality_flag=1 AND volume > 0 LIMIT 2
    """), {"s": symbol, **facts._day_bounds(day)}).mappings().all()
    if len(rows) != 1 or not all(p is not None and math.isfinite(p) and p > 0 for p in rows[0].values()):
        return None
    return dict(rows[0]) if rows[0]["high"] >= rows[0]["close"] else None


def review(engine: Engine, *, key: bytes, uid: Any, symbol: str, digest: str, bars: list[dict],
           source: str = "unknown",
           proof: str | None = None, choice: str | None = None, revision: int | None = None) -> dict[str, Any]:
    scope = journal.user_scope(uid)
    now = datetime.fromisoformat(journal.now_cst())
    day = facts.last_closed_session(now)
    deadline = next_trading_day(day)
    dates = [b["date"] for b in bars]
    if not dates or dates != sorted(set(dates)) or dates[-1] > now.date().isoformat():
        raise journal.HypothesisError("图表日期异常")
    if day.isoformat() not in dates:
        raise journal.HypothesisError(f"无数据：缺 {day} 已收盘日线")
    bar = bars[dates.index(day.isoformat())]
    prices = {key: bar.get(key) for key in ("open", "high", "low", "close")}
    if (bar.get("partial", False) is not False or bar.get("source") not in (None, "pg", "tencent")
            or not all(type(p) in (int, float) and math.isfinite(p) and p > 0 for p in prices.values())
            or not all(prices["low"] <= prices[k] <= prices["high"] for k in ("open", "close"))):
        raise journal.HypothesisError("日线未定型或价格不可核验")
    with engine.begin() as conn:
        batch = receipt(conn, day, now)
        if not batch:
            raise journal.HypothesisError("无数据：收盘批次未就绪，暂停判断")
        previous = recent(conn, scope, symbol)
        latest = previous[0] if previous else None
        current = latest if latest and latest["trade_date"] == day.strftime("%Y%m%d") else None
        version = current["revision"] if current else 0
        snapshot = {"digest": digest, "symbol": symbol, "date": day.isoformat(), "level": prices["high"],
                    "deadline": deadline.isoformat(), "prices": prices, "source": source,
                    "adjust": "qfq", "receipt": batch, "rule": ALGO}
        expected = proof_of(key, uid, symbol, digest, batch)
        if choice is not None:
            if choice not in CHOICES or revision != version or not proof or not hmac.compare_digest(
                    proof, str(current["snapshot"].get("proof") if current else expected)):
                raise journal.RevisionConflictError("选择凭证已变化，请重读")
            if current and (current["status"] != "open" or current["snapshot"]["choice"] == choice):
                raise journal.RevisionConflictError("该判断已核验或选择未变化，请刷新")
            reason = f"{CHOICES[choice]} · {deadline} 收盘 > {prices['high']} 元为突破，否则未突破"
            if current:
                reason = f"选择由{CHOICES[current['snapshot']['choice']]}改为{CHOICES[choice]}"
            event = {"event_type": "first_seen" if not current else "revised", "actor": scope,
                     "source": "chart_review",
                     "reason": reason,
                     "algorithm": ALGO, "visible_at": now.isoformat(), "as_of": day.isoformat(),
                     "snapshot": snapshot | {"choice": choice, "proof": expected}}
            journal.record_events(engine, connection=conn, signal_kind=KIND, symbol=symbol,
                                  scope=scope, origin="rule", trade_date=day.isoformat(),
                                  algorithm=ALGO, expected_revision=version, deadline=deadline.isoformat(),
                                  observe=True, events=[event])
            current = recent(conn, scope, symbol)[0]
            version = current["revision"]
        snapshot |= {"choice": current["snapshot"]["choice"] if current else "unknown",
                    "proof": (current["snapshot"].get("proof") if current else None) or expected}
        prior = None
        if latest and latest["trade_date"] != day.strftime("%Y%m%d"):
            old = latest["snapshot"]
            prior = {"date": old["date"], "level": old["level"], "close": old["prices"]["close"],
                     "choice": old["choice"], "deadline": latest["deadline"], "status": latest["status"],
                     "reason": latest["status_reason"], "changed": old["digest"] != digest or old["receipt"] != batch,
                     "close_delta": round(prices["close"] - old["prices"]["close"], 4)}
        return snapshot | {"revision": version, "registered": current is not None,
                           "previous": prior, "owner": str(uid)}


def verify_due(engine: Engine, as_of: str, limit: int) -> dict[str, int]:
    now = datetime.fromisoformat(journal.now_cst())
    closed = min(facts.last_closed_session(now).isoformat(), journal._settlement_day(as_of))
    result = {"verified": 0, "pending": 0, "errors": 0}
    with engine.connect() as conn:
        ids = conn.execute(text("""
            SELECT id FROM decision_hypothesis WHERE signal_kind=:kind AND status='open'
              AND algorithm=:algo AND scope LIKE 'user:%' AND deadline <= :day
            ORDER BY deadline DESC, id LIMIT :lim
        """), {"day": closed, "lim": limit, "kind": KIND, "algo": ALGO}).scalars().all()
    receipts: dict[date, dict | None] = {}
    for hid in ids:
        try:
            with engine.begin() as conn:
                h = journal._load_hypothesis(conn, hid, engine=engine, lock=True)
                if h["status"] != "open" or h["deadline"] > closed:
                    continue
                row = conn.execute(text("""
                    SELECT id, snapshot_json, visible_at FROM decision_evidence_event
                    WHERE hypothesis_id=:hid AND seq=:seq AND source='chart_review' AND scope=:scope
                """), {"hid": hid, "seq": h["event_count"], "scope": h["scope"]}).mappings().one()
                snap = json.loads(row["snapshot_json"])
                day = date.fromisoformat(snap["date"])
                end = next_trading_day(day)
                if (h["deadline"] != end.isoformat() or h["deadline"] != snap["deadline"]
                        or snap["symbol"] != h["symbol"] or snap["rule"] != ALGO
                        or row["visible_at"] is None or row["visible_at"] >= f"{end}T15:00:00+08:00"):
                    raise journal.HypothesisError("基准与期限冲突")
                if end not in receipts:
                    receipts[end] = receipt(conn, end, now)
                anchor = _daily(conn, h["symbol"], day)
                outcome = _daily(conn, h["symbol"], end)
                if (not receipts[end] or not anchor or not outcome or anchor["high"] != snap["level"]
                        or anchor["close"] != snap["prices"]["close"]):
                    result["pending"] += 1
                    continue
                confirmed = outcome["close"] > snap["level"]
                reason = (f"{end} TQ 前复权收盘 {outcome['close']} 元 "
                          f"{'>' if confirmed else '≤'} {snap['level']} 元；"
                          f"{'突破' if confirmed else '未突破'}（非成交）")
                ev = {"source": "tq", "actor": "pipeline:chart_review", "visible_at": now.isoformat(),
                      "as_of": h["deadline"], "reason": reason, "algorithm": ALGO,
                      "snapshot": {"definition_id": row["id"], "digest": snap["digest"], "base": anchor,
                                   "close": outcome["close"], "adjust": "qfq", "receipt": receipts[end]}}
                journal.record_events(engine, connection=conn, signal_kind=KIND, symbol=h["symbol"],
                                      trade_date=h["trade_date"], scope=h["scope"], origin="rule",
                                      expected_revision=h["revision"], algorithm=ALGO,
                                      events=[ev | {"event_type": "support" if confirmed else "counter"},
                                              ev | {"event_type": "confirmed" if confirmed else "invalidated"}])
            result["verified"] += 1
        except Exception as exc:
            journal.logger.warning("图上假设核验失败: %s", type(exc).__name__)
            result["errors"] += 1
    journal.logger.info("收盘核验（限 %s 条）: %s", limit, result)
    return result
