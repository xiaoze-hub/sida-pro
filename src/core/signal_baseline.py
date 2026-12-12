# -*- coding: utf-8 -*-
"""同池量化对照（P2a, 2026-12-12）: 给现有每个信号算「同日 · 同池 · 同额 · 同期」基准增量。

## 为什么
`decision_log` 已有 T+1/3/5 命中率（`decision_log.stats` / `signal_quality`），但那是**裸胜率**：
牛市中「任何信号」都赚钱、熊市中「任何信号」都亏钱 —— 不减去同日同池的无条件收益，
就无法判断信号本身有没有 α（把大盘 β 当成信号贡献，是量化对照里最常见的自欺）。

本模块只做一件事：**同一天、同一个可成交池、等权（同额）、同一个持有期**上，
把「信号组」和「当日全池」逐日配对，给出

    Δ = 信号日均值 − 同日同池基准日均值

并按**交易日聚类**（不是按样本条数做独立同分布假设）给 95% 置信区间；同时给出最大不利波动、
成本滑点、涨跌停/T+1 不可成交与未知样本计数。**不做预测、不给买卖建议。**

## 口径（与既有账本对齐，不另造一套）

1. **样本来源**：`decision_log`（信号账本）。价格锚点 = 信号日收盘（账本口径）。
2. **同日**：基准只取信号所在的那一个交易日；不做「最近 N 日」跨期替代。
3. **同池**：`klines` 中 `market='CN' + period='1d' + adjust='qfq'` 的 A 股日线，
   与信号侧用同一套过滤（缺第 n 根 K 线、跨度护栏、涨跌停不可成交都同规则剔除）。
4. **同额（等权）**：每个标的 1 份名义金额；**每个交易日 1 票**（先算当日组均值，再对日取均值），
   所以某天信号多不会把结论压成那一天的结论。
5. **同期**：同一持有期 n（1/3/5 个**可用** K 线，不是自然日），信号与基准同日同 n。
6. **两种收益口径，分开报，不混算**：
   - `gross`：信号日收盘 → 第 n 根 K 线收盘（与既有账本 `ret_tn` 同口径，便于对账）；
   - `exec`（可执行）：**次日开盘**买入 → 卖出，扣成本，剔除涨跌停不可成交 ——
     这才是「看完收盘信号、第二天才下得去手」的真实口径。卖出根 = `max(n, 2)`：
     n≥2 时与 gross 同一退出根；**n=1 时强制顺延到买入次一交易日收盘**（A 股 T+1
     当日买入不能当日卖出）。因此 n=1 的 exec 与 gross 不是同一根，比较时只能各自对基准。
7. **成本**：默认单边滑点 5bp + 单边佣金 2.5bp + 卖出印花税 5bp ⇒ 往返 20bp（可配）。
   过户费（0.001%）量级过小未计；口径写在返回值里，不藏。
8. **涨跌停/T+1**：次日一根 `open==high==low` 且开盘即涨停 ⇒ 买不进（`untradable_entry`）；
   卖出根 `open==high==low` 且开盘即跌停 ⇒ 卖不出（`untradable_exit`）。A 股 T+1 由
   卖出根 `max(n, 2)` 强制保证（代码另校验 `卖出日 > 买入日`，不满足记 exec 未知）。
9. **不可成交/未知分开计**：缺第 n 根 K 线、或日历跨度超护栏 ⇒ `unknown`（不进任何均值，
   绝不当 0）；涨跌停 ⇒ `untradable_*`（只从 `exec` 口径剔除，`gross` 保留并标注）。
10. **严格可见性 + 历史未验证隔离**（三档 cohort，永不混算）：
    - `verified`：`decision_hypothesis` 有**首次可见时间**且不晚于信号日 ⇒ 可信主结论；
    - `recorded_same_day`：无首次可见证据，但账本 `created_at` 与信号日同天 ⇒「同日留痕，
      可见时刻未证」，**隔离展示**，不并入主结论；
    - `unverified`：其余（含归属不可证的历史行）⇒ 隔离，不并入任何结论。
11. **样本不足不给数字**：信号行 `< MIN_SAMPLE` 或配对交易日 `< MIN_DAYS` ⇒ 指标一律 None，
    只报样本量与原因。

## 不确定性：按交易日聚类
同一交易日的几十只票共享同一波大盘/题材冲击，按「样本条数」算标准误会把 n 虚高几十倍。
这里对**交易日**做 bootstrap（有放回重采样交易日，默认 1000 次，种子由
(kind, cohort, horizon, as_of) 稳定派生），取 2.5%/97.5% 分位作为 95% 区间。
交易日数不足 → 不给区间。

## 环境分层
- `regime:<情绪周期>`：账本 `regime` 列（冰点/修复/发酵/高潮/退潮/unknown），逐层重算配对增量；
- `env:<大盘环境>`：`index_daily` 上证 20 日均线位置 + 斜率 ⇒ up/down/range/unknown，
  缺指数或历史不足 ⇒ unknown（不猜）。

## 落库
`compute()` 纯计算；`refresh()` 幂等写入 `signal_baseline_snapshot`（迁移 262）；
调度在既有决策回填链之后（18:50），API 只读快照。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")

#: 绝对样本下限（信号行）。低于它一律不给数字（与账本 MIN_SAMPLE 同源纪律）。
MIN_SAMPLE = 30
#: 配对交易日下限。少于这么多天，聚类区间没有意义，不给区间/不给结论。
MIN_DAYS = 20
#: bootstrap 重采样次数（交易日聚类）。
BOOTSTRAP_REPS = 1000
#: 成本缺省（基点 = 0.01%）：单边滑点 5bp、单边佣金 2.5bp、卖出印花税 5bp。
DEFAULT_SLIPPAGE_BPS = 5.0
DEFAULT_COMMISSION_BPS = 2.5
DEFAULT_STAMP_DUTY_BPS = 5.0
#: 口径标识（落库追溯用）。
ALGORITHM = "signal_baseline/v1"
BASELINE_MODE = "same_day_same_pool_equal_weight"

#: 信号分类（机器名 → (分类 key, 中文名)）。未登记的信号按关键词归族，仍认不出 → 未分类。
SIGNAL_CATEGORY: dict[str, tuple[str, str]] = {
    "gs_cross": ("trend", "趋势/技术交叉"),
    "resonance3": ("resonance", "多指标共振"),
    "demon_pool": ("dark_flow", "暗盘资金池"),
    "bdqk_confirm": ("mnemonic", "内外盘口诀·确认"),
    "bdqk_suppress": ("mnemonic", "内外盘口诀·压制"),
}
CATEGORY_RULES: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("resonance",), ("resonance", "多指标共振")),
    (("gs_", "macd", "trend"), ("trend", "趋势/技术交叉")),
    (("demon", "dark"), ("dark_flow", "暗盘资金池")),
    (("bdqk", "mnemonic"), ("mnemonic", "内外盘口诀")),
    (("auction",), ("auction", "集合竞价")),
    (("limit", "seal", "board"), ("limit_up", "涨停/封板")),
    (("ambush", "entry"), ("ambush", "潜伏候选")),
    (("lhb",), ("lhb", "龙虎榜")),
)
UNCATEGORIZED = ("other", "未分类")

#: cohort（可见性档）→ 中文名（顺序 = 展示顺序，主结论在前）。
COHORTS: tuple[tuple[str, str], ...] = (
    ("verified", "严格可见（首次证据已证）"),
    ("recorded_same_day", "同日留痕（可见时刻未证）"),
    ("unverified", "历史未验证（隔离，不并入结论）"),
)
COHORT_LABELS = dict(COHORTS)
COHORT_ORDER = {c: i for i, (c, _) in enumerate(COHORTS)}


# ── 小工具 ──────────────────────────────────────────────────────────────────
def categorize(signal_kind: str) -> tuple[str, str]:
    """信号机器名 → (分类 key, 中文名)。认不出不硬编造，归「未分类」。"""
    kind = str(signal_kind or "").strip()
    hit = SIGNAL_CATEGORY.get(kind)
    if hit:
        return hit
    low = kind.lower()
    for keys, cat in CATEGORY_RULES:
        if any(k in low for k in keys):
            return cat
    return UNCATEGORIZED


def _today_cst() -> str:
    return datetime.now(_CST).date().isoformat()


def _compact(day: Any) -> str:
    """2026-12-11 / 20261211 / datetime → 20261211。无法识别 → ''。"""
    if day is None:
        return ""
    s = str(day).strip()
    if len(s) >= 10 and s[4] in "-/":
        s = s[:10].replace("-", "").replace("/", "")
    else:
        s = s.replace("-", "").replace("/", "")
    s = s[:8]
    return s if (len(s) == 8 and s.isdigit()) else ""


def _iso(compact: Any) -> str | None:
    c = _compact(compact)
    return f"{c[:4]}-{c[4:6]}-{c[6:]}" if c else None


def _guard_days(horizon: int) -> int:
    """第 n 根 K 线的自然日跨度护栏（近似停牌剔除）。

    n=1 ⇒ 10 天（覆盖春节/国庆长假）；n=3 ⇒ 16；n=5 ⇒ 22。
    超过即认定「第 n 根不是正常 T+n」，记 `stale`，不进任何均值。
    """
    return int(horizon) * 3 + 7


@lru_cache(maxsize=2048)
def _next_session(day: str) -> str | None:
    from src.core.trading_calendar import TradingCalendarError, is_trading_day, next_trading_day

    try:
        if not is_trading_day(day):
            return None
        nxt = next_trading_day(day)
        return nxt.isoformat() if nxt.year <= 2027 else None  # 2028 仍是预估日历
    except TradingCalendarError:
        return None


def round_trip_cost_bps(
    *,
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
    commission_bps: float = DEFAULT_COMMISSION_BPS,
    stamp_duty_bps: float = DEFAULT_STAMP_DUTY_BPS,
) -> float:
    """往返成本（bp）：买+卖两次滑点与佣金，卖出一次印花税。"""
    return round(2.0 * float(slippage_bps) + 2.0 * float(commission_bps) + float(stamp_duty_bps), 4)


def _cluster_bootstrap_ci(
    values: Sequence[float], *, reps: int = BOOTSTRAP_REPS, seed: int = 20261212
) -> tuple[float | None, float | None]:
    """交易日聚类 bootstrap 的 95% 区间（均值）。样本 <2 → (None, None)。"""
    vals = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    n = len(vals)
    if n < 2 or reps <= 0:
        return None, None
    rnd = random.Random(int(seed))
    means = [statistics.fmean(rnd.choices(vals, k=n)) for _ in range(int(reps))]
    means.sort()
    lo_idx = max(0, int(round(0.025 * (len(means) - 1))))
    hi_idx = min(len(means) - 1, int(round(0.975 * (len(means) - 1))))
    return round(means[lo_idx], 4), round(means[hi_idx], 4)


def _seed(*parts: Any) -> int:
    raw = "|".join(str(p) for p in parts).encode("utf-8")
    return int(hashlib.sha256(raw).hexdigest()[:12], 16)


def _mean(vals: Iterable[float | None]) -> float | None:
    xs = [float(v) for v in vals if v is not None]
    return round(statistics.fmean(xs), 6) if xs else None


def _rate(vals: Iterable[float | None]) -> float | None:
    xs = [float(v) for v in vals if v is not None]
    return round(sum(1 for v in xs if v > 0) / len(xs), 6) if xs else None


# ── 数据读取 ────────────────────────────────────────────────────────────────
def _load_signals(
    engine: Engine, since_c: str, until_c: str, kinds: Iterable[str] | None = None
) -> tuple[list[dict[str, Any]], int]:
    """读信号行（账本最新态 + 列存在性兼容）。返回 (行, 无法识别信号日的行数)。"""
    from src.core.decision_log import _has_outcome_state_column, _has_regime_column

    has_state = _has_outcome_state_column(engine)
    has_regime = _has_regime_column(engine)
    cols = [
        "id", "signal_kind", "symbol", "trade_date", "price_at_signal", "context_json", "source",
        "ret_t1", "ret_t3", "ret_t5", "hit_t1", "hit_t3", "hit_t5", "created_at",
    ]
    cols.append("outcome_state" if has_state else "NULL AS outcome_state")
    cols.append("regime" if has_regime else "NULL AS regime")
    sql = (
        f"SELECT {', '.join(cols)} FROM decision_log "
        "WHERE replace(trade_date, '-', '') >= :since "
        "AND replace(trade_date, '-', '') <= :until"
    )
    params: dict[str, Any] = {"since": since_c, "until": until_c}
    if kinds:
        ks = [str(k) for k in kinds if str(k or "").strip()]
        if ks:
            placeholders = ", ".join(f":k{i}" for i in range(len(ks)))
            sql += f" AND signal_kind IN ({placeholders})"
            params.update({f"k{i}": k for i, k in enumerate(ks)})
    with engine.connect() as conn:
        rows = conn.execute(text(sql), params).fetchall()
    out: list[dict[str, Any]] = []
    bad_day = 0
    for r in rows:
        m = dict(r._mapping)
        day_c = _compact(m.get("trade_date"))
        if not day_c:
            bad_day += 1  # 无法识别信号日 → 无法配对（显式计数，不猜）
            continue
        out.append(
            {
                "id": m.get("id"),
                "signal_kind": str(m.get("signal_kind") or ""),
                "symbol": str(m.get("symbol") or "").strip(),
                "day_c": day_c,
                "day_iso": _iso(day_c),
                "regime": (str(m.get("regime")).strip() if m.get("regime") else "unknown"),
                "created_at": m.get("created_at"),
                "source": m.get("source"),
                "context_json": m.get("context_json"),
                "price": m.get("price_at_signal"),
                # 账本已判定「停牌跨期」的行：与 stats() 同口径剔除，不混进均值
                "outcome_state": str(m.get("outcome_state") or ""),
            }
        )
    return out, bad_day


def _instant(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp.astimezone(_CST) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


# 只有接通真实生产者、且能校验数据日期的定义才允许升级。
_PRODUCERS = {"resonance3": ("resonance_scan", "resonance_scan.v1")}


def _load_first_seen(engine: Engine, since_c: str, until_c: str) -> dict[int, dict[str, Any]]:
    """只读系统信号的不可变首条定义；修订后的最新态不能借用首版时刻。"""
    from sqlalchemy import inspect

    if not inspect(engine).has_table("decision_evidence_event"):
        return {}
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT h.decision_log_id, h.signal_kind, h.symbol, h.trade_date,
                   e.source, e.algorithm, e.run_id, e.pool_version, e.visible_at,
                   e.snapshot_json, e.snapshot_hash, e.hypothesis_key
            FROM decision_hypothesis h JOIN decision_evidence_event e ON e.hypothesis_id=h.id
            WHERE h.scope='system' AND e.scope='system' AND h.origin='signal'
              AND e.seq=1 AND e.event_type='first_seen' AND e.actor='pipeline:record_signal'
              AND h.hypothesis_key=e.hypothesis_key AND e.as_of=h.trade_date
              AND h.first_seen_state='exact' AND e.visible_state='exact'
              AND h.first_seen_at=e.visible_at AND e.binding_state='complete'
              AND h.run_id=e.run_id AND h.algorithm=e.algorithm AND h.pool_version=e.pool_version
              AND h.trade_date BETWEEN :start AND :end AND h.decision_log_id IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM decision_evidence_event v
                              WHERE v.hypothesis_id=h.id AND v.event_type='revised')
        """), {"start": since_c, "end": until_c}).mappings()
        return {row["decision_log_id"]: dict(row) for row in rows}


