"""长任务作业框架(2026-09-12, 借鉴 tick-stock-panel 的 pipeline job 设计)。

我们原来的样子: 扫描/AI 批量/回填都是"cron 或手工 POST 起一个后台线程", 跑没跑成、
跑到哪一步、有没有第二次点击又起一个 —— 界面上全都看不见。

借来的四条(每条都对应我们踩过的坑):
- **单飞复用**: 同类任务已有活跃(pending/running)作业时, 再触发直接返回**同一个 job_id**,
  不并发起第二个(并发扫描会撞数据源限流, 也会互踩落库)。
- **按"进度停滞"判卡死, 不按总时长**: 慢网络下长任务不该被误杀; 超过 STALL_SECONDS
  没有任何进度更新才判 failed(孤儿线程/重启遗留的 running 行也会被这条自愈)。
- **落库**: 状态存 `app_jobs` 表, 重启后仍能看到"上一次跑成没有", 不是只在内存里。
- **可取消(协作式)**: 置 cancelled 并由任务在分块边界自查; 不假装能中断阻塞中的 IO。
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

ACTIVE = ("pending", "running")
# unavailable = 「数据域在当前账号/客户端上不存在」——不是本次运行的偶发失败, 重试也不会好。
# 必须与 failed 分开: 否则同一个终态里混着「过一会儿再跑会好」和「再跑一万次也一样」,
# 面板/巡检无法据此判断该修采集还是该修数据源开通 (2026-12-12 可转债域事故)。
TERMINAL = ("succeeded", "failed", "cancelled", "unavailable")
STALL_SECONDS = 900          # 15 分钟无进度更新 → 判卡死(回填/扫描单步都远快于此)
KEEP_RECENT = 40             # 列表默认回看的近期任务数

_UPSERT = """
INSERT INTO app_jobs (id, kind, label, status, progress, stage, message, error,
                      created_at, updated_at, finished_at)
VALUES (:id, :kind, :label, :status, :progress, :stage, :message, :error,
        :created_at, :updated_at, :finished_at)
ON CONFLICT(id) DO UPDATE SET
  status = EXCLUDED.status, progress = EXCLUDED.progress, stage = EXCLUDED.stage,
  message = EXCLUDED.message, error = EXCLUDED.error,
  updated_at = EXCLUDED.updated_at, finished_at = EXCLUDED.finished_at
