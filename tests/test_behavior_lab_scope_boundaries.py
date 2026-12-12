# -*- coding: utf-8 -*-
"""行为实验室的授权边界钉子（2026-12-13，主线复核补）。

钉的是「授权范围」这类一旦写错就会越权用数据的点：
  ① 别的用途的同意（scope != behavior_lab）**不能**开通交割单导入/分析；
  ② 撤销本实验室授权**不牵连**其它用途的授权；
  ③ 请求体里的 user_id 不能冒名（身份只认登录态）；
  ④ 跨账号拿批次号既不能读逐笔也不能授权（404，不泄露存在性）；
  ⑤ 二进制垃圾当 csv 上传：拒绝且不落成交行；
  ⑥ 同一份交割单重复上传并各自授权：成交行不重复计。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from src.core.behavior_lab import consent as consent_mod
from src.web.api.auth import get_current_user
from src.web.app import app
from src.web.migrations import (
    _m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
    _m271_behavior_lab_plan, _m272_behavior_lab_run, _m273_behavior_lab_finding,
    _m274_behavior_lab_reminder,
)

H1 = {"Authorization": "Bearer t1"}
H2 = {"Authorization": "Bearer t2"}
CSV = (
    "datetime,symbol,name,side,quantity,price,fee\n"
    "2026-11-02 09:35:00,600000.SH,浦发银行,buy,100,10.00,5\n"
    "2026-11-06 10:00:00,600000.SH,浦发银行,sell,100,11.00,6\n"
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'lab.db'}", connect_args={"check_same_thread": False})
    with eng.begin() as conn:
        for fn in (_m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
                   _m271_behavior_lab_plan, _m272_behavior_lab_run, _m273_behavior_lab_finding,
                   _m274_behavior_lab_reminder):
            fn(conn)
        conn.exec_driver_sql(
            "CREATE TABLE index_daily(id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date VARCHAR(10), "
            "code VARCHAR(16), market VARCHAR(8), name VARCHAR(64), open FLOAT, high FLOAT, low FLOAT, "
            "close FLOAT, prev_close FLOAT, volume FLOAT, amount FLOAT, source VARCHAR(24), captured_at FLOAT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, source TEXT, "
            "quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, close FLOAT, volume FLOAT)"
        )
    monkeypatch.setattr("src.db.session.get_read_engine", lambda: eng)
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    who = {"id": "u1"}
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=who["id"], role="member")
    try:
        yield TestClient(app), eng, who
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _body(resp):
    payload = resp.json()
    data = payload.get("data")
    return data if data is not None else payload


def _upload(c, h=H1, name="s.csv", body=CSV):
    return c.post("/api/behavior-lab/imports", headers=h,
                  files={"file": (name, body.encode("utf-8"), "text/csv")})


def _trades(eng, user_id="u1"):
    with eng.begin() as conn:
        return conn.execute(
            sa.text("SELECT COUNT(*) FROM trade_journal_trade WHERE user_id=:u"), {"u": user_id}
        ).scalar()


def test_other_scope_consent_does_not_unlock_lab(env):
    c, eng, _ = env
    with eng.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO trade_journal_consent(user_id, consent_version, scope) "
            "VALUES ('u1','v1','shadow_account')"
        ))
    r = _upload(c)
    assert r.status_code == 403, r.text
    assert "其它用途" in r.text or "其它用途" in _body(r).get("message", "")
    assert _trades(eng) == 0
    st = _body(c.get("/api/behavior-lab/consent", headers=H1))
    assert st["granted"] is False
    assert "shadow_account" in st["other_scopes"]


def test_revoke_lab_keeps_other_scope_consent(env):
    c, eng, _ = env
    with eng.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO trade_journal_consent(user_id, consent_version, scope) "
            "VALUES ('u1','v1','shadow_account')"
        ))
    assert c.post("/api/behavior-lab/consent", headers=H1, json={"agree": True}).status_code == 200
    assert c.delete("/api/behavior-lab/consent", headers=H1).status_code == 200
    with eng.begin() as conn:
        alive = conn.execute(sa.text(
            "SELECT COUNT(*) FROM trade_journal_consent WHERE scope='shadow_account' AND revoked_at IS NULL"
        )).scalar()
        lab = conn.execute(sa.text(
            "SELECT COUNT(*) FROM trade_journal_consent WHERE scope=:s AND revoked_at IS NULL"
        ), {"s": consent_mod.CONSENT_SCOPE}).scalar()
    assert alive == 1 and lab == 0


def test_body_user_id_cannot_spoof_identity(env):
    c, eng, _ = env
    r = c.post("/api/behavior-lab/consent", headers=H1, json={"agree": True, "user_id": "u2"})
    assert r.status_code == 200, r.text
    with eng.begin() as conn:
        owners = [x[0] for x in conn.execute(sa.text("SELECT user_id FROM trade_journal_consent")).fetchall()]
    assert owners == ["u1"], owners


def test_cross_account_cannot_read_or_authorize(env):
    c, eng, who = env
    c.post("/api/behavior-lab/consent", headers=H1, json={"agree": True})
    iid = _body(_upload(c, H1))["import_id"]
    who["id"] = "u2"
    c.post("/api/behavior-lab/consent", headers=H2, json={"agree": True})
    assert c.get(f"/api/behavior-lab/imports/{iid}/trades", headers=H2).status_code == 404
    r = c.post(f"/api/behavior-lab/imports/{iid}/authorize", headers=H2, json={"all_rows": True})
    assert r.status_code == 404, r.text
    assert _trades(eng, "u2") == 0


def test_garbage_file_writes_nothing(env):
    c, eng, _ = env
    c.post("/api/behavior-lab/consent", headers=H1, json={"agree": True})
    r = _upload(c, H1, "junk.csv", "\x00\x01\x02not,a,statement\n\ufffd\ufffd")
    assert r.status_code in (400, 409, 422), (r.status_code, r.text[:200])
    assert _trades(eng) == 0


def test_same_file_twice_does_not_double_count(env):
    c, eng, _ = env
    c.post("/api/behavior-lab/consent", headers=H1, json={"agree": True})
    for _ in range(2):
        r = _upload(c)
        assert r.status_code == 200, r.text
        assert c.post(f"/api/behavior-lab/imports/{_body(r)['import_id']}/authorize",
                      headers=H1, json={"all_rows": True}).status_code == 200
    assert _trades(eng) == 2
