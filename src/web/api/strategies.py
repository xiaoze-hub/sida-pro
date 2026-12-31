"""策略库 API: 列出/查看/应用借鉴 alphasift 的 YAML 策略到单只股票。

设计原则:
- 策略只用到可拿到的字段(实时或盘后)
- 单只股票评分(快速) + 全市场扫描(慢, 盘后)
- 字段缺失时显式标注, 不静默跳过
"""
import logging
from pathlib import Path

import yaml
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.web.api.auth import get_current_user
from src.web.models import User

from src.core.strategy_library import (  # noqa: F401  (W4.2: 实现下沉 core, 此处再导出)
    _evaluate_strategy,
    _quote_to_dict,
    effective_config,
    rounding_safe,
    strategy_params,
    strategy_unavailable_reason,
    valid_price,
)

router = APIRouter()
logger = logging.getLogger(__name__)

# 策略 YAML 路径(借鉴 alphasift 的格式, 翻译为 SIDA 可用字段子集)
STRATEGIES_FILE = Path(__file__).parent.parent.parent.parent / "strategies" / "sida_strategies.yaml"


def _load_strategies() -> dict:
    if not STRATEGIES_FILE.exists():
        raise HTTPException(503, f"策略文件不存在: {STRATEGIES_FILE}")
    try:
        data = yaml.safe_load(STRATEGIES_FILE.read_text(encoding="utf-8"))
        return data
    except Exception as e:
        raise HTTPException(500, f"策略文件解析失败: {e}")


def _strategy(data: dict, strategy_id: str, *, require_ready: bool = False) -> dict:
    cfg = data.get(strategy_id)
    if strategy_id == "data_completeness" or not isinstance(cfg, dict):
        raise HTTPException(404, "策略不存在")
    if require_ready and (reason := strategy_unavailable_reason(cfg)):
        raise HTTPException(422, reason)
    return cfg


@router.get("/list")
async def list_strategies():
    """列出所有可用策略。"""
    data = _load_strategies()
    completeness = data.get("data_completeness", {})

    items = []
    for key, cfg in data.items():
        if key == "data_completeness" or not isinstance(cfg, dict):
            continue
        strategy_data_status = completeness.get("strategy_data_status", {}).get(key, {})
        reason = strategy_unavailable_reason(cfg)
        items.append({
            "id": key,
            "display_name": cfg.get("display_name", key),
            "description": cfg.get("description", ""),
            "category": cfg.get("category", "other"),
            "tags": cfg.get("tags", []),
            "ui_badge": cfg.get("ui_badge", ""),
            "source": cfg.get("source", ""),
            "filter": cfg.get("filter", {}),
            "eod_fields": list(_eod_fields(cfg)),  # 需要的盘后字段
            "params": strategy_params(cfg),         # 可编辑参数(前端据此自动渲染表单)
            "data_window": strategy_data_status.get("available_in", "realtime"),
            "available_now": not reason and strategy_data_status.get("available_in", "realtime") == "realtime",
            "unavailable_reason": reason,
        })
    return {"items": items, "total": len(items)}


@router.get("/{strategy_id}")
async def get_strategy(strategy_id: str):
    """查看单个策略详情。"""
    data = _load_strategies()
    cfg = _strategy(data, strategy_id)
    reason = strategy_unavailable_reason(cfg)
    completeness = data.get("data_completeness", {}).get("strategy_data_status", {}).get(strategy_id, {})
    return {
        "id": strategy_id,
        "display_name": cfg.get("display_name", strategy_id),
        "description": cfg.get("description", ""),
        "category": cfg.get("category", "other"),
        "tags": cfg.get("tags", []),
        "filter": cfg.get("filter", {}),
        "ranking_factors": cfg.get("ranking_factors", {}),
        "eod_only_fields": list(_eod_fields(cfg)),
        "params": strategy_params(cfg),
        "ui_badge": cfg.get("ui_badge", ""),
        "source": cfg.get("source", ""),
        "data_window": completeness.get("available_in", "realtime"),
        "available_now": not reason and completeness.get("available_in", "realtime") == "realtime",
        "unavailable_reason": reason,
    }


