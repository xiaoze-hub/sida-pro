"""服务健康但数据没到, 必须有独立于调度器存活的看门狗。"""
from datetime import date, datetime

import pytest


class _Res:
    def __init__(self, value=None, row=None):
        self._value, self._row = value, row

    def scalar(self):
        return self._value

    def first(self):
        return self._row


class _Db:
    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        pass

    def __init__(self, bars=0, breadth=None, raise_exc=None):
        self.bars, self.breadth, self.raise_exc = bars, breadth, raise_exc

    def execute(self, sql, params=None):
        if self.raise_exc:
            raise self.raise_exc
        return _Res(self.bars) if "COUNT(DISTINCT symbol)" in str(sql) else _Res(row=self.breadth)


@pytest.mark.parametrize(("clock", "expected"), [
    ("2026-12-11T18:39:00+08:00", date(2026, 12, 10)),
    ("2026-12-11T18:41:00+08:00", date(2026, 12, 11)),
    ("2026-12-12T09:00:00+08:00", date(2026, 12, 11)),
    ("2026-12-14T08:00:00+08:00", date(2026, 12, 11)),
])
def test_required_day_respects_grace_and_weekend(clock, expected) -> None:
    from src.core.close_watchdog import required_day

    assert required_day(datetime.fromisoformat(clock)) == expected


def test_complete_needs_both_klines_and_breadth() -> None:
    from src.core.close_watchdog import inspect

    day = date(2026, 12, 11)
    assert inspect(_Db(5545, (5545, 3000, 2000)), day)["ok"] is True
    assert inspect(_Db(5545, None), day)["ok"] is False
    assert inspect(_Db(120, (120, 80, 40)), day)["status"] == "missing"


def test_unreadable_is_unknown_not_complete() -> None:
    from src.core.close_watchdog import inspect

    state = inspect(_Db(raise_exc=RuntimeError("db down")), date(2026, 12, 11))
    assert state["ok"] is False and state["status"] == "unknown"


def test_check_skips_when_required_day_is_not_a_session(monkeypatch) -> None:
    from src.core import close_watchdog as w

    monkeypatch.setattr(w, "required_day", lambda now: date(2026, 12, 13))
    assert w.check(datetime.fromisoformat("2026-12-13T19:00:00+08:00"))["skipped"] == "non_trading_day"


def test_check_alerts_once_per_day(monkeypatch) -> None:
    from src.core import close_watchdog as w

    sent: list[str] = []
    monkeypatch.setattr(w, "inspect", lambda db, day: {"ok": False, "status": "missing",
                                                      "klines": 0, "breadth_symbols": 0})
    monkeypatch.setattr(w, "_notify_once", lambda day, state: sent.append(day.isoformat()) or True)
    monkeypatch.setattr("src.db.session.SessionLocal", lambda: _Db())
    out = w.check(datetime.fromisoformat("2026-12-12T19:00:00+08:00"))
    assert sent == ["2026-12-11"] and out["notified"] is True