def _matches_first(sig: dict[str, Any], ev: dict[str, Any]) -> bool:
    kind, symbol, day = sig["signal_kind"], sig["symbol"], sig["day_c"]
    seen = _instant(ev["visible_at"])
    if not seen or seen.date().isoformat() != sig["day_iso"] or seen > datetime.now(_CST):
        return False
    try:
        snap = json.loads(ev["snapshot_json"])
        ctx = json.loads(sig["context_json"])
    except (TypeError, ValueError):
        return False
    return (
        (kind, symbol, day) == (ev["signal_kind"], ev["symbol"], ev["trade_date"])
        and ev["hypothesis_key"] == f"{kind}|{symbol}|{day}"
        and _PRODUCERS.get(kind) == (ev["source"], ev["algorithm"])
        and sig["source"] == ev["source"] and bool(str(ev["run_id"] or "").strip())
        and len(ev["pool_version"] or "") == 64
        and hashlib.sha256(ev["snapshot_json"].encode()).hexdigest() == ev["snapshot_hash"]
        and isinstance(ctx, dict) and ctx.get("scan_complete") is True
        and str(ctx.get("bar_date")) in (day, sig["day_iso"])
        and isinstance(snap, dict) and snap.get("context") == ctx
        and snap.get("price_at_signal") == sig["price"]
        and (snap.get("regime") or "unknown") == sig["regime"]
        and all(snap.get(k) == ev[k] for k in ("signal_kind", "symbol", "trade_date", "source"))
    )


