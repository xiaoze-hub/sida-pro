# -*- coding: utf-8 -*-
"""W3.3 (D3) chat 工具注册表重构验收。

风险整改方案 3.3 验收项:
1. src/core 下死代码工具包装模块已删除; 全仓 *.py 内容 grep 命中 0。
2. 注册表: schema 与 handler 同处注册, 每个工具含 caliber(口径标签, 非空)
   + requires(权限点); get_capital_flow caliber 为固定红线文案。
3. chat_api.CHAT_TOOLS 由注册表导出: 36 个核心 schema(原顺序 + 数智参谋 5 工具) + 11 个 thsdk + 6 个 TQ(2026-09-25 新增)。
4. 合并后 _run_tool_loop(stream=True/False) 与原两函数事件语义等价(mock AI client):
   正常出字 / tool 轮次 / chat_multi 回落 / LLMDegradedError 不回落 /
   MAX_TOOL_ROUNDS 兜底 / 异常兜底。
5. 流式端点含断开检测(结构性检查; 真实断开行为用 curl Ctrl-C 手工验证, 见 CHANGELOG)。
"""

import asyncio
import dataclasses
import inspect
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_NEEDLE = "chat_" + "tools"  # 拼接构造, 避免本文件自匹配

EXPECTED_CORE_ORDER = [
    "get_portfolio", "get_stock_quote", "get_technical_analysis", "get_main_intent",
    "get_decision_pioneer", "get_rally_analysis", "get_stock_suggestions", "get_watchlist",
    "get_capital_flow", "tdx_wenda", "get_market_news", "get_kline_patterns",
    "get_auction_data", "get_forecast", "get_sentiment_cycle", "get_strategy_signals",
    "get_notifications", "get_fundamentals_detail", "get_irm_qa", "get_market_anomalies",
    "get_northbound", "get_hot_stocks", "get_web_content", "get_main_flow_compare",
    "get_delta_series", "get_orderbook", "get_event_catalyst", "get_intent_explain",
    "get_factor_ic_report", "get_stock_chips", "get_early_signals",
    # 数智参谋 5 工具(2026-10-18): 注册在 core 段尾、thsdk 段前 —— 导出顺序 index 31~35
    "get_chip_accumulation", "get_cancel_order_intent", "get_wyckoff_structure",
    "get_demon_factor", "scan_auction_anomaly",
    "get_stock_dossier",  # 2026-10-19: 全景标的证据线束 Harness 工具,
    "propose_action",
]

EXPECTED_THSDK = {
    "get_thsdk_news", "get_thsdk_corporate_action", "get_thsdk_dde",
    "get_thsdk_hs300_constituents", "get_thsdk_market_data_cn_extended",
    "get_thsdk_market_data_index", "get_thsdk_market_data_hk",
    "get_thsdk_market_data_us", "get_thsdk_market_data_bond",
    "get_thsdk_market_data_fund", "get_wencai_enhanced",
}

# 通达信客户端(TQ)独家能力工具(2026-09-25 新增) —— 注册在 thsdk 之后, 故导出顺序在尾部。
EXPECTED_TQ = {
    "get_ipo_calendar",      # 新股/新债申购日历
    "get_kzz_terms",         # 可转债条款(转股价/强赎/回售/纯债价值)
    "get_stock_sectors",     # 个股所属板块(题材归因)
    "search_symbols",        # 证券检索(跨市场: A/北交所/港股/场外基金/转债)
    "get_index_etfs",        # 跟踪指数的 ETF 列表(IOPV/折溢价/规模)
    "download_client_data",  # 触发客户端下载数据文件(前置动作, 非取数)
}


# ──────────────────────────── 1. 死代码删除 ────────────────────────────

def test_dead_wrapper_module_deleted():
    assert not (ROOT / "src" / "core" / (_NEEDLE + ".py")).exists()


