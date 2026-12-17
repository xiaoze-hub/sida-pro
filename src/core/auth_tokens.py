"""JWT 令牌与密钥(中立层, KI-039 第二阶段, 2026-09-09)。

从 `src/web/api/auth.py` 下沉: `get_jwt_secret` / `create_token` / `decode_token`
是纯认证原语, core 侧(startup_check / wechat_bot_worker)也要用, 不应依赖 Web 层。

密钥解析顺序: env `JWT_SECRET` → `AppSettings.jwt_secret`(缺则生成并落库)。

P0(2026-09-18)密钥轮换: decode 支持多 secret 验证(当前 + grace period 内的旧密钥)。
新 token 一律用当前 secret 签发; 旧 token 在旧 secret 过期前仍可验证。
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from src.db import session
from src.db.dialect import insert_ignore_sql
from src.db.models import AppSettings, User

logger = logging.getLogger(__name__)

JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "12"))
# 管理端 token 的有效期比用户短: 后台是高危面, 会话窗口越小越好。
ADMIN_JWT_EXPIRE_HOURS = int(os.getenv("ADMIN_JWT_EXPIRE_HOURS", "4"))
# JWT 受众(2026-11-03 管理面隔离): 用户面与 admin 面各签各的, 互不认对方的 token。
AUD_USER = "user"
AUD_ADMIN = "admin"
JWT_SECRET_KEY = "jwt_secret"
AUTH_TOKEN_VERSION_KEY = "auth_token_version"

# 仅记录配置告警，不保存任何密钥或验签结果。
_warned_short_env = False


def invalidate_jwt_secret_cache() -> None:
    """兼容旧调用方；数据库密钥已无进程级缓存。"""


def _pinned_secret() -> str | None:
    global _warned_short_env
    value = os.getenv("JWT_SECRET")
    if value and len(value.encode("utf-8")) >= 32:
        return value
    if value and not _warned_short_env:
        logger.warning("JWT_SECRET 不足 32 字节，已忽略并改用主库密钥")
        _warned_short_env = True
    return None


def _read_keyring() -> tuple[str, str | None]:
    """一次主库 SELECT 取得同一提交的当前密钥和历史环，不依赖通知或 TTL。"""
    from src.core.secret_rotation import JWT_PREVIOUS_KEY

    query = select(AppSettings.key, AppSettings.value).where(
        AppSettings.key.in_((JWT_SECRET_KEY, JWT_PREVIOUS_KEY))
    )
    with session.WriteSessionLocal() as db:
        rows = dict(db.execute(query).all())
        if JWT_SECRET_KEY not in rows:
            # 首次启动多个 worker 可能同时读空；只认唯一约束下实际写入的值。
            try:
                db.execute(text(insert_ignore_sql("app_settings", ["key", "value", "description"])), {
                    "key": JWT_SECRET_KEY, "value": secrets.token_hex(32),
                    "description": "JWT签名密钥(自动生成)",
                })
                db.commit()
            except SQLAlchemyError:
                # 首次写入失败时，SQL 异常可能携带绑定的密钥值。
                raise RuntimeError("JWT 当前密钥不可用") from None
            rows = dict(db.execute(query).all())
    if not rows.get(JWT_SECRET_KEY):
        raise RuntimeError("JWT 当前密钥不可用")
    return rows[JWT_SECRET_KEY], rows.get(JWT_PREVIOUS_KEY)


def get_jwt_secret() -> str:
    """签发只用环境固定值或主库已提交的当前密钥。"""
    return _pinned_secret() or _read_keyring()[0]


def get_admin_jwt_secret() -> str:
    """管理端 JWT 的独立签名密钥。

    为什么必须独立: 原来全站一个 secret, 普通用户的 token 与 owner 的只差 DB 里
    `role` 一个字段 —— 任何一处漏写 `require_owner`(实测 86 处手写点)就是提权口。
    拆开后用户面 token 在 admin 面**验签直接失败**, 与前端/路由怎么藏无关。

    解析顺序: env `ADMIN_JWT_SECRET`(>=32 字节) → 由用户 secret 派生
    `sha256(JWT_SECRET + "|admin-token-v1")`。派生兜底是为了让没配新 env 的部署
    也不至于把管理端锁死; 但**生产建议显式配置**, 这样轮换用户 secret 不会连带
    踢掉管理员会话。
    """
    env_secret = (os.getenv("ADMIN_JWT_SECRET") or "").strip()
    if len(env_secret.encode("utf-8")) >= 32:
        return env_secret
    return hashlib.sha256(f"{get_jwt_secret()}|admin-token-v1".encode("utf-8")).hexdigest()


def get_verification_secrets() -> list[str]:
    """签发与验签共用主库快照；显式固定密钥时无需访问数据库。"""
    from src.core.secret_rotation import _valid_records

    pinned = _pinned_secret()
    if pinned:
        return [pinned]
    current, raw = _read_keyring()
    return [current, *(item["secret"] for item in _valid_records(raw))]


class TokenResult(tuple):
    """`(token, expires_at)` 二元组, 额外携带 `jti` / `payload`。

    2026-10-23 P0(设备限制失效): 会话表此前用 `token[:32]` 当 session_id ——
    JWT 头部恒为 `{"alg":"HS256","typ":"JWT"}`, 前 32 字符全平台完全相同,
    所有用户所有设备覆写同一行, `enforce_device_limit` 永远看不到多行。
    现以 payload 的 `jti`(每次签发唯一)作 session_id。

    继承 tuple 是为保持既有 `token, expires_at = create_token(user)` 调用不破
    (仓库大量测试/调用点这么解包), 同时允许 `create_token(user).jti` 取值。
    """

    # 不声明 __slots__: tuple 子类因此获得 __dict__, 才能挂 jti/token 属性。
    token: str
    expires_at: datetime
    jti: str
    payload: dict

    def __new__(cls, token: str, expires_at: datetime, jti: str, payload: dict) -> "TokenResult":
        obj = super().__new__(cls, (token, expires_at))
        obj.token = token
        obj.expires_at = expires_at
        obj.jti = jti
        obj.payload = payload
        return obj


def create_token(user: User, expires_hours: int = JWT_EXPIRE_HOURS) -> TokenResult:
    """创建 JWT token, 含 user_id + role + ver(踢人用)。始终用当前 secret 签发。

    返回 `TokenResult`: 可解包为 `(token, expires_at)`, 也可直接取 `.jti` /
    `.payload`(设备会话表用 jti 作唯一 session_id)。
    """
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=expires_hours)
    jti = secrets.token_hex(16)
    payload = {
        "exp": expires_at,
        "iat": now,
        "sub": user.id,
        "username": user.username,
        "role": user.role,
        "jti": jti,
        "ver": user.token_version,
        "aud": AUD_USER,
    }
    token = jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)
    return TokenResult(token, expires_at, jti, payload)


def create_admin_token(user: User, expires_hours: int = ADMIN_JWT_EXPIRE_HOURS) -> TokenResult:
    """签发**管理端** token(aud=admin, 独立 secret)。

    只能在确认 `user.role == "owner"` 之后调用。与用户 token 的差别:
    - 用 `get_admin_jwt_secret()` 签名 → 用户面 secret 验不过;
    - payload 带 `aud=admin`, `decode_admin_token` 会强制校验;
    - 有效期更短(默认 4h)。
    """
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=expires_hours)
    jti = secrets.token_hex(16)
    payload = {
        "exp": expires_at,
        "iat": now,
        "sub": user.id,
        "username": user.username,
        "role": user.role,
        "jti": jti,
        "ver": user.token_version,
        "aud": AUD_ADMIN,
    }
    token = jwt.encode(payload, get_admin_jwt_secret(), algorithm=JWT_ALGORITHM)
    return TokenResult(token, expires_at, jti, payload)


def decode_admin_token(token: str) -> dict | None:
    """只解**管理端** token: 独立 secret + 强制 `aud=admin`。

    用户 token 在这里必然失败(密钥不同), 因此"用户越权打管理接口"在网络层就被挡掉,
    与前端是否隐藏入口无关。
    """
    if not token:
        return None
    try:
        return jwt.decode(
            token,
            get_admin_jwt_secret(),
            algorithms=[JWT_ALGORITHM],
            audience=AUD_ADMIN,
        )
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


def session_id_from_payload(payload: dict | None) -> str | None:
    """从 JWT payload 取会话 id(jti)。缺失/空 → None(老 token 无 jti)。

    调用方必须把 None 当「无法判定」处理(fail-open), 不得因此拒绝请求。
    """
    if not payload:
        return None
    jti = payload.get("jti")
    if not jti:
        return None
    return str(jti)


def decode_token(token: str) -> dict | None:
    """解码 JWT, 失败返回 None。

    P0(2026-09-18): 依次尝试当前 secret 与 grace period 内的旧 secret,
    保证轮换窗口内已签发 token 不掉线。过期 token 直接返回 None(与 secret 无关)。
    """
    if not token:
        return None
    for secret in get_verification_secrets():
        try:
            # verify_aud=False 是**必须**的: PyJWT 在 token 带 aud 而 decode 没给
            # audience 时会直接抛 InvalidAudienceError。用户面 token 自 2026-11-03 起
            # 带 `aud=user`(为与 admin 面区分), 不关掉这项校验会让所有新签发的用户
            # token 一律"登录已过期"(实测: 打开后 5 个用例立刻报 401)。
            # 受众隔离由密钥分离保证(admin 面用独立 secret), 不靠这一项。
            return jwt.decode(
                token, secret, algorithms=[JWT_ALGORITHM], options={"verify_aud": False}
            )
        except jwt.ExpiredSignatureError:
            return None
        except jwt.InvalidTokenError:
            continue
    return None


def principal_from_payload(payload: dict | None) -> dict:
    """JWT payload → request.state.user 的统一形状。

    用户 id 在 sub 字段(create_token); 历史上限流/审计两处中间件各写各的
    取法, 限流处取了不存在的 user_id claim → 分桶恒按 IP, 已登录互拖。
    """
    if not payload:
        return {}
    return {
        "user_id": payload.get("sub") or payload.get("user_id"),
        "username": payload.get("username") or "",
        "role": payload.get("role") or "",
    }
