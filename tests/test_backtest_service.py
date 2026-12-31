"""B2.4: 回测服务(金叉策略) 与端点冒烟。"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from src.core.backtest.data_adapter import PriceBar
from src.core.trading_calendar import is_trading_day


def _days() -> list[str]:
    return [d.isoformat() for i in range(90)
            if is_trading_day(d := date(2026, 1, 1) + timedelta(days=i))]


def _bars() -> list[PriceBar]:
    """先横盘后上涨 → 触发 MA5 上穿 MA20。"""
    out = []
    price = 10.0
    for i in range(60):
        if i < 40:
            price = 10.0 + (0.01 if i % 2 else -0.01)   # 横盘
        else:
            price *= 1.02                               # 连续上涨
        out.append(PriceBar(date=f"2026-06-{i + 1:02d}", open=price, high=price * 1.01,
                            low=price * 0.99, close=price, volume=1_000_000))
    return out


def test_run_backtest_produces_trades_and_metrics(monkeypatch):
    from src.core.backtest import service

    monkeypatch.setattr(service, "load_price_history", lambda code, mkt, days=800: _bars())
    res = service.run_backtest(symbols=["600000"], start_date="2026-06-01",
                               end_date="2026-08-30", holding_days=5)

    assert res["signals"] >= 1
    assert res["trades"], "应至少成交一笔"
    assert res["metrics"]["trades"] == len(res["trades"])
    assert {"sharpe", "sortino", "kalmar", "max_drawdown"} <= set(res["metrics"])
    # 净值曲线逐日(B0.1 契约)
    assert len(res["equity_curve"]) == len(res["equity_dates"]) >= 2
    assert res["params"]["strategy"] == "ma5_cross_ma20"


def test_run_backtest_skips_short_history(monkeypatch):
    from src.core.backtest import service

    monkeypatch.setattr(service, "load_price_history", lambda code, mkt, days=800: [])
    res = service.run_backtest(symbols=["600000"])
    assert res["trades"] == [] and res["skipped_symbols"] == ["600000"]


def test_backtest_router_importable():
    from src.web.api.backtest import router

    assert any(r.path == "/run" for r in router.routes)


def test_first_day_loss_and_last_bar_boundary(monkeypatch):
    """同一组行情逐日延长，末日入场不可当天回款，首日浮亏不可从收益分母消失。"""
    from src.core.backtest import service

    days = _days()
    closes = [10] * 28 + [10.2, 9.8, 10.1, 10.1]
    bars = [
        PriceBar(days[i], 10.2 if i == 29 else c, 10.2 if i == 29 else c, c, c, 1e6)
        for i, c in enumerate(closes)
    ]
    monkeypatch.setattr(service, "load_price_history", lambda *args, **kwargs: bars[:n])
    for n in (30, 31, 32):
        res = service.run_backtest(symbols=["600000"], holding_days=1)
        assert res["open_positions"] == []
        if n == 30:
            assert res["trades"] == [] and res["skipped_signals"] == 1
            assert res["equity_curve"] == [1_000_000]
            continue
        (trade,) = res["trades"]
        assert trade["entry_date"] < trade["exit_date"]
        assert res["metrics"]["total_pnl"] == -1180.6598
        assert res["equity_curve"][-1] == 998819.3402
        assert res["metrics"]["total_return"] == -0.001181
        assert res["metrics"]["max_drawdown"] == 0.003996
        assert res["metrics"]["annualized_return"] < 0


def test_profitable_only_result_is_strict_json(monkeypatch):
    from src.core.backtest import service

    bars = [PriceBar(f"2026-06-{i:02d}", 10, 10, 10, 10, 1e6) for i in range(1, 28)]
    bars += [PriceBar(f"2026-06-{i:02d}", p, p, p, p, 1e6)
             for i, p in enumerate((10.1, 10.2, 10.5), 28)]
    monkeypatch.setattr(service, "load_price_history", lambda *args, **kwargs: bars)
    res = service.run_backtest(symbols=["600000"], holding_days=1)
    assert res["metrics"]["total_pnl"] > 0 and res["metrics"]["profit_factor"] is None
    json.dumps(res, allow_nan=False)


def test_date_window_allows_warmup_but_never_trades_past_cutoff(monkeypatch):
    from src.core.backtest import service

    days = _days()
    closes = [10.0] * 30 + [10.2, 10.3, 10.1, 10.5, 10.8, 11.0]
    bars = [PriceBar(days[i], p, p, p, p, 1e6) for i, p in enumerate(closes)]
    monkeypatch.setattr(service, "load_price_history", lambda *args, **kwargs: bars)
    args = dict(symbols=["600000"], holding_days=4)

    # 末日产生金叉，或末日才轮到开仓。两者都不能用截止日后的行情。
    for cutoff in (days[30], days[31]):
        res = service.run_backtest(**args, start_date=days[30], end_date=cutoff)
        assert res["signals"] == res["skipped_signals"] == 1
        assert res["trades"] == [] and res["open_positions"] == []

    # 起点即金叉。预热可见，末日仍未到期，按当日收盘结算。
    res = service.run_backtest(**args, start_date=days[30], end_date=days[32])
    (trade,) = res["trades"]
    assert (trade["entry_date"], trade["exit_date"], trade["exit_reason"]) == (days[31], days[32], "eod")
    assert res["equity_dates"] == days[31:33]
    assert res["metrics"]["total_pnl"] < 0
    assert service.run_backtest(**args, start_date=days[31], end_date=days[32])["signals"] == 0
    assert service.run_backtest(**args, end_date=days[28])["skipped_symbols"] == ["600000"]

    # 改动或删除全部未来行情后，输出逐项不变。
    del bars[33:]
    assert service.run_backtest(**args, start_date=days[30], end_date=days[32]) == res
    assert service.run_backtest(
        **args, start_date=days[30] + "T23:59:59Z", end_date=days[32].replace("-", ""),
    ) == res


def test_blocked_sale_on_cutoff_keeps_open_position_even_when_later_tradable(monkeypatch):
    from src.core.backtest import service

    days = _days()
    closes = [10.0] * 30 + [10.2, 10.0, 9.0, 9.1]
    bars = [PriceBar(days[i], p, p, p, p, 1e6) for i, p in enumerate(closes)]
    monkeypatch.setattr(service, "load_price_history", lambda *args, **kwargs: bars)
    res = service.run_backtest(symbols=["600000"], end_date=days[32], holding_days=1)
    assert not res["trades"] and res["equity_dates"][-1] == days[32]
    (position,) = res["open_positions"]
    assert (position["mark_date"], position["mark_price"]) == (days[32], 9.0)
    assert res["metrics"]["unrealized_pnl"] < 0


def test_backtest_api_date_contract(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.core.backtest import service
    from src.web.api import backtest

    app = FastAPI()
    app.include_router(backtest.router, prefix="/api/backtest")
    app.dependency_overrides[backtest.get_current_user] = lambda: object()
    calls = []

    def load(*args, **kwargs):
        calls.append(args)
        return []

    monkeypatch.setattr(service, "load_price_history", load)
    with TestClient(app) as client:
        for window in [
            {"start_date": "2026-03-01", "end_date": "20260228"},
            {"end_date": "2026-02-29"}, {"start_date": "20261301"},
            {"end_date": "2026-02-27garbage"}, {"start_date": "2026-02-27T25:00:00Z"},
        ]:
            response = client.post("/api/backtest/run", json={"symbols": ["600000"], **window})
            assert response.status_code == 422
            with pytest.raises(ValueError):
                service.run_backtest(symbols=["600000"], **window)
        assert calls == []

        for start, end, expected in [
            (" 20260227 ", "2026-02-27", ("2026-02-27", "2026-02-27")),
            ("2026-02-27T00:00:00+08:00", "2026-02-28T23:59:59.123Z", ("2026-02-27", "2026-02-28")),
            ("", "2026-02-28 15:00:00", ("", "2026-02-28")),
            ("  ", "", ("", "")),
        ]:
            response = client.post("/api/backtest/run", json={
                "symbols": ["600000"], "start_date": start, "end_date": end,
            })
            assert response.status_code == 200
            params = response.json()["params"]
            assert (params["start_date"], params["end_date"]) == expected
