"""LLM 用量归因字段(2026-12-12, P0b 埋点): 场景 / 任务 / 调用原因。

## 改动前的缺口

`llm_usage` 表只有 `scene / model / prompt_tokens / completion_tokens / latency_ms /
user_id / run_id`。它能回答"花了多少、谁花的"，回答不了"这一次是为了干什么"：
同一个 `scene="chat"` 里混着路由、工具轮、追问、收盘总结，成本一涨根本定位不到任务。

`run_id` 能 join 到 `copilot_runs`(有 recipe / dispatch_reason)，但那只覆盖对话链路；
后台报告、自检、盘前等场景没有 run 行，仍然是黑盒。

## 本模块做什么

把 `task`(任务) / `reason`(为什么调这次) 定义成**受控词表**，并把一次调用的完整归因
组装成单行结构化记录：

    {"event": "llm_usage_attribution", "scene": "chat", "task": "recipe:single_stock",
     "reason": "route", "model": "...", "prompt_tokens": 812, "completion_tokens": 240,
     "latency_ms": 3100, "user_id": "...", "run_id": "...", "persisted": true}

## 为什么不写新列（本卡硬约束）

不改 schema、不加迁移。所以 `task` / `reason` 目前只有一个出口：**结构化日志**
（`persisted` 标明是否同时写进了 `llm_usage` 行 —— 现在恒为 true 只代表 token 行写了，
task/reason 仍在日志里）。建列方案见交付报告，交 P0b 统一编号后再落库。

## 为什么要受控词表

自由文本一旦进归因字段，同一个意思会裂成十种写法（"chat"/"对话"/"问答"），
统计口径当场失效；更糟的是模型输出/用户输入被塞进来会污染日志。词表外一律 `unknown`，
**猜成某个任务比标 unknown 更糟**。
"""

from __future__ import annotations

import json
import re

#: 任务词表（粗粒度、稳定、可统计）。新增取值必须同时改这里 + 迁移/看板口径。
TASKS: frozenset[str] = frozenset({
    "chat",             # 对话助手(未细分的整轮)
    "chat_route",       # 路由/意图识别
    "chat_tool_turn",   # 工具轮
    "chat_summary",     # 滚动摘要/总结
    "premarket",        # 盘前报告
    "postmarket",       # 盘后报告
    "referee",          # AI 裁判
    "selfcheck",        # 自检
    "insights",         # 个股洞察
    "dashboard_curate",  # 首页候选精选
    "skill_agent",      # Skill/Agent 工具链
    "other",            # 已知场景但无更细任务
    "unknown",          # 归因缺失或不合法
})

#: 调用原因词表（"为什么会有这一次调用"）。
REASONS: frozenset[str] = frozenset({
    "initial",    # 本轮第一次调用
    "route",      # 路由/选配方
    "tool_turn",  # 工具结果回流后的下一轮
    "summary",    # 压缩/摘要
    "retry",      # 重试
    "fallback",   # 降级/兜底
    "resume",     # 续跑(durable run)
    "other",
    "unknown",
})

#: 动态任务形式：`recipe:<id>`（配方 id 由 harness 路由给出，属于受控的机器标识）。
_RECIPE_TASK_RE = re.compile(r"^recipe:[a-z0-9_.-]{1,40}$")
_SAFE_RE = re.compile(r"[\r\n\t\x00-\x08\x0b\x0c\x0e-\x1f]+")
_FIELD_MAX = 64


def clean(value, *, max_len: int = _FIELD_MAX) -> str:
    """收成单行短串：去控制字符（防日志注入）、截断。"""
    if value is None:
        return ""
    text = _SAFE_RE.sub(" ", str(value)).strip()
    return text[: max(0, int(max_len))]


def normalize_task(value, *, scene: str | None = None) -> str:
    """任务归一化：词表内原样返回，`recipe:<id>` 形式保留，其余 → unknown。

    `scene` 作为**缺省回落**：没显式绑任务时，用 scene 顶（chat/premarket/... 都在词表内），
    总比整列 unknown 有用；但若 value/scene 都不在词表内，就如实 unknown。
    """
    for candidate in (value, scene):
        text = clean(candidate, max_len=48)
        if not text:
            continue
        if text in TASKS or _RECIPE_TASK_RE.match(text):
            return text
    return "unknown"


def normalize_reason(value) -> str:
    text = clean(value, max_len=24)
    return text if text in REASONS else "unknown"


def build_record(
    *,
    scene,
    model_name,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    user_id=None,
    run_id=None,
    task=None,
    reason=None,
    persisted: bool = True,
) -> dict:
    """组装一次 LLM 调用的归因记录（字段名与未来迁移的列名对齐）。"""
    return {
        "event": "llm_usage_attribution",
        "scene": clean(scene, max_len=32) or "other",
        "task": normalize_task(task, scene=scene),
        "reason": normalize_reason(reason),
        "model": clean(model_name, max_len=64),
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "latency_ms": int(latency_ms or 0),
        "user_id": clean(user_id, max_len=36) or None,
        "run_id": clean(run_id, max_len=36) or None,
        # 是否已写进 llm_usage 行(tokens 行)；task/reason 目前仍只在日志里。
        "persisted": bool(persisted),
    }


def to_log_line(record: dict) -> str:
    """序列化成**单行** JSON（换行已在上游清洗，这里再兜一次）。"""
    try:
        text = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001 —— 极端情况下也要能记一条可用的
        text = json.dumps(
            {"event": "llm_usage_attribution", "task": "unknown", "reason": "unknown"},
            ensure_ascii=False,
        )
    return text.replace("\r", " ").replace("\n", " ")
