"""行情事实快照就绪适配层（2026-12-12, P0b）。

## 解决什么

`market_readiness_contract` 只做纯判定，不知道本库的数据长什么样。本模块把**真实**的
落库批次（`app_jobs` 收盘回执）和**重算的覆盖**喂给它，输出每个数据集一份质量回执：

    交易日 · 来源 · 口径 · 采集时间 · 系统可见时间 · 覆盖分子/分母 · 修订号 · 用途

六类数据集分开建模，不互相顶替：日K、宽度、ETF 份额、两融、期指、主力意图。
披露延迟（`delayed_disclosure`）与源故障（`unknown/source_failed`）分开表达。

## 证据从哪来（不猜）

- **日K / 宽度**：`close_readiness` 每轮把 `close_market.collect()` 的回执写进
  `app_jobs`（id=`close:market:<交易日>:<第几次尝试>`）。本模块读这些行，并**独立重算**
  当日在 `klines` 的 TQ 有效根数、在 `market_breadth_daily` 的家数；重算值与回执不一致
  就判 `unknown`（不把回执自报当真）。
- **期指**：同一套 `close:futures:<交易日>:<尝试>` 回执 + `index_futures_daily` 重算。
- **两融**：只有 `market_sentiment_daily` 的行，没有批次/可见时间回执 → 一律 `unknown`
  （`no_batch_ledger`），不得用于决策。T+1 是披露延迟，不是故障。
- **ETF 份额**：全市场日度份额目前只有 dry-run 采集器，没有落库表 → `missing`
  （`dataset_not_collected`）。
- **主力意图**：逐笔口径只能由 `get_main_intent` 现场给出结构化证据；本模块不伪造
  快照，聊天链路按同一契约另判（见 `src/web/api/chat.py` 的说明）。

## 口径纪律

`revision` 用 `close_readiness` 的**尝试序号**（同一交易日第 N 次成功落库），
只用成功批次；`latest_revision` 取当日成功批次的最大序号。没有成功批次但有失败尝试时
返回 `unknown/source_failed`，并单列 failure 证据 —— 故障不伪装成「没数据」。
`verified` 只有在本模块完成「回执 + 独立重算 + 时间线」三重核对后才为 True。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from sqlalchemy import text

from src.core.market_readiness_contract import (
    Dataset,
    MarketDependency,
    MarketSnapshot,
    Readiness,
    assess_market_readiness,
)
from src.core.trade_phase import cn_now
from src.core.trading_calendar import TradingCalendarError, is_trading_day, prev_trading_day

logger = logging.getLogger(__name__)

_CN = ZoneInfo("Asia/Shanghai")

CONTRACT_VERSION = "market-fact-snapshot/v1"

#: 决策用途 → 显式列出的必要依赖（不允许隐式全量依赖）。
PURPOSES: dict[str, tuple[str, ...]] = {
    "market_overview": ("daily_k", "breadth"),
    "derivatives": ("index_futures",),
    "leverage": ("margin", "etf_shares"),
}

STATUS_LABELS: dict[str, str] = {
    "available": "可用",
    "missing": "缺失",
    "partial": "不完整",
    "unknown": "未知",
    "delayed_disclosure": "披露延迟",
    "stale": "过期",
}

DATASET_LABELS: dict[str, str] = {
    "daily_k": "日K",
    "breadth": "市场宽度",
    "etf_shares": "ETF 份额",
    "margin": "两融余额",
    "index_futures": "股指期货",
    "main_intent": "主力意图",
}


@dataclass(frozen=True)
class DatasetSpec:
    dataset: str
    source: str
    caliber: str
    disclosure_note: str
    job_kind: str | None = None
    job_step: str | None = None
    #: 该数据集的覆盖分母口径说明（写进证据，便于人核对）。
    coverage_basis: str = ""


SPECS: dict[str, DatasetSpec] = {
    "daily_k": DatasetSpec(
        dataset="daily_k",
        source="tq_close_market",
        caliber="tq 前复权日线（收盘后同日 OHLCV/金额，落库后主库读回逐字段比对）",
        disclosure_note="T+0 收盘后",
        job_kind="market_close_daily",
        job_step="market",
        coverage_basis="有效 TQ 日线根数 / 采集回执的 TQ 有效证券分母",
    ),
    "breadth": DatasetSpec(
        dataset="breadth",
        source="tq_close_market",
        caliber="同日 TQ 日线派生的涨跌家数（自研指标，非 TQ 公式）",
        disclosure_note="T+0 收盘后",
        job_kind="market_close_daily",
        job_step="market",
        coverage_basis="宽度行 symbols（可比家数）自洽：涨+跌+平 == symbols",
    ),
    "index_futures": DatasetSpec(
        dataset="index_futures",
        source="cffex+sina_daily+tq_index",
        caliber="中金所当月合约持仓 20 名完整 + 同日基差",
        disclosure_note="T+0 收盘后（次日上午补验）",
        job_kind="index_futures_daily",
        job_step="futures",
        coverage_basis="IH/IC/IM 三品种中持仓与基差均完整的品种数 / 3",
    ),
    "margin": DatasetSpec(
        dataset="margin",
        source="eastmoney_rpta_rzrq_lshj",
        caliber="东财融资融券历史合计（万元），只更新已有情绪骨架行",
        disclosure_note="T+1 披露（延迟不是故障）",
        coverage_basis="无批次/可见时间回执，不声称覆盖",
    ),
    "etf_shares": DatasetSpec(
        dataset="etf_shares",
        source="sse+szse_official",
        caliber="沪深交易所全市场 ETF 份额（份），不称净申购",
        disclosure_note="收盘后披露",
        coverage_basis="尚未落库，无覆盖面可报",
    ),
    "main_intent": DatasetSpec(
        dataset="main_intent",
        source="get_main_intent",
        caliber="腾讯逐笔主动买卖（tick）",
        disclosure_note="盘中逐笔，收盘后为全日",
        coverage_basis="逐笔覆盖由现场证据给出，不在此处伪造",
    ),
}


@dataclass(frozen=True)
class FactReport:
    dataset: str
    status: str
    reason: str
    purpose: str
    decision_allowed: bool
    trade_date: str | None = None
    source: str = ""
    caliber: str = ""
    collected_at: str | None = None
    visible_at: str | None = None
    valid_count: int | None = None
    expected_count: int | None = None
    revision: int | None = None
    latest_revision: int | None = None
    disclosure: str = "unknown"
    disclosure_note: str = ""
    failure: dict[str, Any] | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return DATASET_LABELS.get(self.dataset, self.dataset)

    def to_dict(self) -> dict[str, Any]:
        ratio = None
        if isinstance(self.valid_count, int) and isinstance(self.expected_count, int) and self.expected_count:
            ratio = round(self.valid_count / self.expected_count, 6)
        return {
            "dataset": self.dataset,
            "label": self.label,
            "status": self.status,
            "status_label": STATUS_LABELS.get(self.status, self.status),
            "reason": self.reason,
            "purpose": self.purpose,
            "decision_allowed": self.decision_allowed,
            "trade_date": self.trade_date,
            "source": self.source,
            "caliber": self.caliber,
            "collected_at": self.collected_at,
            "visible_at": self.visible_at,
            "coverage": {
                "valid": self.valid_count,
                "expected": self.expected_count,
                "ratio": ratio,
                "basis": SPECS[self.dataset].coverage_basis if self.dataset in SPECS else "",
            },
            "revision": self.revision,
            "latest_revision": self.latest_revision,
            "disclosure": self.disclosure,
            "disclosure_note": self.disclosure_note,
            "failure": self.failure,
            "evidence": self.evidence,
        }


# ─────────────────────────── 时间与目标交易日 ───────────────────────────


def _cn(as_of: datetime) -> datetime:
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    return as_of.astimezone(_CN)


def last_closed_session(as_of: datetime) -> date:
    """最近一个**已收盘**的交易日；盘前/盘中算上一交易日。"""
    local = _cn(as_of)
    day = local.date()
    try:
        trading = is_trading_day(day)
    except TradingCalendarError as exc:  # 日历不可用不猜
        raise ValueError("trading_calendar_unavailable") from exc
    if not trading or local.time() < time(15):
        return prev_trading_day(day)
    return day


def margin_target_date(as_of: datetime) -> date:
    """两融 T+1：上一交易日的数据在下一交易日 09:00 后可得。

    当日收盘后（或未到次日 09:00）只能看更早一交易日，不把「今天还没披露」当缺失。
    """
    local = _cn(as_of)
    last = last_closed_session(as_of)
    if last < local.date() and local.time() >= time(9):
        return last
    return prev_trading_day(last)


def _aware(value: Any, *, assume_cn: bool = True) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.utcoffset() is None:
        return dt.replace(tzinfo=_CN) if assume_cn else None
    return dt


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


# ─────────────────────────── 批次回执 ───────────────────────────


def _batches(db: Any, spec: DatasetSpec, day: date) -> tuple[list[dict], list[dict], list[dict]]:
    """读取某交易日该步的 app_jobs 尝试记录 → (成功, 失败, 仍在验证)。"""
    prefix = f"close:{spec.job_step}:{day.isoformat()}:"
    rows = db.execute(
        text(
            "SELECT id, status, message, error, finished_at FROM app_jobs "
            "WHERE kind = :kind AND id LIKE :prefix ORDER BY created_at DESC"
        ),
        {"kind": spec.job_kind, "prefix": prefix + "%"},
    ).mappings().all()
    ok: list[dict] = []
    failed: list[dict] = []
    pending: list[dict] = []
    for row in rows:
        try:
            msg = json.loads(row["message"] or "{}")
        except (TypeError, ValueError):
            msg = {}
        if not isinstance(msg, dict) or msg.get("trade_date") != day.isoformat():
            continue
        item = {
            "id": row["id"],
            "status": row["status"],
            "message": msg,
            "error": row["error"] or "",
            "finished_at": _aware(row["finished_at"]),
        }
        if row["status"] == "succeeded":
            ok.append(item)
        elif row["status"] in ("failed", "cancelled"):
            failed.append(item)
        elif row["status"] == "running":
            pending.append(item)
    return ok, failed, pending


def _attempt(batch: dict) -> int | None:
    try:
        value = int(batch["message"].get("attempt"))
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


# ─────────────────────────── 独立重算 ───────────────────────────


def _day_bounds(day: date) -> dict[str, datetime]:
    start = datetime.combine(day, time.min, _CN)
    return {"lo": start, "hi": start + timedelta(days=1)}


def recompute_daily_k(db: Any, day: date) -> int:
    return int(
        db.execute(
            text(
                "SELECT COUNT(DISTINCT symbol) FROM klines "
                "WHERE market='CN' AND period='1d' AND adjust='qfq' "
                "AND ts >= :lo AND ts < :hi AND source='tq' AND quality_flag=1 AND volume > 0"
            ),
            _day_bounds(day),
        ).scalar()
        or 0
    )


def recompute_breadth(db: Any, day: date) -> dict[str, Any] | None:
    row = db.execute(
        text(
            "SELECT trade_date, up_count, down_count, flat_count, symbols, "
            "up_amount, down_amount FROM market_breadth_daily WHERE trade_date = :day"
        ),
        {"day": day.isoformat()},
    ).mappings().one_or_none()
    return dict(row) if row else None


def recompute_futures(db: Any, day: date) -> tuple[int, list[dict]]:
    rows = db.execute(
        text(
            "SELECT product, net_position, basis_pct, futures_close, spot_close, source "
            "FROM index_futures_daily WHERE trade_date = :day ORDER BY product"
        ),
        {"day": day},
    ).mappings().all()
    complete = [
        dict(r) for r in rows
        if r["net_position"] is not None and r["basis_pct"] is not None and r["futures_close"] is not None
    ]
    return len(complete), complete


# ─────────────────────────── 判定 ───────────────────────────


def _contract_purpose(purpose: str) -> Literal["display", "decision"]:
    return "display" if purpose == "display" else "decision"


def _readiness(
    spec: DatasetSpec,
    snap: MarketSnapshot | None,
    *,
    target: date,
    as_of: datetime,
    purpose: str,
) -> Readiness:
    dependency = MarketDependency(cast(Dataset, spec.dataset), spec.source, spec.caliber)
    return assess_market_readiness(
        snap.dependency if snap else dependency,
        snap,
        target_date=target,
        target_verified=True,
        as_of=as_of,
        purpose=_contract_purpose(purpose),
    )


def _report(
    spec: DatasetSpec,
    readiness: Readiness,
    *,
    purpose: str,
    trade_date: date | None = None,
    collected_at: datetime | None = None,
    visible_at: datetime | None = None,
    valid: int | None = None,
    expected: int | None = None,
    revision: int | None = None,
    latest: int | None = None,
    disclosure: str = "unknown",
    failure: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
) -> FactReport:
    return FactReport(
        dataset=spec.dataset,
        status=readiness.status,
        reason=readiness.reason,
        purpose=purpose,
        decision_allowed=readiness.decision_allowed,
        trade_date=trade_date.isoformat() if trade_date else None,
        source=spec.source,
        caliber=spec.caliber,
        collected_at=_iso(collected_at),
        visible_at=_iso(visible_at),
        valid_count=valid,
        expected_count=expected,
        revision=revision,
        latest_revision=latest,
        disclosure=disclosure,
        disclosure_note=spec.disclosure_note,
        failure=failure,
        evidence=evidence or {},
    )


def _assess_receipt_dataset(
    db: Any, spec: DatasetSpec, *, as_of: datetime, target: date, purpose: str,
) -> FactReport:
    """日K / 宽度 / 期指：回执 + 独立重算 + 时间线，任一不符即 unknown。"""
    batches, failures, pending = _batches(db, spec, target)
    if not batches:
        attempts = sorted(failures + pending, key=lambda b: (_attempt(b) or 0), reverse=True)
        if attempts:
            last = attempts[0]
            running = last["status"] == "running"
            readiness = Readiness("unknown", "recheck_pending" if running else "source_failed",
                                  _contract_purpose(purpose))
            return _report(
                spec, readiness, purpose=purpose, trade_date=target,
                disclosure="pending" if running else "failed",
                failure={
                    "attempt": _attempt(last),
                    "error": last["error"] or ("recheck_running" if running else "close_unverified"),
                    "finished_at": _iso(last["finished_at"]),
                    "expected_count": _int(last["message"].get("expected_count")),
                    "valid_count": _int(last["message"].get("valid_count")),
                    "missing_reasons": last["message"].get("missing_reasons"),
                    "missing_sample": last["message"].get("missing_sample"),
                },
                evidence={"batch_count": 0, "failed_attempts": len(failures),
                          "pending_attempts": len(pending)},
            )
        readiness = Readiness("missing", "no_batch_receipt", _contract_purpose(purpose))
        return _report(spec, readiness, purpose=purpose, trade_date=target, disclosure="unknown")

    batches.sort(key=lambda b: (_attempt(b) or 0), reverse=True)
    ok_attempt = _attempt(batches[0])
    later_attempts = sorted(failures + pending, key=lambda b: (_attempt(b) or 0), reverse=True)
    superseding = [b for b in later_attempts
                   if (_attempt(b) or 0) > (ok_attempt or 0) or (batches[0]["finished_at"]
                       and b["finished_at"] and b["finished_at"] > batches[0]["finished_at"])]
    if superseding:
        last = superseding[0]
        expected = _int(last["message"].get("expected_count"))
        valid = _int(last["message"].get("valid_count"))
        failure = {
            "attempt": _attempt(last),
            "error": last["error"] or ("recheck_running" if last["status"] == "running" else "close_unverified"),
            "finished_at": _iso(last["finished_at"]), "expected_count": expected, "valid_count": valid,
            "missing_reasons": last["message"].get("missing_reasons"),
            "missing_sample": last["message"].get("missing_sample"),
        }
        readiness = Readiness("unknown", "recheck_pending" if last["status"] == "running" else "source_failed",
                              _contract_purpose(purpose))
        evidence = {"batch_count": len(batches), "failed_attempts": len(failures),
                    "last_success_date": batches[0]["message"].get("trade_date"),
                    "last_success_finished_at": _iso(batches[0]["finished_at"]),
                    "batch_expected": expected, "batch_valid": valid,
                    "missing_count": expected - valid if expected is not None and valid is not None else None}
        return _report(spec, readiness, purpose=purpose, trade_date=target, disclosure="failed",
                       failure=failure, evidence=evidence)
    batch = batches[0]
    attempt = _attempt(batch)
    latest = attempt
    message = batch["message"]
    collected = _aware(message.get("started"))
    visible = batch["finished_at"]

    valid: int | None = None
    expected: int | None = None
    evidence: dict[str, Any] = {
        "batch_id": batch["id"],
        "batch_status": message.get("status"),
        "batch_attempt": attempt,
        "batch_valid": _int(message.get("valid_count")),
        "batch_expected": _int(message.get("expected_count")),
        "universe_sha256": message.get("universe_sha256"),
    }
    mismatched = ""

    if spec.dataset == "daily_k":
        valid = recompute_daily_k(db, target)
        expected = _int(message.get("expected_count"))
        batch_valid = _int(message.get("valid_count"))
        evidence["recomputed_valid"] = valid
        if batch_valid != valid:
            mismatched = "coverage_mismatch"
        elif not isinstance(expected, int) or expected <= 0 or valid > expected:
            mismatched = "invalid_expected"
    elif spec.dataset == "breadth":
        row = recompute_breadth(db, target)
        batch_count = _int(message.get("breadth_count"))
        evidence["breadth_row_present"] = row is not None
        if row is None or batch_count is None:
            mismatched = "breadth_row_missing"
        else:
            symbols = row.get("symbols")
            counts = [row.get("up_count"), row.get("down_count"), row.get("flat_count")]
            counts_sum = sum(c for c in counts if isinstance(c, int))
            evidence.update({
                "row_symbols": symbols,
                "row_up": row.get("up_count"),
                "row_down": row.get("down_count"),
                "row_flat": row.get("flat_count"),
                "batch_breadth_count": batch_count,
                "amount_count": _int(message.get("amount_count")),
                "directional_count": _int(message.get("directional_count")),
            })
            if not isinstance(symbols, int) or symbols <= 0:
                mismatched = "breadth_row_empty"
            elif symbols != batch_count or counts_sum != symbols:
                mismatched = "breadth_row_mismatch"
            else:
                # 家数口径自洽；金额完整性单独作为证据，不冒充家数覆盖。
                valid = symbols
                expected = symbols
    elif spec.dataset == "index_futures":
        valid, rows = recompute_futures(db, target)
        expected = _int(message.get("expected_count")) or 3
        batch_valid = _int(message.get("valid_count"))
        evidence["recomputed_products"] = [r["product"] for r in rows]
        evidence["batch_valid"] = batch_valid
        if batch_valid != valid or not 0 < expected <= 3:
            mismatched = "futures_coverage_mismatch"
        evidence["errors"] = message.get("errors") or {}
    else:  # pragma: no cover - SPECS 里只有上面三种带 job_step
        raise AssertionError(spec.dataset)

    # 回执自报「部分/空」的批次不能当完整快照；即使行数凑巧相等也不放行。
    if not mismatched and spec.dataset in ("daily_k", "breadth") and message.get("status") != "complete":
        mismatched = "batch_not_complete"

    if mismatched:
        readiness = Readiness("unknown", mismatched, _contract_purpose(purpose))
        return _report(
            spec, readiness, purpose=purpose, trade_date=target, collected_at=collected,
            visible_at=visible, valid=valid, expected=expected, revision=attempt,
            latest=latest, disclosure="published", evidence=evidence,
        )

    assert valid is not None and expected is not None
    snap = MarketSnapshot(
        dependency=MarketDependency(spec.dataset, spec.source, spec.caliber),
        trade_date=target,
        collected_at=collected,
        visible_at=visible,
        valid_count=valid,
        expected_count=expected,
        revision=attempt,
        latest_revision=latest,
        disclosure="published",
        verified=True,
        verified_for="decision",
    )
    readiness = _readiness(spec, snap, target=target, as_of=as_of, purpose=purpose)
    return _report(
        spec, readiness, purpose=purpose, trade_date=target, collected_at=collected,
        visible_at=visible, valid=valid, expected=expected, revision=attempt,
        latest=latest, disclosure="published", evidence=evidence,
    )


def _assess_margin(db: Any, *, as_of: datetime, target: date, purpose: str) -> FactReport:
    """两融：有行可看，但没有批次/可见时间回执 → 不可用于决策。"""
    spec = SPECS["margin"]
    row = db.execute(
        text(
            "SELECT trade_date, margin_fin_balance, margin_sec_balance "
            "FROM market_sentiment_daily WHERE market='CN' "
            "AND replace(trade_date, '-', '') = :day"
        ),
        {"day": target.strftime("%Y%m%d")},
    ).mappings().one_or_none()
    readiness = Readiness("unknown", "no_batch_ledger", _contract_purpose(purpose))
    if row is None:
        return _report(spec, readiness, purpose=purpose, trade_date=target,
                       evidence={"row_present": False, "target": target.isoformat()})
    fin = row["margin_fin_balance"]
    sec = row["margin_sec_balance"]
    return _report(
        spec, readiness, purpose=purpose, trade_date=target,
        valid=None, expected=None,
        evidence={
            "row_present": True,
            "margin_fin_balance_wan": fin,
            "margin_sec_balance_wan": sec,
            "note": "只有行值，缺批次/首次可见时间/覆盖分母，按契约不可用于决策",
        },
    )


def _assess_etf(db: Any, *, target: date, purpose: str) -> FactReport:
    spec = SPECS["etf_shares"]
    readiness = Readiness("missing", "dataset_not_collected", _contract_purpose(purpose))
    return _report(spec, readiness, purpose=purpose, trade_date=None,
                   evidence={"note": "全市场日度 ETF 份额仅 dry-run 采集器，尚无落库表"})


def assess_dataset(
    db: Any, dataset: str, *, as_of: datetime, purpose: str = "display", target: date | None = None,
) -> FactReport:
    if dataset not in SPECS:
        raise ValueError(f"unknown dataset: {dataset}")
    if purpose != "display" and purpose not in PURPOSES:
        raise ValueError(f"unknown purpose: {purpose}")
    _cn(as_of)  # 校验带时区
    spec = SPECS[dataset]
    if dataset == "margin":
        day = target or margin_target_date(as_of)
        return _assess_margin(db, as_of=as_of, target=day, purpose=purpose)
    if dataset == "etf_shares":
        return _assess_etf(db, target=target or last_closed_session(as_of), purpose=purpose)
    if dataset == "main_intent":
        readiness = Readiness("unknown", "requires_live_tick_evidence", _contract_purpose(purpose))
        return _report(spec, readiness, purpose=purpose,
                       evidence={"note": "主力意图必须由 get_main_intent 现场逐笔证据判定"})
    day = target or last_closed_session(as_of)
    return _assess_receipt_dataset(db, spec, as_of=as_of, target=day, purpose=purpose)


def assess_market(
    db: Any, *, as_of: datetime, purpose: str = "display", datasets: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """整份行情事实回执 + 指定用途的放行结论。"""
    if purpose != "display" and purpose not in PURPOSES:
        raise ValueError(f"unknown purpose: {purpose}")
    names = datasets or ("daily_k", "breadth", "index_futures", "margin", "etf_shares")
    reports = {name: assess_dataset(db, name, as_of=as_of, purpose=purpose) for name in names}
    required = PURPOSES.get(purpose, ())
    blocking = [
        {"dataset": name, "status": reports[name].status, "reason": reports[name].reason}
        for name in required if not reports[name].decision_allowed
    ]
    if purpose == "display":
        decision = {"purpose": purpose, "allowed": False, "required": [], "blocking": [],
                    "note": "display 用途不做决策放行"}
    else:
        decision = {
            "purpose": purpose,
            "allowed": bool(required) and not blocking,
            "required": list(required),
            "blocking": blocking,
        }
    return {
        "contract": CONTRACT_VERSION,
        "as_of": _cn(as_of).isoformat(),
        "purpose": purpose,
        "target_date": last_closed_session(as_of).isoformat(),
        "datasets": {name: reports[name].to_dict() for name in names},
        "decision": decision,
    }


def prompt_block(db: Any, *, as_of: datetime) -> str:
    """给 AI 的硬事实块：不可用的数据集必须显式说明，禁止补数/推测。"""
    report = assess_market(db, as_of=as_of, purpose="market_overview")
    lines = [f"--- 行情事实快照（{_cn(as_of).strftime('%Y-%m-%d %H:%M')} 北京）---"]
    for name in ("daily_k", "breadth", "index_futures", "margin", "etf_shares"):
        item = report["datasets"][name]
        cov = item["coverage"]
        coverage = ""
        if cov["valid"] is not None and cov["expected"] is not None:
            ratio = f"{cov['ratio'] * 100:.1f}%" if cov["ratio"] is not None else "--"
            coverage = f" 覆盖 {cov['valid']}/{cov['expected']}（{ratio}）"
        trade = f" 交易日{item['trade_date']}" if item["trade_date"] else ""
        lines.append(
            f"- {item['label']}: {item['status_label']}（{item['reason']}）{trade}{coverage}"
        )
    decision = report["decision"]
    if decision["allowed"]:
        lines.append("- 决策准入: 市场概览所需数据集齐全（日K+宽度）")
    else:
        blocked = "、".join(f"{b['dataset']}({b['reason']})" for b in decision["blocking"]) or "无必要依赖"
        lines.append(f"- 决策准入: 未放行（{blocked}）")
    lines.append(
        "判断纪律: 标为不可用/缺失/未知/过期/披露延迟的数据集，不得当作当日事实使用，"
        "禁止推测、外推或用昨日数据冒充今日；相关结论必须写明「数据未就绪」。"
    )
    return "\n".join(lines)


UNKNOWN_PROMPT_BLOCK = (
    "\n\n--- 行情事实快照 ---\n- 状态: 读取失败（未知）\n"
    "- 判断纪律: 本轮不得声称任何行情数据为当日完整数据；涉及数据时效时必须说明「数据未就绪」。"
)


def prompt_block_or_unknown(db: Any, *, as_of: datetime | None = None) -> str:
    """系统提示专用：连读取都失败时也必须给出显式「未知」块，不能静默跳过。

    静默跳过会让模型在没有任何数据就绪约束的情况下自由发挥（把昨日数据说成今日）。
    """
    try:
        return prompt_block(db, as_of=as_of or cn_now())
    except Exception as exc:  # noqa: BLE001 - 任何读取/判定失败都降级为显式未知
        logger.warning("[market-facts] 提示块生成失败: %s", type(exc).__name__)
        return UNKNOWN_PROMPT_BLOCK


def health_layers(db: Any, *, as_of: datetime, service: dict[str, Any] | None = None) -> dict[str, Any]:
    """后台服务 / 数据 / 决策三层健康；不改 `/api/health` 的存活语义。"""
    data = assess_market(db, as_of=as_of, purpose="display")
    overview = assess_market(db, as_of=as_of, purpose="market_overview")
    derivatives = assess_market(db, as_of=as_of, purpose="derivatives")
    leverage = assess_market(db, as_of=as_of, purpose="leverage")

    dataset_states = [v["status"] for v in data["datasets"].values()]
    if all(s == "available" for s in dataset_states):
        data_status, data_reason = "ok", "all_available"
    elif any(s == "available" for s in dataset_states):
        data_status, data_reason = "degraded", "partial_availability"
    else:
        data_status, data_reason = "unknown", "no_verified_dataset"

    service = service or {}
    checks = service.get("checks") or {}
    service_status = service.get("status")
    if service_status is None:
        service_status = "down" if any(v.get("status") == "down" for v in checks.values()) else (
            "degraded" if any(v.get("status") not in ("ok", None) for v in checks.values()) else "ok")

    layers = {
        "service": {"status": service_status, "checks": checks},
        "data": {"status": data_status, "reason": data_reason, "as_of": data["as_of"],
                 "datasets": data["datasets"]},
        "decision": {
            "status": "ok" if overview["decision"]["allowed"] else "blocked",
            "market_overview": overview["decision"],
            "derivatives": derivatives["decision"],
            "leverage": leverage["decision"],
            "liveness_probe_unchanged": True,
        },
    }
    if service_status == "down":
        overall = "down"
    elif service_status == "ok" and data_status == "ok":
        overall = "ok"
    else:
        overall = "degraded"
    return {
        "status": overall,
        "contract": CONTRACT_VERSION,
        "as_of": data["as_of"],
        "target_date": data["target_date"],
        "layers": layers,
    }


def now_cn() -> datetime:
    return cn_now()