def _cohort_of(sig: dict[str, Any], first_seen: dict[int, dict[str, Any]]) -> str:
    ev = first_seen.get(sig["id"])
    if ev and _matches_first(sig, ev):
        return "verified"
    created = sig.get("created_at")
    if created is not None:
        created_day = _compact(str(created)[:10])
        if created_day and created_day == sig["day_c"]:
            return "recorded_same_day"
    return "unverified"


def _load_market_env(engine: Engine, since_iso: str, until_iso: str) -> dict[str, str]:
    """上证（`index_daily` code=000001）20 日均线位置 + 斜率 → up/down/range/unknown。

    读不到/历史不足 → 该日 `unknown`（不猜）。缺失日不补。
    """
    # 多取 40 个自然日: 均线需要前置样本, 否则窗口开头的日子会永远算不出环境（假 unknown）。
    lead = (date.fromisoformat(since_iso) - timedelta(days=40)).isoformat()
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT trade_date, close FROM index_daily "
                    "WHERE code = '000001' AND market = 'CN' AND trade_date >= :since "
                    "AND trade_date <= :until ORDER BY trade_date ASC"
                ),
                {"since": lead, "until": until_iso},
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("大盘环境不可用(index_daily): %r", exc)
        return {}
    series = [(_compact(d), float(c)) for d, c in rows if c]
    # 键统一用 ISO 日期：信号侧 day 是 ISO（YYYY-MM-DD），账本 compact 日期不能直接查
    out: dict[str, str] = {}
    for i, (day, close) in enumerate(series):
        iso = _iso(day)
        if not iso:
            continue
        if i < 24:
            out[iso] = "unknown"
            continue
        ma20 = statistics.fmean([c for _, c in series[i - 19 : i + 1]])
        ma20_prev = statistics.fmean([c for _, c in series[i - 24 : i - 4]])
        if close > ma20 and ma20 > ma20_prev:
            out[iso] = "up"
        elif close < ma20 and ma20 < ma20_prev:
            out[iso] = "down"
        else:
            out[iso] = "range"
    return out


def _iter_symbol_bars(engine: Engine, since_iso: str, until_iso: str) -> Iterable[tuple[str, list[dict[str, Any]]]]:
    """按上海交易日读 TQ 前复权；区间左闭右开，重复、坏柱整日作废。"""
    sql = text(
        "SELECT symbol, ts, open, high, low, close, quality_flag, volume FROM klines "
        "WHERE period='1d' AND adjust='qfq' AND market='CN' AND source='tq' "
        "AND ts >= :since AND ts < :until ORDER BY symbol, ts"
    )
    # PG 用带偏移量的分区边界，SQLite 文本时间可能为无偏移的本地午夜；多读一天后精确裁掉。
    start = date.fromisoformat(since_iso) - timedelta(days=1)
    bounds = {"since": f"{start} 00:00:00+08:00", "until": f"{until_iso} 00:00:00+08:00"}
    with engine.connect().execution_options(stream_results=True) as conn:
        cur: str | None = None
        daily: dict[str, dict[str, Any] | None] = {}
        for symbol, ts, o, h, low, c, quality, volume in conn.execute(sql, bounds):
            if symbol != cur:
                if cur:
                    yield cur, [daily[d] for d in sorted(daily) if daily[d] is not None]
                cur, daily = symbol, {}
            try:
                stamp = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
                day = (stamp.astimezone(_CST) if stamp.tzinfo else stamp).date()
            except (ValueError, OverflowError):
                continue
            key = day.isoformat()
            if not since_iso <= key < until_iso:
                continue
            if key in daily or quality != 1:
                daily[key] = None
                continue
            daily[key] = None
            try:
                op, hi, lo, close, vol = map(float, (o, h, low, c, volume))
            except (TypeError, ValueError, OverflowError):
                continue
            if not (0 < lo <= min(op, close) <= max(op, close) <= hi
                    and math.isfinite(hi) and math.isfinite(vol) and vol > 0
                    and math.isfinite(op) and math.isfinite(close)):
                continue
            daily[key] = {"day": key, "ord": day.toordinal(), "open": op, "high": hi,
                          "low": lo, "close": close}
        if cur:
            yield cur, [daily[d] for d in sorted(daily) if daily[d] is not None]


def _unknown_outcome(reason: str) -> dict[str, Any]:
    """显式「不可算」样本：收益全 None，只带原因（绝不填 0、绝不静默丢行）。"""
    return {
        "gross_ret": None,
        "exec_ret": None,
        "mae": None,
        "unknown": True,
        "unknown_reason": reason,
        "exec_unknown_reason": reason,
        "untradable_entry": False,
        "untradable_exit": False,
    }


