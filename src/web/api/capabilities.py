# -*- coding: utf-8 -*-
"""能力分层 API（P4b，2026-12-13）。

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/api/capabilities` | 登录 | 我的能力：每项 allowed / source / 额度 / 兼容标记 |
| GET | `/api/admin/capabilities` | owner | 全量矩阵 + 声明/生效差异 + 运行时覆盖 |
| PUT | `/api/admin/capabilities` | owner | 写运行时覆盖（仅 review/tracking 类，落库 + 审计） |

口径：所有 allowed 判定都来自 `src.core.capability_tiers`，它本身又复用
`permissions`（权限点/试用）与 `free_tier`（额度）。本文件只做 HTTP 适配，
**不在这里另判一次**，避免出现「API 说能用、实际入口 403」的分裂。

写入面只做「收紧/放开 review / tracking 类」，商业权限点
（机会/三指标/暗盘/L2/竞价池）在目录里 `overridable=False`，无法被运行时改档 ——
价格、公开金额与开通方式都不经过这里。
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.core import capability_tiers as ct
from src.db.models import AuditLog
from src.web.api.auth import get_current_user, require_owner
from src.web.database import get_db
from src.web.models import User

logger = logging.getLogger(__name__)
router = APIRouter(tags=["capabilities"])


class OverridesIn(BaseModel):
    """运行时档位覆盖（整体覆盖语义：未给的能力回到目录声明口径）。"""

    overrides: dict[str, str] = Field(
        default_factory=dict,
        description="能力码 → free|pro；空对象 = 全部回到目录声明口径",
    )


@router.get("/capabilities")
def my_capabilities(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """当前账号每个能力能不能用、为什么（`source` 可直接排障）。"""
    return ct.capabilities_for_user(user, db)


@router.get("/admin/capabilities")
def admin_capabilities(
    _: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """owner：全量矩阵 + 差异报告 + 当前覆盖（配置读不到就如实报空覆盖）。"""
    return {
        "capabilities": ct.matrix(db),
        "gaps": ct.gap_report(db),
        "config": ct.get_config(db, force=True),
        "defaults": ct._defaults(),  # noqa: SLF001 —— 面板需要默认口径做对照
        "groups": list(ct.GROUP_ORDER),
        "note": (
            "声明档位来自能力目录；生效档位复用既有权限点/额度。"
            "标 legacy_open 的能力当前对 member 仍开放（兼容存量），收紧需显式写覆盖。"
        ),
    }


@router.put("/admin/capabilities")
def put_capabilities(
    payload: OverridesIn,
    request: Request,
    actor: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """owner：写入覆盖。非法能力码/不可覆盖能力/非法档位一律 400，不静默丢弃。"""
    try:
        cfg = ct.save_config(db, payload.overrides, actor=getattr(actor, "username", ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        db.add(AuditLog(
            user_id=str(getattr(actor, "id", "") or ""),
            username=getattr(actor, "username", "") or "",
            action="update_capability_tiers",
            detail=json.dumps(cfg, ensure_ascii=False)[:2000],
            ip=(request.client.host if request.client else "")[:64],
        ))
        db.commit()
    except Exception as e:  # noqa: BLE001 —— 审计失败不回滚已生效的配置，但要留下日志
        logger.warning("能力档位覆盖审计落库失败: %r", e)
    return {
        "ok": True,
        "config": cfg,
        "capabilities": ct.matrix(db),
        "gaps": ct.gap_report(db),
        "groups": list(ct.GROUP_ORDER),
        "note": "覆盖已保存；清空即回到目录声明口径（兼容存量默认行为）。",
    }
