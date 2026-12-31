"""结构化证据对象（2026-11-03）。

纯函数、无 DB、无网络、无 LLM。
由管道/工具运行输出（PipelineRun 或类似结构）生成证据包，供 AI 提示词和 API 出站载荷消费。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from src.core.tool_outcome import classify


@dataclass(frozen=True)
class EvidenceRef:
    evidence_id: str
    tool: str
    source: str
    as_of: str
    caliber: str
    status: str
    digest: str
    run_id: str
    symbol: str = ""


def build_refs(runs: list[Any], run_id: str, *, as_of: str | None = None) -> list[EvidenceRef]:
    """成功引用只来自可用正文。单独保留失败及未调度项，不保存上游报错。"""
    refs: list[EvidenceRef] = []
    for run in runs:
        outputs = dict(run.outputs)
        outcomes = getattr(run, "outcomes", {})
        for tool in dict.fromkeys([*outcomes, *outputs]):
            text = str(outputs.get(tool) or "").strip()
            result = outcomes.get(tool) or classify(text)
            status = result.status
            if not text and (status == "ok" or tool not in outcomes):
                status = "missing"
            symbol = getattr(run, "symbol", "") or str(tool).partition("@")[2]
            digest = (text[:200] + ("…" if len(text) > 200 else "")) if status == "ok" else ""
            refs.append(EvidenceRef(
                evidence_id=f"{run_id}:{len(refs) + 1}", tool=str(tool), symbol=symbol,
                source=result.source, as_of=result.as_of or as_of or "", caliber=result.caliber,
                status=status, digest=digest, run_id=str(run_id),
            ))
    return refs


def to_payload(refs: list[EvidenceRef]) -> list[dict[str, Any]]:
    """将 EvidenceRef 列表转换为可序列化的字典列表（键名与 dataclass 字段一致）。"""
    return [
        {
            "evidence_id": ref.evidence_id,
            "tool": ref.tool,
            "symbol": ref.symbol,
            "source": ref.source,
            "as_of": ref.as_of,
            "caliber": ref.caliber,
            "status": ref.status,
            "digest": ref.digest,
            "run_id": ref.run_id,
        }
        for ref in refs
    ]


# 本轮回答的证据落点（2026-11-03）。
#
# 为什么用 ContextVar 而不是逐层加形参：chat.py 有 2310 行硬护栏（`chat.py 超护栏`
# 测试会红），而证据要从 pipeline 传回端点，中间那几层对本参数毫无语义。
# 同 `harness/trace.py::EXTERNAL_RUN_ID` 的既有做法。
CURRENT_SINK: ContextVar[list | None] = ContextVar("copilot_evidence_sink", default=None)
# 只在正文与最终落库文本完全一致时消费，不把断流前的审计结果挂给下次回答。
CURRENT_AUDIT: ContextVar[tuple[str, dict] | None] = ContextVar("copilot_pipeline_audit", default=None)
CURRENT_REFUSAL: ContextVar[bool] = ContextVar("copilot_evidence_refusal", default=False)


def emit(runs: list[Any], run_id: str, *, as_of: str | None = None) -> None:
    """把证据写进当前请求的 sink（未设置则是 no-op）。"""
    sink = CURRENT_SINK.get()
    if sink is None:
        return
    sink.extend(to_payload(build_refs(runs, run_id, as_of=as_of)))
