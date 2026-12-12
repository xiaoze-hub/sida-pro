# -*- coding: utf-8 -*-
"""P2a 同池量化对照的钉子（2026-12-12）。

钉什么：
  ① **同日同池等权**：基准只取信号日当天、同一可成交池；增量 = 信号日均值 − 基准日均值，
     每个交易日一票（不是把 4000 只票的大池和 3 条信号混算）；
  ② **可执行口径**：次日开盘买入 → 第 n 根收盘卖出，扣往返成本；一字涨停买不进 /
     一字跌停卖不出只从 exec 剔除，gross 保留；
  ③ **不可成交 / 未知分开**：缺第 n 根 → unknown（绝不当 0）；
  ④ **严格可见性**：verified / recorded_same_day / unverified 三档分行，永不合并；
  ⑤ **样本不足不给数字**：默认阈值下全部指标为 None，只报样本量；
  ⑥ **交易日聚类区间**：同种子可复现、区间有上下界；
  ⑦ **落库幂等 + 老代码可读**（迁移回退 = 只加表，不动 decision_log）。

全部用隔离 SQLite 文件库 + 合成行情（不联网、不读生产）。
"""
from __future__ import annotations

import pytest
import sqlalchemy as sa

from src.core import signal_baseline as sb
from src.web.migrations import (
    _m175_decision_log,
    _m261_decision_hypothesis_journal,
    _m262_signal_baseline_snapshot,
    _m263_signal_candidate_pool,
)

DAYS = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"]

#: 合成行情（明确标注：非真实市场数据，只为把口径钉死）。
#: A=主板票（信号来源），B=创业板票（只进池），C=另一只池内票。
BARS = {
    "600000": [
        (10.00, 10.10, 9.90, 10.00),
        (10.20, 10.30, 10.00, 10.20),
        (10.30, 10.40, 9.80, 10.00),
        (10.00, 10.10, 9.70, 9.90),
        (9.90, 10.00, 9.60, 9.80),
        (9.80, 9.90, 9.70, 9.80),
    ],
    "300001": [
        (20.00, 20.20, 19.80, 20.00),
        (20.40, 20.60, 20.20, 20.40),
        (20.60, 20.80, 20.00, 20.40),
        (20.40, 20.60, 20.10, 20.50),
        (20.50, 20.70, 20.30, 20.60),
        (20.60, 20.80, 20.40, 20.70),
    ],
    "000001": [
        (8.00, 8.10, 7.90, 8.00),
        (8.05, 8.15, 8.00, 8.10),
        (8.10, 8.20, 8.00, 8.05),
        (8.05, 8.15, 7.95, 8.00),
        (8.00, 8.10, 7.90, 8.05),
        (8.05, 8.15, 8.00, 8.10),
    ],
}


def _engine(tmp_path):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'baseline.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        _m175_decision_log(conn)
        _m261_decision_hypothesis_journal(conn)
        _m262_signal_baseline_snapshot(conn)
        _m263_signal_candidate_pool(conn)
        # 迁移 184/197/198 加的列（本测试只关心 regime 分桶, 其余按不存在处理也无妨）
        conn.exec_driver_sql("ALTER TABLE decision_log ADD COLUMN regime VARCHAR(16)")
        conn.exec_driver_sql("ALTER TABLE decision_log ADD COLUMN outcome_state VARCHAR(24)")
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
            "source TEXT, quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, "
            "close FLOAT, volume FLOAT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE index_daily(trade_date VARCHAR(10), code VARCHAR(16), market VARCHAR(8), "
            "close FLOAT)"
        )
        for sym, rows in BARS.items():
            for day, (o, h, low, c) in zip(DAYS, rows):
                conn.exec_driver_sql(
                    "INSERT INTO klines VALUES (?, 'CN', '1d', 'qfq', 'tq', 1, ?, ?, ?, ?, ?, 1000)",
                    (sym, f"{day} 00:00:00", o, h, low, c),
                )
        # 上证前置 30 个真实交易日，避免周末、缺整月的假序列。
        from src.core.trading_calendar import prev_trading_day
        from datetime import date
        cursor = date.fromisoformat(DAYS[0])
        for i in reversed(range(30)):
            cursor = prev_trading_day(cursor)
            conn.exec_driver_sql(
                "INSERT INTO index_daily VALUES (?, '000001', 'CN', ?)",
                (cursor.isoformat(), 3000.0 + i * 10.0),
            )
        for day in DAYS:
            conn.exec_driver_sql(
                "INSERT INTO index_daily VALUES (?, '000001', 'CN', ?)", (day, 3400.0)
            )
    return eng


