"""行情事实快照 API：鉴权、形状与降级语义（不连网络、不碰生产库）。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient


class _FakeUser:
    id = "test-user"
    username = "test-user"
    role = "user"
    is_active = True
    token_version = 0


def _client(*, auth: bool) -> TestClient:
    from src.web.api import market_facts
    from src.web.database import SessionLocal, get_db

    app = FastAPI()
    app.include_router(market_facts.router, prefix="/api/market-facts")

    def _db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    if auth:
        from src.web.api.auth import get_current_user

        app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    return TestClient(app)


def test_requires_login():
    resp = _client(auth=False).get("/api/market-facts/readiness")
    assert resp.status_code in (401, 403)


def test_readiness_shape_and_honest_degradation():
    resp = _client(auth=True).get("/api/market-facts/readiness?purpose=market_overview")
    assert resp.status_code == 200
    body = resp.json()
    assert body["contract"] == "market-fact-snapshot/v1"
    assert set(body["datasets"]) >= {"daily_k", "breadth", "index_futures", "margin", "etf_shares"}
    assert body["decision"]["purpose"] == "market_overview"
    daily = body["datasets"]["daily_k"]
    # 没有真实批次时必须如实标缺失/未知，且不能放行决策
    assert daily["status"] in {"missing", "unknown", "partial", "stale"}
    assert body["decision"]["allowed"] is False
    assert body["decision"]["blocking"]
    # ETF 份额未落库，不能报成 available
    assert body["datasets"]["etf_shares"]["status"] == "missing"
    assert body["datasets"]["margin"]["reason"] == "no_batch_ledger"


def test_invalid_purpose_is_422():
    resp = _client(auth=True).get("/api/market-facts/readiness?purpose=nope")
    assert resp.status_code == 422


def test_health_layers_keeps_liveness_separate():
    resp = _client(auth=True).get("/api/market-facts/health-layers")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body["layers"]) == {"service", "data", "decision"}
    assert body["layers"]["decision"]["liveness_probe_unchanged"] is True
    assert body["layers"]["service"]["status"] in {"ok", "degraded", "down"}
    # 数据层不可用时决策层必须 blocked，而不是被服务层健康掩盖
    if body["layers"]["data"]["status"] != "ok":
        assert body["layers"]["decision"]["market_overview"]["allowed"] is False
