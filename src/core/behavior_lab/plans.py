# -*- coding: utf-8 -*-
"""P3a **事前计划** —— 反事实复盘与「计划外交易」的唯一依据。

## 为什么必须有「事前」
没有事前登记，任何「你本来该止损在 -8%」「你计划外追高」都是**事后诸葛亮**。
所以本模块只认一种计划：用户在成交**之前**登记、且有效期覆盖成交日的计划。

- `valid_from` / `valid_to`：计划有效期（含端点）。
- `stop_loss`：防守位；`target_price`：目标位；`max_hold_days`：持有上限。
- `max_chase_pct`：允许的最高追高幅度（相对前一交易日收盘），超过即「追高」。
- `declared_at`：服务端登记时刻。**登记日晚于成交日 → `pit_ok=False`**，
  下游会把它标成「事后登记，不能作为事前规则」，而不是当成证据。
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.core.behavior_lab import consent as consent_mod
from src.core.behavior_lab.consent import LabNotFound
from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

PLAN_KINDS = ("buy", "sell", "hold")


def _has(engine: Engine, name: str) -> bool:
    return consent_mod._has(engine, name)


def _num(value: Any, field: str, *, low: float | None = None, high: float | None = None,
         required: bool = False) -> float | None:
    if value is None or value == "":
        if required:
            raise ValueError(f"{field} 必填")
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 必须是数字") from None
    if num != num or num in (float("inf"), float("-inf")):
        raise ValueError(f"{field} 必须是有限数字")
    if low is not None and num < low:
        raise ValueError(f"{field} 不能小于 {low}")
    if high is not None and num > high:
        raise ValueError(f"{field} 不能大于 {high}")
    return num


def _day(value: Any, field: str) -> str:
    raw = str(value or "").strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return raw
    raise ValueError(f"{field} 必须是 YYYY-MM-DD 或 YYYYMMDD")


def declare_plan(engine: Engine, user_id: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """登记一条事前计划（无授权也可以登记：它不含任何交割单数据）。"""
    uid = str(user_id or "").strip()
    if not uid:
        raise LabNotFound("无法确认账号身份")
    if not _has(engine, "behavior_lab_plan"):
        raise consent_mod.ConsentRequired("计划表未迁移（需 271）")

    symbol = str(payload.get("symbol") or "").strip().upper()
    if not symbol or len(symbol) > 16:
        raise ValueError("证券代码必填且不超过 16 位")
    kind = str(payload.get("plan_kind") or "buy").strip().lower()
    if kind not in PLAN_KINDS:
        raise ValueError(f"plan_kind 只能是 {PLAN_KINDS}")
    valid_from = _day(payload.get("valid_from"), "valid_from")
    valid_to = _day(payload.get("valid_to"), "valid_to")
    if valid_to < valid_from:
        raise ValueError("valid_to 不能早于 valid_from")

    entry_low = _num(payload.get("entry_low"), "entry_low", low=0.001)
    entry_high = _num(payload.get("entry_high"), "entry_high", low=0.001)
    if entry_low is not None and entry_high is not None and entry_high < entry_low:
        raise ValueError("entry_high 不能低于 entry_low")
    stop_loss = _num(payload.get("stop_loss"), "stop_loss", low=0.001)
    target = _num(payload.get("target_price"), "target_price", low=0.001)
    max_hold = _num(payload.get("max_hold_days"), "max_hold_days", low=1, high=250)
    max_chase = _num(payload.get("max_chase_pct"), "max_chase_pct", low=0, high=50)
    position = _num(payload.get("position_pct"), "position_pct", low=0, high=100)

    if kind == "buy" and stop_loss is not None and entry_low is not None and stop_loss >= entry_low:
        raise ValueError("防守位必须低于买入区间下沿（否则不是防守位）")
    if kind == "buy" and target is not None and entry_high is not None and target <= entry_high:
        raise ValueError("目标位必须高于买入区间上沿（否则不构成盈亏比）")

    now = db_now_naive()
    with engine.begin() as conn:
        res = conn.execute(
            text(
                "INSERT INTO behavior_lab_plan "
                "(user_id, symbol, name, plan_kind, entry_low, entry_high, stop_loss, "
                " target_price, max_hold_days, max_chase_pct, position_pct, valid_from, "
                " valid_to, note, status, declared_at, created_at) "
                "VALUES (:uid, :sym, :name, :kind, :el, :eh, :sl, :tp, :mh, :mc, :pp, :vf, "
                "        :vt, :note, 'active', :now, :now)"
            ),
            {
                "uid": uid, "sym": symbol, "name": str(payload.get("name") or "")[:64],
                "kind": kind, "el": entry_low, "eh": entry_high, "sl": stop_loss,
                "tp": target, "mh": int(max_hold) if max_hold is not None else None,
                "mc": max_chase, "pp": position,
                "vf": valid_from, "vt": valid_to,
                "note": str(payload.get("note") or "")[:2000], "now": now,
            },
        )
        plan_id = int(getattr(res, "lastrowid", 0) or 0)
    row = get_plan(engine, uid, plan_id)
    return row if row else {"error": "计划登记后读回失败"}


_PLAN_COLS = (
    "id, user_id, symbol, name, plan_kind, entry_low, entry_high, stop_loss, target_price, "
    "max_hold_days, max_chase_pct, position_pct, valid_from, valid_to, note, status, "
    "declared_at, cancelled_at"
)


def get_plan(engine: Engine, user_id: Any, plan_id: int) -> dict[str, Any] | None:
    uid = str(user_id or "").strip()
    if not _has(engine, "behavior_lab_plan"):
        return None
    with engine.connect() as conn:
        row = conn.execute(
            text(f"SELECT {_PLAN_COLS} FROM behavior_lab_plan WHERE id=:i AND user_id=:uid"),
            {"i": int(plan_id), "uid": uid},
        ).mappings().first()
    return _dump(row) if row else None


def _dump(row: Any) -> dict[str, Any]:
    out = dict(row)
    for k in ("declared_at", "cancelled_at"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    # declared_date 供前端与匹配逻辑使用（PIT 判据：登记日 <= 成交日）
    stamp = str(out.get("declared_at") or "")
    out["declared_date"] = stamp[:10]
    return out


def list_plans(engine: Engine, user_id: Any, *, include_cancelled: bool = False) -> list[dict[str, Any]]:
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "behavior_lab_plan"):
        return []
    where = "user_id=:uid" + ("" if include_cancelled else " AND status='active'")
    with engine.connect() as conn:
        rows = conn.execute(
            text(f"SELECT {_PLAN_COLS} FROM behavior_lab_plan WHERE {where} "
                 "ORDER BY valid_from DESC, id DESC"),
            {"uid": uid},
        ).mappings().all()
    return [_dump(r) for r in rows]


def cancel_plan(engine: Engine, user_id: Any, plan_id: int) -> dict[str, Any]:
    uid = str(user_id or "").strip()
    plan = get_plan(engine, uid, int(plan_id))
    if not plan:
        raise LabNotFound("计划不存在")
    if plan["status"] == "cancelled":
        return plan
    now = db_now_naive()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE behavior_lab_plan SET status='cancelled', cancelled_at=:now "
                 "WHERE id=:i AND user_id=:uid"),
            {"now": now, "i": int(plan_id), "uid": uid},
        )
    return get_plan(engine, uid, int(plan_id)) or plan


def match_plan(plans: list[dict[str, Any]], symbol: str, trade_date: str) -> dict[str, Any] | None:
    """按（代码, 成交日落在有效期）匹配计划；同日多条取最近登记且事前的那条。

    `pit_ok = declared_date <= trade_date`：登记日**晚于**成交日的计划仍会返回，
    但带 `pit_ok=False` 与原因，由调用方显式标「事后登记」——不静默当证据。
    """
    sym = str(symbol or "").strip().upper()
    day = str(trade_date or "").strip()
    if not sym or not day:
        return None
    hits = [
        p for p in plans
        if str(p.get("symbol") or "").upper() == sym
        and str(p.get("valid_from") or "") <= day <= str(p.get("valid_to") or "")
        and p.get("status") == "active"
    ]
    if not hits:
        return None
    # 事前优先，其次登记时间更近的
    hits.sort(key=lambda p: (str(p.get("declared_date") or "") <= day,
                             str(p.get("declared_date") or ""), int(p.get("id") or 0)),
              reverse=True)
    best = dict(hits[0])
    best["pit_ok"] = str(best.get("declared_date") or "") <= day
    best["pit_reason"] = "" if best["pit_ok"] else "计划登记日晚于成交日：只能作事后对照，不能当事前规则"
    return best
