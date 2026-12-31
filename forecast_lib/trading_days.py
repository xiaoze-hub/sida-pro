"""独立预测引擎的 A 股日历。交易所数据由 scripts/sync_exchange_calendar.py 同步。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

if __package__:
    from .cn_exchange_days import ESTIMATED_YEARS, TradingCalendarError, is_exchange_day
else:  # 独立脚本直接将 forecast_lib 加入 sys.path
    from cn_exchange_days import ESTIMATED_YEARS, TradingCalendarError, is_exchange_day


class InvalidTargetDate(ValueError):
    """仅标识用户填写的目标日期非法，供代理与其他参数错误区分。"""


def _as_date(d: date | datetime) -> date:
    return d.date() if isinstance(d, datetime) else d


def is_trading_day(d: date | datetime) -> bool:
    """周末和交易所公告休市日均不开市。2028 仍为预估，表外年份显式报错。"""
    return is_exchange_day(_as_date(d))


def next_trading_day(d: date | datetime) -> date:
    """下一个交易日（严格大于 d）。表外年份抛错。"""
    cur = _as_date(d)
    while True:
        cur += timedelta(days=1)
        if is_trading_day(cur):
            return cur


def next_trading_days(start: date | datetime, n: int) -> list[date]:
    """从 start 次日取足 n 个交易日。遇表外年份不返回半截结果。"""
    cur = _as_date(start)
    out: list[date] = []
    for _ in range(n):
        cur = next_trading_day(cur)
        out.append(cur)
    return out


def prediction_dates(start: date, days: int, target_date: str = "") -> list[date]:
    """计算模型与报告共用的预测窗口。指定日期必须真实落在窗口内，不悄悄改期。"""
    if not target_date:
        if not 1 <= days <= 20:
            raise ValueError("预测天数应为 1 至 20 个交易日")
        return next_trading_days(start, days)

    try:
        target = date.fromisoformat(target_date)
        if target.isoformat() != target_date:
            raise ValueError
    except ValueError:
        raise InvalidTargetDate("目标日期格式应为 YYYY-MM-DD") from None
    if target <= start:
        raise InvalidTargetDate("目标日期须晚于最后一根日 K 线的日期")
    if not is_trading_day(target):
        raise InvalidTargetDate("目标日期休市，请选择 A 股交易日")

    dates: list[date] = []
    cur = start
    for _ in range(20):
        cur = next_trading_day(cur)
        dates.append(cur)
        if cur == target:
            return dates
    raise InvalidTargetDate("目标日期超出未来 20 个交易日")


def add_trading_days(start: date | datetime, n: int) -> date:
    """start 之后第 n 个交易日(n=0 返回 start 本身, 与主应用同口径)。"""
    cur = _as_date(start)
    for _ in range(abs(n)):
        cur = next_trading_day(cur) if n > 0 else _prev_trading_day(cur)
    return cur


def _prev_trading_day(d: date) -> date:
    cur = d - timedelta(days=1)
    for _ in range(30):
        if is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    raise TradingCalendarError(f"{d} 前 30 天内找不到交易日(表可能有洞)")
