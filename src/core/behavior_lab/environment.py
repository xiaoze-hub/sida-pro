# -*- coding: utf-8 -*-
"""P3a 行为画像的「环境」分档 —— 只用**开盘前可知**的信息。

## 口径（ENV_VERSION = idx_trend_v1）
- 基准指数：上证综指（`index_daily.code='000001'`，`market='CN'`），日频收盘。
- 对某交易日 D 的环境，取 **D 之前最近一个已完成交易日** 的收盘，算：
  - `ma20` / `ma60`：该日及之前 20 / 60 个交易日的收盘均线；
  - `up`   = close > ma20 且 ma20 >= ma60（中期向上）
  - `down` = close < ma20 且 ma20 <= ma60（中期向下）
  - `range`= 其余（均线纠缠/反复）
- 不足 60 根 → `unknown`，并在 `reason` 写清缺多少根，**不猜档位**。

## 为什么不用当日收盘
用当日收盘分档 = 用收盘后才知道的信息去解释盘中成交，属于前视。
所以固定「前一交易日收盘定档」，并在返回值里带 `basis='前收（开盘前可知）'`。

## 附加：指数机会成本
`EnvironmentResolver.return_between(start, end)` 用同一份指数序列算同期指数涨跌幅，
供反事实里的「资金占用机会成本」使用；取不到就返回 None（不填 0）。
"""
from __future__ import annotations

import logging
import statistics
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.core.behavior_lab import consent as consent_mod

logger = logging.getLogger(__name__)

ENV_VERSION = "idx_trend_v1"
DEFAULT_INDEX = "000001"

ENV_LABELS: dict[str, str] = {
    "up": "指数上行",
    "range": "指数震荡",
    "down": "指数下行",
    "unknown": "环境未知",
}
ENV_ORDER = ("up", "range", "down", "unknown")


def _has(engine: Engine, name: str) -> bool:
    return consent_mod._has(engine, name)


class EnvironmentResolver:
    """按日解析环境（一次运行内缓存指数序列，避免逐笔重复查库）。"""

    def __init__(self, engine: Engine, *, index_code: str = DEFAULT_INDEX,
                 lookback: int = 400):
        self.engine = engine
        self.index_code = str(index_code or DEFAULT_INDEX)
        self.lookback = int(lookback)
        self._series: list[tuple[str, float]] | None = None
        self._cache: dict[str, dict[str, Any]] = {}

    # ── 指数序列 ─────────────────────────────────────────────
    def series(self) -> list[tuple[str, float]]:
        """[(trade_date, close)] 升序；取不到返回空列表（不编造）。"""
        if self._series is not None:
            return self._series
        rows: list[tuple[str, float]] = []
        if _has(self.engine, "index_daily"):
            try:
                with self.engine.connect() as conn:
                    raw = conn.execute(
                        text(
                            "SELECT trade_date, close FROM index_daily "
                            "WHERE code=:c AND market='CN' AND close IS NOT NULL "
                            "ORDER BY trade_date DESC LIMIT :n"
                        ),
                        {"c": self.index_code, "n": self.lookback},
                    ).fetchall()
                for day, close in reversed(raw):
                    try:
                        val = float(close)
                    except (TypeError, ValueError):
                        continue
                    if val > 0:
                        rows.append((str(day)[:10], val))
            except Exception as exc:  # noqa: BLE001 —— 读失败 = 未知，不是 0
                logger.warning("指数日线读取失败(%s): %s", self.index_code, type(exc).__name__)
        self._series = rows
        return rows

    def close_on_or_before(self, day: str) -> tuple[str, float] | None:
        """<= day 的最近一根收盘（严格按日期比较，不拿以后的 bar 顶替）。"""
        target = str(day or "")[:10]
        if not target:
            return None
        best: tuple[str, float] | None = None
        for d, c in self.series():
            if d <= target:
                best = (d, c)
            else:
                break
        return best

    def return_between(self, start: str, end: str) -> float | None:
        """[start, end] 同期指数涨跌幅（小数）。任一端取不到 → None。"""
        a = self.close_on_or_before(start)
        b = self.close_on_or_before(end)
        if not a or not b or a[0] == b[0] or a[1] <= 0:
            return None
        return b[1] / a[1] - 1.0

    # ── 环境分档 ─────────────────────────────────────────────
    def for_day(self, day: str) -> dict[str, Any]:
        key_day = str(day or "")[:10]
        if key_day in self._cache:
            return self._cache[key_day]
        result = self._resolve(key_day)
        self._cache[key_day] = result
        return result

    def _resolve(self, day: str) -> dict[str, Any]:
        base: dict[str, Any] = {
            "key": "unknown",
            "label": ENV_LABELS["unknown"],
            "basis": "前一交易日收盘（开盘前可知）",
            "version": ENV_VERSION,
            "index_code": self.index_code,
            "as_of": None,
            "close": None,
            "ma20": None,
            "ma60": None,
            "vol20_pct": None,
            "reason": "",
        }
        if not day:
            base["reason"] = "成交日期缺失"
            return base
        series = self.series()
        if not series:
            base["reason"] = f"取不到基准指数 {self.index_code} 的日线（index_daily 为空）"
            return base
        prev = [row for row in series if row[0] < day]
        if len(prev) < 61:
            base["reason"] = f"前置交易日不足：需要 61 根，实得 {len(prev)} 根"
            return base
        window = prev[-61:]
        closes = [c for _, c in window]
        last_day, last_close = window[-1]
        ma20 = sum(closes[-20:]) / 20.0
        ma60 = sum(closes[-60:]) / 60.0
        rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes)) if closes[i - 1] > 0]
        vol20 = statistics.pstdev(rets[-20:]) * 100 if len(rets) >= 20 else None
        if last_close > ma20 and ma20 >= ma60:
            key = "up"
        elif last_close < ma20 and ma20 <= ma60:
            key = "down"
        else:
            key = "range"
        base.update({
            "key": key,
            "label": ENV_LABELS[key],
            "as_of": last_day,
            "close": round(last_close, 4),
            "ma20": round(ma20, 4),
            "ma60": round(ma60, 4),
            "vol20_pct": round(vol20, 3) if vol20 is not None else None,
        })
        return base


def resolve_environment(engine: Engine, day: str, *, index_code: str = DEFAULT_INDEX) -> dict[str, Any]:
    """单日解析（无缓存的一次性调用，测试与调试用）。"""
    return EnvironmentResolver(engine, index_code=index_code).for_day(day)


def environment_label(key: str | None) -> str:
    return ENV_LABELS.get(str(key or "unknown"), ENV_LABELS["unknown"])
