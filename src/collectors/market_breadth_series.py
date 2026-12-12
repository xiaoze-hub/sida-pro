"""市场广度日序列 —— 从 PG klines 自算并落库（零网关配额）。

为什么自算而不是"每天抓快照攒"：
    1. 本库 `klines` 已有**全市场深历史**（实测 2026-09-21 及以前每日约 5480 只标的），
       一次 SQL 即可回溯任意长度；而 TQ `pricevol`（`tq.breadth` 的数据源）只有
       **当日快照**，攒不出历史基线。
    2. 广度指标（ADL/ADR/ARMS/BTI/MCL/STIX）与"情绪温度"依赖历史分位，
       样本 < 20 不给分位（见 `src/core/market_breadth.py`）。

指标定义与口径纪律见 `src/core/market_breadth.py`（**自研口径**，非通达信客户端公式，
数值可能与客户端同名指标有差异；对外展示须保留 `caliber` 标注）。

单位：家数=只；成交量=股（与 `klines.volume` 同源，**不做换算**，避免引入误差）。
多源去重：同一 (symbol, 交易日) 多源并存时取优先级 `tq > tencent > sina > 其它`，
防止同一天同一票被两只源重复计数（库口径铁律）。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text

from src.core.market_breadth import (
    BreadthBar,
    compute_series_with_percentile,
    latest_summary,
)

logger = logging.getLogger(__name__)

TABLE = "market_breadth_daily"
DEFAULT_DAYS = 260
#: 标的数少于此的交易日视为"当日数据未收全"，**不落库**（避免污染分位基线）。
MIN_FULL_DAY_SYMBOLS = 1000

_INSERT_COLS: tuple[str, ...] = (
    "trade_date", "up_count", "down_count", "flat_count", "up_volume", "down_volume",
    "adl", "adr", "arms", "bti", "bti_thrust", "mcl", "mcl_summation", "stix",
    "up_ratio", "sentiment_score", "symbols", "source",
    # 2026-12-10 额口径（迁移 257）：由 market_breadth_amount 采集器先写入，
    # 这里读取后并入 BreadthBar 再一起计算/落库，缺失保持 NULL。
    "up_amount", "down_amount", "up_amount_ratio", "amount_spread",
    "trin_amount", "up_volume_ratio", "volume_spread",
)
_UPDATE_COLS: tuple[str, ...] = tuple(c for c in _INSERT_COLS if c != "trade_date")


def _is_pg() -> bool:
    from src.db.dialect import is_postgres

    return bool(is_postgres())


def _day_expr(col: str = "ts") -> str:
    """双方言"取日期"表达式。"""
    return f"({col} AT TIME ZONE 'Asia/Shanghai')::date" if _is_pg() else f"date({col})"


def load_bars_from_pg(db, *, days: int = DEFAULT_DAYS, now=None) -> list[BreadthBar]:
    """取近 `days` 个交易日的全市场涨跌家数与涨/跌成交量。

    起始日期在 Python 侧算好再传参（双方言日期算术写法不同，避免拼接出错）。
    「今天」取**北京时间**（不是宿主墙钟/UTC）：UTC 机器在 00:00~08:00 之间算出来的
    窗口会少一天，这条 SQL 又是每日一次的重活，少一天就少一根 bar。
    """
    from src.core.signal_summary import now_cn

    d = _day_expr()
    # 交易日→自然日按 1.7 倍估(含长假), 再多给 30 天缓冲; 窗口越小查询越轻(实测过宽的
    # 窗口会触发 PG statement timeout)。
    lookback_calendar_days = int(int(days) * 1.7) + 30
    start = now_cn(now).date() - timedelta(days=lookback_calendar_days)
    # 用时间戳下界让 TimescaleDB 能按 chunk 裁剪；对列做 ::date 会退化成全表扫描。
    from datetime import datetime as _dt, time as _time

    from src.core.trade_phase import CN_TZ

    start_ts = _dt.combine(start, _time.min, CN_TZ)
    sql = text(
        f"""
