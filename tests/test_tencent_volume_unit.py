# -*- coding: utf-8 -*-
"""腾讯行情成交量单位: 科创板(688/689)字段本来就给「股」(2026-12-12 事故回归)。

## 事故现场(生产 `indicator_calibration` 连续多日判红)

`app_jobs.indicator_calibration` 每天 16:10 都报「恒等式违规 1 / 跨源不一致 1 处」,
违规标的固定是 **688008**、固定是 **tencent** 源, dev≈99%(= 量差整整 100 倍):

    tencent 688008 vol=3,196,009,400  (实际 31,960,094 股 × 100)
    eastmoney 688008 vol=31,960,100
    tq        688008 vol=31,960,000

根因: `_to_shares()` 对 CN **无条件** ×100(手→股), 但腾讯对科创板直接返回「股」。

## 判据不是猜的: 用 amt/vol/price 反算单位

`amt / vol / price`: 手口径 ≈100, 股口径 ≈1。2026-12-12 收盘后一次批量实测:

    科创板 6/6  ≈1     : 688008 0.985 / 688981 1.013 / 688111 1.002 /
                         688036 0.992 / 688599 0.988 / 689009 0.976
    非科创 10/10 ≈100  : 300476 96.95 / 301269 100.06 / 600519 99.60 /
                         601318 100.08 / 000001 99.74 / 002361 99.31 /
                         300750 98.70 / 603823 97.49 / bj920002 98.52

下面的 `_KCB_LINE` / `_MAIN_LINE` 就是当天 `qt.gtimg.cn` 的**原始报文**(逐字复制,
只把引号转义去掉), 不是编的样例 —— 断言直接吃原始行, 保证解析路径与线上一致。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "packages/marketdata/src"))

from marketdata.vendors.tencent import _is_star_board, _parse_line, _to_shares  # noqa: E402

#: 2026-12-11 收盘后原始报文 (688008 澜起科技): parts[6] = 31960094 (股)
_KCB_LINE = (
    'v_sh688008="1~澜起科技~688008~143.69~147.40~142.98~31960094~15387708~16572386'
    "~143.65~100~143.50~15~143.48~128~143.40~39~143.35~9~143.69~8~143.70~4~143.71~12"
    "~143.73~15~143.74~21~~20261211161440~-3.71~-2.52~144.00~139.15"
    "~143.69/31960094/4521673757~31960094~452167~2.79~45.67~~144.00~139.15~3.29~1644.91"
    "~1753.79~7.92~176.88~117.92~1.06~231~141.48~40.63~78.45~~~3.42~452167.3757"
    "~161.8237~11262~A RA~GP-A-KCB~22.59~-2.47~0.41~17.34~15.50~332.31~112.03~-0.56"
    "~-4.82~-26.36~1144764521~1220538021~65.81~-3.62~1144764521~~~20.95~0.24~~CNY~0"
    '~___D__F__NY~143.79~-100~100";'
)

#: 同批原始报文 (600519 贵州茅台): parts[6] = 49685 (手)
_MAIN_LINE = (
    'v_sh600519="1~贵州茅台~600519~1542.00~1525.52~1538.68~49685~26386~23299'
    "~1541.99~1~1541.96~2~1541.90~1~1541.80~1~1541.66~1~1542.00~15~1542.03~1"
    "~1542.52~1~1542.64~5~1542.65~3~~20261211161459~16.48~1.08~1550.00~1510.60"
    "~1542.00/49685/7631113358~49685~763111~0.40~23.46~~1550.00~1510.60~2.58"
    "~19276.26~19276.26~7.11~1678.07~1372.97~1.23~-19~1535.91~22.43~23.42~~~-0.09"
    "~763111.3358~786.4200~51~   A~GP-A~14.29~1.92~3.37~30.29~26.74~1550.00~1151.01"
    "~4.73~7.44~19.99~1250081601~1250081601~-61.29~8.22~1250081601~~~13.38~-0.11~~CNY~0"
    '~___D__F__N~1541.50~39~";'
)


def test_star_board_predicate():
    for code in ("688008", "688981", "689009", "688008.SH", "sh688008"):
        assert _is_star_board(code), code
    for code in ("600519", "000001", "002361", "300476", "301269", "920002", "", None):
        assert not _is_star_board(code), code


def test_star_board_volume_is_already_shares():
    q = _parse_line(_KCB_LINE, "CN")
    assert q is not None
    # 原始 parts[6] = 31,960,094 股 → 不得再 ×100
    assert q.volume == 31_960_094
    # 逐笔派生量同字段族, 一起按标的判(外盘 parts[7])
    assert q.volume_outer == 15_387_708


def test_main_board_volume_still_lots():
    q = _parse_line(_MAIN_LINE, "CN")
    assert q is not None
    # 原始 parts[6] = 49,685 手 → ×100 = 4,968,500 股
    assert q.volume == 4_968_500
    assert q.volume_outer == 2_638_600


def test_identity_holds_on_both_boards():
    """回归的核心断言: amt/vol ≈ price (dev 远小于 unit_check 的 5% tol)。"""
    for line, tol_pct in ((_KCB_LINE, 5.0), (_MAIN_LINE, 5.0)):
        q = _parse_line(line, "CN")
        assert q is not None and q.current_price and q.volume and q.turnover
        dev = abs(q.turnover / q.volume - q.current_price) / q.current_price * 100.0
        assert dev < tol_pct, (q.symbol, dev)


def test_hk_us_untouched():
    assert _to_shares(1000.0, "HK") == 1000.0
    assert _to_shares(1000.0, "US") == 1000.0
    assert _to_shares(None, "CN") is None


def test_star_board_unit_ratio_is_one_not_hundred():
    """转换后两条线的 amt/(vol×price) 都必须 ≈1 —— 手/股口径不能混。"""
    kcb = _parse_line(_KCB_LINE, "CN")
    main = _parse_line(_MAIN_LINE, "CN")
    assert kcb is not None and main is not None
    kcb_ratio = kcb.turnover / kcb.volume / kcb.current_price
    main_ratio = main.turnover / main.volume / main.current_price
    assert 0.95 < kcb_ratio < 1.05, kcb_ratio
    assert 0.95 < main_ratio < 1.05, main_ratio
    # 反证: 若科创板仍被 ×100, 比值会掉到 0.0099 量级(与上证报文的 100 倍差同源)
    assert kcb.turnover / (kcb.volume * 100) / kcb.current_price < 0.02


@pytest.mark.parametrize("symbol,expected", [("688008", 31_960_094.0), ("600519", 4_968_500.0)])
def test_shares_conversion_matrix(symbol, expected):
    value = 31_960_094.0 if symbol == "688008" else 49_685.0
    assert _to_shares(value, "CN", symbol) == expected