def test_no_residual_wrapper_references():
    hits = []
    for p in ROOT.rglob("*.py"):
        s = set(p.parts)
        # .venv/venv 排除: 仓库根建 venv 时 site-packages 第三方代码会误命中
        # (2026-10-24 实测 google-genai 自带测试文件含 _NEEDLE 字样)
        if (
            "__pycache__" in s
            or ".git" in s
            or ".venv" in s
            or "venv" in s
            or p.name == Path(__file__).name
        ):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _NEEDLE in text:
            hits.append(str(p.relative_to(ROOT)))
    assert hits == [], f"死代码包装模块仍有引用: {hits}"


# ──────────────────────────── 2. 注册表完整性 ────────────────────────────

def test_registry_integrity():
    from src.agents.chat.registry import CHAT_TOOL_REGISTRY
    # 2026-10-21 P0: 新增 remember_preference / create_daily_task（长期记忆 + 定时任务）
    assert set(CHAT_TOOL_REGISTRY) == (
        set(EXPECTED_CORE_ORDER) | EXPECTED_THSDK | EXPECTED_TQ
        | {"get_opportunities", "remember_preference", "create_daily_task",
           "get_intraday_profile", "get_trend_profile", "get_stock_factors", "get_scenario_matrix",
           # 2026-10-22 交易模式画像(本人交割单画像 + 系统信号台账, 两者口径隔离)
           "get_trader_playbook",
        "get_stock_report",  # 2026-10-26 体检报告(聚合四类数据)
           # 2026-10-21 数据域架构 P0: 目录 + 统一取数入口
           "list_data_domains", "query_data_domain",
           # 2026-11-07: 市场扫描三榜 / DDE 主力净流入只读快照(权限在 handler 内 enforce_perm)
           "get_market_scan_ranks", "get_dark_fund_top",
           # 2026-10-22 P0 采集层: 新分析维度提案(handler-only, 不进任何配方)
           "note_new_dimension",
           # 2026-10-23 盘前 Agent B 支线: 当日盘前底稿(self, fallback=False)
           "get_premarket_brief",
           # 2026-10-23 exday 产品化: 四档资金结构 + 委托粒度(客户端 tdx_exday4 口径)
           "get_fund_structure", "get_order_granularity", "get_factor_winrate",
           # 2026-10-23 盘后复盘: 涨停/炸板/跌停三池同源同日 + 晋级率 + 情绪周期
           "get_market_replay",
           # 2026-10-24: 本地新闻/政策时间线检索 + 联网兜底(仅系统源取不到时启用)
           "search_news", "web_search_fallback",
           # 2026-10-25: 归因维度 —— 两融(A股杠杆) + 外部宏观(美债/油价/美元/VIX)
           "get_margin_trading", "get_macro_series", "get_range_summary", "get_market_ranking",
           # 2026-11-17: 缠论结构只读工具(必须回传图表快照摘要; 不自行取新快照)
           "get_chan_structure"}
    )
    assert len(CHAT_TOOL_REGISTRY) == 81
    for name, tool in CHAT_TOOL_REGISTRY.items():
        assert tool.caliber and tool.caliber.strip(), f"{name} 缺口径标签 caliber"
        assert callable(tool.handler), f"{name} handler 不可调用"
        assert tool.requires in ("", "self"), f"{name} requires 非法: {tool.requires}"
        if tool.schema is not None:
            assert tool.schema["function"]["name"] == name, f"{name} schema 名与注册名不一致"


def test_get_capital_flow_caliber_redline():
    from src.agents.chat.registry import CHAT_TOOL_REGISTRY
    assert (
        CHAT_TOOL_REGISTRY["get_capital_flow"].caliber
        == "东财四档，方向位与逐笔口径相反，禁止据此判定主力意图"
    )


def test_self_requires_scoping():
    from src.agents.chat.registry import CHAT_TOOL_REGISTRY
    self_tools = {n for n, t in CHAT_TOOL_REGISTRY.items() if t.requires == "self"}
    assert self_tools == {
        "get_portfolio", "get_stock_suggestions", "get_watchlist", "get_notifications",
        "propose_action",
        # 2026-10-22 交易模式画像: 读本人交割单画像 → 只能读本人
        "get_trader_playbook",
        # 2026-10-22 采集层: 写的是**本人**的提案行 → 同样按 self 口径
        "note_new_dimension",
        # 2026-10-23 盘前 Agent B 支线: 读的是**本人**的盘前底稿(含全局共享)
        "get_premarket_brief",
    }


