"""第二阶段离线验收：真实配方、工具额度、证据和模型调用边界。"""
from types import SimpleNamespace

import pytest

from src.agents.chat.registry import charge_tool_budget, chat_tool_schemas
from src.core.evidence_pack import build_refs
from src.core.tool_outcome import classify
from src.harness import pipeline as pl
from src.harness.routing import route_for_request


def _recipe(*tools, core=(), budget=14):
    return SimpleNamespace(tools=tools, output_sections=[], prompt_fragment="",
                           comparison_core=core, max_tool_calls=budget)


@pytest.mark.parametrize("stream", [True, False])
async def test_real_recipe_covers_same_dimensions_in_either_order(stream):
    for order in (["600111", "002050"], ["002050", "600111"]):
        question = "全景诊断 " + " 和 ".join(order)
        recipe = route_for_request(question, chat_tool_schemas()).recipe
        budget = {"max": recipe.max_tool_calls, "used": 0}
        seen = {s: [] for s in order}
        started = []

        async def execute(name, args):
            denied = charge_tool_budget(budget, name, recipe.label)
            if denied:
                return denied
            seen[args["symbol"]].append(name)
            started.append((args["symbol"], name))
            return args["symbol"] + " 本轮有效读数" + "字" * 3000

        if stream:
            events = [e async for e in pl.run_stream(recipe, order, execute)]
            runs, errors = events[-1][1]
            assert len([e for e in events if e[0] == "stage"]) == 14
        else:
            runs, errors = await pl.run(recipe, order, execute)
        assert not errors
        assert budget["used"] == 14
        assert [r.ok for r in runs] == [7, 7]
        expected = {(s, t) for s in order for t in recipe.comparison_core}
        assert set(started[:len(expected)]) == expected
        assert set(seen[order[0]]) == set(seen[order[1]]) >= set(recipe.comparison_core)
        assert [r.symbol for r in runs] == order
        refs = build_refs(runs, "test")
        assert sum(r.status == "ok" for r in refs) == 14
        assert sum(r.status == "budget_exhausted" and not r.digest for r in refs) == 12
        _, user = pl.compose_prompt(recipe, runs, question)
        for symbol in order:
            assert user.count(symbol + " 本轮有效读数") == 7


@pytest.mark.parametrize("raw,status", [
    ("诊断 的工具预算（14 次）已用尽。请基于已取到的证据作答。", "budget_exhausted"),
    ("已达到本次问答的工具调用上限。", "budget_exhausted"),
    ("[走势] 取数失败：上游 502", "failed"),
    ("未能获取 600111 的主力意图数据。", "no_data"),
    ("权限校验失败，已保守拒绝本次调用。", "denied"),
    ('{"status":"no_data"}', "no_data"),
    ('{"available":true,"stale":true,"price":99}', "stale"),
    ("快照已过期：数据日 2026-10-09", "stale"),
    ("【行情】价格 12.34 元\n说明：数据不足时不计算均线", "ok"),
    ("[数据源: 腾讯逐笔]\n未取到当前数据", "no_data"),
    ("[数据源: 腾讯逐笔]\n读数 10", "ok"),
    ("请求失败: request_id=private_upstream", "failed"),
])
def test_status_contract(raw, status):
    assert classify(raw).status == status


async def test_only_successful_outputs_enter_prompt_audit_and_digest():
    values = {
        "quote": {"available": True, "source": "测试来源", "caliber": "tick",
                  "data_date_status": "verified", "data_date": "2026-12-30", "price": 12.34},
        "denied": "无权限：私有内容 77.77",
        "empty": None, "stale": {"stale": True, "price": 13.14},
        "broken": "工具执行出错: request_id=secret", "timeout": TimeoutError(),
    }

    async def execute(name, args):
        if name == "timeout":
            raise values[name]
        return values[name]

    class Model:
        async def chat(self, system, user, **kwargs):
            assert all(token not in user for token in ("secret", "77.77", "13.14"))
            return "600111 现价 77.77 元"

    sink = []
    answer = await pl.answer(Model(), _recipe(*values), "600111", None, execute,
                             context="演示示例 77.77 元", evidence_sink=sink)
    assert "数字对账" in answer and "未" in answer
    assert [ref["status"] for ref in sink] == ["ok", "denied", "no_data", "stale", "failed", "timeout"]
    assert all(not ref["digest"] for ref in sink[1:])
    assert (sink[0]["symbol"], sink[0]["as_of"], sink[0]["caliber"], sink[0]["source"]) == (
        "600111", "2026-12-30", "tick", "测试来源",
    )


async def test_missing_core_or_all_missing_abstains_without_calling_model():
    async def execute(name, args):
        return "无数据" if args["symbol"] == "600111" else "收盘 18.76 元"

    recipe = _recipe("a", "b", core=["a"])
    for question, reason in (("600111 和 002050", "无法进行横向比较"), ("600111", "没有取得可用数据")):
        sink = []
        response = await pl.answer(object(), recipe, question, None, execute, evidence_sink=sink)
        assert reason in response
        assert sink[0]["status"] == "no_data"
        events = [e async for e in pl.answer_stream(object(), recipe, question, None, execute)]
        assert events[-1] == ("done", response)


