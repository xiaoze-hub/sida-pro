"""市场指数 API - 公共数据，无需认证"""
import asyncio
import logging
import time
from fastapi import APIRouter, HTTPException

from src.collectors.kline_collector import get_index_klines
from src.models.market import MarketCode

logger = logging.getLogger(__name__)
router = APIRouter()


def get_market_data():
    """惰性 import,避免包未装/循环 import 影响本模块加载。"""
    from src.core.marketdata_client import get_market_data as _g

    return _g()

# 主要市场指数配置
# response_symbol: 腾讯 API 返回的 symbol（用于匹配）
MARKET_INDICES = [
    # A股指数
    {"symbol": "000001", "name": "上证指数", "market": "CN", "tencent_symbol": "sh000001", "response_symbol": "000001"},
    {"symbol": "399001", "name": "深证成指", "market": "CN", "tencent_symbol": "sz399001", "response_symbol": "399001"},
    {"symbol": "399006", "name": "创业板指", "market": "CN", "tencent_symbol": "sz399006", "response_symbol": "399006"},
    {"symbol": "000688", "name": "科创50", "market": "CN", "tencent_symbol": "sh000688", "response_symbol": "000688"},
    {"symbol": "000905", "name": "中证500", "market": "CN", "tencent_symbol": "sh000905", "response_symbol": "000905"},
    {"symbol": "000016", "name": "上证50", "market": "CN", "tencent_symbol": "sh000016", "response_symbol": "000016"},
    {"symbol": "000852", "name": "中证1000", "market": "CN", "tencent_symbol": "sh000852", "response_symbol": "000852"},
    # 港股指数
    {"symbol": "HSI", "name": "恒生指数", "market": "HK", "tencent_symbol": "hkHSI", "response_symbol": "HSI"},
    # 美股指数 (腾讯返回的 symbol 带点号前缀: .IXIC, .DJI)
    {"symbol": "IXIC", "name": "纳斯达克", "market": "US", "tencent_symbol": "usIXIC", "response_symbol": ".IXIC"},
    {"symbol": "DJI", "name": "道琼斯", "market": "US", "tencent_symbol": "usDJI", "response_symbol": ".DJI"},
]

# 指数响应内存缓存:60s(行情价格要新鲜)。
_INDICES_CACHE: dict[str, tuple[float, list[dict]]] = {}
_INDICES_CACHE_TTL_S = 60

# spark(近20日收盘)独立缓存:日线一天才变,30 分钟足够新鲜。
# 没有它,响应缓存每 60s 过期就要重付一轮 6×指数K线(部分环境东财先失败再腾讯兜底,
# 串行约 4s)——这曾是首页快车道最大的延迟来源。空结果也缓存(坏源别反复重拉)。
_SPARK_CACHE: dict[str, tuple[float, list[float]]] = {}
_SPARK_TTL_S = 1800


def clear_indices_cache() -> None:
    """清空指数响应/spark 缓存(测试隔离用)。"""
    _INDICES_CACHE.clear()
    _SPARK_CACHE.clear()


def _spark_for(idx: dict) -> list[float]:
    """近 20 日收盘价,供首页指数走势 sparkline 用。

    读库优先(2026-10-18 P0-b): `index_daily` 有行就直接出 —— 首次回填后**零跨网**。
    库里不够(新部署/表未迁移/该指数未映射)才回落到 `get_index_klines`, 仍走
    30min 进程内缓存。fail-soft: 一律吞异常, 返回空列表, 绝不影响 quote 主体。
    """
    now = time.time()
    hit = _SPARK_CACHE.get(idx["symbol"])
    if hit and now - hit[0] < _SPARK_TTL_S:
        return hit[1]

    spark: list[float] = []
    try:
        from src.collectors.index_daily import load_recent_closes

        db_closes = load_recent_closes(idx["symbol"], days=20, market=idx.get("market"))
        if len(db_closes) >= 2:
            spark = db_closes
    except Exception as e:  # noqa: BLE001 - 读库失败回落取数
        logger.debug(f"指数 spark 读库失败 {idx['symbol']}: {e}")

    if not spark:
        try:
            market_code = MarketCode(idx["market"])
            klines = get_index_klines(idx["symbol"], market_code, days=20)
            spark = [k.close for k in klines] if klines else []
        except Exception as e:
            logger.debug(f"指数 spark 获取失败 {idx['symbol']}: {e}")
            spark = []
    _SPARK_CACHE[idx["symbol"]] = (now, spark)
    return spark


