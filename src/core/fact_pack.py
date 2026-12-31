"""共享事实包 (FactPack)：父 run 级别冻结快照，供子任务共享。
复用 `src.core.copilot_brief::build_copilot_brief` 获取各标的数据，
对取数失败标的进 missing，绝对不编造数字或补 0。
"""

from __future__ import annotations

import hashlib
import json
import math
from contextvars import ContextVar
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from src.core.copilot_brief import build_copilot_brief

# 当前请求应当注入提示词的共享事实包（2026-11-03）。
#
# 为什么用 ContextVar 而不是加一长串函数形参：委派执行链是
# `delegate → copilot_jobs.run_copilot_question → chat.send_message → _run_tool_loop
# → pipeline.answer*`，中间那几层对本参数毫无语义，逐层加形参只会扩散改动面。
# 同 `src/harness/trace.py::EXTERNAL_RUN_ID` 的既有做法。
#
# **不设 = 不注入**：普通对话（非委派）没有父 run，也就没有冻结快照，
# 此时行为与改造前完全一致（不会凭空多出一段「事实包」）。
CURRENT_PACK: ContextVar[dict | None] = ContextVar("copilot_current_fact_pack", default=None)


_CST = ZoneInfo("Asia/Shanghai")


class _ReadOnlyPack(dict):
    """兼容现有 dict 检查和 JSON 输出，禁止执行体修改父任务快照。"""

    def _readonly(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("共享事实包只读")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = __ior__ = _readonly

    def __deepcopy__(self, memo: dict) -> _ReadOnlyPack:
        return self


def freeze_pack(value: Any) -> Any:
    if isinstance(value, dict):
        return _ReadOnlyPack({k: freeze_pack(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(map(freeze_pack, value))
    return value


def _time(value: datetime | str) -> str:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return (dt.astimezone(_CST) if dt.tzinfo else dt.replace(tzinfo=_CST)).isoformat()


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    n = float(value)
    return n if math.isfinite(n) else None


def _pack_id(data: dict) -> str:
    payload = {k: v for k, v in data.items() if k not in {"pack_id", "text"}}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _usable_quote(data: dict, cutoff: datetime) -> bool:
    price = data.get("price")
    return (
        data.get("stale") is False
        and type(price) in (float, int) and math.isfinite(price) and price > 0
        and datetime.fromisoformat(data["as_of"]) <= cutoff
    )


def valid_snapshot(pack: Any) -> bool:
    """重试只读原快照，拒绝无时间锚点、损坏或被替换的内容。"""
    if not isinstance(pack, dict):
        return False
    try:
        symbols, missing = pack["symbols"], pack["missing"]
        cutoff = datetime.fromisoformat(pack["as_of"])
        return (
            cutoff.tzinfo is not None
            and isinstance(symbols, dict) and isinstance(missing, (list, tuple))
            and all(isinstance(s, str) and s for s in (*symbols, *missing))
            and not set(symbols).intersection(missing)
            and all(isinstance(q, dict) and _usable_quote(q, cutoff) for q in symbols.values())
            and pack["coverage_ok"] is (bool(symbols) and not missing)
            and pack["pack_id"] == _pack_id(pack)
            and pack["text"] == to_prompt_block(pack)
        )
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return False


def build_pack(
    symbols: list[str] | tuple[str, ...] | str,
    *,
    market: str = "CN",
    now: datetime | None = None,
    perms: list[str] | None = None,
) -> dict[str, Any]:
    """冻结一次行情。其他工具返回证据不代表该标的已有可用行情。"""
    if isinstance(symbols, str):
        symbols = symbols.replace(",", " ").split()
    requested = sorted({str(s).strip() for s in symbols if s and str(s).strip()})
    resolved = {}
    for sym in requested:
        try:
            brief = build_copilot_brief(symbol=sym, market=market, perms=perms, now=now)
            quote = brief.get("quote") or {}
            price = _number(quote.get("close"))
            if quote.get("available") is False or price is None or price <= 0:
                continue
            caliber = (brief.get("verdict") or {}).get("caliber_notes")
            resolved[sym] = {
                "price": price,
                "pct": _number(quote.get("change_pct")),
                "vol": _number(quote.get("volume")),
                "amt": _number(quote.get("amount")),
                **{k: _number(quote.get(k)) for k in ("prev_close", "open", "high", "low")},
                "source": quote.get("source") or "copilot_brief",
                "caliber": sorted(caliber) if isinstance(caliber, list) else caliber,
                "as_of": _time(quote.get("as_of") or brief.get("as_of")),
                "stale": bool(quote.get("stale") or (brief.get("session") or {}).get("stale")),
            }
        except Exception:
            continue

    # 时间锚点是整包冻结时间，各标的保留取数时刻，不改写为同一时刻。
    as_of = _time(now or datetime.now(_CST))
    cutoff = datetime.fromisoformat(as_of)
    # 过期或晚于冻结时刻的数据不能出现在子任务、提示词及可重试标的中。
    resolved = {sym: q for sym, q in resolved.items() if _usable_quote(q, cutoff)}
    missing = [sym for sym in requested if sym not in resolved]
    pack = {
        "as_of": as_of,
        "source": "SIDA-Pro FactPack Engine",
        "market": market,
        "symbols": resolved,
        "missing": missing,
        "coverage_ok": bool(resolved) and not missing,
    }
    pack["pack_id"] = _pack_id(pack)
    pack["text"] = to_prompt_block(pack)
    return pack


def to_prompt_block(pack: dict[str, Any] | None) -> str:
    """将事实包转换为给人读的事实包文本（含 as_of / 来源 / 各标的几行 / 缺项）。"""
    if not pack:
        return ""
    
    lines: list[str] = []
    lines.append(f"【共享事实包】ID: {pack.get('pack_id')} | 冻结时间: {pack.get('as_of')} | 来源: {pack.get('source')}")
    
    syms = pack.get("symbols", {})
    if syms:
        lines.append("--- 标的快照摘要 ---")
        for sym, dat in sorted(syms.items()):
            price = dat.get("price")
            pct = dat.get("pct")
            stale = dat.get("stale", False)
            as_of = dat.get("as_of")
            pct_str = f"{pct:+.2f}%" if pct is not None else "—"
            price_str = f"{price:.2f}" if price is not None else "—"
            stale_str = " (陈旧)" if stale else ""
            lines.append(f"• {sym}: 现价 {price_str} | 涨跌幅 {pct_str} | 行情取数时间 {as_of}{stale_str} | 来源 {dat.get('source')}")
    
    missing = pack.get("missing", [])
    if missing:
        lines.append(f"--- 缺失/取数失败标的 ({len(missing)}) ---")
        lines.append(f"• {', '.join(missing)} (未获取到有效行情或指标，拒绝补0/编造)")
        
    return "\n".join(lines)


def current_pack() -> dict | None:
    """当前请求该注入的事实包；没有（普通对话）返回 None。"""
    return CURRENT_PACK.get()


def apply_fact_pack_to_quotes(fact_pack: dict | None, symbol: str, default_quote: dict | None) -> dict | None:
    """若 fact_pack 中包含该标的的快照数据，直接复用事实包中的现价/涨跌幅/时间，
    防止委派子任务在同一分钟内再次向上游发起重复行情请求。
    """
    if not fact_pack or not isinstance(fact_pack, dict):
        return default_quote
    if symbol in (fact_pack.get("missing") or []):
        return None
    syms_data = fact_pack.get("symbols") or {}
    if symbol in syms_data and syms_data[symbol].get("price") is not None:
        dat = syms_data[symbol]
        return {
            "available": True, "price": dat["price"], "close": dat["price"],
            "change_pct": dat.get("pct"), "as_of": dat.get("as_of"),
            "volume": dat.get("vol"), "amount": dat.get("amt"),
            **{k: dat.get(k) for k in ("prev_close", "open", "high", "low")},
            "source": f"{dat.get('source', 'brief')} (via FactPack {fact_pack.get('pack_id', '')})",
            "stale": dat.get("stale", False), "degraded_reason": None,
        }
    return default_quote
