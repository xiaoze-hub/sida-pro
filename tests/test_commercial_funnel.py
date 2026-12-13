# -*- coding: utf-8 -*-
"""P4a 商业漏斗与成本（2026-12-13）后端钉子。

钉什么（反例优先）：
  ① 迁移 275–281 建 7 张表，重跑幂等；
  ② 首访渠道**不被后续渠道覆盖**，但 `last_channel` 会更新；
  ③ 匿名设备只能**自愿**绑定一次；绑定他人 409；未登录不能绑定；
  ④ 客户端不能伪造账号身份，也不能上报 `redeem/quota` 这类服务端事实；
  ⑤ Key 不等于人：未绑定密钥的调用不计入人数，单独计数；
  ⑥ 未定价模型 `cost_cny IS NULL` + `unpriced_calls>0`，单位成本标 partial；
  ⑦ 样本不足 → `insufficient/no_data`，不补 0；
  ⑧ 管理面 member 403 / 匿名 401；owner 200；
  ⑨ refresh 幂等（连跑两次人数/成本不变）。
"""
from __future__ import annotations

import os
import tempfile
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from src.core import commercial_funnel as cf
from src.core.timezone import db_now_naive
from src.web.api.auth import get_current_user, require_owner
from src.web.app import app
from src.web.migrations import (
    _m275_growth_visit,
    _m276_funnel_event,
    _m277_usage_cost_ledger,
    _m278_model_price,
    _m279_plan_catalog,
    _m280_intent_value_assignment,
    _m281_commercial_metrics_daily,
)

MIGS = (
    _m275_growth_visit, _m276_funnel_event, _m277_usage_cost_ledger, _m278_model_price,
    _m279_plan_catalog, _m280_intent_value_assignment, _m281_commercial_metrics_daily,
)
TABLES = (
    "growth_visit", "funnel_event", "usage_cost_ledger", "model_price", "plan_catalog",
    "intent_value_assignment", "commercial_metrics_daily",
)


@pytest.fixture()
def eng(tmp_path):
    e = sa.create_engine(f"sqlite:///{tmp_path / 'cf.db'}", connect_args={"check_same_thread": False})
    with e.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, username VARCHAR(64), "
            "password_hash VARCHAR(256), role VARCHAR(16), is_active BOOLEAN, token_version INTEGER)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE llm_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, scene VARCHAR(32), "
            "model_name VARCHAR(80), prompt_tokens INTEGER, completion_tokens INTEGER, "
            "latency_ms INTEGER, user_id VARCHAR(36), run_id VARCHAR(36), task VARCHAR(48), "
            "reason VARCHAR(24), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE skill_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, api_key_id INTEGER, "
            "skill_name VARCHAR(64), status_code INTEGER, duration_ms INTEGER, input_tokens INTEGER, "
            "output_tokens INTEGER, channel VARCHAR(16), user_id VARCHAR(36), client_ip VARCHAR(64), "
            "data_status VARCHAR(16), data_status_evidence VARCHAR(64), created_at TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE chat_conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(36))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER, "
            "role VARCHAR(16), content TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE pro_applications (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(36), "
            "username VARCHAR(64), status VARCHAR(16), created_at TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE pro_redeem_codes (id INTEGER PRIMARY KEY AUTOINCREMENT, code VARCHAR(64), "
            "channel VARCHAR(32), days INTEGER, status VARCHAR(16), redeemed_by_user_id VARCHAR(36), "
            "redeemed_at TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE agent_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(36), "
            "agent_name VARCHAR(64), status VARCHAR(32), trigger_source VARCHAR(16), "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        for fn in MIGS:
            fn(conn)
        conn.exec_driver_sql(
            "INSERT INTO users VALUES ('u1','alice','x','member',1,1), ('u2','bob','x','pro',1,1)"
        )
    try:
        yield e
    finally:
        e.dispose()


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# ── ① 迁移 ────────────────────────────────────────────────────────────────
def test_migrations_create_tables_and_rerun(eng):
    with eng.connect() as conn:
        names = {r[0] for r in conn.execute(sa.text(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ))}
    assert set(TABLES) <= names
    # 重跑不抛、不重复建
    with eng.begin() as conn:
        for fn in MIGS:
            fn(conn)
    with eng.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM growth_visit")).scalar() == 0


