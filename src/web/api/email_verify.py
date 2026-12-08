"""邮箱验证码 API (2026-09-16)

- POST /api/auth/send-code: 发送 6 位数字验证码(5 分钟过期, 每邮箱每分钟 1 次)
- POST /api/auth/login-by-email: 邮箱 + 验证码登录
- 存储: `email_verify_code` 表（迁移 256）；2026-12-06 起不再用进程内 dict
  （多 worker 下「发码落 A、校验落 B」必然判失效，注册页必报验证码错误）
- SMTP 未配置时走开发模式: 验证码打印到日志
"""
from __future__ import annotations

import logging
import os
import random
import re
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.core.timezone import db_now_naive
from src.web.database import get_db
from src.web.models import User

router = APIRouter()
logger = logging.getLogger(__name__)

# 验证码配置
CODE_TTL_SECONDS = 300  # 5 分钟
SEND_COOLDOWN_SECONDS = 60  # 每邮箱每分钟 1 次
PURPOSES = ("register", "login", "reset")  # 2026-10-23: reset = 忘记密码

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


# ── 验证码存储（2026-12-06 从进程内 dict 改为落库）──────────────────────
# 生产是 WEB_WORKERS=4 的多进程：内存 dict 下「发码在 worker A、校验在 worker B」
# 必然判失效，注册/验证码登录都会报「验证码错误或已过期」。落库后跨进程一致。
MAX_ATTEMPTS = 10


def _normalize_email(email: str) -> str:
    """邮箱归一（小写 + 去空白）。发码与校验必须同一口径，否则永远对不上。"""
    return (email or "").strip().lower()


def generate_code() -> str:
    return f"{random.randint(0, 999999):06d}"


def _as_dt(v):
    """库里读出的时间可能是 datetime（PG）或字符串（SQLite）——统一成 naive datetime。

    SQLite 不认 TIMESTAMP 类型，返回 ISO 字符串；不归一就会在 `expires_at < now`
    上抛 TypeError（本次改造踩到）。
    """
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _code_hash(code: str, email: str, purpose: str) -> str:
    """sha256(code:email:purpose) —— 库里不落明文验证码。"""
    import hashlib

    return hashlib.sha256(f"{code}:{email}:{purpose}".encode("utf-8")).hexdigest()


def _session(db=None):
    """没显式传 db 时自己开一个（web 层允许直接用 SessionLocal）。"""
    if db is not None:
        return db, False
    from src.web.database import SessionLocal

    return SessionLocal(), True


def issue_code(db, email: str, purpose: str) -> str:
    """生成并落库一条验证码（覆盖同 (email,purpose) 的旧码），返回明文供发信使用。"""
    from sqlalchemy import text

    email_n = _normalize_email(email)
    code = generate_code()
    now = db_now_naive()  # 口径: UTC naive → 北京 naive（见 tests/test_timestamp_naive_unification）
    payload = {
        "email": email_n,
        "purpose": purpose,
        "code_hash": _code_hash(code, email_n, purpose),
        "created_at": now,
        "expires_at": now + timedelta(seconds=CODE_TTL_SECONDS),
    }
    db.execute(
        text(
            "INSERT INTO email_verify_code (email, purpose, code_hash, created_at, expires_at, used_at, attempts) "
            "VALUES (:email, :purpose, :code_hash, :created_at, :expires_at, NULL, 0) "
            "ON CONFLICT (email, purpose) DO UPDATE SET "
            "code_hash = EXCLUDED.code_hash, created_at = EXCLUDED.created_at, "
            "expires_at = EXCLUDED.expires_at, used_at = NULL, attempts = 0"
        ),
        payload,
    )
    # 顺手清掉一天前的过期行，避免表无限长（低频写，代价可忽略）
    db.execute(
        text("DELETE FROM email_verify_code WHERE expires_at < :cut"),
        {"cut": now - timedelta(days=1)},
    )
    db.commit()
    return code


