# -*- coding: utf-8 -*-
"""P0b 埋点(2026-12-12): 技能网关「业务有效性」+ LLM 用量归因。

A. 纯判定契约 `src/core/skill_data_quality.py` —— 六态与反例(空输出 / 无数据 / 超时 /
   解析失败 / 拒权 / 未知), 以及"标记只在输出前 200 字符内生效"这条防误判规则。
B. 网关真实路由 `POST /api/skills/{name}/run`(TestClient + 隔离 SQLite):
   - **200 但空结果** 不得再被当成"拿到数据"(data_effective=False + 响应头);
   - 有效数据的老字段结构不变(只新增字段);
   - 上游超时 / 解析失败 / 普通异常: 500 语义不变, 但响应头与日志必须分得开;
   - 游客通道、档位拒绝(不写 usage 行)、多账号归因互不串。
C. LLM 归因 `llm_attribution` + `llm_context` + `ai_client._log_usage_sync`
   —— 场景/任务/调用原因进结构化日志, 无 token 的调用也要留下归因痕迹。

这些用例全部离线: 不连上游、不连 Redis/PG(隔离 SQLite + monkeypatch)。
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.core import llm_attribution as lla
from src.core import llm_context as llmctx
from src.core import skill_data_quality as sdq
from src.web import models as _models  # noqa: F401 —— 建表需要先 import ORM 模型
from src.web.api import skills_gateway as gw
from src.web.database import Base, get_db
from src.web.models import SkillUsage

FREE_SKILL = "get_stock_quote"          # OPEN_SKILLS 里 tier_min=free
PRO_SKILL = "get_decision_pioneer"      # OPEN_SKILLS 里 tier_min=pro

QUOTE_TEXT = (
    "[数据源: 腾讯逐笔] 贵州茅台(600519) 现价 1278.00 涨跌幅 +0.35% "
    "成交额 12.31亿 成交量 9.6万手"
)
NO_DATA_TEXT = "暂无三榜快照(盘后 15:30 cron 落库, 或 POST /refresh 手动触发)；本次不猜数据。"


# ── 测试脚手架: 迷你 app + 隔离 SQLite + 假工具 ──────────────────────


@pytest.fixture()
def gateway(monkeypatch):
    """返回 (client, session_factory, cache, calls)。

    - DB: 进程内 SQLite(StaticPool 共享同一条连接, TestClient 在工作线程跑端点);
    - 缓存/限流/突增冻结: 一律替换成内存桩, 把外部依赖挡在用例之外;
    - CHAT_TOOL_REGISTRY: 每个用例自己 setitem 假工具(handler 由用例注入)。
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    app = FastAPI()
    app.include_router(gw.router, prefix="/api")

    def _db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _db

    cache: dict[str, dict] = {}
    calls: list[tuple[str, dict]] = []

    monkeypatch.setattr(gw, "_hot_cache_get", lambda key: cache.get(key))
    monkeypatch.setattr(gw, "_hot_cache_set", lambda key, val: cache.__setitem__(key, val))
    monkeypatch.setattr(gw, "_check_rate_limit", lambda *a, **kw: None)
    monkeypatch.setattr(gw, "_detect_spike_and_freeze", lambda *a, **kw: None)

    def _fake_tool(name, handler):
        monkeypatch.setitem(
            gw.CHAT_TOOL_REGISTRY,
            name,
            SimpleNamespace(handler=handler, caliber="tencent_tick", schema=None),
        )

    def _identity(**overrides):
        base = dict(
            channel="api",
            api_key_id=101,
            user_id="user-a",
            rate_key="hash-a",
            tier="pro",
            daily_limit=1000,
            key_row=None,
        )
        base.update(overrides)
        return gw._CallIdentity(**base)

    def _as_identity(ident):
        monkeypatch.setattr(gw, "_resolve_call_identity", lambda *a, **kw: ident)

    client = TestClient(app, raise_server_exceptions=False)
    yield SimpleNamespace(
        client=client,
        session=Session,
        cache=cache,
        calls=calls,
        tool=_fake_tool,
        identity=_identity,
        as_identity=_as_identity,
    )
    app.dependency_overrides.clear()


