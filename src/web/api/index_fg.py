"""分指数恐贪（FG）只读 API（2026-12-04）。

数据源：`index_daily`（指数日K落库，`src/collectors/index_daily.py` 交易日 15:30 更新）。
计算：`src/core/index_fg.py`（5 维 + 250 日滚动分位加权），**本模块只取数与缓存，不重算口径**。

端点（挂 `/api/market/fear-greed`，data_read 双轨：用户 JWT / 服务 token，
与 `/api/quotes` `/api/klines` 同一套收口 —— 纯行情数据，不含用户数据）::

    GET /api/market/fear-greed/latest                        → 四指数最新读数 + 分化
    GET /api/market/fear-greed/series?symbol=000001&days=60  → 单指数 FG 序列（升序）
    GET /api/market/fear-greed/components?symbol=000001      → 最新一日 5 维拆解（含前一交易日）

口径红线：
1. 分位窗口不足 → `value=null` + `reason`，**不补 0、不沿用昨日**（0 是有效读数，
   和「算不出来」必须能区分）。
2. `as_of` 一律用库里最后一根日K的日期，不用墙钟；滞后超过 `STALE_DAYS` 标 `stale=true`，
   但**不改数据、不插值**。
3. 各指数只用自己的日K算分位，不跨指数拼样本；`divergence` 只在有效样本 ≥2 时给出。
"""
from __future__ import annotations

import logging
from datetime import date as _date
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from src.core import index_fg

logger = logging.getLogger(__name__)

router = APIRouter()

#: 取数窗口（交易日）。250 分位窗 + 60 日动量/均线回看，400 根足够且留有余量。
BARS_WINDOW = 420

#: 日K比今天旧超过这么多自然日 → 标 stale（覆盖长假，不覆盖「已停更」）。
STALE_DAYS = 10

#: 计算结果缓存秒数：日K一天一变，盘中也不需要更细。
CACHE_TTL_S = 600

_BY_SYMBOL: dict[str, dict[str, str]] = {i["symbol"]: i for i in index_fg.FG_UNIVERSE}


def _cache_key(symbol: str) -> str:
    return f"index_fg:payload:{symbol}"


def _load_bars(symbol: str) -> list[dict]:
    """从 index_daily 读该指数最近 BARS_WINDOW 根日K（升序）。读不到 → 空列表。"""
    from src.collectors.index_daily import history
    from src.web.database import SessionLocal

    return history(symbol, days=BARS_WINDOW, market="CN", session_factory=SessionLocal)


def _close_and_chg(bars: list[dict]) -> tuple[float | None, float | None]:
    """最新收盘 + 相对前一交易日涨跌幅（%）。缺前一根 → None。"""
    if not bars:
        return None, None
    try:
        last = float(bars[-1]["close"])
    except (TypeError, ValueError, KeyError):
        return None, None
    prev = None
    if len(bars) >= 2:
        try:
            prev = float(bars[-2]["close"])
        except (TypeError, ValueError, KeyError):
            prev = None
    chg = (last / prev - 1.0) * 100.0 if prev else None
    return last, (round(chg, 2) if chg is not None else None)


def _fetch_payload(symbol: str) -> dict[str, Any]:
    """取数 + 计算（缓存未命中时执行一次）。"""
    bars = _load_bars(symbol)
    points = [p.as_dict() for p in index_fg.compute_series(bars)]
    close, chg = _close_and_chg(bars)
    # 收盘序列与 points 一一对应（同一批 bar），供前端画「收盘 + 恐贪」双轴，
    # 避免前端自己再取一次 K 线（口径/时间轴会错位）。
    closes = []
    for bar in bars:
        try:
            closes.append(float(bar.get("close")))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            closes.append(None)
    return {
        "points": points,
        "closes": closes,
        "close": close,
        "chg_pct": chg,
        "bars": len(bars),
        # 窗口覆盖率随 payload 缓存：稀疏日K（调度中断留下的空洞）必须在这里被看见
        "coverage": index_fg.window_coverage(bars),
    }


def _payload(symbol: str) -> dict[str, Any]:
    """逐指数 payload（L1+L2 缓存，TTL=CACHE_TTL_S）。缓存异常时直算，不影响读库。"""
    try:
        from src.web.cache.biz_cache import biz_cache

        got = biz_cache.get_or_fetch(_cache_key(symbol), ttl=CACHE_TTL_S, fetch=lambda: _fetch_payload(symbol))
        if isinstance(got, dict) and "points" in got:
            return got
    except Exception as e:  # noqa: BLE001 - 缓存层异常不阻断接口
        logger.warning("index_fg 缓存异常[%s]: %s", symbol, e)
    return _fetch_payload(symbol)