@router.get("/indices")
async def get_market_indices():
    """获取主要市场指数（公共数据，无需认证）"""
    now = time.time()
    cached = _INDICES_CACHE.get("indices")
    if cached and now - cached[0] < _INDICES_CACHE_TTL_S:
        return cached[1]

    tencent_symbols = [idx["tencent_symbol"] for idx in MARKET_INDICES]

    try:
        quotes = get_market_data().index_quotes(tencent_symbols)
    except Exception as e:
        logger.error(f"获取市场指数失败: {e}")
        # 2026-09-10 C4 单源审计: 原为 return [], 首页指数条会静默整片消失;
        # 改为显式 502, 前端 ErrorBanner('大盘指数') 给出重试入口, 失败≠空态。
        raise HTTPException(502, "指数行情数据源调用失败(腾讯/新浪)")
    if not quotes:
        # 腾讯+新浪双空: 同样不装作"没有数据", 显式降级让前端可见可重试。
        raise HTTPException(502, "指数行情暂不可用(腾讯/新浪源均无返回)")

    # 构建 response_symbol -> quote 映射
    quote_map = {}
    for q in quotes:
        quote_map[q["symbol"]] = q

    # spark 并行取(缓存未过期时零成本;冷启动=最慢单个≈1s,而非 6 个串行累加)
    sparks = await asyncio.gather(
        *[asyncio.to_thread(_spark_for, idx) for idx in MARKET_INDICES],
        return_exceptions=True,
    )
    spark_map = {
        idx["symbol"]: (sp if isinstance(sp, list) else [])
        for idx, sp in zip(MARKET_INDICES, sparks)
    }

    result = []
    for idx in MARKET_INDICES:
        # 使用 response_symbol 匹配
        quote = quote_map.get(idx["response_symbol"])
        spark = spark_map.get(idx["symbol"], [])

        if quote:
            result.append({
                "symbol": idx["symbol"],
                "name": idx["name"],
                "market": idx["market"],
                "current_price": quote["current_price"],
                "change_pct": quote["change_pct"],
                "change_amount": quote["change_amount"],
                "prev_close": quote["prev_close"],
                "spark": spark,
            })
        else:
            # 即使没有行情也返回基本信息
            result.append({
                "symbol": idx["symbol"],
                "name": idx["name"],
                "market": idx["market"],
                "current_price": None,
                "change_pct": None,
                "change_amount": None,
                "prev_close": None,
                "spark": spark,
            })

    _INDICES_CACHE["indices"] = (now, result)
    return result


