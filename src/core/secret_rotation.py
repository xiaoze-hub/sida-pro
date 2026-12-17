"""JWT 密钥自动轮换 (P0 安全加固, 2026-09-18)

设计:
- 轮换策略: 每 90 天自动生成新 JWT_SECRET
- 旧 secret 在 grace period(默认 7 天, 可配置 SECRET_ROTATION_GRACE_DAYS)内仍可验证
- 轮换记录落 audit_logs(action=rotate_jwt_secret)
- 手动触发: POST /api/admin/rotate-secrets (owner only, 见 src/web/api/admin_secrets.py)

存储(AppSettings):
- jwt_secret              : 当前签名密钥(与 auth_tokens 共用同一 key)
- jwt_secret_previous     : JSON 数组 [{"secret","rotated_at","expires_at"}, ...]
- jwt_secret_rotated_at   : ISO8601 上次轮换时间(无则视为从未轮换)

约束:
- env JWT_SECRET(>=32B) 被 pin 时无法通过轮换改变签发密钥 → 自动/手动轮换跳过并说明
- 密钥、历史环、时间与审计同一主库事务提交；签发和验签不保留进程副本。
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# AppSettings keys
JWT_SECRET_KEY = "jwt_secret"
JWT_PREVIOUS_KEY = "jwt_secret_previous"
JWT_ROTATED_AT_KEY = "jwt_secret_rotated_at"

# 轮换策略
ROTATION_INTERVAL_DAYS = int(os.getenv("SECRET_ROTATION_INTERVAL_DAYS", "90"))
# grace period: 旧 secret 可验签窗口。默认 7 天(远大于 12h token TTL, 覆盖跨周末会话)
GRACE_PERIOD_DAYS = int(os.getenv("SECRET_ROTATION_GRACE_DAYS", "7"))

JOB_ID = "jwt_secret_rotation"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def _env_secret_pinned() -> bool:
    """env JWT_SECRET 是否处于生效状态(>=32 字节, 与 auth_tokens 口径一致)。"""
    env_secret = os.getenv("JWT_SECRET") or ""
    return len(env_secret.encode("utf-8")) >= 32


def _valid_records(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[secret_rotation] jwt_secret_previous 非法 JSON, 已忽略")
        return []
    if not isinstance(items, list):
        return []
    now = _utc_now()
    valid = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("secret"), str) or not item["secret"]:
            continue
        expiry = _parse_iso(item.get("expires_at"))
        if expiry is not None and now < expiry:
            valid.append(item)
    return valid


def get_previous_records() -> list[dict]:
    from src.db.models import AppSettings
    from src.db.session import WriteSessionLocal

    with WriteSessionLocal() as db:
        row = db.query(AppSettings).filter_by(key=JWT_PREVIOUS_KEY).first()
        return _valid_records(row.value if row else None)


def get_grace_secrets() -> list[str]:
    return [r["secret"] for r in get_previous_records()]


def get_last_rotated_at() -> datetime | None:
    from src.db.models import AppSettings
    from src.db.session import WriteSessionLocal

    with WriteSessionLocal() as db:
        row = db.query(AppSettings).filter_by(key=JWT_ROTATED_AT_KEY).first()
        return _parse_iso(row.value if row else None)


def days_until_next_rotation() -> float | None:
    """距下次应轮换的天数; 从未轮换返回 0.0(应尽快轮换); 失败 None。"""
    last = get_last_rotated_at()
    if last is None:
        return 0.0
    due = last + timedelta(days=ROTATION_INTERVAL_DAYS)
    delta = (due - _utc_now()).total_seconds() / 86400.0
    return max(0.0, delta)


def _rotate(actor: str, grace_days: int | None, *, only_if_due: bool) -> dict | None:
    from sqlalchemy import text

    from src.db.dialect import insert_ignore_sql
    from src.db.models import AppSettings, AuditLog
    from src.db.session import WriteSessionLocal

    if _env_secret_pinned():
        return {"rotated": False, "reason": "env JWT_SECRET 已 pin(>=32B), 已跳过",
                "grace_days": 0, "previous_count": 0}

    grace = max(0, GRACE_PERIOD_DAYS if grace_days is None else int(grace_days))
    with WriteSessionLocal.begin() as db:
        # 保证首轮也有稳定的锁目标。占位行在提交前即被覆盖，不发布空值。
        db.execute(text(insert_ignore_sql("app_settings", ["key", "value"])), {
            "key": JWT_SECRET_KEY, "value": "",
        })
        current = db.query(AppSettings).filter_by(key=JWT_SECRET_KEY).with_for_update().one()
        # 一定在取得行锁后重新读，不能使用另一个 worker 提交前的到期判断或历史环。
        stamp = db.query(AppSettings).filter_by(key=JWT_ROTATED_AT_KEY).first()
        last = _parse_iso(stamp.value if stamp else None)
        now = _utc_now()
        if only_if_due and current.value and last and now < last + timedelta(days=ROTATION_INTERVAL_DAYS):
            return None

        history = db.query(AppSettings).filter_by(key=JWT_PREVIOUS_KEY).first()
        records = _valid_records(history.value if history else None) if grace else []
        expires_at = now + timedelta(days=grace)
        if grace and current.value:
            records = [r for r in records if r["secret"] != current.value]
            records.append({"secret": current.value, "rotated_at": _iso(now),
                            "expires_at": _iso(expires_at)})
        records = records[-5:]
        if history is None:
            history = AppSettings(key=JWT_PREVIOUS_KEY, description="JWT历史密钥(轮换grace period, JSON)")
            db.add(history)
        if stamp is None:
            stamp = AppSettings(key=JWT_ROTATED_AT_KEY, description="JWT密钥上次轮换时间(UTC ISO)")
            db.add(stamp)
        history.value = json.dumps(records, ensure_ascii=False)
        stamp.value = _iso(now)
        current.value = secrets.token_hex(32)
        current.description = "JWT签名密钥(轮换生成)"
        detail = (
            f"JWT_SECRET 已轮换 actor={actor}, grace={grace}d, "
            f"旧密钥可验证至 {_iso(expires_at) if grace else '(立即失效)'}"
        )
        db.add(AuditLog(user_id=None, username="", action="rotate_jwt_secret", detail=detail, ip=""))

    logger.info("[secret_rotation] %s", detail)
    return {
        "rotated": True, "reason": "ok", "grace_days": grace, "previous_count": len(records),
        "rotated_at": _iso(now), "grace_expires_at": _iso(expires_at) if grace else None,
    }


def rotate_jwt_secret(actor: str = "system", grace_days: int | None = None) -> dict:
    """手动轮换不受调度周期限制。失败时不要将含密钥的 SQL 参数带入日志或响应。"""
    try:
        result = _rotate(actor, grace_days, only_if_due=False)
    except Exception:
        raise RuntimeError("JWT 密钥轮换失败，请检查主库与审计状态") from None
    assert result is not None
    return result


def maybe_auto_rotate(force: bool = False) -> dict | None:
    if _env_secret_pinned():
        return None
    try:
        return _rotate("scheduler", None, only_if_due=not force)
    except Exception:
        logger.error("[secret_rotation] 自动轮换失败，请检查主库与审计状态")
        return None


def _auto_rotate_job() -> None:
    maybe_auto_rotate()


def get_rotation_status() -> dict:
    """供 admin 状态查询(不含 secret 明文)。"""
    last = get_last_rotated_at()
    prev = get_previous_records()
    return {
        "interval_days": ROTATION_INTERVAL_DAYS,
        "grace_days": GRACE_PERIOD_DAYS,
        "last_rotated_at": _iso(last) if last else None,
        "days_until_next": days_until_next_rotation(),
        "grace_secret_count": len(prev),
        "env_pinned": _env_secret_pinned(),
        "grace_expires_at": [r.get("expires_at") for r in prev],
    }


def register_rotation_job(scheduler) -> bool:
    """把每日到期检查 job 注册到**传入的现有** APScheduler 实例。

    模式对齐 auction_pool.register_cron / alerting.register_disk_check_job:
    复用现有调度器, 禁止新开; 注册时顺带检查一次是否到期(进程重启后不空转 90 天)。
    """
    if scheduler is None or not hasattr(scheduler, "add_job"):
        return False

    try:
        from apscheduler.triggers.interval import IntervalTrigger

        try:
            from src.core.timezone import _get_app_tz
            tz = _get_app_tz()
        except Exception:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("Asia/Shanghai")

        scheduler.add_job(
            _auto_rotate_job,
            IntervalTrigger(days=1, timezone=tz),
            id=JOB_ID,
            name="JWT密钥轮换",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        logger.info(
            "[secret_rotation] 已注册 JWT 密钥轮换 job: 每日检查，周期 %d 天 (grace %d 天)",
            ROTATION_INTERVAL_DAYS, GRACE_PERIOD_DAYS,
        )
        # 进程启动时补一次到期检查(距上次轮换已超 90 天则立即轮换)
        try:
            maybe_auto_rotate(force=False)
        except Exception as e:  # noqa: BLE001
            logger.warning("[secret_rotation] 启动到期检查失败: %s", e)
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("[secret_rotation] 轮换 job 注册失败: %s", e)
        return False
