"""Skill Gateway — 对外开放 skill 的 HTTP API(2026-09-15)。

设计(任务清单 Phase 1 + 统一身份 2026-09-16):
- `POST /api/keys` 手机号/微信标识领 AppKey(PG 落库, key_hash + 额度 + 状态)
- `POST /api/skills/{name}/run` 三通道鉴权后执行 skill, **只返回结果字段, skill 原文绝不外泄**
  - API Key(`X-API-Key`): channel='api'
  - JWT(`Authorization: Bearer`, 无 API Key 时): channel='web', 与该用户 key 共享配额
  - 游客(无 key 无 JWT): channel='guest', IP 24h 滑动窗口 10 次, 仅 free 档 skill
- Redis 限流: `skill_quota:{key}:{day}` 免费 100/天, `skill_burst:{key}:{minute}` 20/分
- 计量: `skill_usage` 表(channel + user_id)
- 新人 trial: 10 天 500 次/天

红线:
- 密钥不进代码/日志; key_hash 用 sha256+盐
- 只开放白名单工具(行情/技术/资金等); 持仓/自选/通知/网页抓取等禁止
- LLM 工具只回结构化结果, 不回 prompt 原文
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.agents.chat.registry import CHAT_TOOL_REGISTRY
from src.core import skill_data_quality as sdq
from src.core.client_ip import UNKNOWN_IP, normalize_client_ip
from src.core.db_safe import safe_rollback
from src.core.skill_labels import is_known_label, label_for
from src.web.api._scope import allow_cross_user  # C3(2026-09-18): 见各豁免点理由
from src.web.cache.biz_cache import biz_cache
from src.web.database import get_db
from src.web.models import SkillApiKey, SkillUsage
from src.core.timezone import db_naive_from_utc, db_now_naive

logger = logging.getLogger(__name__)
router = APIRouter(tags=["skill-gateway"])

# 盐: 环境变量优先; 未配置时生成随机盐(仅本进程有效)并告警。
# P2(audit-20260915): 禁止回落硬编码常量 —— 硬编码盐等于 key_hash 可被离线彩虹表碰撞。
_KEY_SALT = os.getenv("SKILL_KEY_SALT", "")
# 盐是"临时盐"还是"固定盐": 只有固定盐签发的 key 才能跨进程/跨重启验证。
# 2026-09-20 生产事故复盘: 未设 SKILL_KEY_SALT ⇒ **每个 worker 进程各自随机** ⇒ 同一把 key
# 请求落在不同 worker 上时而 200 时而 401(实测同一 key 同一端点 6 次请求 401/200 交替),
# 重启后更是永久 401。此前只打了一条 warning, 结果**没有任何人发现** —— 静默降级必须升级为显式拒绝。
_SALT_IS_EPHEMERAL = not _KEY_SALT
if _SALT_IS_EPHEMERAL:
    _KEY_SALT = secrets.token_hex(16)
    logger.error(
        "SKILL_KEY_SALT 未配置 → 已用进程内随机盐(仅本进程有效)。"
        "此时**拒绝签发新 key**(签发即不可用); 请设置 SKILL_KEY_SALT 后重启。"
        "症状: 同一把 key 时而 200 时而 401, 重启后永久 401。"
    )

# ── 注册防刷(P1, audit-20260915) ─────────────────────────────────────
# 2026-11-03: 原来的"每小时 5 次 + 进程内内存计数"被实测绕过 —— 攻击者把同一把
# guest key 分发到 8 台云主机轮询, key 被冻后立刻换个 IP 再领、或换把新 key 继续。
# 现改为**同 IP 30 分钟只能领 1 把**(见 _check_key_issue_ip), 计数放 biz_cache
# (L1+L2), 多 worker 共享。内存版在重启/多进程下等于没有, 已删除。


# 登录用户自助建 key / 轮换盐的限流: 5 次/小时, 按 user_id。
# 与匿名签发口分开: 这里有 JWT 可追溯, 且有"泄露后轮换"的正常需求, 不能用 1/30min。
_AUTHED_KEY_MAX_PER_HOUR = 5
_AUTHED_KEY_WINDOW_S = 3600
_authed_key_hits: dict[str, list[float]] = {}
_authed_key_lock = threading.Lock()


def _check_authed_key_rate(user_id: str) -> None:
    now = time.monotonic()
    with _authed_key_lock:
        hits = [t for t in _authed_key_hits.get(user_id, []) if now - t < _AUTHED_KEY_WINDOW_S]
        if len(hits) >= _AUTHED_KEY_MAX_PER_HOUR:
            _authed_key_hits[user_id] = hits
            retry_in = int(_AUTHED_KEY_WINDOW_S - (now - hits[0])) + 1
            raise HTTPException(429, f"操作过于频繁, 请 {retry_in} 秒后重试", headers={"Retry-After": str(retry_in)})
        hits.append(now)
        _authed_key_hits[user_id] = hits


def _client_ip(request: Request) -> str:
    """真实客户端 IP。

    必须走限流中间件那套判定: 只有直连 peer 是 loopback/私网(可信反代)时才认
    X-Forwarded-For, 否则用 peer 本身 —— 直接读 `request.client.host` 在 nginx 后面
    拿到的是 127.0.0.1, 按 IP 限流会变成"全局一个桶"(实测 2026-11-03)。
    """
    from src.web.middleware import _get_client_ip

    return _get_client_ip(request)


# ── 游客试用(统一身份 2026-09-16): IP 级限流, 每天最多 10 次 ──────────
_guest_ip_counts: dict[str, list[float]] = {}
_guest_lock = threading.Lock()
GUEST_DAILY_LIMIT = 10
_GUEST_WINDOW_SEC = 86400  # 24h 滑动窗口


def _check_guest_rate(ip: str) -> None:
    """游客 IP 24h 滑动窗口, 每 IP 最多 GUEST_DAILY_LIMIT 次。超限 429。

    进程内滑动窗口(线程安全), 重启清零; 按真实 IP(XFF 感知)计数。
    """
    now = time.monotonic()
    with _guest_lock:
        hits = [t for t in _guest_ip_counts.get(ip, []) if now - t < _GUEST_WINDOW_SEC]
        if len(hits) >= GUEST_DAILY_LIMIT:
            _guest_ip_counts[ip] = hits
            # 2026-12-11: 游客试用用尽 = 渠道定义的"试用期到上限" → 直接给购买引导
            _raise_pro_required(
                f"试用次数已用尽（游客 {GUEST_DAILY_LIMIT} 次/24h），{PRO_UPSELL_MSG}",
                retry_after=str(_GUEST_WINDOW_SEC),
                guest_daily_limit=GUEST_DAILY_LIMIT,
            )
        hits.append(now)
        _guest_ip_counts[ip] = hits

# ── 开放白名单 ──────────────────────────────────────────────────────
# Phase 1: 只开放行情/技术/资金/新闻类; 个人数据与 SSRF 面一律禁止
OPEN_SKILLS: dict[str, dict[str, Any]] = {
    # name: {tier_min: free|trial|pro, slow: bool}
    "get_stock_quote": {"tier_min": "free", "slow": False},
    "get_technical_analysis": {"tier_min": "free", "slow": False},
    "get_main_intent": {"tier_min": "free", "slow": False},
    # 2026-09-18 老板口径: 数智决策三指标(机构活跃度+GS+L2主力净流入 TQ口径)为 pro 档,
    # **不在免费层级**(游客/免费 key 一律 403)。可用 owner 的「免费档」面板下调回来。
    "get_decision_pioneer": {"tier_min": "pro", "slow": False},
    "get_rally_analysis": {"tier_min": "free", "slow": False},
    "get_capital_flow": {"tier_min": "free", "slow": False},
    "get_market_news": {"tier_min": "free", "slow": False},
    "get_kline_patterns": {"tier_min": "free", "slow": False},
    # 2026-09-18: 集合竞价池(9:25 竞价数据)同为 pro 档, 不在免费层级
    "get_auction_data": {"tier_min": "pro", "slow": False},
    "get_sentiment_cycle": {"tier_min": "free", "slow": False},
    "get_market_anomalies": {"tier_min": "free", "slow": False},
    "get_northbound": {"tier_min": "free", "slow": False},
    "get_hot_stocks": {"tier_min": "free", "slow": False},
    "get_main_flow_compare": {"tier_min": "free", "slow": False},
    "get_opportunities": {"tier_min": "free", "slow": False},
    "get_strategy_signals": {"tier_min": "free", "slow": False},
    "get_fundamentals_detail": {"tier_min": "free", "slow": False},
    "get_forecast": {"tier_min": "pro", "slow": True},
    "get_delta_series": {"tier_min": "pro", "slow": True},
    "get_orderbook": {"tier_min": "pro", "slow": True},
    "get_event_catalyst": {"tier_min": "pro", "slow": True},
    "get_intent_explain": {"tier_min": "pro", "slow": True},
    "get_factor_ic_report": {"tier_min": "pro", "slow": True},
    # 聚合体检报告: 并发拉行情+逐笔主力+技术面+资金四档, 输出旧版 watchlist 富报告模板
    "get_stock_report": {"tier_min": "free", "slow": False},
}

# 明确禁止外放(个人数据 / SSRF / 账号依赖)
BLOCKED_SKILLS = {
    "get_portfolio", "get_watchlist", "get_notifications", "get_stock_suggestions",
    "get_web_content", "tdx_wenda", "get_irm_qa",
    # 2026-10-22 采集层: 写本人提案行(个人数据), 且它只对内网登录态有意义 → 不外放
    "note_new_dimension",
}

# 档位默认日限/突发/匀速 —— 硬编码兜底; 生产以 tier_configs 表为准(任务3.2)。
# refresh_tier_configs(db) 会按表覆盖这些 dict(30s 缓存, 改表后新请求热生效)。
TIER_DAILY_LIMIT = {"trial": 500, "free": 100, "pro": 5000}

# ── 付费引导（2026-12-11 渠道口径）────────────────────────────────────
# 支付宝 SkillPay / WorkBuddy 的规则：**只卖代码**（兑换码），商品页不许内嵌联系方式，
# 也开不了站内权限。所以试用额度用尽时，接口直接把「联系购买pro」作为可读文案返回，
# agent 会把它转给用户；购买后由用户在 /tiers 兑换（或管理员人工开通）。
PRO_CONTACT_WECHAT = (os.getenv("PRO_CONTACT_WECHAT") or "Aisino19645927").strip()
PRO_UPSELL_MSG = "联系购买pro"
PRO_UPSELL_URL = "/tiers"


def pro_required_payload(message: str = PRO_UPSELL_MSG, **extra: Any) -> dict:
    """402 结构化载荷：AI agent 可直接读出 message/微信/兑换入口。"""
    guide = {
        "wechat": PRO_CONTACT_WECHAT,
        "upgrade_url": PRO_UPSELL_URL,
        "hint": f"加微信 {PRO_CONTACT_WECHAT} 购买兑换码，登录后到站内「账户方案」页兑换即可开通 Pro",
    }
    payload: dict[str, Any] = {
        "code": "PRO_REQUIRED",
        "message": message,
        # `src/web/response.py` 的统一失败信封只透白名单字段；`pro_guide` 是其中一个，
        # 所以微信/兑换入口必须同时放在这里，否则到客户端只剩一句 message。
        "pro_guide": guide,
        **guide,
    }
    payload.update(extra)
    return payload


def _raise_pro_required(
    message: str = PRO_UPSELL_MSG,
    *,
    retry_after: str | None = None,
    **extra: Any,
) -> None:
    headers: dict[str, str] = {"X-Pro-Required": "1"}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    raise HTTPException(status_code=402, detail=pro_required_payload(message, **extra), headers=headers)
TIER_RANK = {"free": 0, "trial": 1, "pro": 2}
TRIAL_DAYS = 10

# 档位 burst / 匀速(次/分) — 同上, 可被 tier_configs 热更新
TIER_BURST = {"trial": 50, "free": 30, "pro": 100}
TIER_REFILL_PER_MIN = {"trial": 20, "free": 15, "pro": 60}

# ── 档位配置热更新(任务3.2) ─────────────────────────────────────────
_TIER_CFG_TTL_S = 30.0  # 改表后最多 30s 新请求生效
_tier_cfg_lock = threading.Lock()
_tier_cfg_loaded_at = 0.0


def refresh_tier_configs(db: Session | None = None) -> None:
    """从 tier_configs 表刷新 TIER_* 常量(带短 TTL 缓存)。

    - 表空/异常时保持当前(硬编码默认)值, 不阻断请求
    - db=None 时自建 SessionLocal; 失败静默
    - 本函数可在任意有/无 db 的路径调用, 是热更新的唯一入口
    """
    global _tier_cfg_loaded_at
    now = time.time()
    with _tier_cfg_lock:
        if now - _tier_cfg_loaded_at < _TIER_CFG_TTL_S:
            return
        own = None
        if db is None:
            try:
                from src.db.session import SessionLocal as _SL

                own = _SL()
                db = own
            except Exception as e:  # noqa: BLE001
                logger.debug("refresh_tier_configs: 无法建 session, 用默认: %r", e)
                return
        try:
            from src.db.models import TierConfig

            rows = db.query(TierConfig).all()
            for r in rows:
                t = (r.tier_name or "").strip().lower()
                if t not in TIER_DAILY_LIMIT:
                    continue
                try:
                    if r.daily_limit and int(r.daily_limit) > 0:
                        TIER_DAILY_LIMIT[t] = int(r.daily_limit)
                    if r.burst_limit and int(r.burst_limit) > 0:
                        TIER_BURST[t] = int(r.burst_limit)
                    scope = r.skill_scope or {}
                    if isinstance(scope, dict) and scope.get("refill_per_min"):
                        TIER_REFILL_PER_MIN[t] = int(scope["refill_per_min"])
                except (TypeError, ValueError) as ve:
                    logger.warning("tier_configs 行非法 tier=%s: %r", t, ve)

            # B3(2026-09-29): 「免费档」面板(同一份 KV)的 tier_limits **覆盖优先** ——
            # 未配置时为空 dict, 行为与收编前完全一致(tier_configs 表 / 硬编码兜底)。
            try:
                from src.core import free_tier

                for t, lim in (free_tier.tier_limits(db) or {}).items():
                    if t not in TIER_DAILY_LIMIT:
                        continue
                    if isinstance(lim.get("daily_limit"), int) and lim["daily_limit"] > 0:
                        TIER_DAILY_LIMIT[t] = int(lim["daily_limit"])
                    if isinstance(lim.get("burst_limit"), int) and lim["burst_limit"] > 0:
                        TIER_BURST[t] = int(lim["burst_limit"])
                    if isinstance(lim.get("refill_per_min"), int) and lim["refill_per_min"] > 0:
                        TIER_REFILL_PER_MIN[t] = int(lim["refill_per_min"])
            except Exception as fe:  # noqa: BLE001 —— 配置层故障不该打断档位限额读取
                logger.debug("tier_limits(KV) 覆盖失败, 保持表/默认值: %r", fe)

            _tier_cfg_loaded_at = now
        except Exception as e:  # noqa: BLE001
            logger.debug("refresh_tier_configs 失败, 保持硬编码默认: %r", e)
        finally:
            if own is not None:
                try:
                    own.close()
                except Exception:  # noqa: BLE001
                    pass

# 风险提示(合规: 所有返回强制带)
RISK_DISCLAIMER = (
    "本结果由算法/数据源生成, 仅供参考, 不构成任何投资建议; "
    "股市有风险, 入市需谨慎。"
)

# 投顾红线词(Phase 3.1): 输出含这些词时强制追加免责 + 记录
# 只做"追加提示+审计", 不改写业务结论(避免误伤技术指标描述)
_ADVISORY_RED_FLAGS = (
    "买入", "卖出", "建议买", "建议卖", "必涨", "必跌", "稳赚",
    "保证收益", "稳赚不赔", "翻倍", "翻几倍", "无风险",
    "满仓", "清仓", "抄底", "逃顶", "跟单",
)
_RED_LINE_NOTE = (
    "【合规提示】结果含可能被理解为投资建议的表述, 已按投顾红线处理: "
    "本内容仅为数据/算法输出, 不构成买卖建议。"
)


def _compliance_wrap(result: str) -> tuple[str, list[str]]:
    """扫描红线词, 命中则追加合规提示; 返回 (结果, 命中词列表)。"""
    hits = [w for w in _ADVISORY_RED_FLAGS if w in (result or "")]
    if not hits:
        return result, []
    wrapped = f"{result}\n\n{_RED_LINE_NOTE}"
    return wrapped, hits


# ── 输出格式渲染(2026-09-24): html / json 两态 ─────────────────────
# 默认 html(美化模板, 内嵌结构化 JSON); 可选 json(纯结构化)。
# raw 恒为纯文本, 向后兼容老客户端读 result 当文本的场景。

def _html_escape(s: str) -> str:
    """转义 HTML 特殊字符, 防止正文里的 <>& 破坏模板或注入。"""
    return (
        s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


# ── 逐字段解析(2026-09-24): 把各 skill 的自然语言文本拆成结构化字段 ──
# 格式以实测稳定格式为准(见 SKILL.md 6.2), 解析失败返回 None 回退整段排版。

def _parse_main_intent(text: str) -> dict | None:
    """get_main_intent → 主力净额/超大单/大单/参与度/买占/阶段/竞价/筹码峰/获利/成本带。

    门槛: 必须命中「主力净流入/流出」主结构才解析, 否则返回 None。
    (否则 rally 等文本里的「主力净-68552万」「买占76%」弱字段会被误吞,
    渲染成残缺的主力意图卡 —— 2026-09-24 实测坑。)
    """
    import re as _re
    if not _re.search(r"主力净(流入|流出)", text):
        return None
    # 四档口径特征(中单/小单)是 get_capital_flow 的文本 → 让位给资金流向解析器
    if "中单" in text or "小单" in text:
        return None
    try:
        out: dict = {"_type": "main_intent"}
        m = _re.search(r"主力净(流入|流出)\s*([+-]?[\d.]+[亿万])", text)
        if m:
            direction, val = m.group(1), m.group(2)
            if direction == "流出":
                out["主力净额"] = val if val.startswith("-") else "-" + val
            else:
                out["主力净额"] = val if val.startswith("+") else "+" + val
        m = _re.search(r"超大单([+-][\d.]+[亿万])", text)
        if m:
            out["超大单"] = m.group(1)
        m = _re.search(r"/大单([+-][\d.]+[亿万])", text)
        if m:
            out["大单"] = m.group(1)
        m = _re.search(r"参与度(\d+%)", text)
        if m:
            out["参与度"] = m.group(1)
        m = _re.search(r"买占(\d+%)", text)
        if m:
            out["买占"] = m.group(1)
        m = _re.search(r"阶段\[(.+?)\]", text)
        if m:
            out["阶段"] = m.group(1)
        m = _re.search(r"竞价([+-][\d.]+[亿万])", text)
        if m:
            out["竞价"] = m.group(1)
        m = _re.search(r"筹码峰([\d.]+)", text)
        if m:
            out["筹码峰"] = m.group(1)
        m = _re.search(r"获利(\d+%)", text)
        if m:
            out["获利"] = m.group(1)
        m = _re.search(r"成本带([\d.]+-[\d.]+)", text)
        if m:
            out["成本带"] = m.group(1)
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_technical(text: str) -> dict | None:
    """get_technical_analysis → 趋势/MACD/RSI/支撑位/压力位/K线形态。"""
    if not text.startswith("技术面"):
        return None
    try:
        body = text.split("技术面", 1)[1].lstrip("：: ")
        out: dict = {"_type": "technical"}
        for part in [p.strip() for p in body.split("，")]:
            if " " in part:
                k, _, v = part.partition(" ")
                out[k] = v
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_capital_flow(text: str) -> dict | None:
    """get_capital_flow → 主力净额(含占比)/超大单/大单/中单/小单。"""
    if "资金流向" not in text and "主力净" not in text:
        return None
    try:
        import re as _re
        out: dict = {"_type": "capital_flow"}
        m = _re.search(r"主力净(流入|流出)\s*([+-]?[\d.]+[亿万])(?:（占比([+-]?[\d.]+%)）)?", text)
        if m:
            direction, val = m.group(1), m.group(2)
            if direction == "流出":
                out["主力净额"] = val if val.startswith("-") else "-" + val
            else:
                out["主力净额"] = val if val.startswith("+") else "+" + val
            if m.group(3):
                out["占比"] = m.group(3)
        for k, pat in (("超大单", r"超大单([+-][\d.]+[亿万])"),
                       ("大单", r"大单([+-][\d.]+[亿万])"),
                       ("中单", r"中单([+-][\d.]+[亿万])"),
                       ("小单", r"小单([+-][\d.]+[亿万])")):
            mm = _re.search(pat, text)
            if mm:
                out[k] = mm.group(1)
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_quote(text: str) -> dict | None:
    """get_stock_quote → 价格/涨跌幅/成交量。"""
    import re as _re
    m = _re.search(r"价格\s*([\d.]+)[，,]\s*涨跌幅\s*([+-]?[\d.]+)%[，,]\s*成交量\s*([\d.]+)", text)
    if not m:
        return None
    price, chg, vol = m.group(1), m.group(2), m.group(3)
    try:
        vol_fmt = f"{float(vol):,.0f}"
    except ValueError:
        vol_fmt = vol
    chg_f = float(chg)
    return {
        "_type": "quote",
        "价格": price,
        "涨跌幅": f"+{chg}%" if chg_f > 0 else f"{chg}%",
        "成交量": vol_fmt,
    }


def _classify_num(val: str) -> str:
    """按数值正负返回涨跌配色类 up/down/flat(国内: 涨红跌绿)。"""
    s = val.strip()
    if s.startswith("-") or s.startswith("流出"):
        return "down"
    if s.startswith("+") or s.startswith("流入"):
        return "up"
    # 阶段文案含"派发/流出"视为偏空, "吸筹/流入"偏多(仅用于 stage 底色, 非投资判断)
    return "flat"


def _fmt_amount(text: str) -> tuple[str, str] | None:
    """把 '-685,522,901元' 类金额转成 (换算大字, 原值)。失败返回 None。"""
    import re as _re
    m = _re.search(r"([+-]?[\d,]+(?:\.\d+)?)\s*元", text)
    if not m:
        return None
    raw = m.group(0)
    try:
        v = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    sign = "-" if v < 0 else "+"
    av = abs(v)
    if av >= 1e8:
        big = f"{sign}{av / 1e8:.2f}亿"
    elif av >= 1e4:
        big = f"{sign}{av / 1e4:.0f}万"
    else:
        big = f"{sign}{av:.0f}元"
    return big, raw


def _parse_flow_compare(text: str) -> dict | None:
    """get_main_flow_compare → 一致性/发散幅度/两源净额/说明。"""
    import re as _re
    if "双源对比" not in text and "一致性" not in text:
        return None
    try:
        out: dict = {"_type": "flow_compare"}
        m = _re.search(r"一致性[:：]\s*([\d.]+/100)", text)
        if m:
            out["一致性"] = m.group(1)
        m = _re.search(r"发散幅度[:：]\s*([\d.]+%)", text)
        if m:
            out["发散幅度"] = m.group(1)
        for key, pat in (("腾讯逐笔", r"腾讯逐笔[:：]\s*主力净额\s*([+-]?[\d,]+(?:\.\d+)?元)"),
                         ("同花顺L2", r"同花顺L2[:：]\s*主力净额\s*([+-]?[\d,]+(?:\.\d+)?元)")):
            m = _re.search(pat, text)
            if m:
                out[key] = m.group(1)
        m = _re.search(r"说明[:：]\s*([^\n]+)", text)
        if m:
            out["说明"] = m.group(1).strip()
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_rally(text: str) -> dict | None:
    """get_rally_analysis → 概览(现价/段数/真拉升/疑似出货/全天主力净) + 段落列表。"""
    import re as _re
    if "拉升段分析" not in text:
        return None
    try:
        out: dict = {"_type": "rally"}
        m = _re.search(r"现价([\d.]+)", text)
        if m:
            out["现价"] = m.group(1)
        m = _re.search(r"识别(\d+)段顺势拉升", text)
        if m:
            out["识别段数"] = m.group(1) + "段"
        m = _re.search(r"真拉升(\d+)段", text)
        if m:
            out["真拉升"] = m.group(1) + "段"
        m = _re.search(r"疑似出货(\d+)段", text)
        if m:
            out["疑似出货"] = m.group(1) + "段"
        m = _re.search(r"全天主力净([+-][\d.]+[亿万])", text)
        if m:
            out["全天主力净"] = m.group(1)
        segs = []
        for line in text.split("\n"):
            sm = _re.match(r"\[(\d{2}:\d{2}-\d{2}:\d{2})\]\s*(.+)", line.strip())
            if not sm:
                continue
            seg = {"时间": sm.group(1), "原文": sm.group(2)}
            tm = _re.search(r"(真拉升|假拉升|疑似出货)", sm.group(2))
            if tm:
                seg["类型"] = tm.group(1)
            sm2 = _re.search(r"评分([+-]?\d+)", sm.group(2))
            if sm2:
                seg["评分"] = sm2.group(1)
            sm2 = _re.search(r"主力净([+-][\d.]+[亿万])", sm.group(2))
            if sm2:
                seg["主力净"] = sm2.group(1)
            sm2 = _re.search(r"买占(\d+%)", sm.group(2))
            if sm2:
                seg["买占"] = sm2.group(1)
            segs.append(seg)
        if segs:
            out["_segments"] = segs
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_kline(text: str) -> dict | None:
    """get_kline_patterns → OHLC + 自研形态列表 + TA-Lib 形态列表。"""
    import re as _re
    if "最近K线" not in text:
        return None
    try:
        out: dict = {"_type": "kline"}
        m = _re.search(r"开([\d.]+)\s*高([\d.]+)\s*低([\d.]+)\s*收([\d.]+)", text)
        if m:
            out.update({"开": m.group(1), "高": m.group(2), "低": m.group(3), "收": m.group(4)})
        m = _re.search(r"最近K线\(([\d-]+)\)", text)
        if m:
            out["日期"] = m.group(1)
        pats = _re.findall(r"- 【(.+?)】信号[:：]\s*(看跌|看涨)\s*位置[:：]\s*(\S+)", text)
        if pats:
            out["_patterns"] = [{"名称": n, "信号": s, "位置": p} for n, s, p in pats]
        ta_part = text.split("【TA-Lib 标准形态】", 1)
        if len(ta_part) == 2:
            ta = _re.findall(r"- ([^\n(]+?)(?:\([^)]*\))?\s+(看涨|看跌)\s+强度(\d+)", ta_part[1])
            if ta:
                out["_talib"] = [{"名称": n.strip(), "信号": s, "强度": g} for n, s, g in ta]
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_northbound(text: str) -> dict | None:
    """get_northbound → 沪股通净额(估算)/日期/暂缺说明。"""
    import re as _re
    if "北向资金" not in text:
        return None
    try:
        out: dict = {"_type": "northbound"}
        m = _re.search(r"沪股通净(流入|流出)\s*([\d.]+[亿万])", text)
        if m:
            d, v = m.group(1), m.group(2)
            out["沪股通净额"] = ("-" + v) if d == "流出" else ("+" + v)
        m = _re.search(r"-\s*(\d{4}-\d{2}-\d{2})", text)
        if m:
            out["日期"] = m.group(1)
        m = _re.search(r"合计口径([^\n|]+)", text)
        if m:
            out["合计"] = "合计口径" + m.group(1).strip()
        m = _re.search(r"注[:：]\s*([^\n]+)", text)
        if m:
            out["说明"] = m.group(1).strip()
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_sentiment(text: str) -> dict | None:
    """get_sentiment_cycle → 阶段/置信度/依据。"""
    import re as _re
    if "情绪周期" not in text:
        return None
    try:
        out: dict = {"_type": "sentiment"}
        first = text.split("\n", 1)[0]
        stage = _re.sub(r"短线情绪周期[:：]|📊|📈|📝", "", first).strip()
        if stage:
            out["阶段"] = stage
        m = _re.search(r"置信度[:：]\s*(\S+)", text)
        if m:
            out["置信度"] = m.group(1)
        m = _re.search(r"依据[:：]\s*([^\n]+)", text)
        if m:
            out["依据"] = m.group(1).strip()
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _parse_fundamentals(text: str) -> dict | None:
    """get_fundamentals_detail → 标题 + ■ 分节(节名 + 正文)。"""
    import re as _re
    if "基本面明细" not in text:
        return None
    try:
        out: dict = {"_type": "fundamentals"}
        m = _re.search(r"【(.+?)】\((市场\s*\w+)\)", text)
        if m:
            out["_title"] = m.group(1)
            out["_market"] = m.group(2)
        body = text.split("\n", 1)[1] if "\n" in text else ""
        secs = []
        for chunk in _re.split(r"\n(?=■)", body):
            chunk = chunk.strip()
            if not chunk:
                continue
            line1, _, rest = chunk.partition("\n")
            name = line1.lstrip("■").split(":", 1)[0].strip()
            secs.append({"节": name, "正文": (rest or line1).strip()})
        if secs:
            out["_sections"] = secs
        return out if len(out) > 1 else None
    except Exception:  # noqa: BLE001
        return None


def _structured_payload(result: str, skill: str, caliber: str, risk: str,
                        duration_ms: int, quality: Any = None) -> dict:
    """结构化数据载荷(html 内嵌与 json 模式共用)。

    2026-12-12 (P0b 埋点): `quality` 非空时**追加**业务有效性字段 —— 老字段一个不动,
    程序化消费方(html 内嵌 JSON / format=json)才能区分"200 且有数据"与"200 但空结果"。
    """
    payload = {
        "skill": skill,
        "result": result,
        "caliber": caliber,
        "risk": risk,
        "duration_ms": duration_ms,
    }
    if quality is not None:
        payload.update(quality.as_fields())
    return payload


def _render_json(payload: dict) -> str:
    """结构化 JSON 输出。"""
    import json as _json

    return _json.dumps(payload, ensure_ascii=False)


def _render_html(payload: dict) -> str:
    """自包含美化 HTML 模板(内联 CSS, 可直接浏览器打开)。

    逐字段解析已知格式(主力意图/技术面/资金流向/行情), 渲染成红涨绿跌的
    指标卡片; 解析失败回退整段排版。内嵌 JSON 供程序消费。
    """
    import json as _json

    skill = payload["skill"]
    result = payload["result"]
    caliber = payload["caliber"]
    risk = payload["risk"]
    duration_ms = payload["duration_ms"]

    def esc(s) -> str:
        return _html_escape(s)

    # ── 组装 body 区(按 skill 类型渲染成卡片) ──
    parsed = (
        _parse_main_intent(result)
        or _parse_technical(result)
        or _parse_capital_flow(result)
        or _parse_quote(result)
        or _parse_flow_compare(result)
        or _parse_rally(result)
        or _parse_kline(result)
        or _parse_northbound(result)
        or _parse_sentiment(result)
        or _parse_fundamentals(result)
    )

    if parsed is None:
        # 回退: 整段文本
        body_html = (
            f'<div class="para">{esc(result)}</div>'
        )
        card_html = f'<div class="card"><div class="label">数据结果</div>{body_html}</div>'
    else:
        ptype = parsed.pop("_type", "")
        if ptype == "main_intent":
            # 主力净额大字 + stage + chips
            flow_val = parsed.get("主力净额", "")
            stage = parsed.get("阶段", "")
            stage_cls = "down" if ("派发" in stage or "流出" in stage) else ("up" if "吸筹" in stage else "")
            chips = []
            order = ["参与度", "买占", "超大单", "大单", "竞价", "筹码峰", "获利", "成本带"]
            for k in order:
                if k in parsed:
                    chips.append(
                        f'<span class="chip"><i>{esc(k)}</i><b class="{_classify_num(parsed[k])}">{esc(parsed[k])}</b></span>'
                    )
            body_html = (
                f'<div class="flow"><span class="flow-num {_classify_num(flow_val)}">{esc(flow_val)}</span>'
                f'<span class="flow-lbl">主力净额</span>'
                + (f'<span class="stage {stage_cls}">{esc(stage)}</span>' if stage else "")
                + f'</div><div class="chips">{"".join(chips)}</div>'
            )
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>主力意图</h3>'
                f'<span class="badge ok">腾讯逐笔 · 权威口径</span></div>{body_html}</div>'
            )
        elif ptype == "technical":
            chips = []
            for k, v in parsed.items():
                chips.append(
                    f'<span class="chip"><i>{esc(k)}</i><b class="{_classify_num(v)}">{esc(v)}</b></span>'
                )
            body_html = f'<div class="chips">{"".join(chips)}</div>'
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>技术面</h3>'
                f'<span class="badge">{esc(caliber)}</span></div>{body_html}</div>'
            )
        elif ptype == "capital_flow":
            flow_val = parsed.get("主力净额", "")
            ratio = parsed.get("占比", "")
            chips = []
            for k in ["超大单", "大单", "中单", "小单"]:
                if k in parsed:
                    chips.append(
                        f'<span class="chip"><i>{esc(k)}</i><b class="{_classify_num(parsed[k])}">{esc(parsed[k])}</b></span>'
                    )
            body_html = (
                f'<div class="flow"><span class="flow-num {_classify_num(flow_val)}">{esc(flow_val)}</span>'
                f'<span class="flow-lbl">主力净额{("（占比 " + esc(ratio) + "）") if ratio else ""}</span></div>'
                f'<div class="chips">{"".join(chips)}</div>'
            )
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>资金流向</h3>'
                f'<span class="badge warn">东财四档 · 禁判主力</span></div>{body_html}</div>'
            )
        elif ptype == "quote":
            price = parsed.get("价格", "")
            chg = parsed.get("涨跌幅", "")
            vol = parsed.get("成交量", "")
            chg_cls = _classify_num(chg)
            body_html = (
                f'<div class="px"><div class="price {chg_cls}">{esc(price)}</div>'
                f'<div class="chg {chg_cls}">{esc(chg)}</div>'
                f'<div class="vol">成交量 {esc(vol)} 股</div></div>'
            )
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>实时行情</h3>'
                f'<span class="badge">{esc(caliber)}</span></div>{body_html}</div>'
            )
        elif ptype == "flow_compare":
            score = parsed.get("一致性", "")
            try:
                score_num = float(score.split("/")[0])
            except (ValueError, IndexError):
                score_num = None
            agree = score_num is not None and score_num >= 60
            badge = '<span class="badge ok">两源一致</span>' if agree else '<span class="badge warn">两源发散</span>'
            rows = []
            for key, lbl in (("腾讯逐笔", "腾讯逐笔净额(权威)"), ("同花顺L2", "同花顺L2净额")):
                if key in parsed:
                    conv = _fmt_amount(parsed[key])
                    big = conv[0] if conv else parsed[key]
                    orig = conv[1] if conv else ""
                    rows.append(
                        f'<div class="flow"><span class="flow-num {_classify_num(big)}">{esc(big)}</span>'
                        f'<span class="flow-lbl">{esc(lbl)}</span>'
                        + (f'<span class="chip"><i>原值</i><b>{esc(orig)}</b></span>' if orig else "")
                        + '</div>'
                    )
            chips = []
            if "发散幅度" in parsed:
                chips.append(f'<span class="chip"><i>发散幅度</i><b>{esc(parsed["发散幅度"])}</b></span>')
            if "一致性" in parsed:
                chips.append(f'<span class="chip"><i>一致性</i><b>{esc(parsed["一致性"])}</b></span>')
            note = f'<p class="note">{esc(parsed["说明"])}</p>' if parsed.get("说明") else ""
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>主力双源对比</h3>{badge}</div>'
                + "".join(rows) + f'<div class="chips">{"".join(chips)}</div>{note}</div>'
            )
        elif ptype == "rally":
            chips = []
            for k in ("现价", "识别段数", "真拉升", "疑似出货"):
                if k in parsed:
                    chips.append(f'<span class="chip"><i>{esc(k)}</i><b>{esc(parsed[k])}</b></span>')
            head = ""
            if "全天主力净" in parsed:
                head = (
                    f'<div class="flow"><span class="flow-num {_classify_num(parsed["全天主力净"])}">'
                    f'{esc(parsed["全天主力净"])}</span><span class="flow-lbl">全天主力净额</span></div>'
                )
            rows = []
            for seg in parsed.get("_segments", []):
                t = seg.get("类型", "")
                t_cls = "up" if t == "真拉升" else ("down" if t in ("假拉升", "疑似出货") else "")
                seg_chips = []
                for k in ("评分", "主力净", "买占"):
                    if k in seg:
                        cls = _classify_num(seg[k]) if k == "主力净" else ""
                        seg_chips.append(
                            f'<span class="chip"><i>{esc(k)}</i><b class="{cls}">{esc(seg[k])}</b></span>'
                        )
                rows.append(
                    f'<div class="row"><span class="mono">[{esc(seg["时间"])}]</span>'
                    + (f'<span class="stage {t_cls}">{esc(t)}</span>' if t else "")
                    + "".join(seg_chips) + '</div>'
                )
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>拉升段分析</h3>'
                f'<span class="badge">{esc(caliber)}</span></div>{head}'
                f'<div class="chips">{"".join(chips)}</div>'
                f'<div class="rows">{"".join(rows)}</div>'
                f'<details><summary>段落原始明细</summary><pre>{esc(result)}</pre></details></div>'
            )
        elif ptype == "kline":
            chips = []
            for k in ("开", "高", "低", "收"):
                if k in parsed:
                    cls = ""
                    if k == "收" and "开" in parsed:
                        try:
                            cls = "up" if float(parsed["收"]) >= float(parsed["开"]) else "down"
                        except ValueError:
                            cls = ""
                    chips.append(f'<span class="chip"><i>{esc(k)}</i><b class="{cls}">{esc(parsed[k])}</b></span>')
            if "日期" in parsed:
                chips.append(f'<span class="chip"><i>日期</i><b>{esc(parsed["日期"])}</b></span>')
            rows = []
            for p in parsed.get("_patterns", []):
                s_cls = "up" if p.get("信号") == "看涨" else "down"
                rows.append(
                    f'<div class="row"><span class="stage {s_cls}">{esc(p["信号"])}</span>'
                    f'<b>【{esc(p["名称"])}】</b><span class="chip"><i>位置</i><b>{esc(p.get("位置", ""))}</b></span></div>'
                )
            ta_chips = []
            for p in parsed.get("_talib", []):
                s_cls = "up" if p.get("信号") == "看涨" else "down"
                ta_chips.append(
                    f'<span class="chip"><i>{esc(p["名称"])}</i><b class="{s_cls}">{esc(p["信号"])}</b>'
                    f'<b class="flat">强度{esc(p["强度"])}</b></span>'
                )
            ta_html = (
                f'<div class="sec"><div class="sec-head"><h3>TA-Lib 标准形态</h3></div>'
                f'<div class="chips">{"".join(ta_chips)}</div></div>' if ta_chips else ""
            )
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>K线形态</h3>'
                f'<span class="badge">{esc(caliber)}</span></div>'
                f'<div class="chips">{"".join(chips)}</div>'
                f'<div class="rows">{"".join(rows)}</div>{ta_html}</div>'
            )
        elif ptype == "northbound":
            flow_val = parsed.get("沪股通净额", "")
            chips = []
            for k in ("日期", "合计"):
                if k in parsed:
                    chips.append(f'<span class="chip"><i>{esc(k)}</i><b>{esc(parsed[k])}</b></span>')
            note = f'<p class="note">{esc(parsed["说明"])}</p>' if parsed.get("说明") else ""
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>北向资金</h3>'
                f'<span class="badge warn">估算口径 · 非权威</span></div>'
                f'<div class="flow"><span class="flow-num {_classify_num(flow_val)}">{esc(flow_val)}</span>'
                f'<span class="flow-lbl">沪股通净额(估算)</span></div>'
                f'<div class="chips">{"".join(chips)}</div>{note}</div>'
            )
        elif ptype == "sentiment":
            chips = []
            for k in ("阶段", "置信度", "依据"):
                if k in parsed:
                    chips.append(f'<span class="chip"><i>{esc(k)}</i><b>{esc(parsed[k])}</b></span>')
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>短线情绪周期</h3>'
                f'<span class="badge">{esc(caliber)}</span></div>'
                f'<div class="chips">{"".join(chips)}</div></div>'
            )
        elif ptype == "fundamentals":
            title = parsed.get("_title", "基本面明细")
            market = parsed.get("_market", "")
            secs = []
            for s in parsed.get("_sections", []):
                secs.append(
                    f'<div class="sec"><div class="sec-head"><h3>{esc(s["节"])}</h3></div>'
                    f'<div class="para">{esc(s["正文"])}</div></div>'
                )
            card_html = (
                f'<div class="card"><div class="sec-head"><h3>{esc(title)}</h3>'
                f'<span class="badge">{esc(market or caliber)}</span></div>{"".join(secs)}</div>'
            )
        else:
            card_html = f'<div class="card"><div class="para">{esc(result)}</div></div>'

    embedded_json = _json.dumps(payload, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SIDA · {esc(skill)}</title>
<style>
:root {{
  --bg:#f6f7f9; --card:#fff; --line:#e5e7eb; --soft:#f1f2f4;
  --fg:#1a1d21; --fg2:#4b5563; --fg3:#9ca3af;
  --up:#d93026; --down:#0a8f4c; --flat:#6b7280;
  --ok-bg:#eef2ff; --ok-fg:#3730a3; --warn-bg:#fff7ed; --warn-fg:#9a3412;
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--fg);
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB",
              "Microsoft YaHei","Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased; }}
.wrap {{ max-width:760px; margin:0 auto; padding:28px 20px 56px; }}
header {{ margin-bottom:18px; }}
h1 {{ margin:0 0 6px; font-size:22px; letter-spacing:-.3px; }}
.sub {{ font-size:12.5px; color:var(--fg3); line-height:1.7; }}

.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
  padding:18px 20px 16px; margin-bottom:14px; }}
.label {{ font-size:12px; color:var(--fg3); letter-spacing:.5px; margin-bottom:10px; }}
.sec-head {{ display:flex; align-items:center; gap:9px; margin-bottom:12px; flex-wrap:wrap; }}
.sec-head h3 {{ margin:0; font-size:13px; font-weight:650; color:var(--fg2); letter-spacing:.4px; }}
.badge {{ font-size:10.5px; font-weight:600; padding:2px 8px; border-radius:999px; letter-spacing:.2px; }}
.badge.ok {{ background:var(--ok-bg); color:var(--ok-fg); }}
.badge.warn {{ background:var(--warn-bg); color:var(--warn-fg); }}
.badge {{ background:var(--soft); color:var(--fg2); }}

.para {{ white-space:pre-wrap; word-break:break-word; font-size:14px; line-height:1.8; }}

.flow {{ display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; margin-bottom:11px; }}
.flow-num {{ font-size:28px; font-weight:680; letter-spacing:-.6px; font-variant-numeric:tabular-nums; }}
.flow-lbl {{ font-size:12.5px; color:var(--fg3); }}
.stage {{ font-size:12px; font-weight:600; padding:3px 10px; border-radius:6px;
  background:var(--soft); color:var(--fg2); }}
.stage.down {{ background:#e8f5ee; color:var(--down); }}
.stage.up {{ background:#fdeceb; color:var(--up); }}

.chips {{ display:flex; flex-wrap:wrap; gap:6px; }}
.chip {{ display:inline-flex; align-items:center; gap:5px; background:#f7f8f9;
  border:1px solid var(--soft); border-radius:7px; padding:4px 9px; font-size:12.5px; }}
.chip i {{ font-style:normal; color:var(--fg3); }}
.chip b {{ font-weight:600; color:var(--fg); font-variant-numeric:tabular-nums; }}

.rows {{ margin-top:6px; }}
.row {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; padding:7px 0;
  border-top:1px dashed var(--soft); font-size:12.5px; }}
.row:first-child {{ border-top:none; }}
.mono {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11.5px; color:var(--fg3); }}

.px {{ text-align:right; }}
.px .price {{ font-size:34px; font-weight:680; line-height:1.1; font-variant-numeric:tabular-nums; }}
.px .chg {{ font-size:15px; font-weight:600; margin-top:2px; font-variant-numeric:tabular-nums; }}
.px .vol {{ font-size:11.5px; color:var(--fg3); margin-top:5px; }}

.up {{ color:var(--up); }} .down {{ color:var(--down); }} .flat {{ color:var(--flat); }}

.risk {{ background:var(--warn-bg); border:1px solid #fed7aa; color:var(--warn-fg);
  border-radius:10px; padding:12px 16px; font-size:12.5px; line-height:1.8; margin-bottom:14px; }}
.meta {{ color:var(--fg3); font-size:12px; text-align:right; }}
.meta b {{ color:var(--fg2); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>SIDA · {esc(skill)}</h1>
    <div class="sub">数智分析市场数据 · 仅数据查询，不构成投资建议 · 口径：{esc(caliber)}</div>
  </header>

{card_html}

  <div class="risk">{esc(risk)}</div>

  <div class="meta">耗时 <b>{duration_ms}</b> ms · SIDA Market Data API</div>
</div>
<script type="application/json" id="sida-data">{embedded_json}</script>
</body>
</html>"""


