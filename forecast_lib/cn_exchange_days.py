"""A 股交易日的唯一维护源。年末按交易所公告更新，运行 scripts/sync_exchange_calendar.py。

预测引擎在独立容器和主机上只部署 forecast_lib/*.py，故分发相同的纯标准库模块。
请勿直接修改 forecast_lib 下的副本。周末始终休市，行政补班不产生交易日。
"""
from __future__ import annotations

from datetime import date


class TradingCalendarError(RuntimeError):
    """未覆盖的年份不能用星期几猜测交易日。"""


# 每组为 (月, 起始日, 结束日)，含两端。跨月拆开记录。
_CLOSURES = {
    2025: (
        (1, 1, 1), (1, 28, 31), (2, 1, 4), (4, 4, 6), (5, 1, 5),
        (5, 31, 31), (6, 1, 2), (10, 1, 8),
    ),
    2026: (
        (1, 1, 3), (2, 16, 23), (4, 4, 6), (5, 1, 5),
        (6, 19, 21), (9, 25, 27), (10, 1, 7),
    ),
    # 上证函〔2026〕4229号，2026-12-23 发布
    # https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml
    2027: (
        (1, 1, 3), (2, 5, 13), (4, 3, 5), (5, 1, 5),
        (6, 9, 9), (9, 15, 15), (10, 1, 7),
    ),
    # KI-028 仅作预估，2027 年底须对照交易所正式公告替换并从 ESTIMATED_YEARS 移除。
    2028: (
        (1, 1, 3), (1, 26, 31), (2, 1, 1), (4, 4, 6), (5, 1, 5),
        (5, 28, 30), (9, 12, 14), (10, 1, 7),
    ),
}
ESTIMATED_YEARS = frozenset({2028})
_HOLIDAYS = frozenset(
    date(year, month, day)
    for year, ranges in _CLOSURES.items()
    for month, start, end in ranges
    for day in range(start, end + 1)
)


def is_exchange_day(day: date) -> bool:
    """先验证年份，表外日期（含周末）一律报错。输入为沪深本地日期。"""
    if day.year not in _CLOSURES:
        raise TradingCalendarError(
            f"交易日历未覆盖 {day.year} 年（范围 {min(_CLOSURES)}–{max(_CLOSURES)}），请更新交易日历"
        )
    return day.weekday() < 5 and day not in _HOLIDAYS
