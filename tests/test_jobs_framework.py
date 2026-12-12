"""作业框架测试(2026-09-12, 借鉴 TSP): 单飞复用 / 停滞自愈 / 协作取消 / 进度落库。"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import src.core.jobs as J
import src.db.session as dbs


@pytest.fixture()
def store(monkeypatch):
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.begin() as conn:
        from src.web.migrations import _m165_app_jobs_table

        _m165_app_jobs_table(conn)
    monkeypatch.setattr(dbs, "engine", eng)
    return J.JobStore()


def test_create_progress_and_read_back(store):
    jid, is_new = store.create("theme_mood_scan", "题材情绪分扫描")
    assert is_new is True
    store.start(jid, "scanning")
    store.progress(jid, 42, "scanning", "已扫 210/521 题材")
    row = store.get(jid)
    assert row["status"] == "running" and row["progress"] == 42
    assert row["message"] == "已扫 210/521 题材"
    store.succeed(jid, "rows=521")
    done = store.get(jid)
    assert done["status"] == "succeeded" and done["progress"] == 100 and done["finished_at"]
    assert store.active(kind="theme_mood_scan") == []          # 结束后不再活跃
    assert store.recent()[0]["id"] == jid                       # 近期列表按时间倒序


def test_single_flight_reuses_active_job(store):
    first, new1 = store.create("resonance_scan")
    second, new2 = store.create("resonance_scan")
    assert new1 is True and new2 is False
    assert first == second                                      # 重复点击不并发起第二个
    assert store.active() and len(store.active()) == 1
    store.succeed(first)
    third, new3 = store.create("resonance_scan")                # 结束后可再起
    assert new3 is True and third != first


def test_different_kinds_do_not_block_each_other(store):
    a, _ = store.create("theme_mood_scan")
    b, is_new = store.create("resonance_scan")
    assert is_new is True and a != b


def test_reap_stale_fails_frozen_jobs(store):
    from datetime import datetime, timedelta

    jid, _ = store.create("theme_mood_scan")
    store.start(jid)
    # 手工把 updated_at 推到停滞窗口之外
    old = datetime.now() - timedelta(seconds=J.STALL_SECONDS + 120)
    with dbs.engine.begin() as c:
        c.execute(text("UPDATE app_jobs SET updated_at = :t WHERE id = :i"), {"t": old, "i": jid})
    assert store.reap_stale() == 1
    row = store.get(jid)
    assert row["status"] == "failed" and "无进度更新" in row["error"]
    # 新鲜任务不被误杀(慢网络长任务不该按总时长判死)
    fresh, _ = store.create("market_phase_backfill")
    store.start(fresh)
    assert store.reap_stale() == 0
    assert store.get(fresh)["status"] == "running"


def test_cancel_only_affects_active_jobs(store):
    jid, _ = store.create("theme_mood_scan")
    store.start(jid)
    assert store.cancel(jid) is True
    assert store.get(jid)["status"] == "cancelled"
    assert store.is_cancelled(jid) is True
    assert store.cancel(jid) is False                           # 已结束不可再取消
    done, _ = store.create("resonance_scan")
    store.succeed(done)
    assert store.cancel(done) is False


def test_reads_survive_missing_table(monkeypatch):
    """新库/未迁移时不能抛 —— 列表返回空, 面板显示空态。"""
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(dbs, "engine", eng)
    s = J.JobStore()
    assert s.recent() == [] and s.active() == [] and s.get("nope") is None


def test_progress_reporter_throttles_and_clamps(store):
    """KI-054: 进度回调必须节流写库、把比例夹到 0~100, 且失败不外抛。"""
    jid, _ = store.create("resonance_scan", "三指标共振全市场扫描")
    store.start(jid)
    t = {"now": 1000.0}
    rep = store.progress_reporter(jid, min_interval_sec=2.0, clock=lambda: t["now"])

    rep(0.05, "股票池 6000 只")            # 首条必报(基准已退到一个窗口前)
    assert store.get(jid)["progress"] == 5
    rep(0.30, "拉日K")                     # 窗口内 → 不写
    assert store.get(jid)["progress"] == 5
    t["now"] += 2.5
    rep(1.4, "落库")                       # 越界比例夹到 100
    row = store.get(jid)
    assert row["progress"] == 100 and row["stage"] == "落库"
    t["now"] += 2.5
    rep(-3, "")                            # 下界夹到 0
    assert store.get(jid)["progress"] == 0


def test_reporter_heartbeat_keeps_job_alive(store):
    """心跳的意义: 跑满一个停滞窗口但一直报进度的任务, 不该被 reap_stale 判卡死。"""
    jid, _ = store.create("theme_mood_scan")
    store.start(jid)
    t = {"now": 500.0}
    rep = store.progress_reporter(jid, min_interval_sec=0.0, clock=lambda: t["now"])
    for i in range(5):
        t["now"] += 1.0
        rep(i / 4, f"计算 {i}")
    assert store.reap_stale() == 0                       # 还活着
    assert store.get(jid)["status"] == "running"


def test_reap_stale_also_reaps_orphan_pending(store):
    """进程在「建行之后、开工之前」死掉会留下 pending 孤儿。

    2026-12-04 生产事故就是这个形态：pending 行没人收尸 → create() 每天把它当
    「正在跑」复用 → 任务永久静默跳过（指数日K停更 39 天而健康检查全绿）。
    """
    from datetime import datetime, timedelta

    jid, _ = store.create("index_daily")
    assert store.get(jid)["status"] == "pending"
    old = (datetime.now() - timedelta(minutes=40)).strftime("%Y-%m-%d %H:%M:%S")
    with store._lock:
        from sqlalchemy import text

        import src.db.session as dbs

        with dbs.engine.begin() as conn:
            conn.execute(text("UPDATE app_jobs SET updated_at = :t WHERE id = :i"), {"t": old, "i": jid})
    reaped = store.reap_stale()
    assert reaped == 1
    assert store.get(jid)["status"] == "failed"
    assert "卡死" in (store.get(jid)["error"] or "")
    # 收尸后同类任务能重新开起来
    new_id, is_new = store.create("index_daily")
    assert is_new is True and new_id != jid


def test_create_refuses_to_reuse_stale_active_row(store):
    """即使 reap 漏收（时钟异常等），create() 也不能把超时的活跃行当「正在跑」。"""
    from datetime import datetime, timedelta

    jid, _ = store.create("index_daily")
    old = (datetime.now() - timedelta(minutes=45)).strftime("%Y-%m-%d %H:%M:%S")
    from sqlalchemy import text

    import src.db.session as dbs

    with dbs.engine.begin() as conn:
        conn.execute(text("UPDATE app_jobs SET updated_at = :t WHERE id = :i"), {"t": old, "i": jid})
    # 让 reap 失效，单独验证 create 的兜底分支
    import src.core.jobs as J

    orig = J.JobStore.reap_stale
    J.JobStore.reap_stale = lambda self, stall_seconds=J.STALL_SECONDS: 0
    try:
        new_id, is_new = store.create("index_daily")
    finally:
        J.JobStore.reap_stale = orig
    assert is_new is True and new_id != jid
    assert store.get(jid)["status"] == "failed"


def test_fresh_pending_still_reused(store):
    """正常在飞的 pending 不能被误判卡死（否则会并发起第二个同类任务）。"""
    jid, _ = store.create("theme_mood_scan")
    again, is_new = store.create("theme_mood_scan")
    assert is_new is False and again == jid
    assert store.get(jid)["status"] == "pending"


# ── 2026-12-12: unavailable 终态 + 按类卡死窗口 ─────────────────────────────

def test_finish_marks_unavailable_for_missing_domain(store):
    """数据域不存在 → unavailable(责任方是数据源开通), 不能混进 failed。"""
    jid, _ = store.create("cb_daily")
    ok = store.finish(jid, {"ok": False, "unavailable": True,
                            "reason": "可转债域在通达信 TQ 上不存在"})
    row = store.get(jid)
    assert ok is False and row["status"] == "unavailable"
    assert "可转债域" in row["error"]
    assert row["finished_at"] is not None
    assert "unavailable" in J.TERMINAL   # 终态集合里, 不再被当成活跃任务复用


def test_finish_plain_failure_still_failed(store):
    jid, _ = store.create("cb_daily")
    store.finish(jid, {"ok": False, "reason": "落库失败: timeout"})
    assert store.get(jid)["status"] == "failed"


def test_per_kind_stall_override_reaps_earlier(store):
    """高频采样可传更短卡死窗口: 6 分钟前挂死的行不该再挡后续采样。"""
    from datetime import datetime, timedelta

    import src.db.session as dbs

    jid, _ = store.create("dde_intraday_sample")
    stale = (datetime.now() - timedelta(minutes=6)).strftime("%Y-%m-%d %H:%M:%S")
    with dbs.engine.begin() as conn:
        conn.execute(text("UPDATE app_jobs SET updated_at = :t WHERE id = :i"), {"t": stale, "i": jid})
    # 默认 900s 窗口下它仍算「在跑」
    new_id, is_new = store.create("dde_intraday_sample")
    assert is_new is False and new_id == jid
    # 传 300s → 判卡死并起新一轮
    new_id2, is_new2 = store.create("dde_intraday_sample", stall_seconds=300)
    assert is_new2 is True and new_id2 != jid
    assert store.get(jid)["status"] == "failed"
