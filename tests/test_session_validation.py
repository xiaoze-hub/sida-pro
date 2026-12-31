from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src.core.session_validation import match_history, read_outcome, record_close_sample
from src.web.api.session_validation import ObservationInput, create_observation, get_observation, list_observations
from src.web.migrations import (
    _m160_lhb_detail_tables,
    _m163_theme_mood_table,
    _m182_theme_mood_settled_at,
    _m246_board_anomaly,
    _m253_board_replay_snapshot_name,
    _m254_session_validation,
)


def snapshot(conn, at: str, pct: float, *, code: str = "880001.SH", name: str = "电子") -> None:
    ts = datetime.fromisoformat(at)
    conn.execute(text("""
        INSERT INTO board_anomaly_snapshots (trade_date, board_type, block_code, name, ts, change_pct, amount)
        VALUES (:d, 'industry', :code, :name, :ts, :pct, 123000000)
    """), {"d": ts.strftime("%Y%m%d"), "code": code, "name": name, "ts": ts, "pct": pct})


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO users(id) VALUES ('alice'), ('bob')"))
        _m246_board_anomaly(conn)
        _m253_board_replay_snapshot_name(conn)
        _m160_lhb_detail_tables(conn)
        _m163_theme_mood_table(conn)
        _m182_theme_mood_settled_at(conn)
        snapshot(conn, "2026-11-20T13:10:00", 1.1)
        snapshot(conn, "2026-11-20T14:59:59", 9)
        snapshot(conn, "2026-11-20T15:02:00", 2.5)
        snapshot(conn, "2026-11-20T15:04:00", 2.7)
        snapshot(conn, "2026-11-20T15:06:00", 8)
        _m254_session_validation(conn)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _draft(**kwargs) -> ObservationInput:
    return ObservationInput(**{
        "id": uuid4(), "board_type": "industry", "block_code": "880001.SH",
        "snapshot_at": "2026-11-20T05:10:00Z", "operator": "gte", "threshold": 1.5,
        "symbol": "600000", "note": "观察是否持续", **kwargs,
    })


def test_preserves_exact_archive_and_isolates_owner(db):
    alice, bob = SimpleNamespace(id="alice"), SimpleNamespace(id="bob")
    draft = _draft()
    saved = create_observation(draft, alice, db)
    assert saved["snapshot_at"] == "2026-11-20T13:10:00+08:00"
    assert saved["snapshot_pct"] == 1.1
    assert saved["snapshot_amount"] == 123_000_000
    db.execute(text("DELETE FROM board_anomaly_snapshots"))
    db.commit()
    assert create_observation(draft, alice, db) == saved
    assert list_observations(20, 0, bob, db) == {"items": [], "has_more": False}
    assert list_observations(20, 0, alice, db)["items"] == [saved]
    with pytest.raises(HTTPException) as exc:
        get_observation(draft.id, bob, db)
    assert exc.value.status_code == 404
    assert get_observation(draft.id, alice, db)["record"] == saved


def test_rejects_an_unrecorded_timestamp_and_naive_clock(db):
    alice = SimpleNamespace(id="alice")
    with pytest.raises(HTTPException) as exc:
        create_observation(_draft(snapshot_at="2026-11-20T13:11:00+08:00"), alice, db)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        create_observation(_draft(snapshot_at="2026-11-20T13:10:00"), alice, db)
    assert exc.value.status_code == 422


def test_accepts_millisecond_round_trip_of_an_archived_instant(db):
    """归档深链按毫秒序列化(Date.parse→toISOString), 库内是微秒采样 → 同一帧必须命中。"""
    saved = create_observation(_draft(snapshot_at="2026-11-20T05:10:00.123Z"), SimpleNamespace(id="alice"), db)
    assert saved["snapshot_at"] == "2026-11-20T13:10:00+08:00"
    assert saved["snapshot_pct"] == 1.1


