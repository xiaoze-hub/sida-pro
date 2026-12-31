"""参谋回答落库与依据行对账的收尾（chat.py 有 2310 行硬护栏，逻辑收到这里）。

三件事本来都散在 chat.py 的两个端点里（流式/非流式各一份）：
1. 保存助手消息：`run_id` 必须经服务端校验（`verified_current_run_id`），不是客户端给的；
2. 依据行对账：只能在**生成时**算（需要本轮工具返回原文），历史消息无法重算；
3. 助手消息的对外形状：只在这里拼一次，避免"加一个字段要改三处、漏一处前端就少渲染"。

对账用 ContextVar 按请求传递（生成器里 `record*()`，端点落库时 `take()`，取一次即清空），
并把**被对账正文的指纹**一起存下：零工具拒答会把正文整段换掉、断流可能只留半截，落库时指纹
对不上就丢弃 —— 绝不给用户没见过的正文贴一块"依据行"。
"""
from __future__ import annotations

import hashlib
import json
import logging
from contextvars import ContextVar

from src.core.evidence_row_audit import evidence_section, rows_from_audit
from src.core.evidence_pack import CURRENT_AUDIT, CURRENT_SINK
from src.web.api.copilot_message_link import verified_current_run_id

logger = logging.getLogger(__name__)

_PENDING: ContextVar[dict | None] = ContextVar("copilot_evidence_row_audit", default=None)


def _fingerprint(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def attach_evidence(payload: dict, refs: list | None) -> dict:
    """把结构化证据挂到对外消息载荷上（没有就不加这个键，不补空数组）。

    收在这里的理由与整个模块相同：chat.py 有行数硬护栏，对外形状只在一个地方拼。
    """
    if refs:
        payload["evidence"] = refs
    return payload


def _stage(text: str, audit_result: dict) -> None:
    try:
        # 两条证据线互不依赖：
        # ① 行级：回答里有【依据】段才谈得上「哪一句的依据对不上」；
        # ② 整段级：`number_audit.unverified_items` 与段落结构无关 —— 管线配方的
        #    输出是【结论】【前期走势】…，根本没有【依据】段，若在这里早退，
        #    最常见的「编了个数字」反而永远到不了前端（2026-11-03 复核）。
        section = evidence_section(text or "")
        if section is None:
            rows, truncated = [], False
        else:
            rows, truncated = rows_from_audit(audit_result or {}, section)
        unverified = [
            dict(x) for x in ((audit_result or {}).get("unverified_items") or [])
            if isinstance(x, dict)
        ]
        if not rows and not unverified:
            _PENDING.set(None)
            return
        _PENDING.set({
            "basis": "number_containment",
            "rows": rows,
            "unverified": unverified,
            "checked": sum(len(r["claims"]) for r in rows),
            "unverified_total": sum(len(r["unverified"]) for r in rows),
            "truncated": truncated,
            "source_sha256": _fingerprint(text),
        })
    except Exception as e:  # noqa: BLE001 - 对账是旁路，绝不让它毁掉回答
        logger.debug("依据行对账计算失败(忽略): %s", e)
        _PENDING.set(None)


def record_with_audit(text: str, audit_result: dict) -> str:
    """用**已经算好的**整段 audit 结论派生行级结论；原样返回 text（不再付 O(池²) 代价）。"""
    _stage(text, audit_result)
    return text


def record(text: str, evidence: str, question: str = "") -> str:
    """便利入口：没有现成 audit 结果时自己算一次（测试/离线用）。"""
    try:
        from src.core.number_audit import audit as _audit_numbers

        result = _audit_numbers(text or "", evidence or "", question or "")
    except Exception as e:  # noqa: BLE001
        logger.debug("依据行对账计算失败(忽略): %s", e)
        _PENDING.set(None)
        return text
    _stage(text, result)
    return text


def take(content: str | None = None) -> str | None:
    """取出本轮对账并清空。

    - 没有可展示的行 ⇒ None（NULL 表示"未计算"，不是"零问题"）；
    - 给了 `content` 且与被对账正文不一致（拒答替换/断流半截）⇒ 丢弃，不贴到不相干的正文上。
    """
    value = _PENDING.get()
    _PENDING.set(None)
    if not value:
        return None
    # 两路都要留：行级依据对不上（rows[].unverified）或整段级数字对不上（unverified）。
    # 只判前者会让「数字编造但没有依据行」这种最常见的幻觉被整包丢掉。
    has_row_issue = any(r.get("unverified") for r in (value.get("rows") or []))
    has_number_issue = bool(value.get("unverified"))
    if not (has_row_issue or has_number_issue):
        return None
    if content is not None and value.get("source_sha256") != _fingerprint(content):
        logger.debug("对账对应的正文与落库正文不一致，丢弃对账结果")
        return None
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def load(raw: str | None) -> dict | None:
    """历史消息：只认能解析的 JSON；解析不了当未计算，不猜。"""
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def to_payload(msg) -> dict:
    """助手消息的对外形状（历史接口与两个 done 事件共用，加字段只改这里）。"""
    audit = load(msg.evidence_audit) or {}
    refs = audit.pop("evidence", None)
    return attach_evidence({
        "id": msg.id,
        "role": msg.role,
        "content": msg.content,
        "created_at": str(msg.created_at or ""),
        "run_id": msg.run_id,
        "evidence_audit": audit or None,
    }, refs if isinstance(refs, list) else None)


def _link_claims(refs: list[dict], checks: list[dict]) -> None:
    """只展示直接匹配的读数。派生值、错配候选和输入值不作为工具已返回的数字。"""
    index = {(r.get("symbol", ""), r["tool"]): r for r in refs if r.get("status") == "ok"}
    for check in checks:
        if check.get("reason") != "verified":
            continue
        for source in check.get("sources", ()):
            ref = index.get((source["symbol"], source["tool"]))
            if ref is None:
                continue
            label = " ".join(filter(None, [
                check["symbol"] if not source["symbol"] else "", check["date"], check["metric"], check["value"],
            ]))
            matches = ref.setdefault("matched_claims", [])
            if label not in matches and len(matches) < 8:
                matches.append(label)


def _turn_result(content: str) -> str | None:
    """复用会话已有的校验 JSON，历史查看不会重新取价或丢失当时的缺口。"""
    pending = CURRENT_AUDIT.get()
    CURRENT_AUDIT.set(None)
    if pending and pending[0] == content:
        _stage(content, pending[1])
    audit = load(take(content)) or {}
    refs = CURRENT_SINK.get()
    CURRENT_SINK.set(None)
    if refs and (pending is None or pending[0] == content):
        if pending:
            _link_claims(refs, pending[1].get("checks", []))
        audit["evidence"] = refs
    return json.dumps(audit, ensure_ascii=False) if audit else None


def save_assistant_message(db, conversation_id: int, user, content: str):
    """落库助手消息：run_id 走服务端校验，对账结果取本轮 ContextVar（正文不一致则丢弃）。"""
    from src.db.models import ChatMessage

    msg = ChatMessage(
        conversation_id=conversation_id,
        role="assistant",
        content=content,
        run_id=verified_current_run_id(db, user, conversation_id),
        evidence_audit=_turn_result(content),
    )
    db.add(msg)
    return msg
