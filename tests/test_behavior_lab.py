# -*- coding: utf-8 -*-
"""P3a 个人行为实验室 —— 核心钉子（2026-12-13）。

钉什么（每条都能在旧实现上失败）：
  ① **无授权不导入**：没有现行授权时 `stage_import` 抛 `ConsentRequired`，库里零行；
  ② **逐笔授权才可见**：暂存的明细 `authorized=0`，分析读取路径只返回勾选过的行；
  ③ **账号隔离**：跨账号取批次/明细/授权一律 `LabNotFound`（不泄露存在性）；
  ④ **撤销即物理删除**：明细消失、批次留指纹与计数、由它算出的结论一并清掉；
  ⑤ **环境分档只用前收**：指数日线不足 → unknown；上行/下行/震荡按均线关系判定；
  ⑥ **四类行为**：追高（前收溢价 / 20 日区间分位）、离场（卖飞 / 卖对）、
     防守位（跌穿事前止损）、计划外（无计划 / 偏离买区 / 计划晚于成交）；
  ⑦ **反事实**：费用 bps、滑点估算、资金占用元·日、T+1 与涨跌停成交限制、
     计划规则（止损/目标/持有上限）与「多拿几天」对照；
  ⑧ **证据门禁**：样本不足只标 insufficient、点估计过线但下界没过只算 weak、
     只有下界过线才生成提醒；同一 run_key 重跑幂等且已读状态不被重置。
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
import sqlalchemy as sa

from src.core.behavior_lab import consent as consent_mod
from src.core.behavior_lab import counterfactual as cf_mod
from src.core.behavior_lab import environment as env_mod
from src.core.behavior_lab import features as feat
from src.core.behavior_lab import journal as journal_mod
from src.core.behavior_lab import lab as lab_mod
from src.core.behavior_lab import plans as plans_mod
from src.core.behavior_lab import reminders as rem_mod
from src.core.behavior_lab.consent import ConsentRequired, LabNotFound
from src.web.migrations import (
    _m268_trade_journal_consent,
    _m269_trade_journal_import,
    _m270_trade_journal_trade,
    _m271_behavior_lab_plan,
    _m272_behavior_lab_run,
    _m273_behavior_lab_finding,
    _m274_behavior_lab_reminder,
)


# ── 夹具 ──────────────────────────────────────────────────────

@pytest.fixture()
def engine(tmp_path):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'lab.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        for fn in (
            _m268_trade_journal_consent, _m269_trade_journal_import,
            _m270_trade_journal_trade, _m271_behavior_lab_plan,
            _m272_behavior_lab_run, _m273_behavior_lab_finding, _m274_behavior_lab_reminder,
        ):
            fn(conn)
        conn.exec_driver_sql(
            "CREATE TABLE index_daily(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "trade_date VARCHAR(10), code VARCHAR(16), market VARCHAR(8), name VARCHAR(64), "
            "open FLOAT, high FLOAT, low FLOAT, close FLOAT, prev_close FLOAT, volume FLOAT, "
            "amount FLOAT, source VARCHAR(24), captured_at FLOAT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
            "source TEXT, quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, "
            "close FLOAT, volume FLOAT)"
        )
    return eng


def _record(dt: str, symbol: str, side: str, qty: float, px: float, fee: float = 0.0) -> dict:
    return {
        "datetime": dt, "symbol": symbol, "name": "测试", "side": side,
        "quantity": qty, "price": px, "amount": qty * px, "fee": fee, "market": "china_a",
    }


def _stage(eng, uid: str, records, *, sha: str = "a" * 64, fmt: str = "generic"):
    return journal_mod.stage_import(eng, uid, records, file_sha256=sha, fmt=fmt)


def _plan(eng, uid: str, **kw):
    base = {
        "symbol": "600000.SH", "plan_kind": "buy", "entry_low": 9.5, "entry_high": 10.5,
        "stop_loss": 9.0, "target_price": 12.0, "max_hold_days": 5, "max_chase_pct": 2,
        "valid_from": "2026-11-01", "valid_to": "2026-11-30", "note": "测试计划",
    }
    base.update(kw)
    return plans_mod.declare_plan(eng, uid, base)


def _days(start: str, n: int) -> list[str]:
    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


def _bars(days: list[str], *, o=10.0, h=10.2, low=9.8, c=10.0, vol=1000.0) -> list[dict]:
    return [
        {"date": d, "open": o, "high": h, "low": low, "close": c, "volume": vol} for d in days
    ]


def _index_rows(eng, closes: list[float], *, start="2026-01-01", code="000001"):
    with eng.begin() as conn:
        for day, close in zip(_days(start, len(closes)), closes):
            conn.exec_driver_sql(
                "INSERT INTO index_daily(trade_date, code, market, close) VALUES (?, ?, 'CN', ?)",
                (day, code, close),
            )


# ── ① 无授权不导入 ────────────────────────────────────────────

def test_import_without_consent_is_rejected_and_writes_nothing(engine):
    with pytest.raises(ConsentRequired):
        _stage(engine, "u1", [_record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0)])
    assert journal_mod.list_imports(engine, "u1") == []
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM trade_journal_trade")).scalar() == 0


def test_grant_is_idempotent_and_records_text_snapshot(engine):
    first = consent_mod.grant_consent(engine, "u1", ip="1.2.3.4", ua="pytest")
    assert first["created"] is True
    again = consent_mod.grant_consent(engine, "u1")
    assert again["created"] is False and again["id"] == first["id"]
    st = consent_mod.status(engine, "u1")
    assert st["granted"] is True
    assert st["consent_text"] and "逐笔授权" in st["consent_text"]
    # 明文 IP 不入库
    with engine.connect() as conn:
        ip_hash = conn.execute(sa.text("SELECT ip_hash FROM trade_journal_consent")).scalar()
    assert ip_hash and "1.2.3.4" not in ip_hash


def test_staged_rows_are_invisible_until_authorized(engine):
    consent_mod.grant_consent(engine, "u1")
    staged = _stage(engine, "u1", [
        _record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0),
        _record("2026-11-05 10:00:00", "600000.SH", "sell", 100, 11.0),
    ])
    imp = staged["import"]
    assert imp["status"] == "staged" and imp["trade_rows"] == 2
    assert journal_mod.load_authorized_trades(engine, "u1") == []

    # 只勾第 2 笔（卖出）→ 只有它进入分析输入
    res = journal_mod.authorize_trades(engine, "u1", imp["id"], include_seqs=[2])
    assert res["authorized_rows"] == 1 and res["excluded_rows"] == 1
    rows = journal_mod.load_authorized_trades(engine, "u1")
    assert [r["seq"] for r in rows] == [2]
    all_rows = journal_mod.list_trades(engine, "u1", imp["id"])
    assert {r["seq"]: (r["authorized"], r["excluded"]) for r in all_rows} == {1: (0, 1), 2: (1, 0)}
    assert res["import"]["status"] == "authorized"


def test_authorize_without_selection_is_refused(engine):
    """不传 include/all 视为放弃授权 —— 防止「点一下确认就把空集合当授权」。"""
    consent_mod.grant_consent(engine, "u1")
    imp = _stage(engine, "u1", [_record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0)])["import"]
    with pytest.raises(ValueError):
        journal_mod.authorize_trades(engine, "u1", imp["id"])
    with pytest.raises(ValueError):
        journal_mod.authorize_trades(engine, "u1", imp["id"], include_seqs=[99])


def test_duplicate_upload_is_idempotent(engine):
    consent_mod.grant_consent(engine, "u1")
    recs = [_record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0)]
    a = _stage(engine, "u1", recs)
    b = _stage(engine, "u1", recs)
    assert b["duplicate"] is True and b["import"]["id"] == a["import"]["id"]
    assert len(journal_mod.list_imports(engine, "u1")) == 1


def test_reupload_after_revoke_restages_the_same_batch(engine):
    """撤销后再传同一个文件：必须重新解析成待授权，而不是给一个「0 行明细」的死批次。

    真浏览器里踩到过：批次行还在（显示 6 笔）但明细已被物理删除，逐笔授权页空表，
    用户既看不到成交也没法再授权 —— 只能换文件。这里用反例把行为钉死。
    """
    consent_mod.grant_consent(engine, "u1")
    recs = [
        _record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0),
        _record("2026-11-05 10:00:00", "600000.SH", "sell", 100, 10.6),
    ]
    first = _stage(engine, "u1", recs)
    imp_id = first["import"]["id"]
    journal_mod.authorize_trades(engine, "u1", imp_id, all_rows=True)
    journal_mod.revoke_import(engine, "u1", imp_id)
    assert journal_mod.list_trades(engine, "u1", imp_id) == []

    again = _stage(engine, "u1", recs)
    assert again.get("restaged") is True and again.get("duplicate") is False
    assert again["import"]["id"] == imp_id            # 复用同一条批次行，不新增
    assert again["import"]["status"] == "staged"      # 回到待授权
    assert again["import"]["authorized_rows"] == 0
    assert again["import"]["trade_rows"] == 2
    assert len(journal_mod.list_trades(engine, "u1", imp_id)) == 2
    assert all(t["authorized"] in (0, False) for t in journal_mod.list_trades(engine, "u1", imp_id))
    assert len(journal_mod.list_imports(engine, "u1")) == 1

    # 已授权状态下再传同一文件仍然是「重复」而非重开（不能把已授权的明细清掉）
    journal_mod.authorize_trades(engine, "u1", imp_id, all_rows=True)
    dup = _stage(engine, "u1", recs)
    assert dup["duplicate"] is True and dup["import"]["status"] == "authorized"
    assert len(journal_mod.list_trades(engine, "u1", imp_id)) == 2


def test_duplicate_rows_inside_one_file_are_collapsed(engine):
    consent_mod.grant_consent(engine, "u1")
    rec = _record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0)
    staged = _stage(engine, "u1", [rec, dict(rec)])
    assert staged["import"]["trade_rows"] == 1
    assert staged["skipped_total"] == 1
    assert "重复" in staged["skipped"][0]["reason"]


# ── ③ 账号隔离 ───────────────────────────────────────────────

def test_cross_account_access_is_not_found(engine):
    for uid in ("u1", "u2"):
        consent_mod.grant_consent(engine, uid)
    imp = _stage(engine, "u1", [_record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0)])["import"]
    with pytest.raises(LabNotFound):
        journal_mod.list_trades(engine, "u2", imp["id"])
    with pytest.raises(LabNotFound):
        journal_mod.authorize_trades(engine, "u2", imp["id"], all_rows=True)
    with pytest.raises(LabNotFound):
        journal_mod.revoke_import(engine, "u2", imp["id"])
    assert journal_mod.list_trades(engine, "u1", imp["id"])  # 原账号不受影响
    assert consent_mod.active_consent(engine, "u2") is not None


def test_plans_are_isolated_between_accounts(engine):
    p = _plan(engine, "u1")
    assert plans_mod.list_plans(engine, "u1")
    assert plans_mod.list_plans(engine, "u2") == []
    with pytest.raises(LabNotFound):
        plans_mod.cancel_plan(engine, "u2", p["id"])


# ── ④ 撤销即物理删除 ─────────────────────────────────────────

def test_revoke_import_purges_rows_and_keeps_audit_counters(engine):
    consent_mod.grant_consent(engine, "u1")
    imp = _stage(engine, "u1", [
        _record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0),
        _record("2026-11-05 10:00:00", "600000.SH", "sell", 100, 11.0),
    ])["import"]
    journal_mod.authorize_trades(engine, "u1", imp["id"], all_rows=True)
    res = journal_mod.revoke_import(engine, "u1", imp["id"])
    assert res["deleted_trades"] == 2
    assert res["import"]["status"] == "revoked" and res["import"]["authorized_rows"] == 0
    assert res["import"]["trade_rows"] == 2  # 计数留着证明「确实导入过」
    assert res["import"]["file_fingerprint"]
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM trade_journal_trade")).scalar() == 0
    with pytest.raises(ValueError):
        journal_mod.authorize_trades(engine, "u1", imp["id"], all_rows=True)


def test_revoke_consent_purges_everything_and_invalidates_results(engine):
    consent_mod.grant_consent(engine, "u1")
    imp = _stage(engine, "u1", [
        _record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0),
        _record("2026-11-05 10:00:00", "600000.SH", "sell", 100, 11.0),
    ])["import"]
    journal_mod.authorize_trades(engine, "u1", imp["id"], all_rows=True)
    lab_mod.run(engine, "u1", bars_loader=lambda s, a, b: {})

    res = consent_mod.revoke_consent(engine, "u1")
    assert res["revoked"] == 1 and res["purged_trades"] == 2
    assert res["invalidated_runs"] >= 1
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM trade_journal_trade")).scalar() == 0
        assert conn.execute(sa.text("SELECT COUNT(*) FROM behavior_lab_run")).scalar() == 0
        assert conn.execute(sa.text("SELECT COUNT(*) FROM behavior_lab_finding")).scalar() == 0
    assert consent_mod.status(engine, "u1")["granted"] is False
    with pytest.raises(ConsentRequired):
        _stage(engine, "u1", [_record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0)],
               sha="b" * 64)


# ── ⑤ 环境分档 ───────────────────────────────────────────────

def test_environment_up_when_price_above_rising_mas(engine):
    _index_rows(engine, [100 + i * 0.5 for i in range(80)], start="2026-01-01")
    env = env_mod.resolve_environment(engine, "2026-03-22")
    assert env["key"] == "up" and env["basis"].startswith("前一交易日")
    assert env["ma20"] > env["ma60"] and env["close"] > env["ma20"]


def test_environment_down_when_price_below_falling_mas(engine):
    _index_rows(engine, [200 - i * 0.5 for i in range(80)], start="2026-01-01")
    env = env_mod.resolve_environment(engine, "2026-03-22")
    assert env["key"] == "down" and env["ma20"] < env["ma60"]


def test_environment_range_when_short_term_up_inside_long_term_down(engine):
    """长期下行里短期反弹：close > ma20 但 ma20 < ma60 → 只能是震荡，不算上行。"""
    closes = [200 - i for i in range(60)] + [140 + i for i in range(20)]
    _index_rows(engine, closes, start="2026-01-01")
    env = env_mod.resolve_environment(engine, "2026-03-22")
    assert env["key"] == "range"
    assert env["close"] > env["ma20"] and env["ma20"] < env["ma60"]


def test_environment_unknown_when_history_insufficient(engine):
    _index_rows(engine, [100 + i for i in range(30)], start="2026-01-01")
    env = env_mod.resolve_environment(engine, "2026-02-15")
    assert env["key"] == "unknown" and "不足" in env["reason"]


def test_environment_uses_only_previous_days(engine):
    """当日指数大涨不能改变当日档位 —— 否则就是用收盘信息解释盘中成交。"""
    closes = [100 + i * 0.5 for i in range(80)]
    _index_rows(engine, closes, start="2026-01-01")
    base = env_mod.resolve_environment(engine, "2026-03-22")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO index_daily(trade_date, code, market, close) VALUES "
            "('2026-03-22', '000001', 'CN', 999.0)"
        )
    after = env_mod.resolve_environment(engine, "2026-03-22")
    assert after["as_of"] == base["as_of"] and after["close"] == base["close"]


# ── ⑥ 四类行为 ───────────────────────────────────────────────

def _bars_up_to(day: str, n: int = 25, *, base=9.0, step=0.05):
    days = [d for d in _days("2026-10-01", 80) if d < day][-n:]
    out = []
    for i, d in enumerate(days):
        px = base + i * step
        out.append({"date": d, "open": px, "high": px + 0.1, "low": px - 0.1,
                    "close": px, "volume": 1000})
    return out


def test_chase_on_gap_above_threshold():
    bars = _bars_up_to("2026-11-03")
    prev_close = bars[-1]["close"]
    rt = {"symbol": "600000", "buy_date": "2026-11-03", "buy_price": prev_close * 1.05,
          "sell_date": "2026-11-10", "sell_price": prev_close, "quantity": 100}
    res = feat.chase_flags(rt, bars)
    assert res["status"] == "chase" and res["is_chase"] is True
    assert "前收" in res["reasons"][0]


def test_chase_normal_when_price_inside_range():
    bars = _bars_up_to("2026-11-03")
    prev_close = bars[-1]["close"]
    rt = {"symbol": "600000", "buy_date": "2026-11-03", "buy_price": prev_close * 1.001,
          "sell_date": "2026-11-10", "sell_price": prev_close, "quantity": 100}
    # 买在前收附近但已在 20 日区间上沿 → 仍算追高（区间分位判据）
    res = feat.chase_flags(rt, bars)
    assert res["range_pos"] is not None and res["range_pos"] >= feat.CHASE_RANGE_POS
    assert res["status"] == "chase"

    # 区间中部的买入不算追高
    mid = (bars[-1]["high"] + bars[-20]["low"]) / 2
    rt2 = {**rt, "buy_price": mid}
    res2 = feat.chase_flags(rt2, bars)
    assert res2["status"] == "normal"


def test_chase_unknown_without_previous_bar():
    rt = {"symbol": "600000", "buy_date": "2026-11-03", "buy_price": 10.0,
          "sell_date": "2026-11-10", "sell_price": 10.0, "quantity": 100}
    res = feat.chase_flags(rt, [])
    assert res["status"] == "unknown" and res["is_chase"] is None


def test_chase_uses_plan_threshold_when_pit_ok():
    """宽区间里买在前收上方 1%：区间分位不到 90%，只由计划阈值决定是否算追高。"""
    days = [d for d in _days("2026-10-01", 80) if d < "2026-11-03"][-20:]
    bars = [{"date": d, "open": 10.0, "high": 12.0, "low": 9.0, "close": 10.0, "volume": 1}
            for d in days]
    rt = {"symbol": "600000", "buy_date": "2026-11-03", "buy_price": 10.1,
          "sell_date": "2026-11-10", "sell_price": 10.0, "quantity": 100}
    assert feat.chase_flags(rt, bars)["range_pos"] == pytest.approx(round((10.1 - 9.0) / 3.0, 4))
    assert feat.chase_flags(rt, bars)["status"] == "normal"  # 1% < 默认 2%
    plan = {"id": 1, "pit_ok": True, "max_chase_pct": 3.0}
    assert feat.chase_flags(rt, bars, plan)["status"] == "normal"  # 1% < 3%
    plan_strict = {"id": 1, "pit_ok": True, "max_chase_pct": 0.5}
    assert feat.chase_flags(rt, bars, plan_strict)["status"] == "chase"  # 1% > 0.5%


def test_exit_early_and_good():
    days = _days("2026-11-05", 10)
    after_up = [{"date": d, "open": 10, "high": 11, "low": 9.9, "close": 10.8, "volume": 1}
                for d in days]
    rt = {"symbol": "600000", "buy_date": "2026-11-01", "buy_price": 9.0,
          "sell_date": "2026-11-04", "sell_price": 10.0, "quantity": 100}
    res = feat.exit_flags(rt, after_up)
    assert res["status"] == "early" and res["further_max_pct"] >= feat.EARLY_EXIT_GAIN

    after_down = [{"date": d, "open": 10, "high": 10.1, "low": 9.3, "close": 9.4, "volume": 1}
                  for d in days]
    res2 = feat.exit_flags(rt, after_down)
    assert res2["status"] == "good"

    flat = [{"date": d, "open": 10, "high": 10.1, "low": 9.8, "close": 10.0, "volume": 1}
            for d in days]
    assert feat.exit_flags(rt, flat)["status"] == "neutral"
    assert feat.exit_flags(rt, [])["status"] == "unknown"


def test_defense_breach_against_plan_stop():
    days = _days("2026-11-01", 8)
    bars = [{"date": d, "open": 10, "high": 10.2, "low": 8.8, "close": 9.0, "volume": 1}
            for d in days]
    rt = {"symbol": "600000", "buy_date": days[0], "buy_price": 10.0,
          "sell_date": days[4], "sell_price": 9.0, "quantity": 100}
    res = feat.defense_flags(rt, bars, {"id": 1, "pit_ok": True, "stop_loss": 9.2})
    assert res["status"] == "breached" and res["breached"] is True
    assert res["mae_pct"] < -0.1

    res_ok = feat.defense_flags(rt, bars, {"id": 1, "pit_ok": True, "stop_loss": 8.5})
    assert res_ok["status"] == "held_above_stop" and res_ok["breached"] is False

    # 没有事前计划时，深回撤单独成档，不冒充「破防守位」
    res_no_plan = feat.defense_flags(rt, bars, None)
    assert res_no_plan["status"] == "deep_drawdown_no_plan"

    # 事后登记的计划不能当止损基准
    res_late = feat.defense_flags(rt, bars, {"id": 1, "pit_ok": False, "stop_loss": 9.2})
    assert res_late["stop_loss"] is None


def test_plan_status_four_states(engine):
    rt = {"symbol": "600000.SH", "buy_date": "2026-11-10", "buy_price": 10.0}
    assert feat.plan_status(rt, None)["status"] == "off_plan"

    good = {"id": 1, "pit_ok": True, "entry_low": 9.5, "entry_high": 10.5}
    assert feat.plan_status(rt, good)["status"] == "planned"

    outside = {"id": 1, "pit_ok": True, "entry_low": 10.6, "entry_high": 11.0}
    assert feat.plan_status(rt, outside)["status"] == "off_plan_price"

    late = {"id": 1, "pit_ok": False, "pit_reason": "计划登记日晚于成交日", "entry_low": 9.5,
            "entry_high": 10.5}
    out = feat.plan_status(rt, late)
    assert out["status"] == "plan_late" and "晚于" in out["reason"]


def test_match_plan_requires_valid_window_and_marks_pit(engine):
    p = _plan(engine, "u1", valid_from="2026-11-01", valid_to="2026-11-30")
    plans = plans_mod.list_plans(engine, "u1")
    assert plans_mod.match_plan(plans, "600000.SH", "2026-11-10")["id"] == p["id"]
    assert plans_mod.match_plan(plans, "600000.SH", "2026-12-05") is None
    assert plans_mod.match_plan(plans, "000001.SZ", "2026-11-10") is None
    # 计划登记日晚于成交日 → pit_ok=False（演示：把 declared_date 挪到成交之后）
    shifted = [{**plans[0], "declared_date": "2026-11-20"}]
    hit = plans_mod.match_plan(shifted, "600000.SH", "2026-11-10")
    assert hit["pit_ok"] is False and hit["pit_reason"]


def test_pair_trades_fifo_keeps_leftovers_out_of_roundtrips():
    trades = [
        {"seq": 1, "trade_date": "2026-11-02", "trade_time": "09:35:00", "symbol": "A",
         "side": "buy", "quantity": 100, "price": 10.0, "fee": 5.0},
        {"seq": 2, "trade_date": "2026-11-05", "trade_time": "10:00:00", "symbol": "A",
         "side": "sell", "quantity": 100, "price": 11.0, "fee": 6.0},
        {"seq": 3, "trade_date": "2026-11-06", "trade_time": "10:00:00", "symbol": "B",
         "side": "buy", "quantity": 100, "price": 5.0, "fee": 1.0},
        {"seq": 4, "trade_date": "2026-11-09", "trade_time": "10:00:00", "symbol": "C",
         "side": "sell", "quantity": 100, "price": 7.0, "fee": 1.0},
    ]
    rts, left = feat.pair_trades(trades)
    assert len(rts) == 1
    rt = rts[0]
    assert rt["symbol"] == "A" and rt["net_pnl"] == pytest.approx(100.0 - 11.0)
    assert rt["hold_days"] == 3
    assert [x["symbol"] for x in left["open_lots"]] == ["B"]
    assert [x["symbol"] for x in left["orphan_sells"]] == ["C"]


# ── ⑦ 反事实 ─────────────────────────────────────────────────

def test_counterfactual_cost_capital_and_limits():
    days = _days("2026-10-28", 16)
    buy_day, sell_day = days[3], days[7]
    bars = [{"date": d, "open": 10, "high": 10.2, "low": 9.9, "close": 10.0, "volume": 1}
            for d in days]
    bars[3] = {"date": buy_day, "open": 10.5, "high": 11.0, "low": 10.5, "close": 11.0,
               "volume": 1}
    rt = {"symbol": "600000", "buy_date": buy_day, "buy_price": 11.0,
          "sell_date": sell_day, "sell_price": 10.0, "quantity": 100,
          "cost": 1100.0, "net_pnl": -100.0, "fee_total": 11.0, "hold_days": 4}
    out = cf_mod.analyze_roundtrip(rt, bars, index_return=0.01)
    assert out["cost"]["fee_bps"] == pytest.approx(11.0 / 1100.0 * 10000, rel=1e-6)
    assert out["cost"]["slippage_est"] == pytest.approx(1100.0 * 5 / 10000 * 2, rel=1e-6)
    assert out["capital"]["yuan_days"] == pytest.approx(4400.0)
    assert out["capital"]["opportunity_pnl"] == pytest.approx(11.0)
    # 买在前收 10.0 的 1100 → 涨停价 11.0，买入价正好是涨停价
    assert "limit_up_buy" in out["flags"]
    assert out["limits"]["limit_pct"] == 0.10
    assert any(r["rule"] == "hold_to_t3" and r["available"] for r in out["rules"])


def test_counterfactual_detects_t1_violation():
    days = _days("2026-11-01", 6)
    bars = [{"date": d, "open": 10, "high": 10.2, "low": 9.8, "close": 10.0, "volume": 1}
            for d in days]
    rt = {"symbol": "600000", "buy_date": days[2], "buy_price": 10.0,
          "sell_date": days[2], "sell_price": 10.0, "quantity": 100,
          "cost": 1000.0, "net_pnl": 0.0, "fee_total": 0.0, "hold_days": 0}
    out = cf_mod.analyze_roundtrip(rt, bars)
    assert out["limits"]["t1_violation"] is True and "t1_violation" in out["flags"]


def test_counterfactual_plan_rules_only_when_pit_ok():
    days = _days("2026-11-01", 15)
    bars = [{"date": d, "open": 10, "high": 10.2, "low": 9.0, "close": 9.6, "volume": 1}
            for d in days]
    rt = {"symbol": "600000", "buy_date": days[0], "buy_price": 10.0,
          "sell_date": days[8], "sell_price": 9.6, "quantity": 100,
          "cost": 1000.0, "net_pnl": -40.0, "fee_total": 4.0, "hold_days": 8}
    plan = {"id": 1, "pit_ok": True, "stop_loss": 9.5, "target_price": 12.0, "max_hold_days": 3}
    out = cf_mod.analyze_roundtrip(rt, bars, plan=plan)
    rules = {r["rule"]: r for r in out["rules"]}
    assert rules["stop_loss"]["triggered"] is True
    assert rules["stop_loss"]["cf_pnl"] == pytest.approx((9.5 - 10.0) * 100 - 4.0)
    assert rules["target"]["triggered"] is False
    assert rules["max_hold_days"]["triggered"] is True  # 8 天 > 3 天上限

    late = {**plan, "pit_ok": False}
    out2 = cf_mod.analyze_roundtrip(rt, bars, plan=late)
    assert not [r for r in out2["rules"] if r["rule"] == "stop_loss"]


def test_counterfactual_summary_counts_only_available():
    items = [
        {"net_pnl": -40.0, "flags": ["limit_up_buy"],
         "cost": {"fee_total": 4.0, "slippage_est": 1.0},
         "capital": {"yuan_days": 100.0, "opportunity_pnl": 2.0},
         "rules": [{"rule": "hold_to_t3", "available": True, "triggered": None,
                    "cf_pnl": 10.0, "delta_vs_actual": 50.0},
                   {"rule": "hold_to_t5", "available": False, "triggered": None,
                    "cf_pnl": None, "delta_vs_actual": None}]},
    ]
    s = cf_mod.summarize(items)
    assert s["net_pnl_total"] == -40.0 and s["fee_total"] == 4.0
    assert s["opportunity_n"] == 1 and s["opportunity_pnl_total"] == 2.0
    assert s["rule_deltas"]["hold_to_t3"]["n_available"] == 1
    assert s["rule_deltas"]["hold_to_t5"]["n_available"] == 0
    assert s["rule_deltas"]["hold_to_t5"]["delta_mean"] is None
    assert s["flags"]["limit_up_buy"] == 1


# ── ⑧ 证据门禁 ───────────────────────────────────────────────

def test_evidence_insufficient_below_min_sample():
    ev = rem_mod.grade_evidence("chase_high", hits=4, n=9)
    assert ev["grade"] == "insufficient" and ev["will_remind"] is False
    f = rem_mod.build_finding("chase_high", "all", n=9, hits=4)
    assert "样本不足" in f["statement"]
    assert rem_mod.build_reminders([f]) == []


def test_evidence_weak_when_point_estimate_crosses_but_lower_bound_does_not():
    ev = rem_mod.grade_evidence("chase_high", hits=5, n=12)
    assert ev["grade"] == "weak" and ev["will_remind"] is False
    assert ev["wilson_lower"] < ev["threshold"] <= ev["rate"]


def test_evidence_strong_produces_reminder():
    ev = rem_mod.grade_evidence("chase_high", hits=15, n=20)
    assert ev["grade"] == "strong" and ev["will_remind"] is True
    f = rem_mod.build_finding("chase_high", "up", n=20, hits=15)
    reminders = rem_mod.build_reminders([f])
    assert len(reminders) == 1
    assert reminders[0]["reminder_key"] == "chase_high:up"
    assert "追高" in reminders[0]["text"]


def test_evidence_no_pattern_is_not_a_reminder():
    ev = rem_mod.grade_evidence("defense_breach", hits=1, n=20)
    assert ev["grade"] == "adequate" and ev["will_remind"] is False
    f = rem_mod.build_finding("defense_breach", "all", n=20, hits=1)
    assert "未见达到阈值" in f["statement"]
    assert rem_mod.build_reminders([f]) == []


def test_finding_statement_uses_chinese_environment_label():
    f = rem_mod.build_finding("chase_high", "up", n=20, hits=15)
    assert "指数上行" in f["statement"] and "up 环境" not in f["statement"]
    reminders = rem_mod.build_reminders([f])
    assert "指数上行" in reminders[0]["text"]


def test_wilson_lower_is_below_point_estimate_and_zero_safe():
    assert rem_mod.wilson_lower(5, 10) < 0.5
    assert rem_mod.wilson_lower(10, 10) < 1.0
    assert rem_mod.wilson_lower(0, 10) == 0.0
    assert rem_mod.wilson_lower(0, 0) is None


# ── 编排与落库 ───────────────────────────────────────────────

def _authorized_journal(engine, uid="u1", records=None):
    consent_mod.grant_consent(engine, uid)
    recs = records or [
        _record("2026-11-02 09:35:00", "600000.SH", "buy", 100, 10.0, fee=5.0),
        _record("2026-11-06 10:00:00", "600000.SH", "sell", 100, 11.0, fee=6.0),
    ]
    imp = _stage(engine, uid, recs)["import"]
    journal_mod.authorize_trades(engine, uid, imp["id"], all_rows=True)
    return imp


def test_run_requires_consent(engine):
    with pytest.raises(ConsentRequired):
        lab_mod.compute(engine, "u1", bars_loader=lambda s, a, b: {})


def test_run_without_authorized_rows_is_unavailable(engine):
    consent_mod.grant_consent(engine, "u1")
    out = lab_mod.compute(engine, "u1", bars_loader=lambda s, a, b: {})
    assert out["available"] is False and "未授权" in out["reason"]
    assert out["findings"] == [] and out["reminders"] == []


def test_run_end_to_end_persists_and_is_idempotent(engine):
    _index_rows(engine, [100 + i * 0.5 for i in range(80)], start="2026-01-01")
    imp = _authorized_journal(engine)
    days = _days("2026-10-25", 30)
    bars = []
    for i, d in enumerate(days):
        px = 9.5 + i * 0.02
        bars.append({"date": d, "open": px, "high": px + 0.05, "low": px - 0.05,
                     "close": px, "volume": 1000})

    def loader(symbols, start, end):
        return {"600000": [b for b in bars if start <= b["date"] <= end]}

    out = lab_mod.run(engine, "u1", import_id=imp["id"], bars_loader=loader)
    assert out["available"] is True
    assert out["profile"]["roundtrips"] == 1
    assert out["profile"]["trades_authorized"] == 2
    assert out["run_id"]
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM behavior_lab_run")).scalar() == 1
        findings = conn.execute(sa.text("SELECT COUNT(*) FROM behavior_lab_finding")).scalar()
    # 维度 × 环境：至少「全环境」4 条
    assert findings >= 4

    again = lab_mod.run(engine, "u1", import_id=imp["id"], bars_loader=loader)
    assert again["run_id"] == out["run_id"]
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM behavior_lab_run")).scalar() == 1

    latest = lab_mod.latest(engine, "u1")
    assert latest["available"] is True and latest["run_id"] == out["run_id"]
    assert latest["profile"]["by_environment"] is not None


def test_run_records_environment_segments(engine):
    _index_rows(engine, [100 + i * 0.5 for i in range(80)], start="2026-01-01")
    _authorized_journal(engine)
    bars = [{"date": d, "open": 10, "high": 10.2, "low": 9.9, "close": 10.0, "volume": 1}
            for d in _days("2026-10-25", 30)]
    out = lab_mod.run(
        engine, "u1",
        bars_loader=lambda s, a, b: {"600000": [x for x in bars if a <= x["date"] <= b]},
    )
    rt = out["roundtrips"][0]
    assert rt["environment"] == "up"
    assert out["profile"]["by_environment"]["up"]["roundtrips"] == 1
    assert out["profile"]["env_unknown"] == 0


def test_bars_loader_key_mismatch_is_normalized(engine):
    """交割单代码带后缀、取数器按裸码返回时，**不能**把有日线判成缺数据。

    这是先红后修的反例：旧实现直接 `bars_by_symbol[rt["symbol"]]`（'600000.SH'），
    而 klines 用裸码 '600000' → 全部 unknown、no_bar_on_* 满屏。
    """
    _index_rows(engine, [100 + i * 0.5 for i in range(120)], start="2026-01-01")
    _authorized_journal(engine)  # 成交代码是 600000.SH
    days = _days("2026-10-01", 40)
    bars = [{"date": d, "open": 10.05, "high": 10.2, "low": 9.9, "close": 10.1, "volume": 1000}
            for d in days]
    out = lab_mod.run(
        engine, "u1",
        bars_loader=lambda s, a, b: {"600000": [x for x in bars if a <= x["date"] <= b]},
    )
    rt = out["roundtrips"][0]
    assert rt["chase"]["status"] in ("chase", "normal"), rt["chase"]
    assert rt["defense"]["status"] != "unknown", rt["defense"]
    assert "no_bar_on_buy_date" not in (out["profile"]["counterfactual"]["flags"] or {})
    rules = out["profile"]["counterfactual"]["rule_deltas"]
    assert rules["hold_to_t3"]["n_available"] == 1


def test_run_without_bars_marks_unknown_instead_of_guessing(engine):
    _index_rows(engine, [100 + i * 0.5 for i in range(80)], start="2026-01-01")
    _authorized_journal(engine)
    out = lab_mod.run(engine, "u1", bars_loader=lambda s, a, b: {})
    assert out["available"] is True
    rt = out["roundtrips"][0]
    assert rt["chase"]["status"] == "unknown"
    assert rt["exit"]["status"] == "unknown"
    assert rt["defense"]["status"] == "unknown"
    assert "日线" in out["profile"]["bars_error"]


def test_ack_reminder_keeps_ack_after_rerun(engine):
    consent_mod.grant_consent(engine, "u1")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO behavior_lab_reminder(run_id, finding_id, user_id, reminder_key, "
            "dimension, environment, text, evidence_grade, sample_size) "
            "VALUES (1, 1, 'u1', 'chase_high:all', 'chase_high', 'all', 'x', 'strong', 20)"
        )
        rid = conn.execute(sa.text("SELECT id FROM behavior_lab_reminder")).scalar()
    first = lab_mod.acknowledge_reminder(engine, "u1", int(rid))
    assert first["changed"] is True and first["acknowledged_at"]
    second = lab_mod.acknowledge_reminder(engine, "u1", int(rid))
    assert second["changed"] is False and second["already"] is True
    with pytest.raises(LabNotFound):
        lab_mod.acknowledge_reminder(engine, "u2", int(rid))