def _day_outcome(
    symbol: str,
    bars: Sequence[dict[str, Any]],
    idx: int,
    horizon: int,
    *,
    guard: int,
    cost_bps: float,
) -> dict[str, Any]:
    """第 idx 根（= 信号日）→ 该 horizon 的收益 / 最大不利波动 / 可成交性。

    `gross` 用信号日收盘作买入价（账本口径），第 n 根收盘卖出；
    `exec` 用次日开盘买入，卖出根 = `max(n, 2)` —— **A 股 T+1 当日买入不能当日卖出**，
    所以 n=1 的可执行口径自然顺延到买入次一交易日收盘（n≥2 与 gross 同一退出根）。
    缺所需根 / 日历跨度超护栏 ⇒ `unknown=True`，收益全为 None（绝不当 0）。
    """
    anchor = bars[idx]
    out: dict[str, Any] = {
        "gross_ret": None,
        "exec_ret": None,
        "mae": None,
        "unknown": True,
        "unknown_reason": "no_exit_bar",
        "exec_unknown_reason": None,
        "untradable_entry": False,
        "untradable_exit": False,
    }
    n = int(horizon)
    gross_idx = idx + n
    if gross_idx >= len(bars):
        return out
    if any(_next_session(bars[j]["day"]) != bars[j+1]["day"] for j in range(idx, gross_idx)):
        return _unknown_outcome("missing_session")
    if int(bars[gross_idx]["ord"]) - int(anchor["ord"]) > guard:
        out["unknown_reason"] = "span_guard"
        return out
    if anchor["close"] <= 0 or bars[gross_idx]["close"] <= 0:
        out["unknown_reason"] = "bad_price"
        return out
    out["unknown"] = False
    out["unknown_reason"] = None
    out["gross_ret"] = round(
        (bars[gross_idx]["close"] - anchor["close"]) / anchor["close"] * 100.0, 6
    )

    # 可执行口径：次日开盘买入；卖出根 max(n, 2) 保证卖出日严格晚于买入日（T+1）
    entry = bars[idx + 1]
    exit_idx = idx + max(n, 2)
    if exit_idx >= len(bars):
        out["exec_unknown_reason"] = "no_exit_bar_t1"
        return out
    exit_bar = bars[exit_idx]
    exit_prev = bars[exit_idx - 1]
    if _next_session(exit_prev["day"]) != exit_bar["day"]:
        out["exec_unknown_reason"] = "missing_session"
        return out
    if entry["open"] <= 0 or exit_bar["close"] <= 0:
        out["exec_unknown_reason"] = "bad_price"
        return out
    if int(exit_bar["ord"]) - int(entry["ord"]) < 1:
        out["exec_unknown_reason"] = "same_day_exit_t1"  # 防御: 绝不允许 T+0 卖出
        return out
    if int(exit_bar["ord"]) - int(anchor["ord"]) > _guard_days(max(n, 2)):
        out["exec_unknown_reason"] = "span_guard"
        return out
    # 只凭前复权 OHLC 不能还原当日 ST、除权及交易所限价。一字逆向按模拟规则拒绝，
    # 不是断言交易所封板。开盘等于最高/收盘等于最低也无法排除限价排队，标未知。
    if entry["open"] == entry["high"] or exit_bar["close"] == exit_bar["low"]:
        out["untradable_entry"] = entry["high"] == entry["low"] and entry["open"] > anchor["close"]
        out["untradable_exit"] = (not out["untradable_entry"] and exit_bar["high"] == exit_bar["low"]
                                  and exit_bar["close"] < exit_prev["close"])
        out["exec_unknown_reason"] = "historical_limit_unknown"
        return out
    lows = [b["low"] for b in bars[idx + 1 : exit_idx + 1] if b["low"] > 0]
    if lows:
        out["mae"] = round((min(lows) - entry["open"]) / entry["open"] * 100.0, 6)
    raw_exec = (exit_bar["close"] - entry["open"]) / entry["open"] * 100.0
    out["exec_ret"] = round(raw_exec - float(cost_bps) / 100.0, 6)
    return out


# ── 聚合 ────────────────────────────────────────────────────────────────────
def _pair(deltas: Sequence[float], *, seed: int, reps: int) -> dict[str, Any]:
    """日配对差 → 均值 + 交易日聚类 95% 区间。"""
    if not deltas:
        return {"n_days": 0, "mean": None, "median": None, "positive_days": 0,
                "ci_low": None, "ci_high": None}
    lo, hi = _cluster_bootstrap_ci(deltas, reps=reps, seed=seed)
    return {
        "n_days": len(deltas),
        "mean": round(statistics.fmean(deltas), 4),
        "median": round(statistics.median(deltas), 4),
        "positive_days": sum(1 for d in deltas if d > 0),
        "ci_low": lo,
        "ci_high": hi,
    }


def _excess(
    sig_daily: dict[str, dict[str, Any]],
    pool_daily: dict[str, dict[str, Any]],
    *,
    field: str,
    seed: int,
    reps: int,
) -> dict[str, Any]:
    """同日配对：只保留两侧同日都有值的交易日（缺一天就两边都不计入）。"""
    deltas: list[float] = []
    for day, sv in sig_daily.items():
        if sv.get(field) is None:
            continue
        pv = (pool_daily.get(day) or {}).get(field)
        if pv is None:
            continue
        deltas.append(float(sv[field]) - float(pv))
    return _pair(deltas, seed=seed, reps=reps)