def test_migrations_continuous_with_full_set():
    from src.web.migrations import MIGRATIONS

    versions = [m.version for m in MIGRATIONS]
    assert versions == list(range(101, max(versions) + 1))
    assert {275, 276, 277, 278, 279, 280, 281} <= set(versions)


# ── ②③ 访问与自愿绑定 ────────────────────────────────────────────────────
def test_first_touch_channel_not_overwritten(eng):
    first = cf.record_visit(eng, anon_id="anon-abcdef12", channel="wechat")
    second = cf.record_visit(eng, anon_id="anon-abcdef12", channel="search")
    assert first["channel"] == "wechat"
    assert second["channel"] == "wechat"      # 第一触点保持
    assert second["last_channel"] == "search"  # 最近触点另存
    assert second["visit_count"] == 2


def test_bind_is_voluntary_and_exclusive(eng):
    cf.record_visit(eng, anon_id="anon-bind001", channel="wechat")
    ok = cf.bind_account(eng, user_id="u1", anon_id="anon-bind001")
    assert ok["ok"] and ok["bound"]
    # 幂等：同一账号重复绑定不报错
    assert cf.bind_account(eng, user_id="u1", anon_id="anon-bind001")["ok"]
    # 另一账号不能抢绑
    denied = cf.bind_account(eng, user_id="u2", anon_id="anon-bind001")
    assert denied["ok"] is False and denied["reason"] == "already_bound_other"
    with eng.connect() as conn:
        assert conn.execute(sa.text(
            "SELECT user_id FROM growth_visit WHERE anon_id='anon-bind001'"
        )).scalar() == "u1"


# ── ④ 事件白名单与隐私 ───────────────────────────────────────────────────
def test_client_events_are_whitelisted_and_scrubbed(eng):
    cf.record_visit(eng, anon_id="anon-evt0001", channel="direct")
    out = cf.record_events(eng, anon_id="anon-evt0001", events=[
        {"event": "redeem", "feature": "pro"},            # 服务端事实，客户端不能报
        {"event": "exposure", "feature": "chart", "props": {"lag_s": 30, "token": "SECRET"}},
    ])
    assert out["accepted"] == 1
    with eng.connect() as conn:
        rows = conn.execute(sa.text("SELECT event, props_json FROM funnel_event")).all()
    assert [r[0] for r in rows] == ["exposure"]
    assert "SECRET" not in rows[0][1] and "lag_s" in rows[0][1]
    # 同一天重复上报同一事件 → 去重
    again = cf.record_events(eng, anon_id="anon-evt0001", events=[
        {"event": "exposure", "feature": "chart"},
    ])
    assert again["accepted"] == 0


def test_server_flow_event_requires_known_user(eng):
    assert cf.record_flow_event(eng, event="redeem", user_id="", dedupe_key="k1") is False
    assert cf.record_flow_event(eng, event="redeem", user_id="u1", dedupe_key="k2") is True
    # 重复键幂等
    assert cf.record_flow_event(eng, event="redeem", user_id="u1", dedupe_key="k2") is False


# ── ⑤⑥⑦ refresh / KPI ───────────────────────────────────────────────────
def _seed_usage(eng, now):
    with eng.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO llm_usage (scene, model_name, prompt_tokens, completion_tokens, "
            "latency_ms, user_id, task, reason, created_at) VALUES "
            "('chat','deepseek-v4.1-flash',1000,500,10,'u1','chat_route','initial',:ts),"
            "('chat','mystery-model',2000,800,10,'u2','chat_tool_turn','tool_turn',:ts)"
        ), {"ts": _iso(now)})
        conn.execute(sa.text(
            "INSERT INTO skill_usage (api_key_id, skill_name, status_code, duration_ms, "
            "input_tokens, output_tokens, channel, user_id, data_status, data_status_evidence, "
            "created_at) VALUES "
            "(7,'quote',200,5,100,10,'api',NULL,'ok','ev1',:ts),"
            "(7,'quote',429,5,0,0,'api',NULL,'no_data',NULL,:ts)"
        ), {"ts": _iso(now)})
        conn.execute(sa.text(
            "INSERT INTO model_price (model_pattern, input_per_mtok, output_per_mtok, currency, "
            "is_active) VALUES ('deepseek*', 1.0, 2.0, 'CNY', 1)"
        ))


