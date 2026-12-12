"""股指期货净持仓 + 年化贴水 单测（2026-12-10）。

基准真值（生产实测 2026-12-10）：
- 中金所 `IM_1.csv` 首行：IM2612 中信期货 买 44786 / 卖 56594
- 新浪 `nf_IM0` 最新价 6171.0，中证1000 现货同日收盘另取
口径判据：
- `net = Σ买 − Σ卖`（前20会员，正=多头净持仓）
- `basis_pct = (spot − fut)/spot×100`，**正数=贴水**
- `annualized_pct = basis × 365 / days_to_expiry`，到期日=交割月第三个周五
"""
from __future__ import annotations

from datetime import date

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.collectors import cffex_futures as cf
from src.web.migrations import _m258_index_futures_daily


HEADER = (
    "交易日,合约,排名,成交量排名,,,持买单量排名,,,持卖单量排名,,\n"
    ",,,会员简称,成交量,比上一交易日增减,会员简称,持买单量,比上一交易日增减,会员简称,持卖单量,比上一交易日增减\n"
)


def _csv(rows: list[tuple]) -> str:
    body = "\n".join(
        f"{d},{c},{rank},甲,{vol},0,甲,{bid},0,甲,{ask},0" for d, c, rank, vol, bid, ask in rows
    )
    return HEADER + body + "\n"


def test_parse_positions_three_rankings_in_one_file():
    text = _csv(
        [
            ("20261210", "IM2612", 1, 102721, 44786, 56594),
            ("20261210", "IM2612", 2, 84574, 38235, 33802),
            ("20261210", "IM2701", 1, 1000, 500, 700),
        ]
    )
    out = cf.parse_cffex_positions(text)
    assert out["IM2612"]["long"] == 44786 + 38235
    assert out["IM2612"]["short"] == 56594 + 33802
    assert out["IM2612"]["net"] == (44786 + 38235) - (56594 + 33802)
    assert out["IM2612"]["volume"] == 187295
    assert out["IM2612"]["trade_date"] == "20261210"
    assert out["IM2701"]["net"] == -200


def test_main_contract_prefers_live_nearest():
    contracts = {
        "IM2612": {"volume": 900, "long": 1, "short": 1, "net": 0, "trade_date": "20261210"},
        "IM2701": {"volume": 100, "long": 1, "short": 1, "net": 0, "trade_date": "20261210"},
    }
    assert cf.main_contract(contracts, date(2026, 12, 10)) == "IM2612"
    # 12-19 之后 IM2612 已交割 → 只剩 IM2701
    assert cf.main_contract(contracts, date(2026, 12, 25)) == "IM2701"


def test_third_friday_and_expiry_days():
    assert cf.third_friday(2026, 12) == date(2026, 12, 18)
    assert cf.third_friday(2027, 1) == date(2027, 1, 15)
    assert cf.days_to_expiry("IM2612", date(2026, 12, 10)) == 8
    assert cf.days_to_expiry("IM2612", date(2026, 12, 18)) == 0
    assert cf.days_to_expiry("IM2612", date(2026, 12, 25)) is None


def test_basis_sign_and_annualization():
    # 现货 6200 / 期货 6171 → 贴水 (29/6200)=0.4677%，8 天 → 年化 21.34%
    basis, ann = cf.compute_basis(6200.0, 6171.0, 8)
    assert basis == pytest.approx(0.4677, abs=0.001)
    assert ann == pytest.approx(21.34, abs=0.05)
    # 升水 → 负
    basis2, ann2 = cf.compute_basis(6200.0, 6250.0, 8)
    assert basis2 < 0 and ann2 < 0
    # 任一价缺失 → 两个都 None（绝不单边硬算）
    assert cf.compute_basis(None, 6171.0, 8) == (None, None)
    assert cf.compute_basis(6200.0, None, 8) == (None, None)
    # 到期日当天：basis 有值、年化无意义
    b3, a3 = cf.compute_basis(6200.0, 6171.0, 0)
    assert b3 is not None and a3 is None


