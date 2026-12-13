# -*- coding: utf-8 -*-
"""能力分层目录（P4b，2026-12-13）：免费查询 / Pro 持续跟踪·个人复盘·API。

## 为什么要有这一层

站内原本有三套各自为政的档位口径：

1. `permissions.PRO_ONLY_PERMS` —— 页面/HTTP 的功能权限点（机会、数智决策、暗盘、L2、竞价池）；
2. `free_tier` —— 运行时「免费到哪一级」（试用功能、自选/预警上限、skill 档位覆盖）；
3. `skills_gateway.OPEN_SKILLS` —— 对外 API（Skill/Key）每个技能的最低档位与日限。

三者都**已经在真实生效**，但没有任何一处能回答「这个产品到底哪些是免费查询、哪些是 Pro」。
本模块只做一件事：把能力**声明成一张目录**，并把每个能力的**判定**指回上面那三套既有
实现（不复制、不另立判定），从而得到：

- `GET /api/capabilities/me`：当前账号每个能力**能不能用、为什么**（`source` 可审计）；
- `GET /api/admin/capabilities`：owner 看全量矩阵 + **声明档位与当前生效档位的差异**；
- `GET /api/tiers`：公开页按「查询 / 持续跟踪 / 个人复盘 / 决策与资金 / API」分组展示。

## 兼容存量权益（硬约束）

- **默认不回收任何已有访问**：`access="legacy_free"` 的能力（个人行为实验室、决策回放）
  在当前口径下对所有登录账号开放，目录里如实标 `legacy_compat=true` 与目标档位，
  **不因「应该属于 Pro」就悄悄关掉**。
- **不改收费、不改公开金额、不改开通方式**：目录里没有任何价格字段；`plan_catalog` 与
  兑换码链路完全不经过本模块。
- **收紧必须显式**：owner 要把 `overridable` 能力调到 Pro，只能通过
  `PUT /api/admin/capabilities` 写 `capability_tier_config`（落库 + 审计），
  且只允许 review/tracking 类，商业权限点（机会/三指标/暗盘/L2/竞价池）不可被下调为免费。
- 未知能力码、配置读坏、无 db 上下文：**一律 fail-closed**（拒绝），不猜成免费。

## 与其它模块的边界

纯 core：不 import FastAPI 路由、不 import `src.web.*`；需要 HTTP 依赖的调用点在
`src/web/api/_authz.py`（`require_capability`）。判定复用 `permissions.enforce_perm`
与 `free_tier`，所以 HTTP API / Skill / 聊天工具三条入口仍是同一套口径。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: app_settings 键名（与 free_tier_config 同级，互不影响）
CONFIG_KEY = "capability_tier_config"

#: 与 free_tier 一致的 30s 缓存：改完最多 30s 全 worker 生效
_CACHE_TTL = 30.0

VALID_TIERS = ("free", "pro")

#: 外部 API 档位排序（与 skills_gateway.TIER_RANK 同序；core 不 import web，故本地声明）
_API_TIER_RANK = {"free": 0, "trial": 1, "pro": 2}

#: 分组展示顺序（前端不硬编码）
GROUP_ORDER = ("查询", "持续跟踪", "个人复盘", "决策与资金", "API 接口")


@dataclass(frozen=True)
class Capability:
    """一个可对外声明的产品能力。

    字段含义（写清楚是为了让「声明」和「生效」对得上）：

    - `tier`：**目标档位**（免费 / Pro）。用于页面展示与差异报告。
    - `access`：判定方式。
      * `perm`：复用 `permissions` 权限点（member 可试用由 free_tier 决定）；
      * `quota`：免费账号可用但有上限（当前仅价格预警，上限来自 free_tier）；
      * `legacy_free`：当前对所有登录账号开放（兼容存量），owner 可显式收紧；
      * `api_tier`：外部 API 技能，按 Key 档位比较 `api_min_tier`。
    - `free_allowance`：免费账号的额度说明（页面原样展示；None = 免费档无此能力）。
    - `overridable`：owner 能否在运行时改档（只允许 review/tracking 类）。
    """

    code: str
    name: str
    group: str
    kind: str
    tier: str
    access: str
    perm: str | None = None
    free_allowance: str | None = None
    api_min_tier: str | None = None
    overridable: bool = False
    note: str = ""


# ── 目录（每个条目都必须指回真实代码；没有实现的不要写进来）────────────────
CAPABILITIES: tuple[Capability, ...] = (
    # ── 查询：登录即可用的只读能力（免费层）────────────────────────────
    Capability("query.quote", "行情与 K 线", "查询", "query", "free", "perm",
               perm="view_quotes", note="个股/指数行情、分时、K 线与技术指标"),
    Capability("query.heatmap", "板块热力图", "查询", "query", "free", "perm",
               perm="view_heatmap"),
    Capability("query.portfolio", "持仓与自选", "查询", "query", "free", "perm",
               perm="edit_portfolio", free_allowance="自选上限由管理员在「试用与限额」调整",
               note="读写本人持仓/自选，按 user_id 隔离"),
    Capability("query.report", "报告中心", "查询", "query", "free", "perm",
               perm="view_reports"),
    Capability("query.time_machine", "决策回放", "查询", "query", "free", "perm",
               perm="view_quotes", note="历史逐日只读回放（P3b），严格隐藏未来"),

    # ── 持续跟踪：Pro 不限；免费账号保留既有额度（兼容存量）────────────
    Capability("tracking.alert", "价格预警", "持续跟踪", "tracking", "pro", "quota",
               free_allowance="免费账号条数上限见「账户方案」实时值",
               overridable=True, note="规则创建走 permissions.check_alert_quota；Pro 不限条数"),

    # ── 个人复盘：当前对所有登录账号开放（兼容存量），可显式收紧 ────────
    Capability("review.behavior_lab", "个人行为实验室", "个人复盘", "review", "pro", "legacy_free",
               overridable=True, note="交割单授权导入→行为画像→反事实；无授权不导入任何明细"),

    # ── 决策与资金：既有 Pro 权限点（商业口径，不允许被覆盖成免费）──────
    Capability("decision.opportunities", "机会池", "决策与资金", "decision", "pro", "perm",
               perm="view_opportunities"),
    Capability("decision.forecast", "数智决策三指标", "决策与资金", "decision", "pro", "perm",
               perm="view_forecast", note="机构活跃度 / GS / L2 主力净流入（TQ 口径）"),
    Capability("decision.dark", "暗盘资金", "决策与资金", "decision", "pro", "perm",
               perm="view_dark"),
    Capability("decision.l2", "L2 资金", "决策与资金", "decision", "pro", "perm",
               perm="view_l2"),
    Capability("decision.auction", "集合竞价池", "决策与资金", "decision", "pro", "perm",
               perm="view_auction"),

    # ── API：对外 Skill/Key 分层（真实档位在 OPEN_SKILLS + tier_configs）──
    Capability("api.free_query", "只读查询接口", "API 接口", "api", "free", "api_tier",
               api_min_tier="free", note="行情/技术/资金/新闻等只读技能，免费 Key 可用"),
    Capability("api.pro_research", "Pro 研究接口", "API 接口", "api", "pro", "api_tier",
               api_min_tier="pro", note="决策/预测/盘口/事件等重研究技能，需 Pro 档 Key"),
)

_BY_CODE: dict[str, Capability] = {c.code: c for c in CAPABILITIES}

# ── 配置缓存（与 free_tier 同样的 30s 口径）────────────────────────────
_LOCK = threading.Lock()
_cache: dict[str, Any] | None = None
_cache_at: float = 0.0


def _defaults() -> dict[str, Any]:
    return {"tier_overrides": {}}


def _coerce(raw: Any) -> dict[str, Any]:
    """脏配置一律丢弃回默认：能力判定不能因为一份坏 JSON 崩掉。"""
    cfg = _defaults()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            logger.warning("capability_tier_config 不是合法 JSON，回落默认")
            return cfg
    if not isinstance(raw, dict):
        return cfg
    raw_over = raw.get("tier_overrides")
    if not isinstance(raw_over, dict):
        return cfg
    clean: dict[str, str] = {}
    for code, tier in raw_over.items():
        cap = _BY_CODE.get(str(code))
        if cap is None or not cap.overridable:
            # 目录外/不可覆盖的能力写进来也不采纳（禁止用配置打开商业权限点）
            continue
        t = str(tier).strip().lower()
        if t in VALID_TIERS:
            clean[cap.code] = t
    cfg["tier_overrides"] = clean
    return cfg


def invalidate_cache() -> None:
    global _cache, _cache_at
    with _LOCK:
        _cache = None
        _cache_at = 0.0


def get_config(db=None, *, force: bool = False) -> dict[str, Any]:
    """读运行时档位覆盖（30s 缓存）。读不到就用默认（空覆盖 = 当前行为）。"""
    global _cache, _cache_at
    now = time.monotonic()
    with _LOCK:
        if not force and _cache is not None and (now - _cache_at) < _CACHE_TTL:
            return json.loads(json.dumps(_cache))
    if db is None:
        with _LOCK:
            cached = _cache
        return json.loads(json.dumps(cached)) if cached else _defaults()
    cfg = _defaults()
    try:
        from src.db.models import AppSettings

        row = db.query(AppSettings).filter(AppSettings.key == CONFIG_KEY).first()
        if row is not None and row.value:
            cfg = _coerce(row.value)
    except Exception as e:  # noqa: BLE001 —— 配置层故障回落默认，不影响请求
        logger.warning("读取 capability_tier_config 失败，用默认: %r", e)
    with _LOCK:
        _cache = cfg
        _cache_at = time.monotonic()
    return json.loads(json.dumps(cfg))


def save_config(db, overrides: dict[str, str], *, actor: str = "") -> dict[str, Any]:
    """整体写入档位覆盖。非法/不可覆盖的键直接拒绝（不静默丢弃）。"""
    from src.db.models import AppSettings

    bad = [code for code in overrides if code not in _BY_CODE]
    if bad:
        raise ValueError(f"未知能力码: {sorted(bad)}")
    locked = [code for code in overrides if not _BY_CODE[code].overridable]
    if locked:
        raise ValueError(f"该能力不允许运行时改档: {sorted(locked)}")
    bad_tier = {code: t for code, t in overrides.items() if str(t).lower() not in VALID_TIERS}
    if bad_tier:
        raise ValueError(f"非法档位: {bad_tier}，只能是 {list(VALID_TIERS)}")

    cfg = _coerce({"tier_overrides": overrides})
    payload = json.dumps(cfg, ensure_ascii=False)
    row = db.query(AppSettings).filter(AppSettings.key == CONFIG_KEY).first()
    if row is None:
        db.add(AppSettings(
            key=CONFIG_KEY,
            value=payload,
            description="能力分层运行时覆盖（仅 review/tracking 类可调，owner 审计）",
        ))
    else:
        row.value = payload
    db.commit()
    invalidate_cache()
    logger.info("capability_tier_config 已更新 by %s: %s", actor or "?", payload)
    return cfg


# ── 判定 ────────────────────────────────────────────────────────────
def _normalize_role(role: str | None) -> str:
    from src.core.permissions import normalize_role

    return normalize_role(role)


def _role_perms(role: str | None) -> set[str]:
    from src.core.permissions import get_role_permissions

    return get_role_permissions(role)


def _trial_features(db) -> dict[str, str]:
    try:
        from src.core import free_tier

        return free_tier.trial_features(db)
    except Exception:  # noqa: BLE001
        return {}


def _trial_limit(db) -> int:
    try:
        from src.core import free_tier

        return free_tier.trial_daily_limit(db)
    except Exception:  # noqa: BLE001
        return 0


def get(code: str) -> Capability:
    cap = _BY_CODE.get(code)
    if cap is None:
        raise KeyError(f"未知能力码: {code}")
    return cap


def _decide(cap: Capability, role: str | None, db, api_tier: str | None,
            overrides: dict[str, str]) -> dict[str, Any]:
    """核心判定。返回 {allowed, source, tier, free_allowance, trial_remaining}。

    `source` 是给审计/排障看的：role / trial / legacy_quota / legacy_compat /
    api_tier / override_free / override_pro / denied。
    """
    role_n = _normalize_role(role)
    is_authed = role_n in ("member", "pro", "owner")
    out: dict[str, Any] = {
        "code": cap.code,
        "tier": cap.tier,
        "allowed": False,
        "source": "denied",
        "free_allowance": cap.free_allowance,
        "trial_remaining": None,
        "legacy_compat": False,
    }
    if not is_authed:
        return out

    override = (overrides or {}).get(cap.code)
    if override == "free":
        out.update(allowed=True, source="override_free", tier="free")
        return out
    if override == "pro":
        if role_n in ("pro", "owner"):
            out.update(allowed=True, source="override_pro")
        return out

    # 外部 API：按 Key 档位比较，**与登录角色无关**。没有 Key 档位上下文时
    # 不判成「被拒绝」，而是明确交回网关（source=api_key_tier），避免把「需要用 Key 判断」
    # 误报成「免费账号缺能力」。
    if cap.access == "api_tier":
        if api_tier is None:
            out.update(allowed=False, source="api_key_tier")
            return out
        rank_max = _API_TIER_RANK.get(str(api_tier), -1)
        need = _API_TIER_RANK.get(cap.api_min_tier or "free", 0)
        if rank_max >= need:
            out.update(allowed=True, source="api_tier")
        return out

    if cap.access == "legacy_free":
        # 兼容存量：当前对所有登录账号开放。目录里如实标「目标 Pro，尚未收紧」。
        out.update(allowed=True, source="legacy_compat", legacy_compat=(cap.tier == "pro"))
        return out

    if cap.access == "quota":
        if role_n in ("pro", "owner"):
            out.update(allowed=True, source="role")
            return out
        out.update(allowed=True, source="legacy_quota", legacy_compat=(cap.tier == "pro"))
        return out

    # access == "perm"：复用既有权限点（含 member 试用）
    if cap.perm and cap.perm in _role_perms(role_n):
        out.update(allowed=True, source="role")
        return out
    trials = _trial_features(db)
    if cap.perm and role_n == "member" and cap.perm in trials:
        # 日限在 decide_for_user 里按账号核算（这里只标记「走试用通道」）
        out.update(allowed=True, source="trial")
        return out
    return out


def decide_for_user(user, cap: Capability | str, db=None, *, api_tier: str | None = None,
                    consume_trial: bool = False) -> dict[str, Any]:
    """单能力判定。`consume_trial=True` 时对试用计数（仅 enforcement 入口这样做）。"""
    cap_obj = get(cap) if isinstance(cap, str) else cap
    overrides = get_config(db).get("tier_overrides") or {}
    out = _decide(cap_obj, getattr(user, "role", None), db, api_tier, overrides)
    if out["allowed"] and out["source"] == "trial":
        from src.core.permissions import trial_incr, trial_used

        perm = cap_obj.perm or ""
        limit = _trial_limit(db)
        used = trial_used(db, getattr(user, "id", ""), perm)
        if limit <= 0 or used >= limit:
            out.update(allowed=False, source="trial_exhausted", trial_remaining=0)
        else:
            if consume_trial and db is not None:
                trial_incr(db, getattr(user, "id", ""), perm)
                used += 1
            out["trial_remaining"] = max(0, limit - used)
    out["name"] = cap_obj.name
    out["group"] = cap_obj.group
    out["kind"] = cap_obj.kind
    out["note"] = cap_obj.note
    return out


def matrix(db=None) -> list[dict[str, Any]]:
    """全量能力矩阵：声明档位 + 各角色当前是否可用（给 owner 面/公开页用）。"""
    overrides = get_config(db).get("tier_overrides") or {}
    rows: list[dict[str, Any]] = []
    for cap in CAPABILITIES:
        per_role = {
            role: _decide(cap, role, db, None, overrides)
            for role in ("guest", "member", "pro", "owner")
        }
        rows.append({
            "code": cap.code,
            "name": cap.name,
            "group": cap.group,
            "kind": cap.kind,
            "tier": cap.tier,
            "access": cap.access,
            "free_allowance": cap.free_allowance,
            "overridable": cap.overridable,
            "override": overrides.get(cap.code),
            "note": cap.note,
            "effective": {
                role: {
                    "allowed": d["allowed"],
                    "source": d["source"],
                    "legacy_compat": d["legacy_compat"],
                }
                for role, d in per_role.items()
            },
        })
    return rows


def gap_report(db=None) -> list[dict[str, Any]]:
    """声明档位与当前生效档位的差异（诚实口径，供人工审核）。

    - `legacy_open`：声明 Pro，但 member 当前仍可用（兼容存量，未收紧）；
    - `free_missing`：声明免费，但 member 当前不可用（口径不一致，需要修）。
    """
    out: list[dict[str, Any]] = []
    for row in matrix(db):
        if row["kind"] == "api":
            # API 能力按 Key 档位判定，不参与「账号档位」差异报告（否则会把
            # 「需要 Key 档位上下文」误报成免费账号缺能力）。
            continue
        member = row["effective"]["member"]
        # 试用(member 每天 N 次)不算「兼容存量」；这里只报真正长期开放的差异
        if row["tier"] == "pro" and member["source"] in ("legacy_compat", "legacy_quota"):
            out.append({
                "code": row["code"], "name": row["name"], "kind": "legacy_open",
                "detail": f"声明 Pro；member 当前仍可用（{member['source']}），收紧需 owner 显式开启",
            })
        elif row["tier"] == "free" and not member["allowed"]:
            out.append({
                "code": row["code"], "name": row["name"], "kind": "free_missing",
                "detail": "声明免费；member 当前被拒绝，口径需要修复",
            })
    return out


def capabilities_for_user(user, db=None, *, api_tier: str | None = None) -> dict[str, Any]:
    """「我的能力」：逐项 allowed/source，按分组顺序输出（前端直接渲染）。"""
    overrides = get_config(db).get("tier_overrides") or {}
    items = []
    for cap in sorted(CAPABILITIES, key=lambda c: (GROUP_ORDER.index(c.group)
                                                   if c.group in GROUP_ORDER else 99, c.code)):
        d = _decide(cap, getattr(user, "role", None), db, api_tier, overrides)
        # API 能力没有 Key 档位上下文时 allowed=None（前端显示「按 Key 档位」，不谎报未开通）
        allowed: bool | None = None if d["source"] == "api_key_tier" else d["allowed"]
        items.append({
            "code": cap.code, "name": cap.name, "group": cap.group, "kind": cap.kind,
            "tier": cap.tier, "allowed": allowed, "source": d["source"],
            "free_allowance": cap.free_allowance, "trial_remaining": d["trial_remaining"],
            "legacy_compat": d["legacy_compat"], "note": cap.note,
        })
    return {
        "role": _normalize_role(getattr(user, "role", None)),
        "groups": [g for g in GROUP_ORDER if any(i["group"] == g for i in items)],
        "capabilities": items,
    }


def enforce_capability(user, code: str, db=None, *, api_tier: str | None = None) -> dict[str, Any]:
    """路由/服务层统一入口：无权限时抛 403（带 pro_guide），不影响既有权限点口径。"""
    from fastapi import HTTPException

    if user is None:
        raise HTTPException(401, "未登录")
    try:
        cap = get(code)
    except KeyError:
        # 未知能力码 = 代码/目录不一致 → 保守拒绝（不放过）
        logger.error("enforce_capability 未知能力码: %s", code)
        raise HTTPException(403, "无权限: 未知能力")
    out = decide_for_user(user, cap, db, api_tier=api_tier, consume_trial=True)
    if out["allowed"]:
        return out
    raise HTTPException(
        403,
        detail={
            "message": f"「{cap.name}」为 Pro 能力，升级后可用",
            "pro_guide": True,
            "pro_only": True,
            "feature": cap.code,
        },
    )