def _seed_signal(
    eng,
    *,
    symbol="600000",
    day="20261103",
    kind="resonance3",
    created="2026-11-03 16:10:00",
    regime=None,
):
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO decision_log (signal_kind, symbol, trade_date, price_at_signal, "
            "context_json, source, created_at) VALUES (?, ?, ?, NULL, '{}', 'unit', ?)",
            (kind, symbol, day, created),
        )
        if regime is not None:
            conn.exec_driver_sql(
                "UPDATE decision_log SET regime = ? WHERE signal_kind = ? AND symbol = ? AND trade_date = ?",
                (regime, kind, symbol, day),
            )


def _seed_first_seen(eng, *, symbol="600000", day="20261103", kind="resonance3",
                     seen="2026-11-03", pool=("600000.SH", "300001.SZ"), regime=None,
                     stamp=None, run_id=None):
    from src.core.decision_hypothesis import observe_signal, pool_fingerprint

    ctx = {"bar_date": day, "scan_complete": True}
    import json
    with eng.begin() as conn:
        log_id = conn.exec_driver_sql(
            "UPDATE decision_log SET source='resonance_scan', context_json=? "
            "WHERE signal_kind=? AND symbol=? AND trade_date=? RETURNING id",
            (json.dumps(ctx), kind, symbol, day),
        ).scalar_one()
        observe_signal(
            eng, connection=conn, decision_log_id=log_id, signal_kind=kind, symbol=symbol,
            trade_date=day, source="resonance_scan", context=ctx, price=None, regime=regime,
            visible_at=stamp or f"{seen}T16:20:00+08:00", algorithm="resonance_scan.v1",
            run_id=run_id or "run-" + day, pool_version=pool_fingerprint(pool),
        )


def _match(eng, day="20261103", *, regime=None, pool=("600000.SH", "300001.SZ"),
           picks=("600000",)) -> None:
    from unittest.mock import patch
    from src.core.signal_pool import freeze_batch

    stamp = f"{day[:4]}-{day[4:6]}-{day[6:]}T16:20:00+08:00"
    batch = [{"symbol": code, "signal_kind": "resonance3", "trade_date": day} for code in picks]
    with patch("src.core.signal_pool.now_cst", return_value=stamp):
        assert freeze_batch("resonance3", pool, batch, engine=eng, run_id="run-" + day)
    for code in picks:
        _seed_first_seen(eng, symbol=code, day=day, stamp=stamp, pool=pool, regime=regime)


def _item(data, *, kind, cohort, horizon):
    for it in data["items"]:
        if it["signal_kind"] == kind and it["cohort"] == cohort and it["horizon"] == horizon:
            return it
    raise AssertionError(f"缺 {kind}/{cohort}/T+{horizon}: {[(i['signal_kind'], i['cohort'], i['horizon']) for i in data['items']]}")


# ── ① 同日同池等权 + 增量 ────────────────────────────────────────────────────
def test_same_day_pool_equal_weight_and_excess(tmp_path):
    eng = _engine(tmp_path)
    # 两天各一条信号（T+1），冻结 A/B，K=1 对照只能 B；C 只进市场参考
    _seed_signal(eng, day="20261103", created="2026-11-03 16:10:00")
    _seed_signal(eng, day="20261104", created="2026-11-04 16:10:00")
    _match(eng)
    _match(eng, "20261104")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    assert data["available"] and data["universe_size"] == 3

    it = _item(data, kind="resonance3", cohort="verified", horizon=1)
    assert it["match"]["paired_slots"] == 2
    assert it["insufficient"] is False
    # 账本口径（收盘→收盘）: 11-03 A: 10.20→10.00；11-04 A: 10.00→9.90
    sig_gross = [((10.00 - 10.20) / 10.20) * 100.0, ((9.90 - 10.00) / 10.00) * 100.0]
    pool_gross = []
    for i in (1, 2):
        rets = []
        for rows in [BARS["300001"]]:
            c0, c1 = rows[i][3], rows[i + 1][3]
            rets.append((c1 - c0) / c0 * 100.0)
        pool_gross.append(sum(rets) / len(rets))
    expected_excess = sum(s - p for s, p in zip(sig_gross, pool_gross)) / 2.0
    assert abs(it["gross"]["excess_ret_pct"] - expected_excess) < 1e-3
    # 每个交易日一票 ⇒ n_days = 2（不是把 2 条信号和 6 个池子样本混算）
    assert it["gross"]["n_days"] == 2 and it["exec"]["n_days"] == 2
    # 基准展示值 = 同一批配对日的等权平均
    assert abs(it["gross"]["baseline_avg_ret_pct"] - sum(pool_gross) / 2.0) < 1e-3


