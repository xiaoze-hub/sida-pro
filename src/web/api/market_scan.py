# -*- coding: utf-8 -*-
"""全市场三榜扫描 API(设计稿 §6.1, 2026-09-01 接线)。

把 `src/core/market_scan.scan()`(孤儿代码) 接进生产:
  - GET  /api/market-scan/ranks   读最新三榜快照(盘后 cron 落库)
  - POST /api/market-scan/refresh 手动触发扫描(同步, 全市场约 60s)

## ⚠️ 为什么拆成「读快照」和「触发扫描」两个端点

scan() 全市场 5000 只逐只算 GS+活跃度+暗盘, 实测约 60s(设计稿 §6.1),
不能做成同步 GET(会拖垮反代)。因此:
  - 盘后 15:30 cron(report_scheduler) 跑 scan() 落库到 market_scan_ranks
  - 前端只读快照(GET ranks), 需要新鲜数据才手动 POST refresh

## 诚实口径

- 暗盘 TOP 榜是 OHLC 分摊**对照项**, 每条带 approximation=True(scan() 已硬标记),
  这里原样透传, 不冒充真实暗盘意图(真实暗盘 = .tck 委托号级, 见 postmarket_review)
- 无快照 → 返回 {available: false, note}, 不编造榜单
"""
from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.web.database import get_db
from src.web.models import DarkFundTopSnapshot, MarketScanRank
from src.web.api.auth import get_current_user, require_owner
from src.db.models import User

logger = logging.getLogger(__name__)

router = APIRouter()

# 存量库兜底建表已收编进 B 层版本化迁移(W1.5/A5 2026-09-08):
# market_scan_ranks → src/web/migrations.py _m140; schema 变更唯一入口是迁移。
class RefreshRequest(BaseModel):
    symbols: list[str] | None = None   # 限池扫描(逗号或列表); None=全市场
    top_n: int = 20
    bars_days: int = 60
    dark_days: int = 1
    with_zljc: bool = True


def _latest_rank(db: Session, market: str = "CN"):
    return (
        db.query(MarketScanRank)
        .filter(MarketScanRank.stock_market == market)
        .order_by(MarketScanRank.snapshot_date.desc(), MarketScanRank.id.desc())
        .first()
    )


