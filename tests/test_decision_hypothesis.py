"""P1a 决策假设状态机 + 只追加证据日志的钉子（2026-12-12）。

钉什么（对应卡片的硬约束）：
  ① 首次证据绑定**真实可见时间**：给不出就 `visible_state=unknown`，绝不拿写库时间冒充；
  ② 绑定项缺失显式列出（来源/快照/算法/运行/候选池版本），不假装齐全；
  ③ 只追加：证据事件 UPDATE/DELETE 被数据库触发器拒绝；最新态与事件分离；
  ④ 状态机：无证据不能确认/失效（落 insufficient）、无期限/未到期不能标 expired；
  ⑤ 幂等：同幂等键重放只留一条事件、最新态不变；同快照重复计算不刷事件；
  ⑥ 实时信号接入：`record_signal` 首次/修订证据（旁路失败不阻断信号）；
  ⑦ AI 接入：合成决策登记假设，正反证据分开、幂等、可到期；
  ⑧ 用户隔离与历史未知隔离：A 的 user scope 不进 B，unknown 永不并入统计；
  ⑨ 迁移回退：删表后旧代码路径照常工作，不把"没接上"伪装成"库里没有"。
"""

from __future__ import annotations

import json

from typing import Any

import pytest
import sqlalchemy as sa

from src.core import decision_hypothesis as dh
from src.core.decision_log import record_signal
from src.web.migrations import _m175_decision_log, _m261_decision_hypothesis_journal


@pytest.fixture(autouse=True)
def _fixed_cst(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dh, "today_cst", lambda: "2026-12-20")
    monkeypatch.setattr(dh, "now_cst", lambda: "2026-12-20T15:30:00+08:00")


def _engine():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        _m175_decision_log(conn)
        _m261_decision_hypothesis_journal(conn)
    return eng


def _ev(**kw):
    base = {
        "source": "unit-test",
        "actor": "test",
        "visible_at": "2026-12-12T10:31:00+08:00",
        "snapshot": {"kind": "unit"},
        "algorithm": "unit.v1",
        "run_id": "v0.11.69",
        "pool_version": "pool-1212",
    }
    base.update(kw)
    return base


def _seed(eng, *, event_type="first_seen", key_kind="resonance3", symbol="002361",
          day="20261212", scope="system", **kw):
    return dh.record_events(
        eng,
        signal_kind=key_kind,
        symbol=symbol,
        trade_date=day,
        scope=scope,
        origin="signal",
        algorithm="unit.v1",
        run_id="v0.11.69",
        pool_version="pool-1212",
        events=[_ev(event_type=event_type, as_of=day, **kw)],
    )


# ── ① 迁移与只追加 ───────────────────────────────────────────────────────────
def test_migration_is_idempotent_and_creates_both_tables():
    eng = _engine()
    with eng.begin() as conn:
        _m261_decision_hypothesis_journal(conn)  # 重跑不报错
        cols_h = {c["name"] for c in sa.inspect(conn).get_columns("decision_hypothesis")}
        cols_e = {c["name"] for c in sa.inspect(conn).get_columns("decision_evidence_event")}
    assert {"hypothesis_key", "scope", "status", "supporting", "counter",
            "first_seen_at", "first_seen_state", "deadline", "revision"} <= cols_h
    assert {"hypothesis_id", "seq", "event_type", "visible_at", "visible_state",
            "snapshot_hash", "binding_missing_json", "idempotency_key"} <= cols_e


def test_evidence_events_reject_update_and_delete():
    eng = _engine()
    _seed(eng)
    with pytest.raises(Exception) as exc_info:
        with eng.begin() as conn:
            conn.execute(sa.text("UPDATE decision_evidence_event SET reason = 'rewritten'"))
    assert "append-only" in str(exc_info.value)
    with pytest.raises(Exception) as exc_info:
        with eng.begin() as conn:
            conn.execute(sa.text("DELETE FROM decision_evidence_event"))
    assert "append-only" in str(exc_info.value)