def compute(
    engine: Engine,
    *,
    days: int = 180,
    horizons: Sequence[int] = (1, 3, 5),
    as_of: str | None = None,
    min_sample: int = MIN_SAMPLE,
    min_days: int = MIN_DAYS,
    bootstrap_reps: int = BOOTSTRAP_REPS,
    cost_bps: float | None = None,
    kinds: Iterable[str] | None = None,
) -> dict[str, Any]:
    """计算同池基准增量（只读 + 纯算）。"""
    as_of_c = _compact(as_of) or _compact(_today_cst())
    until_iso = _iso(as_of_c)
    if not until_iso:
        return {"available": False, "reason": "无法确定 as_of 日期", "items": []}
    days = max(7, int(days))
    since_iso = (date.fromisoformat(until_iso) - timedelta(days=days)).isoformat()
    since_c = since_iso.replace("-", "")
    cost = round_trip_cost_bps() if cost_bps is None else float(cost_bps)
    horizon_list = sorted({int(h) for h in horizons if int(h) in (1, 3, 5)}) or [1]

    sig_rows, bad_day = _load_signals(engine, since_c, as_of_c, kinds)
    if not sig_rows:
        return {
            "available": False,
            "reason": f"窗口 {since_iso}~{until_iso} 内无信号样本",
            "as_of_date": as_of_c,
            "items": [],
        }
    first_seen = _load_first_seen(engine, since_c, as_of_c)
    by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in sig_rows:
        r["cohort"] = _cohort_of(r, first_seen)
        by_symbol[r["symbol"]].append(r)

    # 池侧累计: 分口径的 day → [n, wins, sum]（同一天全市场数百到数千只票）
    pool_gross: dict[int, dict[str, list[float]]] = {
        h: defaultdict(lambda: [0.0, 0.0, 0.0]) for h in horizon_list
    }
    pool_exec: dict[int, dict[str, list[float]]] = {
        h: defaultdict(lambda: [0.0, 0.0, 0.0]) for h in horizon_list
    }
    # MAE 也按日累计（否则基准侧是一条常数, 配对的 MAE 增量没有意义）
    pool_mae: dict[int, dict[str, list[float]]] = {h: defaultdict(lambda: [0.0, 0.0]) for h in horizon_list}
    pool_counts: dict[int, dict[str, int]] = {
        h: {"untradable_entry": 0, "untradable_exit": 0, "unknown": 0, "stale": 0} for h in horizon_list
    }
    # 信号侧: (cohort, kind, h) → day → [outcome dict]
    sig_acc: dict[tuple[str, str, int], dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    universe: set[str] = set()

    end = date.fromisoformat(until_iso)
    now = datetime.now(_CST)
    if end < now.date() or (end == now.date() and now.hour >= 15):
        end += timedelta(days=1)
    for symbol, bars in _iter_symbol_bars(engine, since_iso, end.isoformat()):
        universe.add(symbol)
        for h in horizon_list:
            guard = _guard_days(h)
            # 需要第 max(h,2) 根才够 exec 口径（T+1 卖出根紧一格），少一根就两边都不算
            for i in range(len(bars) - max(h, 2)):
                oc = _day_outcome(symbol, bars, i, h, guard=guard, cost_bps=cost)
                day = bars[i]["day"]
                if oc["unknown"]:
                    key = "stale" if oc["unknown_reason"] == "span_guard" else "unknown"
                    pool_counts[h][key] += 1
                    continue
                if oc["gross_ret"] is not None:
                    g = pool_gross[h][day]
                    g[0] += 1
                    g[1] += 1 if oc["gross_ret"] > 0 else 0
                    g[2] += oc["gross_ret"]
                if oc["untradable_entry"]:
                    pool_counts[h]["untradable_entry"] += 1
                if oc["untradable_exit"]:
                    pool_counts[h]["untradable_exit"] += 1
                if oc["untradable_entry"] or oc["untradable_exit"] or oc["exec_ret"] is None:
                    continue
                e = pool_exec[h][day]
                e[0] += 1
                e[1] += 1 if oc["exec_ret"] > 0 else 0
                e[2] += oc["exec_ret"]
                if oc["mae"] is not None:
                    m = pool_mae[h][day]
                    m[0] += 1
                    m[1] += oc["mae"]
        rows = by_symbol.get(symbol)
        if not rows:
            continue
        index_of = {b["day"]: i for i, b in enumerate(bars)}
        for r in rows:
            i = index_of.get(r["day_iso"])
            for h in horizon_list:
                if r["outcome_state"] == "suspended_gap":
                    # 账本已判「停牌跨期」: 与 stats() 同口径剔除, 但保留显式计数
                    oc = _unknown_outcome("suspended_gap")
                elif i is None:
                    oc = _unknown_outcome("no_anchor")
                else:
                    oc = _day_outcome(symbol, bars, i, h, guard=_guard_days(h), cost_bps=cost)
                oc = dict(oc)
                oc["day_iso"] = r["day_iso"]
                oc["regime"] = r["regime"]
                sig_acc[(r["cohort"], r["signal_kind"], h)][r["day_iso"]].append(oc)

    # 池里完全没有该标的 K 线（退市/未回补/整段停牌）: 不许静默丢行, 显式记 unknown
    for symbol, rows in by_symbol.items():
        if symbol in universe:
            continue
        for r in rows:
            for h in horizon_list:
                oc = _unknown_outcome(
                    "suspended_gap" if r["outcome_state"] == "suspended_gap" else "no_symbol_bars"
                )
                oc["day_iso"] = r["day_iso"]
                oc["regime"] = r["regime"]
                sig_acc[(r["cohort"], r["signal_kind"], h)][r["day_iso"]].append(oc)

    # 池 → 每日均值（每个交易日一票的口径）
    pool_daily: dict[int, dict[str, dict[str, Any]]] = {h: {} for h in horizon_list}
    for h in horizon_list:
        all_days = set(pool_gross[h]) | set(pool_exec[h])
        for day in all_days:
            g = pool_gross[h].get(day)
            e = pool_exec[h].get(day)
            pool_daily[h][day] = {
                "gross_n": int(g[0]) if g else 0,
                "gross_win": (g[1] / g[0]) if g and g[0] else None,
                "gross_ret": (g[2] / g[0]) if g and g[0] else None,
                "exec_n": int(e[0]) if e else 0,
                "exec_win": (e[1] / e[0]) if e and e[0] else None,
                "exec_ret": (e[2] / e[0]) if e and e[0] else None,
                "mae": (lambda m: (m[1] / m[0]) if m and m[0] else None)(pool_mae[h].get(day)),
            }

    env_by_day = _load_market_env(engine, since_iso, until_iso)
    items: list[dict[str, Any]] = []
    kinds_seen = sorted({r["signal_kind"] for r in sig_rows})

    for cohort, cohort_label in COHORTS:
        for kind in kinds_seen:
            cat_key, cat_label = categorize(kind)
            for h in horizon_list:
                rows_by_day = sig_acc.get((cohort, kind, h))
                if not rows_by_day:
                    continue
                flat = [d for ds in rows_by_day.values() for d in ds]
                n_rows = len(flat)
                n_anchor = sum(1 for d in flat if not d.get("unknown"))
                n_entry = sum(1 for d in flat if d.get("untradable_entry"))
                n_exit = sum(1 for d in flat if d.get("untradable_exit"))
                n_unknown = sum(bool(d.get("exec_unknown_reason") or d["unknown"]) for d in flat)
                n_suspended = sum(1 for d in flat if d.get("unknown_reason") == "suspended_gap")
                exec_ok = [d for d in flat if d.get("exec_ret") is not None
                           and not d.get("untradable_entry") and not d.get("untradable_exit")]
                gross_ok = [d for d in flat if d.get("gross_ret") is not None]

                sig_daily: dict[str, dict[str, Any]] = {}
                for day, ds in rows_by_day.items():
                    g = [d["gross_ret"] for d in ds if d.get("gross_ret") is not None]
                    e = [d["exec_ret"] for d in ds if d.get("exec_ret") is not None
                         and not d.get("untradable_entry") and not d.get("untradable_exit")]
                    m = [d["mae"] for d in ds if d.get("mae") is not None
                         and d.get("exec_ret") is not None and not d.get("untradable_entry")
                         and not d.get("untradable_exit")]
                    if not g and not e:
                        continue
                    sig_daily[day] = {
                        "gross_ret": statistics.fmean(g) if g else None,
                        "gross_win": (sum(1 for v in g if v > 0) / len(g)) if g else None,
                        "exec_ret": statistics.fmean(e) if e else None,
                        "exec_win": (sum(1 for v in e if v > 0) / len(e)) if e else None,
                        "mae": statistics.fmean(m) if m else None,
                    }

                pool_for_h = pool_daily[h]
                gross_ret_x = _excess(sig_daily, pool_for_h, field="gross_ret",
                                      seed=_seed(cohort, kind, h, "gross_ret", as_of_c), reps=bootstrap_reps)
                gross_win_x = _excess(sig_daily, pool_for_h, field="gross_win",
                                      seed=_seed(cohort, kind, h, "gross_win", as_of_c), reps=bootstrap_reps)
                exec_ret_x = _excess(sig_daily, pool_for_h, field="exec_ret",
                                     seed=_seed(cohort, kind, h, "exec_ret", as_of_c), reps=bootstrap_reps)
                exec_win_x = _excess(sig_daily, pool_for_h, field="exec_win",
                                     seed=_seed(cohort, kind, h, "exec_win", as_of_c), reps=bootstrap_reps)
                mae_x = _excess(sig_daily, pool_for_h, field="mae",
                                seed=_seed(cohort, kind, h, "mae", as_of_c), reps=bootstrap_reps)

                n_days = exec_ret_x["n_days"]
                insufficient = not n_days or len(exec_ok) < int(min_sample) or n_days < int(min_days)
                note = ""
                if insufficient:
                    note = (
                        f"样本不足（可执行信号行 {len(exec_ok)} < {int(min_sample)} 或配对交易日 "
                        f"{n_days} < {int(min_days)}）—— 不给数字、不做结论"
                    )
                if n_suspended:
                    note = (note + "；" if note else "") + (
                        f"停牌跨期剔除 {n_suspended} 行（按账本 outcome_state，与 stats() 同口径）"
                    )

                # 基准展示值：与信号同一批配对交易日上取日均值的等权平均
                paired_days = [d for d in sig_daily
                               if sig_daily[d].get("exec_ret") is not None
                               and (pool_for_h.get(d) or {}).get("exec_ret") is not None]
                base_exec_ret = _mean((pool_for_h.get(d) or {}).get("exec_ret") for d in paired_days)
                base_exec_win = _mean((pool_for_h.get(d) or {}).get("exec_win") for d in paired_days)
                base_exec_mae = _mean((pool_for_h.get(d) or {}).get("mae") for d in paired_days)
                base_gross_ret = _mean((pool_for_h.get(d) or {}).get("gross_ret") for d in paired_days)
                base_gross_win = _mean((pool_for_h.get(d) or {}).get("gross_win") for d in paired_days)
                sig_exec_ret = _mean(sig_daily[d]["exec_ret"] for d in paired_days)
                sig_exec_win = _mean(sig_daily[d]["exec_win"] for d in paired_days)
                sig_exec_mae = _mean(sig_daily[d]["mae"] for d in paired_days)
                sig_gross_ret = _mean(sig_daily[d]["gross_ret"] for d in paired_days)
                sig_gross_win = _mean(sig_daily[d]["gross_win"] for d in paired_days)

                strata = _strata(
                    rows_by_day=rows_by_day,
                    pool_for_h=pool_for_h,
                    env_by_day=env_by_day,
                    horizon=h,
                    cohort=cohort,
                    kind=kind,
                    as_of=as_of_c,
                    min_sample=int(min_sample),
                    min_days=int(min_days),
                    reps=bootstrap_reps,
                )

                items.append(
                    {
                        "signal_kind": kind,
                        "category": cat_key,
                        "category_label": cat_label,
                        "cohort": cohort,
                        "cohort_label": cohort_label,
                        "horizon": h,
                        "n_rows": n_rows,
                        "n_signal": len(exec_ok),
                        "n_days": n_days,
                        "insufficient": bool(insufficient),
                        "note": note,
                        "cost_bps": cost,
                        "exec": {
                            "n": len(exec_ok),
                            # 展示值用**日等权**（与增量同口径, 否则「信号均值 − 基准 ≠ 增量」）
                            "win_rate": None if insufficient else sig_exec_win,
                            "avg_ret_pct": None if insufficient else sig_exec_ret,
                            "row_win_rate": None if insufficient else _rate(d["exec_ret"] for d in exec_ok),
                            "row_avg_ret_pct": None if insufficient else _mean(d["exec_ret"] for d in exec_ok),
                            "mae_pct": None if insufficient else sig_exec_mae,
                            "baseline_win_rate": None if insufficient else base_exec_win,
                            "baseline_avg_ret_pct": None if insufficient else base_exec_ret,
                            "baseline_mae_pct": None if insufficient else base_exec_mae,
                            "signal_day_win_rate": sig_exec_win,
                            "signal_day_avg_ret_pct": sig_exec_ret,
                            "excess_win_pp": None if insufficient or exec_win_x["mean"] is None
                            else round(exec_win_x["mean"] * 100.0, 4),
                            "excess_ret_pct": None if insufficient else exec_ret_x["mean"],
                            "excess_mae_pp": None if insufficient else mae_x["mean"],
                            "excess_win_ci": None if insufficient else [
                                None if exec_win_x["ci_low"] is None else round(exec_win_x["ci_low"] * 100.0, 4),
                                None if exec_win_x["ci_high"] is None else round(exec_win_x["ci_high"] * 100.0, 4),
                            ],
                            "excess_ret_ci": None if insufficient else [
                                exec_ret_x["ci_low"], exec_ret_x["ci_high"]],
                            "n_days": exec_ret_x["n_days"],
                            "positive_days": exec_ret_x["positive_days"],
                        },
                        "gross": {
                            "n": len(gross_ok),
                            "win_rate": None if insufficient else sig_gross_win,
                            "avg_ret_pct": None if insufficient else sig_gross_ret,
                            "row_win_rate": None if insufficient else _rate(d["gross_ret"] for d in gross_ok),
                            "row_avg_ret_pct": None if insufficient else _mean(d["gross_ret"] for d in gross_ok),
                            "baseline_win_rate": None if insufficient else base_gross_win,
                            "baseline_avg_ret_pct": None if insufficient else base_gross_ret,
                            "signal_day_win_rate": sig_gross_win,
                            "signal_day_avg_ret_pct": sig_gross_ret,
                            "excess_win_pp": None if insufficient or gross_win_x["mean"] is None
                            else round(gross_win_x["mean"] * 100.0, 4),
                            "excess_ret_pct": None if insufficient else gross_ret_x["mean"],
                            "excess_ret_ci": None if insufficient else [
                                gross_ret_x["ci_low"], gross_ret_x["ci_high"]],
                            "n_days": gross_ret_x["n_days"],
                        },
                        "tradability": {
                            "untradable_entry": n_entry,
                            "untradable_exit": n_exit,
                            "unknown": n_unknown,
                            "note": (
                                "买不进(次日一字涨停)/卖不出(卖出根一字跌停) 只从 exec 口径剔除，"
                                "gross 保留并标注；unknown=池内无该标的/信号日无 K 线/缺所需根/"
                                "跨度超护栏/停牌跨期（不当 0、不静默丢行）"
                            ),
                        },
                        "strata": strata,
                    }
                )

    cohort_counts: dict[str, int] = {c: 0 for c, _ in COHORTS}
    for r in sig_rows:
        cohort_counts[r["cohort"]] = cohort_counts.get(r["cohort"], 0) + 1
    items.sort(key=lambda it: (COHORT_ORDER.get(it["cohort"], 9), it["signal_kind"], it["horizon"]))
    return {
        "available": True,
        "reason": None,
        "as_of_date": as_of_c,
        "window_days": days,
        "since": since_iso,
        "cost_bps": cost,
        "baseline_mode": BASELINE_MODE,
        "min_sample": int(min_sample),
        "min_days": int(min_days),
        "universe_size": len(universe),
        "days_with_pool": len(pool_daily.get(horizon_list[0], {})),
        "cohorts": cohort_counts,
        "cohort_labels": COHORT_LABELS,
        "categories": {k: categorize(k)[1] for k in kinds_seen},
        "unparsable_rows": bad_day,
        "pool_exclusions": {str(h): pool_counts[h] for h in horizon_list},
        "items": items,
        "note": (
            "增量 = 信号日均值 − 同日同池等权基准日均值（每个交易日一票：先日均，再日间等权平均）；"
            "区间为交易日聚类 bootstrap 95%（不是按样本条数的标准误）。"
            "gross=信号日收盘→第 n 根收盘（账本口径）；exec=次日开盘买入，卖出根 max(n,2) "
            "（n=1 顺延到次一交易日收盘，A 股 T+1 当日买入不能当日卖出），"
            f"扣往返成本 {cost}bp 并剔除涨跌停不可成交。样本不足一律不给数字。"
            "历史 ST 和限价未知；开盘为最高或退出收盘为最低时不假设成交。"
        ),
    }


def _strata(
    *,
    rows_by_day: dict[str, list[dict[str, Any]]],
    pool_for_h: dict[str, dict[str, Any]],
    env_by_day: dict[str, str],
    horizon: int,
    cohort: str,
    kind: str,
    as_of: str,
    min_sample: int,
    min_days: int,
    reps: int,
) -> list[dict[str, Any]]:
    """环境分层：regime（账本情绪周期）与大盘环境（上证 20 日均线）各层重算配对增量。"""
    from src.core.market_regime import REGIME_LABELS

    def _block(selector) -> dict[str, Any]:
        sel: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for day, ds in rows_by_day.items():
            for d in ds:
                if selector(d, day):
                    sel[day].append(d)
        n_rows = sum(len(v) for v in sel.values())
        deltas: list[float] = []
        for day, ds in sel.items():
            e = [d["exec_ret"] for d in ds if d.get("exec_ret") is not None
                 and not d.get("untradable_entry") and not d.get("untradable_exit")]
            pv = (pool_for_h.get(day) or {}).get("exec_ret")
            if e and pv is not None:
                deltas.append(statistics.fmean(e) - float(pv))
        enough = n_rows >= min_sample and len(deltas) >= min_days
        return {
            "n_rows": n_rows,
            "n_days": len(deltas),
            "excess_ret_pct": (round(statistics.fmean(deltas), 4) if (deltas and enough) else None),
            "insufficient": not enough,
        }

    out: list[dict[str, Any]] = []
    regimes = sorted({str(d.get("regime") or "unknown") for ds in rows_by_day.values() for d in ds})
    for reg in regimes:
        b = _block(lambda d, _day, reg=reg: str(d.get("regime") or "unknown") == reg)
        out.append({"dimension": "regime", "key": reg, "label": REGIME_LABELS.get(reg, reg), **b})
    for env, label in (("up", "大盘上行"), ("down", "大盘下行"), ("range", "大盘震荡"),
                       ("unknown", "大盘环境未知")):
        b = _block(lambda _d, day, env=env: (env_by_day.get(day) or "unknown") == env)
        if b["n_rows"]:
            out.append({"dimension": "env", "key": env, "label": label, **b})
    return out


# ── 落库 / 读取 ─────────────────────────────────────────────────────────────
def _json(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        return "[]"


_PARAM_KEYS = (
    "as_of_date", "window_days", "signal_kind", "category", "cohort", "horizon", "n_signal",
    "n_days", "universe_size", "win_rate", "avg_ret_pct", "mae_pct", "baseline_win_rate",
    "baseline_avg_ret_pct", "baseline_mae_pct", "excess_win_pp", "excess_ret_pct",
    "excess_mae_pp", "excess_win_ci_low", "excess_win_ci_high", "excess_ret_ci_low",
    "excess_ret_ci_high", "gross_n", "gross_win_rate", "gross_avg_ret_pct",
    "gross_baseline_win_rate", "gross_baseline_avg_ret_pct", "gross_excess_win_pp",
    "gross_excess_ret_pct", "untradable_entry", "untradable_exit", "unknown_n", "cost_bps",
    "insufficient", "baseline_mode", "strata_json", "note", "algorithm",
)


def _row_params(data: dict[str, Any], it: dict[str, Any]) -> dict[str, Any]:
    ex = it.get("exec") or {}
    gr = it.get("gross") or {}
    tr = it.get("tradability") or {}
    insuff = bool(it.get("insufficient"))
    return {
        "as_of_date": str(data.get("as_of_date") or ""),
        "window_days": int(data.get("window_days") or 0),
        "signal_kind": it["signal_kind"],
        "category": it.get("category") or "",
        "cohort": it["cohort"],
        "horizon": int(it["horizon"]),
        "n_signal": int(it.get("n_signal") or 0),
        "n_days": int(it.get("n_days") or 0),
        "universe_size": int(data.get("universe_size") or 0),
        "win_rate": None if insuff else ex.get("win_rate"),
        "avg_ret_pct": None if insuff else ex.get("avg_ret_pct"),
        "mae_pct": None if insuff else ex.get("mae_pct"),
        "baseline_win_rate": None if insuff else ex.get("baseline_win_rate"),
        "baseline_avg_ret_pct": None if insuff else ex.get("baseline_avg_ret_pct"),
        "baseline_mae_pct": None if insuff else ex.get("baseline_mae_pct"),
        "excess_win_pp": None if insuff else ex.get("excess_win_pp"),
        "excess_ret_pct": None if insuff else ex.get("excess_ret_pct"),
        "excess_mae_pp": None if insuff else ex.get("excess_mae_pp"),
        "excess_win_ci_low": (ex.get("excess_win_ci") or [None, None])[0] if not insuff else None,
        "excess_win_ci_high": (ex.get("excess_win_ci") or [None, None])[1] if not insuff else None,
        "excess_ret_ci_low": (ex.get("excess_ret_ci") or [None, None])[0] if not insuff else None,
        "excess_ret_ci_high": (ex.get("excess_ret_ci") or [None, None])[1] if not insuff else None,
        "gross_n": int(gr.get("n") or 0),
        "gross_win_rate": None if insuff else gr.get("win_rate"),
        "gross_avg_ret_pct": None if insuff else gr.get("avg_ret_pct"),
        "gross_baseline_win_rate": None if insuff else gr.get("baseline_win_rate"),
        "gross_baseline_avg_ret_pct": None if insuff else gr.get("baseline_avg_ret_pct"),
        "gross_excess_win_pp": None if insuff else gr.get("excess_win_pp"),
        "gross_excess_ret_pct": None if insuff else gr.get("excess_ret_pct"),
        "untradable_entry": int(tr.get("untradable_entry") or 0),
        "untradable_exit": int(tr.get("untradable_exit") or 0),
        "unknown_n": int(tr.get("unknown") or 0),
        "cost_bps": float(it.get("cost_bps") or data.get("cost_bps") or 0),
        "insufficient": 1 if insuff else 0,
        "baseline_mode": data.get("baseline_mode") or BASELINE_MODE,
        "strata_json": _json(it.get("strata") or []),
        "note": (it.get("note") or "")[:2000],
        "algorithm": ALGORITHM,
    }


def upsert_snapshot(engine: Engine, data: dict[str, Any]) -> int:
    """把 `compute()` 结果幂等写进 `signal_baseline_snapshot`（迁移 262）。表缺失 → 0。"""
    if not data.get("available"):
        return 0
    as_of_c = str(data.get("as_of_date") or "")
    if not as_of_c:
        return 0
    written = 0
    update_sql = text(
        "UPDATE signal_baseline_snapshot SET "
        + ", ".join(f"{k} = :{k}" for k in _PARAM_KEYS if k not in ("as_of_date", "signal_kind", "cohort", "horizon"))
        + ", computed_at = CURRENT_TIMESTAMP "
        "WHERE as_of_date = :as_of_date AND signal_kind = :signal_kind "
        "AND cohort = :cohort AND horizon = :horizon"
    )
    insert_sql = text(
        f"INSERT INTO signal_baseline_snapshot ({', '.join(_PARAM_KEYS)}) "
        f"VALUES ({', '.join(':' + k for k in _PARAM_KEYS)})"
    )
    def _write(it: dict[str, Any]) -> None:
        """幂等写一行：先 UPDATE；无行再 INSERT；并发下 INSERT 撞唯一键则回退 UPDATE。"""
        params = _row_params(data, it)
        for attempt in (0, 1):
            try:
                with engine.begin() as conn:
                    if conn.execute(update_sql, params).rowcount:
                        return
                    conn.execute(insert_sql, params)
                    return
            except Exception as exc:  # noqa: BLE001 —— 并发 INSERT 撞唯一键 → 重试走 UPDATE
                if attempt:
                    raise
                logger.debug("同池基准 upsert 重试(并发冲突?): %r", exc)

    try:
        for it in data.get("items") or []:
            _write(it)
            written += 1
    except Exception as exc:  # noqa: BLE001 —— 表缺失/老库: 不写, 不抛(计算仍可用)
        logger.warning("signal_baseline_snapshot 写入失败(表未迁移?): %r", exc)
        return 0
    return written


def refresh(engine: Engine, **kwargs: Any) -> dict[str, Any]:
    """计算 + 幂等落库（定时任务/手动刷新共用）。永不抛异常。"""
    try:
        data = compute(engine, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("同池基准计算失败: %r", exc)
        return {"ok": False, "reason": f"计算失败: {type(exc).__name__}", "written": 0}
    if not data.get("available"):
        return {"ok": True, "written": 0, "skipped": True, "reason": data.get("reason")}
    written = upsert_snapshot(engine, data)
    return {
        "ok": written > 0,
        "written": written,
        "as_of_date": data.get("as_of_date"),
        "items": len(data.get("items") or []),
        "cohorts": data.get("cohorts"),
        "universe_size": data.get("universe_size"),
    }


def load(engine: Engine, *, as_of: str | None = None) -> dict[str, Any]:
    """读最新（或指定日）快照，组装 API/页面载荷。表缺失/无快照 → available=False + reason。"""
    as_of_c = _compact(as_of)
    try:
        with engine.connect() as conn:
            if not as_of_c:
                as_of_c = conn.execute(
                    text("SELECT MAX(as_of_date) FROM signal_baseline_snapshot")
                ).scalar()
            if not as_of_c:
                return {"available": False, "reason": "尚无同池基准快照（等定时任务或手动刷新）", "items": []}
            rows = conn.execute(
                text(
                    "SELECT * FROM signal_baseline_snapshot WHERE as_of_date = :d "
                    "ORDER BY signal_kind, horizon, cohort"
                ),
                {"d": str(as_of_c)},
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("同池基准快照不可用: %r", exc)
        return {"available": False, "reason": "同池基准表不可用（未迁移或库异常）", "items": []}
    if not rows:
        return {"available": False, "reason": f"{as_of_c} 无同池基准快照", "items": []}

    items: list[dict[str, Any]] = []
    cohorts: dict[str, int] = {c: 0 for c, _ in COHORTS}
    window_days = 0
    universe = 0
    cost_bps = None
    for r in rows:
        m = dict(r._mapping)
        cohorts[m["cohort"]] = cohorts.get(m["cohort"], 0) + int(m.get("n_signal") or 0)
        window_days = window_days or int(m.get("window_days") or 0)
        universe = universe or int(m.get("universe_size") or 0)
        cost_bps = cost_bps if cost_bps is not None else m.get("cost_bps")
        items.append(
            {
                "signal_kind": m["signal_kind"],
                "category": m.get("category") or "",
                "cohort": m["cohort"],
                "cohort_label": COHORT_LABELS.get(m["cohort"], m["cohort"]),
                "horizon": int(m["horizon"]),
                "n_signal": int(m.get("n_signal") or 0),
                "n_days": int(m.get("n_days") or 0),
                "insufficient": bool(m.get("insufficient")),
                "note": m.get("note") or "",
                "cost_bps": m.get("cost_bps"),
                "exec": {
                    "win_rate": m.get("win_rate"),
                    "avg_ret_pct": m.get("avg_ret_pct"),
                    "mae_pct": m.get("mae_pct"),
                    "baseline_win_rate": m.get("baseline_win_rate"),
                    "baseline_avg_ret_pct": m.get("baseline_avg_ret_pct"),
                    "baseline_mae_pct": m.get("baseline_mae_pct"),
                    "excess_win_pp": m.get("excess_win_pp"),
                    "excess_ret_pct": m.get("excess_ret_pct"),
                    "excess_mae_pp": m.get("excess_mae_pp"),
                    "excess_win_ci": [m.get("excess_win_ci_low"), m.get("excess_win_ci_high")],
                    "excess_ret_ci": [m.get("excess_ret_ci_low"), m.get("excess_ret_ci_high")],
                },
                "gross": {
                    "n": int(m.get("gross_n") or 0),
                    "win_rate": m.get("gross_win_rate"),
                    "avg_ret_pct": m.get("gross_avg_ret_pct"),
                    "baseline_win_rate": m.get("gross_baseline_win_rate"),
                    "baseline_avg_ret_pct": m.get("gross_baseline_avg_ret_pct"),
                    "excess_win_pp": m.get("gross_excess_win_pp"),
                    "excess_ret_pct": m.get("gross_excess_ret_pct"),
                },
                "tradability": {
                    "untradable_entry": int(m.get("untradable_entry") or 0),
                    "untradable_exit": int(m.get("untradable_exit") or 0),
                    "unknown": int(m.get("unknown_n") or 0),
                },
                "strata": _load_json(m.get("strata_json")),
            }
        )
    items.sort(key=lambda it: (COHORT_ORDER.get(it["cohort"], 9), it["signal_kind"], it["horizon"]))
    return {
        "available": True,
        "reason": None,
        "as_of_date": str(as_of_c),
        "window_days": window_days or None,
        "cost_bps": cost_bps,
        "baseline_mode": BASELINE_MODE,
        "universe_size": universe,
        "cohorts": cohorts,
        "cohort_labels": COHORT_LABELS,
        "items": items,
        "note": (
            "增量 = 信号 − 同日同池等权基准；区间为交易日聚类 bootstrap 95%。"
            "cohort=verified 是严格可见样本（主结论）；recorded_same_day / unverified 仅隔离参考，"
            "不得与主结论合并或相加。样本不足一律不给数字。"
            "exec 卖出根 max(n,2)：n=1 因 A 股 T+1 顺延到买入次一交易日收盘，与 gross 不同根。"
        ),
    }


def _load_json(raw: Any) -> Any:
    if not raw:
        return []
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return []


def daily_job(*, days: int = 180) -> dict[str, Any]:
    """调度入口（交易日 18:50）：刷新同池基准快照。非交易日跳过、永不抛。"""
    try:
        from src.core.trading_calendar import is_trading_day

        if not is_trading_day(datetime.now(_CST).date()):
            return {"ok": True, "skipped": True, "reason": "非交易日跳过"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("同池基准: 交易日历不可用, 跳过: %r", exc)
        return {"ok": False, "reason": f"交易日历不可用: {exc!r}"[:200]}
    from src.db.session import get_write_engine

    return refresh(get_write_engine(), days=days)


def register_cron(scheduler: Any) -> bool:
    """把刷新任务挂到既有 APScheduler（18:50，错开决策回填 18:35 / 假设扫描 18:40）。"""
    if scheduler is None or not hasattr(scheduler, "add_job"):
        return False
    try:
        scheduler.add_job(
            daily_job,
            "cron",
            day_of_week="mon-fri",
            hour=18,
            minute=50,
            id="decision-signal-baseline-daily",
            name="同池基准增量刷新",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=600,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("同池基准 job 注册失败: %r", exc)
        return False