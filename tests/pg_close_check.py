"""Run via pg_virtualenv -t -v 16 -o shared_preload_libraries=timescaledb (never point at an existing DB)."""
from __future__ import annotations

import os
import sys
from datetime import date, datetime, timezone
from unittest.mock import patch

from sqlalchemy import text

DAY = date(2026, 12, 11)


def fixture_rpc(method: str, params: dict, **kwargs: object) -> object:
    codes = ["600000.SH", "000001.SZ", "920001.BJ"]
    if method == "get_stock_list":
        return [{"Code": c, "Name": "测试"} for c in codes]
    if method == "get_stock_info":
        return {"ErrorId": "0", "J_start": "20200101"}
    assert method == "get_market_data" and params["fill_data"] is False
    return {c: {"Date": ["20261210", "20261211"], "Close": [10, price], "High": [10, 11],
                "Low": [10, 9], "Open": [10, 10], "Volume": [10000, 10000], "Amount": [10, 10]}
            for c, price in zip(codes, (10.5, 9.5, 10))}


def prepare() -> None:
    from src.db.session import engine, read_engine
    from src.web import migrations as m

    for bind, key in ((engine, "PG_WRITE_TEST"), (read_engine, "PG_READ_TEST")):
        with bind.connect() as conn:
            db, role = conn.execute(text("SELECT current_database(), current_user")).one()
            assert db.startswith("close_test_") and db == os.environ[key] and role == os.environ["PG_TEST_ROLE"]
            print(bind.dialect.name, db, role, flush=True)
    assert engine is not read_engine
    with engine.begin() as conn:
        if os.environ["PG_TABLE_MODE"] == "plain":
            conn.execute(text("CREATE TABLE klines (ts timestamptz NOT NULL, symbol text, market text, "
                              "period text, source text, open float8, high float8, low float8, close float8, "
                              "volume bigint, quality_flag integer default 1)"))
        else:
            m._m125_klines_table(conn)
            assert conn.scalar(text("SELECT count(*) FROM timescaledb_information.hypertables "
                                    "WHERE hypertable_name='klines'")) == 1
        for fn in (m._m137_klines_adjust_dimension, m._m150_klines_amount_column,
                   m._m151_trading_halts_table, m._m165_app_jobs_table, m._m180_market_breadth_daily,
                   m._m257_breadth_amount, m._m258_index_futures_daily):
            fn(conn)


def check_market() -> None:
    from src.collectors import close_market as market
    from src.db.session import engine

    def bad(method: str, params: dict, **kw: object) -> dict:
        out = fixture_rpc(method, params, **kw)
        if method == "get_market_data":
            out["000001.SZ"]["Amount"][-1] = None
        return out

    def partial(method: str, params: dict, **kw: object) -> dict:
        out = fixture_rpc(method, params, **kw)
        if method == "get_market_data":
            del out["000001.SZ"]
        return out

    with engine.begin() as db:
        db.execute(text("INSERT INTO market_breadth_daily(trade_date, up_amount,down_amount) "
                        "VALUES ('2026-12-11',10,90),('2026-12-10',3,7)"))
        db.execute(text("INSERT INTO klines(symbol,ts,market,period,source,adjust,close,volume) "
                        "VALUES ('600000','2026-12-10 00:00+08','CN','1d','tencent','qfq',10,10000)"))
    out = market.collect(DAY, rpc=partial)
    assert not out["ok"] and out["valid_count"] == 2 and out["expected_count"] == 3, out
    assert out["missing_count"] == 1 and out["missing_reasons"] == {"missing_target": 1}, out
    assert out["missing_sample"] == {"000001": "missing_target"}, out
    out = market.collect(DAY, rpc=bad)
    assert not out["ok"] and out.get("amount_count") == 1 and out["directional_count"] == 2, out
    assert out["missing_count"] == 0 and out["missing_reasons"] == {}, out
    with engine.connect() as db:
        assert db.execute(text("SELECT up_amount,down_amount,up_amount_ratio FROM market_breadth_daily "
                               "WHERE trade_date='2026-12-11'")).one() == (None, None, None)
    for _ in range(2):
        out = market.collect(DAY, rpc=fixture_rpc)
        assert out["ok"] and out["valid_count"] == 3 and out["breadth_count"] == 3, out
    with engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM klines")) == 4
        assert db.scalar(text("SELECT count(*) FROM klines WHERE ts='2026-12-10 16:00+00'")) == 3
        assert db.execute(text("SELECT trade_date,up_amount,down_amount,up_amount_ratio FROM market_breadth_daily "
                               "ORDER BY trade_date")).all() == [("2026-12-10", 3, 7, None), ("2026-12-11", 1e5, 1e5, 50)]
    print("market partial, amount gap, recovery, repeat: passed")



