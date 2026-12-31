"""确定性管线（2026-10-21）。

问题：配方的 `tools` 原来只是"允许用哪些"，**用哪几个、按什么顺序**仍由模型决定。
实测同一问题三次：全景诊断 5/7/5 个工具、撤单 2/3/0 个 —— Jaccard 0.57。

做法：`pipeline: true` 的配方命中后，harness 自己按 `tools` 顺序调用（限时、失败可跳），
把结果拼成证据块，再让模型**一次**写成固定段落。模型不碰工具选择，Jaccard 必为 1.0。

并发（2026-10-21 第二批）：原来 `for tool in recipe.tools` 完全串行，deep_diagnosis 10 个工具、
left_diagnosis 12 个工具，单工具 1~2.5s，一轮 15~30s，占 41s p50 的大头。现在改成**单标的内有界并发**
（`PIPELINE_CONCURRENCY`，默认 3）：输出顺序、失败语义、trace 记录与串行时完全一致，只是墙钟时间落到
"ceil(M/P) × 单工具耗时"。

两条例外：
1. **标的一间仍串行**——多标的 × 多工具全打出去会成倍放大下游压力，收益也远不如单标的内部并发。
2. **只有"重型工具"走串行 lane**（见 `_HEAVY_MARKERS`）：全市场扫描 / 刷新类方法会压垮客户端
   （历史事故：连打 30 次 `TdxW.exe` 消失）。轻量读 RPC 不必串行 —— `tdx-gateway` 自身有并发闸门=1
   + single-flight + 缓存，实测并发 6 个 `pricevol` 合计 0.02s 全 ok、6 个 `relation` 0.21s 全 ok。

失败语义：无有效数据时明确报告缺口，不允许用拒绝回执生成结论。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time as _time
from collections.abc import Iterator
from dataclasses import dataclass, field

from src.core.evidence_pack import CURRENT_REFUSAL
from src.core.tool_outcome import GAP_LABELS, ToolOutcome, classify, tool_text
from src.harness.answer_checks import audit_answer, comparison_gap, gap_note

logger = logging.getLogger(__name__)

PER_TOOL_TIMEOUT = 60.0

# 单标的内部工具并发度。3 是实测折中：再高对腾讯/本地缓存的边际收益很小，反而拉高尾延迟。
# env 可覆盖（`PIPELINE_CONCURRENCY=1` 即退回串行，出事时当总开关用）。
PIPELINE_CONCURRENCY = 3

# 只有重型工具才串行：全市场扫描 / 批量刷新 / 大范围检索。
# 轻量读 RPC（get_thsdk_* 的单票读、get_auction_data 快照）可以并发 —— 网关已做并发闸门 + 缓存，
# 2026-10-22 实测：6 并发 pricevol 合计 0.02s、6 并发 relation 合计 0.21s，客户端存活。
_HEAVY_MARKERS = ("scan_", "bulk_", "refresh_", "all_market", "formula_scan",
                  "get_market_anomalies", "get_wencai_enhanced")
# 证据裁剪：6 个工具原文能到 2 万字，喂给模型只会让它更慢（实测某次 141s 里工具只占 8.6s，
# 其余全在生成）。保留数字与结论行，砍掉长列表尾部。
PER_TOOL_CHARS = 2500
TOTAL_EVIDENCE_CHARS = 12000
MAX_SYMBOLS = 2

# 会话上下文字符上限：画像/记忆/持仓/视图全塞进结论 prompt 会挤掉证据本身。
MAX_CONTEXT_CHARS = 8000

# 记录类工具（`fallback=False`，当前只有 note_new_dimension）：只写库、不取数、不返回证据。
# 它们出现在配方 `tools` 里只表示"允许模型在写结论时调用"，**绝不能在取数阶段盲调** ——
# 取数阶段只给 `{"symbol": sym}`，而这类工具要 dimension/reason，于是必然参数校验失败；
# 更糟的是 trace 里会多出一条假的工具调用（v0.43.2 真机第 11 步 `note_new_dimension({"symbol": "600111"})`
# 就是管线留下的，不是模型调的，模型那时连工具都没拿到）。注册表不可用时用它兜底。
_POST_TOOL_FALLBACK = frozenset({"note_new_dimension"})

# 记录类工具已经调用、但模型还没写正文时，补一次"无工具"生成用的追问。
_RECORDED_MSG = {
    "role": "user",
    "content": "（记录类工具已执行完毕，不要再调用任何工具，请现在直接按段落输出结论正文。）",
}

# chat 层 inject_recipe 拼进 system 的片段起点：管线自带 prompt_fragment，不要重复喂。
_RECIPE_BLOCK_MARK = "--- 本轮由用户指定的内置智能体"


def _ms(t0: float) -> int:
    return int((_time.perf_counter() - t0) * 1000)


def _record(trace, tool: str, symbol: str, *, ok: bool, ms: int,
            error: str | None = None, result: str | None = None,
            args: dict | None = None) -> None:
    """管线里的工具调用也要进轨迹：否则治理页看不到，Jaccard 也没法从库里量。"""
    if trace is None:
        return
    try:
        trace.step(tool, {"symbol": symbol, **(args or {})}, ok=ok, error=error,
                   result=result, elapsed_ms=ms)
    except Exception:  # noqa: BLE001 - 轨迹是旁路
        pass


def post_tool_names() -> frozenset[str]:
    """记录类工具名（`fallback=False`）：只写库、不取数，不能进取数 lane。

    从注册表实时取，避免这里和 registry 各写一份名单漂移；注册表不可用（单测隔离、
    循环导入早期）时退回已知名单，宁可少跑一个取数工具，也不许盲调记录类工具。
    """
    try:
        from src.agents.chat.registry import no_fallback_tool_names

        return frozenset(no_fallback_tool_names())
    except Exception:  # noqa: BLE001 - 注册表拿不到就用兜底名单
        logger.warning("注册表不可用，记录类工具按兜底名单处理: %s", sorted(_POST_TOOL_FALLBACK))
        return _POST_TOOL_FALLBACK


def _split_pipeline_tools(tools) -> tuple[list[str], list[str]]:
    """把配方工具分两段：`data_tools`（取数，按序跑）/ `post_tools`（记录，写结论时才给模型）。

    配方里的 `tools` 一直是"允许用哪些"，不是"全都由系统跑"。取数阶段只能跑取数工具：
    记录类工具的参数是 dimension/reason，用 `{"symbol": sym}` 调必然失败并污染轨迹。
    """
    post_names = post_tool_names()
    data_tools: list[str] = []
    post_tools: list[str] = []
    for tool in tools or ():
        name = str(tool)
        (post_tools if name in post_names else data_tools).append(name)
    return data_tools, post_tools


def _post_schemas(post_tools) -> list[dict]:
    """记录类工具的 schema（写结论时挂给模型），拿不到就当没有 —— 不许因此炸掉作答。"""
    if not post_tools:
        return []
    try:
        from src.agents.chat.registry import chat_tool_schemas
        from src.harness.recipes import filter_schemas

        return filter_schemas(chat_tool_schemas(), frozenset(post_tools))
    except Exception:  # noqa: BLE001 - schema 是增强, 缺了只能按无工具写结论
        logger.warning("记录类工具 schema 不可用，本轮按无工具写结论: %s", sorted(post_tools))
        return []


def _tc_parts(tc) -> tuple[str, dict]:
    """从 tool_call（对象或 dict）里取 (name, args)；字段缺失一律当空，绝不抛。"""
    fn = getattr(tc, "function", None)
    if fn is None and isinstance(tc, dict):
        fn = tc.get("function")
    name = getattr(fn, "name", None)
    if name is None and isinstance(fn, dict):
        name = fn.get("name")
    raw = getattr(fn, "arguments", None)
    if raw is None and isinstance(fn, dict):
        raw = fn.get("arguments")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except (TypeError, ValueError):
            raw = {}
    return str(name or ""), dict(raw or {}) if isinstance(raw, dict) else {}


async def _run_post_calls(final, post_tools, executor, trace=None, symbol: str = "") -> bool:
    """执行结论轮里模型对记录类工具的调用，返回"是否真的调过"。

    只执行 `post_tools` 里的名字：取数工具在管线模式已由 `_run_symbol` 跑过，
    模型再点一次没有意义（那边没有证据可加，还可能是幻觉出来的工具名）。
    这类工具只写库不返回证据，所以放在结论生成之后执行不会影响正文。
    """
    called = False
    for tc in list(getattr(final, "tool_calls", None) or []):
        name, args = _tc_parts(tc)
        if name not in post_tools:
            continue
        called = True
        t0 = _time.perf_counter()
        try:
            out = await executor(name, args)
        except Exception as exc:  # noqa: BLE001 - 记录是旁路, 失败不许影响作答
            _record(trace, name, symbol, ok=False, error=type(exc).__name__, ms=_ms(t0), args=args)
            continue
        _record(trace, name, symbol, ok=True, ms=_ms(t0), result=str(out or ""), args=args)
    return called


def session_context(messages, base_prompt: str = "") -> str:
    """从 chat 层构建的 messages 里抽出"会话上下文"（画像/记忆/持仓/视图）。

    chat 层把这些块都拼在 `SYSTEM_PROMPT` 之后（`--- 当前数据 ---`、`--- 用户页面快照 ---`、
    `【当前视图】` …）。管线模式原来整段丢掉，模型于是拿着同一份证据、却不知道面对的是谁、
    在哪个页面、持什么仓 —— 结论口吻与实际持仓脱节。
    `base_prompt` 传人设原文时先把它剥掉：人设是通用指令，"必须优先调用 get_stock_dossier"
    这类要求与管线模式（工具由系统调）直接冲突。传了却一条都对不上 → 返回空串，
    宁可没有上下文，也不要把人设当上下文喂回去。
    """
    if not isinstance(messages, (list, tuple)):
        return ""
    base = (base_prompt or "").strip()
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "system":
            continue
        text = m.get("content")
        if not isinstance(text, str) or not text.strip():
            continue
        if base:
            if base not in text:
                continue  # 不是那条拼了人设的 system（例如另一段人设笔记），跳过
            text = text.split(base, 1)[1]
        text = text.split(_RECIPE_BLOCK_MARK, 1)[0].strip()
        if text:
            return text[:MAX_CONTEXT_CHARS]
    return ""

def propose_levels(recipe, runs, db, user, market: str = "CN", trace=None,
                   view_state: dict | None = None) -> None:
    """把情景矩阵算出的关键位提议成**待确认**的 K 线标注(2026-10-22, G4 结论上图)。

    为什么放在这里：情景矩阵已经把支撑/阻力算得很准，但结论只活在聊天里 —— 用户看到
    「阻力 35.8」还得自己回图上画。P1 的 `actions.propose_scenario_annotations` 是那条线的
    落点，但需要 db/user，只有 chat 层有；管线收尾时补这一次调用，调用方不用多写代码。

    三条纪律：只提议（不落 KlineAnnotation，用户点确认才画）；无 db/user 静默跳过；
    任何异常只记日志 —— 提议是旁路，绝不能因为它把已经生成的回答搞挂。

    标的类型（2026-10-28 P2 类型链）：`000001` 既是上证指数也是平安银行，提议必须带上
    **当前视图的类型**，否则这条 pending 要么落成错的类型、要么根本没法确认。类型来源：
      1. 页面视图（`view_state["instrument"]`）且它的 symbol 与本次提议的标的**同一个**
         —— 这是"用户正在看哪张图"的唯一一手信息；
      2. 视图没给/标的不同 → 交给 `propose_scenario_annotations` 用仅凭代码可证的推导
         （600519 → stock）；000xxx 推导不出就不提议（不猜）。
    """
    if db is None or user is None:
        return
    try:
        from src.harness.actions import propose_scenario_annotations
    except Exception:  # noqa: BLE001 - 没有动作模块就当没有这项增强
        return
    run_id = getattr(trace, "run_id", None) if trace is not None else None
    for pr in runs or ():
        names = [t for t, _ in (pr.outputs or ())]
        if "get_scenario_matrix" not in names:
            continue
        try:
            propose_scenario_annotations(
                db, user_id=getattr(user, "id", None), symbol=pr.symbol,
                market=market, instrument=_view_instrument_for(pr.symbol, view_state),
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001 - 提议失败不影响作答
            logger.info("关键位提议失败(忽略): %s", type(exc).__name__)


def _view_instrument_for(symbol: str, view_state: dict | None) -> str | None:
    """视图报上来的标的类型 —— **只在视图标的与本次提议标的是同一个时**才采信。

    为什么不无条件采信：视图说的是"用户屏幕上的那张图"，而提议的标的来自问题解析
    （可能被 @提及/会话绑定换过）。拿 A 标的的类型去标 B 标的 = 凭空造类型。
    """
    if not isinstance(view_state, dict):
        return None
    view_symbol = str(view_state.get("symbol") or "").strip().upper()
    if not view_symbol or view_symbol != str(symbol or "").strip().upper():
        return None
    raw = str(view_state.get("instrument") or "").strip().lower()
    return raw if raw in ("stock", "index") else None


_CODE_RE = re.compile(r"(?<!\d)((?:00|30|60|68|83|87|43)\d{4})(?!\d)")


@dataclass
class PipelineRun:
    symbol: str = ""
    outputs: list[tuple[str, str]] = field(default_factory=list)
    ok: int = 0
    failed: int = 0
    skipped: list[str] = field(default_factory=list)
    outcomes: dict[str, ToolOutcome] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return self.ok > 0


def _names_to_codes(text: str) -> list[str]:
    """没有 6 位代码时，用 TQ 名称检索兜底（"全景诊断 三花智控" 这种只写名字的提问）。"""
    try:
        from src.core.symbol_guard import resolve_mentions

        info = resolve_mentions(text or "")
        return [code.split(".")[0] for _, code, _ in (info.get("resolved") or [])]
    except Exception:  # noqa: BLE001 - 解析失败就当解析不出来
        return []


def symbols_of(text: str, bound: str | None = None, *, allow_names: bool = False) -> list[str]:
    """从问句里取标的：显式代码优先，其次会话锁定；最多 2 只（多只就各跑一遍）。"""
    codes = []
    for m in _CODE_RE.finditer(text or ""):
        c = m.group(1)
        if c not in codes:
            codes.append(c)
    if codes:
        return codes[:MAX_SYMBOLS]
    if bound:
        return [bound]
    if allow_names:
        return _names_to_codes(text)[:MAX_SYMBOLS]
    return []


def _concurrency() -> int:
    """当前并发度：env 优先（运维可热调），非法值退回常量，最小 1（=串行）。"""
    raw = os.getenv("PIPELINE_CONCURRENCY")
    if raw is None or str(raw).strip() == "":
        return max(1, int(PIPELINE_CONCURRENCY))
    try:
        return max(1, int(str(raw).strip()))
    except (TypeError, ValueError):
        logger.warning("PIPELINE_CONCURRENCY=%r 非法，退回 %s", raw, PIPELINE_CONCURRENCY)
        return max(1, int(PIPELINE_CONCURRENCY))


def _is_heavy_tool(name) -> bool:
    """重型工具判定：命中 `_HEAVY_MARKERS` 才串行，其余（含轻量 TQ 读）正常并发。"""
    n = str(name or "")
    return any(m in n for m in _HEAVY_MARKERS)


async def _call_tool(tool: str, sym: str, executor, market: str) -> tuple[bool, str | None, str | None, int]:
    """跑一个工具，**绝不抛**：返回 (ok, text, error, 耗时ms)。

    失败三态与串行版逐字一致：超时 / 异常 / 空文本。任何单个工具炸了都不能影响别的工具，
    所以异常在这里就地吃掉，由调用方按顺序记成 failed。
    """
    t0 = _time.perf_counter()
    try:
        out = await asyncio.wait_for(
            executor(tool, {"symbol": sym, "market": market}),
            timeout=PER_TOOL_TIMEOUT,
        )
    except asyncio.TimeoutError:
        return False, None, "timeout", _ms(t0)
    except Exception as exc:  # noqa: BLE001 - 单个工具炸了不该毁整条管线
        return False, None, type(exc).__name__, _ms(t0)
    text = tool_text(out)
    if not text:
        return False, None, "empty", _ms(t0)
    result = classify(text)
    if result.status != "ok":
        return False, result.as_of, result.status, _ms(t0)
    return True, text, None, _ms(t0)


def _plan(recipe, count: int) -> tuple[list[str], list[str]]:
    """在发请求前分配等量额度。余数不足一轮时留空，不因提问顺序偏向第一只。"""
    tools = _split_pipeline_tools(recipe.tools)[0]
    if count > 1:
        core = [name for name in getattr(recipe, "comparison_core", ()) if name in tools]
        tools = list(dict.fromkeys([*core, *tools]))
    budget = max(0, int(getattr(recipe, "max_tool_calls", len(tools) * count)))
    limit = budget // max(count, 1)
    return tools[:limit], tools[limit:]


def _schedule(recipe, runs: list[PipelineRun], plan: tuple[list[str], list[str]]) -> Iterator[
    tuple[PipelineRun, tuple[list[str], list[str]]]
]:
    """按阶段覆盖所有标的的核心维度，再补充其他信息。一次只执行一只股票。"""
    selected, skipped = plan
    core = set(getattr(recipe, "comparison_core", ()) or ())
    split = sum(tool in core for tool in selected)
    if len(runs) > 1 and 0 < split < len(selected):
        for run in runs:
            yield run, (selected[:split], [])
        selected = selected[split:]
    for run in runs:
        yield run, (selected, skipped)


async def _run_symbol(recipe, sym: str, executor, market: str, trace=None, on_start=None, on_finish=None,
                      *, plan=None, run: PipelineRun | None = None) -> tuple[PipelineRun, list[str]]:
    """单个标的：内部有界并发取数，返回 (PipelineRun, errors)。

    - 普通工具占 `PIPELINE_CONCURRENCY` 个信号量槽；
    - TQ 类工具先拿串行锁再拿槽（锁在外层：只有一个 TQ 在跑，不会占满槽位干等）；
    - 结果按 `recipe.tools` 下标回填，**输出顺序 == 配方顺序**，与谁先跑完无关；
    - 记录类工具（`fallback=False`）**不进取数 lane**：它们的参数是 dimension/reason，
      用 `{"symbol": sym}` 调必然失败，还会在轨迹里留一条假的工具调用；
    - `extra` 给同族工具补充入参（如事实源工具要的 `days`），取数工具默认只要 symbol/market。
    """
    tools, skipped = plan if plan is not None else _plan(recipe, 1)
    slots: list[tuple[bool, str | None, str | None, int] | None] = [None] * len(tools)
    sem = asyncio.Semaphore(_concurrency())
    tq_lock = asyncio.Lock()

    async def _go(idx: int, tool: str) -> None:
        if on_start is not None:
            try:
                on_start(tool)  # 进度旁路，报不出去也不影响取数
            except Exception:  # noqa: BLE001
                pass
        try:
            slots[idx] = await _call_tool(tool, sym, executor, market)
        finally:
            if on_finish is not None:
                try:
                    on_finish(tool)
                except Exception:  # noqa: BLE001 - 进度旁路
                    pass

    async def _one(idx: int, tool: str) -> None:
        try:
            if _is_heavy_tool(tool):
                async with tq_lock:      # 重型方法（全市场扫描/刷新）：一次只放一个进去
                    async with sem:      # 再占并发槽，保证总峰值不超 PIPELINE_CONCURRENCY
                        await _go(idx, tool)
            else:
                async with sem:
                    await _go(idx, tool)
        except Exception as exc:  # noqa: BLE001 - 兜底：调度层出问题也只算这一个失败
            slots[idx] = (False, None, type(exc).__name__, 0)

    # return_exceptions=True：一个任务炸了不影响 gather 里的其它任务
    await asyncio.gather(*(_one(i, t) for i, t in enumerate(tools)), return_exceptions=True)

    pr = run if run is not None else PipelineRun(symbol=sym)
    errors: list[str] = []
    # 统一在这里按配方顺序结算 + 记轨迹：账目（ok/failed/errors/trace）与串行版逐项一致
    for idx, tool in enumerate(tools):
        ok, text, err, ms = slots[idx] or (False, None, "unknown", 0)
        if ok and text is not None:
            pr.outcomes[tool] = classify(text)
            pr.outputs.append((tool, text))
            pr.ok += 1
            _record(trace, tool, sym, ok=True, ms=ms, result=text)
            continue
        pr.failed += 1
        status = "no_data" if err == "empty" else err if err in GAP_LABELS else "failed"
        pr.outcomes[tool] = ToolOutcome(status, text or "")
        if err != "empty":  # 空文本照串行版：算失败但不进 errors 明细
            errors.append(f"{tool}:{err}")
        _record(trace, tool, sym, ok=False, error=err, ms=ms)
    pr.skipped.extend(skipped)
    for tool in skipped:
        pr.outcomes[tool] = ToolOutcome("budget_exhausted")
    return pr, errors


async def run(recipe, symbols: list[str], executor, db=None, user=None,
              market: str = "CN", trace=None) -> tuple[list[PipelineRun], list[str]]:
    """按配方跑工具。executor(name, args) -> str（由 chat 层注入，避免反向依赖）。

    单标的内并发（PIPELINE_CONCURRENCY），标的之间仍串行。

    整个 run 期间开一个取数缓存作用域（2026-10-23）：同一轮里多个工具取同一只票的日线
    只查一次 PG。作用域只覆盖本轮，`finally` 必关 —— 下一轮必须看到新 K 线。
    """
    from src.harness.bar_cache import begin_bar_scope, end_bar_scope

    results = [PipelineRun(symbol=sym) for sym in symbols]
    errors: list[str] = []
    token = begin_bar_scope()
    try:
        plan = _plan(recipe, len(symbols))
        for pr, batch in _schedule(recipe, results, plan):
            _, errs = await _run_symbol(recipe, pr.symbol, executor, market, trace=trace, plan=batch, run=pr)
            errors.extend(errs)
    finally:
        end_bar_scope(token)
    return results, errors


async def run_stream(recipe, symbols: list[str], executor, market: str = "CN",
                     trace=None):
    """流式版取数：边跑边报进度（模型首字要 20s+，中间不能一片空白）。

    产出 ("stage", 文案) 若干，最后 ("runs", (results, errors))。
    取数本身复用 `_run_symbol`（同一套并发/串行语义），进度用队列旁路：工具真开跑时投一条，
    主协程边等边 yield，不会因为并发而漏报或乱报数量。

    取数缓存作用域覆盖整个生成器生命周期（2026-10-23）：`begin` 在首次 resume、
    `end` 在 `finally`。调用方提前 `aclose()` 时也会复位，不会把作用域漏给下一轮。
    """
    from src.harness.bar_cache import begin_bar_scope, end_bar_scope

    token = begin_bar_scope()
    try:
        results = [PipelineRun(symbol=sym) for sym in symbols]
        errors: list[str] = []
        plan = _plan(recipe, len(symbols))
        total = len(symbols) * len(plan[0])
        done = 0
        for pr, batch in _schedule(recipe, results, plan):
            q: asyncio.Queue = asyncio.Queue()
            task = asyncio.create_task(
                _run_symbol(
                    recipe, pr.symbol, executor, market, trace=trace, plan=batch, run=pr,
                    on_start=lambda tool: q.put_nowait(("start", tool)),
                    # 多标的同工具可能仍在执行，不能以单次返回代表整个维度完成。
                    on_finish=(lambda tool: q.put_nowait(("returned", tool)))
                    if len(symbols) == 1 else None,
                )
            )
            task.add_done_callback(lambda _t, _q=q: _q.put_nowait(None))  # 结束哨兵
            try:
                while True:
                    event = await q.get()
                    if event is None:
                        break
                    kind, tool = event
                    if kind == "start":
                        done += 1
                        yield "stage", f"正在取数 {done}/{total}：{tool}"
                    else:
                        # 返回只表示调用结束，非空结果也可能是错误文本。
                        yield "stage", f"查询已返回：{tool}"
            finally:
                if not task.done():  # 调用方提前关闭生成器：别把后台取数漏在运行里
                    task.cancel()
                    # ⚠️ cancel() 只是"请求取消", 不 await 的话任务可能悬挂,
                    #    紧接着的 task.result() 会抛 CancelledError。
                    #    必须 await 让取消真正完成。
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        # 取消导致的异常是预期内的, 吞掉;
                        # 但 task.result() 之后仍要能安全取到(可能抛 CancelledError)。
                        pass
            if task.cancelled():
                # 生成器被调用方提前关闭 → 这一轮取数作废, 不再结算。
                return
            _, errs = task.result()
            errors.extend(errs)
        yield "runs", (results, errors)
    finally:
        end_bar_scope(token)


def _clip_evidence(text: str, limit: int) -> str:
    body = text[:limit]
    if len(text) > limit:
        # 不保留半截小数、千分位或复合量词，避免把 12.345 裁成 12.34、万亿裁成万。
        if re.match(r"\d|[.,]\d|[ \t]*[万亿手股元倍%％个百分点]", text[limit:]):
            body = re.sub(r"[+\-＋－−\d.,]+[ \t]*(?:万亿?|亿|个(?:百(?:分)?)?)?$", "", body)
        body += "\n…（后略）"
    return body


def _visible(runs: list[PipelineRun]) -> dict[str, list[tuple[str, str]]]:
    """按标的均分字符预算。短输出节余优先让给同一标的较长证据。"""
    result = {}
    for run in runs:
        left = TOTAL_EVIDENCE_CHARS // max(1, len(runs))
        visible = []
        for idx, (tool, text) in enumerate(run.outputs):
            limit = min(PER_TOOL_CHARS, left // (len(run.outputs) - idx))
            body = _clip_evidence(text, limit)
            left -= min(len(text), limit)
            visible.append((tool, body))
        result[run.symbol] = visible
    return result


def _check(text: str, question: str, runs: list[PipelineRun], pack: dict | None) -> str:
    return audit_answer(text, question, _visible(runs), pack=pack, prefix=gap_note(runs))


def compose_prompt(recipe, runs: list[PipelineRun], question: str,
                   context: str = "", post_tools=(),
                   fact_pack: dict | None = None) -> tuple[str, str]:
    """把管线结果拼成 (system, user)。system 说明格式，user 放证据。

    `context` 是 chat 层构建的会话上下文（长期记忆/持仓/交易画像/页面视图）。
    管线原来把它整段丢掉：同一份证据，不知道面对谁、在哪个页面、持什么仓 ——
    结论口吻与实际持仓脱节（问"我这只还能拿吗"却不知道成本价）。这里补回。

    `post_tools` 非空表示本轮允许模型在写结论时调用**记录类工具**（只写库、不取数），
    提示词里要给它这个许可，否则模型只能干看着缺口不说。

    `fact_pack` 为共享事实包字典（含 as_of, source, text 等），非空时在提示词最前面注入。
    """
    sections = " / ".join(recipe.output_sections) if recipe.output_sections else ""
    if post_tools:
        rule = (
            "\n\n以下是本轮**已经取到**的全部数据（由系统按固定顺序调用，你不能再调取数工具）。"
            "请只依据这些数据写结论：每个数字必须能在下面的证据里找到原文，缺失的维度写「暂无」，"
            "不要补充任何未列出的数据，也不要推测。"
            f"\n唯一例外：若用户明确要的某个维度本轮证据里**确实没有**，可以调用一次该记录工具"
            f"（{', '.join(post_tools)}）记下缺口；它只记录、不返回数据，也不会让本轮多出这个维度。"
        )
    else:
        rule = (
            "\n\n以下是本轮**已经取到**的全部数据（由系统按固定顺序调用，你没有调用工具的能力）。"
            "请只依据这些数据写结论：每个数字必须能在下面的证据里找到原文，缺失的维度写「暂无」，"
            "不要补充任何未列出的数据，也不要推测。"
        )
    system = (recipe.prompt_fragment or "") + rule + (f"\n输出段落：{sections}" if sections else "") + '\n\n【通用排版铁律 —— 禁止教科书式长段落】\n1) 第一段必须先给一句话结论（≤45 字，带方向/状态 + 两个关键数字）。\n2) 每个段落下的内容一律写「- 」要点列表或 GFM 表格；每条要点独立成行、≤50 字、以数字或标的开头。\n3) 任何地方禁止出现超过 3 行的连续散文段落；禁止使用「从盘面看/整体而言/值得注意的是/综上所述」等套话。\n4) 段落标题单独成行（用【段落名】包起来），不许用 markdown `#` 标题.'
    if fact_pack and isinstance(fact_pack, dict):
        fp_as_of = fact_pack.get("as_of", "")
        fp_source = fact_pack.get("source", "")
        fp_text = fact_pack.get("text", "")
        system = (
            f"--- 本轮事实包（冻结于 {fp_as_of}，来源 {fp_source}）---\n"
            f"{fp_text}\n任何结论不得引用晚于该时点的数据；缺项写「暂无」\n\n"
            + system
        )
    if context:
        system += "\n\n--- 会话上下文（用户本人 / 当前页面 / 持仓与偏好）---\n" + context
    blocks = [f"【用户问题】{question}"]
    visible = _visible(runs)
    if len(runs) > 1:
        system += "\n按标的代码分别作答，每条数字写明对应代码。只比较双方都已取得的同口径维度，缺一侧则禁止排名。"
    for pr in runs:
        blocks.append(f"\n===== 标的 {pr.symbol}（成功 {pr.ok} / 失败 {pr.failed}）=====")
        for tool, outcome in pr.outcomes.items():
            if outcome.status != "ok":
                blocks.append(f"{tool} 未取到（{GAP_LABELS[outcome.status]}），不得用于结论。")
        for tool, body in visible[pr.symbol]:
            blocks.append(f"\n--- {tool} ---\n{body}")
        if not pr.outputs:
            blocks.append("（该标的全部工具取数失败：请在结论里明确写「数据未取到」，不要推断）")
    return system, "\n".join(blocks)


def _emit_evidence(runs, trace, fact_pack, sink: list | None = None) -> None:
    """把本轮管线证据写到调用方 sink（未给则写当前请求的 ContextVar sink）。

    **只在管线真的产出了结论时调用** —— 管线失败会回落多轮 tool loop，
    那时这些证据并没有被用来写答案，提前发出会让人以为它们被引用了。

    任何异常都吞掉并记 warning：证据是旁路，不许因为它在 done 上炸掉整轮回答。
    """
    try:
        from src.core import evidence_pack

        run_id = (getattr(trace, "run_id", None) or "adhoc") if trace is not None else "adhoc"
        # 事实包冻结时间并非各工具数据的基准日，不得移作证据时间。
        # sink 直接放**可序列化 dict**：它会原样进 SSE done 载荷，dataclass 会在 json.dumps 炸掉
        if sink is not None:
            sink.extend(evidence_pack.to_payload(
                evidence_pack.build_refs(runs, run_id)))
        else:
            evidence_pack.emit(runs, run_id)
    except Exception as exc:  # noqa: BLE001 - 证据是旁路，不许影响回答
        logger.warning("证据对象构建失败（不影响回答）：%s", type(exc).__name__)


async def answer(ai_client, recipe, question: str, bound: str | None, executor,
                 market: str = "CN", trace=None, context: str = "",
                 db=None, user=None, view_state: dict | None = None,
                 fact_pack: dict | None = None,
                 evidence_sink: list | None = None) -> str | None:
    """完整跑一条管线并写结论。返回 None = 管线没跑成，调用方回落到多轮 loop。"""
    syms = symbols_of(question, bound, allow_names=True)
    if not syms:
        logger.info("管线跳过：问题里没有可解析的标的（%s）", (question or "")[:30])
        return None
    runs, errors = await run(recipe, syms, executor, market=market, trace=trace)
    if reason := comparison_gap(recipe, runs, fact_pack):
        CURRENT_REFUSAL.set(True)
        _emit_evidence(runs, trace, fact_pack, evidence_sink)
        return gap_note(runs) + reason
    post_tools = _split_pipeline_tools(recipe.tools)[1]
    post_schemas = _post_schemas(post_tools)
    system, user_block = compose_prompt(
        recipe, runs, question, context, post_tools if post_schemas else (),
        fact_pack=fact_pack
    )
    try:
        if post_schemas and hasattr(ai_client, "chat_with_tools"):
            # 记录类工具只在结论轮可见：先让它写正文，顺带把缺口记下来。
            msgs = [{"role": "system", "content": system},
                    {"role": "user", "content": user_block}]
            final = await ai_client.chat_with_tools(msgs, tools=post_schemas, temperature=0.2)
            await _run_post_calls(final, post_tools, executor, trace=trace, symbol=syms[0])
            text = (getattr(final, "content", "") or "").strip()
            if not text:
                # 模型只调了记录工具、还没写正文 → 补一次无工具生成（不许交白卷）
                final2 = await ai_client.chat_with_tools(
                    msgs + [_RECORDED_MSG], tools=[], temperature=0.2
                )
                text = (getattr(final2, "content", "") or "").strip()
        else:
            text = await ai_client.chat(system, user_block, temperature=0.2)
    except Exception as exc:  # noqa: BLE001 - 写结论失败就当没加成，回落 loop
        logger.warning("管线写结论失败，回落 tool loop：%s", type(exc).__name__)
        return None
    text = (text or "").strip()
    if not text:
        return None
    text = _check(text, question, runs, fact_pack)
    propose_levels(recipe, runs, db, user, market, trace, view_state)  # G4: 关键位 → 待确认标注
    _emit_evidence(runs, trace, fact_pack, evidence_sink)
    return text


async def answer_stream(ai_client, recipe, question: str, bound: str | None, executor,
                        market: str = "CN", trace=None, context: str = "",
                        db=None, user=None, view_state: dict | None = None,
                        fact_pack: dict | None = None,
                        evidence_sink: list | None = None):
    """流式版：边生成边下发。取数 ~5s，生成 25~135s —— 不流式的话用户只能干等。

    产出 ("delta", 文本) 若干 → 最后 ("done", 全文)。管线没跑成时直接 return（调用方回落 loop）。
    """
    syms = symbols_of(question, bound, allow_names=True)
    if not syms:
        return
    runs: list[PipelineRun] = []
    errors: list[str] = []
    async for kind, payload in run_stream(recipe, syms, executor, market=market, trace=trace):
        if kind == "stage":
            yield "stage", payload
        else:
            runs, errors = payload
    if reason := comparison_gap(recipe, runs, fact_pack):
        CURRENT_REFUSAL.set(True)
        _emit_evidence(runs, trace, fact_pack, evidence_sink)
        notice = gap_note(runs) + reason
        yield "delta", notice
        yield "done", notice
        return
    post_tools = _split_pipeline_tools(recipe.tools)[1]
    post_schemas = _post_schemas(post_tools)
    system, user_block = compose_prompt(
        recipe, runs, question, context, post_tools if post_schemas else (),
        fact_pack=fact_pack
    )
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user_block}]
    acc: list[str] = []
    prefix = gap_note(runs)
    if prefix:
        yield "delta", prefix
    final = None
    try:
        async for kind, payload in ai_client.chat_with_tools_stream(
            msgs, tools=post_schemas, temperature=0.2
        ):
            if kind == "delta":
                acc.append(payload)
                yield "delta", payload
            else:
                final = payload
    except Exception as exc:  # noqa: BLE001 - 断流草稿不能充当终稿
        logger.warning("管线流式写结论中断：%s", type(exc).__name__)
        yield "interrupted", "".join(acc)
        return
    # 记录类工具在结论轮被调用 → 现在执行（只写库，不影响已下发正文）
    if post_tools and final is not None:
        try:
            await _run_post_calls(final, post_tools, executor, trace=trace, symbol=syms[0])
        except Exception:  # noqa: BLE001 - 记录是旁路
            pass
    text = "".join(acc).strip() or (getattr(final, "content", "") or "").strip()
    if not text and post_tools:
        # 模型只调了记录工具、还没写正文 → 补一次无工具生成（不许交白卷）
        try:
            async for kind, payload in ai_client.chat_with_tools_stream(
                msgs + [_RECORDED_MSG], tools=[], temperature=0.2
            ):
                if kind == "delta":
                    acc.append(payload)
                    yield "delta", payload
                else:
                    final = payload
        except Exception as exc:  # noqa: BLE001
            logger.warning("管线补写结论中断：%s", type(exc).__name__)
            yield "interrupted", "".join(acc)
            return
        text = "".join(acc).strip() or (getattr(final, "content", "") or "").strip()
    if not text:
        yield "interrupted", ""
        return
    audited = _check(text, question, runs, fact_pack)
    if len(audited) > len(prefix + text):
        yield "delta", audited[len(prefix + text):]
    propose_levels(recipe, runs, db, user, market, trace, view_state)  # G4: 关键位 → 待确认标注
    _emit_evidence(runs, trace, fact_pack, evidence_sink)
    yield "done", audited