def test_refresh_marks_unpriced_and_splits_key_from_person(eng):
    now = db_now_naive()
    _seed_usage(eng, now)
    out = cf.refresh(eng, days=7)
    assert out["ok"] is True
    f = cf.funnel(eng, days=7)
    # 未绑定密钥的调用不进人数
    assert f["unbound_key_calls"] == 2
    assert all(s["persons"] == 0 for s in f["stages"])
    cost = cf.cost_breakdown(eng, days=7)
    assert cost["totals"]["calls"] == 4
    assert cost["totals"]["unpriced_calls"] == 3  # mystery + 两次 skill（无定价）
    assert cost["totals"]["cost_cny"] == pytest.approx(0.002, abs=1e-9)
    kpis = {k["code"]: k for k in cf.kpis(eng, days=7)}
    # 没有任何首次有效人数 → 单位成本 insufficient，不是 0
    assert kpis["unit_effective_cost"]["status"] == "insufficient"
    # 无 agent_runs 计划任务 → no_data
    assert kpis["on_time"]["status"] == "no_data"
    # 样本不足的 KPI 不出数字
    assert kpis["oos_increment"]["value"] is None
    assert kpis["behavior_improvement"]["value"] is None


def test_refresh_is_idempotent(eng):
    now = db_now_naive()
    _seed_usage(eng, now)
    cf.refresh(eng, days=7)
    first = cf.cost_breakdown(eng, days=7)["totals"]
    events_first = cf.funnel(eng, days=7)
    cf.refresh(eng, days=7)
    second = cf.cost_breakdown(eng, days=7)["totals"]
    events_second = cf.funnel(eng, days=7)
    assert first == second
    assert events_first["stages"] == events_second["stages"]


def test_derived_first_effective_from_chat_and_api(eng):
    now = db_now_naive()
    with eng.begin() as conn:
        conn.execute(sa.text("INSERT INTO chat_conversations (user_id) VALUES ('u1')"))
        conn.execute(sa.text(
            "INSERT INTO chat_messages (conversation_id, role, content, created_at) "
            "VALUES (1,'assistant','ok',:ts)"
        ), {"ts": _iso(now)})
        conn.execute(sa.text(
            "INSERT INTO skill_usage (api_key_id, skill_name, status_code, duration_ms, "
            "input_tokens, output_tokens, channel, user_id, data_status, data_status_evidence, "
            "created_at) VALUES (9,'quote',200,5,1,1,'api','u2','ok','ev',:ts)"
        ), {"ts": _iso(now)})
    cf.refresh(eng, days=7)
    f = cf.funnel(eng, days=7)
    stage = {s["event"]: s for s in f["stages"]}
    assert stage["first_effective"]["persons"] == 2
    assert f["overall_rate"] is not None


def test_plan_economics_never_infers_revenue(eng):
    with eng.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO plan_catalog (plan_code, name, tier, period_days, price_cny, active) "
            "VALUES ('pro_month','Pro 月卡','pro',30,NULL,1)"
        ))
    plans = cf.plan_economics(eng, days=30)["plans"]
    assert plans[0]["price_cny"] is None
    assert plans[0]["revenue_cny"] is None
    assert plans[0]["revenue_status"] == "unknown"
    assert plans[0]["margin_status"] == "unknown"


def test_experiment_assignment_is_deterministic(eng):
    a = cf.assign_experiment(eng, person_key="anon:xyz12345")
    b = cf.assign_experiment(eng, person_key="anon:xyz12345")
    assert a["variant"] == b["variant"] in ("exposed", "control")
    with eng.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM intent_value_assignment")).scalar() == 1


