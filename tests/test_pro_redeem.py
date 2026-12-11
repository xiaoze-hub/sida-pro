"""Pro 兑换码闭环（2026-12-11）。

渠道事实：支付宝/WorkBuddy 只卖代码、不内嵌联系方式、也开不了站内权限。
所以必须：生成码（owner）→ 用户兑换 → role/key 升 pro 且带到期时间 → 到期由既有降级任务收口。

钉住：
- 一码一用（第二次兑换 400）；
- 未知码 404，空/畸形 400；
- 兑换后 user.role=pro、active key tier=pro、expires_at=现在+days；
- 续费叠加（已有未到期时从最晚到期时间往后加，不吞剩余）；
- 管理员可按用户名人工开通（售后兜底）。
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.core import pro_redeem
from src.core.timezone import db_now_naive
from src.db.models import SkillApiKey, User
from src.web.api import auth, pro_billing
from src.web.database import Base, get_db


@pytest.fixture()
def env():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    db = Session()
    owner = User(id=str(uuid.uuid4()), username="boss", password_hash="x", role="owner", is_active=True)
    member = User(id=str(uuid.uuid4()), username="alice", password_hash="x", role="member", is_active=True)
    db.add_all([owner, member])
    db.commit()
    owner_id, member_id = owner.id, member.id
    key = SkillApiKey(
        key_hash="h" + uuid.uuid4().hex,
        key_prefix="sk_test",
        owner_label="alice",
        user_id=member_id,
        tier="free",
        status="active",
        daily_limit=100,
    )
    db.add(key)
    db.commit()
    key_id = key.id
    db.close()

    app = FastAPI()
    app.include_router(pro_billing.router, prefix="/api")

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db

    def _current_user():
        s = Session()
        try:
            return s.query(User).filter(User.id == member_id).first()
        finally:
            s.close()

    def _require_owner():
        s = Session()
        try:
            return s.query(User).filter(User.id == owner_id).first()
        finally:
            s.close()

    app.dependency_overrides[auth.get_current_user] = _current_user
    app.dependency_overrides[auth.require_owner] = _require_owner

    return {
        "client": TestClient(app),
        "Session": Session,
        "member_id": member_id,
        "owner_id": owner_id,
        "key_id": key_id,
    }


def test_owner_creates_codes_and_member_redeems(env):
    c = env["client"]
    r = c.post("/api/pro/admin/redeem-codes", json={"count": 2, "days": 30, "channel": "alipay"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2 and len(body["codes"]) == 2
    assert all(code.startswith("SIDA-") for code in body["codes"])

    code = body["codes"][0]
    r2 = c.post("/api/pro/redeem", json={"code": code.lower()})  # 大小写不敏感
    assert r2.status_code == 200, r2.text
    out = r2.json()
    assert out["ok"] and out["days"] == 30 and out["keys_upgraded"] == 1

    s = env["Session"]()
    try:
        user = s.query(User).filter(User.id == env["member_id"]).first()
        key = s.query(SkillApiKey).filter(SkillApiKey.id == env["key_id"]).first()
        assert user.role == "pro"
        assert key.tier == "pro" and key.daily_limit >= 1000
        assert key.expires_at is not None
        assert key.expires_at > db_now_naive() + timedelta(days=29)
        row = s.query(pro_redeem.ProRedeemCode).filter(pro_redeem.ProRedeemCode.code == code).first()
        assert row.status == "used" and row.redeemed_username == "alice"
    finally:
        s.close()

    # 一码一用
    r3 = c.post("/api/pro/redeem", json={"code": code})
    assert r3.status_code == 400 and "已被使用" in r3.text


def test_unknown_and_malformed_codes(env):
    c = env["client"]
    assert c.post("/api/pro/redeem", json={"code": "SIDA-AAAAA-BBBBB"}).status_code == 404
    assert c.post("/api/pro/redeem", json={"code": "x"}).status_code == 400


def test_renewal_stacks_on_existing_expiry(env):
    c = env["client"]
    codes = c.post("/api/pro/admin/redeem-codes", json={"count": 2, "days": 10}).json()["codes"]
    assert c.post("/api/pro/redeem", json={"code": codes[0]}).status_code == 200
    first = c.post("/api/pro/redeem", json={"code": codes[1]}).json()  # 第二次是叠加
    assert first["ok"]
    s = env["Session"]()
    try:
        key = s.query(SkillApiKey).filter(SkillApiKey.id == env["key_id"]).first()
        # 两次各 10 天 → 到期 ≈ 20 天后(不是被重置成 10 天)
        assert key.expires_at > db_now_naive() + timedelta(days=19)
    finally:
        s.close()


def test_admin_grant_by_username(env):
    c = env["client"]
    r = c.post("/api/pro/admin/grant", json={"username": "alice", "days": 90, "note": "售后补偿"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ok"] and out["keys_upgraded"] == 1 and out["days"] == 90
    assert c.post("/api/pro/admin/grant", json={"username": "ghost"}).status_code == 404


def test_code_list_shows_status(env):
    c = env["client"]
    codes = c.post("/api/pro/admin/redeem-codes", json={"count": 1, "days": 30}).json()["codes"]
    c.post("/api/pro/redeem", json={"code": codes[0]})
    r = c.get("/api/pro/admin/redeem-codes?status=used")
    assert r.status_code == 200
    body = r.json()
    assert body["summary"]["used"] == 1
    assert any(item["code"] == codes[0] for item in body["items"])


def test_void_unused_code_but_not_used(env):
    """后台作废：未使用可作废；已使用的拒绝（否则等于"付了钱没记录"）。"""
    c = env["client"]
    codes = c.post("/api/pro/admin/redeem-codes", json={"count": 2, "days": 30}).json()["codes"]
    listed = c.get("/api/pro/admin/redeem-codes").json()["items"]
    by_code = {item["code"]: item for item in listed}

    r = c.post(f"/api/pro/admin/redeem-codes/{by_code[codes[0]]['id']}/void")
    assert r.status_code == 200 and r.json()["status"] == "void"

    # 作废的码不能兑换
    assert c.post("/api/pro/redeem", json={"code": codes[0]}).status_code == 400

    # 已使用的拒绝作废
    assert c.post("/api/pro/redeem", json={"code": codes[1]}).status_code == 200
    r2 = c.post(f"/api/pro/admin/redeem-codes/{by_code[codes[1]]['id']}/void")
    assert r2.status_code == 400

    # 不存在的码 404
    assert c.post("/api/pro/admin/redeem-codes/999999/void").status_code == 404