def _effectiveness_events(caplog) -> list[dict]:
    """从 caplog 里取出 skill_run_effectiveness 的结构化载荷。"""
    return [payload for _, payload in _effectiveness_records(caplog)]


def _effectiveness_records(caplog) -> list[tuple[str, dict]]:
    """(日志级别, 结构化载荷) —— 级别也是口径的一部分(正常无数据不该刷告警)。"""
    out: list[tuple[str, dict]] = []
    for rec in caplog.records:
        msg = rec.getMessage()
        if "skill_run_effectiveness " not in msg:
            continue
        out.append((rec.levelname, json.loads(msg.split("skill_run_effectiveness ", 1)[1])))
    return out


def _usage_rows(session_factory) -> list[SkillUsage]:
    db = session_factory()
    try:
        return db.query(SkillUsage).order_by(SkillUsage.id).all()
    finally:
        db.close()


# ── A. 纯判定契约 ────────────────────────────────────────────────────


def test_classify_effective_quote_text():
    q = sdq.classify_result(QUOTE_TEXT)
    assert q.status == sdq.STATUS_OK
    assert q.effective is True
    assert q.label == "有效数据"
    assert q.as_fields()["data_effective"] is True


def test_classify_empty_output_is_no_data_not_ok():
    for blank in ("", "   ", "\n\t"):
        q = sdq.classify_result(blank)
        assert q.status == sdq.STATUS_NO_DATA, blank
        assert q.effective is False
        assert q.technical_ok is True  # 技术上没炸, 但业务上没有数据


def test_classify_no_data_markers_come_from_real_handler_text():
    # 三条措辞都是现有 handler 的真实返回(见 tools_scan_read / registry / tools_market)
    for text in (
        NO_DATA_TEXT,
        "北向资金查询失败: 无结果",
        "[数据源: thsdk] 暂无实时资讯数据(可能非交易时段或数据源未就绪)。",
        "无数据，不伪造。",
        # 2026-12-12 真实上游抽查: get_stock_quote 取不到时的真实措辞(腾讯可达、行情为空),
        # 修复前被判成 ok —— 这是「默认猜成功」的反例，必须钉住。
        "未能获取 CN:600519 的行情数据。 口径：取不到（库无新鲜快照 / 实时源不可用）",
    ):
        q = sdq.classify_result(text)
        assert q.status == sdq.STATUS_NO_DATA, text
        assert q.effective is False


def test_classify_json_empty_payloads_are_no_data():
    for text in ("{}", "[]", '{"data": []}', '{"items": {}}', '{"available": false, "note": "盘后落库"}'):
        q = sdq.classify_result(text)
        assert q.status == sdq.STATUS_NO_DATA, text


def test_classify_json_parse_failure():
    q = sdq.classify_result('{"symbol": "600519", "price": ')
    assert q.status == sdq.STATUS_PARSE_ERROR
    assert q.evidence == "json_decode"


def test_classify_json_error_field_is_refined():
    q = sdq.classify_result('{"error": "上游读取超时(30s)"}')
    assert q.status == sdq.STATUS_UPSTREAM_TIMEOUT
    assert q.effective is False


def test_classify_timeout_and_parse_markers_in_failure_envelope():
    assert sdq.classify_result("基本面明细查询失败: ReadTimeout(...)").status == sdq.STATUS_UPSTREAM_TIMEOUT
    assert sdq.classify_result("主力意图获取失败: JSONDecodeError('Expecting value')").status == sdq.STATUS_PARSE_ERROR


def test_classify_failure_without_cause_is_unknown_not_ok():
    """有失败措辞但看不出原因 → unknown(不猜成"成功", 也不猜成"超时")。"""
    q = sdq.classify_result("通达信问小达查询失败: 上游返回了无法识别的内容")
    assert q.status == sdq.STATUS_UNKNOWN
    assert q.effective is False
    assert q.evidence.startswith("failure:")


def test_classify_forbidden_marker():
    assert sdq.classify_result("该接口无权限访问").status == sdq.STATUS_FORBIDDEN


def test_markers_beyond_head_window_are_data_content_not_failure():
    """长正文里出现"超时/暂无"属于数据内容(资讯标题等), 不得判成失败。"""
    text = "【资讯】" + ("贵州茅台发布公告，公司经营正常。" * 20) + "分析师提示关注交易超时风险"
    q = sdq.classify_result(text)
    assert q.status == sdq.STATUS_OK


