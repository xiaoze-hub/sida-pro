"""Pro 兑换码（2026-12-11）。

## 为什么要有兑换码

支付宝 SkillPay / WorkBuddy 的渠道规则（2026-12-11 与渠道方确认）：

- **只卖代码**：付款后发一串兑换码，平台侧不能直接给站内开权限；
- **不许在商品页内嵌联系方式**，所以"买了怎么找我开通"必须由官网/站内承接；
- 用户试用额度到上限时，接口直接返回「联系购买pro」文案，由 agent 转述。

于是闭环变成：渠道购买 → 拿到兑换码 → 站内 `/tiers` 兑换（或管理员代兑）→ Pro(N 天) → 到期自动降 free。

## 口径

- 一码一用：`status=unused → used` 在**行锁**内完成（PG `SELECT ... FOR UPDATE`），并发兑换只有一个成功；
- 续费叠加：现有 `expires_at` 未过期时从它往后加天数，不吞掉剩余时长；
- `days=0` 视为无效（避免"兑换成功但立刻过期"）；
- 兑换不碰其他账号：只能给**当前登录用户**开通（管理员代兑走 `/api/pro/admin/grant`）。
"""
from __future__ import annotations

import logging
import secrets
from datetime import timedelta
from typing import Any, Sequence

from fastapi import HTTPException
from sqlalchemy.orm import Session

from src.core.timezone import db_now_naive
from src.db.models import ProRedeemCode, SkillApiKey, User

logger = logging.getLogger(__name__)

#: 去掉易混字符（0/O、1/I/L），方便买家手抄与客服核对
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_PREFIX = "SIDA"
DEFAULT_DAYS = 30
MAX_DAYS = 3660
MAX_BATCH = 200


def normalize_code(raw: str) -> str:
    """统一成 `SIDA-XXXXX-XXXXX`：去空格、转大写、只保留字母数字与连字符。"""
    s = "".join(ch for ch in str(raw or "").strip().upper() if ch.isalnum() or ch == "-")
    return s


def _rand_block(n: int = 5) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(n))


def generate_plain_code() -> str:
    return f"{CODE_PREFIX}-{_rand_block()}-{_rand_block()}"


def create_codes(
    db: Session,
    *,
    count: int = 1,
    days: int = DEFAULT_DAYS,
    channel: str = "",
    note: str = "",
    actor: str = "",
) -> list[ProRedeemCode]:
    """批量生成兑换码（明文返回一次，落库保存）。"""
    count = max(1, min(int(count or 1), MAX_BATCH))
    days = int(days or DEFAULT_DAYS)
    if days <= 0 or days > MAX_DAYS:
        raise HTTPException(400, f"有效天数必须在 1~{MAX_DAYS} 之间")

    now = db_now_naive()
    made: list[ProRedeemCode] = []
    for _ in range(count):
        # 极小概率碰撞：重试 5 次
        for attempt in range(5):
            code = generate_plain_code()
            exists = db.query(ProRedeemCode.id).filter(ProRedeemCode.code == code).first()
            if not exists:
                break
        else:  # pragma: no cover - 概率极低
            raise HTTPException(500, "兑换码生成冲突，请重试")
        row = ProRedeemCode(
            code=code,
            channel=(channel or "")[:32],
            days=days,
            status="unused",
            note=(note or "")[:255],
            created_by=(actor or "")[:64],
            created_at=now,
        )
        db.add(row)
        made.append(row)
    db.commit()
    for row in made:
        db.refresh(row)
    return made


def _lock_row(db: Session, code: str) -> ProRedeemCode | None:
    """按码取行；PG 下加行锁（SQLite 不支持 FOR UPDATE，直接查）。"""
    q = db.query(ProRedeemCode).filter(ProRedeemCode.code == code)
    try:
        if db.get_bind().dialect.name == "postgresql":
            q = q.with_for_update()
    except Exception:  # noqa: BLE001 - 方言判断失败就退化成普通查询
        pass
    return q.first()


