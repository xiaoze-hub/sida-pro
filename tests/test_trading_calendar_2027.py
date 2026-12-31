"""独立核验上证函〔2026〕4229号，休市范围只从公告录入，不从生产代码推导。

https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml
"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from forecast_lib import trading_days as forecast
from src.core import trading_calendar as main


# 每个假期前最后交易日、假期后首个交易日。周末包括 02-14 在内均休市。
BOUNDARIES = [
    ("2026-12-31", "2027-01-04"),
    ("2027-02-04", "2027-02-15"),
    ("2027-04-02", "2027-04-06"),
    ("2027-04-30", "2027-05-06"),
    ("2027-06-08", "2027-06-10"),
    ("2027-09-14", "2027-09-16"),
    ("2027-09-30", "2027-10-08"),
]


def test_every_day_against_sse_notice():
    intervals = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in BOUNDARIES]
    days = [date(2027, 1, 1) + timedelta(days=i) for i in range(365)]
    expected = [d for d in days if d.weekday() < 5 and not any(a < d < b for a, b in intervals)]
    assert len(expected) == 243
    assert [d for d in days if main.is_trading_day(d)] == expected
    assert [d for d in days if forecast.is_trading_day(d)] == expected
    assert forecast.next_trading_days(date(2026, 12, 31), len(expected)) == expected


@pytest.mark.parametrize(("before", "after"), BOUNDARIES)
def test_exchange_holiday_sequences(before, after):
    from src.core.prediction_outcome import _add_trading_days

    last, first = date.fromisoformat(before), date.fromisoformat(after)
    assert main.next_trading_day(last) == forecast.next_trading_day(last) == first
    assert main.prev_trading_day(first) == forecast.add_trading_days(first, -1) == last
    assert main.trading_day_anchor(first - timedelta(days=1)) == last
    assert main.trading_days_between(last, first, inclusive=True) == 1
    assert main.add_trading_days(last, 1) == _add_trading_days(last, 1) == first
    assert forecast.prediction_dates(last, 5, after) == [first]


@pytest.mark.parametrize(("iso", "trading"), [
    ("2027-02-05", False), ("2027-02-13", False), ("2027-02-15", True),
    ("2027-04-06", True), ("2027-04-25", False), ("2027-05-08", False),
    ("2027-06-10", True), ("2027-06-11", True), ("2027-09-16", True),
    ("2027-09-17", True), ("2027-09-26", False), ("2027-10-09", False),
])
def test_market_clock_and_scheduled_jobs_follow_exchange(iso, trading):
    from src.collectors.cancel_rate_sampler import _in_window
    from src.core.close_watchdog import required_day
    from src.core.copilot_schedule import _should_trigger_now
    from src.core.kline_backfill_scheduler import _is_market_day
    from src.core.quote_snapshots import in_trading_window

    point = datetime.fromisoformat(iso + "T10:00:00+08:00")
    row = SimpleNamespace(window_kind="custom", at_hhmm="10:00", last_run_date=None, weekdays="mon-sun")
    assert _should_trigger_now(row, point) is trading
    assert _is_market_day(point) is trading
    assert in_trading_window(point) is trading
    assert _in_window(point) is trading
    assert main.is_auction_time(point.replace(hour=9, minute=20)) is trading
    assert main.is_trading_session(point) is trading
    assert (main.cn_workbench_clock(point)["phase"] == "intraday") is trading
    assert (required_day(point.replace(hour=19)) == point.date()) is trading


def test_2028_is_explicitly_estimated_and_weekends_remain_closed():
    assert 2028 in main.ESTIMATED_YEARS and 2027 not in main.ESTIMATED_YEARS
    assert "预估" in main.cn_workbench_clock(datetime(2028, 1, 24, 10))["phase_text"]
    for i in range(366):
        day = date(2028, 1, 1) + timedelta(days=i)
        if day.weekday() >= 5:
            assert not main.is_trading_day(day)
            assert not forecast.is_trading_day(day)


def test_forecast_date_window_is_strict_and_complete():
    anchor = date(2027, 2, 4)
    dates = [date(2027, 2, 15), date(2027, 2, 16)]
    assert forecast.prediction_dates(anchor, 2) == dates
    assert forecast.prediction_dates(anchor, 5, "2027-02-16") == dates
    for target in ("2027-02-04", "2027-02-05", "2027-02-13", "2027-02-31", "2027-04-06"):
        with pytest.raises(forecast.InvalidTargetDate):
            forecast.prediction_dates(anchor, 1, target)
    with pytest.raises(forecast.TradingCalendarError):
        forecast.next_trading_days(date(2028, 12, 28), 2)
    with pytest.raises(forecast.TradingCalendarError):
        forecast.add_trading_days(date(2025, 1, 2), -1)


def test_forecast_service_rejects_closed_target_before_inference(monkeypatch):
    import pandas as pd
    from fastapi import HTTPException
    import forecast_server as server

    df = pd.DataFrame({"timestamp": [pd.Timestamp("2027-02-04")], "close": [12.5]})
    monkeypatch.setattr(server, "load_kline", lambda *args, **kwargs: df)
    monkeypatch.setattr(server, "get_stock_name", lambda *args: "")
    monkeypatch.setattr(server, "start_run", lambda *args, **kwargs: pytest.fail("不应启动推理"))
    monkeypatch.setattr(server, "_log", lambda *args: None)
    statuses = []
    monkeypatch.setattr(server, "_set_status", lambda tid, status: statuses.append(status))
    monkeypatch.setattr(server, "_tasks_placeholder", lambda: {"holiday": {}})
    with pytest.raises(HTTPException) as error:
        server._do_predict("600111", 5, "holiday", "2027-02-05")
    assert error.value.status_code == 400 and "休市" in error.value.detail
    assert error.value.headers == {"X-Forecast-Error": "invalid_target_date"}
    assert statuses == ["running", "error"]
    with pytest.raises(HTTPException) as bad_days:
        server._do_predict("600111", 0, "holiday", "")
    assert bad_days.value.status_code == 400
    assert not bad_days.value.headers
