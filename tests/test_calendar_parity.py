"""交易日历分发一致性。公告原始日期另见 test_trading_calendar_2027.py。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

FROM = date(2024, 1, 1)
TO = date(2028, 12, 31)


def test_forecast_calendar_is_unmodified_copy():
    root = Path(__file__).resolve().parents[1]
    source = (root / "src/core/cn_exchange_days.py").read_text(encoding="utf-8")
    deployed = (root / "forecast_lib/cn_exchange_days.py").read_text(encoding="utf-8")
    assert deployed == source, "交易所日历分发文件漂移，请运行 python scripts/sync_exchange_calendar.py"


def _dates():
    d = FROM
    while d <= TO:
        yield d
        d += timedelta(days=1)


def test_forecast_calendar_matches_main_calendar_day_by_day():
    from forecast_lib import trading_days as ftd
    from src.core import trading_calendar as tc

    mismatches: list[tuple[str, object, object]] = []
    for d in _dates():
        try:
            a: object = ftd.is_trading_day(d)
        except Exception as e:  # noqa: BLE001
            a = f"ERR:{type(e).__name__}"
        try:
            b: object = tc.is_trading_day(d)
        except Exception as e:  # noqa: BLE001
            b = f"ERR:{type(e).__name__}"
        if a != b:
            mismatches.append((d.isoformat(), a, b))
        if len(mismatches) > 20:  # 只报前 20 条, 避免刷屏
            break

    assert mismatches == [], (
        "forecast_lib 与 src.core 的交易日历不一致: "
        f"{mismatches[:20]}"
    )


def test_forecast_next_trading_days_matches_main_equivalent():
    """`next_trading_days` 的第一个日期必须与主应用口径一致(预测目标日就取这个)。"""
    from forecast_lib import trading_days as ftd
    from src.core import trading_calendar as tc

    for start in (date(2026, 9, 30), date(2026, 10, 1), date(2027, 2, 5), date(2025, 5, 1)):
        got = ftd.next_trading_days(start, 3)
        # 主应用口径: 从 start 次日起逐日取交易日
        exp: list[date] = []
        cur = start + timedelta(days=1)
        while len(exp) < 3:
            if tc.is_trading_day(cur):
                exp.append(cur)
            cur += timedelta(days=1)
        assert got == exp, f"{start}: forecast={got} main={exp}"


def test_forecast_calendar_raises_outside_covered_years():
    """表外年份必须显式抛错(与主应用同口径), 不允许静默当成"非交易日"。"""
    from forecast_lib import trading_days as ftd

    with pytest.raises(ftd.TradingCalendarError):
        ftd.is_trading_day(date(2031, 1, 6))
