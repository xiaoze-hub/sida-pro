"""试用额度用尽 → 402「联系购买pro」引导（2026-12-11 渠道口径）。

渠道方明确：支付宝只能卖代码、平台不许内嵌联系方式，所以试用上限时的
**接口文案**就是唯一的转化入口 —— agent 会把 message 转给用户。

钉住：
- 402（不是 429/403），载荷带 `code=PRO_REQUIRED`、`message` 含「联系购买pro」、微信与兑换入口；
- 游客 10 次/24h 用尽、日配额用尽、档位不足三条路径一致；
- 微信可通过 env `PRO_CONTACT_WECHAT` 覆盖（默认 Aisino19645927）。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.web.api import skills_gateway as gw


def _assert_upsell(exc: HTTPException, *, hint_kw: str = "联系购买pro") -> dict:
    assert exc.status_code == 402, exc.status_code
    detail = exc.detail
    assert isinstance(detail, dict), detail
    assert detail["code"] == "PRO_REQUIRED"
    assert hint_kw in detail["message"]
    assert detail["wechat"] == gw.PRO_CONTACT_WECHAT
    assert detail["upgrade_url"] == "/tiers"
    assert "微信" in detail["hint"]
    # 统一失败信封只透白名单字段 → pro_guide 必须带上同样的信息
    assert detail["pro_guide"]["wechat"] == detail["wechat"]
    assert detail["pro_guide"]["upgrade_url"] == "/tiers"
    assert exc.headers.get("X-Pro-Required") == "1"
    return detail


def test_guest_limit_returns_402_upsell(monkeypatch):
    gw._guest_ip_counts.clear()
    monkeypatch.setattr(gw, "GUEST_DAILY_LIMIT", 2)
    gw._check_guest_rate("1.2.3.4")
    gw._check_guest_rate("1.2.3.4")
    with pytest.raises(HTTPException) as ei:
        gw._check_guest_rate("1.2.3.4")
    detail = _assert_upsell(ei.value)
    assert detail["guest_daily_limit"] == 2
    assert ei.value.headers.get("Retry-After")


def test_daily_quota_returns_402_upsell(monkeypatch):
    gw._MEM_DAY.clear()
    # 关掉 Redis 分支，走内存兜底
    monkeypatch.setattr(gw, "_redis_client", lambda: None)
    gw._check_rate_limit("hash-demo", daily_limit=1, tier="free")
    with pytest.raises(HTTPException) as ei:
        gw._check_rate_limit("hash-demo", daily_limit=1, tier="free")
    detail = _assert_upsell(ei.value)
    assert detail["daily_limit"] == 1


def test_tier_gate_returns_402_with_skill_name():
    # free 档调 pro skill → 402 购买引导（不是 403 沉默拒绝）
    with pytest.raises(HTTPException) as ei:
        gw._check_skill_tier("get_decision_pioneer", type("Row", (), {"tier": "free"})())
    detail = _assert_upsell(ei.value)
    assert detail["skill"] == "get_decision_pioneer"
    assert detail["need_tier"] == "pro"


def test_contact_is_configurable(monkeypatch):
    monkeypatch.setenv("PRO_CONTACT_WECHAT", "wx_test_123")
    # 常量在 import 时求值；这里验证 helper 用的是模块常量，可被部署环境改
    monkeypatch.setattr(gw, "PRO_CONTACT_WECHAT", "wx_test_123")
    with pytest.raises(HTTPException) as ei:
        gw._raise_pro_required("联系购买pro")
    assert ei.value.detail["wechat"] == "wx_test_123"
