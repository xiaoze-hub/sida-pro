# -*- coding: utf-8 -*-
"""P2a 同池基准 API 钉子：鉴权、只读快照、管理员刷新、样本不足不伪造。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.core import signal_baseline as sb
from src.web.api.auth import get_current_user, require_admin
from src.web.app import app
from src.web.migrations import (
    _m175_decision_log,
    _m261_decision_hypothesis_journal,
    _m262_signal_baseline_snapshot,
    _m263_signal_candidate_pool,
)

H = {"Authorization": "Bearer test-token"}


def _seed(eng):
    with eng.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE decision_log ADD COLUMN regime VARCHAR(16)")
        conn.exec_driver_sql("ALTER TABLE decision_log ADD COLUMN outcome_state VARCHAR(24)")
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, source TEXT, "
            "quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, close FLOAT, volume FLOAT)"
        )
        rows = [
            ("600000", "2026-11-02", 10.0, 10.2, 10.0),
            ("600000", "2026-11-03", 10.2, 10.1, 10.4),
            ("600000", "2026-11-04", 10.4, 10.6, 10.5),
            ("300001", "2026-11-02", 20.0, 20.1, 20.2),
            ("300001", "2026-11-03", 20.2, 20.3, 20.4),
            ("300001", "2026-11-04", 20.4, 20.5, 20.6),
        ]
        for sym, day, o, low, c in rows:
            conn.exec_driver_sql(
                "INSERT INTO klines VALUES (?, 'CN', '1d', 'qfq', 'tq', 1, ?, ?, ?, ?, ?, 100)",
                (sym, f"{day} 00:00:00", o, c, low, c),
            )
        conn.exec_driver_sql(
            "INSERT INTO decision_log (signal_kind, symbol, trade_date, created_at) "
            "VALUES ('resonance3', '600000', '20261102', '2026-11-02 16:00:00')"
        )


@pytest.fixture()
def client(tmp_path, monkeypatch):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'api.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        _m175_decision_log(conn)
        _m261_decision_hypothesis_journal(conn)
        _m262_signal_baseline_snapshot(conn)
        _m263_signal_candidate_pool(conn)
    _seed(eng)
    monkeypatch.setattr("src.db.session.get_read_engine", lambda: eng)
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", role="member")
    try:
        yield TestClient(app), eng
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(require_admin, None)


def _body(r):
    payload = r.json()
    return payload.get("data", payload)


def test_get_requires_login(client):
    c, _ = client
    app.dependency_overrides.pop(get_current_user, None)
    r = c.get("/api/decisions/signal-baseline")
    assert r.status_code in (401, 403), r.text


def test_get_without_snapshot_is_explicit_not_fake_numbers(client):
    c, _ = client
    r = c.get("/api/decisions/signal-baseline", headers=H)
    assert r.status_code == 200, r.text
    body = _body(r)
    assert body["available"] is False
    assert body["items"] == []
    assert body["reason"]


def test_admin_refresh_then_read_snapshot(client, monkeypatch):
    c, eng = client
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(id="admin", role="owner")
    monkeypatch.setattr(sb, "compute", lambda engine, **kw: _fake_compute(engine, **kw))
    r = c.post("/api/decisions/signal-baseline/refresh?days=60", headers=H)
    assert r.status_code == 200, r.text
    assert _body(r)["ok"] is True and _body(r)["written"] == 1

    r = c.get("/api/decisions/signal-baseline", headers=H)
    body = _body(r)
    assert body["available"] is True
    assert body["as_of_date"] == "20261110"
    item = body["items"][0]
    assert item["signal_kind"] == "resonance3" and item["cohort"] == "verified"
    assert item["exec"]["excess_ret_pct"] == 1.25
    assert item["tradability"]["untradable_entry"] == 2


def test_refresh_is_admin_only(client):
    c, _ = client

    def _deny():
        raise HTTPException(status_code=403, detail="需要管理员")

    app.dependency_overrides[require_admin] = _deny
    r = c.post("/api/decisions/signal-baseline/refresh", headers=H)
    assert r.status_code == 403, r.text


def test_insufficient_snapshot_rows_keep_null_metrics(client):
    c, eng = client
    sb.upsert_snapshot(eng, _fake_compute(eng, insufficient=True))
    body = _body(c.get("/api/decisions/signal-baseline", headers=H))
    it = body["items"][0]
    assert it["insufficient"] is True
    assert it["exec"]["excess_ret_pct"] is None
    assert it["gross"]["excess_win_pp"] is None


def _fake_compute(engine, *, insufficient: bool = False, **kw):
    """构造一份「已算好」的结果，只用于验证落库→接口链路（数值本身由核心测试钉）。"""
    import datetime as _dt

    return {
        "available": True,
        "as_of_date": "20261110",
        "window_days": 60,
        "cost_bps": 20.0,
        "baseline_mode": sb.BASELINE_MODE,
        "universe_size": 2,
        "cohorts": {"verified": 1, "recorded_same_day": 0, "unverified": 0},
        "items": [
            {
                "signal_kind": "resonance3",
                "category": "resonance",
                "cohort": "verified",
                "horizon": 1,
                "n_signal": 0 if insufficient else 12,
                "n_days": 1,
                "insufficient": insufficient,
                "note": "样本不足" if insufficient else "",
                "cost_bps": 20.0,
                "exec": {
                    "n": 12, "win_rate": None if insufficient else 0.58,
                    "avg_ret_pct": None if insufficient else 1.80,
                    "mae_pct": None if insufficient else -1.10,
                    "baseline_win_rate": None if insufficient else 0.51,
                    "baseline_avg_ret_pct": None if insufficient else 0.55,
                    "baseline_mae_pct": None if insufficient else -1.30,
                    "excess_win_pp": None if insufficient else 7.0,
                    "excess_ret_pct": None if insufficient else 1.25,
                    "excess_mae_pp": None if insufficient else 0.20,
                    "excess_win_ci": None if insufficient else [1.0, 13.0],
                    "excess_ret_ci": None if insufficient else [0.4, 2.1],
                },
                "gross": {
                    "n": 12, "win_rate": None if insufficient else 0.60,
                    "avg_ret_pct": None if insufficient else 2.0,
                    "baseline_win_rate": None if insufficient else 0.52,
                    "baseline_avg_ret_pct": None if insufficient else 0.6,
                    "excess_win_pp": None if insufficient else 8.0,
                    "excess_ret_pct": None if insufficient else 1.4,
                },
                "tradability": {"untradable_entry": 2, "untradable_exit": 1, "unknown": 0},
                "strata": [],
            }
        ],
    }

@pytest.mark.parametrize("uid", ["u1", "u2", "u3", "u4"])
def test_member_reads_aggregate_not_pool_or_admin_refresh(client, uid: str) -> None:
    c, eng = client
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uid, role="member")
    assert sb.refresh(eng, days=60, horizons=[1], as_of="2026-11-10")["ok"]
    result = c.get("/api/decisions/signal-baseline", headers=H)
    assert result.status_code == 200
    assert _body(result)["items"][0]["match"]["unverified_days"] == 1
    assert not any(x in result.text for x in ("600000", "picks_json", "candidates_json", "user:"))
    assert c.post("/api/decisions/signal-baseline/refresh", headers=H).status_code in (401, 403)
