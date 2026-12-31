import base64
import json
import logging
import asyncio
import os
import random
import threading
import time
from pathlib import Path

import httpx
from typing import Any

from openai import AsyncOpenAI, DefaultAsyncHttpxClient

# SDK 3 的传输层可能是 httpx2；两代 Timeout / AsyncClient 不能混用。
if issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
    sdk_http = httpx
else:
    import httpx2 as sdk_http


def bind_conversation(client: Any, uid: Any, conversation_id: int | None) -> None:
    """仅对每轮新建的 Go 实例绑定，不把账号或会话主键外发。"""
    if not uid or not conversation_id or getattr(client, "is_go", False) is not True:
        return
    import hmac
    from uuid import UUID

    digest = hmac.digest(client.api_key.encode(), f"sida:chat:{uid}:{conversation_id}".encode(), "sha256")
    sid = str(UUID(bytes=digest[:16], version=4))
    client.client = client.client.with_options(default_headers={"x-opencode-session": sid})


logger = logging.getLogger(__name__)


class LLMDegradedError(RuntimeError):
    """LLM 不可用(限流/超时/熔断)。

    调用方必须显式处理, 不能当正常内容用 —— 历史教训: 降级字符串曾与正常
    LLM 输出无法区分, 被当日报存库并推送给老板(风险方案 0.3)。
    """

    def __init__(self, reason: str, scene: str, retry_after: float | None = None):
        super().__init__(f"LLM 降级({scene}): {reason}")
        self.reason = reason
        self.scene = scene
        self.retry_after = retry_after


# ── 全局 LLM 熔断器 (2026-08-25, P0 AI 审计整改) ──
# 复用 intraday_monitor.py:304-318 令牌桶(10/min) + 600s 冷却逻辑,
# 按 service 分桶避免跨通道误伤。进程级共享, 线程安全。

class GlobalLLMCircuitBreaker:
    """进程级全局 LLM 熔断器: 令牌桶 + 429 冷却 + 按 service 分桶。

    每个 service 独立计费, 避免 deepseek 冷却误伤 agnes 通道。
    线程安全: 所有状态变更由 threading.Lock 保护。
    用法:  AIClient 在 __init__ 时自动获取／创建对应 service 的桶。

    Reference:
        intraday_monitor.py `_ai_rate_allow()` (行 304-318)
        intraday_monitor.py `_ai_rate_mark_429()` (行 321-326)
    """

    _instances: dict[str, "GlobalLLMCircuitBreaker"] = {}
    _instances_lock = threading.Lock()

    # 2026-10-21: 10 次/分钟对多轮 agent 太低 —— 一次深度诊断就要 6~7 轮,
    # 两次并发立刻打满, 桶空后直接降级 → 用户看到"AI 服务暂时不可用"。
    # 放宽到 30 并允许环境变量覆盖；真正的上游 429 由冷却窗口兜底。
    import os as _os
    DEFAULT_RATE = int(_os.getenv("LLM_RATE_PER_MIN", "30"))
    DEFAULT_COOLDOWN = 600    # 429 冷却秒数

    __slots__ = ("service", "rate", "cooldown", "_lock",
                 "_window_start", "_count", "_429_until")

    def __init__(self, service: str, rate: int = DEFAULT_RATE,
                 cooldown: int = DEFAULT_COOLDOWN):
        self.service = service
        self.rate = rate
        self.cooldown = cooldown
        self._lock = threading.Lock()
        self._window_start = 0.0
        self._count = 0
        self._429_until = 0.0

    @classmethod
    def get_or_create(cls, service: str, rate: int = DEFAULT_RATE,
                      cooldown: int = DEFAULT_COOLDOWN) -> "GlobalLLMCircuitBreaker":
        """获取或创建 service 级别的熔断器。"""
        with cls._instances_lock:
            if service not in cls._instances:
                cls._instances[service] = cls(service, rate, cooldown)
            return cls._instances[service]

    def acquire(self, wait_s: float = 0.0) -> bool:
        """尝试获取一个令牌。wait_s>0 时在窗口内短暂等待（背压），而不是立刻降级。"""
        deadline = time.time() + max(wait_s, 0.0)
        while True:
            if self._try_once():
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.25)

    def _try_once(self) -> bool:
        now = time.time()
        with self._lock:
            if now < self._429_until:
                return False
            if now - self._window_start >= 60.0:
                self._window_start = now
                self._count = 0
            if self._count >= self.rate:
                return False
            self._count += 1
            return True

    def mark_429(self):
        """标记 429 响应: 进入冷却窗口。"""
        with self._lock:
            self._429_until = time.time() + self.cooldown

    @property
    def is_cooling(self) -> bool:
        """是否在 429 冷却中。"""
        with self._lock:
            return time.time() < self._429_until


# ── 指数退避常量 (与 max_retries=0 的 SDK 配合) ──
_CB_RETRY_MAX = 2          # 最多重试次数
_CB_BASE_DELAY = 1.0       # 基础退避秒数(每次翻倍 + jitter)