WITH dedup AS (
  SELECT symbol, {d} AS td, close, volume,
         row_number() OVER (
             PARTITION BY symbol, {d}
             ORDER BY CASE source
                        WHEN 'tq' THEN 1 WHEN 'tencent' THEN 2 WHEN 'sina' THEN 3
                        ELSE 9 END
         ) AS rn
  FROM klines
  WHERE period = '1d' AND market = 'CN' AND {d} >= :start_date
),
clean AS (SELECT symbol, td, close, volume FROM dedup WHERE rn = 1),
seq AS (
  SELECT symbol, td, close, volume,
         lag(close) OVER (PARTITION BY symbol ORDER BY td) AS prev_close
  FROM clean
)
SELECT CAST(td AS TEXT) AS trade_date,
       SUM(CASE WHEN close > prev_close THEN 1 ELSE 0 END) AS up_count,
       SUM(CASE WHEN close < prev_close THEN 1 ELSE 0 END) AS down_count,
       SUM(CASE WHEN close = prev_close THEN 1 ELSE 0 END) AS flat_count,
       COALESCE(SUM(CASE WHEN close > prev_close THEN volume ELSE 0 END), 0) AS up_volume,
       COALESCE(SUM(CASE WHEN close < prev_close THEN volume ELSE 0 END), 0) AS down_volume
