"""用实际策略配置、API 和隔离报价检查漏筛、漏计和伪零命中。"""

import pytest
from fastapi import HTTPException

from src.core.strategy_library import _evaluate_strategy, strategy_unavailable_reason
from src.web.api import strategies as api


@pytest.fixture
def configs():
    return api._load_strategies()


def _quote(symbol="600000", **values):
    return {
        "symbol": symbol, "market": "CN", "current_price": 10, "change_pct": 2,
        "pe_ratio": 7, "pb_ratio": 1, "total_market_value": 550, "volume_ratio": 2,
        "turnover_rate": 2, "turnover": 100_000_000, **values,
    }


def _evaluate(cfg, q):
    return _evaluate_strategy(cfg, q, "test", "600000", "CN")


def test_each_published_threshold_is_inclusive_and_requires_its_own_field(configs):
    fields = {
        "price": "current_price", "change_pct": "change_pct", "volume_ratio": "volume_ratio",
        "turnover_rate": "turnover_rate", "market_cap": "total_market_value",
        "pe_ttm": "pe_ttm", "pb": "pb_ratio", "dark_flow_net": "dark_flow_net",
    }
    for strategy, cfg in configs.items():
        if strategy == "data_completeness":
            continue
        rules = {key: v for key, v in cfg.items() if key.endswith(("_min", "_max"))}
        rules.update(cfg.get("filter", {}))
        for key, threshold in rules.items():
            prefix, op = key.rsplit("_", 1)
            field = fields[prefix]
            isolated = {"filter": {key: threshold}}
            assert not _evaluate(isolated, {})["evaluated"], (strategy, key)
            for offset in (-0.001, 0, 0.001):
                result = _evaluate(isolated, {field: threshold + offset})
                expected = offset >= 0 if op == "min" else offset <= 0
                assert result["evaluated"] and result["passed"] is expected, (strategy, key, offset)


@pytest.mark.parametrize("amount,passes", [
    (None, False), (-10_000_000, False), (7_999_999, False), (8_000_000, True), (10_000_000, True),
])
def test_dark_threshold_and_incomplete_ranking(configs, amount, passes):
    cfg = configs["dark_flow_tracking"]
    q = _quote(dark_flow_net=amount)
    threshold_only = _evaluate({"filter": cfg["filter"]}, q)
    assert threshold_only["passed"] is passes
    assert ("dark_flow_net" in threshold_only["missing_fields"]) == (amount is None)
    result = _evaluate(cfg, q)
    assert not result["evaluated"] and not result["passed"] and result["score"] is None
    assert "divergence_strength" in result["missing_fields"]


async def test_every_published_config_has_all_evaluators(configs):
    catalog = await api.list_strategies()
    unavailable = {"sentiment_adaptive", "event_catalyst", "dark_flow_tracking"}
    assert {s["id"] for s in catalog["items"] if s["unavailable_reason"]} == unavailable
    for row in catalog["items"]:
        key = row["id"]
        cfg = configs[key]
        if key in unavailable:
            assert not row["available_now"]
            assert (await api.get_strategy(key))["unavailable_reason"] == row["unavailable_reason"]
            for entry, request in (
                (api.scan_strategy, api.ScanRequest(strategy_id=key, symbols=["600000"])),
                (api.apply_strategy, api.ApplyRequest(strategy_id=key, symbol="600000")),
            ):
                with pytest.raises(HTTPException) as exc:
                    await entry(request)
                assert exc.value.status_code == 422
            continue
        result = _evaluate(cfg, _quote())
        assert result["evaluated"]
        assert {f["factor"] for f in result["score_breakdown"]} == set(cfg["ranking_factors"])
        for rule in cfg["filter"]:
            bad = {**cfg, "filter": {**cfg["filter"], rule: 1e8 if rule.endswith("_min") else -1e8}}
            assert not _evaluate(bad, _quote())["passed"]


@pytest.mark.parametrize("invalid", [
    {"filter": {"unknown_min": 1}}, {"filter": {"price_min": float("nan")}},
    {"ranking_factors": {"fake": 0.3}}, {"ranking_factors": {"low_pe": -1}},
])
def test_unknown_rules_never_pass(invalid):
    assert strategy_unavailable_reason(invalid)
    assert not _evaluate(invalid, _quote())["passed"]