# ── ② 首次可见时间与绑定项 ───────────────────────────────────────────────────
def test_first_seen_binds_exact_visible_time_and_full_binding():
    eng = _engine()
    _seed(eng)
    out = dh.get_timeline(eng, key="resonance3|002361|20261212")
    ev = out["events"][0]
    assert ev["event_type"] == "first_seen"
    assert ev["visible_state"] == "exact"
    assert ev["visible_at"] == "2026-12-12T10:31:00+08:00"
    assert ev["binding_state"] == "complete"
    assert ev["binding_missing"] == []
    hyp = out["hypothesis"]
    assert hyp["first_seen_at"] == "2026-12-12T10:31:00+08:00"
    assert hyp["first_seen_state"] == "exact"


def test_missing_visible_time_is_unknown_not_write_time():
    eng = _engine()
    _seed(eng, visible_at=None)
    ev = dh.get_timeline(eng, key="resonance3|002361|20261212")["events"][0]
    assert ev["visible_at"] is None
    assert ev["visible_state"] == "unknown"
    assert "visible_at" in ev["binding_missing"]
    # 写库时间(recorded_at)存在，但不能冒充首见时间
    assert dh.get_timeline(eng, key="resonance3|002361|20261212")["hypothesis"]["first_seen_at"] is None
    assert ev["recorded_at"]


def test_partial_binding_lists_missing_items():
    eng = _engine()
    _seed(
        eng,
        snapshot={},
        algorithm="",
        run_id="",
        pool_version="",
        visible_at="2026-12-12",
    )
    ev = dh.get_timeline(eng, key="resonance3|002361|20261212")["events"][0]
    assert ev["visible_state"] == "date_only"
    assert ev["binding_state"] == "partial"
    assert set(ev["binding_missing"]) == {"snapshot", "algorithm", "run_id", "pool_version"}


def test_invalid_visible_at_is_rejected_not_silently_unknown():
    eng = _engine()
    with pytest.raises(dh.HypothesisError):
        _seed(eng, visible_at="昨天下午")


# ── ③ 幂等 ───────────────────────────────────────────────────────────────────
def test_identical_replay_dedupes_and_keeps_latest_state():
    eng = _engine()
    a = _seed(eng)
    assert a["accepted"] == 1
    b = _seed(eng)
    assert b["accepted"] == 0 and b["deduped"] == 1
    tl = dh.get_timeline(eng, key="resonance3|002361|20261212")
    assert tl["count"] == 1
    assert tl["hypothesis"]["revision"] == 1
    assert tl["hypothesis"]["event_count"] == 1


def test_revised_appends_evidence_and_bumps_revision():
    eng = _engine()
    _seed(eng)
    out = _seed(eng, event_type="revised", reason="价格快照更新", snapshot={"kind": "unit2"})
    assert out["accepted"] == 1
    tl = dh.get_timeline(eng, key="resonance3|002361|20261212")
    assert [e["event_type"] for e in tl["events"]] == ["first_seen", "revised"]
    assert tl["hypothesis"]["revision"] == 2
    assert tl["hypothesis"]["status"] == "open"


# ── ④ 状态机 ─────────────────────────────────────────────────────────────────
def test_confirmed_without_support_lands_insufficient():
    eng = _engine()
    _seed(eng)
    out = _seed(eng, event_type="confirmed", reason="口头确认", snapshot={"c": 1})
    assert out["hypothesis"]["status"] == dh.STATUS_INSUFFICIENT
    assert "证据不足" in out["hypothesis"]["status_reason"]


def test_confirmed_with_support_and_invalidated_with_counter():
    eng = _engine()
    _seed(eng)
    _seed(eng, event_type="support", reason="趋势 G", snapshot={"s": 1})
    out = _seed(eng, event_type="confirmed", reason="T+1 达标", snapshot={"c": 1})
    assert out["hypothesis"]["status"] == dh.STATUS_CONFIRMED

    eng2 = _engine()
    _seed(eng2, symbol="600000")
    _seed(eng2, symbol="600000", event_type="counter", reason="资金转出", snapshot={"x": 1})
    out2 = _seed(eng2, symbol="600000", event_type="invalidated", reason="跌破止损", snapshot={"y": 1})
    assert out2["hypothesis"]["status"] == dh.STATUS_INVALIDATED


