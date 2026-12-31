"""结论只能使用本轮实际展示的证据。共享快照按标的拆开，提示词、拒绝文案不进入数字池。"""
from __future__ import annotations

import json
import logging
from typing import Any

from src.core.evidence_pack import CURRENT_AUDIT
from src.core.tool_outcome import GAP_LABELS, classify, tool_text

logger = logging.getLogger(__name__)


def snapshot_quote(pack: dict, symbol: str, market: str) -> str:
    """委派场景只读父任务的冻结行情，缺项不回源补齐。"""
    from src.core.fact_pack import apply_fact_pack_to_quotes

    if (pack.get("market") or "CN") != market:
        return "未取到该市场的共享行情。"
    quote = apply_fact_pack_to_quotes(pack, symbol, None)
    if not quote or quote.get("price") is None:
        return "未取到该标的的共享行情。"
    if quote.get("stale"):
        return "快照已过期，无法核实当前行情。"
    pct = quote.get("change_pct")
    change = f"{pct:+.2f}%" if pct is not None else "暂无"
    data = pack["symbols"][symbol]
    return (f"{symbol} 现价 {quote['price']:.2f} 元，涨跌幅 {change}，"
            f"时间 {quote.get('as_of') or '未核实'}，来源 {data.get('source') or '未知'}")


def comparison_gap(recipe: Any, runs: list, pack: dict | None) -> str:
    """核心维度不足时不请求模型进行横向推断。"""
    if not any(r.usable for r in runs):
        return "本轮没有取得可用数据，无法核实结论。请稍后重试。"
    if len(runs) < 2:
        return ""
    core = getattr(recipe, "comparison_core", ()) or tuple(runs[0].outcomes)[:1]
    if any(not r.usable or not set(core).issubset(dict(r.outputs)) for r in runs):
        return "部分标的缺少核心证据，无法进行横向比较。请查看各标的取数情况后重试。"
    if pack is not None and pack.get("coverage_ok") is False:
        return "共享行情快照不完整，无法核实横向比较。"
    for name in core:
        dates = {r.outcomes[name].as_of for r in runs if name in r.outcomes}
        if len(dates) > 1:
            return "核心证据的数据日期不一致，无法进行同一时点的横向比较。"
    return ""


def gap_note(runs: list) -> str:
    notes = []
    for run in runs:
        missing = [GAP_LABELS[out.status] for out in run.outcomes.values() if out.status in GAP_LABELS]
        if missing:
            summary = "、".join(f"{name} {missing.count(name)} 项" for name in dict.fromkeys(missing))
            notes.append(f"{run.symbol} 已取得 {run.ok} 项，{summary}")
    return ("> 取数情况：" + "；".join(notes) + "。\n\n") if notes else ""


def audit_messages(text: str, messages: list[dict], question: str, bound: str | None,
                   pack: dict | None, base_prompt: str) -> str:
    """多轮调用按 tool_call_id 还原取数对象。只接收本次提问之后的成功回执。"""
    from src.harness.pipeline import session_context, symbols_of

    if not text:
        return text
    start = next((i + 1 for i in reversed(range(len(messages))) if messages[i].get("role") == "user"), 0)
    calls: dict[str, tuple[str, str]] = {}
    grouped: dict[str, list[tuple[str, str]]] = {s: [] for s in symbols_of(question, bound)}
    unbound: list[tuple[str, str]] = []
    for message in messages[start:]:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or ():
                function = call.get("function") or {}
                raw = function.get("arguments")
                try:
                    args = raw if isinstance(raw, dict) else json.loads(raw or "{}")
                except (ValueError, TypeError):
                    args = {}
                symbol = str(args.get("symbol") or "") if isinstance(args, dict) else ""
                if call.get("id"):
                    calls[call["id"]] = (symbol.split(":")[-1].strip(), str(function.get("name") or ""))
        if message.get("role") != "tool":
            continue
        body = tool_text(message.get("content"))
        owner, tool = calls.get(message.get("tool_call_id"), ("", ""))
        if classify(body).status != "ok":
            continue
        if owner:
            grouped.setdefault(owner, []).append((tool, body))
        else:
            unbound.append((tool, body))
    # 无标的的回执仅在归属唯一时可并入。用户持仓、成本仍按用户输入核验，
    # 人设和配方里的举例不属于行情证据。
    if len(grouped) <= 1:
        grouped.setdefault(next(iter(grouped), ""), []).extend(unbound)
    elif unbound:
        grouped[""] = unbound
    context = session_context(messages, base_prompt) if base_prompt else ""
    personal = "\n".join(line for line in context.splitlines() if "持仓" in line or "成本" in line)
    return audit_answer(text, question + "\n" + personal, grouped, pack=pack)


def audit_answer(text: str, question: str, by_symbol: dict[str, list[tuple[str, str]]], *,
                 pack: dict | None = None, prefix: str = "") -> str:
    """流式和一次性共用。保留最终正文对应的行级审核结果供历史记录使用。"""
    from src.core.number_audit import annotate, audit

    CURRENT_AUDIT.set(None)
    try:
        if pack and pack.get("symbols"):
            for symbol in by_symbol:
                if symbol in pack["symbols"] and not pack["symbols"][symbol].get("stale"):
                    quote = snapshot_quote(pack, symbol, pack.get("market", "CN"))
                    if classify(quote).status == "ok":
                        by_symbol[symbol].append(("fact_pack", quote))
        result = audit(text, "", question, evidence_by_tool=by_symbol)
        if prefix:
            for check in result.get("checks", []):
                check["line"] += prefix.count("\n")
        annotated = prefix + annotate(text, result)
        CURRENT_AUDIT.set((annotated, result))
        return annotated
    except Exception:
        logger.exception("本轮数字核验未完成")
        return prefix + text + "\n\n> 本轮数字核验未完成，请对照原始数据。"