# ── ② 可执行口径: 次日开盘 + 成本 + T+1（当日买入不能当日卖） ───────────────
def test_exec_uses_next_open_and_charges_cost(tmp_path):
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103")
    _match(eng)
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1,
                      cost_bps=20.0)
    it = _item(data, kind="resonance3", cohort="verified", horizon=1)
    # 11-03 信号: 11-04 开盘 10.30 买入；T+1 ⇒ 卖出最早 11-05 收盘 9.90（不是 11-04 收盘）
    raw = (9.90 - 10.30) / 10.30 * 100.0
    assert abs(it["exec"]["avg_ret_pct"] - (raw - 0.20)) < 1e-3
    assert it["cost_bps"] == 20.0
    # 最大不利波动: 买入(11-04 开盘 10.30) 到卖出(11-05 收盘) 期内最低 9.70
    assert abs(it["exec"]["mae_pct"] - ((9.70 - 10.30) / 10.30 * 100.0)) < 1e-3


def test_exec_sell_bar_is_strictly_after_buy_day_and_matches_gross_for_n3(tmp_path):
    """T+1 钉子：n=1 的 exec 卖出根 = 买入次日；n≥2 时 exec 与 gross 同一退出根。"""
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103")
    _match(eng)
    data = sb.compute(eng, days=60, horizons=[1, 3], as_of="2026-11-10",
                      min_sample=1, min_days=1, cost_bps=20.0)
    it1 = _item(data, kind="resonance3", cohort="verified", horizon=1)
    it3 = _item(data, kind="resonance3", cohort="verified", horizon=3)
    # n=1: 11-04 开 10.30 买 → 11-05 收 9.90 卖（若按 T+0 会错成 11-04 收 10.00）
    assert abs(it1["exec"]["avg_ret_pct"] - ((9.90 - 10.30) / 10.30 * 100.0 - 0.20)) < 1e-3
    # n=3: 11-04 开 10.30 买 → 11-06 收 9.80 卖（与 gross 的退出根相同: 11-03 → 11-06 收）
    assert abs(it3["exec"]["avg_ret_pct"] - ((9.80 - 10.30) / 10.30 * 100.0 - 0.20)) < 1e-3
    assert abs(it3["gross"]["avg_ret_pct"] - ((9.80 - 10.20) / 10.20 * 100.0)) < 1e-3


# ── ③ 一字涨停买不进 / 一字跌停卖不出 ───────────────────────────────────────
def test_one_price_limit_up_entry_is_untradable_but_gross_kept(tmp_path):
    eng = _engine(tmp_path)
    # 把 11-04（信号次日）改成一根一字涨停: 前收 10.20 → 涨停 11.22
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE klines SET open=11.22, high=11.22, low=11.22, close=11.22 "
            "WHERE symbol='600000' AND ts LIKE '2026-11-04%'"
        )
    _seed_signal(eng, day="20261103")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = _item(data, kind="resonance3", cohort="recorded_same_day", horizon=1)
    assert it["tradability"]["untradable_entry"] == 1
    assert it["exec"]["n"] == 0, "一字涨停买不进 ⇒ 不进可执行样本"
    assert it["gross"]["n"] == 1, "账本口径保留, 只标注不可成交"
    # 没有可执行样本 ⇒ 不给可执行增量（不能拿买不进的票算 α）
    assert it["exec"]["excess_ret_pct"] is None


