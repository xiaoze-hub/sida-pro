"""系统扫描的首批候选、名额与对照抽样。严禁从行情幸存者或用户持仓重建池。"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from typing import Any, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from src.core.decision_hypothesis import now_cst, pool_fingerprint

logger = logging.getLogger(__name__)
_CST = ZoneInfo("Asia/Shanghai")
PRODUCERS = {
    "resonance3": ("resonance_scan", "resonance_scan.v1"),
    "gs_cross": ("market_scan_gs", "market_scan_gs.v1"),
    "demon_pool": ("demon_factors", "demon_factors.v1"),
}


def instant(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp.astimezone(_CST) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _members(codes: list[str], picks: list[str]) -> set[str]:
    if not isinstance(codes, list) or not isinstance(picks, list) or not picks:
        return set()
    if not all(isinstance(c, str) and re.fullmatch(r"[0-9]{6}(?:\.(?:SH|SZ|BJ))?", c)
               for c in codes + picks):
        return set()
    members = {c[:6] for c in codes}
    if len(members) != len(codes) or len(set(picks)) != len(picks) or not set(picks) <= members:
        return set()
    return members


def freeze_batch(kind: str, candidates: Sequence[str], rows: list[dict[str, Any]], *,
                 engine: Engine | None = None, run_id: str | None = None) -> bool:
    """在生产者完成筛选后、账本写入前冻结当日该类首批。冲突不替换、不借用老版本。"""
    try:
        stamp = now_cst()
        frozen = instant(stamp)
        if not frozen or frozen.hour < 15 or frozen > datetime.now(_CST):
            return False
        day = frozen.strftime("%Y%m%d")
        selected = [r for r in rows if r["signal_kind"] == kind
                    and str(r["trade_date"]).replace("-", "") == day]
        codes = sorted(candidates)
        picks = sorted(r["symbol"] for r in selected)
        if not _members(codes, picks):
            return False
        source, algorithm = PRODUCERS[kind]
        version = pool_fingerprint(codes)
        run = run_id or uuid4().hex
        if engine is None:
            from src.db.session import get_write_engine

            engine = get_write_engine()
        with engine.begin() as conn:
            inserted = conn.execute(text("""
                INSERT INTO signal_candidate_pool
                  (trade_date,signal_kind,run_id,source,algorithm,frozen_at,pool_version,
                   candidates_json,picks_json,slots)
                VALUES (:day,:kind,:run,:source,:algo,:stamp,:version,:codes,:picks,:slots)
                ON CONFLICT (trade_date,signal_kind) DO NOTHING
            """), dict(day=day, kind=kind, run=run, source=source, algo=algorithm, stamp=stamp,
                       version=version, codes=json.dumps(codes), picks=json.dumps(picks), slots=len(picks)))
        for row in selected:
            row.update(visible_at=stamp, algorithm=algorithm, run_id=run, pool_version=version)
        return inserted.rowcount == 1
    except Exception as exc:
        logger.warning("候选名单冻结失败，不能核验同池对照: %s", type(exc).__name__)
        return False


def controls(engine: Engine, signals: list[dict[str, Any]], events: dict[int, dict[str, Any]],
             start: str, end: str) -> dict[tuple[str, str], list[str]]:
    """无放回抽 K 个非信号成员。先抽后看行情；不够 K 或任一证据不符，整日无匹配。"""
    if not inspect(engine).has_table("signal_candidate_pool"):
        return {}
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for sig in signals:
        if sig["cohort"] == "verified":
            groups.setdefault((sig["signal_kind"], sig["day_c"]), []).append(sig)
    result = {}
    with engine.connect() as conn:
        for row in conn.execute(text("SELECT * FROM signal_candidate_pool "
                                     "WHERE trade_date BETWEEN :start AND :end"),
                                {"start": start, "end": end}).mappings():
            kind, day = row["signal_kind"], row["trade_date"]
            group = groups.get((kind, day))
            if not group or len(group) != row["slots"]:
                continue
            try:
                codes, picks = json.loads(row["candidates_json"]), json.loads(row["picks_json"])
            except (TypeError, ValueError):
                continue
            members = _members(codes, picks)
            if not members or picks != sorted(s["symbol"] for s in group):
                continue
            frozen = instant(row["frozen_at"])
            if (not frozen or frozen.hour < 15 or frozen.strftime("%Y%m%d") != day
                    or pool_fingerprint(codes) != row["pool_version"]):
                continue
            bound = [events[s["id"]] for s in group]
            if any(instant(e["visible_at"]) != frozen or any(
                    e[k] != row[k] for k in ("source", "algorithm", "run_id", "pool_version")) for e in bound):
                continue
            available = members - set(picks)
            if len(available) < len(picks):
                continue
            prefix = f"baseline-v2|{day}|{kind}|{row['pool_version']}|"
            chosen = sorted(available, key=lambda c: hashlib.sha256((prefix + c).encode()).digest())
            result[kind, frozen.date().isoformat()] = chosen[:len(picks)]
    return result
