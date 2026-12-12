# -*- coding: utf-8 -*-
"""P3b 决策时光机 API（2026-12-13）。

## 端点（前缀 `/api/time-machine`，权限点 `view_quotes`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /calendar?symbol=&days= | 该标的已落库日线的交易日（供逐日回放） |
| GET | /frame?symbol=&as_of=&lookback= | 回放日单帧：行情/资金/事件/信号/计划/AI/持仓 + 变化提醒 + 四任务清单 |

## 硬约束

- **严格隐藏未来**：`as_of` 之后可见的行不返回（只给计数），实现在
  `src/core/time_machine.py`；本层不做二次"宽松"处理。
- **账号隔离**：计划/持仓/观察池/交割单/个人假设一律按 JWT 主体 `user_id` 读取；
  未识别账号直接 403，不降级成"看别人的"。
- **不补造**：缺数据由 core 层返回 `available=false` + `missing_reason`，
  本层不改写成 0 或空壳成功。
- 纯读接口；不写库、不下单、不改任何生产权重。
"""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query

from src.core import time_machine
from src.core.permissions import has_perm
from src.web.api._authz import require_perm
from src.web.api.auth import get_current_user
from src.web.models import User

logger = logging.getLogger(__name__)

router = APIRouter(
    tags=["time-machine"],
    dependencies=[Depends(require_perm("view_quotes"))],
)


def _uid(user: User) -> str:
    uid = str(getattr(user, "id", "") or "").strip()
    if not uid:
        raise HTTPException(status_code=403, detail="无法确认账号身份，拒绝访问")
    return uid


def _engine():
    """读写同源的写引擎：回放必须看到**刚落库**的行，读副本滞后会把今天扮成"没有数据"。"""
    from src.db.session import get_write_engine

    return get_write_engine()


@router.get("/calendar")
def get_calendar(
    symbol: str = Query(..., min_length=1, max_length=32),
    market: str = Query("CN", max_length=8),
    days: int = Query(400, ge=20, le=1000),
    user: User = Depends(get_current_user),
):
    """逐日回放的可用交易日（= 该标的已落库日线的日期，不等于交易所日历）。"""
    _uid(user)
    try:
        return time_machine.trading_days(_engine(), symbol.strip().upper(), market, days)
    except Exception as exc:  # noqa: BLE001
        logger.warning("时光机日历读取失败: %s", type(exc).__name__)
        raise HTTPException(503, "回放日历读取失败，请查服务日志") from exc


@router.get("/frame")
def get_frame(
    symbol: str = Query(..., min_length=1, max_length=32),
    as_of: str = Query(..., min_length=8, max_length=10),
    market: str = Query("CN", max_length=8),
    lookback: int = Query(120, ge=20, le=600),
    include_backfilled: bool = Query(False),
    include_current: bool = Query(False),
    user: User = Depends(get_current_user),
):
    """回放日单帧。`as_of` 之后的可见数据一律不返回（只给计数）。"""
    uid = _uid(user)
    day = time_machine.normalize_day(as_of)
    if not day or as_of not in (day, day.replace("-", "")):
        raise HTTPException(400, "as_of 必须是 YYYY-MM-DD 或 YYYYMMDD")
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    if day > today:
        raise HTTPException(400, "回放日不能晚于今天（未来不可回放）")
    try:
        return time_machine.build_frame(
            _engine(),
            symbol=symbol.strip().upper(),
            as_of=day,
            market=market,
            lookback_days=lookback,
            user_id=uid,
            include_backfilled=include_backfilled,
            include_current=include_current and has_perm(user, "edit_portfolio"),
            allow_lab=has_perm(user, "manage_shadow"),
            allow_l2=has_perm(user, "view_l2"),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("时光机单帧装配失败: %s", type(exc).__name__)
        raise HTTPException(503, "回放帧装配失败，请查服务日志") from exc