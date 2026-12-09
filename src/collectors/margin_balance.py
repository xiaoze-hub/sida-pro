"""两融余额（沪深两市合计）采集 —— 2026-12-09 替换已停更的 TQ `SC1`。

## 为什么换源

通达信 `SCJYVALUE` 的 `SC1`（两融余额）**客户端侧停更**：实测最后一条 2026-10-16，
库里 `market_sentiment_daily.margin_*` 停在 2026-09-22（281 行）。`SC25`（两融买入/卖出）
同样查不到数据。结果是「杠杆资金激进度」只能显示两个月前的读数。

## 新源与口径（已对拍，不是猜）

东财 `RPTA_RZRQ_LSHJ`（融资融券历史合计，`https://data.eastmoney.com/rzrq/` 同源）：

| 字段 | 含义 | 单位 |
|---|---|---|
| `DIM_DATE` | 交易日 | `YYYY-MM-DD 00:00:00` |
| `RZYE` | 融资余额 | 元 |
| `RQYE` | 融券余额 | 元 |
| `RZRQYE` | 融资融券余额合计 | 元 |

**对拍证据**：2026-09-22 `RZRQYE = 2,656,308,160,058` 元 = **265,630,816 万元**，
与 TQ `SC1` 落库值 `265,630,817 万元`（融资 262,635,659 + 融券 29,951,569，取整差 1）
一致 → 同口径，只是单位不同。

## 写入规则

- 只 **UPDATE** 已存在的 `market_sentiment_daily` 行（行集由 `SC3` 交易日骨架决定）：
  不新建「只有两融、其它情绪列全 NULL」的行，否则 20 日均值基线会被污染；
- 单位换算 元 → **万元**（与既有列语义一致，`SC1` 当年就是万元）；
- 缺失/0 → **不写**（保持 NULL），绝不用 0 冒充；
- 返回 matched/missing 计数，缺骨架行如实报告而不是静默补行。
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any, Callable, Sequence

logger = logging.getLogger(__name__)

REPORT_NAME = "RPTA_RZRQ_LSHJ"
API_BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REFERER = "https://data.eastmoney.com/rzrq/"
PAGE_SIZE = 500
DEFAULT_DAYS = 400
JOB_KIND = "margin_balance_daily"
JOB_LABEL = "两融余额每日采集"

CALIBER = (
    "口径：东财 RPTA_RZRQ_LSHJ（沪深两市融资融券合计，T+1 披露）；"
    "库内 `margin_fin_balance`/`margin_sec_balance` 单位为万元（元÷1e4）；"
    "只更新已有情绪行，缺骨架行不新建、缺失不补 0。"
)


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out else None


def _parse_row(row: dict) -> dict | None:
    raw_date = str(row.get("DIM_DATE") or "")[:10].replace("-", "")
    if len(raw_date) != 8 or not raw_date.isdigit():
        return None
    fin = _num(row.get("RZYE"))
    sec = _num(row.get("RQYE"))
    if fin is None and sec is None:
        return None
    return {
        "trade_date": raw_date,
        "fin_wan": (fin / 1e4) if fin else None,  # 元 → 万元
        "sec_wan": (sec / 1e4) if sec else None,
    }


def fetch_margin_history(
    *,
    days: int = DEFAULT_DAYS,
    end: date | None = None,
    fetcher: Callable[[dict], dict] | None = None,
) -> list[dict]:
    """拉取最近 `days` 个自然日的两融合计 → [{trade_date, fin_wan, sec_wan}] 升序。

    网络失败抛异常（由调用方决定是否 fail-closed），不返回「看起来正常」的空列表。
    """
    end_day = end or date.today()
    start_day = end_day - timedelta(days=int(days))
    out: list[dict] = []
    page = 1
    while page <= 10:  # 兜底上限：500×10 足够覆盖 400 天
        params = {
            "reportName": REPORT_NAME,
            "columns": "ALL",
            "pageSize": str(PAGE_SIZE),
            "pageNumber": str(page),
            "sortColumns": "DIM_DATE",
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
            "filter": f"(DIM_DATE>='{start_day.isoformat()}')(DIM_DATE<='{end_day.isoformat()}')",
        }
        if fetcher is not None:
            payload = fetcher(params)
        else:
            payload = _http_json(params)
        rows = ((payload or {}).get("result") or {}).get("data") or []
        if not rows:
            break
        for row in rows:
            parsed = _parse_row(row)
            if parsed:
                out.append(parsed)
        total_pages = ((payload.get("result") or {}).get("pages") or 1)
        if page >= int(total_pages or 1):
            break
        page += 1
    out.sort(key=lambda r: r["trade_date"])
    return out


def _http_json(params: dict) -> dict:
    url = API_BASE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Referer": REFERER}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def sync_margin_balance(
    *,
    days: int = DEFAULT_DAYS,
    rows: Sequence[dict] | None = None,
    fetcher: Callable[[dict], dict] | None = None,
    session_factory=None,
) -> dict:
    """把两融余额写进 `market_sentiment_daily`（只 UPDATE 已有行）。"""
    from sqlalchemy import text

    if rows is None:
        rows = fetch_margin_history(days=days, fetcher=fetcher)
    if session_factory is None:
        from src.db.session import SessionLocal as session_factory  # type: ignore[assignment]

    matched = 0
    missing: list[str] = []
    updated_rows = 0
    with session_factory() as sess:
        for row in rows:
            res = sess.execute(
                text(
                    "UPDATE market_sentiment_daily "
                    "SET margin_fin_balance = :fin, margin_sec_balance = :sec "
                    "WHERE market = 'CN' AND trade_date = :d"
                ),
                {"fin": row["fin_wan"], "sec": row["sec_wan"], "d": row["trade_date"]},
            )
            if res.rowcount:
                matched += 1
                updated_rows += int(res.rowcount)
            else:
                missing.append(row["trade_date"])
        sess.commit()

    if rows and matched == 0:
        return {
            "ok": False,
            "reason": "全部日期都找不到情绪骨架行（SC3 未覆盖该区间？），未写入任何数据",
            "fetched": len(rows),
            "matched": 0,
            "missing": missing[:10],
            "source": REPORT_NAME,
            "caliber": CALIBER,
        }
    return {
        "ok": True,
        "fetched": len(rows),
        "matched": matched,
        "updated_rows": updated_rows,
        "missing": missing[:10],
        "missing_count": len(missing),
        "source": REPORT_NAME,
        "caliber": CALIBER,
    }


def run_job(*, days: int = DEFAULT_DAYS) -> dict:
    """cron 入口（交易日 18:30）：补齐最近 `days` 天两融（T+1，重复写幂等）。"""
    from src.core.jobs import jobs
    from src.core.trade_phase import cn_now
    from src.core.trading_calendar import is_trading_day

    if not is_trading_day(cn_now().date()):
        return {"ok": True, "skipped": "non_trading_day", "matched": 0}
    job_id, is_new = jobs.create(JOB_KIND, JOB_LABEL)
    if not is_new:
        logger.warning("[margin] 同类任务在跑，跳过本轮（job=%s）", job_id)
        return {"ok": True, "skipped": "in_flight", "job_id": job_id}
    try:
        jobs.start(job_id, "fetching")
        out = sync_margin_balance(days=days)
    except Exception as e:  # noqa: BLE001
        jobs.fail(job_id, str(e))
        logger.exception("两融余额同步异常: %s", e)
        return {"ok": False, "error": str(e), "job_id": job_id}
    jobs.finish(job_id, out, context="两融余额: ")
    return {**out, "job_id": job_id}
