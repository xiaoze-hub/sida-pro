# -*- coding: utf-8 -*-
"""P2b 治理 API 钉子：登录只读、写入门槛、审批链路与失败文案。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.web.api.auth import get_current_user
from src.web.api.settings import SettingsActor, require_settings_write
from src.web.app import app
from src.web.migrations import (
    _m175_decision_log, _m261_decision_hypothesis_journal, _m262_signal_baseline_snapshot,
    _m263_signal_candidate_pool, _m264_signal_param_version, _m265_signal_governance_metric,
    _m266_signal_shadow_run, _m267_signal_lifecycle,
)

H = {"Authorization": "Bearer test-token"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'gov_api.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        for fn in (
            _m175_decision_log, _m261_decision_hypothesis_journal, _m262_signal_baseline_snapshot,
            _m263_signal_candidate_pool, _m264_signal_param_version,
            _m265_signal_governance_metric, _m266_signal_shadow_run, _m267_signal_lifecycle,
        ):
            fn(conn)
    monkeypatch.setattr("src.db.session.get_read_engine", lambda: eng)
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", role="member")
    app.dependency_overrides[require_settings_write] = lambda: SettingsActor(
        id="u1", username="admin", role="owner"
    )
    try:
        yield TestClient(app), eng
    finally:
        for dep in (get_current_user, require_settings_write):
            app.dependency_overrides.pop(dep, None)


def _body(r):
    payload = r.json()
    return payload.get("data", payload)


def test_get_requires_login(client):
    c, _ = client
    app.dependency_overrides.pop(get_current_user, None)
    r = c.get("/api/decisions/signal-governance")
    assert r.status_code in (401, 403)


@pytest.mark.parametrize("uid", ["u1", "u2", "u3", "u4"])
def test_all_identities_can_read_lifecycle_but_no_write(client, uid):
    c, _ = client
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uid, role="member")
    r = c.get("/api/decisions/signal-governance", headers=H)
    assert r.status_code == 200
    body = _body(r)
    assert body["available"] is True
    states = {s["subject_key"]: s["state"] for s in body["lifecycle"]["states"]}
    assert states["resonance3"] == "observe"
    assert body["params"] == [] and body["oos"] == []


def test_writes_require_settings_permission(client):
    c, _ = client

    def _deny():
        raise HTTPException(status_code=403, detail="需要设置写权限")

    app.dependency_overrides[require_settings_write] = _deny
    assert c.post("/api/decisions/signal-governance/refresh", headers=H).status_code == 403
    assert c.post(
        "/api/decisions/signal-governance/param-versions",
        headers=H, json={"signal_kind": "resonance3"},
    ).status_code == 403
    assert c.post(
        "/api/decisions/signal-governance/proposals",
        headers=H, json={"subject_key": "resonance3", "to_state": "production", "reason": "申请转正"},
    ).status_code == 403


def test_missing_actor_identity_is_rejected(client):
    c, _ = client
    app.dependency_overrides[require_settings_write] = lambda: SettingsActor(
        id="u1", username="", role="owner"
    )
    r = c.post(
        "/api/decisions/signal-governance/param-versions",
        headers=H, json={"signal_kind": "resonance3"},
    )
    assert r.status_code == 403


def test_freeze_param_version_is_idempotent_via_api(client):
    c, eng = client
    r1 = c.post("/api/decisions/signal-governance/param-versions", headers=H,
                json={"signal_kind": "resonance3", "note": "首版"})
    assert r1.status_code == 200, r1.text
    first = _body(r1)
    assert first["version"] == 1 and "params_json" not in first
    r2 = c.post("/api/decisions/signal-governance/param-versions", headers=H,
                json={"signal_kind": "resonance3"})
    assert _body(r2)["id"] == first["id"]
    r3 = c.post("/api/decisions/signal-governance/param-versions", headers=H,
                json={"signal_kind": "resonance3", "params": {"signal_kind": "resonance3", "min_sample": 50}})
    assert _body(r3)["version"] == 2
    body = _body(c.get("/api/decisions/signal-governance", headers=H))
    assert body["params"][0]["version"] == 2


def test_proposal_needs_approval_and_updates_state(client):
    c, _ = client
    r = c.post("/api/decisions/signal-governance/proposals", headers=H, json={
        "subject_key": "resonance3", "to_state": "production",
        "reason": "样本外与影子运行均达标，申请转正", "evidence": {"oos": "pit_ok"},
    })
    assert r.status_code == 200, r.text
    prop = _body(r)
    assert prop["status"] == "pending"
    body = _body(c.get("/api/decisions/signal-governance", headers=H))
    assert {s["subject_key"]: s["state"] for s in body["lifecycle"]["states"]}["resonance3"] == "observe"

    ok = c.post(f"/api/decisions/signal-governance/proposals/{prop['proposal_id']}/approve",
                headers=H, json={"reason": "复核通过"})
    assert ok.status_code == 200, ok.text
    body = _body(c.get("/api/decisions/signal-governance", headers=H))
    assert {s["subject_key"]: s["state"] for s in body["lifecycle"]["states"]}["resonance3"] == "production"
    p = [x for x in body["lifecycle"]["proposals"] if x["proposal_id"] == prop["proposal_id"]][0]
    assert p["status"] == "approved" and p["decided_by"] == "admin"

    again = c.post(f"/api/decisions/signal-governance/proposals/{prop['proposal_id']}/approve",
                   headers=H, json={"reason": "重复"})
    assert again.status_code == 409


def test_invalid_transition_and_missing_proposal(client):
    c, _ = client
    bad = c.post("/api/decisions/signal-governance/proposals", headers=H, json={
        "subject_key": "resonance3", "to_state": "unknown", "reason": "乱填状态",
    })
    assert bad.status_code == 400
    stalled = c.post("/api/decisions/signal-governance/proposals", headers=H, json={
        "subject_key": "resonance3", "to_state": "retired", "reason": "原因写太短",
    })
    assert stalled.status_code == 200
    missing = c.post("/api/decisions/signal-governance/proposals/99999/approve",
                     headers=H, json={"reason": "x"})
    assert missing.status_code == 404


def test_refresh_uses_governance_and_never_claims_samples(client, monkeypatch):
    c, _ = client

    def _fake(engine, **kw):
        return {"ok": True, "skipped": True, "reason": "窗口内无信号样本"}

    monkeypatch.setattr("src.core.signal_governance.governance_refresh", _fake)
    r = c.post("/api/decisions/signal-governance/refresh?days=60", headers=H)
    assert r.status_code == 200
    assert _body(r)["skipped"] is True
