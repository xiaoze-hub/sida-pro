# -*- coding: utf-8 -*-
"""P2b 信号治理钉子（2026-12-13）。

钉什么：
  ① **参数版本只追加**：同参数幂等、改参数新版本、库级触发器拒 UPDATE/DELETE；
  ② **滚动样本外**：测试窗不足不给数字；参数版本晚于测试窗只算 retrospective，
     只有冻结在前才 `verdict=oos`（不把回溯切分冒充前向样本外）；
  ③ **漂移**：近期 20 日 vs 前 20 日 → stable/watch/drift/unknown，样本不足 unknown；
  ④ **前向影子**：只登记 verified 信号，未成熟保持 pending，成熟后按同一结算函数入账；
  ⑤ **有无 AI 对照**：同一候选来源（AI 盘前表 vs 同日规则埋伏池全量等权），
     盘前时点不可证的报告整期剔除，AI 选出池外只计数不混入配对；
  ⑥ **生命周期**：非法迁移拒绝、提案不生效、审批才生效、驳回不变、重复审批 409、
     事件表 append-only。
"""
from __future__ import annotations

import pytest
import sqlalchemy as sa

from src.core import signal_baseline as sb
from src.core import signal_governance as gov
from src.web.migrations import (
    _m175_decision_log,
    _m261_decision_hypothesis_journal,
    _m262_signal_baseline_snapshot,
    _m263_signal_candidate_pool,
    _m264_signal_param_version,
    _m265_signal_governance_metric,
    _m266_signal_shadow_run,
    _m267_signal_lifecycle,
)

DAYS = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"]


def _engine(tmp_path):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'gov.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        for fn in (
            _m175_decision_log, _m261_decision_hypothesis_journal,
            _m262_signal_baseline_snapshot, _m263_signal_candidate_pool,
            _m264_signal_param_version, _m265_signal_governance_metric,
            _m266_signal_shadow_run, _m267_signal_lifecycle,
        ):
            fn(conn)
        conn.exec_driver_sql("ALTER TABLE decision_log ADD COLUMN regime VARCHAR(16)")
        conn.exec_driver_sql("ALTER TABLE decision_log ADD COLUMN outcome_state VARCHAR(24)")
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
            "source TEXT, quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, "
            "close FLOAT, volume FLOAT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE signal_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "emit_ts TEXT, emit_date VARCHAR(8), signal_type TEXT, symbol TEXT, market TEXT, "
            "direction TEXT, strength FLOAT, payload TEXT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE analysis_history(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "agent_name TEXT, analysis_date DATE, content TEXT, raw_data TEXT, user_id TEXT, "
            "status TEXT, created_at TIMESTAMP)"
        )
    return eng


def _bars(eng, symbol="600000", *, start=0, days=None):
    rows = [
        (10.0, 10.4, 9.8, 10.2), (10.2, 10.6, 10.0, 10.4), (10.4, 10.8, 10.2, 10.6),
        (10.6, 11.0, 10.4, 10.8), (10.8, 11.2, 10.6, 11.0), (11.0, 11.4, 10.8, 11.2),
    ]
    with eng.begin() as conn:
        for day, (o, h, low, c) in zip(DAYS[start:], rows[start:]):
            conn.exec_driver_sql(
                "INSERT INTO klines VALUES (?, 'CN', '1d', 'qfq', 'tq', 1, ?, ?, ?, ?, ?, 1000)",
                (symbol, f"{day} 00:00:00", o, h, low, c),
            )


def _daily(n: int, *, base: float = 1.0, slots: int = 4):
    return [
        {"day": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "slots": slots,
         "exec_diff": base + (0.1 if i % 2 else -0.1)}
        for i in range(n)
    ]


# ── 参数版本 ────────────────────────────────────────────────────────────────
def test_param_version_is_append_only_and_idempotent(tmp_path):
    eng = _engine(tmp_path)
    v1 = gov.freeze_param_version(eng, "resonance3")
    assert v1 and v1["version"] == 1 and len(v1["params_hash"]) == 64 and v1["id"]
    again = gov.freeze_param_version(eng, "resonance3")
    assert again["id"] == v1["id"] and again["version"] == 1
    changed = gov.freeze_param_version(
        eng, "resonance3", {"signal_kind": "resonance3", "min_sample": 99}
    )
    assert changed["version"] == 2 and changed["params_hash"] != v1["params_hash"]
    versions = gov.current_versions(eng)
    assert versions["resonance3"]["version"] == 2
    with pytest.raises(Exception):
        with eng.begin() as conn:
            conn.execute(sa.text("UPDATE signal_param_version SET note='tamper'"))
    with pytest.raises(Exception):
        with eng.begin() as conn:
            conn.execute(sa.text("DELETE FROM signal_param_version"))