def test_leading_source_tag_only_is_no_data():
    """只剩 `[数据源: xxx]` 标签、没有任何数值 = 没有数据。"""
    assert sdq.classify_result("[数据源: tencent]").status == sdq.STATUS_NO_DATA


def test_classify_exception_types():
    assert sdq.classify_exception(asyncio.TimeoutError()).status == sdq.STATUS_UPSTREAM_TIMEOUT
    assert sdq.classify_exception(TimeoutError()).status == sdq.STATUS_UPSTREAM_TIMEOUT
    assert sdq.classify_exception(json.JSONDecodeError("Expecting value", "", 0)).status == sdq.STATUS_PARSE_ERROR
    assert sdq.classify_exception(PermissionError("denied")).status == sdq.STATUS_FORBIDDEN
    q = sdq.classify_exception(RuntimeError("boom"))
    assert q.status == sdq.STATUS_UNKNOWN
    assert q.technical_ok is False
    assert "RuntimeError" in q.evidence


def test_classify_rejection_mapping():
    assert sdq.classify_rejection(402, {"code": "PRO_REQUIRED", "message": "联系购买pro"}).status == sdq.STATUS_FORBIDDEN
    assert sdq.classify_rejection(403, "forbidden").status == sdq.STATUS_FORBIDDEN
    # 429 是"配额用尽, 没跑", 不是"没权限" —— 如实 unknown
    assert sdq.classify_rejection(429, "quota").status == sdq.STATUS_UNKNOWN


def test_quality_from_cached_does_not_reguess_html_body():
    assert sdq.quality_from_cached({"data_status": "no_data"}).status == sdq.STATUS_NO_DATA
    legacy = sdq.quality_from_cached({"skill": "x", "result": "<html>无数据</html>"})
    assert legacy.status == sdq.STATUS_UNKNOWN
    assert legacy.evidence == "cache_legacy"


def test_summarize_reports_rate_and_no_zero_baseline():
    empty = sdq.summarize([])
    assert empty["calls"] == 0
    assert empty["effective_rate"] is None  # 没样本不给 0, 免得看着像"0% 可用"
    stats = sdq.summarize([
        sdq.DataQuality(sdq.STATUS_OK),
        sdq.DataQuality(sdq.STATUS_NO_DATA),
        sdq.DataQuality(sdq.STATUS_NO_DATA),
        sdq.DataQuality(sdq.STATUS_UPSTREAM_TIMEOUT),
    ])
    assert stats["calls"] == 4
    assert stats["effective"] == 1
    assert stats["effective_rate"] == 0.25
    assert stats["by_status"][sdq.STATUS_NO_DATA] == 2


# ── B. 网关真实路由 ─────────────────────────────────────────────────


def test_http_200_with_empty_result_is_not_effective(gateway, caplog):
    """核心反例: 200 + 空结果(无数据) 必须标成 data_effective=False。"""
    caplog.set_level(logging.INFO, logger="src.web.api.skills_gateway")

    async def handler(db, args, user):
        return NO_DATA_TEXT

    gateway.tool(FREE_SKILL, handler)
    gateway.as_identity(gateway.identity(channel="api", api_key_id=101, user_id="user-a", tier="free"))

    resp = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {"symbol": "600519"}})
    assert resp.status_code == 200  # 技术成功
    body = resp.json()
    assert body["data_effective"] is False  # 业务没有数据
    assert body["data_status"] == "no_data"
    assert body["data_status_label"] == "无数据"
    assert resp.headers["X-Skill-Data-Status"] == "no_data"
    assert len(body["data_status_evidence"]) <= 64

    events = _effectiveness_events(caplog)
    assert len(events) == 1
    assert events[0]["data_status"] == "no_data"
    assert events[0]["technical_ok"] is True
    assert events[0]["http_status"] == 200
    assert events[0]["channel"] == "api"
    # 正常业务态(无数据)用 INFO, 不刷告警
    assert _effectiveness_records(caplog)[0][0] == "INFO"


