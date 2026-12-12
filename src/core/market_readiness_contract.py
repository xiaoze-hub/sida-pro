"""境内市场单项事实在指定时点的就绪判定。无 I/O，不推算目标日，不读取墙钟。

消费方按用途独立列出必要依赖，逐项传入同一 as_of 和各自已核验的目标交易日。
例如宽度家数不证明有成交额，ETF 份额不代表净申购，期指持仓不能代替贴水。
仅当所需依赖非空且每项 decision_allowed 才允许该用途决策；示例见同名测试。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from math import isfinite
from typing import Literal, TypeGuard, cast, get_args
from zoneinfo import ZoneInfo

from src.core.caliber import DIRECTION_TICK, Caliber, CaliberTag, CaliberViolationError, require_directional
from src.core.trading_calendar import TradingCalendarError, is_trading_day, is_trading_session

_CN = ZoneInfo("Asia/Shanghai")

Dataset = Literal["daily_k", "breadth", "etf_shares", "margin", "index_futures", "main_intent"]
Purpose = Literal["display", "decision"]
Status = Literal["missing", "partial", "unknown", "delayed_disclosure", "stale", "available"]


@dataclass(frozen=True)
class MarketDependency:
    """由消费方独立指定；实际快照的同名字段必须来自上游，不得照抄需求。"""

    dataset: Dataset
    source: str
    caliber: str


@dataclass(frozen=True, kw_only=True)
class MarketSnapshot:
    """一项指标、一种口径、同一批次的回执；不是对整张表或 HTTP 请求的背书。

    verified 只能由可信适配器根据源日期、来源口径、批次、去重后的有效单元及独立
    分母等证据给出；未知不能补 True。verified_for 是核验支持的最高用途。
    collected_at / visible_at 是本版证据的采集时间 / 系统首次可用时间（均带时区），
    后者不是供应商预告发布时间。latest_revision 指截至 as_of 已知的最新修订号，
    不可用今天的修订倒推历史，也不能照抄格式版本或无依据地补 0。

    无回执传 None。pending 须有针对该交易日的明确待披露证据，不能从空响应或
    T+1 惯例猜测；与已核实的空结果一样，时间指状态回执本身，不能伪造数据行。
    """

    dependency: MarketDependency
    trade_date: date | None
    collected_at: datetime | None
    visible_at: datetime | None
    valid_count: int | None
    expected_count: int | None
    revision: int | None
    latest_revision: int | None
    disclosure: Literal["published", "pending", "unknown", "failed"]
    verified: bool = False
    verified_for: Purpose = "display"
    direction_semantics: str | None = None


@dataclass(frozen=True)
class Readiness:
    status: Status
    reason: str
    purpose: Purpose

    @property
    def decision_allowed(self) -> bool:
        return self.purpose == "decision" and self.status == "available"


def count_observed_numbers(values: Iterable[object]) -> int | None:
    """已校验范围、单位和身份的原生数字：零计入，None 缺项，坏值令覆盖未知。"""
    count = 0
    for value in values:
        if value is None:
            continue
        if type(value) is not int and not (type(value) is float and isfinite(value)):
            return None
        count += 1
    return count


def _trading_day(day: date | None) -> TypeGuard[date]:
    if type(day) is not date:  # datetime 也是 date 子类；不得隐式截断。
        return False
    try:
        return is_trading_day(day)
    except TradingCalendarError:
        return False


def _cn_time(value: datetime | None) -> datetime | None:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    try:
        return value.astimezone(_CN)
    except (OverflowError, ValueError):
        return None


def _known(label: str) -> bool:
    return isinstance(label, str) and label.strip().casefold() not in {
        "", "unknown", "unverified", "none", "null", "n/a", "未知", "未核验", "无数据", "--",
    }


def _directional(snapshot: MarketSnapshot) -> bool:
    dep = snapshot.dependency
    tag = CaliberTag(cast(Caliber, dep.caliber), snapshot.direction_semantics or "", dep.source)
    try:
        require_directional(tag, "主力意图")
    except CaliberViolationError:
        return False
    return tag.source == "get_main_intent" and tag.direction_semantics == DIRECTION_TICK


def assess_market_readiness(
    required: MarketDependency,
    snapshot: MarketSnapshot | None,
    *,
    target_date: date | None,
    target_verified: bool,
    as_of: datetime,
    purpose: Purpose,
) -> Readiness:
    """target_verified 是独立交易日核验结果；本地日历只作否决，不可替代核验。

    日频口径仅收盘后可用；主力可在交易时段按逐笔判定，盘中版不能当收盘版。
    本函数不鉴别回执真伪，也不代替适配器对逐笔连续性、时效及供应商定稿的验证。
    """

    def unknown(reason: str) -> Readiness:
        return Readiness("unknown", reason, purpose)

    if purpose not in get_args(Purpose):
        return unknown("invalid_purpose")
    cut = _cn_time(as_of)
    if cut is None or target_verified is not True or not _trading_day(target_date):
        return unknown("target_unverified")
    if target_date > cut.date():
        return unknown("future_target")
    if snapshot is None or snapshot.verified is not True:
        return unknown("snapshot_unverified")
    if (
        required != snapshot.dependency
        or required.dataset not in get_args(Dataset)
        or not _known(required.source)
        or not _known(required.caliber)
    ):
        return unknown("dependency_mismatch")

    if snapshot.verified_for not in get_args(Purpose) or (
        purpose == "decision" and snapshot.verified_for != "decision"
    ):
        return unknown("purpose_not_verified")

    collected = _cn_time(snapshot.collected_at)
    visible = _cn_time(snapshot.visible_at)
    if collected is None or visible is None or not collected <= visible <= cut:
        return unknown("invalid_timeline")
    if snapshot.disclosure == "failed":
        return unknown("source_failed")
    day = snapshot.trade_date
    if not _trading_day(day) or day > target_date:
        return unknown("invalid_trade_date")
    close = datetime.combine(day, time(15), _CN)
    if required.dataset == "main_intent":
        if not _directional(snapshot):
            return unknown("invalid_directional_caliber")
        if collected < close:
            if collected.date() != day or not is_trading_session(collected):
                return unknown("outside_session")
            if cut >= close:
                return Readiness("stale", "intraday_only", purpose)
    elif collected < close:
        return unknown("before_close")

    valid, expected = snapshot.valid_count, snapshot.expected_count
    if type(valid) is not int or type(expected) is not int or expected <= 0 or not 0 <= valid <= expected:
        return unknown("invalid_coverage")
    revision, latest = snapshot.revision, snapshot.latest_revision
    if snapshot.disclosure == "pending":
        if (
            required.dataset in ("etf_shares", "margin", "index_futures")
            and day == target_date
            and valid == 0
            and revision is None
            and latest is None
        ):
            return Readiness("delayed_disclosure", "confirmed_pending", purpose)
        return unknown("invalid_pending")
    if snapshot.disclosure != "published":
        return unknown("disclosure_unverified")
    if required.dataset == "margin" and collected.date() == day:
        return unknown("before_t_plus_one")
    # 查实为空时本就没有数据版本；不能要求适配器伪造 revision=0。
    if day == target_date and valid == 0 and revision is None and latest is None:
        return Readiness("missing", "no_valid_units", purpose)
    if type(revision) is not int or type(latest) is not int or not 0 <= revision <= latest:
        return unknown("invalid_revision")
    if day < target_date:
        return Readiness("stale", "older_trade_date", purpose)
    if revision < latest:
        return Readiness("stale", "superseded", purpose)
    if valid == 0:
        return Readiness("missing", "no_valid_units", purpose)
    if valid < expected:
        return Readiness("partial", "incomplete_coverage", purpose)
    return Readiness("available", "complete", purpose)