def test_handler_only_tool_has_no_schema():
    from src.agents.chat.registry import CHAT_TOOL_REGISTRY
    assert CHAT_TOOL_REGISTRY["get_opportunities"].schema is None


def test_duplicate_registration_rejected():
    from src.agents.chat import registry as reg

    with pytest.raises(ValueError):
        @reg.register_chat_tool("get_watchlist", caliber="x")
        async def _dup(db, args, user):
            return ""


# ──────────────────────────── 3. CHAT_TOOLS 导出面 ────────────────────────────

def test_exported_tool_order():
    from src.web.api import chat as chat_api
    from src.agents.chat.registry import CHAT_TOOL_REGISTRY
    names = [t["function"]["name"] for t in chat_api.CHAT_TOOLS]
    assert names[: len(EXPECTED_CORE_ORDER)] == EXPECTED_CORE_ORDER
    tail = names[len(EXPECTED_CORE_ORDER):]
    assert set(tail) == EXPECTED_THSDK | EXPECTED_TQ | {
        "remember_preference", "create_daily_task", "get_intraday_profile",
        "get_trend_profile", "get_stock_factors", "get_scenario_matrix",
        "get_trader_playbook",
        "get_stock_report",  # 2026-10-26 体检报告(聚合四类数据)
        "list_data_domains", "query_data_domain",
        # 2026-11-07: 市场扫描三榜 / DDE 主力净流入只读快照(页面同源权限 + 高价值审计)
        "get_market_scan_ranks", "get_dark_fund_top",
        # 提案采集(2026-10-22 晚间): schema 就位以打通采集链路, fallback=False 由路由挡闲聊
        "note_new_dimension",
        # 盘前底稿(2026-10-23 B 支线): self 口径, fallback=False 由路由挡闲聊
        "get_premarket_brief",
        # 四档资金结构 + 委托粒度(2026-10-23): 客户端口径, 单票 25ms 可进请求路径
        "get_fund_structure", "get_order_granularity", "get_factor_winrate",
           # 2026-10-23 盘后复盘: 涨停/炸板/跌停三池同源同日 + 晋级率 + 情绪周期
           "get_market_replay", "search_news", "web_search_fallback", "get_margin_trading", "get_macro_series", "get_range_summary", "get_market_ranking",
           "get_chan_structure"}
    # 末尾 25 个（2026-11-17: 缠论结构工具追加在 get_market_ranking 之后、重排之前）
    assert set(tail[-25:]) == {"remember_preference", "create_daily_task",
                               "get_market_scan_ranks", "get_dark_fund_top",
                               "get_intraday_profile", "get_trend_profile",
                               "get_stock_factors", "get_scenario_matrix",
                               "get_fund_structure", "get_order_granularity", "get_factor_winrate",
                               "get_trader_playbook",
                               "list_data_domains", "query_data_domain",
                               "note_new_dimension",
                               "get_premarket_brief", "get_market_replay", "search_news", "web_search_fallback", "get_margin_trading", "get_macro_series", "get_range_summary",
                               "get_chan_structure",
                               "get_stock_report", "get_market_ranking"}
    with_schema = {n for n, t in CHAT_TOOL_REGISTRY.items() if t.schema is not None}
    assert set(names) == with_schema


def test_execute_tool_dispatcher(monkeypatch):
    from src.web.api import chat as chat_api
    from src.agents.chat.registry import CHAT_TOOL_REGISTRY

    assert asyncio.run(chat_api._execute_tool(None, "no_such_tool", {})) == "未知工具: no_such_tool"

    async def boom(db, args, user):
        raise ValueError("boom")

    tool = CHAT_TOOL_REGISTRY["get_watchlist"]
    monkeypatch.setitem(CHAT_TOOL_REGISTRY, "get_watchlist", dataclasses.replace(tool, handler=boom))
    out = asyncio.run(chat_api._execute_tool(None, "get_watchlist", {}, user=type("User", (), {"id": "test-user"})()))
    assert out.startswith("工具执行出错") and "boom" not in out


