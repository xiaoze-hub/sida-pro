"""P1a 决策假设 API 的钉子（2026-12-12）：真实路由 + 权限矩阵 + 隔离。

钉什么：
  ① 鉴权：未登录 401；普通账号不能调管理员到期扫描；
  ② 账号隔离：A 的 user scope 不出现在 B 的列表，也不能被 B 读时间线（403）；
  ③ 历史未知隔离：scope=unknown 默认只给总数，展开需显式 include_unknown；
  ④ 用户选择：track 写 user:<id> 首次证据，不碰 system；
  ⑤ AI 接入：无证据拒绝登记（400），有证据正反分列，重复登记幂等。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.core import decision_hypothesis as dh
from src.web.api import decision_hypotheses as api_mod
from src.web.api.auth import get_current_user, require_admin
from src.web.app import app
from src.web.migrations import _m175_decision_log, _m261_decision_hypothesis_journal


def _engine(tmp_path):
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'hyp.db'}", connect_args={"check_same_thread": False})
    with eng.begin() as conn:
        _m175_decision_log(conn)
        _m261_decision_hypothesis_journal(conn)
    return eng


@pytest.fixture()
def client(tmp_path, monkeypatch):
    eng = _engine(tmp_path)

    class _Session:
        engine = eng

    # API 在函数内部 `from src.db.session import ...`，所以直接替换模块属性即可
    monkeypatch.setattr("src.db.session.get_read_engine", lambda: eng)
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)

    def _as(uid: str):
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uid, role="member")

    _as("u1")
    try:
        yield TestClient(app), eng, _as
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(require_admin, None)


# 测试里绕过 CSRF 双提交校验（Bearer 机器调用豁免；身份由 dependency_overrides 决定）
H = {"Authorization": "Bearer test-token"}


def _body(r):
    payload = r.json()
    return payload.get("data", payload)


def _seed_system(eng, symbol="002361", day="20261212"):
    dh.record_events(
        eng, signal_kind="resonance3", symbol=symbol, trade_date=day,
        scope="system", origin="signal", algorithm="unit.v1", run_id="v", pool_version="p",
        events=[{
            "event_type": "first_seen", "source": "unit",
            "visible_at": "2026-12-12T10:31:00+08:00", "as_of": day,
            "snapshot": {"symbol": symbol}, "algorithm": "unit.v1",
            "run_id": "v", "pool_version": "p",
        }],
    )


def test_list_requires_auth():
    app.dependency_overrides[get_current_user] = lambda: (_ for _ in ()).throw(
        HTTPException(status_code=401, detail="未登录")
    )
    try:
        r = TestClient(app).get("/api/decisions/hypotheses")
        assert r.status_code == 401
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_list_is_scope_isolated_and_unknown_isolated(client):
    c, eng, as_user = client
    _seed_system(eng)
    dh.track_for_user(eng, user_id="u2", signal_kind="resonance3", symbol="600000",
                      trade_date="20261212")
    dh.record_events(
        eng, signal_kind="history", symbol="300000", trade_date="20250101", scope="unknown",
        events=[{"event_type": "first_seen", "source": "import", "visible_at": None, "as_of": "20250101",
                 "snapshot": {"h": 1}}],
    )
    r = c.get("/api/decisions/hypotheses")
    assert r.status_code == 200
    data = _body(r)
    symbols = {it["symbol"] for it in data["items"]}
    assert symbols == {"002361"}, "u1 不应看到 u2 的 user scope"
    assert data["unknown"]["total"] == 1 and data["unknown"]["items"] == []
    assert data["summary"]["unknown_total"] == 1
    # 显式展开才给 unknown 明细，且仍不并入 items
    r2 = c.get("/api/decisions/hypotheses?include_unknown=true")
    d2 = _body(r2)
    assert d2["unknown"]["items"][0]["symbol"] == "300000"
    assert all(it["scope"] != "unknown" for it in d2["items"])


def test_timeline_blocks_other_users_scope(client):
    c, eng, as_user = client
    dh.track_for_user(eng, user_id="u2", signal_kind="resonance3", symbol="600000",
                      trade_date="20261212")
    as_user("u1")
    r = c.get("/api/decisions/hypotheses/timeline",
              params={"key": "resonance3|600000|20261212", "scope": "user:u2"})
    assert r.status_code == 403
    as_user("u2")
    r2 = c.get("/api/decisions/hypotheses/timeline",
               params={"key": "resonance3|600000|20261212", "scope": "user:u2"})
    assert r2.status_code == 200 and _body(r2)["hypothesis"]["symbol"] == "600000"


def test_track_writes_user_scope_only(client):
    c, eng, _ = client
    _seed_system(eng)
    r = c.post("/api/decisions/hypotheses/track", headers=H, json={
        "signal_kind": "resonance3", "symbol": "002361", "trade_date": "20261212",
        "deadline": "2026-12-19", "reason": "我想盯它",
    })
    assert r.status_code == 200
    out = _body(r)
    assert out["hypothesis"]["scope"] == "user:u1"
    assert out["hypothesis"]["first_seen_state"] == "exact"
    # 再次点击幂等
    r2 = c.post("/api/decisions/hypotheses/track", headers=H, json={
        "signal_kind": "resonance3", "symbol": "002361", "trade_date": "20261212",
        "deadline": "2026-12-19", "reason": "我想盯它",
    })
    assert _body(r2)["hypothesis"]["event_count"] == 1
    # system 行不受影响
    assert dh.get_timeline(eng, key="resonance3|002361|20261212")["hypothesis"]["scope"] == "system"


def test_ai_endpoint_rejects_empty_evidence_and_is_idempotent(client):
    c, eng, _ = client
    bad = c.post("/api/decisions/hypotheses/ai", headers=H, json={
        "symbol": "002361", "direction": "long", "supporting": [], "counter": [],
    })
    assert bad.status_code == 400
    msg = json.dumps(bad.json(), ensure_ascii=False)
    assert "证据" in msg

    body = {
        "symbol": "002361", "trade_date": "20261212", "direction": "long",
        "supporting": ["趋势=G信号"], "counter": ["资金维无数据"],
        "reason": "数智决策=动手", "deadline": "2026-12-17",
        "snapshot": {"v": 1}, "algorithm": "ai_assistant.v1", "run_id": "v0.11.69",
    }
    r = c.post("/api/decisions/hypotheses/ai", headers=H, json=body)
    assert r.status_code == 200
    out = _body(r)
    assert out["accepted"] == 3 and out["scope"] == "user:u1"
    r2 = c.post("/api/decisions/hypotheses/ai", headers=H, json=body)
    second = _body(r2)
    assert second["accepted"] == 0 and second["deduped"] == 1 and second.get("unchanged") is True
    tl = dh.get_timeline(eng, key="ai_view|002361|20261212", scope="user:u1")
    assert tl["count"] == 3, "同快照重放不得追加事件"
    hyp = dh.get_timeline(eng, key="ai_view|002361|20261212", scope="user:u1")["hypothesis"]
    assert (hyp["supporting"], hyp["counter"]) == (1, 1)


def test_reconcile_endpoint_requires_admin_and_needs_reason(client):
    c, eng, _ = client
    _seed_system(eng)
    body = {
        "signal_kind": "resonance3", "symbol": "002361", "trade_date": "20261212",
        "outcome": "confirmed", "reason": "T+3 收盘达标", "evidence": ["close=10.94"],
    }
    r = c.post("/api/decisions/hypotheses/reconcile", headers=H, json=body)
    assert r.status_code in (401, 403)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(id="admin", role="owner")
    try:
        bad = c.post("/api/decisions/hypotheses/reconcile", headers=H,
                     json={**body, "reason": ""})
        assert bad.status_code == 422
        ok = c.post("/api/decisions/hypotheses/reconcile", headers=H, json=body)
        assert ok.status_code == 200
        out = _body(ok)
        assert out["hypothesis"]["status"] == "confirmed"
        assert out["hypothesis"]["supporting"] == 1
    finally:
        app.dependency_overrides.pop(require_admin, None)


def test_expire_endpoint_requires_admin(client):
    c, eng, _ = client
    r = c.post("/api/decisions/hypotheses/expire", headers=H, json={"as_of": "20261220"})
    assert r.status_code in (401, 403)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(id="admin", role="owner")
    try:
        r2 = c.post("/api/decisions/hypotheses/expire", headers=H, json={"as_of": "20261220"})
        assert r2.status_code == 200
        assert _body(r2)["available"] == 1
    finally:
        app.dependency_overrides.pop(require_admin, None)


def test_status_filter(client):
    c, eng, _ = client
    _seed_system(eng)
    _seed_system(eng, symbol="600000")
    dh.record_events(
        eng, signal_kind="resonance3", symbol="600000", trade_date="20261212", scope="system",
        events=[{"event_type": "support", "source": "unit", "visible_at": "2026-12-12T10:32:00+08:00",
                 "as_of": "20261212", "snapshot": {"s": 1}}],
    )
    dh.record_events(
        eng, signal_kind="resonance3", symbol="600000", trade_date="20261212", scope="system",
        events=[{"event_type": "confirmed", "reason": "达标", "source": "unit",
                 "visible_at": "2026-12-12T10:33:00+08:00", "as_of": "20261212",
                 "snapshot": {"c": 1}}],
    )
    r = c.get("/api/decisions/hypotheses", params={"status": "confirmed"})
    assert [it["symbol"] for it in _body(r)["items"]] == ["600000"]
    r2 = c.get("/api/decisions/hypotheses", params={"status": "open"})
    assert [it["symbol"] for it in _body(r2)["items"]] == ["002361"]
