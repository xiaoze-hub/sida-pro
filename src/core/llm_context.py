"""LLM 调用的归因上下文（2026-10-20, P3 成本看板/多用户配额）。

问题：`ai_client._log_usage` 只记 scene/model，不记"谁"和"哪一轮"，
于是成本看板回答不了"谁在烧 token"，配额也没法在网关层硬拒。

做法：请求进入时把 user_id / run_id 塞进 contextvar，`_log_usage_sync` 落库时读出来。
contextvar 在 asyncio 任务内自动继承，不会串到别的请求（不要用全局变量）。

2026-12-12 (P0b 埋点): 再补 `task` / `reason` 两个归因维度 ——
`scene` 是粗粒度桶(chat/premarket/...)，同一个 `chat` 里混着路由、工具轮、追问、收盘总结，
只看 scene 回答不了"这次调用是为了干什么"。task/reason 的**取值收敛**在
`src/core/llm_attribution.py`（受控词表），这里只负责携带，不做校验。

用法：
    token = bind(user_id=..., run_id=...)
    try: ...
    finally: unbind(token)

    路由确定后（任务已明确，身份不变）：
    bind_task(task="recipe:single_stock", reason="route")
"""

from __future__ import annotations

import contextvars
import re

_user_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_user_id", default=None)
_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_run_id", default=None)
_scene: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_scene", default=None)
_task: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_task", default=None)
_reason: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_reason", default=None)

#: 上下文里只放短标识符 —— 换行/长文本既会污染单行日志, 也没必要在这里存。
_CTRL_RE = re.compile(r"[\r\n\t]+")
_TAG_MAX = 48


def _tag(value) -> str | None:
    """把归因标签收成单行短串（不做词表校验，词表在 llm_attribution）。"""
    if value is None:
        return None
    text = _CTRL_RE.sub(" ", str(value)).strip()
    return text[:_TAG_MAX] or None


def bind(*, user_id=None, run_id=None, scene=None, task=None, reason=None):
    """返回 token 列表；调用方在 finally 里传回 unbind()。"""
    tokens = []
    if user_id is not None:
        tokens.append((_user_id, _user_id.set(str(user_id))))
    if run_id is not None:
        tokens.append((_run_id, _run_id.set(str(run_id))))
    if scene is not None:
        tokens.append((_scene, _scene.set(str(scene))))
    if task is not None:
        tokens.append((_task, _task.set(_tag(task))))
    if reason is not None:
        tokens.append((_reason, _reason.set(_tag(reason))))
    return tokens


def bind_chat(*, user_id=None, run_id=None, task=None, reason=None):
    """整轮替换归因；None 明确清除旧值，禁止沿用上一轮身份或轨迹。"""
    return [
        (_user_id, _user_id.set(str(user_id) if user_id is not None else None)),
        (_run_id, _run_id.set(str(run_id) if run_id is not None else None)),
        (_scene, _scene.set("chat")),
        (_task, _task.set(_tag(task))),
        (_reason, _reason.set(_tag(reason))),
    ]


def bind_task(*, task=None, reason=None):
    """只更新"任务/原因"（身份与 scene 不变）。

    典型调用点: 路由确定后把命中的配方绑进来, 于是本次请求内后续所有 LLM 调用
    都带上"为了哪个任务"。返回 token 列表；请求级上下文随任务结束销毁, 可以不 unbind
    （与 `bind_chat` 的用法一致）。
    """
    tokens = []
    if task is not None:
        tokens.append((_task, _task.set(_tag(task))))
    if reason is not None:
        tokens.append((_reason, _reason.set(_tag(reason))))
    return tokens


def reset() -> None:
    """清空整组归因（测试隔离/长生命周期进程复用）。"""
    for var in (_user_id, _run_id, _scene, _task, _reason):
        var.set(None)


def unbind(tokens) -> None:
    for var, tok in reversed(tokens or []):
        try:
            var.reset(tok)
        except Exception:  # noqa: BLE001 - 跨任务 reset 会报错, 忽略即可
            pass


def current() -> dict:
    return {
        "user_id": _user_id.get(),
        "run_id": _run_id.get(),
        "scene": _scene.get(),
        "task": _task.get(),
        "reason": _reason.get(),
    }
