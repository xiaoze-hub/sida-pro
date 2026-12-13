"""Pro 付费系统(2026-09-16 任务3.1/3.3): 申请 + 人工审核 + 到期降级查询。

路由(挂 /api 前缀):
- POST /api/pro/apply                 用户提交 Pro 申请(需登录)
- GET  /api/pro/apply/status          用户查自己的申请状态
- GET  /api/pro/admin/applications    owner 查看所有申请(可按 status 过滤)
- POST /api/pro/admin/approve         owner 批准: users.role→pro + key tier→pro
- POST /api/pro/admin/reject          owner 拒绝
- GET  /api/pro/admin/expired         owner 查看已降级的 key(tier_downgrade_logs)

红线:
- admin 接口一律 require_owner
- 批准/拒绝只允许 pending 状态的申请(防重复审)
- 档位日限从 tier_configs 热更新读取(skills_gateway.refresh_tier_configs)
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from src.db.models import (
    ProApplication,
    SkillApiKey,
    TierDowngradeLog,
    User,
)
from src.web.api.auth import get_current_user, require_owner
from src.web.api._scope import allow_cross_user  # C3(2026-09-18): owner-only 端点的显式跨用户豁免标记
from src.web.api.skills_gateway import (
    TIER_DAILY_LIMIT,
    ensure_downgrade_scheduler,
    refresh_tier_configs,
)
from src.web.database import get_db

logger = logging.getLogger(__name__)
router = APIRouter(tags=["pro-billing"])

# 模块导入即启动到期降级后台线程(幂等; daemon, 进程退出自动停)
try:
    ensure_downgrade_scheduler()
except Exception as e:  # noqa: BLE001
    logger.warning("启动到期降级调度失败(不影响请求路径): %r", e)


# ── 请求模型 ────────────────────────────────────────────────────────

class ApplyRequest(BaseModel):
    reason: str = Field(default="", max_length=500, description="申请理由")
    contact: str = Field(default="", max_length=64, description="联系方式(可选)")


class ReviewRequest(BaseModel):
    application_id: int = Field(..., description="申请 ID")
    note: str = Field(default="", max_length=255, description="审核备注")



# ── 兑换码（2026-12-11 支付宝/WorkBuddy「只卖代码」闭环）────────────────

class RedeemRequest(BaseModel):
    code: str = Field(..., max_length=64, description="渠道购买后拿到的兑换码")


class CreateCodesRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=200)
    days: int = Field(default=30, ge=1, le=3660)
    channel: str = Field(default="", max_length=32, description="alipay / workbuddy / manual")
    note: str = Field(default="", max_length=255)


class GrantRequest(BaseModel):
    username: str = Field(..., max_length=64)
    days: int = Field(default=30, ge=1, le=3660)
    note: str = Field(default="", max_length=255)


# ── 工具 ────────────────────────────────────────────────────────────

def _app_to_dict(a: ProApplication) -> dict[str, Any]:
    return {
        "id": a.id,
        "user_id": a.user_id,
        "username": a.username,
        "reason": a.reason or "",
        "status": a.status,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "reviewed_at": a.reviewed_at.isoformat() if a.reviewed_at else None,
        "reviewed_by": a.reviewed_by or "",
        "review_note": a.review_note or "",
    }


def _notify_owners(db: Session, applicant: User, app_row: ProApplication) -> int:
    """给全部 active owner 发站内通知(申请入口必须通知到审核人)。返回通知条数。"""
    from src.db.models import Notification

    n = 0
    try:
        owners = (
            db.query(User)
            .filter(User.role == "owner", User.is_active.is_(True))
            .all()
        )
        for own in owners:
            if str(own.id) == str(applicant.id):
                continue
            db.add(Notification(
                user_id=str(own.id),
                category="system",
                level="info",
                title="Pro 升级申请",
                body=f"用户 {applicant.username} 申请升级 Pro。理由: {(app_row.reason or '无')[:100]}",
                link="/admin",
            ))
            n += 1
        db.commit()
    except Exception as e:  # noqa: BLE001 — 通知失败不影响申请已落库
        logger.warning("Pro 申请通知 owner 失败: %r", e)
        db.rollback()
    return n


def submit_application(
    db: Session,
    user: User,
    reason: str = "",
    contact: str = "",
) -> ProApplication:
    """**唯一的 Pro 申请落库入口**(申请→审核闭环)。

    两个 HTTP 入口(`POST /api/pro/apply` 与 `POST /api/profile/pro-apply`)都调这里,
    保证行为完全等价: 都落 `pro_applications` 表、都给 owner 发站内通知、都拒重复 pending。
    历史问题: profile 入口只写 AuditLog + Notification 不落库, 后台列表永远空。

    异常: 已是 pro/owner 或已有 pending → HTTPException(400); 成功返回已落库的行。
    """
    role = (user.role or "").strip().lower()
    if role == "owner":
        raise HTTPException(400, "owner 无需申请 Pro")
    if role == "pro":
        raise HTTPException(400, "当前账号已是 Pro")

    existing = (
        db.query(ProApplication)
        .filter(
            ProApplication.user_id == str(user.id),
            ProApplication.status == "pending",
        )
        .first()
    )
    if existing:
        raise HTTPException(400, "已有待审核的 Pro 申请, 请耐心等待")

    text_reason = (reason or "").strip()
    contact = (contact or "").strip()
    if contact:
        text_reason = (
            f"{text_reason}\n[contact] {contact}" if text_reason else f"[contact] {contact}"
        )

    row = ProApplication(
        user_id=str(user.id),
        username=user.username or "",
        reason=text_reason[:2000],
        status="pending",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info("Pro 申请提交 user=%s id=%s", user.username, row.id)

    try:
        from src.web.api.audit import log_audit

        log_audit(db, user, "pro_apply", detail=f"提交 Pro 申请 id={row.id}")
    except Exception:  # noqa: BLE001
        pass
    _notify_owners(db, user, row)
    return row


def _upgrade_user_keys_to_pro(db: Session, user_id: str) -> int:
    """把该用户名下全部 active key 升为 pro 档(日限取 tier_configs)。返回处理数量。"""
    refresh_tier_configs(db)
    pro_limit = TIER_DAILY_LIMIT["pro"]
    keys = (
        db.query(SkillApiKey)
        .filter(
            SkillApiKey.user_id == user_id,
            SkillApiKey.status == "active",
        )
        .all()
    )
    n = 0
    for k in keys:
        k.tier = "pro"
        k.daily_limit = pro_limit
        # 人工批准的 pro 不设自动到期(续费/降级由 owner 手动或到期任务处理)
        k.expires_at = None
        n += 1
    db.commit()
    return n


def downgrade_user_keys_to_free(db: Session, user_id: str, reason: str = "") -> int:
    """把该用户名下 active key 降回 free 档, 并写 TierDowngradeLog。返回被降档的 key 数。

    与 `_upgrade_user_keys_to_pro` 对称; 供 admin 改角色(pro→member/guest)复用,
    保证"手工改角色"与"审核降级"走同一套 key 档位口径。
    """
    refresh_tier_configs(db)
    free_limit = int(TIER_DAILY_LIMIT["free"])
    keys = (
        db.query(SkillApiKey)
        .filter(
            SkillApiKey.user_id == str(user_id),
            SkillApiKey.status == "active",
        )
        .all()
    )
    n = 0
    for k in keys:
        from_tier = (k.tier or "free").strip().lower()
        if from_tier == "free":
            # 已是 free: 只把日限校正到当前档位配置, 不产生降级日志(避免噪音)
            k.daily_limit = free_limit
            continue
        db.add(TierDowngradeLog(
            api_key_id=k.id,
            key_prefix=k.key_prefix or "",
            user_id=str(user_id),
            from_tier=from_tier,
            to_tier="free",
            from_daily_limit=int(k.daily_limit or 0),
            to_daily_limit=free_limit,
            reason=(reason or "admin 手工降档")[:255],
        ))
        k.tier = "free"
        k.daily_limit = free_limit
        n += 1
    db.commit()
    return n




#: 档位展示顺序与中文名(goest→owner; 权限点来自 permissions.ROLE_PERMISSIONS, 不在这里重复定义)
#: **只列用户可选档位** —— guest(体验账号)权限集是空的(`ROLE_PERMISSIONS[guest]=frozenset()`),
#: 摆一列空的会让人以为页面坏了; owner 是管理角色, 不是可购档位。体验账号的受限说明走 `demo_note`。
_TIER_ORDER = (("member", "免费"), ("pro", "Pro"))


@router.get("/tiers")
def list_tiers(db: Session = Depends(get_db)) -> dict:
    """公开档位对比(**无需登录**; 落地页/档位页用)。

    **为什么由后端生成**: 权限点与免费档上限都是运行时可调的(`free_tier` 存 app_settings),
    前端硬编码一份必然漂移 —— 这里直接从 `permissions.get_role_permissions` + `PERMISSION_LABELS`
    + `free_tier` 现读现拼, 前端只负责排版。

    **诚实口径**: 内测期**不收费**, 所以不返回任何价格字段(只返回 `billing_enabled=false`);
    Pro 走"申请 → 管理员开通"; 免费档上限是**运行时真值**(不是文档里的旧数字)。
    """
    from src.core import free_tier
    from src.core.permissions import PERMISSION_LABELS, get_role_permissions

    rows: list[dict] = []
    for role, label in _TIER_ORDER:
        perms = get_role_permissions(role)
        groups: dict[str, list[str]] = {}
        for key in sorted(perms, key=lambda k: (PERMISSION_LABELS.get(k, ("", ""))[1], k)):
            name, group = PERMISSION_LABELS.get(key, (key, "其他"))
            groups.setdefault(group, []).append(name)
        rows.append({
            "key": role,
            "label": label,
            "groups": [{"group": g, "items": items} for g, items in sorted(groups.items())],
            "count": len(perms),
        })

    # 免费档的运行时可调上限(现读, 30s 缓存由 free_tier 内部管)
    try:
        limits = {
            "watchlist_max": free_tier.member_watchlist_max(db),
            "alert_max": free_tier.member_alert_max(db),
            "trial_daily_limit": free_tier.trial_daily_limit(db),
        }
    except Exception:  # noqa: BLE001  —— 读不到就如实说"暂不可读", 不编数字
        limits = None

    from src.web.api.skills_gateway import PRO_CONTACT_WECHAT

    # P4b(2026-12-13): 能力分层（查询/持续跟踪/个人复盘/决策与资金/API）。
    # 只给**声明档位 + 兼容标记**，不含价格；可用性按「我的能力」API 现算。
    try:
        from src.core import capability_tiers as ct

        cap_rows = [
            {
                "code": row["code"],
                "name": row["name"],
                "group": row["group"],
                "kind": row["kind"],
                "tier": row["tier"],
                "free_allowance": row["free_allowance"],
                # 声明 Pro、但 member 当前仍长期开放 = 兼容存量（试用不算，页面如实标注）
                "legacy_compat": row["tier"] == "pro" and row["effective"]["member"]["source"]
                in ("legacy_compat", "legacy_quota"),
            }
            for row in ct.matrix(db)
        ]
        cap_groups = [g for g in ct.GROUP_ORDER if any(c["group"] == g for c in cap_rows)]
    except Exception:  # noqa: BLE001 —— 目录读不到就如实缺省，不编能力清单
        cap_rows, cap_groups = [], []

    return {
        "tiers": rows,
        "member_limits": limits,
        "billing_enabled": False,
        "capabilities": cap_rows,
        "capability_groups": cap_groups,
        "capabilities_note": (
            "免费层是只读查询；Pro 含持续跟踪、个人复盘与高阶 API。"
            "标「兼容存量」的能力当前对免费账号仍开放，收紧需管理员显式调整。"
        ),
        "pro_contact": {
            "wechat": PRO_CONTACT_WECHAT,
            "purchase_note": (
                "AI 数据接口（Skill API）在支付宝 SkillPay / WorkBuddy 按周或按月购买，"
                "付款后拿到兑换码，登录本站在本页兑换即可开通 Pro；其他合作直接加微信。"
            ),
        },
        "note": "内测期不收费。Pro 可提交申请由管理员开通，或购买兑换码后自助兑换。",
        "apply_endpoint": "/api/pro/apply",
        "limits_note": "免费档上限由管理员在设置页调整, 此处为实时值。" if limits else "免费档上限暂时读不到(数据库不可用)。",
        "demo_note": "另有时限体验账号(受限较多), 由管理员按需开通。",
    }


# ── 用户侧 ──────────────────────────────────────────────────────────

@router.post("/pro/apply")
def apply_pro(
    body: ApplyRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """提交 Pro 申请。同一用户仅允许一条 pending。

    实现委托给 `submit_application`(与 `/api/profile/pro-apply` 共用, 行为完全等价)。
    """
    row = submit_application(db, user, reason=body.reason, contact=body.contact)
    return {
        "status": "pending",
        "application": _app_to_dict(row),
        "message": "申请已提交, 请等待人工审核。",
    }


@router.get("/pro/apply/status")
def apply_status(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """查自己最近一条 Pro 申请状态。"""
    row = (
        db.query(ProApplication)
        .filter(ProApplication.user_id == str(user.id))
        .order_by(ProApplication.created_at.desc(), ProApplication.id.desc())
        .first()
    )
    return {
        "role": user.role,
        "application": _app_to_dict(row) if row else None,
        "has_application": row is not None,
    }


# ── admin(owner only) ──────────────────────────────────────────────

@router.get("/pro/admin/applications")
@allow_cross_user  # C3(2026-09-18): owner-only(Depends(require_owner)) 的申请审核列表, 有意跨用户
def admin_list_applications(
    status: str = Query(default="", description="pending/approved/rejected, 空=全部"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """申请列表(owner)。默认按创建时间倒序。支持 offset 分页。"""
    q = db.query(ProApplication)
    s = (status or "").strip().lower()
    if s:
        if s not in ("pending", "approved", "rejected"):
            raise HTTPException(400, "status 必须是 pending/approved/rejected")
        q = q.filter(ProApplication.status == s)
    total_apps = q.count()
    rows = (
        q.order_by(ProApplication.created_at.desc(), ProApplication.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    pending_n = db.query(ProApplication).filter(ProApplication.status == "pending").count()
    return {
        "applications": [_app_to_dict(r) for r in rows],
        "pending_count": pending_n,
        "total": total_apps,
        "limit": limit,
        "offset": offset,
    }


@router.post("/pro/admin/approve")
def admin_approve(
    body: ReviewRequest,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """批准 Pro 申请: role→pro + 该用户 active key tier→pro。"""
    app_row = db.query(ProApplication).filter(ProApplication.id == body.application_id).first()
    if not app_row:
        raise HTTPException(404, "申请不存在")
    if app_row.status != "pending":
        raise HTTPException(400, f"申请已处理过(status={app_row.status}), 不可重复审核")

    target = db.query(User).filter(User.id == app_row.user_id).first()
    if not target:
        raise HTTPException(404, "申请关联用户不存在")

    refresh_tier_configs(db)
    target.role = "pro"
    app_row.status = "approved"
    app_row.reviewed_at = datetime.now(timezone.utc)
    app_row.reviewed_by = owner.username or ""
    app_row.review_note = (body.note or "")[:255]
    db.commit()

    keys_upgraded = _upgrade_user_keys_to_pro(db, str(target.id))

    logger.info(
        "Pro 申请批准 id=%s user=%s by=%s keys=%s",
        app_row.id, target.username, owner.username, keys_upgraded,
    )
    try:
        from src.web.api.audit import log_audit

        log_audit(
            db,
            owner,
            "pro_approve",
            detail=f"批准 Pro 申请 id={app_row.id} user={target.username} keys={keys_upgraded}",
        )
    except Exception:  # noqa: BLE001
        pass

    return {
        "status": "approved",
        "application": _app_to_dict(app_row),
        "user": {"id": str(target.id), "username": target.username, "role": target.role},
        "keys_upgraded": keys_upgraded,
        "daily_limit": TIER_DAILY_LIMIT["pro"],
    }


@router.post("/pro/admin/reject")
@allow_cross_user  # C3(2026-09-18): owner-only(Depends(require_owner)) 的申请驳回, 按 application_id 定位, 有意跨用户
def admin_reject(
    body: ReviewRequest,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """拒绝 Pro 申请。不改用户 role / key。"""
    app_row = db.query(ProApplication).filter(ProApplication.id == body.application_id).first()
    if not app_row:
        raise HTTPException(404, "申请不存在")
    if app_row.status != "pending":
        raise HTTPException(400, f"申请已处理过(status={app_row.status}), 不可重复审核")

    app_row.status = "rejected"
    app_row.reviewed_at = datetime.now(timezone.utc)
    app_row.reviewed_by = owner.username or ""
    app_row.review_note = (body.note or "")[:255]
    db.commit()

    logger.info(
        "Pro 申请拒绝 id=%s user=%s by=%s",
        app_row.id, app_row.username, owner.username,
    )
    try:
        from src.web.api.audit import log_audit

        log_audit(
            db,
            owner,
            "pro_reject",
            detail=f"拒绝 Pro 申请 id={app_row.id} user={app_row.username}",
        )
    except Exception:  # noqa: BLE001
        pass

    return {
        "status": "rejected",
        "application": _app_to_dict(app_row),
    }


class RegisterModeRequest(BaseModel):
    """注册模式切换请求(invite/open/closed)。与 users.RegisterModeRequest 同构。"""
    mode: str = Field(..., description="invite/open/closed")


@router.put("/admin/register-mode")
def admin_set_register_mode(
    body: RegisterModeRequest,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """切换注册模式(仅 owner):

    路径为 `PUT /api/admin/register-mode`(本 router 挂 /api), 实现委给
    `users.set_register_mode` —— 两条路径(/api/admin/... 与 /api/users/admin/...)
    共用同一实现与同一份 app_settings 写入。
    """
    from src.web.api.users import set_register_mode

    return set_register_mode(db, owner, body.mode)


@router.get("/pro/admin/expired")
@allow_cross_user  # C3(2026-09-18): owner-only(Depends(require_owner)) 的全局降级日志报表, 有意跨用户
def admin_expired_keys(
    days: int = Query(default=30, ge=1, le=365),
    limit: int = Query(default=200, ge=1, le=1000),
    _owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """已到期降级的 key 列表(近 N 天 tier_downgrade_logs)。"""
    from datetime import timedelta

    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        db.query(TierDowngradeLog)
        .filter(TierDowngradeLog.created_at >= since)
        .order_by(TierDowngradeLog.created_at.desc(), TierDowngradeLog.id.desc())
        .limit(limit)
        .all()
    )
    return {
        "days": days,
        "items": [
            {
                "id": r.id,
                "api_key_id": r.api_key_id,
                "key_prefix": r.key_prefix or "",
                "user_id": r.user_id,
                "from_tier": r.from_tier,
                "to_tier": r.to_tier,
                "from_daily_limit": r.from_daily_limit,
                "to_daily_limit": r.to_daily_limit,
                "reason": r.reason or "",
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
        "total_in_window": (
            db.query(TierDowngradeLog).filter(TierDowngradeLog.created_at >= since).count()
        ),
    }

# ── 兑换码路由（追加在文件末尾, 不动既有申请/审核契约）──────────────────

@router.post("/pro/redeem")
def redeem_pro_code(
    body: RedeemRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """当前登录用户兑换渠道兑换码 → 开通/续期 Pro。"""
    from src.core import pro_redeem

    out = pro_redeem.redeem(db, body.code, user)
    # P4a 商业漏斗：兑换/续费是服务端确切知道的事实，直接落一条事件（不推断付款）。
    try:
        from src.core import commercial_funnel as cf
        from src.db.session import get_write_engine

        cf.record_flow_event(
            get_write_engine(),
            event=("renew" if out.get("was_pro") else "redeem"),
            user_id=user.id,
            feature="pro",
            dedupe_key=f"server:redeem:pro:code:{out['code']}",
            props={"days": out.get("days"), "channel": out.get("channel") or ""},
        )
    except Exception:  # noqa: BLE001 - 归因失败不能影响兑换本身
        pass
    try:
        from src.web.api.audit import log_audit

        log_audit(db, user, "pro_redeem", detail=f"兑换 Pro 码 {out['code']} days={out['days']}")
    except Exception:  # noqa: BLE001
        pass
    return out


@router.post("/pro/admin/redeem-codes")
def admin_create_redeem_codes(
    body: CreateCodesRequest,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """owner 批量生成兑换码（**明文只在这里返回一次**）。"""
    from src.core import pro_redeem

    rows = pro_redeem.create_codes(
        db,
        count=body.count,
        days=body.days,
        channel=body.channel,
        note=body.note,
        actor=owner.username or "",
    )
    codes = [r.code for r in rows]
    try:
        from src.web.api.audit import log_audit

        log_audit(
            db,
            owner,
            "pro_redeem_create",
            detail=f"生成兑换码 {len(codes)} 个 days={body.days} channel={body.channel or '-'}",
        )
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "count": len(codes), "days": body.days, "channel": body.channel, "codes": codes}


@router.get("/pro/admin/redeem-codes")
def admin_list_redeem_codes(
    status: str = Query(default="", description="unused / used / void，空=全部"),
    limit: int = Query(default=100, ge=1, le=500),
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """owner 查看兑换码列表（含明文，便于客服核对）。"""
    from src.core import pro_redeem

    rows = pro_redeem.list_codes(db, status=status, limit=limit)
    return {
        "ok": True,
        "items": rows,
        "summary": {
            "unused": sum(1 for r in rows if r["status"] == "unused"),
            "used": sum(1 for r in rows if r["status"] == "used"),
            "void": sum(1 for r in rows if r["status"] == "void"),
        },
    }


@router.post("/pro/admin/grant")
def admin_grant_pro(
    body: GrantRequest,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """owner 人工开通 Pro（渠道对不上码/售后补偿）。"""
    from src.core import pro_redeem

    out = pro_redeem.grant(
        db, username=body.username, days=body.days, note=body.note, actor=owner.username or ""
    )
    try:
        from src.web.api.audit import log_audit

        log_audit(
            db,
            owner,
            "pro_grant",
            detail=f"人工开通 user={body.username} days={body.days} note={(body.note or '')[:80]}",
        )
    except Exception:  # noqa: BLE001
        pass
    return out

@router.post("/pro/admin/redeem-codes/{code_id}/void")
def admin_void_redeem_code(
    code_id: int,
    owner: User = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict:
    """作废未使用的兑换码（已使用的不能作废 —— 那会变成"付了钱没记录"）。"""
    from src.db.models import ProRedeemCode

    row = db.query(ProRedeemCode).filter(ProRedeemCode.id == code_id).first()
    if not row:
        raise HTTPException(404, "兑换码不存在")
    if row.status == "used":
        raise HTTPException(400, "该兑换码已被使用，不能作废")
    if row.status == "void":
        return {"ok": True, "id": row.id, "status": row.status}
    row.status = "void"
    db.commit()
    try:
        from src.web.api.audit import log_audit

        log_audit(db, owner, "pro_redeem_void", detail=f"作废兑换码 {row.code}")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "id": row.id, "code": row.code, "status": row.status}