def test_one_price_limit_down_exit_is_untradable(tmp_path):
    eng = _engine(tmp_path)
    # 11-04 收盘 9.90 → 11-05 收盘 9.80 作为前收；T+1 卖出根是 11-06 → 一字跌停 8.82
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE klines SET open=8.82, high=8.82, low=8.82, close=8.82 "
            "WHERE symbol='600000' AND ts LIKE '2026-11-06%'"
        )
    _seed_signal(eng, day="20261104", created="2026-11-04 16:10:00")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = _item(data, kind="resonance3", cohort="recorded_same_day", horizon=1)
    assert it["tradability"]["untradable_exit"] == 1
    assert it["exec"]["n"] == 0
    assert it["gross"]["n"] == 1


# ── ④ 缺第 n 根 = unknown，不是 0 ───────────────────────────────────────────
def test_missing_nth_bar_is_unknown_not_zero(tmp_path):
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261109", created="2026-11-09 16:10:00")  # 最后一天, 没有次日
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = _item(data, kind="resonance3", cohort="recorded_same_day", horizon=1)
    assert it["tradability"]["unknown"] == 1
    assert it["exec"]["avg_ret_pct"] is None and it["gross"]["avg_ret_pct"] is None
    assert it["exec"]["n"] == 0 and it["gross"]["n"] == 0


def test_suspended_gap_rows_are_excluded_with_explicit_count(tmp_path):
    """账本已判「停牌跨期」的行：与 stats() 同口径剔除, 不能算成收益, 也不能静默消失。"""
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103")
    with eng.begin() as conn:
        conn.exec_driver_sql("UPDATE decision_log SET outcome_state='suspended_gap'")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = _item(data, kind="resonance3", cohort="recorded_same_day", horizon=1)
    assert it["tradability"]["unknown"] == 1
    assert it["gross"]["n"] == 0 and it["exec"]["n"] == 0
    assert "停牌跨期" in it["note"]


def test_signal_without_any_kline_is_counted_unknown_not_dropped(tmp_path):
    """池内完全没有该标的 K 线（退市/未回补）: 必须显式计入 unknown, 不许静默丢行。"""
    eng = _engine(tmp_path)
    _seed_signal(eng, symbol="600519", day="20261103")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = _item(data, kind="resonance3", cohort="recorded_same_day", horizon=1)
    assert it["n_rows"] == 1 and it["tradability"]["unknown"] == 1
    assert it["gross"]["n"] == 0 and it["exec"]["n"] == 0
    assert it["insufficient"] is True


# ── ⑤ 严格可见性三档隔离 ────────────────────────────────────────────────────
def test_cohorts_never_merge(tmp_path):
    eng = _engine(tmp_path)
    _seed_signal(eng, symbol="600000", day="20261103", kind="resonance3", created="2026-11-03 16:00:00")
    _seed_first_seen(eng, symbol="600000", day="20261103", kind="resonance3", seen="2026-11-03")
    _seed_signal(eng, symbol="300001", day="20261103", kind="gs_cross", created="2026-11-03 16:00:00")
    _seed_signal(eng, symbol="000001", day="20261103", kind="demon_pool", created="2026-12-01 10:00:00")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-12-10", min_sample=1, min_days=1)
    assert data["cohorts"] == {"verified": 1, "recorded_same_day": 1, "unverified": 1}
    kinds = {(it["signal_kind"], it["cohort"]) for it in data["items"]}
    assert ("resonance3", "verified") in kinds
    assert ("gs_cross", "recorded_same_day") in kinds
    assert ("demon_pool", "unverified") in kinds
    # 同一条信号不会出现在两个 cohort 里
    assert len({(it["signal_kind"], it["cohort"]) for it in data["items"]}) == len(data["items"])
    # verified 档只统计它自己那一条（不会把 3 条混算）
    verified = _item(data, kind="resonance3", cohort="verified", horizon=1)
    assert verified["n_rows"] == 1


def test_first_seen_after_signal_day_is_not_verified(tmp_path):
    """首次可见晚于信号日 = 事后才看见（前视），必须落回 recorded/unverified。"""
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103", created="2026-11-03 16:00:00")
    _seed_first_seen(eng, day="20261103", seen="2026-11-05")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    assert data["cohorts"]["verified"] == 0
    assert data["cohorts"]["recorded_same_day"] == 1


# ── ⑥ 样本不足不给数字 ──────────────────────────────────────────────────────
def test_insufficient_samples_withhold_numbers(tmp_path):
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10")  # 默认 min_sample=30
    it = _item(data, kind="resonance3", cohort="recorded_same_day", horizon=1)
    assert it["insufficient"] is True
    assert it["exec"]["excess_ret_pct"] is None
    assert it["exec"]["avg_ret_pct"] is None
    assert it["gross"]["excess_win_pp"] is None
    assert "样本不足" in it["note"]


