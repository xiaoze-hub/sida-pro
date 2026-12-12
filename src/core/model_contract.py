"""只探测当前模型，无业务数据、工具执行或计费通道切换。"""
from __future__ import annotations

import asyncio
import json
from typing import Any


MESSAGES = {
    "auth": "身份验证失败", "billing": "订阅或额度不足，未切换余额通道",
    "forbidden": "无权访问", "rate_limit": "请求受限", "upstream": "上游服务异常",
    "timeout": "请求超时", "transport": "连接失败", "unsupported": "请求或能力不支持",
    "invalid": "返回格式不符合要求", "unknown": "AI 服务暂时不可用，请稍后重试。",
    "not_tested": "未测", "ok": "通过",
}


def category(exc: Exception) -> str:
    error = exc.__cause__ or exc if type(exc).__name__ == "LLMDegradedError" else exc
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int):
        return {401: "auth", 402: "billing", 403: "forbidden", 408: "timeout", 429: "rate_limit",
                400: "unsupported", 404: "unsupported", 422: "unsupported"}.get(status, "upstream" if status >= 500 else "unknown")
    name = type(error).__name__.lower()
    if isinstance(error, TimeoutError) or "timeout" in name:
        return "timeout"
    if "connect" in name or isinstance(error, OSError):
        return "transport"
    if name == "llmdegradederror":
        return "rate_limit"
    return "unknown"


def message(exc: Exception) -> str:
    # 降级(限流/熔断/网络)只报「暂时不可用」，不向用户断言具体原因。
    if type(exc).__name__ == "LLMDegradedError":
        return "AI 服务暂时不可用，请稍后重试。"
    return MESSAGES[category(exc)]


async def _probe(client: Any, capability: str) -> bool:
    create = client.client.chat.completions.create
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}},
              "required": ["ok"], "additionalProperties": False}
    kwargs: dict[str, Any] = {"model": client.model, "messages": [{"role": "user", "content": 'Return JSON {"ok":true}'}]}
    if capability == "tools":
        kwargs["messages"][0]["content"] = "Call ping with ok=true."
        kwargs["tools"] = [{"type": "function", "function": {"name": "ping", "parameters": schema}}]
        reply = await create(**kwargs)
        calls = reply.choices[0].message.tool_calls
        if not calls or len(calls) != 1 or not calls[0].id or calls[0].function.name != "ping":
            return False
        content = calls[0].function.arguments
    elif capability == "stream":
        stream = await create(**kwargs, stream=True)
        content = ""
        done = False
        try:
            async for chunk in stream:
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                content += choice.delta.content or ""
                if len(content) > 1024:
                    return False
                done = choice.finish_reason == "stop"
        finally:
            await stream.close()
        if not done:
            return False
    else:
        reply = await create(**kwargs, response_format={"type": "json_schema", "json_schema": {
            "name": "ping", "strict": True, "schema": schema}})
        content = reply.choices[0].message.content
    value = json.loads(content)
    return isinstance(value, dict) and len(value) == 1 and value.get("ok") is True


async def check(client: Any) -> dict[str, str]:
    result = dict.fromkeys(("tools", "stream", "structured"), "not_tested")
    for key in result:
        try:
            result[key] = "ok" if await asyncio.wait_for(_probe(client, key), 15) else "invalid"
        except (ValueError, TypeError, IndexError, AttributeError):
            result[key] = "invalid"
        except Exception as exc:
            result[key] = category(exc)
            if result[key] != "unsupported":
                break
    return result