def _is_rate_limit_error(e: Exception) -> bool:
    """判断异常是否为 429 限流(兼容 openai v1+/httpx 等)。"""
    if hasattr(e, "status_code"):
        return e.status_code == 429
    if hasattr(e, "response") and hasattr(e.response, "status_code"):
        return e.response.status_code == 429
    err_name = type(e).__name__.lower()
    return "ratelimit" in err_name or "rate_limit" in err_name


def _is_retryable_error(e: Exception) -> bool:
    """判断是否为可重试的临时错误(超时/连接/500 系)。

    0.3: httpx.TransportError 全家桶(ConnectError/ReadError/各超时)显式 isinstance,
    之前只靠类名字符串匹配, "ConnectError" 匹配不上 "connection" 导致连接错误被漏判。
    """
    if isinstance(e, httpx.TransportError):
        return True
    if hasattr(e, "status_code"):
        return e.status_code in (500, 502, 503)
    if hasattr(e, "response") and hasattr(e.response, "status_code"):
        return e.response.status_code in (500, 502, 503)
    err_name = type(e).__name__.lower()
    return any(x in err_name for x in ("timeout", "connection", "internalserver"))


def _sanitize_tools(tools):
    """把工具 schema 里所有 `description` 归一成**字符串**。

    2026-10-22 线上事故：`get_stock_factors` 的 description 因为多写了一个逗号变成 tuple，
    json 序列化后是**数组**，agnes 网关直接 500：
        json: cannot unmarshal array into Go struct field ...description of type string
    而且它只在**全量工具集**的兜底路径上发作（配方路径的工具子集恰好不含它），
    表现成「问价这种最普通的问题直接报 AI 服务不可用」。多家 OpenAI 兼容网关都有这条约束，
    所以在**发送前**统一归一，不依赖每个 schema 的作者都不手滑。
    """
    if not tools:
        return tools

    def _walk(node):
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if k == "description" and not isinstance(v, str):
                    if isinstance(v, (list, tuple)):
                        node[k] = "".join(str(x) for x in v)
                    elif v is None:
                        node[k] = ""
                    else:
                        node[k] = str(v)
                else:
                    _walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                _walk(v)

    _walk(tools)
    return tools