def test_params_hash_is_canonical():
    a = {"signal_kind": "x", "b": 2, "a": 1}
    b = {"a": 1, "b": 2, "signal_kind": "x"}
    assert gov.params_hash(a) == gov.params_hash(b)
    assert gov.params_hash(a) != gov.params_hash({**a, "a": 2})


# ── 滚动样本外 ──────────────────────────────────────────────────────────────
def test_oos_insufficient_without_enough_days():
    out = gov.rolling_oos(_daily(20), frozen_on="2026-01-01")
    assert out["verdict"] == "insufficient"
    assert out["mean"] is None and "至少两倍" in out["reason"]


def test_oos_is_retrospective_when_params_frozen_after_test_window():
    out = gov.rolling_oos(_daily(80), frozen_on="2026-12-13", test_days=20, folds=3)
    assert out["verdict"] == "retrospective" and out["pit_ok"] is False
    assert out["mean"] is not None and out["ci"][0] is not None
    assert "不是前向样本外" in out["reason"]
    assert len(out["folds"]) == 3


def test_oos_counts_as_forward_only_when_frozen_before_test_window():
    daily = _daily(80)
    frozen_on = daily[-60]["day"]
    out = gov.rolling_oos(daily, frozen_on=frozen_on, test_days=20, folds=3)
    assert out["pit_ok"] is True and out["verdict"] == "oos"


def test_oos_bad_fold_is_explicit():
    daily = _daily(80, slots=1)
    out = gov.rolling_oos(daily, frozen_on="2020-01-01", test_days=20, folds=3, min_slots=30)
    assert out["verdict"] == "insufficient"
    assert "名额不足" in out["reason"]


# ── 漂移 ────────────────────────────────────────────────────────────────────
def test_drift_stable_when_recent_matches_prior():
    daily = _daily(60, base=1.0)
    out = gov.drift_of(daily)
    assert out["verdict"] == "stable" and out["delta"] is not None


def test_drift_watch_and_drift_thresholds():
    stable = _daily(40, base=1.0)
    watch = stable[:20] + [{**r, "exec_diff": 2.2} for r in stable[20:]]
    drift = stable[:20] + [{**r, "exec_diff": 4.0} for r in stable[20:]]
    assert gov.drift_of(watch)["verdict"] == "watch"
    assert gov.drift_of(drift)["verdict"] == "drift"


def test_drift_sign_flip_is_drift():
    daily = _daily(40, base=1.0)[:20] + [{**r, "exec_diff": -1.5} for r in _daily(40)[20:]]
    out = gov.drift_of(daily)
    assert out["verdict"] == "drift" and "方向翻转" in out["reason"]


def test_drift_unknown_when_sample_short():
    out = gov.drift_of(_daily(10))
    assert out["verdict"] == "insufficient"
    out = gov.drift_of(_daily(40, slots=1))
    assert out["verdict"] == "unknown"


# ── 前向影子 ────────────────────────────────────────────────────────────────
def test_shadow_ingest_skips_non_verified_and_missing_version(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO decision_log (signal_kind, symbol, trade_date, created_at) "
            "VALUES ('resonance3', '600000', '20261102', '2026-11-02 16:00:00')"
        )
    monkeypatch.setattr(sb, "_cohort_of", lambda sig, first: "recorded_same_day")
    out = gov.shadow_ingest(eng, "20261102", {"resonance3": {"id": 1}})
    assert out["ingested"] == 0 and out["excluded_cohort"] == 1

    monkeypatch.setattr(sb, "_cohort_of", lambda sig, first: "verified")
    out = gov.shadow_ingest(eng, "20261102", {})
    assert out["ingested"] == 0 and out["no_version"] == 1

    out = gov.shadow_ingest(eng, "20261102", {"resonance3": {"id": 1}})
    assert out["ingested"] == 3
    again = gov.shadow_ingest(eng, "20261102", {"resonance3": {"id": 1}})
    assert again["ingested"] == 0  # (signal_id, horizon) 幂等