@pytest.fixture()
def maker():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE index_futures_daily (trade_date DATE NOT NULL, product VARCHAR(8) NOT NULL, "
            "contract VARCHAR(16) NOT NULL, long_position BIGINT, short_position BIGINT, net_position BIGINT, "
            "total_volume BIGINT, futures_close DOUBLE PRECISION, spot_close DOUBLE PRECISION, "
            "spot_symbol VARCHAR(16), days_to_expiry INTEGER, basis_pct DOUBLE PRECISION, "
            "annualized_pct DOUBLE PRECISION, source VARCHAR(48), updated_at TIMESTAMP, "
            "PRIMARY KEY (trade_date, product))"
        ))
        conn.execute(sa.text(
            "CREATE TABLE market_sentiment_daily (trade_date DATE PRIMARY KEY, ih_net_position REAL, "
            "ic_net_position REAL, im_net_position REAL)"
        ))
        # 该表键是 'YYYYMMDD' 紧凑字符串（生产实测），不是 ISO
        conn.execute(sa.text("INSERT INTO market_sentiment_daily (trade_date, im_net_position) VALUES ('20261210', 0)"))
    return sessionmaker(bind=eng)


def _full_csv(rows: list[tuple]) -> str:
    # 补齐合成排名，余下席位多空相等，不改变净仓断言。
    d, c = rows[0][:2]
    return _csv(rows + [(d, c, i, 1, 1, 1) for i in range(2, 21)])


def test_sync_writes_basis_and_updates_legacy_column(maker, monkeypatch):
    monkeypatch.setattr(
        cf,
        "spot_closes",
        lambda syms, day, session_factory=None: {"000016": 3000.0, "000905": 7000.0, "000852": 6200.0},
    )
    csvs = {
        "IH": _full_csv([("20261210", "IH2612", 1, 1000, 900, 800)]),
        "IC": _full_csv([("20261210", "IC2612", 1, 2000, 1000, 1500)]),
        "IM": _full_csv([("20261210", "IM2612", 1, 3000, 44786, 56594)]),
    }
    out = cf.sync_index_futures(
        date(2026, 12, 10),
        csv_fetcher=lambda p, d: csvs[p],
        history_fetcher=lambda c: {"2026-12-10": {"IH": 2990.0, "IC": 6980.0, "IM": 6171.0}[c[:2]]},
        session_factory=maker,
    )
    assert out["ok"] is True
    by = {r["product"]: r for r in out["rows"]}
    assert by["IM"]["net_position"] == -11808
    # 输出层按 2 位小数展示；库内保留原始精度（下一处断言校验库内值）
    assert by["IM"]["basis_pct"] == pytest.approx(0.47, abs=0.01)
    assert by["IM"]["annualized_pct"] == pytest.approx(21.34, abs=0.05)
    with maker() as s:
        legacy = s.execute(sa.text("SELECT im_net_position FROM market_sentiment_daily WHERE trade_date='20261210'")).scalar()
        stored = s.execute(sa.text("SELECT net_position, basis_pct FROM index_futures_daily WHERE product='IM'")).fetchone()
    assert legacy == -11808          # 兼容旧列
    assert stored[0] == -11808 and stored[1] == pytest.approx(0.4677, abs=0.001)


def test_sync_reports_error_when_cffex_missing(maker):
    def boom(product, day):
        raise ValueError("中金所未发布")

    out = cf.sync_index_futures(
        date(2026, 12, 10), csv_fetcher=boom, session_factory=maker
    )
    assert out["ok"] is False and "中金所无数据" in out["reason"]
    assert set(out["errors"]) == {"IH", "IC", "IM"}


