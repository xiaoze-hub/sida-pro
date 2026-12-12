# -*- coding: utf-8 -*-
"""P3a 个人行为实验室 —— 编排层（授权 → 配对 → 环境 → 反事实 → 证据门禁 → 落库）。

## 输入边界
- 只吃 `journal.load_authorized_trades()` 的结果，即**用户逐笔授权过的成交**；
- K 线由 web 层注入 `bars_loader(symbols, start, end) -> dict[symbol, list[bar]]`，
  core 不直接连库取行情（也便于测试用合成 bar）；
- 计划来自 `behavior_lab_plan`，只有 `pit_ok=True` 的才当**事前规则**。

## 输出
一次 `run` 落三张表：`behavior_lab_run`（画像 JSON）、`behavior_lab_finding`（维度 × 环境）、
`behavior_lab_reminder`（只有证据达标的）。同一 `run_key`（授权集合 + 参数哈希）重跑幂等。

## 诚实纪律
- 没有已授权成交 → `available=False` + 原因，**不生成**任何结论行；
- 环境取不到 → `unknown`，并在结论里如实计入 `env_unknown`；
- 所有比例都带样本量与 Wilson 下界，样本不足直接写「样本不足」。
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Callable, Iterable

from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.core.behavior_lab import consent as consent_mod
from src.core.behavior_lab import counterfactual as cf_mod
from src.core.behavior_lab import environment as env_mod
from src.core.behavior_lab import features as feat
from src.core.behavior_lab import journal as journal_mod
from src.core.behavior_lab import plans as plans_mod
from src.core.behavior_lab import reminders as rem_mod
from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

Params = dict[str, Any]
BarsLoader = Callable[[list[str], str, str], dict[str, list[dict[str, Any]]]]

DEFAULT_PARAMS: Params = {
    "chase_pct": feat.DEFAULT_CHASE_PCT,
    "chase_range_pos": feat.CHASE_RANGE_POS,
    "exit_lookahead": feat.EXIT_LOOKAHEAD,
    "early_exit_gain": feat.EARLY_EXIT_GAIN,
    "defense_drawdown": feat.DEFENSE_DRAWDOWN,
    "slippage_bps": cf_mod.SLIPPAGE_BPS,
    "hold_to": list(cf_mod.HOLD_TO_SESSIONS),
    "min_sample": dict(rem_mod.MIN_SAMPLE),
    "threshold": dict(rem_mod.THRESHOLD),
    "env_version": env_mod.ENV_VERSION,
}

PROFILE_VERSION = "behavior_lab_v1"


def _has(engine: Engine, name: str) -> bool:
    return consent_mod._has(engine, name)


def _add_days(day: str, delta: int) -> str:
    from datetime import date, timedelta

    try:
        return (date.fromisoformat(day) + timedelta(days=delta)).isoformat()
    except (ValueError, TypeError):
        return day


def symbol_code(symbol: str) -> str:
    """'600000.SH' / 'sh600000' / '600000' → '600000'。

    交割单里的代码带交易所后缀，而 `klines` 用裸码；两边不归一就会「明明有日线，
    却全部判成缺数据」。归一化只去掉明确的后缀/前缀，不做任何猜测。
    """
    raw = str(symbol or "").strip().upper()
    if "." in raw:
        raw = raw.split(".", 1)[0]
    if raw[:2] in ("SH", "SZ", "BJ") and raw[2:].isdigit():
        raw = raw[2:]
    return raw


def _run_key(trades: list[dict[str, Any]], params: Params, index_code: str) -> str:
    payload = json.dumps(
        {
            "trades": [
                [t.get("import_id"), t.get("seq"), t.get("trade_date"), t.get("trade_time"),
                 t.get("symbol"), t.get("side"), t.get("quantity"), t.get("price")]
                for t in trades
            ],
            "params": params,
            "index": index_code,
            "profile": PROFILE_VERSION,
        },
        sort_keys=True, ensure_ascii=False, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def compute(
    engine: Engine,
    user_id: Any,
    *,
    import_id: int | None = None,
    bars_loader: BarsLoader | None = None,
    index_code: str = env_mod.DEFAULT_INDEX,
    params: Params | None = None,
    as_of: str | None = None,
) -> dict[str, Any]:
    """纯计算（不写库），返回完整画像 dict。测试与「预览」都走这里。"""
    uid = str(user_id or "").strip()
    consent_mod.require_consent(engine, uid)
    p = {**DEFAULT_PARAMS, **(params or {})}

    if import_id is not None:
        # 归属校验：不属于本人的批次一律 LabNotFound，且不会把别人的批次号写进本次运行
        journal_mod.get_import(engine, uid, int(import_id))
    trades = journal_mod.load_authorized_trades(engine, uid, import_id)
    if not trades:
        return {
            "available": False,
            "reason": "没有已授权的成交行：请上传交割单并逐笔勾选授权（未授权不参与任何分析）",
            "profile": None, "findings": [], "reminders": [], "roundtrips": [],
        }

    roundtrips, leftovers = feat.pair_trades(trades)
    plan_rows = plans_mod.list_plans(engine, uid)
    env_resolver = env_mod.EnvironmentResolver(engine, index_code=index_code)

    # 环境分档（按买入日；用前收定档，开盘前可知）
    env_by_day: dict[str, dict[str, Any]] = {}
    for r in roundtrips:
        day = str(r.get("buy_date") or "")[:10]
        if day and day not in env_by_day:
            env_by_day[day] = env_resolver.for_day(day)

    # K 线：取足前置 40 自然日（算前收与 20 日区间）与卖出后 15 自然日（算离场对照）
    symbols = sorted({str(r["symbol"]) for r in roundtrips})
    dates = [d for d in (str(r.get("buy_date") or "") for r in roundtrips) if d]
    sell_dates = [d for d in (str(r.get("sell_date") or "") for r in roundtrips) if d]
    bars_by_symbol: dict[str, list[dict[str, Any]]] = {}
    bars_error = ""
    if bars_loader and symbols and dates and sell_dates:
        start = _add_days(min(dates), -40)
        end = _add_days(max(sell_dates), 15)
        try:
            raw_bars = bars_loader(symbols, start, end) or {}
            # 取数器可能按裸码或带后缀返回：两种键都认，避免「有数据却读不到」
            bars_by_symbol = {}
            for key, value in raw_bars.items():
                bars_by_symbol[str(key)] = value
                bars_by_symbol.setdefault(symbol_code(str(key)), value)
        except Exception as exc:  # noqa: BLE001 —— 取数失败不能把「未知」说成「没行为」
            logger.warning("行为实验室取K线失败: %s", type(exc).__name__)
            bars_error = f"日线取数失败（{type(exc).__name__}）：追高/离场/防守位与反事实无法核验"
    elif not bars_loader:
        bars_error = "未注入日线取数器：追高/离场/防守位与反事实无法核验"
    if bars_loader and symbols and not bars_by_symbol:
        bars_error = "日线为空（未回填或非交易日）：追高/离场/防守位与反事实无法核验"

    rows: list[dict[str, Any]] = []
    cf_items: list[dict[str, Any]] = []
    env_unknown = 0
    for rt in roundtrips:
        bars = (
            bars_by_symbol.get(str(rt["symbol"]))
            or bars_by_symbol.get(symbol_code(str(rt["symbol"])))
            or []
        )
        env = env_by_day.get(str(rt.get("buy_date") or "")[:10]) or {}
        env_key = str(env.get("key") or "unknown")
        if env_key == "unknown":
            env_unknown += 1
        plan = plans_mod.match_plan(plan_rows, str(rt["symbol"]), str(rt["buy_date"]))
        chase = feat.chase_flags(rt, bars, plan)
        exit_f = feat.exit_flags(rt, bars)
        defense = feat.defense_flags(rt, bars, plan)
        plan_flag = feat.plan_status(rt, plan)
        index_ret = env_resolver.return_between(str(rt["buy_date"]), str(rt["sell_date"]))
        cf = cf_mod.analyze_roundtrip(
            rt, bars, plan=plan, index_return=index_ret,
            slippage_bps=float(p.get("slippage_bps") or cf_mod.SLIPPAGE_BPS),
        )
        cf_items.append(cf)
        row = {
            **rt,
            "environment": env_key,
            "environment_detail": {k: env.get(k) for k in ("as_of", "close", "ma20", "ma60", "reason")},
            "chase": chase,
            "exit": exit_f,
            "defense": defense,
            "plan": plan_flag,
            "has_bars": bool(bars),
            "counterfactual": {
                "flags": cf["flags"], "flags_note": cf.get("notes"),
                "fee_bps": cf["cost"]["fee_bps"],
                "slippage_est": cf["cost"]["slippage_est"],
                "capital_yuan_days": cf["capital"]["yuan_days"],
                "opportunity_pnl": cf["capital"]["opportunity_pnl"],
            },
        }
        rows.append(row)

    # 汇总：全环境 + 每个已知环境（summarize 返回 {分组键: 汇总}，这里取该组本身）
    grouped: dict[str, Any] = {
        "all": feat.summarize(rows, key_of=lambda r: "all").get("all", {})
    }
    for key in ("up", "range", "down"):
        subset = [r for r in rows if r["environment"] == key]
        if subset:
            grouped[key] = feat.summarize(subset, key_of=lambda r: key).get(key, {})

    findings = rem_mod.build_findings(grouped)
    reminders = rem_mod.build_reminders(findings)
    cf_summary = cf_mod.summarize(cf_items)

    totals = grouped.get("all") or feat.summarize(rows, key_of=lambda r: "all").get("all", {})
    profile = {
        "version": PROFILE_VERSION,
        "env_version": env_mod.ENV_VERSION,
        "index_code": index_code,
        "as_of": as_of or db_now_naive().strftime("%Y-%m-%d"),
        "trades_authorized": len(trades),
        "roundtrips": len(roundtrips),
        "leftovers": leftovers,
        "env_unknown": env_unknown,
        "by_environment": {k: v for k, v in grouped.items() if k != "all"},
        "overall": totals,
        "counterfactual": cf_summary,
        "plans_available": len(plan_rows),
        "params": p,
        "bars_error": bars_error,
        "profile_text": _profile_text(totals, cf_summary, env_unknown, len(roundtrips), bars_error),
    }
    return {
        "available": True,
        "reason": "",
        "profile": profile,
        "findings": findings,
        "reminders": reminders,
        "roundtrips": rows,
        "run_key": _run_key(trades, p, index_code),
    }


def _profile_text(totals: dict[str, Any], cf: dict[str, Any], env_unknown: int,
                  n_rt: int, bars_error: str) -> str:
    if n_rt == 0:
        return "没有可配对的已平仓回合（可能只有买入未卖出，或缺少对应卖出记录），暂不出画像。"
    win_rate = totals.get("win_rate")
    win_text = "--" if win_rate is None else f"{win_rate * 100:.1f}%"
    mean_pnl = (totals.get("net_pnl") or {}).get("mean")
    parts = [
        f"本次用 {totals.get('roundtrips', 0)} 个已平仓回合做画像",
        f"胜率 {win_text}",
        f"平均单笔净盈亏 {mean_pnl} 元",
        f"持有天数中位数 {totals.get('hold_days_median')} 天",
    ]
    text = "，".join(parts) + "。"
    if env_unknown:
        text += f"其中 {env_unknown} 个回合的环境档位取不到（指数日线不足），未计入环境分层。"
    if bars_error:
        text += bars_error + "。"
    if cf.get("capital_yuan_days"):
        text += f"累计资金占用 {cf['capital_yuan_days']} 元·日，费用合计 {cf.get('fee_total')} 元。"
    text += "比例类结论都带样本量与 95% 下界；样本不足的维度只标「样本不足」，不给数字。"
    return text


# ── 落库 ──────────────────────────────────────────────────────

def run(
    engine: Engine,
    user_id: Any,
    *,
    import_id: int | None = None,
    bars_loader: BarsLoader | None = None,
    index_code: str = env_mod.DEFAULT_INDEX,
    params: Params | None = None,
) -> dict[str, Any]:
    """计算 + 落库（同一 run_key 幂等：重跑只刷新结论，不重复堆行）。"""
    uid = str(user_id or "").strip()
    result = compute(engine, uid, import_id=import_id, bars_loader=bars_loader,
                     index_code=index_code, params=params)
    if not result.get("available"):
        return result
    if not _has(engine, "behavior_lab_run"):
        raise consent_mod.ConsentRequired("实验室表未迁移（需 272-274），暂时不能保存结果")

    profile = result["profile"]
    findings = result["findings"]
    reminders = result["reminders"]
    run_key = result["run_key"]
    # 未指定批次 = 用全部已授权行做跨批次汇总，批次列记 0（不是「批次 0」这个实体）
    plan_import = int(import_id) if import_id is not None else 0
    now = db_now_naive()

    with engine.begin() as conn:
        existing = conn.execute(
            text("SELECT id FROM behavior_lab_run WHERE user_id=:uid AND run_key=:k"),
            {"uid": uid, "k": run_key},
        ).first()
        if existing:
            run_id = int(existing[0])
            conn.execute(
                text(
                    "UPDATE behavior_lab_run SET as_of=:a, trades_used=:t, roundtrips=:r, "
                    "env_known=:ek, env_unknown=:eu, findings_count=:fc, reminders_count=:rc, "
                    "profile_json=:pj, environment_version=:ev "
                    "WHERE id=:i AND user_id=:uid"
                ),
                {
                    "a": profile["as_of"], "t": profile["trades_authorized"],
                    "r": profile["roundtrips"],
                    "ek": profile["roundtrips"] - profile["env_unknown"],
                    "eu": profile["env_unknown"], "fc": len(findings),
                    "rc": len(reminders),
                    "pj": json.dumps(profile, ensure_ascii=False, default=str),
                    "ev": env_mod.ENV_VERSION, "i": run_id, "uid": uid,
                },
            )
            conn.execute(
                text("DELETE FROM behavior_lab_finding WHERE run_id=:i AND user_id=:uid"),
                {"i": run_id, "uid": uid},
            )
        else:
            res = conn.execute(
                text(
                    "INSERT INTO behavior_lab_run "
                    "(user_id, import_id, run_key, as_of, environment_version, params_hash, "
                    " trades_used, roundtrips, env_known, env_unknown, findings_count, "
                    " reminders_count, profile_json, created_at) "
                    "VALUES (:uid, :iid, :k, :a, :ev, :ph, :t, :r, :ek, :eu, :fc, :rc, :pj, :now)"
                ),
                {
                    "uid": uid, "iid": plan_import, "k": run_key, "a": profile["as_of"],
                    "ev": env_mod.ENV_VERSION,
                    "ph": hashlib.sha256(
                        json.dumps(profile["params"], sort_keys=True, default=str).encode()
                    ).hexdigest()[:32],
                    "t": profile["trades_authorized"], "r": profile["roundtrips"],
                    "ek": profile["roundtrips"] - profile["env_unknown"],
                    "eu": profile["env_unknown"], "fc": len(findings), "rc": len(reminders),
                    "pj": json.dumps(profile, ensure_ascii=False, default=str), "now": now,
                },
            )
            run_id = int(getattr(res, "lastrowid", 0) or 0)
            if not run_id:
                row = conn.execute(
                    text("SELECT id FROM behavior_lab_run WHERE user_id=:uid AND run_key=:k"),
                    {"uid": uid, "k": run_key},
                ).first()
                run_id = int(row[0]) if row else 0

        finding_ids: dict[tuple[str, str], int] = {}
        for f in findings:
            res = conn.execute(
                text(
                    "INSERT INTO behavior_lab_finding "
                    "(run_id, user_id, dimension, environment, severity, evidence_grade, "
                    " sample_size, effect, statement, evidence_json, created_at) "
                    "VALUES (:rid, :uid, :d, :e, :s, :g, :n, :eff, :st, :ev, :now)"
                ),
                {
                    "rid": run_id, "uid": uid, "d": f["dimension"], "e": f["environment"],
                    "s": f["severity"], "g": f["evidence_grade"], "n": f["sample_size"],
                    "eff": f.get("effect"),
                    "st": f["statement"],
                    "ev": json.dumps(f["evidence"], ensure_ascii=False, default=str), "now": now,
                },
            )
            fid = int(getattr(res, "lastrowid", 0) or 0)
            if fid:
                finding_ids[(f["dimension"], f["environment"])] = fid

        for r in reminders:
            key = r["reminder_key"]
            fid = finding_ids.get((r["dimension"], r["environment"]))
            prior = conn.execute(
                text("SELECT id FROM behavior_lab_reminder WHERE user_id=:uid AND reminder_key=:k"),
                {"uid": uid, "k": key},
            ).first()
            if prior:
                # 已读状态保留：同样的提醒不该因为重算又变回未读
                conn.execute(
                    text(
                        "UPDATE behavior_lab_reminder SET run_id=:rid, finding_id=:fid, text=:t, "
                        "evidence_grade=:g, sample_size=:n WHERE id=:i AND user_id=:uid"
                    ),
                    {"rid": run_id, "fid": fid, "t": r["text"], "g": r["evidence_grade"],
                     "n": r["sample_size"], "i": int(prior[0]), "uid": uid},
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO behavior_lab_reminder "
                        "(run_id, finding_id, user_id, reminder_key, dimension, environment, "
                        " text, evidence_grade, sample_size, created_at) "
                        "VALUES (:rid, :fid, :uid, :k, :d, :e, :t, :g, :n, :now)"
                    ),
                    {"rid": run_id, "fid": fid, "uid": uid, "k": key, "d": r["dimension"],
                     "e": r["environment"], "t": r["text"], "g": r["evidence_grade"],
                     "n": r["sample_size"], "now": now},
                )

    result["run_id"] = run_id
    return result


def latest(engine: Engine, user_id: Any) -> dict[str, Any]:
    """读最近一次实验室结果（页面入口；没有就 `available=False`，不现算）。"""
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "behavior_lab_run"):
        return {"available": False, "reason": "尚未运行行为实验室", "profile": None,
                "findings": [], "reminders": []}
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, import_id, run_key, as_of, trades_used, roundtrips, env_known, "
                "       env_unknown, findings_count, reminders_count, profile_json, created_at "
                "FROM behavior_lab_run WHERE user_id=:uid ORDER BY id DESC LIMIT 1"
            ),
            {"uid": uid},
        ).mappings().first()
        if not row:
            return {"available": False, "reason": "尚未运行行为实验室", "profile": None,
                    "findings": [], "reminders": []}
        run_id = int(row["id"])
        findings = [
            dict(r) for r in conn.execute(
                text(
                    "SELECT id, dimension, environment, severity, evidence_grade, sample_size, "
                    "       effect, statement, evidence_json FROM behavior_lab_finding "
                    "WHERE run_id=:i AND user_id=:uid ORDER BY dimension, environment"
                ),
                {"i": run_id, "uid": uid},
            ).mappings().all()
        ]
        reminders = [
            dict(r) for r in conn.execute(
                text(
                    "SELECT id, reminder_key, dimension, environment, text, evidence_grade, "
                    "       sample_size, acknowledged_at, created_at "
                    "FROM behavior_lab_reminder WHERE user_id=:uid AND run_id=:i "
                    "ORDER BY id DESC"
                ),
                {"uid": uid, "i": run_id},
            ).mappings().all()
        ]
    try:
        profile = json.loads(row["profile_json"] or "{}")
    except (TypeError, ValueError):
        profile = {}
    for f in findings:
        try:
            f["evidence"] = json.loads(f.pop("evidence_json") or "{}")
        except (TypeError, ValueError):
            f["evidence"] = {}
    for r in reminders:
        for k in ("acknowledged_at", "created_at"):
            if r.get(k) is not None:
                r[k] = str(r[k])
    return {
        "available": True,
        "reason": "",
        "run_id": run_id,
        "as_of": str(row["as_of"]),
        "created_at": str(row["created_at"]),
        "run_key": row["run_key"],
        "counts": {
            "trades": row["trades_used"], "roundtrips": row["roundtrips"],
            "env_known": row["env_known"], "env_unknown": row["env_unknown"],
            "findings": row["findings_count"], "reminders": row["reminders_count"],
        },
        "profile": profile,
        "findings": findings,
        "reminders": reminders,
    }


def acknowledge_reminder(engine: Engine, user_id: Any, reminder_id: int) -> dict[str, Any]:
    uid = str(user_id or "").strip()
    if not _has(engine, "behavior_lab_reminder"):
        raise consent_mod.ConsentRequired("提醒表未迁移（需 274）")
    now = db_now_naive()
    with engine.begin() as conn:
        res = conn.execute(
            text(
                "UPDATE behavior_lab_reminder SET acknowledged_at=:now "
                "WHERE id=:i AND user_id=:uid AND acknowledged_at IS NULL"
            ),
            {"now": now, "i": int(reminder_id), "uid": uid},
        )
        changed = int(res.rowcount or 0)
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, reminder_key, acknowledged_at FROM behavior_lab_reminder "
                "WHERE id=:i AND user_id=:uid"
            ),
            {"i": int(reminder_id), "uid": uid},
        ).mappings().first()
    if not row:
        raise consent_mod.LabNotFound("提醒不存在")
    return {"id": row["id"], "acknowledged_at": str(row["acknowledged_at"]),
            "changed": changed > 0, "already": changed == 0}