def _lag_days(as_of: str | None) -> int | None:
    if not as_of:
        return None
    try:
        return (_date.today() - _date.fromisoformat(as_of[:10])).days
    except ValueError:
        return None


def _item(symbol: str) -> dict[str, Any]:
    """单指数最新读数。无数据/窗口不足都照常返回，用 `value=null` + `reason` 表达。"""
    meta = _BY_SYMBOL.get(symbol) or {"symbol": symbol, "name": symbol, "short": symbol}
    pay = _payload(symbol)
    points: list[dict] = pay.get("points") or []
    last = points[-1] if points else None
    as_of = (last or {}).get("trade_date")
    lag = _lag_days(as_of)
    coverage = pay.get("coverage") or {}
    ratio = coverage.get("ratio")
    sparse = bool(coverage.get("checked") and ratio is not None and ratio < index_fg.MIN_COVERAGE)
    if not pay.get("bars"):
        reason = "index_daily 无该指数日K（未回填或采集未覆盖）"
    elif not last:
        reason = "日K为空，无法计算"
    elif last.get("value") is None:
        reason = f"分位窗口不足（需≥{index_fg.MIN_SAMPLES}个交易日，当前{pay['bars']}根）"
    elif sparse:
        # 稀疏序列的分位是失真值：宁可不出数，也不给一个看起来正常的错数字
        reason = (
            f"日K窗口不完整（近{index_fg.WINDOW}日只有{coverage.get('covered')}/"
            f"{coverage.get('expected')}个交易日，覆盖率{ratio:.1%}，低于{index_fg.MIN_COVERAGE:.0%}），"
            "需等日K回填补齐后再计算"
        )
    else:
        reason = None
    return {
        **meta,
        "as_of": as_of,
        "lag_days": lag,
        "stale": bool(lag is not None and lag > STALE_DAYS),
        "close": pay.get("close"),
        "chg_pct": pay.get("chg_pct"),
        # 覆盖率不足时 value/regime 一律 None：数字不可信就不展示（口径纪律）
        "value": None if (not last or sparse) else last.get("value"),
        "regime": None if (not last or sparse) else last.get("regime"),
        "components": {} if (not last or sparse) else (last.get("components") or {}),
        "bars": pay.get("bars") or 0,
        "coverage": coverage or None,
        "reason": reason,
    }


@router.get("/latest")
def fg_latest() -> dict:
    """四指数最新 FG 读数 + 分化。无数据的指数照常返回，`value` 为 null 并有 `reason`。"""
    items = [_item(i["symbol"]) for i in index_fg.FG_UNIVERSE]
    as_ofs = [it["as_of"] for it in items if it["as_of"]]
    return {
        "caliber": index_fg.CALIBER,
        "weights": [
            {"key": k, "label": index_fg.DIM_LABELS[k], "weight": w} for k, w in index_fg.WEIGHTS
        ],
        "window": index_fg.WINDOW,
        "min_samples": index_fg.MIN_SAMPLES,
        "as_of": max(as_ofs) if as_ofs else None,
        "items": items,
        "divergence": index_fg.divergence([it["value"] for it in items]),
        "stale": any(it["stale"] for it in items),
    }


@router.get("/series")
def fg_series(
    symbol: str = Query(..., description="指数代码：000001 / 399006 / 000688 / 000905"),
    days: int = Query(60, ge=5, le=250),
) -> dict:
    """单指数 FG 序列（升序）。`value=null` 的点保留在序列里（窗口不足），不静默丢弃。"""
    code = str(symbol or "").strip()
    if code not in _BY_SYMBOL:
        raise HTTPException(400, f"不支持的指数代码: {symbol}（可选：{', '.join(_BY_SYMBOL)}）")
    pay = _payload(code)
    points = (pay.get("points") or [])[-days:]
    closes = (pay.get("closes") or [])[-days:]
    items = []
    for i, p in enumerate(points):
        items.append(
            {
                "trade_date": p.get("trade_date"),
                "value": p.get("value"),
                "regime": p.get("regime"),
                # 收盘加在序列里：前端双轴图用同一时间轴，不再单独取 K 线
                "close": closes[i] if i < len(closes) else None,
            }
        )
    return {
        "symbol": code,
        "name": _BY_SYMBOL[code]["name"],
        "caliber": index_fg.CALIBER,
        "count": len(points),
        "items": items,
    }


