"""回测只读端点(B2.4/KI-039)。

`POST /api/backtest/run` —— 需登录; 入参有界(标的数/资金/持有期), 无写操作。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from src.core.backtest.service import normalize_backtest_window, run_backtest
from src.web.api.auth import get_current_user
from src.web.models import User

router = APIRouter()


class BacktestIn(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=20)
    market: str = "CN"
    start_date: str = Field("", description="首个可出信号日期（含），之前行情仅用于均线预热")
    end_date: str = Field("", description="回测截止日期（含），此后行情不参与成交及估值")
    holding_days: int = Field(10, ge=1, le=60)
    stop_pct: float = Field(0.08, ge=0.0, le=0.5)
    target_pct: float = Field(0.15, ge=0.0, le=1.0)
    initial_capital: float = Field(1_000_000.0, gt=0, le=1e10)
    cash_per_trade: float = Field(100_000.0, gt=0, le=1e10)

    @model_validator(mode="after")
    def validate_window(self) -> BacktestIn:
        self.start_date, self.end_date = normalize_backtest_window(self.start_date, self.end_date)
        return self


@router.post("/run")
def run_backtest_endpoint(
    payload: BacktestIn,
    _user: User = Depends(get_current_user),
) -> dict:
    symbols = [s for s in (payload.symbols or []) if str(s).strip()]
    if not symbols:
        raise HTTPException(status_code=400, detail="symbols 不能为空")
    return run_backtest(
        symbols=symbols,
        market=payload.market,
        start_date=payload.start_date or None,
        end_date=payload.end_date or None,
        holding_days=payload.holding_days,
        stop_pct=payload.stop_pct,
        target_pct=payload.target_pct,
        initial_capital=payload.initial_capital,
        cash_per_trade=payload.cash_per_trade,
    )