class AIClient:
    """OpenAI 协议兼容的 AI 客户端"""

    def __init__(self, base_url: str, api_key: str, model: str = "",
                 proxy: str = "", scene: str = "other"):
        kwargs: dict[str, Any] = {
            "base_url": base_url,
            "api_key": api_key,
        }
        # 代理支持(audit P2 2026-09-15): 显式 proxy 优先, 否则读环境变量
        # HTTP_PROXY / HTTPS_PROXY。httpx.AsyncClient 接受 proxy=URL 字符串。
        _proxy = (proxy or "").strip() or (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
            or ""
        ).strip()
        if _proxy:
            kwargs["http_client"] = sdk_http.AsyncClient(proxy=_proxy)
        # v0.4.9: 关闭 SDK 自动重试 — 429 时由上层限速/冷却控制, 避免 retry 放大风暴
        kwargs.setdefault("max_retries", 0)
        # 0.3(2026-09-08): 显式超时, 杜绝走 SDK 默认(~600s)把 agent 卡死十分钟。
        # read 可用 LLM_READ_TIMEOUT 环境变量调(长报告类场景可调大), 但强制有上限。
        try:
            _read = float(os.environ.get("LLM_READ_TIMEOUT") or 90.0)
        except ValueError:
            _read = 90.0
        _read = min(max(_read, 10.0), 300.0)
        kwargs.setdefault(
            "timeout",
            sdk_http.Timeout(connect=10.0, read=_read, write=30.0, pool=10.0),
        )
        # Go 订阅端点要求会话标识。按客户端生成，流式、工具轮次与重试复用；不改余额通道。
        self.is_go = bool(base_url) and base_url.rstrip("/") in {
            "https://opencode.ai/inference/go/openai/v1",
            "https://opencode.ai/zen/go/v1",
        }
        if self.is_go:
            from uuid import uuid4

            kwargs["default_headers"] = {"x-opencode-session": str(uuid4()), "User-Agent": "SIDA-Pro", "x-opencode-client": "sida-pro"}
        self.client = AsyncOpenAI(**kwargs)
        # 保留原始配置作为实例属性,供需要桥接到第三方 LLM 框架的 agent 使用
        # (e.g. TradingAgents 需要 base_url+api_key 重新构造 langchain 的 LLM)
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.scene = scene
        self.total_tokens_used = 0
        # v0.6.0: 全局 LLM 熔断器(按 scene 分桶)
        self._cb = GlobalLLMCircuitBreaker.get_or_create(scene)

    # ── LLM 调用日志(2026-08-15): 轻量记录 token/耗时/场景, 失败静默 ──
    # 0.3(2026-09-08): 同步 DB commit 不得阻塞事件循环 —— 实际落库挪到线程池,
    # fire-and-forget, 记录失败绝不阻塞主流程。
    def _log_usage(self, scene: str | None, model_name: str,
                   usage, latency_ms: int) -> None:
        # ⚠️ 2026-10-21 线上实测: `run_in_executor` **不继承 contextvars** —— 在线程里再读
        # `llm_context.current()` 恒为 None, 导致 llm_usage 的 user_id/run_id 永远是空
        # (表现: 成本/配额全 0)。必须**在调用线程**先取值, 再作为参数传进去。
        try:
            from src.core.llm_context import current as _llm_current

            ctx = _llm_current()
        except Exception:  # noqa: BLE001
            ctx = {}
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._log_usage_sync(scene, model_name, usage, latency_ms, ctx)
            return
        loop.run_in_executor(
            None, self._log_usage_sync, scene, model_name, usage, latency_ms, ctx,
        )

    def _log_usage_sync(self, scene: str | None, model_name: str,
                        usage, latency_ms: int, ctx: dict | None = None) -> None:
        try:
            from src.core.llm_attribution import build_record, to_log_line

            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
            # 2026-10-20 P3: 归因到用户与轨迹（ctx 由调用线程取出后传入，见 _log_usage 注释）
            _ctx = ctx or {}
            if not _ctx:
                try:
                    from src.core.llm_context import current as _llm_ctx

                    _ctx = _llm_ctx()
                except Exception:  # noqa: BLE001
                    _ctx = {}
            # 2026-12-12 (P0b 埋点): 场景/任务/调用原因一起记, 且**先于**"无用量就返回"
            # 这一步 —— 上游没回 usage(空补全/被截断)的调用也要在归因日志里露面,
            # 否则成本看板只会看到"成功了的那部分", 沉默的花费没人知道。
            record = build_record(
                scene=scene or _ctx.get("scene") or self.scene,
                model_name=model_name or self.model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=latency_ms,
                user_id=_ctx.get("user_id"),
                run_id=_ctx.get("run_id"),
                task=_ctx.get("task"),
                reason=_ctx.get("reason"),
                persisted=bool(prompt_tokens or completion_tokens),
            )
            logger.info("llm_usage_attribution %s", to_log_line(record))
            if prompt_tokens == 0 and completion_tokens == 0:
                return  # 无用量信息不落库
            from src.db.models import LLMUsage
            from src.db.session import SessionLocal

            db = SessionLocal()
            try:
                db.add(LLMUsage(
                    scene=(scene or _ctx.get("scene") or self.scene or "other"),
                    model_name=model_name or self.model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=int(latency_ms),
                    user_id=_ctx.get("user_id"),
                    run_id=_ctx.get("run_id"),
                    task=_ctx.get("task"),
                    reason=_ctx.get("reason"),
                ))
                db.commit()
            finally:
                db.close()
        except Exception as e:  # 记录失败绝不阻塞主流程
            logger.debug(f"LLM usage 记录失败(忽略): {type(e).__name__}")

    # ── 通用重试骨架 ──
    async def _call_with_retry(self, create_kwargs: dict,
                               method_name: str) -> tuple:
        """带指数退避的 LLM 调用骨架。

        Returns:
            (response, latency_ms) 成功时
        Raises:
            最后一次异常(非 429) — 所有重试用尽后抛出
        """
        last_exc = None
        for attempt in range(_CB_RETRY_MAX + 1):
            try:
                _t0 = time.perf_counter()
                try:
                    from src.core.apm import trace_llm
                    _apm_ctx = trace_llm(self.model, self.scene or "")
                except Exception:  # noqa: BLE001
                    from contextlib import nullcontext
                    _apm_ctx = nullcontext()
                with _apm_ctx:
                    response = await self.client.chat.completions.create(
                        **create_kwargs
                    )
                _latency_ms = (time.perf_counter() - _t0) * 1000
                return response, _latency_ms
            except Exception as e:
                if _is_rate_limit_error(e):
                    self._cb.mark_429()
                    logger.warning(
                        f"429 限流(service={self.scene}), "
                        f"冷却 {self._cb.cooldown}s"
                    )
                    # 告警(2026-09-18 tier1): 429 风暴窗口计数, 超阈值发 llm_rate_limit
                    try:
                        from src.core.alerting import record_llm_429

                        record_llm_429(self.scene)
                    except Exception:
                        pass
                    raise  # 让调用方捕获并降级
                if _is_retryable_error(e) and attempt < _CB_RETRY_MAX:
                    delay = _CB_BASE_DELAY * (2 ** attempt) + random.random() * 0.5
                    logger.warning(
                        f"{method_name} 失败(第{attempt+1}/{_CB_RETRY_MAX}次重试), "
                        f"{delay:.1f}s 后重试: {type(e).__name__}"
                    )
                    await asyncio.sleep(delay)
                    last_exc = e
                    continue
                last_exc = e
                break

        logger.error(
            f"{method_name} 调用失败(已重试 {_CB_RETRY_MAX} 次): {type(last_exc).__name__}"
        )
        raise last_exc  # type: ignore[arg-type]

    async def chat(
        self,
        system_prompt: str,
        user_content: str,
        images: list[str] | None = None,
        temperature: float | None = 0.4,
    ) -> str:
        """
        调用 LLM 获取文本回复。

        Args:
            system_prompt: 系统提示词
            user_content: 用户输入内容
            images: 图片路径列表（用于多模态，可选）
            temperature: 生成温度
        """
        # ── 限流检查: 令牌桶耗尽 → 类型化降级(0.3: 不再返回伪装成内容的字符串) ──
        if not self._cb.acquire(wait_s=3.0):
            logger.warning(f"LLM 限流(service={self.scene}), 令牌桶耗尽")
            raise LLMDegradedError("限流: 令牌桶耗尽", self.scene)

        messages = [
            {"role": "system", "content": system_prompt},
        ]

        # 构建 user message
        if images:
            content_parts = [{"type": "text", "text": user_content}]
            for img_path in images:
                img_data = self._encode_image(img_path)
                if img_data:
                    content_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{img_data}"}
                    })
            messages.append({"role": "user", "content": content_parts})
        else:
            messages.append({"role": "user", "content": user_content})

        create_kwargs = {"model": self.model, "messages": messages}
        if temperature is not None:
            create_kwargs["temperature"] = temperature

        try:
            response, _latency_ms = await self._call_with_retry(
                create_kwargs, "chat"
            )
            # 记录 token 用量
            if response.usage:
                self.total_tokens_used += response.usage.total_tokens
                logger.debug(
                    f"Token usage: {response.usage.prompt_tokens} + "
                    f"{response.usage.completion_tokens} = {response.usage.total_tokens}"
                )
                self._log_usage(None, self.model, response.usage, int(_latency_ms))

            return response.choices[0].message.content or ""

        except Exception as e:
            # 429 已被 _call_with_retry 标记冷却, 在这里类型化降级
            if _is_rate_limit_error(e):
                raise LLMDegradedError("429 限流", self.scene) from e
            if _is_retryable_error(e):
                # 0.3: 超时/连接错误同样降级, 不许把原始异常漏给消费端
                raise LLMDegradedError(
                    f"网络/服务不可用: {type(e).__name__}", self.scene
                ) from e
            logger.error(f"AI 调用失败: {type(e).__name__}")
            raise

    async def chat_multi(
        self,
        messages: list[dict],
        temperature: float = 0.4,
    ) -> str:
        """
        多轮对话：传入完整 messages 列表。

        Args:
            messages: [{"role": "system"/"user"/"assistant", "content": "..."}]
            temperature: 生成温度
        """
        # ── 限流检查: 令牌桶耗尽 → 类型化降级 ──
        if not self._cb.acquire(wait_s=3.0):
            logger.warning(f"LLM 限流(service={self.scene}), 令牌桶耗尽")
            raise LLMDegradedError("限流: 令牌桶耗尽", self.scene)

        create_kwargs = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }

        try:
            response, _latency_ms = await self._call_with_retry(
                create_kwargs, "chat_multi"
            )
            if response.usage:
                self.total_tokens_used += response.usage.total_tokens
                logger.debug(
                    f"Token usage: {response.usage.prompt_tokens} + "
                    f"{response.usage.completion_tokens} = {response.usage.total_tokens}"
                )
                # 0.3: chat_multi 此前从不记账, 多轮对话 token 成本漏记
                self._log_usage(None, self.model, response.usage, int(_latency_ms))
            return response.choices[0].message.content or ""
        except Exception as e:
            if _is_rate_limit_error(e):
                raise LLMDegradedError("429 限流", self.scene) from e
            if _is_retryable_error(e):
                raise LLMDegradedError(
                    f"网络/服务不可用: {type(e).__name__}", self.scene
                ) from e
            logger.error(f"AI 多轮对话调用失败: {type(e).__name__}")
            raise

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        temperature: float = 0.4,
    ):
        """带 tool use 的对话调用，返回原始 message 对象。"""
        # ── 限流检查: 令牌桶耗尽 → 类型化降级 ──
        if not self._cb.acquire(wait_s=3.0):
            logger.warning(f"LLM 限流(service={self.scene}), 令牌桶耗尽")
            raise LLMDegradedError("限流: 令牌桶耗尽", self.scene)

        create_kwargs = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        # 空 tools 有些 OpenAI 兼容服务会 400；轮次用尽时的"无工具总结"就走这条分支
        if tools:
            create_kwargs["tools"] = _sanitize_tools(tools)

        try:
            response, _latency_ms = await self._call_with_retry(
                create_kwargs, "chat_with_tools"
            )
            if response.usage:
                self.total_tokens_used += response.usage.total_tokens
                self._log_usage(None, self.model, response.usage, int(_latency_ms))
            return response.choices[0].message
        except Exception as e:
            if _is_rate_limit_error(e):
                raise LLMDegradedError("429 限流", self.scene) from e
            if _is_retryable_error(e):
                raise LLMDegradedError(
                    f"网络/服务不可用: {type(e).__name__}", self.scene
                ) from e
            logger.error(f"AI tool use 调用失败: {type(e).__name__}")
            raise

    async def chat_with_tools_stream(
        self,
        messages: list[dict],
        tools: list[dict],
        temperature: float = 0.4,
    ):
        """带 tool use 的流式调用(2026-08-23 U1 真流式)。

        单次调用同时完成: 边流式产出正文 delta, 边累积工具调用;
        产出事件:
        - ("delta", str): 正文增量(最终回答直接由这些 delta 拼接, 无需二次调用)
        - ("tool_calls", message): 模型本轮返回了工具调用(累积完整后产出一次)
        """
        import time as _t

        _t0 = _t.perf_counter()
        create_kwargs = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if tools:
            create_kwargs["tools"] = _sanitize_tools(tools)
        try:
            stream = await self.client.chat.completions.create(**create_kwargs)
        except TypeError:
            # 兼容不支持 stream_options 的服务商: 去掉该参数重试
            create_kwargs.pop("stream_options", None)
            stream = await self.client.chat.completions.create(**create_kwargs)

        content_parts: list[str] = []
        tool_calls: dict[int, dict] = {}
        usage = None
        finish_reason = None
        try:
            async for chunk in stream:
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                if not chunk.choices:
                    continue
                finish_reason = getattr(chunk.choices[0], "finish_reason", None) or finish_reason
                delta = chunk.choices[0].delta
                if getattr(delta, "content", None):
                    content_parts.append(delta.content)
                    yield "delta", delta.content
                for tc in (getattr(delta, "tool_calls", None) or []):
                    idx = tc.index
                    slot = tool_calls.setdefault(idx, {
                        "id": "", "type": "function",
                        "function": {"name": "", "arguments": ""},
                    })
                    if getattr(tc, "id", None):
                        slot["id"] = tc.id
                    if getattr(tc.function, "name", None):
                        slot["function"]["name"] = tc.function.name
                    if getattr(tc.function, "arguments", None):
                        slot["function"]["arguments"] += tc.function.arguments
        finally:
            _latency_ms = (_t.perf_counter() - _t0) * 1000
            if usage:
                self._log_usage(None, self.model, usage, int(_latency_ms))

        if finish_reason not in ("stop", "tool_calls", "function_call"):
            # 连接提前 EOF、长度截断和内容过滤都可能已有半截正文或不完整的函数参数。
            raise RuntimeError("stream_interrupted")
        if tool_calls:
            # 复用 chat_with_tools 返回的 message 结构(简化: 用 SimpleNamespace 兼容下游)
            from types import SimpleNamespace

            msg = SimpleNamespace(
                content="".join(content_parts) or None,
                tool_calls=[
                    SimpleNamespace(
                        id=tc["id"],
                        type="function",
                        function=SimpleNamespace(
                            name=tc["function"]["name"],
                            arguments=tc["function"]["arguments"],
                        ),
                    )
                    for tc in sorted(tool_calls.values(), key=lambda x: x["id"])
                ],
            )
            yield "tool_calls", msg

    async def list_models(self) -> list[str]:
        """通过 OpenAI 兼容的 /v1/models 拉取可用模型 id 列表。"""
        resp = await self.client.models.list()
        return sorted(m.id for m in resp.data)

    def _encode_image(self, image_path: str) -> str | None:
        """将图片文件编码为 base64"""
        path = Path(image_path)
        if not path.exists():
            logger.warning(f"图片不存在: {image_path}")
            return None
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")


