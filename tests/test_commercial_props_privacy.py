# -*- coding: utf-8 -*-
"""主线复核补钉（不进 P4a 分支）：只钉「数不能说谎 + 不落个人身份」。"""
from __future__ import annotations

import json

from src.core import commercial_funnel as cf
from tests.test_commercial_funnel import eng  # noqa: F401  复用建表夹具


def test_clean_props_drops_raw_ip_and_ua():
    raw = cf._clean_props({
        "ip": "203.0.113.9", "client_ip": "203.0.113.9", "user_agent": "Mozilla/5.0",
        "remote_addr": "203.0.113.9", "utm_source": "wx", "page": "/pro", "n": 3,
    })
    for leaked in ("203.0.113.9", "Mozilla"):
        assert leaked not in raw, f"个人身份被落库: {raw}"
    kept = json.loads(raw)
    assert kept.get("utm_source") == "wx" and kept.get("n") == 3


def test_empty_warehouse_yields_unknown_not_zero(eng):
    for row in cf.kpis(eng, days=30):
        assert row["value"] is None, f'{row["code"]} 无数据却给出 {row["value"]}'
        assert row["status"] in ("insufficient", "no_data", "unknown"), row


def test_plan_economics_never_invents_revenue(eng):
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO plan_catalog (plan_code, name, tier, period_days, price_cny, active) "
            "VALUES ('pro','Pro','member',30,99,1)"
        )
    out = cf.plan_economics(eng, days=30)
    rows = [p for p in out["plans"] if p["plan_code"] == "pro"]
    assert rows, out
    p = rows[0]
    assert p["revenue_cny"] is None and p["revenue_status"] == "unknown", p
    assert p["margin_status"] == "unknown", p


def test_unpriced_calls_make_cost_unknown_not_zero(eng):
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO llm_usage(scene,model_name,prompt_tokens,completion_tokens) "
            "VALUES ('chat','model-without-price',1000,500)"
        )
    cf.refresh(eng, days=30)
    out = cf.cost_breakdown(eng, days=30)
    tot = out["totals"]
    assert tot["cost_cny"] is None, tot
    assert tot["unpriced_calls"] > 0, tot
    assert tot["unpriced_ratio"] is None or tot["unpriced_ratio"] > 0, tot


def test_pii_inside_normal_key_is_also_dropped():
    """键名正常（params/note）但值里带 IP/邮箱/手机号，也不得落库。"""
    raw = cf._clean_props({
        "params": "from=203.0.113.9&x=1", "note": "联系 a@b.com 或 13800138000",
        "page": "/pro", "ok": "fine",
    })
    for leaked in ("203.0.113.9", "a@b.com", "13800138000"):
        assert leaked not in raw, f"值级 PII 未脱敏: {raw}"
    kept = json.loads(raw)
    assert kept.get("page") == "/pro" and kept.get("ok") == "fine"