@router.get("/ranks")
def get_market_scan_ranks(
    market: str = "CN",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """读最新三榜快照。权限: view_opportunities — member 3次/天试用。
    调用日志(2026-09-15 C.1): 每次调用落 high_value_api_logs。"""
    from src.core.permissions import PERM_VIEW_OPPORTUNITIES, enforce_perm

    enforce_perm(user, PERM_VIEW_OPPORTUNITIES, db)
    from src.core.hv_api_log import log_high_value_call

    log_high_value_call(db, user, "opportunities")
    row = _latest_rank(db, market)
    if not row:
        return {
            "available": False,
            "note": "暂无三榜快照(盘后 15:30 cron 落库, 或 POST /refresh 手动触发)",
        }
    payload = row.payload if isinstance(row.payload, dict) else {}
    return {
        "available": True,
        "snapshot_date": row.snapshot_date,
        "market": row.stock_market,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        **payload,
    }


# 安全审计 2026-09-15: 全市场扫描耗时~60s, 仅 owner 可手动触发(防 DoS)
@router.post("/refresh")
def refresh_market_scan(req: RefreshRequest, db: Session = Depends(get_db), _owner: User = Depends(require_owner)):
    """手动触发三榜扫描(同步, 全市场约 60s)。

    限池: 传 symbols(6 位代码列表)可快速测试/局部刷新。
    落库: 按 (snapshot_date, market) upsert 到 market_scan_ranks。
    """
    from src.core.market_scan import scan

    try:
        result = scan(
            symbols=req.symbols,
            top_n=req.top_n,
            bars_days=req.bars_days,
            dark_days=req.dark_days,
            with_zljc=req.with_zljc,
        )
    except Exception as e:  # noqa: BLE001
        logger.exception("market-scan refresh 失败: %s", e)
        raise HTTPException(status_code=500, detail=f"扫描失败: {e}") from e

    # 落库快照(upsert by snapshot_date + market)
    snap = datetime.now().strftime("%Y-%m-%d")
    try:
        row = (
            db.query(MarketScanRank)
            .filter(
                MarketScanRank.snapshot_date == snap,
                MarketScanRank.stock_market == "CN",
            )
            .first()
        )
        if row:
            row.payload = result
        else:
            db.add(MarketScanRank(snapshot_date=snap, stock_market="CN", payload=result))
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.warning("三榜快照落库失败: %s", e)

    result["snapshot_date"] = snap
    result["available"] = True
    return result


# ──────────────────────────── 暗盘资金 TOP(A6) ────────────────────────────
# 全市场暗盘资金 TOP 扫描(thsdk DDE 真实主力资金流), 独立于三榜的 OHLC 对照项。
# 复用 market-scan 前缀, 独立表 dark_fund_top_snapshots(建表在 B 层 _m142, W1.5/A5 收编)。
class DarkFundTopRequest(BaseModel):
    top_n: int = 20
    with_tck: bool = False           # 是否对持仓股附加 .tck 委托号级精确暗盘
    positions_symbols: list[str] | None = None  # 持仓股代码(供 .tck 融合)


@router.get("/dark-fund-top")
def get_dark_fund_top(
    market: str = "CN",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """读最新暗盘资金 TOP 快照。权限: view_dark — member 3次/天试用。
    调用日志(2026-09-15 C.1): 每次调用落 high_value_api_logs。"""
    from src.core.permissions import PERM_VIEW_DARK, enforce_perm

    enforce_perm(user, PERM_VIEW_DARK, db)
    from src.core.hv_api_log import log_high_value_call
    from src.core.market_scan_jobs import describe_dark_fund_snapshot

    log_high_value_call(db, user, "dark_fund")
    rows = (
        db.query(DarkFundTopSnapshot)
        .filter(DarkFundTopSnapshot.stock_market == market)
        .order_by(DarkFundTopSnapshot.snapshot_date.desc(), DarkFundTopSnapshot.id.desc())
        .limit(60)
        .all()
    )
    if not rows:
        return {
            "available": False,
            "note": "暂无暗盘资金 TOP 快照(盘后 15:30 cron 落库, 或 POST /dark-fund-top/refresh 手动触发)",
        }
    described = [
        describe_dark_fund_snapshot(row.payload if isinstance(row.payload, dict) else {}, row.snapshot_date,
                                    row.stock_market, row.created_at.isoformat() if row.created_at else None)
        for row in rows
    ]
    latest = described[0]
    last_valid = next((item for item in described if item["available"]), None)
    if latest["available"]:
        return latest
    return {
        **latest,
        "last_valid_snapshot_date": last_valid["snapshot_date"] if last_valid else None,
    }


# 安全审计 2026-09-15: 全市场暗盘扫描耗时~16s, 仅 owner 可手动触发(防 DoS)
@router.post("/dark-fund-top/refresh")
def refresh_dark_fund_top(req: DarkFundTopRequest, db: Session = Depends(get_db), _owner: User = Depends(require_owner)):
    """手动触发暗盘资金 TOP 扫描(同步, 全市场约 16s)。

    with_tck=True 时对持仓股附加 .tck 委托号级精确暗盘(并列 tck_dark_net_wan,
    不覆盖主力资金流 main_net_wan, 两口径对照)。
    """
    from src.core.dark_fund_scan import attach_tck_dark, scan_dark_fund_top

    try:
        result = scan_dark_fund_top(top_n=req.top_n)
        if req.with_tck and req.positions_symbols:
            result["top"] = attach_tck_dark(result["top"], req.positions_symbols)
    except Exception as e:  # noqa: BLE001
        logger.exception("暗盘资金 TOP 扫描失败: %s", e)
        raise HTTPException(status_code=500, detail=f"扫描失败: {e}") from e

    snap = datetime.now().strftime("%Y-%m-%d")
    try:
        row = (
            db.query(DarkFundTopSnapshot)
            .filter(
                DarkFundTopSnapshot.snapshot_date == snap,
                DarkFundTopSnapshot.stock_market == "CN",
            )
            .first()
        )
        if row:
            row.payload = result
        else:
            db.add(DarkFundTopSnapshot(snapshot_date=snap, stock_market="CN", payload=result))
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.warning("暗盘资金 TOP 快照落库失败: %s", e)

    result["snapshot_date"] = snap
    result["available"] = True
    return result


# ── cron 入口已下沉 core(KI-039 第二阶段); re-export 保持旧导入可用 ──
from src.core.market_scan_jobs import (  # noqa: E402,F401
    run_dark_fund_top_job,
    run_market_scan_job,
)