# ── ⑧⑨ API 权限与身份 ──────────────────────────────────────────────────
@pytest.fixture()
def client(eng, monkeypatch):
    monkeypatch.setattr("src.web.api.commercial.get_write_engine", lambda: eng)
    monkeypatch.setattr("src.web.api.commercial.get_read_engine", lambda: eng)
    c = TestClient(app)
    try:
        yield c, eng
    finally:
        app.dependency_overrides.clear()


def _body(r):
    payload = r.json()
    data = payload.get("data")
    return data if data is not None else payload


def test_anonymous_can_send_events_but_not_bind(client):
    c, _eng = client
    r = c.post("/api/telemetry/visit", json={"anon_id": "anon-api0001", "channel": "wechat"})
    assert r.status_code == 200
    assert _body(r)["channel"] == "wechat"
    r2 = c.post("/api/telemetry/events", json={
        "anon_id": "anon-api0001",
        "events": [{"event": "exposure", "feature": "chart"}],
    })
    assert r2.status_code == 200
    assert _body(r2)["accepted"] == 1
    # 未登录绑定 → 拒绝（401 未认证 / 403 CSRF 双提交，取其一）
    assert c.post("/api/telemetry/bind", json={"anon_id": "anon-api0001"}).status_code in (401, 403)


def test_server_ignores_client_claimed_identity(client, monkeypatch):
    """登录态由服务端解析：客户端多塞 user_id 字段不会成为归属。"""
    c, eng = client
    from src.web.api import commercial as api_mod

    monkeypatch.setattr(api_mod, "_optional_user", lambda _req, _db: SimpleNamespace(
        id="u1", username="alice", role="member"
    ))
    c.post("/api/telemetry/visit", json={"anon_id": "anon-api0002"})
    r = c.post("/api/telemetry/events", json={
        "anon_id": "anon-api0002",
        "user_id": "u2",  # 多余字段被 FastAPI 丢弃
        "events": [{"event": "first_effective", "feature": "chat"}],
    })
    assert r.status_code == 200
    with eng.connect() as conn:
        row = conn.execute(sa.text(
            "SELECT user_id, person_kind FROM funnel_event WHERE event='first_effective'"
        )).first()
    assert row[0] == "u1" and row[1] == "user"


def test_member_and_anon_denied_admin_dashboard(client):
    c, _eng = client
    assert c.get("/api/admin/commercial/overview").status_code in (401, 403)
    # 中间件层同一判定：member 无权 manage_settings / owner 可以
    from src.web.app import admin_prefix_denied

    assert admin_prefix_denied("GET", "/api/admin/commercial/overview", set()) is True
    assert admin_prefix_denied("GET", "/api/admin/commercial/overview", {"manage_settings"}) is False


def test_owner_can_read_dashboard(client):
    c, _eng = client
    owner = SimpleNamespace(id="u0", username="owner", role="owner", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[require_owner] = lambda: owner
    try:
        r = c.get("/api/admin/commercial/overview?days=7&surface=all")
        assert r.status_code == 200
        body = _body(r)
        assert len(body["kpis"]) == 8
        assert {k["code"] for k in body["kpis"]} == {
            "evidence_completeness", "on_time", "verifiable", "staleness_delay",
            "oos_increment", "behavior_improvement", "retention", "unit_effective_cost",
        }
    finally:
        app.dependency_overrides.clear()


def test_bind_rejects_other_users_device(client):
    c, eng = client
    cf.record_visit(eng, anon_id="anon-api0003")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="u1", username="alice", role="member"
    )
    H = {"Authorization": "Bearer test-token"}
    try:
        assert c.post("/api/telemetry/bind", json={"anon_id": "anon-api0003"}, headers=H).status_code == 200
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id="u2", username="bob", role="pro"
        )
        r = c.post("/api/telemetry/bind", json={"anon_id": "anon-api0003"}, headers=H)
        assert r.status_code == 409
    finally:
        app.dependency_overrides.clear()
