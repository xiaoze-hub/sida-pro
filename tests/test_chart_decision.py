"""真实 API 和 261 迁移；用明确标记的隔离行情夹具，不访问外部市场。"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.core import decision_hypothesis as dh
from src.core import market_fact_readiness as facts
from src.db import session
from src.web.api import decisions, klines
from src.web.api.auth import get_current_user
from src.web.api.chan_snapshot import attach_snapshot_digest
from src.web.migrations import _m261_decision_hypothesis_journal


@pytest.fixture
def chart(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Any:
    eng = sa.create_engine(f"sqlite:///{tmp_path}/chart.db")
    with eng.begin() as c:
        _m261_decision_hypothesis_journal(c)
    monkeypatch.setattr(session, "get_write_engine", lambda: eng)
    monkeypatch.setattr(dh, "now_cst", lambda: "2026-12-11T19:00:00+08:00")
    monkeypatch.setattr(dh, "today_cst", lambda: dh.now_cst()[:10])
    bar = dict(date="2026-12-11", open=10., high=12., low=9., close=11., volume=500)
    raw = dict(symbol="002361", market="CN", interval="1d", is_index=False,
               source="pg_klines_hypertable", days=120, klines=[bar], today_bar="pg")
    attach_snapshot_digest(raw)
    monkeypatch.setattr(klines, "get_klines", lambda **kw: raw)
    monkeypatch.setattr(facts, "assess_dataset", lambda db, dataset, **kw: SimpleNamespace(
        decision_allowed=True, trade_date=kw["target"].isoformat(), collected_at="2026-12-11T18:00:00+08:00",
        visible_at="2026-12-11T18:05:00+08:00", revision=1))
    app = FastAPI()
    app.include_router(decisions.router, prefix="/api/decisions")
    user = SimpleNamespace(id=1, role="owner", username="test")
    app.dependency_overrides[get_current_user] = lambda: user
    body = dict(symbol="002361", days=120, digest=raw["chan_snapshot"]["digest"],
                interval="1d", market="CN", instrument="stock")
    with TestClient(app) as client:
        def post(action: str, **kw: Any) -> Any:
            return client.post("/api/decisions/chart/" + action, json=body | kw)
        yield eng, post, raw, user
    eng.dispose()


def test_chart_identity_and_choice(chart: Any) -> None:
    eng, post, raw, user = chart
    r = post("evidence")
    assert r.status_code == 200, r.text
    evidence = r.json()
    assert evidence["deadline"] == "2026-12-14" and evidence["level"] == 12
    assert evidence["choice"] == "unknown" and evidence["revision"] == 0
    assert post("evidence", instrument="index").status_code == 422
    assert post("choice", choice="adopt", revision=0, owner=2).status_code == 422
    for uid, choice in enumerate(("adopt", "reject", "ignore", "unknown"), 1):
        user.id = uid
        assert post("evidence").json()["revision"] == 0
        result = post("choice", proof=post("evidence").json()["proof"], choice=choice, revision=0)
        assert result.status_code == 200, result.text
        assert post("evidence").json()["choice"] == choice
        assert post("choice", proof=post("evidence").json()["proof"], choice="reject", revision=0).status_code == 409
    user.id = 1
    stale = post("evidence").json()
    assert stale["choice"] == "adopt" and stale["revision"] == 1
    raw["klines"][0]["high"] = 13.
    assert post("evidence").status_code == 409
    assert post("choice", proof=stale["proof"], choice="ignore", revision=1).status_code == 409
    with eng.connect() as c:
        assert c.scalar(sa.text("SELECT COUNT(*) FROM decision_evidence_event")) == 4


@pytest.mark.parametrize("close,expected", [(12.01, "confirmed"), (12., "invalidated"), (11., "invalidated")])
def test_daily_recheck_only_closed_exact_session(chart, monkeypatch, close, expected):
    eng, post, raw, user = chart
    assert post("choice", proof=post("evidence").json()["proof"], choice="adopt", revision=0).status_code == 200
    with eng.begin() as c:
        c.exec_driver_sql("CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
                          "source TEXT, quality_flag INT, ts TIMESTAMP, high FLOAT, close FLOAT, volume FLOAT)")
        c.exec_driver_sql("INSERT INTO klines VALUES ('002361','CN','1d','qfq','tq',1,'2026-12-11 15:00:00',12,11,500)")
    monkeypatch.setattr(dh, "now_cst", lambda: "2026-12-14T14:59:59+08:00")
    assert dh.expire_due(eng)["expired"] == 0
    monkeypatch.setattr(dh, "now_cst", lambda: "2026-12-14T18:40:00+08:00")
    assert dh.expire_daily_job()["pending"] == 1
    with eng.begin() as c:
        c.execute(sa.text("INSERT INTO klines VALUES ('002361','CN','1d','qfq','tq',1,'2026-12-14 15:00:00',13,:p,500)"), {"p": close})
    assert dh.expire_daily_job()["verified"] == 1
    assert dh.expire_daily_job()["verified"] == 0
    with eng.connect() as c:
        assert c.scalar(sa.text("SELECT status FROM decision_hypothesis")) == expected
        assert c.scalar(sa.text("SELECT COUNT(*) FROM decision_evidence_event")) == 3
    raw["klines"].append(dict(raw["klines"][0], date="2026-12-14", high=13., close=close))
    attach_snapshot_digest(raw)
    prior = post("evidence", digest=raw["chan_snapshot"]["digest"]).json()["previous"]
    assert prior["status"] == expected and prior["close_delta"] == pytest.approx(close - 11)


def test_cross_account_and_receipt_replay(chart, monkeypatch):
    eng, post, raw, user = chart
    proof = post("evidence").json()["proof"]
    user.id = 2
    assert post("choice", proof=proof, choice="adopt", revision=0).status_code == 409
    user.id = 1
    orig = facts.assess_dataset
    def changed(*args, **kw):
        batch = orig(*args, **kw)
        batch.revision = 2
        return batch
    monkeypatch.setattr(facts, "assess_dataset", changed)
    assert post("choice", proof=proof, choice="adopt", revision=0).status_code == 409
    user.role = "guest"
    assert post("evidence").status_code == 403
    with eng.connect() as c:
        assert not c.scalar(sa.text("SELECT COUNT(*) FROM decision_evidence_event"))


def test_prior_compare_requires_same_day_and_definition(chart) -> None:
    eng, post, raw, user = chart
    first = post("evidence").json()
    second = post("evidence").json()
    assert second["revision"] == 0 and second["choice"] == "unknown"
    assert second["previous"] is None  # 同一天且未登记选择，不把当天自己当"上一版"
    proof = post("evidence").json()["proof"]
    post("choice", proof=proof, choice="ignore", revision=0)
    third = post("evidence").json()
    assert third["choice"] == "ignore" and third["registered"] is True
    assert third["previous"] is None
    assert first["level"] == third["level"]


def test_explain_reads_evidence_before_any_model(chart, monkeypatch):
    import asyncio
    import importlib
    from fastapi import HTTPException

    api_mod = importlib.import_module("src.web.api.chart_decision")
    chat_mod = importlib.import_module("src.web.api.chat")
    body = api_mod.Chart(symbol="002361", days=120, digest="a" * 64, market="CN", instrument="stock", interval="1d")
    monkeypatch.setattr(api_mod, "_read", lambda *a, **kw: (_ for _ in ()).throw(HTTPException(409, "stale")))
    monkeypatch.setattr(chat_mod, "_get_ai_client", lambda *a, **kw: pytest.fail("模型不得先于证据"))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api_mod.explain(body, SimpleNamespace(id=1, role="owner", username="t")))
    assert caught.value.status_code == 409


def test_missing_source_is_recorded_not_invented(chart) -> None:
    eng, post, raw, user = chart
    raw.pop("source", None)
    attach_snapshot_digest(raw)
    body = post("evidence", digest=raw["chan_snapshot"]["digest"])
    assert body.status_code == 200, body.text
    assert body.json()["source"] == "unknown"
