# -*- coding: utf-8 -*-
"""信号治理 API（P2b）。

只读：所有登录账号可看参数版本、样本外、漂移、影子、有无 AI 对照、生命周期与审计。
写入：一律 `manage_settings`（服务端实时从写库判角色），请求体身份字段不采信；
生命周期只能「发起提案 → 审批」，审计事件表只追加，系统不会自动改状态或权重。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.core import signal_governance as gov
from src.web.api.auth import get_current_user
from src.web.api.settings import SettingsActor, require_settings_write
from src.web.models import User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["signal-governance"])


class ParamFreezeIn(BaseModel):
    signal_kind: str = Field(..., min_length=1, max_length=64)
    params: dict[str, Any] | None = None
    note: str = Field("", max_length=2000)


class ProposalIn(BaseModel):
    subject_key: str = Field(..., min_length=1, max_length=64)
    to_state: str = Field(..., min_length=1, max_length=16)
    reason: str = Field(..., min_length=4, max_length=2000)
    evidence: dict[str, Any] | None = None


class DecisionIn(BaseModel):
    reason: str = Field("", max_length=2000)


def _actor(actor: SettingsActor) -> tuple[str, str]:
    name = (getattr(actor, "username", None) or "").strip()
    if not name:
        raise HTTPException(status_code=403, detail="无法确认操作者身份，拒绝写入")
    return name, (getattr(actor, "role", "") or "")


@router.get("/signal-governance")
def signal_governance(
    as_of: str | None = Query(None, description="快照日 YYYYMMDD / YYYY-MM-DD；空=最新"),
    _: User = Depends(get_current_user),
):
    """治理总览：参数版本、滚动样本外、漂移、前向影子、有无 AI 对照、生命周期。"""
    from src.db.session import get_read_engine

    try:
        return gov.load_governance(get_read_engine(), as_of=as_of)
    except Exception as e:  # noqa: BLE001 —— 永不 500，显式失败
        logger.warning("信号治理查询失败: %s", type(e).__name__)
        return {"available": False, "reason": f"查询失败: {type(e).__name__}",
                "params": [], "oos": [], "drift": [], "ai_control": [], "shadow": [],
                "lifecycle": {"states": [], "proposals": [], "events": []}, "note": ""}


@router.post("/signal-governance/refresh")
def signal_governance_refresh(
    days: int = Query(180, ge=30, le=730, description="回看窗口（自然日）"),
    actor: SettingsActor = Depends(require_settings_write),
):
    """手动刷新治理观测（定时在交易日 18:50）；只追加观测，不改状态与权重。"""
    _actor(actor)
    from src.db.session import get_write_engine

    return gov.governance_refresh(get_write_engine(), days=days)


@router.post("/signal-governance/param-versions")
def freeze_param_version(
    payload: ParamFreezeIn,
    actor: SettingsActor = Depends(require_settings_write),
):
    """冻结一版参数（同参数幂等返回旧版本；冻结后库级不可改）。"""
    name, role = _actor(actor)
    from src.db.session import get_write_engine

    kind = payload.signal_kind.strip()
    params = payload.params or gov.effective_params(kind)
    if not isinstance(params, dict) or len(str(params)) > 20000:
        raise HTTPException(status_code=400, detail="参数体必须是 JSON 对象且不超过 20000 字符")
    try:
        row = gov.freeze_param_version(
            get_write_engine(), kind, params,
            actor=f"{name}|{role}", note=payload.note,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("参数版本冻结失败: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="参数版本冻结失败，请查服务日志") from e
    if not row:
        raise HTTPException(status_code=503, detail="治理表未迁移（需 264+）")
    row.pop("params_json", None)
    return row


@router.post("/signal-governance/proposals")
def propose_transition(
    payload: ProposalIn,
    actor: SettingsActor = Depends(require_settings_write),
):
    """发起生命周期变更提案（不生效，需再审批）。"""
    name, role = _actor(actor)
    from src.db.session import get_write_engine

    try:
        return gov.propose_transition(
            get_write_engine(),
            subject_key=payload.subject_key,
            to_state=payload.to_state,
            reason=payload.reason,
            evidence=payload.evidence,
            actor_id=name,
            actor_role=role,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        logger.warning("变更提案失败: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="变更提案失败，请查服务日志") from e


@router.post("/signal-governance/proposals/{proposal_id}/approve")
def approve_proposal(
    proposal_id: int,
    payload: DecisionIn,
    actor: SettingsActor = Depends(require_settings_write),
):
    """审批通过：同一事务更新当前状态并写入只追加审计。"""
    name, role = _actor(actor)
    from src.db.session import get_write_engine

    try:
        return gov.decide_proposal(
            get_write_engine(), proposal_id, approve=True,
            reason=payload.reason, actor_id=name, actor_role=role,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        logger.warning("审批失败: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="审批失败，请查服务日志") from e


@router.post("/signal-governance/proposals/{proposal_id}/reject")
def reject_proposal(
    proposal_id: int,
    payload: DecisionIn,
    actor: SettingsActor = Depends(require_settings_write),
):
    """驳回提案：状态不变，审计留痕。"""
    name, role = _actor(actor)
    from src.db.session import get_write_engine

    try:
        return gov.decide_proposal(
            get_write_engine(), proposal_id, approve=False,
            reason=payload.reason, actor_id=name, actor_role=role,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        logger.warning("驳回失败: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="驳回失败，请查服务日志") from e
