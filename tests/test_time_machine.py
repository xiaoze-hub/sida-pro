# -*- coding: utf-8 -*-
"""P3b 决策时光机 —— 核心与 API 钉子（2026-12-13）。

钉什么（每条都能在"直接查最新态"的旧实现上失败）：

  ① **未来不出现**：`as_of` 之后的日线/新闻/AI/资金行不进 items，只进 hidden 计数；
  ② **当时可见 vs 回溯补录**：没有可见时间、只有写库时间的行标 `recorded`，两者都没有的
     标"不可证"并且不进 items；
  ③ **状态按证据重算**：假设状态只认可见时间 ≤ 回放日的追加事件，不读最新态字段；
  ④ **回放日后被改写要标 revised**（不重建历史版本，只标注）；
  ⑤ **缺数据不补 0**：资金层当日无行 → available=False + 明确 missing_reason；
  ⑥ **持仓/观察池是当前态**（pit=false），PIT 持仓只认已授权交割单；
  ⑦ **账号隔离**：别人的个人计划/假设不进这一帧；
  ⑧ **价格口径可回溯修订**：同日不复权收盘 vs 当前前复权收盘有差 → changed=True + 说明；
  ⑨ **四任务与图层优先级**：四个任务 id 固定，K 线永远排第一；
  ⑩ **API 反例**：未来 as_of 400、未登录 401。
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from src.core import time_machine as tm
from src.web.api.auth import get_current_user, get_user_or_service
from src.web.app import app
from src.web.migrations import (
    _m222_market_replay_daily,
    _m261_decision_hypothesis_journal,
    _m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
    _m271_behavior_lab_plan,
)

DAY1, DAY2, DAY3 = "2026-11-02", "2026-11-03", "2026-11-04"
H = {"Authorization": "Bearer test-token"}


# ── 夹具 ──────────────────────────────────────────────────────

@pytest.fixture()
def engine(tmp_path):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'tm.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
            "source TEXT, quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, "
            "close FLOAT, volume FLOAT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE more_info_daily(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "trade_date VARCHAR(10), symbol VARCHAR(16), market VARCHAR(8), turnover_rate FLOAT, "
            "volume_ratio FLOAT, commission_ratio FLOAT, chg_pct FLOAT, zjl FLOAT, zjl_hb FLOAT, "
            "total_buy_vol FLOAT, total_sell_vol FLOAT, l2_tick_num FLOAT, "
            "consecutive_limit_days INT, limit_up_amount FLOAT, source VARCHAR(24), "
            "captured_at FLOAT)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE news_cache(id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, "
            "external_id TEXT, title TEXT, content TEXT, publish_time TIMESTAMP, symbols JSON, "
            "importance INT, created_at TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE kline_annotations(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id VARCHAR(36), symbol VARCHAR(12), market VARCHAR(8), instrument VARCHAR(8), "
            "period VARCHAR(8), price FLOAT, ts VARCHAR(32), label VARCHAR(64), note TEXT, "
            "color VARCHAR(16), source VARCHAR(16), created_at TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE analysis_history(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id VARCHAR(36), agent_name VARCHAR(64), stock_symbol VARCHAR(16), "
            "analysis_date VARCHAR(10), title VARCHAR(255), content TEXT, raw_data JSON, "
            "agent_kind_snapshot VARCHAR(16), status VARCHAR(16), error TEXT, "
            "created_at TIMESTAMP, updated_at TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE accounts(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(36), "
            "name VARCHAR(64))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE stocks(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(36), "
            "symbol VARCHAR(16), name VARCHAR(64), market VARCHAR(8))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE positions(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR(36), "
            "account_id INT, stock_id INT, cost_price FLOAT, defense_price FLOAT, "
            "quantity INT, invested_amount FLOAT, sort_order INT, trading_style VARCHAR(16))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE index_daily(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "trade_date VARCHAR(10), code VARCHAR(16), market VARCHAR(8), name VARCHAR(64), "
            "open FLOAT, high FLOAT, low FLOAT, close FLOAT, prev_close FLOAT, volume FLOAT, "
            "amount FLOAT, source VARCHAR(24), captured_at FLOAT)"
        )
        for fn in (
            _m222_market_replay_daily,
            _m261_decision_hypothesis_journal,
            _m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
            _m271_behavior_lab_plan,
        ):
            fn(conn)
    return eng


def _bars(eng, rows, source="tencent", adjust="qfq", symbol="600000"):
    with eng.begin() as conn:
        for d, close in rows:
            conn.exec_driver_sql(
                "INSERT INTO klines(symbol, market, period, adjust, source, quality_flag, ts, "
                "open, high, low, close, volume) VALUES (?, ?, '1d', ?, ?, 1, ?, ?, ?, ?, ?, 1000)",
                (symbol, "CN", adjust, source, f"{d} 00:00:00", close, close + 0.2, close - 0.2, close),
            )


def _capital(eng, day, net, captured_epoch):
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO more_info_daily(trade_date, symbol, market, turnover_rate, volume_ratio, "
            "commission_ratio, chg_pct, zjl, zjl_hb, total_buy_vol, total_sell_vol, l2_tick_num, "
            "consecutive_limit_days, limit_up_amount, source, captured_at) "
            "VALUES (?, '600000', 'CN', 1.2, 1.1, 3.0, 1.5, ?, NULL, 100, 90, 20, NULL, NULL, "
            "'tq_more_info', ?)",
            (day, net, captured_epoch),
        )


def _hypothesis(eng, *, first_seen, created, updated, status="open", hid=1):
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO decision_hypothesis(id, hypothesis_key, scope, origin, signal_kind, "
            "symbol, trade_date, status, status_reason, deadline, supporting, counter, "
            "evidence_count, event_count, first_seen_at, first_seen_state, last_event_at, "
            "decision_log_id, pool_version, algorithm, run_id, revision, created_at, updated_at) "
            "VALUES (?, 'k1', 'system', 'signal', 'gs', '600000', ?, ?, '', NULL, 0, 0, 0, 0, ?, "
            "'date_only', NULL, NULL, '', '', '', 0, ?, ?)",
            (hid, DAY1, status, first_seen, created, updated),
        )


def _event(eng, hid, seq, event_type, visible_at, recorded_at, key):
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO decision_evidence_event(hypothesis_id, hypothesis_key, scope, seq, "
            "event_type, stance, reason, source, actor, visible_at, visible_state, as_of, "
            "snapshot_json, snapshot_hash, binding_state, binding_missing_json, algorithm, run_id, "
            "pool_version, payload_json, idempotency_key, recorded_at) "
            "VALUES (?, 'k1', 'system', ?, ?, 'neutral', '', '', '', ?, 'date_only', ?, '', '', "
            "'unknown', '[]', '', '', '', '', ?, ?)",
            (hid, seq, event_type, visible_at, visible_at, key, recorded_at),
        )


def _plan(eng, uid, symbol, *, created, stop_loss=None, entry_low=None, entry_high=None):
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO behavior_lab_plan(user_id, symbol, name, plan_kind, entry_low, entry_high, "
            "stop_loss, target_price, max_hold_days, max_chase_pct, position_pct, valid_from, "
            "valid_to, note, status, declared_at, created_at) "
            "VALUES (?, ?, '计划', 'buy', ?, ?, ?, NULL, NULL, NULL, NULL, '2026-11-01', "
            "'2026-11-30', '', 'active', ?, ?)",
            (uid, symbol, entry_low, entry_high, stop_loss, created, created),
        )


# ── ① 严格隐藏未来 ────────────────────────────────────────────

def test_bars_future_and_news_are_not_returned(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 11.0), (DAY3, 12.0)])
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news_cache(source, external_id, title, content, publish_time, symbols, importance, created_at) "
            "VALUES ('cls', 'e1', '回放日新闻', '', ?, '[\"600000\"]', 2, '2026-11-03')",
            (datetime(2026, 11, 3, 9, 0),),
        )
        conn.exec_driver_sql(
            "INSERT INTO news_cache(source, external_id, title, content, publish_time, symbols, importance, created_at) "
            "VALUES ('cls', 'e2', '未来新闻', '', ?, '[\"600000\"]', 3, '2026-11-04')",
            (datetime(2026, 11, 4, 9, 0),),
        )

    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")

    quote = frame["layers"]["quote"]
    assert [b["date"] for b in quote["bars"]] == [DAY1, DAY2]
    assert quote["future_bars"] == 1
    assert quote["hidden_future"] == 1 and frame["hidden_total"] == 2
    assert all(b["date"] <= DAY2 for b in quote["bars"])

    event = frame["layers"]["event"]
    assert [i["label"] for i in event["items"]] == ["回放日新闻"]
    assert event["hidden_future"] == 1
    assert "未来新闻" not in str(event["items"])


def test_analysis_generated_after_as_of_is_hidden(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO analysis_history(user_id, agent_name, stock_symbol, analysis_date, title, "
            "content, status, created_at, updated_at) VALUES ('u1', 'daily', '600000', ?, '分析', "
            "'正文', 'success', ?, ?)",
            (DAY1, datetime(2026, 11, 4, 18, 0), datetime(2026, 11, 4, 18, 0)),
        )
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    ai = frame["layers"]["ai"]
    assert ai["available"] is False
    assert ai["items"] == []
    assert ai["hidden_future"] == 1


# ── ②③④ 信号：可见性、状态重算、修订标注 ─────────────────────

def test_signal_status_is_recomputed_from_visible_events_only(engine):
    _hypothesis(engine, first_seen=DAY1, created=f"{DAY1} 15:10:00",
                updated=f"{DAY3} 15:10:00", status="confirmed")
    _event(engine, 1, 1, "counter", DAY1, f"{DAY1} 15:10:00", "ev1")
    _event(engine, 1, 2, "confirmed", DAY3, f"{DAY3} 15:10:00", "ev2")

    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    sig = frame["layers"]["signal"]
    assert sig["count"] == 1
    item = sig["items"][0]
    # 最新态是 confirmed, 但回放日只看得到 counter → 状态必须回到 open
    assert item["status_at_as_of"] == "open"
    assert "status_latest" not in item and "confirmed" not in str(item)
    assert item["counter"] == 1 and item["support"] == 0
    # 回放日之后确认的事件不进证据计数, 但要计入隐藏未来
    assert sig["hidden_future"] == 1
    # 最新态在回放日后被改写 → 标 revised
    assert item["revised"] is True
    assert "revised_at" not in item


def test_signal_without_visible_time_is_recorded_not_pit(engine):
    _hypothesis(engine, first_seen=None, created=f"{DAY1} 15:10:00", updated=f"{DAY1} 15:10:00")
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    item = frame["layers"]["signal"]["items"][0]
    assert item["state"] == "recorded"  # 写库时间可证, 当时可见不可证


def test_other_users_hypothesis_and_plan_are_isolated(engine):
    _hypothesis(engine, first_seen=DAY1, created=f"{DAY1} 15:10:00", updated=f"{DAY1} 15:10:00")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE decision_hypothesis SET scope='user:other' WHERE id=1"
        )
    _plan(engine, "other", "600000", created=f"{DAY1} 16:00:00")

    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    assert frame["layers"]["signal"]["count"] == 0
    assert frame["layers"]["plan"]["count"] == 0

    # 本人视角能看到自己的计划
    _plan(engine, "u1", "600000", created=f"{DAY1} 16:00:00")
    frame_self = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    assert frame_self["layers"]["plan"]["count"] == 1


# ── ⑤ 缺数据不补 0 ────────────────────────────────────────────

def test_missing_capital_is_unavailable_not_zero(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 11.0)])
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    cap = frame["layers"]["capital"]
    assert cap["available"] is False
    assert cap["has_as_of_row"] is False
    assert "不补 0" in cap["missing_reason"]
    assert any(a["id"] == "capital-missing" for a in frame["alerts"])


def test_capital_row_captured_later_is_hidden(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 11.0)])
    # 回放日的资金快照是回放日之后才补采的（captured_at 在 DAY3）
    _capital(engine, DAY2, 1_000_000.0, datetime(2026, 11, 4, 8, 0).timestamp())
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    cap = frame["layers"]["capital"]
    assert cap["available"] is False
    assert cap["hidden_future"] == 1


# ── ⑥ 持仓：当前态 vs 已授权交割单 ───────────────────────────

def test_position_is_current_state_and_journal_rebuilds_pit(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 8.0)])
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO accounts(id, user_id, name) VALUES (1, 'u1', 'a')")
        conn.exec_driver_sql(
            "INSERT INTO stocks(id, user_id, symbol, name, market) VALUES (1, 'u1', '600000', '浦发', 'CN')"
        )
        conn.exec_driver_sql(
            "INSERT INTO positions(user_id, account_id, stock_id, cost_price, quantity) "
            "VALUES ('u1', 1, 1, 10.0, 1000)"
        )
        _grant(conn)
        # 已授权交割单：DAY2 买入 600 股（净持仓可证）
        conn.exec_driver_sql(
            "INSERT INTO trade_journal_trade(user_id, import_id, seq, trade_date, trade_time, "
            "symbol, name, side, quantity, price, amount, fee, authorized, dedupe_key) "
            "VALUES ('u1', 1, 1, ?, '09:35:00', '600000.SH', '浦发', 'buy', 600, 8.0, 4800, 5, 1, "
            "'d1')",
            (DAY2,),
        )
        conn.exec_driver_sql("UPDATE trade_journal_trade SET created_at=?", (DAY2,))
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1", include_current=True)
    pos = frame["layers"]["position"]
    assert pos["items"], "当前持仓行应返回"
    assert pos["items"][0]["state"] == "current_state"
    assert pos["items"][0]["pit"] is False
    assert any("当前态" in c for c in pos["caveats"])
    journal = pos["journal"]
    assert journal["available"] is True
    assert journal["net_quantity"] == 600
    assert journal["pit"] is True  # 已授权交割单是唯一可证 PIT 的持仓来源


def test_journal_after_as_of_does_not_count(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO trade_journal_trade(user_id, import_id, seq, trade_date, trade_time, "
            "symbol, name, side, quantity, price, amount, fee, authorized, dedupe_key) "
            "VALUES ('u1', 1, 1, ?, '09:35:00', '600000.SH', '浦发', 'buy', 600, 8.0, 4800, 5, 1, "
            "'d1')",
            (DAY3,),
        )
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    assert frame["layers"]["position"]["journal"]["available"] is False


# ── ⑧ 价格口径：不复权 vs 前复权 ─────────────────────────────

def test_price_revision_check_uses_unadjusted_partition(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 12.5)])
    # 同日不复权收盘 10.0 → 说明发生过除权（前复权被重算）
    _bars(engine, [(DAY1, 8.0), (DAY2, 10.0)], source="sina", adjust="none")
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    check = frame["layers"]["quote"]["revision_check"]
    assert check["checked"] is True
    assert check["then_visible_close"] == 10.0
    assert check["as_of_close"] == 12.5
    assert check["changed"] is True
    assert "除权" in check["note"]


def test_price_revision_unknown_without_unadjusted_rows(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 11.0)])
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    check = frame["layers"]["quote"]["revision_check"]
    assert check["checked"] is False
    assert "unknown" in check["note"]


# ── ⑨ 提醒与四任务 ───────────────────────────────────────────

def test_plan_stop_loss_break_raises_risk_alert(engine):
    _bars(engine, [(DAY1, 12.0), (DAY2, 9.0)])
    _plan(engine, "u1", "600000", created=f"{DAY1} 16:00:00", stop_loss=11.0, entry_low=12.0,
          entry_high=13.0)
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY2, user_id="u1")
    assert any(a["id"].startswith("plan-stop-") and a["level"] == "risk" for a in frame["alerts"])


def test_four_tasks_keep_quote_first(engine):
    _bars(engine, [(DAY1, 10.0)])
    frame = tm.build_frame(engine, symbol="600000", as_of=DAY1, user_id="u1")
    assert [t["id"] for t in frame["tasks"]] == ["market", "opportunity", "position", "review"]
    for t in frame["tasks"]:
        assert t["layer_order"][0] == "quote", t["id"]
        assert t["checklist"], t["id"]


def test_hidden_counts_never_leak_payload(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 11.0), (DAY3, 12.0)])
    frame = tm.build_frame(
        engine, symbol="600000", as_of=DAY1, user_id="u1", include_backfilled=True
    )
    assert frame["hidden_total"] >= 0
    assert "11.0" not in str(frame["layers"]["quote"]["items"])


# ── 交易日历 ─────────────────────────────────────────────────

def test_trading_days_only_returns_loaded_bars(engine):
    _bars(engine, [(DAY1, 10.0), (DAY2, 11.0)])
    cal = tm.trading_days(engine, "600000")
    assert cal["days"] == [DAY1, DAY2]
    assert cal["last"] == DAY2


def test_invalid_as_of_rejected(engine):
    with pytest.raises(ValueError):
        tm.build_frame(engine, symbol="600000", as_of="2026-13-40", user_id="u1")


# ── ⑩ API ───────────────────────────────────────────────────

@pytest.fixture()
def client(tmp_path, monkeypatch):
    eng = sa.create_engine(
        f"sqlite:///{tmp_path / 'tm_api.db'}", connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE klines(symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
            "source TEXT, quality_flag INT, ts TIMESTAMP, open FLOAT, high FLOAT, low FLOAT, "
            "close FLOAT, volume FLOAT)"
        )
    monkeypatch.setattr("src.db.session.get_read_engine", lambda: eng)
    monkeypatch.setattr("src.db.session.get_write_engine", lambda: eng)
    # /klines/{symbol} 的 PG 直读走的是 src.web.database.engine（不是 session helper）
    monkeypatch.setattr("src.web.database.engine", eng)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", role="member")
    # /api/klines 走 data_read 双轨（用户 JWT / 服务 token），测试里直接放行
    app.dependency_overrides[get_user_or_service] = lambda: SimpleNamespace(id="u1", role="member")
    try:
        yield TestClient(app), eng
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_user_or_service, None)


def test_api_rejects_future_as_of(client):
    http, _ = client
    r = http.get("/api/time-machine/frame", params={"symbol": "600000", "as_of": "2099-01-01"})
    assert r.status_code == 400


def test_api_requires_login():
    with TestClient(app) as http:
        r = http.get("/api/time-machine/frame", params={"symbol": "600000", "as_of": DAY2})
    assert r.status_code in (401, 403)


def test_api_returns_frame_and_hides_future(client):
    http, eng = client
    _bars(eng, [(DAY1, 10.0), (DAY2, 11.0), (DAY3, 12.0)])
    r = http.get("/api/time-machine/frame", params={"symbol": "600000", "as_of": DAY2})
    assert r.status_code == 200, r.text
    body = r.json()
    data = body.get("data", body)
    assert [b["date"] for b in data["layers"]["quote"]["bars"]] == [DAY1, DAY2]
    assert data["layers"]["quote"]["future_bars"] == 1


def test_klines_as_of_truncates_and_rejects_future(client):
    http, eng = client
    _bars(eng, [(DAY1, 10.0), (DAY2, 11.0), (DAY3, 12.0)])

    r = http.get("/api/klines/600000", params={"as_of": DAY2, "days": 30}, headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    data = body.get("data", body)
    assert [k["date"] for k in data["klines"]] == [DAY1, DAY2]
    assert data.get("replay") is True
    # 回放模式不得声称今天有 bar（今天还没到 / 也不是这根图的上下文）
    assert data.get("today_bar") == "missing"

    r_future = http.get("/api/klines/600000", params={"as_of": "2099-01-01"}, headers=H)
    assert r_future.status_code == 400

    r_bad = http.get("/api/klines/600000", params={"as_of": "2026-13-40"}, headers=H)
    assert r_bad.status_code == 400

def test_annotation_and_revision_cannot_cross_accounts_or_time(engine) -> None:
    with engine.begin() as con:
        for uid, day in [('u1', DAY1), ('u2', DAY1), ('u2', DAY3)]:
            con.exec_driver_sql(
                "INSERT INTO kline_annotations(user_id,symbol,market,instrument,period,ts,label,created_at) "
                "VALUES (?, '600000','CN','stock','1d',?,?,?)", (uid, day, uid, day))
        con.exec_driver_sql(
            "INSERT INTO analysis_history(user_id,stock_symbol,analysis_date,title,created_at,updated_at) "
            "VALUES ('u1','600000',?,'late edit',?,?)", (DAY1, DAY1, DAY3))
    layers = tm.build_frame(engine, user_id='u1', symbol='600000', as_of=DAY2)['layers']
    assert [i['label'] for i in layers['event']['items']] == ['u1']
    assert layers['event']['hidden_future'] == 0
    assert not layers['ai']['items']


def test_no_backdating_or_future_cancellation(engine) -> None:
    _bars(engine, [(DAY2, 8.0), (DAY3, 8.0)])
    _plan(engine, 'u1', '600000', created=DAY1, stop_loss=9)
    with engine.begin() as con:
        con.exec_driver_sql("UPDATE behavior_lab_plan SET status='cancelled', cancelled_at=?", (DAY3,))
    def frame(day: str) -> dict:
        return tm.build_frame(engine, symbol='600000', as_of=day, user_id='u1')
    assert frame(DAY2)['layers']['plan']['items'][0]['status'] == 'active'
    assert any(a['kind'] == 'plan' for a in frame(DAY2)['alerts'])
    assert not any(a['kind'] == 'plan' for a in frame(DAY3)['alerts'])
    with engine.begin() as con:
        con.exec_driver_sql("UPDATE behavior_lab_plan SET created_at=?", (DAY3,))
    assert not frame(DAY2)['layers']['plan']['items']


def test_backdated_evidence_and_late_hypothesis(engine) -> None:
    _hypothesis(engine, first_seen=DAY1, created=DAY1, updated=DAY3)
    _event(engine, 1, 1, 'confirmed', DAY1, DAY3, 'late')
    with engine.begin() as con:
        con.exec_driver_sql("UPDATE decision_hypothesis SET status_reason='future detail'")
    item = tm.build_frame(engine, symbol='600000', as_of=DAY2)['layers']['signal']['items'][0]
    assert item['status_at_as_of'] == 'open'
    assert 'future detail' not in str(item)
    with engine.begin() as con:
        con.exec_driver_sql('UPDATE decision_hypothesis SET created_at=?', (DAY3,))
    assert not tm.build_frame(engine, symbol='600000', as_of=DAY2)['layers']['signal']['items']


def _grant(con: sa.Connection) -> None:
    con.exec_driver_sql(
        "INSERT INTO trade_journal_consent(id,user_id,scope,consent_text,consent_version,granted_at) "
        "VALUES (1,'u1','behavior_lab','fixture','v1',?)", (DAY1,))
    con.exec_driver_sql(
        "INSERT INTO trade_journal_import(id,user_id,consent_id,file_sha256,status,authorized_at,created_at) "
        "VALUES (1,'u1',1,'fixture','authorized',?,?)", (DAY1, DAY1))


@pytest.mark.parametrize('invalid', [
    "DELETE FROM trade_journal_consent",
    "UPDATE trade_journal_consent SET scope='shadow_account'",
    "UPDATE trade_journal_consent SET revoked_at=CURRENT_TIMESTAMP",
    "UPDATE trade_journal_consent SET user_id='other'",
    "UPDATE trade_journal_import SET user_id='other'",
    "UPDATE trade_journal_import SET status='revoked'",
    "UPDATE trade_journal_import SET authorized_at='2026-11-04'",
    "UPDATE trade_journal_trade SET authorized=0",
])
def test_journal_fails_closed(engine, invalid: str) -> None:
    with engine.begin() as con:
        _grant(con)
        con.exec_driver_sql(
            "INSERT INTO trade_journal_trade(user_id,import_id,seq,trade_date,symbol,side,quantity,"
            "price,amount,fee,authorized,dedupe_key,created_at) "
            "VALUES ('u1',1,1,?,'600000.SH','buy',100,8,800,5,1,'d1',?)", (DAY1, DAY1))
        con.exec_driver_sql(invalid)
    journal = tm.build_frame(engine, symbol='600000', user_id='u1', as_of=DAY2)['layers']['position']['journal']
    assert not journal['available'] and journal['net_quantity'] is None


@pytest.mark.parametrize('role', ['member', 'pro', 'owner', 'guest'])
def test_replay_does_not_expand_lab_permissions(client, engine, monkeypatch, role: str) -> None:
    http, _ = client
    _plan(engine, 'u1', '600000', created=DAY1)
    _capital(engine, DAY1, 5, None)
    monkeypatch.setattr('src.db.session.get_write_engine', lambda: engine)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id='u1', role=role)
    r = http.get('/api/time-machine/frame', params={'symbol': '600000', 'as_of': DAY2})
    if role == 'guest':
        assert r.status_code == 403
        return
    assert r.status_code == 200
    layers = r.json().get('data', r.json())['layers']
    assert bool(layers['plan']['items']) == (role == 'owner')
    assert bool(layers['capital']['items']) == (role in ('pro', 'owner'))

def test_tq_precedence_shared_across_calendar_frame_and_chart(client) -> None:
    http, eng = client
    _bars(eng, [(DAY1, 9.0), (DAY2, 11.0)], source='tq')
    _bars(eng, [(DAY1, 8.0), (DAY3, 12.0)])
    assert tm.trading_days(eng, '600000')['days'] == [DAY1, DAY2, DAY3]
    quote = tm.build_frame(eng, symbol='600000', as_of=DAY2)['layers']['quote']
    assert [b['close'] for b in quote['bars']] == [9.0, 11.0]
    assert quote['pit_count'] == 0  # 当前前复权不能证明当时绝对价
    params = {'instrument': 'stock', 'as_of': DAY2, 'days': 120}
    r = http.get('/api/klines/600000', params=params, headers=H)
    assert r.status_code == 200
    assert [b['close'] for b in r.json().get('data', r.json())['klines']] == [9.0, 11.0]
    for invalid in ('', DAY2 + 'a'):
        assert http.get('/api/klines/600000', params={'as_of': invalid}, headers=H).status_code == 400
    assert http.get('/api/klines/000001', params={**params, 'instrument': 'index'}, headers=H).status_code == 400


def test_fund_units_capture_and_missing_hb(engine) -> None:
    from zoneinfo import ZoneInfo
    stamp = datetime(2026, 11, 3, 16, 12, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    _capital(engine, DAY2, 1.0, stamp)
    assert tm.build_frame(engine, symbol='600000', as_of=DAY2)['layers']['capital']['items'][0]['values']['net_inflow'] is None
    with engine.begin() as con:
        con.exec_driver_sql('UPDATE more_info_daily SET zjl_hb=-7.25')
    row = tm.build_frame(engine, symbol='600000', as_of=DAY2)['layers']['capital']['items'][0]
    assert row['values']['net_inflow'] == -72500 and row['at'] == DAY2 + ' 16:12:00'


def test_no_stale_price_as_current_or_unowned_ai(engine) -> None:
    _bars(engine, [(DAY1, 8.0)])
    _plan(engine, 'u1', '600000', created=DAY1, stop_loss=9)
    with engine.begin() as con:
        con.exec_driver_sql("INSERT INTO analysis_history(stock_symbol,analysis_date,title,created_at) "
                            "VALUES ('600000',?,'unowned',?)", (DAY1, DAY1))
    frame = tm.build_frame(engine, symbol='600000', user_id='u1', as_of=DAY2)
    assert not frame['layers']['ai']['items']
    assert not any(a['kind'] == 'plan' for a in frame['alerts'])
    assert frame['layers']['quote']['revision_check']['as_of_close'] is None

def test_backfilled_news_and_old_index_window(engine) -> None:
    with engine.begin() as con:
        con.execute(sa.text("INSERT INTO news_cache(title,publish_time,symbols,created_at) "
                            "VALUES ('late',:published,:symbols,:created)"),
                    dict(published=DAY1, symbols='["600000"]', created=DAY3))
        for d in range(55):
            con.exec_driver_sql("INSERT INTO index_daily(code,market,trade_date,close) "
                                "VALUES ('000001','CN',date(?, ?),?)", (DAY1, f'+{d} days', 100+d))
    frame = tm.build_frame(engine, symbol='600000', as_of=DAY2)
    assert not frame['layers']['event']['items']
    assert frame['market_context']['index']['close'] == 101


def test_query_failure_is_not_no_data(engine) -> None:
    with engine.begin() as con:
        con.exec_driver_sql('ALTER TABLE klines RENAME COLUMN close TO unavailable')
    with pytest.raises(sa.exc.SQLAlchemyError):
        tm.trading_days(engine, '600000')
