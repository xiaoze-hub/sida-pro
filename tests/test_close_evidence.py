"""收盘链反例：日期、停牌、金额三类证据不可互相替代。"""
from datetime import date

import pytest

from src.collectors import close_market as cm

DAY = date(2026, 12, 24)
IPO = {"Date": ["20261223", "20261224"], "Open": [84, 76.5], "High": [98.99, 78.46],
       "Low": [80.89, 63.74], "Close": [82.82, 64], "Volume": [18417070, 14041476],
       "Amount": [158600.11, 98863.33]}


def test_five_sessions_only():
    for listing in (date(2026, 12, 23), date(2026, 12, 18)):
        assert cm.parse_bar(IPO, "301639.SZ", "", DAY, listing=listing).previous == 82.82
    for listing in (None, date(2026, 12, 17), date(2026, 12, 20), DAY):
        with pytest.raises(ValueError):
            cm.parse_bar(IPO, "301639.SZ", "", DAY, listing=listing)
    with pytest.raises(ValueError):
        cm.parse_bar(IPO | {"Close": [82.82, 50], "Low": [80.89, 49]}, "920001.BJ", "", DAY, listing=date(2026, 12, 23))
    with pytest.raises(ValueError):
        cm.parse_bar(IPO | {"High": [98.99, 62]}, "301639.SZ", "", DAY, listing=date(2026, 12, 23))


def test_gap_requires_entire_exchange_interval():
    from src.collectors.close_evidence import full_halt
    r = {"SECUCODE": "301073.SZ", "SUSPEND_START_TIME": "2026-12-21 09:30:00",
         "SUSPEND_END_TIME": "2026-12-22 15:00:00", "SUSPEND_EXPIRE": "连续停牌"}
    def check(row):
        return full_halt([row], "301073.SZ", date(2026, 12, 21), date(2026, 12, 22), resume=True)
    assert check(r)
    for key, value in [("SECUCODE", "301073.SH"), ("SUSPEND_END_TIME", None),
                       ("SUSPEND_END_TIME", "2026-12-22 11:30:00"), ("SUSPEND_START_TIME", "2026-12-22 09:30:00"),
                       ("SUSPEND_END_TIME", "2026-12-23 15:00:00")]:
        assert not check(r | {key: value})


def test_block_must_reconcile_without_replacing_totals():
    from src.collectors.close_evidence import checked_amount
    r = {"SECUCODE": "920879.BJ", "TRADE_DATE": "2026-12-24 00:00:00", "DEAL_PRICE": 6.8,
         "DEAL_VOLUME": 200000, "DEAL_AMT": 1360000, "CLOSE_PRICE": 9.88}
    n = {"Date": ["20261224"], "Open": [9.62], "High": [9.95], "Low": [9.61], "Close": [9.88],
         "Volume": [1172167], "Amount": [1091.52]}
    def verify(raw, rows):
        return checked_amount(n, raw, "920879.BJ", DAY, lambda: rows)
    assert verify(n, [r]) == (10915200, "block")
    for change in ({"DEAL_PRICE": 7}, {"TRADE_DATE": "2026-12-23"}, {"SECUCODE": "920808.BJ"},
                   {"CLOSE_PRICE": 9.87}, {"DEAL_VOLUME": 0}):
        assert verify(n, [r | change]) is None
    assert verify(n, []) is None
    assert verify(n | {"Volume": [1172166]}, [r]) is None
    assert verify(n | {"Low": [9.2]}, []) == (10915200, "unadjusted")
    assert verify(n | {"Low": [9.2], "Amount": [1091.53]}, []) is None


def test_fetch_resumption_and_ipo_together(monkeypatch):
    from src.collectors import close_evidence as ev
    cm_day = date(2026, 12, 23)
    codes = ["603360.SH", "301073.SZ", "920001.BJ"]
    monkeypatch.setattr(cm, "_prior_pool", lambda _: ({"920001"}, set()))
    monkeypatch.setattr(cm, "MIN_LIST", 3)
    r = {"SUSPEND_END_TIME": "2026-12-22 15:00:00", "SUSPEND_EXPIRE": "连续停牌"}
    rows = [r | {"SECUCODE": c, "SUSPEND_START_TIME": "2026-12-21 09:30:00"} for c in codes[:2]]
    monkeypatch.setattr(ev, "report", lambda *a: rows)
    def rpc(method, params, **kw):
        if method == "get_stock_list":
            return [{"Code": c} for c in codes]
        if method == "get_stock_info":
            return {"ErrorId": "0", "J_start": "20170206"}
        return {c: IPO | {"Date": ["20261218", "20261223"], "Close": [68, 64]} for c in codes}
    _, bars, ct = cm._fetch(cm_day, rpc, evidence=True)
    assert set(bars) == {"603360", "301073"} and ct["rejected"] == {"920001": "missing_previous"}
    assert bars["301073"].previous == 68
    rows.clear()
    assert not cm._fetch(cm_day, rpc, evidence=True)[1]


def test_unverified_amount_isolated_from_breadth(monkeypatch):
    from datetime import datetime
    from src.collectors import klines_ingestor
    from src.core import trade_phase
    monkeypatch.setattr(trade_phase, "cn_now", lambda: datetime.fromisoformat("2026-12-24T16:00:00+08:00"))
    monkeypatch.setattr(cm, "MIN_LIST", 1)
    bar = cm.parse_bar(IPO | {"Amount": [158600, 0]}, "301639.SZ", "", DAY, listing=date(2026, 12, 23))
    monkeypatch.setattr(cm, "_fetch", lambda *a: ({"301639"}, {"301639": bar}, {}))
    monkeypatch.setattr(klines_ingestor, "ingest_close_rows", lambda rows: None)
    monkeypatch.setattr(cm, "_read_bars", lambda _, bars: bars)
    monkeypatch.setattr(cm, "_breadth", lambda *a: pytest.fail("must not overwrite verified breadth"))
    receipt = cm.collect(DAY, rpc=lambda: None)
    assert not receipt["ok"] and receipt["amount_missing_sample"] == ["301639"]
    assert receipt["valid_count"] == 1 and receipt["breadth_status"] == "amount_unverified"


def test_report_rejects_truncation_and_malformed(monkeypatch):
    from src.collectors import close_evidence as ev
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"success": True, "result": result}
    monkeypatch.setattr(ev.requests, "get", lambda *a, **kw: Response())
    result = {"count": 1, "pages": 1, "data": [{"SECUCODE": "920879.BJ"}]}
    assert ev.report("test", "") == result["data"]
    for result in (dict(result, pages=2), dict(result, count=2), None, {}):
        assert not ev.report("test", "")


def test_tq_ipo_lookup_even_if_traded_yesterday(monkeypatch):
    from src.collectors import close_evidence as ev
    monkeypatch.setattr(cm, "MIN_LIST", 3)
    monkeypatch.setattr(cm, "_prior_pool", lambda d: ({"301639"}, set()))
    monkeypatch.setattr(ev, "report", lambda *a: pytest.fail("unexpected network"))
    info = {"ErrorId": "0", "J_start": "20261223"}
    def rpc(method, params, **kw):
        if method == "get_stock_list":
            return [{"Code": s} for s in ("301639.SZ", "600000.SH", "920001.BJ")]
        if method == "get_stock_info":
            return info
        return {"301639.SZ": IPO}
    _, bars, ct = cm._fetch(DAY, rpc, evidence=True)
    assert "301639" in bars and ct["exceptions"]["ipo"] == ["301639.SZ"]
    info.clear()
    assert not cm._fetch(DAY, rpc, evidence=True)[1]
