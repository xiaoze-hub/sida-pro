"""合成输入调用仓内纯函数和就绪契约；不访问行情源，不代表已有生产回执。"""
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.collectors import cffex_futures, etf_market_share, margin_balance, market_breadth_amount
from src.core.caliber import CAPITAL_FLOW_TAG, DIRECTION_THS, DIRECTION_TICK, CaliberTag
from src.core.klines_fullmarket import a_share_universe
from src.core.market_breadth import BreadthBar, compute_series
from src.core.market_readiness_contract import (
    MarketDependency,
    MarketSnapshot,
    Readiness,
    assess_market_readiness,
    count_observed_numbers,
)

DAY = date(2026, 12, 11)
CN = ZoneInfo("Asia/Shanghai")
CLOSE = datetime(2026, 12, 11, 15, tzinfo=CN)
NOW = CLOSE + timedelta(hours=4)
# klines_daily_refresh.daily_job 的 coverage_receipt 口径，不是 ingest_ok_count。
KLINE = MarketDependency(
    "daily_k", "klines_daily_refresh", "cn_qfq_tq_preferred_tencent_close_volume_quality"
)
UNIVERSE = a_share_universe(
    [{"symbol": s} for s in ("600000", "000001", "600000", "920001")]
)
BARS = MarketSnapshot(
    dependency=KLINE,
    trade_date=DAY,
    collected_at=CLOSE,
    visible_at=NOW,
    valid_count=2,
    expected_count=len(UNIVERSE),
    revision=0,
    latest_revision=0,
    disclosure="published",
    verified=True,
    verified_for="decision",
)


def test_day_bars_need_an_explicit_verified_target() -> None:
    for verified in (True, False, None, 1, "true"):
        result = assess_market_readiness(
            KLINE, BARS, target_date=DAY, target_verified=verified, as_of=NOW, purpose="decision"
        )
        assert result.status == ("available" if verified is True else "unknown")
        assert result.decision_allowed is (verified is True)


def decide(required: MarketDependency, snapshot: MarketSnapshot | None) -> Readiness:
    return assess_market_readiness(
        required, snapshot, target_date=DAY, target_verified=True, as_of=NOW, purpose="decision"
    )


@pytest.mark.parametrize(
    "target", [None, "2026-12-11", CLOSE, date(2026, 12, 12), date(2026, 10, 1), date(2024, 1, 2)]
)
def test_target_is_not_derived_from_receipt_or_wall_clock(target: date | None) -> None:
    # 即使目标和回执同日也要拒绝非法类型、休市和日历无覆盖；排除“只比较日期”的假绿。
    stamp = datetime.combine(target, CLOSE.timetz()) if type(target) is date else CLOSE
    result = assess_market_readiness(
        KLINE, replace(BARS, trade_date=target, collected_at=stamp, visible_at=stamp),
        target_date=target, target_verified=True, as_of=NOW + timedelta(days=3), purpose="decision",
    )
    assert result.status == "unknown"
    assert not result.decision_allowed


@pytest.mark.parametrize("changes", [
    {"trade_date": None}, {"trade_date": CLOSE}, {"trade_date": date(2026, 12, 14)},
    {"trade_date": date(2026, 12, 6)}, {"collected_at": None}, {"visible_at": None},
    {"visible_at": datetime.max.replace(tzinfo=ZoneInfo("UTC"))},
    {"collected_at": CLOSE.replace(tzinfo=None)}, {"visible_at": NOW.replace(tzinfo=None)},
    {"collected_at": CLOSE - timedelta(days=1)}, {"collected_at": CLOSE - timedelta(seconds=1)},
    {"visible_at": CLOSE - timedelta(seconds=1)}, {"visible_at": NOW + timedelta(seconds=1)},
    {"collected_at": NOW + timedelta(seconds=1)}, {"verified": False}, {"verified": 1},
    {"revision": None}, {"revision": False}, {"revision": -1}, {"latest_revision": None},
    {"latest_revision": True}, {"revision": 1}, {"valid_count": None}, {"valid_count": True},
    {"valid_count": -1}, {"valid_count": 3}, {"valid_count": 2.0}, {"expected_count": None},
    {"expected_count": 0, "valid_count": 0}, {"expected_count": True, "valid_count": 1},
    {"expected_count": 2.0}, {"disclosure": "unknown"}, {"disclosure": "failed"},
    {"disclosure": "pending"}, {"disclosure": "ok"},
])
def test_broken_receipts_cannot_authorize_decisions(changes: dict) -> None:
    result = decide(KLINE, replace(BARS, **changes))
    assert result.status == "unknown"
    assert not result.decision_allowed


