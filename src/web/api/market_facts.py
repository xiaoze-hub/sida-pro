"""行情事实快照质量契约 API（2026-12-12, P0b）。

    GET /api/market-facts/readiness?purpose=display|market_overview|derivatives|leverage
        → 各数据集质量回执 + 指定用途的决策放行结论

    GET /api/market-facts/health-layers
        → 后台服务 / 数据 / 决策三层健康

只读；不改 `/api/health` 的存活探针语义（Docker healthcheck 仍只看原端点）。
登录用户均可查看市场级事实状态（不含任何用户私有数据）。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.core.market_fact_readiness import PURPOSES, assess_market, health_layers
from src.core.trade_phase import cn_now
from src.web.api.auth import get_current_user
from src.web.database import get_db

# 路由级鉴权：即使被其他 app 直接 include，也不会裸奔；市场级数据只含公共事实。
router = APIRouter(dependencies=[Depends(get_current_user)])
logger = logging.getLogger(__name__)

_PURPOSES = ("display", *PURPOSES.keys())


def _service_layer(db: Session) -> dict[str, Any]:
    """轻量服务层探针：只回答「服务是否活着」，不做数据判定。"""
    checks: dict[str, Any] = {}
    start = time.perf_counter()
    try:
        db.execute(text("SELECT 1"))
        checks["database"] = {"status": "ok", "latency_ms": int((time.perf_counter() - start) * 1000)}
    except Exception as exc:  # noqa: BLE001 - 只报类型，不泄露连接串
        checks["database"] = {"status": "down", "error": type(exc).__name__}

    try:
        from src.core.scheduler_leader import leader_state, leader_state_detail

        state = leader_state()
        detail = leader_state_detail()
        # 2026-12-12 P0 补: standby(本进程不跑调度)不是 ok; leader 才算 ok;
        # 抢到租约但服务没注册(won_but_unregistered)与 fail-closed 一律 down。
        checks["scheduler_leader"] = {
            "status": "ok" if state == "leader" else ("standby" if state == "standby" else "down"),
            "state": state,
            "worker": detail.get("worker_id"),
            "leader_owner": detail.get("leader_owner"),
            "services_registered": detail.get("services_registered"),
            "standby_retry": detail.get("standby_retry"),
            "takeover_sla_seconds": detail.get("takeover_sla_seconds"),
            "error": detail.get("error"),
        }
    except Exception as exc:  # noqa: BLE001
        checks["scheduler_leader"] = {"status": "down", "error": type(exc).__name__}

    try:
        from src.web.api.health import _forecast_engine_probe

        probe = _forecast_engine_probe()
        checks["forecast_engine"] = {
            "status": "ok" if probe.get("status") == "ok" else "degraded",
            "detail": probe.get("status"),
        }
    except Exception as exc:  # noqa: BLE001
        checks["forecast_engine"] = {"status": "degraded", "error": type(exc).__name__}

    status = "down" if any(c.get("status") == "down" for c in checks.values()) else (
        "degraded" if any(c.get("status") != "ok" for c in checks.values()) else "ok")
    return {"status": status, "checks": checks}


@router.get("/readiness")
def market_fact_readiness(
    purpose: str = Query(default="display"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if purpose not in _PURPOSES:
        raise HTTPException(status_code=422, detail=f"purpose must be one of {_PURPOSES}")
    try:
        return assess_market(db, as_of=cn_now(), purpose=purpose)
    except ValueError as exc:
        # 交易日历不可用等情况：明确 503，不返回一份看起来正常的空回执。
        logger.warning("[market-facts] readiness 判定失败: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/health-layers")
def market_fact_health_layers(db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        return health_layers(db, as_of=cn_now(), service=_service_layer(db))
    except ValueError as exc:
        logger.warning("[market-facts] 三层健康判定失败: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
