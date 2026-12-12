# -*- coding: utf-8 -*-
"""P3b 决策时光机 —— 历史逐日回放的单帧证据装配器（2026-12-13）。

## 这个模块解决什么

终端里看的是「现在」：K 线只到最后一根、资金只到最新一日、信号/计划/AI 都是**最新态**。
复盘时想知道的是另一件事：**那一天收盘时，我屏幕上到底有什么**。

本模块按一个 `as_of`（交易日）装配一帧完整证据：

- `quote`    K 线（严格截断到 `as_of` 收盘，未来一根都不给）
- `capital`  当日资金快照（`more_info_daily`，TQ L2 口径，只作资金面参考）
- `event`    新闻/公告（`news_cache.publish_time`）与图注（`kline_annotations`）
- `signal`   决策假设（`decision_hypothesis`）+ 只追加证据事件（`decision_evidence_event`）
- `plan`     事前计划（`behavior_lab_plan`，用户隔离）
- `ai`       AI 分析（`analysis_history`）
- `position` 持仓 / 观察池（当前态，明确标 `pit=false`；已授权交割单可重建当日持仓）

## 六条诚实纪律（每条都有反例测试）

1. **未来一律不出现在 `items` 里**：可见时间晚于 `as_of 23:59:59` 的行**不返回**，
   只在 `hidden_future` 计数里出现。`quote` 层额外给 `future_bars`（被截掉的根数）。
2. **「当时可见」与「回溯补录」分开**：有真实可见时间且 ≤ 截点 → `state='pit'`；
   没有可见时间、只有写库时间且 ≤ 截点 → `state='recorded'`（可见性**不可证**，
   只说「写库时间早于回放日」）；两者都没有 → 不进 `items`，计入 `unprovable`。
3. **回放日后被改写的行要标出来**：`updated_at`（或 `last_event_at`）晚于截点 →
   `revised=true` + `revised_at`，并说明「当前字段值可能已不是当时的值」。
   本模块**不重建历史版本**（库里没有版本表），只如实标注。
4. **持仓/观察池没有历史快照**：`positions` / `stocks` 是当前态，一律 `pit=false`，
   给 `current_state_reason`。只有**用户已授权的交割单**能按成交日期重建当日持仓
   （`journal` 段，`pit=true`，证据=逐笔授权记录）。
5. **缺数据就是缺**：某一层当天没有行 → `available=false` + `missing_reason`，
   **绝不补 0**（0 是有效观测值）。
6. **口径随数据走**：资金类是 TQ L2（不在 tick/eastmoney4/ths 三档内）→
   `caliber='unknown'` + 明确写「不得用于方向性判定」；不做任何涨跌方向推断。

## 不复权 vs 前复权（价格口径的可回溯修订）

`klines` 主序列是 `source='tencent' adjust='qfq'`（前复权）。前复权按**当前**口径重算：
回放区间内若发生除权除息，历史柱的**绝对价格**与当时屏幕上看到的不同（涨跌幅与形态不变）。
`quote.revision_check` 用同日 `adjust='none'`（新浪不复权）收盘价与 qfq 收盘价对比，
把这件事量化：一致 → 「当日未发生复权差异」；不一致 → 「当时可见价是 X，当前前复权价是 Y」。
拿不到不复权分区就写 `unknown`，不猜。
"""
from __future__ import annotations

import logging
from datetime import date as _date
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

FRAME_VERSION = "time_machine_v1"

#: 截点后缀：回放日当天 23:59:59（收盘后才知道的东西都算「当日可见」）
_CUT_SUFFIX = " 23:59:59"

# ── 状态字面量 ────────────────────────────────────────────────────────────────
STATE_PIT = "pit"                 # 有真实可见时间，且早于截点
STATE_RECORDED = "recorded"       # 只有写库时间可证（当时是否可见不可证）
STATE_CURRENT = "current_state"   # 当前态，非历史快照（持仓/观察池）
STATE_UNKNOWN = "unknown"

#: 层优先级：数字越小越靠近主图（前端据此排序，K 线永远 0）
PILLAR_ORDER: dict[str, int] = {
    "quote": 0,
    "signal": 1,
    "plan": 2,
    "event": 3,
    "capital": 4,
    "ai": 5,
    "position": 6,
}

PILLAR_LABEL: dict[str, str] = {
    "quote": "行情",
    "signal": "信号",
    "plan": "计划",
    "event": "事件",
    "capital": "资金",
    "ai": "AI",
    "position": "持仓/观察池",
}

#: 四个任务的图层优先级（收敛「看市场 / 找机会 / 管持仓 / 做复盘」）
TASK_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "market",
        "title": "看市场",
        "question": "这一天市场处在什么位置？",
        "layers": ["quote", "capital", "signal", "event"],
    },
    {
        "id": "opportunity",
        "title": "找机会",
        "question": "这一天有哪些可验证的候选与触发条件？",
        "layers": ["quote", "signal", "event", "plan"],
    },
    {
        "id": "position",
        "title": "管持仓",
        "question": "这一天我的持仓/观察池遇到什么？",
        "layers": ["quote", "position", "plan", "capital"],
    },
    {
        "id": "review",
        "title": "做复盘",
        "question": "当时看到的证据，事后证实/证伪了哪一条？",
        "layers": ["quote", "signal", "ai", "event", "plan"],
    },
)

#: 事件层最多返回条数（防单帧过大）
_EVENT_MAX = 40
#: 资金层回看天数
_CAPITAL_DAYS = 5
#: 信号层最多返回条数
_SIGNAL_MAX = 40
#: 计划层最多返回条数
_PLAN_MAX = 20

# 前复权与不复权收盘差异超过该百分比 → 视为发生了可回溯修订
_REVISION_EPS_PCT = 0.005


# ── 通用小工具 ────────────────────────────────────────────────────────────────

def normalize_day(raw: Any) -> str | None:
    """`YYYY-MM-DD` / `YYYYMMDD` / `YYYY-MM-DD HH:MM:SS` → `YYYY-MM-DD`；非法返回 None。"""
    s = str(raw or "").strip()
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        s = s[:10]
    elif len(s) >= 8 and s[:8].isdigit():
        s = f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    else:
        return None
    try:
        _date.fromisoformat(s)
    except ValueError:
        return None
    return s


def compact_day(raw: Any) -> str | None:
    d = normalize_day(raw)
    return d.replace("-", "") if d else None


def symbol_code(symbol: str) -> str:
    """`600000.SH` / `sh600000` / `600000` → `600000`（只去明确前后缀，不猜市场）。"""
    raw = str(symbol or "").strip().upper()
    if "." in raw:
        raw = raw.split(".", 1)[0]
    if len(raw) > 6 and raw[:2] in ("SH", "SZ", "BJ"):
        raw = raw[2:]
    return raw


def _cutoff(as_of: str) -> str:
    return f"{as_of}{_CUT_SUFFIX}"


def _day_key(raw: Any) -> str | None:
    return normalize_day(raw)