def check_scheduler() -> None:
    import subprocess
    from src.core import close_readiness as cr
    from src.db.session import engine

    alerts = []
    now = datetime(2026, 12, 11, 10, 31, tzinfo=timezone.utc)
    with patch.object(cr, "_notify", lambda *a: alerts.append(a)), patch.object(cr, "_collect") as fetch:
        def failed(step: str, day: date) -> dict:
            raise TimeoutError("sensitive exception text")

        fetch.side_effect = failed
        with engine.connect() as db:
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": cr.LOCKS["market"]})
            code = ("from src.core.close_readiness import attempt; from datetime import datetime; "
                    f"assert attempt('market', datetime.fromisoformat('{now.isoformat()}'))['status']=='busy'")
            subprocess.run([sys.executable, "-c", code], check=True, timeout=20)
        assert cr.run_due(now)["market"]["status"] == "failed"     # 首次失败不告警
        assert not alerts
        assert cr.run_due(now)["market"]["status"] == "failed"     # 连续第二次失败 → 各自告警一次
        assert sorted(a[0] for a in alerts) == ["futures", "market"]
        assert cr.run_due(now.replace(hour=12))["market"]["status"] == "failed"
        assert len(alerts) == 2                                    # 仍坏着不重复告警
        fetch.side_effect = lambda step, d: cr_market(d) if step == "market" else failed(step, d)
        assert cr.run_due(now.replace(hour=14))["market"]["ok"]     # 恢复补一条
        assert len(alerts) == 3
        assert cr.run_due(now.replace(hour=15))["market"]["status"] == "verified"
        before = cr.run_due(now.replace(hour=15, minute=40))["market"]["status"]
        assert before == "verified"
        with engine.connect() as db:
            n_rows = db.scalar(text("SELECT count(*) FROM app_jobs WHERE id LIKE 'close:market:%'"))
        cr.run_due(now.replace(hour=15, minute=50))
        with engine.connect() as db:
            assert db.scalar(text("SELECT count(*) FROM app_jobs WHERE id LIKE 'close:market:%'")) == n_rows
        # 主库内容被动过（不再是上次核验的那份）→ 必须重采，而不是沿用回执。
        with engine.begin() as db:
            db.execute(text("DELETE FROM klines WHERE symbol='920001' AND ts='2026-12-11 00:00+08'"))
        assert cr.run_due(now.replace(hour=16))["market"]["status"] == "succeeded"
        assert cr.run_due(now.replace(hour=16, minute=40))["market"]["status"] == "verified"
        futures_alerts = [a[2] for a in alerts if a[0] == "futures"]
        assert futures_alerts and not any(futures_alerts), futures_alerts
        with engine.connect() as db:
            assert not db.scalar(text("SELECT count(*) FROM app_jobs WHERE message LIKE '%sensitive%' OR error LIKE '%sensitive%'"))
    print("cross-process exclusion, timeout, retry ceiling, alerts, recovery, corruption: passed")


def cr_market(day: date) -> dict:
    from src.collectors.close_market import collect
    return collect(day, rpc=fixture_rpc)


if __name__ == "__main__":
    prepare()
    with patch("src.collectors.close_market.MIN_LIST", 3), patch("src.collectors.market_breadth_series.MIN_FULL_DAY_SYMBOLS", 2):
        check_market()
        check_scheduler()
