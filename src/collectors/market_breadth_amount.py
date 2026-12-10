"""全市场**额口径**宽度采集（2026-12-10）—— 涨额占比 / 额价差 / TRIN_额 的数据底座。

## 为什么单独一个采集器

`market_breadth_daily` 的家数与成交量来自 PG `klines`（只有 volume，没有 amount），
所以过去只能算「票够不够多」，算不出「钱够不够多」。额口径需要**按涨跌方向汇总的成交额**。

数据源：TQ `get_market_data(period="1d", stock_list=[<=20], count=N)`，`Amount` 单位**万元**。
实测 10 只 ×250 根 = 0.14s，全市场 ~5500 只 ≈ 275 次调用 ≈ 1 分钟，可回补 250 天。

## 口径

- `up_amount`/`down_amount` 单位**元**（万元 ×1e4，与仓库"金额=元"一致）；
- 方向按**同一标的的前复权收盘价比较**（今收 > 昨收为涨），与家数口径同源思路；
- **只写已存在的宽度行**（行集由 klines 派生），不新建；
- 缺失/无 bar 的标的直接跳过，**绝不补 0**（0 会以真实成交额的身份进入占比）。
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Callable, Iterable, Sequence

logger = logging.getLogger(__name__)

BATCH_SIZE = 20
DEFAULT_DAYS = 250
JOB_KIND = "breadth_amount_daily"
JOB_LABEL = "全市场额口径宽度"

CALIBER = (
    "额口径：成交额按涨/跌方向汇总，单位元（TQ 日线 Amount 万元×1e4）；"
    "方向=今收>昨收（前复权）；涨额占比=涨额/(涨额+跌额)，额价差=涨额占比−涨家占比，"
    "TRIN_额=(涨家/跌家)/(涨额/跌额)，量价差=涨量占比−涨家占比。只覆盖已有宽度行的交易日。"
)


def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if out else None


def _norm_date(raw: Any) -> str:
    s = str(raw or "").strip().replace("-", "").replace("/", "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) >= 8 and s[:8].isdigit() else ""


def to_tq_code(symbol: str) -> str:
    """klines 的 symbol 一般已带 .SH/.SZ；缺后缀时按首位数字补（6→SH，其余→SZ）。"""
    raw = str(symbol or "").strip().upper()
    if "." in raw:
        return raw
    if not raw:
        return ""
    return f"{raw}.SH" if raw[0] == "6" else f"{raw}.SZ"


def load_universe(db, *, days: int = 5) -> list[str]:
    """取最近 `days` 天在 klines 里出现过的 CN 标的（与家数口径同一宇宙）。"""
    from sqlalchemy import text

    rows = db.execute(
        text(
            "SELECT DISTINCT symbol FROM klines "
            "WHERE period='1d' AND market='CN' AND ts >= :start"
        ),
        {"start": date.today() - timedelta(days=int(days) * 2 + 5)},
    ).fetchall()
    return sorted({str(r[0]) for r in rows if r[0]})


def fetch_amount_series(
    symbols: Sequence[str],
    *,
    days: int = DEFAULT_DAYS,
    batch_size: int = BATCH_SIZE,
    fetcher: Callable[[list[str], int], dict] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """拉每只标的的日线（Close + Amount）→ {symbol: [{date, close, amount_yuan}]}。"""
    if fetcher is None:
        from marketdata.vendors.tq import tq_rpc

        def fetcher(codes: list[str], count: int) -> dict:  # noqa: ANN001
            return tq_rpc(
                "get_market_data",
                {"stock_list": codes, "period": "1d", "count": int(count)},
                timeout=40,
            )

    out: dict[str, list[dict[str, Any]]] = {}
    codes = [to_tq_code(s) for s in symbols]
    codes = [c for c in codes if c]
    for i in range(0, len(codes), batch_size):
        batch = codes[i : i + batch_size]
        try:
            payload = fetcher(batch, int(days))
        except Exception as e:  # noqa: BLE001 - 单批失败不影响其它批
            logger.warning("[breadth-amount] 批次失败 %s..: %s", batch[:1], e)
            continue
        if not isinstance(payload, dict):
            continue
        for code in batch:
            node = payload.get(code)
            if not isinstance(node, dict):
                continue
            dates = node.get("Date") or []
            closes = node.get("Close") or []
            amounts = node.get("Amount") or []
            rows: list[dict[str, Any]] = []
            for j, raw_date in enumerate(dates):
                d = _norm_date(raw_date)
                if not d:
                    continue
                close = _num(closes[j]) if j < len(closes) else None
                amt = _num(amounts[j]) if j < len(amounts) else None
                rows.append({"date": d, "close": close, "amount_yuan": (amt * 1e4) if amt else None})
            if rows:
                out[code] = rows
    return out


def aggregate_daily_amounts(
    series: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, float | None]]:
    """逐标的判方向 → 逐日汇总 {date: {up_amount, down_amount}}（单位元）。"""
    daily: dict[str, dict[str, float]] = {}
    counted: dict[str, dict[str, int]] = {}
    for _code, rows in series.items():
        prev_close: float | None = None
        for row in rows:
            close = row.get("close")
            amt = row.get("amount_yuan")
            d = row["date"]
            if close is None:
                continue
            if prev_close is not None and amt:
                bucket = daily.setdefault(d, {"up": 0.0, "down": 0.0})
                cnt = counted.setdefault(d, {"up": 0, "down": 0})
                if close > prev_close:
                    bucket["up"] += amt
                    cnt["up"] += 1
                elif close < prev_close:
                    bucket["down"] += amt
                    cnt["down"] += 1
            prev_close = close

    out: dict[str, dict[str, float | None]] = {}
    for d, v in daily.items():
        cnt = counted.get(d) or {"up": 0, "down": 0}
        # 一侧没有贡献标的 ≠ 该侧成交额为 0：写 NULL（0 会被当成真实成交额参与占比/TRIN）
        out[d] = {
            "up_amount": v["up"] if cnt["up"] else None,
            "down_amount": v["down"] if cnt["down"] else None,
        }
    return out


def sync_breadth_amount(
    *,
    days: int = DEFAULT_DAYS,
    symbols: Sequence[str] | None = None,
    fetcher: Callable[[list[str], int], dict] | None = None,
    session_factory=None,
) -> dict:
    """把额口径写进 `market_breadth_daily`（只 UPDATE 已有行）。"""
    from sqlalchemy import text

    if session_factory is None:
        from src.db.session import SessionLocal as session_factory  # type: ignore[assignment]

    sess = session_factory()
    try:
        universe = list(symbols) if symbols is not None else load_universe(sess)
        if not universe:
            return {"ok": False, "reason": "klines 里取不到标的宇宙", "symbols": 0}
        series = fetch_amount_series(universe, days=days, fetcher=fetcher)
        daily = aggregate_daily_amounts(series)
        if not daily:
            return {"ok": False, "reason": "上游无成交额数据", "symbols": len(universe)}

        matched = 0
        missing: list[str] = []
        for d, vals in sorted(daily.items()):
            res = sess.execute(
                text(
                    "UPDATE market_breadth_daily SET up_amount = :u, down_amount = :d "
                    "WHERE trade_date = :td"
                ),
                {"u": vals["up_amount"], "d": vals["down_amount"], "td": d},
            )
            if res.rowcount:
                matched += 1
            else:
                missing.append(d)
        sess.commit()
    finally:
        sess.close()

    return {
        "ok": matched > 0,
        "symbols": len(universe),
        "fetched_codes": len(series),
        "days_with_amount": len(daily),
        "matched": matched,
        "missing_days": missing[:10],
        "missing_count": len(missing),
        "source": "tq:1d:Amount",
        "caliber": CALIBER,
    }


def run_job(*, days: int = 30) -> dict:
    """cron 入口（交易日 18:35，先于 18:40 的宽度序列计算）。"""
    from src.core.jobs import jobs
    from src.core.trade_phase import cn_now
    from src.core.trading_calendar import is_trading_day

    if not is_trading_day(cn_now().date()):
        return {"ok": True, "skipped": "non_trading_day"}
    job_id, is_new = jobs.create(JOB_KIND, JOB_LABEL)
    if not is_new:
        logger.warning("[breadth-amount] 同类任务在跑，跳过本轮（job=%s）", job_id)
        return {"ok": True, "skipped": "in_flight", "job_id": job_id}
    try:
        jobs.start(job_id, "fetching")
        out = sync_breadth_amount(days=days)
    except Exception as e:  # noqa: BLE001
        jobs.fail(job_id, str(e))
        logger.exception("额口径宽度采集异常: %s", e)
        return {"ok": False, "error": str(e), "job_id": job_id}
    jobs.finish(job_id, out, context="额口径宽度: ")
    return {**out, "job_id": job_id}
