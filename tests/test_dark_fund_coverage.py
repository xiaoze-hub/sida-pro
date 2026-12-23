"""DDE coverage: do not publish zero/partial scans or overwrite valid snapshots."""
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text


def _db(tmp_path, monkeypatch):
    from src.db.models import DarkFundTopSnapshot, User  # noqa: F401
    from src.web.migrations import _m142_dark_fund_top_snapshots_table
    from sqlalchemy.orm import sessionmaker
    import src.db.session as dbs

    eng = create_engine(f"sqlite:///{tmp_path / 'scan.db'}")
    with eng.begin() as conn:
        _m142_dark_fund_top_snapshots_table(conn)
    Session = sessionmaker(bind=eng)
    monkeypatch.setattr(dbs, "SessionLocal", Session)
    monkeypatch.setattr(dbs, "WriteSessionLocal", Session)
    return eng, Session


def _scan(**changes):
    row = {"symbol": "000001", "main_net_wan": 1.0, "source": "thsdk_dde"}
    return {"generated_at": "2026-12-22T15:43:07", "universe": 5226, "computed": 5226,
            "top": [dict(row)], "batches": 27, "empty_batches": 0, "failed_batches": 0,
            "last_error": None, "code_list_error": None, "coverage_status": "complete", **changes}


@pytest.mark.parametrize(("scan", "status"), [
    ({}, "complete"),
    ({"coverage_status": "universe_missing", "universe": 0, "computed": 0, "top": []}, "universe_missing"),
    ({"coverage_status": "computed_empty", "computed": 0, "top": [], "failed_batches": 2}, "computed_empty"),
    ({"coverage_status": "partial", "computed": 2945, "empty_batches": 11}, "partial"),
])
def test_snapshot_response_requires_complete_ranking(scan, status):
    from src.core.market_scan_jobs import describe_dark_fund_snapshot

    body = describe_dark_fund_snapshot(_scan(**scan), "2026-12-22", "CN", "2026-12-22T15:43:07")
    assert body["coverage_status"] == status
    if status == "complete":
        assert body["available"] is True and body["top"][0]["symbol"] == "000001"
    else:
        assert body["available"] is False and "top" not in body
        assert body["snapshot_date"] == "2026-12-22" and body["computed"] == scan["computed"]


def test_legacy_snapshot_without_batch_coverage_is_not_published():
    from src.core.market_scan_jobs import describe_dark_fund_snapshot

    body = describe_dark_fund_snapshot(_scan(batches=None), "2026-12-08", "CN", None)
    assert body["available"] is False and body["coverage_status"] == "unverified"


def test_failed_scan_does_not_overwrite_valid_snapshot(tmp_path, monkeypatch):
    from src.core import market_scan_jobs as jobs
    from src.db.models import DarkFundTopSnapshot

    eng, Session = _db(tmp_path, monkeypatch)
    with Session() as db:
        db.add(DarkFundTopSnapshot(snapshot_date="2026-12-22", stock_market="CN", payload=_scan()))
        db.commit()
    monkeypatch.setattr("src.core.dark_fund_scan.scan_dark_fund_top",
                        lambda **_kw: _scan(universe=0, computed=0, top=[], batch=None,
                                           coverage_status="universe_missing"))
    out = jobs.run_dark_fund_top_job()
    assert out["ok"] is False and out["coverage_status"] == "universe_missing"
    assert "0/0" in out["error"]
    with Session() as db:
        row = db.query(DarkFundTopSnapshot).one()
        assert row.payload["computed"] == 5226 and row.payload["top"][0]["symbol"] == "000001"
    engine = create_engine(eng.url)
    with engine.connect() as conn:
        assert conn.execute(text("select count(*) from dark_fund_top_snapshots")).scalar() == 1

def test_http_latest_invalid_hides_ranking_and_reports_last_valid(monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.db.session import SessionLocal
    from src.db.models import DarkFundTopSnapshot
    from src.web.api import market_scan
    from src.web.api.auth import get_current_user

    class _Current:
        id = "coverage-test"
        username = "coverage-test"
        role = "owner"

    monkeypatch.setattr("src.core.hv_api_log.log_high_value_call", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(market_scan.router, prefix="/api/market-scan")
    app.dependency_overrides[get_current_user] = lambda: _Current()
    with SessionLocal() as db:
        db.query(DarkFundTopSnapshot).filter(DarkFundTopSnapshot.snapshot_date.in_(["2099-01-01", "2099-01-02"])).delete(synchronize_session=False)
        db.add_all([
            DarkFundTopSnapshot(snapshot_date="2099-01-01", stock_market="CN", payload=_scan()),
            DarkFundTopSnapshot(snapshot_date="2099-01-02", stock_market="CN",
                                payload=_scan(universe=0, computed=0, top=[], batches=None, empty_batches=0))
        ])
        db.commit()
    def _db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()
    app.dependency_overrides[market_scan.get_db] = _db
    try:
        res = TestClient(app).get("/api/market-scan/dark-fund-top")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["available"] is False and "top" not in body
        assert body["coverage_status"] == "universe_missing"
        assert body["snapshot_date"] == "2099-01-02"
        assert body["last_valid_snapshot_date"] == "2099-01-01"
        assert "0/0" in body["note"]
    finally:
        with SessionLocal() as db:
            db.query(DarkFundTopSnapshot).filter(DarkFundTopSnapshot.snapshot_date.in_(["2099-01-01", "2099-01-02"])).delete(synchronize_session=False)
            db.commit()

