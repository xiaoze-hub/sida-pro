# -*- coding: utf-8 -*-
"""信号治理（P2b）：参数版本冻结、滚动样本外、前向影子、有无 AI 对照、漂移与生命周期。

设计边界（与 P2a 同一条诚实纪律）：
- **参数版本**只追加，不更新；同一 (signal_kind, params_hash) 重复冻结返回原版本。
  版本冻结只记录「当时实际生效的参数」，不是有效性背书。
- **滚动样本外**把 P2a 的逐日配对差按时间切成 3 个 20 交易日测试窗。只有参数版本
  在测试窗**之前**已冻结（`pit_ok=True`）的窗口才算真样本外；否则一律标
  `retrospective`（回溯），页面不得当作样本外成绩。样本不足不给数字。
- **前向影子**只从参数版本冻结之后、当天收盘后入账的新信号向前累积；只写影子表，
  不触碰任何生产权重/仓位/风控。影子未成熟保持 pending，超期才记 unknown。
- **有无 AI 对照**在同一候选来源上比较：AI 盘前报告表格 vs 同日规则埋伏池全量等权；
  AI 选出池外的标的只计数、不混入配对；盘前时点不可证的期次整期剔除。
- **漂移**只描述近期 20 日 vs 前 20 日的配对增量差；`stable/watch/drift/unknown`
  是观察标签，不会自动触发降级。
- **生命周期** experiment/observe/production/degraded/paused/retired 只能经
  「发起 → 审批」两步变更，事件表只追加；系统绝不自动改状态、绝不自动改权重。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from src.core import signal_baseline as sb
from src.core.decision_hypothesis import norm_day_compact

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")

ALGORITHM = "signal_governance/v1"
PARAM_ACTOR_SYSTEM = "system:governance_refresh"
#: 滚动样本外：3 折 × 每折 20 个交易日，最短 10 日/30 名额才给数字。
OOS_TEST_DAYS = 20
OOS_FOLDS = 3
OOS_MIN_TEST_DAYS = 10
#: 漂移：近 20 日 vs 前 20 日；1pp 观察、2pp 或方向翻转记 drift。
DRIFT_RECENT_DAYS = 20
DRIFT_PRIOR_DAYS = 20
DRIFT_WATCH_PP = 1.0
DRIFT_DRIFT_PP = 2.0

STATES: tuple[str, ...] = (
    "experiment", "observe", "production", "degraded", "paused", "retired",
)
STATE_LABELS = {
    "experiment": "实验",
    "observe": "观察",
    "production": "正式",
    "degraded": "降级",
    "paused": "暂停",
    "retired": "淘汰",
}
#: 合法迁移；retired 是终态。生产状态只能由审批后的迁移进入。
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "experiment": {"observe", "paused", "retired"},
    "observe": {"experiment", "production", "degraded", "paused", "retired"},
    "production": {"degraded", "paused", "retired"},
    "degraded": {"observe", "production", "paused", "retired"},
    "paused": {"experiment", "observe", "production", "retired"},
    "retired": set(),
}
#: 初始登记的信号（不在表里的按 decision_log 实际出现动态补）。
SEED_KINDS = (
    "resonance3", "gs_cross", "demon_pool", "ambush_candidate",
    "bdqk_confirm", "bdqk_suppress",
)

_EVENT_TYPES = ("propose", "approve", "reject", "seed")

_METRIC_COLS = (
    "as_of_date", "metric_kind", "signal_kind", "horizon", "arm", "param_version_id",
    "window_start", "window_end", "n_days", "n_slots", "n_control_slots",
    "value_pct", "control_pct", "delta_pct", "ci_low", "ci_high",
    "win_rate", "control_win_rate", "verdict", "pit_ok", "insufficient",
    "detail_json", "algorithm",
)


# ── 基础工具 ────────────────────────────────────────────────────────────────
def _today_cst() -> date:
    return datetime.now(_CST).date()


def _iso(compact: Any) -> str | None:
    c = norm_day_compact(compact)
    return f"{c[:4]}-{c[4:6]}-{c[6:]}" if c else None


def _compact_or_none(value: Any) -> str | None:
    return str(value).replace("-", "") if value else None


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def params_hash(params: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(params).encode("utf-8")).hexdigest()


def _mean(vals: Iterable[float | None]) -> float | None:
    xs = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    return round(statistics.fmean(xs), 6) if xs else None


def _rate(vals: Iterable[float | None]) -> float | None:
    xs = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
    return round(sum(1 for v in xs if v > 0) / len(xs), 6) if xs else None


def _has(engine: Engine, name: str) -> bool:
    try:
        return inspect(engine).has_table(name)
    except Exception:  # noqa: BLE001
        return False


def effective_params(signal_kind: str) -> dict[str, Any]:
    """当前代码实际生效的参数集（记录用，不代表推荐参数）。"""
    return {
        "signal_kind": str(signal_kind),
        "algorithm": sb.ALGORITHM,
        "baseline_mode": sb.BASELINE_MODE,
        "horizons": [1, 3, 5],
        "min_sample": int(sb.MIN_SAMPLE),
        "min_days": int(sb.MIN_DAYS),
        "bootstrap_reps": int(sb.BOOTSTRAP_REPS),
        "cost_bps": sb.round_trip_cost_bps(),
        "cohorts": [c for c, _ in sb.COHORTS],
        "oos": {"test_days": OOS_TEST_DAYS, "folds": OOS_FOLDS, "min_test_days": OOS_MIN_TEST_DAYS},
        "drift": {
            "recent_days": DRIFT_RECENT_DAYS,
            "prior_days": DRIFT_PRIOR_DAYS,
            "watch_pp": DRIFT_WATCH_PP,
            "drift_pp": DRIFT_DRIFT_PP,
        },
        "shadow_horizons": [1, 3, 5],
    }


# ── 参数版本冻结（只追加） ───────────────────────────────────────────────────
def freeze_param_version(
    engine: Engine,
    signal_kind: str,
    params: dict[str, Any] | None = None,
    *,
    actor: str = PARAM_ACTOR_SYSTEM,
    note: str = "",
) -> dict[str, Any] | None:
    """冻结一版参数；同 (kind, hash) 已存在则返回旧版（幂等，不写新行）。"""
    kind = str(signal_kind or "").strip()
    if not kind or not _has(engine, "signal_param_version"):
        return None
    body = dict(params or effective_params(kind))
    body["signal_kind"] = kind
    raw = _canonical(body)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT * FROM signal_param_version WHERE signal_kind=:k AND params_hash=:h"),
            {"k": kind, "h": digest},
        ).mappings().first()
        if row:
            return dict(row)
        version = int(conn.execute(
            text("SELECT COALESCE(MAX(version), 0) FROM signal_param_version WHERE signal_kind=:k"),
            {"k": kind},
        ).scalar() or 0) + 1
        try:
            conn.execute(
                text(
                    "INSERT INTO signal_param_version "
                    "(signal_kind, version, params_json, params_hash, status, frozen_by, note) "
                    "VALUES (:k, :v, :p, :h, 'frozen', :actor, :note)"
                ),
                {"k": kind, "v": version, "p": raw, "h": digest,
                 "actor": (actor or PARAM_ACTOR_SYSTEM)[:64], "note": (note or "")[:2000]},
            )
        except Exception as exc:  # noqa: BLE001 —— 并发下唯一键冲突，回读即可
            logger.debug("参数版本并发写入冲突，回读: %s", type(exc).__name__)
            row = conn.execute(
                text("SELECT * FROM signal_param_version WHERE signal_kind=:k AND params_hash=:h"),
                {"k": kind, "h": digest},
            ).mappings().first()
            return dict(row) if row else None
        saved = conn.execute(
            text("SELECT * FROM signal_param_version WHERE signal_kind=:k AND params_hash=:h"),
            {"k": kind, "h": digest},
        ).mappings().first()
    return dict(saved) if saved else None


def current_versions(engine: Engine) -> dict[str, dict[str, Any]]:
    """每个信号当前最新冻结版本。"""
    if not _has(engine, "signal_param_version"):
        return {}
    out: dict[str, dict[str, Any]] = {}
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT * FROM signal_param_version ORDER BY signal_kind, version"
        )).mappings()
        for row in rows:
            out[row["signal_kind"]] = dict(row)  # 升序遍历 → 最后一条即最新
    return out


# ── 滚动样本外 / 漂移（纯函数） ──────────────────────────────────────────────
def rolling_oos(
    daily: Sequence[dict[str, Any]],
    *,
    frozen_on: str | None,
    test_days: int = OOS_TEST_DAYS,
    folds: int = OOS_FOLDS,
    min_test_days: int = OOS_MIN_TEST_DAYS,
    min_slots: int = sb.MIN_SAMPLE,
    reps: int = sb.BOOTSTRAP_REPS,
) -> dict[str, Any]:
    """把逐日配对差切成尾部 `folds` 个测试窗，给 OOS 增量与是否真 PIT。

    训练段只用于记录窗口，不拟合任何参数（本系统不在这里选参），所以唯一能声称
    「样本外」的证据是：参数版本在测试窗开始前已冻结。否则 verdict=retrospective。
    """
    days = [r for r in daily if r.get("exec_diff") is not None]
    out: dict[str, Any] = {
        "n_days": len(days),
        "mean": None,
        "ci": [None, None],
        "n_slots": 0,
        "folds": [],
        "verdict": "insufficient",
        "pit_ok": False,
        "reason": "",
        "window_start": None,
        "window_end": None,
    }
    if len(days) < int(test_days) * 2:
        out["reason"] = f"配对交易日 {len(days)} < {int(test_days) * 2}（至少两倍测试窗）"
        return out
    take = int(test_days) * int(folds)
    tail = days[-take:]
    chunks = [tail[i:i + int(test_days)] for i in range(0, len(tail), int(test_days))]
    all_diffs: list[float] = []
    slots = 0
    bad_fold = ""
    for idx, chunk in enumerate(chunks, start=1):
        diffs = [float(r["exec_diff"]) for r in chunk]
        fold_slots = sum(int(r.get("slots") or 0) for r in chunk)
        fold = {
            "fold": idx,
            "test_start": chunk[0]["day"],
            "test_end": chunk[-1]["day"],
            "n_days": len(chunk),
            "n_slots": fold_slots,
            "mean": round(statistics.fmean(diffs), 4) if diffs else None,
            "insufficient": len(diffs) < int(min_test_days) or fold_slots < int(min_slots),
            "frozen_before_test": bool(frozen_on and frozen_on <= str(chunk[0]["day"])),
        }
        out["folds"].append(fold)
        if fold["insufficient"]:
            bad_fold = bad_fold or (
                f"第 {idx} 折 {fold['n_days']} 日/{fold_slots} 名额不足"
            )
            continue
        all_diffs.extend(diffs)
        slots += fold_slots
    if not all_diffs:
        out["reason"] = bad_fold or "没有可用的样本外测试窗"
        return out
    lo, hi = sb._cluster_bootstrap_ci(all_diffs, reps=int(reps), seed=20261213)
    out.update({
        "n_days": len(all_diffs),
        "n_slots": slots,
        "mean": round(statistics.fmean(all_diffs), 4),
        "ci": [lo, hi],
        "window_start": chunks[0][0]["day"],
        "window_end": chunks[-1][-1]["day"],
        "pit_ok": bool(frozen_on and frozen_on <= str(chunks[0][0]["day"])),
    })
    out["verdict"] = "oos" if out["pit_ok"] else "retrospective"
    if not out["pit_ok"]:
        out["reason"] = (
            f"参数版本冻结日 {frozen_on or '未知'} 晚于测试窗起点 {out['window_start']}，"
            "只能算回溯切分、不是前向样本外"
        )
    return out


def drift_of(
    daily: Sequence[dict[str, Any]],
    *,
    recent_days: int = DRIFT_RECENT_DAYS,
    prior_days: int = DRIFT_PRIOR_DAYS,
    min_days: int = 10,
    min_slots: int = sb.MIN_SAMPLE,
    watch_pp: float = DRIFT_WATCH_PP,
    drift_pp: float = DRIFT_DRIFT_PP,
    reps: int = sb.BOOTSTRAP_REPS,
) -> dict[str, Any]:
    """近 N 日配对增量 vs 前 N 日；只给观察标签，不触发任何自动动作。"""
    days = [r for r in daily if r.get("exec_diff") is not None]
    out: dict[str, Any] = {
        "n_days": len(days), "recent_days": 0, "prior_days": 0,
        "recent_mean": None, "prior_mean": None, "delta": None, "ci": [None, None],
        "recent_slots": 0, "prior_slots": 0,
        "verdict": "insufficient", "reason": "",
        "window_recent": None, "window_prior": None,
    }
    need = int(recent_days) + int(prior_days)
    if len(days) < need:
        out["reason"] = f"配对交易日 {len(days)} < {need}"
        return out
    recent, prior = days[-int(recent_days):], days[-need:-int(recent_days)]
    r_slots = sum(int(r.get("slots") or 0) for r in recent)
    p_slots = sum(int(r.get("slots") or 0) for r in prior)
    out.update({
        "recent_days": len(recent), "prior_days": len(prior),
        "recent_slots": r_slots, "prior_slots": p_slots,
        "window_recent": [recent[0]["day"], recent[-1]["day"]],
        "window_prior": [prior[0]["day"], prior[-1]["day"]],
    })
    if len(recent) < int(min_days) or len(prior) < int(min_days) or r_slots < int(min_slots) or p_slots < int(min_slots):
        out["verdict"] = "unknown"
        out["reason"] = "近期或前段交易日/名额不足，无法判断漂移"
        return out
    r_diffs = [float(r["exec_diff"]) for r in recent]
    p_diffs = [float(r["exec_diff"]) for r in prior]
    r_mean, p_mean = statistics.fmean(r_diffs), statistics.fmean(p_diffs)
    delta = r_mean - p_mean
    lo, hi = sb._cluster_bootstrap_ci(r_diffs, reps=int(reps), seed=20261214)
    out.update({
        "recent_mean": round(r_mean, 4), "prior_mean": round(p_mean, 4),
        "delta": round(delta, 4), "ci": [lo, hi],
    })
    if (r_mean > 0 > p_mean or r_mean < 0 < p_mean) and abs(delta) >= float(watch_pp):
        out["verdict"] = "drift"
        out["reason"] = f"方向翻转且差 {delta:.2f}pp ≥ {watch_pp}pp"
    elif abs(delta) >= float(drift_pp):
        out["verdict"] = "drift"
        out["reason"] = f"近段与前段差 {delta:.2f}pp ≥ {drift_pp}pp"
    elif abs(delta) >= float(watch_pp):
        out["verdict"] = "watch"
        out["reason"] = f"近段与前段差 {delta:.2f}pp ≥ {watch_pp}pp，观察"
    else:
        out["verdict"] = "stable"
        out["reason"] = "近段与前段差异在观察阈值内"
    return out


# ── 指标落库 ────────────────────────────────────────────────────────────────
def _write_metric(engine: Engine, **fields: Any) -> bool:
    if not _has(engine, "signal_governance_metric"):
        return False
    row = {k: fields.get(k) for k in _METRIC_COLS}
    row["as_of_date"] = str(row["as_of_date"] or "")
    row["metric_kind"] = str(row["metric_kind"] or "")
    row["signal_kind"] = str(row["signal_kind"] or "")
    row["arm"] = str(row["arm"] or "")
    row["horizon"] = int(row["horizon"] or 0)
    row["n_days"] = int(row["n_days"] or 0)
    row["n_slots"] = int(row["n_slots"] or 0)
    row["n_control_slots"] = int(row["n_control_slots"] or 0)
    row["pit_ok"] = 1 if row["pit_ok"] else 0
    row["insufficient"] = 1 if row["insufficient"] else 0
    row["detail_json"] = _canonical(row["detail_json"] or {})
    row["algorithm"] = row["algorithm"] or ALGORITHM
    update_cols = [
        c for c in _METRIC_COLS
        if c not in ("as_of_date", "metric_kind", "signal_kind", "horizon", "arm")
    ]
    sql = text(
        f"INSERT INTO signal_governance_metric ({', '.join(_METRIC_COLS)}) "
        f"VALUES ({', '.join(':' + c for c in _METRIC_COLS)}) "
        "ON CONFLICT (as_of_date, metric_kind, signal_kind, horizon, arm) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in update_cols)
        + ", computed_at=CURRENT_TIMESTAMP"
    )
    try:
        with engine.begin() as conn:
            conn.execute(sql, row)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("治理指标写入失败(%s/%s): %s", row["metric_kind"], row["signal_kind"], type(exc).__name__)
        return False


# ── 行情读取（按标的过滤，避免再扫全市场） ───────────────────────────────────
def _load_symbol_bars(
    engine: Engine, symbols: Iterable[str], since_iso: str, until_iso: str,
) -> dict[str, list[dict[str, Any]]]:
    syms = sorted({str(s).strip() for s in symbols if str(s or "").strip()})
    if not syms or not _has(engine, "klines"):
        return {}
    start = date.fromisoformat(since_iso) - timedelta(days=1)
    daily: dict[str, dict[str, dict[str, Any] | None]] = defaultdict(dict)
    for i in range(0, len(syms), 400):
        chunk = syms[i:i + 400]
        params: dict[str, Any] = {f"s{j}": s for j, s in enumerate(chunk)}
        params.update({"since": f"{start.isoformat()} 00:00:00+08:00",
                       "until": f"{until_iso} 00:00:00+08:00"})
        placeholders = ", ".join(f":s{j}" for j in range(len(chunk)))
        sql = text(
            "SELECT symbol, ts, open, high, low, close, quality_flag, volume FROM klines "
            "WHERE period='1d' AND adjust='qfq' AND market='CN' AND source='tq' "
            f"AND symbol IN ({placeholders}) AND ts >= :since AND ts < :until ORDER BY symbol, ts"
        )
        try:
            with engine.connect() as conn:
                for symbol, ts, o, h, low, c, quality, volume in conn.execute(sql, params):
                    try:
                        stamp = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
                        day = (stamp.astimezone(_CST) if stamp.tzinfo else stamp).date()
                    except (ValueError, OverflowError):
                        continue
                    key = day.isoformat()
                    if not since_iso <= key < until_iso:
                        continue
                    bucket = daily[symbol]
                    if key in bucket or quality != 1:
                        bucket[key] = None
                        continue
                    bucket[key] = None
                    try:
                        op, hi, lo, close, vol = map(float, (o, h, low, c, volume))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if not (0 < lo <= min(op, close) <= max(op, close) <= hi
                            and math.isfinite(hi) and math.isfinite(vol) and vol > 0
                            and math.isfinite(op) and math.isfinite(close)):
                        continue
                    bucket[key] = {"day": key, "ord": day.toordinal(), "open": op,
                                   "high": hi, "low": lo, "close": close}
        except Exception as exc:  # noqa: BLE001
            logger.debug("按标的读日线失败: %s", type(exc).__name__)
    result: dict[str, list[dict[str, Any]]] = {}
    for symbol, bucket in daily.items():
        seq: list[dict[str, Any]] = []
        for d in sorted(bucket):
            bar = bucket[d]
            if bar is not None:
                seq.append(bar)
        result[symbol] = seq
    return result


# ── 前向影子运行 ────────────────────────────────────────────────────────────
def shadow_ingest(
    engine: Engine,
    as_of_c: str,
    versions: dict[str, dict[str, Any]],
    *,
    horizons: Sequence[int] = (1, 3, 5),
) -> dict[str, Any]:
    """把当日「严格可见」信号登记进影子账；params 版本必须已冻结。"""
    summary = {"ingested": 0, "excluded_cohort": 0, "no_version": 0, "skipped": 0}
    if not _has(engine, "signal_shadow_run"):
        summary["skipped"] = 1
        return summary
    try:
        rows, _bad = sb._load_signals(engine, as_of_c, as_of_c)
        first = sb._load_first_seen(engine, as_of_c, as_of_c)
    except Exception as exc:  # noqa: BLE001
        logger.warning("影子台账读信号失败: %s", type(exc).__name__)
        summary["skipped"] = 1
        return summary
    sql = text(
        "INSERT INTO signal_shadow_run "
        "(run_date, signal_kind, symbol, horizon, signal_id, param_version_id, cohort, status) "
        "VALUES (:run, :kind, :symbol, :h, :sid, :vid, 'verified', 'pending') "
        "ON CONFLICT (signal_id, horizon) DO NOTHING"
    )
    with engine.begin() as conn:
        for row in rows:
            try:
                cohort = sb._cohort_of(row, first)
            except Exception:  # noqa: BLE001
                cohort = "unverified"
            if cohort != "verified":
                summary["excluded_cohort"] += 1
                continue
            version = versions.get(row["signal_kind"])
            if not version:
                summary["no_version"] += 1
                continue
            for h in horizons:
                try:
                    inserted = conn.execute(sql, {
                        "run": as_of_c, "kind": row["signal_kind"], "symbol": row["symbol"],
                        "h": int(h), "sid": row.get("id"), "vid": version.get("id"),
                    }).rowcount
                    summary["ingested"] += int(inserted or 0)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("影子台账写入跳过: %s", type(exc).__name__)
    return summary


def shadow_evaluate(engine: Engine, as_of_c: str) -> dict[str, Any]:
    """评估已成熟的影子行；未成熟保持 pending，超护栏才记 unknown。"""
    summary = {"evaluated": 0, "pending": 0, "unknown": 0, "skipped": 0}
    if not _has(engine, "signal_shadow_run"):
        summary["skipped"] = 1
        return summary
    as_of_iso = _iso(as_of_c)
    if not as_of_iso:
        summary["skipped"] = 1
        return summary
    try:
        with engine.connect() as conn:
            rows = [dict(r._mapping) for r in conn.execute(text(
                "SELECT * FROM signal_shadow_run WHERE status='pending' AND run_date <= :d"
            ), {"d": as_of_c})]
    except Exception as exc:  # noqa: BLE001
        logger.warning("影子台账读取失败: %s", type(exc).__name__)
        summary["skipped"] = 1
        return summary
    if not rows:
        return summary
    since_iso = _iso(min(r["run_date"] for r in rows)) or as_of_iso
    until = min(date.fromisoformat(as_of_iso) + timedelta(days=20), _today_cst() + timedelta(days=1))
    bars_by_symbol = _load_symbol_bars(engine, {r["symbol"] for r in rows}, since_iso, until.isoformat())
    cost = sb.round_trip_cost_bps()
    updates: list[dict[str, Any]] = []
    for row in rows:
        bars = bars_by_symbol.get(row["symbol"]) or []
        idx = next((i for i, b in enumerate(bars) if b["day"] == _iso(row["run_date"])), None)
        age = (date.fromisoformat(as_of_iso) - date.fromisoformat(_iso(row["run_date"]) or as_of_iso)).days
        h = int(row["horizon"])
        if idx is None:
            if age > sb._guard_days(h):
                updates.append({"id": row["id"], "status": "unknown", "reason": "no_anchor"})
            else:
                summary["pending"] += 1
            continue
        oc = sb._day_outcome(row["symbol"], bars, idx, h, guard=sb._guard_days(h), cost_bps=cost)
        if oc.get("exec_ret") is not None:
            updates.append({
                "id": row["id"], "status": "evaluated", "reason": None,
                "gross": oc.get("gross_ret"), "exec": oc.get("exec_ret"),
                "win": 1 if float(oc["exec_ret"]) > 0 else 0,
                "eval_day": bars[idx + max(h, 2)]["day"],
            })
        elif age > sb._guard_days(h):
            updates.append({
                "id": row["id"], "status": "unknown",
                "reason": str(oc.get("exec_unknown_reason") or oc.get("unknown_reason") or "unknown")[:64],
                "gross": oc.get("gross_ret"),
            })
        else:
            summary["pending"] += 1
    if updates:
        with engine.begin() as conn:
            for up in updates:
                conn.execute(text(
                    "UPDATE signal_shadow_run SET status=:status, gross_ret=:gross, exec_ret=:exec, "
                    "win=:win, eval_day=:eval_day, eval_unknown_reason=:reason, "
                    "evaluated_at=CURRENT_TIMESTAMP WHERE id=:id AND status='pending'"
                ), {"status": up["status"], "gross": up.get("gross"), "exec": up.get("exec"),
                    "win": up.get("win"), "eval_day": up.get("eval_day"),
                    "reason": up.get("reason"), "id": up["id"]})
                if up["status"] == "evaluated":
                    summary["evaluated"] += 1
                else:
                    summary["unknown"] += 1
    return summary


def shadow_rows(engine: Engine, as_of_c: str) -> list[dict[str, Any]]:
    """按 kind×horizon 聚合影子账（只读、含未成熟计数）。"""
    if not _has(engine, "signal_shadow_run"):
        return []
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT signal_kind, horizon, "
                "COUNT(*) AS n_rows, "
                "SUM(CASE WHEN status='evaluated' THEN 1 ELSE 0 END) AS n_eval, "
                "SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS n_pending, "
                "SUM(CASE WHEN status='unknown' THEN 1 ELSE 0 END) AS n_unknown, "
                "AVG(CASE WHEN exec_ret IS NOT NULL THEN exec_ret END) AS avg_exec, "
                "AVG(CASE WHEN exec_ret IS NOT NULL THEN CASE WHEN exec_ret>0 THEN 1.0 ELSE 0.0 END END) AS win_rate, "
                "MIN(run_date) AS first_run, MAX(run_date) AS last_run "
                "FROM signal_shadow_run WHERE run_date <= :d GROUP BY signal_kind, horizon "
                "ORDER BY signal_kind, horizon"
            ), {"d": as_of_c}).mappings()
            return [dict(r) for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.debug("影子账聚合失败: %s", type(exc).__name__)
        return []


# ── 有无 AI 对照（同一候选来源） ─────────────────────────────────────────────
def _json_load(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _ambush_pool(engine: Engine, day_c: str) -> list[str]:
    if not _has(engine, "signal_snapshots"):
        return []
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT DISTINCT symbol FROM signal_snapshots "
                "WHERE signal_type='ambush_candidate' AND emit_date=:d"
            ), {"d": day_c}).fetchall()
    except Exception:  # noqa: BLE001
        return []
    return sorted({str(r[0]).strip() for r in rows if str(r[0] or "").strip()})


def _ai_reports(engine: Engine, since_iso: str, as_of_iso: str) -> list[dict[str, Any]]:
    """系统盘前报告（user_id IS NULL）；同日多版本按最早完成的盘前那一版收敛。"""
    if not _has(engine, "analysis_history"):
        return []
    from src.core.premarket_ambush import parse_ambush_table
    from src.core.premarket_factor_evidence import resolve_report_evidence

    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, analysis_date, content, raw_data, user_id FROM analysis_history "
                "WHERE agent_name='premarket_outlook' AND status='success' AND user_id IS NULL "
                "AND analysis_date >= :since AND analysis_date <= :until "
                "ORDER BY analysis_date, id"
            ), {"since": date.fromisoformat(since_iso), "until": date.fromisoformat(as_of_iso)}).mappings()
            records = [dict(r) for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.debug("盘前报告读取失败: %s", type(exc).__name__)
        return []
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        day = str(rec.get("analysis_date") or "")[:10]
        if not day:
            continue
        raw = _json_load(rec.get("raw_data")) or {}
        view = resolve_report_evidence(None, SimpleNamespace(
            id=rec.get("id"), analysis_date=day, user_id=None, raw_data=raw,
        ))
        if view.get("preopen") is not True:
            continue
        codes = sorted({
            str(r.get("code") or "").strip() for r in parse_ambush_table(rec.get("content") or "")
            if len(str(r.get("code") or "").strip()) == 6
        })
        if not codes:
            continue
        by_day[day].append({
            "id": rec.get("id"), "codes": codes,
            "completed_at": view.get("report_completed_at"),
        })
    out = []
    for day, versions in sorted(by_day.items()):
        versions.sort(key=lambda v: (v.get("completed_at") or "", v.get("id") or 0))
        out.append({"day": day, "codes": versions[0]["codes"], "versions": len(versions)})
    return out


def ai_control(
    engine: Engine, as_of_c: str, *, days: int = 180, horizons: Sequence[int] = (1, 3, 5),
) -> list[dict[str, Any]]:
    """同一候选来源：AI 盘前选中 vs 同日规则埋伏池全量等权（无 AI 选择）。"""
    as_of_iso = _iso(as_of_c)
    reason = ""
    if not as_of_iso:
        return []
    since_iso = (date.fromisoformat(as_of_iso) - timedelta(days=max(30, int(days)))).isoformat()
    if not _has(engine, "analysis_history") or not _has(engine, "signal_snapshots"):
        reason = "缺少盘前报告或规则埋伏池表，无法做有无 AI 对照"
    reports = _ai_reports(engine, since_iso, as_of_iso) if not reason else []
    if not reports and not reason:
        reason = "窗口内没有时点可证的盘前 AI 报告（只认 09:30 前完成的报告）"
    paired: list[dict[str, Any]] = []
    outside_total = 0
    for rep in reports:
        day_c = rep["day"].replace("-", "")
        pool = _ambush_pool(engine, day_c)
        if not pool:
            continue
        in_pool = [c for c in rep["codes"] if c in set(pool)]
        outside_total += len(rep["codes"]) - len(in_pool)
        if not in_pool:
            continue
        paired.append({"day": rep["day"], "ai": in_pool, "pool": pool, "versions": rep["versions"]})
    if not paired:
        reason = reason or "AI 选中与同日规则池没有交集（或规则池无记录），不构造假配对"

    results: list[dict[str, Any]] = []
    until = min(date.fromisoformat(as_of_iso) + timedelta(days=20), _today_cst() + timedelta(days=1))
    symbols = {c for p in paired for c in p["ai"] + p["pool"]}
    bars_by_symbol = _load_symbol_bars(engine, symbols, paired[0]["day"] if paired else since_iso,
                                       until.isoformat()) if paired else {}
    cost = sb.round_trip_cost_bps()
    for h in horizons:
        ai_daily: dict[str, float] = {}
        pool_daily: dict[str, float] = {}
        ai_win: dict[str, float] = {}
        pool_win: dict[str, float] = {}
        slots = 0
        control_slots = 0
        for p in paired:
            ai_vals, pool_vals = [], []
            ok = True
            for code in p["ai"]:
                bars = bars_by_symbol.get(code) or []
                idx = next((i for i, b in enumerate(bars) if b["day"] == p["day"]), None)
                if idx is None:
                    ok = False
                    break
                oc = sb._day_outcome(code, bars, idx, int(h), guard=sb._guard_days(int(h)), cost_bps=cost)
                if oc.get("exec_ret") is None:
                    ok = False
                    break
                ai_vals.append(float(oc["exec_ret"]))
            if not ok:
                continue
            for code in p["pool"]:
                bars = bars_by_symbol.get(code) or []
                idx = next((i for i, b in enumerate(bars) if b["day"] == p["day"]), None)
                if idx is None:
                    ok = False
                    break
                oc = sb._day_outcome(code, bars, idx, int(h), guard=sb._guard_days(int(h)), cost_bps=cost)
                if oc.get("exec_ret") is None:
                    ok = False
                    break
                pool_vals.append(float(oc["exec_ret"]))
            if not ok or not ai_vals or not pool_vals:
                continue
            ai_daily[p["day"]] = statistics.fmean(ai_vals)
            pool_daily[p["day"]] = statistics.fmean(pool_vals)
            ai_win[p["day"]] = statistics.fmean(v > 0 for v in ai_vals)
            pool_win[p["day"]] = statistics.fmean(v > 0 for v in pool_vals)
            slots += len(ai_vals)
            control_slots += len(pool_vals)
        deltas = [ai_daily[d] - pool_daily[d] for d in sorted(ai_daily)]
        insufficient = slots < sb.MIN_SAMPLE or len(deltas) < sb.MIN_DAYS
        lo, hi = sb._cluster_bootstrap_ci(deltas, reps=1000, seed=20261215) if deltas else (None, None)
        results.append({
            "signal_kind": "ambush_candidate",
            "horizon": int(h),
            "arm": "ai_vs_pool",
            "n_days": len(deltas),
            "n_slots": slots,
            "n_control_slots": control_slots,
            "value_pct": None if insufficient else _mean(ai_daily.values()),
            "control_pct": None if insufficient else _mean(pool_daily.values()),
            "delta_pct": None if insufficient else _mean(deltas),
            "ci": [None, None] if insufficient else [lo, hi],
            "win_rate": None if insufficient else _mean(ai_win.values()),
            "control_win_rate": None if insufficient else _mean(pool_win.values()),
            "insufficient": bool(insufficient),
            "reason": (
                reason or (
                    f"可配对 {len(deltas)} 日/{slots} 个 AI 名额 < 下限 "
                    f"({sb.MIN_DAYS} 日/{sb.MIN_SAMPLE} 名额)"
                )
            ),
            "outside_pool": outside_total,
            "paired_days": len(paired),
        })
    return results


# ── 生命周期（只经发起 + 审批） ──────────────────────────────────────────────
def lifecycle_states(engine: Engine) -> list[dict[str, Any]]:
    if not _has(engine, "signal_lifecycle_state"):
        return []
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT * FROM signal_lifecycle_state ORDER BY subject_key"
        )).mappings()
        return [dict(r) for r in rows]


def ensure_states(engine: Engine, kinds: Iterable[str] | None = None) -> int:
    """登记新出现的信号为 observe（初始态不是审批授予）。"""
    if not _has(engine, "signal_lifecycle_state"):
        return 0
    wanted = sorted({str(k).strip() for k in (kinds or SEED_KINDS) if str(k or "").strip()})
    added = 0
    with engine.begin() as conn:
        existing = {r[0] for r in conn.execute(text("SELECT subject_key FROM signal_lifecycle_state"))}
        for kind in wanted:
            if kind in existing:
                continue
            conn.execute(text(
                "INSERT INTO signal_lifecycle_state (subject_key, state, updated_by, note) "
                "VALUES (:k, 'observe', :actor, :note)"
            ), {"k": kind, "actor": PARAM_ACTOR_SYSTEM,
                "note": "初始登记：既有系统信号未走治理审批，仅观察；不自动授予正式状态"})
            conn.execute(text(
                "INSERT INTO signal_lifecycle_event "
                "(subject_key, event_type, from_state, to_state, reason, actor_id, actor_role) "
                "VALUES (:k, 'seed', NULL, 'observe', :reason, :actor, 'system')"
            ), {"k": kind, "reason": "初始登记（非审批）", "actor": PARAM_ACTOR_SYSTEM})
            added += 1
            existing.add(kind)
    return added


def propose_transition(
    engine: Engine, *, subject_key: str, to_state: str, reason: str,
    evidence: dict[str, Any] | None = None, actor_id: str = "", actor_role: str = "",
) -> dict[str, Any]:
    """发起状态变更提案（不生效）；同一信号只允许一个待审批提案。"""
    if not _has(engine, "signal_lifecycle_state") or not _has(engine, "signal_lifecycle_event"):
        raise ValueError("治理表未迁移")
    key, target = str(subject_key or "").strip(), str(to_state or "").strip()
    why = str(reason or "").strip()
    if not key or not target:
        raise ValueError("信号与目标状态都必填")
    if target not in STATES:
        raise ValueError(f"未知状态: {target}")
    if len(why) < 4:
        raise ValueError("变更原因至少 4 个字")
    ensure_states(engine, [key])
    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT state FROM signal_lifecycle_state WHERE subject_key=:k"
        ), {"k": key}).first()
        current = str(row[0]) if row else "observe"
        if target not in ALLOWED_TRANSITIONS.get(current, set()):
            raise ValueError(f"不允许从 {current} 迁移到 {target}")
        pending = conn.execute(text(
            "SELECT p.id FROM signal_lifecycle_event p WHERE p.subject_key=:k "
            "AND p.event_type='propose' AND NOT EXISTS ("
            " SELECT 1 FROM signal_lifecycle_event d WHERE d.proposal_id=p.id "
            " AND d.event_type IN ('approve','reject')) ORDER BY p.id DESC LIMIT 1"
        ), {"k": key}).first()
        if pending:
            raise ValueError(f"已有待审批提案 #{pending[0]}，先处理后再发起")
        conn.execute(text(
            "INSERT INTO signal_lifecycle_event "
            "(subject_key, event_type, from_state, to_state, reason, evidence_json, actor_id, actor_role) "
            "VALUES (:k, 'propose', :frm, :to, :why, :ev, :aid, :role)"
        ), {"k": key, "frm": current, "to": target, "why": why,
            "ev": _canonical(evidence or {}), "aid": actor_id[:64], "role": actor_role[:32]})
        # 双方言下 text() 插入拿不到稳定 lastrowid（PG 返回 0）：同事务回读最新提案。
        pid = int(conn.execute(text(
            "SELECT id FROM signal_lifecycle_event WHERE subject_key=:k AND event_type='propose' "
            "ORDER BY id DESC LIMIT 1"
        ), {"k": key}).scalar() or 0)
    return {"proposal_id": pid, "subject_key": key, "from_state": current,
            "to_state": target, "status": "pending"}


def decide_proposal(
    engine: Engine, proposal_id: int, *, approve: bool, reason: str = "",
    actor_id: str = "", actor_role: str = "",
) -> dict[str, Any]:
    """审批提案；通过时在同一事务更新当前状态并追加审计事件。"""
    if not _has(engine, "signal_lifecycle_event"):
        raise ValueError("治理表未迁移")
    pid = int(proposal_id)
    why = str(reason or "").strip()
    with engine.begin() as conn:
        prop = conn.execute(text(
            "SELECT * FROM signal_lifecycle_event WHERE id=:i AND event_type='propose'"
        ), {"i": pid}).mappings().first()
        if not prop:
            raise LookupError("提案不存在")
        done = conn.execute(text(
            "SELECT event_type FROM signal_lifecycle_event WHERE proposal_id=:i "
            "AND event_type IN ('approve','reject') LIMIT 1"
        ), {"i": pid}).first()
        if done:
            raise ValueError(f"提案已处理（{done[0]}），不能重复审批")
        current = conn.execute(text(
            "SELECT state FROM signal_lifecycle_state WHERE subject_key=:k"
        ), {"k": prop["subject_key"]}).first()
        current_state = str(current[0]) if current else str(prop["from_state"] or "observe")
        if approve:
            if current_state != prop["from_state"]:
                raise ValueError(
                    f"当前状态已变为 {current_state}，与提案基线 {prop['from_state']} 不符，请重新发起"
                )
            if prop["to_state"] not in ALLOWED_TRANSITIONS.get(current_state, set()):
                raise ValueError(f"不允许从 {current_state} 迁移到 {prop['to_state']}")
            conn.execute(text(
                "UPDATE signal_lifecycle_state SET state=:s, since=CURRENT_TIMESTAMP, "
                "updated_at=CURRENT_TIMESTAMP, updated_by=:actor, note=:note WHERE subject_key=:k"
            ), {"s": prop["to_state"], "actor": actor_id[:64], "note": why[:2000],
                "k": prop["subject_key"]})
        conn.execute(text(
            "INSERT INTO signal_lifecycle_event "
            "(subject_key, event_type, from_state, to_state, proposal_id, reason, actor_id, actor_role) "
            "VALUES (:k, :etype, :frm, :to, :pid, :why, :aid, :role)"
        ), {"k": prop["subject_key"], "etype": "approve" if approve else "reject",
            "frm": prop["from_state"], "to": prop["to_state"], "pid": pid,
            "why": why, "aid": actor_id[:64], "role": actor_role[:32]})
    return {"proposal_id": pid, "subject_key": prop["subject_key"],
            "from_state": prop["from_state"], "to_state": prop["to_state"],
            "status": "approved" if approve else "rejected"}


def lifecycle_view(engine: Engine) -> dict[str, Any]:
    """当前状态 + 待审批提案 + 最近审计事件（只读）。"""
    if not _has(engine, "signal_lifecycle_event"):
        return {"states": [], "proposals": [], "events": []}
    with engine.connect() as conn:
        states = [dict(r) for r in conn.execute(text(
            "SELECT * FROM signal_lifecycle_state ORDER BY subject_key"
        )).mappings()]
        proposals = [dict(r) for r in conn.execute(text(
            "SELECT p.id AS proposal_id, p.subject_key, p.from_state, p.to_state, p.reason, "
            "p.actor_id, p.actor_role, p.created_at, "
            "CASE WHEN a.id IS NOT NULL THEN 'approved' WHEN rj.id IS NOT NULL THEN 'rejected' "
            "ELSE 'pending' END AS status, "
            "a.actor_id AS decided_by, a.created_at AS decided_at, "
            "COALESCE(rj.reason, a.reason) AS decision_reason "
            "FROM signal_lifecycle_event p "
            "LEFT JOIN signal_lifecycle_event a ON a.proposal_id=p.id AND a.event_type='approve' "
            "LEFT JOIN signal_lifecycle_event rj ON rj.proposal_id=p.id AND rj.event_type='reject' "
            "WHERE p.event_type='propose' ORDER BY p.id DESC LIMIT 50"
        )).mappings()]
        events = [dict(r) for r in conn.execute(text(
            "SELECT id, subject_key, event_type, from_state, to_state, proposal_id, reason, "
            "actor_id, actor_role, created_at FROM signal_lifecycle_event "
            "ORDER BY id DESC LIMIT 50"
        )).mappings()]
    return {"states": states, "proposals": proposals, "events": events}


# ── 汇总刷新 / 读取 ─────────────────────────────────────────────────────────
def governance_refresh(
    engine: Engine, *, days: int = 180, as_of: str | None = None,
    ingest_shadow: bool = True,
) -> dict[str, Any]:
    """一次全市场扫描：写 P2a 快照 + 冻结参数版本 + OOS/漂移/影子/AI 对照。永不抛。"""
    try:
        data = sb.compute(engine, days=days, as_of=as_of, include_daily=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("治理刷新计算失败: %s", type(exc).__name__)
        return {"ok": False, "reason": f"计算失败: {type(exc).__name__}"}
    if not data.get("available"):
        return {"ok": True, "skipped": True, "reason": data.get("reason")}
    as_of_c = str(data.get("as_of_date") or "")
    written = sb.upsert_snapshot(engine, data)
    kinds = sorted({it["signal_kind"] for it in data.get("items") or []}
                   | set((data.get("categories") or {}).keys()))
    versions: dict[str, dict[str, Any]] = {}
    for kind in kinds:
        v = freeze_param_version(engine, kind, actor=PARAM_ACTOR_SYSTEM,
                                 note="刷新时记录的当前生效参数")
        if v:
            versions[kind] = v
    ensure_states(engine, kinds)

    oos_rows = drift_rows = 0
    for item in data.get("items") or []:
        if item.get("cohort") != "verified":
            continue
        daily = item.get("daily") or []
        kind = item["signal_kind"]
        version = versions.get(kind) or {}
        frozen_on = str(version.get("frozen_at") or "")[:10] or None
        oos = rolling_oos(daily, frozen_on=frozen_on)
        if _write_metric(
            engine, as_of_date=as_of_c, metric_kind="oos", signal_kind=kind,
            horizon=item["horizon"], arm="verified", param_version_id=version.get("id"),
            window_start=(oos.get("window_start") or "").replace("-", "") or None,
            window_end=(oos.get("window_end") or "").replace("-", "") or None,
            n_days=oos["n_days"], n_slots=oos["n_slots"],
            value_pct=oos["mean"], delta_pct=oos["mean"],
            ci_low=oos["ci"][0], ci_high=oos["ci"][1],
            verdict=oos["verdict"], pit_ok=oos["pit_ok"],
            insufficient=oos["verdict"] == "insufficient",
            detail_json={"folds": oos["folds"], "reason": oos["reason"],
                         "frozen_on": frozen_on},
        ):
            oos_rows += 1
        dr = drift_of(daily)
        if _write_metric(
            engine, as_of_date=as_of_c, metric_kind="drift", signal_kind=kind,
            horizon=item["horizon"], arm="verified", param_version_id=version.get("id"),
            window_start=_compact_or_none((dr.get("window_prior") or [None])[0]),
            window_end=_compact_or_none((dr.get("window_recent") or [None])[-1]),
            n_days=dr["n_days"], n_slots=dr["recent_slots"],
            value_pct=dr["recent_mean"], control_pct=dr["prior_mean"],
            delta_pct=dr["delta"], ci_low=dr["ci"][0], ci_high=dr["ci"][1],
            verdict=dr["verdict"], insufficient=dr["verdict"] in ("insufficient", "unknown"),
            detail_json={"reason": dr["reason"], "prior_days": dr["prior_days"],
                         "recent_days": dr["recent_days"],
                         "window_recent": dr.get("window_recent"),
                         "window_prior": dr.get("window_prior"),
                         "recent_slots": dr["recent_slots"], "prior_slots": dr["prior_slots"]},
        ):
            drift_rows += 1

    ai_rows = 0
    for row in ai_control(engine, as_of_c, days=days):
        if _write_metric(
            engine, as_of_date=as_of_c, metric_kind="ai_control",
            signal_kind=row["signal_kind"], horizon=row["horizon"], arm=row["arm"],
            n_days=row["n_days"], n_slots=row["n_slots"], n_control_slots=row["n_control_slots"],
            value_pct=row["value_pct"], control_pct=row["control_pct"],
            delta_pct=row["delta_pct"], ci_low=row["ci"][0], ci_high=row["ci"][1],
            win_rate=row["win_rate"], control_win_rate=row["control_win_rate"],
            verdict="insufficient" if row["insufficient"] else "available",
            insufficient=row["insufficient"],
            detail_json={"reason": row["reason"], "outside_pool": row["outside_pool"],
                         "paired_days": row["paired_days"]},
        ):
            ai_rows += 1
    if not ai_rows and not _has(engine, "signal_governance_metric"):
        pass

    shadow_ingested = shadow_evaluated = 0
    if ingest_shadow:
        try:
            today_c = str(_today_cst()).replace("-", "")
            ingest = shadow_ingest(engine, as_of_c, versions) if as_of_c == today_c else \
                {"ingested": 0, "excluded_cohort": 0, "no_version": 0, "skipped": 1}
            shadow_ingested = int(ingest.get("ingested") or 0)
            ev = shadow_evaluate(engine, as_of_c)
            shadow_evaluated = int(ev.get("evaluated") or 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("影子运行失败: %s", type(exc).__name__)
    shadow_rows_written = 0
    for row in shadow_rows(engine, as_of_c):
        n_eval = int(row.get("n_eval") or 0)
        insufficient = n_eval < sb.MIN_SAMPLE
        if _write_metric(
            engine, as_of_date=as_of_c, metric_kind="shadow",
            signal_kind=row["signal_kind"], horizon=int(row["horizon"]), arm="forward",
            window_start=row.get("first_run"), window_end=row.get("last_run"),
            n_days=0, n_slots=n_eval,
            n_control_slots=int(row.get("n_pending") or 0) + int(row.get("n_unknown") or 0),
            value_pct=None if insufficient else row.get("avg_exec"),
            win_rate=None if insufficient else row.get("win_rate"),
            verdict="insufficient" if insufficient else "forward",
            insufficient=insufficient,
            detail_json={"n_rows": int(row.get("n_rows") or 0),
                         "pending": int(row.get("n_pending") or 0),
                         "unknown": int(row.get("n_unknown") or 0),
                         "reason": "前向影子样本不足，不给结论" if insufficient else ""},
        ):
            shadow_rows_written += 1
    return {
        "ok": written > 0 or oos_rows > 0,
        "as_of_date": as_of_c,
        "baseline_rows": written,
        "param_versions": {k: v.get("version") for k, v in versions.items()},
        "oos_rows": oos_rows,
        "drift_rows": drift_rows,
        "ai_rows": ai_rows,
        "shadow_ingested": shadow_ingested,
        "shadow_evaluated": shadow_evaluated,
        "shadow_rows": shadow_rows_written,
        "note": "治理刷新只追加观测；不自动修改状态或生产权重。",
    }


def load_governance(engine: Engine, *, as_of: str | None = None) -> dict[str, Any]:
    """页面载荷：最近一版参数/样本外/漂移/AI 对照/影子 + 生命周期。"""
    if not _has(engine, "signal_governance_metric") and not _has(engine, "signal_param_version"):
        return {"available": False, "reason": "治理表未迁移（需 264+）", "params": [],
                "oos": [], "drift": [], "ai_control": [], "shadow": [],
                "lifecycle": {"states": [], "proposals": [], "events": []}, "note": ""}
    as_of_c = norm_day_compact(as_of) if as_of else None
    if as_of_c and as_of_c > str(_today_cst()).replace("-", ""):
        return {"available": False, "reason": "as_of 晚于上海今天", "params": [],
                "oos": [], "drift": [], "ai_control": [], "shadow": [],
                "lifecycle": {"states": [], "proposals": [], "events": []}, "note": ""}

    params = [dict(r) for r in current_versions(engine).values()]
    params.sort(key=lambda r: str(r.get("signal_kind") or ""))
    metric: dict[str, list[dict[str, Any]]] = {"oos": [], "drift": [], "ai_control": [], "shadow": []}
    latest = ""
    if _has(engine, "signal_governance_metric"):
        with engine.connect() as conn:
            for kind in metric:
                day = as_of_c or conn.execute(text(
                    "SELECT MAX(as_of_date) FROM signal_governance_metric WHERE metric_kind=:m"
                ), {"m": kind}).scalar()
                if not day:
                    continue
                latest = max(latest, str(day))
                rows = conn.execute(text(
                    "SELECT * FROM signal_governance_metric WHERE metric_kind=:m AND as_of_date=:d "
                    "ORDER BY signal_kind, horizon, arm"
                ), {"m": kind, "d": str(day)}).mappings()
                for r in rows:
                    m = dict(r)
                    m["detail"] = _json_load(m.pop("detail_json", None)) or {}
                    m["ci"] = [m.get("ci_low"), m.get("ci_high")]
                    metric[kind].append(m)
    life = lifecycle_view(engine)
    return {
        "available": bool(params or any(metric.values()) or life["states"]),
        "reason": None,
        "as_of_date": latest or None,
        "params": params,
        "oos": metric["oos"],
        "drift": metric["drift"],
        "ai_control": metric["ai_control"],
        "shadow": metric["shadow"],
        "lifecycle": life,
        "state_labels": STATE_LABELS,
        "note": (
            "参数版本只追加不覆盖；样本外只有参数版本在测试窗前冻结才算真前向（pit_ok）。"
            "影子运行与漂移只用于观察，系统不会自动改状态或生产权重。"
            "生命周期变更须由有权限的账号发起并经审批；无样本一律不给结论。"
        ),
    }