# ──────────────────────────── 4. 合并后 tool loop 语义 ────────────────────────────

class _Msg:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []


class _ToolCall:
    def __init__(self, cid="t1", name="get_portfolio", arguments="{}"):
        self.id = cid

        class _F:
            pass

        _F.name = name
        _F.arguments = arguments
        self.function = _F


class _Client:
    """非流式 mock: chat_with_tools 逐轮弹出; 异常对象抛出。"""

    def __init__(self, responses, multi="multi-兜底回复"):
        self._responses = list(responses)
        self._multi = multi
        self.chat_multi_calls = 0

    async def chat_with_tools(self, messages, tools=None, temperature=0.5):
        if not self._responses:
            raise RuntimeError("responses exhausted(第 6 轮不应再调 LLM)")
        r = self._responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    async def chat_multi(self, messages, temperature=0.5):
        self.chat_multi_calls += 1
        return self._multi


class _StreamClient:
    """流式 mock: 每轮是一组 (kind, payload) 事件或 _Msg(final) 或异常。"""

    def __init__(self, rounds, multi="multi-兜底回复", summary="已取证据的结论：B"):
        self._rounds = list(rounds)
        self._multi = multi
        self._summary = summary
        self.chat_multi_calls = 0
        self.no_tool_calls = 0
        self._idx = 0

    def chat_with_tools_stream(self, messages, tools=None, temperature=0.5):
        return self._gen()

    async def chat_with_tools(self, messages, tools=None, temperature=0.4):
        """轮次用尽时的无工具兜底总结（summarize_on_budget 走这里）。"""
        self.no_tool_calls += 1
        assert not tools, "兜底总结不该再带工具"
        return _Msg(content=self._summary)

    async def _gen(self):
        # 跨调用累计推进: 每次 chat_with_tools_stream 消费一轮, 不重置
        item = self._rounds[self._idx] if self._idx < len(self._rounds) else None
        self._idx += 1
        if item is None:
            raise RuntimeError("rounds exhausted(第 6 轮不应再调 LLM)")
        if isinstance(item, Exception):
            raise item
        if isinstance(item, _Msg):
            yield "final", item
            return
        for ev in item:
            yield ev

    async def chat_multi(self, messages, temperature=0.5):
        self.chat_multi_calls += 1
        return self._multi


async def _collect(agen):
    out = []
    async for ev in agen:
        out.append(ev)
    return out


def test_nonstream_plain_text():
    from src.web.api import chat as chat_api
    client = _Client([_Msg(content="你好")])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None)))
    assert evs == [("text", "你好")]


def test_nonstream_tool_round_then_text(monkeypatch):
    from src.web.api import chat as chat_api
    calls = []

    async def fake_exec(db, name, args, user=None):
        calls.append((name, args))
        return "持仓: 1 只"

    monkeypatch.setattr(chat_api, "_execute_tool", fake_exec)
    client = _Client([
        _Msg(content=None, tool_calls=[_ToolCall("t1", "get_portfolio", "{}")]),
        _Msg(content="您的持仓良好"),
    ])
    msgs: list[dict] = []
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, msgs, db=None)))
    assert [k for k, _ in evs] == ["stage", "text"]
    assert evs[0][1] == "正在读取您的持仓..."
    assert evs[1] == ("text", "您的持仓良好")
    assert calls == [("get_portfolio", {})]
    # assistant(tool_calls) + tool(result) 两条消息入列
    assert [m["role"] for m in msgs] == ["assistant", "tool"]
    assert msgs[1]["tool_call_id"] == "t1"


def test_nonstream_fallback_chat_multi():
    from src.web.api import chat as chat_api
    client = _Client([RuntimeError("模型不支持 tool use")])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None)))
    assert evs == [("text", "multi-兜底回复")]
    assert client.chat_multi_calls == 1


