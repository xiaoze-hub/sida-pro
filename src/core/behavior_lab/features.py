# -*- coding: utf-8 -*-
"""P3a 行为特征：FIFO 配对 + 追高 / 离场 / 防守位 / 计划外 + 环境分层。

全部是**无 IO 的纯函数**：输入是已授权的成交行、K 线（`bars`）与事前计划，
输出是可以直接落库/展示的判定与证据。缺数据一律 `unknown`，不猜。

## 判据（阈值集中在本模块顶部，改动必须同步 CHANGELOG）
- 追高：买入价相对**前一交易日收盘**的溢价 `>= max_chase_pct`（默认 2%），
  或买在该标的**近 20 日区间** 90% 分位以上。有事前计划时用计划里允许的幅度。
- 离场：卖出后 5 个交易日内最高收盘再涨 `>= 3%` → 早离场（卖飞）；
  卖出后 5 个交易日内最低价再跌 `>= 5%` → 离场正确；其余中性。
- 防守位：持仓期内最低价 / 买入价 - 1 即最大不利偏移（MAE）。
  有防守位且最低价跌穿 → 破位；无计划时 MAE `<= -8%` 记「无计划深回撤」。
- 计划外：分四态 `planned` / `off_plan_price`（有计划但买价偏离买区） /
  `plan_late`（计划登记晚于成交，不能当事前规则）/ `off_plan`（完全没有计划）。
"""
from __future__ import annotations

import logging
import statistics
from typing import Any, Iterable

logger = logging.getLogger(__name__)

#: 默认追高阈值（相对前收）；有此前计划的 `max_chase_pct` 时以计划为准
DEFAULT_CHASE_PCT = 2.0
#: 近 20 日区间分位阈值（0.90 = 区间上沿 10%）
CHASE_RANGE_POS = 0.90
#: 卖出后回看交易日数
EXIT_LOOKAHEAD = 5
#: 卖出后再涨多少算「卖飞」
EARLY_EXIT_GAIN = 0.03
#: 卖出后再跌多少算「离场正确」
GOOD_EXIT_DROP = 0.05
#: 无计划时，最大不利偏移超过该值记「深回撤」
DEFENSE_DRAWDOWN = 0.08


# ── K 线小工具 ────────────────────────────────────────────────

def _day(bar: dict[str, Any]) -> str:
    return str(bar.get("date") or bar.get("trade_date") or "")[:10]


def _num(bar: dict[str, Any], key: str, default: float | None = None) -> float | None:
    v = bar.get(key)
    if v is None:
        return default
    try:
        num = float(v)
    except (TypeError, ValueError):
        return default
    return num if num == num else default


def bar_before(bars: list[dict[str, Any]], day: str) -> dict[str, Any] | None:
    """严格早于 day 的最后一根（不用同日 bar 冒充「前收」）。"""
    target = str(day or "")[:10]
    found = None
    for b in bars:
        if _day(b) < target:
            found = b
        else:
            break
    return found


def bar_on(bars: list[dict[str, Any]], day: str) -> dict[str, Any] | None:
    target = str(day or "")[:10]
    for b in bars:
        if _day(b) == target:
            return b
        if _day(b) > target:
            return None
    return None


def bars_between(bars: list[dict[str, Any]], start: str, end: str) -> list[dict[str, Any]]:
    s, e = str(start or "")[:10], str(end or "")[:10]
    return [b for b in bars if s <= _day(b) <= e]


def bars_after(bars: list[dict[str, Any]], day: str, n: int) -> list[dict[str, Any]]:
    target = str(day or "")[:10]
    return [b for b in bars if _day(b) > target][:max(int(n), 0)]


# ── FIFO 配对 ────────────────────────────────────────────────

def pair_trades(trades: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按 FIFO 把买卖配对成回合。

    返回 `(roundtrips, leftovers)`：
    - `roundtrips`：已平仓回合（含买入/卖出明细、费用、毛/净盈亏、日历持有天数）；
    - `leftovers`：未平仓买入 `open_lots` 与无对应买入的卖出 `orphan_sells`
      —— 单独返回，**不硬凑成回合**（也不当成 0 盈亏）。
    """
    rows = sorted(
        trades,
        key=lambda t: (
            str(t.get("trade_date") or ""), str(t.get("trade_time") or ""), int(t.get("seq") or 0),
        ),
    )
    queues: dict[str, list[dict[str, Any]]] = {}
    roundtrips: list[dict[str, Any]] = []
    orphan_sells: list[dict[str, Any]] = []

    for row in rows:
        sym = str(row.get("symbol") or "").upper()
        side = str(row.get("side") or "")
        qty = float(row.get("quantity") or 0)
        px = float(row.get("price") or 0)
        fee = float(row.get("fee") or 0)
        day = str(row.get("trade_date") or "")
        if not sym or qty <= 0 or px <= 0 or side not in ("buy", "sell"):
            continue
        if side == "buy":
            queues.setdefault(sym, []).append({
                "day": day, "time": str(row.get("trade_time") or ""), "qty": qty,
                "price": px, "fee": fee, "seq": row.get("seq"),
            })
            continue

        remaining = qty
        lot_q = queues.setdefault(sym, [])
        while remaining > 1e-9 and lot_q:
            lot = lot_q[0]
            take = min(lot["qty"], remaining)
            buy_fee = lot["fee"] * (take / lot["qty"]) if lot["qty"] else 0.0
            sell_fee = fee * (take / qty) if qty else 0.0
            gross = (px - lot["price"]) * take
            net = gross - buy_fee - sell_fee
            cost = lot["price"] * take
            try:
                from datetime import date as _date
                hold_days = (_date.fromisoformat(day) - _date.fromisoformat(lot["day"])).days
            except (ValueError, TypeError):
                hold_days = 0
            roundtrips.append({
                "symbol": sym,
                "name": str(row.get("name") or ""),
                "buy_date": lot["day"],
                "buy_time": lot["time"],
                "buy_price": round(lot["price"], 4),
                "quantity": round(take, 4),
                "buy_fee": round(buy_fee, 2),
                "sell_date": day,
                "sell_time": str(row.get("trade_time") or ""),
                "sell_price": round(px, 4),
                "sell_fee": round(sell_fee, 2),
                "cost": round(cost, 2),
                "proceeds": round(px * take, 2),
                "gross_pnl": round(gross, 2),
                "net_pnl": round(net, 2),
                "pnl_pct": round(net / cost, 6) if cost else None,
                "hold_days": hold_days,
                "fee_total": round(buy_fee + sell_fee, 2),
            })
            lot["qty"] -= take
            remaining -= take
            if lot["qty"] <= 1e-9:
                lot_q.pop(0)
        if remaining > 1e-9:
            orphan_sells.append({
                "symbol": sym, "day": day, "qty": round(remaining, 4), "price": px,
                "reason": "卖出数量超过已记录的买入（可能是导入区间截断，不能反推成本）",
            })

    open_lots = [
        {"symbol": sym, **{k: lot[k] for k in ("day", "qty", "price")}}
        for sym, lot_q in queues.items() for lot in lot_q if lot["qty"] > 1e-9
    ]
    return roundtrips, {"open_lots": open_lots, "orphan_sells": orphan_sells}


# ── 追高 ──────────────────────────────────────────────────────

def chase_flags(rt: dict[str, Any], bars: list[dict[str, Any]],
                plan: dict[str, Any] | None = None) -> dict[str, Any]:
    buy_day = rt["buy_date"]
    buy_px = float(rt["buy_price"])
    prev = bar_before(bars, buy_day)
    out: dict[str, Any] = {
        "status": "unknown", "is_chase": None, "gap_pct": None, "range_pos": None,
        "threshold_pct": None, "reasons": [], "reason": "",
    }
    if prev is None:
        out["reason"] = "缺买入日之前的日线，无法算前收"
        return out
    prev_close = _num(prev, "close")
    if not prev_close or prev_close <= 0:
        out["reason"] = "前收不可用"
        return out
    gap_pct = buy_px / prev_close - 1.0
    out["gap_pct"] = round(gap_pct, 6)

    hist = [b for b in bars if _day(b) < buy_day][-20:]
    hi = max((_num(b, "high") or 0) for b in hist) if hist else None
    lo = min((_num(b, "low") or 0) for b in hist) if hist else None
    range_pos = None
    if hi and lo and hi > lo:
        range_pos = (buy_px - lo) / (hi - lo)
        out["range_pos"] = round(range_pos, 4)
        out["range_20d"] = [round(lo, 4), round(hi, 4)]

    threshold = DEFAULT_CHASE_PCT
    if plan and plan.get("pit_ok") and plan.get("max_chase_pct") is not None:
        try:
            threshold = float(plan["max_chase_pct"])
            out["threshold_source"] = "plan"
        except (TypeError, ValueError):
            threshold = DEFAULT_CHASE_PCT
    out["threshold_pct"] = round(threshold, 3)

    reasons = []
    if gap_pct * 100.0 >= threshold:
        reasons.append(f"买入价高出前收 {gap_pct * 100:.2f}%，达到/超过阈值 {threshold:.2f}%")
    if range_pos is not None and range_pos >= CHASE_RANGE_POS:
        reasons.append(f"买在近 20 日区间 {range_pos * 100:.0f}% 分位（≥{CHASE_RANGE_POS * 100:.0f}%）")

    out["is_chase"] = bool(reasons)
    out["status"] = "chase" if reasons else "normal"
    out["reasons"] = reasons
    return out


# ── 离场 ──────────────────────────────────────────────────────

def exit_flags(rt: dict[str, Any], bars: list[dict[str, Any]]) -> dict[str, Any]:
    sell_day = rt["sell_date"]
    sell_px = float(rt["sell_price"])
    after = bars_after(bars, sell_day, EXIT_LOOKAHEAD)
    out: dict[str, Any] = {
        "status": "unknown", "further_max_pct": None, "further_min_pct": None,
        "lookahead_sessions": len(after), "reason": "",
    }
    if not after:
        out["reason"] = "卖出后没有可用的日线（数据不足或已到最新）"
        return out
    highs = [_num(b, "high") or 0 for b in after]
    lows = [_num(b, "low") or 0 for b in after if (_num(b, "low") or 0) > 0]
    max_high = max(highs) if highs else 0
    min_low = min(lows) if lows else 0
    out["further_max_pct"] = round(max_high / sell_px - 1.0, 6) if sell_px else None
    out["further_min_pct"] = round(min_low / sell_px - 1.0, 6) if sell_px else None

    if out["further_max_pct"] is not None and out["further_max_pct"] >= EARLY_EXIT_GAIN:
        out["status"] = "early"
        out["reason"] = f"卖出后 {len(after)} 个交易日内最高再涨 {out['further_max_pct'] * 100:.2f}%"
    elif out["further_min_pct"] is not None and out["further_min_pct"] <= -GOOD_EXIT_DROP:
        out["status"] = "good"
        out["reason"] = f"卖出后 {len(after)} 个交易日内最低再跌 {abs(out['further_min_pct']) * 100:.2f}%"
    else:
        out["status"] = "neutral"
        out["reason"] = "卖出后 5 个交易日既没再涨 3% 也没再跌 5%"
    return out


# ── 防守位 ────────────────────────────────────────────────────

def defense_flags(rt: dict[str, Any], bars: list[dict[str, Any]],
                  plan: dict[str, Any] | None = None) -> dict[str, Any]:
    buy_day, sell_day = rt["buy_date"], rt["sell_date"]
    buy_px = float(rt["buy_price"])
    held = bars_between(bars, buy_day, sell_day)
    out: dict[str, Any] = {
        "status": "unknown", "mae_pct": None, "stop_loss": None, "breached": None,
        "hold_sessions": None, "reason": "",
    }
    if not held:
        out["reason"] = "持仓期内没有日线（停牌或数据缺失）"
        return out
    lows = [_num(b, "low") for b in held]
    lows = [x for x in lows if x and x > 0]
    if not lows or buy_px <= 0:
        out["reason"] = "持仓期最低价不可用"
        return out
    mae = min(lows) / buy_px - 1.0
    out["mae_pct"] = round(mae, 6)
    out["hold_sessions"] = len(held)

    stop = None
    if plan and plan.get("pit_ok") and plan.get("stop_loss") is not None:
        try:
            stop = float(plan["stop_loss"])
        except (TypeError, ValueError):
            stop = None
    out["stop_loss"] = stop

    if stop is not None:
        out["breached"] = bool(min(lows) < stop)
        out["status"] = "breached" if out["breached"] else "held_above_stop"
        if out["breached"]:
            out["reason"] = f"持仓期最低价跌穿防守位 {stop}（最低 {min(lows)}）"
        else:
            out["reason"] = f"持仓期未跌穿防守位 {stop}"
    elif mae <= -DEFENSE_DRAWDOWN:
        out["breached"] = True
        out["status"] = "deep_drawdown_no_plan"
        out["reason"] = f"无事前防守位，持仓期最大不利偏移 {mae * 100:.2f}%（阈值 -{DEFENSE_DRAWDOWN * 100:.0f}%）"
    else:
        out["breached"] = False
        out["status"] = "no_plan_within_tolerance"
        out["reason"] = f"无事前防守位，最大不利偏移 {mae * 100:.2f}% 在 -{DEFENSE_DRAWDOWN * 100:.0f}% 以内"
    return out


# ── 计划外 ────────────────────────────────────────────────────

def plan_status(rt: dict[str, Any], plan: dict[str, Any] | None) -> dict[str, Any]:
    if plan is None:
        return {"status": "off_plan", "reason": "成交日前没有覆盖该标的的事前计划",
                "plan_id": None, "pit_ok": None}
    pid = plan.get("id")
    if not plan.get("pit_ok"):
        return {"status": "plan_late", "reason": plan.get("pit_reason") or "计划晚于成交登记",
                "plan_id": pid, "pit_ok": False}
    buy_px = float(rt["buy_price"])
    try:
        low = float(plan["entry_low"]) if plan.get("entry_low") is not None else None
        high = float(plan["entry_high"]) if plan.get("entry_high") is not None else None
    except (TypeError, ValueError):
        low = high = None
    if low is not None and high is not None and not (low - 1e-6 <= buy_px <= high + 1e-6):
        return {"status": "off_plan_price",
                "reason": f"买价 {buy_px} 不在计划买区 [{low}, {high}]",
                "plan_id": pid, "pit_ok": True}
    return {"status": "planned", "reason": "有覆盖该成交的事前计划且买价在计划买区内",
            "plan_id": pid, "pit_ok": True}


# ── 汇总 ──────────────────────────────────────────────────────

def _rate(num: int, den: int) -> float | None:
    return round(num / den, 6) if den else None


def _stat(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "sum": None, "mean": None, "median": None}
    return {
        "n": len(values),
        "sum": round(sum(values), 2),
        "mean": round(sum(values) / len(values), 2),
        "median": round(statistics.median(values), 2),
    }


def summarize(rows: list[dict[str, Any]], *, key_of) -> dict[str, Any]:
    """把打了标签的回合按 `key_of(row)` 分组汇总（胜率/平均盈亏/各类占比）。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(str(key_of(row) or "unknown"), []).append(row)

    out: dict[str, Any] = {}
    for key, items in groups.items():
        pnls = [float(r["net_pnl"]) for r in items if r.get("net_pnl") is not None]
        wins = sum(1 for p in pnls if p > 0)
        pcts = [float(r["pnl_pct"]) for r in items if r.get("pnl_pct") is not None]
        chase = [r for r in items if (r.get("chase") or {}).get("status") == "chase"]
        chase_known = [r for r in items if (r.get("chase") or {}).get("status") in ("chase", "normal")]
        early = [r for r in items if (r.get("exit") or {}).get("status") == "early"]
        exit_known = [r for r in items if (r.get("exit") or {}).get("status") in ("early", "good", "neutral")]
        breach = [r for r in items if (r.get("defense") or {}).get("breached") is True]
        defense_known = [r for r in items if (r.get("defense") or {}).get("breached") is not None]
        off_plan = [r for r in items if (r.get("plan") or {}).get("status") == "off_plan"]
        off_price = [r for r in items if (r.get("plan") or {}).get("status") == "off_plan_price"]
        plan_late = [r for r in items if (r.get("plan") or {}).get("status") == "plan_late"]
        planned = [r for r in items if (r.get("plan") or {}).get("status") == "planned"]
        holds = [float(r["hold_days"]) for r in items if r.get("hold_days") is not None]
        out[key] = {
            "roundtrips": len(items),
            "net_pnl": _stat(pnls),
            "pnl_pct_mean": round(sum(pcts) / len(pcts), 6) if pcts else None,
            "win_rate": _rate(wins, len(pnls)),
            "chase": {"n": len(chase), "known": len(chase_known), "rate": _rate(len(chase), len(chase_known))},
            "early_exit": {"n": len(early), "known": len(exit_known), "rate": _rate(len(early), len(exit_known))},
            "defense_breach": {"n": len(breach), "known": len(defense_known),
                               "rate": _rate(len(breach), len(defense_known))},
            "plan": {
                "planned": len(planned),
                "off_plan": len(off_plan),
                "off_plan_price": len(off_price),
                "plan_late": len(plan_late),
                "off_plan_rate": _rate(len(off_plan) + len(off_price), len(items)),
            },
            "hold_days_median": round(statistics.median(holds), 1) if holds else None,
        }
    return out
