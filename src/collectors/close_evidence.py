"""同一轮收盘异常的旁证。不向行情字段补数，缺证据不放行。"""
from __future__ import annotations

import math
from datetime import date, datetime, time
from time import monotonic
from typing import Callable

import requests

from src.core.trading_calendar import is_trading_day, trading_days_between


def ipo_window(listing: date | None, day: date, code: str) -> bool:
    # 沪深全面注册制后的前五个交易日；北交所不适用次日豁免。
    return bool(listing and code.endswith((".SH", ".SZ")) and date(2023, 4, 10) <= listing < day
                and (day - listing).days < 30 and is_trading_day(listing) and is_trading_day(day)
                and trading_days_between(listing, day, inclusive=True) < 5)


def report(name: str, condition: str) -> list[dict]:
    try:
        response = requests.get("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
            "reportName": name, "columns": "ALL", "filter": condition, "pageSize": 200,
            "pageNumber": 1, "source": "WEB", "client": "WEB"}, timeout=5, allow_redirects=False)
        response.raise_for_status()
        payload = response.json()
        result = payload["result"]
        rows = result["data"]
        if (payload.get("success") is True and result["pages"] == 1 and isinstance(rows, list)
                and len(rows) == result["count"] and all(isinstance(r, dict) for r in rows)):
            return rows
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError):
        pass
    return []


def full_halt(rows: list[dict], code: str, first: date, last: date, *, resume: bool) -> bool:
    # DATETIME 也会返回将来才开始的停牌。只认完整交易时段，复牌必须有明确截止日。
    for r in rows:
        if r.get("SECUCODE") != code or r.get("SUSPEND_EXPIRE") not in ("停牌一天", "连续停牌"):
            continue
        try:
            start = datetime.fromisoformat(r["SUSPEND_START_TIME"])
            end = r["SUSPEND_END_TIME"]
            if start > datetime.combine(first, time(9, 30)):
                continue
            if end is None:
                return not resume and r["SUSPEND_EXPIRE"] == "连续停牌"
            stop = datetime.fromisoformat(end)
            if stop >= datetime.combine(last, time(15)) and (not resume or stop.date() == last):
                return True
        except (ValueError, TypeError, KeyError):
            continue
    return False


def checked_amount(front: dict, raw: dict, code: str, day: date, blocks: Callable) -> tuple[float, str] | None:
    """先核对 TQ 不复权价域；北交所再验同日大宗逐笔及扣除后的剩余均价。"""
    try:
        def index(node: dict) -> int:
            dates = [date.fromisoformat(str(d)) for d in node["Date"]]
            if (node.get("ErrorId") not in (None, 0, "0") or dates != sorted(set(dates))
                    or any(len(node[f]) != len(dates) for f in ("Amount", "Volume", "Open", "High", "Low", "Close"))):
                raise ValueError("invalid_series")
            return dates.index(day)

        i, j = index(front), index(raw)
        if any(float(front[f][i]) != float(raw[f][j]) for f in ("Volume", "Amount")):
            return None
        vol, amt, o, h, low, c = (float(raw[f][j]) for f in ("Volume", "Amount", "Open", "High", "Low", "Close"))
        total = amt * 10000
        if not (all(math.isfinite(x) and x > 0 for x in (vol, total, o, h, low, c))
                and vol.is_integer() and low <= min(o, c) <= max(o, c) <= h):
            return None
        if low - 0.01 <= total / vol <= h + 0.01:
            return total, "unadjusted"
        if not code.endswith(".BJ"):
            return None
        left, cash = vol, total
        for row in blocks():
            p, v, a = (float(row[f]) for f in ("DEAL_PRICE", "DEAL_VOLUME", "DEAL_AMT"))
            if not (row["SECUCODE"] == code and datetime.fromisoformat(row["TRADE_DATE"]).date() == day
                    and float(row["CLOSE_PRICE"]) == c and v.is_integer() and p > 0 and v > 0 and a > 0
                    and abs(p * v - a) < 0.005):
                return None
            left -= v
            cash -= a
        if 0 < left < vol and cash > 0 and low <= cash / left <= h:
            return total, "block"
    except (TypeError, IndexError, ValueError, KeyError, OverflowError):
        pass
    return None


class Evidence:
    """只在异常时访问；缓存及预算限于本轮。"""
    def __init__(self, rpc: Callable, day: date, deadline: float, count: int):
        self.day = day
        self.rpc = rpc
        self.deadline = deadline
        self.count = count
        self.calls = 0
        self.halts: dict[date, list[dict]] = {}
        self.audit: dict[str, list[str]] = {}

    def allow(self) -> bool:
        self.calls += 1
        return self.calls <= 48 and monotonic() < self.deadline

    def mark(self, kind: str, code: str) -> None:
        self.audit.setdefault(kind, []).append(code)

    def halt(self, code: str, first: date, last: date, *, resume: bool) -> bool:
        if last not in self.halts:
            self.halts[last] = report("RPT_CUSTOM_SUSPEND_DATA_INTERFACE",
                                      f"(DATETIME='{last}')(MARKET=\"全部\")") if self.allow() else []
        return full_halt(self.halts[last], code, first, last, resume=resume)

    def amount(self, node: dict, code: str) -> float | None:
        if not self.allow():
            return None
        try:
            data = self.rpc("get_market_data", {"stock_list": [code], "period": "1d", "count": self.count,
                                                "dividend_type": "none", "fill_data": False}, timeout=5)
            if data.get("ErrorId") not in (None, 0, "0"):
                return None

            def blocks() -> list[dict]:
                condition = f"(TRADE_DATE='{self.day}')(SECURITY_CODE=\"{code[:6]}\")"
                return report("RPT_DATA_BLOCKTRADE", condition) if self.allow() else []

            result = checked_amount(node, data[code], code, self.day, blocks)
            if result:
                self.mark(result[1], code)
                return result[0]
        except Exception:  # 旁证缺失不能丢掉已核验 OHLCV
            pass
        return None
