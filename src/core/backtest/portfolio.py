"""组合级回测撮合(B2.1)。

与 `Backtester.run`(逐信号独立回测、各笔独占固定资金)的区别: 本引擎维护**共享现金账户
与持仓槽位**, 在现金不足 / 并发上限 / 成交量容量约束下决定哪些信号真正成交, 并按日
mark-to-market 出净值曲线。

约束(全部可配):
- 现金: 建仓支出(含费) ≤ 当前可用现金(不足则按手数缩量, 缩不到一手则跳过);
- 并发: 同时持仓数 ≤ `max_positions`(同日出场先释放槽位);
- 仓位: 单笔目标名义 = `initial_capital × position_pct`;
- 容量: 单笔 ≤ 当日成交量 × `participation_rate`(与 B0.2 同口径);
- 涨跌停: 一字涨停买不进 / 一字跌停卖不出(复用内核规则与 `simulate_exit`)。
"""

from __future__ import annotations

from dataclasses import dataclass

from src.core.backtest.cost_model import CostModel
from src.core.backtest.engine import (
    BacktestResult,
    Backtester,
    BTTrade,
    OpenPosition,
    Signal,
)


@dataclass
class PortfolioConfig:
    initial_capital: float = 1_000_000.0
    position_pct: float = 0.10   # 单笔目标名义占期初资金比例
    max_positions: int = 10      # 并发持仓上限
    lot: int = 100
    participation_rate: float = 0.05


class PortfolioBacktester:
    """共享资金账户的组合级回测。"""

    def __init__(self, config: PortfolioConfig | None = None, cost_model: CostModel | None = None):
        self.cfg = config or PortfolioConfig()
        self.cost = cost_model or CostModel()
        # 复用内核的涨跌停/容量/单笔撮合规则(不重复实现)
        self._single = Backtester(
            cost_model=self.cost,
            initial_capital=self.cfg.initial_capital,
            cash_per_trade=self.cfg.initial_capital * self.cfg.position_pct,
            lot=self.cfg.lot,
            participation_rate=self.cfg.participation_rate,
        )

    def run(self, signals: list[Signal], bars_by_symbol: dict) -> BacktestResult:
        """按入场日时序撮合: 先释放到期/出场, 再受现金与槽位约束建仓。"""
        planned = []
        for sig in signals:
            bars = bars_by_symbol.get((sig.symbol, sig.market)) or bars_by_symbol.get(sig.symbol)
            if not bars:
                continue
            cand = self._single._candidate(sig, bars)
            if cand is None:
                continue
            ei, px, qty = cand
            planned.append(
                {
                    "sig": sig,
                    "bars": bars,
                    "entry_idx": ei,
                    "entry_date": bars[ei].date,
                    "entry_price": px,
                    "want_qty": qty,
                }
            )

        planned.sort(key=lambda x: (x["entry_date"], x["sig"].symbol))

        cash = float(self.cfg.initial_capital)
        open_pos: list[BTTrade | OpenPosition] = []
        positions: list[BTTrade | OpenPosition] = []
        skipped_cash = skipped_slots = 0

        for p in planned:
            d = p["entry_date"]
            # 1) 先释放当日及之前出场的持仓(回款 + 腾槽位)
            still_open = []
            for op in open_pos:
                if isinstance(op, BTTrade) and op.exit_date <= d:
                    # 建仓支出已在入场日扣减; 出场仅回款(含卖出规费)
                    cash += self.cost.fill("sell", op.exit_price, op.quantity).cash_delta
                else:
                    still_open.append(op)
            open_pos = still_open

            # 2) 并发上限
            if len(open_pos) >= max(1, int(self.cfg.max_positions)):
                skipped_slots += 1
                continue

            # 3) 现金约束: 目标手数买不起则按手数缩量
            qty = int(p["want_qty"])
            lot = max(1, int(self.cfg.lot))
            while qty >= lot and -self.cost.fill("buy", p["entry_price"], qty).cash_delta > cash:
                qty -= lot
            if qty < lot:
                skipped_cash += 1
                continue

            buy = self.cost.fill("buy", p["entry_price"], qty)
            cash += buy.cash_delta  # 负数
            position = self._single._settle(
                p["sig"], p["bars"], p["entry_idx"], p["entry_price"], qty,
            )
            open_pos.append(position)
            positions.append(position)

        return self._single._result(
            positions, bars_by_symbol, len(signals) - len(positions),
            skipped_cash=skipped_cash,
            skipped_slots=skipped_slots,
        )
