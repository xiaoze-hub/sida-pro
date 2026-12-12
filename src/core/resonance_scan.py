"""三指标共振判定 + 全市场扫描(2026-09-11, 老板"都做")。

三指标(全部用**我们自己的实现**, 非客户端复刻公式 —— 规避双源分叉):
  趋势 = GS策略(gs_state.trend_label(bars))  → G区/G信号 视为趋势对
  强度 = AI机构活跃度(ai_activity.eval_activity)          → >= 强势线 3.0 视为强度对
  资金 = 主力净流入(通达信 SUPAMO 批量, 万元→元)          → > 0 视为资金对

共振 = 三项全对; 接近共振 = 恰好两项(供梯度观察)。
口径注: ACT>=3 只作**共振条件**使用, 不改 GS 自身信号语义(校准: 独立门控会把
27~37 个信号砍到 1~16, 见 scripts/gs_calibration.py)。

数据: 通达信客户端批量(日线 get_market_data / 资金 SUPAMO 公式), 全市场约 1~2 分钟;
落库(迁移 v161)供页面/回看; 单票失败跳过不编造。

完整性契约(对齐公式引擎 tq_formula_batch, 审计钦定范本): `scan()` 返回体**永远**带
`chunks_failed` / `chunks_total` / `complete`(complete = chunks_failed == 0)。
全断(零数据) → `ok=False`; 部分失败 → `ok=True + complete=False + note 显式`
(消费方不得当全市场口径用)。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from src.core import thresholds as _thresholds

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")
_TABLE = "resonance_scan"
_BARS = 90          # 扫描用日线根数(BB0 需 28, 活跃度需 2; 90 富余)
_KLINE_CHUNK = 100  # 单次批量日线代码数(TDX get_market_data 实测单次上限 ~100 码, 超出静默截断)
# 完整性契约(对齐公式引擎 tq_formula_batch, 审计钦定范本): 返回体永远带
# `chunks_failed` / `chunks_total` / `complete`(complete = chunks_failed == 0);
# 全断(零数据) → ok=False; 部分失败 → ok=True + complete=False + note 显式。
# 不再用魔法阈值(_MAX_FAILED_CHUNK_RATIO=0.5)判全断 —— 那会把"只坏一半"当成功放过去。
_COLS = (
    "trade_date", "symbol", "name", "trend", "activity", "level",
    "fund_net", "hits", "resonance", "near", "close", "change_pct", "source", "created_at",
)


def _engine():
    from src.db.session import engine

    return engine


def _now() -> str:
    return datetime.now(_CST).isoformat(timespec="seconds")


def _tdx_code(symbol: str) -> str:
    s = (symbol or "").strip().upper()
    if "." in s:
        return s
    # 92 前缀优先判 BJ(920xxx 会先命中 "9"→SH, 同 to_tq_code 的历史坑)
    if s.startswith(("92", "4", "8")):
        return f"{s}.BJ"
    if s.startswith(("6", "9", "5")):
        return f"{s}.SH"
    return f"{s}.SZ"


def _num(v) -> float | None:
    if isinstance(v, (list, tuple)):
        v = v[-1] if v else None
    try:
        s = str(v).strip()
        return float(s) if s not in ("", "None", "null", "nan") else None
    except Exception:  # noqa: BLE001
        return None


# ── 共享判定(唯一真相源) ───────────────────────────────────────────────────
# stock_pool(按需 50 只) 与 resonance_scan(全市场) 必须同一套判定 —— 曾各自实现,
# 现统一到这里; 阈值改动只改这一处。
LEVEL_STRONG = "强"
LEVEL_WEAK = "弱"
LEVEL_NONE = "无"


def resonance_level(*, trend_zone_g: bool, activity: float | None, fund_net: float | None) -> tuple[str, int]:
    """共振级别(强/弱/无) + 得分(0-2): 趋势G区为门槛, 强度/资金各 1 分。

    与 stock_pool 口径一致: 强度=活跃度>=强势线3(或 level 大牛/强势), 资金=净流入>0;
    缺数据计 0 分(不猜)。
    """
    if not trend_zone_g:
        return LEVEL_NONE, 0
    score = 0
    if isinstance(activity, (int, float)) and activity >= _thresholds.strong_line():
        score += 1
    if isinstance(fund_net, (int, float)) and fund_net > 0:
        score += 1
    if score >= 2:
        return LEVEL_STRONG, 2
    if score == 1:
        return LEVEL_WEAK, 1
    return LEVEL_NONE, 0


def evaluate_one(bars: list[dict], fund_net: float | None) -> dict:
    """单票共振判定(纯函数)。

    Returns {trend, activity, level, fund_net, hits:[趋势,强度,资金], resonance, near}
    数据不足/缺失 → 对应项 False 并在 note 标注(不猜)。
    """
    from src.core.ai_activity import eval_activity
    from src.core.gs_state import trend_label

    trend = trend_label(bars) if bars else "无数据"
    act = eval_activity(bars) if bars else {}
    activity = act.get("activity") if isinstance(act, dict) else None
    level = act.get("level") if isinstance(act, dict) else None

    hit_trend = trend in ("G信号", "G区间")
    hit_strength = activity is not None and activity >= _thresholds.strong_line()
    hit_fund = fund_net is not None and fund_net > 0
    hits = [hit_trend, hit_strength, hit_fund]
    n = sum(1 for h in hits if h)
    lvl, _score = resonance_level(trend_zone_g=hit_trend, activity=activity, fund_net=fund_net)
    return {
        "trend": trend,
        "activity": activity,
        "level": level,
        "fund_net": fund_net,
        "hits": hits,
        "resonance": n == 3,
        "near": n == 2,
        "level3": lvl,
    }


def _stock_pool() -> list[tuple[str, str]]:
    """全 A 股池 [(TDX代码, 名称)](通达信本地, 无网络)."""
    from marketdata.vendors.tq import tq_rpc

    raw = tq_rpc("get_stock_list", {"market": "5", "list_type": 1}) or []
    out: list[tuple[str, str]] = []
    for x in raw:
        if not isinstance(x, dict):
            continue
        code = str(x.get("Code") or "").strip().upper()
        if code.endswith((".SH", ".SZ", ".BJ")):
            out.append((code, str(x.get("Name") or "")))
    return out


def _fetch_daily(codes: list[str], stats: dict | None = None) -> dict[str, list[dict]]:
    """通达信批量日线(前复权) → {code: bars}。分片, 单片失败跳过。

    诚实性审计 P0-2(2026-10-08): 过去每片 `except → continue` 不留痕, TQ 断链时
    静默返回空 dict, 上游却报 `ok=True, scanned=0` —— 断链三天无人发现。现在把分片
    健康度写进 `stats`(调用方传入的 dict), 让 scan 能显式判定"全断"。失败片 =
    抛异常 **或** 返回空(rpc 通但无数据, 对 6000 只池子同样意味着链路不通)。
    """
    from marketdata.vendors.tq import tq_rpc

    out: dict[str, list[dict]] = {}
    failed = 0
    total = 0
    for i in range(0, len(codes), _KLINE_CHUNK):
        total += 1
        part = codes[i : i + _KLINE_CHUNK]
        try:
            v = tq_rpc(
                "get_market_data",
                {"stock_list": part, "period": "1d", "count": _BARS, "dividend_type": "front"},
                timeout=120,
            )
        except Exception as e:  # noqa: BLE001
            failed += 1
            logger.warning("共振扫描: 日线批量失败(%d 码): %s", len(part), e)
            continue
        if not v:
            failed += 1
            logger.warning("共振扫描: 日线批量空返回(%d 码)", len(part))
            continue
        for code, rows in (v or {}).items():
            if not isinstance(rows, dict):
                continue
            ds = rows.get("Date") or []
            op = rows.get("Open") or []
            cl = rows.get("Close") or []
            hi = rows.get("High") or []
            lo = rows.get("Low") or []
            vo = rows.get("Volume") or []
            n = min(len(ds), len(cl), len(op), len(hi), len(lo))
            bars = []
            for j in range(n):
                try:
                    bars.append(
                        {
                            "date": str(ds[j]),
                            "open": float(op[j]),
                            "close": float(cl[j]),
                            "high": float(hi[j]),
                            "low": float(lo[j]),
                            "volume": float(vo[j]) if j < len(vo) else 0.0,
                        }
                    )
                except Exception:  # noqa: BLE001
                    continue
            if bars:
                out[code] = bars
    if stats is not None:
        stats["chunks_failed"] = failed
        stats["chunks_total"] = total
    return out


def _fetch_funds(codes: list[str], stats: dict | None = None) -> dict[str, float | None]:
    """通达信 SUPAMO 批量主力资金(万元→元)。分片, 失败跳过并计数(同 _fetch_daily)。"""
    from marketdata.vendors.tq import tq_rpc

    out: dict[str, float | None] = {}
    failed = 0
    total = 0
    for i in range(0, len(codes), 500):
        total += 1
        part = codes[i : i + 500]
        try:
            v = tq_rpc(
                "formula_process_mul_zb",
                {
                    "formula_name": "SUPAMO",
                    "formula_arg": "",
                    "stock_list": part,
                    "stock_period": "1d",
                    "periodstr": "1d",
                    "count": -1,
                    "return_count": 1,
                    "dividend_type": 0,
                    "xsflag": -1,
                },
                timeout=120,
            )
        except Exception as e:  # noqa: BLE001
            failed += 1
            logger.warning("共振扫描: 资金批量失败(%d 码): %s", len(part), e)
            continue
        if not v:
            failed += 1
            logger.warning("共振扫描: 资金批量空返回(%d 码)", len(part))
            continue
        for code, rec in (v or {}).items():
            val = _num((rec or {}).get("主力资金")) if isinstance(rec, dict) else None
            out[code] = val * 1e4 if val is not None else None
    if stats is not None:
        stats["chunks_failed"] = failed
        stats["chunks_total"] = total
    return out


def scan(limit: int | None = None, *, trade_date: str | None = None, on_progress=None) -> dict:
    """全市场扫描并落库。返回汇总(永不抛异常由调用方 daily_job 兜)。

    `on_progress(frac, stage)` 按流水线阶段报进度(池 0~0.1 / 日K 0.1~0.5 /
    资金 0.5~0.7 / 计算 0.7~0.95 / 落库 0.95~1)。全市场 6000+ 只本就是分钟级任务,
    不报进度会让作业面板的条恒 0, 且 `reap_stale` 会把它误判卡死(KI-054)。
    """
    from src.core import tdx_boards

    def report(frac: float, stage: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(max(0.0, min(1.0, float(frac))), stage)
        except Exception as e:  # noqa: BLE001 - 进度上报绝不能打断扫描
            logger.debug("共振扫描进度上报失败: %s", e)

    try:
        pairs = _stock_pool()
    except Exception as e:  # noqa: BLE001
        logger.warning("共振扫描: 股票池拉取失败: %s", e)
        return {"ok": False, "error": f"股票池不可用: {e}"}
    names = dict(pairs)
    pool = [c for c, _ in pairs]
    if limit:
        pool = pool[: int(limit)]
    from uuid import uuid4
    from src.core.decision_hypothesis import pool_fingerprint

    run_id = uuid4().hex
    pool_version = pool_fingerprint(pool)
    report(0.1, f"股票池 {len(pool)} 只")

    report(0.12, "拉日K")
    daily_health: dict = {}
    bars_by = _fetch_daily(pool, daily_health)
    report(0.5, f"日K就绪 {len(bars_by)} 只")

    # P0-2(2026-10-08)/完整性契约(对齐公式引擎): 分片健康度显式透传 —— 全断(零数据)
    # 必须 ok=False; 部分失败仍 ok=True 但 complete=False + note 显式, 消费方不得当全市场口径用。
    daily_failed = int(daily_health.get("chunks_failed", 0))
    daily_total = int(daily_health.get("chunks_total", 0))
    daily_complete = daily_failed == 0
    if pool and (not bars_by or (daily_total > 0 and daily_failed >= daily_total)):
        reason = (
            "TQ 日线全断(零数据)"
            if not bars_by
            else f"TQ 日线所有分片失败({daily_failed}/{daily_total} 片)"
        )
        logger.warning("共振扫描未成: %s", reason)
        return {
            "ok": False,
            "reason": reason,
            "trade_date": trade_date or datetime.now(_CST).strftime("%Y%m%d"),
            "scanned": 0,
            "chunks_failed": daily_failed,
            "chunks_total": daily_total,
            "fund_chunks_failed": 0,
            "fund_chunks_total": 0,
            "complete": False,
            "note": "日线全断, 无可用数据; 不产出任何口径结果",
        }

    report(0.52, "拉资金")
    fund_health: dict = {}
    funds = _fetch_funds([c for c in pool if c in bars_by], fund_health)
    report(0.7, f"资金就绪 {len(funds)} 只")
    fund_failed = int(fund_health.get("chunks_failed", 0))
    fund_total = int(fund_health.get("chunks_total", 0))
    fund_complete = fund_failed == 0
    # 资金全断(零数据)同样不能静默: 三指标会集体缺"资金"这一维, 共振结果失真。
    if fund_total and fund_failed >= fund_total:
        reason = f"TQ 资金全断({fund_failed}/{fund_total} 片): 三指标缺资金维, 共振口径失真"
        logger.warning("共振扫描未成: %s", reason)
        return {
            "ok": False,
            "reason": reason,
            "trade_date": trade_date or datetime.now(_CST).strftime("%Y%m%d"),
            "scanned": 0,
            "chunks_failed": daily_failed,
            "chunks_total": daily_total,
            "fund_chunks_failed": fund_failed,
            "fund_chunks_total": fund_total,
            "complete": False,
            "note": "资金全断, 三指标缺一维; 不产出共振结果",
        }
    # 完整性: 每一片(日线+资金)都成功才 complete=True(对齐公式引擎 not missing 语义)。
    complete = bool(daily_complete and fund_complete)
    parts: list[str] = []
    if not daily_complete:
        parts.append(f"日线失败 {daily_failed}/{daily_total} 片")
    if not fund_complete:
        parts.append(f"资金失败 {fund_failed}/{fund_total} 片")
    note = (None if complete
            else "分片失败: 命中数不是全市场口径, 不得当全市场结果使用(" + "; ".join(parts) + ")")
    day = trade_date or datetime.now(_CST).strftime("%Y%m%d")
    rows = []
    total = max(1, len(pool))
    for ci, code in enumerate(pool, 1):
        if ci % 300 == 0 or ci == total:
            report(0.7 + 0.25 * ci / total, f"计算 {ci}/{total}")
        bars = bars_by.get(code)
        if not bars:
            continue
        try:
            res = evaluate_one(bars, funds.get(code))
        except Exception as e:  # noqa: BLE001
            logger.debug("共振扫描: %s 计算失败 %s", code, e)
            continue
        last = bars[-1]
        prev = bars[-2] if len(bars) > 1 else None
        chg = None
        if prev and prev["close"]:
            chg = round((last["close"] / prev["close"] - 1) * 100, 2)
        rows.append(
            {
                "trade_date": day,
                "symbol": code.split(".")[0],
                "name": names.get(code, ""),
                "trend": res["trend"],
                "activity": res["activity"],
                "level": res["level"],
                "fund_net": res["fund_net"],
                "hits": int(sum(1 for h in res["hits"] if h)),
                "resonance": bool(res["resonance"]),
                "near": bool(res["near"]),
                "close": last["close"],
                "change_pct": chg,
                "source": "tdx",
                "created_at": _now(),
            }
        )
    report(0.95, f"落库 {len(rows)} 行")
    inserted = _upsert(rows)
    n_res = sum(1 for r in rows if r["resonance"])
    # B6(2026-09-18): 把"三指标共振"信号写进**决策日志** —— 从此这类信号有账可查
    # (T+1/3/5 收益由 decision_log.backfill_outcomes 事后回填; 平盘记未命中, 缺数据留 NULL)。
    # 失败只记 warning, 绝不影响扫描主链路。
    n_logged = 0
    try:
        from src.core.decision_log import record_many
        from src.db.session import get_write_engine

        # 情绪周期 regime(2026-10-10 A): 扫描时取当前态, 落到每行供账本分桶统计。
        regime = "unknown"
        try:
            from src.core.market_regime import current_regime

            regime = current_regime().get("regime") or "unknown"
        except Exception as _re:  # noqa: BLE001 —— 取不到按 unknown(不猜)
            logger.debug("共振扫描: regime 解析失败 %r", _re)

        payload = [
            {
                "signal_kind": "resonance3",
                "visible_at": r["created_at"],  # 扫描器实际生成时刻，不回填成历史交易日
                "algorithm": "resonance_scan.v1",
                "run_id": run_id,
                "pool_version": pool_version,
                "symbol": r["symbol"],
                "trade_date": r["trade_date"],
                "price": r.get("close"),
                "regime": regime,
                "context": {
                    **{k: r.get(k) for k in ("trend", "activity", "level", "fund_net", "hits", "near")},
                    # 完整性标注: complete=False 时该信号来自"部分失败"的扫描, 命中/口径不完整
                    "scan_complete": complete,
                    "bar_date": bars_by[_tdx_code(r["symbol"])][-1].get("date")
                    if bars_by.get(_tdx_code(r["symbol"])) else None,
                    "regime": regime,
                },
            }
            for r in rows
            if r.get("resonance")
        ]
        engine = get_write_engine()
        if complete and not limit and payload and all(
            str(item["context"]["bar_date"]).replace("-", "") == day for item in payload
        ):
            from src.core.signal_pool import freeze_batch

            freeze_batch("resonance3", pool, payload, engine=engine, run_id=run_id)
        n_logged = record_many(engine, payload, source="resonance_scan")
        if payload:
            logger.info("决策日志: 三指标共振 %s/%s 只已留痕", n_logged, len(payload))
    except Exception as e:  # noqa: BLE001
        logger.warning("决策日志留痕失败(不影响扫描): %r", e)
    n_near = sum(1 for r in rows if r["near"])
    logger.info("共振扫描完成: %s 只入池, 共振 %s / 接近 %s (complete=%s)",
                len(rows), n_res, n_near, complete)
    return {
        "ok": True,
        "trade_date": day,
        "scanned": len(rows),
        "resonance": n_res,
        "near": n_near,
        "inserted": inserted,
        "logged": n_logged,
        "run_id": run_id,
        "pool_version": pool_version,
        # 分片健康度 + 完整性契约: 返回体**永远**带 chunks_failed/chunks_total/complete,
        # 个别片失败(chunks_failed>0 ⇒ complete=False)上游可见、不静默。
        "chunks_failed": daily_failed,
        "chunks_total": daily_total,
        "fund_chunks_failed": fund_failed,
        "fund_chunks_total": fund_total,
        "complete": complete,
        "note": note,
    }


def _upsert(rows: list[dict]) -> int:
    if not rows:
        return 0
    placeholders = ", ".join(f":{c}" for c in _COLS)
    collist = ", ".join(_COLS)
    updates = ", ".join(f"{c}=excluded.{c}" for c in _COLS if c not in ("trade_date", "symbol"))
    sql = (
        f"INSERT INTO {_TABLE} ({collist}) VALUES ({placeholders}) "
        f"ON CONFLICT(trade_date, symbol) DO UPDATE SET {updates}"
    )
    with _engine().begin() as conn:
        conn.execute(text(sql), rows)
    return len(rows)


def latest(trade_date: str | None = None, *, only: str = "all", limit: int = 200) -> dict:
    """读取最近一次扫描结果(only=all|resonance|near)。"""
    params: dict = {"lim": max(1, min(int(limit), 1000))}
    where: list[str] = []
    if trade_date:
        where.append("trade_date = :d")
        params["d"] = trade_date.replace("-", "")
    if only == "resonance":
        where.append("resonance = TRUE")
    elif only == "near":
        where.append("near = TRUE")
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    with _engine().begin() as conn:
        if not trade_date:
            row = conn.execute(text(f"SELECT MAX(trade_date) FROM {_TABLE}")).scalar()
            params["d"] = row
            where_sql = " WHERE trade_date = :d" + (" AND resonance = TRUE" if only == "resonance" else " AND near = TRUE" if only == "near" else "")
        rows = conn.execute(
            text(
                "SELECT s.trade_date, s.symbol, s.name, s.trend, s.activity, s.level, s.fund_net, s.hits,"
                " s.resonance, s.near, s.close, s.change_pct, v.verdict AS ai_verdict, v.summary AS ai_summary,"
                " v.confidence AS ai_confidence"
                f" FROM {_TABLE} s LEFT JOIN resonance_ai_verdicts v"
                " ON v.trade_date = s.trade_date AND v.symbol = s.symbol"
                f"{where_sql.replace('trade_date =', 's.trade_date =').replace('resonance = TRUE', 's.resonance = TRUE').replace('near = TRUE', 's.near = TRUE')}"
                " ORDER BY s.hits DESC, s.activity DESC NULLS LAST LIMIT :lim"
            ),
            params,
        ).fetchall()
    items = [dict(r._mapping) for r in rows]
    return {"trade_date": params.get("d"), "count": len(items), "items": items}


def symbol_detail(symbol: str, days: int = 60) -> dict:
    """单票最近 N 次日线口径三指标 + 共振判定(供个股页/副图)。"""
    code = _tdx_code(symbol)
    bars_by = _fetch_daily([code])
    bars = bars_by.get(code) or []
    if not bars:
        return {"symbol": symbol, "available": False, "reason": "无日线数据"}
    funds = _fetch_funds([code])
    res = evaluate_one(bars, funds.get(code))
    return {"symbol": symbol, "available": True, "trade_date": bars[-1]["date"], **res, "bars": len(bars)}


def daily_job() -> dict:
    """cron 入口(交易日 15:40 盘后): 全市场扫描落库; 永不抛异常。"""
    from src.core.quote_snapshots import in_trading_window

    try:
        # 盘后跑: 用"今日是否有K线"判断即可, 不依赖时段; 周末/节假日扫描也幂等(数据不变)
        out = scan()
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("共振扫描每日任务异常: %s", e)
        return {"ok": False, "error": str(e)}


def activity_series(symbol: str, days: int = 120) -> dict:
    """机构活跃度历史序列(供副图): 逐日活跃度 + 三线 + 共振级别。

    从日线口径逐日滚动计算(数据不足的头部为 None, 不补零)。
    """
    from src.core.ai_activity import eval_activity
    from src.core.gs_state import trend_label

    code = _tdx_code(symbol)
    bars = (_fetch_daily([code]) or {}).get(code) or []
    if len(bars) < 30:
        return {"symbol": symbol, "available": False, "reason": f"日线不足({len(bars)} 根)", "items": []}
    funds = _fetch_funds([code])
    fund_net = (funds or {}).get(code)
    items: list[dict] = []
    start = max(1, len(bars) - int(days))
    for i in range(start, len(bars)):
        window = bars[: i + 1]
        act = eval_activity(window) or {}
        activity = act.get("activity")
        trend = trend_label(window)
        lvl, _ = resonance_level(trend_zone_g=trend in ("G信号", "G区间"), activity=activity, fund_net=fund_net if i == len(bars) - 1 else None)
        items.append(
            {
                "date": str(bars[i].get("date")),
                "close": bars[i].get("close"),
                "activity": activity,
                "level": act.get("level"),
                "above_strong": act.get("above_strong"),
                "trend": trend,
                "resonance_level": lvl,
            }
        )
    return {
        "symbol": symbol,
        "available": True,
        "lines": {"life": _thresholds.life_line(), "strong": _thresholds.strong_line(), "bull": _thresholds.bull_line()},
        "fund_net": fund_net,
        "count": len(items),
        "items": items,
    }