@pytest.mark.parametrize("changes,status,reason", [
    ({"valid_count": 0}, "missing", "no_valid_units"),
    ({"valid_count": 1}, "partial", "incomplete_coverage"),
    ({"trade_date": date(2026, 12, 10)}, "stale", "older_trade_date"),
    ({"latest_revision": 1}, "stale", "superseded"),
])
def test_old_partial_empty_and_replaced_are_distinct(changes: dict, status: str, reason: str) -> None:
    result = decide(KLINE, replace(BARS, **changes))
    assert (result.status, result.reason) == (status, reason)
    assert not result.decision_allowed


def test_point_in_time_and_purpose() -> None:
    utc_bars = replace(BARS, collected_at=CLOSE.astimezone(ZoneInfo("UTC")))
    assert decide(KLINE, utc_bars).decision_allowed
    assert decide(KLINE, None).status == "unknown"  # 没有回执不等于成功查询零行
    for cut in (NOW.replace(tzinfo=None), NOW - timedelta(seconds=1), NOW - timedelta(days=1)):
        result = assess_market_readiness(
            KLINE, BARS, target_date=DAY, target_verified=True, as_of=cut, purpose="decision"
        )
        assert result.status == "unknown"
    display = assess_market_readiness(
        KLINE, BARS, target_date=DAY, target_verified=True, as_of=NOW, purpose="display"
    )
    assert display.status == "available" and not display.decision_allowed


@pytest.mark.parametrize("dep", [
    replace(KLINE, source=""), replace(KLINE, source="unknown"), replace(KLINE, caliber=" "),
    replace(KLINE, caliber="UNKNOWN"), replace(KLINE, dataset="made_up"),
])
def test_even_matching_unknown_labels_are_not_verified(dep: MarketDependency) -> None:
    assert decide(dep, replace(BARS, dependency=dep)).status == "unknown"


MARGIN = MarketDependency("margin", margin_balance.REPORT_NAME, margin_balance.CALIBER)
ETF = MarketDependency("etf_shares", "SSE+SZSE", "exchange_share_api")
POSITIONS = MarketDependency("index_futures", "CFFEX", "IM2612:top20_net_lots")
INTENT = MarketDependency("main_intent", "get_main_intent", "tick")


def test_only_confirmed_pending_disclosure_is_a_delay() -> None:
    # 这是源方明确的披露状态回执；绝不因 T+1 惯例或接口空响应猜 pending。
    pending = replace(
        BARS, dependency=MARGIN, disclosure="pending", valid_count=0,
        revision=None, latest_revision=None,
    )
    for dep in (MARGIN, ETF, POSITIONS):
        result = decide(dep, replace(pending, dependency=dep))
        assert result.status == "delayed_disclosure" and not result.decision_allowed
    assert decide(KLINE, replace(pending, dependency=KLINE)).status == "unknown"
    for change in (
        {"disclosure": "failed"}, {"disclosure": "unknown"}, {"verified": False},
        {"valid_count": 1}, {"revision": 0}, {"trade_date": date(2026, 12, 10)},
        {"visible_at": NOW + timedelta(seconds=1)},
    ):
        assert decide(MARGIN, replace(pending, **change)).status == "unknown"
    assert decide(MARGIN, replace(pending, disclosure="failed")).reason == "source_failed"
    assert decide(KLINE, BARS).decision_allowed  # 两融尚未披露不拖累独立的日 K


@pytest.mark.parametrize("tag", [
    CAPITAL_FLOW_TAG, CaliberTag("ths", DIRECTION_THS, "get_decision_pioneer"),
    CaliberTag("tick", DIRECTION_TICK, "get_capital_flow"),
    CaliberTag("tick", "", "get_main_intent"), CaliberTag("tick", DIRECTION_THS, "get_main_intent"),
    CaliberTag("eastmoney4", DIRECTION_TICK, "get_main_intent"),
])
def test_no_direction_from_wrong_source_or_semantics(tag: CaliberTag) -> None:
    dep = MarketDependency("main_intent", tag.source, tag.caliber)
    fact = replace(BARS, dependency=dep, direction_semantics=tag.direction_semantics)
    assert not decide(INTENT, fact).decision_allowed
    # 上下游一致地配错也不行。
    assert decide(dep, fact).status == "unknown"


def test_intent_requires_verified_intraday_ticks_not_a_chat_string() -> None:
    tick_time = CLOSE - timedelta(hours=1)
    fact = replace(
        BARS, dependency=INTENT, direction_semantics=DIRECTION_TICK,
        collected_at=tick_time, visible_at=tick_time,
    )
    result = assess_market_readiness(
        INTENT, fact, target_date=DAY, target_verified=True, as_of=tick_time, purpose="decision"
    )
    assert result.decision_allowed
    closing = replace(fact, collected_at=CLOSE, visible_at=NOW)
    assert decide(INTENT, replace(closing, direction_semantics=None)).reason == "invalid_directional_caliber"
    premarket = replace(closing, collected_at=CLOSE - timedelta(hours=7))
    assert decide(INTENT, premarket).reason == "outside_session"
    assert decide(INTENT, replace(closing, expected_count=None)).reason == "invalid_coverage"


def test_published_margin_needs_t_plus_one_and_both_balances() -> None:
    rows = margin_balance.fetch_margin_history(
        end=DAY, fetcher=lambda _: {"result": {"data": [
            {"DIM_DATE": DAY.isoformat(), "RZYE": 20000, "RQYE": 10000},
        ]}},
    )
    row, = rows
    assert (row["fin_wan"], row["sec_wan"]) == (2, 1)
    receipt = replace(
        BARS, dependency=MARGIN, trade_date=date.fromisoformat(row["trade_date"]),
        valid_count=count_observed_numbers((row["fin_wan"], row["sec_wan"])), expected_count=2,
    )
    assert not decide(MARGIN, receipt).decision_allowed  # 东财这一路 T+1，不采信同日“已披露”
    monday = NOW + timedelta(days=3)
    published = replace(receipt, collected_at=monday, visible_at=monday)
    for snapshot, expected in ((published, "available"), (replace(published, valid_count=1), "partial")):
        result = assess_market_readiness(
            MARGIN, snapshot, target_date=DAY, target_verified=True, as_of=monday, purpose="decision"
        )
        assert result.status == expected


def test_preclose_intent_does_not_become_a_closing_fact() -> None:
    early = replace(
        BARS, dependency=INTENT, direction_semantics=DIRECTION_TICK,
        collected_at=CLOSE - timedelta(hours=1),
    )
    assert decide(INTENT, early).status == "stale"
    assert decide(INTENT, replace(early, collected_at=CLOSE)).decision_allowed


def test_breadth_counts_cannot_stand_in_for_amounts() -> None:
    counts = MarketDependency("breadth", "pg_klines_hypertable", "up_ratio")
    amounts = MarketDependency("breadth", "TQ", market_breadth_amount.CALIBER)
    bar = BreadthBar(DAY.isoformat(), up=0, down=2)
    row, = compute_series([bar])
    assert row["up_ratio"] == 0 and row["up_amount_ratio"] is None
    count_fact = replace(
        BARS, dependency=counts, trade_date=date.fromisoformat(row["trade_date"]),
        valid_count=row["up"] + row["down"] + row["flat"],
    )
    assert decide(counts, count_fact).decision_allowed
    assert decide(amounts, count_fact).status == "unknown"
    assert decide(amounts, replace(count_fact, dependency=amounts, valid_count=None)).status == "unknown"
    # 同一证券池独立核验了两只的额数据，仅一只有效；不能用家数覆盖率。
    assert decide(amounts, replace(count_fact, dependency=amounts, valid_count=1)).status == "partial"


