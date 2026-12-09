"""PG 会话级 advisory lock 的**有界**获取（2026-12-09）。

## 为什么需要这个

启动期 DDL（`src/web/database.py::_startup_ddl_lock`）与版本化迁移
（`src/web/migrations.py::run_versioned_migrations`）原来都用阻塞式
`SELECT pg_advisory_lock(k)`。PG 的阻塞版本**没有超时**：只要有一个会话持锁不放
（客户端进程卡死、连接半死、被 SIGSTOP），后续所有 worker 会无限期停在
`Waiting for application startup`，而且**日志里一行错误都没有**——健康检查只能看到
"容器 Up 但 8000 不监听"。

实测（2026-12-08 生产）：两个 idle 会话各持一把锁，4 个 worker 全部卡死，
最终靠人工 `pg_terminate_backend` 才恢复。这种故障形态不能留给"半夜有人看着"。

## 做法

`pg_try_advisory_lock` + 有界轮询：正常情况第一轮就拿到（微秒级，不增加启动开销）；
拿不到就每 `poll_s` 秒重试，累计超过 `timeout_s` 抛 `AdvisoryLockTimeout`，
并把**当前持锁者**（pid / user / state / 已 idle 多久 / 最后一条 SQL 前 80 字）写进异常与日志。

语义保持 fail-closed：拿不到锁就**不要**继续跑迁移/建表（带病启动比启动失败更危险）。
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 60.0
DEFAULT_POLL_S = 0.5


class AdvisoryLockTimeout(RuntimeError):
    """在超时窗口内没拿到 advisory lock。"""


def timeout_from_env(var: str = "STARTUP_LOCK_TIMEOUT_S") -> float:
    """超时秒数（可用环境变量覆盖，便于运维临时放宽）。"""
    raw = (os.getenv(var) or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning("[advisory-lock] %s=%r 不是数字，用默认 %.0fs", var, raw, DEFAULT_TIMEOUT_S)
        return DEFAULT_TIMEOUT_S
    return max(1.0, min(value, 600.0))


def _key_parts(key: int) -> tuple[int, int]:
    """bigint key → (classid, objid)：PG 把 64 位 key 拆成两个 int4 存 pg_locks。"""
    unsigned = key & 0xFFFFFFFFFFFFFFFF
    return unsigned >> 32, unsigned & 0xFFFFFFFF


def lock_holders(conn: Any, key: int) -> list[dict[str, Any]]:
    """查当前持锁者（诊断用）。查不到/非 PG 返回空列表，绝不因诊断再抛错。"""
    classid, objid = _key_parts(int(key))
    sql = (
        "SELECT l.pid, a.usename, a.state, a.application_name, "
        "       EXTRACT(EPOCH FROM (now() - a.state_change))::int AS idle_s, "
        "       left(regexp_replace(COALESCE(a.query, ''), '\\s+', ' ', 'g'), 80) AS q "
        "FROM pg_locks l LEFT JOIN pg_stat_activity a USING (pid) "
        "WHERE l.locktype = 'advisory' AND l.granted "
        "  AND l.classid = :classid AND l.objid = :objid"
    )
    try:
        from sqlalchemy import text

        rows = conn.execute(
            text(sql), {"classid": classid, "objid": objid}
        ).fetchall()
    except Exception as e:  # noqa: BLE001 - 诊断失败不能盖住原始超时
        logger.warning("[advisory-lock] 查持锁者失败: %s", e)
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "pid": row[0],
                "user": row[1],
                "state": row[2],
                "app": row[3],
                "idle_s": row[4],
                "query": row[5],
            }
        )
    return out


def _describe(holders: list[dict[str, Any]]) -> str:
    if not holders:
        return "未查到持锁会话（可能刚刚释放，或诊断权限不足）"
    parts = []
    for h in holders[:3]:
        parts.append(
            f"pid={h.get('pid')} user={h.get('user')} state={h.get('state')} "
            f"idle={h.get('idle_s')}s q={h.get('query')!r}"
        )
    return "; ".join(parts)


def acquire(
    conn: Any,
    key: int,
    *,
    label: str = "",
    timeout_s: float | None = None,
    poll_s: float = DEFAULT_POLL_S,
) -> None:
    """有界地拿会话级 advisory lock；超时抛 `AdvisoryLockTimeout`。

    `conn` 必须是 **AUTOCOMMIT** 连接（会话锁不能挂在事务里，事务一结束就释放）。
    拿到锁后调用方负责 `release(conn, key)`（或让连接关闭自动释放）。
    """
    from sqlalchemy import text

    limit = DEFAULT_TIMEOUT_S if timeout_s is None else float(timeout_s)
    started = time.monotonic()
    attempts = 0
    while True:
        attempts += 1
        got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": int(key)}).scalar()
        if got:
            waited = time.monotonic() - started
            if waited > 1.0:  # 正常启动不会走到这里；等过说明有并发实例
                logger.info(
                    "[advisory-lock] %s 第 %d 次尝试拿到锁(等待 %.1fs)",
                    label or key, attempts, waited,
                )
            return
        elapsed = time.monotonic() - started
        if elapsed >= limit:
            holders = lock_holders(conn, int(key))
            detail = _describe(holders)
            logger.error(
                "[advisory-lock] %s 等待 %.0fs 仍未拿到锁(key=%s)，持锁者: %s。"
                "若是残留会话，可在 PG 上执行 SELECT pg_terminate_backend(<pid>) 释放。",
                label or key, elapsed, key, detail,
            )
            raise AdvisoryLockTimeout(
                f"{label or 'advisory lock'} 等待 {elapsed:.0f}s 超时(key={key})；持锁者: {detail}"
            )
        time.sleep(poll_s)


def release(conn: Any, key: int) -> None:
    """释放会话级 advisory lock；失败只告警（连接关闭会自动释放）。"""
    from sqlalchemy import text

    try:
        conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": int(key)})
    except Exception as e:  # noqa: BLE001 - 解锁失败不掩盖调用方原始异常
        logger.warning("[advisory-lock] unlock 失败(key=%s): %s（连接断开会自动释放）", key, e)
