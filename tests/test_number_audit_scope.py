"""跨标的、时点、指标、方向的同值读数，必须分别绑定来源。"""
import pytest

from src.core.number_audit import audit


def test_signed_claim_cannot_reuse_the_opposite_move() -> None:
    out = audit("甲股票上涨+3.21%", "甲股票涨跌幅-3.21%")
    assert out["severe"]
    assert out["unverified"] == ["+3.21%"]
    assert out["checks"] == [{
        "line": 0, "symbol": "甲股票", "value": "+3.21%", "date": "", "metric": "涨跌",
        "status": "unverified", "reason": "direction_mismatch", "evidence": ["-3.21%"],
    }]


@pytest.mark.parametrize(("claim", "source"), [
    ("下跌 3.21%", "涨跌幅 +3.21%"),
    ("上涨 3.21％", "下跌 3.21%"),
    ("涨跌幅 −3.21%", "上涨 3.21%"),
    ("下跌 ＋3.21%", "上涨 3.21%"),
    ("上涨 -3.21%", "涨跌幅 -3.21%"),
    ("上涨 - 3.21%", "涨跌幅 +3.21%"),
    ("主力净流入 1.23亿", "主力净流出 1.23亿"),
    ("营收同比增长 2.30%", "营收同比减少 2.30%"),
])
def test_direction_requires_sign_and_language_to_agree(claim: str, source: str) -> None:
    out = audit(claim, source)
    assert out["checks"][0]["reason"] in {"direction_mismatch", "conflicting_direction"}
    assert out["unverified"]


@pytest.mark.parametrize(("claim", "source"), [
    ("微跌 0.31%", "涨跌幅 -0.3066%"),
    ("主力净流出 1.23亿元", "主力净流入 -12300万元"),
    ("成交量 115万手", "成交量 1150000手"),
    ("营收 20000000元", "营收 2000万元"),
    ("归母净利润 2000万元", "归母净利润 20000000元"),
    ("营收同比下降 2.30%", "营收 6.80亿元，同比 -2.30%"),
    ("600000 营收同比上涨 3.21%", "600000 营收 13.45亿 同比上涨3.21%"),
    ("600000 现价 12.35元", "600000股价 12.35元"),
])
def test_consistent_direction_unit_and_metric_pass(claim: str, source: str) -> None:
    out = audit(claim, source)
    assert out["checked"] == 1 and out["unverified"] == []


@pytest.mark.parametrize(("claim", "source"), [
    ("现价 15.33元", "昨收 15.33元"),
    ("收盘价 15.33元", "开盘价 15.33元"),
    ("换手率 4.35%", "涨跌幅 4.35%"),
    ("净利润同比增长 5.60%", "营收同比增长 5.60%"),
    ("营收同比增长 5.60%", "营收环比增长 5.60%"),
    ("成交量 3.21万手", "成交量 3.21万股"),
    ("成交额 3.21万元", "成交量 3.21万手"),
    ("净利润 5.60亿元", "净利润同比增长 5.60%"),
    ("成交额 5.60亿元", "成交额 5.60万元"),
    ("成交额 5.60亿元", "成交额 5.60万股"),
])
def test_same_digits_in_another_metric_or_unit_do_not_pass(claim: str, source: str) -> None:
    out = audit(claim, source)
    assert out["checked"] == 1 and out["unverified"]
    if out["magnitude"]:
        assert out["magnitude"][0]["factor"] == 10000


def test_same_value_in_two_stocks_is_checked_at_each_occurrence() -> None:
    out = audit("甲股票收盘为18.76元，乙股票收盘为18.76元", "甲股票收盘为12.34元，乙股票收盘为18.76元")
    assert out["checked"] == 2 and out["ratio"] == 0.5
    assert out["unverified"] == ["18.76元"]
    assert [(c["symbol"], c["status"], c["evidence"]) for c in out["checks"]] == [
        ("甲股票", "unverified", ["12.34元"]), ("乙股票", "verified", ["18.76元"]),
    ]


@pytest.mark.parametrize("sources", [
    {}, {"000001": "收盘 18.76元"}, {"600000": "000001 收盘 18.76元"},
    {"600000": "收盘 12.34元", "000001": "收盘 18.76元"},
])
def test_explicit_symbol_groups_override_untrusted_flat_text(sources: dict[str, str]) -> None:
    out = audit("CN:600000 收盘 18.76元", "600000 收盘 18.76元", "600000 收盘是 18.76元吗？",
                evidence_by_symbol=sources)
    assert out["unverified"] == ["18.76元"]


def test_symbol_groups_resolve_name_and_code_without_disclosing_tool_text() -> None:
    out = audit("贵州茅台现价 12.34元，000858.SZ 现价 18.76元", "", evidence_by_symbol={
        "600519": "贵州茅台(600519) 现价 12.34元 trace_id=9.85",
        "000858": "五粮液(000858) 现价 18.76元 request_id=3.14",
    })
    assert out["unverified"] == []
    assert [c["symbol"] for c in out["checks"]] == ["600519", "000858"]
    assert all(word not in str(out) for word in ("trace_id", "request_id", "9.85", "3.14"))