@router.get("/components")
def fg_components(
    symbol: str = Query(..., description="指数代码：000001 / 399006 / 000688 / 000905"),
) -> dict:
    """最新一日 + 前一交易日的 5 维分位拆解（雷达图两圈）。"""
    code = str(symbol or "").strip()
    if code not in _BY_SYMBOL:
        raise HTTPException(400, f"不支持的指数代码: {symbol}（可选：{', '.join(_BY_SYMBOL)}）")
    points: list[dict] = _payload(code).get("points") or []
    if not points:
        return {
            "symbol": code,
            "name": _BY_SYMBOL[code]["name"],
            "caliber": index_fg.CALIBER,
            "available": False,
            "reason": "index_daily 无该指数日K（未回填或采集未覆盖）",
            "latest": None,
            "prev": None,
            "dims": [],
        }
    latest = points[-1]
    prev = points[-2] if len(points) >= 2 else None
    coverage = (_payload(code).get("coverage") or {})
    ratio = coverage.get("ratio")
    sparse = bool(coverage.get("checked") and ratio is not None and ratio < index_fg.MIN_COVERAGE)

    def _pct(point: dict | None, key: str) -> float | None:
        if not point:
            return None
        comp = (point.get("components") or {}).get(key) or {}
        return comp.get("pct")

    return {
        "symbol": code,
        "name": _BY_SYMBOL[code]["name"],
        "caliber": index_fg.CALIBER,
        "available": latest.get("value") is not None and not sparse,
        "coverage": coverage or None,
        "reason": (
            f"日K窗口不完整（近{index_fg.WINDOW}日覆盖率{ratio:.1%}，低于{index_fg.MIN_COVERAGE:.0%}），"
            "需等日K回填补齐后再计算"
            if (sparse and latest.get("value") is not None)
            else None
            if latest.get("value") is not None
            else f"分位窗口不足（需≥{index_fg.MIN_SAMPLES}个交易日）"
        ),
        "latest": {
            "trade_date": latest.get("trade_date"),
            "value": latest.get("value"),
            "regime": latest.get("regime"),
        },
        "prev": None
        if prev is None
        else {
            "trade_date": prev.get("trade_date"),
            "value": prev.get("value"),
            "regime": prev.get("regime"),
        },
        "dims": [
            {
                "key": key,
                "label": index_fg.DIM_LABELS[key],
                "weight": weight,
                "definition": index_fg.DIM_DEFINITIONS[key],
                "latest": _pct(latest, key),
                "prev": _pct(prev, key),
            }
            for key, weight in index_fg.WEIGHTS
        ],
    }

def _iso_date(raw: Any) -> str | None:
    """`20260922` / `2026-09-22` → ISO。TQ 落库的是 8 位无分隔格式，
    直接喂交易日历会抛 ValueError（早前滞后一直被吞成 None，页面误显示「不滞后」）。"""
    txt = str(raw or "").strip().replace("-", "").replace("/", "")
    if len(txt) < 8 or not txt[:8].isdigit():
        return None
    return f"{txt[:4]}-{txt[4:6]}-{txt[6:8]}"


@router.get("/leverage")
def fg_leverage(days: int = Query(300, ge=60, le=800)) -> dict:
    """杠杆资金激进度：两融余额的 20 交易日变化率 → 250 日分位（0-100）。

    数据源 `market_sentiment_daily.margin_fin_balance / margin_sec_balance`（TQ 序列落库）。
    两融本身是 **T+1** 披露：`as_of` 是库里最后一天，基准日滞后必须照实显示，不改数。
    """
    from sqlalchemy import text

    from src.web.database import SessionLocal

    db = SessionLocal()
    try:
        rows = db.execute(
            text(
                "SELECT trade_date, margin_fin_balance, margin_sec_balance "
                "FROM market_sentiment_daily WHERE market='CN' "
                "ORDER BY trade_date DESC LIMIT :n"
            ),
            {"n": days},
        ).fetchall()
    finally:
        db.close()
    seq: list[tuple[str, float | None]] = []
    for d, fin, sec in reversed(rows):
        total = None
        if fin is not None or sec is not None:
            total = float(fin or 0) + float(sec or 0)
        seq.append((_iso_date(d) or str(d)[:10], total))
    scored = index_fg.leverage_score(seq)
    # 两融是 T+1 披露，但序列本身可能长期断更（TQ SCJYVALUE 停更时实测能差两个月）。
    # 滞后按**交易日历**算，超过 3 个交易日就显式标 stale —— 不改数、不外推。
    lag = None
    iso = _iso_date(scored.get("as_of")) if scored.get("as_of") else None
    if iso:
        scored["as_of"] = iso
        try:
            from src.core.trade_phase import cn_now
            from src.core.trading_calendar import trading_days_between

            lag = int(trading_days_between(iso, cn_now().date(), inclusive=True))
        except Exception:  # noqa: BLE001 - 日历不可用 → 不给滞后结论
            logger.warning("两融滞后计算失败 as_of=%s", iso, exc_info=True)
            lag = None
    return {
        "caliber": (
            "口径：两融余额（融资+融券）的 20 交易日变化率，取过去 250 个交易日变化率的分位（0-100）。"
            "两融为 T+1 披露，as_of 是库内最后一天；样本不足不出数，不补 0。"
        ),
        "window": index_fg.LEVERAGE_WINDOW,
        "pct_window": index_fg.WINDOW,
        "min_samples": index_fg.MIN_SAMPLES,
        "series_points": len(seq),
        "lag_trading_days": lag,
        "stale": bool(lag is not None and lag > 3),
        **scored,
    }

