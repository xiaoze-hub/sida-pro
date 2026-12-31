"""A 股交易日、竞价和盘中时段。周末和交易所公告休市日均不开市。

交易日表与预测服务同源，见 cn_exchange_days.py。2028 年暂用预估表，正式公告后更新。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from src.core.cn_exchange_days import ESTIMATED_YEARS, TradingCalendarError, is_exchange_day

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _to_date(d: date | datetime | str) -> date:
    if isinstance(d, str):
        return datetime.strptime(d[:10], "%Y-%m-%d").date()
    if isinstance(d, datetime):
        return d.date()
    return d


def is_trading_day(d: date | datetime | str) -> bool:
    """判断指定日期是否为 A 股交易日。无效日期字符串返回 False，未覆盖年份抛 TradingCalendarError。"""
    try:
        day = _to_date(d)
    except ValueError:
        return False
    return is_exchange_day(day)


def add_trading_days(start: date | datetime | str, n: int) -> date:
    """从 start 起算 n 个 A 股交易日, 返回第 n 个交易日的日期。

    关键修正(S6, 2026-08-23): 原实现仅按 weekday()<5 计数, 忽略法定节假日 + 调休补班,
    导致评估窗口错位。本函数基于 is_trading_day 的判定严格走法定交易日历。

    Args:
        start: 起始日期(包含, n<=0 时返回 start 本身)
        n: 交易日数(>=0)

    Returns:
        第 n 个交易日的 date
    """
    start = _to_date(start)

    if n <= 0:
        return start

    cur = start
    added = 0
    # 兜底上限: 防止 n 异常大时死循环(一年 250 个交易日, 8 倍冗余)
    max_iter = max(365 * 8, n * 8) + 30
    iters = 0
    while added < n and iters < max_iter:
        iters += 1
        cur = cur + timedelta(days=1)
        if is_trading_day(cur):
            added += 1
    return cur


def next_trading_day(d: date | datetime | str) -> date:
    """返回 d 之后的下一个 A 股交易日(d 本身是交易日时返回 d+1 起算的下一个交易日; 不含 d)."""
    d = _to_date(d)
    cur = d
    while True:
        cur = cur + timedelta(days=1)
        if is_trading_day(cur):
            return cur


def prev_trading_day(d: date | datetime | str) -> date:
    """返回 d 之前的最近一个 A 股交易日(d 本身是交易日时返回前一个交易日; 不含 d)."""
    d = _to_date(d)
    cur = d
    while True:
        cur = cur - timedelta(days=1)
        if is_trading_day(cur):
            return cur


def trading_days_between(
    start: date | datetime | str,
    end: date | datetime | str,
    inclusive: bool = False,
) -> int:
    """计算严格开区间 (start, end) 之间的 A 股交易日数量(默认不含 start, 不含 end)。

    Args:
        start: 起始日期(不含)
        end: 截止日期(不含, 默认)
        inclusive: 是否包含 end 这一天(默认 False)

    Returns:
        交易日数量
    """
    start = _to_date(start)
    end = _to_date(end)

    if end <= start:
        return 0
    # 严格 (start, end) 开区间: 第一天 = start + 1
    cur = start + timedelta(days=1)
    cnt = 0
    while cur < end:
        if is_trading_day(cur):
            cnt += 1
        cur = cur + timedelta(days=1)
    if inclusive and is_trading_day(end):
        cnt += 1
    return cnt


# ── 盘中时段判定(W2.6/B6, 2026-09-09) ───────────────────────────────────────
_AUCTION_WINDOW: tuple[time, time] = (time(9, 15), time(9, 25))
_SESSIONS: tuple[tuple[time, time], ...] = (
    (time(9, 30), time(11, 30)),
    (time(13, 0), time(15, 0)),
)


def _cn_now(now: datetime | None) -> datetime:
    """归一到 Asia/Shanghai; naive 视为上海墙上时间(便于单测注入)。"""
    if now is None:
        return datetime.now(_CN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=_CN_TZ)
    return now.astimezone(_CN_TZ)


def is_auction_time(now: datetime | None = None) -> bool:
    """是否处于 A 股集合竞价时段(9:15-9:25, 含端点)且为交易日。"""
    n = _cn_now(now)
    if not is_trading_day(n.date()):
        return False
    start, end = _AUCTION_WINDOW
    return start <= n.time() <= end


def is_trading_session(now: datetime | None = None) -> bool:
    """是否处于 A 股连续竞价时段(9:30-11:30 / 13:00-15:00, 含端点)且为交易日。"""
    n = _cn_now(now)
    if not is_trading_day(n.date()):
        return False
    t = n.time()
    return any(s <= t <= e for s, e in _SESSIONS)


def trading_day_anchor(d: date | datetime | str) -> date:
    """返回 d 所属的"数据交易日": d 是交易日取 d, 否则取最近上一个交易日。

    "当日数据池"类查询(如竞价异动)在周末/节假日没有新数据, 应回看最近
    一个完整交易日的数据, 而不是返回空池。
    """
    d = _to_date(d)
    if is_trading_day(d):
        return d
    return prev_trading_day(d)


def cn_workbench_clock(now: datetime | None = None) -> dict[str, str]:
    """Return A-share workbench phase and research dates from the exchange calendar."""
    local = _cn_now(now)
    today = local.date()
    trade_day = trading_day_anchor(today)
    clock = local.time()
    auction_start, auction_result = _AUCTION_WINDOW
    (open_morning, close_morning), (open_afternoon, close_afternoon) = _SESSIONS

    if trade_day != today:
        phase, label = "after_hours", "休市 · 回看最近交易日"
    elif clock < auction_start:
        phase, label = "premarket", "盘前准备"
    elif clock < time(9, 20):
        phase, label = "auction", "集合竞价 · 可撤单"
    elif clock < auction_result:
        phase, label = "auction", "集合竞价 · 不可撤单"
    elif clock < open_morning:
        phase, label = "auction", "竞价结果 · 等待开盘"
    elif close_morning <= clock < open_afternoon:
        phase, label = "intraday", "午间休市"
    elif clock < close_afternoon:
        phase, label = "intraday", "连续交易"
    else:
        phase, label = "after_hours", "已收盘"

    # A completed session does not guarantee an individual source has published its daily data.
    completed = trade_day if phase == "after_hours" else prev_trading_day(trade_day)
    return {
        "phase": phase,
        "phase_text": f"{label}（交易日历预估）" if today.year in ESTIMATED_YEARS else label,
        "trade_date": trade_day.isoformat(),
        "latest_completed_date": completed.isoformat(),
        "observed_at": local.isoformat(),
    }


def cache_day() -> str:
    """当前自然日 ISO 字符串(缓存/存档键用, Asia/Shanghai 日期)。

    P0(2026-09-18): 原实现挂在 dark_flow._cache_day, 被 tick_archive 反向 import,
    形成 dark_flow ↔ tick_archive 循环依赖。收口到本模块(纯日期工具, 无业务依赖),
    两边都改为 import 本函数。必须用 CST 日期 —— UTC 宿主 date.today() 在晚间会错位。
    """
    return datetime.now(_CN_TZ).date().isoformat()
