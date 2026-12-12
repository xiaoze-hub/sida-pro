# -*- coding: utf-8 -*-
"""thsdk 查询的**跨进程串行锁**(2026-12-12 生产事故根因修复)。

## 事故

`app_jobs.dde_intraday_sample` 近 14 天 123 成功 / 29 失败, 其中 26 条错误文案是
「DDE 全市场扫描返回空(数据源不可用或未登录)」。它不是「未登录」:

- 同一时刻 `l2.get_stock_cn_lists()` 正常返回 5,226 只;
- 同花顺 SDK 日志里没有登录失败, 只有 `tcp read head error: ... use of closed network connection`;
- 重启后手动跑一次就正常 → 间歇性, 与登录无关。

**复现实验(2026-12-12 20:15 生产容器内, 同一正式账户 mx_8lj4le6qd)**:

    两个线程各自 THSDKL2() 同时打 200 只 × 8 轮:
      线程 A(先拿到连接) : [200,200,200,200,200,200,200,200]  ← 全成功
      线程 B(同时在跑)   : [0,0,0,0,0,0,0,0]                    ← 全空, 8/8
    SDK 日志: tcp read head error ... use of closed network connection ×7

⇒ 同一账户**并发两个 THS 会话**时, 后到的会话每条查询都被上游断开, SDK **返回空
DataFrame 而不抛异常**; `scan_dde_universe` 把空当「无数据」, 于是整轮扫描返回空。
这也解释了为什么失败与其它 thsdk 调用(暗盘 TOP 接口/资金流接口/其它 worker 进程)在时间上相关。

## 做法

`THS()` 每次查询都要新建 TCP 会话, 所以串行化的正确粒度是**一次查询**: 全进程组
(uvicorn WEB_WORKERS=4 是 4 个进程)共享一把 `fcntl.flock` 文件锁, 谁在里面谁独占。

- 锁在 `DATA_DIR`(容器内 `/app/data`, 已被所有 worker 共享) → 跨进程有效;
- 拿锁有**上限**(默认 45s, env `THS_QUERY_LOCK_TIMEOUT_S` 可调): 拿不到就抛
  `ThsQueryBusy` 让调用方显式报告「数据源忙」, 绝不再以「空数据」静默通过;
- 不支持 fcntl 的平台(Windows 开发机)自动退化为进程内 RLock, 不改变行为;
- 进程崩溃时 OS 释放 flock, 不会留下永久死锁(与 PG 会话锁同理, 但不需要 DB)。

## 已知代价

暗盘 TOP 的全市场扫描(26 批 × ~0.6s)会阻塞同一时刻的其它 thsdk 查询最多约 20s。
这是上游单账户的硬约束, 不是本模块的选择: 并发时双方都拿不到数据。
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

DEFAULT_LOCK_TIMEOUT_S = 45.0
_LOCK_FILENAME = "sida_ths_query.lock"

try:  # POSIX 才有; Windows 开发机走进程内锁
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - 平台相关
    _fcntl = None  # type: ignore[assignment]

#: 进程内兜底锁(无 fcntl 时用; 有 fcntl 时它只用于合并同进程竞争, 代价可忽略)。
_thread_lock = threading.RLock()


class ThsQueryBusy(RuntimeError):
    """在超时窗口内没拿到 thsdk 查询锁(另一路 thsdk 查询正在进行)。"""


def lock_path() -> str:
    """锁文件路径: 优先 `THS_QUERY_LOCK_PATH`, 否则落在 DATA_DIR, 再退系统临时目录。"""
    explicit = (os.environ.get("THS_QUERY_LOCK_PATH") or "").strip()
    if explicit:
        return explicit
    data_dir = (os.environ.get("DATA_DIR") or "").strip()
    base = data_dir if data_dir and os.path.isdir(data_dir) else tempfile.gettempdir()
    return os.path.join(base, _LOCK_FILENAME)


def timeout_s() -> float:
    raw = (os.environ.get("THS_QUERY_LOCK_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_LOCK_TIMEOUT_S
    try:
        return max(1.0, min(float(raw), 600.0))
    except ValueError:
        logger.warning("[thsdk-lock] THS_QUERY_LOCK_TIMEOUT_S=%r 不是数字, 用默认 %.0fs",
                       raw, DEFAULT_LOCK_TIMEOUT_S)
        return DEFAULT_LOCK_TIMEOUT_S


@contextlib.contextmanager
def thsdk_query_lock(label: str = "", *, timeout: float | None = None):
    """串行执行一次 thsdk 查询(跨进程 + 跨线程)。超时抛 `ThsQueryBusy`。"""
    limit = timeout_s() if timeout is None else float(timeout)
    started = time.monotonic()
    path = lock_path()
    fh = None
    try:
        with _thread_lock:
            if _fcntl is not None:
                try:
                    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                    fh = open(path, "a+")
                except OSError as e:  # 锁文件不可写 → 不阻塞主流程, 但留下痕迹
                    logger.warning("[thsdk-lock] 无法打开锁文件 %s(%s), 退化为进程内锁", path, e)
                    fh = None
            if fh is not None and _fcntl is not None:
                while True:
                    try:
                        _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                        break
                    except OSError:
                        waited = time.monotonic() - started
                        if waited >= limit:
                            raise ThsQueryBusy(
                                f"thsdk 查询锁等待 {waited:.0f}s 超时({label or 'query'}); "
                                f"另一路 thsdk 查询仍在进行(锁文件 {path})"
                            )
                        time.sleep(0.05)
            waited = time.monotonic() - started
            if waited > 1.0:
                logger.info("[thsdk-lock] %s 等锁 %.1fs 才拿到", label or "query", waited)
            yield
    finally:
        if fh is not None:
            try:
                if _fcntl is not None:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001 - 解锁失败不能掩盖业务异常
                pass
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass
