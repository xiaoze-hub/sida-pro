# -*- coding: utf-8 -*-
"""P3a 反事实复盘：事前规则 / 成本 / 成交限制 / 资金占用。

## 四条支线各自回答一个问题
1. **事前规则**：如果按事先登记的防守位/目标位/持有上限执行，这条回合会怎样？
   —— 只在计划 `pit_ok=True`（登记日 <= 成交日）时才算；事后补的计划不参与。
2. **成本**：费用（交割单里的实际费用）折算 bps，再加上按固定 bps 估的滑点。
   滑点是**估算值**，明确标注 `slippage_bps` 与 `estimate=True`，不当成真实成交成本。
3. **成交限制**：A 股 T+1（同日买卖）、涨停买不进 / 跌停卖不出、当日无 K 线（停牌/非交易日）。
   这些是「这笔反事实不一定真的能成交」的约束，必须显式标出来。
4. **资金占用**：`成本金额 × 持有自然日`（元·日），以及同期指数收益折算的机会成本。
   指数取不到就 `None`（不填 0）。

## 诚实纪律
- 任何反事实价格都来自该交易日**真实日线**（收盘/最高/最低），不用插值、不用相邻日顶替；
- 缺日线 → 该条反事实 `available=False` + 原因；
- 汇总只统计 `available=True` 的条目，并同时给出条目数，避免「用 3 条算出一个平均值」。
"""
from __future__ import annotations

import logging
from typing import Any

from src.core.behavior_lab import features as feat

logger = logging.getLogger(__name__)

#: 单边滑点估算（bps）。A 股小单常见区间，仅作估算，不代表真实成交成本。
SLIPPAGE_BPS = 5.0
#: 反事实持有期档位（交易日）
HOLD_TO_SESSIONS = (3, 5, 10)


def _board_limit(symbol: str) -> float:
    """涨跌停幅度（不含 ST）：创业板/科创板 20%，其余 10%。ST 状态无法从代码判定 → 不猜。"""
    code = str(symbol or "").split(".")[0]
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    return 0.10


def _sessions_after(bars: list[dict[str, Any]], day: str, n: int) -> dict[str, Any] | None:
    after = feat.bars_after(bars, day, n)
    if len(after) < n:
        return None
    return after[n - 1]


def analyze_roundtrip(
    rt: dict[str, Any],
    bars: list[dict[str, Any]],
    *,
    plan: dict[str, Any] | None = None,
    index_return: float | None = None,
    slippage_bps: float = SLIPPAGE_BPS,
) -> dict[str, Any]:
    """单条回合的反事实拆解（纯计算，不写库）。"""
    cost = float(rt.get("cost") or 0)
    qty = float(rt.get("quantity") or 0)
    buy_px = float(rt.get("buy_price") or 0)
    sell_px = float(rt.get("sell_price") or 0)
    buy_day = str(rt.get("buy_date") or "")[:10]
    sell_day = str(rt.get("sell_date") or "")[:10]
    net = float(rt.get("net_pnl") or 0)
    fee = float(rt.get("fee_total") or 0)
    hold_days = int(rt.get("hold_days") or 0)

    buy_bar = feat.bar_on(bars, buy_day)
    sell_bar = feat.bar_on(bars, sell_day)
    prev_before_buy = feat.bar_before(bars, buy_day)

    out: dict[str, Any] = {
        "symbol": rt.get("symbol"),
        "buy_date": buy_day,
        "sell_date": sell_day,
        "net_pnl": round(net, 2),
        "hold_days": hold_days,
        "flags": [],
        "notes": [],
        # 成本
        "cost": {
            "fee_total": round(fee, 2),
            "fee_bps": round(fee / cost * 10000, 2) if cost > 0 else None,
            "slippage_bps": float(slippage_bps),
            "slippage_est": round(cost * slippage_bps / 10000 * 2, 2) if cost > 0 else None,
            "estimate": True,
        },
        # 资金占用
        "capital": {
            "cost_basis": round(cost, 2),
            "hold_days": hold_days,
            "yuan_days": round(cost * max(hold_days, 0), 2) if cost > 0 else None,
            "index_return": round(index_return, 6) if index_return is not None else None,
            "opportunity_pnl": round(cost * index_return, 2) if cost > 0 and index_return is not None else None,
        },
        # 事前规则反事实
        "rules": [],
        # 成交限制
        "limits": {},
    }

    # ── 成交限制 ──
    if buy_bar is None:
        out["flags"].append("no_bar_on_buy_date")
        out["notes"].append("买入日没有日线：可能非交易日或停牌，成交量与可成交性无法核实")
    if sell_bar is None:
        out["flags"].append("no_bar_on_sell_date")
        out["notes"].append("卖出日没有日线：同上，反事实价格不可信")
    if buy_day and sell_day and buy_day == sell_day:
        out["limits"]["t1_violation"] = True
        out["flags"].append("t1_violation")
        out["notes"].append("同日买入并卖出与 A 股 T+1 不符（可能是数据口径问题，按异常记录）")
    else:
        out["limits"]["t1_violation"] = False

    if prev_before_buy is not None:
        prev_close = feat._num(prev_before_buy, "close")
        limit = _board_limit(str(rt.get("symbol") or ""))
        if prev_close and prev_close > 0:
            up_px = prev_close * (1 + limit)
            down_px = prev_close * (1 - limit)
            out["limits"]["limit_up_price"] = round(up_px, 4)
            out["limits"]["limit_down_price"] = round(down_px, 4)
            out["limits"]["limit_pct"] = limit
            if buy_px >= up_px - 1e-6:
                out["flags"].append("limit_up_buy")
                out["notes"].append("买入价达到涨停价：反事实里按此价买入不一定能成交")
            if sell_px <= down_px + 1e-6:
                out["flags"].append("limit_down_sell")
                out["notes"].append("卖出价达到跌停价：反事实里按此价卖出不一定能成交")

    # ── 规则反事实（只认事前计划）────────────────────────────
    if plan and plan.get("pit_ok"):
        stop = plan.get("stop_loss")
        target = plan.get("target_price")
        max_hold = plan.get("max_hold_days")
        held = feat.bars_between(bars, buy_day, sell_day)
        lows = [feat._num(b, "low") for b in held]
        highs = [feat._num(b, "high") for b in held]
        lows = [x for x in lows if x and x > 0]
        highs = [x for x in highs if x and x > 0]

        if stop is not None and lows:
            stop_px = float(stop)
            touched = min(lows) <= stop_px
            if touched and stop_px < buy_px:
                cf = (stop_px - buy_px) * qty - fee
                out["rules"].append({
                    "rule": "stop_loss",
                    "available": True,
                    "triggered": True,
                    "assumed_price": round(stop_px, 4),
                    "cf_pnl": round(cf, 2),
                    "delta_vs_actual": round(cf - net, 2),
                    "note": "按防守位成交假设（未含滑点），用于对照是否「多亏」",
                })
            else:
                out["rules"].append({
                    "rule": "stop_loss", "available": True, "triggered": False,
                    "assumed_price": round(stop_px, 4) if stop_px else None,
                    "cf_pnl": None, "delta_vs_actual": None,
                    "note": "持仓期未触及防守位" if lows else "持仓期无日线",
                })

        if target is not None and highs:
            tgt = float(target)
            touched = max(highs) >= tgt
            if touched:
                cf = (tgt - buy_px) * qty - fee
                out["rules"].append({
                    "rule": "target", "available": True, "triggered": True,
                    "assumed_price": round(tgt, 4), "cf_pnl": round(cf, 2),
                    "delta_vs_actual": round(cf - net, 2),
                    "note": "按目标位止盈假设（未含滑点）",
                })
            else:
                out["rules"].append({
                    "rule": "target", "available": True, "triggered": False,
                    "assumed_price": round(tgt, 4), "cf_pnl": None, "delta_vs_actual": None,
                    "note": "持仓期未触及目标位",
                })

        if max_hold is not None:
            try:
                max_hold_i = int(max_hold)
            except (TypeError, ValueError):
                max_hold_i = 0
            if max_hold_i > 0:
                if hold_days > max_hold_i:
                    bar = _sessions_after(bars, buy_day, max_hold_i)
                    close = feat._num(bar, "close") if bar else None
                    if close:
                        cf = (close - buy_px) * qty - fee
                        out["rules"].append({
                            "rule": "max_hold_days", "available": True, "triggered": True,
                            "assumed_price": round(close, 4), "cf_pnl": round(cf, 2),
                            "delta_vs_actual": round(cf - net, 2),
                            "note": f"超计划持有上限 {max_hold_i} 个交易日，按第 {max_hold_i} 日收盘对照",
                        })
                    else:
                        out["rules"].append({
                            "rule": "max_hold_days", "available": False, "triggered": True,
                            "assumed_price": None, "cf_pnl": None, "delta_vs_actual": None,
                            "note": f"超持有上限，但缺第 {max_hold_i} 个交易日的日线",
                        })
                else:
                    out["rules"].append({
                        "rule": "max_hold_days", "available": True, "triggered": False,
                        "assumed_price": None, "cf_pnl": None, "delta_vs_actual": None,
                        "note": f"持有 {hold_days} 天，未超计划上限 {max_hold_i} 天",
                    })

    # ── 「多拿几天」反事实（与本计划无关，回答「卖早了会怎样」）──
    for n in HOLD_TO_SESSIONS:
        bar = _sessions_after(bars, buy_day, n)
        close = feat._num(bar, "close") if bar else None
        if close:
            cf = (close - buy_px) * qty - fee
            out["rules"].append({
                "rule": f"hold_to_t{n}", "available": True, "triggered": None,
                "assumed_price": round(close, 4), "cf_pnl": round(cf, 2),
                "delta_vs_actual": round(cf - net, 2),
                "note": f"买入后第 {n} 个交易日收盘卖出的对照值（未含滑点）",
            })
        else:
            out["rules"].append({
                "rule": f"hold_to_t{n}", "available": False, "triggered": None,
                "assumed_price": None, "cf_pnl": None, "delta_vs_actual": None,
                "note": f"缺买入后第 {n} 个交易日的日线",
            })

    return out


def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    """反事实汇总：只统计可算条目，并给出条目数（不让 3 条冒充整体）。"""
    total_net = sum(float(i.get("net_pnl") or 0) for i in items)
    fee_total = sum(float((i.get("cost") or {}).get("fee_total") or 0) for i in items)
    slip = sum(float((i.get("cost") or {}).get("slippage_est") or 0) for i in items)
    yuan_days = sum(float((i.get("capital") or {}).get("yuan_days") or 0) for i in items)
    opp_items = [i for i in items if (i.get("capital") or {}).get("opportunity_pnl") is not None]
    opp = sum(float(i["capital"]["opportunity_pnl"]) for i in opp_items)

    flags: dict[str, int] = {}
    for i in items:
        for f in i.get("flags") or []:
            flags[f] = flags.get(f, 0) + 1

    rules: dict[str, dict[str, Any]] = {}
    for i in items:
        for r in i.get("rules") or []:
            key = str(r.get("rule"))
            slot = rules.setdefault(key, {"n_available": 0, "n_triggered": 0,
                                          "cf_pnl_sum": 0.0, "delta_sum": 0.0,
                                          "delta_mean": None})
            if not r.get("available"):
                continue
            slot["n_available"] += 1
            if r.get("triggered"):
                slot["n_triggered"] += 1
            if r.get("cf_pnl") is not None:
                slot["cf_pnl_sum"] = round(slot["cf_pnl_sum"] + float(r["cf_pnl"]), 2)
            if r.get("delta_vs_actual") is not None:
                slot["delta_sum"] = round(slot["delta_sum"] + float(r["delta_vs_actual"]), 2)
    for key, slot in rules.items():
        n = slot["n_available"]
        slot["delta_mean"] = round(slot["delta_sum"] / n, 2) if n else None

    return {
        "roundtrips": len(items),
        "net_pnl_total": round(total_net, 2),
        "fee_total": round(fee_total, 2),
        "slippage_est_total": round(slip, 2),
        "capital_yuan_days": round(yuan_days, 2),
        "opportunity_pnl_total": round(opp, 2) if opp_items else None,
        "opportunity_n": len(opp_items),
        "rule_deltas": rules,
        "flags": flags,
        "note": "滑点为估算（单边 %s bps，estimate=True）；反事实价格取该交易日真实日线收盘/最高/最低，"
                "未含滑点与涨跌停成交限制；触发档位只算可算条目（n_available）。" % SLIPPAGE_BPS,
    }