class ApplyRequest(BaseModel):
    strategy_id: str
    symbol: str
    market: str = "CN"
    # 参数覆盖(键须是该策略 params 声明过的阈值), 未声明的键会被静默丢弃
    overrides: dict[str, float] = Field(default_factory=dict)


class ScanRequest(BaseModel):
    strategy_id: str
    market: str = "CN"
    limit: int = Field(50, ge=1)  # 返回 top N
    universe: str = "all"    # all=全市场, watchlist=自选+种子池
    min_score: float = 0.0   # 最低分过滤
    symbol_limit: int = 0    # 0=不限, 否则限制扫描股票数(调试用)
    # 自定义股票池(2026-08-22 共振查询): 传入则优先于 universe,
    # 只扫这几只(如 问小达+问财 合并后的候选), 上限 100 防滥用
    symbols: list[str] = Field(default_factory=list)
    # 参数覆盖(与 apply 同规则): 只认该策略 params 声明过的阈值键
    overrides: dict[str, float] = Field(default_factory=dict)


@router.post("/scan")
async def scan_strategy(
    req: ScanRequest,
    user: User = Depends(get_current_user),
):
    """批量选股: 用策略硬过滤扫描全市场/候选池, 返回通过名单(按分数排序)。

    - universe=all: 全市场 A 股(优先缓存列表, 东财/akshare 兜底)
    - universe=watchlist: 自选 + 内置种子池(快, ~200 只)
    - symbols 非空: 只扫传入的自定义股票池(共振查询精筛用, ≤100 只)
    - 行情走腾讯批量接口(免费, 100 只/批, 盘中含 PE/PB/市值全字段)
    """
    from src.web.stock_list import get_stock_list
    from marketdata.vendors.tencent import TencentQuoteVendor
    from marketdata import Symbol

    data = _load_strategies()
    cfg = effective_config(_strategy(data, req.strategy_id, require_ready=True), req.overrides)

    # 1. 确定扫描股票池
    mkt = (req.market or "CN").strip().upper()
    if req.symbols:
        # 自定义股票池(共振查询): 只保留 6 位数字码, 去重, 截断 100
        symbols = list(dict.fromkeys(s.strip() for s in req.symbols if str(s).strip().isdigit()))
        symbols = [s for s in symbols if len(s) == 6 and s.startswith(("60", "00", "30", "68"))][:100]
    elif req.universe == "watchlist":
        from src.web.database import SessionLocal
        from src.web.models import Stock
        # C3(2026-09-09): 自选池按归属过滤(自己的 + 全局), 此前拉全库所有用户自选
        db = SessionLocal()
        try:
            rows = (
                db.query(Stock)
                .filter(
                    (Stock.user_id == user.id) | (Stock.user_id.is_(None))
                )
                .all()
            )
        finally:
            db.close()
        symbols = [str(s.symbol).strip() for s in rows if str(s.market) == mkt]
        # 内置种子池补充
        from src.core.entry_candidates import MARKET_SCAN_SEED_SYMBOLS
        symbols += [s for s in MARKET_SCAN_SEED_SYMBOLS.get(mkt, []) if s not in symbols]
    else:
        try:
            all_stocks = get_stock_list()
        except Exception as exc:
            logger.warning("获取股票池失败", exc_info=True)
            raise HTTPException(503, "股票池读取失败，请重试。") from exc
        symbols = []
        for s in all_stocks:
            code = str(s.get("symbol") or s.get("code") or "").strip()
            market = str(s.get("market") or s.get("market_code") or "").strip().upper()
            if not code or not code.isdigit():
                continue
            if market != mkt:
                # 兼容缓存里 market 是中文或缺失: A股默认 CN
                if mkt == "CN" and market in ("", "A股", "CN", "SH", "SZ"):
                    pass
                else:
                    continue
            # 只要沪深主板+创业板 6位代码(排除北交所 4/8 开头)
            if mkt == "CN" and not code.startswith(("60", "00", "30", "68")):
                continue
            symbols.append(code)
    symbols = list(dict.fromkeys(symbols))
    if req.symbol_limit and req.symbol_limit > 0:
        symbols = symbols[: req.symbol_limit]
    if not symbols:
        if not req.symbols and req.universe != "watchlist":
            raise HTTPException(503, "未获取到该市场的股票池，请重试。")
        return {"items": [], "total": 0, "scanned": 0, "quoted": 0, "evaluated": 0,
                "coverage": "empty", "evaluated_symbols": [], "message": "股票池内没有可扫描的标的。"}

    # 2. 腾讯批量行情(100只/批)
    vendor = TencentQuoteVendor()
    quote_map: dict[str, dict] = {}
    batch_size = 100
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            syms = [Symbol.parse(c, mkt) for c in batch]
            quotes = vendor.fetch(syms, {})
            for q in quotes:
                d = _quote_to_dict(q)
                code = str(d.get("symbol") or "")
                if code in batch and d.get("market", mkt) == mkt and valid_price(d):
                    quote_map[code] = d
        except Exception as e:
            logger.warning(f"[scan] 批量行情失败 {i}..{i+batch_size}: {e}")

    # 3. 逐只评估
    results = []
    evaluated = []
    for code in symbols:
        q = quote_map.get(code)
        if not q:
            continue
        r = _evaluate_strategy(cfg, q, req.strategy_id, code, mkt)
        if not r["evaluated"]:
            continue
        evaluated.append(code)
        if r["passed"] and r["score"] is not None and r["score"] >= req.min_score:
            results.append(r)

    # 4. 按分数排序, 取 top N
    results.sort(key=lambda x: x["score"], reverse=True)
    top = results[: req.limit]
    return {
        "items": [
            {
                "symbol": r["symbol"],
                "name": quote_map.get(r["symbol"], {}).get("name", ""),
                "market": r["market"],
                "score": r["score"],
                "score_breakdown": r["score_breakdown"],
                "current_data": r["current_data"],
                "missing_fields": r["missing_fields"],
            }
            for r in top
        ],
        "total": len(results),
        "scanned": len(symbols),
        "quoted": len(quote_map),
        "evaluated": len(evaluated),
        "coverage": ("complete" if len(evaluated) == len(symbols)
                     else "partial" if evaluated else "unavailable"),
        # 共振精筛只对明确评估过的标的显示未通过。全市场不回传数千个代码。
        "evaluated_symbols": evaluated if req.symbols else None,
    }


