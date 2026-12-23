"""行情事实就绪适配层：只用真实 SQL 行喂判定，覆盖成功/反例/故障/披露分判。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

CN = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 12, 11)          # 周五
AFTER_CLOSE = datetime(2026, 12, 11, 17, 30, tzinfo=CN)
INTRADAY = datetime(2026, 12, 11, 10, 0, tzinfo=CN)

DDL = [
    """CREATE TABLE app_jobs (
        id TEXT PRIMARY KEY, kind TEXT, label TEXT, status TEXT, progress INTEGER,
        stage TEXT, message TEXT, error TEXT, created_at TIMESTAMP, updated_at TIMESTAMP,
        finished_at TIMESTAMP)""",
    """CREATE TABLE klines (
        ts TIMESTAMP, symbol TEXT, market TEXT, period TEXT, source TEXT, adjust TEXT,
        open REAL, high REAL, low REAL, close REAL, volume BIGINT, quality_flag INTEGER)""",
    """CREATE TABLE market_breadth_daily (
        trade_date TEXT PRIMARY KEY, up_count INTEGER, down_count INTEGER, flat_count INTEGER,
        symbols INTEGER, up_amount REAL, down_amount REAL)""",
    """CREATE TABLE index_futures_daily (
        trade_date DATE, product TEXT, net_position BIGINT, basis_pct REAL,
        futures_close REAL, spot_close REAL, source TEXT, PRIMARY KEY (trade_date, product))""",
    """CREATE TABLE market_sentiment_daily (
        trade_date TEXT, market TEXT, margin_fin_balance REAL, margin_sec_balance REAL)""",
]


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for ddl in DDL:
            conn.execute(text(ddl))
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def add_job(db, *, day=DAY, attempt=1, status="succeeded", started=None, finished=None,
            valid=3, expected=3, breadth=3, directional=2, amount=2, errors=None, step="market",
            kind=None):
    started = started or datetime.combine(day, datetime.min.time(), CN) + timedelta(hours=16)
    finished = finished or started + timedelta(minutes=12)
    msg = {
        "started": started.isoformat(),
        "trade_date": day.isoformat(),
        "attempt": attempt,
        "status": "complete",
        "expected_count": expected,
        "valid_count": valid,
        "breadth_count": breadth,
        "directional_count": directional,
        "amount_count": amount,
        "universe_sha256": "a" * 64,
    }
    if errors is not None:
        msg["errors"] = errors
    db.execute(
        text(
            "INSERT INTO app_jobs(id,kind,label,status,progress,message,error,created_at,updated_at,finished_at) "
            "VALUES(:id,:kind,'',:status,100,:msg,'',:at,:at,:fin)"
        ),
        {
            "id": f"close:{step}:{day.isoformat()}:{attempt}",
            "kind": kind or ("index_futures_daily" if step == "futures" else "market_close_daily"),
            "status": status,
            "msg": json.dumps(msg, ensure_ascii=False),
            "at": finished.replace(tzinfo=None),
            "fin": finished.replace(tzinfo=None) if status == "succeeded" else None,
        },
    )
    db.commit()


def add_klines(db, n=3, day=DAY, source="tq", ts=None, volume=1000):
    ts = ts or datetime.combine(day, datetime.min.time(), CN) + timedelta(hours=15)
    for i in range(n):
        db.execute(
            text(
                "INSERT INTO klines(ts,symbol,market,period,source,adjust,open,high,low,close,volume,quality_flag) "
                "VALUES(:ts,:sym,'CN','1d',:src,'qfq',10,11,9,10.5,:vol,1)"
            ),
            {"ts": ts, "sym": f"60000{i}", "src": source, "vol": volume},
        )
    db.commit()


def add_breadth(db, day=DAY, up=2, down=1, flat=0, symbols=3):
    db.execute(
        text(
            "INSERT INTO market_breadth_daily(trade_date,up_count,down_count,flat_count,symbols,up_amount,down_amount) "
            "VALUES(:d,:u,:dn,:f,:s,1,1)"
        ),
        {"d": day.isoformat(), "u": up, "dn": down, "f": flat, "s": symbols},
    )
    db.commit()


def add_futures(db, day=DAY, products=("IH", "IC", "IM"), basis=0.1):
    for p in products:
        db.execute(
            text(
                "INSERT INTO index_futures_daily(trade_date,product,net_position,basis_pct,futures_close,spot_close,source) "
                "VALUES(:d,:p,-100,:b,3000,2990,'cffex+sina_daily+tq_index')"
            ),
            {"d": day, "p": p, "b": basis},
        )
    db.commit()


def ready_market(db):
    add_job(db)
    add_klines(db)
    add_breadth(db)


# ─────────────────────────── 时间 ───────────────────────────


def test_last_closed_session_respects_exchange_clock():
    from src.core.market_fact_readiness import last_closed_session

    assert last_closed_session(INTRADAY) == date(2026, 12, 10)   # 盘中只能算上一交易日
    assert last_closed_session(AFTER_CLOSE) == DAY
    assert last_closed_session(datetime(2026, 12, 12, 10, 0, tzinfo=CN)) == DAY  # 周六
    with pytest.raises(ValueError):
        last_closed_session(datetime(2026, 12, 11, 17, 30))  # 无时区不猜


def test_margin_target_is_t_plus_one():
    from src.core.market_fact_readiness import margin_target_date

    assert margin_target_date(AFTER_CLOSE) == date(2026, 12, 10)
    assert margin_target_date(datetime(2026, 12, 14, 10, 0, tzinfo=CN)) == DAY


# ─────────────────────────── 日K / 宽度 ───────────────────────────


def test_daily_k_and_breadth_available_when_receipt_matches_recompute(db):
    from src.core.market_fact_readiness import assess_dataset

    ready_market(db)
    daily = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert (daily.status, daily.reason, daily.decision_allowed) == ("available", "complete", True)
    assert daily.trade_date == DAY.isoformat()
    assert daily.valid_count == daily.expected_count == 3
    assert daily.revision == daily.latest_revision == 1
    assert daily.visible_at and daily.collected_at

    breadth = assess_dataset(db, "breadth", as_of=AFTER_CLOSE, purpose="market_overview")
    assert breadth.status == "available" and breadth.decision_allowed is True
    assert breadth.evidence["row_symbols"] == 3


def test_receipt_claim_disagrees_with_recompute_is_unknown(db):
    from src.core.market_fact_readiness import assess_dataset

    add_job(db, valid=3)
    add_klines(db, n=2)          # 独立重算只有 2 根，与回执 3 不符
    report = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert report.status == "unknown"
    assert report.reason == "coverage_mismatch"
    assert report.decision_allowed is False
    assert report.evidence["recomputed_valid"] == 2


def test_partial_coverage_blocks_decision_but_is_not_unknown(db):
    from src.core.market_fact_readiness import assess_dataset

    add_job(db, valid=2, expected=3)
    add_klines(db, n=2)
    report = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert report.status == "partial"
    assert report.reason == "incomplete_coverage"
    assert report.decision_allowed is False


def test_no_receipt_is_missing_and_failed_attempt_is_source_failed(db):
    from src.core.market_fact_readiness import assess_dataset

    report = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert (report.status, report.reason, report.disclosure) == ("missing", "no_batch_receipt", "unknown")

    add_job(db, status="failed")
    failed = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert (failed.status, failed.reason, failed.disclosure) == ("unknown", "source_failed", "failed")
    assert failed.failure and failed.failure["attempt"] == 1


def test_running_attempt_without_success_is_pending_not_missing(db):
    from src.core.market_fact_readiness import assess_dataset

    add_job(db, attempt=1, status="running")
    report = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert (report.status, report.reason, report.disclosure) == ("unknown", "recheck_pending", "pending")
    assert report.evidence["pending_attempts"] == 1 and report.evidence["failed_attempts"] == 0


@pytest.mark.parametrize("dataset", ["daily_k", "breadth"])
def test_failed_recheck_supersedes_old_success_and_reports_gap(db, dataset: str) -> None:
    from src.core.market_fact_readiness import assess_dataset

    add_job(db, day=date(2026, 12, 10))
    add_job(db, attempt=1)
    add_klines(db)
    add_breadth(db)
    add_job(db, attempt=2, status="running", expected=4)
    pending = assess_dataset(db, dataset, as_of=AFTER_CLOSE, purpose="market_overview")
    assert pending.reason == "recheck_pending" and not pending.decision_allowed
    db.execute(text("UPDATE app_jobs SET status='failed' WHERE status='running'"))
    add_job(db, attempt=3, status="failed", expected=5)
    report = assess_dataset(db, dataset, as_of=AFTER_CLOSE, purpose="market_overview")
    assert report.reason == "source_failed" and not report.decision_allowed
    assert report.failure and report.failure["attempt"] == 3
    assert report.evidence["failed_attempts"] == 2
    assert report.evidence["last_success_date"] == "2026-12-11"
    assert report.evidence["batch_expected"] == 5 and report.evidence["batch_valid"] == 3
    assert report.evidence["missing_count"] == 2 and report.valid_count is None
    add_job(db, attempt=4)
    assert assess_dataset(db, dataset, as_of=AFTER_CLOSE, purpose="market_overview").status == "available"


def test_breadth_counts_must_sum_to_symbols(db):
    from src.core.market_fact_readiness import assess_dataset

    add_job(db)
    add_klines(db)
    add_breadth(db, up=2, down=1, flat=1, symbols=3)   # 2+1+1 != 3
    report = assess_dataset(db, "breadth", as_of=AFTER_CLOSE, purpose="market_overview")
    assert report.status == "unknown" and report.reason == "breadth_row_mismatch"


def test_batch_self_reported_partial_is_never_complete(db):
    from src.core.market_fact_readiness import assess_dataset

    add_job(db, valid=3, expected=3)
    # 回执自报 partial（例如金额不全），即便根数凑巧对上也不能放行
    for jid, msg in db.execute(text("SELECT id, message FROM app_jobs")).all():
        db.execute(text("UPDATE app_jobs SET message=:m WHERE id=:i"),
                   {"m": (msg or "").replace('"status": "complete"', '"status": "partial"'), "i": jid})
    db.commit()
    add_klines(db)
    report = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert report.status == "unknown" and report.reason == "batch_not_complete"


def test_later_attempt_is_the_revision_and_old_one_is_not_used(db):
    from src.core.market_fact_readiness import assess_dataset

    add_job(db, attempt=1)
    add_job(db, attempt=2, started=datetime.combine(DAY, datetime.min.time(), CN) + timedelta(hours=15, minutes=10),
            finished=datetime.combine(DAY, datetime.min.time(), CN) + timedelta(hours=15, minutes=20))
    add_klines(db)
    add_breadth(db)
    report = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert report.revision == report.latest_revision == 2
    assert report.status == "available"


def test_finished_before_started_is_invalid_timeline(db):
    from src.core.market_fact_readiness import assess_dataset

    start = datetime.combine(DAY, datetime.min.time(), CN) + timedelta(hours=16)
    add_job(db, started=start, finished=start - timedelta(minutes=5))
    add_klines(db)
    report = assess_dataset(db, "daily_k", as_of=AFTER_CLOSE, purpose="market_overview")
    assert report.status == "unknown" and report.reason == "invalid_timeline"


# ─────────────────────────── 期指 ───────────────────────────


def test_futures_complete_and_partial(db):
    from src.core.market_fact_readiness import assess_dataset

    add_job(db, step="futures", valid=3, expected=3)
    add_futures(db)
    report = assess_dataset(db, "index_futures", as_of=AFTER_CLOSE, purpose="derivatives")
    assert report.status == "available" and report.decision_allowed is True

    db.execute(text("DELETE FROM index_futures_daily WHERE product='IM'"))
    db.commit()
    add_job(db, step="futures", attempt=2, valid=2, expected=3,
            started=datetime.combine(DAY, datetime.min.time(), CN) + timedelta(hours=15, minutes=10),
            finished=datetime.combine(DAY, datetime.min.time(), CN) + timedelta(hours=15, minutes=20))
    partial = assess_dataset(db, "index_futures", as_of=AFTER_CLOSE, purpose="derivatives")
    assert partial.status == "partial" and partial.decision_allowed is False


# ─────────────────────────── 两融 / ETF ───────────────────────────


def test_margin_row_without_batch_ledger_is_unknown_not_decision_ready(db):
    from src.core.market_fact_readiness import assess_dataset

    db.execute(
        text("INSERT INTO market_sentiment_daily(trade_date,market,margin_fin_balance,margin_sec_balance) "
             "VALUES('20261210','CN',100.0,20.0)")
    )
    db.commit()
    report = assess_dataset(db, "margin", as_of=AFTER_CLOSE, purpose="leverage")
    assert report.status == "unknown" and report.reason == "no_batch_ledger"
    assert report.decision_allowed is False
    assert report.evidence["row_present"] is True
    assert report.evidence["margin_fin_balance_wan"] == 100.0
    assert "T+1" in report.disclosure_note


def test_etf_shares_is_missing_because_not_collected(db):
    from src.core.market_fact_readiness import assess_dataset

    report = assess_dataset(db, "etf_shares", as_of=AFTER_CLOSE, purpose="leverage")
    assert (report.status, report.reason) == ("missing", "dataset_not_collected")


# ─────────────────────────── 聚合 / 提示块 / 三层健康 ───────────────────────────


def test_market_overview_allows_only_when_both_required_ready(db):
    from src.core.market_fact_readiness import assess_market

    report = assess_market(db, as_of=AFTER_CLOSE, purpose="market_overview")
    assert report["decision"]["allowed"] is False
    assert {b["dataset"] for b in report["decision"]["blocking"]} == {"daily_k", "breadth"}

    ready_market(db)
    report = assess_market(db, as_of=AFTER_CLOSE, purpose="market_overview")
    assert report["decision"]["allowed"] is True
    assert report["decision"]["blocking"] == []
    assert report["contract"] == "market-fact-snapshot/v1"


def test_prompt_block_states_unready_and_forbids_guessing(db):
    from src.core.market_fact_readiness import prompt_block

    text_block = prompt_block(db, as_of=AFTER_CLOSE)
    assert "决策准入: 未放行" in text_block
    assert "禁止推测" in text_block
    assert "日K: 缺失" in text_block

    ready_market(db)
    text_block = prompt_block(db, as_of=AFTER_CLOSE)
    assert "决策准入: 市场概览所需数据集齐全" in text_block
    assert "日K: 可用" in text_block


def test_health_layers_separates_service_data_decision(db):
    from src.core.market_fact_readiness import health_layers

    degraded = health_layers(db, as_of=AFTER_CLOSE, service={"status": "ok", "checks": {"database": {"status": "ok"}}})
    assert degraded["layers"]["service"]["status"] == "ok"
    assert degraded["layers"]["data"]["status"] == "unknown"
    assert degraded["layers"]["decision"]["status"] == "blocked"
    assert degraded["layers"]["decision"]["liveness_probe_unchanged"] is True
    assert degraded["status"] == "degraded"

    ready_market(db)
    ok = health_layers(db, as_of=AFTER_CLOSE, service={"status": "ok", "checks": {}})
    assert ok["layers"]["data"]["status"] == "degraded"   # 两融/ETF 仍未就绪
    assert ok["layers"]["decision"]["market_overview"]["allowed"] is True

    down = health_layers(db, as_of=AFTER_CLOSE, service={"status": "down", "checks": {}})
    assert down["status"] == "down"


def test_prompt_block_or_unknown_returns_explicit_unknown_on_read_failure():
    """读取失败必须给出显式「未知」块，不能静默跳过（否则模型会自由发挥）。"""
    from src.core.market_fact_readiness import UNKNOWN_PROMPT_BLOCK, prompt_block_or_unknown

    class _Boom:
        def execute(self, *_a, **_k):  # 模拟数据库/日历不可用
            raise RuntimeError("db down")

    block = prompt_block_or_unknown(_Boom())
    assert block == UNKNOWN_PROMPT_BLOCK
    assert "读取失败（未知）" in block
    assert "数据未就绪" in block