"""


def _now() -> datetime:
    return datetime.now()


def result_failure(out: Any) -> str | None:
    """任务返回体显式宣告失败时返回原因, 否则 None(视为成功)。

    诚实性审计 P0-1(2026-10-08): 扫描/回填类任务用 `{"ok": False, "reason": ...}`
    表达"没干成"(如 TQ 断链、数据源全空), 但过去调用方一律 `succeed`, 作业面板
    显示成功、实际无数据 —— 断链三天无人发现。统一在此判定: 只有显式 `ok is False`
    才判失败(缺 `ok` 键的老任务体不误伤, 仍按成功处理)。
    """
    if isinstance(out, dict) and out.get("ok") is False:
        reason = out.get("reason") or out.get("error") or "任务返回 ok=False"
        return str(reason)
    return None


def _age_seconds(ts: Any) -> int | None:
    """`updated_at` 距现在的秒数; 解析失败返回 None(调用方按「未知」处理, 不当作新鲜)。"""
    if not ts:
        return None
    try:
        raw = str(ts).replace("Z", "").split("+")[0]
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return int((_now() - dt).total_seconds())


def _row_to_dict(r: Any) -> dict:
    return {
        "id": r[0], "kind": r[1], "label": r[2], "status": r[3], "progress": r[4],
        "stage": r[5] or "", "message": r[6] or "", "error": r[7] or "",
        "created_at": str(r[8] or ""), "updated_at": str(r[9] or ""),
        "finished_at": str(r[10] or "") if r[10] else None,
    }


_COLS = ("id, kind, label, status, progress, stage, message, error, "
         "created_at, updated_at, finished_at")


class JobStore:
    """`app_jobs` 表的薄封装。线程安全靠单条 SQL upsert + 进程内锁兜底。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    # ── 写 ──
    def _save(self, row: dict) -> None:
        from sqlalchemy import text

        from src.db.session import engine

        with engine.begin() as conn:
            conn.execute(text(_UPSERT), row)

    def create(self, kind: str, label: str = "", *, single_flight: bool = True,
               stall_seconds: int | None = None) -> tuple[str, bool]:
        """建任务; 同类已有活跃任务时**复用其 id**(返回 is_new=False)。

        `stall_seconds`: 本类任务的卡死窗口覆盖值。高频采样(5 分钟一轮的 DDE 采样)用
        默认 900s 太宽 —— 一轮扫描挂死会把后续 15 分钟的采样全部「单飞复用」掉
        (2026-12-09 实测 10:06→10:46 整整 40 分钟无样本)。调用方可传更短的窗口。
        """
        with self._lock:
            self.reap_stale()
            if single_flight:
                found = self.active(kind=kind)
                if found:
                    row = found[0]
                    age = _age_seconds(row.get("updated_at"))
                    limit = STALL_SECONDS if stall_seconds is None else int(stall_seconds)
                    if age is not None and age > limit:
                        # reap 因时钟漂移/updated_at 异常漏收时的兜底:
                        # 绝不再把「早就该死」的活跃行当成「正在跑」而静默复用。
                        self.fail(row["id"], "复用前发现活跃行已超时未推进, 判定为卡死")
                    else:
                        if age is not None and age > 60:
                            logger.warning(
                                "[jobs] 复用活跃任务 %s(%s) 已等待 %ds, 若任务实际未在跑请查调度",
                                row["id"], kind, age,
                            )
                        return row["id"], False
            now = _now()
            row = {"id": secrets.token_hex(5), "kind": kind, "label": label or kind,
                   "status": "pending", "progress": 0, "stage": "queued", "message": "",
                   "error": "", "created_at": now, "updated_at": now, "finished_at": None}
            self._save(row)
            return row["id"], True

    def update(self, job_id: str, **fields: Any) -> None:
        from sqlalchemy import text

        from src.db.session import engine

        with engine.begin() as conn:
            cur = conn.execute(text(f"SELECT {_COLS} FROM app_jobs WHERE id = :i"), {"i": job_id}).fetchone()  # noqa: S608 列名为本模块常量
            if cur is None:
                return
            row = _row_to_dict(cur)
            row.update({k: v for k, v in fields.items() if k in row})
            row["updated_at"] = _now()
            self._save(row)

    def start(self, job_id: str, stage: str = "running") -> None:
        self.update(job_id, status="running", stage=stage, progress=0)

    def progress(self, job_id: str, pct: int, stage: str = "", message: str = "") -> None:
        fields: dict[str, Any] = {"progress": max(0, min(100, int(pct)))}
        if stage:
            fields["stage"] = stage
        if message:
            fields["message"] = message[:500]
        self.update(job_id, **fields)

    def succeed(self, job_id: str, message: str = "") -> None:
        self.update(job_id, status="succeeded", progress=100, message=message[:500],
                    finished_at=_now())

    def fail(self, job_id: str, error: str) -> None:
        self.update(job_id, status="failed", error=str(error)[:1000], finished_at=_now())

    def unavailable(self, job_id: str, reason: str) -> None:
        """终态「数据域不可用」: 上游没有这个数据域, 重试无意义。

        与 failed 的区别是**责任方不同** —— failed 该查采集代码, unavailable 该查
        数据源开通/客户端下载。二者都必须带证据文本(reason), 不许只写「无数据」。
        """
        msg = str(reason)[:1000]
        self.update(job_id, status="unavailable", error=msg, message=msg[:500],
                    finished_at=_now())

    def finish(self, job_id: str, out: Any, *, context: str = "") -> bool:
        """按任务返回体诚实落终态: `result_failure(out)` 非空 → failed(带原因), 否则 succeeded。

        P0-1(2026-10-08): 作业 runner 的结束逻辑统一走这里, 别再各处 `jobs.succeed(...)`
        一把梭 —— 返回体说 `ok=False` 就必须显式失败。`context` 前缀(如 "共振扫描: ")
        便于作业面板区分来源。返回 True=记为成功, False=记为失败/不可用。

        2026-12-12: 返回体带 `unavailable=True`(数据域在客户端上不存在)时落
        `unavailable` 而不是 `failed` —— 可转债域 0/9 成功、错误文案三年不变却一直
        显示成「失败」, 没人知道那不是 bug 而是客户端没下载这类数据。
        """
        reason = result_failure(out)
        if reason is not None:
            msg = f"{context}{reason}"
            if isinstance(out, dict) and out.get("unavailable") is True:
                self.unavailable(job_id, msg)
                return False
            # message 与 error 都给上: 作业面板列表看 message, 详情/前端报错看 error。
            self.update(job_id, status="failed", error=msg[:1000], message=msg[:500],
                        finished_at=_now())
            return False
        self.succeed(job_id, str(out)[:500])
        return True

    def cancel(self, job_id: str, reason: str = "已取消") -> bool:
        """协作式取消: 置 cancelled, 任务在下一个分块边界自查后退出。"""
        from sqlalchemy import text

        from src.db.session import engine

        with engine.begin() as conn:
            cur = conn.execute(text("SELECT status FROM app_jobs WHERE id = :i"), {"i": job_id}).fetchone()
            if not cur or cur[0] not in ACTIVE:
                return False
        self.update(job_id, status="cancelled", message=reason, finished_at=_now())
        return True

    def reap_stale(self, stall_seconds: int = STALL_SECONDS) -> int:
        """pending/running 超过 stall 窗口无推进 → 判失败(重启遗留的孤儿行也走这条自愈)。

        2026-12-04 生产事故（指数日K停更 39 天）: 10-26 一次 `index_daily` 进程死在
        建行之后, 行停在 `pending`。旧实现**只收 `running`**, 于是此后每天 `create()`
        都通过 `active()` 把这条 pending 当「正在跑」复用 → 任务永久静默跳过、
        `/api/health` 全绿、日K一周一周地缺。`pending` 正常几秒内就被领走,
        超过 stall 窗口必是孤儿, 必须一并收尸。
        """
        from sqlalchemy import text

        from src.db.session import engine

        cutoff = _now() - timedelta(seconds=stall_seconds)
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, status FROM app_jobs "
                    "WHERE status IN ('pending','running') AND updated_at < :c"
                ),
                {"c": cutoff},
            ).fetchall()
        for jid, status in rows:
            # 措辞保留「无进度更新 / 卡死」（面板与既有用例按这两个词判断），
            # pending 额外点明「未开工」—— 它和 running 卡住是两种现场。
            detail = "未开工" if status == "pending" else "无进度更新"
            self.fail(
                jid,
                f"{status} 超过 {stall_seconds // 60} 分钟无进度更新({detail}), 判定为卡死",
            )
        return len(rows)

    # ── 读 ──
    def _query(self, where: str, params: dict, order: str, limit: int) -> list[dict]:
        from sqlalchemy import text

        from src.db.session import engine

        try:
            with engine.begin() as conn:
                rows = conn.execute(
                    text(f"SELECT {_COLS} FROM app_jobs {where} {order} LIMIT :lim"),  # noqa: S608
                    {**params, "lim": limit},
                ).fetchall()
        except Exception as e:  # noqa: BLE001 表尚未创建(新库/未迁移) → 空列表, 不抛
            logger.warning("app_jobs 查询失败: %s", e)
            return []
        return [_row_to_dict(r) for r in rows]

    def get(self, job_id: str) -> dict | None:
        rows = self._query("WHERE id = :i", {"i": job_id}, "", 1)
        return rows[0] if rows else None

    def active(self, kind: str | None = None) -> list[dict]:
        where, params = ("WHERE status IN ('pending','running')", {})
        if kind:
            where += " AND kind = :k"
            params["k"] = kind
        return self._query(where, params, "ORDER BY created_at", 20)

    def recent(self, limit: int = KEEP_RECENT) -> list[dict]:
        return list(reversed(self._query("", {}, "ORDER BY created_at", max(1, min(limit, 200)))))

    def is_cancelled(self, job_id: str) -> bool:
        row = self.get(job_id)
        return bool(row and row["status"] == "cancelled")

    def progress_reporter(self, job_id: str, min_interval_sec: float = 2.0, clock=None):
        """给长任务用的进度回调: `report(frac 0~1, stage)` → 节流写 progress。

        两层用途(KI-054): ①面板进度条真的会动; ②**兼作心跳** —— `reap_stale` 按
        `updated_at` 停滞判卡死, 不报进度的健康长任务会被误杀并放行第二个并发任务。
        节流只看时间(不看百分比是否变化), 所以至少每 `min_interval_sec` 刷一次心跳;
        内部吞异常 —— 上报失败绝不能拖垮扫描本身。`clock` 可注入(测试用虚拟时钟)。
        """
        now_fn = clock or time.monotonic
        state = {"last": now_fn() - min_interval_sec}   # 首条必报, 面板尽早有数

        def report(frac: float, stage: str = "") -> None:
            now = now_fn()
            if now - state["last"] < min_interval_sec:
                return
            state["last"] = now
            try:
                self.progress(job_id, int(max(0.0, min(1.0, float(frac))) * 100), stage)
            except Exception as e:  # noqa: BLE001
                logger.warning("作业 %s 进度上报失败: %s", job_id, e)

        return report


jobs = JobStore()
