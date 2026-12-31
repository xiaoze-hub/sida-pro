"""并行诊断端到端离线回归，独立连接模拟多 worker。"""
from __future__ import annotations

import asyncio
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from src.core import copilot_quota, copilot_runtime, fact_pack
from src.db.models import Base, ChatMessage, CopilotRun, User
from src.web.api import chat, copilot_jobs, copilot_workbench as wb


OWNER = SimpleNamespace(id="u1", role="member", permissions={})
OTHER = SimpleNamespace(id="u2", role="member", permissions={})


@pytest.fixture(scope="module")
def schema_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("parallel") / "schema.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    return path


@pytest.fixture()
def sessions(schema_file, tmp_path, monkeypatch):
    path = tmp_path / "parallel.db"
    shutil.copyfile(schema_file, path)
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    factory = sessionmaker(bind=engine, autoflush=False)
    with factory() as db:
        db.add_all(User(id=uid, username=uid, password_hash="offline") for uid in ("u1", "u2"))
        db.commit()
    for path in ("src.db.session", "src.web.database", "src.harness.trace", "src.web.api.chat"):
        monkeypatch.setattr(path + ".SessionLocal", factory)
    monkeypatch.setattr("src.harness.pipeline._names_to_codes", lambda _: [])
    monkeypatch.setattr(copilot_quota, "MAX_ACTIVE_RUNS_PER_USER", 2)
    monkeypatch.setattr(fact_pack, "build_copilot_brief", lambda symbol, **kw: {
        "quote": {"close": 15.33 if symbol == "600111" else 28.53, "source": "mock-source"},
        "as_of": "2026-01-05T10:30:00+08:00",
    })
    yield factory
    engine.dispose()


def submit(*questions, key="submission", user=OWNER, budget=None):
    items = [wb.ParallelItem(question=q) for q in (questions or ["600111 全景诊断", "002050 全景诊断"])]
    return asyncio.run(wb.submit_parallel(wb.ParallelBody(items=items, request_id=key, budget=budget), user))["run_id"]


def progress(sessions, run_id, user=OWNER):
    with sessions() as db:
        return wb.get_parallel(run_id, db, user)


def retry(run_id, revision=1, user=OWNER):
    return asyncio.run(wb.retry_parallel(run_id, wb.ParallelRetryBody(revision=revision), user))


@pytest.mark.parametrize("budget,expected", [(None, 6), (2, 2), (30, 13)])
def test_real_adapter_to_model(sessions, monkeypatch, budget, expected):
    prompts = []
    calls = []

    class OfflineAI:
        async def chat(self, system, question, **kwargs):
            prompts.append((fact_pack.current_pack(), system, question))
            return "结论：继续观察。"

    async def messages(db, conv, user, **kwargs):
        question = db.query(ChatMessage).filter_by(conversation_id=conv.id, role="user").one().content
        return [{"role": "user", "content": question}]

    async def tool(db, name, args, user):
        calls.append(args["symbol"])
        return f"{name} 指标有效，成交额放大，走势平稳。"

    monkeypatch.setattr(chat, "_build_ai_messages", messages)
    monkeypatch.setattr(chat, "_get_ai_client", lambda *a, **kw: OfflineAI())
    monkeypatch.setattr(chat, "_execute_tool", tool)
    monkeypatch.setattr(chat, "enforce_copilot_quota", lambda *a: None)
    run_id = submit(budget=budget)
    result = progress(sessions, run_id)
    assert len(prompts) == 2, result
    assert calls.count("600111") == calls.count("002050") == expected
    assert result["summary"]["tool_calls"] == expected * 2
    assert result["status"] == "ok", result
    summary = result["summary"]
    assert summary["all_same_as_of"] and summary["ok"] == 2
    assert not result["retryable"] and not summary["gaps"]
    for pack, system, question in prompts:
        assert pack["pack_id"] == summary["fact_pack_id"] and pack["as_of"] == summary["as_of"]
        assert pack["text"] in system and "15.33" in system and "28.53" in system
        assert "全景诊断" in question
        with pytest.raises(TypeError):
            pack["symbols"]["600111"]["price"] = 999
    assert fact_pack.current_pack() is None
    assert len({c["conversation_id"] for c in summary["children"]}) == 2
    assert all(c["conversation_id"] and c["recipe_id"] == "deep_diagnosis" for c in summary["children"])
    assert "mock-source" not in json.dumps(result)
    # 核心证据不够比较时即使调用均成功，也不能把拒答标成诊断完成。
    blocked = submit("全景诊断 600111 和 002050", key="blocked", budget=2)
    assert progress(sessions, blocked)["status"] == "failed"
    assert len(prompts) == 2


