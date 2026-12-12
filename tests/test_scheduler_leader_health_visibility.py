"""选主状态必须如实可见(2026-12-12 P0 补)。

反例背景: 旧实现 standby 在 /api/health 里报 `status=ok`(note 只写"non-leader
worker"), health-layers 里 standby 也算 ok。于是 leader 死掉、没有任何 worker
接手时, 健康面全绿 —— 12-11 的 cron 静默跳过就是这么被掩盖的。

本文件锁死三处投影, 逐状态断言, 不依赖真实 Redis / 不 import server:
- `src/web/api/health.py::build_scheduler_component` + `_scheduler_leader_metric`
- `src/web/api/market_facts.py::_service_layer`
- `src/web/api/system_status.py::build_status_snapshot`
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.web.api import health, market_facts, system_status

ROOT = Path(__file__).resolve().parent.parent

#: (state, running, 期望 status, 是否允许整体健康 = True)
CASES = [
    ("leader", 3, "ok", True),
    ("standby", 0, "standby", True),
    ("won_but_unregistered", 0, "down", False),
    ("failed", 0, "down", False),
    ("init", 0, "down", False),
    ("leader", 1, "degraded", False),  # 租约在手但调度器没全起来
]


@pytest.mark.parametrize("state,running,expected_status,ok", CASES)
def test_health_scheduler_component_is_honest(state, running, expected_status, ok):
    detail = {
        "worker_id": "w1:1",
        "leader_owner": "w1:1" if state == "standby" else "w1:1",
        "services_registered": state == "leader",
        "standby_retry": state == "standby",
        "takeover_sla_seconds": 66,
        "error": "注册失败: boom" if state == "won_but_unregistered" else None,
    }
    comp, overall_ok = health.build_scheduler_component(
        state=state, detail=detail, running=running, shutdown=0, schedulers=["agent"],
    )
    assert comp["status"] == expected_status
    assert overall_ok is ok
    assert comp["leader_state"] == state
    assert comp["scheduler_running"] is (running > 0)
    assert comp["note"]
    # 只要本进程没在跑调度, 就不许出现 "ok"
    if running == 0:
        assert comp["status"] != "ok"


def test_standby_note_points_at_real_leader_and_retry():
    comp, ok = health.build_scheduler_component(
        state="standby",
        detail={"worker_id": "w2:2", "leader_owner": "w1:1", "standby_retry": True,
                "takeover_sla_seconds": 66},
        running=0, shutdown=0, schedulers=[],
    )
    assert ok is True  # 合法让位不算故障, 但...
    assert comp["status"] == "standby"  # ...绝不能被当成 ok
    assert "w1:1" in comp["note"] and "on" in comp["note"]


def test_won_but_unregistered_is_never_ok():
    comp, ok = health.build_scheduler_component(
        state="won_but_unregistered",
        detail={"worker_id": "w1:1", "error": "注册失败: boom", "services_registered": False},
        running=0, shutdown=0, schedulers=[],
    )
    assert ok is False
    assert comp["status"] == "down"
    assert "boom" in comp["note"]


def test_metric_skips_standby_but_reports_failures():
    assert health._scheduler_leader_metric("standby", 0) is None  # 合法让位不打 0
    assert health._scheduler_leader_metric("leader", 3) is True
    assert health._scheduler_leader_metric("leader", 0) is False
    assert health._scheduler_leader_metric("failed", 0) is False
    assert health._scheduler_leader_metric("won_but_unregistered", 0) is False


class _FakeDB:
    def execute(self, *_a, **_k):
        return None


@pytest.mark.parametrize(
    "state,expected,service_status",
    [
        ("leader", "ok", "ok"),
        ("standby", "standby", "degraded"),
        ("failed", "down", "down"),
        ("won_but_unregistered", "down", "down"),
    ],
)
def test_market_facts_service_layer(monkeypatch, state, expected, service_status):
    from src.core import scheduler_leader as sl

    monkeypatch.setattr(sl, "leader_state", lambda: state)
    monkeypatch.setattr(
        sl,
        "leader_state_detail",
        lambda: {"worker_id": "w1:1", "leader_owner": "w1:1",
                 "services_registered": state == "leader", "standby_retry": True,
                 "takeover_sla_seconds": 66, "error": "boom" if state == "failed" else None},
    )
    monkeypatch.setattr(health, "_forecast_engine_probe", lambda: {"status": "ok"})

    layer = market_facts._service_layer(_FakeDB())
    check = layer["checks"]["scheduler_leader"]
    assert check["status"] == expected
    assert check["state"] == state
    assert layer["status"] == service_status


def test_system_status_snapshot_distinguishes_standby_and_unregistered():
    payload = {
        "version": "test",
        "components": {
            "database": {"status": "ok", "dialect": "postgresql"},
            "scheduler": {
                "status": "standby",
                "leader_state": "standby",
                "leader_owner": "w1:1",
                "standby_retry": True,
                "running": 0,
            },
        },
    }
    snap = system_status.build_status_snapshot(payload, [], 0, 0)
    node = next(n for n in snap["nodes"] if n["id"] == "scheduler")
    assert node["status"] == "standby" and node["connected"] is False
    assert "w1:1" in node["detail"] and "重抢线程=on" in node["detail"]

    payload["components"]["scheduler"] = {
        "status": "down",
        "leader_state": "won_but_unregistered",
        "note": "抢到租约但服务未注册",
        "running": 0,
    }
    snap = system_status.build_status_snapshot(payload, [], 0, 0)
    node = next(n for n in snap["nodes"] if n["id"] == "scheduler")
    assert node["status"] == "fail" and node["connected"] is False
    assert "未注册" in node["detail"]


def test_old_standby_is_ok_bug_is_gone():
    """反向锁: 旧实现把 leader/standby 一起当 ok / 给 standby 编 status=ok。"""
    health_src = (ROOT / "src/web/api/health.py").read_text(encoding="utf-8")
    assert 'state in ("leader", "standby")' not in health_src
    mf_src = (ROOT / "src/web/api/market_facts.py").read_text(encoding="utf-8")
    assert 'state in ("leader", "standby")' not in mf_src
    # /health 的 scheduler 段必须带 leader_state(而不是只报 running 数)
    assert '"leader_state": state' in health_src