@router.get("/indices/{symbol}")
async def get_index_detail(symbol: str):
    """大盘指数详情: K线 + 实时行情 + 成交额(腾讯源,云服务器可用)。

    大盘资金流: 东财 fflow 在云服务器被断(502),用成交额/成交量趋势替代展示。
    """
    idx = next((i for i in MARKET_INDICES if i["symbol"] == symbol), None)
    if not idx:
        return {"error": f"未知指数 {symbol}", "symbol": symbol}

    # 1. 实时行情(腾讯) — to_thread 避免阻塞
    quote_data = None
    try:
        def _fetch_quote():
            quotes = get_market_data().index_quotes([idx["tencent_symbol"]])
            for q in quotes:
                if q["symbol"] == idx["response_symbol"]:
                    return {
                        "current_price": q["current_price"],
                        "change_pct": q["change_pct"],
                        "change_amount": q["change_amount"],
                        "prev_close": q["prev_close"],
                        "open": q.get("open"),
                        "high": q.get("high"),
                        "low": q.get("low"),
                        "volume": q.get("volume"),
                        "amount": q.get("amount"),
                    }
            return None

        quote_data = await asyncio.to_thread(_fetch_quote)
    except Exception as e:
        logger.warning(f"指数详情行情失败 {symbol}: {e}")

    # 2. 日K线(腾讯,120天) — 同步 requests 用 to_thread 避免阻塞事件循环
    klines = []
    try:

        if idx["market"] == "CN":
            tencent_code = idx["tencent_symbol"]
        elif idx["market"] == "HK":
            tencent_code = "hkHSI"
        else:
            tencent_code = {"IXIC": "usIXIC", "DJI": "usDJI"}.get(symbol, "")

        def _fetch_tencent_kline(code: str) -> list:
            # 2026-08-13 修复: 裸 requests 同步阻塞事件循环(海外 ifzq CDN 挂起) → 走 market_http 短超时
            try:
                from src.collectors.market_http import market_get
                d = market_get(
                    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                    host_key="web.ifzq.gtimg.cn",
                    params={"param": f"{code},day,,,120,qfq"},
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=5,
                    retries=1,
                    parse="json",
                    symbol=code,
                    log_label="腾讯指数K线",
                )
                if d is None:
                    return []
            except Exception:
                return []
            data = (d.get("data") or {}).get(code) or {}
            bars = data.get("day") or data.get("qfqday") or []
            return [
                {
                    "date": b[0],
                    "open": float(b[1]),
                    "close": float(b[2]),
                    "high": float(b[3]),
                    "low": float(b[4]),
                    "volume": float(b[5]) if len(b) > 5 else 0,
                }
                for b in bars
            ]

        if tencent_code:
            klines = await asyncio.to_thread(_fetch_tencent_kline, tencent_code)
    except Exception as e:
        logger.warning(f"指数详情K线失败 {symbol}: {e}")

    # 3. 成交额趋势(资金流替代: 近20日成交额)
    amount_trend = [
        {"date": k["date"], "amount": k["volume"] * (k["close"] + k["open"]) / 2 / 1e8}
        for k in klines[-20:]
    ]

    return {
        "symbol": idx["symbol"],
        "name": idx["name"],
        "market": idx["market"],
        "quote": quote_data,
        "klines": klines,
        "amount_trend": amount_trend,
        "note": "大盘资金流:东财源在云服务器不可用(502),以成交额趋势替代",
    }

@router.get("/replay-summary")
async def replay_summary(market: str = "CN") -> dict:
    """今日盘面播报底料（首页「今日市场播报」用）。

    **口径说明（必须随数字一起展示，不可省）**：
      · 涨停/炸板/封板率/晋级率来自 `market_replay_daily`（当日盘后复盘快照）；
      · `top_sectors` 是**涨停家数按行业聚合**，不是板块涨跌幅排名 ——
        东财板块榜接口在云服务器持续断连（push2 / push2delay 均 RemoteDisconnected），
        所以这里用「板块涨停潮」口径替代，且必须在 UI 上写明，否则用户会误读成涨幅榜。
      · 无数据时返回 available=False + 原因，**不返回 0 冒充有数据**。
    """
    from src.db.session import SessionLocal
    from src.db.models import MarketReplayDaily

    db = SessionLocal()
    try:
        row = (
            db.query(MarketReplayDaily)
            .filter(MarketReplayDaily.market == market)
            .order_by(MarketReplayDaily.trade_date.desc())
            .first()
        )
        if row is None:
            return {"available": False, "reason": "暂无盘后复盘数据（当日尚未生成）", "market": market}

        ml = row.mainline or {}
        if isinstance(ml, str):
            import json as _json
            try:
                ml = _json.loads(ml)
            except Exception:
                ml = {}

        return {
            "available": True,
            "market": market,
            "trade_date": row.trade_date,
            "quality": row.quality,
            "phase_label": row.phase_label or row.phase,
            "limit_up_count": row.limit_up_count,
            "first_board_count": row.first_board_count,
            "ge2_count": row.ge2_count,
            "ge3_count": row.ge3_count,
            "limit_up_max_streak": row.limit_up_max_streak,
            "one_word_count": row.one_word_count,
            "broken_count": row.broken_count,
            "break_rate_pct": row.break_rate_pct,
            "seal_rate_pct": row.seal_rate_pct,
            "promo_rate_pct": row.promo_rate_pct,
            "limit_down_count": row.limit_down_count,
            "top_sectors": (ml.get("top_sectors") or [])[:6],
            "leaders": (ml.get("leaders") or [])[:5],
            "sector_caliber": "涨停家数按行业聚合（非板块涨跌幅榜）",
        }
    except Exception as e:  # noqa: BLE001 —— 播报是次要信息，绝不拖垮首页
        logger.warning("[replay-summary] 读取失败: %s", e)
        try:
            from src.core.db_safe import safe_rollback
            safe_rollback(db)
        except Exception:
            pass
        return {"available": False, "reason": "盘面数据读取失败", "market": market}
    finally:
        db.close()