def test_partial_retries_only_failed_same_snapshot(sessions, monkeypatch):
    calls = []

    async def reply(*, conversation_id, body, user):
        pack = fact_pack.current_pack()
        calls.append((body.content, pack["pack_id"], pack["as_of"], conversation_id))
        if len(calls) == 2:
            raise RuntimeError("secret-token trace_id=upstream-private")
        return {"content": "回答", "evidence": [{"status": "ok"}, {"status": "budget_exhausted"}]}

    monkeypatch.setattr(chat, "send_message", reply)
    run_id = submit()
    state = progress(sessions, run_id)
    assert state["status"] == "partial" and state["retryable"] and state["revision"] == 1
    assert "secret-token" not in json.dumps(state)
    first, second = state["summary"]["children"]
    assert not first["retryable"] and second["retryable"]
    assert first["conversation_id"] and second["conversation_id"]
    with sessions() as db:
        assert "secret-token" not in db.query(CopilotRun).filter_by(run_id=second["run_id"]).one().error
    monkeypatch.setattr(fact_pack, "build_pack", lambda *a, **kw: pytest.fail("不得重取行情"))
    with ThreadPoolExecutor(max_workers=4) as workers:
        retries = list(workers.map(lambda _: retry(run_id), range(4)))
    assert all(item["run_id"] == run_id for item in retries)
    assert len(calls) == 3 and calls[1][:3] == calls[2][:3] and calls[0][1:3] == calls[2][1:3]
    state = progress(sessions, run_id)
    assert state["revision"] == 2 and state["status"] == "ok" and not state["retryable"]
    assert state["summary"]["children"][0] == first
    assert state["summary"]["children"][1]["run_id"] != second["run_id"]
    assert state["summary"]["all_same_as_of"]
    assert retry(run_id)["status"] == "ok" and len(calls) == 3
    with pytest.raises(HTTPException) as exc:
        retry(run_id, 2)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("evidence", [[], [{"status": "no_data"}], [{"status": "failed"}, {"status": "skipped"}]])
def test_no_valid_evidence_is_not_success(sessions, monkeypatch, evidence):
    async def reply(**kwargs):
        return {"content": "暂时没有数据", "evidence": evidence}

    monkeypatch.setattr(chat, "send_message", reply)
    state = progress(sessions, submit())
    assert state["status"] == "failed" and state["retryable"]
    assert state["summary"]["failed"] == 2
    assert all(c["conversation_id"] and "有效证据" in c["error"] for c in state["summary"]["children"])


def test_request_replay_quota_and_owner(sessions, monkeypatch):
    dispatch = []
    monkeypatch.setattr(wb, "_dispatch", lambda *args: dispatch.append(args))
    monkeypatch.setattr(copilot_quota, "MAX_ACTIVE_RUNS_PER_USER", 1)
    with ThreadPoolExecutor(max_workers=4) as workers:
        ids = list(workers.map(lambda _: submit(), range(4)))
    assert len(set(ids)) == len(dispatch) == 1
    with pytest.raises(HTTPException) as conflict:
        submit("600111 另一问题")
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as denied:
        submit(key="another")
    assert denied.value.status_code == 429
    assert submit(user=OTHER) != ids[0]
    assert len(dispatch) == 2
    for action in [lambda: progress(sessions, ids[0], OTHER), lambda: retry(ids[0], user=OTHER)]:
        with pytest.raises(HTTPException) as exc:
            action()
        assert exc.value.status_code == 404
    with sessions() as db:
        assert copilot_quota.active_run_count(db, "u1") == copilot_quota.active_run_count(db, "u2") == 1
        db.add_all([
            CopilotRun(user_id="u1", parent_run_id="absent", run_id="orphan", status="queued"),
            CopilotRun(user_id="u1", parent_run_id=dispatch[-1][1], run_id="foreign", status="queued"),
            CopilotRun(user_id="u1", run_id="standard", status="running"),
            CopilotRun(user_id="u1", parent_run_id="standard", run_id="normal", status="queued"),
        ])
        db.commit()
        assert copilot_quota.active_run_count(db, "u1") == 5


def test_missing_pack_coverage_cannot_be_retried_and_exceptions_stay_private(sessions, monkeypatch):
    monkeypatch.setattr(fact_pack, "build_copilot_brief", lambda **kw: {})
    async def reply(**kwargs):
        return {"content": "没有行情", "evidence": [{"status": "ok"}]}

    monkeypatch.setattr(chat, "send_message", reply)
    run_id = submit()
    state = progress(sessions, run_id)
    assert not state["retryable"] and state["status"] == "failed"
    assert not state["summary"]["all_same_as_of"]
    assert sorted(state["summary"]["missing"]) == ["002050", "600111"]
    assert all(c["conversation_id"] for c in state["summary"]["children"])
    with pytest.raises(HTTPException) as exc:
        retry(run_id)
    assert exc.value.status_code == 409


