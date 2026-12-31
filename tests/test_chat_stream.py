"""聊天流式输出测试(2026-08-13)。

覆盖:
1. POST /api/chat/conversations/{id}/messages/stream — SSE 事件逐条到达:
   stage(工具执行提示) → delta(正文打字机) → done(落库完成)
2. 最终 AI 回复全文落库 chat_messages(与 send_message 一致)
3. 非流式 POST /messages 向后兼容(行为不变)
4. 对话不存在 → 流式 error 事件

AI 客户端全部 mock, 不触网; 工具执行 mock, 不触数据源。
"""
import json

import pytest
from fastapi.testclient import TestClient

from src.web.api import chat as chat_api
from src.web.database import SessionLocal
from src.web.models import ChatConversation, ChatMessage

FINAL_TEXT = "这是模拟的流式回复正文，包含主力资金流向结论。"


class _FakeToolCall:
    def __init__(self, name: str, arguments: str):
        self.id = "call_1"
        self.function = type("F", (), {"name": name, "arguments": arguments})()


class _FakeMsg:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _FakeAIClient:
    """脚本化 AI 客户端: 第1次返回 tool call(get_capital_flow), 第2次返回最终正文。"""

    def __init__(self):
        self.calls = 0

    async def chat_with_tools(self, messages, tools, temperature=0.5):
        self.calls += 1
        if self.calls == 1:
            return _FakeMsg(
                content=None,
                tool_calls=[_FakeToolCall("get_capital_flow", '{"symbol": "600519"}')],
            )
        return _FakeMsg(content=FINAL_TEXT, tool_calls=None)

    async def chat_with_tools_stream(self, messages, tools, temperature=0.5):
        """U1 真流式脚本: 第1次给工具调用, 第2次分块流式产出最终正文。"""
        self.calls += 1
        if self.calls == 1:
            yield "tool_calls", _FakeMsg(
                content=None,
                tool_calls=[_FakeToolCall("get_capital_flow", '{"symbol": "600519"}')],
            )
            return
        for part in (FINAL_TEXT[:12], FINAL_TEXT[12:]):
            yield "delta", part

    async def chat_multi(self, messages, temperature=0.4):
        return "fallback reply"


@pytest.fixture()
def client(monkeypatch):
    # 登录限流(敏感路径 20/min/IP)在测试进程内跨文件累计 → 合跑 429, 单测关闭
    monkeypatch.setattr("src.web.middleware.RATE_LIMIT_ENABLED", False)
    # 0.6 删除固定默认密码后: 用 env 确定性引导 owner(bootstrap 在请求期惰性执行)
    monkeypatch.setenv("AUTH_USERNAME", "admin")
    monkeypatch.setenv("AUTH_PASSWORD", "chat-stream-0606")
    from src.web.database import SessionLocal
    from src.web.models import User

    db = SessionLocal()
    try:
        from tests.conftest import purge_users

        purge_users(db, only_username="admin")
        db.commit()
    finally:
        db.close()

    from src.web.app import app

    # 统一替换 AI 客户端工厂 + 工具执行(不触网/不触数据源)
    monkeypatch.setattr(chat_api, "_get_ai_client", lambda db, model_id=None, user=None: _FakeAIClient())

    async def _fake_execute_tool(db, name, args, user=None):
        return f"工具 {name} 返回: 主力净流入 +1.2亿"

    monkeypatch.setattr(chat_api, "_execute_tool", _fake_execute_tool)
    client = TestClient(app)
    # 2026-11-18: settings 在 import 期缓存, 本进程若有更早的文件先导入了 settings,
    # AUTH_PASSWORD 就不会生效, bootstrap 造出的 admin 密码与本用例不符 → 401。
    # 这里不赌 bootstrap, 直接把 owner 的 hash 设成本用例的密码。
    from src.web.api.auth import hash_password

    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        if admin is None:
            import uuid

            admin = User(
                id=str(uuid.uuid4()),
                username="admin",
                password_hash=hash_password("chat-stream-0606"),
                role="owner",
                permissions=[],
                provider="local",
                is_active=True,
                token_version=1,
            )
            db.add(admin)
        else:
            admin.password_hash = hash_password("chat-stream-0606")
            admin.is_active = True
        db.commit()
    finally:
        db.close()
    return client


