"""轻量事件式回测内核(纯 Python,无第三方依赖)。

职责:给定信号 + 历史 K 线 → 模拟「信号次日开盘入场、逐日止损/止盈/到期平仓」,
扣 A 股交易成本,产出每笔交易、净值曲线与绩效指标。

设计取舍(Phase 0):
- 入场:信号日之后的**下一交易日开盘价**入场(无未来函数);T+1 起才可平仓(符合 A 股)。
- 平仓(event):逐日检查止损/止盈;同日双触保守判为先止损;达最大持有交易日按收盘平。
- 跳空:开盘已越过止损/止盈则按开盘价成交(gap)。
- 仓位:默认每笔固定名义资金,买 A 股 100 股整数倍(可注入 sizer 供 Phase 1 替换)。
- 净值曲线(B0.1, 2026-09-09):**逐交易日 mark-to-market** —— 现金 + 持仓按当日收盘市值,
  与 metrics.py 的契约(逐日净值序列)一致; 年化/夏普/最大回撤均由此口径计算。

已知限制(涨跌停, B0.2 部分建模):
- ✅ 已建模: 一字涨停/跌停(全天封死)不可成交, 顺延到下一可成交日(见 _buyable/_sellable);
  ST 涨跌停幅度 5% 由调用方通过 Signal.is_st 标注; 成交量参与率上限。
- ⚠️ 未建模(详见 docs/backtest_known_limits.md):
  1. 盘中触及涨停但未封死 —— 实际可排队成交, 本引擎按可成交处理(乐观);
  2. 涨停打开/回封的动态判定 —— 需要分钟级数据, 日K粒度无法区分;
  3. 板块属性自动判定(主板 10%/创业板 20%/科创板 20%/北交所 30%) ——
     目前仅靠 is_st 布尔区分 5%/10%, 创业板/科创板/北交所需调用方自行核对前收。
- 以上限制会使回测收益**系统性偏乐观**(尤其涨停打板策略), 使用回测结论时须知悉。

另提供 horizon_return():复刻 strategy_engine.evaluate_strategy_outcomes 口径,用于交叉验证。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from typing import Callable

from src.core.backtest import metrics as M
from src.core.backtest.cost_model import CostModel
from src.core.backtest.data_adapter import PriceBar, first_index_after
from src.core.limit_rules import limit_down_price, limit_up_price
from src.core.trading_calendar import add_trading_days


@dataclass(frozen=True)
class Signal:
    """一条待回测信号(对齐 StrategySignalRun 的可执行字段)。"""

    symbol: str
    market: str
    signal_date: str                  # YYYY-MM-DD(信号产生日)
    entry_price: float | None = None  # None = 用下一交易日开盘价
    stop_loss: float | None = None
    target_price: float | None = None
    holding_days: int = 10            # 最大持有交易日(event 模式)
    is_st: bool = False               # B0.2: ST 涨跌停幅度 5%(代码无法判, 由调用方标注)


@dataclass
class BTTrade:
    symbol: str
    market: str
    entry_date: str
    entry_price: float
    exit_date: str
    exit_price: float
    quantity: int
    pnl: float
    pnl_pct: float
    fees: float
    exit_reason: str  # stop_loss | target | expire | eod
    holding_bars: int


@dataclass
class OpenPosition:
    """已买入但截至样本末日仍无法卖出的仓位。按收盘价估值，未扣卖出费用。"""

    symbol: str
    market: str
    entry_date: str
    entry_price: float
    quantity: int
    mark_date: str
    mark_price: float
    unrealized_pnl: float


@dataclass
class BacktestResult:
    trades: list[BTTrade]
    equity_curve: list[float]
    equity_dates: list[str]
    metrics: dict
    initial_capital: float
    skipped: int = 0
    skipped_cash: int = 0   # B2.1: 因现金不足被跳过
    skipped_slots: int = 0  # B2.1: 因并发持仓上限被跳过
    open_positions: list[OpenPosition] = field(default_factory=list)


PositionSizer = Callable[[float], int]  # price -> qty


def simulate_exit(
    bars: list[PriceBar],
    entry_idx: int,
    *,
    stop: float | None,
    target: float | None,
    max_hold: int,
    sellable: Callable[[int], bool] | None = None,
) -> tuple[float, str, str, int] | None:
    """逐日止损/止盈/到期撮合，供单笔与组合引擎共用。

    返回 (exit_price, exit_date, exit_reason, holding_bars)。
    - T+1: 入场日当天不检查(从 entry_idx+1 起);
    - 跳空: 开盘已越过止损/止盈按开盘价成交;
    - 一字跌停(sellable(j)=False)时止损/到期顺延到下一可成交日;
    - 全程未触发时，仅在末日可卖出才按收盘价平仓，否则返回 None。
    """
    is_sellable = sellable or (lambda _j: True)
    for j in range(entry_idx + 1, len(bars)):
        held = j - entry_idx
        bar = bars[j]
        if bar.date <= bars[entry_idx].date or not is_sellable(j):
            continue
        if stop and stop > 0:
            if bar.open <= stop:  # 跳空跌破
                return bar.open, bar.date, "stop_loss", held
            elif bar.low <= stop:
                return stop, bar.date, "stop_loss", held
        if target and target > 0:
            if bar.open >= target:  # 跳空冲高
                return bar.open, bar.date, "target", held
            if bar.high >= target:
                return target, bar.date, "target", held
        if held >= max_hold:
            return bar.close, bar.date, "expire", held
        if j == len(bars) - 1:
            return bar.close, bar.date, "eod", held
    return None


def fixed_cash_sizer(cash_per_trade: float, lot: int = 100) -> PositionSizer:
    """每笔固定名义资金,买入 lot 的整数倍。"""

    def _size(price: float) -> int:
        if price <= 0:
            return 0
        lots = int((cash_per_trade / price) // lot)
        return max(0, lots * lot)

    return _size


def _parse_day(s):
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


class Backtester:
    def __init__(
        self,
        cost_model: CostModel | None = None,
        initial_capital: float = 1_000_000.0,
        cash_per_trade: float = 100_000.0,
        lot: int = 100,
        sizer: PositionSizer | None = None,
        participation_rate: float = 0.05,
    ) -> None:
        self.cost = cost_model or CostModel()
        self.initial_capital = float(initial_capital)
        self.lot = max(1, int(lot))
        self.participation_rate = max(0.0, float(participation_rate))
        self.sizer = sizer or fixed_cash_sizer(cash_per_trade, lot)

    def _buyable(self, bars: list[PriceBar], idx: int, signal: Signal) -> bool:
        """一字涨停(全天封死)时买不进 → False; 无法判定(非 A 股代码/缺昨收) → True。"""
        up = limit_up_price(
            signal.symbol, bars[idx - 1].close if idx > 0 else None, signal.is_st
        )
        if up is None:
            return True
        bar = bars[idx]
        return not (bar.open >= up - 1e-9 and bar.high <= up + 1e-9)

    def _sellable(self, bars: list[PriceBar], idx: int, signal: Signal) -> bool:
        """一字跌停或无有效成交量时不能卖出。"""
        bar = bars[idx]
        if not bar.volume or not isfinite(bar.volume) or bar.volume <= 0:
            return False
        dn = limit_down_price(
            signal.symbol, bars[idx - 1].close if idx > 0 else None, signal.is_st
        )
        if dn is None:
            return True
        return not (bar.open <= dn + 1e-9 and bar.low >= dn - 1e-9)

    def _cap_qty(self, qty: int, volume: float) -> int:
        """按当日成交量参与率裁剪(向下取整到一手); 无成交量数据 → 0(保守不可成交)。"""
        try:
            vol = float(volume or 0.0)
        except Exception:
            vol = 0.0
        if not isfinite(vol) or vol <= 0 or qty <= 0:
            return 0
        cap = int(vol * self.participation_rate)
        cap = (cap // self.lot) * self.lot
        return int(min(int(qty), cap))

    def _candidate(
        self, signal: Signal, bars: list[PriceBar]
    ) -> tuple[int, float, int] | None:
        """入场受涨停、容量及 T+1 样本边界限制。末日才可买入的信号跳过。"""
        ei = first_index_after(bars, signal.signal_date)
        while ei is not None and ei < len(bars) and bars[ei].date < bars[-1].date:
            bar = bars[ei]
            px = round(bar.open if signal.entry_price is None else float(signal.entry_price), 4)
            if isfinite(px) and px > 0 and self._buyable(bars, ei, signal):
                q = self._cap_qty(self.sizer(px), bar.volume)
                if q > 0:
                    return ei, px, q
            ei += 1
        return None

    def _settle(
        self, signal: Signal, bars: list[PriceBar], entry_idx: int, entry_price: float, qty: int,
    ) -> BTTrade | OpenPosition:
        """按实际入场数量结算。无法平仓时保留敞口，不虚构回款。"""
        fill = simulate_exit(
            bars,
            entry_idx,
            stop=signal.stop_loss,
            target=signal.target_price,
            max_hold=max(1, int(signal.holding_days or 10)),
            sellable=lambda j: self._sellable(bars, j, signal),
        )
        if fill is None:
            buy = self.cost.fill("buy", entry_price, qty)
            return OpenPosition(
                symbol=signal.symbol, market=signal.market, entry_date=bars[entry_idx].date,
                entry_price=entry_price, quantity=qty, mark_date=bars[-1].date,
                mark_price=bars[-1].close, unrealized_pnl=round(buy.cash_delta + qty * bars[-1].close, 4),
            )
        exit_price, exit_date, exit_reason, held = fill
        # 成交、盈亏与净值重放用同一精度，避免高精度复权价在重放时产生尾差。
        exit_price = round(exit_price, 4)
        rt = self.cost.round_trip_pnl(entry_price, exit_price, qty)
        return BTTrade(
            symbol=signal.symbol,
            market=signal.market,
            entry_date=bars[entry_idx].date,
            entry_price=entry_price,
            exit_date=exit_date,
            exit_price=exit_price,
            quantity=qty,
            pnl=rt["pnl"],
            pnl_pct=rt["pnl_pct"],
            fees=rt["total_cost"],
            exit_reason=exit_reason,
            holding_bars=held,
        )

    def run_single(self, signal: Signal, bars: list[PriceBar]) -> BTTrade | None:
        """只返回已平仓交易。批量 run 另行保留未平仓仓位及浮动盈亏。"""
        candidate = self._candidate(signal, bars)
        if candidate is None:
            return None
        result = self._settle(signal, bars, *candidate)
        return result if isinstance(result, BTTrade) else None

    @staticmethod
    def _bar_key(trade: BTTrade | OpenPosition, bars_by_symbol: dict):
        """定位该笔交易在 bars_by_symbol 中的键((symbol, market) 优先, 退化为 symbol)。"""
        key = (trade.symbol, trade.market)
        if key in bars_by_symbol:
            return key
        if trade.symbol in bars_by_symbol:
            return trade.symbol
        return None

    def _daily_equity_curve(
        self, trades: list[BTTrade | OpenPosition], bars_by_symbol: dict
    ) -> tuple[list[float], list[str]]:
        """逐交易日净值曲线 = 现金 + 持仓当日收盘市值(含浮动盈亏)。

        B0.1(2026-09-09): 原实现按平仓笔累积已实现盈亏, 与 metrics.py 的
        "逐交易日净值"契约不符, 导致年化/夏普按笔年化、最大回撤忽略持仓期浮亏。
        """
        if not trades:
            return [self.initial_capital], [""]

        start = min(t.entry_date for t in trades)
        end = max(t.exit_date if isinstance(t, BTTrade) else t.mark_date for t in trades)
        all_dates = sorted(
            {
                b.date
                for bars in bars_by_symbol.values()
                for b in bars
                if start <= b.date <= end
            }
        )
        if not all_dates:
            return [self.initial_capital], [""]

        close_by_key: dict = {}
        for key, bars in bars_by_symbol.items():
            close_by_key[key] = {b.date: b.close for b in bars}

        entries: dict[str, list[tuple[int, BTTrade | OpenPosition]]] = {}
        exits: dict[str, list[tuple[int, BTTrade]]] = {}
        for idx, t in enumerate(trades):
            entries.setdefault(t.entry_date, []).append((idx, t))
            if isinstance(t, BTTrade):
                exits.setdefault(t.exit_date, []).append((idx, t))

        cash = self.initial_capital
        open_pos: list[dict] = []
        curve: list[float] = []
        dates: list[str] = []

        for d in all_dates:
            # 先出场(回款)再入场(占款), 同日不重复计
            for idx, t in exits.get(d, []):
                sell = self.cost.fill("sell", t.exit_price, t.quantity)
                cash += sell.cash_delta
                open_pos = [p for p in open_pos if p["tid"] != idx]
            for idx, t in entries.get(d, []):
                buy = self.cost.fill("buy", t.entry_price, t.quantity)
                cash += buy.cash_delta
                open_pos.append(
                    {
                        "tid": idx,
                        "key": self._bar_key(t, bars_by_symbol),
                        "qty": t.quantity,
                        "last_price": t.entry_price,
                    }
                )

            mv = 0.0
            for p in open_pos:
                px = close_by_key.get(p["key"], {}).get(d)
                if px is not None:
                    p["last_price"] = px
                mv += p["qty"] * p["last_price"]  # 无当日行情时沿用最后收盘，保留已有浮亏
            curve.append(round(cash + mv, 4))
            dates.append(d)

        return curve, dates

    def _result(
        self, positions: list[BTTrade | OpenPosition], bars_by_symbol: dict, skipped: int,
        *, skipped_cash: int = 0, skipped_slots: int = 0,
    ) -> BacktestResult:
        curve, dates = self._daily_equity_curve(positions, bars_by_symbol)
        M.validate_equity_curve(curve, dates)
        trades = [p for p in positions if isinstance(p, BTTrade)]
        pending = [p for p in positions if isinstance(p, OpenPosition)]
        # 对外仍是一日一个收盘净值。绩效以首次买入前的资金为起点，包含首日损益和费用。
        series = [self.initial_capital, *curve] if positions else curve
        metrics = M.summarize(series, [t.pnl for t in trades])
        metrics["unrealized_pnl"] = round(sum(p.unrealized_pnl for p in pending), 4)
        return BacktestResult(
            trades=trades, open_positions=pending, equity_curve=curve, equity_dates=dates,
            metrics=metrics, initial_capital=self.initial_capital, skipped=skipped,
            skipped_cash=skipped_cash, skipped_slots=skipped_slots,
        )

    def run(
        self, signals: list[Signal], bars_by_symbol: dict
    ) -> BacktestResult:
        """批量回测, 聚合逐日净值曲线与绩效指标。

        bars_by_symbol: 键可为 (symbol, market) 或 symbol。
        """
        positions: list[BTTrade | OpenPosition] = []
        for sig in signals:
            bars = bars_by_symbol.get((sig.symbol, sig.market)) or bars_by_symbol.get(sig.symbol)
            if not bars:
                continue
            candidate = self._candidate(sig, bars)
            if candidate is not None:
                positions.append(self._settle(sig, bars, *candidate))
        return self._result(positions, bars_by_symbol, len(signals) - len(positions))


def horizon_return(signal: Signal, bars: list[PriceBar], horizon_days: int) -> float | None:
    """复刻 strategy_engine.evaluate_strategy_outcomes 口径,用于交叉验证。

    B0.3(2026-09-09): target_day = signal_date 起第 horizon_days 个**交易日**
    (原实现用自然日 → "5 日"实为约 3 个交易日); outcome = target_day **当日**收盘,
    缺失即 None(不再回退更早收盘)。
    """
    snap = _parse_day(signal.signal_date)
    base = signal.entry_price
    if snap is None or not bars or not base or base <= 0:
        return None
    target = add_trading_days(snap, int(horizon_days)).isoformat()
    for b in bars:
        if b.date == target:
            return (b.close - base) / base * 100.0
    return None