async def test_numeric_audit_grouped_in_both_paths():
    async def execute(name, args):
        return "收盘 12.34 元" if args["symbol"] == "600111" else "收盘 18.76 元"

    class Model:
        async def chat(self, *args, **kwargs):
            return "600111 收盘 18.76 元"

        async def chat_with_tools_stream(self, *args, **kwargs):
            yield "delta", await self.chat()

    params = (Model(), _recipe("a"), "600111 和 002050", None, execute)
    answer = await pl.answer(*params)
    assert "数字对账" in answer
    events = [e async for e in pl.answer_stream(*params)]
    assert events[-1] == ("done", answer)


async def test_interrupted_stream_never_finalizes_or_proposes(monkeypatch):
    async def execute(*args):
        return "价 12.34 元"

    class Model:
        async def chat_with_tools_stream(self, *args, **kwargs):
            yield "delta", "只生成半句"
            raise TimeoutError("private_upstream")

    monkeypatch.setattr(pl, "propose_levels", lambda *a: pytest.fail("中断不能生成提议"))
    sink = []
    events = [e async for e in pl.answer_stream(
        Model(), _recipe("a"), "600111", None, execute, evidence_sink=sink)]
    assert events[-1] == ("interrupted", "只生成半句")
    assert not sink and all(k != "done" for k, _ in events)
    assert "private_upstream" not in str(events)


@pytest.mark.parametrize("finish", ["length", "content_filter", None, "stop"])
async def test_model_stream_requires_terminal_reason(finish):
    from src.core.ai_client import AIClient

    async def create(**kwargs):
        async def stream():
            yield SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(content="一段文字"), finish_reason=finish)])
        return stream()

    model = SimpleNamespace(model="fake", client=SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    stream = AIClient.chat_with_tools_stream(model, [], [])
    assert await anext(stream) == ("delta", "一段文字")
    with pytest.raises(StopAsyncIteration if finish == "stop" else RuntimeError):
        await anext(stream)


async def test_snapshot_quote_used_even_when_no_stock_bound(monkeypatch):
    from src.agents.chat import registry
    from src.core.fact_pack import CURRENT_PACK

    monkeypatch.setattr(registry, "_db_quote_snapshot", lambda *a: pytest.fail("不得改用新报价"))
    token = CURRENT_PACK.set({"market": "CN", "symbols": {"600111": {
        "price": 12.34, "pct": -3.21, "source": "离线", "as_of": "2026-12-30",
    }}})
    try:
        text = await registry._tool_get_stock_quote(None, {"symbol": "600111"})
        assert "12.34" in text and "-3.21%" in text
        missing = await registry._tool_get_stock_quote(None, {"symbol": "002050"})
        assert classify(missing).status == "no_data"
    finally:
        CURRENT_PACK.reset(token)


def test_claim_source_uses_only_matching_tool_and_does_not_inherit_another_tools_date():
    from src.core.number_audit import audit

    tools = {"600111": [("first", "数据日 2026-12-29\n收盘 11.33元"),
                        ("second", "收盘 12.34元")]}
    result = audit("600111 收盘 12.34元", "", evidence_by_tool=tools)
    assert result["checks"][0]["sources"] == [{"symbol": "600111", "tool": "second"}]
    assert audit("600111 2026-12-29 收盘 12.34元", "", evidence_by_tool=tools)["unverified"]


def test_nested_dossier_does_not_turn_exception_text_into_evidence():
    from src.agents.chat.stock_dossier_aggregator import format_stock_dossier_text

    empty = {"symbol": "600111", "quote": "行情获取异常: 私有地址",
             "technical": "[数据源: A]\n获取失败: 私有详情", "chips": "无权限"}
    rendered = format_stock_dossier_text(empty)
    assert classify(rendered).status == "no_data" and "私有" not in rendered
    partial = format_stock_dossier_text(dict(empty, quote="现价 12.34 元"))
    assert classify(partial).status == "ok" and "12.34" in partial and "私有" not in partial


def test_loop_uses_current_successful_tool_call_owners_not_examples_or_errors():
    from src.harness.answer_checks import audit_messages

    question = "600000 和 000001 筹码峰多少"
    messages = [{"role": "system", "content": "示例 600000 筹码峰 11.88元"},
                {"role": "tool", "content": "600000 筹码峰 22.33元"},
                {"role": "user", "content": question}]
    for idx, (symbol, body) in enumerate([
        ("600000", "筹码峰 12.34元"), ("000001", "筹码峰 18.76元"),
        ("600000", "数据已过期，筹码峰 22.33元"),
    ]):
        messages.extend([{"role": "assistant", "tool_calls": [
            {"id": str(idx), "function": {"arguments": '{"symbol":"' + symbol + '"}'}}]},
            {"role": "tool", "tool_call_id": str(idx), "content": body}])
    for value in ("18.76", "22.33", "11.88"):
        bad = f"600000 筹码峰 {value}元"
        assert "数字对账" in audit_messages(bad, messages, question, None, None, "示例")
    good = "600000 筹码峰 12.34元，000001 筹码峰 18.76元"
    assert audit_messages(good, messages, question, None, None, "示例") == good


async def test_runtime_cancellation_preserves_cancelled_error_and_failed_step():
    import asyncio
    from src.harness.runtime import AgentRuntime

    steps = []
    runtime = AgentRuntime(trace=SimpleNamespace(step=lambda *a, **kw: steps.append(kw)))

    async def cancel(*args):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await runtime.call("get_stock_quote", {}, cancel)
    assert steps[0]["error"] == "cancelled" and not steps[0]["ok"]