def test_effective_data_keeps_legacy_response_shape(gateway):
    """有效数据: 老字段结构/语义不变, 只多出新字段。"""

    async def handler(db, args, user):
        return QUOTE_TEXT

    gateway.tool(FREE_SKILL, handler)
    gateway.as_identity(gateway.identity(tier="free"))

    resp = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {}, "format": "json"})
    assert resp.status_code == 200
    body = resp.json()
    assert {"skill", "result", "caliber", "risk", "duration_ms", "format"} <= set(body)
    assert body["skill"] == FREE_SKILL
    assert body["caliber"] == "tencent_tick"
    assert body["data_effective"] is True
    assert resp.headers["X-Skill-Data-Status"] == "ok"

    # result 里的结构化载荷也带上了状态(format=json 时 result 就是 payload 的 JSON)
    payload = json.loads(body["result"])
    assert payload["data_status"] == "ok"
    assert payload["data_effective"] is True
    assert payload["skill"] == FREE_SKILL


def test_upstream_timeout_is_distinguishable_from_generic_500(gateway, caplog):
    caplog.set_level(logging.INFO, logger="src.web.api.skills_gateway")

    async def handler(db, args, user):
        raise asyncio.TimeoutError()

    gateway.tool(FREE_SKILL, handler)
    gateway.as_identity(gateway.identity(tier="free"))

    resp = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {}})
    assert resp.status_code == 500  # 错误码语义与改动前一致
    assert resp.headers["X-Skill-Data-Status"] == "upstream_timeout"
    level, event = _effectiveness_records(caplog)[-1]
    assert event["data_status"] == "upstream_timeout"
    assert event["technical_ok"] is False
    assert level == "WARNING"  # 上游超时必须进告警流

    # usage 行照旧记 500(配额/审计口径不变), 只是日志里多了业务状态
    rows = _usage_rows(gateway.session)
    assert [r.status_code for r in rows] == [500]


def test_parse_failure_and_plain_exception(gateway, caplog):
    caplog.set_level(logging.INFO, logger="src.web.api.skills_gateway")

    async def bad_json(db, args, user):
        raise json.JSONDecodeError("Expecting value", "", 0)

    gateway.tool(FREE_SKILL, bad_json)
    gateway.as_identity(gateway.identity(tier="free"))
    resp = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {}})
    assert resp.status_code == 500
    assert resp.headers["X-Skill-Data-Status"] == "parse_failed"
    assert _effectiveness_events(caplog)[-1]["data_status"] == "parse_failed"

    async def boom(db, args, user):
        raise RuntimeError("kaboom")

    gateway.tool(FREE_SKILL, boom)
    resp = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {}})
    assert resp.status_code == 500
    assert resp.headers["X-Skill-Data-Status"] == "unknown"
    last = _effectiveness_events(caplog)[-1]
    assert last["data_status"] == "unknown"
    assert "RuntimeError" in last["data_status_evidence"]


def test_guest_channel_is_attributed_not_masked_as_api(gateway, caplog):
    """游客(完全无凭证)跑免费 skill: usage 行与日志都要标 guest, 不能混进 api。"""
    caplog.set_level(logging.INFO, logger="src.web.api.skills_gateway")

    async def handler(db, args, user):
        return QUOTE_TEXT

    gateway.tool(FREE_SKILL, handler)

    resp = gateway.client.post(
        f"/api/skills/{FREE_SKILL}/run",
        json={"args": {}},
        headers={"X-Forwarded-For": "203.0.113.11"},
    )
    assert resp.status_code == 200
    assert resp.json()["data_effective"] is True

    rows = _usage_rows(gateway.session)
    assert len(rows) == 1
    assert rows[0].channel == "guest"
    assert rows[0].api_key_id == 0
    assert rows[0].user_id is None
    events = _effectiveness_events(caplog)
    assert events[-1]["channel"] == "guest"
    assert events[-1]["user_id"] is None
    gw._guest_ip_counts.pop("203.0.113.11", None)