# ── ⑦ 交易日聚类区间：可复现、有界 ──────────────────────────────────────────
def test_cluster_bootstrap_is_deterministic_and_bounded():
    vals = [-2.0, 0.5, 1.5, 3.0, -1.0, 0.2, 0.8, 2.2]
    a = sb._cluster_bootstrap_ci(vals, reps=300, seed=12345)
    b = sb._cluster_bootstrap_ci(vals, reps=300, seed=12345)
    assert a == b
    lo, hi = a
    assert lo is not None and hi is not None
    assert lo <= hi
    assert lo <= sum(vals) / len(vals) + 1e-9, "区间应包住样本均值附近"
    assert sb._cluster_bootstrap_ci([1.0]) == (None, None)


# ── ⑧ 环境分层 ──────────────────────────────────────────────────────────────
def test_regime_and_market_env_strata(tmp_path):
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103", created="2026-11-03 16:10:00", regime="ferment")
    _seed_signal(eng, day="20261104", created="2026-11-04 16:10:00", regime="ebb")
    _match(eng, regime="ferment")
    _match(eng, "20261104", regime="ebb")
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = _item(data, kind="resonance3", cohort="verified", horizon=1)
    dims = {(s["dimension"], s["key"]) for s in it["strata"]}
    assert ("regime", "ferment") in dims and ("regime", "ebb") in dims
    env_keys = {k for d, k in dims if d == "env"}
    assert env_keys, "必须有大盘环境分层"
    assert env_keys != {"unknown"}, "有指数历史时不能整层 unknown（曾因 compact/ISO 日期格式不一致踩过）"


