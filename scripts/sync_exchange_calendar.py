"""将 A 股交易日模块原样分发给独立预测引擎。由 tests/test_calendar_parity.py 检查一致性。"""
from pathlib import Path
from shutil import copyfile


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    copyfile(root / "src/core/cn_exchange_days.py", root / "forecast_lib/cn_exchange_days.py")
