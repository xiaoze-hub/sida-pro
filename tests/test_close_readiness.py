"""Synthetic dated bars: stale, malformed and incomplete are not a market close."""
from datetime import date, datetime, timezone

import pytest

DAY = date(2026, 12, 11)


def node(price: float = 10.5) -> dict:
    return {"Date": ["20261210", "20261211"], "Close": [10, price], "High": [10, 11],
            "Low": [10, 9], "Open": [10, 10], "Volume": [10000, 10000], "Amount": [10, 10]}


@pytest.mark.parametrize(("code", "previous", "close"), [
    ("000838.SZ", 0.48, 0.43), ("002547.SZ", 1.25, 1.38), ("300152.SZ", 0.48, 0.58),
])
def test_close_accepts_exact_cent_limit_not_a_percentage_approximation(
    code: str, previous: float, close: float,
) -> None:
    from src.collectors.close_market import parse_bar

    # 低价股整分限价可能超过比例阈值；同一根的前收、OHLC 和金额仍须通过核验。
    raw = node() | {"Close": [previous, close], "Open": [previous, close],
                    "High": [previous, close], "Low": [previous, close], "Amount": [previous, close]}
    bar = parse_bar(raw, code, "测试", DAY)
    assert bar.previous == previous and bar.kline.close == close and bar.amount == close * 10000
    outside = close + (0.01 if close > previous else -0.01)
    for changes in ({"Close": [previous, outside], "High": [previous, max(close, outside)],
                     "Low": [previous, min(close, outside)]},
                    {"High": [previous, 2]}, {"Open": [previous, close + 0.001], "High": [previous, close + 0.01]},
                    {"Close": [previous + (0.001 if close < previous else -0.001), close]}):
        with pytest.raises(ValueError):
            parse_bar(raw | changes, code, "测试", DAY)


def test_partial_close_explains_rejections_without_publishing_breadth(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.collectors import close_market as market, klines_ingestor
    from src.core import trade_phase

    codes = ["000001.SZ", "000002.SZ", "600000.SH", "600001.SH", "920001.BJ", "920002.BJ"]
    monkeypatch.setattr(trade_phase, "cn_now", lambda: datetime.fromisoformat("2026-12-11T16:00:00+08:00"))
    monkeypatch.setattr(market, "MIN_LIST", 3)
    monkeypatch.setattr(market, "_prior_pool", lambda day: ({s[:6] for s in codes} | {"600002"}, set()))
    monkeypatch.setattr(klines_ingestor, "ingest_close_rows", lambda rows: None)
    monkeypatch.setattr(market, "_read_bars", lambda day, bars: {"000001": bars["000001"]})
    monkeypatch.setattr(market, "_breadth", lambda *args: pytest.fail("partial cannot write breadth"))

    def rpc(method: str, params: dict, **kwargs: object) -> object:
        if method == "get_stock_list":
            return [{"Code": c} for c in codes]
        assert method == "get_market_data"
        return {codes[0]: node(), codes[1]: node() | {"Date": ["20261209", "20261211"]},
                codes[2]: node(12) | {"High": [10, 12]}, codes[3]: node(),
                codes[4]: node() | {"Date": ["private-error"]}}

    result = market.collect(DAY, rpc=rpc)
    assert not result["ok"] and result["status"] == "partial" and result["expected_count"] == 7
    assert result["missing_count"] == 6 and "private-error" not in str(result)
    assert result["missing_reasons"] == {"missing_previous": 1, "quality_rejected": 1,
                                         "readback_mismatch": 1, "invalid_response": 1,
                                         "missing_target": 1, "missing_from_list": 1}
    assert result["missing_sample"]["000002"] == "missing_previous"


def test_effective_universe_and_target_bar() -> None:
    from src.collectors.close_market import parse_bar, stock_codes

    names = stock_codes([{"Code": k, "Name": "测试"} for k in (
        "000001.SZ", "920113.BJ", "600000.SH", "000905.SH", "510300.SH", "600000.SZ", "301639")])
    assert set(names) == {"000001.SZ", "920113.BJ", "600000.SH"}
    bar = parse_bar(node(), "000001.SZ", "*ST测试", DAY)
    assert bar.amount == 100000 and bar.previous == 10 and bar.kline.volume == 10000
    assert parse_bar(node() | {"Amount": [10, 0]}, "000001.SZ", "测试", DAY).amount is None
    assert parse_bar(node() | {"Amount": [10, 10000]}, "000001.SZ", "测试", DAY).amount is None


@pytest.mark.parametrize("change", [{"Date": ["20261209", "20261210"]}, {"Volume": [1, float("nan")]},
                                   {"Date": ["20261211", "20261211"]}, {"High": [10, 9]},
                                   {"Date": ["20261209", "20261211"]}, {"Close": [10, float("inf")]}])
def test_stale_invalid_or_gap_never_ready(change: dict) -> None:
    from src.collectors.close_market import parse_bar

    with pytest.raises(ValueError):
        parse_bar(node() | change, "000001.SZ", "平安银行", DAY)

@pytest.mark.parametrize(("clock", "expected"), [
    ("2026-12-11T07:55:00+00:00", None),
    ("2026-12-11T08:00:00+00:00", DAY),
    ("2026-12-11T09:10:00+00:00", DAY),
    ("2026-12-11T10:31:20+00:00", DAY),
    ("2026-12-12T08:00:00+00:00", DAY),
    ("2026-12-14T07:40:00+08:00", DAY),
    ("2026-10-02T17:10:00+08:00", date(2026, 9, 30)),
])
def test_due_cst(clock: str, expected: date | None) -> None:
    from src.core.close_readiness import due

    target, stages = due(datetime.fromisoformat(clock))
    assert target == expected
    if expected is None:
        assert not stages
    elif clock == "2026-12-11T08:00:00+00:00":
        assert stages == ("market",)
    else:
        assert set(stages) == {"market", "futures"}


def test_scheduler_uses_exchange_time_and_boot_repair(monkeypatch) -> None:
    from src.core.market_breadth_scheduler import MarketBreadthScheduler
    from src.core import scheduler_registry

    service = MarketBreadthScheduler(timezone="UTC")
    monkeypatch.setattr(service.scheduler, "start", lambda: None)
    monkeypatch.setattr(scheduler_registry, "register", lambda *a: None)
    service.start()
    jobs = {job.id: job for job in service.scheduler.get_jobs()}
    for name, clock in (("klines-fullmarket-daily", "10:00"), ("close-readiness-market", "08:00"),
                        ("index-futures-daily", "09:10"), ("close-retry-11", "11:00"), ("close-retry-22", "22:00")):
        job = jobs[name]
        assert job.coalesce and job.max_instances == 1 and job.misfire_grace_time == 300
        fire = job.trigger.get_next_fire_time(None, datetime(2026, 12, 11, tzinfo=timezone.utc))
        assert fire.astimezone(timezone.utc).strftime("%H:%M") == clock
    assert {"market_breadth_boot_backfill", "market_breadth_daily"} <= set(jobs)
    assert sum(k.startswith("close-retry-") for k in jobs) == 12
