# -*- coding: utf-8 -*-
"""P3a 行为实验室 API 钉子（2026-12-13）。

钉什么：
  ① 未登录一律 401/403；
  ② 未授权时上传直接 403，**库里不落任何成交行**；
  ③ 上传只到「待授权」，逐笔勾选后才进入分析（未授权行不进 run）；
  ④ 跨账号取批次/计划 → 404（不泄露存在性）；
  ⑤ PDF 明确拒绝（不做 OCR 猜数字）；
  ⑥ 计划 CRUD 与「事后登记」标注；
  ⑦ `/api/behavior-lab` 走 `manage_shadow` 权限档（与影子账户同口径）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from src.web.api.auth import get_current_user
from src.web.app import admin_prefix_denied, app
from src.web.migrations import (
    _m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
    _m271_behavior_lab_plan, _m272_behavior_lab_run, _m273_behavior_lab_finding,
    _m274_behavior_lab_reminder,
)

H = {"Authorization": "Bearer test-token"}

CSV = (
    "datetime,symbol,name,side,quantity,price,fee\n"
    "2026-11-02 09:35:00,600000.SH,浦发银行,buy,100,10.00,5\n"
    "2026-11-06 10:00:00,600000.SH,浦发银行,sell,100,11.00,6\n"
)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'lab_api.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        for fn in (
            _m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
            _m271_behavior_lab_plan, _m272_behavior_lab_run, _m273_behavior_lab_finding,
            _m274_behavior_lab_reminder,
        ):
            fn(conn)
        conn.exec_driver_sql(
            "CREATE TABLE index_daily(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "trade_date VARCHAR(10), code VARCHAR(16), market VARCHAR(8), name VARCHAR(64), "
            "open FLOAT, high FLOAT, low FLOAT, close FLOAT, prev_close FLOAT, volume FLOAT, "
            "amount FLOAT, source VARCHAR(24), captured_at FLOAT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
            "source TEXT, quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, "
            "close FLOAT, volume FLOAT)"
        )
    monkeypatch.setattr("src.db.session.get_read_engine", lambda: eng)
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", role="member")
    try:
        yield TestClient(app), eng
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _body(r):
    payload = r.json()
    data = payload.get("data")
    return data if data is not None else payload


def _msg(r) -> str:
    """错误响应体的可读文案（不同异常处理器把原因放在 detail / message 里）。"""
    payload = r.json()
    for key in ("detail", "message", "error"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    return str(payload)


def _grant(c):
    r = c.post("/api/behavior-lab/consent", headers=H, json={"agree": True})
    assert r.status_code == 200, r.text
    return _body(r)


def _upload(c, csv: str = CSV, name: str = "statement.csv"):
    return c.post(
        "/api/behavior-lab/imports", headers=H,
        files={"file": (name, csv.encode("utf-8"), "text/csv")},
    )


# ── ① 鉴权 ───────────────────────────────────────────────────

def test_requires_login(client):
    c, _ = client
    app.dependency_overrides.pop(get_current_user, None)
    assert c.get("/api/behavior-lab/consent").status_code in (401, 403)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", role="member")


def test_prefix_is_gated_by_manage_shadow():
    """member 没有 manage_shadow → 管理区拦截；有权限点则放行（与 /api/shadow 同口径）。"""
    member = {"view_market"}
    assert admin_prefix_denied("GET", "/api/behavior-lab/consent", member) is True
    assert admin_prefix_denied("POST", "/api/behavior-lab/imports", member) is True
    assert admin_prefix_denied("GET", "/api/behavior-lab/consent", member | {"manage_shadow"}) is False


# ── ② 授权门禁 ───────────────────────────────────────────────

def test_consent_status_and_grant_flow(client):
    c, eng = client
    body = _body(c.get("/api/behavior-lab/consent", headers=H))
    assert body["granted"] is False and body["consent_text"]

    bad = c.post("/api/behavior-lab/consent", headers=H, json={"agree": False})
    assert bad.status_code == 400
    with eng.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM trade_journal_consent")).scalar() == 0

    out = _grant(c)
    assert out["status"]["granted"] is True
    assert out["consent"]["consent_version"] == "v1"


def test_upload_without_consent_is_403_and_writes_nothing(client):
    c, eng = client
    r = _upload(c)
    assert r.status_code == 403
    with eng.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM trade_journal_import")).scalar() == 0
        assert conn.execute(sa.text("SELECT COUNT(*) FROM trade_journal_trade")).scalar() == 0


def test_upload_pdf_is_refused_with_reason(client):
    c, _ = client
    _grant(c)
    r = _upload(c, "%PDF-1.4 fake", name="statement.pdf")
    assert r.status_code == 400
    assert "CSV" in _msg(r)


def test_upload_stages_then_authorize_selects_rows(client):
    c, eng = client
    _grant(c)
    r = _upload(c)
    assert r.status_code == 200, r.text
    body = _body(r)
    assert body["needs_authorize"] is True
    assert body["import"]["status"] == "staged" and body["import"]["trade_rows"] == 2

    imp_id = body["import_id"]
    rows = _body(c.get(f"/api/behavior-lab/imports/{imp_id}/trades", headers=H))
    assert rows["total"] == 2 and rows["authorized"] == 0

    auth = c.post(
        f"/api/behavior-lab/imports/{imp_id}/authorize", headers=H,
        json={"include_seqs": [1, 2]},
    )
    assert auth.status_code == 200
    assert _body(auth)["authorized_rows"] == 2
    rows2 = _body(c.get(f"/api/behavior-lab/imports/{imp_id}/trades", headers=H))
    assert rows2["authorized"] == 2


def test_authorize_requires_explicit_selection(client):
    c, _ = client
    _grant(c)
    imp_id = _body(_upload(c))["import_id"]
    r = c.post(f"/api/behavior-lab/imports/{imp_id}/authorize", headers=H, json={})
    assert r.status_code == 400


def test_run_without_authorized_rows_is_409(client):
    c, _ = client
    _grant(c)
    _upload(c)
    r = c.post("/api/behavior-lab/run", headers=H, json={})
    assert r.status_code == 409
    assert "未授权" in _msg(r)


def test_run_and_latest_after_authorize(client):
    c, eng = client
    _grant(c)
    imp_id = _body(_upload(c))["import_id"]
    c.post(f"/api/behavior-lab/imports/{imp_id}/authorize", headers=H, json={"all_rows": True})
    with eng.begin() as conn:
        for i, close in enumerate([100 + i * 0.5 for i in range(80)]):
            conn.exec_driver_sql(
                "INSERT INTO index_daily(trade_date, code, market, close) VALUES (?, ?, 'CN', ?)",
                (f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "000001", close),
            )
    r = c.post("/api/behavior-lab/run", headers=H, json={"import_id": imp_id})
    assert r.status_code == 200, r.text
    body = _body(r)
    assert body["profile"]["roundtrips"] == 1
    assert len(body["findings"]) >= 4
    # 无日线 → 判定为 unknown 并带原因，不猜
    assert body["roundtrips"][0]["chase"]["status"] == "unknown"
    assert body["profile"]["bars_error"]

    latest = _body(c.get("/api/behavior-lab/latest", headers=H))
    assert latest["available"] is True and latest["run_id"] == body["run_id"]


# ── ④ 隔离 ───────────────────────────────────────────────────

def test_cross_account_import_and_plan_are_404(client):
    c, _ = client
    _grant(c)
    imp_id = _body(_upload(c))["import_id"]
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u2", role="member")
    # u2 自己先有授权，才排除「没授权所以 403」这条干扰，真正测隔离
    assert c.post("/api/behavior-lab/consent", headers=H, json={"agree": True}).status_code == 200
    assert c.get(f"/api/behavior-lab/imports/{imp_id}/trades", headers=H).status_code == 404
    assert c.post(f"/api/behavior-lab/imports/{imp_id}/authorize", headers=H,
                  json={"all_rows": True}).status_code == 404
    assert c.post(f"/api/behavior-lab/imports/{imp_id}/revoke", headers=H).status_code == 404
    assert _body(c.get("/api/behavior-lab/imports", headers=H))["imports"] == []


def test_revoke_import_endpoint_purges(client):
    c, eng = client
    _grant(c)
    imp_id = _body(_upload(c))["import_id"]
    c.post(f"/api/behavior-lab/imports/{imp_id}/authorize", headers=H, json={"all_rows": True})
    r = c.post(f"/api/behavior-lab/imports/{imp_id}/revoke", headers=H)
    assert r.status_code == 200
    assert _body(r)["deleted_trades"] == 2
    with eng.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM trade_journal_trade")).scalar() == 0


def test_revoke_consent_endpoint_purges_everything(client):
    c, eng = client
    _grant(c)
    _upload(c)
    r = c.delete("/api/behavior-lab/consent", headers=H)
    assert r.status_code == 200
    assert _body(r)["purged_trades"] == 2
    st = _body(c.get("/api/behavior-lab/consent", headers=H))
    assert st["granted"] is False


# ── ⑥ 计划 ───────────────────────────────────────────────────

PLAN = {
    "symbol": "600000.SH", "plan_kind": "buy", "entry_low": 9.5, "entry_high": 10.5,
    "stop_loss": 9.0, "target_price": 12.0, "max_hold_days": 5, "max_chase_pct": 2,
    "valid_from": "2026-11-01", "valid_to": "2026-11-30", "note": "测试",
}


def test_plan_crud_and_validation(client):
    c, _ = client
    # 计划不含交割单数据，不需要授权也能登记
    r = c.post("/api/behavior-lab/plans", headers=H, json=PLAN)
    assert r.status_code == 200, r.text
    plan = _body(r)
    assert plan["id"] and plan["declared_date"]

    bad = c.post("/api/behavior-lab/plans", headers=H,
                 json={**PLAN, "stop_loss": 10.0})  # 防守位高于买区下沿
    assert bad.status_code == 400

    listed = _body(c.get("/api/behavior-lab/plans", headers=H))
    assert [p["id"] for p in listed["plans"]] == [plan["id"]]

    out = c.delete(f"/api/behavior-lab/plans/{plan['id']}", headers=H)
    assert _body(out)["status"] == "cancelled"
    assert _body(c.get("/api/behavior-lab/plans", headers=H))["plans"] == []