def test_backfill_joins_three_sources_per_day(maker, monkeypatch):
    """回补：中金所排名（逐日）+ 东财合约历史收盘 + 库内现货 → 同一天对齐才算贴水。"""
    from datetime import date as _d

    csvs = {
        ("IH", "2026-12-10"): _full_csv([("20261210", "IH2612", 1, 900, 900, 800)]),
        ("IH", "2026-12-11"): _full_csv([("20261211", "IH2612", 1, 950, 910, 810)]),
        ("IC", "2026-12-10"): _full_csv([("20261210", "IC2612", 1, 900, 1000, 1500)]),
        ("IC", "2026-12-11"): _full_csv([("20261211", "IC2612", 1, 900, 1010, 1510)]),
        ("IM", "2026-12-10"): _full_csv([("20261210", "IM2612", 1, 900, 44786, 56594)]),
        ("IM", "2026-12-11"): _full_csv([("20261211", "IM2612", 1, 900, 44786, 56594)]),
    }

    def fake_csv(product, day):
        key = (product, day.isoformat())
        if key not in csvs:
            raise ValueError("未发布")
        return csvs[key]

    monkeypatch.setattr(cf, "fetch_cffex_csv", fake_csv)
    monkeypatch.setattr(
        cf, "sina_futures_history",
        lambda c: {"2026-12-10": 6171.0, "2026-12-11": 6150.0},
    )
    monkeypatch.setattr(
        cf, "_spot_close_map",
        lambda syms, a, b, session_factory=None: {
            ("000016", "2026-12-10"): 3000.0, ("000016", "2026-12-11"): 3010.0,
            ("000905", "2026-12-10"): 7000.0, ("000905", "2026-12-11"): 7020.0,
            ("000852", "2026-12-10"): 6200.0, ("000852", "2026-12-11"): 6210.0,
        },
    )
    out = cf.backfill(_d(2026, 12, 10), _d(2026, 12, 11), session_factory=maker)
    assert out["ok"] and out["rows"] == 6 and out["rows_with_basis"] == 6
    with maker() as s:
        im = s.execute(sa.text(
            "SELECT trade_date, net_position, basis_pct FROM index_futures_daily "
            "WHERE product='IM' ORDER BY trade_date"
        )).fetchall()
    assert [r[1] for r in im] == [-11808, -11808]
    assert im[0][2] == pytest.approx(0.4677, abs=0.001)

def test_delivery_rolls_to_exchange_reopening() -> None:
    assert cf.days_to_expiry("IH2602", date(2026, 2, 13)) == 11
    assert cf.main_contract({"IM2612": {"volume": 9}}, date(2026, 12, 21)) is None
    assert cf.main_contract({"IM2612": {"volume": 1}, "IM2701": {"volume": 9}},
                            date(2026, 12, 17)) == "IM2612"


@pytest.mark.parametrize("bad", ["product", "date", "expired", "missing_rank", "duplicate", "spot", "price"])
def test_reject_wrong_day_or_incomplete_product(maker, monkeypatch, bad: str) -> None:
    day = date(2026, 12, 11)
    def fetch(product: str, target: date) -> str:
        contract = product + "2612"
        if product == "IM":
            if bad == "product":
                contract = "IH2612"
            if bad == "date":
                target = date(2026, 12, 10)
            if bad == "expired":
                contract = "IM2611"
        rows = [(target.strftime("%Y%m%d"), contract, i, 2, 3, 1) for i in range(1, 21)]
        if product == "IM" and bad == "missing_rank":
            rows.pop()
        if product == "IM" and bad == "duplicate":
            rows[-1] = rows[0]
        return _csv(rows)

    monkeypatch.setattr(cf, "sina_futures_history", lambda c: {
        "2026-12-10" if bad == "price" and c.startswith("IM") else day.isoformat(): 900.0})
    monkeypatch.setattr(cf, "_spot_close_map", lambda syms, *a, **kw: {
        (s, "2026-12-10" if bad == "spot" and s == "000852" else day.isoformat()): 950.0 for s in syms})
    out = cf.sync_index_futures(day, csv_fetcher=fetch, session_factory=maker)
    assert not out["ok"] and "IM" in out["errors"]
    with maker() as db:
        assert set(db.scalars(sa.text("SELECT product FROM index_futures_daily"))) == {"IH", "IC"}