FROM seq
WHERE prev_close IS NOT NULL AND close IS NOT NULL AND close > 0
GROUP BY td
ORDER BY td
"""
    )
    try:
        # 这是**每日一次**的全市场重活(250 交易日 × 5000+ 标的), 显式放宽本会话超时;
        # 用完立刻复位, 避免污染连接池里的其他查询。
        _set_timeout(db, "600s")
        try:
            rows = db.execute(sql, {"start_date": start_ts}).fetchall()
        finally:
            _set_timeout(db, "0")
    except Exception as exc:  # noqa: BLE001
        logger.warning("market_breadth: 读取 klines 失败: %s", exc)
        return []
    bars: list[BreadthBar] = []
    for r in rows:
        td = str(r[0])[:10]
        bars.append(
            BreadthBar(
                trade_date=td,
                up=int(r[1] or 0),
                down=int(r[2] or 0),
                flat=int(r[3] or 0),
                up_volume=float(r[4] or 0.0),
                down_volume=float(r[5] or 0.0),
            )
        )
    return bars


def _set_timeout(db, value: str) -> None:
    """双方言设置本会话 statement_timeout(失败不影响主流程)。"""
    try:
        if _is_pg():
            db.execute(text(f"SET statement_timeout = '{value}'"))
        elif value != "0":
            db.execute(text(f"PRAGMA busy_timeout = {int(float(value.rstrip('s')) * 1000)}"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("market_breadth: set timeout failed: %s", exc)


def _load_stored_bars(db, *, days: int = DEFAULT_DAYS) -> list[BreadthBar]:
    """从落库表读已有序列(毫秒级, 供 chat 工具/API 使用)。

    ⚠️ chat 工具**绝不能**走 load_bars_from_pg 那条重查询(会卡住对话), 一律走这里。
    """
    sql = text(
        "SELECT trade_date, up_count, down_count, flat_count, up_volume, down_volume, "
        "       up_amount, down_amount "
        f"FROM {TABLE} ORDER BY trade_date DESC LIMIT :lim"
    )
    rows = db.execute(sql, {"lim": int(days)}).fetchall()
    bars = [
        BreadthBar(
            trade_date=str(r[0])[:10],
            up=int(r[1] or 0),
            down=int(r[2] or 0),
            flat=int(r[3] or 0),
            up_volume=float(r[4] or 0.0),
            down_volume=float(r[5] or 0.0),
            up_amount=None if r[6] is None else float(r[6]),
            down_amount=None if r[7] is None else float(r[7]),
        )
        for r in rows
    ]
    bars.reverse()
    return bars


def _split_complete(bars: list[BreadthBar]) -> tuple[list[BreadthBar], int, int]:
    """按"相对近期中位"判定收全日，返回 (收全日列表, 中位标的数, 阈值)。

    固定阈值(如 1000)太松: 当日数据可能只收到 2000~3000 只(交易所/采集器还在补),
    却比 1000 大, 会被当成完整日**污染分位基线**。故用 `max(MIN_FULL_DAY_SYMBOLS,
    近期中位 × 0.8)`, 自动适配市场标的数变化。
    """
    totals = sorted(b.up + b.down + b.flat for b in bars)
    if not totals:
        return [], 0, MIN_FULL_DAY_SYMBOLS
    median = totals[len(totals) // 2]
    threshold = max(MIN_FULL_DAY_SYMBOLS, int(median * 0.8))
    return [b for b in bars if (b.up + b.down + b.flat) >= threshold], median, threshold


def sync_breadth_series(
    db, *, days: int = DEFAULT_DAYS,
    verified_bar: BreadthBar | None = None,
    fresh_amounts: dict[str, dict[str, float | None]] | None = None,
) -> dict[str, Any]:
    """自算并落库。返回 {ok, bars, written, skipped_thin, skipped_no_volume, last_date}。

    数据不足时如实返回 `ok=False`（**不伪造**）；未收全的交易日跳过并计数。
    """
    from src.db.dialect import acquire_write, upsert_sql

    if verified_bar is not None:
        # 目标日的金额和家数必须来自同一批，不从已存目标行借额；不改写任何历史日。
        history = _load_stored_bars(db, days=days + 1)
        bars = [b for b in history if b.trade_date < verified_bar.trade_date][-days:] + [verified_bar]
    else:
        bars = load_bars_from_pg(db, days=days)
        if not bars:
            return {"ok": False, "reason": "no_data", "bars": 0, "written": 0}
        # klines 只有 volume：把额口径采集器先写进表的 up/down_amount 并进来再算指标。
        # 不并的话每次重算都会把额口径派生列冲成 NULL。
        amounts = {
            str(r[0])[:10]: (r[1], r[2])
            for r in db.execute(
                text(
                    "SELECT trade_date, up_amount, down_amount FROM market_breadth_daily "
                    "WHERE up_amount IS NOT NULL OR down_amount IS NOT NULL"
                )
            ).fetchall()
        }
        # 尚未建行的新交易日也在同一笔 UPSERT 写入金额和派生值。
        for day, values in (fresh_amounts or {}).items():
            amounts[day] = (values["up_amount"], values["down_amount"])
        if amounts:
            merged: list[BreadthBar] = []
            for b in bars:
                up_a, down_a = amounts.get(b.trade_date, (None, None))
                merged.append(
                    BreadthBar(
                        trade_date=b.trade_date, up=b.up, down=b.down, flat=b.flat,
                        up_volume=b.up_volume, down_volume=b.down_volume,
                        up_amount=None if up_a is None else float(up_a),
                        down_amount=None if down_a is None else float(down_a),
                    )
                )
            bars = merged
    rows = compute_series_with_percentile(bars)

    sql = text(upsert_sql(TABLE, _INSERT_COLS, ["trade_date"], list(_UPDATE_COLS)))
    lock = acquire_write()
    written = skipped_thin = amount_days = 0
    last_amount_date = None
    last_date = ""
    try:
        for bar, row in zip(bars, rows):
            if verified_bar is not None and bar is not verified_bar:
                continue
            total = bar.up + bar.down + bar.flat
            if total < MIN_FULL_DAY_SYMBOLS:
                skipped_thin += 1
                continue
            params = {
                "trade_date": bar.trade_date,
                "up_count": bar.up,
                "down_count": bar.down,
                "flat_count": bar.flat,
                "up_volume": bar.up_volume,
                "down_volume": bar.down_volume,
                "adl": row["adl"],
                "adr": row["adr"],
                "arms": row["arms"],
                "bti": row["bti"],
                "bti_thrust": 1 if row["bti_thrust"] else 0,
                "mcl": row["mcl"],
                "mcl_summation": row["mcl_summation"],
                "stix": row["stix"],
                "up_ratio": row["up_ratio"],
                "sentiment_score": row.get("sentiment_score"),
                "symbols": total,
                "source": "pg_klines",
                "up_amount": row.get("up_amount"),
                "down_amount": row.get("down_amount"),
                "up_amount_ratio": row.get("up_amount_ratio"),
                "amount_spread": row.get("amount_spread"),
                "trin_amount": row.get("trin_amount"),
                "up_volume_ratio": row.get("up_volume_ratio"),
                "volume_spread": row.get("volume_spread"),
            }
            db.execute(sql, params)
            written += 1
            last_date = bar.trade_date
            if last_date in (fresh_amounts or {}) and row.get("up_amount_ratio") is not None:
                amount_days += 1
                last_amount_date = last_date
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        lock.release()
    return {
        "ok": True,
        "bars": len(bars),
        "written": written,
        "skipped_thin": skipped_thin,
        "last_date": last_date,
        "fresh_amount_days": amount_days,
        "last_amount_date": last_amount_date,
    }


def latest_with_percentile(db, *, days: int = DEFAULT_DAYS, now=None) -> dict[str, Any]:
    """最新一日广度 + 各指标历史分位（API / AI 工具用）。

    读**落库表**而非重算（毫秒级）：重算要在 5000+ 标的上跑 250 交易日窗口，
    会把 chat 对话卡住（实测过重会触发 PG statement timeout）。表由每日
    `sync_breadth_series` 维护，分位在内存里按表内序列算。

    2026-11-10 时效修复：返回体里带上 `expected`（最近交易日）/`stale`/
    `is_today`/`lag_trading_days`/`freshness`，由 `resolve_freshness` 按
    **该行真实 trade_date** 判定；日历不可用时这些字段为 None（不猜今日）。
    """
    bars = _load_stored_bars(db, days=days)
    if not bars:
        return {"ok": False, "reason": "no_data", "hint": "尚未生成本表数据(需先跑 sync_breadth_series)"}
    complete_bars, median, threshold = _split_complete(bars)
    last = bars[-1]
    last_total = last.up + last.down + last.flat
    complete = last_total >= threshold
    # 分位基线只含"收全日"; 最新一日若未收全, 仍追加进来算出它自己的指标与分位
    # （追加在末尾不影响前面各日已算好的分位），但会通过 complete=False 显式告知。
    series = list(complete_bars)
    if not complete or not series or series[-1].trade_date != last.trade_date:
        series = series + [last] if series else bars
    out = latest_summary(series or bars)
    if not out.get("ok", True):
        return {"ok": False, "reason": out.get("reason", "no_data")}
    out["ok"] = True
    out["symbols"] = last_total
    out["complete"] = complete
    out["median_symbols"] = median
    out["complete_threshold"] = threshold

    from src.core.signal_summary import resolve_freshness

    fresh = resolve_freshness(out.get("trade_date"), now=now)
    out["expected"] = fresh["expected"]
    out["stale"] = fresh["stale"]
    out["is_today"] = fresh["is_today"]
    out["lag_trading_days"] = fresh["lag_trading_days"]
    out["freshness"] = fresh
    return out


# ── 文本渲染（chat 工具出口用；纯函数便于测试）──────────────────────────

_METRIC_LABELS: tuple[tuple[str, str, str], ...] = (
    ("adl", "ADL 腾落", ""),
    ("adr", "ADR 涨跌比率", ""),
    ("arms", "ARMS 阿姆氏(TRIN)", ""),
    ("bti", "BTI 广量冲力", ""),
    ("mcl", "MCL 麦克连", ""),
    ("stix", "STIX 指数平滑广量", ""),
)


def _fmt_metric(value: Any, pct: Any) -> str:
    if value is None:
        return "—"
    s = f"{float(value):,.2f}" if abs(float(value)) >= 1000 else f"{float(value):.2f}"
    return f"{s} (分位 {pct:.0f})" if pct is not None else f"{s} (分位不足)"


def render_text(summary: dict[str, Any]) -> str:
    """把 latest_with_percentile() 的结果渲染成 chat 文本。数据缺失一律显示"—"。"""
    if not summary or not summary.get("ok"):
        return ""
    up = int(summary.get("up") or 0)
    down = int(summary.get("down") or 0)
    flat = int(summary.get("flat") or 0)
    total = int(summary.get("symbols") or (up + down + flat))
    score = summary.get("sentiment_score")
    lines = [
        # 「数据日期」是**显式标签**：下游（market.sentiment 信封）只认显式标注的日期，
        # 不抓正文里任意日期（2026-11-10 时效审计）。
        f"📊 市场广度·情绪温度（数据日期 {summary.get('trade_date') or '未知'}）",
        f"· 涨跌家数：上涨 {up} / 下跌 {down} / 平盘 {flat}（共 {total} 只）",
        f"· 情绪温度：{score if score is not None else '—'}/100（各指标历史分位均值）",
    ]
    for key, label, _unit in _METRIC_LABELS:
        val = summary.get(key)
        pct = summary.get(f"{key}_pct")
        if key == "mcl":
            summ = summary.get("mcl_summation")
            tail = f"，累计 {float(summ):,.2f}" if summ is not None else ""
            lines.append(f"· {label}：{_fmt_metric(val, pct)}{tail}")
        elif key == "bti":
            thrust = " ⚡thrust(广量冲力信号)" if summary.get("bti_thrust") else ""
            lines.append(f"· {label}：{_fmt_metric(val, pct)}{thrust}")
        else:
            lines.append(f"· {label}：{_fmt_metric(val, pct)}")
    lines.append(f"· 样本：近 {summary.get('bars_used', '?')} 个交易日")
    fresh = summary.get("freshness") or {}
    if fresh and not fresh.get("usable_for_today"):
        # 2026-11-10 时效审计：只要不是「今日已收盘且代码核验通过」，就当场写清——
        # 包括盘中快照（未收盘，会变）、昨收（前日）、历史、日历不可用。
        lines.insert(1, f"· ⏳ 时效：{fresh.get('note') or '基准日无法判定'}")
    if not summary.get("complete", True):
        lines.append("· ⚠️ 该交易日标的数偏少（数据未收全），涨跌家数仅供参考")
    lines.append(
        "注：广度指标为**自研口径**（教科书定义），非通达信客户端同名公式，数值可能有差异；"
        "显示『—』= 当日不可算或历史样本不足 20，**不是 0**。"
    )
    return "\n".join(lines)