@pytest.mark.parametrize("strategy", ["dual_low", "momentum_quality"])
def test_turnover_in_yuan_is_not_constant(configs, strategy):
    cfg = configs[strategy]
    scores = []
    for amount, expected in [(1_000_000, 0), (10_000_000, 0), (100_000_000, 50),
                             (300_000_000, 75), (500_000_000, 100), (1_000_000_000, 100)]:
        result = _evaluate(cfg, _quote(turnover=amount))
        assert result["passed"]
        factor = next(f for f in result["score_breakdown"] if f["factor"] == "stable_amount")
        assert factor["score"] == expected
        scores.append(result["score"])
    assert scores[4] - scores[1] == pytest.approx(20)
    assert not _evaluate(cfg, _quote(turnover=None))["evaluated"]


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, "2"])
def test_missing_factor_only_field_is_not_a_neutral_score(configs, bad):
    out = _evaluate(configs["low_volatility_quality"], _quote(volume_ratio=bad))
    assert not out["evaluated"] and not out["passed"] and out["score"] is None
    assert out["missing_fields"] == ["volume_ratio"]


async def test_scan_coverage_and_custom_symbols(monkeypatch):
    request = api.ScanRequest(strategy_id="capital_heat", symbols=["600000", "600001", "600002", "600003", "600000"])

    def fetch(*args):
        return [_quote(), _quote("600001", change_pct=-2), _quote("600002", volume_ratio=None),
                _quote("600003", current_price=float("nan")), _quote("600004"), _quote("600003", market="US")]

    monkeypatch.setattr("marketdata.vendors.tencent.TencentQuoteVendor.fetch", fetch)
    out = await api.scan_strategy(request)
    assert out["coverage"] == "partial"
    assert (out["scanned"], out["quoted"], out["evaluated"], out["total"]) == (4, 3, 2, 1)
    assert out["evaluated_symbols"] == ["600000", "600001"]
    assert [item["symbol"] for item in out["items"]] == ["600000"]


async def test_zero_matches_vs_no_data(monkeypatch):
    req = api.ScanRequest(strategy_id="capital_heat", symbols=["600000"])

    def fail(*args):
        raise TimeoutError()

    vendor = "marketdata.vendors.tencent.TencentQuoteVendor.fetch"
    monkeypatch.setattr(vendor, fail)
    out = await api.scan_strategy(req)
    assert out["coverage"] == "unavailable" and out["quoted"] == out["evaluated"] == 0
    monkeypatch.setattr(vendor, lambda *_: [_quote(volume_ratio=None)])
    out = await api.scan_strategy(req)
    assert out["coverage"] == "unavailable" and out["quoted"] == 1 and out["evaluated"] == 0
    monkeypatch.setattr(vendor, lambda *_: [_quote(change_pct=-2)])
    out = await api.scan_strategy(req)
    assert out["coverage"] == "complete" and out["total"] == 0 and out["evaluated"] == 1
    monkeypatch.setattr("src.web.stock_list.get_stock_list", lambda: [])
    with pytest.raises(HTTPException) as exc:
        await api.scan_strategy(api.ScanRequest(strategy_id="dual_low"))
    assert exc.value.status_code == 503


async def test_same_snapshot_ranking_and_applied_score(monkeypatch):
    from marketdata.types import Quote

    snap = [_quote("600000", turnover=1e7), _quote("600001", turnover=5e8), _quote("600002", turnover=1e8)]
    monkeypatch.setattr("marketdata.vendors.tencent.TencentQuoteVendor.fetch", lambda *_: [Quote(**q) for q in snap])
    req = api.ScanRequest(strategy_id="dual_low", symbols=[q["symbol"] for q in snap], limit=2)
    result = await api.scan_strategy(req)
    assert [x["symbol"] for x in result["items"]] == ["600001", "600002"]
    assert result["evaluated"] == result["total"] == 3
    from types import SimpleNamespace
    prices = SimpleNamespace(quotes=lambda symbols, market: [snap[1]])
    monkeypatch.setattr("src.core.marketdata_client.get_market_data", lambda: prices)
    out = await api.apply_strategy(api.ApplyRequest(strategy_id="dual_low", symbol="600001"))
    assert out["score"] == result["items"][0]["score"]
    with pytest.raises(HTTPException) as exc:
        await api.apply_strategy(api.ApplyRequest(strategy_id="dual_low", symbol="600000"))
    assert exc.value.status_code == 503
