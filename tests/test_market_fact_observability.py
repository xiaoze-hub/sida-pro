"""观测列真实落库：网关业务状态 + LLM 场景任务（SQLite 隔离库）。"""
from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import text


def _clear():
    from src.db.session import SessionLocal

    with SessionLocal() as db:
        db.execute(text("DELETE FROM skill_usage"))
        db.execute(text("DELETE FROM llm_usage"))
        db.commit()


def test_skill_usage_persists_data_status_and_evidence():
    from src.db.session import SessionLocal
    from src.web.api.skills_gateway import _log_usage
    from src.web.models import SkillUsage

    _clear()
    with SessionLocal() as db:
        _log_usage(db, 7, "get_quote", 200, 12, channel="api", user_id="u1",
                   data_status="no_data", data_status_evidence="no_data_marker")
        row = db.query(SkillUsage).order_by(SkillUsage.id.desc()).first()
        assert row is not None
        assert (row.data_status, row.data_status_evidence) == ("no_data", "no_data_marker")

        # 旧调用方不传新字段 → NULL，而不是被补成 "ok"
        _log_usage(db, 7, "get_quote", 200, 12)
        legacy = db.query(SkillUsage).order_by(SkillUsage.id.desc()).first()
        assert legacy.data_status is None and legacy.data_status_evidence is None


def test_llm_usage_persists_task_and_reason():
    from src.core.ai_client import AIClient
    from src.db.session import SessionLocal
    from src.web.models import LLMUsage

    _clear()
    stub = SimpleNamespace(scene="chat", model="test-model")
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    AIClient._log_usage_sync(stub, "chat", "test-model", usage, 100,
                             {"user_id": "u1", "run_id": "r1", "task": "market_overview", "reason": "user_ask"})

    with SessionLocal() as db:
        row = db.query(LLMUsage).order_by(LLMUsage.id.desc()).first()
        assert row is not None
        assert (row.task, row.reason) == ("market_overview", "user_ask")
        assert (row.prompt_tokens, row.completion_tokens) == (10, 5)
