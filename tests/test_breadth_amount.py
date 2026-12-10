"""额口径宽度单测（2026-12-10）。

回归基准直接用**博主截图里的那组数**（2026-11-10 13:44 快照）：
    涨家 4381 / 跌家 1035 / 平 159
    涨家占比 80.89% | 涨额占比 83.31% | 额价差 +2.42 | TRIN_额 0.848
    涨量占比 80.15% | 量价差 -0.74
三个派生值必须能由家数+额/量重算出来 —— 这就是这套指标的定义对不对的判据。
"""
from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.core.market_breadth import BreadthBar, compute_series
from src.collectors import market_breadth_amount as mba
from src.web.migrations import _m257_breadth_amount


def _blogger_bar(**over) -> BreadthBar:
    base = dict(
        trade_date="2026-11-10",
        up=4381,
        down=1035,
        flat=159,
        up_volume=8015.0,
        down_volume=1985.0,
        up_amount=8331.0,   # 任意单位，只比值
        down_amount=1669.0,
    )
    base.update(over)
    return BreadthBar(**base)


def test_amount_metrics_reproduce_blogger_snapshot():
    row = compute_series([_blogger_bar()])[0]
    assert row["up_ratio"] == pytest.approx(80.89, abs=0.01)
    assert row["up_amount_ratio"] == pytest.approx(83.31, abs=0.01)
    assert row["amount_spread"] == pytest.approx(2.42, abs=0.01)
    assert row["trin_amount"] == pytest.approx(0.848, abs=0.001)
    assert row["up_volume_ratio"] == pytest.approx(80.15, abs=0.01)
    assert row["volume_spread"] == pytest.approx(-0.74, abs=0.01)


def test_missing_amounts_stay_none_not_zero():
    """没有额数据时派生列必须 None —— 0 会被当成「跌方零成交」污染 TRIN。"""
    row = compute_series([_blogger_bar(up_amount=None, down_amount=None)])[0]
    assert row["up_amount_ratio"] is None
    assert row["amount_spread"] is None
    assert row["trin_amount"] is None
    # 量口径不依赖额，仍然有值
    assert row["up_volume_ratio"] is not None


def test_volume_spread_sign_matches_definition():
    """量价差为负 = 跌方放量（他的说法：「量价差为负 = 放量」）。"""
    # 涨家占比 80.89%：要「正」必须涨量占比 > 80.89%（9000/1000 = 90%）
    hot_up = compute_series([_blogger_bar(up_volume=9000.0, down_volume=1000.0)])[0]
    assert hot_up["volume_spread"] > 0
    down_heavy = compute_series([_blogger_bar(up_volume=2000.0, down_volume=8000.0)])[0]
    assert down_heavy["volume_spread"] < 0


def test_aggregate_daily_amounts_direction():
    series = {
        "600000.SH": [
            {"date": "2026-12-09", "close": 10.0, "amount_yuan": 100.0},
            {"date": "2026-12-10", "close": 10.5, "amount_yuan": 200.0},  # 涨
        ],
        "600001.SH": [
            {"date": "2026-12-09", "close": 10.0, "amount_yuan": 50.0},
            {"date": "2026-12-10", "close": 9.5, "amount_yuan": 70.0},   # 跌
        ],
    }
    daily = mba.aggregate_daily_amounts(series)
    assert daily["2026-12-10"]["up_amount"] == pytest.approx(200.0)
    assert daily["2026-12-10"]["down_amount"] == pytest.approx(70.0)
    # 第一天没有 prev_close → 不计方向
    assert "2026-12-09" not in daily


def test_fetch_batches_and_converts_wan_to_yuan():
    calls = []

    def fake(codes, count):
        calls.append((tuple(codes), count))
        return {
            code: {
                "Date": ["20261209", "20261210"],
                "Close": ["10.0", "10.5"],
                "Amount": ["1000.0", "2000.0"],  # 万元
            }
            for code in codes
        }

    out = mba.fetch_amount_series(["600000.SH", "000001.SZ", "600002.SH"], days=5, batch_size=2, fetcher=fake)
    assert len(calls) == 2  # 3 只按 2 分批
    rows = out["600000.SH"]
    assert rows[1]["amount_yuan"] == pytest.approx(2000.0 * 1e4)
    assert rows[1]["date"] == "2026-12-10"


@pytest.fixture()
def maker():
    eng = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    with eng.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE market_breadth_daily ("
                "trade_date VARCHAR(10) PRIMARY KEY, up_count INTEGER, down_count INTEGER, "
                "flat_count INTEGER, up_volume DOUBLE PRECISION, down_volume DOUBLE PRECISION, "
                "symbols INTEGER)"
            )
        )
        _m257_breadth_amount(conn)
        for d in ("2026-12-09", "2026-12-10"):
            conn.execute(
                sa.text(
                    "INSERT INTO market_breadth_daily (trade_date, up_count, down_count, symbols) "
                    "VALUES (:d, 3000, 2000, 5000)"
                ),
                {"d": d},
            )
    return sessionmaker(bind=eng)


def test_sync_updates_only_existing_rows(maker, monkeypatch):
    monkeypatch.setattr(mba, "load_universe", lambda db, days=5: ["600000.SH"])
    monkeypatch.setattr(
        mba,
        "fetch_amount_series",
        lambda symbols, days=250, fetcher=None: {
            "600000.SH": [
                # 12-08 只作 prev_close 基准，本身不会有方向
                {"date": "2026-12-08", "close": 9.8, "amount_yuan": 5e7},
                {"date": "2026-12-09", "close": 10.0, "amount_yuan": 1e8},
                {"date": "2026-12-10", "close": 10.2, "amount_yuan": 2e8},
                {"date": "2026-12-11", "close": 10.1, "amount_yuan": 3e8},
            ]
        },
    )
    out = mba.sync_breadth_amount(symbols=["600000.SH"], session_factory=maker)
    assert out["matched"] == 2  # 12-11 没有宽度行 → 不新建
    assert "2026-12-11" in out["missing_days"] or out["missing_count"] == 1
    with maker() as s:
        rows = s.execute(
            sa.text("SELECT trade_date, up_amount, down_amount FROM market_breadth_daily ORDER BY trade_date")
        ).fetchall()
    by_date = {r[0]: r for r in rows}
    assert by_date["2026-12-10"][1] == pytest.approx(2e8)  # 12-10 上涨方向
    assert by_date["2026-12-09"][1] == pytest.approx(1e8)  # 12-09 相对 12-08 上涨
    assert by_date["2026-12-09"][2] is None  # 无下跌额 → 保持 NULL（不是 0）
