"""收盘增量：同一轮 TQ 前复权日线提供 OHLCV、前收和金额，主库复核后派生宽度。"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from time import monotonic
from typing import Callable

from sqlalchemy import text

from src.collectors.close_evidence import Evidence, ipo_window
from src.collectors.kline_collector import KlineData
from src.collectors.klines_ingestor import validate_bar
from src.core.limit_up_calc import limit_up_price, limit_up_ratio
from src.core.trade_phase import CN_TZ
from src.core.trading_calendar import is_trading_day, next_trading_day, prev_trading_day

# TQ market=5 证券码表；不能把 .SH 指数或老库里任意裸码塞进分母。
_STOCK = re.compile(r"(?:(?:60|68)[0-9]{4}\.SH|(?:00|30)[0-9]{4}\.SZ|92[0-9]{4}\.BJ)")
MIN_LIST = 5000
_BAR_ERRORS = frozenset({"ambiguous_date", "misaligned", "invalid_bar", "bad_previous",
                         "missing_previous", "quality_rejected"})


@dataclass(frozen=True)
class ClosingBar:
    kline: KlineData
    previous: float | None
    amount: float | None


def stock_codes(stocks: list[dict]) -> dict[str, str]:
    result = {}
    for stock in stocks:
        code = stock.get("Code", "")
        if not _STOCK.fullmatch(code):
            continue
        if code in result:
            raise ValueError("duplicate_security")
        result[code] = stock.get("Name", "")
    return result


def parse_bar(node: dict, code: str, name: str, day: date,
              *, listing: date | None = None, evidence: Evidence | None = None) -> ClosingBar:
    dates = [date.fromisoformat(str(d)) for d in node["Date"]]
    if sorted(set(dates)) != dates:
        raise ValueError("ambiguous_date")
    j = dates.index(day)
    if any(len(node[f]) != len(dates) for f in ("Open", "Close", "High", "Low", "Volume")):
        raise ValueError("misaligned")
    o, c, h, low, volume = (float(node[f][j]) for f in ("Open", "Close", "High", "Low", "Volume"))
    if not all(math.isfinite(x) for x in (o, c, h, low, volume)) or not volume.is_integer() or volume <= 0:
        raise ValueError("invalid_bar")
    if node.get("ErrorId") not in (None, 0, "0") or (listing and listing > dates[0]):
        raise ValueError("invalid_bar")
    previous = None
    if j:
        prior = dates[j - 1]
        last = prev_trading_day(day)
        if prior != last:
            if not (evidence and prior < last and 0 < (day - prior).days <= 90
                    and is_trading_day(prior) and 0 < float(node["Volume"][j - 1]) < math.inf
                    and evidence.halt(code, next_trading_day(prior), last, resume=True)):
                raise ValueError("missing_previous")
            evidence.mark("resumed", code)
        previous = float(node["Close"][j - 1])
        if not math.isfinite(previous) or previous <= 0:
            raise ValueError("bad_previous")
    elif listing != day:
        raise ValueError("missing_previous")
    kline = KlineData(day.isoformat(), o, c, h, low, volume)
    # 主板风险警示股 2026-07-06 起执行 10%，不能用 is_st=None 的保守 5% 代替。
    ratio = limit_up_ratio(code, name, day)
    rejection = validate_bar(code[:6], kline, previous, is_st=ratio == 0.05)
    if rejection == "jump_beyond_limit" and previous is not None:
        if _STOCK.fullmatch(code) and ipo_window(listing, day, code):
            rejection = None
            if evidence:
                evidence.mark("ipo", code)
        # 低价股的整分限价可能超过比例近似（0.48 → 0.43）。只认精确触板，
        # 前收及 OHLC 必须都是整分，且整根在同日法定价笼内；不修约源价。
        lower = limit_up_price(previous, -ratio)
        upper = limit_up_price(previous, ratio)
        if (_STOCK.fullmatch(code) and c in (lower, upper) and 0 < lower <= low <= h <= upper
                and all(round(p, 2) == p for p in (previous, o, c, h, low))):
            rejection = None
    if rejection == "jump_beyond_limit" and evidence and previous is not None and j:
        # 除权除息日按除权参考价计涨跌，不能拿权前最后成交价比较；两源前复权一致才采用。
        reference = evidence.ex_rights(code, day, dates[j - 1], previous, c)
        if reference is not None and validate_bar(code[:6], kline, reference, is_st=ratio == 0.05) is None:
            previous = reference
            rejection = None
            evidence.mark("ex_rights", code)
    if rejection:
        raise ValueError("quality_rejected")
    amount = None
    try:
        if len(node["Amount"]) == len(dates):
            value = float(node["Amount"][j]) * 10000  # TQ 万元 → 元；Volume 原生股
            if value > 0 and low - 0.01 <= value / volume <= h + 0.01:
                amount = value
    except (KeyError, ValueError, TypeError):
        pass
    if amount is None and evidence:
        amount = evidence.amount(node, code)
    return ClosingBar(kline, previous, amount)


def _bounds(day: date) -> dict:
    start = datetime.combine(day, time.min, CN_TZ)
    return {"lo": start, "hi": start + timedelta(days=1)}


def _prior_pool(day: date) -> tuple[set[str], set[str]]:
    from src.db.session import WriteSessionLocal

    with WriteSessionLocal() as db:
        prior = set(db.scalars(text("""
            SELECT DISTINCT symbol FROM klines WHERE market='CN' AND period='1d' AND adjust='qfq'
              AND ts >= :lo AND ts < :hi AND source IN ('tq','tencent') AND volume > 0
              AND symbol ~ '^(60|68|00|30|92)[0-9]{4}$'
        """), _bounds(prev_trading_day(day))))
        halted = set(db.scalars(text("""
            SELECT symbol FROM trading_halts WHERE market='CN' AND start_date <= :d
              AND (end_date IS NULL OR end_date='' OR end_date >= :d)
        """), {"d": day.isoformat()}))
    return prior, halted


def _fetch(day: date, rpc: Callable, *, evidence: bool = False) -> tuple[set[str], dict[str, ClosingBar], dict]:
    prior, halted = _prior_pool(day)
    names = stock_codes(rpc("get_stock_list", {"market": "5", "list_type": 1}, timeout=15))
    if len(names) < MIN_LIST or not all(any(k.endswith(s) for k in names) for s in (".SH", ".SZ", ".BJ")):
        raise ValueError("universe_unverified")
    # 码表截断不能缩小分母；上日已成交、本日消失的代码留作未核实，不认定退市。
    codes = sorted(k for k in names if k[:6] not in halted)
    expected = (prior | {k[:6] for k in codes}) - halted
    bars: dict[str, ClosingBar] = {}
    rejected = dict.fromkeys(expected - {k[:6] for k in codes}, "missing_from_list")
    zero = inactive = lookups = 0
    deadline = monotonic() + 180
    size = 24  # 覆盖近期跨周补采，按日期精确命中，不取最近一根冒充目标日
    proof = Evidence(rpc, day, deadline, size) if evidence else None
    for start in range(0, len(codes), 20):
        if monotonic() >= deadline:
            rejected.update(dict.fromkeys((k[:6] for k in codes[start:]), "deadline"))
            break
        batch = codes[start:start + 20]
        try:
            data = rpc("get_market_data", {"stock_list": batch, "period": "1d", "count": size,
                                           "dividend_type": "front", "fill_data": False}, timeout=12)
        except Exception:
            rejected.update(dict.fromkeys((k[:6] for k in batch), "batch_failure"))
            continue
        if not isinstance(data, dict) or data.get("ErrorId") not in (None, 0, "0"):
            rejected.update(dict.fromkeys((k[:6] for k in batch), "batch_error"))
            continue
        for code in batch:
            symbol = code[:6]
            node = data.get(code) or {}
            try:
                dates = [date.fromisoformat(str(d)) for d in node.get("Date", [])]
                listing = None
                if dates != sorted(set(dates)) or node.get("ErrorId") not in (None, 0, "0"):
                    raise ValueError("invalid_bar")
                # 上市次日至第五日可能已在前日池。短序列只是查询提示，不是上市证据。
                young = bool(proof and dates and day in dates and dates[0] < day
                             and (day - dates[0]).days < 30 and dates.index(day) < 5)
                new = (not dates or dates[0] >= day) and symbol not in prior
                if (new or young) and lookups < 30:
                    lookups += 1
                    try:
                        info = rpc("get_stock_info", {"stock_code": code, "field_list": []}, timeout=4)
                    except Exception:
                        info = None
                    if not isinstance(info, dict) or info.get("ErrorId") != "0":
                        if new:
                            rejected[symbol] = "listing_lookup_failed"
                            continue
                        info = {}
                    # 无上市日起点且总股本、流通股本同为零的未激活码单列，不把单纯缺 bar 当停牌。
                    if not dates and info.get("J_start") == "0" and all(
                        float(info[key]) == 0 for key in ("J_zgb", "ActiveCapital")
                    ):
                        inactive += 1
                        if proof:
                            proof.mark("inactive", code)
                        expected.discard(symbol)
                        continue
                    if info and info.get("J_start"):
                        listing = date.fromisoformat(str(info["J_start"]))
                    if listing and listing > day and new and (not dates or listing <= dates[0]):
                        inactive += 1
                        if proof:
                            proof.mark("inactive", code)
                        expected.discard(symbol)
                        continue
                if day not in dates:
                    if (proof and dates and dates[0] < day < dates[-1]
                            and proof.halt(code, day, day, resume=False)):
                        proof.mark("halted_gap", code)
                        expected.discard(symbol)
                        continue
                    rejected[symbol] = "missing_target"
                    continue
                j = dates.index(day)
                if (sorted(set(dates)) == dates and len(node["Volume"]) == len(dates)
                        and float(node["Volume"][j]) == 0 and len(node["Amount"]) == len(dates)
                        and float(node["Amount"][j]) == 0):
                    zero += 1
                    expected.discard(symbol)
                    continue
                bars[symbol] = parse_bar(node, code, names[code], day, listing=listing, evidence=proof)
            except (KeyError, TypeError, ValueError, IndexError, AttributeError, TimeoutError) as exc:
                reason = str(exc)
                rejected[symbol] = reason if reason in _BAR_ERRORS else "invalid_response"
    return expected, bars, {"rejected": rejected, "list_count": len(names), "zero_trade": zero, "inactive": inactive,
                            "halted": len(names) - len(codes), "exceptions": proof.audit if proof else {}}


def _read_bars(day: date, bars: dict[str, ClosingBar]) -> dict[str, ClosingBar]:
    from src.db.session import WriteSessionLocal

    with WriteSessionLocal() as db:
        rows = db.execute(text("""
            SELECT DISTINCT ON (symbol) symbol, open, high, low, close, volume, amount FROM klines
            WHERE market='CN' AND period='1d' AND adjust='qfq' AND source='tq'
              AND ts=:lo AND quality_flag=1
            ORDER BY symbol
        """), _bounds(day)).all()
    verified = {}
    for symbol, o, h, low, c, vol, amount in rows:
        item = bars.get(symbol)
        if item is None:
            continue
        k = item.kline
        if (o, h, low, c, vol) == (k.open, k.high, k.low, k.close, k.volume):
            verified[symbol] = ClosingBar(k, item.previous, amount if amount == item.amount else None)
    return verified


def _breadth(day: date, bars: dict[str, ClosingBar]) -> dict:
    from src.collectors.market_breadth_series import sync_breadth_series
    from src.core.market_breadth import BreadthBar, compute_series
    from src.db.session import WriteSessionLocal

    comparable = [b for b in bars.values() if b.previous is not None]
    up = [b for b in comparable if b.previous is not None and b.kline.close > b.previous]
    down = [b for b in comparable if b.previous is not None and b.kline.close < b.previous]
    directional = len(up) + len(down)
    matched = sum(b.amount is not None for b in up + down)
    full = matched == directional and bool(up and down)
    bar = BreadthBar(day.isoformat(), len(up), len(down), len(comparable) - directional,
                     sum(b.kline.volume or 0 for b in up), sum(b.kline.volume or 0 for b in down),
                     math.fsum(b.amount for b in up if b.amount is not None) if full else None,
                     math.fsum(b.amount for b in down if b.amount is not None) if full else None)
    with WriteSessionLocal() as db:
        result = sync_breadth_series(db, verified_bar=bar)
    metrics = compute_series([bar])[0]
    with WriteSessionLocal() as db:
        row = db.execute(text("SELECT * FROM market_breadth_daily WHERE trade_date=:d"),
                         {"d": day.isoformat()}).mappings().one_or_none()
    verified = bool(result["written"] == 1 and row and row["symbols"] == len(comparable)
                    and (row["up_count"], row["down_count"], row["flat_count"]) == (bar.up, bar.down, bar.flat)
                    and all(row[f] == metrics[f] or (row[f] is not None and metrics[f] is not None
                            and math.isclose(row[f], metrics[f], rel_tol=1e-6)) for f in (
                        "up_volume", "down_volume", "up_amount", "down_amount", "up_amount_ratio",
                        "amount_spread", "trin_amount")))
    return {"breadth_count": len(comparable) if verified else None, "directional_count": directional,
            "amount_count": matched, "ok": full and verified}


def collect(day: date, *, rpc: Callable | None = None) -> dict:
    from src.collectors.klines_ingestor import _to_db_row, ingest_close_rows
    from src.core.trade_phase import cn_now

    production = rpc is None
    if rpc is None:
        from marketdata.vendors.tq import tq_rpc as rpc
    now = cn_now()
    if not is_trading_day(day) or day > now.date() or (day == now.date() and now.hour < 15):
        raise ValueError("not_closed_session")
    expected, bars, counts = _fetch(day, rpc, evidence=True) if production else _fetch(day, rpc)
    if len(expected) < MIN_LIST * 0.95:
        raise ValueError("effective_pool_unverified")
    ts = _bounds(day)["lo"]
    ingest_close_rows([{**_to_db_row(s, "CN", "1d", "tq", item.kline, ts), "amount": item.amount}
                       for s, item in bars.items()])
    valid = _read_bars(day, bars)
    complete = expected == valid.keys()
    rejected = counts.pop("rejected", {})
    missing = sorted(expected - valid.keys())
    reasons = {s: rejected.get(s, "readback_mismatch" if s in bars else "unknown") for s in missing}
    receipt = {"trade_date": day.isoformat(), "started_at": now.isoformat(), **counts,
               "expected_count": len(expected), "valid_count": len(valid),
               "universe": "tq_market5_active_sh_sz_bj", "caliber": "tq_front_traded_ohlcv",
               "universe_sha256": hashlib.sha256(",".join(sorted(expected)).encode()).hexdigest(),
               "missing": missing[:20], "missing_count": len(missing),
               "missing_reasons": dict(Counter(reasons.values())),
               "missing_sample": {s: reasons[s] for s in missing[:20]},
               "status": "complete" if complete else "partial" if valid else "empty", "ok": False}
    directional = [s for s, b in valid.items() if b.previous is not None and b.previous != b.kline.close]
    missing_amount = sorted(s for s in directional if valid[s].amount is None)
    receipt.update(directional_count=len(directional), amount_count=len(directional) - len(missing_amount),
                   amount_missing_count=len(missing_amount), amount_missing_sample=missing_amount[:20])
    if complete and not missing_amount:
        receipt.update(_breadth(day, valid))
    elif complete:
        # K 线可独立供因子使用；不能用不完整金额覆盖已核实的宽度。
        receipt["breadth_status"] = "amount_unverified"
    receipt["finished_at"] = cn_now().isoformat()
    return receipt