@pytest.fixture(autouse=True)
def _cleanup_test_conversations():
    """清理本测试创建的对话/消息, 避免污染本地库。"""
    yield
    db = SessionLocal()
    try:
        convs = db.query(ChatConversation).filter(ChatConversation.title.like("流式测试%")).all()
        for c in convs:
            db.query(ChatMessage).filter(ChatMessage.conversation_id == c.id).delete()
            db.delete(c)
        db.commit()
    finally:
        db.close()


def _login(client) -> str:
    r = client.post("/api/auth/login", json={"username": "admin", "password": "chat-stream-0606"})
    assert r.status_code == 200, r.text
    return r.json()["data"]["token"]


def _create_conversation(client, token) -> int:
    r = client.post(
        "/api/chat/conversations",
        headers={"Authorization": f"Bearer {token}"},
        json={"stock_symbol": None, "stock_market": None},
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


def _parse_sse_events(lines):
    """把 iter_lines 输出解析成 [(event, payload_dict), ...]。"""
    events = []
    current_event = None
    data_lines = []
    for line in lines:
        if line == "":
            if current_event is not None and data_lines:
                payload = json.loads("\n".join(data_lines))
                events.append((current_event, payload))
            current_event = None
            data_lines = []
        elif line.startswith("event:"):
            current_event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:"):].strip())
    if current_event is not None and data_lines:
        payload = json.loads("\n".join(data_lines))
        events.append((current_event, payload))
    return events


def test_same_question_twice_has_distinct_persisted_run_ids(client):
    token = _login(client)
    conv_id = _create_conversation(client, token)
    headers = {"Authorization": f"Bearer {token}"}
    run_ids = []
    for _ in range(2):
        with client.stream("POST", f"/api/chat/conversations/{conv_id}/messages/stream", headers=headers, json={"content": "流式测试 相同问题"}) as response:
            assert response.status_code == 200
            events = _parse_sse_events(list(response.iter_lines()))
        done = [payload for event, payload in events if event == 'done']
        assert len(done) == 1
        assert done[0]['run_id']
        run_ids.append(done[0]['run_id'])
    assert len(set(run_ids)) == 2
    detail = client.get(f"/api/chat/conversations/{conv_id}", headers=headers)
    assert detail.status_code == 200
    messages = detail.json()['data']['messages']
    assert [m['run_id'] for m in messages if m['role'] == 'assistant'] == run_ids


def test_pipeline_interruption_returns_safe_error_without_assistant_message(client, monkeypatch):
    class Interrupted:
        async def chat_with_tools_stream(self, *args, **kwargs):
            yield "delta", "未完成的分析"
            raise TimeoutError("request_id=PRIVATE upstream failure")

    monkeypatch.setattr(chat_api, "_get_ai_client", lambda *a, **kw: Interrupted())
    token = _login(client)
    cid = _create_conversation(client, token)
    headers = {"Authorization": f"Bearer {token}"}
    with client.stream("POST", f"/api/chat/conversations/{cid}/messages/stream",
                       headers=headers, json={"content": "流式测试 全景诊断 600111 和 002050"}) as response:
        events = _parse_sse_events(list(response.iter_lines()))
    assert events[-1][0] == "error" and events[-1][1]["code"] == "stream_interrupted"
    assert "未完成的分析" in str(events) and "PRIVATE" not in str(events)
    assert not any(kind == "done" for kind, _ in events)
    history = client.get(f"/api/chat/conversations/{cid}", headers=headers).json()["data"]["messages"]
    assert [m["role"] for m in history] == ["user"]


def test_pipeline_history_has_same_evidence_and_numeric_warnings(client, monkeypatch):
    class Analyst:
        async def chat_with_tools_stream(self, *args, **kwargs):
            yield "delta", "600111 收盘 18.76 元\n002050 收盘 18.76 元"

    async def execute(db, name, args, user=None):
        return "收盘 12.34 元" if args["symbol"] == "600111" else "收盘 18.76 元"

    monkeypatch.setattr(chat_api, "_execute_tool", execute)
    monkeypatch.setattr(chat_api, "_get_ai_client", lambda *a, **kw: Analyst())
    token = _login(client)
    cid = _create_conversation(client, token)
    headers = {"Authorization": f"Bearer {token}"}
    with client.stream("POST", f"/api/chat/conversations/{cid}/messages/stream",
                       headers=headers, json={"content": "流式测试 全景诊断 600111 和 002050"}) as response:
        events = _parse_sse_events(list(response.iter_lines()))
    kind, reply = events[-1]
    assert kind == "done" and "数字对账" in reply["content"]
    assert reply["evidence_audit"]["unverified"]
    assert {r["symbol"] for r in reply["evidence"]} == {"600111", "002050"}
    assert sum(r["status"] == "ok" for r in reply["evidence"]) == 14
    matches = [r for r in reply["evidence"] if r.get("matched_claims")]
    assert len(matches) == 1 and matches[0]["symbol"] == "002050"
    assert "18.76元" in matches[0]["matched_claims"][0]
    history = client.get(f"/api/chat/conversations/{cid}", headers=headers).json()["data"]["messages"]
    for key in ("evidence", "evidence_audit", "content"):
        assert history[-1][key] == reply[key]


def test_stream_events_arrive_incrementally(client):
    """SSE 事件逐条到达: stage(工具提示) → delta(打字机) → done(落库)。"""
    token = _login(client)
    conv_id = _create_conversation(client, token)
    headers = {"Authorization": f"Bearer {token}"}

    with client.stream(
        "POST",
        f"/api/chat/conversations/{conv_id}/messages/stream",
        headers=headers,
        json={"content": "流式测试：600519 主力资金流向如何？"},
    ) as r:
        assert r.status_code == 200, r.text
        assert r.headers.get("content-type", "").startswith("text/event-stream")
        lines = list(r.iter_lines())

    events = _parse_sse_events(lines)
    kinds = [e[0] for e in events]
    # 事件顺序: 先 stage, 中间 delta, 最后 done
    assert "stage" in kinds, f"缺少 stage 事件: {kinds}"
    assert "delta" in kinds, f"缺少 delta 事件: {kinds}"
    assert kinds[-1] == "done", f"最后一个事件应为 done: {kinds}"

    # 工具阶段提示文案(主力资金流向)
    stage_msgs = [e[1]["message"] for e in events if e[0] == "stage"]
    assert any("主力资金流向" in m for m in stage_msgs), f"缺少资金流向阶段提示: {stage_msgs}"

    # 打字机: 多个 delta 拼接 == 最终正文
    delta_content = "".join(e[1]["content"] for e in events if e[0] == "delta")
    assert delta_content == FINAL_TEXT, f"delta 拼接不符: {delta_content!r}"

    # done 携带完整消息
    done_payload = events[-1][1]
    assert done_payload["content"] == FINAL_TEXT
    assert done_payload["role"] == "assistant"
    assert done_payload["id"] > 0

    # 最终回复已落库(与 send_message 一致)
    db = SessionLocal()
    try:
        rows = (
            db.query(ChatMessage)
            .filter(ChatMessage.conversation_id == conv_id)
            .order_by(ChatMessage.id.asc())
            .all()
        )
        roles = [m.role for m in rows]
        assert roles == ["user", "assistant"], f"落库消息角色不符: {roles}"
        assert rows[-1].content == FINAL_TEXT
    finally:
        db.close()


def test_non_stream_endpoint_backward_compatible(client):
    """非流式 POST /messages 行为不变: 返回 JSON 消息且落库。"""
    token = _login(client)
    conv_id = _create_conversation(client, token)
    headers = {"Authorization": f"Bearer {token}"}

    r = client.post(
        f"/api/chat/conversations/{conv_id}/messages",
        headers=headers,
        json={"content": "流式测试：简单问题"},
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["role"] == "assistant"
    assert data["content"] == FINAL_TEXT

    db = SessionLocal()
    try:
        rows = (
            db.query(ChatMessage)
            .filter(ChatMessage.conversation_id == conv_id)
            .order_by(ChatMessage.id.asc())
            .all()
        )
        assert [m.role for m in rows] == ["user", "assistant"]
        assert rows[-1].content == FINAL_TEXT
    finally:
        db.close()


def test_stream_unknown_conversation_returns_error_event(client):
    """对话不存在 → 流式 error 事件(不抛 500)。"""
    token = _login(client)
    headers = {"Authorization": f"Bearer {token}"}

    with client.stream(
        "POST",
        "/api/chat/conversations/999999/messages/stream",
        headers=headers,
        json={"content": "流式测试：不存在"},
    ) as r:
        assert r.status_code == 200
        lines = list(r.iter_lines())

    events = _parse_sse_events(lines)
    assert events and events[0][0] == "error"
    assert "不存在" in events[0][1]["message"]