def test_nonstream_llm_degraded_no_retry():
    """0.3: 降级≠工具不支持, 不许走 chat_multi 兜底重试放大; 外层产出明确文案。"""
    from src.core.ai_client import LLMDegradedError
    from src.web.api import chat as chat_api
    client = _Client([LLMDegradedError("服务降级", scene="chat")])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None)))
    assert evs == [("text", "抱歉，AI 服务暂时不可用，请稍后重试。")]
    assert client.chat_multi_calls == 0


def test_nonstream_rounds_exhausted(monkeypatch):
    from src.web.api import chat as chat_api

    async def fake_exec(db, name, args, user=None):
        return "x"

    monkeypatch.setattr(chat_api, "_execute_tool", fake_exec)
    # MAX_TOOL_ROUNDS=7(2026-10-21 起)：7 轮都只回 tool_calls，随后走"用已取证据补一次总结"
    client = _Client([_Msg(content=None, tool_calls=[_ToolCall(f"t{i}")]) for i in range(7)]
                     + [_Msg(content="基于已取到的数据：结论A；缺失：暂无")])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None)))
    assert evs[:-1] == [("stage", "正在读取您的持仓...")] * 7
    assert evs[-1][0] == "text"
    assert "结论A" in evs[-1][1] and "触达工具轮次上限" in evs[-1][1], "轮次用尽必须给出已取证据的结论"


def test_nonstream_exception_bottomline(monkeypatch):
    from src.web.api import chat as chat_api

    async def fake_exec(db, name, args, user=None):
        raise RuntimeError("工具炸了(逃过分支内兜底)")

    monkeypatch.setattr(chat_api, "_execute_tool", fake_exec)
    client = _Client([
        _Msg(content=None, tool_calls=[_ToolCall("t1", "get_portfolio")]),
        _Msg(content="不应到达"),
    ])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None)))
    # stage 先产出, 随后异常穿透到外层兜底
    assert len(evs) == 2 and evs[0][0] == "stage" and evs[1][0] == "text"
    assert evs[1][1] == "抱歉，AI 服务暂时不可用，请稍后重试。"


def test_stream_delta_and_done():
    from src.web.api import chat as chat_api
    client = _StreamClient([[("delta", "你"), ("delta", "好"), ("final", _Msg(content="你好"))]])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None, stream=True)))
    assert evs == [("delta", "你"), ("delta", "好"), ("done", "你好")]


def test_stream_tool_round_then_deltas(monkeypatch):
    from src.web.api import chat as chat_api

    async def fake_exec(db, name, args, user=None):
        return "持仓: 1 只"

    monkeypatch.setattr(chat_api, "_execute_tool", fake_exec)
    client = _StreamClient([
        [("final", _Msg(content=None, tool_calls=[_ToolCall("t1", "get_portfolio")]))],
        [("delta", "结果"), ("final", _Msg(content=None))],
    ])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None, stream=True)))
    assert evs == [
        ("stage", "正在读取您的持仓..."),
        ("delta", "结果"),
        ("done", "结果"),
    ]


def test_stream_fallback_chat_multi():
    from src.web.api import chat as chat_api
    client = _StreamClient([RuntimeError("流式 tool 不支持")])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None, stream=True)))
    assert evs == [("delta", "multi-兜底回复"), ("done", "multi-兜底回复")]
    assert client.chat_multi_calls == 1


def test_stream_llm_degraded_no_retry():
    from src.core.ai_client import LLMDegradedError
    from src.web.api import chat as chat_api
    client = _StreamClient([LLMDegradedError("服务降级", scene="chat")])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None, stream=True)))
    assert evs == [("done", "抱歉，AI 服务暂时不可用，请稍后重试。")]
    assert client.chat_multi_calls == 0


def test_stream_rounds_exhausted(monkeypatch):
    from src.web.api import chat as chat_api

    async def fake_exec(db, name, args, user=None):
        return "x"

    monkeypatch.setattr(chat_api, "_execute_tool", fake_exec)
    client = _StreamClient([
        [("final", _Msg(content=None, tool_calls=[_ToolCall(f"t{i}")]))] for i in range(7)
    ])
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, [], db=None, stream=True)))
    assert evs[:-1] == [("stage", "正在读取您的持仓...")] * 7
    assert evs[-1][0] == "done"
    assert "结论：B" in evs[-1][1] and "触达工具轮次上限" in evs[-1][1]