def test_missing_symbol_cannot_borrow_from_multi_symbol_results() -> None:
    out = audit("现价 18.76元", "", evidence_by_symbol={"600000": "现价 12.34元", "000001": "现价 18.76元"})
    assert out["checks"][0]["reason"] == "ambiguous_symbol"
    assert out["checks"][0]["evidence"] == []


def test_market_and_symbol_readings_keep_their_own_scope() -> None:
    grouped = {
        "": "全市场成交额 1.23万亿元，封板率43.21%\n现价 18.76元\n000001 现价 18.76元",
        "600000": "现价 12.34元",
        "000001": "筹码峰 16.54元",
    }
    out = audit(
        "两市成交额 1.23万亿元，封板率43.21%\n现价18.76元\n600000 现价18.76元\n"
        "000001 现价18.76元\n600000 成交额 1.23万亿元",
        "", evidence_by_symbol=grouped,
    )
    assert [c["status"] for c in out["checks"]] == [
        "verified", "verified", "unverified", "unverified", "verified", "unverified",
    ]
    assert out["checks"][2]["reason"] == "ambiguous_symbol"
    assert out["checks"][3]["evidence"] == ["12.34元"]
    assert out["checks"][4]["symbol"] == "000001"


def test_market_only_group_verifies_its_own_readings_without_using_flat_fallback() -> None:
    out = audit("成交额 1.23万亿元，封板率 44.44%", "封板率 44.44%",
                evidence_by_symbol={"": "成交额 1.23万亿元，封板率 43.21%"})
    assert out["unverified"] == ["44.44%"]


def test_comparative_readings_use_column_or_explicit_order() -> None:
    groups = {"600000": "营收同比 -3.21%", "000001": "营收同比 -4.56%"}
    out = audit("600000和000001营收同比下降分别为3.21%、4.56%", "", evidence_by_symbol=groups)
    assert out["checked"] == 2 and out["unverified"] == []
    table = "| 指标 | 600000 | 000001 |\n| --- | --- | --- |\n| 营收同比 | -4.56% | -4.56% |"
    checks = audit(table, "", evidence_by_symbol=groups)["checks"]
    assert [(c["symbol"], c["metric"], c["status"]) for c in checks] == [
        ("600000", "营收同比", "unverified"), ("000001", "营收同比", "verified"),
    ]
    out = audit("600000与000001营收同比 -3.21%", "", evidence_by_symbol=groups)
    assert out["checks"][0]["reason"] == "ambiguous_symbol"


def test_day_is_scoped_to_the_matching_quote_even_for_trailing_timestamp() -> None:
    evidence = "现价 12.34元，上涨3.21%，时间 2026-12-29 15:00:00\n现价 18.76元，下跌3.21%，时间 20261230"
    out = audit("2026年12月30日现价 12.34元，下跌3.21%\n2026-12-29 现价 12.34元", evidence)
    assert out["checked"] == 3 and out["unverified"] == ["12.34元"]
    assert [c["date"] for c in out["checks"]] == ["2026-12-30", "2026-12-30", "2026-12-29"]
    assert out["checks"][0]["evidence"] == ["18.76元"]
    assert audit("现价 12.34元", evidence)["checks"][0]["reason"] == "ambiguous_date"
    assert audit("2026-12-31 现价 12.34元", evidence)["checks"][0]["reason"] == "date_unverified"


def test_relative_dates_cannot_be_swapped() -> None:
    evidence = "600000 昨日收盘 15.33元，今日收盘12.34元"
    out = audit("600000 昨日收盘12.34元，今天收盘 15.33元", evidence)
    assert out["unverified"] == ["12.34元", "15.33元"]
    assert audit("今日收盘12.34元", "昨日收盘12.34元")["unverified"]
    assert audit("昨日收盘12.34元", "今日收盘12.34元")["unverified"]


def test_short_names_do_not_merge_across_a_conjunction() -> None:
    out = audit("甲股和乙股营收同比分别为3.21%、4.56%", "甲股营收同比3.21%，乙股营收同比4.56%")
    assert out["unverified"] == []
    assert [c["symbol"] for c in out["checks"]] == ["甲股", "乙股"]


def test_magnitude_warning_cannot_be_sourced_from_another_row() -> None:
    evidence = "2026-12-29 600000 成交额 5.60万元\n2026-12-30 000001 成交额 5.60万元"
    out = audit("2026-12-30 600000 成交额 5.60亿元", evidence)
    assert out["unverified"] and out["magnitude"] == []


def test_derived_gain_uses_only_same_symbol_same_day_inputs() -> None:
    out = audit("600000 浮盈 10.0%", "600000 现价 11.00元\n000001 成本10.00元")
    assert out["unverified"] == ["10.0%"]
    out = audit("浮盈 10.0%", "2026-12-29 现价 11.00元\n2026-12-30 成本10.00元")
    assert out["unverified"] == ["10.0%"]
    out = audit("浮盈 10.0%", "现价 11.00元，成本 10.00元")
    assert out["checks"][0]["reason"] == "derived"
    assert out["checks"][0]["evidence"] == ["11.00元", "10.00元"]


def test_question_is_not_market_evidence() -> None:
    out = audit("成本 10.00元，现价 11.00元", "", "我的持仓成本 10.00元，现价 11.00元 吗？")
    assert out["unverified"] == ["11.00元"]
    assert out["checks"][0]["reason"] == "user_input"