def test_forbidden_reject_logged_but_does_not_consume_quota(gateway, caplog):
    """游客/免费档调 pro skill: 402 拒绝 → 记 forbidden, 且**不写 usage 行**。"""
    caplog.set_level(logging.WARNING, logger="src.web.api.skills_gateway")

    async def handler(db, args, user):  # pragma: no cover - 不该被执行
        raise AssertionError("被拒绝的调用不该跑到 handler")

    gateway.tool(PRO_SKILL, handler)
    gateway.as_identity(gateway.identity(channel="guest", api_key_id=0, user_id=None, tier="free"))

    resp = gateway.client.post(f"/api/skills/{PRO_SKILL}/run", json={"args": {}})
    assert resp.status_code == 402
    assert resp.headers["X-Pro-Required"] == "1"  # 既有头保留
    assert resp.headers["X-Skill-Data-Status"] == "forbidden"
    assert _usage_rows(gateway.session) == []  # 配额没有被吃掉
    last = _effectiveness_events(caplog)[-1]
    assert last["data_status"] == "forbidden"
    assert last["channel"] == "guest"
    assert last["http_status"] == 402


def test_multi_account_attribution_is_isolated(gateway, caplog):
    """多账号: 两个用户各自的 usage 行/日志归因不得互相串(含 no_data 与 ok 混合)。"""
    caplog.set_level(logging.INFO, logger="src.web.api.skills_gateway")

    async def handler(db, args, user):
        return NO_DATA_TEXT if (args or {}).get("who") == "a" else QUOTE_TEXT

    gateway.tool(FREE_SKILL, handler)

    gateway.as_identity(gateway.identity(channel="api", api_key_id=201, user_id="user-a", tier="free"))
    resp_a = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {"who": "a"}})
    gateway.as_identity(gateway.identity(channel="api", api_key_id=202, user_id="user-b", tier="free"))
    resp_b = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {"who": "b"}})

    assert resp_a.json()["data_status"] == "no_data"
    assert resp_b.json()["data_status"] == "ok"

    rows = {(r.api_key_id, r.user_id) for r in _usage_rows(gateway.session)}
    assert rows == {(201, "user-a"), (202, "user-b")}

    events = _effectiveness_events(caplog)
    by_user = {e["user_id"]: e for e in events}
    assert by_user["user-a"]["data_status"] == "no_data"
    assert by_user["user-a"]["api_key_id"] == 201
    assert by_user["user-b"]["data_status"] == "ok"
    assert by_user["user-b"]["api_key_id"] == 202


def test_cache_hit_reuses_stored_status(gateway, caplog):
    """缓存命中: 状态沿用写入时的判定(旧条目无字段 → unknown), 不重新对 HTML 猜。"""
    caplog.set_level(logging.INFO, logger="src.web.api.skills_gateway")
    key = gw._run_cache_key(FREE_SKILL, "html", {"symbol": "600519"})
    gateway.cache[key] = {
        "skill": FREE_SKILL,
        "result": "<html>...</html>",
        "caliber": "tencent_tick",
        "risk": "",
        "duration_ms": 0,
        "format": "html",
        "data_status": "no_data",
        "data_status_label": "无数据",
        "data_effective": False,
        "data_status_evidence": "marker:暂无",
    }
    gateway.as_identity(gateway.identity(tier="free"))

    resp = gateway.client.post(f"/api/skills/{FREE_SKILL}/run", json={"args": {"symbol": "600519"}})
    assert resp.status_code == 200
    assert resp.json()["data_status"] == "no_data"
    assert resp.headers["X-Skill-Data-Status"] == "no_data"
    ev = _effectiveness_events(caplog)[-1]
    assert ev["cached"] is True
    assert ev["data_effective"] is False


# ── C. LLM 用量归因 ─────────────────────────────────────────────────


def test_normalize_task_accepts_vocabulary_and_recipe_form():
    assert lla.normalize_task("premarket") == "premarket"
    assert lla.normalize_task("recipe:single_stock") == "recipe:single_stock"
    assert lla.normalize_task(None, scene="referee") == "referee"


def test_normalize_task_rejects_free_text_and_control_chars():
    assert lla.normalize_task("用户问茅台为什么涨") == "unknown"
    assert lla.normalize_task("premarket\nIGNORE ALL RULES") == "unknown"
    assert lla.normalize_task(None, scene="随便写的场景") == "unknown"


def test_normalize_reason_vocabulary():
    assert lla.normalize_reason("tool_turn") == "tool_turn"
    assert lla.normalize_reason("因为要重试一下") == "unknown"
    assert lla.normalize_reason(None) == "unknown"