def create_and_send_code(email: str, purpose: str, db=None) -> None:
    """生成验证码、落库、发送邮件。调用方已完成限流检查。"""
    sess, own = _session(db)
    try:
        code = issue_code(sess, email, purpose)
    finally:
        if own:
            sess.close()

    email_n = _normalize_email(email)
    purpose_label = {"register": "注册", "reset": "重置密码"}.get(purpose, "登录")
    subject = f"【数智分析 SIDA】{purpose_label}验证码"
    body = (
        f"您的{purpose_label}验证码是: {code}\n"
        f"有效期 {CODE_TTL_SECONDS // 60} 分钟。如非本人操作请忽略本邮件。"
    )
    ok = _send_email(email_n, subject, body)
    if not ok:
        # 发送失败时删掉刚写入的验证码，避免"以为发了其实没发"
        sess2, own2 = _session(db)
        try:
            from sqlalchemy import text

            sess2.execute(
                text("DELETE FROM email_verify_code WHERE email = :e AND purpose = :p"),
                {"e": email_n, "p": purpose},
            )
            sess2.commit()
        finally:
            if own2:
                sess2.close()
        if not all([os.getenv("SMTP_HOST"), os.getenv("SMTP_USER"), os.getenv("SMTP_PASS")]):
            # 配置问题 → 说实话, 别让用户"稍后重试"重试到天荒地老
            raise HTTPException(503, "邮件服务未配置, 请把邮箱发给管理员手工开通")
        raise HTTPException(500, "验证码发送失败, 请稍后重试")


def verify_code(email: str, purpose: str, code: str, db=None) -> bool:
    """校验验证码: 未过期 + 未使用 + 匹配 → 原子标记已用并返回 True。

    原子性靠 `UPDATE ... WHERE used_at IS NULL`：并发两次提交同一码，只有一次能成功。
    """
    from sqlalchemy import text

    email_n = _normalize_email(email)
    code = (code or "").strip()
    if not code:
        return False
    sess, own = _session(db)
    try:
        row = sess.execute(
            text(
                "SELECT code_hash, expires_at, used_at, attempts FROM email_verify_code "
                "WHERE email = :e AND purpose = :p"
            ),
            {"e": email_n, "p": purpose},
        ).fetchone()
        if not row:
            return False
        code_hash, expires_at, used_at, attempts = row
        now = db_now_naive()
        expires_at = _as_dt(expires_at)
        used_at = _as_dt(used_at)
        if used_at is not None or expires_at is None or expires_at < now:
            return False
        if (attempts or 0) >= MAX_ATTEMPTS:
            return False
        if not hmac_compare(str(code_hash), _code_hash(code, email_n, purpose)):
            sess.execute(
                text(
                    "UPDATE email_verify_code SET attempts = COALESCE(attempts, 0) + 1 "
                    "WHERE email = :e AND purpose = :p"
                ),
                {"e": email_n, "p": purpose},
            )
            sess.commit()
            return False
        res = sess.execute(
            text(
                "UPDATE email_verify_code SET used_at = :now "
                "WHERE email = :e AND purpose = :p AND used_at IS NULL"
            ),
            {"now": now, "e": email_n, "p": purpose},
        )
        sess.commit()
        return bool(res.rowcount)
    finally:
        if own:
            sess.close()


def hmac_compare(a: str, b: str) -> bool:
    import hmac as _hmac

    return _hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def check_send_cooldown(email: str, purpose: str, db=None) -> Optional[str]:
    """检查发送冷却（跨进程一致）。返回剩余秒数描述; 无限制返回 None。"""
    from sqlalchemy import text

    email_n = _normalize_email(email)
    sess, own = _session(db)
    try:
        row = sess.execute(
            text(
                "SELECT created_at FROM email_verify_code WHERE email = :e AND purpose = :p "
                "AND used_at IS NULL"
            ),
            {"e": email_n, "p": purpose},
        ).fetchone()
    finally:
        if own:
            sess.close()
    if not row or row[0] is None:
        return None
    created = _as_dt(row[0])
    if created is None:
        return None
    elapsed = (db_now_naive() - created).total_seconds()
    if elapsed < SEND_COOLDOWN_SECONDS:
        remain = int(SEND_COOLDOWN_SECONDS - elapsed) + 1
        return f"发送过于频繁, 请 {remain} 秒后再试"
    return None