def redeem(db: Session, raw_code: str, user: User) -> dict[str, Any]:
    """当前登录用户兑换 → 开通/续期 Pro。返回兑换结果（含到期时间）。"""
    code = normalize_code(raw_code)
    if not code or len(code) < 8:
        raise HTTPException(400, "兑换码格式不正确")

    # 传进来的 user 可能来自**另一个会话**(FastAPI 依赖各自开 Session) → 必须在本次会话里重取,
    # 否则 user.role 的修改是游离对象上的脏写, 提交后角色仍是 member(2026-12-11 单测实测)。
    target = db.query(User).filter(User.id == str(user.id)).first()
    if target is None:
        raise HTTPException(404, "当前用户不存在")
    user = target

    row = _lock_row(db, code)
    if row is None:
        raise HTTPException(404, "兑换码无效，请核对后重试")
    if row.status == "used":
        raise HTTPException(400, "该兑换码已被使用")
    if row.status != "unused":
        raise HTTPException(400, "该兑换码已作废")

    days = int(row.days or 0)
    if days <= 0:  # pragma: no cover - 建码时已拦
        raise HTTPException(400, "兑换码有效天数异常，请联系客服")

    # P4a 商业漏斗：兑换前是否已是 Pro/owner —— 只用于区分「兑换」与「续费」事实，
    # **不**推断支付结果（站外渠道是否真付款，平台看不到）。
    was_pro = (user.role or "").strip().lower() in ("owner", "pro")

    now = db_now_naive()
    # 续费叠加：从当前最晚到期时间往后加，不吞掉剩余时长
    base = now
    existing = (
        db.query(SkillApiKey)
        .filter(SkillApiKey.user_id == str(user.id), SkillApiKey.status == "active")
        .all()
    )
    for k in existing:
        if k.expires_at and k.expires_at > base:
            base = k.expires_at
    expires_at = base + timedelta(days=days)

    conn_limit = _pro_daily_limit(db)
    for k in existing:
        k.tier = "pro"
        k.daily_limit = conn_limit
        k.expires_at = expires_at

    if (user.role or "").strip().lower() not in ("owner", "pro"):
        user.role = "pro"

    row.status = "used"
    row.redeemed_by_user_id = str(user.id)
    row.redeemed_username = (user.username or "")[:64]
    row.redeemed_at = now
    db.commit()

    logger.info("Pro 兑换码已使用 code=%s user=%s days=%s expires=%s", code, user.username, days, expires_at)
    return {
        "ok": True,
        "code": code,
        "days": days,
        "channel": row.channel or "",
        "expires_at": expires_at.isoformat() if expires_at else None,
        "role": user.role,
        "keys_upgraded": len(existing),
        "daily_limit": conn_limit,
        "was_pro": was_pro,
    }


def grant(
    db: Session,
    *,
    username: str,
    days: int = DEFAULT_DAYS,
    note: str = "",
    actor: str = "",
) -> dict[str, Any]:
    """管理员**人工开通**（渠道对不上码/售后补偿时用），不走兑换码。"""
    uname = str(username or "").strip()
    if not uname:
        raise HTTPException(400, "请填写用户名")
    days = int(days or DEFAULT_DAYS)
    if days <= 0 or days > MAX_DAYS:
        raise HTTPException(400, f"有效天数必须在 1~{MAX_DAYS} 之间")

    user = db.query(User).filter(User.username == uname).first()
    if not user:
        raise HTTPException(404, f"用户不存在: {uname}")

    now = db_now_naive()
    keys: Sequence[SkillApiKey] = (
        db.query(SkillApiKey)
        .filter(SkillApiKey.user_id == str(user.id), SkillApiKey.status == "active")
        .all()
    )
    base = now
    for k in keys:
        if k.expires_at and k.expires_at > base:
            base = k.expires_at
    expires_at = base + timedelta(days=days)
    limit = _pro_daily_limit(db)
    for k in keys:
        k.tier = "pro"
        k.daily_limit = limit
        k.expires_at = expires_at
    if (user.role or "").strip().lower() != "owner":
        user.role = "pro"
    db.commit()

    logger.info("Pro 人工开通 user=%s days=%s by=%s note=%s", uname, days, actor, (note or "")[:80])
    return {
        "ok": True,
        "username": uname,
        "days": days,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "keys_upgraded": len(keys),
        "daily_limit": limit,
        "note": (note or "")[:255],
    }


def _pro_daily_limit(db: Session) -> int:
    """Pro 档日限：先读 `tier_configs`，再读「免费档」面板覆盖，最后内置兜底。

    ⚠️ 不能 import `src.web.api.skills_gateway` —— core 反向依赖 web 会被 B4.1 门禁拦
    （`test_w41_core_web_dependency`）。这里直接读同一份数据源（表 + free_tier 配置）。
    """
    try:
        from src.db.models import TierConfig

        row = db.query(TierConfig).filter(TierConfig.tier_name == "pro").first()
        if row is not None and row.daily_limit and int(row.daily_limit) > 0:
            return int(row.daily_limit)
    except Exception:  # noqa: BLE001 — 配置表不可用就用兜底
        pass
    try:
        from src.core import free_tier

        lim = (free_tier.tier_limits(db) or {}).get("pro") or {}
        if isinstance(lim.get("daily_limit"), int) and lim["daily_limit"] > 0:
            return int(lim["daily_limit"])
    except Exception:  # noqa: BLE001
        pass
    return 5000


def list_codes(db: Session, *, status: str = "", limit: int = 100) -> list[dict[str, Any]]:
    q = db.query(ProRedeemCode)
    if status:
        q = q.filter(ProRedeemCode.status == status)
    rows = q.order_by(ProRedeemCode.id.desc()).limit(max(1, min(int(limit), 500))).all()
    return [
        {
            "id": r.id,
            "code": r.code,
            "channel": r.channel or "",
            "days": r.days,
            "status": r.status,
            "note": r.note or "",
            "created_by": r.created_by or "",
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "redeemed_username": r.redeemed_username or "",
            "redeemed_at": r.redeemed_at.isoformat() if r.redeemed_at else None,
        }
        for r in rows
    ]