# ──────────────── 统一 LLM 配置中心 (2026-08-12) ────────────────
# 所有 AI 使用点(对话/Agent/裁判/报告/自检)统一经 get_model_for_scene 解析模型、
# build_system_prompt 组装 system prompt(含用户交易风格画像注入)。

# 场景**默认模型名**(2026-10-15): 某场景未显式绑定 AISceneBinding 时, 不用全局
# 默认模型(is_default), 而是回落到此表登记的模型名 —— 只按“模型名”绑定, 不锁
# model_id(换服务商/重建模型行也不失效)。新增场景默认绑定在此登记。
#   vision: AI 看图形态影子层 + 对话发图视觉代理, 默认用 sida-pro 自带的
#           agnes-3.0-flash(多模态, 见 ai_vision_pattern 能力探针)。
SCENE_DEFAULT_MODEL_NAMES: dict[str, str] = {
    "vision": "agnes-3.0-flash",
}


# 画像注入节流(与 src/web/api/chat.py 口径一致, 独立实现避免循环依赖):
# profile_text 截断 + rules 只取前 N 条, 避免每次调用占过多 token
_SHADOW_PROFILE_TEXT_MAX = 300
_SHADOW_PROFILE_RULES_MAX = 3


def _build_shadow_profile_block(profile_json) -> str:
    """从 users.shadow_profile_json 构建精简版画像注入文本(无画像返回空串)。

    格式与 chat.py 的 _build_shadow_profile_block 保持一致:
    profile_text 截断300字 + 规则前3条 human_text + 偏好市场 + 典型持仓中位/P75。
    """
    if not profile_json or not isinstance(profile_json, dict):
        return ""
    parts: list[str] = []

    profile_text = (profile_json.get("profile_text") or "").strip()
    if profile_text:
        if len(profile_text) > _SHADOW_PROFILE_TEXT_MAX:
            profile_text = profile_text[:_SHADOW_PROFILE_TEXT_MAX] + "…"
        parts.append(f"画像: {profile_text}")

    rules = profile_json.get("rules") or []
    if rules:
        rule_lines = []
        for rule in rules[:_SHADOW_PROFILE_RULES_MAX]:
            if isinstance(rule, dict) and rule.get("human_text"):
                rule_lines.append(f"- {rule['human_text']}")
        if rule_lines:
            parts.append("交易规则:\n" + "\n".join(rule_lines))

    preferred_markets = profile_json.get("preferred_markets") or []
    if preferred_markets:
        parts.append("偏好市场: " + ", ".join(str(m) for m in preferred_markets))

    holding_days = profile_json.get("typical_holding_days")
    if holding_days:
        if isinstance(holding_days, (list, tuple)) and len(holding_days) == 2:
            parts.append(
                f"典型持仓天数: 中位 {holding_days[0]} 天 / P75 {holding_days[1]} 天"
            )
        else:
            parts.append(f"典型持仓天数: {holding_days} 天")

    if not parts:
        return ""
    return "以下是用户交易风格画像(AI 参考, 用于给出更贴合的建议):\n" + "\n".join(parts)