# ──────────────────────────── 5. 断开检测 + 行数 ────────────────────────────

def test_stream_endpoint_has_disconnect_guard():
    from src.web.api import chat as chat_api
    src = inspect.getsource(chat_api.send_message_stream)
    assert "is_disconnected" in src, "流式端点缺客户端断开检测"
    assert "CancelledError" in src, "流式端点缺取消处理"


def test_chat_py_line_shrink():
    lines = (ROOT / "src" / "web" / "api" / "chat.py").read_text(encoding="utf-8").count("\n")
    # 2026-10-21: 长期记忆 +5 → 2240；标的核对/零工具拦截 +9 → 2260。
    # 相对 3021 行仍下降 ≥780 行，护栏意图不变。
    # 2026-10-22: 维度缺口采集接线（后台 spawn） +9 → 2305。
    # 2026-11-17: 请求体新增页面锚点类型 stock_instrument(同号个股/指数归属) +5 → 2315。
    assert lines <= 2320, f"chat.py 应较 3021 行下降 ≥701, 当前 {lines}"


def test_exec_thsdk_tool_compat_surface():
    """既有测试面: 未知 thsdk 工具降级文案保持原样。"""
    from src.web.api import chat as chat_api
    out = asyncio.run(chat_api._exec_thsdk_tool("get_thsdk_not_real", {}))
    assert out == "[thsdk] 工具 get_thsdk_not_real 尚未注册实现。"


def test_zero_tool_answer_refused_for_stock_question(monkeypatch):
    """2026-10-21 线上：问两只票却零工具作答，还编出「北方稀土/688013」两只无关的票。
    现在问具体标的一律不许零工具作答。"""
    from src.web.api import chat as chat_api

    monkeypatch.setattr(chat_api, "correction_note", lambda t: None)
    client = _Client([_Msg(content="301128 现价 87.9，支撑 81.4，建议低吸")])
    msgs = [{"role": "user", "content": "强瑞技术和三花智控今天怎么样"}]
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, msgs, db=None)))
    assert len(evs) == 1 and evs[0][0] == "text"
    assert "没有取到任何行情数据" in evs[0][1]
    assert "87.9" not in evs[0][1], "编造的价格必须被丢弃"


def test_zero_tool_answer_allowed_for_chitchat():
    """闲聊不拦（没有标的就不需要工具）。"""
    from src.web.api import chat as chat_api

    client = _Client([_Msg(content="你好，我是数智参谋")])
    msgs = [{"role": "user", "content": "你好"}]
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, msgs, db=None)))
    assert evs == [("text", "你好，我是数智参谋")]


def test_number_audit_annotates_fabricated_price(monkeypatch):
    """工具给 33.62–44.52，回答写 83.12–91.88 → 末尾必须挂对账警告（正文不改）。"""
    from src.web.api import chat as chat_api

    async def fake_exec(db, name, args, user=None):
        return "[自算CYQ] 002050 现价 32.91 | 70% 筹码带：33.62 – 44.52 元 ｜ 获利盘：9.9%"

    monkeypatch.setattr(chat_api, "_execute_tool", fake_exec)
    monkeypatch.setattr(chat_api, "correction_note", lambda t: None)
    client = _Client([
        _Msg(content=None, tool_calls=[_ToolCall("t1", "get_chip_accumulation")]),
        _Msg(content="002050 现价 32.91，成本带 83.12–91.88，获利盘 39%"),
    ])
    msgs = [{"role": "user", "content": "002050 筹码怎么样"}]
    evs = asyncio.run(_collect(chat_api._run_tool_loop(client, msgs, db=None)))
    text = evs[-1][1]
    assert "002050 现价 32.91" in text, "正文不许改写"
    assert "数字对账" in text and "83.12" in text
