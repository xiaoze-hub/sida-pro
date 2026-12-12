# -*- coding: utf-8 -*-
"""thsdk 查询串行锁 + DDE 扫描空返回诊断(2026-12-12 事故回归)。

## 事故链(生产)

`dde_intraday_sample` 近 14 天 29 次失败, 26 条文案「DDE 全市场扫描返回空
(数据源不可用或未登录)」。生产容器内同账户双会话实测:
线程 A 8/8 批成功(200 行/批), 线程 B 8/8 批全空, SDK 日志
`tcp read head error ... use of closed network connection`。
⇒ 并发会话被上游顶掉 → 空 DataFrame **不抛异常** → 扫描把空当「没数据」。

本文件钉住两件事:
1. `thsdk_query_lock` 让同时刻只有一个查询在跑(跨线程/跨进程都行, 超时可诊断);
2. 扫描拿到空批次时会重试一次, 仍空则把 `universe/batches/empty_batches/last_error`
   如实带进失败原因 —— 不再一句「返回空」了事。
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "packages/marketdata/src"))

from data_source import thsdk_query_lock as L  # noqa: E402
from src.core import dark_fund_scan as D  # noqa: E402


@pytest.fixture()
def lock_file(tmp_path, monkeypatch):
    path = str(tmp_path / "ths.lock")
    monkeypatch.setenv("THS_QUERY_LOCK_PATH", path)
    return path


def test_lock_serializes_concurrent_threads(lock_file):
    active = {"now": 0, "max": 0}
    guard = threading.Lock()

    def worker():
        for _ in range(5):
            with L.thsdk_query_lock("test"):
                with guard:
                    active["now"] += 1
                    active["max"] = max(active["max"], active["now"])
                time.sleep(0.01)
                with guard:
                    active["now"] -= 1

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert active["max"] == 1, "同时刻只允许一个 thsdk 查询(否则上游会踢会话)"


def test_lock_timeout_raises_busy(lock_file):
    """锁被别的持有者占着 → 超时抛 ThsQueryBusy(不是静默空数据)。"""
    fcntl = pytest.importorskip("fcntl")
    holder = open(lock_file, "a+")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    try:
        with pytest.raises(L.ThsQueryBusy):
            with L.thsdk_query_lock("busy-test", timeout=0.3):
                pytest.fail("不该拿到锁")
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_lock_released_after_use(lock_file):
    with L.thsdk_query_lock("first"):
        pass
    with L.thsdk_query_lock("second", timeout=1.0):  # 不阻塞即证明已释放
        pass


# ── 扫描: 空批次重试 + 诊断 ────────────────────────────────────────────────

class _FakeL2:
    def __init__(self, batches):
        self.batches = batches          # 每次调用依次返回的 DataFrame 长度
        self.calls = 0

    def get_stock_cn_lists(self):
        import pandas as pd

        return pd.DataFrame(
            {"代码": ["USHA600000", "USHA600001", "USHA600002"], "名称": ["a", "b", "c"]}
        )

    def get_dde_flow(self, codelist, market="USHA", detail=False):
        import pandas as pd

        n = self.batches[min(self.calls, len(self.batches) - 1)]
        self.calls += 1
        if n == 0:
            return pd.DataFrame()
        rows = []
        for code in codelist.split(","):
            rows.append({"代码": f"{market}{code}", "主力净流入": 1e6, "主力净量": 1.0,
                         "总金额": 1e7})
        return pd.DataFrame(rows)


def test_empty_batch_is_retried_once():
    l2 = _FakeL2([0, 3])          # 第一次空(被踢), 重试拿到 3 行
    out = D.scan_dde_universe(markets=("USHA",), batch_size=10, l2=l2)
    assert out["computed"] == 3
    assert out["empty_batches"] == 0
    assert l2.calls == 2          # 空 → 重试了一次


def test_all_empty_reports_diagnostics_not_just_empty():
    from src.core.dde_sampler import sample_dde_once

    l2 = _FakeL2([0])
    out = sample_dde_once(l2=l2, markets=("USHA",), batch_size=10)
    assert out["ok"] is False
    assert out["universe"] == 3 and out["batches"] == 1
    assert out["empty_batches"] == 1 and out["failed_batches"] == 0
    # 失败原因必须带诊断数字, 不能只写「返回空」
    assert "全市场 3 只" in out["reason"] and "空批 1" in out["reason"]