def test_invalidated_without_counter_lands_insufficient():
    eng = _engine()
    _seed(eng)
    out = _seed(eng, event_type="invalidated", reason="感觉不对", snapshot={"z": 1})
    assert out["hypothesis"]["status"] == dh.STATUS_INSUFFICIENT


def test_terminal_hypothesis_rejects_new_stance_but_revision_reopens():
    eng = _engine()
    _seed(eng)
    _seed(eng, event_type="support", snapshot={"s": 1})
    _seed(eng, event_type="confirmed", reason="达标", snapshot={"c": 1})
    with pytest.raises(dh.StateTransitionError):
        _seed(eng, event_type="counter", snapshot={"x": 2})
    out = _seed(eng, event_type="revised", reason="新证据推翻结论", snapshot={"r": 1})
    assert out["hypothesis"]["status"] == dh.STATUS_OPEN
    assert out["hypothesis"]["revision"] == 4


def test_expire_requires_deadline_and_reached_day():
    eng = _engine()
    dh.record_events(
        eng, signal_kind="resonance3", symbol="002361", trade_date="20261212",
        algorithm="unit.v1", run_id="x", pool_version="p", deadline="2026-12-17",
        events=[_ev(event_type="first_seen", as_of="20261212")],
    )
    with pytest.raises(dh.StateTransitionError):
        dh.record_events(
            eng, signal_kind="resonance3", symbol="002361", trade_date="20261212",
            events=[_ev(event_type="expired", as_of="20261216", snapshot={"e": 1})],
        )
    out = dh.record_events(
        eng, signal_kind="resonance3", symbol="002361", trade_date="20261212",
        events=[_ev(event_type="expired", as_of="20261217", snapshot={"e": 1})],
    )
    assert out["hypothesis"]["status"] == dh.STATUS_EXPIRED


def test_expire_due_sweeps_only_past_deadline_and_is_idempotent():
    eng = _engine()
    dh.record_events(
        eng, signal_kind="a", symbol="A", trade_date="20261212", deadline="2026-12-15",
        events=[_ev(event_type="first_seen", as_of="20261212")],
    )
    dh.record_events(
        eng, signal_kind="b", symbol="B", trade_date="20261212", deadline="2026-12-30",
        events=[_ev(event_type="first_seen", as_of="20261212")],
    )
    first = dh.expire_due(eng, as_of="20261220")
    assert first["expired"] == 1
    second = dh.expire_due(eng, as_of="20261220")
    assert second["expired"] == 0  # 已是终态，不再追加
    assert dh.get_timeline(eng, key="a|A|20261212")["hypothesis"]["status"] == dh.STATUS_EXPIRED
    assert dh.get_timeline(eng, key="b|B|20261212")["hypothesis"]["status"] == dh.STATUS_OPEN


# ── ⑤ 用户隔离与历史未知隔离 ─────────────────────────────────────────────────
def test_user_scope_isolated_and_unknown_never_merged():
    eng = _engine()
    _seed(eng)
    _seed(eng, symbol="600000")
    dh.track_for_user(eng, user_id="u1", signal_kind="resonance3", symbol="002361",
                      trade_date="20261212", deadline="2026-12-19")
    dh.track_for_user(eng, user_id="u2", signal_kind="resonance3", symbol="600000",
                      trade_date="20261212")
    dh.record_events(
        eng, signal_kind="history_import", symbol="300000", trade_date="20250101",
        scope="unknown", events=[_ev(event_type="first_seen", visible_at=None, as_of="20250101")],
    )
    a = dh.list_hypotheses(eng, scopes=["user:u1"])
    assert a["total"] == 1 and a["items"][0]["symbol"] == "002361"
    assert all(it["scope"] != "user:u2" for it in a["items"])
    assert a["unknown"]["total"] == 1
    # unknown 不在统计里，但单独给出总数
    s = dh.summary(eng, scopes=["user:u1"])
    assert s["total"] == 1 and s["unknown_total"] == 1
    # 另一账号看不到 u1 的 scope
    b = dh.list_hypotheses(eng, scopes=["user:u2"])
    assert [it["symbol"] for it in b["items"]] == ["600000"]