# ── ⑨ 落库幂等 + 读取 ───────────────────────────────────────────────────────
def test_refresh_persist_and_load_roundtrip(tmp_path):
    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103")
    _match(eng)
    first = sb.refresh(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    assert first["ok"] and first["written"] >= 1
    n1 = eng.connect().execute(sa.text("SELECT COUNT(*) FROM signal_baseline_snapshot")).scalar()
    second = sb.refresh(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    n2 = eng.connect().execute(sa.text("SELECT COUNT(*) FROM signal_baseline_snapshot")).scalar()
    assert n2 == n1, "同一快照日重跑必须更新, 不堆行"
    assert second["written"] == first["written"]

    data = sb.load(eng)
    assert data["available"] and data["as_of_date"] == "20261110"
    assert data["cohort_labels"]["verified"]
    it = _item(data, kind="resonance3", cohort="verified", horizon=1)
    assert it["exec"]["excess_ret_pct"] is not None
    assert it["strata"] == [] or isinstance(it["strata"], list)


def test_load_without_table_is_explicit(tmp_path):
    eng = sa.create_engine(f"sqlite:///{tmp_path / 'bare.db'}")
    data = sb.load(eng)
    assert data["available"] is False and data["reason"]


# ── ⑩ 迁移：重跑幂等 + 不动 decision_log（回退 = 旧代码照读） ────────────────
def test_migration_262_is_additive_and_idempotent(tmp_path):
    from src.core.decision_log import stats

    eng = _engine(tmp_path)
    _seed_signal(eng, day="20261103")
    with eng.begin() as conn:
        _m262_signal_baseline_snapshot(conn)  # 重跑不报错
        _m175_decision_log(conn)  # 旧迁移重跑也不会 drop 新表
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(decision_log)")}
    assert "signal_baseline_snapshot" not in cols
    assert "ret_t1" in cols, "decision_log 结构没被新迁移改动（回退时旧代码可照读）"
    out = stats(eng, days=60)
    assert out["rows"] and out["rows"][0]["signal_kind"] == "resonance3"


def test_category_mapping_covers_known_and_falls_back():
    assert sb.categorize("resonance3")[0] == "resonance"
    assert sb.categorize("gs_cross")[0] == "trend"
    assert sb.categorize("demon_pool") == ("demon_factor", "妖股因子入池")
    assert sb.categorize("bdqk_confirm")[0] == "mnemonic"
    assert sb.categorize("something_new")[0] == "other"
    assert sb.categorize("dark_cluster")[0] == "dark_flow", "未登记但可按关键词归族"

@pytest.mark.parametrize("change", [
    "scope='user:u2'", "scope='unknown'", "origin='ai'", "run_id='different'",
    "algorithm='unknown'", "first_seen_state='date_only'",
    "first_seen_at='2026-11-03T16:20:00'", "first_seen_at='2026-11-03T16:20:00Z'",
])
def test_public_stats_reject_wrong_evidence(tmp_path, change: str) -> None:
    eng = _engine(tmp_path)
    _seed_signal(eng)
    _seed_first_seen(eng)
    with eng.begin() as conn:
        conn.exec_driver_sql("UPDATE decision_hypothesis SET " + change)
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    assert data["cohorts"]["verified"] == 0


def test_later_source_or_context_cannot_reuse_first_seen(tmp_path) -> None:
    eng = _engine(tmp_path)
    _seed_signal(eng)
    _seed_first_seen(eng)
    with eng.begin() as conn:
        conn.exec_driver_sql("UPDATE decision_log SET source='other', context_json='{\"v\":2}'")
    assert sb.compute(eng, days=60, as_of="2026-11-10")["cohorts"]["verified"] == 0

@pytest.mark.parametrize("sql", [
    "UPDATE klines SET quality_flag=0, volume=0 WHERE symbol='600000'",
    "UPDATE klines SET volume=0 WHERE symbol='600000' AND ts LIKE '2026-11-04%'",
    "UPDATE klines SET quality_flag=0 WHERE symbol='600000' AND ts LIKE '2026-11-05%'",
    "DELETE FROM klines WHERE symbol='600000' AND ts LIKE '2026-11-04%'",
    "UPDATE klines SET low=11 WHERE symbol='600000' AND ts LIKE '2026-11-04%'",
    "INSERT INTO klines SELECT * FROM klines WHERE symbol='600000' AND ts LIKE '2026-11-04%'",
    "UPDATE klines SET open=10.71, high=10.71, low=10.71, close=10.71 "
    "WHERE symbol='600000' AND ts LIKE '2026-11-04%'",
])
def test_bad_or_missing_session_never_skips_to_next_bar(tmp_path, sql: str) -> None:
    eng = _engine(tmp_path)
    _seed_signal(eng)
    _match(eng)
    with eng.begin() as conn:
        conn.exec_driver_sql(sql)
    it = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)["items"][0]
    assert it["exec"]["n"] == it["exec"]["n_days"] == it["n_days"] == 0
    assert it["insufficient"] and it["exec"]["avg_ret_pct"] is None
    assert it["tradability"]["unknown"] == 1

@pytest.mark.parametrize("evidence", [True, False])
def test_no_frozen_pool_no_matched_result(tmp_path, evidence: bool) -> None:
    eng = _engine(tmp_path)
    _seed_signal(eng)
    if evidence:
        _seed_first_seen(eng)
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = data["items"][0]
    assert it["insufficient"] and it["n_days"] == 0
    assert it["exec"]["excess_ret_pct"] is None and it["gross"]["baseline_avg_ret_pct"] is None
    assert it["match"]["unverified_days"] == 1
    assert it["market_reference"]["gross_avg_ret_pct"] is not None
    assert all(s["insufficient"] for s in it["strata"])

def test_failed_control_does_not_get_replaced_by_out_of_pool_survivor(tmp_path) -> None:
    eng = _engine(tmp_path)
    _seed_signal(eng)
    _match(eng)
    with eng.begin() as conn:
        conn.exec_driver_sql("UPDATE klines SET volume=0 WHERE symbol='300001' AND ts LIKE '2026-11-05%'")
    it = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)["items"][0]
    assert it["gross"]["n_days"] == 1 and it["exec"]["n_days"] == it["n_days"] == 0
    assert it["insufficient"] and it["match"]["control_unknown"] == 1
    assert it["match"]["paired_slots"] == 0 and it["exec"]["excess_ret_pct"] is None


