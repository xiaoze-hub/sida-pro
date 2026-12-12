import asyncio
from types import SimpleNamespace

import pytest

from src.core.ai_client import AIClient


URL = "https://opencode.ai/zen/go/v1"


def test_recreated_client_same_conversation_is_stable() -> None:
    from src.core import ai_client

    def headers(uid: int, cid: int) -> dict:
        client = AIClient(URL, "test", "model")
        ai_client.bind_conversation(client, uid, cid)
        return client.client.default_headers

    one = headers(1, 9)
    assert one["x-opencode-session"] == headers(1, 9)["x-opencode-session"]
    assert len({headers(i, j)["x-opencode-session"] for i in range(1, 5) for j in (9, 10)}) == 8
    assert "SIDA-Pro" in one["User-Agent"]
    assert one["x-opencode-client"] == "sida-pro"
    other = AIClient("https://opencode.ai/zen/v1", "test")
    ai_client.bind_conversation(other, 1, 9)
    assert "x-opencode-session" not in other.client.default_headers


def test_sdk_transport_and_proxy_match() -> None:
    from openai import DefaultAsyncHttpxClient
    client = AIClient(URL, "test", proxy="http://127.0.0.1:1").client
    assert isinstance(client._client, DefaultAsyncHttpxClient.__bases__[0])
    import importlib
    transport = importlib.import_module(DefaultAsyncHttpxClient.__bases__[0].__module__.split(".")[0])
    assert isinstance(client.timeout, transport.Timeout)
    asyncio.run(client.close())


@pytest.mark.parametrize("status,code", [(401, "auth"), (402, "billing"), (403, "forbidden"), (429, "rate_limit"), (503, "upstream")])
def test_no_second_channel_on_failure(status: int, code: str) -> None:
    from src.core import model_contract

    calls = []
    async def fail(**kwargs: object) -> None:
        calls.append(kwargs)
        exc = RuntimeError("do not reflect")
        exc.status_code = status
        raise exc
    client = SimpleNamespace(model="m", client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail))))
    result = asyncio.run(model_contract.check(client))
    assert len(calls) == 1 and result["tools"] == code
    assert "do not reflect" not in str(result)
    assert result["stream"] == result["structured"] == "not_tested"


def test_capability_endpoint_checks_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.web.api import providers
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.web.api.auth import get_current_user
    from src.web.database import get_db

    app = FastAPI()
    app.include_router(providers.router)
    db = SimpleNamespace()
    db.query = lambda *args: db
    db.filter = lambda *args: db
    db.first = lambda: SimpleNamespace(service_id=1, model="model", base_url=URL, api_key="test")
    app.dependency_overrides[get_db] = lambda: db
    who = SimpleNamespace(role="member", username="member", permissions={}, id=2, is_active=True)
    app.dependency_overrides[get_current_user] = lambda: who
    seen = []

    class Stream:
        async def __aiter__(self):
            for part, stop in [('{"ok":', None), ("true}", "stop")]:
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=part), finish_reason=stop)])

        async def close(self) -> None:
            pass

    async def create(**kwargs):
        seen.append(kwargs)
        if kwargs.get("stream"):
            return Stream()
        tool = SimpleNamespace(id="1", function=SimpleNamespace(name="ping", arguments='{"ok":true}'))
        msg = SimpleNamespace(tool_calls=[tool], content='{"ok":1}')
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    async def close() -> None:
        pass
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)
    monkeypatch.setattr(providers, "AIClient", lambda **kw: SimpleNamespace(client=sdk, model="model"))
    http = TestClient(app)
    path = "/models/1/compatibility"
    assert http.post(path).status_code == 403 and not seen
    who.role = "owner"
    result = http.post(path).json()
    assert result["checks"] == {"tools": "ok", "stream": "ok", "structured": "invalid"}
    assert not result["ok"] and len(seen) == 3
    assert all(r["model"] == "model" for r in seen)
    assert seen[2]["response_format"]["type"] == "json_schema"


def test_denied_or_failed_scene_never_picks_another_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException
    from src.web.api import chat
    from src.core import ai_client

    def unavailable(*args: object, **kw: object) -> None:
        raise RuntimeError("private upstream details")

    user = SimpleNamespace(id=1, username="user", role="member", permissions={})
    monkeypatch.setattr(ai_client, "get_model_for_scene", unavailable)
    with pytest.raises(HTTPException) as caught:
        chat._get_ai_client(object(), user=user)
    assert caught.value.status_code == 503
    user.permissions = {"model_access": {"mode": "granted", "model_ids": [7]}}
    with pytest.raises(HTTPException) as caught:
        chat._get_ai_client(object(), 8, user=user)
    assert caught.value.status_code == 403
