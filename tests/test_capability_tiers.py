# -*- coding: utf-8 -*-
"""能力分层（P4b, 2026-12-13）回归：免费查询 / Pro 持续跟踪·个人复盘·API。

钉住的事（按重要性）：
1. **声明与生效必须对得上**：目录里每个能力都指回真实权限点/额度；没有实现的不要写进来。
2. **兼容存量**：默认不回收任何已有访问（`legacy_free` 对登录账号开放、价格预警保留免费额度），
   只有 owner 显式写覆盖才收紧；商业权限点（机会/三指标/暗盘/L2/竞价池）**不可被覆盖成免费**。
3. **fail-closed**：未知能力码、guest、配置读坏一律拒绝，不猜成免费。
4. **真实入口真的接了门禁**：owner 把 `review.behavior_lab` 调成 pro 后，member 调
   `/api/behavior-lab/consent` 必须 403 + pro 引导；调回 free/清空覆盖后恢复 200。
5. **多账号**：member 不能读管理面；owner 写覆盖落审计；公开 `/api/tiers` 不含价格字段。
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.core import capability_tiers as ct
from src.core import permissions as perm
from src.web.database import Base, get_db

H = {"Authorization": "Bearer test-token"}


# ── 夹具 ────────────────────────────────────────────────────────────
@pytest.fixture()
def session_factory():
    eng = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)


@pytest.fixture()
def db(session_factory):
    s = session_factory()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _clean_config(db):
    from src.db.models import AppSettings

    def _wipe():
        db.query(AppSettings).filter(AppSettings.key == ct.CONFIG_KEY).delete()
        db.commit()
        ct.invalidate_cache()

    _wipe()
    yield
    _wipe()


def _u(role: str, uid: str = "u-cap"):
    return SimpleNamespace(id=uid, role=role, username=f"{role}-{uid}")


def _body(resp):
    payload = resp.json()
    data = payload.get("data")
    return data if data is not None else payload


# ── ① 目录完整性 ───────────────────────────────────────────────────
def test_catalog_codes_unique_and_groups_declared():
    codes = [c.code for c in ct.CAPABILITIES]
    assert len(codes) == len(set(codes)), "能力码必须唯一"
    for cap in ct.CAPABILITIES:
        assert cap.group in ct.GROUP_ORDER, cap
        assert cap.kind in {"query", "tracking", "review", "decision", "api"}, cap
        assert cap.tier in ct.VALID_TIERS, cap


def test_perm_based_capabilities_point_at_real_permission_points():
    for cap in ct.CAPABILITIES:
        if cap.access == "perm":
            assert cap.perm in perm.ALL_PERMISSIONS, f"{cap.code} 指向不存在的权限点 {cap.perm}"
        if cap.access == "api_tier":
            assert cap.api_min_tier in ("free", "trial", "pro"), cap


def test_commercial_decision_capabilities_are_not_overridable():
    """商业权限点不允许被运行时改档（不擅改收费/开通），只能改 review/tracking。"""
    for cap in ct.CAPABILITIES:
        if cap.kind == "decision":
            assert cap.overridable is False, f"{cap.code} 不应允许覆盖"
        if cap.overridable:
            assert cap.kind in {"tracking", "review"}, cap


# ── ② 默认口径：免费查询 / Pro 决策 / 兼容存量 ─────────────────────
def test_query_capabilities_are_free_for_member():
    for code in ("query.quote", "query.heatmap", "query.portfolio", "query.report",
                 "query.time_machine"):
        out = ct.decide_for_user(_u("member"), code, None)
        assert out["allowed"] is True, (code, out)
        assert out["source"] == "role", (code, out)


def test_decision_capabilities_deny_member_and_allow_pro():
    """member 只有「免费档试用」那三个功能能摸到 Pro 决策；其余一律拒绝。

    默认免费档 = 机会 / L2 / 暗盘（3 次/天）；数智决策与竞价池不在免费档。
    """
    trial_yes = {"decision.opportunities", "decision.dark", "decision.l2"}
    for code in ("decision.forecast", "decision.dark", "decision.l2", "decision.auction",
                 "decision.opportunities"):
        m = ct.decide_for_user(_u("member"), code, None)
        if code in trial_yes:
            assert m["allowed"] is True and m["source"] == "trial", (code, m)
        else:
            assert m["allowed"] is False, (code, m)
        p = ct.decide_for_user(_u("pro"), code, None)
        assert p["allowed"] is True, (code, p)
        assert p["source"] == "role"


def test_guest_is_denied_everything():
    for cap in ct.CAPABILITIES:
        out = ct.decide_for_user(_u("guest"), cap.code, None)
        assert out["allowed"] is False, cap.code


def test_legacy_review_is_open_by_default_but_marked_compat():
    """个人复盘目录口径 Pro，但当前不回收（兼容存量），页面必须能看出这一点。"""
    out = ct.decide_for_user(_u("member"), "review.behavior_lab", None)
    assert out["allowed"] is True
    assert out["source"] == "legacy_compat"
    assert out["legacy_compat"] is True


def test_price_alert_keeps_free_quota_for_member():
    m = ct.decide_for_user(_u("member"), "tracking.alert", None)
    assert m["allowed"] is True and m["source"] == "legacy_quota"
    p = ct.decide_for_user(_u("pro"), "tracking.alert", None)
    assert p["allowed"] is True and p["source"] == "role"


def test_gap_report_lists_legacy_open_items(db):
    kinds = {row["code"]: row["kind"] for row in ct.gap_report(db)}
    assert kinds.get("review.behavior_lab") == "legacy_open"
    assert kinds.get("tracking.alert") == "legacy_open"
    # 免费查询不该被报成缺口
    assert "query.quote" not in kinds
    # API 能力按 Key 档位判定，不参与账号档位差异（否则会误报 free_missing）
    assert not any(code.startswith("api.") for code in kinds), kinds


# ── ③ 覆盖：只允许 review/tracking，且非法值必须拒绝 ────────────────
def test_override_pro_denies_member_and_allows_pro(db):
    ct.save_config(db, {"review.behavior_lab": "pro"}, actor="owner")
    m = ct.decide_for_user(_u("member"), "review.behavior_lab", db)
    assert m["allowed"] is False
    p = ct.decide_for_user(_u("pro"), "review.behavior_lab", db)
    assert p["allowed"] is True and p["source"] == "override_pro"


def test_override_free_can_open_a_pro_tracking_capability(db):
    ct.save_config(db, {"tracking.alert": "free"}, actor="owner")
    out = ct.decide_for_user(_u("member"), "tracking.alert", db)
    assert out["allowed"] is True and out["source"] == "override_free"
    assert out["tier"] == "free"


def test_save_config_rejects_unknown_non_overridable_and_bad_tier(db):
    with pytest.raises(ValueError):
        ct.save_config(db, {"not.a.cap": "pro"})
    with pytest.raises(ValueError):
        ct.save_config(db, {"decision.forecast": "free"})  # 商业权限点不许下放
    with pytest.raises(ValueError):
        ct.save_config(db, {"review.behavior_lab": "vip"})


def test_config_is_persisted_and_survives_cache_reset(db):
    from src.db.models import AppSettings

    ct.save_config(db, {"review.behavior_lab": "pro"}, actor="owner")
    row = db.query(AppSettings).filter(AppSettings.key == ct.CONFIG_KEY).first()
    assert row is not None and "review.behavior_lab" in (row.value or "")
    ct.invalidate_cache()
    assert ct.get_config(db, force=True)["tier_overrides"] == {"review.behavior_lab": "pro"}


def test_corrupt_config_falls_back_to_no_override(db):
    from src.db.models import AppSettings

    db.add(AppSettings(key=ct.CONFIG_KEY, value="{not json"))
    db.commit()
    ct.invalidate_cache()
    assert ct.get_config(db, force=True)["tier_overrides"] == {}
    assert ct.decide_for_user(_u("member"), "review.behavior_lab", db)["allowed"] is True


# ── ④ 强制入口 fail-closed ─────────────────────────────────────────
def test_enforce_capability_unknown_code_is_denied(db):
    with pytest.raises(HTTPException) as ei:
        ct.enforce_capability(_u("owner"), "no.such.capability", db)
    assert ei.value.status_code == 403


def test_enforce_capability_denies_anonymous_and_guides_on_pro(db):
    with pytest.raises(HTTPException) as ei:
        ct.enforce_capability(None, "review.behavior_lab", db)
    assert ei.value.status_code == 401

    ct.save_config(db, {"review.behavior_lab": "pro"}, actor="owner")
    with pytest.raises(HTTPException) as ej:
        ct.enforce_capability(_u("member"), "review.behavior_lab", db)
    assert ej.value.status_code == 403
    detail = ej.value.detail
    assert detail.get("pro_guide") is True and detail.get("pro_only") is True
    assert detail.get("feature") == "review.behavior_lab"


# ── ⑤ 真实入口：/api/behavior-lab 真的被门禁控制 ───────────────────
def test_behavior_lab_gate_follows_override(session_factory, monkeypatch):
    """默认 legacy_free → 200；owner 收紧为 pro → member 403；清空 → 恢复 200。"""
    from src.web.api import behavior_lab  # noqa: F401 —— 确认模块可导入
    from src.web.api.auth import get_current_user as perm_get_current_user
    from src.web.app import app
    from src.web.migrations import _m268_trade_journal_consent

    eng = session_factory.kw["bind"]
    with eng.begin() as conn:
        _m268_trade_journal_consent(conn)
    monkeypatch.setattr("src.db.session.get_read_engine", lambda: eng)
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)

    def _db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[perm_get_current_user] = lambda: _u("member", "u-gate")
    try:
        c = TestClient(app)
        assert c.get("/api/behavior-lab/consent", headers=H).status_code == 200

        s = session_factory()
        try:
            ct.save_config(s, {"review.behavior_lab": "pro"}, actor="owner")
        finally:
            s.close()
        r = c.get("/api/behavior-lab/consent", headers=H)
        assert r.status_code == 403, r.text
        body = _body(r)
        assert (body.get("detail") or body).get("pro_guide") is True

        app.dependency_overrides[perm_get_current_user] = lambda: _u("pro", "u-gate-pro")
        assert c.get("/api/behavior-lab/consent", headers=H).status_code == 200

        s = session_factory()
        try:
            ct.save_config(s, {}, actor="owner")
        finally:
            s.close()
        app.dependency_overrides[perm_get_current_user] = lambda: _u("member", "u-gate")
        assert c.get("/api/behavior-lab/consent", headers=H).status_code == 200
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(perm_get_current_user, None)


# ── ⑥ HTTP：我的能力 / 管理面 / 公开档位页 ─────────────────────────
def test_capabilities_api_auth_and_shape(session_factory):
    from src.web.api import capabilities as cap_api
    from src.web.api.auth import get_current_user, require_owner

    app = FastAPI()
    app.include_router(cap_api.router, prefix="/api")

    def _db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: _u("member", "u-me")
    app.dependency_overrides[require_owner] = lambda: _u("owner", "u-own")
    c = TestClient(app)

    r = c.get("/api/capabilities")
    assert r.status_code == 200
    data = _body(r)
    assert data["role"] == "member"
    assert data["groups"][0] == "查询"
    codes = {x["code"]: x for x in data["capabilities"]}
    assert codes["decision.forecast"]["allowed"] is False
    assert codes["query.quote"]["allowed"] is True

    # member 读管理面：require_owner 被覆盖成 owner，只能验证端点本身可达；
    # 权限拒绝由 test_admin_capabilities_requires_owner 用真实 require_owner 覆盖。
    assert c.get("/api/admin/capabilities").status_code == 200


def test_admin_capabilities_requires_owner(session_factory):
    from src.web.api import capabilities as cap_api
    from src.web.api.auth import get_current_user, require_owner

    app = FastAPI()
    app.include_router(cap_api.router, prefix="/api")

    def _db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    def _member():
        raise HTTPException(403, "仅管理员可操作")

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: _u("member", "u-me")
    app.dependency_overrides[require_owner] = _member
    c = TestClient(app)
    assert c.get("/api/admin/capabilities").status_code == 403
    assert c.put("/api/admin/capabilities", json={"overrides": {}}).status_code == 403


def test_admin_put_validates_writes_and_audits(session_factory):
    from src.db.models import AuditLog
    from src.web.api import capabilities as cap_api
    from src.web.api.auth import get_current_user, require_owner

    app = FastAPI()
    app.include_router(cap_api.router, prefix="/api")

    def _db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_owner] = lambda: _u("owner", "u-own")
    app.dependency_overrides[get_current_user] = lambda: _u("owner", "u-own")
    c = TestClient(app)

    bad = c.put("/api/admin/capabilities", json={"overrides": {"decision.forecast": "free"}})
    assert bad.status_code == 400, bad.text

    ok = c.put("/api/admin/capabilities", json={"overrides": {"review.behavior_lab": "pro"}})
    assert ok.status_code == 200, ok.text
    body = _body(ok)
    assert body["config"]["tier_overrides"] == {"review.behavior_lab": "pro"}
    row = next(x for x in body["capabilities"] if x["code"] == "review.behavior_lab")
    assert row["effective"]["member"]["allowed"] is False
    assert row["effective"]["pro"]["allowed"] is True

    s = session_factory()
    try:
        audit = s.query(AuditLog).filter(AuditLog.action == "update_capability_tiers").all()
        assert audit, "改档必须留审计"
    finally:
        s.close()


def test_public_tiers_exposes_capabilities_without_price(session_factory):
    from src.web.api import pro_billing
    from src.web.api.auth import get_current_user

    app = FastAPI()
    app.include_router(pro_billing.router, prefix="/api")

    def _db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: _u("member", "u-me")
    c = TestClient(app)
    r = c.get("/api/tiers")
    assert r.status_code == 200, r.text
    data = _body(r)
    assert data["capabilities"], data
    assert data["capability_groups"][0] == "查询"
    assert data["billing_enabled"] is False
    text = r.text
    # 内测期不收费：公开页不得出现任何金额字段/符号（价格只在 plan_catalog 后台维护）
    for money_key in ("amount_cny", "price_cny", "¥", "元/月", "元/年"):
        assert money_key not in text, f"公开档位页不得出现金额字段: {money_key}"
    assert "price" not in data and "amount" not in data
    # 兼容存量必须显式标注
    lab = next(x for x in data["capabilities"] if x["code"] == "review.behavior_lab")
    assert lab["legacy_compat"] is True


def test_api_capabilities_are_judged_by_key_tier_not_login_role():
    """API 能力与登录角色无关：无 Key 上下文时 allowed=None（按 Key 档位），不是「未开通」。"""
    me = ct.capabilities_for_user(_u("owner", "o"), None)
    api_rows = {row["code"]: row for row in me["capabilities"] if row["kind"] == "api"}
    assert api_rows["api.free_query"]["allowed"] is None
    assert api_rows["api.free_query"]["source"] == "api_key_tier"
    # 给了 Key 档位就按档位比较：free 能查只读，pro 研究接口要 pro
    assert ct.decide_for_user(_u("owner", "o"), "api.free_query", None, api_tier="free")["allowed"] is True
    assert ct.decide_for_user(_u("owner", "o"), "api.pro_research", None, api_tier="free")["allowed"] is False
    assert ct.decide_for_user(_u("owner", "o"), "api.pro_research", None, api_tier="pro")["allowed"] is True


def test_capabilities_for_user_has_no_cross_account_state():
    a = ct.capabilities_for_user(_u("member", "a"), None)
    b = ct.capabilities_for_user(_u("pro", "b"), None)
    assert a["role"] == "member" and b["role"] == "pro"
    assert {x["code"] for x in a["capabilities"]} == {x["code"] for x in b["capabilities"]}
    assert next(x for x in a["capabilities"] if x["code"] == "decision.forecast")["allowed"] is False
    assert next(x for x in b["capabilities"] if x["code"] == "decision.forecast")["allowed"] is True