def test_shadow_evaluate_matures_and_keeps_pending(tmp_path):
    eng = _engine(tmp_path)
    _bars(eng)
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO decision_log (id, signal_kind, symbol, trade_date, created_at) "
            "VALUES (1, 'resonance3', '600000', '20261102', '2026-11-02 16:00:00'),"
            "(2, 'resonance3', '600000', '20261104', '2026-11-04 16:00:00')"
        )
        for sid, run in ((1, "20261102"), (2, "20261104")):
            for h in (1, 3, 5):
                conn.exec_driver_sql(
                    "INSERT INTO signal_shadow_run (run_date, signal_kind, symbol, horizon, "
                    "signal_id, param_version_id) VALUES (?, 'resonance3', '600000', ?, ?, 1)",
                    (run, h, sid),
                )
    out = gov.shadow_evaluate(eng, "20261109")
    assert out["evaluated"] == 5  # 11-02 的 T+1/3/5 与 11-04 的 T+1/T+3 都已成熟
    assert out["pending"] == 1    # 11-04 的 T+5 还缺第 6 根，保持 pending 不猜
    rows = gov.shadow_rows(eng, "20261109")
    assert rows and rows[0]["signal_kind"] == "resonance3"
    with eng.connect() as conn:
        got = {r["horizon"]: (r["status"], r["exec_ret"]) for r in conn.execute(sa.text(
            "SELECT horizon, status, exec_ret FROM signal_shadow_run WHERE signal_id=1"
        )).mappings()}
    assert got[1][0] == "evaluated" and got[1][1] is not None


def test_shadow_never_writes_production_weights(tmp_path):
    """影子表之外没有写入口：表清单里不存在权重/仓位列。"""
    eng = _engine(tmp_path)
    with eng.connect() as conn:
        cols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(signal_shadow_run)").fetchall()]
    assert not any(c in cols for c in ("weight", "position", "risk_limit", "auto_apply"))


# ── 有无 AI 对照 ─────────────────────────────────────────────────────────────
REPORT = """
## 事件驱动前瞻（潜伏表）

| 事件 | 受益板块 | 代码 | 名称 | 受益逻辑 | 强度 | 埋伏方式 | 分批 | 止损 | 目标 | 证伪 |
|---|---|---|---|---|---|---|---|---|---|---|
| 测试事件 | 测试板块 | {code} | 测试股 | 测试逻辑 | 强 | 回踩 | 2 | 9.5 | 12 | 破位 |
"""


def _seed_ai_day(eng, day: str, code: str, *, preopen: bool = True, in_pool: bool = True):
    raw = (
        '{"timestamp": "%sT09:05:00+08:00", "report_completed_at": "%sT09:06:00+08:00", '
        '"run_trace_id": "t-%s"}'
    ) % (day, day, day)
    if not preopen:
        raw = (
            '{"timestamp": "%sT15:10:00+08:00", "report_completed_at": "%sT15:12:00+08:00", '
            '"run_trace_id": "t-%s"}'
        ) % (day, day, day)
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO analysis_history (agent_name, analysis_date, content, raw_data, "
            "user_id, status) VALUES ('premarket_outlook', ?, ?, ?, NULL, 'success')",
            (day, REPORT.format(code=code), raw),
        )
        if in_pool:
            conn.exec_driver_sql(
                "INSERT INTO signal_snapshots (emit_date, signal_type, symbol) "
                "VALUES (?, 'ambush_candidate', ?)",
                (day.replace("-", ""), code),
            )


