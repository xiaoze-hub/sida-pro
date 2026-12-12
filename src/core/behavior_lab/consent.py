# -*- coding: utf-8 -*-
"""P3a 个人行为实验室 —— 交割单**自愿授权**台账。

## 为什么单独一层
「无授权不导入任何真实交割单」不是一句提示语，而是一条**可执行的前置条件**：
导入、逐笔授权、跑实验室、撤销，全部先看这里有没有现行授权（`revoked_at IS NULL`）。
没有就抛 :class:`ConsentRequired`，调用方转成 403/409，绝不「默认允许」。

## 口径
- 授权按**用户**登记，一次登记覆盖该用户的行为实验室分析范围（`scope='behavior_lab'`）。
- 授权文本（`consent_text`）是**当时展示给用户的原文快照**：文本改版只会新增版本行，
  旧行保持原样，事后无法把新条款按到旧授权上。
- 只存请求指纹的 SHA256（`ip_hash` / `ua_hash`），不存明文 IP / UA。
- 撤销 = 封掉现行授权 + **物理删除**该用户已导入的逐笔明细（最小留存），
  只保留批次行的哈希与计数用于「确实导入过、确实撤销了」的审计。

## 边界
- 本模块只管授权状态，不解析交割单、不做行为计算，也不直接返回任何成交流水。
- 引擎由 web 层注入（core 不许 import `src.web.database`，见 B4.1 反向依赖门禁）。
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

#: 授权文本版本。改文案必须升版本（旧授权不会被新文本追溯覆盖）。
CONSENT_VERSION = "v1"
#: 授权范围标识，写进台账便于将来扩到别的分析域时区分。
CONSENT_SCOPE = "behavior_lab"

#: 用户看到的授权原文（前端原样展示，服务端把它快照进台账）。
CONSENT_TEXT = (
    "我自愿授权「数智分析 Pro」在本账号内解析并分析我上传的交割单，用于生成"
    "个人交易行为画像、反事实复盘与行为提醒。我理解并同意：\n"
    "1) 逐笔授权：文件先解析成待授权清单，只有我逐笔勾选确认的成交才参与分析；"
    "未确认的行不进入任何计算。\n"
    "2) 隔离：数据按账号隔离，其他账号（含管理员）无法查看我的逐笔成交；"
    "本功能不会把交割单原文或明细外发到任何第三方。\n"
    "3) 可撤销：我可以在任何时间撤销授权，撤销后逐笔成交明细被物理删除，"
    "只保留「曾导入 / 已撤销」的哈希与计数记录。\n"
    "4) 不作交易指令：结果只用于复盘与提醒，不构成投资建议，也不会自动下单。\n"
    "5) 我不上传他人交割单；如需分析他人数据，应由其本人账号自行授权上传。"
)


class ConsentRequired(RuntimeError):
    """没有现行授权时抛出（调用方应转 403/409，不是 500）。"""


class LabNotFound(RuntimeError):
    """目标批次 / 计划不属于当前用户（对外统一 404，不泄露存在性）。"""


def _has(engine: Engine, name: str) -> bool:
    from sqlalchemy import inspect

    try:
        return inspect(engine).has_table(name)
    except Exception:  # noqa: BLE001 —— 探测失败按「没有」处理，调用方给出可读原因
        return False


def fingerprint(value: str | None) -> str:
    """请求指纹：SHA256 前 32 位。空值返回空串（不拿随机盐冒充「有值」）。"""
    raw = (value or "").strip()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def grant_consent(
    engine: Engine,
    user_id: Any,
    *,
    source: str = "web",
    ip: str = "",
    ua: str = "",
    consent_text: str | None = None,
    version: str = CONSENT_VERSION,
) -> dict[str, Any]:
    """登记一次自愿授权。同版本已有现行授权 → 幂等返回原行（不重复堆行）。"""
    uid = str(user_id or "").strip()
    if not uid:
        raise ConsentRequired("无法确认账号身份，拒绝登记授权")
    if not _has(engine, "trade_journal_consent"):
        raise ConsentRequired("授权台账未迁移（需 268+），暂时不能登记授权")

    existing = active_consent(engine, uid)
    if existing and existing.get("consent_version") == version:
        return {**existing, "created": False}

    now = db_now_naive()
    with engine.begin() as conn:
        res = conn.execute(
            text(
                "INSERT INTO trade_journal_consent "
                "(user_id, consent_version, scope, consent_text, source, ip_hash, ua_hash, "
                " granted_at, created_at) "
                "VALUES (:uid, :ver, :scope, :txt, :src, :ip, :ua, :now, :now)"
            ),
            {
                "uid": uid,
                "ver": str(version),
                "scope": CONSENT_SCOPE,
                "txt": (consent_text if consent_text is not None else CONSENT_TEXT),
                "src": (source or "web")[:16],
                "ip": fingerprint(ip),
                "ua": fingerprint(ua),
                "now": now,
            },
        )
        new_id = getattr(res, "lastrowid", None)
    row = _get_by_id(engine, uid, int(new_id)) if new_id else active_consent(engine, uid)
    if row is None:  # 极端情况：写入成功但读回失败，按失败处理（不允许「假装有授权」）
        raise ConsentRequired("授权登记后读回失败，请重试")
    return {**row, "created": True}


def _get_by_id(engine: Engine, user_id: str, consent_id: int) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, user_id, consent_version, scope, consent_text, source, "
                "       granted_at, revoked_at FROM trade_journal_consent "
                "WHERE id=:i AND user_id=:uid"
            ),
            {"i": consent_id, "uid": user_id},
        ).mappings().first()
    return dict(row) if row else None


def active_consent(engine: Engine, user_id: Any, scope: str = CONSENT_SCOPE) -> dict[str, Any] | None:
    """现行授权（**指定用途**、最近一次、且未撤销）；没有返回 None。

    用途必须参与校验：交割单授权只能由「交割单分析」这一用途的同意开通，
    别的功能（如影子账户、AI 训练）的同意不得被本实验室复用。
    """
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "trade_journal_consent"):
        return None
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, user_id, consent_version, scope, consent_text, source, "
                "       granted_at, revoked_at FROM trade_journal_consent "
                "WHERE user_id=:uid AND revoked_at IS NULL AND scope=:scope "
                "ORDER BY granted_at DESC, id DESC LIMIT 1"
            ),
            {"uid": uid, "scope": str(scope)},
        ).mappings().first()
    return dict(row) if row else None


def other_scopes(engine: Engine, user_id: Any) -> list[str]:
    """该账号当前有效的、**不属于**本实验室的授权用途（仅用于如实解释「为何还被拒」）。"""
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "trade_journal_consent"):
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT DISTINCT scope FROM trade_journal_consent "
                "WHERE user_id=:uid AND revoked_at IS NULL AND scope<>:scope"
            ),
            {"uid": uid, "scope": CONSENT_SCOPE},
        ).fetchall()
    return sorted({str(r[0]) for r in rows if r[0]})


def require_consent(engine: Engine, user_id: Any, scope: str = CONSENT_SCOPE) -> dict[str, Any]:
    """取**本用途**现行授权；没有就抛 :class:`ConsentRequired`（fail-closed）。"""
    row = active_consent(engine, user_id, scope)
    if row is None:
        extra = other_scopes(engine, user_id)
        if extra:
            raise ConsentRequired(
                "只找到其它用途的授权（" + "、".join(extra) + "），"
                "交割单分析需要单独同意：请先在「行为实验室」阅读并同意授权条款"
            )
        raise ConsentRequired("未获得交割单分析授权：请先在「行为实验室」阅读并同意授权条款")
    return row


def history(engine: Engine, user_id: Any) -> list[dict[str, Any]]:
    """授权历史（含已撤销），新→旧。"""
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "trade_journal_consent"):
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, consent_version, scope, source, granted_at, revoked_at, revoke_reason "
                "FROM trade_journal_consent WHERE user_id=:uid ORDER BY granted_at DESC, id DESC"
            ),
            {"uid": uid},
        ).mappings().all()
    return [dict(r) for r in rows]


def revoke_consent(engine: Engine, user_id: Any, *, reason: str = "用户撤销授权") -> dict[str, Any]:
    """撤销授权并清掉逐笔明细（明细物理删除，批次只留哈希/计数）。"""
    uid = str(user_id or "").strip()
    if not uid:
        raise ConsentRequired("无法确认账号身份，拒绝撤销")
    if not _has(engine, "trade_journal_consent"):
        raise ConsentRequired("授权台账未迁移（需 268+）")

    now = db_now_naive()
    purged = {"imports": 0, "trades": 0}
    if _has(engine, "trade_journal_import"):
        # 先删明细，再把批次置为 revoked（顺序反过来会先失去可定位的行）
        with engine.begin() as conn:
            if _has(engine, "trade_journal_trade"):
                res = conn.execute(
                    text(
                        "DELETE FROM trade_journal_trade WHERE user_id=:uid"
                    ),
                    {"uid": uid},
                )
                purged["trades"] = int(res.rowcount or 0)
            res = conn.execute(
                text(
                    "UPDATE trade_journal_import SET status='revoked', revoked_at=:now, "
                    "authorized_rows=0 WHERE user_id=:uid AND status<>'revoked'"
                ),
                {"uid": uid, "now": now},
            )
            purged["imports"] = int(res.rowcount or 0)

    with engine.begin() as conn:
        res = conn.execute(
            text(
                "UPDATE trade_journal_consent SET revoked_at=:now, revoke_reason=:why "
                "WHERE user_id=:uid AND revoked_at IS NULL AND scope=:scope"
            ),
            {"uid": uid, "now": now, "why": (reason or "")[:200], "scope": CONSENT_SCOPE},
        )
        revoked = int(res.rowcount or 0)

    # 撤销后实验室结论也一并失效：它们由已删除的明细算出，留着会误导。
    # 分表计数：`invalidated_runs` 只数运行批次，结论/提醒单独给数，别混成「失效了几条」。
    invalidated: dict[str, int] = {}
    for table in ("behavior_lab_reminder", "behavior_lab_finding", "behavior_lab_run"):
        if not _has(engine, table):
            invalidated[table] = 0
            continue
        with engine.begin() as conn:
            res = conn.execute(text(f"DELETE FROM {table} WHERE user_id=:uid"), {"uid": uid})
            invalidated[table] = int(res.rowcount or 0)

    return {
        "revoked": revoked,
        "purged_trades": purged["trades"],
        "revoked_imports": purged["imports"],
        "invalidated_runs": invalidated.get("behavior_lab_run", 0),
        "invalidated_findings": invalidated.get("behavior_lab_finding", 0),
        "invalidated_reminders": invalidated.get("behavior_lab_reminder", 0),
        "note": "逐笔成交明细已物理删除；批次只保留文件哈希与计数，用于证明曾导入并已撤销",
    }


def status(engine: Engine, user_id: Any) -> dict[str, Any]:
    """授权状态 + 授权原文（前端渲染「是否已授权 / 授权的是什么」）。"""
    cur = active_consent(engine, user_id)
    return {
        "granted": cur is not None,
        "consent_version": cur["consent_version"] if cur else None,
        "granted_at": str(cur["granted_at"]) if cur and cur.get("granted_at") else None,
        "scope": (cur or {}).get("scope"),
        "current_version": CONSENT_VERSION,
        "needs_regrant": bool(cur) and cur.get("consent_version") != CONSENT_VERSION,
        "consent_text": CONSENT_TEXT,
        "text_snapshot": (cur or {}).get("consent_text"),
        # 别的用途的同意不算本实验室授权，但要把事实说清楚（前端可解释「为何还被拒」）
        "other_scopes": other_scopes(engine, user_id),
        "history": history(engine, user_id),
        "note": "" if cur else "尚未授权：上传交割单会被拒绝（无授权不导入任何真实交割单）",
    }