def test_fixed_two_slots_all_or_none(tmp_path) -> None:
    eng = _engine(tmp_path)
    with eng.begin() as conn:
        conn.exec_driver_sql("INSERT INTO klines SELECT '600001',market,period,adjust,source,quality_flag,"
                             "ts,open,high,low,close,volume FROM klines WHERE symbol='000001'")
    picks = ("600000", "000001")
    for code in picks:
        _seed_signal(eng, symbol=code)
    _match(eng, picks=picks, pool=("600000.SH", "300001.SZ", "600001.SH", "000001.SZ"))
    opts = dict(days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    it = sb.compute(eng, **opts)["items"][0]
    assert it["match"]["paired_slots"] == 2 and it["n_days"] == 1
    with eng.begin() as conn:
        conn.exec_driver_sql("DELETE FROM klines WHERE symbol='600001'")
    it = sb.compute(eng, **opts)["items"][0]
    assert it["match"]["paired_slots"] == 0 and it["n_days"] == 0

@pytest.mark.parametrize("private,source_day,matched", [
    (False, "20261103", True), (True, "20261103", False), (False, None, False),
    (False, "20261102", False),
])
def test_gs_freezes_public_current_scan_only(tmp_path, monkeypatch, private: bool,
                                            source_day: str | None, matched: bool) -> None:
    from src.core import market_scan, signal_pool
    from src.db import session

    eng = _engine(tmp_path)
    monkeypatch.setattr(session, "get_write_engine", lambda: eng)
    monkeypatch.setattr(signal_pool, "now_cst", lambda: "2026-11-03T16:40:00+08:00")
    pool = ["600000", "300001"]
    monkeypatch.setattr(market_scan, "_default_cn_universe", lambda: pool)
    monkeypatch.setattr(market_scan, "_per_stock_metrics", lambda code, *_: dict(
        symbol=code, close_date="20261103", new_g=False, dark_net=None, activity=None,
        gs_cross_side="G" if code == pool[0] else None, gs_cross_status="待确认",
        gs_cross_price=10.2, gs_cross_date=source_day,
    ))
    market_scan.scan(symbols=pool if private else None, with_zljc=False)
    data = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    assert any(it["n_days"] == 1 for it in data["items"]) is matched
    with eng.connect() as conn:
        assert conn.scalar(sa.text("SELECT COUNT(*) FROM signal_candidate_pool")) == int(matched)


def test_demon_only_current_event_can_bind_to_factor_batch(tmp_path, monkeypatch) -> None:
    from src.core import demon_factors, signal_pool
    from src.db import session

    eng = _engine(tmp_path)
    monkeypatch.setattr(session, "get_write_engine", lambda: eng)
    monkeypatch.setattr(signal_pool, "now_cst", lambda: "2026-11-03T16:40:00+08:00")
    batch = [dict(symbol="600000", trade_date="20261103", grade="活跃", price=10.2),
             dict(symbol="300001", trade_date="20261102", grade="活跃", price=20.0)]
    assert demon_factors._log_demon_signals(batch, universe=["600000", "300001"]) == 2
    out = sb.compute(eng, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    assert out["cohorts"]["verified"] == 1
    assert sum(i["match"]["paired_slots"] for i in out["items"]) == 1


def test_invalid_asof_does_not_default_to_latest(tmp_path) -> None:
    eng = _engine(tmp_path)
    _seed_signal(eng)
    assert sb.refresh(eng, days=60, as_of="2026-11-10")["ok"]
    for day in ("bad", "20261110invalid", "2026-02-30", "20991231"):
        assert not sb.load(eng, as_of=day)["available"]
        assert not sb.compute(eng, as_of=day)["available"]


def test_market_env_missing_session_is_unknown(tmp_path) -> None:
    eng = _engine(tmp_path)
    with eng.begin() as conn:
        conn.exec_driver_sql("DELETE FROM index_daily WHERE trade_date='2026-11-02'")
    assert sb._load_market_env(eng, "2026-10-01", "2026-11-03")["2026-11-03"] == "unknown"


@pytest.mark.parametrize("stamp", ["2026-11-03T10:00:00+08:00", "2026-11-03T16:20:00"])
def test_close_batch_requires_real_after_close_instant(tmp_path, monkeypatch, stamp: str) -> None:
    from src.core import signal_pool

    eng = _engine(tmp_path)
    monkeypatch.setattr(signal_pool, "now_cst", lambda: stamp)
    rows = [dict(signal_kind="resonance3", trade_date="20261103", symbol="600000")]
    assert not signal_pool.freeze_batch("resonance3", list(BARS), rows, engine=eng)
    with eng.connect() as conn:
        assert not conn.scalar(sa.text("SELECT COUNT(*) FROM signal_candidate_pool"))