@router.post("/apply")
async def apply_strategy(req: ApplyRequest):
    """应用策略到单只股票: 硬过滤 + 因子打分。

    缺少必要字段时明确返回未评估。
    """
    from src.core.marketdata_client import get_market_data

    data = _load_strategies()
    cfg = effective_config(_strategy(data, req.strategy_id, require_ready=True), req.overrides)

    # 拉取股票行情(用 quotes, 通用接口)
    try:
        quotes = get_market_data().quotes([req.symbol], market=req.market)
    except Exception as e:
        logger.warning(f"拉取行情失败 {req.symbol}: {e}")
        quotes = []

    q = _quote_to_dict(quotes[0]) if quotes else None
    if not q or not valid_price(q) or str(q.get("symbol")) != req.symbol or q.get("market") != req.market:
        raise HTTPException(503, "该标的行情暂不可用，请重试。")

    return _evaluate_strategy(cfg, q, req.strategy_id, req.symbol, req.market)


def _eod_fields(cfg: dict) -> set:
    """从 filter + 顶层 字段里识别哪些是盘后字段。"""
    eod_keys = {"pe_ttm_max", "pe_ttm_min", "pb_max", "pb_min", "market_cap_min", "market_cap_max"}
    f = cfg.get("filter", {})
    found = {k for k in f if k in eod_keys}
    # 顶层也可能有(dual_low 把 pe_ttm_max 放在 cfg 顶层)
    for k in cfg:
        if k in eod_keys:
            found.add(k)
    return found