# ── 聚合体检报告模板(2026-09-24): get_stock_report 专用 ──
# 观感对齐旧版 watchlist/generate_report.py 的报告(浅色/白卡/涨红跌绿),
# 顶部行情区 + 主力意图/技术面/资金流向三个 section + 原始返回折叠 + 口径 footer。

_REPORT_CSS = """
:root {
  --bg:#f6f7f9; --card:#fff; --line:#e5e7eb; --soft:#f1f2f4;
  --fg:#1a1d21; --fg2:#4b5563; --fg3:#9ca3af;
  --up:#d93026; --down:#0a8f4c; --flat:#6b7280;
  --warn-bg:#fff7ed; --warn-line:#fed7aa; --warn-fg:#9a3412;
  --ok-bg:#eef2ff; --ok-fg:#3730a3;
}
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB",
              "Microsoft YaHei","Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased; }
.wrap { max-width:860px; margin:0 auto; padding:32px 20px 64px; }
h1 { margin:0 0 8px; font-size:24px; letter-spacing:-.3px; }
.sub { font-size:12.5px; color:var(--fg3); line-height:1.7; }
.banner { background:var(--warn-bg); border:1px solid var(--warn-line); color:var(--warn-fg);
          border-radius:10px; padding:12px 16px; font-size:12.5px; line-height:1.8; margin-bottom:16px; }

.card { background:var(--card); border:1px solid var(--line); border-radius:12px;
        padding:20px 22px 16px; margin-bottom:16px; }
.card-head { display:flex; align-items:flex-end; justify-content:space-between;
             gap:16px; flex-wrap:wrap; padding-bottom:14px; border-bottom:1px solid var(--soft); }
.co-name { font-size:20px; font-weight:650; letter-spacing:-.2px; }
.co-code { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px;
           color:var(--fg3); margin-left:8px; font-weight:400; }
.px { text-align:right; }
.px .price { font-size:32px; font-weight:680; line-height:1.1;
             font-variant-numeric:tabular-nums; letter-spacing:-1px; }
.px .chg { font-size:15px; font-weight:600; margin-top:2px; font-variant-numeric:tabular-nums; }
.px .vol { font-size:11.5px; color:var(--fg3); margin-top:5px; }

.sec { padding:15px 0 4px; }
.sec+.sec { border-top:1px dashed var(--line); }
.sec.muted { opacity:.92; }
.sec-head { display:flex; align-items:center; gap:9px; margin-bottom:11px; flex-wrap:wrap; }
.sec-head h3 { margin:0; font-size:12.5px; font-weight:600; color:var(--fg3); letter-spacing:.6px; }
.badge { font-size:10.5px; font-weight:600; padding:2px 8px; border-radius:999px; letter-spacing:.2px; }
.badge.ok { background:var(--ok-bg); color:var(--ok-fg); }
.badge.warn { background:#fef3c7; color:#92400e; }
.badge { background:var(--soft); color:var(--fg2); }

.flow { display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; margin-bottom:11px; }
.flow-num { font-size:26px; font-weight:680; letter-spacing:-.6px;
            font-variant-numeric:tabular-nums; }
.flow-lbl { font-size:12.5px; color:var(--fg3); }
.stage { font-size:12px; font-weight:600; padding:3px 10px; border-radius:6px;
         background:var(--soft); color:var(--fg2); }
.stage.down { background:#e8f5ee; color:var(--down); }
.stage.up { background:#fdeceb; color:var(--up); }

.chips { display:flex; flex-wrap:wrap; gap:6px; }
.chip { display:inline-flex; align-items:center; gap:5px; background:#f7f8f9;
        border:1px solid var(--soft); border-radius:7px; padding:4px 9px; font-size:12.5px; }
.chip i { font-style:normal; color:var(--fg3); }
.chip b { font-weight:600; color:var(--fg); font-variant-numeric:tabular-nums; }
.note { margin:11px 0 0; font-size:12px; line-height:1.75; color:var(--fg3); }
.para { white-space:pre-wrap; word-break:break-word; font-size:13.5px; line-height:1.8; }

.up { color:var(--up); } .down { color:var(--down); } .flat { color:var(--flat); }

details { margin-top:14px; }
summary { cursor:pointer; font-size:12px; color:var(--fg3); outline:none; }
summary:hover { color:var(--fg2); }
pre { margin:9px 0 0; padding:13px 15px; background:#fafbfc; border:1px solid var(--soft);
      border-radius:8px; font-size:11.5px; line-height:1.7; color:var(--fg2);
      white-space:pre-wrap; word-break:break-word;
      font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }

footer { margin-top:24px; padding-top:16px; border-top:1px solid var(--line);
         font-size:12px; line-height:1.95; color:var(--fg3); }
footer strong { color:var(--fg2); font-weight:600; }
.meta { color:var(--fg3); font-size:12px; text-align:right; margin-top:6px; }
.meta b { color:var(--fg2); }
"""