def test_no_pack_mixed_ids_legacy_and_owner_isolation(sessions, monkeypatch):
    monkeypatch.setattr(wb, "_child_executor", lambda uid: lambda **kw: {"tool_calls": 1})
    market_id = submit("今天大盘怎么样", key="market")
    assert not progress(sessions, market_id)["summary"]["all_same_as_of"]
    run_id = submit()
    with sessions() as db:
        child = db.query(CopilotRun).filter_by(parent_run_id=run_id).first()
        child.fact_pack_id = None
        db.add_all([
            CopilotRun(run_id="legacy", recipe="parallel", user_id="u1", status="failed", error="trace_id=private"),
            CopilotRun(run_id="mine", parent_run_id="legacy", user_id="u1", status="failed", error="token=private"),
            CopilotRun(run_id="theirs", parent_run_id="legacy", user_id="u2", question="private", status="ok"),
        ])
        db.commit()
        assert not progress(sessions, run_id)["summary"]["all_same_as_of"]
        child.fact_pack_id = "mismatched"
        db.commit()
    assert not progress(sessions, run_id)["summary"]["all_same_as_of"]
    legacy = progress(sessions, "legacy")
    assert len(legacy["summary"]["children"]) == 1 and "private" not in json.dumps(legacy)
    assert legacy["revision"] == 0 and not legacy["retryable"]
    with pytest.raises(HTTPException) as exc:
        retry("legacy")
    assert exc.value.status_code == 409


def test_parallel_migration_is_repeatable():
    from src.web.migrations import _m282_parallel_state

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE copilot_runs (id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO copilot_runs VALUES(1)"))
        _m282_parallel_state(conn)
        _m282_parallel_state(conn)
        assert len(inspect(conn).get_columns("copilot_runs")) == 3
        assert conn.execute(text("SELECT parallel_state, parallel_revision FROM copilot_runs")).one() == (None, None)
    assert copilot_runtime.is_terminal("partial") and copilot_runtime.can_transition("running", "partial")


def test_superseded_worker_cannot_close_new_attempt(sessions, monkeypatch):
    def takeover(*args, **kw):
        with sessions() as db:
            parent = db.query(CopilotRun).filter_by(run_id=kw["parent_run_id"]).one()
            parent.parallel_revision += 1
            parent.status = "running"
            db.commit()

    monkeypatch.setattr("src.core.delegate.delegate_many", takeover)
    state = progress(sessions, submit())
    assert state["status"] == "running" and state["revision"] == 2
    assert state["summary"]["pending"] == 2


def test_partial_evidence_and_tampered_snapshot(sessions, monkeypatch):
    from src.web.api.copilot import get_copilot_run_detail

    async def partial_reply(**kwargs):
        return {"content": "有限结论", "evidence": [{"status": "ok"}, {"status": "timeout"}]}

    monkeypatch.setattr(chat, "send_message", partial_reply)
    run_id = submit("600111 全景诊断")
    state = progress(sessions, run_id)
    assert state["status"] == "failed" and state["retryable"]
    child = state["summary"]["children"][0]
    assert child["conversation_id"] and "部分证据" in child["error"]
    with sessions() as db:
        detail = get_copilot_run_detail(run_id, db, OWNER)
        assert "parallel_state" not in json.dumps(detail) and "mock-source" not in json.dumps(detail)
        parent = db.query(CopilotRun).filter_by(run_id=run_id).one()
        parent.parallel_state = dict(parent.parallel_state, pack=dict(parent.parallel_state["pack"], text="changed"))
        db.commit()
    state = progress(sessions, run_id)
    assert not state["summary"]["all_same_as_of"] and not state["retryable"]
    with pytest.raises(HTTPException) as exc:
        retry(run_id)
    assert exc.value.status_code == 409


def test_cancellation_releases_pending_children(sessions, monkeypatch):
    dispatch = []
    monkeypatch.setattr(wb, "_dispatch", lambda *args: dispatch.append(args))
    run_id = submit()
    assert asyncio.run(copilot_jobs.cancel_run(run_id, OWNER))["cancelled"]
    wb._run_parallel(*dispatch[0])
    state = progress(sessions, run_id)
    assert state["status"] == "cancelled" and not state["retryable"]
    assert all(c["status"] == "cancelled" for c in state["summary"]["children"])
    with sessions() as db:
        assert copilot_quota.active_run_count(db, OWNER.id) == 0


def test_reaper_preserves_success_on_process_loss(sessions, monkeypatch):
    from datetime import timedelta
    from src.core.timezone import db_now_naive

    def simulate_crash(*args, **kwargs):
        with sessions() as db:
            parent = db.query(CopilotRun).filter_by(run_id=kwargs["parent_run_id"]).one()
            parent.heartbeat_at = db_now_naive() - timedelta(minutes=5)
            done = db.query(CopilotRun).filter_by(run_id=kwargs["child_ids"][0]).one()
            done.status = "ok"
            done.fact_pack_id = parent.fact_pack_id
            db.commit()
            assert set(copilot_runtime.reap_stale_runs(db)) == {parent.run_id, kwargs["child_ids"][1]}

    with monkeypatch.context() as patch:
        patch.setattr("src.core.delegate.delegate_many", simulate_crash)
        run_id = submit()
    state = progress(sessions, run_id)
    assert state["status"] == "partial" and state["retryable"]
    assert state["summary"]["ok"] == state["summary"]["failed"] == 1
    calls = []

    def execute(**kwargs):
        calls.append(kwargs["question"])
        return {"tool_calls": 1}

    monkeypatch.setattr(wb, "_child_executor", lambda uid: execute)
    retry(run_id)
    assert calls == ["002050 全景诊断"]
    assert progress(sessions, run_id)["status"] == "ok"