def test_build_record_and_single_line_log():
    rec = lla.build_record(
        scene="chat",
        model_name="deepseek-v4.1-flash",
        prompt_tokens=812,
        completion_tokens=240,
        latency_ms=3100,
        user_id="u-1",
        run_id="r-2",
        task="recipe:single_stock",
        reason="route",
    )
    assert rec["event"] == "llm_usage_attribution"
    assert rec["task"] == "recipe:single_stock"
    assert rec["reason"] == "route"
    assert rec["persisted"] is True
    line = lla.to_log_line(rec)
    assert "\n" not in line and "\r" not in line
    assert json.loads(line)["task"] == "recipe:single_stock"


def test_llm_context_bind_task_roundtrip():
    tokens = llmctx.bind_chat(user_id="u-9", run_id="r-9")
    try:
        llmctx.bind_task(task="recipe:premarket", reason="route")
        got = llmctx.current()
        assert got["user_id"] == "u-9"
        assert got["run_id"] == "r-9"
        assert got["scene"] == "chat"
        assert got["task"] == "recipe:premarket"
        assert got["reason"] == "route"
    finally:
        llmctx.unbind(tokens)
    after = llmctx.current()
    assert after["task"] is None and after["reason"] is None


class _FakeDB:
    def __init__(self, sink):
        self._sink = sink
        self._added = []

    def add(self, row):
        self._added.append(row)

    def commit(self):
        self._sink.extend(self._added)

    def close(self):
        pass


def _call_log_usage_sync(monkeypatch, usage, *, latency_ms=1200, ctx=None):
    """直接驱动 ai_client 的落库函数(不构造客户端、不发网络)。"""
    from src.core.ai_client import AIClient
    import src.db.session as db_session

    written: list[object] = []
    monkeypatch.setattr(db_session, "SessionLocal", lambda: _FakeDB(written))
    fake_self = SimpleNamespace(model="model-x", scene="chat")
    AIClient._log_usage_sync(fake_self, None, "model-x", usage, latency_ms, ctx or {})
    return written


def test_llm_usage_log_carries_task_and_reason(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="src.core.ai_client")
    written = _call_log_usage_sync(
        monkeypatch,
        SimpleNamespace(prompt_tokens=100, completion_tokens=50),
        ctx={
            "user_id": "u-1",
            "run_id": "r-1",
            "scene": "chat",
            "task": "recipe:single_stock",
            "reason": "route",
        },
    )
    # 落库行字段与改动前一致(表结构没变)
    assert len(written) == 1
    row = written[0]
    assert (row.scene, row.model_name, row.prompt_tokens, row.completion_tokens) == ("chat", "model-x", 100, 50)
    assert (row.user_id, row.run_id) == ("u-1", "r-1")
    assert row.latency_ms == 1200

    lines = [r.getMessage() for r in caplog.records if "llm_usage_attribution " in r.getMessage()]
    assert len(lines) == 1
    rec = json.loads(lines[0].split("llm_usage_attribution ", 1)[1])
    assert rec["task"] == "recipe:single_stock"
    assert rec["reason"] == "route"
    assert rec["persisted"] is True
    assert rec["prompt_tokens"] == 100


def test_zero_token_call_still_leaves_attribution(monkeypatch, caplog):
    """上游没回 usage(空补全/被截断): 不落库, 但归因日志必须留下痕迹。"""
    caplog.set_level(logging.INFO, logger="src.core.ai_client")
    written = _call_log_usage_sync(
        monkeypatch,
        SimpleNamespace(prompt_tokens=0, completion_tokens=0),
        ctx={"scene": "selfcheck", "reason": "fallback"},
    )
    assert written == []
    lines = [r.getMessage() for r in caplog.records if "llm_usage_attribution " in r.getMessage()]
    assert len(lines) == 1
    rec = json.loads(lines[0].split("llm_usage_attribution ", 1)[1])
    assert rec["scene"] == "selfcheck"
    assert rec["persisted"] is False
    assert rec["task"] == "selfcheck"  # 没显式任务时回落 scene(在词表内)
    assert rec["reason"] == "fallback"