# ── ⑥ 实时信号接入 ───────────────────────────────────────────────────────────
def test_record_signal_backfills_unknown_visible_time_for_historical_day():
    eng = _engine()
    record_signal(eng, signal_kind="resonance3", symbol="002361",
                  trade_date="2026-12-11", price=10.5, source="unit")
    tl = dh.get_timeline(eng, key="resonance3|002361|20261211")
    assert tl["hypothesis"]["status"] == dh.STATUS_OPEN
    ev = tl["events"][0]
    assert ev["event_type"] == "first_seen"
    assert ev["visible_state"] == "unknown", "历史信号的首见时间不可证，不许拿写库时间冒充"
    assert ev["as_of"] == "20261211"
    assert ev["snapshot"]["price_at_signal"] == 10.5


def test_record_signal_replay_dedupes_and_changed_context_revises():
    eng = _engine()
    record_signal(eng, signal_kind="resonance3", symbol="002361", trade_date="2026-12-11",
                  price=10.5, context={"hits": 3}, source="unit")
    record_signal(eng, signal_kind="resonance3", symbol="002361", trade_date="2026-12-11",
                  price=10.5, context={"hits": 3}, source="unit")
    assert dh.get_timeline(eng, key="resonance3|002361|20261211")["count"] == 1
    record_signal(eng, signal_kind="resonance3", symbol="002361", trade_date="2026-12-11",
                  price=10.5, context={"hits": 4}, source="unit")
    tl = dh.get_timeline(eng, key="resonance3|002361|20261211")
    assert [e["event_type"] for e in tl["events"]] == ["first_seen", "revised"]


def test_record_signal_still_works_when_journal_write_fails():
    eng = _engine()
    record_signal(eng, signal_kind="resonance3", symbol="002361", trade_date="2026-12-11",
                  price=10.5, source="unit", visible_at="昨天下午")  # 非法可见时间
    with eng.connect() as conn:
        n = conn.execute(sa.text("SELECT COUNT(*) FROM decision_log")).scalar()
    assert n == 1, "证据旁路失败不得丢信号"


# ── ⑦ AI 接入 ────────────────────────────────────────────────────────────────
def test_ai_hypothesis_records_support_and_counter_separately():
    eng = _engine()
    out = dh.observe_ai_decision(
        eng, symbol="002361", trade_date="2026-12-12", direction="long",
        supporting=["趋势=G信号", "活跃度=0.62"], counter=["资金维无数据"],
        reason="数智决策=动手", deadline="2026-12-17",
        snapshot={"verdict": "动手"}, run_id="v0.11.69",
    )
    assert out["accepted"] == 3
    hyp = dh.get_timeline(eng, key="ai_view|002361|20261212")["hypothesis"]
    assert hyp["origin"] == "ai"
    assert (hyp["supporting"], hyp["counter"]) == (1, 1)
    assert hyp["deadline"] == "2026-12-17"


def test_ai_hypothesis_replay_dedupes_and_changed_evidence_revises():
    eng = _engine()
    kw = dict(symbol="002361", trade_date="2026-12-12", direction="long",
              supporting=["趋势=G信号"], counter=[], deadline="2026-12-17")
    dh.observe_ai_decision(eng, snapshot={"v": 1}, run_id="x", **kw)
    dh.observe_ai_decision(eng, snapshot={"v": 1}, run_id="x", **kw)
    assert dh.get_timeline(eng, key="ai_view|002361|20261212")["count"] == 2
    dh.observe_ai_decision(eng, snapshot={"v": 2}, run_id="x", **kw)
    tl = dh.get_timeline(eng, key="ai_view|002361|20261212")
    assert tl["count"] == 4  # 修订重新绑定本版证据，不沿用旧版
    assert tl["events"][0]["event_type"] == "first_seen"
    assert tl["events"][2]["event_type"] == "revised"