@pytest.mark.parametrize("markets,status", [(1, "partial"), (2, "available")])
def test_etf_exchange_coverage_is_not_whole_market(markets: int, status: str) -> None:
    key = DAY.isoformat()
    days = [
        etf_market_share.SourceDay(
            market=market, requested_date=key, data_date=key,
            rows=(etf_market_share.EtfShareRow(code, "示例", 100, market),), raw_row_count=1,
        )
        for market, code in (("SSE", "510300"), ("SZSE", "159915"))
    ]
    total = etf_market_share.build_dry_run({key: days[:markets]})["market_total"]
    assert total["full_market_total"] is False
    exchange = replace(
        BARS, dependency=replace(ETF, caliber=total["complete_scope"]),
        valid_count=len(total["usable_markets"]), expected_count=len(etf_market_share.REQUIRED_MARKETS),
    )
    assert decide(ETF, exchange).status == status
    assert not decide(replace(ETF, caliber="full_market_total"), exchange).decision_allowed
    assert not decide(ETF, replace(exchange, dependency=replace(ETF, source="SC8"))).decision_allowed


def test_zero_position_is_observed_but_basis_needs_both_prices() -> None:
    # 合成 20 个有效排名；真实适配器须先核验原始数字、排名及日期，不能只看解析后的 net。
    csv = "\n".join(f"20261211,IM2612,{n},A,10,0,B,5,0,C,5,0" for n in range(1, 21))
    position = cffex_futures.parse_cffex_positions(csv)["IM2612"]
    assert position["net"] == 0
    fact = replace(
        BARS, dependency=POSITIONS, trade_date=date.fromisoformat(position["trade_date"]),
        valid_count=len(csv.splitlines()), expected_count=20,
    )
    assert decide(POSITIONS, fact).decision_allowed
    basis = MarketDependency("index_futures", "index_daily+sina", "IM2612:basis_pct")
    assert not decide(basis, fact).decision_allowed
    for prices, expected in (((100, 100), "available"), ((100, None), "partial"), ((None, None), "missing")):
        value, _ = cffex_futures.compute_basis(*prices, days=7)
        assert value == (0 if expected == "available" else None)
        prices_fact = replace(
            fact, dependency=basis, valid_count=count_observed_numbers(prices), expected_count=2,
        )
        assert decide(basis, prices_fact).status == expected


def test_display_only_receipt_cannot_be_reused_for_decision() -> None:
    display_only = replace(BARS, verified_for="display")
    assert decide(KLINE, display_only).status == "unknown"
    shown = assess_market_readiness(
        KLINE, display_only, target_date=DAY, target_verified=True, as_of=NOW, purpose="display"
    )
    assert shown.status == "available" and not shown.decision_allowed


@pytest.mark.parametrize("values,expected", [
    ((0, 0.0), 2), ((0, None), 1), ((None, None), 0), ((False, 1), None),
    ((float("nan"), 1), None), ((float("inf"), 0), None), (("0", None), None),
])
def test_numeric_coverage_counts_zeros_not_invalid_values(values: tuple, expected: int | None) -> None:
    assert count_observed_numbers(values) == expected


def test_verified_failure_without_data_is_not_a_late_publication() -> None:
    failed = replace(
        BARS, dependency=MARGIN, disclosure="failed", trade_date=None, valid_count=None,
        expected_count=None, revision=None, latest_revision=None,
    )
    result = decide(MARGIN, failed)
    assert (result.status, result.reason) == ("unknown", "source_failed")
    assert not result.decision_allowed


def test_confirmed_empty_check_needs_no_invented_data_revision() -> None:
    empty = replace(BARS, valid_count=0, revision=None, latest_revision=None)
    assert decide(KLINE, empty).status == "missing"
    assert decide(KLINE, replace(empty, verified=False)).status == "unknown"
    assert decide(KLINE, replace(empty, valid_count=1)).status == "unknown"


def test_replay_only_accepts_revision_visible_at_cut() -> None:
    revised = replace(BARS, revision=1, latest_revision=1, visible_at=NOW + timedelta(seconds=1))
    assert decide(KLINE, revised).status == "unknown"
    result = assess_market_readiness(
        KLINE, revised, target_date=DAY, target_verified=True, as_of=NOW + timedelta(seconds=1),
        purpose="decision",
    )
    assert result.decision_allowed


def test_unknown_usage_is_not_display_or_decision() -> None:
    result = assess_market_readiness(
        KLINE, BARS, target_date=DAY, target_verified=True, as_of=NOW, purpose="unknown"
    )
    assert result.status == "unknown" and not result.decision_allowed
