from uuid import UUID

import pytest

from src.core.ai_client import AIClient


@pytest.mark.parametrize("path", ["inference/go/openai/v1", "zen/go/v1/"])
def test_go_session_is_stable_and_client_scoped(path):
    url = f"https://opencode.ai/{path}"
    first, second = (AIClient(url, "test").client for _ in range(2))
    session = first.default_headers.get("x-opencode-session")
    assert session and UUID(session).version == 4
    assert first.default_headers["x-opencode-session"] == session
    assert second.default_headers["x-opencode-session"] != session


@pytest.mark.parametrize("url", [
    "https://opencode.ai/inference/openai/v1",
    "https://opencode.ai.example.org/inference/go/openai/v1",
    "https://api.openai.com/v1",
])
def test_other_routes_are_unchanged(url):
    client = AIClient(url, "test").client
    assert str(client.base_url).rstrip("/") == url
    assert "x-opencode-session" not in client.default_headers