def get_model_for_scene(db, scene: str, user=None):
    """按场景解析应使用的模型(统一 LLM 配置中心入口, 2026-08-15 加用户级授权)。

    解析优先级(有 user 时):
      ③ demo/guest 用户(username=="demo" 或 role=="guest"): 零授权, 直接 None;
      ① 用户 BYOK: 查 user_ai_services(user_id=user.id), models_json 里 scene
         匹配或 is_default 的模型 → 返回 dict {"name","model","base_url",
         "api_key","is_default"};
      ② 平台授权: users.permissions.model_access
         {"mode": "inherit"|"granted"|"deny_all", "model_ids": [AIModel.id...]}:
           - deny_all → None
           - granted: 场景绑定模型在 model_ids 内 → 用它;
             否则从 model_ids 挑(is_default 优先, id 升序兜底);
             model_ids 为空 = 显式全禁 → None
           - inherit → 走全局解析逻辑
    无 user(系统调用): 原全局解析逻辑不变(场景绑定 → 默认模型 → 模型池第一个)。

    Returns:
        dict(BYOK: {"name","model","base_url","api_key","is_default"})
        | AIModel(平台模型) | None
    """
    # ③ demo/guest 零授权(最先拦截, 即使配置了 BYOK/授权)
    if user is not None:
        username = getattr(user, "username", None)
        role = getattr(user, "role", None)
        if username == "demo" or role == "guest":
            return None

    # 用户显式选择(2026-10-25): 只能落在**已授权**范围内, 与下面 granted 分支同一口径。
    # 放在 deny_all 之后、BYOK 之前 —— 用户当面选了模型, 就该按他选的来;
    # 但选不了自己没权限的模型(校验见 _resolve_user_pref)。
    if user is not None:
        pref = _resolve_user_pref(db, user, scene)
        if pref is not None:
            return pref

    # ① 用户 BYOK(自有服务优先于平台模型)
    if user is not None:
        byok = _resolve_user_byok(db, user, scene)
        if byok is not None:
            return byok

        # ② 平台授权校验
        model_access = _get_model_access(user)
        if model_access is not None:
            mode = model_access.get("mode", "inherit")
            if mode == "deny_all":
                return None
            if mode == "granted":
                model_ids = set(model_access.get("model_ids") or [])
                if not model_ids:
                    return None  # granted 空列表 = 显式全禁
                # 场景绑定模型在授权列表内 → 优先用它(保持平台场景编排)
                model = _resolve_global_model(db, scene)
                if model is not None and model.id in model_ids:
                    return model
                # 否则从授权列表挑: is_default 优先, 其余按 id 升序
                # (owner 授权了模型, 用户就一定能用其中之一, 不再因场景
                #  绑定不在列表而全禁 —— 2026-08-16 修复)
                from src.db.models import AIModel

                granted = (
                    db.query(AIModel)
                    .filter(AIModel.id.in_(model_ids))
                    .order_by(AIModel.is_default.desc(), AIModel.id.asc())
                    .all()
                )
                return granted[0] if granted else None
            # mode == "inherit": 继承平台默认, 落到全局解析(不校验)

    # 无 user(系统调用) / inherit: 原全局解析逻辑
    return _resolve_global_model(db, scene)