def test_ai_hypothesis_requires_evidence():
    eng = _engine()
    out = dh.observe_ai_decision(
        eng, symbol="002361", trade_date="2026-12-12", direction="long",
        supporting=[], counter=[], reason="空口结论",
    )
    assert out is None
    assert dh.get_timeline(eng, key="ai_view|002361|20261212")["hypothesis"] is None


def test_reconcile_confirmed_with_evidence_and_invalidated_without_evidence():
    eng = _engine()
    _seed(eng)
    ok = dh.reconcile_outcome(
        eng, signal_kind="resonance3", symbol="002361", trade_date="20261212",
        outcome="confirmed", reason="T+3 收盘 +4.2%，达到确认阈值",
        evidence=["T+3 close=10.94 (base 10.50)"], as_of="20261217",
        run_id="v0.11.69", pool_version="pool-1212",
    )
    assert ok["hypothesis"]["status"] == dh.STATUS_CONFIRMED
    assert ok["hypothesis"]["supporting"] == 1

    eng2 = _engine()
    _seed(eng2, symbol="600000")
    bad = dh.reconcile_outcome(
        eng2, signal_kind="resonance3", symbol="600000", trade_date="20261212",
        outcome="invalidated", reason="主观觉得不行", as_of="20261217",
    )
    assert bad["hypothesis"]["status"] == dh.STATUS_INSUFFICIENT, "无实测反证据不得直接判失效"


def test_reconcile_requires_reason():
    eng = _engine()
    _seed(eng)
    with pytest.raises(dh.StateTransitionError):
        dh.reconcile_outcome(
            eng, signal_kind="resonance3", symbol="002361", trade_date="20261212",
            outcome="confirmed", reason="   ", evidence=["x"],
        )


# ── ⑧ 数智决策(AI 合成)真实入口 ─────────────────────────────────────────────
def test_log_ai_hypothesis_from_decision_synth(monkeypatch):
    from src.core import decision as dec

    eng = _engine()
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    out = {
        "verdict": "动手",
        "reason": "三指标共振向好",
        "phase": "向好",
        "row": 3,
        "regime": "发酵",
        "bdqk_effect": "confirm",
        "last_close": 10.5,
    }
    n = dec._log_ai_hypothesis("002361", out, {"date": "2026-12-12"}, "G信号", 4.2, 1.2e8)
    assert n == 1
    tl = dh.get_timeline(eng, key="rule_view|002361|20261212")
    hyp = tl["hypothesis"]
    assert hyp["origin"] == "rule" and hyp["status"] == dh.STATUS_OPEN
    assert hyp["supporting"] == 1 and hyp["counter"] == 0
    assert not hyp["run_id"] and tl["events"][0]["snapshot"]["release"]
    assert hyp["first_seen_state"] == "exact"
    # 同一快照重复计算不刷事件
    assert dec._log_ai_hypothesis("002361", out, {"date": "2026-12-12"}, "G信号", 4.2, 1.2e8) == 0
    assert dh.get_timeline(eng, key="rule_view|002361|20261212")["count"] == 2


def test_log_ai_hypothesis_skips_watch_verdict(monkeypatch):
    from src.core import decision as dec

    eng = _engine()
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    out = {"verdict": "看看", "phase": "分歧", "last_close": 10.5, "regime": "unknown"}
    assert dec._log_ai_hypothesis("600000", out, {"date": "2026-12-12"}, "G区间", 0.4, None) == 0
    assert dh.get_timeline(eng, key="ai_view|600000|20261212")["hypothesis"] is None


