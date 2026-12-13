# -*- coding: utf-8 -*-
"""P4b 能力分层：主线独立反例（2026-12-13 终验）。

只钉三件"最容易做成假门禁"的事：
1. **门禁是整条路由的，不是某一个端点**——owner 收紧 `review.behavior_lab` 后，
   `/api/behavior-lab` 下每一个读端点都必须 403，而不是只有一个 consent 挡了。
2. **配置层不能被用来打开商业权限点**——直接往 AppSettings 写脏 JSON
   （把 `decision.dark` 写成 free）也必须无效，因为这是绕过 API 的路径。
3. **收紧一个能力不能顺手收紧别的**——behavior_lab 收紧后，查询类与价格预警
   （legacy_quota）必须照旧，兼容存量不是口号。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.core import capability_tiers as ct
from src.web.database import Base, get_db

H = {"Authorization": "Bearer test-token"}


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


def _u(role: str, uid: str = "u-review"):
    return SimpleNamespace(id=uid, role=role, username=f"{role}-{uid}")


def test_every_behavior_lab_read_route_is_gated(session_factory, monkeypatch):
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
    app.dependency_overrides[perm_get_current_user] = lambda: _u("member")
    paths = [
        "/api/behavior-lab/consent",
        "/api/behavior-lab/imports",
        "/api/behavior-lab/plans",
        "/api/behavior-lab/latest",
    ]
    try:
        c = TestClient(app)
        # 默认兼容存量：四个读端点都不许是 401/403
        for p in paths:
            assert c.get(p, headers=H).status_code not in (401, 403), p

        s = session_factory()
        try:
            ct.save_config(s, {"review.behavior_lab": "pro"}, actor="owner")
        finally:
            s.close()

        for p in paths:
            r = c.get(p, headers=H)
            assert r.status_code == 403, f"{p} 没被门禁挡住: {r.status_code} {r.text[:120]}"
            payload = r.json().get("detail") or r.json()
            assert payload.get("pro_guide") is True, p

        app.dependency_overrides[perm_get_current_user] = lambda: _u("pro", "u-pro")
        for p in paths:
            assert c.get(p, headers=H).status_code not in (401, 403), p
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(perm_get_current_user, None)


def test_raw_config_cannot_open_commercial_capability(db):
    from src.db.models import AppSettings

    # 绕过 PUT 接口，直接写库：合法的 review 覆盖必须生效，商业权限点必须被忽略
    db.add(AppSettings(
        key=ct.CONFIG_KEY,
        value='{"tier_overrides": {"review.behavior_lab": "pro", "decision.dark": "free"}}',
    ))
    db.commit()
    ct.invalidate_cache()

    cfg = ct.get_config(db, force=True)
    assert cfg["tier_overrides"] == {"review.behavior_lab": "pro"}

    member = _u("member")
    # 脏覆盖被丢弃：暗盘资金仍然按既有口径判定（免费账号走试用），不是被"覆盖成免费"。
    dark = ct.decide_for_user(member, "decision.dark", db)
    assert dark["source"] == "trial", dark
    assert ct.decide_for_user(member, "review.behavior_lab", db)["allowed"] is False


def test_tightening_review_does_not_tighten_query_or_legacy_quota(db):
    ct.save_config(db, {"review.behavior_lab": "pro"}, actor="owner")
    member = _u("member")
    assert ct.decide_for_user(member, "query.quote", db)["allowed"] is True
    assert ct.decide_for_user(member, "query.portfolio", db)["allowed"] is True
    # 价格预警目录口径 Pro，但当前 legacy_quota 继续开放（不静默回收存量）
    alert = ct.decide_for_user(member, "tracking.alert", db)
    assert alert["allowed"] is True
    assert alert.get("legacy_compat") is True