def _resolve_global_model(db, scene: str):
    """原全局解析逻辑: 场景绑定 → 场景默认模型名 → 默认模型(is_default) → 模型池第一个。"""
    from src.db.models import AISceneBinding, AIModel

    # 1. 场景显式绑定
    binding = (
        db.query(AISceneBinding)
        .filter(AISceneBinding.scene == scene)
        .first()
    )
    if binding and binding.model_id is not None:
        model = db.query(AIModel).filter(AIModel.id == binding.model_id).first()
        if model:
            return model
        logger.warning(
            f"场景 {scene} 绑定的模型(id={binding.model_id})已不存在, 回落默认模型"
        )

    # 1.5 场景默认模型名(未显式绑定时按名回落; 见 SCENE_DEFAULT_MODEL_NAMES)
    default_name = SCENE_DEFAULT_MODEL_NAMES.get(scene)
    if default_name:
        named = (
            db.query(AIModel)
            .filter(AIModel.model == default_name)
            .order_by(AIModel.id)
            .first()
        )
        if named:
            return named
        logger.debug(f"场景 {scene} 默认模型 '{default_name}' 不在模型池, 回落全局默认")

    # 2. 默认模型
    default = (
        db.query(AIModel)
        .filter(AIModel.is_default == True)  # noqa: E712
        .order_by(AIModel.id)
        .first()
    )
    if default:
        return default

    # 3. 模型池第一个(兜底)
    return db.query(AIModel).order_by(AIModel.id).first()


