"""策略库核心(W4.2/KI-039): YAML 策略的求值与打分实现。

原实现在 `src/web/api/strategies.py`(API 层), 与 `src/core/strategy_engine.py` 形成两套
策略口径。本模块把实现下沉到 core, API 层只做参数校验与响应封装(import 后再导出,
保持既有导入路径可用)。

过滤和评分共享同一套字段约束。由 `tests/test_strategy_semantics.py` 与
`tests/test_strategies_scan.py` 锁定行为。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 可编辑参数(借鉴 tick-stock-panel 的"一文件 + META": 表单与扫描网格由策略自己描述)
# ---------------------------------------------------------------------------
# key 必须与 _evaluate_strategy 实际读的阈值名一一对应 —— 描述与行为脱节比没有描述更坏。
PARAM_DEFS: dict[str, dict] = {
    "price_min":         {"label": "股价下限", "unit": "元", "min": 1, "max": 500, "step": 0.5},
    "price_max":         {"label": "股价上限", "unit": "元", "min": 2, "max": 2000, "step": 1},
    "change_pct_min":    {"label": "涨幅下限", "unit": "%", "min": -10, "max": 10, "step": 0.5},
    "change_pct_max":    {"label": "涨幅上限", "unit": "%", "min": -10, "max": 20, "step": 0.5},
    "volume_ratio_min":  {"label": "量比下限", "unit": "倍", "min": 0, "max": 10, "step": 0.1},
    "volume_ratio_max":  {"label": "量比上限", "unit": "倍", "min": 0.5, "max": 30, "step": 0.5},
    "turnover_rate_min": {"label": "换手率下限", "unit": "%", "min": 0, "max": 30, "step": 0.1},
    "turnover_rate_max": {"label": "换手率上限", "unit": "%", "min": 0, "max": 60, "step": 0.5},
    "pe_ttm_min":        {"label": "PE(TTM)下限", "unit": "倍", "min": 0, "max": 100, "step": 0.01},
    "pe_ttm_max":        {"label": "PE(TTM)上限", "unit": "倍", "min": 1, "max": 300, "step": 0.5},
    "pb_min":            {"label": "PB下限", "unit": "倍", "min": 0, "max": 20, "step": 0.05},
    "pb_max":            {"label": "PB上限", "unit": "倍", "min": 0.1, "max": 50, "step": 0.1},
    "market_cap_min":    {"label": "总市值下限", "unit": "亿", "min": 0, "max": 2000, "step": 10},
    "market_cap_max":    {"label": "总市值上限", "unit": "亿", "min": 10, "max": 50000, "step": 50},
}


def _threshold_value(cfg: dict, key: str):
    """阈值可能写在 `filter:` 下(硬过滤), 也可能写在策略顶层(dual_low 的 pe/pb/市值写法)。"""
    if key in (cfg.get("filter") or {}):
        return cfg["filter"][key], "filter"
    if key in cfg:
        return cfg[key], "top"
    return None, None


def strategy_params(cfg: dict) -> list[dict]:
    """该策略的可编辑参数表(前端据此自动渲染表单, 不必为每个策略写一遍控件)。

    顺序 = 声明顺序; `meta.params.<key>` 只做**覆盖**(改 label/min/max/step 或加 help),
    不能凭空引入新键 —— 新键必须先在 PARAM_DEFS 与求值器里成对出现。
    """
    meta = (cfg.get("meta") or {}).get("params") or {}
    out: list[dict] = []
    for key, spec in PARAM_DEFS.items():
        value, _where = _threshold_value(cfg, key)
        if value is None:
            continue
        p = {**spec, "key": key, "value": value}
        p.update({k: v for k, v in (meta.get(key) or {}).items() if v is not None})
        out.append(p)
    return out


def effective_config(cfg: dict, overrides: dict | None) -> dict:
    """把调用方的参数覆盖合并进策略配置(返回副本, 不改原 cfg)。

    只接受 `strategy_params()` 声明过的键 —— 未声明的键静默丢弃, 不抛错也不生效:
    防止有人借"覆盖"改 ranking 权重之外的结构字段(如整段 filter/ranking_factors)。
    """
    if not overrides:
        return cfg
    allowed = {p["key"] for p in strategy_params(cfg)}
    merged = {**cfg, "filter": {**(cfg.get("filter") or {})}}
    dropped = []
    for key, raw in overrides.items():
        if key not in allowed:
            dropped.append(key)
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            dropped.append(key)
            continue
        if not math.isfinite(val):
            dropped.append(key)
            continue
        _v, where = _threshold_value(cfg, key)
        if where == "filter":
            merged["filter"][key] = val
        else:
            merged[key] = val
    if dropped:
        logger.warning("策略参数覆盖被忽略(未声明或非数值): %s", dropped)
    return merged


def _quote_to_dict(q) -> dict:
    """Quote 对象 → dict(与 apply 现有归一化输出同形)。"""
    if q is None:
        return {}
    if isinstance(q, dict):
        return q
    if hasattr(q, "__dict__"):
        return {k: v for k, v in vars(q).items() if not k.startswith("_")}
    return {"current_price": getattr(q, "current_price", None)}


def _amount_score(yuan: float) -> float:
    """按既有三个成交额锚点分段线性插值，单位始终为元。"""
    if yuan <= 100_000_000:
        return 50 * (yuan - 10_000_000) / 90_000_000
    return 50 + 50 * (yuan - 100_000_000) / 400_000_000


def _pe_score(pe: float) -> float:
    # 极低 PE 可能源于一次性收益。
    return min(55.0 if pe < 3 else 100.0, 100 - pe * 3.3)


# 阈值按原字段比较；过滤和评分不能从“有一条报价”推断为“所有因子均就绪”。
_FILTER_FIELDS = {
    "price": "current_price", "change_pct": "change_pct",
    "volume_ratio": "volume_ratio", "turnover_rate": "turnover_rate",
    "pe_ttm": "pe_ttm", "pb": "pb_ratio", "market_cap": "total_market_value",
    "dark_flow_net": "dark_flow_net",
}

# 实际执行函数即支持清单。禁止给未接入的因子分配默认分、重分配权重或以量比代替。
_FACTORS: dict[str, tuple[tuple[str, ...], Callable[..., float]]] = {
    "low_pe": (("pe_ttm",), _pe_score),
    "low_pb": (("pb_ratio",), lambda pb: 100 - pb * 25),
    "volume_ratio": (("volume_ratio",), lambda ratio: ratio * 50),
    "change_pct": (("change_pct",), lambda pct: 50 + pct * 10),
    "turnover_rate": (("turnover_rate",), lambda rate: rate * 12.5),
    "stable_amount": (("amount",), _amount_score),
    "stable": (("turnover_rate", "volume_ratio"),
               lambda rate, ratio: 100 - abs(rate - 2) * 20 - abs(ratio - 1) * 15),
    "oversold": (("change_pct",), lambda pct: 50 - pct * 10),
    "reversal": (("change_pct",), lambda pct: 100 + min(0.0, pct) * 10),
}

_FACTOR_NAMES = {
    "dark_flow_net": "暗盘净额", "divergence_strength": "明暗盘背离强度",
    "sentiment_fit": "情绪匹配度", "momentum": "动量", "catalyst_score": "事件催化评分",
}


def _thresholds(cfg: dict) -> dict:
    # 兼容 dual_low 在顶层声明估值阈值，filter 内的同名项优先。
    top = {k: v for k, v in cfg.items() if k.endswith(("_min", "_max"))}
    return {**top, **(cfg.get("filter") or {})}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    return float(value) if math.isfinite(value) else None


def valid_price(quote: dict) -> bool:
    price = _number(quote.get("current_price"))
    return price is not None and price > 0


def strategy_unavailable_reason(cfg: dict, *, quote_only: bool = True) -> str | None:
    """单股、批量和目录共用，避免展示了条件但执行时静默丢弃。"""
    thresholds = _thresholds(cfg)
    ranking = cfg.get("ranking_factors") or {}
    for key, value in thresholds.items():
        prefix, _, op = key.rpartition("_")
        if prefix not in _FILTER_FIELDS or op not in {"min", "max"} or _number(value) is None:
            return "策略含未支持的过滤条件，暂不能评估。"
    if any(_number(w) is None or w < 0 for w in ranking.values()):
        return "策略评分权重无效，暂不能评估。"
    missing = [k for k in ranking if k not in _FACTORS]
    if quote_only and any(key.startswith("dark_flow_net_") for key in thresholds) and "dark_flow_net" not in missing:
        missing.append("dark_flow_net")
    if missing:
        names = "、".join(_FACTOR_NAMES.get(k, k) for k in missing)
        return f"当前行情缺少{names}，暂不能评估。"
    return None


def _evaluate_strategy(cfg: dict, q: dict, strategy_id: str, symbol: str, market: str) -> dict:
    """不完整的评估不参与排名。硬条件不满足与字段无法验证分开记录。"""
    data = {key: _number(q.get(key)) for key in _FILTER_FIELDS.values()}
    if q.get("pe_ttm") is None:
        data["pe_ttm"] = _number(q.get("pe_ratio"))
    data["amount"] = _number(q.get("amount") if q.get("amount") is not None else q.get("turnover"))
    missing: list[str] = []
    failures: list[dict] = []
    reason = strategy_unavailable_reason(cfg, quote_only=False)
    for key, threshold in _thresholds(cfg).items():
        prefix, _, op = key.rpartition("_")
        field = _FILTER_FIELDS.get(prefix)
        if not field or op not in {"min", "max"} or _number(threshold) is None:
            missing.append(key)
            continue
        value = data[field]
        if value is None or (field == "current_price" and value <= 0):
            missing.append(field)
        elif (op == "min" and value < threshold) or (op == "max" and value > threshold):
            failures.append({"field": field, "actual": value, "required": op, "threshold": threshold})

    score = 50.0
    breakdown = []
    ranking = cfg.get("ranking_factors") or {}
    for factor, weight in ranking.items():
        if factor not in _FACTORS or _number(weight) is None or weight < 0:
            missing.append(factor)
            continue
        fields, score_fn = _FACTORS[factor]
        absent = [
            f for f in fields
            if data[f] is None or (f in {"pe_ttm", "pb_ratio", "amount"} and data[f] <= 0)
        ]
        if absent:
            # 已明确不符合硬条件的负 PE 等不当成行情缺失。
            missing.extend(f for f in absent if not any(item["field"] == f for item in failures))
            continue
        values = [data[f] for f in fields]
        points = max(0.0, min(100.0, score_fn(*values)))
        score += (points - 50) * weight
        raw = values[0] if len(values) == 1 else f"turnover={values[0]}, vol_ratio={values[1]}"
        breakdown.append({"factor": factor, "raw": raw, "score": round(points, 1), "weight": rounding_safe(weight)})

    data["market_cap"] = data.pop("total_market_value")
    if data["dark_flow_net"] is None:
        data.pop("dark_flow_net")
    evaluated = not missing and not reason
    return {
        "strategy_id": strategy_id, "symbol": symbol, "market": market,
        "evaluated": evaluated, "passed": evaluated and not failures,
        "score": max(0, min(100, round(score, 1))) if evaluated and len(breakdown) == len(ranking) else None,
        "score_breakdown": breakdown, "failed_filters": failures,
        "missing_fields": list(dict.fromkeys(missing)), "current_data": data,
        "unavailable_reason": reason,
    }


def rounding_safe(v):
    if v is None:
        return 0
    try:
        return round(float(v), 2)
    except Exception:
        return 0