def _chips_html(parsed: dict, order: list[str]) -> str:
    """把 parsed 字段按 order 渲染成 chips(涨红跌绿)。"""
    parts = []
    for k in order:
        if k in parsed:
            v = parsed[k]
            parts.append(
                f'<span class="chip"><i>{_html_escape(k)}</i>'
                f'<b class="{_classify_num(v)}">{_html_escape(v)}</b></span>'
            )
    return f'<div class="chips">{"".join(parts)}</div>'


def _render_report_html(payload: dict) -> str:
    """渲染 get_stock_report 聚合体检报告(旧版 watchlist 报告观感)。"""
    import json as _json

    result = payload["result"]
    risk = payload["risk"]
    duration_ms = payload["duration_ms"]

    # 解析聚合 JSON {quote, main_intent, technical, capital_flow}
    try:
        agg = _json.loads(result) if isinstance(result, str) else (result or {})
    except Exception:  # noqa: BLE001
        agg = {}
    if not isinstance(agg, dict):
        agg = {}

    err = agg.get("error")
    quote_txt = agg.get("get_stock_quote", "") or ""
    mi_txt = agg.get("get_main_intent", "") or ""
    tech_txt = agg.get("get_technical_analysis", "") or ""
    cf_txt = agg.get("get_capital_flow", "") or ""

    q = _parse_quote(quote_txt) or {}
    mi = _parse_main_intent(mi_txt) or {}
    tech = _parse_technical(tech_txt) or {}
    cf = _parse_capital_flow(cf_txt) or {}

    # 顶部价格区(从 quote 解析)
    price = q.get("价格", "")
    chg = q.get("涨跌幅", "")
    vol = q.get("成交量", "")
    chg_cls = _classify_num(chg)
    price_html = ""
    if price:
        price_html = (
            f'<div class="px"><div class="price {chg_cls}">{_html_escape(price)}</div>'
            f'<div class="chg {chg_cls}">{_html_escape(chg)}</div>'
            f'<div class="vol">成交量 {_html_escape(vol)} 股</div></div>'
        )

    # symbol 从 quote 文本里尽量取出(标题用)
    import re as _re
    m = _re.search(r"(CN:(\d{6}))", quote_txt)
    symbol = m.group(2) if m else ""

    # 主力意图 section
    mi_flow = mi.get("主力净额", "")
    mi_stage = mi.get("阶段", "")
    stage_cls = "down" if ("派发" in mi_stage or "流出" in mi_stage) else ("up" if "吸筹" in mi_stage else "")
    mi_html = ""
    if mi:
        mi_html = (
            '<div class="sec"><div class="sec-head"><h3>主力意图</h3>'
            '<span class="badge ok">腾讯逐笔 · 权威口径</span></div>'
            f'<div class="flow"><span class="flow-num {_classify_num(mi_flow)}">{_html_escape(mi_flow)}</span>'
            f'<span class="flow-lbl">主力净额</span>'
            + (f'<span class="stage {stage_cls}">{_html_escape(mi_stage)}</span>' if mi_stage else "")
            + f'</div>{_chips_html(mi, ["参与度","买占","超大单","大单","竞价","筹码峰","获利","成本带"])}</div>'
        )

    # 技术面 section
    tech_html = ""
    if tech:
        tech_html = (
            '<div class="sec"><div class="sec-head"><h3>技术面</h3>'
            '<span class="badge">技术指标计算(基于K线数据)</span></div>'
            f'{_chips_html(tech, ["趋势","MACD","RSI","支撑位","压力位","K线形态"])}</div>'
        )

    # 资金流向 section(禁判主力, muted)
    cf_flow = cf.get("主力净额", "")
    cf_ratio = cf.get("占比", "")
    cf_html = ""
    if cf:
        cf_html = (
            '<div class="sec muted"><div class="sec-head"><h3>资金流向</h3>'
            '<span class="badge warn">东财四档 · 禁判主力</span></div>'
            f'<div class="flow"><span class="flow-num {_classify_num(cf_flow)}">{_html_escape(cf_flow)}</span>'
            f'<span class="flow-lbl">主力净额{("（占比 " + _html_escape(cf_ratio) + "）") if cf_ratio else ""}</span></div>'
            f'{_chips_html(cf, ["超大单","大单","中单","小单"])}'
            '<p class="note">本数据为按单金额四档归类, 非逐笔主动买卖方向, 禁止用于主力意图/吸筹派发判定; '
            '主力意图一律以 get_main_intent(逐笔)为准, 两口径数字冲突时说明差异并优先采信逐笔。</p></div>'
        )

    # 原始返回折叠(4 项)
    raw_lines = []
    for label, txt, cal in (
        ("get_stock_quote", quote_txt, "多源实时行情聚合"),
        ("get_technical_analysis", tech_txt, "技术指标计算(基于K线数据)"),
        ("get_capital_flow", cf_txt, "东财四档，方向位与逐笔口径相反，禁止据此判定主力意图"),
        ("get_main_intent", mi_txt, "腾讯逐笔·主力意图口径"),
    ):
        if txt:
            raw_lines.append(f"### {label}  (caliber: {cal})\n{txt}")
    details_html = ""
    if raw_lines:
        details_html = (
            f'<details><summary>原始返回（{len(raw_lines)} 项，含 caliber 与 risk）</summary>'
            f'<pre>{_html_escape(chr(10).join(raw_lines))}</pre></details>'
        )

    # 无数据/错误兜底
    if err:
        body = f'<div class="banner">{_html_escape(err)}</div>'
    elif not (price or mi or tech or cf):
        body = '<div class="banner">暂无可聚合的数据（可能非交易时段或数据源未就绪）。</div>'
    else:
        body = (
            f'<div class="card"><div class="card-head">'
            f'<div><div class="co-name">A股 <span class="co-code">CN {_html_escape(symbol)}</span></div></div>'
            f'{price_html}</div>{mi_html}{tech_html}{cf_html}{details_html}</div>'
        )

    embedded_json = _json.dumps(payload, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SIDA · 自选股体检报告</title>
<style>{_REPORT_CSS}</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>自选股体检 <span class="badge ok">聚合</span></h1>
    <div class="sub">数据源：SIDA Skill Gateway（第三方聚合）· 仅数据查询，不构成投资建议</div>
  </header>

{body}

  <footer>
    <strong>口径与风险提示</strong><br>
    · 本报告全部数据由第三方算法 / 数据源生成，仅作信息参考，<strong>不构成任何投资建议</strong>。<br>
    · <strong>两套资金口径不要混用</strong>：主力意图以「腾讯逐笔」（get_main_intent）为准；
      「东财四档」（get_capital_flow）服务端原文标注「方向位与逐笔口径相反，禁止据此判定主力意图」，
      本报告仅并列展示供参考。<br>
    · 北向资金、竞价等数据可能为估算或降级口径，页面内已标注 caliber 字段，引用前请核对。<br>
    · 成交量字段服务端未标注单位，此处如实展示原始值，未做换算。<br>
    · 数据存在延迟，实际以交易所与券商行情为准。股市有风险，入市需谨慎。
  </footer>
  <div class="meta">耗时 <b>{duration_ms}</b> ms · SIDA Market Data API</div>
</div>
<script type="application/json" id="sida-data">{embedded_json}</script>
</body>
</html>"""


# 异常冻结(Phase 2.3): 单 key 突增超阈值自动冻结
_FREEZE_WINDOW_S = 300  # 5 分钟窗口
_FREEZE_MULTIPLIER = 10
_RECENT_CALLS: dict[str, list[float]] = {}  # key_hash -> [timestamps]


def _detect_spike_and_freeze(db: Session, row: SkillApiKey) -> None:
    """5 分钟内调用次数突增超 10× 基线 → 冻结 + 告警。"""
    now = time.time()
    hist = _RECENT_CALLS.setdefault(row.key_hash, [])
    hist.append(now)
    # 保留窗口内
    cutoff = now - _FREEZE_WINDOW_S
    hist[:] = [t for t in hist if t >= cutoff]
    if len(hist) < 20:  # 样本太少不判
        return
    # 基线: 前一窗口(5分钟前~10分钟前)调用数
    prev_cutoff = now - 2 * _FREEZE_WINDOW_S
    prev = [t for t in hist if prev_cutoff <= t < cutoff]
    prev_n = max(len(prev), 1)
    if len(hist) >= prev_n * _FREEZE_MULTIPLIER and len(hist) >= 30:
        row.status = "frozen"
        row.frozen_reason = f"调用突增({len(hist)}/5min, 基线 {prev_n})"
        db.commit()
        logger.warning(
            "skill key %s 自动冻结: %s", row.key_prefix, row.frozen_reason,
        )
        # 告警: 通知中心站内(若有 admin 用户)
        try:
            from src.core.notify_center import notify_task_done

            notify_task_done(
                "skill_gateway_freeze",
                ok=True,
                detail=f"Skill Key {row.key_prefix} 因调用突增自动冻结: {row.frozen_reason}",
                category="system",
                source="skill_gateway",
                # 系统运维告警: 触发者不是某个登录用户, owner 就是责任人。
                allow_owner_fallback=True,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("冻结告警发送失败: %r", e)


# ── Key 工具 ────────────────────────────────────────────────────────

def _hash_key(raw_key: str) -> str:
    # P2(audit-20260915): _KEY_SALT 已保证非空(无 env 时随机生成), 不再回落硬编码
    return hashlib.sha256(f"{_KEY_SALT}:{raw_key}".encode("utf-8")).hexdigest()


def _require_stable_salt() -> None:
    """签发 key 前必须确认盐是固定的。

    理由(2026-09-20): 随机盐签发的 key 只在**当前进程**内可验证 —— 同一把 key 在别的 worker /
    重启后必然 401。与其签一把"出生就带着间歇性 401"的 key, 不如显式 503 让管理员修配置。
    """
    if _SALT_IS_EPHEMERAL:
        raise HTTPException(
            503,
            "服务未正确配置(SKILL_KEY_SALT 未设置): 现在签发的 key 会因进程重启而失效, "
            "已拒绝签发。请管理员设置 SKILL_KEY_SALT 后重启服务。",
        )

def _gen_key() -> str:
    """生成 sk_ 前缀的 AppKey(明文只在创建响应里出现一次)。"""
    return "sk_" + secrets.token_urlsafe(32)


# ── 限流(令牌桶, 2026-09-15 并发优化) ──────────────────────────────
# 旧版: 分钟 20 次硬顶, 压测 50 并发 30 个 429 误伤正常 burst。
# 新版: 令牌桶 — burst 桶容量 + 匀速补充, 日配额单独计。

_TOKEN_BUCKET: dict[str, tuple[float, float]] = {}  # key_hash -> (tokens, last_ts)
_MEM_DAY: dict[str, tuple[str, int]] = {}  # (day, count)
# TIER_BURST / TIER_REFILL_PER_MIN 已上移与 TIER_DAILY_LIMIT 并列(任务3.2 热更新)


def _redis_client():
    """同步 Redis(biz_cache 同款); 不可用返回 None, 限流回退内存。"""
    try:
        if os.getenv("REDIS_DISABLED", "").lower() in ("1", "true", "yes"):
            return None
        from redis import Redis

        url = os.getenv("REDIS_URL", "redis://localhost:6379/0").strip()
        rc = Redis.from_url(
            url, encoding="utf-8", decode_responses=True,
            socket_connect_timeout=1.0, socket_timeout=2.0,
        )
        rc.ping()
        return rc
    except Exception:  # noqa: BLE001
        return None


def _quota_now_utc() -> datetime:
    """配额时钟(UTC)。单独成函数是为了让测试能冻结时间(北京 00:00-08:00 场景)。"""
    return datetime.now(timezone.utc)


def quota_day_key(now_utc: datetime | None = None) -> str:
    """当前配额日键(UTC 自然日, ``YYYYMMDD``)。

    2026-11-04 复核(额度口径一致性): 配额一直按 UTC 自然日结算
    (`skill_quota:{key_hash}:{YYYYMMDD}`), 而展示侧(`/api/usage`、单 key 用量)
    用的是**北京**自然日零点 —— 两者在北京 00:00-08:00 这 8 小时里不是同一个窗口:
    此时配额还在按"昨天(UTC)"累计, 展示的 `used_today` 却只数北京零点之后的调用,
    `remaining_today` 因此偏大, 用户看到"还有额度"但下一次调用就 429。

    处理方式: **不改额度语义**(把日键改北京会让切换当天额度翻倍, 也影响已发放的
    用量统计), 改为让所有"今日用量/剩余额度"的展示复用同一把尺子 —— 这里。
    新增展示/对账口径一律调 `quota_day_key()` / `quota_day_start_naive()`,
    禁止再写 `datetime.now(...).replace(hour=0...)`。
    """
    now = now_utc if now_utc is not None else _quota_now_utc()
    return now.astimezone(timezone.utc).strftime("%Y%m%d")


def quota_day_start_naive(now_utc: datetime | None = None) -> tuple[str, datetime]:
    """(配额日键, 该日 00:00 UTC 在 **DB 列时钟**下的 naive 时间)。

    列时钟见 `src/core/timezone.py`: PG(Asia/Shanghai) 存北京 naive, SQLite 存
    UTC naive。拿 UTC 零点直接和北京 naive 的 `created_at` 比会整体偏 8 小时。
    """
    now = now_utc if now_utc is not None else _quota_now_utc()
    now = now.astimezone(timezone.utc)
    start_utc = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return now.strftime("%Y%m%d"), db_naive_from_utc(start_utc)


def _check_rate_limit(
    key_hash: str,
    daily_limit: int,
    *,
    tier: str = "free",
    minute_limit: int | None = None,
) -> None:
    """令牌桶限流 + 日配额。超限抛 HTTPException 429, 响应头带 Retry-After。

    日配额按 UTC 自然日结算(见 `quota_day_key`); 展示侧必须用同一口径。
    """
    day = quota_day_key()
    now = time.time()
    burst = TIER_BURST.get(tier, 30)
    refill_per_min = TIER_REFILL_PER_MIN.get(tier, 15)
    # 允许调用方覆盖(测试/特殊场景)
    if minute_limit is not None:
        refill_per_min = minute_limit

    # 1) 日配额(Redis 优先)
    day_key = f"skill_quota:{key_hash[:16]}:{day}"
    rc = _redis_client()
    if rc is not None:
        try:
            d = int(rc.incr(day_key))
            if d == 1:
                rc.expire(day_key, 86400)
            if d > daily_limit:
                _raise_pro_required(
                    f"日配额已用尽({daily_limit} 次/天)，{PRO_UPSELL_MSG}",
                    retry_after="3600",
                    daily_limit=daily_limit,
                )
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            logger.debug("redis 日配额失败, 回退内存: %r", e)
            # fall through to memory
            d_n = None
        else:
            d_n = d
    else:
        d_n = None

    if d_n is None:
        # 内存日配额兜底
        d_count = _MEM_DAY.get(key_hash)
        if not d_count or d_count[0] != day:
            _MEM_DAY[key_hash] = (day, 1)
            d_n = 1
        else:
            d_n = d_count[1] + 1
            _MEM_DAY[key_hash] = (day, d_n)
        if d_n > daily_limit:
            _raise_pro_required(
                f"日配额已用尽({daily_limit} 次/天)，{PRO_UPSELL_MSG}",
                retry_after="3600",
                daily_limit=daily_limit,
            )

    # 2) 令牌桶(进程内存; 多 worker 时每进程各有一份, 实际总量≈workers×burst,
    #    日配额仍是全局上限, 可接受)
    with _TB_LOCK:
        tokens, last = _TOKEN_BUCKET.get(key_hash, (float(burst), now))
        # 匀速补充
        elapsed = max(0.0, now - last)
        refill = elapsed * (refill_per_min / 60.0)
        tokens = min(float(burst), tokens + refill)
        if tokens < 1.0:
            # 需等待的秒数(约到 1 个 token)
            wait_s = max(1, int((1.0 - tokens) / (refill_per_min / 60.0)) + 1)
            raise HTTPException(
                status_code=429,
                detail=f"触发频率限制(burst {burst}, 匀速 {refill_per_min}/分), {wait_s}s 后重试",
                headers={"Retry-After": str(wait_s)},
            )
        _TOKEN_BUCKET[key_hash] = (tokens - 1.0, now)


_TB_LOCK = __import__("threading").Lock()

# ── skill 结果缓存(2026-11-03: 4s 热点缓存 → 3 分钟共享缓存) ──────────
# 为什么换成 biz_cache(L1 内存 + L2 Redis):
#   1. 原来只有进程内 dict + 4s TTL, 多 worker 时命中率被 worker 数除;
#   2. 原来 cache key 用 `hash(frozenset(args))` —— Python 字符串 hash 每个进程随机化
#      (PYTHONHASHSEED), 同一请求在不同 worker / 重启后落到不同 key, 跨进程**永远不命中**,
#      还会因 hash 碰撞把不同参数的结果串用。现改为 sha1(规范化 JSON), 稳定且无碰撞。
# 缓存的是**同一 skill + 同一参数 + 同一输出格式**的成品响应; 未命中才算上游成本。
# 命中仍记 usage(配额照算), 但不再触发突增冻结 —— 命中不打上游, 没有需要保护的资源。
def _env_positive_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default


# 3 分钟(需求方定)。可用 SKILL_RUN_CACHE_TTL_S 覆盖, 不必发版就能调 —— 盘中行情
# 类 skill 的时效敏感度不同, 留一个旋钮比再改代码安全。
_SKILL_RUN_CACHE_TTL_S = _env_positive_int("SKILL_RUN_CACHE_TTL_S", 180)
_CANON_CACHE_PREFIX = "skill_run"


def _run_cache_key(name: str, fmt: str, args: dict | None) -> str:
    """稳定的缓存 key: 参数按 key 排序后取 sha1, 跨进程/跨重启一致。"""
    canon = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha1(canon.encode("utf-8")).hexdigest()[:32]
    return f"{_CANON_CACHE_PREFIX}:{name}:{fmt or 'html'}:{digest}"


def _hot_cache_get(key: str) -> Any | None:
    """读缓存。返回 dict(响应体) 或 None; 存储层不可用时降级为未命中。"""
    try:
        return biz_cache.get_json(key)
    except Exception:  # noqa: BLE001 —— 缓存永远不能把请求打挂
        return None


def _hot_cache_set(key: str, val: Any) -> None:
    try:
        biz_cache.set_json(key, val, ttl=_SKILL_RUN_CACHE_TTL_S)
    except Exception:  # noqa: BLE001
        logger.warning("[skill-gateway] 写缓存失败: %s", key, exc_info=True)


# ── 领 key 的 IP 限制(2026-11-03) ────────────────────────────────────
# 背景: 公开的 /api/guest-key 被脚本刷 —— 一把 guest key 冻掉后 3 分钟内换 IP 领新 key
# 继续打(生产实测 46 次/2m40s 来自 8 台云主机, 轮换同一把 key)。按 key 冻结拦不住
# 换 key, 所以在**签发口**按 IP 卡: 同一 IP 30 分钟只能领 1 把。
# 存储用 biz_cache(L1+L2): 多 worker 共享, Redis 不可用时退化为进程内(仍比没有强)。
_KEY_ISSUE_IP_WINDOW_S = 1800  # 30 分钟
_KEY_ISSUE_IP_KEY = "key_issue_ip"


def _check_key_issue_ip(ip: str) -> None:
    """同一 IP 30 分钟内重复领 key → 429。成功申领时由调用方 _mark_key_issue_ip 记账。"""
    key = f"{_KEY_ISSUE_IP_KEY}:{ip}"
    try:
        first_ts = biz_cache.get_json(key)
    except Exception:  # noqa: BLE001
        first_ts = None
    if not first_ts:
        return
    try:
        elapsed = time.time() - float(first_ts)
    except (TypeError, ValueError):
        elapsed = 0.0
    retry_in = max(1, int(_KEY_ISSUE_IP_WINDOW_S - elapsed))
    if retry_in > 0:
        raise HTTPException(
            429,
            f"同一 IP {_KEY_ISSUE_IP_WINDOW_S // 60} 分钟内只能申请 1 把 key, 请 {retry_in} 秒后重试",
            headers={"Retry-After": str(retry_in)},
        )


def _mark_key_issue_ip(ip: str) -> None:
    try:
        biz_cache.set_json(f"{_KEY_ISSUE_IP_KEY}:{ip}", time.time(), ttl=_KEY_ISSUE_IP_WINDOW_S)
    except Exception:  # noqa: BLE001
        logger.warning("[skill-gateway] 记录 IP 领 key 失败: %s", ip, exc_info=True)


# ── 到期降级(任务3.3) ───────────────────────────────────────────────

def _aware(dt: datetime | None) -> datetime | None:
    """naive datetime 按 UTC 解释(库中多为 naive UTC)。"""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _downgrade_if_expired(row: SkillApiKey, db: Session) -> bool:
    """trial/pro key 过期 → 降为 free + 写降级日志。返回是否发生降级。"""
    if row.tier not in ("trial", "pro"):
        return False
    exp = _aware(row.expires_at)
    if exp is None or exp >= datetime.now(timezone.utc):
        return False
    from_tier = row.tier
    from_limit = int(row.daily_limit or 0)
    row.tier = "free"
    row.daily_limit = TIER_DAILY_LIMIT["free"]
    db.commit()
    _record_downgrade(
        db,
        api_key_id=row.id,
        key_prefix=row.key_prefix or "",
        user_id=str(row.user_id) if row.user_id else None,
        from_tier=from_tier,
        from_daily_limit=from_limit,
        reason="expires_at 已过期, 自动降级",
    )
    logger.info(
        "skill key %s 到期降级: %s → free (limit %s → %s)",
        row.key_prefix, from_tier, from_limit, row.daily_limit,
    )
    return True


def _record_downgrade(
    db: Session,
    *,
    api_key_id: int,
    key_prefix: str,
    user_id: str | None,
    from_tier: str,
    from_daily_limit: int,
    reason: str,
) -> None:
    """写 tier_downgrade_logs + audit_logs(best-effort, 不阻断主流程)。"""
    try:
        from src.db.models import TierDowngradeLog

        db.add(TierDowngradeLog(
            api_key_id=api_key_id,
            key_prefix=key_prefix or "",
            user_id=user_id,
            from_tier=from_tier,
            to_tier="free",
            from_daily_limit=from_daily_limit,
            to_daily_limit=TIER_DAILY_LIMIT["free"],
            reason=reason or "",
        ))
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("tier_downgrade_logs 落库失败: %r", e)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    try:
        from src.web.api.audit import log_audit

        log_audit(
            db,
            None,
            "tier_downgrade",
            detail=f"key={key_prefix} {from_tier}→free: {reason}",
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("降级 audit 写入失败: %r", e)


@allow_cross_user  # C3(2026-09-18): 后台调度器(系统作用域)按 expires_at 扫描全量 key, 无 user 上下文
def downgrade_expired_keys(db: Session | None = None) -> int:
    """扫描 expires_at < now 的 trial/pro key, 自动降为 free。返回降级数量。

    由后台线程周期调用; 也可手动触发(测试/运维)。幂等: 已 free 的不会再动。
    """
    own = None
    if db is None:
        try:
            from src.db.session import SessionLocal as _SL

            own = _SL()
            db = own
        except Exception as e:  # noqa: BLE001
            logger.warning("downgrade_expired_keys: 无法建 session: %r", e)
            return 0
    try:
        refresh_tier_configs(db)
        now = datetime.now(timezone.utc)
        rows = (
            db.query(SkillApiKey)
            .filter(
                SkillApiKey.tier.in_(["trial", "pro"]),
                SkillApiKey.expires_at.isnot(None),
            )
            .all()
        )
        n = 0
        for row in rows:
            exp = _aware(row.expires_at)
            if exp is not None and exp < now:
                if _downgrade_if_expired(row, db):
                    n += 1
        if n:
            logger.info("到期降级任务完成: %s 个 key 降为 free", n)
        return n
    except Exception as e:  # noqa: BLE001
        if own is None:  # 自建 session 由 finally 关闭(等价回滚), 只清理调用方的事务
            safe_rollback(db)
        logger.warning("downgrade_expired_keys 失败: %r", e)
        return 0
    finally:
        if own is not None:
            try:
                own.close()
            except Exception:  # noqa: BLE001
                pass


# 后台定时降级线程(每小时扫一次; 首次由 ensure_downgrade_scheduler 触发)
_downgrade_thread: threading.Thread | None = None
_downgrade_stop = threading.Event()
_DOWNGRADE_INTERVAL_S = 3600


def ensure_downgrade_scheduler(interval_sec: int = _DOWNGRADE_INTERVAL_S) -> None:
    """启动到期降级后台线程(幂等, 只启一次)。进程内 daemon, 退出即停。"""
    global _downgrade_thread
    if _downgrade_thread is not None and _downgrade_thread.is_alive():
        return
    _downgrade_stop.clear()

    def _loop() -> None:
        # 启动即扫一次, 之后按 interval
        while not _downgrade_stop.is_set():
            try:
                downgrade_expired_keys()
            except Exception as e:  # noqa: BLE001
                logger.warning("到期降级循环异常: %r", e)
            if _downgrade_stop.wait(interval_sec):
                break

    _downgrade_thread = threading.Thread(
        target=_loop, name="tier-downgrade", daemon=True,
    )
    _downgrade_thread.start()
    logger.info("到期降级定时任务已启动(interval=%ss)", interval_sec)


def stop_downgrade_scheduler() -> None:
    _downgrade_stop.set()


# ── 鉴权 ────────────────────────────────────────────────────────────

@allow_cross_user  # C3(2026-09-18): 按 key_hash 反查持有者, 此时 user 尚不存在 —— 跨用户是鉴权本身的语义
def _validate_api_key_row(x_api_key: str, db: Session) -> SkillApiKey:
    """校验 X-API-Key 并返回行; 无效抛 401, 禁用/冻结抛 403。"""
    refresh_tier_configs(db)
    if not x_api_key or not x_api_key.startswith("sk_"):
        raise HTTPException(401, "缺少或无效的 X-API-Key(格式 sk_...)。请先 POST /api/keys 领取。")
    h = _hash_key(x_api_key)
    row = db.query(SkillApiKey).filter(SkillApiKey.key_hash == h).first()
    if not row:
        raise HTTPException(401, "无效的 API Key")
    if row.status == "disabled":
        raise HTTPException(403, "该 Key 已被禁用")
    if row.status == "frozen":
        raise HTTPException(403, f"该 Key 已被冻结: {row.frozen_reason or '异常用量'}")
    # trial/pro 到期自动降 free(与定时任务同口径)
    _downgrade_if_expired(row, db)
    return row


def _get_api_key(x_api_key: str = Header(default="", alias="X-API-Key"), db: Session = Depends(get_db)) -> SkillApiKey:
    return _validate_api_key_row(x_api_key, db)


def _header_str(request: Request, name: str) -> str:
    """安全读 header(Mock/异常一律回落空串)。"""
    try:
        v = request.headers.get(name) or ""
        return v if isinstance(v, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def _optional_jwt_user(authorization: str, db: Session) -> _User | None:
    """从 Authorization: Bearer 解 JWT; 缺失/无效/禁用返回 None(降级 guest)。"""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization[7:].strip()
    if not token:
        return None
    try:
        from src.core.auth_tokens import decode_token as _decode

        payload = _decode(token)
        if not payload:
            return None
        user = db.query(_User).filter(_User.id == payload.get("sub", "")).first()
        if not user or not user.is_active:
            return None
        if user.token_version != int(payload.get("ver", 0)):
            return None
        return user
    except Exception as e:  # noqa: BLE001
        logger.debug("skill gateway JWT 解析失败, 降级 guest: %r", e)
        return None


@dataclass
class _CallIdentity:
    """run_skill 三通道鉴权结果(统一身份 2026-09-16)。

    channel: api | web | guest
    api_key_id: 游客 / 未关联 key 的 web 为 0
    rate_key: 限流标识 —— API/web 关联 key 共用 key_hash 实现同用户共享配额
    """

    channel: str
    api_key_id: int
    user_id: str | None
    rate_key: str
    tier: str
    daily_limit: int
    key_row: SkillApiKey | None


def _best_active_key_for_user(db: Session, user_id: str) -> SkillApiKey | None:
    """该用户名下最优 active key(档位优先, 同档看额度)。用于 web/API 共享配额。"""
    keys = (
        db.query(SkillApiKey)
        .filter(
            SkillApiKey.user_id == user_id,
            SkillApiKey.status == "active",
        )
        .all()
    )
    best: SkillApiKey | None = None
    for k in keys:
        k_rank = TIER_RANK.get(k.tier or "free", 0)
        b_rank = TIER_RANK.get(best.tier or "free", 0) if best else -1
        if best is None or k_rank > b_rank:
            best = k
        elif k_rank == b_rank and best is not None and (k.daily_limit or 0) > (best.daily_limit or 0):
            best = k
    return best


def _web_call_identity(user: _User, db: Session) -> _CallIdentity:
    """JWT 登录用户: channel=web; 有关联 key 则共享其配额, 否则 free 档按 user 限流。"""
    refresh_tier_configs(db)
    uid = str(user.id)
    best = _best_active_key_for_user(db, uid)
    if best is not None:
        # trial/pro 到期降 free(与 _validate_api_key_row 同口径)
        _downgrade_if_expired(best, db)
        return _CallIdentity(
            channel="web",
            api_key_id=best.id,
            user_id=uid,
            rate_key=best.key_hash,  # 与该 key 的 API 调用共享配额
            tier=best.tier,
            daily_limit=best.daily_limit,
            key_row=best,
        )
    return _CallIdentity(
        channel="web",
        api_key_id=0,
        user_id=uid,
        rate_key=f"web_user:{uid}",
        tier="free",
        daily_limit=TIER_DAILY_LIMIT["free"],
        key_row=None,
    )


def _resolve_call_identity(
    x_api_key: str,
    authorization: str,
    request: Request,
    db: Session,
) -> _CallIdentity:
    """三通道: API Key 优先 → JWT → 游客。游客在此完成 IP 限流。"""
    # 1) API Key(原路径不破坏)
    if x_api_key and x_api_key.startswith("sk_"):
        row = _validate_api_key_row(x_api_key, db)
        return _CallIdentity(
            channel="api",
            api_key_id=row.id,
            user_id=(str(row.user_id) if row.user_id else None),
            rate_key=row.key_hash,
            tier=row.tier,
            daily_limit=row.daily_limit,
            key_row=row,
        )
    # 2) JWT 登录(web)
    user = _optional_jwt_user(authorization, db)
    if user is not None:
        return _web_call_identity(user, db)
    # 3) 游客: IP 限流 + 仅 free skill
    # 真实 IP(XFF 感知) —— 直接读 client.host 在 nginx 后面全是 127.0.0.1,
    # 游客的"每 IP 10 次/天"会退化成"全站共用一个桶"(2026-11-03 修)。
    ip = _client_ip(request)
    _check_guest_rate(ip)
    return _CallIdentity(
        channel="guest",
        api_key_id=0,
        user_id=None,
        rate_key=f"guest:{ip}",
        tier="free",
        daily_limit=GUEST_DAILY_LIMIT,
        key_row=None,
    )


def _effective_tier_min(name: str, meta: dict[str, Any], db=None) -> str:
    """skill 实际最低档位 = 运行时免费档覆盖优先, 否则 OPEN_SKILLS 内置档位。

    2026-09-18: 让 owner 能在「免费档」面板里把某个 skill 调回 free(或提到 pro),
    不用改代码发版; 配置读取失败时回落内置档位(宁可严一点, 不放行)。
    """
    builtin = str(meta.get("tier_min") or "free")
    try:
        from src.core import free_tier

        return free_tier.skill_tier_min(name, builtin, db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 skill 档位覆盖失败, 用内置档位 %s: %r", builtin, exc)
        return builtin


def _check_skill_tier(name: str, row: SkillApiKey) -> None:
    meta = OPEN_SKILLS.get(name)
    if not meta:
        if name in BLOCKED_SKILLS:
            raise HTTPException(403, f"该 skill 不对外开放: {name}")
        raise HTTPException(404, f"未知 skill: {name}")
    need = _effective_tier_min(name, meta)
    if TIER_RANK[row.tier] < TIER_RANK[need]:
        _raise_pro_required(
            f"skill {name} 需要 {need} 档位(当前 {row.tier})，{PRO_UPSELL_MSG}",
            skill=name,
            need_tier=need,
            current_tier=row.tier,
        )


def _check_call_tier(name: str, ident: _CallIdentity) -> None:
    """按调用身份校验 skill 档位; 游客只放行 tier_min=free。"""
    meta = OPEN_SKILLS.get(name)
    if not meta:
        if name in BLOCKED_SKILLS:
            raise HTTPException(403, f"该 skill 不对外开放: {name}")
        raise HTTPException(404, f"未知 skill: {name}")
    need = _effective_tier_min(name, meta)
    if ident.channel == "guest":
        if need != "free":
            _raise_pro_required(
                f"该能力需 {need} 档位（游客仅可调用免费 skill），{PRO_UPSELL_MSG}",
                skill=name,
                need_tier=need,
                current_tier="guest",
            )
        return
    if TIER_RANK.get(ident.tier, 0) < TIER_RANK[need]:
        _raise_pro_required(
            f"skill {name} 需要 {need} 档位(当前 {ident.tier})，{PRO_UPSELL_MSG}",
            skill=name,
            need_tier=need,
            current_tier=ident.tier,
        )


# ── 业务有效性埋点(2026-12-12, P0b) ─────────────────────────────────
#: 响应头: 与响应体 `data_status` 同值, 便于日志/网关/客户端不解析 body 也能判。
#: 只新增头, 不改任何既有头/状态码。
_SKILL_STATUS_HEADER = "X-Skill-Data-Status"


def _set_status_header(response: Any, quality: Any) -> None:
    """把业务状态写到真实 HTTP 响应头。

    直接调用 `run_skill(...)` 的单测没有 Response 对象(response=None), 这里静默跳过;
    写头失败也绝不影响响应体。
    """
    try:
        if response is not None and getattr(response, "headers", None) is not None:
            response.headers[_SKILL_STATUS_HEADER] = quality.status
    except Exception as e:  # noqa: BLE001
        logger.debug("响应头写入失败(忽略): %r", e)


def _log_effectiveness(
    *,
    skill: str,
    quality: Any,
    channel: str,
    api_key_id: int,
    user_id: str | None,
    http_status: int,
    duration_ms: int,
    cached: bool = False,
) -> None:
    """把「技术成功 vs 业务有效」写成单行结构化日志。

    为什么不落库: `skill_usage` 没有业务状态列, 本卡不改 schema(迁移方案交 P0b 统一编号)。
    在此之前日志是唯一出口 —— 因此字段必须自解释: 谁/哪条通道/哪次调用/什么状态/证据。
    记录失败绝不阻塞请求。
    """
    try:
        payload = {
            "event": "skill_run_effectiveness",
            "skill": skill,
            "channel": channel or "unknown",
            "api_key_id": int(api_key_id or 0),
            "user_id": user_id,
            "http_status": int(http_status),
            "technical_ok": bool(quality.technical_ok),
            "data_status": quality.status,
            "data_status_label": quality.label,
            "data_effective": bool(quality.effective),
            "data_status_evidence": quality.evidence,
            "cached": bool(cached),
            "duration_ms": int(duration_ms),
        }
        # 级别口径: 技术失败(没跑通)与需关注的业务态 → WARNING;
        # `no_data` 是正常业务态(盘中很多榜单本来就没数据) → INFO, 不刷告警。
        needs_attention = (not quality.technical_ok) or quality.status in sdq.ATTENTION_STATUSES
        level = logging.WARNING if needs_attention else logging.INFO
        logger.log(
            level,
            "skill_run_effectiveness %s",
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
        )
    except Exception as e:  # noqa: BLE001 —— 埋点失败不能把请求打挂
        logger.debug("skill_run_effectiveness 记录失败(忽略): %r", e)


def _raise_with_status(
    exc: HTTPException,
    quality: Any,
    *,
    skill: str,
    channel: str,
    api_key_id: int,
    user_id: str | None,
) -> None:
    """执行前被拒(401/402/403/429/404)的统一埋点: 记日志 + 在异常上挂状态头。

    不写 `skill_usage` 行 —— 被拒的调用不该吃掉用户配额(行为与改动前一致)。
    调用方随后 `raise`(保留原状态码/detail/既有头, 如 X-Pro-Required)。
    """
    _log_effectiveness(
        skill=skill,
        quality=quality,
        channel=channel,
        api_key_id=api_key_id,
        user_id=user_id,
        http_status=int(getattr(exc, "status_code", 0) or 0),
        duration_ms=0,
    )
    try:
        headers = dict(getattr(exc, "headers", None) or {})
        headers.setdefault(_SKILL_STATUS_HEADER, quality.status)
        exc.headers = headers
    except Exception as e:  # noqa: BLE001
        logger.debug("拒绝响应挂状态头失败(忽略): %r", e)


# ── 请求/响应模型 ────────────────────────────────────────────────────

class KeyRegisterRequest(BaseModel):
    owner_label: str = Field(default="", max_length=64, description="手机号或微信标识(可选)")
    trial: bool = Field(default=True, description="是否领取 10 天试用(500次/天)")


class SkillRunRequest(BaseModel):
    """Skill 执行请求体。正式契约: {"args": {...}, "format": "json"}。"""

    # 兼容垫片(2026-10-23): 早期文档/调试台把参数裸放顶层({"symbol": "..."}),
    # 那时 args 恒为 {} → 所有需要参数的 skill 必败且静默丢参。
    # 这里放开 extra 并在 args 为空时把顶层键折叠进 args; 显式 args 永远优先。
    # 新客户端请一律走 args, 顶层裸参仅为向后兼容。
    model_config = ConfigDict(extra="allow")

    args: dict[str, Any] = Field(default_factory=dict)
    format: str = Field(default="html", description="输出格式: html(默认, 内嵌 JSON) / json")

    @model_validator(mode="after")
    def _fold_legacy_top_level_args(self) -> "SkillRunRequest":
        extra = {k: v for k, v in (self.model_extra or {}).items() if k != "format"}
        if extra and not self.args:
            self.args = dict(extra)
        return self


class SkillRunResponse(BaseModel):
    skill: str
    result: str
    caliber: str
    risk: str
    duration_ms: int
    format: str = "html"
    # 2026-12-12 (P0b 埋点, 只新增字段): 业务有效性。
    # HTTP 200 = 请求走通(technical_ok) —— **不再**代表"拿到了有效数据";
    # 唯一判据是 `data_effective`(= data_status == "ok")。旧客户端忽略这四个字段即可,
    # 老字段(skill/result/caliber/risk/duration_ms/format)语义与顺序都没变。
    data_status: str = sdq.STATUS_UNKNOWN
    data_status_label: str = sdq.LABELS[sdq.STATUS_UNKNOWN]
    data_effective: bool = False
    data_status_evidence: str = ""


# ── 路由 ────────────────────────────────────────────────────────────

@router.get("/skills/catalog")
def skill_catalog(db: Session = Depends(get_db)) -> dict:
    """公开 skill 目录(无需鉴权, 2026-09-16 开发者文档页)。

    只返回文档/调试台所需公开字段: name / description / tier_min / slow /
    caliber / params(JSON Schema properties) / required。
    **不返回** 密钥、用量、内部配置、黑名单明细 —— 敏感信息仍走鉴权后的 list_skills。
    档位限流数字一并回传(读 tier_configs, 热更新), 前端文档不再硬编码。
    """
    refresh_tier_configs(db)
    skills: list[dict[str, Any]] = []
    for name, meta in OPEN_SKILLS.items():
        tool = CHAT_TOOL_REGISTRY.get(name)
        schema_fn = (tool.schema or {}).get("function", {}) if tool and tool.schema else {}
        parameters = schema_fn.get("parameters") or {}
        props = parameters.get("properties") or {}
        required = parameters.get("required") or []
        skills.append({
            "name": name,
            "description": schema_fn.get("description") or "",
            "tier_min": meta["tier_min"],
            "slow": bool(meta.get("slow")),
            "caliber": tool.caliber if tool else "",
            "params": props,
            "required": required,
        })
    return {
        "skills": skills,
        "tiers": {
            "guest": {"daily_limit": GUEST_DAILY_LIMIT},
            "free": {
                "daily_limit": TIER_DAILY_LIMIT["free"],
                "burst": TIER_BURST["free"],
                "refill_per_min": TIER_REFILL_PER_MIN["free"],
            },
            "trial": {
                "daily_limit": TIER_DAILY_LIMIT["trial"],
                "burst": TIER_BURST["trial"],
                "refill_per_min": TIER_REFILL_PER_MIN["trial"],
                "days": TRIAL_DAYS,
            },
            "pro": {
                "daily_limit": TIER_DAILY_LIMIT["pro"],
                "burst": TIER_BURST["pro"],
                "refill_per_min": TIER_REFILL_PER_MIN["pro"],
            },
        },
        "endpoint": "POST /api/skills/{name}/run",
    }


@router.get("/skills")
def list_skills(row: SkillApiKey = Depends(_get_api_key)) -> dict:
    """列出当前 key 可调用的 skill(含 schema)。"""
    out = []
    for name, meta in OPEN_SKILLS.items():
        tool = CHAT_TOOL_REGISTRY.get(name)
        allowed = TIER_RANK[row.tier] >= TIER_RANK[meta["tier_min"]]
        out.append({
            "name": name,
            "allowed": allowed,
            "tier_min": meta["tier_min"],
            "slow": meta["slow"],
            "caliber": tool.caliber if tool else "",
            "schema": (tool.schema or {}).get("function", {}) if tool and tool.schema else None,
        })
    return {
        "tier": row.tier,
        "daily_limit": row.daily_limit,
        "skills": out,
        "blocked": sorted(BLOCKED_SKILLS),
    }


@router.post("/skills/{name}/run", response_model=SkillRunResponse)
async def run_skill(
    name: str,
    body: SkillRunRequest,
    request: Request,
    db: Session = Depends(get_db),
    # 必须排在 db 之后并带默认值: 既有单测是按位置 `run_skill(name, body, req, db)` 直接调用的,
    # 插到前面会静默把 db 传进 response(2026-12-12 实测踩到)。FastAPI 按注解注入 Response。
    response: Response = None,  # type: ignore[assignment]
) -> SkillRunResponse:
    """执行开放 skill。三通道: API Key / JWT(web) / 游客。

    只返回 handler 输出字符串 + 口径 + 风险提示。

    2026-12-12 (P0b 埋点): 返回值**新增** `data_status` / `data_status_label` /
    `data_effective` / `data_status_evidence` 四个字段, 并在响应头
    `X-Skill-Data-Status` 暴露同一状态。HTTP 200 只代表请求走通, 是否拿到有效数据
    一律看 `data_effective` —— 老字段与 HTTP 成功结构不变。
    """
    x_api_key = _header_str(request, "X-API-Key")
    authorization = _header_str(request, "Authorization")
    try:
        ident = _resolve_call_identity(x_api_key, authorization, request, db)
    except HTTPException as e:
        # 凭证缺失/游客额度用尽: 此时还没有 ident, 只能按"完全无凭证 = 游客"标 channel。
        _raise_with_status(
            e,
            sdq.classify_rejection(e.status_code, getattr(e, "detail", None)),
            skill=name,
            channel=("guest" if not (x_api_key or authorization) else "unknown"),
            api_key_id=0,
            user_id=None,
        )
        raise

    try:
        _check_call_tier(name, ident)
        # 游客 IP 限流已在 _resolve_call_identity 完成; api/web 走令牌桶+日配额
        if ident.channel != "guest":
            _check_rate_limit(ident.rate_key, ident.daily_limit, tier=ident.tier)
    except HTTPException as e:
        # 权限/档位/配额在执行前就被拒: **不写 skill_usage**(被拒的调用不该吃配额),
        # 只留结构化日志 + 响应头, 让"拒了多少次/拒给谁"可查。
        _raise_with_status(
            e,
            sdq.classify_rejection(e.status_code, getattr(e, "detail", None)),
            skill=name,
            channel=ident.channel,
            api_key_id=ident.api_key_id,
            user_id=ident.user_id,
        )
        raise

    tool = CHAT_TOOL_REGISTRY.get(name)
    if tool is None:
        raise HTTPException(404, f"未知 skill: {name}")

    # 热点缓存(并发优化任务2): quote/技术类短 TTL, 同 symbol 并发只打一次上游
    # key 含 format, 避免 html/json 互相命中缓存返回错误格式
    _fmt = (body.format or "html").lower().strip()
    if _fmt not in ("html", "json"):
        _fmt = "html"
    cache_key = _run_cache_key(name, _fmt, body.args)
    ip = _client_ip(request)
    cached = _hot_cache_get(cache_key)
    if cached is not None:
        # 命中: 仍然记账(配额照算), 但不打上游、不触发突增冻结
        # 业务状态沿用写入时存下的判定(旧条目无该字段 → unknown, 不重新猜)
        cached_quality = sdq.quality_from_cached(cached)
        _log_usage(
            db, ident.api_key_id, name, 200, 0,
            channel=ident.channel, user_id=ident.user_id, client_ip=ip,
            data_status=cached_quality.status,
            data_status_evidence=cached_quality.evidence,
        )
        _log_effectiveness(
            skill=name, quality=cached_quality, channel=ident.channel,
            api_key_id=ident.api_key_id, user_id=ident.user_id,
            http_status=200, duration_ms=0, cached=True,
        )
        _set_status_header(response, cached_quality)
        if ident.key_row is not None:
            ident.key_row.last_used_at = db_now_naive()
            db.commit()
        return SkillRunResponse(**cached)

    t0 = time.monotonic()
    try:
        # 开放 skill 均为行情/市场数据类, 不传 user(个人数据类已被 BLOCKED)
        result = await tool.handler(db, body.args or {}, None)
        if not isinstance(result, str):
            result = str(result)
        # 2026-12-12: 先判定业务有效性(必须在合规追加提示之前, 用 handler 的原始输出)
        quality = sdq.classify_result(result, technical_ok=True)
        # Phase 3.1: 投顾红线词扫描
        result, red_hits = _compliance_wrap(result)
        duration_ms = int((time.monotonic() - t0) * 1000)
    except Exception as e:  # noqa: BLE001
        duration_ms = int((time.monotonic() - t0) * 1000)
        quality = sdq.classify_exception(e, technical_ok=False)
        _log_usage(
            db, ident.api_key_id, name, 500, duration_ms,
            channel=ident.channel, user_id=ident.user_id, client_ip=ip,
            data_status=quality.status, data_status_evidence=quality.evidence,
        )
        _log_effectiveness(
            skill=name, quality=quality, channel=ident.channel,
            api_key_id=ident.api_key_id, user_id=ident.user_id,
            http_status=500, duration_ms=duration_ms, cached=False,
        )
        # 500 保持原语义(不改对外错误码), 但把"是超时还是解析炸了"放进响应头与日志。
        raise HTTPException(
            500,
            f"skill 执行失败: {e!r}",
            headers={_SKILL_STATUS_HEADER: quality.status},
        )

    _log_usage(
        db, ident.api_key_id, name, 200, duration_ms,
        channel=ident.channel, user_id=ident.user_id, client_ip=ip,
        data_status=quality.status, data_status_evidence=quality.evidence,
    )
    _log_effectiveness(
        skill=name, quality=quality, channel=ident.channel,
        api_key_id=ident.api_key_id, user_id=ident.user_id,
        http_status=200, duration_ms=duration_ms, cached=False,
    )
    _set_status_header(response, quality)
    if ident.key_row is not None:
        ident.key_row.last_used_at = db_now_naive()
        db.commit()
        # Phase 2.3: 突增检测(仅 API Key 路径)
        _detect_spike_and_freeze(db, ident.key_row)

    risk = RISK_DISCLAIMER
    if red_hits:
        risk = f"{RISK_DISCLAIMER} | 合规: 命中红线词 {red_hits}"

    fmt = (body.format or "html").lower().strip()
    if fmt not in ("html", "json"):
        fmt = "html"

    payload = _structured_payload(result, name, tool.caliber, risk, duration_ms, quality=quality)
    if fmt == "json":
        rendered = _render_json(payload)
    elif name == "get_stock_report":
        rendered = _render_report_html(payload)
    else:
        rendered = _render_html(payload)

    resp = SkillRunResponse(
        skill=name,
        result=rendered,
        caliber=tool.caliber,
        risk=risk,
        duration_ms=duration_ms,
        format=fmt,
        **quality.as_fields(),
    )
    # 缓存 3 分钟: key 含 skill+args+format(不同格式不可互相命中)
    _hot_cache_set(cache_key, resp.model_dump())
    return resp


def _log_usage(
    db: Session,
    key_id: int,
    skill: str,
    code: int,
    duration_ms: int,
    *,
    channel: str = "api",
    user_id: str | None = None,
    client_ip: str | None = None,
    data_status: str | None = None,
    data_status_evidence: str | None = None,
) -> None:
    try:
        db.add(SkillUsage(
            api_key_id=key_id,
            skill_name=skill,
            status_code=code,
            duration_ms=duration_ms,
            channel=channel or "api",
            user_id=user_id,
            # 落库前收口: 只存合法 IP 且长度受控(列宽 64), 其余统一 unknown
            client_ip=normalize_client_ip(client_ip),
            # 2026-12-12 (P0b): 业务有效性落库; 历史行保持 NULL, 禁止按正文回填。
            data_status=data_status,
            data_status_evidence=(data_status_evidence or "")[:64] or None,
        ))
        db.commit()
    except Exception as e:  # noqa: BLE001
        safe_rollback(db)
        logger.warning("skill_usage 落库失败: %r", e)


# ── Key 注册 / 用量 ─────────────────────────────────────────────────

def _issue_key(
    ip: str,
    owner_label: str,
    tier: str,
    linked_user_id: str | None,
    db: Session,
) -> dict:
    """签发一把 AppKey(核心逻辑, register_key 与 guest_key 共用)。

    明文 key 只在本次响应返回一次, 服务端只存 hash。
    防刷: 调用方(路由)先做 IP 限流; 此处再做盐校验, 盐不固定直接拒签。
    """
    _require_stable_salt()  # 盐不固定就拒绝签发(否则 key 出生即间歇性 401)
    raw = _gen_key()
    h = _hash_key(raw)
    daily = TIER_DAILY_LIMIT[tier]
    expires = None
    if tier == "trial":
        expires = datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)
    row = SkillApiKey(
        key_hash=h,
        key_prefix=raw[:11],
        owner_label=(owner_label or "").strip()[:64],
        user_id=linked_user_id,
        tier=tier,
        status="active",
        daily_limit=daily,
        expires_at=expires,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "api_key": raw,  # 仅此一次
        "key_prefix": row.key_prefix,
        "tier": row.tier,
        "daily_limit": row.daily_limit,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "note": "请妥善保存 API Key, 服务端不会再次展示明文。",
        "risk": RISK_DISCLAIMER,
    }


@router.post("/keys")
def register_key(
    body: KeyRegisterRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """领取 AppKey。明文 key 只在本次响应返回一次, 服务端只存 hash。

    P1(audit-20260915): 此前完全免鉴权易被刷号, 加 IP 级限流(每小时 5 次)。
    统一身份(2026-09-16): 若带 JWT, 绑定 user_id, 便于 web/API 共享配额。
    """
    ip = _client_ip(request)
    _check_key_issue_ip(ip)          # 同 IP 30 分钟只能领 1 把(2026-11-03)
    refresh_tier_configs(db)
    linked_user_id = None
    jwt_user = _optional_jwt_user(_header_str(request, "Authorization"), db)
    if jwt_user is not None:
        linked_user_id = str(jwt_user.id)
    tier = "trial" if body.trial else "free"
    out = _issue_key(ip, body.owner_label, tier, linked_user_id, db)
    _mark_key_issue_ip(ip)
    return out


@router.post("/guest-key")
def register_guest_key(
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """游客自动领 key: 无凭证即可换取一把 free 档 key(每天限流)。

    与 /keys 的区别: 无需 body, 强制 free 档(非 trial)、owner_label 记 guest、
    不绑定 user_id。用于"游客自动发 key"模型 —— 匿名用户先调此端点拿到 key,
    后续凭 key 调 /api/skills/{name}/run, 走 free 档限流(100 次/天)。
    防刷: 同 IP 30 分钟只能领 1 把(_check_key_issue_ip, biz_cache 计数,
    多 worker 共享); 真实 IP 走 XFF 感知判定。
    """
    ip = _client_ip(request)
    _check_key_issue_ip(ip)          # 同 IP 30 分钟只能领 1 把(2026-11-03)
    refresh_tier_configs(db)
    out = _issue_key(ip, "guest", "free", None, db)
    _mark_key_issue_ip(ip)
    return out


def _usage_by_channel(db: Session, base_filters: list, day_start: datetime) -> dict[str, int]:
    """当日用量按 channel 聚合(旧数据 channel 可能为空, 归入 api)。"""
    rows = (
        db.query(SkillUsage.channel, SkillUsage.id)
        .filter(*base_filters, SkillUsage.created_at >= day_start)
        .all()
    )
    out: dict[str, int] = {}
    for ch, _rid in rows:
        key = (ch or "api").strip() or "api"
        out[key] = out.get(key, 0) + 1
    return out


from src.web.api.auth import require_owner as _require_owner

# ── 用量监控(2026-11-04): 自助 /api/usage + 管理端 analytics ──────────

#: 管理端只开放两个窗口: 周报(7) / 月报(30)。任意天数会让前端图表的横轴
#: 和"每日新增"对比失去意义, 也让 SQL 窗口不受控。
_USAGE_ANALYTICS_DAYS: tuple[int, ...] = (7, 30)

#: Top IP 报表展示条数。
_USAGE_TOP_IP_SHOW = 10

#: IP 聚合先在 SQL 侧取前 N 个**原始值**, 再归一化合并脏值; 避免把全表 IP 拉进内存。
#: 仅用于"差异过大时的降级采样", 正常路径见 `_USAGE_UNIQUE_IP_CAP`。
_USAGE_TOP_IP_SCAN = 200

#: 精确统计 `unique_ips` 时最多扫多少个不同原始值(分组后行数, 不是调用行数)。
#: 归并脏值必须在 Python 里做(IPv6 压缩写法 / IPv4-mapped / unknown 都无法跨方言
#: 用 SQL 归并), 所以这里给一个明确上限: 超过就**不宣称准确值**, 返回
#: `unique_ips=null` + `unique_ips_exact=false`, 而不是拿前 200 条的条数冒充全量。
#: 2026-11-04 复核: 首版 `.limit(200)` 之后 `len(ip_totals)` 直接当 unique_ips,
#: 窗口内来源超过 200 个时每次都返回 200 附近, 数字稳定但**是错的**。
_USAGE_UNIQUE_IP_CAP = 5000


def _as_day_text(value: Any) -> str | None:
    """把 SQL 分桶结果(PG=date / SQLite='YYYY-MM-DD' 字符串)统一成日期文本。"""
    if value is None:
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def _second_bucket(db: Session):
    """按秒分桶的 SQL 表达式(方言感知): PG 用 date_trunc, SQLite 用 strftime。

    峰值必须由 SQL 聚合算出 —— 把最近 60 秒的行全取回 Python 数一遍在高流量下
    同样是一次不小的拉取, 而 group_by+count 只要一行结果。
    """
    bind = db.get_bind()
    dialect = (getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    if dialect == "postgresql":
        return func.date_trunc("second", SkillUsage.created_at)
    return func.strftime("%Y-%m-%d %H:%M:%S", SkillUsage.created_at)


@router.get("/usage")
def get_usage(
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """自查当日用量与剩余配额。

    - 带 X-API-Key: *** key 查(兼容旧路径)
    - 仅 JWT: 按 user_id 查该用户全部 channel 用量(不分 channel 汇总)
    - 响应含 by_channel 统计

    2026-11-04 恢复: 上一版新增 admin analytics 时把本函数的 `@router.get("/usage")`
    装饰器和函数签名一起替换掉了, 整个函数体沦为上一函数 `return` 之后的死代码
    —— 路由不存在但代码还在, 任何 `/api/usage` 请求 404。此处按原样恢复声明。

    2026-11-04 口径对齐: 日界改回**配额日界**(UTC 自然日, 见 `quota_day_key`),
    与 `_check_rate_limit` 扣额度的窗口完全一致。此前用 `db_now_naive()` 的北京
    零点去数, 北京 00:00-08:00 期间展示的 `used_today` 比配额实际计数少 8 小时,
    `remaining_today` 偏大(用户以为还有额度, 下一次调用就 429)。
    """
    refresh_tier_configs(db)
    x_api_key = _header_str(request, "X-API-Key")
    authorization = _header_str(request, "Authorization")
    # 窗口 = 配额窗口(UTC 自然日), 且换成与 created_at 列相同口径的 naive 时间。
    quota_day, day_start = quota_day_start_naive()

    if x_api_key and x_api_key.startswith("sk_"):
        row = _validate_api_key_row(x_api_key, db)
        today = db.query(SkillUsage).filter(  # scoped-check: allow — api_key_id 来源于已验证的 API key
            SkillUsage.api_key_id == row.id,
            SkillUsage.created_at >= day_start,
        ).count()
        by_channel = _usage_by_channel(db, [SkillUsage.api_key_id == row.id], day_start)
        remaining = max(0, row.daily_limit - today)
        return {
            "tier": row.tier,
            "status": row.status,
            "daily_limit": row.daily_limit,
            "used_today": today,
            "remaining_today": remaining,
            "quota_day": quota_day,
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
            "by_channel": by_channel,
        }

    user = _optional_jwt_user(authorization, db)
    if user is None:
        raise HTTPException(
            401,
            "缺少 API Key 或登录凭证。请先登录或 POST /api/keys 领取。",
        )
    uid = str(user.id)
    # 按 user_id 查该用户全部 channel 用量(不分 channel)
    today = db.query(SkillUsage).filter(
        SkillUsage.user_id == uid,
        SkillUsage.created_at >= day_start,
    ).count()
    by_channel = _usage_by_channel(db, [SkillUsage.user_id == uid], day_start)
    best = _best_active_key_for_user(db, uid)
    daily_limit = best.daily_limit if best is not None else TIER_DAILY_LIMIT["free"]
    tier = best.tier if best is not None else "free"
    return {
        "tier": tier,
        "status": "active",
        "daily_limit": daily_limit,
        "used_today": today,
        "remaining_today": max(0, daily_limit - today),
        "quota_day": quota_day,
        "expires_at": best.expires_at.isoformat() if best is not None and best.expires_at else None,
        "by_channel": by_channel,
    }


@router.get("/admin/analytics/usage-trends")
@allow_cross_user  # 管理员全局 API Key 用量走势, 按设计跨用户聚合; 门禁=_require_owner(严格 admin token)
def get_admin_usage_analytics(
    days: int = Query(default=7, description="统计窗口天数, 仅支持 7 / 30"),
    db: Session = Depends(get_db),
    user: _User = Depends(_require_owner),
) -> dict:
    """管理后台: API Key 用量监控分析(2026-11-04)。

    修复后的口径:

    - **权限**: 走 `auth.require_owner`。生产严格模式(STRICT_ADMIN_TOKEN=1)下要求
      用户会话 + admin 受众 token 双身份, 且 role=owner。首版这里是
      `role != "owner" and uid not in ("admin", "1", 1)` 的手写判断 —— 把
      "id 恰好是 1 / 用户名恰好叫 admin" 当管理员, 是提权口, 已删。
    - **时间**: 一律 `db_now_naive()` 与列同口径。首版用 `datetime.now(timezone.utc)`
      去比 PG 的**北京 naive** `created_at`(func.now()) → 窗口静默偏 8 小时,
      "今天"的桶永远缺 8 小时。
    - **窗口**: 只允许 7 / 30 天; 返回按天**连续**序列(无数据补 0), 首尾对齐自然日。
    - **聚合**: 日走势、每日新增 key、Top skill、Top IP 全部 SQL `group_by`,
      不再把窗口内全部行 `.all()` 到 Python 里循环(首版 `usage_rows` 即全量拉取,
      月窗口下是几十万行)。
    - **QPS**: 10s / 60s 精确均值(= 计数/秒数) + 最近 60 秒的每秒峰值(SQL 按秒聚合)。
    - **IP**: 只接受合法 IP 且长度受控(`normalize_client_ip`), 脏值/空值归入
      "unknown" 并**保留该档**, 不丢弃也不冒充真实来源。`unique_ips` 走全量归并
      精确统计(上限 `_USAGE_UNIQUE_IP_CAP` 个不同原始值), 超过上限返回
      `unique_ips=null` + `unique_ips_exact=false` + `top_ips_truncated=true`
      —— 不拿采样条数冒充准确值。
    """
    if days not in _USAGE_ANALYTICS_DAYS:
        allowed = " / ".join(str(d) for d in _USAGE_ANALYTICS_DAYS)
        raise HTTPException(400, f"days 仅支持 {allowed} 天")

    now = db_now_naive()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = today - timedelta(days=days - 1)
    dates = [(window_start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]

    # ── 1) 实时 QPS(有界 60s 窗口) ──
    t10 = now - timedelta(seconds=10)
    t60 = now - timedelta(seconds=60)
    samples_10s = int(
        db.query(func.count(SkillUsage.id))
        .filter(SkillUsage.created_at >= t10, SkillUsage.created_at <= now)
        .scalar()
        or 0
    )
    samples_60s = int(
        db.query(func.count(SkillUsage.id))
        .filter(SkillUsage.created_at >= t60, SkillUsage.created_at <= now)
        .scalar()
        or 0
    )
    sec_col = _second_bucket(db)
    peak_row = (
        db.query(sec_col.label("sec"), func.count(SkillUsage.id).label("calls"))
        .filter(SkillUsage.created_at >= t60, SkillUsage.created_at <= now)
        .group_by(sec_col)
        .order_by(func.count(SkillUsage.id).desc())
        .limit(1)
        .first()
    )
    qps = {
        "current_10s": round(samples_10s / 10.0, 2),
        "avg_60s": round(samples_60s / 60.0, 2),
        "peak_per_sec": int(peak_row[1]) if peak_row is not None else 0,
        "peak_second": str(peak_row[0]) if peak_row is not None else None,
        "samples_10s": samples_10s,
        "samples_60s": samples_60s,
    }

    # ── 2) 每日调用量(SQL 按天聚合) ──
    usage_day_col = func.date(SkillUsage.created_at)
    usage_daily_rows = (
        db.query(usage_day_col.label("day"), func.count(SkillUsage.id).label("calls"))
        .filter(SkillUsage.created_at >= window_start, SkillUsage.created_at <= now)
        .group_by(usage_day_col)
        .all()
    )
    calls_by_day = {
        day_text: int(calls or 0)
        for day_text, calls in ((_as_day_text(d), c) for d, c in usage_daily_rows)
        if day_text
    }

    # ── 3) 每日新增 API Key(SQL 按天聚合) ──
    key_day_col = func.date(SkillApiKey.created_at)
    key_daily_rows = (
        db.query(key_day_col.label("day"), func.count(SkillApiKey.id).label("calls"))
        .filter(SkillApiKey.created_at >= window_start, SkillApiKey.created_at <= now)
        .group_by(key_day_col)
        .all()
    )
    new_keys_by_day = {
        day_text: int(calls or 0)
        for day_text, calls in ((_as_day_text(d), c) for d, c in key_daily_rows)
        if day_text
    }

    daily_trend = [
        {
            "date": d,
            "new_keys": new_keys_by_day.get(d, 0),
            "total_calls": calls_by_day.get(d, 0),
        }
        for d in dates
    ]

    # ── 4) Top Skills(中文标签; 未收录保留原名并标注) ──
    skill_rows = (
        db.query(SkillUsage.skill_name, func.count(SkillUsage.id).label("calls"))
        .filter(SkillUsage.created_at >= window_start, SkillUsage.created_at <= now)
        .group_by(SkillUsage.skill_name)
        .order_by(func.count(SkillUsage.id).desc())
        .limit(15)
        .all()
    )
    top_skills = [
        {
            "skill_name": name or "unknown",
            "display_name": label_for(name),
            "known": is_known_label(name),
            "count": int(calls or 0),
        }
        for name, calls in skill_rows
    ]

    # ── 5b) 按 API Key 聚合的客户端 IP 分布（2026-11-04 新增：满足 IP 对应 Key 的需求）──
    key_ip_rows = (
        db.query(
            SkillUsage.api_key_id,
            SkillUsage.client_ip,
            func.count(SkillUsage.id).label("calls"),
        )
        .filter(SkillUsage.created_at >= window_start, SkillUsage.created_at <= now)
        .group_by(SkillUsage.api_key_id, SkillUsage.client_ip)
        .all()
    )
    # 查出所有涉及的 key 信息方便展示
    key_ids_set = {row[0] for row in key_ip_rows if row[0]}
    key_meta_map = {}
    if key_ids_set:
        k_rows = db.query(SkillApiKey.id, SkillApiKey.key_prefix, SkillApiKey.owner_label).filter(SkillApiKey.id.in_(key_ids_set)).all()
        for kid, kpref, olabel in k_rows:
            key_meta_map[kid] = {"key_prefix": kpref or f"id#{kid}", "owner_label": olabel or "无标签"}

    key_ip_grouped: dict[int, dict[str, Any]] = {}
    for kid, raw_ip, calls in key_ip_rows:
        if not kid:
            continue
        if kid not in key_ip_grouped:
            meta = key_meta_map.get(kid, {"key_prefix": f"id#{kid}", "owner_label": "无标签"})
            key_ip_grouped[kid] = {
                "api_key_id": kid,
                "key_prefix": meta["key_prefix"],
                "owner_label": meta["owner_label"],
                "ips_map": {},
                "total_calls": 0,
            }
        norm_ip = normalize_client_ip(raw_ip)
        g = key_ip_grouped[kid]
        g["ips_map"][norm_ip] = g["ips_map"].get(norm_ip, 0) + int(calls or 0)
        g["total_calls"] += int(calls or 0)

    keys_with_ips = []
    for kid, data in sorted(key_ip_grouped.items(), key=lambda kv: kv[1]["total_calls"], reverse=True)[:20]:
        ips_list = [
            {"ip": ip, "count": cnt}
            for ip, cnt in sorted(data["ips_map"].items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        keys_with_ips.append({
            "api_key_id": kid,
            "key_prefix": data["key_prefix"],
            "owner_label": data["owner_label"],
            "total_calls": data["total_calls"],
            "ips": ips_list,
        })
    # 先按原始值分组(最多 CAP+1 行)判断能否精确统计; 归并脏值/写法变体在 Python 里做。
    ip_rows = (
        db.query(SkillUsage.client_ip, func.count(SkillUsage.id).label("calls"))
        .filter(SkillUsage.created_at >= window_start, SkillUsage.created_at <= now)
        .group_by(SkillUsage.client_ip)
        .order_by(func.count(SkillUsage.id).desc())
        .limit(_USAGE_UNIQUE_IP_CAP + 1)
        .all()
    )
    exact = len(ip_rows) <= _USAGE_UNIQUE_IP_CAP
    # 超上限时只展示前 N 个原始值归并出的 Top IP, 并显式标注 top_ips_truncated。
    sample = ip_rows if exact else ip_rows[:_USAGE_TOP_IP_SCAN]
    ip_totals: dict[str, int] = {}
    for raw_ip, calls in sample:
        key_ip = normalize_client_ip(raw_ip)
        ip_totals[key_ip] = ip_totals.get(key_ip, 0) + int(calls or 0)
    top_ips = [
        {"ip": ip, "count": cnt}
        # "unknown" 排在同量级的真实来源之后, 但**保留**, 不隐藏未知来源
        for ip, cnt in sorted(
            ip_totals.items(), key=lambda kv: (-kv[1], kv[0] == UNKNOWN_IP, kv[0])
        )[:_USAGE_TOP_IP_SHOW]
    ]

    return {
        "success": True,
        "days": days,
        "window": {"start": dates[0], "end": dates[-1]},
        "qps": qps,
        "daily_trend": daily_trend,
        "top_skills": top_skills,
        "top_ips": top_ips,
        # 按 API Key 聚合的客户端 IP 分布（哪个 Key 从哪些 IP 调过）。
        # 与上面的 top_ips 是两个视角：top_ips 回答"全站谁在打"，
        # keys_with_ips 回答"这把 Key 被哪些来源用过"——后者才是共用/被盗用的判据。
        "keys_with_ips": keys_with_ips,
        # 精确值; 超过扫描上限时是 null(不拿采样条数冒充)。
        "unique_ips": len(ip_totals) if exact else None,
        "unique_ips_exact": exact,
        # top_ips 是否只来自前 N 个原始值(超过上限时可能漏掉被写法拆分的真实 Top)。
        "top_ips_truncated": not exact,
        "total_calls_in_window": sum(calls_by_day.values()),
    }


# Pro 申请已迁至 src/web/api/pro_billing.py(任务3.1: 落库 + owner 人工审核)。
# 原 /api/pro/apply 仅打日志的 stub 已删除, 避免与新路由冲突。


# ── 用户侧 Key 控制台(2026-09-16): JWT 鉴权, 只操作本人 key ─────────
# 前端 /api-keys 页调用。明文 key 只在创建/重置响应返回一次。

def _require_jwt_user(request: Request, db: Session) -> _User:
    user = _optional_jwt_user(_header_str(request, "Authorization"), db)
    if user is None:
        raise HTTPException(401, "请先登录")
    return user


def _key_to_dict(r: SkillApiKey) -> dict:
    return {
        "id": r.id,
        "key_prefix": r.key_prefix,
        "owner_label": r.owner_label or "",
        "tier": r.tier,
        "status": r.status,
        "daily_limit": r.daily_limit,
        "frozen_reason": r.frozen_reason or "",
        "expires_at": r.expires_at.isoformat() if r.expires_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
    }


@router.get("/keys/my")
def list_my_keys(
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """当前用户名下全部 API Key(不含明文, 只有 prefix)。"""
    user = _require_jwt_user(request, db)
    refresh_tier_configs(db)
    rows = (
        db.query(SkillApiKey)
        .filter(SkillApiKey.user_id == str(user.id))
        .order_by(SkillApiKey.created_at.desc())
        .limit(50)
        .all()
    )
    for r in rows:
        _downgrade_if_expired(r, db)
    return {"keys": [_key_to_dict(r) for r in rows]}


class MyKeyCreateRequest(BaseModel):
    trial: bool = Field(default=False, description="True 则领 trial 档(限时)")
    owner_label: str = Field(default="", max_length=64)


@router.post("/keys/my")
def create_my_key(
    body: MyKeyCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """为当前登录用户创建新 Key。明文只在本次响应返回一次。"""
    user = _require_jwt_user(request, db)
    _check_authed_key_rate(str(user.id))
    refresh_tier_configs(db)
    _require_stable_salt()  # 盐不固定就拒绝签发(否则 key 出生即间歇性 401)
    raw = _gen_key()
    # 档位以用户身份优先: Pro/Owner 在控制台自助建 Key 必须拿到 pro 档,
    # 之前只看 body.trial → pro 用户建出来是 free(100 次/天)。
    role = (getattr(user, "role", "") or "").strip().lower()
    expires = None
    if role in ("pro", "owner"):
        tier = "pro"
    elif body.trial:
        tier = "trial"
        expires = datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)
    else:
        tier = "free"
    row = SkillApiKey(
        key_hash=_hash_key(raw),
        key_prefix=raw[:11],
        owner_label=(body.owner_label or user.username or "")[:64],
        user_id=str(user.id),
        tier=tier,
        status="active",
        daily_limit=TIER_DAILY_LIMIT[tier],
        expires_at=expires,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info("user %s created skill key %s tier=%s", user.username, row.key_prefix, tier)
    return {
        "api_key": raw,  # 仅此一次
        "key": _key_to_dict(row),
        "note": "请妥善保存 API Key, 服务端不会再次展示明文。",
        "risk": RISK_DISCLAIMER,
    }


def _get_owned_key(db: Session, user: _User, key_id: int) -> SkillApiKey:
    row = (
        db.query(SkillApiKey)
        .filter(SkillApiKey.id == key_id, SkillApiKey.user_id == str(user.id))
        .first()
    )
    if not row:
        raise HTTPException(404, "Key 不存在")
    return row


@router.post("/keys/my/{key_id}/reset")
def reset_my_key(
    key_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """重置 Key: 原地换新明文(hash/prefix 更新), 档位/额度/状态保留。

    旧明文立即失效。新明文只在本次响应返回一次。
    """
    user = _require_jwt_user(request, db)
    _check_authed_key_rate(str(user.id))
    row = _get_owned_key(db, user, key_id)
    _require_stable_salt()  # 盐不固定就拒绝签发(否则 key 出生即间歇性 401)
    raw = _gen_key()
    row.key_hash = _hash_key(raw)
    row.key_prefix = raw[:11]
    row.frozen_reason = ""
    if row.status == "frozen":
        row.status = "active"
    db.commit()
    db.refresh(row)
    logger.info("user %s reset skill key id=%s prefix=%s", user.username, row.id, row.key_prefix)
    return {
        "api_key": raw,  # 仅此一次
        "key": _key_to_dict(row),
        "note": "旧 Key 已失效, 请妥善保存新 Key, 服务端不会再次展示明文。",
    }


@router.delete("/keys/my/{key_id}")
def delete_my_key(
    key_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """删除自己的 Key(软删: status=disabled, 行保留供用量审计)。

    与 `/api/keys/{id}` 语义一致; 早期这里是硬删, 导致控制台与
    「已禁用 Key」统计/文档说法自相矛盾。
    """
    user = _require_jwt_user(request, db)
    row = _get_owned_key(db, user, key_id)
    prefix = row.key_prefix
    if row.status == "disabled":
        return {"deleted": True, "id": key_id, "status": row.status, "message": "Key 已是删除状态"}
    row.status = "disabled"
    row.frozen_reason = row.frozen_reason or "用户删除"
    db.commit()
    logger.info("user %s disabled skill key id=%s prefix=%s", user.username, key_id, prefix)
    return {"deleted": True, "id": key_id, "status": row.status, "message": "Key 已删除"}


@router.get("/keys/my/{key_id}/usage")
def my_key_usage(
    key_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """单 Key 用量: 今日(配额日) / 本周(近7天) / 本月(近30天)。

    `used_today` / `remaining_today` 与 `/api/usage`、`_check_rate_limit` 同口径:
    配额按 UTC 自然日结算(见 `quota_day_key`), 不再各写一个"今天"。
    周/月是滚动窗口(近 7/30 天), 只用于展示趋势。
    """
    user = _require_jwt_user(request, db)
    row = _get_owned_key(db, user, key_id)
    quota_day, day_start = quota_day_start_naive()
    week_start = day_start - timedelta(days=6)
    month_start = day_start - timedelta(days=29)

    def _count(since: datetime) -> int:
        # 只按 api_key_id 过滤, 而 row 来自 _get_owned_key(db, user, key_id)(归属已在上游校验),
        # 非跨用户读面 ⇒ 单行豁免(检查器只认查询行尾注释, 故注释放本行)。
        q = db.query(SkillUsage)  # scoped-check: allow (api_key_id 归属已由 _get_owned_key 校验)
        return q.filter(SkillUsage.api_key_id == row.id, SkillUsage.created_at >= since).count()

    today = _count(day_start)
    return {
        "key_id": row.id,
        "key_prefix": row.key_prefix,
        "tier": row.tier,
        "daily_limit": row.daily_limit,
        "used_today": today,
        "remaining_today": max(0, row.daily_limit - today),
        "quota_day": quota_day,
        "used_7d": _count(week_start),
        "used_30d": _count(month_start),
    }


# ── 后台管理(Phase 3.3): 仅 owner(管理面双身份)可操作 ────────────────

from src.web.api.auth import get_current_user as _get_current_user  # noqa: E402
from src.db.models import User as _User  # noqa: E402

# 2026-11-04 复核(管理面隔离): 这里原来是 `async def ...(user=Depends(get_current_user))`
# + 手判 role 是否为 owner —— 只认用户面 JWT。生产严格模式(STRICT_ADMIN_TOKEN=1)下,
# 一把 owner 的**用户面** token(没拿到 admin 受众 token、也没过管理端登录)就能读
# 全局 Key 清单、调额度、看全局用量, 与 `auth.require_owner` 的"双身份"隔离不一致;
# 手写 role 判断本身也是提权面(id/用户名白名单那类改法的温床)。
# 现在统一复用 `auth.require_owner`: 严格模式要求独立的 admin token, 过渡模式
# (STRICT_ADMIN_TOKEN=0)沿用旧语义, 不存在两套口径。
_require_owner_admin = _require_owner


@router.get("/admin/skills/keys")
@allow_cross_user  # C3(2026-09-18): 仅 owner/admin(_require_owner_admin) 的全局 Key 清单, 有意跨用户
def admin_list_keys(
    limit: int = Query(default=200, ge=1, le=1000, description="每页条数"),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user: _User = Depends(_require_owner_admin),
) -> dict:
    """Key 列表(不含明文, 只有 prefix/hash 前 8 位)。含今日用量与关联用户名。支持分页。"""
    from sqlalchemy import func as _func

    total_keys = db.query(SkillApiKey).count()
    rows = (
        db.query(SkillApiKey)
        .order_by(SkillApiKey.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    # 今日用量聚合(skill_usage.created_at 与 server_default 同源)
    # 2026-11-04: 与配额日界对齐(UTC 自然日 → DB 列时钟), 不再用 datetime.now() 的
    # 服务器本地零点(容器 TZ 未必是北京, 且与 _check_rate_limit 的 UTC 日不同窗口)。
    _quota_day, today_start = quota_day_start_naive()
    usage_today = dict(
        db.query(SkillUsage.api_key_id, _func.count(SkillUsage.id))
        .filter(SkillUsage.created_at >= today_start)
        .group_by(SkillUsage.api_key_id)
        .all()
    )
    # 关联用户名(user_id 可为 NULL 的旧 key 保留 owner_label)
    user_ids = {r.user_id for r in rows if r.user_id}
    users_map: dict[str, str] = {}
    if user_ids:
        for u in db.query(_User).filter(_User.id.in_(user_ids)).all():
            users_map[str(u.id)] = u.username or ""

    return {
        "keys": [
            {
                "id": r.id,
                "key_prefix": r.key_prefix,
                "owner_label": r.owner_label,
                "username": users_map.get(str(r.user_id), "") if r.user_id else "",
                "user_id": str(r.user_id) if r.user_id else None,
                "tier": r.tier,
                "status": r.status,
                "daily_limit": r.daily_limit,
                "used_today": int(usage_today.get(r.id, 0)),
                "frozen_reason": r.frozen_reason or "",
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
            }
            for r in rows
        ],
        "total": total_keys,
        "limit": limit,
        "offset": offset,
    }


class AdminKeyAction(BaseModel):
    key_id: int
    action: str = Field(..., description="freeze | unfreeze | disable | set_tier | set_limit")
    tier: str = Field(default="", description="set_tier 时: free/trial/pro")
    daily_limit: int = Field(default=0, description="set_limit 时: 新额度")
    reason: str = Field(default="", max_length=200)


@router.post("/admin/skills/keys/action")
@allow_cross_user  # C3(2026-09-18): owner-only(_require_owner_admin) 的后台 Key 处置, 按 key_id 定位, 有意跨用户
def admin_key_action(
    body: AdminKeyAction,
    db: Session = Depends(get_db),
    user: _User = Depends(_require_owner_admin),
) -> dict:
    """冻结/解冻/禁用/调档/调额度。"""
    refresh_tier_configs(db)
    row = db.query(SkillApiKey).filter(SkillApiKey.id == body.key_id).first()
    if not row:
        raise HTTPException(404, "Key 不存在")
    act = body.action.strip().lower()
    if act == "freeze":
        row.status = "frozen"
        row.frozen_reason = body.reason or "人工冻结"
    elif act == "unfreeze":
        row.status = "active"
        row.frozen_reason = ""
    elif act == "disable":
        row.status = "disabled"
        row.frozen_reason = body.reason or "人工禁用"
    elif act == "set_tier":
        t = body.tier.strip().lower()
        if t not in TIER_DAILY_LIMIT:
            raise HTTPException(400, "tier 必须是 free/trial/pro")
        row.tier = t
        row.daily_limit = TIER_DAILY_LIMIT[t]
        if t == "trial" and not row.expires_at:
            row.expires_at = datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)
    elif act == "set_limit":
        if body.daily_limit <= 0 or body.daily_limit > 100000:
            raise HTTPException(400, "daily_limit 需在 1..100000")
        row.daily_limit = int(body.daily_limit)
    else:
        raise HTTPException(400, f"未知 action: {body.action}")
    db.commit()
    logger.info("admin key action %s id=%s by %s", act, row.id, getattr(user, "username", "?"))
    return {
        "id": row.id,
        "status": row.status,
        "tier": row.tier,
        "daily_limit": row.daily_limit,
        "frozen_reason": row.frozen_reason or "",
    }


@router.get("/admin/skills/usage/latency")
@allow_cross_user  # B7(2026-09-19): owner 的全局耗时报表, 有意跨用户
def admin_usage_latency(
    days: int = Query(default=7, ge=1, le=90),
    db: Session = Depends(get_db),
    user: _User = Depends(_require_owner_admin),
) -> dict:
    """按天 / 按 skill 的**耗时**报表(仅 owner)。

    与 `/admin/skills/usage` 的分工: 那个按 key 数调用次数, 这个回答"**慢不慢**"。
    口径见 `src/core/usage_latency.py`: `duration_ms=0` 视为**未记录**, 不参与分位数;
    样本为 0 时返回 `null` 而不是 0(没数据 ≠ 0ms)。
    """
    from datetime import datetime, timedelta, timezone

    from src.core.usage_latency import aggregate_latency

    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        db.query(
            SkillUsage.skill_name,
            SkillUsage.status_code,
            SkillUsage.duration_ms,
            SkillUsage.created_at,
            SkillUsage.user_id,
        )
        .filter(SkillUsage.created_at >= since)
        .all()
    )
    return aggregate_latency(rows, days=days, today=datetime.now(timezone.utc).strftime("%Y-%m-%d"))


@router.get("/admin/skills/usage")
@allow_cross_user  # C3(2026-09-18): owner-only(_require_owner_admin) 的全局用量报表, 有意跨用户
def admin_usage_report(
    days: int = Query(default=7, ge=1, le=90),
    db: Session = Depends(get_db),
    user: _User = Depends(_require_owner_admin),
) -> dict:
    """用量报表: 按 key 聚合近 N 天调用次数。"""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        db.query(
            SkillUsage.api_key_id,
            SkillUsage.skill_name,
            SkillUsage.status_code,
        )
        .filter(SkillUsage.created_at >= since)
        .all()
    )
    by_key: dict[int, dict] = {}
    for r in rows:
        rec = by_key.setdefault(r.api_key_id, {"total": 0, "skills": {}, "errors": 0})
        rec["total"] += 1
        rec["skills"][r.skill_name] = rec["skills"].get(r.skill_name, 0) + 1
        if r.status_code >= 400:
            rec["errors"] += 1
    keys = {k.id: k for k in db.query(SkillApiKey).filter(SkillApiKey.id.in_(list(by_key))).all()} if by_key else {}
    return {
        "days": days,
        "report": [
            {
                "key_prefix": keys[kid].key_prefix if kid in keys else str(kid),
                "tier": keys[kid].tier if kid in keys else "",
                "total": rec["total"],
                "errors": rec["errors"],
                "top_skills": sorted(rec["skills"].items(), key=lambda x: -x[1])[:5],
            }
            for kid, rec in sorted(by_key.items(), key=lambda x: -x[1]["total"])
        ],
    }

# ──────────────── 外部任务提交 + Webhook 回调（P2-2.2, 2026-10-25）─────────
# 第三方系统把追问交给参谋，结果通过 callback_url 回来。
# 执行体**复用** `copilot_jobs` 已有的异步 run（不改 chat.py、不复制 LLM 管线）。


@router.post("/copilot/tasks")
async def submit_copilot_task(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    user: Any = Depends(_get_current_user),
) -> dict:
    """提交一次参谋任务，立即返回 run_id；可选 callback_url 收终态回调。"""
    from src.core import webhook_delivery as wh
    from src.db.models import WebhookSubscription
    from src.web.api import copilot_jobs as jobs

    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question 不能为空")
    if len(question) > 2000:
        raise HTTPException(status_code=400, detail="question 过长（上限 2000 字）")

    callback = str(payload.get("callback_url") or "").strip()
    if callback:
        try:
            callback = wh.validate_callback_url(callback)
        except wh.WebhookRejected as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 直接建 queued run 并起 _execute（`/runs` 那个路由函数带 FastAPI 依赖，不能当普通函数调）
    import asyncio
    import uuid as _uuid

    from src.core import copilot_quota as quota
    from src.db.models import CopilotRun

    run_id = str(_uuid.uuid4())
    try:
        quota.enforce_run_concurrency(db, user)   # 超限: 内部已写审计并抛 429
        db.add(CopilotRun(
            run_id=run_id,
            conversation_id=payload.get("conversation_id"),
            user_id=str(user.id),
            recipe=payload.get("recipe"),
            question=question[:500],
            status="queued",
            tool_calls=0,
        ))
        db.commit()
    except Exception:
        from src.core.db_safe import safe_rollback

        safe_rollback(db)
        raise

    task = asyncio.create_task(jobs._execute(
        run_id, user_id=str(user.id),
        conversation_id=payload.get("conversation_id"), question=question,
    ))
    jobs._TASKS[run_id] = task
    if callback:
        db.add(WebhookSubscription(
            run_id=run_id, user_id=str(user.id), url=callback, status="pending",
        ))
        db.commit()
    return {"run_id": run_id, "status": "queued", "callback_registered": bool(callback)}