def test_ai_control_pairs_same_pool_and_counts_outside(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    for sym in ("600000", "300001"):
        _bars(eng, sym)
    day = DAYS[0]
    _seed_ai_day(eng, day, "600000")
    # 规则池：600000 + 300001 + 一只没有行情的 000002（当天整篮不可算 → 该日剔除）
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO signal_snapshots (emit_date, signal_type, symbol) "
            "VALUES (?, 'ambush_candidate', '300001'), (?, 'ambush_candidate', '000002')",
            (day.replace("-", ""), day.replace("-", "")),
        )
    monkeypatch.setattr(sb, "MIN_SAMPLE", 1)
    monkeypatch.setattr(sb, "MIN_DAYS", 1)
    out = gov.ai_control(eng, day.replace("-", ""), days=30, horizons=[1])
    assert out, out
    row = out[0]
    assert row["arm"] == "ai_vs_pool"
    assert row["n_days"] == 0 and row["insufficient"] is True
    assert "可配对" in row["reason"]
    # AI 选出池外标的：只计数，不混入配对
    _seed_ai_day(eng, DAYS[1], "688999", in_pool=False)
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO signal_snapshots (emit_date, signal_type, symbol) "
            "VALUES (?, 'ambush_candidate', '600000')",
            (DAYS[1].replace("-", ""),),
        )
    row2 = gov.ai_control(eng, DAYS[1].replace("-", ""), days=30, horizons=[1])[0]
    assert row2["outside_pool"] >= 1


def test_ai_control_excludes_post_close_report(tmp_path):
    eng = _engine(tmp_path)
    _bars(eng)
    _seed_ai_day(eng, DAYS[0], "600000", preopen=False)
    out = gov.ai_control(eng, DAYS[0].replace("-", ""), days=30, horizons=[1])
    assert out and out[0]["insufficient"] is True
    assert "时点可证" in out[0]["reason"]