# ── ⑨ 迁移回退 ───────────────────────────────────────────────────────────────
def test_rollback_drop_tables_keeps_old_code_path_working():
    eng = _engine()
    record_signal(eng, signal_kind="resonance3", symbol="002361", trade_date="2026-12-11",
                  price=10.5, source="unit")
    assert dh.has_journal_tables(eng) is True
    with eng.begin() as conn:
        conn.execute(sa.text("DROP TRIGGER IF EXISTS trg_decision_evidence_no_update"))
        conn.execute(sa.text("DROP TRIGGER IF EXISTS trg_decision_evidence_no_delete"))
        conn.execute(sa.text("DROP TABLE decision_evidence_event"))
        conn.execute(sa.text("DROP TABLE decision_hypothesis"))
    # 同进程内缓存会记住旧结果：清缓存后对同一个(已回退)库重新判定
    dh._table_cache.clear()
    assert dh.has_journal_tables(eng) is False
    # 回退后旧代码路径照常写信号，证据静默跳过（不是假装写过）
    record_signal(eng, signal_kind="resonance3", symbol="600000", trade_date="2026-12-11",
                  price=8.8, source="unit")
    with eng.connect() as conn:
        n = conn.execute(sa.text("SELECT COUNT(*) FROM decision_log")).scalar()
    assert n == 2
    assert dh.observe_signal(eng, signal_kind="resonance3", symbol="600000",
                             trade_date="2026-12-11", source="unit", price=8.8) is None


def test_track_retry_later_keeps_original_selection() -> None:
    eng = _engine()
    _seed(eng)
    args = dict(user_id="a", signal_kind="resonance3", symbol="002361", trade_date="20261212")
    first = dh.track_for_user(eng, **args, visible_at="2026-12-12T10:40:00+08:00")
    again = dh.track_for_user(eng, **args, visible_at="2026-12-12T10:45:00+08:00")
    assert again["deduped"] == 1 and again["hypothesis"] == first["hypothesis"]
    event = dh.get_timeline(eng, key="resonance3|002361|20261212", scope="user:a")["events"][0]
    assert event["snapshot"]["source_revision"] == 1 and event["pool_version"] == "pool-1212"


def test_prediction_support_does_not_count_as_outcome() -> None:
    eng = _engine()
    _seed(eng)
    _seed(eng, event_type="support")
    args: dict[str, Any] = dict(signal_kind="resonance3", symbol="002361", trade_date="20261212",
                outcome="confirmed", evidence=["  "], reason="只有事前证据")
    out = dh.reconcile_outcome(eng, **args, visible_at="2026-12-14T16:00:00+08:00")
    assert out["hypothesis"]["status"] == "insufficient"
    assert out["events"][0]["event_type"] == "insufficient"
    assert dh.reconcile_outcome(eng, **args, visible_at="2026-12-14T16:01:00+08:00")["deduped"] == 1


def test_snapshot_reversion_and_pool_revision_are_not_replay() -> None:
    eng = _engine()
    for price, pool in [(10, "a"), (11, "a"), (10, "a"), (11, "a"), (11, "b"), (11, "b")]:
        record_signal(eng, signal_kind="x", symbol="002361", trade_date="20250102", price=price,
                      pool_version=pool, source="fixture", context={"note": "x" * 8500})
    tl = dh.get_timeline(eng, key="x|002361|20250102")
    assert [e["snapshot"]["price_at_signal"] for e in tl["events"]] == [10, 11, 10, 11, 11]
    assert tl["hypothesis"]["pool_version"] == "b"
    assert tl["hypothesis"]["decision_log_id"] is not None


def test_invalid_date_and_empty_actor_not_full_evidence() -> None:
    eng = _engine()
    assert dh.norm_day_compact("20260231") is None
    assert dh.norm_day_compact("20261212abc") is None
    _seed(eng, actor="")
    ev = dh.get_timeline(eng, key="resonance3|002361|20261212")["events"][0]
    assert "actor" in ev["binding_missing"] and ev["binding_state"] == "partial"


