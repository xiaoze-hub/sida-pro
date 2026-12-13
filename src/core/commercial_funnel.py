# -*- coding: utf-8 -*-
"""P4a 商业漏斗与成本（2026-12-13）。

本模块只做**可核实**的商业度量，边界写死在代码里：

1. **API 与终端分开**：`surface` 只有 `api` / `terminal` 两个取值，任何聚合都可以按面切开；
   跨面合计必须显式传 `all`，不允许悄悄混算。
2. **渠道匿名归因**：终端首访渠道记在 `growth_visit.channel`（第一触点，不被后续覆盖），
   anon_id 是本地随机标识，**不是人**。只有用户主动点「绑定本设备来源」才写 `user_id`。
3. **Key 不等于人**：未绑定账号的 API Key 调用落 `person_kind='key'`，统计人数时**排除**，
   管理面单独展示「未绑定密钥调用」。密钥数、设备数、人数三者不互相替代。
4. **付费不可见标未知**：支付宝 / WorkBuddy 只卖兑换码，平台看不到支付结果。
   `payment_status` 默认 `unknown`；由「兑换成功」反推「已付款」是编造，禁止。
5. **未定价用量独立计量**：模型没有定价行时 `cost_cny IS NULL` 且 `unpriced_calls>0`，
   禁止把未知成本折成 0 再算单位有效成本；此时单位成本只能是 `partial`/`unknown`。
6. **样本不足不出数**：八项 KPI 一律带 `numerator/denominator/status`。分母为 0 或证据
   未达标时 `status=insufficient/no_data`，页面显示「样本不足」，不补 0。

数据来源全部是既有事实表（`llm_usage` / `skill_usage` / `chat_messages` /
`pro_applications` / `pro_redeem_codes` / `agent_runs` / `signal_governance_metric` /
`behavior_lab_finding`）＋终端主动上报的匿名事件。派生过程只写本卡新表，
**不修改**任何既有业务表的历史行。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import statistics
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")

ALGORITHM = "commercial_funnel/v1"
EXPERIMENT_MAIN_INTENT = "main_intent_value_v1"

SURFACES: tuple[str, ...] = ("api", "terminal")
SURFACE_ALL = "all"

#: 渠道词表（受控）。站外渠道只认这些；其余一律 `other`，原始串仍留在 utm_* 列。
CHANNELS: tuple[str, ...] = (
    "direct", "unknown", "other",
    "wechat", "alipay", "workbuddy", "github", "search",
    "referral", "invite", "weibo", "xhs", "douyin", "zhihu", "bilibili",
)
_CHANNEL_ALIASES = {
    "": "unknown",
    "none": "unknown",
    "null": "unknown",
    "-": "unknown",
    "wx": "wechat",
    "weixin": "wechat",
    "wechat_mp": "wechat",
    "ali": "alipay",
    "ali_pay": "alipay",
    "work_buddy": "workbuddy",
    "workbuddy": "workbuddy",
    "gh": "github",
    "google": "search",
    "baidu": "search",
    "bing": "search",
    "sogou": "search",
    "ref": "referral",
    "invitation": "invite",
    "xiaohongshu": "xhs",
}

EVENT_TYPES: tuple[str, ...] = (
    "exposure",        # 曝光：看到了某个功能入口/页面
    "first_effective", # 首次有效：第一次拿到可用的结果（真数据，不是点开页面）
    "return_visit",    # 回访：同一人隔天再来
    "quota",           # 额度：触达限额（429 / 配额拒绝）
    "purchase_entry",  # 购买入口：点了升级/购买/申请
    "redeem",          # 兑换：兑换码兑换成功
    "renew",           # 续费：已是 Pro 的用户再次兑换
)

#: 八项 KPI（顺序即页面顺序）。
KPI_DEFS: tuple[dict[str, str], ...] = (
    {"code": "evidence_completeness", "label": "证据完整", "unit": "ratio",
     "hint": "调用是否带业务状态/归因字段；历史 NULL 行照实计入未完整。"},
    {"code": "on_time", "label": "按时", "unit": "ratio",
     "hint": "计划任务在窗口内成功完成的比例（agent_runs, trigger_source=schedule）。"},
    {"code": "verifiable", "label": "可验证", "unit": "ratio",
     "hint": "成功调用中同时有 ok 状态与证据短码的比例。"},
    {"code": "staleness_delay", "label": "失效延迟", "unit": "seconds",
     "hint": "终端上报的行情数据时滞中位数；样本不足显示「样本不足」。"},
    {"code": "oos_increment", "label": "样本外增量", "unit": "pp",
     "hint": "信号治理 OOS 窗口中已证样本的平均配对增量（百分点）。"},
    {"code": "behavior_improvement", "label": "行为改善", "unit": "ratio",
     "hint": "同一账号同一维度连续两次达标结论中行为率下降的比例。"},
    {"code": "retention", "label": "留存", "unit": "ratio",
     "hint": "按周：上周活跃且本周仍活跃的人数 / 上周活跃人数。"},
    {"code": "unit_effective_cost", "label": "单位有效成本", "unit": "cny_per_effective",
     "hint": "已知成本 / 首次有效人数；存在未定价用量时标 partial。"},
)

_ANON_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SLUG_RE = re.compile(r"[^a-z0-9_.:\-]+")
_PRIVATE_KEY_RE = re.compile(
    # 子串命中即丢弃：凭证、联系方式、证件、支付、社交身份、地址
    r"(token|secret|password|passwd|phone|mobile|email|id_card|身份证|手机"
    r"|bank|card|ssn|passport|license|wechat|weixin|openid|unionid|address|device_id|imei|mac)",
    re.I,
)
# 精确命中即丢弃：键名太短（ip/ua/qq/gps），用子串会误伤 description/relate 这类正常字段
_PRIVATE_EXACT_KEYS = frozenset({
    "ip", "ua", "qq", "gps", "lat", "lon", "lng", "latitude", "longitude",
    "referer", "referrer", "client_ip", "remote_ip", "remote_addr", "user_agent",
    "x_forwarded_for", "x-real-ip", "forwarded",
})
_MAX_PROPS = 2000
_MAX_EVENTS = 50
# 值级兜底：即使键名正常（如 params/note），值里出现 IP、邮箱、手机号也不落库
_LOOKS_LIKE_PII = re.compile(
    r"(\b\d{1,3}(?:\.\d{1,3}){3}\b"          # IPv4
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"  # 邮箱
    r"|\b1[3-9]\d{9}\b)",                    # 大陆手机号
    re.I,
)


# ── 基础工具 ────────────────────────────────────────────────────────────────
def today_cst() -> date:
    return datetime.now(_CST).date()


def normalize_channel(raw: Any) -> str:
    """渠道收敛到受控词表；未知非空值 → other（不丢原串，原串进 utm_*）。"""
    val = str(raw or "").strip().lower()
    val = val.replace(" ", "_")
    if val in _CHANNEL_ALIASES:
        return _CHANNEL_ALIASES[val]
    if val in CHANNELS:
        return val
    return "other" if val else "unknown"


def sanitize_anon_id(raw: Any) -> str:
    val = str(raw or "").strip()
    if not _ANON_RE.match(val):
        raise ValueError("anon_id 格式不正确（8-64 位字母数字/-/_）")
    return val


def sanitize_feature(raw: Any) -> str:
    val = _SLUG_RE.sub("-", str(raw or "").strip().lower())[:48].strip("-")
    return val or "unknown"


def sanitize_surface(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    return val if val in SURFACES else "terminal"


def _clean_props(props: Any) -> str:
    """只留扁平标量；敏感键与超长内容直接丢弃（不写日志、不落库）。"""
    if not isinstance(props, dict):
        return "{}"
    out: dict[str, Any] = {}
    for k, v in list(props.items())[:30]:
        key = str(k)[:40]
        if key.strip().lower() in _PRIVATE_EXACT_KEYS or _PRIVATE_KEY_RE.search(key):
            continue
        if isinstance(v, str) and _LOOKS_LIKE_PII.search(v):
            # 值里塞 IP/邮箱/手机号也当敏感处理（键名正常不代表值是安全的）
            continue
        if isinstance(v, bool) or isinstance(v, (int, float)):
            out[key] = v
        elif isinstance(v, str):
            out[key] = v[:120]
        elif v is None:
            out[key] = None
    raw = json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return raw[:_MAX_PROPS]


def _has(engine: Engine, name: str) -> bool:
    try:
        return inspect(engine).has_table(name)
    except Exception:  # noqa: BLE001
        return False


def _iso_day(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    s = str(value)[:10]
    return s or None


def person_key_for_user(user_id: Any) -> str:
    return f"user:{user_id}"


def person_key_for_key(api_key_id: Any) -> str:
    return f"key:{api_key_id}"


def _variant_of(experiment: str, person_key: str) -> str:
    digest = hashlib.sha256(f"{experiment}|{person_key}".encode("utf-8")).hexdigest()
    return "exposed" if int(digest[:8], 16) % 100 < 50 else "control"


# ── 写入：访问 / 绑定 / 事件 / 实验分组 ──────────────────────────────────────
def record_visit(
    engine: Engine,
    *,
    anon_id: str,
    channel: Any = None,
    surface: str = "terminal",
    path: str = "",
    utm_source: str = "",
    utm_medium: str = "",
    utm_campaign: str = "",
    ref_code: str = "",
) -> dict[str, Any]:
    """记录一次匿名访问（幂等：同一 anon_id 只累加次数，不覆盖首触点渠道）。"""
    anon = sanitize_anon_id(anon_id)
    if not _has(engine, "growth_visit"):
        return {"ok": False, "reason": "table_missing"}
    ch = normalize_channel(channel or utm_source or "unknown")
    now = db_now_naive()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT anon_id, channel, visit_count FROM growth_visit WHERE anon_id=:a"),
            {"a": anon},
        ).first()
        if row is None:
            conn.execute(
                text(
                    "INSERT INTO growth_visit (anon_id, channel, utm_source, utm_medium, "
                    "utm_campaign, ref_code, landing_path, surface, first_seen, last_seen, "
                    "visit_count, last_channel) VALUES (:a, :ch, :us, :um, :uc, :rc, :path, "
                    ":surface, :now, :now, 1, :ch)"
                ),
                {
                    "a": anon, "ch": ch, "us": str(utm_source or "")[:64],
                    "um": str(utm_medium or "")[:64], "uc": str(utm_campaign or "")[:64],
                    "rc": str(ref_code or "")[:64], "path": str(path or "")[:255],
                    "surface": sanitize_surface(surface), "now": now,
                },
            )
            first_ch, count = ch, 1
        else:
            conn.execute(
                text(
                    "UPDATE growth_visit SET last_seen=:now, visit_count=visit_count+1, "
                    "last_channel=:ch WHERE anon_id=:a"
                ),
                {"now": now, "ch": ch, "a": anon},
            )
            first_ch, count = row[1] or "unknown", int(row[2] or 0) + 1
    return {"ok": True, "anon_id": anon, "channel": first_ch, "last_channel": ch,
            "visit_count": count}


def bind_account(engine: Engine, *, user_id: Any, anon_id: str) -> dict[str, Any]:
    """账号**自愿**绑定设备来源。已绑定他人 → 拒绝；重复绑定同一人 → 幂等。"""
    anon = sanitize_anon_id(anon_id)
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("缺少账号")
    if not _has(engine, "growth_visit"):
        return {"ok": False, "reason": "table_missing"}
    now = db_now_naive()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT user_id FROM growth_visit WHERE anon_id=:a"), {"a": anon}
        ).first()
        if row is None:
            return {"ok": False, "reason": "visit_not_found"}
        bound = (row[0] or "").strip()
        if bound and bound != uid:
            return {"ok": False, "reason": "already_bound_other"}
        if not bound:
            conn.execute(
                text("UPDATE growth_visit SET user_id=:u, bound_at=:now WHERE anon_id=:a"),
                {"u": uid, "now": now, "a": anon},
            )
    return {"ok": True, "anon_id": anon, "user_id": uid, "bound": True}


def record_events(
    engine: Engine,
    *,
    anon_id: str,
    user_id: Any = None,
    events: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """记录终端上报的漏斗事件（受控词表 + 每日每人每事件去重）。

    - 登录态由服务端从令牌解析后传入，客户端**不能**自称账号；
    - 事件只允许客户端能诚实知道的那几种（曝光/入口点击/回访/查询时滞），
      兑换、续费、额度这类事实只由服务端或派生写入；
    - 同一人同一天同事件只落一行，重复上报不刷量。
    """
    anon = sanitize_anon_id(anon_id)
    if not _has(engine, "funnel_event"):
        return {"ok": False, "reason": "table_missing", "accepted": 0}
    uid = str(user_id or "").strip() or None
    day = today_cst().isoformat()
    person_key = person_key_for_user(uid) if uid else f"anon:{anon}"
    person_kind = "user" if uid else "anon"
    channel = "unknown"
    if _has(engine, "growth_visit"):
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT channel FROM growth_visit WHERE anon_id=:a"), {"a": anon}
            ).first()
            if row and row[0]:
                channel = str(row[0])
    accepted = 0
    client_events = {"exposure", "first_effective", "return_visit", "purchase_entry"}
    now = db_now_naive()
    with engine.begin() as conn:
        for ev in list(events)[:_MAX_EVENTS]:
            if not isinstance(ev, dict):
                continue
            name = str(ev.get("event") or "").strip()
            if name not in EVENT_TYPES or name not in client_events:
                continue
            feature = sanitize_feature(ev.get("feature"))
            dedupe = f"client:{name}:{feature}:{person_key}:{day}"
            res = conn.execute(
                text(
                    "INSERT INTO funnel_event (event_day, event, feature, surface, person_kind, "
                    "person_key, user_id, anon_id, channel, source, dedupe_key, props_json) "
                    "VALUES (:day, :ev, :feat, 'terminal', :kind, :pk, :uid, :anon, :ch, "
                    "'client', :dk, :props) ON CONFLICT (dedupe_key) DO NOTHING"
                ),
                {
                    "day": day, "ev": name, "feat": feature, "kind": person_kind,
                    "pk": person_key, "uid": uid, "anon": anon, "ch": channel,
                    "dk": dedupe, "props": _clean_props(ev.get("props")),
                },
            )
            accepted += int(res.rowcount or 0)
    return {"ok": True, "accepted": accepted, "day": day}


def assign_experiment(
    engine: Engine,
    *,
    experiment: str = EXPERIMENT_MAIN_INTENT,
    person_key: str,
    person_kind: str = "anon",
    user_id: Any = None,
    anon_id: Any = None,
) -> dict[str, Any]:
    """取/建实验分组（确定性哈希，同一人永远同一组）。"""
    code = sanitize_feature(experiment)[:48]
    pk = str(person_key or "").strip()[:96]
    if not pk:
        raise ValueError("缺少实验主体")
    variant = _variant_of(code, pk)
    if not _has(engine, "intent_value_assignment"):
        return {"experiment": code, "variant": variant, "persisted": False}
    digest = hashlib.sha256(f"{code}|{pk}".encode("utf-8")).hexdigest()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO intent_value_assignment (experiment, variant, person_kind, "
                "person_key, user_id, anon_id, assignment_hash) VALUES (:e, :v, :kind, :pk, "
                ":uid, :anon, :h) ON CONFLICT (experiment, person_key) DO NOTHING"
            ),
            {
                "e": code, "v": variant, "kind": person_kind if person_kind in ("user", "anon") else "anon",
                "pk": pk, "uid": str(user_id) if user_id else None,
                "anon": str(anon_id)[:64] if anon_id else None, "h": digest,
            },
        )
        row = conn.execute(
            text("SELECT variant FROM intent_value_assignment WHERE experiment=:e AND person_key=:pk"),
            {"e": code, "pk": pk},
        ).first()
    return {"experiment": code, "variant": str(row[0]) if row else variant, "persisted": True}


def record_flow_event(
    engine: Engine,
    *,
    event: str,
    user_id: Any,
    feature: str = "",
    surface: str = "terminal",
    dedupe_key: str,
    props: dict[str, Any] | None = None,
) -> bool:
    """服务端业务点直接落一条事实事件（兑换/续费/额度）。

    只允许 `redeem` / `renew` / `quota` / `purchase_entry`：这些是服务端**真的知道**
    的事实。客户端能上报的那几种走 `record_events`，两条通道不混用。
    """
    if event not in ("redeem", "renew", "quota", "purchase_entry"):
        return False
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "funnel_event"):
        return False
    day = today_cst().isoformat()
    with engine.begin() as conn:
        res = conn.execute(
            text(
                "INSERT INTO funnel_event (event_day, event, feature, surface, person_kind, "
                "person_key, user_id, channel, source, dedupe_key, props_json, payment_status) "
                "VALUES (:day, :ev, :feat, :surface, 'user', :pk, :uid, "
                "(SELECT COALESCE(MIN(channel),'unknown') FROM growth_visit WHERE user_id=:uid), "
                "'server', :dk, :props, 'unknown') ON CONFLICT (dedupe_key) DO NOTHING"
            ),
            {"day": day, "ev": event, "feat": sanitize_feature(feature or event),
             "surface": sanitize_surface(surface), "pk": person_key_for_user(uid), "uid": uid,
             "dk": dedupe_key[:200], "props": _clean_props(props)},
        )
    return bool(res.rowcount)


# ── 派生：把既有事实表落成漏斗事件 ─────────────────────────────────────────
def _insert_derived(conn, rows: Iterable[dict[str, Any]]) -> int:
    n = 0
    for r in rows:
        res = conn.execute(
            text(
                "INSERT INTO funnel_event (event_day, event, feature, surface, person_kind, "
                "person_key, user_id, anon_id, channel, source, dedupe_key, props_json, "
                "payment_status) VALUES (:day, :ev, :feat, :surface, :kind, :pk, :uid, :anon, "
                ":ch, 'derived', :dk, :props, 'unknown') ON CONFLICT (dedupe_key) DO NOTHING"
            ),
            r,
        )
        n += int(res.rowcount or 0)
    return n


def _user_channels(conn) -> dict[str, str]:
    """账号 → 首访渠道（只用于归因展示，不改写历史）。"""
    out: dict[str, str] = {}
    if not _has_current(conn, "growth_visit"):
        return out
    for uid, ch in conn.execute(
        text(
            "SELECT user_id, channel FROM growth_visit WHERE user_id IS NOT NULL "
            "AND first_seen = (SELECT MIN(first_seen) FROM growth_visit g2 WHERE g2.user_id = growth_visit.user_id)"
        )
    ):
        if uid and uid not in out:
            out[str(uid)] = str(ch or "unknown")
    return out


def _has_current(conn, name: str) -> bool:
    try:
        return inspect(conn).has_table(name)
    except Exception:  # noqa: BLE001
        return False


def _derive_events(conn, since_ts: str) -> dict[str, int]:
    """从既有事实表派生事实事件；dedupe_key 保证重复刷新不重复计数。"""
    counts = {"first_effective": 0, "quota": 0, "purchase_entry": 0, "redeem": 0,
              "return_visit": 0, "api_exposure": 0}
    rows: list[dict[str, Any]] = []
    base = {"uid": None, "anon": None, "ch": "unknown", "props": "{}"}

    # 1) 终端首次有效：第一次拿到助手成稿（chat_messages.role=assistant）
    if _has_current(conn, "chat_messages") and _has_current(conn, "chat_conversations"):
        for uid, day in conn.execute(text(
            "SELECT c.user_id, CAST(date(MIN(m.created_at)) AS VARCHAR(10)) AS d "
            "FROM chat_messages m JOIN chat_conversations c ON c.id = m.conversation_id "
            "WHERE m.role='assistant' AND c.user_id IS NOT NULL AND m.created_at >= :since "
            "GROUP BY c.user_id"
        ), {"since": since_ts}):
            if not uid or not day:
                continue
            rows.append({**base, "day": str(day)[:10], "ev": "first_effective", "feat": "chat",
                         "surface": "terminal", "kind": "user", "pk": f"user:{uid}", "uid": str(uid),
                         "dk": f"derived:first_effective:chat:user:{uid}"})

    # 2) API 首次有效 + 额度：skill_usage
    if _has_current(conn, "skill_usage"):
        for uid, key_id, day in conn.execute(text(
            "SELECT user_id, api_key_id, CAST(date(MIN(created_at)) AS VARCHAR(10)) AS d "
            "FROM skill_usage WHERE created_at >= :since AND status_code BETWEEN 200 AND 299 "
            "AND COALESCE(data_status,'') = 'ok' GROUP BY user_id, api_key_id"
        ), {"since": since_ts}):
            if not day:
                continue
            if uid:
                rows.append({**base, "day": str(day)[:10], "ev": "first_effective", "feat": "api",
                             "surface": "api", "kind": "user", "pk": f"user:{uid}", "uid": str(uid),
                             "dk": f"derived:first_effective:api:user:{uid}"})
                counts["first_effective"] += 1
            elif key_id is not None:
                # Key 不是人：单独记 key 主体，人数统计排除
                rows.append({**base, "day": str(day)[:10], "ev": "first_effective", "feat": "api",
                             "surface": "api", "kind": "key", "pk": f"key:{key_id}", "uid": None,
                             "dk": f"derived:first_effective:api:key:{key_id}"})
        for uk, key_id, day in conn.execute(text(
            "SELECT user_id, api_key_id, CAST(date(MIN(created_at)) AS VARCHAR(10)) AS d "
            "FROM skill_usage WHERE created_at >= :since AND status_code=429 "
            "GROUP BY user_id, api_key_id"
        ), {"since": since_ts}):
            if not day:
                continue
            kind = "user" if uk else "key"
            pk = f"user:{uk}" if uk else f"key:{key_id}"
            rows.append({**base, "day": str(day)[:10], "ev": "quota", "feat": "api",
                         "surface": "api", "kind": kind, "pk": pk,
                         "uid": str(uk) if uk else None,
                         "dk": f"derived:quota:api:{pk}:{str(day)[:10]}"})
        counts["quota"] += 1
        # API 曝光：一次成功调用即一次能力曝光（按人/Key + 功能去重）
        for uk, day in conn.execute(text(
            "SELECT user_id, CAST(date(MIN(created_at)) AS VARCHAR(10)) AS d FROM skill_usage "
            "WHERE created_at >= :since AND user_id IS NOT NULL GROUP BY user_id"
        ), {"since": since_ts}):
            if uk and day:
                rows.append({**base, "day": str(day)[:10], "ev": "exposure", "feat": "api",
                             "surface": "api", "kind": "user", "pk": f"user:{uk}", "uid": str(uk),
                             "dk": f"derived:exposure:api:user:{uk}"})
                counts["api_exposure"] += 1

    # 3) 购买入口：Pro 申请提交
    if _has_current(conn, "pro_applications"):
        for app_id, uid, day in conn.execute(text(
            "SELECT id, user_id, CAST(date(created_at) AS VARCHAR(10)) FROM pro_applications "
            "WHERE created_at >= :since AND user_id IS NOT NULL"
        ), {"since": since_ts}):
            if uid and day:
                rows.append({**base, "day": str(day)[:10], "ev": "purchase_entry", "feat": "pro",
                             "surface": "terminal", "kind": "user", "pk": f"user:{uid}",
                             "uid": str(uid), "dk": f"derived:purchase_entry:pro:application:{app_id}"})

    # 4) 兑换/续费：兑换码使用记录（续费只在服务端明确写入，不在此推断）
    if _has_current(conn, "pro_redeem_codes"):
        for code_id, uid, day in conn.execute(text(
            "SELECT id, redeemed_by_user_id, CAST(date(redeemed_at) AS VARCHAR(10)) "
            "FROM pro_redeem_codes WHERE redeemed_at >= :since AND redeemed_by_user_id IS NOT NULL"
        ), {"since": since_ts}):
            if uid and day:
                rows.append({**base, "day": str(day)[:10], "ev": "redeem", "feat": "pro",
                             "surface": "terminal", "kind": "user", "pk": f"user:{uid}",
                             "uid": str(uid), "dk": f"derived:redeem:pro:code:{code_id}"})

    # 5) 回访：同一匿名设备访问次数 ≥2
    if _has_current(conn, "growth_visit"):
        for anon, uid, day, cnt in conn.execute(text(
            "SELECT anon_id, user_id, CAST(date(last_seen) AS VARCHAR(10)), visit_count "
            "FROM growth_visit WHERE visit_count >= 2 AND last_seen >= :since"
        ), {"since": since_ts}):
            if not anon or not day:
                continue
            pk = f"user:{uid}" if uid else f"anon:{anon}"
            rows.append({**base, "day": str(day)[:10], "ev": "return_visit", "feat": "site",
                         "surface": "terminal", "kind": "user" if uid else "anon", "pk": pk,
                         "uid": str(uid) if uid else None, "anon": str(anon),
                         "dk": f"derived:return_visit:site:{pk}"})

    n = _insert_derived(conn, rows)
    counts["inserted"] = n
    return counts


# ── 派生：成本账本 ─────────────────────────────────────────────────────────
def _match_price(model: str, prices: list[tuple[str, float | None, float | None]]) -> tuple[float | None, float | None, str]:
    """按精确 → 通配（`*` 前缀/后缀）匹配，最长模式优先。返回 (in, out, pattern)。"""
    name = (model or "").strip().lower()
    best: tuple[int, float | None, float | None, str] | None = None
    for pattern, pin, pout in prices:
        p = (pattern or "").strip().lower()
        if not p:
            continue
        if p == name:
            return pin, pout, pattern
        if "*" in p:
            if p.endswith("*") and name.startswith(p[:-1]):
                score = len(p)
            elif p.startswith("*") and name.endswith(p[1:]):
                score = len(p)
            elif p.count("*") == 1 and "*" in p:
                a, b = p.split("*", 1)
                if name.startswith(a) and name.endswith(b):
                    score = len(p)
                else:
                    continue
            else:
                continue
            if best is None or score > best[0]:
                best = (score, pin, pout, pattern)
    return (best[1], best[2], best[3]) if best else (None, None, "")


def _load_prices(conn) -> list[tuple[str, float | None, float | None]]:
    if not _has_current(conn, "model_price"):
        return []
    rows = []
    for pattern, pin, pout, currency, active in conn.execute(text(
        "SELECT model_pattern, input_per_mtok, output_per_mtok, currency, is_active FROM model_price"
    )):
        if active in (False, 0, "0", None):
            continue
        if str(currency or "CNY").upper() != "CNY":
            continue  # 币种不同不能直接相加；当作未定价
        rows.append((str(pattern), None if pin is None else float(pin),
                     None if pout is None else float(pout)))
    return rows


def _rebuild_ledger(conn, since_day: str, since_ts: str, prices, channels: dict[str, str]) -> dict[str, int]:
    """从 llm_usage / skill_usage 重建窗口内成本账本（删除窗口内旧行后重写，幂等）。"""
    stats = {"rows": 0, "unpriced_rows": 0, "llm_rows": 0, "skill_rows": 0}
    if not _has_current(conn, "usage_cost_ledger"):
        return stats
    conn.execute(text("DELETE FROM usage_cost_ledger WHERE day >= :since"), {"since": since_day})
    dims: dict[tuple, dict[str, Any]] = {}

    def add(day, kind, pk, uid, ch, surface, feature, task, reason, model, result,
            calls, tin, tout):
        key = (day, kind, pk, ch, surface, feature, task, reason, model, result)
        row = dims.get(key)
        if row is None:
            row = {"day": day, "kind": kind, "pk": pk, "uid": uid, "ch": ch,
                   "surface": surface, "feature": feature, "task": task, "reason": reason,
                   "model": model, "result": result, "calls": 0, "tin": 0, "tout": 0}
            dims[key] = row
        row["calls"] += int(calls or 0)
        row["tin"] += int(tin or 0)
        row["tout"] += int(tout or 0)

    if _has_current(conn, "llm_usage"):
        for day, uid, task, reason, model, calls, tin, tout in conn.execute(text(
            "SELECT CAST(date(created_at) AS VARCHAR(10)), user_id, "
            "COALESCE(NULLIF(task,''), scene, 'unknown'), COALESCE(NULLIF(reason,''), 'unknown'), "
            "COALESCE(NULLIF(model_name,''), 'unknown'), COUNT(*), "
            "COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0) "
            "FROM llm_usage WHERE created_at >= :since "
            "GROUP BY CAST(date(created_at) AS VARCHAR(10)), user_id, "
            "COALESCE(NULLIF(task,''), scene, 'unknown'), COALESCE(NULLIF(reason,''), 'unknown'), "
            "COALESCE(NULLIF(model_name,''), 'unknown')"
        ), {"since": since_ts}):
            d = _iso_day(day)
            if not d:
                continue
            uid_s = str(uid) if uid else None
            kind = "user" if uid_s else "system"
            pk = f"user:{uid_s}" if uid_s else "system"
            add(d, kind, pk, uid_s, channels.get(uid_s or "", "unknown"), "terminal",
                str(task or "unknown")[:48], str(task or "unknown")[:48],
                str(reason or "unknown")[:24], str(model or "unknown")[:80], "unknown",
                calls, tin, tout)
            stats["llm_rows"] += int(calls or 0)

    if _has_current(conn, "skill_usage"):
        for day, uid, key_id, ch, skill, result, calls, tin, tout in conn.execute(text(
            "SELECT CAST(date(created_at) AS VARCHAR(10)), user_id, api_key_id, "
            "COALESCE(NULLIF(channel,''), 'api'), COALESCE(NULLIF(skill_name,''), 'unknown'), "
            "COALESCE(NULLIF(data_status,''), 'unknown'), COUNT(*), "
            "COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) "
            "FROM skill_usage WHERE created_at >= :since "
            "GROUP BY CAST(date(created_at) AS VARCHAR(10)), user_id, api_key_id, "
            "COALESCE(NULLIF(channel,''), 'api'), COALESCE(NULLIF(skill_name,''), 'unknown'), "
            "COALESCE(NULLIF(data_status,''), 'unknown')"
        ), {"since": since_ts}):
            d = _iso_day(day)
            if not d:
                continue
            uid_s = str(uid) if uid else None
            chan = str(ch or "api").lower()
            surface = "api" if chan == "api" else "terminal"
            kind = "user" if uid_s else "key"
            pk = f"user:{uid_s}" if uid_s else f"key:{key_id}"
            add(d, kind, pk, uid_s, channels.get(uid_s or "", chan), surface,
                str(skill or "unknown")[:48], "skill_agent", "unknown",
                "skill_gateway", str(result or "unknown")[:16], calls, tin, tout)
            stats["skill_rows"] += int(calls or 0)

    for row in dims.values():
        pin, pout, pattern = _match_price(row["model"], prices)
        cost = None
        unpriced = 0
        if pin is None and pout is None:
            unpriced = row["calls"]
        else:
            cost = round((row["tin"] / 1_000_000.0) * float(pin or 0.0)
                         + (row["tout"] / 1_000_000.0) * float(pout or 0.0), 6)
        h = hashlib.sha256(
            "|".join(str(x) for x in (row["day"], row["kind"], row["pk"], row["ch"],
                                      row["surface"], row["feature"], row["task"],
                                      row["reason"], row["model"], row["result"])).encode("utf-8")
        ).hexdigest()
        conn.execute(text(
            "INSERT INTO usage_cost_ledger (day, person_kind, person_key, user_id, channel, "
            "surface, feature, task, reason, model, result, calls, tokens_in, tokens_out, "
            "cost_cny, unpriced_calls, pricing_version, dims_hash) VALUES (:day, :kind, :pk, "
            ":uid, :ch, :surface, :feature, :task, :reason, :model, :result, :calls, :tin, "
            ":tout, :cost, :unpriced, :pv, :h) ON CONFLICT (dims_hash) DO UPDATE SET "
            "calls=excluded.calls, tokens_in=excluded.tokens_in, tokens_out=excluded.tokens_out, "
            "cost_cny=excluded.cost_cny, unpriced_calls=excluded.unpriced_calls, "
            "pricing_version=excluded.pricing_version"
        ), {
            "day": row["day"], "kind": row["kind"], "pk": row["pk"], "uid": row["uid"],
            "ch": row["ch"], "surface": row["surface"], "feature": row["feature"],
            "task": row["task"], "reason": row["reason"], "model": row["model"],
            "result": row["result"], "calls": row["calls"], "tin": row["tin"],
            "tout": row["tout"], "cost": cost, "unpriced": unpriced,
            "pv": (pattern or "")[:32], "h": h,
        })
        stats["rows"] += 1
        if unpriced:
            stats["unpriced_rows"] += 1
    return stats


# ── 刷新入口（调度调用） ───────────────────────────────────────────────────
def refresh(engine: Engine, *, days: int = 30, today: date | None = None) -> dict[str, Any]:
    """重建窗口内的派生事件、成本账本，并落今日八项 KPI 快照。幂等。"""
    days = max(1, min(int(days or 30), 366))
    end = today or today_cst()
    start = end - timedelta(days=days - 1)
    since_day = start.isoformat()
    since_ts = f"{since_day} 00:00:00"
    out: dict[str, Any] = {"ok": True, "days": days, "since": since_day, "until": end.isoformat()}
    try:
        with engine.begin() as conn:
            out["events"] = _derive_events(conn, since_ts)
            prices = _load_prices(conn)
            channels = _user_channels(conn)
            out["ledger"] = _rebuild_ledger(conn, since_day, since_ts, prices, channels)
    except Exception as exc:  # noqa: BLE001
        logger.warning("商业漏斗刷新失败: %s", type(exc).__name__)
        return {"ok": False, "reason": f"refresh_failed:{type(exc).__name__}"}
    for surface in (SURFACE_ALL, "api", "terminal"):
        for kpi in kpis(engine, days=days, surface=surface, today=end):
            _write_kpi(engine, end.isoformat(), surface, kpi)
    out["kpis"] = len(KPI_DEFS) * 3
    return out


def _write_kpi(engine: Engine, day: str, surface: str, kpi: dict[str, Any]) -> None:
    if not _has(engine, "commercial_metrics_daily"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO commercial_metrics_daily (day, surface, kpi_code, numerator, "
            "denominator, value, status, evidence_json, algorithm) VALUES (:day, :surface, "
            ":code, :num, :den, :val, :status, :ev, :algo) ON CONFLICT (day, surface, kpi_code) "
            "DO UPDATE SET numerator=excluded.numerator, denominator=excluded.denominator, "
            "value=excluded.value, status=excluded.status, evidence_json=excluded.evidence_json, "
            "computed_at=CURRENT_TIMESTAMP"
        ), {
            "day": day, "surface": surface, "code": kpi["code"], "num": kpi.get("numerator"),
            "den": kpi.get("denominator"), "val": kpi.get("value"), "status": kpi["status"],
            "ev": json.dumps(kpi.get("evidence") or {}, ensure_ascii=False)[:2000], "algo": ALGORITHM,
        })


# ── 查询：漏斗 ─────────────────────────────────────────────────────────────
def _surface_clause(surface: str) -> tuple[str, dict[str, Any]]:
    if surface in SURFACES:
        return " AND fe.surface = :surface", {"surface": surface}
    return "", {}


def funnel(engine: Engine, *, days: int = 30, surface: str = SURFACE_ALL,
           today: date | None = None) -> dict[str, Any]:
    """曝光 → 首次有效 → 回访 → 额度 → 购买入口 → 兑换/续费。

    人数口径：`person_kind IN ('user','anon')`；匿名设备若已绑定账号，按账号合并
    （同一人换设备/先匿名后绑定不会被算两次）。`key` 主体只报调用量，不进人数。
    """
    end = today or today_cst()
    start = end - timedelta(days=max(1, min(int(days or 30), 366)) - 1)
    since = start.isoformat()
    surf_sql, params = _surface_clause(surface)
    params.update({"since": since, "until": end.isoformat()})
    if not _has(engine, "funnel_event"):
        return {"available": False, "reason": "table_missing", "stages": []}
    sql = text(
        "SELECT fe.event, COUNT(DISTINCT COALESCE(gv.user_id, fe.person_key)) AS persons, "
        "COUNT(*) AS rows_count FROM funnel_event fe "
        "LEFT JOIN growth_visit gv ON gv.anon_id = fe.anon_id AND gv.user_id IS NOT NULL "
        "WHERE fe.event_day >= :since AND fe.event_day <= :until "
        "AND fe.person_kind IN ('user','anon')" + surf_sql +
        " GROUP BY fe.event"
    )
    with engine.connect() as conn:
        counts = {str(ev): int(n or 0) for ev, n, _ in conn.execute(sql, params)}
        key_calls = conn.execute(text(
            "SELECT COUNT(*) FROM usage_cost_ledger WHERE day >= :since AND person_kind='key'"
            + (" AND surface = :surface" if surface in SURFACES else "")
        ), {"since": since, **({"surface": surface} if surface in SURFACES else {})}).scalar() or 0
    order = [("exposure", "曝光"), ("first_effective", "首次有效"), ("return_visit", "回访"),
             ("quota", "额度触达"), ("purchase_entry", "购买入口"), ("redeem", "兑换"),
             ("renew", "续费")]
    stages = []
    prev: int | None = None
    for code, label in order:
        persons = counts.get(code, 0)
        rate = None
        if prev is not None and prev > 0:
            rate = round(persons / prev, 4)
        stages.append({"event": code, "label": label, "persons": persons,
                       "step_rate": rate,
                       "status": "ok" if persons > 0 else "no_data"})
        if code != "renew":
            prev = persons
    return {
        "available": True, "surface": surface, "since": since, "until": end.isoformat(),
        "stages": stages,
        "overall_rate": (round(stages[1]["persons"] / stages[0]["persons"], 4)
                         if stages[0]["persons"] > 0 else None),
        "unbound_key_calls": int(key_calls or 0),
        "person_note": "人数=账号或匿名设备（已绑定账号的匿名设备按账号合并）；未绑定密钥调用不计入人数。",
        "payment_note": "付费状态默认未知：站外只卖兑换码，平台看不到支付结果。",
    }


# ── 查询：成本账本 ─────────────────────────────────────────────────────────
def _ledger_filter(surface: str, since: str, until: str) -> tuple[str, dict[str, Any]]:
    sql = " FROM usage_cost_ledger WHERE day >= :since AND day <= :until"
    params: dict[str, Any] = {"since": since, "until": until}
    if surface in SURFACES:
        sql += " AND surface = :surface"
        params["surface"] = surface
    return sql, params


def cost_breakdown(engine: Engine, *, days: int = 30, surface: str = SURFACE_ALL,
                   today: date | None = None, limit: int = 200) -> dict[str, Any]:
    end = today or today_cst()
    start = end - timedelta(days=max(1, min(int(days or 30), 366)) - 1)
    since, until = start.isoformat(), end.isoformat()
    if not _has(engine, "usage_cost_ledger"):
        return {"available": False, "reason": "table_missing", "rows": []}
    base_where, params = _ledger_filter(surface, since, until)
    with engine.connect() as conn:
        tot = conn.execute(text(
            "SELECT COUNT(*), COALESCE(SUM(calls),0), COALESCE(SUM(tokens_in),0), "
            "COALESCE(SUM(tokens_out),0), SUM(cost_cny), COALESCE(SUM(unpriced_calls),0) "
            + base_where
        ), params).first()
        rows = conn.execute(text(
            "SELECT person_kind, person_key, user_id, channel, surface, feature, task, reason, "
            "model, result, SUM(calls), SUM(tokens_in), SUM(tokens_out), SUM(cost_cny), "
            "SUM(unpriced_calls)" + base_where +
            " GROUP BY person_kind, person_key, user_id, channel, surface, feature, task, "
            "reason, model, result ORDER BY SUM(calls) DESC LIMIT :lim"
        ), {**params, "lim": max(1, min(int(limit or 200), 1000))}).all()
    calls = int(tot[1] or 0) if tot else 0
    unpriced = int(tot[5] or 0) if tot else 0
    return {
        "available": True, "since": since, "until": until, "surface": surface,
        "totals": {
            "dimension_rows": int(tot[0] or 0) if tot else 0,
            "calls": calls,
            "tokens_in": int(tot[2] or 0) if tot else 0,
            "tokens_out": int(tot[3] or 0) if tot else 0,
            "cost_cny": (None if tot is None or tot[4] is None else round(float(tot[4]), 4)),
            "unpriced_calls": unpriced,
            "unpriced_ratio": (round(unpriced / calls, 4) if calls else None),
            "pricing_note": ("存在未定价用量，成本只含已定价部分" if unpriced
                             else ("无已定价模型" if calls and (tot is None or tot[4] is None)
                                   else "无未定价用量")),
        },
        "columns": ["person_kind", "person_key", "user_id", "channel", "surface", "feature",
                    "task", "reason", "model", "result", "calls", "tokens_in", "tokens_out",
                    "cost_cny", "unpriced_calls"],
        "rows": [
            {
                "person_kind": r[0], "person_key": r[1], "user_id": r[2], "channel": r[3],
                "surface": r[4], "feature": r[5], "task": r[6], "reason": r[7],
                "model": r[8], "result": r[9], "calls": int(r[10] or 0),
                "tokens_in": int(r[11] or 0), "tokens_out": int(r[12] or 0),
                "cost_cny": (None if r[13] is None else round(float(r[13]), 4)),
                "unpriced_calls": int(r[14] or 0),
            }
            for r in rows
        ],
    }


def plan_economics(engine: Engine, *, days: int = 30, today: date | None = None) -> dict[str, Any]:
    """套餐经济性。**收入未知**：没有支付对账表，绝不用「兑换成功 × 标价」推算收入。"""
    end = today or today_cst()
    start = end - timedelta(days=max(1, min(int(days or 30), 366)) - 1)
    since = start.isoformat()
    if not _has(engine, "plan_catalog"):
        return {"available": False, "reason": "table_missing", "plans": []}
    with engine.connect() as conn:
        plans = conn.execute(text(
            "SELECT plan_code, name, tier, period_days, price_cny, currency, quota_daily_calls, "
            "quota_daily_tokens, active, note FROM plan_catalog ORDER BY active DESC, tier, plan_code"
        )).all()
        accounts = {str(r[0]): int(r[1] or 0) for r in conn.execute(text(
            "SELECT role, COUNT(*) FROM users WHERE is_active = :act GROUP BY role"
        ), {"act": True})}
        cost_by_role = {str(r[0]): float(r[1] or 0.0) for r in conn.execute(text(
            "SELECT u.role, COALESCE(SUM(l.cost_cny),0) FROM usage_cost_ledger l "
            "JOIN users u ON u.id = l.user_id WHERE l.day >= :since GROUP BY u.role"
        ), {"since": since})}
        unpriced_by_role = {str(r[0]): int(r[1] or 0) for r in conn.execute(text(
            "SELECT u.role, COALESCE(SUM(l.unpriced_calls),0) FROM usage_cost_ledger l "
            "JOIN users u ON u.id = l.user_id WHERE l.day >= :since GROUP BY u.role"
        ), {"since": since})}
    out = []
    for p in plans:
        tier = str(p[2] or "member")
        active_users = accounts.get(tier, 0)
        cost = round(cost_by_role.get(tier, 0.0), 4)
        out.append({
            "plan_code": p[0], "name": p[1], "tier": tier, "period_days": int(p[3] or 30),
            "price_cny": (None if p[4] is None else float(p[4])), "currency": p[5] or "CNY",
            "quota_daily_calls": p[6], "quota_daily_tokens": p[7], "active": bool(p[8]),
            "note": p[9] or "",
            "active_accounts": active_users,
            "known_cost_cny": cost,
            "unpriced_calls": unpriced_by_role.get(tier, 0),
            "cost_per_account_cny": (round(cost / active_users, 4) if active_users else None),
            # 没有支付对账数据 → 收入与毛利一律未知，不用标价推算
            "revenue_cny": None,
            "revenue_status": "unknown",
            "margin_status": "unknown",
            "margin_note": "无支付对账数据：收入/毛利不可计算（兑换成功 ≠ 已付款）。",
        })
    return {"available": True, "since": since, "until": end.isoformat(), "plans": out,
            "accounts_by_role": accounts}


# ── 查询：八项 KPI ─────────────────────────────────────────────────────────
def _kpi_row(code: str, *, num: float | None, den: float | None, value: float | None,
             status: str, evidence: dict[str, Any], unit: str) -> dict[str, Any]:
    label = next((k["label"] for k in KPI_DEFS if k["code"] == code), code)
    return {"code": code, "label": label, "unit": unit, "numerator": num,
            "denominator": den, "value": value, "status": status, "evidence": evidence,
            "hint": next((k["hint"] for k in KPI_DEFS if k["code"] == code), "")}


def _kpi_evidence_completeness(conn, since: str, until: str, surface: str) -> dict[str, Any]:
    num = den = 0.0
    ev: dict[str, Any] = {}
    if surface in ("all", "api") and _has_current(conn, "skill_usage"):
        row = conn.execute(text(
            "SELECT COUNT(*), SUM(CASE WHEN data_status IS NOT NULL AND data_status<>'' THEN 1 ELSE 0 END) "
            "FROM skill_usage WHERE created_at >= :s AND created_at < :u"
        ), {"s": f"{since} 00:00:00", "u": f"{until} 23:59:59"}).first()
        den += float(row[0] or 0)
        num += float(row[1] or 0)
        ev["api_total"], ev["api_with_status"] = int(row[0] or 0), int(row[1] or 0)
    if surface in ("all", "terminal") and _has_current(conn, "llm_usage"):
        row = conn.execute(text(
            "SELECT COUNT(*), SUM(CASE WHEN task IS NOT NULL AND reason IS NOT NULL THEN 1 ELSE 0 END) "
            "FROM llm_usage WHERE created_at >= :s AND created_at < :u"
        ), {"s": f"{since} 00:00:00", "u": f"{until} 23:59:59"}).first()
        den += float(row[0] or 0)
        num += float(row[1] or 0)
        ev["llm_total"], ev["llm_with_task_reason"] = int(row[0] or 0), int(row[1] or 0)
    if den == 0:
        return _kpi_row("evidence_completeness", num=None, den=0, value=None,
                        status="no_data", evidence=ev, unit="ratio")
    value = round(num / den, 4)
    status = "ok" if value >= 0.95 else ("partial" if value > 0 else "insufficient")
    return _kpi_row("evidence_completeness", num=num, den=den, value=value, status=status,
                    evidence=ev, unit="ratio")


def _kpi_on_time(conn, since: str, until: str) -> dict[str, Any]:
    if not _has_current(conn, "agent_runs"):
        return _kpi_row("on_time", num=None, den=0, value=None, status="no_data",
                        evidence={"reason": "table_missing"}, unit="ratio")
    row = conn.execute(text(
        "SELECT COUNT(*), SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) FROM agent_runs "
        "WHERE trigger_source='schedule' AND created_at >= :s AND created_at < :u"
    ), {"s": f"{since} 00:00:00", "u": f"{until} 23:59:59"}).first()
    den, num = float(row[0] or 0), float(row[1] or 0)
    if den == 0:
        return _kpi_row("on_time", num=None, den=0, value=None, status="no_data",
                        evidence={"scope": "system", "table": "agent_runs"}, unit="ratio")
    return _kpi_row("on_time", num=num, den=den, value=round(num / den, 4),
                    status=("ok" if num / den >= 0.9 else "partial"),
                    evidence={"scope": "system", "table": "agent_runs",
                              "note": "只算 trigger_source=schedule 的计划任务；手动/API 触发不计。"},
                    unit="ratio")


def _kpi_verifiable(conn, since: str, until: str, surface: str) -> dict[str, Any]:
    if not _has_current(conn, "skill_usage"):
        return _kpi_row("verifiable", num=None, den=0, value=None, status="no_data",
                        evidence={"reason": "table_missing"}, unit="ratio")
    where = " WHERE created_at >= :s AND created_at < :u AND status_code BETWEEN 200 AND 399"
    params = {"s": f"{since} 00:00:00", "u": f"{until} 23:59:59"}
    if surface == "api":
        where += " AND channel='api'"
    elif surface == "terminal":
        where += " AND channel IN ('web','guest')"
    row = conn.execute(text(
        "SELECT COUNT(*), SUM(CASE WHEN data_status='ok' AND data_status_evidence IS NOT NULL "
        "AND data_status_evidence<>'' THEN 1 ELSE 0 END) FROM skill_usage" + where
    ), params).first()
    den, num = float(row[0] or 0), float(row[1] or 0)
    if den == 0:
        return _kpi_row("verifiable", num=None, den=0, value=None, status="no_data",
                        evidence={"surface": surface}, unit="ratio")
    v = num / den
    return _kpi_row("verifiable", num=num, den=den, value=round(v, 4),
                    status=("ok" if v >= 0.9 else "partial" if v > 0 else "insufficient"),
                    evidence={"surface": surface, "table": "skill_usage",
                              "note": "只算 2xx/3xx 成功调用；无证据短码视为不可验证。"},
                    unit="ratio")


def _kpi_staleness(conn, since: str, until: str, surface: str) -> dict[str, Any]:
    if not _has_current(conn, "funnel_event"):
        return _kpi_row("staleness_delay", num=None, den=0, value=None, status="no_data",
                        evidence={"reason": "table_missing"}, unit="seconds")
    params = {"s": since, "u": until}
    extra = ""
    if surface in SURFACES:
        extra = " AND surface=:surface"
        params["surface"] = surface
    vals = []
    for (props,) in conn.execute(text(
        "SELECT props_json FROM funnel_event WHERE event_day >= :s AND event_day <= :u "
        "AND event='exposure' AND props_json LIKE '%lag_s%'" + extra
    ), params):
        try:
            j = json.loads(props or "{}")
            lag = j.get("lag_s")
            if isinstance(lag, (int, float)) and lag >= 0:
                vals.append(float(lag))
        except Exception:  # noqa: BLE001
            continue
    if not vals:
        return _kpi_row("staleness_delay", num=None, den=0, value=None, status="insufficient",
                        evidence={"samples": 0,
                                  "note": "尚无带行情时滞的终端样本；样本不足不出数。"},
                        unit="seconds")
    med = statistics.median(vals)
    if len(vals) < 5:
        return _kpi_row("staleness_delay", num=len(vals), den=len(vals), value=None,
                        status="insufficient",
                        evidence={"samples": len(vals), "p50": round(med, 2),
                                  "note": "样本 < 5，按纪律不出数（避免用个位数样本当结论）。"},
                        unit="seconds")
    return _kpi_row("staleness_delay", num=len(vals), den=len(vals), value=round(med, 2),
                    status="ok", evidence={"samples": len(vals), "p50": round(med, 2),
                                           "note": "终端上报的行情数据时滞中位数（秒）。"},
                    unit="seconds")


def _kpi_oos(conn, since: str, until: str) -> dict[str, Any]:
    if not _has_current(conn, "signal_governance_metric"):
        return _kpi_row("oos_increment", num=None, den=0, value=None, status="no_data",
                        evidence={"reason": "table_missing"}, unit="pp")
    row = conn.execute(text(
        "SELECT SUM(CASE WHEN insufficient=0 THEN n_slots ELSE 0 END), "
        "SUM(CASE WHEN insufficient=0 THEN delta_pct * n_slots ELSE 0 END), COUNT(*) "
        "FROM signal_governance_metric WHERE metric_kind='oos' AND as_of_date >= :s AND as_of_date <= :u"
    ), {"s": since.replace("-", ""), "u": until.replace("-", "")}).first()
    slots = float(row[0] or 0)
    total = float(row[2] or 0)
    if slots <= 0:
        return _kpi_row("oos_increment", num=0, den=total, value=None, status="insufficient",
                        evidence={"rows": int(total),
                                  "note": "窗口内 OOS 指标均样本不足（insufficient）；不出数字。"},
                        unit="pp")
    mean = float(row[1] or 0) / slots
    return _kpi_row("oos_increment", num=float(row[1] or 0), den=slots, value=round(mean, 4),
                    status="ok", evidence={"rows": int(total), "weighted_by": "n_slots",
                                           "note": "只汇总 insufficient=0 的 OOS 行。"},
                    unit="pp")


def _kpi_behavior(conn, since: str, until: str) -> dict[str, Any]:
    if not _has_current(conn, "behavior_lab_finding"):
        return _kpi_row("behavior_improvement", num=None, den=0, value=None, status="no_data",
                        evidence={"reason": "table_missing"}, unit="ratio")
    rows = conn.execute(text(
        "SELECT user_id, dimension, effect, sample_size, evidence_grade, created_at "
        "FROM behavior_lab_finding WHERE created_at >= :s AND created_at < :u "
        "AND effect IS NOT NULL AND evidence_grade IN ('adequate','strong') AND sample_size >= 10 "
        "ORDER BY user_id, dimension, created_at"
    ), {"s": f"{since} 00:00:00", "u": f"{until} 23:59:59"}).all()
    latest: dict[tuple[str, str], tuple[float, float]] = {}
    improved = compared = 0
    for uid, dim, effect, _n, _g, _ts in rows:
        key = (str(uid), str(dim))
        cur = float(effect)
        if key in latest:
            prev = latest[key][0]
            compared += 1
            if cur < prev:  # 行为率下降 = 改善（各维度 effect 均为「发生率」）
                improved += 1
        latest[key] = (cur, 0.0)
    if compared == 0:
        return _kpi_row("behavior_improvement", num=0, den=0, value=None, status="insufficient",
                        evidence={"comparable_pairs": 0,
                                  "note": "需要同一账号同一维度至少两次达标结论（样本≥10）才可比。"},
                        unit="ratio")
    return _kpi_row("behavior_improvement", num=improved, den=compared,
                    value=round(improved / compared, 4), status="ok",
                    evidence={"comparable_pairs": compared, "improved": improved,
                              "note": "effect=行为发生率；下降视为改善。样本<10 的结论不参与。"},
                    unit="ratio")


def _kpi_retention(conn, since: str, until: str, surface: str) -> dict[str, Any]:
    if not _has_current(conn, "funnel_event"):
        return _kpi_row("retention", num=None, den=0, value=None, status="no_data",
                        evidence={"reason": "table_missing"}, unit="ratio")
    params = {"s": since, "u": until}
    extra = ""
    if surface in SURFACES:
        extra = " AND surface=:surface"
        params["surface"] = surface
    days: dict[str, set[str]] = {}
    for day, pk in conn.execute(text(
        "SELECT CAST(event_day AS VARCHAR(10)), "
        "COALESCE((SELECT gv.user_id FROM growth_visit gv WHERE gv.anon_id = fe.anon_id "
        "AND gv.user_id IS NOT NULL), fe.person_key) FROM funnel_event fe "
        "WHERE event_day >= :s AND event_day <= :u AND person_kind IN ('user','anon')" + extra
    ), params):
        d = str(day)[:10]
        days.setdefault(d, set()).add(str(pk))
    if not days:
        return _kpi_row("retention", num=None, den=0, value=None, status="no_data",
                        evidence={"active_days": 0}, unit="ratio")
    # 以 ISO 周聚合：上周活跃且本周仍活跃 / 上周活跃（取窗口内最近一个完整周对）
    def week_key(d: str) -> str:
        y, w, _ = date.fromisoformat(d).isocalendar()
        return f"{y}-W{w:02d}"
    weeks: dict[str, set[str]] = {}
    for d, people in days.items():
        weeks.setdefault(week_key(d), set()).update(people)
    keys = sorted(weeks)
    if len(keys) < 2:
        return _kpi_row("retention", num=None, den=0, value=None, status="insufficient",
                        evidence={"weeks": keys, "note": "不足两周活跃数据，无法计算周留存。"},
                        unit="ratio")
    cur, prev = weeks[keys[-1]], weeks[keys[-2]]
    if not prev:
        return _kpi_row("retention", num=None, den=0, value=None, status="insufficient",
                        evidence={"weeks": keys[-2:]}, unit="ratio")
    kept = len(cur & prev)
    return _kpi_row("retention", num=kept, den=len(prev), value=round(kept / len(prev), 4),
                    status="ok", evidence={"weeks": keys[-2:], "prev_active": len(prev),
                                           "kept": kept}, unit="ratio")


def _kpi_unit_cost(conn, since: str, until: str, surface: str, first_effective: int) -> dict[str, Any]:
    where, params = _ledger_filter(surface, since, until)
    row = conn.execute(text(
        "SELECT SUM(cost_cny), SUM(unpriced_calls), COUNT(*), SUM(calls)" + where
    ), params).first()
    cost = row[0]
    unpriced = int(row[3] or 0) if row[3] is not None else 0
    den = int(first_effective or 0)
    if den == 0:
        return _kpi_row("unit_effective_cost", num=None, den=0, value=None, status="insufficient",
                        evidence={"note": "窗口内没有首次有效人数，单位成本无分母。"},
                        unit="cny_per_effective")
    if cost is None:
        return _kpi_row("unit_effective_cost", num=None, den=den, value=None,
                        status="unknown",
                        evidence={"calls": int(row[3] or 0), "unpriced_calls": unpriced,
                                  "note": "没有任何已定价模型；成本未知不等于 0。"},
                        unit="cny_per_effective")
    value = float(cost) / den
    status = "partial" if unpriced else "ok"
    return _kpi_row("unit_effective_cost", num=round(float(cost), 4), den=den,
                    value=round(value, 4), status=status,
                    evidence={"calls": int(row[3] or 0), "unpriced_calls": unpriced,
                              "note": ("成本只含已定价部分；存在未定价用量 → partial"
                                       if unpriced else "窗口内全部调用已定价。")},
                    unit="cny_per_effective")


def kpis(engine: Engine, *, days: int = 30, surface: str = SURFACE_ALL,
          today: date | None = None) -> list[dict[str, Any]]:
    end = today or today_cst()
    start = end - timedelta(days=max(1, min(int(days or 30), 366)) - 1)
    since, until = start.isoformat(), end.isoformat()
    with engine.connect() as conn:
        f = funnel(engine, days=days, surface=surface, today=end)
        fe = next((s["persons"] for s in f.get("stages", []) if s["event"] == "first_effective"), 0)
        return [
            _kpi_evidence_completeness(conn, since, until, surface),
            _kpi_on_time(conn, since, until),
            _kpi_verifiable(conn, since, until, surface),
            _kpi_staleness(conn, since, until, surface),
            _kpi_oos(conn, since, until),
            _kpi_behavior(conn, since, until),
            _kpi_retention(conn, since, until, surface),
            _kpi_unit_cost(conn, since, until, surface, fe),
        ]


# ── 查询：主力意图价值实验 ─────────────────────────────────────────────────
def experiment_summary(engine: Engine, *, experiment: str = EXPERIMENT_MAIN_INTENT,
                       days: int = 30, today: date | None = None) -> dict[str, Any]:
    """分组规模与后续有效行为。观测性对照：控制组仍看到原始数值，只少了附加叙述。"""
    end = today or today_cst()
    start = end - timedelta(days=max(1, min(int(days or 30), 366)) - 1)
    since = start.isoformat()
    if not _has(engine, "intent_value_assignment"):
        return {"available": False, "reason": "table_missing", "variants": []}
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT a.variant, COUNT(DISTINCT a.person_key), "
            "COUNT(DISTINCT CASE WHEN fe.event='first_effective' AND fe.event_day >= :since "
            "THEN a.person_key END) FROM intent_value_assignment a "
            "LEFT JOIN funnel_event fe ON fe.person_key = a.person_key "
            "AND fe.event_day >= :since WHERE a.experiment=:e GROUP BY a.variant"
        ), {"since": since, "e": experiment}).all()
        groups = []
        for variant, n, eff in rows:
            n = int(n or 0)
            eff = int(eff or 0)
            groups.append({"variant": variant, "persons": n, "first_effective": eff,
                           "effective_rate": (round(eff / n, 4) if n else None)})
        served = {g["variant"] for g in groups}
        for v in ("exposed", "control"):
            if v not in served:
                groups.append({"variant": v, "persons": 0, "first_effective": 0,
                               "effective_rate": None})
    return {"available": True, "experiment": experiment, "since": since,
            "until": end.isoformat(), "variants": groups,
            "assignment": "确定性哈希（同一设备/账号稳定），50/50",
            "design_note": ("对照组仅隐藏「口诀解释 + 咨询 AI」附加叙述，原始主力意图数值照常展示；"
                            "这是解释层实验，不改任何信号或数据。"),
            "status": ("ok" if len(served) == 2
                       and all(g["persons"] >= 30 for g in groups if g["variant"] in served)
                       else "insufficient"),
            "note": "样本 < 30/组时只展示人数，不比较转化率。"}


def history(engine: Engine, *, days: int = 30, surface: str = SURFACE_ALL,
            today: date | None = None) -> list[dict[str, Any]]:
    """KPI 历史（仅已落库的日快照；没算过的日子不补点）。"""
    end = today or today_cst()
    start = end - timedelta(days=max(1, min(int(days or 30), 366)) - 1)
    if not _has(engine, "commercial_metrics_daily"):
        return []
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT CAST(day AS VARCHAR(10)), kpi_code, numerator, denominator, value, status "
            "FROM commercial_metrics_daily WHERE day >= :s AND day <= :u AND surface=:surface "
            "ORDER BY day"
        ), {"s": start.isoformat(), "u": end.isoformat(), "surface": surface}).all()
    return [{"day": str(r[0])[:10], "code": r[1],
             "numerator": (None if r[2] is None else float(r[2])),
             "denominator": (None if r[3] is None else float(r[3])),
             "value": (None if r[4] is None else float(r[4])), "status": r[5]} for r in rows]


def overview(engine: Engine, *, days: int = 30, surface: str = SURFACE_ALL,
             today: date | None = None) -> dict[str, Any]:
    return {
        "days": days, "surface": surface,
        "generated_at": datetime.now(_CST).isoformat(timespec="seconds"),
        "funnel": funnel(engine, days=days, surface=surface, today=today),
        "cost": cost_breakdown(engine, days=days, surface=surface, today=today),
        "plans": plan_economics(engine, days=days, today=today),
        "kpis": kpis(engine, days=days, surface=surface, today=today),
        "kpi_definitions": list(KPI_DEFS),
        "history": history(engine, days=days, surface=surface, today=today),
        "experiment": experiment_summary(engine, days=days, today=today),
        "notes": {
            "api_vs_terminal": "api=密钥调用；terminal=登录终端与匿名页面；跨面合计需显式 all。",
            "key_not_person": "未绑定账号的密钥调用只计次数，不计人数。",
            "payment_unknown": "站外只卖兑换码，平台拿不到支付结果；收入与毛利标未知。",
            "unpriced": "没有定价行的模型按未定价计量，不折成 0 元。",
        },
    }


def daily_job() -> dict[str, Any]:
    """调度入口：每日重建派生事件/成本账本/八项 KPI 快照。永不抛。"""
    try:
        from src.db.session import get_write_engine

        return refresh(get_write_engine(), days=30)
    except Exception as exc:  # noqa: BLE001
        logger.warning("商业漏斗每日刷新失败: %s", type(exc).__name__)
        return {"ok": False, "reason": f"daily_failed:{type(exc).__name__}"}


def register_cron(scheduler: Any) -> bool:
    """挂到既有 APScheduler：每日 19:00（错开 18:35 回填 / 18:40 假设 / 18:50 基准）。"""
    if scheduler is None or not hasattr(scheduler, "add_job"):
        return False
    try:
        scheduler.add_job(
            daily_job,
            "cron",
            timezone=_CST,
            hour=19,
            minute=0,
            id="commercial-funnel-daily",
            name="商业漏斗与成本日汇总",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=1800,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("商业漏斗 cron 注册失败: %r", exc)
        return False