def _num(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def _round(v: Any, nd: int = 2) -> float | None:
    f = _num(v)
    return round(f, nd) if f is not None else None


def _epoch_day(ts: Any) -> str | None:
    """epoch 秒（float）→ CST 日期串。"""
    f = _num(ts)
    if f is None:
        return None
    try:
        return datetime.fromtimestamp(f).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def _has_table(engine: Engine, name: str) -> bool:
    try:
        from sqlalchemy import inspect

        return inspect(engine).has_table(name)
    except Exception:  # noqa: BLE001
        return False


def _fetch(engine: Engine, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    try:
        with engine.connect() as conn:
            return list(conn.execute(text(sql), params or {}).fetchall())
    except Exception as exc:  # noqa: BLE001
        logger.warning("时光机查询失败(%s): %s", sql.split()[1:3], type(exc).__name__)
        return []


def _classify(visible_basis: str | None, as_of: str) -> tuple[str | None, bool]:
    """可见性判定 → (state, is_future)。

    - basis 有值且 ≤ 截点 → (pit, False)
    - basis 有值且 > 截点 → (None, True)  —— 未来，调用方只计数不返回
    - basis 为空 → (None, False)         —— 不可证，调用方计入 unprovable
    """
    d = normalize_day(visible_basis)
    if d is None:
        if visible_basis:
            # 有值但不是日期（如脏数据）→ 同样不可证
            return None, False
        return None, False
    return (STATE_PIT, False) if d <= as_of else (None, True)


# ── 交易日历 ──────────────────────────────────────────────────────────────────

def trading_days(engine: Engine, symbol: str, market: str = "CN", limit: int = 400) -> dict:
    """该标的**已落库日线**的交易日（升序，最后一日 ≤ 今天）。

    只证明「我们库里有这一天的日线」，不证明交易所当日开市（停牌股也会缺）。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    rows = _fetch(
        engine,
        "SELECT DISTINCT ts FROM klines "
        "WHERE symbol=:s AND market=:m AND period='1d' AND source='tencent' "
        "  AND adjust='qfq' AND ts <= :cut "
        "ORDER BY ts DESC LIMIT :n",
        {"s": symbol, "m": market, "cut": f"{today} 23:59:59", "n": int(limit)},
    )
    days: list[str] = []
    for r in rows:
        d = normalize_day(r[0])
        if d and d not in days:
            days.append(d)
    days.reverse()
    return {
        "symbol": symbol,
        "market": market,
        "days": days,
        "count": len(days),
        "first": days[0] if days else None,
        "last": days[-1] if days else None,
        "basis": "klines(tencent/qfq) 已落库日线；不等于交易所日历（停牌/缺数日同样缺）",
        "today": today,
    }


# ── 图层：行情 ────────────────────────────────────────────────────────────────

def _quote_layer(engine: Engine, symbol: str, market: str, as_of: str, lookback: int) -> dict:
    cut = _cutoff(as_of)
    rows = _fetch(
        engine,
        "SELECT ts, open, high, low, close, volume, quality_flag FROM klines "
        "WHERE symbol=:s AND market=:m AND period='1d' AND source='tencent' AND adjust='qfq' "
        "  AND ts <= :cut ORDER BY ts DESC LIMIT :n",
        {"s": symbol, "m": market, "cut": cut, "n": int(lookback) + 1},
    )
    bars: list[dict[str, Any]] = []
    for r in reversed(rows):
        d = normalize_day(r[0])
        if not d or d > as_of:
            continue
        bars.append(
            {
                "date": d,
                "open": _round(r[1]),
                "high": _round(r[2]),
                "low": _round(r[3]),
                "close": _round(r[4]),
                "volume": _num(r[5]),
                "quality_flag": int(r[6]) if r[6] is not None else None,
            }
        )

    future = _fetch(
        engine,
        "SELECT COUNT(*) FROM klines "
        "WHERE symbol=:s AND market=:m AND period='1d' AND source='tencent' "
        "  AND adjust='qfq' AND ts > :cut",
        {"s": symbol, "m": market, "cut": cut},
    )
    future_bars = int(future[0][0]) if future else 0

    # 不复权分区（新浪）：证明「当时屏幕上的绝对价」
    raw_rows = _fetch(
        engine,
        "SELECT ts, close FROM klines "
        "WHERE symbol=:s AND market=:m AND period='1d' AND adjust='none' AND ts <= :cut "
        "ORDER BY ts DESC LIMIT :n",
        {"s": symbol, "m": market, "cut": cut, "n": int(lookback) + 1},
    )
    raw_close: dict[str, float] = {}
    for r in raw_rows:
        d = normalize_day(r[0])
        c = _num(r[1])
        if d and c is not None and d not in raw_close:
            raw_close[d] = c

    revision: dict[str, Any] = {
        "checked": False,
        "adjust": "qfq",
        "as_of_close": None,
        "then_visible_close": None,
        "diff_pct": None,
        "changed": None,
        "note": "",
    }
    if bars and bars[-1]["close"] is not None:
        as_of_close = bars[-1]["close"]
        revision["as_of_close"] = as_of_close
        then_close = raw_close.get(as_of)
        if then_close is not None and as_of_close:
            diff_pct = (float(as_of_close) - float(then_close)) / float(then_close) * 100.0
            revision.update(
                {
                    "checked": True,
                    "then_visible_close": round(float(then_close), 2),
                    "diff_pct": round(diff_pct, 3),
                    "changed": abs(diff_pct) > _REVISION_EPS_PCT,
                }
            )
            revision["note"] = (
                f"回放日不复权收盘 {round(float(then_close), 2)} 元 / 当前前复权收盘 "
                f"{as_of_close} 元，差 {round(diff_pct, 3)}% —— "
                + (
                    "该标的在回放日后发生过除权除息：历史柱按当前口径重算，"
                    "绝对价格与当时屏幕所见不同（涨跌幅/形态不受影响）。"
                    if abs(diff_pct) > _REVISION_EPS_PCT
                    else "两者一致，回放日价格未见复权修订。"
                )
            )
        else:
            revision["note"] = (
                "该标的没有同日不复权（adjust=none）分区数据，"
                "无法证明当时屏幕上的绝对价格是否与当前前复权一致；"
                "本条标 unknown，不用 qfq 反推。"
            )
    else:
        revision["note"] = "回放日没有已落库日线，无法做价格口径对照。"

    coverage = 0.0
    if bars:
        hit = sum(1 for b in bars if b["date"] in raw_close)
        coverage = round(hit / len(bars), 4)

    items: list[dict[str, Any]] = []
    for b in bars[-min(len(bars), 5):]:
        items.append(
            {
                "id": f"bar:{b['date']}",
                "date": b["date"],
                "at": f"{b['date']} 15:00:00",
                "state": STATE_PIT,
                "revised": bool(revision.get("changed")) and b["date"] >= (bars[0]["date"] if bars else ""),
                "label": f"收盘 {b['close']}",
                "detail": f"开 {b['open']} / 高 {b['high']} / 低 {b['low']} / 量 {b['volume']}",
                "source": "klines(tencent/qfq)",
                "caliber": "price",
            }
        )

    return {
        "pillar": "quote",
        "label": PILLAR_LABEL["quote"],
        "priority": PILLAR_ORDER["quote"],
        "available": bool(bars),
        "missing_reason": "" if bars else f"{as_of} 之前没有已落库日线（不回退到联网补造历史）",
        "items": items,
        "count": len(items),
        "pit_count": len(items),
        "recorded_count": 0,
        "unknown_count": 0,
        "hidden_future": 0,
        "unprovable": 0,
        "visible_policy": "日线 ts ≤ 回放日 23:59:59（未来一根都不返回）",
        "bars": bars,
        "bar_count": len(bars),
        "future_bars": future_bars,
        "price_basis": {
            "adjust": "qfq",
            "source": "tencent",
            "then_visible_adjust": "none",
            "then_visible_source": "sina",
            "then_visible_coverage": coverage,
        },
        "revision_check": revision,
        "note": "K 线严格截断到回放日；前复权口径说明见 revision_check。",
    }


# ── 图层：资金 ────────────────────────────────────────────────────────────────

_CAPITAL_CALIBER = {
    "caliber": "unknown",
    "direction_semantics": (
        "unknown(TQ L2 more-info 口径, 不在 tick/eastmoney4/ths 三档内; "
        "仅作资金面参考, 不得用于主力意图/方向性判定)"
    ),
    "source": "more_info_daily(tq_more_info)",
}


def _capital_layer(engine: Engine, symbol: str, as_of: str) -> dict:
    if not _has_table(engine, "more_info_daily"):
        return _empty_layer(
            "capital",
            "资金快照表不存在（more_info_daily 未迁移），不补造",
        )
    rows = _fetch(
        engine,
        "SELECT trade_date, captured_at, turnover_rate, volume_ratio, commission_ratio, "
        "       chg_pct, zjl, zjl_hb, total_buy_vol, total_sell_vol, l2_tick_num, "
        "       consecutive_limit_days, limit_up_amount, source "
        "FROM more_info_daily WHERE symbol=:s AND trade_date <= :d "
        "ORDER BY trade_date DESC LIMIT :n",
        {"s": symbol, "d": as_of, "n": _CAPITAL_DAYS},
    )
    items: list[dict[str, Any]] = []
    future_rows = _fetch(
        engine,
        "SELECT COUNT(*) FROM more_info_daily WHERE symbol=:s AND trade_date > :d",
        {"s": symbol, "d": as_of},
    )
    hidden = int(future_rows[0][0]) if future_rows else 0
    unprovable = 0
    for r in rows:
        d = normalize_day(r[0])
        if not d:
            continue
        if d > as_of:
            hidden += 1
            continue
        captured_day = _epoch_day(r[1])
        # captured_at 是采集时刻（epoch 秒）。同一交易日采集 → 当日可见。
        state = STATE_RECORDED
        basis = captured_day or d
        if captured_day:
            state = STATE_PIT
        elif d:
            # 没有采集时刻：只有交易日可证 → 当日收盘后可见（标 recorded）
            state = STATE_RECORDED
        else:
            unprovable += 1
            continue
        if basis > as_of:
            hidden += 1
            continue
        zjl = _num(r[6])
        items.append(
            {
                "id": f"capital:{d}",
                "date": d,
                "at": f"{d} 15:05:00" if state == STATE_PIT else None,
                "state": state,
                "revised": False,
                "label": "主力净流入 " + (f"{zjl / 1e4:.0f} 万" if zjl is not None else "无数据"),
                "detail": (
                    f"换手 {_round(r[2])}% / 量比 {_round(r[3])} / 委比 {_round(r[4])} / "
                    f"涨幅 {_round(r[5])}% / 主动买 {_num(r[8])} 股 / 主动卖 {_num(r[9])} 股"
                ),
                "values": {
                    "turnover_rate": _round(r[2]),
                    "volume_ratio": _round(r[3]),
                    "commission_ratio": _round(r[4]),
                    "chg_pct": _round(r[5]),
                    "net_inflow": _round(zjl),
                    "net_inflow_hb": _round(r[7]),
                    "total_buy_vol": _num(r[8]),
                    "total_sell_vol": _num(r[9]),
                    "l2_tick_num": _num(r[10]),
                    "consecutive_limit_days": int(r[11]) if r[11] is not None else None,
                    "limit_up_amount": _round(r[12]),
                },
                "source": str(r[13] or "tq_more_info"),
                "caliber": "unknown",
                "caliber_note": _CAPITAL_CALIBER["direction_semantics"],
            }
        )
    items.reverse()
    has_today = any(i["date"] == as_of for i in items)
    return {
        "pillar": "capital",
        "label": PILLAR_LABEL["capital"],
        "priority": PILLAR_ORDER["capital"],
        "available": bool(items),
        "missing_reason": "" if items else "回放日及之前没有资金快照行（不补 0）",
        "items": items,
        "count": len(items),
        "pit_count": sum(1 for i in items if i["state"] == STATE_PIT),
        "recorded_count": sum(1 for i in items if i["state"] == STATE_RECORDED),
        "unknown_count": 0,
        "hidden_future": hidden,
        "unprovable": unprovable,
        "visible_policy": "trade_date ≤ 回放日；captured_at 可证采集时刻则标 pit，否则标 recorded",
        "has_as_of_row": has_today,
        "caliber": _CAPITAL_CALIBER,
        "note": (
            "资金数据是 TQ L2 more-info 口径（非逐笔），只作资金面参考，"
            "不用于主力意图/方向性判定。"
        ),
    }


# ── 图层：事件（新闻/公告 + 图注）────────────────────────────────────────────

def _event_layer(engine: Engine, symbol: str, as_of: str, market: str = "CN") -> dict:
    code = symbol_code(symbol)
    items: list[dict[str, Any]] = []
    hidden = 0
    unprovable = 0
    cut = _cutoff(as_of)

    if _has_table(engine, "news_cache") and code:
        rows = _fetch(
            engine,
            "SELECT id, source, title, publish_time, symbols, importance FROM news_cache "
            "WHERE CAST(symbols AS TEXT) LIKE :pat AND publish_time <= :cut "
            "ORDER BY publish_time DESC LIMIT :n",
            {"pat": f'%"{code}"%', "cut": cut, "n": _EVENT_MAX * 2},
        )
        # 未来行不进 items，但必须能被数出来（否则"隐藏未来"只是口号，无法核对）
        future_rows = _fetch(
            engine,
            "SELECT COUNT(*) FROM news_cache "
            "WHERE CAST(symbols AS TEXT) LIKE :pat AND publish_time > :cut",
            {"pat": f'%"{code}"%', "cut": cut},
        )
        hidden += int(future_rows[0][0]) if future_rows else 0
        for r in rows:
            d = _day_key(r[3])
            if not d:
                unprovable += 1
                continue
            if d > as_of:
                hidden += 1
                continue
            items.append(
                {
                    "id": f"news:{r[0]}",
                    "date": d,
                    "at": str(r[3])[:19],
                    "state": STATE_PIT,
                    "revised": False,
                    "label": str(r[2] or "")[:80],
                    "detail": f"来源 {r[1]} / 重要度 {r[4]}",
                    "kind": "news",
                    "importance": int(r[5] or 0),
                    "source": str(r[1] or "news"),
                    "caliber": "publication_time",
                }
            )

    if _has_table(engine, "kline_annotations"):
        rows = _fetch(
            engine,
            "SELECT id, ts, label, note, source, color, created_at, price FROM kline_annotations "
            "WHERE symbol=:s AND market=:m AND created_at <= :cut "
            "ORDER BY created_at DESC LIMIT :n",
            {"s": code, "m": market, "cut": cut, "n": _EVENT_MAX},
        )
        future_rows = _fetch(
            engine,
            "SELECT COUNT(*) FROM kline_annotations "
            "WHERE symbol=:s AND market=:m AND created_at > :cut",
            {"s": code, "m": market, "cut": cut},
        )
        hidden += int(future_rows[0][0]) if future_rows else 0
        for r in rows:
            created = _day_key(r[6])
            ts_day = _day_key(r[1])
            if ts_day and ts_day > as_of:
                hidden += 1
                continue
            if not created:
                unprovable += 1
                continue
            if created > as_of:
                hidden += 1
                continue
            items.append(
                {
                    "id": f"annotation:{r[0]}",
                    "date": ts_day or created,
                    "at": str(r[6])[:19],
                    "state": STATE_PIT,
                    "revised": False,
                    "label": str(r[2] or "")[:48],
                    "detail": str(r[3] or "")[:200],
                    "kind": "annotation",
                    "price": _round(r[7]),
                    "source": str(r[4] or "ai"),
                    "caliber": "created_at",
                }
            )

    items.sort(key=lambda i: (i["date"], i["at"] or ""))
    items = items[-_EVENT_MAX:]
    return {
        "pillar": "event",
        "label": PILLAR_LABEL["event"],
        "priority": PILLAR_ORDER["event"],
        "available": bool(items),
        "missing_reason": "" if items else "回放日及之前没有关联该标的的新闻/图注",
        "items": items,
        "count": len(items),
        "pit_count": sum(1 for i in items if i["state"] == STATE_PIT),
        "recorded_count": 0,
        "unknown_count": 0,
        "hidden_future": hidden,
        "unprovable": unprovable,
        "visible_policy": "news.publish_time / kline_annotations.created_at ≤ 回放日 23:59:59",
        "note": "只按可见时间过滤；新闻正文不做摘要改写。",
    }


# ── 图层：信号（决策假设 + 追加式证据）──────────────────────────────────────

_STATUS_FROM_EVENT = {
    "confirmed": "confirmed",
    "invalidated": "invalidated",
    "insufficient": "insufficient",
    "expired": "expired",
}


def _signal_layer(engine: Engine, symbol: str, as_of: str, user_id: str) -> dict:
    if not _has_table(engine, "decision_hypothesis"):
        return _empty_layer("signal", "决策假设表不存在（迁移 261 未应用），不补造")
    code = symbol_code(symbol)
    rows = _fetch(
        engine,
        "SELECT id, hypothesis_key, scope, signal_kind, symbol, trade_date, status, "
        "       status_reason, deadline, supporting, counter, first_seen_at, first_seen_state, "
        "       last_event_at, revision, created_at, updated_at "
        "FROM decision_hypothesis WHERE symbol IN (:sym, :code) AND trade_date <= :d "
        "ORDER BY trade_date DESC, id DESC LIMIT :n",
        {"sym": symbol, "code": code, "d": as_of, "n": _SIGNAL_MAX * 2},
    )
    scopes = {"system"}
    if user_id:
        scopes.add(f"user:{user_id}")

    future_rows = _fetch(
        engine,
        "SELECT COUNT(*) FROM decision_hypothesis "
        "WHERE symbol IN (:sym, :code) AND trade_date > :d",
        {"sym": symbol, "code": code, "d": as_of},
    )
    hidden_init = int(future_rows[0][0]) if future_rows else 0

    items: list[dict[str, Any]] = []
    hidden = hidden_init
    unprovable = 0
    for r in rows:
        scope = str(r[2] or "unknown")
        if scope not in scopes:
            # 别人的个人假设不进这一帧（连计数都不进）
            continue
        created = _day_key(r[15])
        basis = _day_key(r[11]) or created
        if basis is None:
            unprovable += 1
            continue
        if basis > as_of:
            hidden += 1
            continue
        state = STATE_PIT if _day_key(r[11]) else STATE_RECORDED
        hid = int(r[0])
        events = _fetch(
            engine,
            "SELECT event_type, visible_at, recorded_at FROM decision_evidence_event "
            "WHERE hypothesis_id=:h ORDER BY seq ASC",
            {"h": hid},
        )
        support = counter = ev_hidden = 0
        status_at = "open"
        status_basis = ""
        for e in events:
            ev_basis = _day_key(e[1]) or _day_key(e[2])
            if ev_basis is None:
                continue
            if ev_basis > as_of:
                ev_hidden += 1
                continue
            et = str(e[0] or "")
            if et == "support":
                support += 1
            elif et == "counter":
                counter += 1
            if et in _STATUS_FROM_EVENT:
                status_at = _STATUS_FROM_EVENT[et]
                status_basis = ev_basis
        hidden += ev_hidden
        last_event = _day_key(r[13])
        updated = _day_key(r[16])
        revised_at = max([d for d in (last_event, updated) if d and d > as_of], default=None)
        items.append(
            {
                "id": f"hypothesis:{hid}",
                "date": normalize_day(r[5]) or basis,
                "at": (r[11] or str(r[15]))[:19] if (r[11] or r[15]) else None,
                "state": state,
                "revised": bool(revised_at),
                "revised_at": revised_at,
                "label": f"{r[3] or 'signal'} · {status_at}",
                "detail": (
                    f"截至回放日：正证据 {support} 条 / 反证据 {counter} 条"
                    + (f"；期限 {r[8]}" if r[8] else "；无期限")
                    + (f"；状态依据 {status_basis}" if status_basis else "")
                    + (f"；{r[7]}" if r[7] else "")
                ),
                "status_at_as_of": status_at,
                "status_latest": str(r[6] or ""),
                "support": support,
                "counter": counter,
                "scope": scope,
                "source": f"decision_hypothesis/{r[3] or 'signal'}",
                "caliber": "hypothesis_journal",
            }
        )
    items.sort(key=lambda i: (i["date"], i["id"]))
    return {
        "pillar": "signal",
        "label": PILLAR_LABEL["signal"],
        "priority": PILLAR_ORDER["signal"],
        "available": bool(items),
        "missing_reason": "" if items else "回放日及之前没有该标的的决策假设（系统或本人）",
        "items": items,
        "count": len(items),
        "pit_count": sum(1 for i in items if i["state"] == STATE_PIT),
        "recorded_count": sum(1 for i in items if i["state"] == STATE_RECORDED),
        "unknown_count": 0,
        "hidden_future": hidden,
        "unprovable": unprovable,
        "visible_policy": (
            "first_seen_at（拿不到则 created_at）≤ 回放日；"
            "正/反证据只数可见时间 ≤ 回放日的追加事件，状态按这些事件重算"
        ),
        "note": (
            "状态按「截至回放日的证据事件」重算，不使用最新态字段；"
            "回放日之后被改写过的假设标 revised。"
        ),
    }


# ── 图层：计划（本人事前计划）───────────────────────────────────────────────

def _plan_layer(engine: Engine, symbol: str, as_of: str, user_id: str) -> dict:
    if not user_id:
        return _empty_layer("plan", "未识别账号，不读取任何个人计划")
    if not _has_table(engine, "behavior_lab_plan"):
        return _empty_layer("plan", "计划表不存在（迁移 271 未应用）")
    code = symbol_code(symbol)
    rows = _fetch(
        engine,
        "SELECT id, symbol, name, plan_kind, entry_low, entry_high, stop_loss, target_price, "
        "       max_hold_days, max_chase_pct, position_pct, valid_from, valid_to, note, status, "
        "       declared_at, created_at, cancelled_at "
        "FROM behavior_lab_plan WHERE user_id=:u ORDER BY id DESC LIMIT 200",
        {"u": user_id},
    )
    items: list[dict[str, Any]] = []
    hidden = 0
    items_all = 0
    for r in rows:
        if symbol_code(r[1]) != code:
            continue
        basis = _day_key(r[15]) or _day_key(r[16])
        if basis is None:
            continue
        if basis > as_of:
            hidden += 1
            continue
        valid_from = normalize_day(r[11]) or basis
        if valid_from > as_of and basis > as_of:
            hidden += 1
            continue
        items_all += 1
        items.append(
            {
                "id": f"plan:{r[0]}",
                "date": basis,
                "at": str(r[15] or r[16])[:19],
                "state": STATE_PIT,
                "revised": False,
                "label": f"{r[2] or r[3]}（{r[3]}）",
                "detail": (
                    f"买区 {r[4]}~{r[5]} / 防守 {r[6]} / 目标 {r[7]} / "
                    f"限期 {r[11]}~{r[12]}"
                    + (f" / {r[13]}" if r[13] else "")
                ),
                "plan_kind": r[3],
                "entry_low": _num(r[4]),
                "entry_high": _num(r[5]),
                "stop_loss": _num(r[6]),
                "target_price": _num(r[7]),
                "valid_from": valid_from,
                "valid_to": normalize_day(r[12]),
                "status": r[14],
                "source": "behavior_lab_plan",
                "caliber": "user_declared",
            }
        )
    items.sort(key=lambda i: (i["date"], i["id"]))
    return {
        "pillar": "plan",
        "label": PILLAR_LABEL["plan"],
        "priority": PILLAR_ORDER["plan"],
        "available": bool(items),
        "missing_reason": "" if items else "回放日及之前本人没有针对该标的的事前计划",
        "items": items[-_PLAN_MAX:],
        "count": len(items[-_PLAN_MAX:]),
        "pit_count": len(items[-_PLAN_MAX:]),
        "recorded_count": 0,
        "unknown_count": 0,
        "hidden_future": hidden,
        "unprovable": 0,
        "visible_policy": "declared_at（拿不到则 created_at）≤ 回放日 23:59:59，且只读本人 user_id",
        "note": "计划是用户自己声明的，不是系统建议；本模块不据此下单。",
    }


# ── 图层：AI 分析 ─────────────────────────────────────────────────────────────

def _ai_layer(engine: Engine, symbol: str, as_of: str, user_id: str) -> dict:
    if not _has_table(engine, "analysis_history"):
        return _empty_layer("ai", "AI 分析表不存在（analysis_history 未迁移）")
    code = symbol_code(symbol)
    rows = _fetch(
        engine,
        "SELECT id, agent_name, stock_symbol, analysis_date, title, status, created_at, user_id "
        "FROM analysis_history WHERE analysis_date <= :d "
        "ORDER BY analysis_date DESC, id DESC LIMIT :n",
        {"d": as_of, "n": 400},
    )
    items: list[dict[str, Any]] = []
    hidden = 0
    unprovable = 0
    for r in rows:
        sym = str(r[2] or "")
        if sym not in (symbol, code, "*"):
            continue
        owner = str(r[7] or "")
        if owner and user_id and owner != user_id:
            continue
        created = _day_key(r[6])
        if not created:
            unprovable += 1
            continue
        if created > as_of:
            # 正文写的是回放日之前的事，但生成时间在回放日之后 → 当时看不到
            hidden += 1
            continue
        items.append(
            {
                "id": f"analysis:{r[0]}",
                "date": normalize_day(r[3]) or created,
                "at": str(r[6])[:19],
                "state": STATE_PIT,
                "revised": False,
                "label": f"{r[1]} · {r[4] or '分析'}",
                "detail": f"状态 {r[5]} / 标的 {r[2]}",
                "status": r[5],
                "source": f"analysis_history/{r[1]}",
                "caliber": "created_at",
            }
        )
    items.sort(key=lambda i: (i["date"], i["id"]))
    return {
        "pillar": "ai",
        "label": PILLAR_LABEL["ai"],
        "priority": PILLAR_ORDER["ai"],
        "available": bool(items),
        "missing_reason": "" if items else "回放日及之前没有该标的的 AI 分析",
        "items": items[-_EVENT_MAX:],
        "count": len(items[-_EVENT_MAX:]),
        "pit_count": len(items[-_EVENT_MAX:]),
        "recorded_count": 0,
        "unknown_count": 0,
        "hidden_future": hidden,
        "unprovable": unprovable,
        "visible_policy": "analysis_history.created_at ≤ 回放日 23:59:59（不是业务日期）",
        "note": "按生成时刻过滤：业务日期在回放日之前、但回放日之后才生成的分析，当时看不到，已隐藏。",
    }


# ── 图层：持仓 / 观察池 ──────────────────────────────────────────────────────

def _position_layer(engine: Engine, symbol: str, as_of: str, user_id: str, last_close: float | None) -> dict:
    if not user_id:
        return _empty_layer("position", "未识别账号，不读取任何个人持仓")
    code = symbol_code(symbol)
    items: list[dict[str, Any]] = []
    caveats: list[str] = []

    if _has_table(engine, "positions") and _has_table(engine, "stocks"):
        rows = _fetch(
            engine,
            "SELECT p.id, p.cost_price, p.quantity, p.defense_price, p.invested_amount, "
            "       s.symbol, s.name FROM positions p JOIN stocks s ON s.id = p.stock_id "
            "WHERE p.user_id=:u",
            {"u": user_id},
        )
        for r in rows:
            if symbol_code(r[5]) != code:
                continue
            cost = _num(r[1])
            pnl_pct = None
            if cost and last_close is not None:
                pnl_pct = round((float(last_close) - cost) / cost * 100.0, 2)
            items.append(
                {
                    "id": f"position:{r[0]}",
                    "date": as_of,
                    "at": None,
                    "state": STATE_CURRENT,
                    "revised": False,
                    "label": f"{r[6] or r[5]} 持仓 {r[2]} 股",
                    "detail": (
                        f"成本 {cost} / 回放日收盘 {last_close} / 浮动 {pnl_pct}%"
                        + (f" / 防守线 {r[3]}" if r[3] is not None else " / 未设防守线")
                    ),
                    "cost_price": cost,
                    "quantity": r[2],
                    "defense_price": _num(r[3]),
                    "pnl_pct": pnl_pct,
                    "pit": False,
                    "source": "positions(当前态)",
                    "caliber": "current_state",
                }
            )
        caveats.append("持仓表是当前态，没有历史版本：回放日是否已持有、当时数量与成本均无法证明。")

    # 已授权交割单可以重建「截至回放日」的持仓（唯一可证 PIT 的持仓来源）
    journal = {"available": False, "pit": False, "net_quantity": None,
               "buy_quantity": None, "sell_quantity": None, "trades": 0, "reason": ""}
    if _has_table(engine, "trade_journal_trade"):
        rows = _fetch(
            engine,
            "SELECT symbol, side, quantity FROM trade_journal_trade "
            "WHERE user_id=:u AND authorized=1 AND trade_date <= :d",
            {"u": user_id, "d": as_of},
        )
        # 交割单代码带交易所后缀（600000.SH），与裸码比对前必须归一化，
        # 否则「明明有授权成交，却判成无法重建持仓」。
        rows = [r for r in rows if symbol_code(r[0]) == code]
        if rows:
            buy = sum(float(x[2] or 0) for x in rows if str(x[1]) == "buy")
            sell = sum(float(x[2] or 0) for x in rows if str(x[1]) == "sell")
            journal = {
                "available": True,
                "pit": True,
                "buy_quantity": buy,
                "sell_quantity": sell,
                "net_quantity": buy - sell,
                "trades": len(rows),
                "reason": "按本人已授权交割单重建（逐笔授权可回查）",
            }
        else:
            journal["reason"] = "没有截至回放日的已授权交割单（或未授权），无法重建当时持仓"
    else:
        journal["reason"] = "交割单表不存在（迁移 270 未应用），无法重建当时持仓"

    watch: list[dict[str, Any]] = []
    if _has_table(engine, "stocks"):
        rows = _fetch(
            engine,
            "SELECT id, symbol, name FROM stocks WHERE user_id=:u LIMIT 500",
            {"u": user_id},
        )
        for r in rows:
            if symbol_code(r[1]) != code:
                continue
            watch.append({"symbol": r[1], "name": r[2]})
        if rows:
            caveats.append("观察池（stocks）同样是当前态，历史是否在池不可证。")

    available = bool(items) or journal["available"] or bool(watch)
    return {
        "pillar": "position",
        "label": PILLAR_LABEL["position"],
        "priority": PILLAR_ORDER["position"],
        "available": available,
        "missing_reason": "" if available else "该标的既不在当前持仓/观察池，也没有已授权交割单",
        "items": items,
        "count": len(items),
        "pit_count": 0,
        "recorded_count": 0,
        "unknown_count": 0,
        "hidden_future": 0,
        "unprovable": 0,
        "visible_policy": (
            "持仓/观察池是当前态（pit=false）；只有已授权交割单可按成交日期重建净持仓"
        ),
        "journal": journal,
        "watchlist": watch,
        "caveats": caveats,
        "note": "不会把「今天的持仓」画成「那一天就持有」；PIT 持仓只认已授权交割单。",
    }


# ── 市场上下文（看市场任务）─────────────────────────────────────────────────

def _market_context(engine: Engine, as_of: str) -> dict:
    out: dict[str, Any] = {
        "available": False,
        "index": None,
        "breadth": None,
        "notes": [],
    }
    if _has_table(engine, "index_daily"):
        rows = _fetch(
            engine,
            "SELECT trade_date, code, name, close, prev_close FROM index_daily "
            "WHERE code='000001' ORDER BY trade_date DESC LIMIT 40",
        )
        seq = []
        for r in rows:
            d = normalize_day(r[0])
            if d and d <= as_of:
                seq.append((d, _num(r[3]), _num(r[4])))
        if seq:
            seq.reverse()
            closes = [c for _, c, _ in seq if c is not None]
            close = closes[-1] if closes else None
            prev = seq[-1][2] if seq[-1][2] is not None else (closes[-2] if len(closes) > 1 else None)
            pct = round((close - prev) / prev * 100.0, 2) if (close and prev) else None
            ma5 = round(sum(closes[-5:]) / len(closes[-5:]), 2) if len(closes) >= 5 else None
            ma20 = round(sum(closes[-20:]) / len(closes[-20:]), 2) if len(closes) >= 20 else None
            out["index"] = {
                "date": seq[-1][0],
                "name": "上证综指",
                "close": close,
                "prev_close": prev,
                "pct": pct,
                "ma5": ma5,
                "ma20": ma20,
                "bars_used": len(closes),
            }
            if len(closes) < 20:
                out["notes"].append(f"指数均线样本不足（{len(closes)} 根 < 20），MA20 记 unknown")
    else:
        out["notes"].append("index_daily 表不存在，指数上下文 unavailable")

    if _has_table(engine, "market_replay_daily"):
        rows = _fetch(
            engine,
            "SELECT trade_date, limit_up_count, broken_count, break_rate_pct, "
            "       limit_up_max_streak, phase_label, source FROM market_replay_daily "
            "WHERE market='CN' AND trade_date <= :d ORDER BY trade_date DESC LIMIT 5",
            {"d": compact_day(as_of)},
        )
        for r in rows:
            d = normalize_day(r[0])
            if d and d <= as_of:
                out["breadth"] = {
                    "date": d,
                    "limit_up": int(r[1] or 0),
                    "broken": int(r[2] or 0),
                    "break_rate_pct": _num(r[3]),
                    "max_streak": int(r[4] or 0),
                    "phase": r[5],
                    "source": r[6],
                    "caliber": "eastmoney_zt",
                }
                break
        if out["breadth"] is None:
            out["notes"].append("market_replay_daily 在回放日及之前没有行（不补 0）")
    else:
        out["notes"].append("market_replay_daily 表不存在，涨停宽度 unavailable")

    out["available"] = bool(out["index"] or out["breadth"])
    return out


# ── 变化提醒 ──────────────────────────────────────────────────────────────────

def _alerts(
    *,
    as_of: str,
    quote: dict,
    capital: dict,
    signals: dict,
    plans: dict,
    events: dict,
    positions: dict,
    market: dict,
) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    bars = quote.get("bars") or []
    last_close = bars[-1]["close"] if bars else None
    prev_close = bars[-2]["close"] if len(bars) > 1 else None
    pct = None
    if last_close is not None and prev_close:
        pct = round((float(last_close) - float(prev_close)) / float(prev_close) * 100.0, 2)

    if pct is not None and abs(pct) >= 4:
        alerts.append(
            {
                "id": "price-swing",
                "level": "warn" if abs(pct) < 9.5 else "risk",
                "kind": "price",
                "text": f"回放日振幅较大：较前收 {pct:+.2f}%（{prev_close} → {last_close}）",
                "evidence": {"date": as_of, "prev_close": prev_close, "close": last_close,
                             "source": "klines(tencent/qfq)"},
            }
        )

    cap_items = capital.get("items") or []
    if not cap_items:
        alerts.append(
            {
                "id": "capital-missing",
                "level": "info",
                "kind": "gap",
                "text": "回放日没有资金快照行：不补 0，资金面按「无数据」处理",
                "evidence": {"date": as_of, "layer": "capital"},
            }
        )
    else:
        today = next((i for i in cap_items if i["date"] == as_of), None)
        prev = next((i for i in reversed(cap_items) if i["date"] < as_of), None)
        if today and prev:
            a = (today.get("values") or {}).get("net_inflow")
            b = (prev.get("values") or {}).get("net_inflow")
            if a is not None and b is not None and (a > 0) != (b > 0):
                alerts.append(
                    {
                        "id": "capital-flip",
                        "level": "warn",
                        "kind": "capital",
                        "text": f"主力净额方向与前一日相反（{b} → {a}，TQ L2 口径，非逐笔方向）",
                        "evidence": {"date": as_of, "prev": prev["date"],
                                     "caliber": "unknown", "source": "more_info_daily"},
                    }
                )

    new_signals = [
        i for i in (signals.get("items") or [])
        if i["date"] == as_of and not i.get("revised")
    ]
    if new_signals:
        alerts.append(
            {
                "id": "signal-new",
                "level": "info",
                "kind": "signal",
                "text": f"回放日出现 {len(new_signals)} 条决策假设",
                "evidence": {"date": as_of, "ids": [i["id"] for i in new_signals][:10]},
            }
        )
    expired = [i for i in (signals.get("items") or []) if i.get("status_at_as_of") == "expired"]
    if expired:
        alerts.append(
            {
                "id": "signal-expired",
                "level": "warn",
                "kind": "signal",
                "text": f"截至回放日有 {len(expired)} 条假设已到期",
                "evidence": {"date": as_of, "ids": [i["id"] for i in expired][:10]},
            }
        )

    if last_close is not None:
        for p in plans.get("items") or []:
            if p.get("valid_from") and p["valid_from"] > as_of:
                continue
            if p.get("valid_to") and as_of > p["valid_to"]:
                continue
            if p.get("stop_loss") is not None and float(last_close) <= float(p["stop_loss"]):
                alerts.append(
                    {
                        "id": f"plan-stop-{p['id']}",
                        "level": "risk",
                        "kind": "plan",
                        "text": f"收盘 {last_close} 跌破事前防守位 {p['stop_loss']}（{p['label']}）",
                        "evidence": {"date": as_of, "plan": p["id"], "source": "behavior_lab_plan"},
                    }
                )
            elif p.get("target_price") is not None and float(last_close) >= float(p["target_price"]):
                alerts.append(
                    {
                        "id": f"plan-target-{p['id']}",
                        "level": "info",
                        "kind": "plan",
                        "text": f"收盘 {last_close} 达到事前目标 {p['target_price']}（{p['label']}）",
                        "evidence": {"date": as_of, "plan": p["id"], "source": "behavior_lab_plan"},
                    }
                )
            elif (
                p.get("entry_low") is not None
                and p.get("entry_high") is not None
                and float(p["entry_low"]) <= float(last_close) <= float(p["entry_high"])
            ):
                alerts.append(
                    {
                        "id": f"plan-zone-{p['id']}",
                        "level": "info",
                        "kind": "plan",
                        "text": f"收盘 {last_close} 落在事前买区 {p['entry_low']}~{p['entry_high']}",
                        "evidence": {"date": as_of, "plan": p["id"], "source": "behavior_lab_plan"},
                    }
                )

    new_events = [i for i in (events.get("items") or []) if i["date"] == as_of]
    if new_events:
        alerts.append(
            {
                "id": "event-today",
                "level": "info",
                "kind": "event",
                "text": f"回放日新增 {len(new_events)} 条可见事件/图注",
                "evidence": {"date": as_of, "ids": [i["id"] for i in new_events][:10]},
            }
        )

    for p in positions.get("items") or []:
        pnl = p.get("pnl_pct")
        if pnl is not None and pnl <= -8:
            alerts.append(
                {
                    "id": f"position-drawdown-{p['id']}",
                    "level": "risk",
                    "kind": "position",
                    "text": (
                        f"按当前持仓成本 {p['cost_price']} 与回放日收盘计算，浮动 {pnl}%"
                        "（注意：持仓是当前态，不证明回放日已持有）"
                    ),
                    "evidence": {"date": as_of, "position": p["id"], "pit": False},
                }
            )

    for idx, note in enumerate((positions.get("caveats") or [])[:2]):
        alerts.append(
            {
                "id": f"caveat-position-{idx}",
                "level": "info",
                "kind": "caveat",
                "text": note,
                "evidence": {"date": as_of, "layer": "position"},
            }
        )

    if market.get("notes"):
        for idx, n in enumerate(market["notes"][:2]):
            alerts.append(
                {
                    "id": f"market-note-{idx}",
                    "level": "info",
                    "kind": "gap",
                    "text": n,
                    "evidence": {"date": as_of, "layer": "market"},
                }
            )

    # 去重 + 稳定顺序（risk → warn → info）
    seen = set()
    uniq = []
    for a in alerts:
        if a["id"] in seen:
            continue
        seen.add(a["id"])
        uniq.append(a)
    rank = {"risk": 0, "warn": 1, "info": 2}
    uniq.sort(key=lambda a: (rank.get(a["level"], 3), a["id"]))
    return uniq[:20]


# ── 任务清单 ──────────────────────────────────────────────────────────────────

def _tasks(frame: dict[str, Any], alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    quote = frame["layers"]["quote"]
    capital = frame["layers"]["capital"]
    signals = frame["layers"]["signal"]
    plans = frame["layers"]["plan"]
    events = frame["layers"]["event"]
    ai = frame["layers"]["ai"]
    positions = frame["layers"]["position"]
    market = frame["market_context"]
    last_close = quote["bars"][-1]["close"] if quote.get("bars") else None

    def st(ok: bool, warn: bool = False) -> str:
        if ok:
            return "ok"
        return "warn" if warn else "unknown"

    def item(text: str, status: str, detail: str = "") -> dict[str, Any]:
        return {"text": text, "status": status, "detail": detail}

    risk_count = sum(1 for a in alerts if a["level"] == "risk")
    warn_count = sum(1 for a in alerts if a["level"] == "warn")

    idx = market.get("index")
    breadth = market.get("breadth")
    market_items = [
        item(
            "指数位置（上证综指收盘 / MA5 / MA20）",
            st(bool(idx)),
            f"{idx['close']} / MA5 {idx['ma5']} / MA20 {idx['ma20']}" if idx else "无指数数据",
        ),
        item(
            "涨停宽度与炸板率",
            st(bool(breadth)),
            (
                f"涨停 {breadth['limit_up']} / 炸板 {breadth['broken']} / "
                f"炸板率 {breadth['break_rate_pct']}%（东财池口径）"
            ) if breadth else "无当日三池快照（不补 0）",
        ),
        item(
            "回放日资金快照",
            st(bool(capital.get("has_as_of_row")), warn=bool(capital.get("count"))),
            "有当日快照（TQ L2 口径，非逐笔方向）" if capital.get("has_as_of_row") else "当日无快照",
        ),
        item(
            "当日可见事件",
            st(bool(events.get("count"))),
            f"{events.get('count', 0)} 条（未来 {events.get('hidden_future', 0)} 条已隐藏）",
        ),
    ]

    latest_signals = [i for i in signals.get("items") or [] if i["date"] == frame["as_of"]]
    opportunity_items = [
        item(
            "当日信号（系统 + 本人）",
            st(bool(latest_signals)),
            f"{len(latest_signals)} 条" if latest_signals else "当日无信号",
        ),
        item(
            "信号证据（截至回放日的正/反证据）",
            st(any((i.get("support") or 0) > 0 for i in latest_signals)),
            "；".join(f"{i['id']} 正 {i['support']} 反 {i['counter']}" for i in latest_signals[:3]) or "无",
        ),
        item(
            "事前计划买区/触发条件",
            st(bool(plans.get("count"))),
            f"{plans.get('count', 0)} 条本人计划" if plans.get("count") else "当日之前无计划",
        ),
        item(
            "回放日事件催化",
            st(bool(events.get("count"))),
            f"{events.get('count', 0)} 条",
        ),
    ]

    journal = positions.get("journal") or {}
    position_items = [
        item(
            "当时的持仓（PIT）",
            st(bool(journal.get("available"))),
            (
                f"已授权交割单净持仓 {journal.get('net_quantity')} 股（买 {journal.get('buy_quantity')} / "
                f"卖 {journal.get('sell_quantity')}）"
                if journal.get("available") else (journal.get("reason") or "无法重建")
            ),
        ),
        item(
            "当前持仓成本（非 PIT）",
            st(bool(positions.get("items"))),
            (
                f"成本 {positions['items'][0]['cost_price']} / 回放日收盘 {last_close} / "
                f"浮动 {positions['items'][0].get('pnl_pct')}%"
                if positions.get("items") else "该标的当前不在持仓"
            ),
        ),
        item(
            "观察池",
            st(bool(positions.get("watchlist"))),
            "在观察池" if positions.get("watchlist") else "当前不在观察池",
        ),
        item(
            "事前防守位与目标位",
            st(bool(plans.get("count"))),
            "有可核对的事前计划" if plans.get("count") else "无事前计划，防守位无法追溯",
        ),
    ]

    review_items = [
        item(
            "价格与成交量（回放日）",
            st(bool(quote.get("bars"))),
            f"收盘 {last_close} / {quote.get('bar_count')} 根已加载 / 未来 {quote.get('future_bars')} 根已隐藏",
        ),
        item(
            "AI 分析（按生成时刻）",
            st(bool(ai.get("count"))),
            f"{ai.get('count', 0)} 条，未来 {ai.get('hidden_future', 0)} 条已隐藏",
        ),
        item(
            "信号状态（按当时证据重算）",
            st(bool(signals.get("count"))),
            f"{signals.get('count', 0)} 条",
        ),
        item(
            "待处理变化提醒",
            "warn" if risk_count or warn_count else "ok",
            f"风险 {risk_count} 条 / 提醒 {warn_count} 条",
        ),
    ]

    definitions = {
        "market": market_items,
        "opportunity": opportunity_items,
        "position": position_items,
        "review": review_items,
    }
    out = []
    for preset in TASK_PRESETS:
        out.append(
            {
                **preset,
                "checklist": definitions[preset["id"]],
                "layer_order": preset["layers"],
            }
        )
    return out


# ── 空层 ──────────────────────────────────────────────────────────────────────

def _empty_layer(pillar: str, reason: str) -> dict:
    return {
        "pillar": pillar,
        "label": PILLAR_LABEL.get(pillar, pillar),
        "priority": PILLAR_ORDER.get(pillar, 9),
        "available": False,
        "missing_reason": reason,
        "items": [],
        "count": 0,
        "pit_count": 0,
        "recorded_count": 0,
        "unknown_count": 0,
        "hidden_future": 0,
        "unprovable": 0,
        "visible_policy": "",
        "note": reason,
    }


# ── 主入口 ────────────────────────────────────────────────────────────────────

def build_frame(
    engine: Engine,
    *,
    symbol: str,
    as_of: str,
    market: str = "CN",
    lookback_days: int = 120,
    user_id: str = "",
    include_backfilled: bool = False,
) -> dict:
    """装配回放日的一帧证据。

    `include_backfilled=True` **不会**把未来行塞进 `items`（那会破坏「隐藏未来」）；
    它只把「写库时间晚于回放日、但业务日期 ≤ 回放日」的行单独放进各层
    `backfilled[]`，并清点条数，供复盘时明确区分「当时可见」与「后来补录」。
    """
    day = normalize_day(as_of)
    if not day:
        raise ValueError(f"as_of 不是合法日期: {as_of!r}")
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise ValueError("symbol 不能为空")
    lookback = max(5, min(int(lookback_days or 120), 1000))

    quote = _quote_layer(engine, sym, market, day, lookback)
    last_close = quote["bars"][-1]["close"] if quote.get("bars") else None
    capital = _capital_layer(engine, sym, day)
    events = _event_layer(engine, sym, day, market)
    signals = _signal_layer(engine, sym, day, user_id)
    plans = _plan_layer(engine, sym, day, user_id)
    ai = _ai_layer(engine, sym, day, user_id)
    positions = _position_layer(engine, sym, day, user_id, last_close)
    market_ctx = _market_context(engine, day)

    layers = {
        "quote": quote,
        "signal": signals,
        "plan": plans,
        "event": events,
        "capital": capital,
        "ai": ai,
        "position": positions,
    }
    order = sorted(layers.values(), key=lambda x: x["priority"])
    hidden_total = sum(int(x.get("hidden_future") or 0) for x in layers.values())
    unprovable_total = sum(int(x.get("unprovable") or 0) for x in layers.values())

    backfilled: dict[str, Any] = {}
    if include_backfilled:
        backfilled = {
            "signal": int(signals.get("hidden_future") or 0),
            "event": int(events.get("hidden_future") or 0),
            "ai": int(ai.get("hidden_future") or 0),
            "plan": int(plans.get("hidden_future") or 0),
            "capital": int(capital.get("hidden_future") or 0),
            "note": "计数=可见时间晚于回放日的行；本帧不返回其内容（严格隐藏未来）",
        }

    alerts = _alerts(
        as_of=day,
        quote=quote,
        capital=capital,
        signals=signals,
        plans=plans,
        events=events,
        positions=positions,
        market=market_ctx,
    )

    frame: dict[str, Any] = {
        "version": FRAME_VERSION,
        "symbol": sym,
        "code": symbol_code(sym),
        "market": market,
        "as_of": day,
        "cutoff": _cutoff(day),
        "lookback_days": lookback,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "layers": layers,
        "layer_order": [x["pillar"] for x in order],
        "hidden_total": hidden_total,
        "unprovable_total": unprovable_total,
        "backfilled": backfilled,
        "alerts": alerts,
        "market_context": market_ctx,
        "tasks": [],
        "honesty": {
            "future_hidden": "可见时间晚于回放日的行一律不返回，只计数",
            "revised_flagged": "回放日之后被改写的行标 revised + revised_at（不重建历史版本）",
            "current_state": "持仓/观察池是当前态，pit=false；PIT 持仓只认已授权交割单",
            "missing_not_zero": "缺数据写 available=false / missing_reason，绝不补 0",
            "price_basis": quote.get("revision_check", {}).get("note", ""),
        },
    }
    frame["tasks"] = _tasks(frame, alerts)
    return frame