# ---------------------------------------------------------------- 股指期货贴水/净持仓
FUTURES_PRODUCTS = ("IH", "IC", "IM")
FUTURES_PRODUCT_NAMES = {"IH": "上证50", "IC": "中证500", "IM": "中证1000"}
FUTURES_CHANGE_WINDOW = 20


@router.get("/futures")
async def market_futures(
    days: int = Query(60, ge=5, le=250, description="返回最近 N 个交易日"),
) -> dict:
    """IH/IC/IM 前20会员净持仓 + 年化贴水率（2026-12-10）。

    路径：`/api/market/fear-greed/futures`。数据来自中金所盘后排名（净持仓）+ 新浪期货价 +
    库内指数日K（现货）。**贴水为正**；期货或现货任一缺失时 `basis_pct/annualized_pct` 为 null。
    """
    from sqlalchemy import text as sql_text

    from src.db.session import SessionLocal

    sess = SessionLocal()
    try:
        rows = sess.execute(
            sql_text(
                "SELECT trade_date, product, contract, net_position, long_position, short_position, "
                "       futures_close, spot_close, days_to_expiry, basis_pct, annualized_pct "
                "FROM index_futures_daily ORDER BY trade_date DESC LIMIT :lim"
            ),
            {"lim": int(days) * len(FUTURES_PRODUCTS)},
        ).fetchall()
    finally:
        sess.close()

    by_product: dict[str, list[dict]] = {p: [] for p in FUTURES_PRODUCTS}
    for r in rows:
        d = str(r[0])[:10]
        product = str(r[1])
        if product not in by_product:
            continue
        by_product[product].append(
            {
                "date": d,
                "contract": r[2],
                "net_position": None if r[3] is None else int(r[3]),
                "long_position": None if r[4] is None else int(r[4]),
                "short_position": None if r[5] is None else int(r[5]),
                "futures_close": r[6],
                "spot_close": r[7],
                "days_to_expiry": r[8],
                "basis_pct": r[9],
                "annualized_pct": r[10],
            }
        )

    latest: dict[str, dict] = {}
    for product, items in by_product.items():
        items.sort(key=lambda x: x["date"])
        by_product[product] = items
        if not items:
            continue
        cur = dict(items[-1])
        nets = [i["net_position"] for i in items if i["net_position"] is not None]
        if len(nets) > FUTURES_CHANGE_WINDOW:
            cur["net_change"] = nets[-1] - nets[-1 - FUTURES_CHANGE_WINDOW]
            cur["net_change_window"] = FUTURES_CHANGE_WINDOW
        latest[product] = cur

    # 滞后判定：最新日期距今天数（自然日）> 5 视为停更
    stale = False
    lag_days = None
    if latest:
        newest = max(v["date"] for v in latest.values())
        try:
            from src.core.trade_phase import cn_now

            lag_days = (cn_now().date() - _date.fromisoformat(newest)).days
            stale = lag_days > 5
        except Exception:  # noqa: BLE001
            logger.warning("期指滞后计算失败 newest=%s", newest, exc_info=True)

    return {
        "ok": bool(latest),
        "products": [
            {"product": p, "name": FUTURES_PRODUCT_NAMES[p], "latest": latest.get(p), "items": by_product[p]}
            for p in FUTURES_PRODUCTS
        ],
        "latest": latest,
        "stale": stale,
        "lag_days": lag_days,
        "caliber": (
            "净持仓=中金所前20会员 Σ持买单量−Σ持卖单量（当月合约，手，正=多头净持仓）；"
            "贴水=(现货−期货)/现货×100，正=贴水；年化=贴水×365/到期天数（交割月第三个周五）。"
            "期货价取新浪 nf_合约，现货取库内指数日K；任一缺失则该列 null，不做外推。"
        ),
    }