def _get_model_access(user):
    """从 users.permissions 提取 model_access 配置(dict 或 None)。

    约定结构: {"mode": "inherit"|"granted"|"deny_all", "model_ids": [全局AIModel.id...]}
    permissions 兼容旧 list 形态(权限点字符串数组, 无 model_access)。
    """
    if user is None:
        return None
    perms = getattr(user, "permissions", None)
    if isinstance(perms, dict):
        ma = perms.get("model_access")
        if isinstance(ma, dict):
            return ma
    return None


def _resolve_user_byok(db, user, scene: str) -> dict | None:
    """用户 BYOK 解析: user_ai_services 里 scene 匹配或 is_default 的模型。

    Returns:
        {"name", "model", "base_url", "api_key", "is_default"} | None
    """
    if db is None or user is None:
        return None
    user_id = getattr(user, "id", None)
    if not user_id:
        return None
    try:
        from src.db.models import UserAIService

        services = (
            db.query(UserAIService)
            .filter(UserAIService.user_id == user_id)
            .all()
        )
    except Exception as e:
        logger.debug(f"BYOK 查询失败 user={getattr(user, 'username', '?')}: {type(e).__name__}")
        return None
    if not services:
        return None

    for svc in services:
        try:
            raw = svc.models_json
            if isinstance(raw, str):
                models_json = json.loads(raw) if raw.strip() else []
            elif isinstance(raw, (list, tuple)):
                models_json = raw
            else:
                models_json = []
        except Exception:
            models_json = []
        if not isinstance(models_json, list):
            continue

        matched = None
        default_m = None
        for m in models_json:
            if not isinstance(m, dict):
                continue
            if m.get("scene") == scene:
                matched = m
                break
            if m.get("is_default") and default_m is None:
                default_m = m
        m = matched or default_m
        if not m:
            continue
        return {
            "name": (m.get("name") or svc.name or "").strip(),
            "model": (m.get("model") or "").strip(),
            "base_url": (svc.base_url or "").strip(),
            "api_key": svc.api_key or "",
            "is_default": bool(m.get("is_default", False)),
        }
    return None


# ── D3 AI 合规护栏 (2026-09-10, OpenTerminal 借鉴 D3) ─────────────────────────
# 面向用户的 LLM 提示词统一附加(chat 系统提示词 2026-08-14 已单独含同类声明;
# 报告/PDF 输出另有确定性页脚兜底, 三重防线: 提示词 → 组装入口 → 输出物)。
COMPLIANCE_CLAUSE = (
    "\n\n【合规护栏】不提供个性化投资建议: 只做数据研究与公开信息梳理, "
    '不承诺收益、不保证盈利; 涉及买卖倾向或预测结论时, 必须注明"仅供参考, 不构成投资建议"。'
)


def with_compliance(system_prompt: str) -> str:
    """给 system prompt 追加合规护栏(幂等: 已含"不构成投资建议"不重复追加; 空值原样返回)。"""
    if not system_prompt or "不构成投资建议" in system_prompt:
        return system_prompt
    return system_prompt + COMPLIANCE_CLAUSE


