"""回执指纹必须描述采集后的内容, 否则每次重放都判"数据变了"白跑一遍采集。"""
import json
from datetime import date


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _Res:
    def __init__(self, rows=None):
        self._rows = rows or []
        self.rowcount = 1

    def mappings(self):
        return _Rows(self._rows)


class _FakeDb:
    """按顺序回放: 首次无历史回执 -> 写入 running -> 收尾时读回执。"""

    def __init__(self):
        self.calls = []
        self.messages = []

    def execute(self, sql, params=None):
        body = " ".join(str(sql).split())
        self.calls.append((body, params))
        if body.startswith("SELECT id,status,message"):
            return _Res([])
        if body.startswith("UPDATE app_jobs SET status=:status"):
            self.messages.append(json.loads(params["msg"]))
        return _Res()

    def commit(self):
        pass

    def rollback(self):
        pass


def test_invalidated_success_appends_diagnostic_attempt(monkeypatch) -> None:
    from src.core import close_readiness as cr

    class PreviousSuccess(_FakeDb):
        def execute(self, sql, params=None):
            if str(sql).startswith("SELECT id,status,message"):
                return _Res([{"id": "close:market:2026-12-11:4", "status": "succeeded",
                              "message": json.dumps({"attempt": 4, "digest": "old"}),
                              "created_at": cr.db_now_naive()}])
            return super().execute(sql, params)

    db = PreviousSuccess()
    monkeypatch.setattr(cr, "_digest", lambda *args: "changed")
    gaps = {"missing_count": 1, "missing_reasons": {"missing_previous": 1},
            "missing_sample": {"000001": "missing_previous"}, "zero_trade": 2, "inactive": 1, "halted": 0}
    monkeypatch.setattr(cr, "_collect", lambda step, day: {
        "ok": False, "status": "partial", "trade_date": day.isoformat(), **gaps})
    result = cr._locked(db, "market", date(2026, 12, 11), cr.cn_now())
    assert result["attempt"] == 5 and not result["ok"]
    assert db.calls[-1][1]["id"] == "close:market:2026-12-11:5"
    assert gaps.items() <= db.messages[-1].items()


def test_receipt_stores_post_collect_digest(monkeypatch) -> None:
    from src.core import close_readiness as cr

    db = _FakeDb()
    seen: list[str] = []

    def fake_digest(_db, _step, _day) -> str:
        seen.append("digest")
        return f"v{len(seen)}"  # 采集前 v1, 采集后 v2

    monkeypatch.setattr(cr, "_digest", fake_digest)
    monkeypatch.setattr(cr, "_collect", lambda step, day: {
        "ok": True, "trade_date": day.isoformat(), "status": "complete"})
    out = cr._locked(db, "market", date(2026, 12, 11), cr.cn_now())

    assert out["ok"] is True
    assert len(seen) == 2, "成功后必须重算一次指纹"
    assert db.messages[-1]["digest"] == "v2", "回执要存采集后的指纹"


def test_same_content_is_verified_without_second_collect(monkeypatch) -> None:
    from src.core import close_readiness as cr

    class _Hypothesis(_FakeDb):
        def execute(self, sql, params=None):
            body = " ".join(str(sql).split())
            if body.startswith("SELECT id,status,message"):
                self.calls.append((body, params))
                return _Res([{"id": "close:market:2026-12-11:1", "status": "succeeded",
                              "message": json.dumps({"attempt": 1, "digest": "v2"}),
                              "created_at": cr.db_now_naive()}])
            return super().execute(sql, params)

    db = _Hypothesis()
    monkeypatch.setattr(cr, "_digest", lambda *_a: "v2")
    monkeypatch.setattr(cr, "_collect", lambda *a: (_ for _ in ()).throw(AssertionError("不该重采")))
    out = cr._locked(db, "market", date(2026, 12, 11), cr.cn_now())
    assert out["status"] == "verified" and out["ok"] is True
