"""测试共享事实包 (fact_pack.py) 与技能锁 (skills.py / recipes.py)。"""

from __future__ import annotations

from datetime import datetime

import pytest

from src.core.fact_pack import build_pack, freeze_pack, to_prompt_block, valid_snapshot
from src.harness.skills import verify_lock


@pytest.fixture()
def quotes(monkeypatch):
    data = {
        "600519": {"available": True, "close": 123.45, "change_pct": 0, "source": "offline"},
        "000001": {"available": True, "close": 12.34, "change_pct": -1.5, "source": "offline"},
    }

    def brief(*, symbol, **kwargs):
        if symbol == "999999":
            raise RuntimeError("offline")
        return {
            "quote": data.get(symbol, {}), "as_of": "2026-11-03T14:59:55+08:00",
            "evidence": {"chips": {"available": True}},
        }

    monkeypatch.setattr("src.core.fact_pack.build_copilot_brief", brief)
    return data


def test_fact_pack_id_stability(quotes):
    now = datetime(2026, 11, 3, 15)
    symbols = ["600519", "000001", "999999", "000003"]
    pack = build_pack(symbols, now=now)
    assert pack == build_pack(symbols[::-1] + symbols, now=now)
    assert valid_snapshot(pack)
    assert pack["missing"] == ["000003", "999999"]
    assert set(pack["symbols"]) == {"600519", "000001"}
    assert pack["symbols"]["600519"]["pct"] == 0
    assert not pack["coverage_ok"]
    assert pack["pack_id"] != build_pack(symbols, now=now.replace(minute=1))["pack_id"]
    assert pack["pack_id"] != build_pack(symbols, now=now, market="HK")["pack_id"]
    for key, value in (("source", "changed"), ("amount", 10000), ("volume", 3), ("stale", True)):
        quotes["000001"][key] = value
        assert pack["pack_id"] != build_pack(symbols, now=now)["pack_id"]
        quotes["000001"].pop(key)


@pytest.mark.parametrize("price", [None, 0, -1, float("nan"), float("inf"), "invalid"])
def test_missing_price_is_not_covered_even_if_other_evidence_available(quotes, price):
    quotes["600519"]["close"] = price
    pack = build_pack("600519")
    assert not pack["coverage_ok"]
    assert not pack["symbols"]
    assert pack["missing"] == ["600519"]


@pytest.mark.parametrize("invalid", [
    {"stale": True},
    {"as_of": "2026-11-03T07:00:00.000001+00:00"},
    {"as_of": "broken"},
])
def test_invalid_quote_is_absent_from_prompt_and_snapshot(quotes, invalid):
    from src.core.fact_pack import apply_fact_pack_to_quotes

    quotes["600519"].update(invalid)
    quotes["000001"]["as_of"] = "2026-11-03T07:00:00+00:00"  # 等于冻结时点，可用
    pack = build_pack(["600519", "000001"], now=datetime(2026, 11, 3, 15))
    assert valid_snapshot(pack) and not pack["coverage_ok"]
    assert pack["missing"] == ["600519"] and set(pack["symbols"]) == {"000001"}
    assert "123.45" not in pack["text"] and "12.34" in pack["text"]
    assert apply_fact_pack_to_quotes(pack, "600519", {"close": 999}) is None


def test_valid_snapshot_rejects_malformed_data(quotes):
    pack = build_pack("600519", now=datetime(2026, 11, 3, 15))
    for value in (None, "bad", 42, [], ["bad"], {}, {"as_of": []}):
        assert valid_snapshot(value) is False
    for field, bad in (("as_of", "bad"), ("as_of", "2026-11-03"), ("symbols", ["600519"]),
                       ("symbols", {"600519": []}), ("missing", 123), ("source", object()),
                       ("missing", [{"name": "stock"}]), ("market", float("nan"))):
        assert valid_snapshot({**pack, field: bad}) is False
    for change in ({"stale": True}, {"as_of": "bad"}, {"as_of": 123}, {"price": float("inf")}):
        entry = {**pack["symbols"]["600519"], **change}
        assert valid_snapshot({**pack, "symbols": {"600519": entry}}) is False


def test_fact_pack_prompt_block(quotes):
    pack = build_pack(["600519"], market="CN", now=datetime(2026, 11, 3, 15))
    block = to_prompt_block(pack)
    assert pack["coverage_ok"] and block == pack["text"]
    assert "【共享事实包】" in block and "600519" in block and "+0.00%" in block
    frozen = freeze_pack(pack)
    with pytest.raises(TypeError):
        frozen["symbols"]["600519"]["price"] = 1
    with pytest.raises(TypeError):
        frozen.update({"text": ""})
    assert valid_snapshot(frozen)
    pack["text"] = ""
    assert not valid_snapshot(pack)


def test_skills_lock_verification():
    """测试 verify_lock 校验逻辑。"""
    issues = verify_lock()
    assert issues == [], f"初始状态下锁校验应该全过，发现异常: {issues}"


def test_recipe_missing_skill_raises(tmp_path, monkeypatch):
    import json

    from src.harness import recipes, skills

    data = json.loads(skills._LOCK_PATH.read_text(encoding="utf-8"))
    del data["auction"]
    path = tmp_path / "skills.lock.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(skills, "_LOCK_PATH", path)
    recipes.load_recipes.cache_clear()
    try:
        with pytest.raises(ValueError, match="引用了不存在或未锁定的技能"):
            recipes.load_recipes()
    finally:
        recipes.load_recipes.cache_clear()


def test_run_copilot_question_accepts_fact_pack():
    """钉子：委派链的每一环都必须认得 fact_pack。

    2026-11-03 实测踩过：`delegate` 里写的是
    `if "fact_pack" in inspect.signature(...).parameters` 的防御式判断，
    而 `run_copilot_question` 当时并不接收这个参数 —— 于是包被静默丢弃，
    包造出来了、也落了 fact_pack_id，但提示词里一个字都没有（空转）。
    这条测试会在这个形参被删掉时立刻变红。
    """
    import inspect

    from src.web.api.copilot_jobs import run_copilot_question

    assert "fact_pack" in inspect.signature(run_copilot_question).parameters


def test_current_pack_defaults_to_none():
    """普通对话（无委派）必须没有事实包 —— 否则每轮都会凭空多出一段注入。"""
    from src.core.fact_pack import CURRENT_PACK

    assert CURRENT_PACK.get() is None