def test_revision_resets_stance_and_does_not_reuse_old_support() -> None:
    eng = _engine()
    _seed(eng)
    _seed(eng, event_type="support")
    h = _seed(eng, event_type="revised", reason="重评", snapshot={"r": 2})["hypothesis"]
    assert h["supporting"] == 0 and h["event_count"] == 3
    h = _seed(eng, event_type="confirmed", reason="口头确认")["hypothesis"]
    assert h["status"] == "insufficient"


def test_personalized_synthesis_never_enters_system(monkeypatch) -> None:
    from src.core import decision

    eng = _engine()
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    out = {"personalized": True, "verdict": "动手", "last_close": 10.0, "phase": "向好"}
    assert decision._log_ai_hypothesis("002361", out, {"date": "20261212"}, "G信号", 4, 100) == 0
    assert dh.summary(eng, scopes=["system"])["total"] == 0


@pytest.mark.parametrize("event_type", ["confirmed", "invalidated", "expired"])
def test_raw_terminal_event_rejects_future_day(event_type: str) -> None:
    eng = _engine()
    args: dict[str, Any] = dict(signal_kind="test", symbol="002361", trade_date="20261212")
    dh.record_events(eng, **args, deadline="20261231", events=[_ev(event_type="first_seen")])
    with pytest.raises(dh.HypothesisError):
        dh.record_events(eng, **args, events=[_ev(event_type=event_type, as_of="20991231", reason="test-only")])
    assert dh.get_timeline(eng, key="test|002361|20261212")["count"] == 1


def test_new_definition_does_not_inherit_old_deadline_or_binding() -> None:
    eng = _engine()
    args: dict[str, Any] = dict(symbol="002361", trade_date="20261212", direction="long",
                                supporting=["趋势"], counter=[], source="fixture")
    dh.observe_ai_decision(eng, **args, deadline="20261217", pool_version="old", run_id="old")
    for _ in range(2):
        dh.observe_ai_decision(eng, **args)
    tl = dh.get_timeline(eng, key="ai_view|002361|20261212")
    assert tl["count"] == 4
    latest = tl["hypothesis"]
    assert not latest["deadline"] and not latest["pool_version"] and not latest["run_id"]
    assert dh.expire_due(eng)["expired"] == 0


def test_reconcile_idempotency_is_per_definition() -> None:
    eng = _engine()
    _seed(eng)
    args: dict[str, Any] = dict(signal_kind="resonance3", symbol="002361", trade_date="20261212",
                                reason="核验", evidence=["test"], outcome="confirmed")
    assert dh.reconcile_outcome(eng, **args)["accepted"] == 2
    _seed(eng, event_type="revised", reason="更正触发条件", snapshot={"v": 2})
    assert dh.reconcile_outcome(eng, **args)["accepted"] == 2
    assert dh.reconcile_outcome(eng, **args)["deduped"] == 2


def test_expiry_cron_registers_once_and_only_sweeps_trading_days(monkeypatch: pytest.MonkeyPatch) -> None:
    from apscheduler.schedulers.background import BackgroundScheduler
    from src.core import trading_calendar

    eng = _engine()
    dh.record_events(eng, signal_kind="due", symbol="002361", trade_date="20261210", deadline="20261211",
                     events=[_ev(event_type="first_seen")])
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    scheduler = BackgroundScheduler()
    scheduler.start(paused=True)
    try:
        assert dh.register_cron(scheduler) and dh.register_cron(scheduler)
        job, = scheduler.get_jobs()
        assert job.id == "decision-hypothesis-expiry" and str(job.trigger.timezone) == "Asia/Shanghai"
        assert job.max_instances == 1 and job.coalesce
        monkeypatch.setattr(trading_calendar, "is_trading_day", lambda _: False)
        assert job.func()["skipped"]
        monkeypatch.setattr(trading_calendar, "is_trading_day", lambda _: True)
        assert job.func()["expired"] == 1
        assert job.func()["expired"] == 0
    finally:
        scheduler.shutdown()
