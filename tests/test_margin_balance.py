"""两融余额采集（东财 RPTA_RZRQ_LSHJ）单测 —— 2026-12-09 替换停更的 TQ SC1。

覆盖：单位换算（元→万元）、缺失不写 0、只 UPDATE 已有情绪行（不新建空行）、
分页拉全、口径对拍（2026-09-22 与 TQ SC1 落库值一致）。
"""
from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.collectors import margin_balance as mb


@pytest.fixture()
def maker():
    eng = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    with eng.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE market_sentiment_daily ("
                "market VARCHAR(8) NOT NULL, trade_date VARCHAR(10) NOT NULL, "
                "margin_fin_balance DOUBLE PRECISION, margin_sec_balance DOUBLE PRECISION, "
                "limit_up_count INTEGER, PRIMARY KEY (market, trade_date))"
            )
        )
        for d in ("20260918", "20260922", "20260923", "20261208"):
            conn.execute(
                sa.text(
                    "INSERT INTO market_sentiment_daily (market, trade_date, limit_up_count) "
                    "VALUES ('CN', :d, 42)"
                ),
                {"d": d},
            )
    return sessionmaker(bind=eng)


def _row(dim_date, rzye, rqye):
    return {"DIM_DATE": f"{dim_date} 00:00:00", "RZYE": rzye, "RQYE": rqye}


def test_parse_row_converts_yuan_to_wan():
    parsed = mb._parse_row(_row("2026-09-22", 2626356590753, 29951569305))
    assert parsed["trade_date"] == "20260922"
    # 元 → 万元：2626356590753 / 1e4
    assert parsed["fin_wan"] == pytest.approx(262635659.0753)
    assert parsed["sec_wan"] == pytest.approx(2995156.9305)


def test_parse_row_keeps_none_for_missing_values():
    # 两列都缺 → 整行丢弃（不写 0）
    assert mb._parse_row(_row("2026-09-22", 0, None)) is None
    # 只有一列有值 → 保留该行，另一列为 None
    parsed = mb._parse_row(_row("2026-09-22", 1.0e12, None))
    assert parsed["fin_wan"] == pytest.approx(1.0e8) and parsed["sec_wan"] is None
    # 日期非法 → 丢弃
    assert mb._parse_row({"DIM_DATE": "bad", "RZYE": 1}) is None


def test_sync_updates_only_existing_rows(maker):
    rows = [
        {"trade_date": "20260922", "fin_wan": 262635659.07, "sec_wan": 2995156.93},
        {"trade_date": "20260923", "fin_wan": 262531331.07, "sec_wan": 2969479.0},
        {"trade_date": "20260101", "fin_wan": 1.0, "sec_wan": 1.0},  # 骨架里没有
    ]
    out = mb.sync_margin_balance(rows=rows, session_factory=maker)
    assert out["ok"] is True
    assert out["matched"] == 2
    assert "20260101" in out["missing"]

    with maker() as s:
        got = s.execute(
            sa.text(
                "SELECT trade_date, margin_fin_balance, margin_sec_balance, limit_up_count "
                "FROM market_sentiment_daily WHERE market='CN' ORDER BY trade_date"
            )
        ).fetchall()
    by_date = {r[0]: r for r in got}
    assert by_date["20260922"][1] == pytest.approx(262635659.07)
    assert by_date["20260922"][3] == 42  # 其它列不受影响
    assert "20260101" not in by_date  # 没骨架行就不新建
    # 未覆盖日期保持 NULL（不是 0）
    assert by_date["20260918"][1] is None


def test_sync_fails_loudly_when_no_spine_rows(maker):
    out = mb.sync_margin_balance(
        rows=[{"trade_date": "20200101", "fin_wan": 1.0, "sec_wan": 1.0}],
        session_factory=maker,
    )
    assert out["ok"] is False
    assert "骨架" in out["reason"]


def test_fetch_paginates_and_sorts():
    pages = {
        1: {
            "result": {
                "pages": 2,
                "data": [_row("2026-09-23", 1.0e12, 1.0e10), _row("2026-09-22", 2.0e12, 2.0e10)],
            }
        },
        2: {"result": {"pages": 2, "data": [_row("2026-09-18", 3.0e12, 3.0e10)]}},
    }

    def fake_fetcher(params):
        return pages[int(params["pageNumber"])]

    rows = mb.fetch_margin_history(days=30, fetcher=fake_fetcher)
    assert [r["trade_date"] for r in rows] == ["20260918", "20260922", "20260923"]


def test_fetch_returns_empty_when_upstream_empty():
    assert mb.fetch_margin_history(days=30, fetcher=lambda p: {"result": None}) == []


def test_caliber_documents_units():
    assert "万元" in mb.CALIBER and "RPTA_RZRQ_LSHJ" in mb.CALIBER