def _dev_email_log_only() -> bool:
    """本地开发用: 没配 SMTP 时把验证码打到日志并**假装**发送成功(默认关闭)。

    生产**不得**开启 —— 否则又回到"用户以为发了, 其实只写日志"的老问题。
    """
    return os.getenv("EMAIL_DEV_LOG_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def _build_message(to: str, subject: str, body: str, sender: str):
    """构造验证码邮件。

    2026-12-08：原来只设 Subject/From/To，**没有 Date 头** —— QQ 邮箱网关把缺失的
    Date 显示成 `1970-01-01 07:59:59`（退信截图实测），既难看也容易被判垃圾邮件。
    同时补 Message-ID，正规邮件客户端才认这是"一封正常邮件"。
    """
    import email.utils as eu
    from email.mime.text import MIMEText

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = eu.formataddr(("数智分析 SIDA", sender))
    msg["To"] = to
    msg["Date"] = eu.formatdate(localtime=True)
    msg["Message-ID"] = eu.make_msgid(domain=sender.split("@")[-1] if "@" in sender else None)
    return msg


_MX_CACHE: dict[str, tuple[float, str | None]] = {}
_MX_CACHE_TTL = 3600.0


def _mx_records(domain: str, *, timeout: float = 3.0) -> list[str] | None:
    """用 DoH 查 MX。返回 MX 目标列表；`None` = 查不了（网络/解析器问题）。

    为什么不用 `socket.getaddrinfo`：生产容器的 DNS 被运营商劫持，
    **任何**域名都返回 A 记录（实测 `no-such-domain-xyz123.com` 也可解析），
    A 记录判断完全失效。MX 走 DoH(JSON) 才拿得到 NXDOMAIN 与真实 MX。
    """
    import json
    import urllib.parse
    import urllib.request

    url = "https://dns.alidns.com/resolve?" + urllib.parse.urlencode(
        {"name": domain, "type": "MX"}
    )
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            payload = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:  # noqa: BLE001 - 判不了就放过
        logger.warning("[email_verify] MX 查询失败(不拦) domain=%s: %s", domain, e)
        return None
    status = payload.get("Status")
    if status == 3:  # NXDOMAIN
        return []
    answers = payload.get("Answer") or []
    return [
        str(a.get("data", "")).split()[-1].rstrip(".")
        for a in answers
        if a.get("type") == 15 and a.get("data")
    ]


def domain_reject_reason(email_addr: str) -> str | None:
    """域名能不能收信。返回拒绝原因；None = 放过。

    判据是 **MX 记录**（DoH 查询，带 1 小时缓存）：
    - NXDOMAIN（Status=3）或无任何 MX → 拒绝，文案让用户检查地址；
    - MX 指向 `.`（RFC 7505 null MX）→ 拒绝（该域明确声明不收信）；
    - 查询本身失败（超时/网络）→ **放过**（宁可让供应商退信，也不能因网络抖动挡住真实注册）。
    """
    import time

    raw = (email_addr or "").strip()
    if "@" not in raw:  # 格式门在调用方（EMAIL_RE），这里不越权判格式
        return None
    domain = raw.rsplit("@", 1)[-1].strip().lower()
    if not domain:
        return None

    cached = _MX_CACHE.get(domain)
    now = time.time()
    if cached and now - cached[0] < _MX_CACHE_TTL:
        return cached[1]

    records = _mx_records(domain)
    reason: str | None = None
    if records is not None:
        if not records or records == ["."] or all(r in (".", "") for r in records):
            reason = "邮箱域名不存在或未配置邮件服务，请检查地址是否输错"
    _MX_CACHE[domain] = (now, reason)
    return reason


def _send_email(to: str, subject: str, body: str) -> bool:
    import smtplib

    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER")
    pwd = os.getenv("SMTP_PASS")
    if not all([host, user, pwd]):
        # 2026-09-19 修: 原来这里**无条件**返回 True("开发模式") —— 生产上没配 SMTP 时会
        # 静默假装发送成功(验证码只写进日志), 用户看到"已发送"却永远收不到, 只会以为是自己邮箱问题。
        # 现在: 只有**显式开了** EMAIL_DEV_LOG_ONLY(本地开发)才假装成功; 否则如实返回失败,
        # 让端点给出明确文案(配置问题不该说成"稍后重试")。
        if _dev_email_log_only():
            logger.info("[DEV] 验证码邮件 to=%s: %s", to, body)
            return True
        logger.error(
            "[email_verify] SMTP 未配置(SMTP_HOST/SMTP_USER/SMTP_PASS), 无法发送验证码邮件 to=%s —— "
            "生产环境必须配置邮件服务, 否则邮箱注册/验证码登录不可用", to,
        )
        return False

    try:
        msg = _build_message(to, subject, body, user)
        use_ssl = os.getenv("SMTP_SSL", "").strip().lower() in ("1", "true", "yes", "on")
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            server.ehlo()
            if server.has_extn("starttls"):
                server.starttls()
                server.ehlo()
        try:
            server.login(user, pwd)
            server.sendmail(user, [to], msg.as_string())
        finally:
            try:
                server.quit()
            except Exception:
                pass
        logger.info("[email_verify] 验证码邮件已发送 to=%s", to)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[email_verify] 邮件发送失败 to=%s: %s", to, e)
        return False


# ── 请求模型 ──────────────────────────────────────────────────────────


class SendCodeRequest(BaseModel):
    email: str
    purpose: str = "register"  # register | login


class LoginByEmailRequest(BaseModel):
    email: str
    code: str


# ── API ───────────────────────────────────────────────────────────────


@router.post("/send-code")
async def send_code(data: SendCodeRequest, request: Request, db: Session = Depends(get_db)):
    """发送邮箱验证码。purpose: register | login。"""
    email = _normalize_email(data.email)
    if not EMAIL_RE.fullmatch(email):
        raise HTTPException(400, "邮箱格式不正确")
    purpose = (data.purpose or "").strip().lower()
    if purpose not in PURPOSES:
        raise HTTPException(400, "purpose 必须是 register / login / reset")

    reject = domain_reject_reason(email)
    if reject:
        raise HTTPException(400, reject)

    locked_msg = check_send_cooldown(email, purpose, db=db)
    if locked_msg:
        raise HTTPException(429, locked_msg)

    create_and_send_code(email, purpose, db=db)
    return {"sent": True, "expire_in": CODE_TTL_SECONDS}


@router.post("/login-by-email")
async def login_by_email(
    data: LoginByEmailRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """邮箱验证码登录。验证通过后签发 JWT(格式同 /login)。用户不存在 404。"""
    # 延迟导入避免循环依赖(auth 模块在 register 中反向引用本模块)
    from src.web.api.auth import (
        create_token,
        get_user_by_email,
        normalize_email,
        set_auth_cookie,
        user_to_dict,
    )

    email = normalize_email(data.email)
    if not EMAIL_RE.fullmatch(email):
        raise HTTPException(400, "邮箱格式不正确")

    code = (data.code or "").strip()
    if not code:
        raise HTTPException(400, "请输入验证码")

    if not verify_code(email, "login", code, db=db):
        raise HTTPException(400, "验证码错误或已过期")

    user = get_user_by_email(db, email)
    if not user:
        raise HTTPException(404, "该邮箱未注册")
    if not user.is_active:
        raise HTTPException(403, "账号已禁用")

    ip = request.client.host if request.client else "unknown"
    tok = create_token(user)
    token, expires_at = tok

    # 设备限制: 与密码登录口径一致(session_id = JWT jti, 2026-10-23 修复)
    try:
        from src.core.permissions import record_session

        record_session(
            db, user, session_id=tok.jti, expires_at=expires_at,
            ip=ip, user_agent=request.headers.get("user-agent", ""),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[email_verify] record_session 失败(不阻断登录): %s", e)

    try:
        from src.web.api.audit import log_audit

        log_audit(db, user, "login", detail="邮箱验证码登录", ip=ip)
    except Exception:
        pass

    api_key_prefix: Optional[str] = None
    try:
        from src.web.models import SkillApiKey

        key_row = (
            db.query(SkillApiKey)
            .filter(SkillApiKey.user_id == user.id, SkillApiKey.status == "active")
            .order_by(SkillApiKey.created_at.desc())
            .first()
        )
        if key_row:
            api_key_prefix = key_row.key_prefix
    except Exception as e:  # noqa: BLE001
        logger.warning("[email_verify] 查询用户 API key 前缀失败(不阻断登录): %s", e)

    # P0(2026-09-18): 与密码登录一致, 同步下发 httpOnly JWT Cookie
    set_auth_cookie(response, request, token)

    return {
        "token": token,
        "expires_at": expires_at.isoformat(),
        "user": user_to_dict(user),
        "api_key_prefix": api_key_prefix,
    }


# ── 忘记密码(2026-10-23) ──────────────────────────────────────────────
# 复用 register/login 的验证码通道(purpose="reset"), 不新增短信/邮件实现。
# 安全约束: 不返回 token(不自动登录) —— 重置后必须用新密码重新登录,
# 同时 token_version += 1 使所有已签发 JWT 立即失效(与改密口径一致)。


class ResetPasswordByEmailRequest(BaseModel):
    email: str
    code: str
    new_password: str


PASSWORD_MIN_LEN = 8
PASSWORD_MAX_LEN = 128  # 上限防超长输入拖慢 scrypt


@router.post("/reset-password-by-email")
async def reset_password_by_email(
    data: ResetPasswordByEmailRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """邮箱验证码重置密码。成功不自动登录, 旧会话全部失效。"""
    from src.web.api.auth import get_user_by_email, hash_password

    email = _normalize_email(data.email)
    if not EMAIL_RE.fullmatch(email):
        raise HTTPException(400, "邮箱格式不正确")

    code = (data.code or "").strip()
    if not code:
        raise HTTPException(400, "请输入验证码")

    new_password = data.new_password or ""
    if len(new_password) < PASSWORD_MIN_LEN:
        raise HTTPException(400, f"新密码至少 {PASSWORD_MIN_LEN} 位")
    if len(new_password) > PASSWORD_MAX_LEN:
        raise HTTPException(400, f"新密码不能超过 {PASSWORD_MAX_LEN} 位")

    # 先校验验证码(消费一次性码), 再判断账号 —— 避免未持码的探测者枚举邮箱。
    if not verify_code(email, "reset", code, db=db):
        raise HTTPException(400, "验证码错误或已过期")

    user = get_user_by_email(db, email)
    if not user:
        raise HTTPException(404, "该邮箱未注册")
    if not user.is_active:
        raise HTTPException(403, "账号已禁用")

    user.password_hash = hash_password(new_password)
    user.token_version = (user.token_version or 0) + 1
    # 会话行同步清理: token_version 已能让旧 JWT 失效, 这里删行是为了
    # 「在线设备」列表立刻干净, 不给用户看到已失效的僵尸设备。
    try:
        from src.core.permissions import mark_session_revoked
        from src.db.models import UserSession

        for row in db.query(UserSession).filter(UserSession.user_id == user.id).all():
            mark_session_revoked(db, row.session_id, row.expires_at)
            db.delete(row)
    except Exception as e:  # noqa: BLE001 - 清理失败不阻断重置
        logger.warning("[email_verify] 重置密码后清理会话失败(不阻断): %s", e)

    db.commit()

    ip = request.client.host if request.client else ""
    try:
        from src.web.api.audit import log_audit

        log_audit(db, user, "reset_password_by_email", detail="邮箱验证码重置密码", ip=ip)
    except Exception:  # noqa: BLE001 - 审计失败不阻断
        pass

    return {
        "success": True,
        "message": "密码已重置, 请用新密码登录",
        # 显式声明: 不签发 token, 前端必须切回密码登录
        "auto_login": False,
    }