def build_system_prompt(db, scene: str, base_prompt: str, user) -> str:
    """组装最终 system prompt(统一 LLM 配置中心入口)。

    - 先接合规护栏(D3: 场景 Agent 提示词全覆盖);
    - 若 user.shadow_profile_json 非空(用户上传过交割单), 追加用户交易风格画像段;
    - 无画像(或 user 为 None)时返回 base_prompt + 合规护栏, 完全向后兼容。
    """
    base_prompt = with_compliance(base_prompt)
    if not base_prompt:
        return base_prompt

    profile_json = getattr(user, "shadow_profile_json", None) if user is not None else None
    if not profile_json:
        return base_prompt

    block = _build_shadow_profile_block(profile_json)

    out = base_prompt
    if block:
        logger.debug(f"场景 {scene}: 已注入用户交易风格画像")
        out = out + "\n\n--- 用户交易风格画像 ---\n" + block

    # 2026-10-22 交易模式画像: 从真实回合数推导「长项/短板 + 样本量」, 与上面的交割单统计互补。
    # 只在用户传过交割单时注入(没有数据时注入一句"样本不足"只是噪声)。
    # block() 自带熔断: 读库失败返回空串, 绝不拖垮对话。
    if user is not None:
        try:
            from src.core.trader_playbook import block as _tp_block

            _tp = _tp_block(db, getattr(user, "id", None))
        except Exception:  # noqa: BLE001 —— 旁路增强, 失败即跳过
            logger.debug("交易模式画像注入失败(已忽略)", exc_info=True)
            _tp = ""
        if _tp:
            out = out + "\n\n--- 交易模式画像（证据） ---\n" + _tp

    return out

def _resolve_user_pref(db, user, scene: str):
    """用户的场景显式选择(user_ai_prefs) → AIModel | None。

    两道关:
      1. 该模型行必须存在(可能已被删);
      2. 必须在该用户**已授权**范围内 —— deny_all 一律 None; granted 只认 model_ids;
         inherit 视为全池可用(与全局解析一致)。
    任何异常都回落 None(偏好读不出来 = 跟随场景绑定), 绝不让整轮对话挂掉。
    """
    from src.db.models import AIModel
    from src.core.copilot_model_prefs import get_pref

    access = _get_model_access(user) or {}
    mode = str(access.get("mode") or "inherit")
    if mode == "deny_all":
        return None

    try:
        model_id = get_pref(db, getattr(user, "id", None), scene)
    except Exception:  # noqa: BLE001
        logger.debug("解析用户模型偏好失败: scene=%s", scene, exc_info=True)
        return None
    if model_id is None:
        return None

    model = db.query(AIModel).filter(AIModel.id == model_id).first()
    if model is None:
        logger.warning("用户偏好的模型 id=%s 已不存在, 回落场景绑定", model_id)
        return None

    if mode == "granted":
        granted = {int(i) for i in (access.get("model_ids") or []) if str(i).isdigit()}
        if model.id not in granted:
            logger.warning(
                "用户偏好模型 id=%s 不在授权列表内, 已忽略(防越权)", model.id
            )
            return None
    return model


def resolve_scene_model_with_source(db, scene: str, user=None) -> dict | None:
    """带**来源**的场景模型解析(模型选择器用)。

    返回 {"source": "pref|byok|scene|none", "model_id", "model", "service"}。
    `source` 必须如实: 前端显示"跟随场景绑定"时, 实际生效的就不能是偏好模型。
    解析不出来返回 None(由调用方决定如何降级显示)。
    """
    from src.db.models import AIModel, AIService

    username = getattr(user, "username", None) if user is not None else None
    role = getattr(user, "role", None) if user is not None else None
    if user is not None and (username == "demo" or role == "guest"):
        return {"source": "none", "model_id": None, "model": None, "service": None}

    def _wrap(model, source: str) -> dict:
        svc = None
        if getattr(model, "service_id", None):
            row = db.query(AIService).filter(AIService.id == model.service_id).first()
            svc = getattr(row, "name", None) if row is not None else None
        return {
            "source": source,
            "model_id": getattr(model, "id", None),
            "model": getattr(model, "model", None),
            "service": svc,
        }

    if user is not None:
        pref = _resolve_user_pref(db, user, scene)
        if pref is not None:
            return _wrap(pref, "pref")
        byok = _resolve_user_byok(db, user, scene)
        if isinstance(byok, dict) and byok.get("model"):
            return {
                "source": "byok",
                "model_id": None,
                "model": byok.get("model"),
                "service": byok.get("name"),
            }

    model = get_model_for_scene(db, scene, user=user)
    if model is None:
        return {"source": "none", "model_id": None, "model": None, "service": None}
    if isinstance(model, dict):
        return {
            "source": "byok",
            "model_id": None,
            "model": model.get("model"),
            "service": model.get("name"),
        }
    return _wrap(model, "scene")