def test_ai_control_computes_delta_with_enough_sample(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    _bars(eng)
    # 300001 走下跌序列（AI 选的 600000 上涨；规则池全量含 300001）
    with eng.begin() as conn:
        for day, (o, h, low, c) in zip(DAYS, [
            (20.0, 20.2, 19.6, 19.8), (19.8, 20.0, 19.4, 19.6), (19.6, 19.8, 19.2, 19.4),
            (19.4, 19.6, 19.0, 19.2), (19.2, 19.4, 18.8, 19.0), (19.0, 19.2, 18.6, 18.8),
        ]):
            conn.exec_driver_sql(
                "INSERT INTO klines VALUES ('300001', 'CN', '1d', 'qfq', 'tq', 1, ?, ?, ?, ?, ?, 1000)",
                (f"{day} 00:00:00", o, h, low, c),
            )
    # 4 个交易日都让 AI 选强票 600000、池里放弱票 300001
    with eng.begin() as conn:
        for day in DAYS[:4]:
            conn.exec_driver_sql(
                "INSERT INTO signal_snapshots (emit_date, signal_type, symbol) "
                "VALUES (?, 'ambush_candidate', '600000'), (?, 'ambush_candidate', '300001')",
                (day.replace("-", ""), day.replace("-", "")),
            )
    for day in DAYS[:4]:
        _seed_ai_day(eng, day, "600000")
    monkeypatch.setattr(sb, "MIN_SAMPLE", 1)
    monkeypatch.setattr(sb, "MIN_DAYS", 1)
    out = gov.ai_control(eng, DAYS[3].replace("-", ""), days=30, horizons=[1])[0]
    assert out["insufficient"] is False, out
    assert out["delta_pct"] is not None and out["delta_pct"] > 0
    assert out["n_days"] >= 2


# ── 生命周期 ────────────────────────────────────────────────────────────────
def test_lifecycle_seed_is_observe_not_production(tmp_path):
    eng = _engine(tmp_path)
    states = {s["subject_key"]: s["state"] for s in gov.lifecycle_states(eng)}
    assert states["resonance3"] == "observe"
    assert "未走治理审批" in next(
        s["note"] for s in gov.lifecycle_states(eng) if s["subject_key"] == "resonance3"
    )


def test_lifecycle_requires_proposal_then_approval(tmp_path):
    eng = _engine(tmp_path)
    with pytest.raises(ValueError):
        gov.propose_transition(eng, subject_key="resonance3", to_state="retired", reason="x")
    prop = gov.propose_transition(
        eng, subject_key="resonance3", to_state="production", reason="样本外通过，申请转正",
        actor_id="a1", actor_role="owner",
    )
    assert prop["status"] == "pending"
    states = {s["subject_key"]: s["state"] for s in gov.lifecycle_states(eng)}
    assert states["resonance3"] == "observe"  # 提案本身不生效
    with pytest.raises(ValueError):
        gov.propose_transition(eng, subject_key="resonance3", to_state="experiment", reason="并发提案")
    done = gov.decide_proposal(eng, prop["proposal_id"], approve=True, reason="同意转正",
                               actor_id="a2", actor_role="owner")
    assert done["status"] == "approved"
    states = {s["subject_key"]: s["state"] for s in gov.lifecycle_states(eng)}
    assert states["resonance3"] == "production"
    view = gov.lifecycle_view(eng)
    decided = [p for p in view["proposals"] if p["proposal_id"] == prop["proposal_id"]][0]
    assert decided["status"] == "approved" and decided["decided_by"] == "a2"
    with pytest.raises(ValueError):
        gov.decide_proposal(eng, prop["proposal_id"], approve=True)


def test_lifecycle_reject_keeps_state(tmp_path):
    eng = _engine(tmp_path)
    prop = gov.propose_transition(eng, subject_key="gs_cross", to_state="paused", reason="观察异常")
    gov.decide_proposal(eng, prop["proposal_id"], approve=False, reason="证据不足")
    states = {s["subject_key"]: s["state"] for s in gov.lifecycle_states(eng)}
    assert states["gs_cross"] == "observe"
    view = gov.lifecycle_view(eng)
    assert [p for p in view["proposals"] if p["proposal_id"] == prop["proposal_id"]][0]["status"] == "rejected"


def test_lifecycle_stale_baseline_cannot_be_approved(tmp_path):
    eng = _engine(tmp_path)
    p1 = gov.propose_transition(eng, subject_key="demon_pool", to_state="paused", reason="先暂停观察")
    # 模拟并发/人工改库：提案基线 observe 已过期（正常入口不会出现，防御性检查）
    with eng.begin() as conn:
        conn.execute(sa.text(
            "UPDATE signal_lifecycle_state SET state='production' WHERE subject_key='demon_pool'"
        ))
    with pytest.raises(ValueError, match="与提案基线"):
        gov.decide_proposal(eng, p1["proposal_id"], approve=True, reason="按旧基线")


def test_lifecycle_event_is_append_only(tmp_path):
    eng = _engine(tmp_path)
    with pytest.raises(Exception):
        with eng.begin() as conn:
            conn.execute(sa.text("UPDATE signal_lifecycle_event SET reason='tamper'"))


# ── 编排：一次刷新写齐四类观测 ───────────────────────────────────────────────
def test_governance_refresh_writes_metrics_and_freezes_versions(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    daily = _daily(80)
    fake = {
        "available": True,
        "as_of_date": "20261212",
        "window_days": 180,
        "cost_bps": 20.0,
        "baseline_mode": sb.BASELINE_MODE,
        "universe_size": 3,
        "cohorts": {"verified": 80, "recorded_same_day": 0, "unverified": 0},
        "categories": {"resonance3": "多指标共振"},
        "items": [{
            "signal_kind": "resonance3", "category": "resonance", "cohort": "verified",
            "horizon": 1, "n_signal": 80, "n_days": 80, "insufficient": False,
            "note": "", "cost_bps": 20.0, "daily": daily,
            "exec": {}, "gross": {}, "tradability": {"untradable_entry": 0, "untradable_exit": 0, "unknown": 0},
            "strata": [],
        }],
    }
    monkeypatch.setattr(sb, "compute", lambda engine, **kw: fake)
    monkeypatch.setattr(gov, "ai_control", lambda *a, **kw: [])
    out = gov.governance_refresh(eng, days=180, as_of="20261212", ingest_shadow=False)
    assert out["ok"] is True
    assert out["oos_rows"] == 1 and out["drift_rows"] == 1
    assert out["param_versions"]["resonance3"] == 1
    with eng.connect() as conn:
        kinds = {r[0] for r in conn.execute(sa.text(
            "SELECT DISTINCT metric_kind FROM signal_governance_metric"
        ))}
    assert {"oos", "drift"} <= kinds
    body = gov.load_governance(eng)
    assert body["available"] is True and body["as_of_date"] == "20261212"
    assert body["oos"][0]["verdict"] in ("oos", "retrospective", "insufficient")
    assert body["params"][0]["signal_kind"] == "resonance3"
