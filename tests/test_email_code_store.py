"""邮箱验证码存储（跨进程一致性）单测 —— 2026-12-06 的注册报错修复。

背景：验证码原来存在**进程内 dict**，生产 `WEB_WORKERS=4` 时「发码落 worker A、
校验落 worker B」必然判「验证码错误或已过期」——注册页收得到邮件但填进去必报错。
这里用两条独立 session（模拟两个进程）验证落库后的一致性。
"""
from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.core.timezone import db_now_naive
from src.web.api import email_verify as ev
from src.web.migrations import _m256_email_verify_code

EMAIL = "worker-a@example.com"


@pytest.fixture()
def maker():
    eng = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    with eng.begin() as conn:
        _m256_email_verify_code(conn)
    return sessionmaker(bind=eng)


def test_code_issued_in_one_session_verifies_in_another(maker):
    """核心回归：发码与校验在**不同 session**（不同 worker）也必须成功。"""
    a = maker()
    try:
        code = ev.issue_code(a, EMAIL, "register")
    finally:
        a.close()

    b = maker()
    try:
        assert ev.verify_code(EMAIL, "register", code, db=b) is True
    finally:
        b.close()


def test_code_is_one_time(maker):
    s = maker()
    try:
        code = ev.issue_code(s, EMAIL, "register")
        assert ev.verify_code(EMAIL, "register", code, db=s) is True
        # 第二次（哪怕没换 session）必须失败 —— 一次性
        assert ev.verify_code(EMAIL, "register", code, db=s) is False
    finally:
        s.close()


def test_wrong_code_increments_attempts_and_never_passes(maker):
    s = maker()
    try:
        correct = ev.issue_code(s, EMAIL, "register")
        wrong = "000000" if correct != "000000" else "111111"
        assert ev.verify_code(EMAIL, "register", wrong, db=s) is False
        row = s.execute(
            sa.text("SELECT attempts FROM email_verify_code WHERE email=:e"), {"e": EMAIL}
        ).fetchone()
        assert row[0] == 1
        # 正确码仍可用（错一次不作废，但计次）
        assert ev.verify_code(EMAIL, "register", correct, db=s) is True
    finally:
        s.close()


def test_expired_code_rejected(maker):
    s = maker()
    try:
        code = ev.issue_code(s, EMAIL, "register")
        past = db_now_naive() - timedelta(seconds=1)
        s.execute(
            sa.text("UPDATE email_verify_code SET expires_at=:p WHERE email=:e"),
            {"p": past, "e": EMAIL},
        )
        s.commit()
        assert ev.verify_code(EMAIL, "register", code, db=s) is False
    finally:
        s.close()


def test_reissue_replaces_old_code(maker):
    s = maker()
    try:
        first = ev.issue_code(s, EMAIL, "register")
        second = ev.issue_code(s, EMAIL, "register")
        if first != second:  # 百万分之一概率撞码，撞了就只验新码
            assert ev.verify_code(EMAIL, "register", first, db=s) is False
        assert ev.verify_code(EMAIL, "register", second, db=s) is True
    finally:
        s.close()


def test_purpose_isolation(maker):
    """注册码不能用来重置密码/登录。"""
    s = maker()
    try:
        code = ev.issue_code(s, EMAIL, "register")
        assert ev.verify_code(EMAIL, "login", code, db=s) is False
        assert ev.verify_code(EMAIL, "reset", code, db=s) is False
        assert ev.verify_code(EMAIL, "register", code, db=s) is True
    finally:
        s.close()


def test_cooldown_is_cross_session(maker):
    """冷却也必须跨进程：否则多 worker 下等于没有限流。"""
    a = maker()
    try:
        ev.issue_code(a, EMAIL, "register")
    finally:
        a.close()

    b = maker()
    try:
        msg = ev.check_send_cooldown(EMAIL, "register", db=b)
        assert msg and "秒后再试" in msg
    finally:
        b.close()

    # 把创建时间拨回 2 分钟前 → 冷却解除
    c = maker()
    try:
        old = db_now_naive() - timedelta(seconds=120)
        c.execute(
            sa.text("UPDATE email_verify_code SET created_at=:t WHERE email=:e"),
            {"t": old, "e": EMAIL},
        )
        c.commit()
        assert ev.check_send_cooldown(EMAIL, "register", db=c) is None
    finally:
        c.close()


def test_code_stored_as_hash_not_plaintext(maker):
    s = maker()
    try:
        code = ev.issue_code(s, EMAIL, "register")
        stored = s.execute(
            sa.text("SELECT code_hash FROM email_verify_code WHERE email=:e"), {"e": EMAIL}
        ).scalar()
        assert stored and code not in str(stored) and len(str(stored)) == 64
    finally:
        s.close()


def test_message_has_date_and_message_id():
    """2026-12-08 实测：缺 Date 头时 QQ 网关显示 1970-01-01，且更容易被判垃圾邮件。"""
    msg = ev._build_message("u@example.com", "主题", "正文", "sender@qq.com")
    assert msg["Date"] and "1970" not in str(msg["Date"])
    assert msg["Message-ID"] and "@" in str(msg["Message-ID"])
    import email.header
    import email.utils

    # 中文显示名会被 RFC2047 编码（=?utf-8?b?...?=），解码后再断言
    raw_name, addr = email.utils.parseaddr(str(msg["From"]))
    name = str(email.header.make_header(email.header.decode_header(raw_name)))
    assert "数智分析" in name and "SIDA" in name
    assert addr == "sender@qq.com"


def test_domain_reject_for_nxdomain(monkeypatch):
    """生产容器 DNS 被劫持：任何域名都能解析出 A 记录（实测 no-such-domain-xyz123.com 也能），
    所以判据必须是 **MX**（DoH）。这里桩掉 `_mx_records` 返回空（=NXDOMAIN/无 MX）。"""
    monkeypatch.setattr(ev, "_mx_records", lambda d, **k: [])
    ev._MX_CACHE.clear()
    assert ev.domain_reject_reason("capfix3@sida-probe.example.com") is not None


def test_domain_accepts_real_mx(monkeypatch):
    monkeypatch.setattr(ev, "_mx_records", lambda d, **k: ["mx1.qq.com", "mx2.qq.com"])
    ev._MX_CACHE.clear()
    assert ev.domain_reject_reason("someone@qq.com") is None


def test_domain_reject_null_mx(monkeypatch):
    """RFC 7505 null MX（example.com 就是）：明确声明不收信。"""
    monkeypatch.setattr(ev, "_mx_records", lambda d, **k: ["."])
    ev._MX_CACHE.clear()
    assert ev.domain_reject_reason("a@example.com") is not None


def test_domain_check_fails_open_when_lookup_unavailable(monkeypatch):
    """DoH 查询本身失败必须放过（否则网络抖动会挡掉真实注册）。"""
    monkeypatch.setattr(ev, "_mx_records", lambda d, **k: None)
    ev._MX_CACHE.clear()
    assert ev.domain_reject_reason("someone@qq.com") is None


def test_domain_check_result_is_cached(monkeypatch):
    calls = {"n": 0}

    def fake(domain, **k):
        calls["n"] += 1
        return ["mx.qq.com"]

    monkeypatch.setattr(ev, "_mx_records", fake)
    ev._MX_CACHE.clear()
    ev.domain_reject_reason("a@qq.com")
    ev.domain_reject_reason("b@qq.com")
    assert calls["n"] == 1  # 同域第二次走缓存


def test_domain_check_ignores_email_without_at():
    assert ev.domain_reject_reason("not-an-email") is None