def test_spring_festival_waits_until_first_reopened_close(db):
    # 02-05 和 02-13 都曾被误判为 T+1。即便有脏行，也只能在节后 15:05 读 02-15 收盘。
    record = {"trade_date": "2027-02-04", "created_at": "2027-02-04T14:00:00+08:00",
              "board_type": "industry", "block_code": "880001.SH", "operator": "gte",
              "threshold": 1.5, "symbol": None}
    for day, pct in [("2027-02-05", -9.0), ("2027-02-13", -8.0), ("2027-02-15", 2.7)]:
        at = datetime.fromisoformat(day + "T15:02:00")
        snapshot(db, at.isoformat(), pct)
        record_close_sample(db, at.strftime("%Y%m%d"), at)
    for at in ("2027-02-05T15:10", "2027-02-13T15:10", "2027-02-15T15:04:59"):
        result = read_outcome(db, record, now=datetime.fromisoformat(at))
        assert result["target_date"] == "2027-02-15"
        assert result["status"] == "pending"
        assert result["target_rank"] is None
    result = read_outcome(db, record, now=datetime(2027, 2, 15, 15, 5))
    assert result["status"] == "met"
    assert result["target_rank"]["change_pct"] == 2.7


def test_next_trading_day_uses_close_window_and_independent_evidence(db):
    record = create_observation(_draft(), SimpleNamespace(id="alice"), db)
    pending = read_outcome(db, record, now=datetime.fromisoformat("2026-11-23T15:03:00+08:00"))
    assert pending["target_date"] == "2026-11-23"
    assert pending["status"] == "pending"
    assert pending["anchor_rank"]["change_pct"] == 2.7
    after = datetime.fromisoformat("2026-11-23T15:06:00+08:00")
    assert read_outcome(db, record, now=after)["status"] == "missing"

    for at, pct in [("2026-11-23T15:04:00", 1.5), ("2026-11-23T15:02:00", -8)]:
        snapshot(db, at, pct)
        record_close_sample(db.connection(), "20261123", datetime.fromisoformat(at))
    snapshot(db, "2026-11-23T15:04:00", 5, code="880002.SH")
    record_close_sample(db.connection(), "20261123", datetime.fromisoformat("2026-11-23T15:04:00"))
    db.execute(text("""
        INSERT INTO theme_mood_daily (trade_date, block_code, score, limit_up_cnt, source, settled_at)
        VALUES ('20261120', '880001.SH', 41, 2, 'close', CURRENT_TIMESTAMP),
               ('20261123', '880001.SH', 51, 4, 'intraday', NULL)
    """))
    db.execute(text("""
        INSERT INTO lhb_institution_daily (trade_date, symbol, reason, d1_pct)
        VALUES ('20261120', '600000', 'a', 3.0), ('20261120', '600000', 'b', 3.0)
    """))
    outcome = read_outcome(db, record, now=after)
    assert outcome["status"] == "met"
    assert outcome["target_rank"]["change_pct"] == 1.5
    assert (outcome["target_rank"]["rank"], outcome["target_rank"]["coverage"]) == (2, 2)
    assert outcome["theme_anchor"] == {"score": 41.0, "limit_up_count": 2}
    assert outcome["theme_target"] is None
    assert outcome["lhb"] == {"status": "available", "return_pct": 3.0}
    assert read_outcome(db, {**record, "operator": "lte", "threshold": 0}, now=after)["status"] == "unmet"
    db.execute(text("UPDATE lhb_institution_daily SET d1_pct = 4 WHERE reason = 'b'"))
    assert read_outcome(db, record, now=after)["lhb"]["status"] == "conflicting"


def test_matches_only_complete_nonoverlapping_history(db):
    series = {
        "20261102": 1, "20261103": -1, "20261104": 0, "20261105": -3,
        "20261106": 1, "20261109": -1, "20261110": 0, "20261111": 4,
        "20261113": 1, "20261116": -1,
        "20261117": 1, "20261118": -2, "20261119": 0,
    }
    for day, pct in series.items():
        db.execute(text("""
            INSERT INTO board_research_close (trade_date, board_type, block_code, ts, change_pct)
            VALUES (:d, 'industry', '880001.SH', '2026-11-20 15:04:00', :pct)
        """), {"d": day, "pct": pct})
    record = {"trade_date": "2026-11-20", "board_type": "industry", "block_code": "880001.SH"}
    actual = match_history(db, record)
    assert actual["reference"] == [1, -2, 0]
    assert actual["samples"] == [
        {"match_date": "2026-11-04", "outcome_date": "2026-11-05", "return_pct": -3},
        {"match_date": "2026-11-10", "outcome_date": "2026-11-11", "return_pct": 4},
    ]
    assert actual["distribution"] == {"up": 1, "flat": 0, "down": 1, "min": -3, "median": 0.5, "max": 4}
    db.execute(text("DELETE FROM board_research_close WHERE trade_date = '20261118'"))
    assert match_history(db, record)["distribution"] is None
