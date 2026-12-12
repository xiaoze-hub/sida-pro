"""决策假设状态机与只追加证据日志（P1a, 2026-12-12）。

## 为什么
`decision_log`（v175）把"信号 → 结果"变成可统计样本，但它是**最新态 UPSERT**：
同一 (signal_kind, symbol, trade_date) 再写一次就覆盖上一次的上下文快照。于是三件事没有答案：

1. 这条判断**第一次**是什么时候被谁看见的？（真实可见时间）
2. 之后证据**改过什么**（修订）、**何时作废**（失效）？—— 最新态里已经看不见了；
3. 一条**尚未发生的判断**（假设）现在处于什么状态：待证 / 已确认 / 已失效 / 证据不足 / 已到期，
   正反证据各几条，期限是什么？

本模块因此提供两张表（迁移 261）：

- `decision_hypothesis`：每个假设的**最新态**（状态、正反证据计数、首次可见时间、期限、
  算法/运行/候选池版本、修订号）。`decision_log` 保持原样，二者按 (signal_kind, symbol,
  trade_date) 可以互相对照。
- `decision_evidence_event`：**只追加**事件（首次/修订/正证据/反证据/确认/失效/证据不足/到期）。
  幂等键唯一、数据库触发器拒绝 UPDATE/DELETE。

## 六条诚实纪律
1. **首次可见时间拿不到就 NULL**（`visible_state='unknown'`），**绝不拿写库时间冒充**；
   能证到日期但证不到时刻的标 `date_only`。
2. **绑定项缺失显式列出**（来源/快照/算法/运行/候选池版本），不假装齐全。
3. **没有证据不能确认/失效**：零正证据的"确认"、零反证据的"失效"一律落 `insufficient`
   （证据不足），而不是按调用方口头结论盖章。
4. **到期只能按期限判**：没有期限 → 不能标"到期"；期限未到 → 不能标"到期"。
5. **scope 隔离**：`system` / `user:<id>` 各自独立；`unknown`（历史归属不可证）**永不并入**
   任何用户或系统统计。
6. **幂等 + 并发**：同一幂等键重放不产生第二条事件、不动最新态；并发写同一假设在 PG 上
   用行锁串行，重复键由唯一索引兜底。

本模块不产生买卖建议、不自动交易；它只记录"谁在何时看到了什么证据、假设走到了哪一步"。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import column, select, table, text
from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")

# ── 状态与事件 ────────────────────────────────────────────────────────────────
STATUS_OPEN = "open"
STATUS_CONFIRMED = "confirmed"
STATUS_INVALIDATED = "invalidated"
STATUS_INSUFFICIENT = "insufficient"
STATUS_EXPIRED = "expired"

STATUSES = (
    STATUS_OPEN,
    STATUS_CONFIRMED,
    STATUS_INVALIDATED,
    STATUS_INSUFFICIENT,
    STATUS_EXPIRED,
)
TERMINAL_STATUSES = frozenset(
    {STATUS_CONFIRMED, STATUS_INVALIDATED, STATUS_INSUFFICIENT, STATUS_EXPIRED}
)

EVENT_FIRST_SEEN = "first_seen"
EVENT_REVISED = "revised"
EVENT_SUPPORT = "support"
EVENT_COUNTER = "counter"
EVENT_CONFIRMED = "confirmed"
EVENT_INVALIDATED = "invalidated"
EVENT_INSUFFICIENT = "insufficient"
EVENT_EXPIRED = "expired"

EVENT_STANCES: dict[str, str] = {
    EVENT_FIRST_SEEN: "neutral",
    EVENT_REVISED: "neutral",
    EVENT_SUPPORT: "positive",
    EVENT_COUNTER: "negative",
    EVENT_CONFIRMED: "positive",
    EVENT_INVALIDATED: "negative",
    EVENT_INSUFFICIENT: "unknown",
    EVENT_EXPIRED: "neutral",
}
EVENT_TYPES = tuple(EVENT_STANCES)

#: 必须给出理由的事件（"改了什么/为什么作废/为什么证据不足"不能留空）
REASON_REQUIRED = frozenset(
    {EVENT_REVISED, EVENT_CONFIRMED, EVENT_INVALIDATED}
)

# ── 归属（scope）────────────────────────────────────────────────────────────
SCOPE_SYSTEM = "system"
SCOPE_UNKNOWN = "unknown"


def user_scope(user_id: Any) -> str:
    """用户归属的 scope 字面量。"""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id 不能为空")
    return f"user:{uid}"


def scope_user_id(scope: str) -> str | None:
    """从 `user:<id>` 里取回 id；非用户 scope 返回 None（不猜）。"""
    s = str(scope or "").strip()
    if s.startswith("user:") and len(s) > 5:
        return s[5:]
    return None


def _validate_scope(scope: str) -> str:
    s = str(scope or "").strip()
    if s in (SCOPE_SYSTEM, SCOPE_UNKNOWN) or s.startswith("user:"):
        if s.startswith("user:") and not s[5:].strip():
            raise ValueError("user scope 缺少用户 id")
        return s
    raise ValueError(f"非法 scope: {scope!r}（只允许 system / unknown / user:<id>）")


# ── 错误 ─────────────────────────────────────────────────────────────────────
class HypothesisError(ValueError):
    """假设状态机/证据写入失败（可安全映射为 4xx）。"""


class StateTransitionError(HypothesisError):
    """非法状态迁移（如对已确认的假设再记正证据、无证据就确认）。"""


class RevisionConflictError(HypothesisError):
    """并发修订冲突（调用方持有的 revision 已过期）。"""


# ── 时间与序列化 ─────────────────────────────────────────────────────────────
def today_cst() -> str:
    return datetime.now(_CST).date().isoformat()


def now_cst() -> str:
    return datetime.now(_CST).replace(microsecond=0).isoformat()


def norm_day_compact(value: Any) -> str | None:
    """任何可识别日期 → 紧凑 `YYYYMMDD`；识别不了返回 None（不猜）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    s = str(value).strip()
    if not s:
        return None
    try:
        if len(s) == 8 and s.isascii() and s.isdigit():
            return datetime.strptime(s, "%Y%m%d").strftime("%Y%m%d")
        if len(s) == 10:
            return date.fromisoformat(s).strftime("%Y%m%d")
    except ValueError:
        pass
    return None


def norm_iso_day(value: Any) -> str | None:
    """日期 → `YYYY-MM-DD`；识别不了返回 None。"""
    d = norm_day_compact(value)
    if not d:
        return None
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def _settlement_day(value: Any) -> str:
    """仅省略时取上海今天；允许历史补跑，绝不把异常输入当成今天。"""
    today = today_cst()
    if value is None:
        return today
    day = norm_iso_day(value)
    if not day or day > today:
        raise HypothesisError("结算日无效或晚于上海今天")
    return day


def norm_visible_at(value: Any) -> tuple[str | None, str]:
    """真实可见时间 → (字面量, 状态)。

    状态：`exact`（带时刻）/ `date_only`（只有日期）/ `unknown`（没给或给不出）。
    **给了但解析不了 → 抛错**（不静默降级成 unknown，那会把"写错"伪装成"没数据"）。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, "unknown"
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat(), "exact"
    if isinstance(value, date):
        return value.isoformat(), "date_only"
    s = str(value).strip()
    digits = s.replace("-", "").replace("/", "")
    if len(digits) == 8 and digits.isdigit() and ":" not in s and "T" not in s:
        if not norm_day_compact(s):
            raise HypothesisError("可见日期无效")
        return norm_iso_day(s), "date_only"
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HypothesisError(f"visible_at 不是可识别的时刻: {value!r}") from exc
    state = "exact" if (":" in s or "T" in s) else "date_only"
    return parsed.replace(microsecond=0).isoformat(), state


def _canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _hash(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def pool_fingerprint(symbols: Iterable[str]) -> str:
    """只对本次真正参与计算的候选集做版本指纹，不推断历史成分。"""
    return _hash(sorted(symbols))


def hypothesis_key(signal_kind: str, symbol: str, trade_date: Any) -> str:
    """稳定键：`kind|symbol|YYYYMMDD`。origin/scope 不进来（同一判断不同来源共用一条）。"""
    kind = str(signal_kind or "").strip()
    sym = str(symbol or "").strip()
    day = norm_day_compact(trade_date)
    if not kind or not sym or not day or "|" in kind or "|" in sym or kind != signal_kind or sym != symbol:
        raise HypothesisError("hypothesis_key 需要 signal_kind + symbol + trade_date")
    return f"{kind}|{sym}|{day}"


# ── 表存在性（兼容未跑迁移的老库/老测试库）────────────────────────────────
_table_cache: dict[Any, bool] = {}


def has_journal_tables(engine: Engine) -> bool:
    """是否已跑迁移 261。永不抛（表缺 → False，调用方按旁路降级）。"""
    key = (id(engine), str(getattr(engine, "url", "")))
    hit = _table_cache.get(key)
    if hit is not None:
        return hit
    ok = False
    try:
        from sqlalchemy import inspect as _inspect

        names = set(_inspect(engine).get_table_names())
        ok = {"decision_hypothesis", "decision_evidence_event"} <= names
    except Exception:  # noqa: BLE001 —— 表不存在/方言异常 → 视为没跑
        ok = False
    if ok:
        _table_cache[key] = True
    return ok


def _ensure_hypothesis(
    conn: Any,
    *,
    key: str,
    scope: str,
    origin: str,
    signal_kind: str,
    symbol: str,
    trade_date: str,
    deadline: str | None,
    algorithm: str,
    run_id: str,
    pool_version: str,
    decision_log_id: int | None,
) -> int:
    conn.execute(
        text(
            """
INSERT INTO decision_hypothesis
  (hypothesis_key, scope, origin, signal_kind, symbol, trade_date, status, deadline,
   algorithm, run_id, pool_version, decision_log_id)
VALUES
  (:key, :scope, :origin, :kind, :symbol, :day, 'open', :deadline,
   :algorithm, :run_id, :pool_version, :dlid)
ON CONFLICT (hypothesis_key, scope) DO NOTHING
"""
        ),
        {
            "key": key,
            "scope": scope,
            "origin": origin,
            "kind": signal_kind,
            "symbol": symbol,
            "day": trade_date,
            "deadline": deadline,
            "algorithm": algorithm,
            "run_id": run_id,
            "pool_version": pool_version,
            "dlid": decision_log_id,
        },
    )
    row = conn.execute(
        text("SELECT id FROM decision_hypothesis WHERE hypothesis_key = :key AND scope = :scope"),
        {"key": key, "scope": scope},
    ).fetchone()
    if row is None:  # pragma: no cover —— 唯一索引保证不会发生
        raise HypothesisError("假设行创建失败")
    return int(row[0])


_HYP_COLS = (
    "id, hypothesis_key, scope, origin, signal_kind, symbol, trade_date, status, "
    "status_reason, deadline, supporting, counter, evidence_count, event_count, "
    "first_seen_at, first_seen_state, last_event_at, decision_log_id, pool_version, "
    "algorithm, run_id, revision, created_at, updated_at"
)


def _load_hypothesis(conn: Any, hypothesis_id: int, *, lock: bool, engine: Engine) -> dict[str, Any]:
    journal = table("decision_hypothesis", *(column(k) for k in _HYP_COLS.split(", ")))
    stmt = select(journal).where(journal.c.id == hypothesis_id)
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if row is None:  # pragma: no cover
        raise HypothesisError("假设行不存在")
    return dict(row)


def _next_status(
    hyp: dict[str, Any],
    event_type: str,
    *,
    reason: str,
    as_of: str | None,
    deadline: str | None,
    supporting: int,
    counter: int,
    event_count: int,
) -> tuple[str, str]:
    """状态迁移（纯判定，无 IO）。返回 (status, status_reason)。

    规则（与模块头六条纪律一致）：
      - 空假设的第一条事件必须是 first_seen；
      - 终态只允许 `revised` 重开（并留下理由），其余事件拒绝；
      - confirmed 需要至少 1 条正证据，否则落 insufficient；
      - invalidated 需要至少 1 条反证据，否则落 insufficient；
      - expired 必须有期限且 `as_of >= deadline`，否则拒绝。
    """
    cur = str(hyp.get("status") or STATUS_OPEN)
    if event_type == EVENT_FIRST_SEEN:
        if event_count > 0:
            raise StateTransitionError("首次证据已经存在；后续变化请用 revised 事件")
        return STATUS_OPEN, str(reason or "")

    if event_count == 0:
        raise StateTransitionError("必须先记录 first_seen 证据")

    if event_type in (EVENT_SUPPORT, EVENT_COUNTER):
        if cur in TERMINAL_STATUSES:
            raise StateTransitionError(f"假设已是终态({cur})，不能再追加正/反证据；如需重开请记 revised")
        return cur, str(hyp.get("status_reason") or "")

    if event_type == EVENT_REVISED:
        if not reason.strip():
            raise StateTransitionError("修订必须说明改了什么(reason 不能为空)")
        new_status = STATUS_OPEN if cur in TERMINAL_STATUSES else cur
        return new_status, str(reason or "")

    if event_type == EVENT_CONFIRMED:
        if cur != STATUS_OPEN:
            raise StateTransitionError(f"只有待证(open)的假设能确认，当前为 {cur}")
        if not reason.strip():
            raise StateTransitionError("确认必须给出理由")
        if supporting < 1:
            return STATUS_INSUFFICIENT, "无正证据，不能确认（记证据不足）"
        return STATUS_CONFIRMED, str(reason)

    if event_type == EVENT_INVALIDATED:
        if cur != STATUS_OPEN:
            raise StateTransitionError(f"只有待证(open)的假设能判失效，当前为 {cur}")
        if not reason.strip():
            raise StateTransitionError("失效必须给出理由")
        if counter < 1:
            return STATUS_INSUFFICIENT, "无反证据，不能判失效（记证据不足）"
        return STATUS_INVALIDATED, str(reason)

    if event_type == EVENT_INSUFFICIENT:
        if cur in TERMINAL_STATUSES:
            raise StateTransitionError(f"假设已是终态({cur})，不能再标证据不足")
        return STATUS_INSUFFICIENT, str(reason or "证据不足")

    if event_type == EVENT_EXPIRED:
        if cur in TERMINAL_STATUSES:
            raise StateTransitionError(f"假设已是终态({cur})，不能再标到期")
        dl = norm_iso_day(deadline or hyp.get("deadline"))
        if not dl:
            raise StateTransitionError("没有可核验的期限，不能标到期")
        day = norm_iso_day(as_of)
        if not day or day < dl:
            raise StateTransitionError(f"期限未到({dl})，不能标到期")
        return STATUS_EXPIRED, str(reason or f"期限 {dl} 已到，未获确认")

    raise HypothesisError(f"未知事件类型: {event_type}")


def _default_idempotency_key(
    *,
    key: str,
    scope: str,
    event_type: str,
    source: str,
    visible_at: str | None,
    snapshot_hash: str,
    reason: str,
    payload_hash: str,
) -> str:
    return _hash(
        {
            "key": key,
            "scope": scope,
            "event": event_type,
            "source": source,
            "visible_at": visible_at or "",
            "snapshot": snapshot_hash,
            "reason": reason,
            "payload": payload_hash,
        }
    )


def _prepare_event(ev: dict[str, Any]) -> dict[str, Any]:
    etype = str(ev.get("event_type") or "").strip()
    if etype not in EVENT_STANCES:
        raise HypothesisError(f"未知事件类型: {etype!r}")
    reason = str(ev.get("reason") or "").strip()
    if etype in REASON_REQUIRED and not reason:
        raise StateTransitionError(f"{etype} 必须给出理由(reason)")
    source = str(ev.get("source") or "").strip()
    algorithm = str(ev.get("algorithm") or "").strip()
    run_id = str(ev.get("run_id") or "").strip()
    pool_version = str(ev.get("pool_version") or "").strip()
    visible_at, visible_state = norm_visible_at(ev.get("visible_at"))
    basis = ev.get("as_of")
    if etype in TERMINAL_STATUSES and basis is not None:
        basis = _settlement_day(basis)
    as_of = norm_day_compact(basis)
    snapshot = ev.get("snapshot") or {}
    if not isinstance(snapshot, dict):
        snapshot = {"value": snapshot}
    snapshot_json = _canon(snapshot) if snapshot else ""
    snapshot_hash = _hash(snapshot) if snapshot else ""
    payload = ev.get("payload") or {}
    payload_json = _canon(payload) if payload else ""
    payload_hash = _hash(payload) if payload else ""

    missing: list[str] = []
    if not str(ev.get("actor") or "").strip():
        missing.append("actor")
    if not source:
        missing.append("source")
    if visible_state == "unknown":
        missing.append("visible_at")
    if not snapshot_hash:
        missing.append("snapshot")
    if not algorithm:
        missing.append("algorithm")
    if not run_id:
        missing.append("run_id")
    if not pool_version:
        missing.append("pool_version")
    if not missing:
        binding_state = "complete"
    elif len(missing) == 7:
        binding_state = "unknown"
    else:
        binding_state = "partial"

    idem = str(ev.get("idempotency_key") or "").strip()
    return {
        "event_type": etype,
        "stance": EVENT_STANCES[etype],
        "reason": reason,
        "source": source,
        "actor": str(ev.get("actor") or "").strip(),
        "visible_at": visible_at,
        "visible_state": visible_state,
        "as_of": as_of,
        "snapshot_json": snapshot_json,
        "snapshot_hash": snapshot_hash,
        "binding_state": binding_state,
        "binding_missing_json": _canon(missing),
        "algorithm": algorithm,
        "run_id": run_id,
        "pool_version": pool_version,
        "payload_json": payload_json,
        "payload_hash": payload_hash,
        "idempotency_key": idem,
        "deadline": norm_iso_day(ev.get("deadline")) if ev.get("deadline") else None,
    }


def record_events(
    engine: Engine,
    *,
    signal_kind: str,
    symbol: str,
    trade_date: Any = None,
    scope: str = SCOPE_SYSTEM,
    origin: str = "signal",
    decision_log_id: int | None = None,
    events: Iterable[dict[str, Any]],
    algorithm: str = "",
    run_id: str = "",
    pool_version: str = "",
    deadline: Any = None,
    expected_revision: int | None = None,
    connection: Connection | None = None,
    observe: bool = False,
    reconcile: bool = False,
) -> dict[str, Any]:
    """在同一事务里追加一批证据事件并更新假设最新态。

    幂等：同一幂等键重放 → `accepted=False, deduped=True`，最新态不变。
    并发：PG 上先对假设行 `SELECT ... FOR UPDATE`，同假设写入串行；唯一索引兜底。
    """
    if connection is None and not has_journal_tables(engine):
        return {"available": False, "accepted": 0, "deduped": 0, "events": [], "hypothesis": None}

    key = hypothesis_key(signal_kind, symbol, trade_date)
    sc = _validate_scope(scope)
    day = norm_day_compact(trade_date) or ""
    dl_norm = norm_iso_day(deadline) if deadline else None
    if deadline and (not dl_norm or dl_norm < (norm_iso_day(day) or "")):
        raise HypothesisError("期限无效或早于基准日")
    prepared = [_prepare_event(ev) for ev in events]
    if not prepared:
        raise HypothesisError("events 不能为空")
    for ev in prepared:
        if not ev["idempotency_key"]:
            ev["idempotency_key"] = _default_idempotency_key(
                key=key,
                scope=sc,
                event_type=ev["event_type"],
                source=ev["source"],
                visible_at=ev["visible_at"],
                snapshot_hash=ev["snapshot_hash"],
                reason=ev["reason"],
                payload_hash=ev["payload_hash"],
            )

    results: list[dict[str, Any]] = []
    from contextlib import nullcontext

    with (engine.begin() if connection is None else nullcontext(connection)) as conn:
        hid = _ensure_hypothesis(
            conn,
            key=key,
            scope=sc,
            origin=origin,
            signal_kind=str(signal_kind),
            symbol=str(symbol),
            trade_date=day,
            deadline=dl_norm,
            algorithm=algorithm,
            run_id=run_id,
            pool_version=pool_version,
            decision_log_id=decision_log_id,
        )
        hyp = _load_hypothesis(conn, hid, lock=True, engine=engine)
        if expected_revision is not None and int(hyp["revision"]) != int(expected_revision):
            raise RevisionConflictError(
                f"修订号冲突: 期望 {expected_revision}, 实际 {hyp['revision']}"
            )

        if reconcile:
            # 同一结果可重新核验修订后的主张，但不能在同一版本内重复计数。
            definition_seq = conn.scalar(text(
                "SELECT MAX(seq) FROM decision_evidence_event WHERE hypothesis_id = :hid "
                "AND event_type IN ('first_seen', 'revised')"
            ), {"hid": hid})
            for ev in prepared:
                ev["idempotency_key"] = _hash([definition_seq, ev["idempotency_key"]])

        if observe:
            # 同一把行锁内判断首次/修订，不能在锁外先读再决定；A→B→A 也要留痕。
            definition = prepared[0]
            prev = conn.execute(text(
                "SELECT seq, snapshot_hash, source, algorithm, run_id, pool_version "
                "FROM decision_evidence_event WHERE hypothesis_id = :hid "
                "AND event_type IN ('first_seen','revised') ORDER BY seq DESC LIMIT 1"
            ), {"hid": hid}).mappings().first()
            if prev:
                fields = ("snapshot_hash", "source", "algorithm", "run_id", "pool_version")
                if all(prev[k] == definition[k] for k in fields) and hyp["deadline"] == dl_norm:
                    return {"available": True, "accepted": 0, "deduped": 1, "unchanged": True,
                            "events": [], "hypothesis": _item(hyp)}
                definition["event_type"] = EVENT_REVISED
                if definition["reason"] == "信号首次入账":
                    definition["reason"] = "信号快照或版本变化"
            for ev in prepared:
                ev["idempotency_key"] = _hash([key, sc, hyp["revision"], ev["event_type"],
                                                 ev["snapshot_hash"], run_id, pool_version])
        for ev in prepared:
            ins = conn.execute(
                text(
                    """
INSERT INTO decision_evidence_event
  (hypothesis_id, hypothesis_key, scope, seq, event_type, stance, reason, source, actor,
   visible_at, visible_state, as_of, snapshot_json, snapshot_hash, binding_state,
   binding_missing_json, algorithm, run_id, pool_version, payload_json, idempotency_key)
SELECT
  :hid, :key, :scope, COALESCE(MAX(seq), 0) + 1, :etype, :stance, :reason, :source, :actor,
  :visible_at, :visible_state, :as_of, :snapshot_json, :snapshot_hash, :binding_state,
  :missing_json, :algorithm, :run_id, :pool_version, :payload_json, :idem
FROM decision_evidence_event WHERE hypothesis_id = :hid
ON CONFLICT (idempotency_key) DO NOTHING
"""
                ),
                {
                    "hid": hid,
                    "key": key,
                    "scope": sc,
                    "etype": ev["event_type"],
                    "stance": ev["stance"],
                    "reason": ev["reason"],
                    "source": ev["source"],
                    "actor": ev["actor"],
                    "visible_at": ev["visible_at"],
                    "visible_state": ev["visible_state"],
                    "as_of": ev["as_of"],
                    "snapshot_json": ev["snapshot_json"],
                    "snapshot_hash": ev["snapshot_hash"],
                    "binding_state": ev["binding_state"],
                    "missing_json": ev["binding_missing_json"],
                    "algorithm": ev["algorithm"],
                    "run_id": ev["run_id"],
                    "pool_version": ev["pool_version"],
                    "payload_json": ev["payload_json"],
                    "idem": ev["idempotency_key"],
                },
            )
            if int(ins.rowcount or 0) == 0:
                existing = conn.execute(
                    text(
                        "SELECT id, seq FROM decision_evidence_event WHERE idempotency_key = :idem AND hypothesis_id = :hid"
                    ),
                    {"idem": ev["idempotency_key"], "hid": hid},
                ).fetchone()
                if not existing:
                    raise HypothesisError("幂等键与目标假设不一致")
                results.append(
                    {
                        "accepted": False,
                        "deduped": True,
                        "event_type": ev["event_type"],
                        "event_id": int(existing[0]) if existing else None,
                        "seq": int(existing[1]) if existing else None,
                    }
                )
                continue

            # 只统计当前版本的立场，旧版仍在时间线；最新态行已锁定。
            supporting = 0 if ev["event_type"] == EVENT_REVISED else int(hyp["supporting"])
            counter = 0 if ev["event_type"] == EVENT_REVISED else int(hyp["counter"])
            supporting += int(ev["event_type"] == EVENT_SUPPORT)
            counter += int(ev["event_type"] == EVENT_COUNTER)
            total = int(hyp["event_count"]) + 1
            new_status, new_reason = _next_status(
                hyp,
                ev["event_type"],
                reason=ev["reason"],
                as_of=ev["as_of"],
                deadline=ev["deadline"] or dl_norm or hyp.get("deadline"),
                supporting=supporting,
                counter=counter,
                event_count=total - 1,  # 本次已插入，迁移判定看插入前
            )
            seq_row = conn.execute(
                text(
                    "SELECT seq, id FROM decision_evidence_event WHERE hypothesis_id = :hid "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"hid": hid},
            ).fetchone()
            results.append(
                {
                    "accepted": True,
                    "deduped": False,
                    "event_type": ev["event_type"],
                    "event_id": int(seq_row[1]),
                    "seq": int(seq_row[0]) if seq_row else None,
                }
            )

            first_seen_at = hyp["first_seen_at"]
            first_seen_state = hyp["first_seen_state"]
            if ev["event_type"] == EVENT_FIRST_SEEN and ev["visible_at"]:
                first_seen_at = ev["visible_at"]
                first_seen_state = ev["visible_state"]
            last_event_at = ev["visible_at"] or hyp["last_event_at"]
            # 最新态展示主张本身的绑定，不能拼上旧版本或核验任务的参数。
            defining = ev["event_type"] in (EVENT_FIRST_SEEN, EVENT_REVISED)
            new_deadline = (ev["deadline"] or dl_norm) if defining else hyp["deadline"]
            conn.execute(
                text(
                    """
UPDATE decision_hypothesis SET
  status = :status,
  status_reason = :reason,
  supporting = :supporting,
  counter = :counter,
  evidence_count = :evidence,
  event_count = :event_count,
  first_seen_at = :first_seen_at,
  first_seen_state = :first_seen_state,
  last_event_at = :last_event_at,
  deadline = :deadline,
  algorithm = :algorithm,
  run_id = :run_id,
  pool_version = :pool_version,
  revision = revision + 1,
  updated_at = CURRENT_TIMESTAMP
WHERE id = :hid
"""
                ),
                {
                    "status": new_status,
                    "reason": new_reason,
                    "supporting": supporting,
                    "counter": counter,
                    "evidence": supporting + counter,
                    "event_count": total,
                    "first_seen_at": first_seen_at,
                    "first_seen_state": first_seen_state,
                    "last_event_at": last_event_at,
                    "deadline": new_deadline,
                    "algorithm": (ev["algorithm"] or algorithm) if defining else hyp["algorithm"],
                    "run_id": (ev["run_id"] or run_id) if defining else hyp["run_id"],
                    "pool_version": (ev["pool_version"] or pool_version) if defining else hyp["pool_version"],
                    "hid": hid,
                },
            )
            hyp = _load_hypothesis(conn, hid, lock=False, engine=engine)

        latest = _load_hypothesis(conn, hid, lock=False, engine=engine)
    return {
        "available": True,
        "accepted": sum(1 for r in results if r["accepted"]),
        "deduped": sum(1 for r in results if not r["accepted"]),
        "events": results,
        "hypothesis": _item(latest),
    }


def _item(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for k in ("created_at", "updated_at"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    out["status"] = str(out.get("status") or STATUS_OPEN)
    out["is_terminal"] = out["status"] in TERMINAL_STATUSES
    out["scope_user_id"] = scope_user_id(str(out.get("scope") or ""))
    return out


def record_event(engine: Engine, *, events: Iterable[dict[str, Any]] | None = None,
                 event: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """单事件便捷入口（等价于 `record_events(events=[event])`）。"""
    evs = list(events or [])
    if event is not None:
        evs.append(event)
    if not evs:
        raise HypothesisError("events 不能为空")
    return record_events(engine, events=evs, **kwargs)


# ── 真实信号接入 ─────────────────────────────────────────────────────────────
def observe_signal(
    engine: Engine,
    *,
    signal_kind: str,
    symbol: str,
    trade_date: Any,
    source: str,
    context: dict[str, Any] | None = None,
    price: float | None = None,
    regime: str | None = None,
    visible_at: Any = None,
    connection: Connection | None = None,
    decision_log_id: int | None = None,
    algorithm: str = "decision_log.record_signal/v1",
    run_id: str = "",
    pool_version: str = "",
) -> dict[str, Any] | None:
    """真实信号 → 首次/修订证据（旁路，永不抛）。

    - 首次看到该 (kind, symbol, day) → `first_seen`；
    - 已有证据但快照哈希变了（例如上下文/价格更新）→ `revised` 并保留新旧快照；
    - 完全相同重放 → 幂等去重，不写第二条。
    时间必须由观察入口提供；即便同日也不能把入库时刻当首见。
    """
    try:
        if connection is None and not has_journal_tables(engine):
            return None
        day = norm_day_compact(trade_date)
        if not day:
            return None
        snapshot = {
            "signal_kind": signal_kind,
            "symbol": symbol,
            "trade_date": day,
            "price_at_signal": price,
            "context": context or {},
            "regime": regime,
            "source": source,
        }
        return record_events(
            engine, signal_kind=signal_kind, symbol=symbol, trade_date=day,
            scope=SCOPE_SYSTEM, origin="signal", algorithm=algorithm, run_id=run_id,
            pool_version=pool_version, connection=connection, decision_log_id=decision_log_id,
            observe=True, events=[{
                "event_type": EVENT_FIRST_SEEN, "reason": "信号首次入账", "source": source,
                "actor": "pipeline:record_signal", "visible_at": visible_at, "as_of": day,
                "snapshot": snapshot, "algorithm": algorithm, "run_id": run_id,
                "pool_version": pool_version, "payload": {"price_at_signal": price, "regime": regime},
            }],
        )
    except Exception as exc:
        if connection is not None:
            raise  # 交给调用方回滚 SAVEPOINT
        logger.warning("信号留痕失败: %s", type(exc).__name__)
        return None


def observe_ai_decision(
    engine: Engine,
    *,
    symbol: str,
    trade_date: Any,
    direction: str,
    supporting: list[str],
    counter: list[str],
    signal_kind: str = "ai_view",
    origin: str = "ai",
    source: str = "decision_synth",
    reason: str = "",
    deadline: Any = None,
    snapshot: dict[str, Any] | None = None,
    algorithm: str = "decision_synth.v1",
    run_id: str = "",
    pool_version: str = "",
    visible_at: Any = None,
    scope: str = SCOPE_SYSTEM,
) -> dict[str, Any] | None:
    """AI/合成决策 → 假设（首次 + 正/反证据，旁路，永不抛）。

    只在有明确主张（`direction` 非空）且证据/反证至少一条时登记 —— "看看"这种无主张
    不生成假设，避免用噪声刷状态。重复计算同一快照会按幂等键去重。
    """
    try:
        if not has_journal_tables(engine):
            return None
        if str(direction or "").strip() not in ("long", "short"):
            return None
        if not supporting and not counter:
            return None
        day = norm_day_compact(trade_date)
        if not day:
            return None
        snap = dict(snapshot or {})
        snap.update({"direction": direction, "supporting": list(supporting), "counter": list(counter),
                     "reason": reason, "deadline": norm_iso_day(deadline)})
        actor = scope if source == "user_submission" else f"{origin}:{source}"
        events = [
            {
                "event_type": EVENT_FIRST_SEEN,
                "reason": reason or f"决策假设({direction})",
                "source": source,
                "actor": actor,
                "visible_at": visible_at,
                "as_of": day,
                "snapshot": snap,
                "algorithm": algorithm,
                "run_id": run_id,
                "pool_version": pool_version,
                "deadline": deadline,
                "payload": {"direction": direction},
            }
        ]
        if supporting:
            events.append(
                {
                    "event_type": EVENT_SUPPORT,
                    "reason": "；".join(supporting)[:500],
                    "source": source,
                    "actor": actor,
                    "visible_at": visible_at,
                    "as_of": day,
                    "snapshot": {"direction": direction, "supporting": list(supporting)},
                    "algorithm": algorithm,
                    "run_id": run_id,
                    "pool_version": pool_version,
                    "payload": {"supporting": list(supporting)},
                }
            )
        if counter:
            events.append(
                {
                    "event_type": EVENT_COUNTER,
                    "reason": "；".join(counter)[:500],
                    "source": source,
                    "actor": actor,
                    "visible_at": visible_at,
                    "as_of": day,
                    "snapshot": {"direction": direction, "counter": list(counter)},
                    "algorithm": algorithm,
                    "run_id": run_id,
                    "pool_version": pool_version,
                    "payload": {"counter": list(counter)},
                }
            )
        return record_events(
            engine,
            signal_kind=signal_kind,
            observe=True,
            symbol=symbol,
            trade_date=day,
            scope=scope,
            origin=origin,
            algorithm=algorithm,
            run_id=run_id,
            pool_version=pool_version,
            deadline=deadline,
            events=events,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("决策假设登记失败: %s", type(exc).__name__)
        return None


# ── 用户跟踪（用户选择与历史未知隔离）──────────────────────────────────────
def track_for_user(
    engine: Engine,
    *,
    user_id: Any,
    source_revision: int | None = None,
    signal_kind: str,
    symbol: str,
    trade_date: Any,
    deadline: Any = None,
    reason: str = "",
    visible_at: Any = None,
) -> dict[str, Any]:
    """用户把一条信号/判断加入自己的跟踪（user:<id> scope，独立于 system）。

    用户的可见时间就是**现在**（他点击/选择的那一刻），不继承系统首次可见时间 ——
    两者是不同的观察主体，混用会把系统时间冒充成用户看到的时间。
    """
    if not has_journal_tables(engine):
        return {"available": False, "accepted": 0, "deduped": 0, "events": [], "hypothesis": None}
    sc = user_scope(user_id)
    key = hypothesis_key(signal_kind, symbol, trade_date)
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT h.revision, h.deadline, e.id, e.snapshot_hash, e.run_id, e.pool_version "
            "FROM decision_hypothesis h JOIN decision_evidence_event e ON e.hypothesis_id = h.id "
            "WHERE h.scope = 'system' AND h.hypothesis_key = :key "
            "AND e.event_type IN ('first_seen','revised') ORDER BY e.seq DESC LIMIT 1"
        ), {"key": key}).mappings().first()
    if not row:
        raise HypothesisError("没有可跟踪的系统假设")
    if source_revision is not None and source_revision != row["revision"]:
        raise RevisionConflictError("原假设已修订，请刷新后重新选择")
    deadline = deadline or row["deadline"]
    snap = {
        "selection": "track",
        "user_id": str(user_id),
        "source_key": key,
        "source_scope": SCOPE_SYSTEM,
        "source_event_id": row["id"],
        "source_revision": row["revision"],
        "source_snapshot_hash": row["snapshot_hash"],
        "deadline": norm_iso_day(deadline),
    }
    return record_events(
        engine,
        signal_kind=signal_kind,
        symbol=symbol,
        trade_date=trade_date,
        scope=sc,
        origin="signal",
        algorithm="user_selection.v1",
        run_id="",
        pool_version="",
        deadline=deadline,
        events=[
            {
                "event_type": EVENT_FIRST_SEEN,
                "reason": str(reason or "用户加入跟踪"),
                "source": "user_track",
                "run_id": row["run_id"],
                "pool_version": row["pool_version"],
                "idempotency_key": _hash([sc, key, "user_track"]),
                "actor": sc,
                "visible_at": visible_at or now_cst(),
                "as_of": trade_date,
                "snapshot": snap,
                "algorithm": "user_selection.v1",
                "payload": {"selection": "track"},
            }
        ],
    )


# ── 结果对账（确认/失效的真实入口）──────────────────────────────────────────
def reconcile_outcome(
    engine: Engine,
    *,
    signal_kind: str,
    symbol: str,
    trade_date: Any,
    outcome: str,
    reason: str,
    scope: str = SCOPE_SYSTEM,
    evidence: list[str] | None = None,
    snapshot: dict[str, Any] | None = None,
    as_of: Any = None,
    visible_at: Any = None,
    actor: str = "system:reconcile",
    source: str = "outcome_reconcile",
    algorithm: str = "outcome_reconcile.v1",
    run_id: str = "",
    pool_version: str = "",
) -> dict[str, Any]:
    """按**真实结果**确认/失效一条假设（管理员/对账任务入口）。

    一次事务里先补正/反证据，再记确认/失效 —— 因此：
      - 有证据 → 正常落 confirmed / invalidated；
      - **没给证据 → 落 insufficient（证据不足）**，不会仅凭口头结论盖章。
    幂等：同一快照/理由重放按幂等键去重。
    """
    outcome = str(outcome or "").strip()
    if outcome not in (EVENT_CONFIRMED, EVENT_INVALIDATED):
        raise HypothesisError("outcome 只能是 confirmed / invalidated")
    if not str(reason or "").strip():
        raise StateTransitionError("确认/失效必须给出理由")
    day = norm_day_compact(_settlement_day(as_of))
    if not day or day < (norm_day_compact(trade_date) or ""):
        raise HypothesisError("结果日期无效或早于假设日期")
    visible = visible_at or now_cst()
    events: list[dict[str, Any]] = []
    stance = EVENT_SUPPORT if outcome == EVENT_CONFIRMED else EVENT_COUNTER
    for i, text in enumerate(evidence or []):
        txt = str(text or "").strip()
        if not txt:
            continue
        events.append(
            {
                "event_type": stance,
                "reason": txt[:500],
                "source": source,
                "actor": actor,
                "visible_at": visible,
                "as_of": day,
                "snapshot": {"evidence": txt, "outcome": outcome, "index": i},
                "algorithm": algorithm,
                "run_id": run_id,
                "pool_version": pool_version,
            }
        )
    events.append(
        {
            "event_type": outcome if events else EVENT_INSUFFICIENT,
            "reason": reason,
            "source": source,
            "actor": actor,
            "visible_at": visible,
            "as_of": day,
            "snapshot": dict(snapshot or {}) | {"outcome": outcome, "evidence_count": len(events)},
            "algorithm": algorithm,
            "run_id": run_id,
            "pool_version": pool_version,
        }
    )
    for ev in events:
        ev["idempotency_key"] = _hash([scope, hypothesis_key(signal_kind, symbol, trade_date),
                                       {k: v for k, v in ev.items() if k != "visible_at"}])
    return record_events(
        engine,
        signal_kind=signal_kind,
        symbol=symbol,
        trade_date=trade_date,
        scope=scope,
        origin="signal",
        algorithm=algorithm,
        run_id=run_id,
        pool_version=pool_version,
        events=events,
        reconcile=True,
    )


# ── 到期扫描 ─────────────────────────────────────────────────────────────────
def expire_due(engine: Engine, *, as_of: Any = None, limit: int = 500) -> dict[str, int]:
    """把期限已到、仍待证的假设标 `expired`（只追加到期事件，幂等）。"""
    if not has_journal_tables(engine):
        return {"available": 0, "expired": 0, "scanned": 0}
    from src.core.chart_decision import verify_due

    day = _settlement_day(as_of)
    checked = verify_due(engine, day, limit)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                f"SELECT {_HYP_COLS} FROM decision_hypothesis "
                "WHERE status = :st AND scope <> 'unknown' AND signal_kind <> 'chart_breakout' "
                "AND deadline IS NOT NULL AND deadline <= :day "
                "ORDER BY deadline ASC, id ASC LIMIT :lim"
            ),
            {"st": STATUS_OPEN, "day": day, "lim": int(limit)},
        ).mappings().fetchall()
    expired = 0
    for row in rows:
        item = dict(row)
        try:
            res = record_events(
                engine,
                signal_kind=item["signal_kind"],
                symbol=item["symbol"],
                trade_date=item["trade_date"],
                scope=item["scope"],
                origin=item["origin"],
                expected_revision=int(item["revision"]),
                algorithm=item.get("algorithm") or "expiry_sweep.v1",
                run_id=item.get("run_id") or "",
                pool_version=item.get("pool_version") or "",
                events=[
                    {
                        "event_type": EVENT_EXPIRED,
                        "reason": f"期限 {item['deadline']} 已到，未获确认",
                        "source": "expiry_sweep",
                        "actor": "pipeline:expiry_sweep",
                        "visible_at": now_cst(),
                        "as_of": day,
                        "snapshot": {"deadline": item["deadline"], "status_before": item["status"]},
                        "algorithm": "expiry_sweep.v1",
                        "run_id": item["run_id"],
                        "pool_version": item["pool_version"],
                        "idempotency_key": _hash([item["id"], item["revision"], "expire"]),
                    }
                ],
            )
            expired += int(res.get("accepted") or 0)
        except RevisionConflictError:
            continue
        except Exception as exc:
            logger.warning("假设到期标注失败: %s", type(exc).__name__)
    return {"available": 1, "expired": expired, "scanned": len(rows), **checked}


def expire_daily_job() -> dict[str, Any]:
    """调度器入口：非交易日跳过；交易日按当日扫描到期假设（旁路，失败显式）。"""

    try:
        from src.core.trading_calendar import is_trading_day

        if not is_trading_day(today_cst()):
            return {"ok": True, "skipped": True, "reason": "非交易日跳过"}
    except Exception as exc:  # noqa: BLE001 —— 日历不可用 → 显式失败，不猜
        logger.warning("假设到期扫描: 交易日历不可用, 跳过: %s", type(exc).__name__)
        return {"ok": False, "reason": "交易日历不可用"}
    try:
        from src.db.session import get_write_engine

        result = expire_due(get_write_engine())
        return {"ok": bool(result["available"]) and not result.get("errors"), **result}
    except Exception as exc:  # noqa: BLE001
        logger.warning("假设到期扫描失败: %s", type(exc).__name__)
        return {"ok": False, "reason": f"{type(exc).__name__}"}


def register_cron(scheduler: Any, *, hour: int = 18, minute: int = 40) -> bool:
    """注册每日到期扫描（交易日 18:40，与决策回填 18:35 错开）。"""
    if scheduler is None or not hasattr(scheduler, "add_job"):
        return False
    try:
        scheduler.add_job(
            expire_daily_job,
            "cron",
            day_of_week="mon-fri",
            timezone="Asia/Shanghai",
            misfire_grace_time=3600,
            hour=hour,
            minute=minute,
            id="decision-hypothesis-expiry",
            name="决策假设到期扫描",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("决策假设到期扫描 cron 注册失败: %r", exc)
        return False


# ── 读取 ─────────────────────────────────────────────────────────────────────
def _scope_placeholders(scopes: list[str]) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {}
    names = []
    for i, s in enumerate(scopes):
        n = f"s{i}"
        params[n] = s
        names.append(f":{n}")
    return ", ".join(names) or "NULL", params


def list_hypotheses(
    engine: Engine,
    *,
    scopes: list[str] | None = None,
    status: str | None = None,
    signal_kind: str | None = None,
    symbol: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """按 scope 列假设最新态（默认只给 system/user:<id>，历史 unknown 单独隔离）。"""
    if not has_journal_tables(engine):
        return {"available": False, "items": [], "total": 0, "count": 0,
                "has_more": False, "unknown": {"available": False, "total": 0, "items": []},
                "note": "证据日志未建表(迁移 261 未跑)"}
    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    scope_list = [_validate_scope(s) for s in (scopes or [SCOPE_SYSTEM]) if s != SCOPE_UNKNOWN]
    where = [f"scope IN ({_scope_placeholders(scope_list)[0]})"]
    params: dict[str, Any] = dict(_scope_placeholders(scope_list)[1])
    if status:
        where.append("status = :status")
        params["status"] = status
    if signal_kind:
        where.append("signal_kind = :kind")
        params["kind"] = signal_kind
    if symbol:
        where.append("symbol = :symbol")
        params["symbol"] = symbol
    clause = " AND ".join(where)

    with engine.connect() as conn:
        total = int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM decision_hypothesis WHERE {clause}"), params
            ).scalar()
            or 0
        )
        rows = conn.execute(
            text(
                f"SELECT {_HYP_COLS} FROM decision_hypothesis WHERE {clause} "
                "ORDER BY updated_at DESC, id DESC LIMIT :lim OFFSET :off"
            ),
            {**params, "lim": lim, "off": off},
        ).mappings().fetchall()
        unknown_total = int(
            conn.execute(
                text("SELECT COUNT(*) FROM decision_hypothesis WHERE scope = :s"),
                {"s": SCOPE_UNKNOWN},
            ).scalar()
            or 0
        )
        unknown_rows = (
            conn.execute(
                text(
                    f"SELECT {_HYP_COLS} FROM decision_hypothesis WHERE scope = :s "
                    "ORDER BY updated_at DESC, id DESC LIMIT 20"
                ),
                {"s": SCOPE_UNKNOWN},
            ).mappings().fetchall()
            if unknown_total
            else []
        )
    return {
        "available": True,
        "items": [_item(dict(r)) for r in rows],
        "total": total,
        "count": len(rows),
        "limit": lim,
        "offset": off,
        "has_more": off + len(rows) < total,
        "unknown": {
            "available": True,
            "total": unknown_total,
            "items": [_item(dict(r)) for r in unknown_rows],
            "note": "历史归属不可证的假设(scope=unknown)——单独隔离展示，未并入任何用户或系统统计",
        },
        "note": "最新态；完整证据在 /api/decisions/hypotheses/timeline",
    }


def get_timeline(
    engine: Engine,
    *,
    key: str,
    scope: str = SCOPE_SYSTEM,
    limit: int = 500,
) -> dict[str, Any]:
    """取一条假设的最新态 + 只追加证据时间线（按 seq 升序）。"""
    if not has_journal_tables(engine):
        return {"available": False, "hypothesis": None, "events": [], "note": "证据日志未建表(迁移 261 未跑)"}
    sc = _validate_scope(scope)
    lim = max(1, min(int(limit), 2000))
    with engine.connect() as conn:
        row = conn.execute(
            text(f"SELECT {_HYP_COLS} FROM decision_hypothesis WHERE hypothesis_key = :k AND scope = :s"),
            {"k": str(key), "s": sc},
        ).mappings().first()
        if row is None:
            return {"available": True, "hypothesis": None, "events": [], "note": "未找到该假设"}
        ev_rows = conn.execute(
            text(
                "SELECT id, seq, event_type, stance, reason, source, actor, visible_at, "
                "visible_state, as_of, snapshot_json, snapshot_hash, binding_state, "
                "binding_missing_json, algorithm, run_id, pool_version, payload_json, "
                "recorded_at FROM decision_evidence_event WHERE hypothesis_id = :hid "
                "ORDER BY seq ASC LIMIT :lim"
            ),
            {"hid": int(row["id"]), "lim": lim},
        ).mappings().fetchall()
    events = []
    for e in ev_rows:
        ev = dict(e)
        ev["recorded_at"] = str(ev.get("recorded_at"))
        try:
            ev["binding_missing"] = json.loads(ev.pop("binding_missing_json") or "[]")
        except Exception:  # noqa: BLE001
            ev["binding_missing"] = []
        for fld in ("snapshot_json", "payload_json"):
            raw = ev.pop(fld, "") or ""
            try:
                ev[fld[:-5]] = json.loads(raw) if raw else {}
            except Exception:  # noqa: BLE001
                ev[fld[:-5]] = {}
        events.append(ev)
    return {
        "available": True,
        "hypothesis": _item(dict(row)),
        "events": events,
        "count": len(events),
        "append_only": True,
        "note": "证据事件只追加；首次可见时间缺失时 visible_state=unknown，不以写库时间代替",
    }


def summary(engine: Engine, *, scopes: list[str]) -> dict[str, Any]:
    """按 scope 聚合状态/来源计数；unknown scope 单列，不并入。"""
    if not has_journal_tables(engine):
        return {"available": False, "by_status": {}, "by_origin": {}, "total": 0,
                "unknown_total": 0, "note": "证据日志未建表(迁移 261 未跑)"}
    scope_list = [_validate_scope(s) for s in scopes if s != SCOPE_UNKNOWN]
    ph, params = _scope_placeholders(scope_list)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                f"SELECT status, origin, COUNT(*) AS n FROM decision_hypothesis "
                f"WHERE scope IN ({ph}) GROUP BY status, origin"
            ),
            params,
        ).fetchall()
        unknown_total = int(
            conn.execute(
                text("SELECT COUNT(*) FROM decision_hypothesis WHERE scope = :s"),
                {"s": SCOPE_UNKNOWN},
            ).scalar()
            or 0
        )
    by_status: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    total = 0
    for st, origin, n in rows:
        by_status[str(st)] = by_status.get(str(st), 0) + int(n)
        by_origin[str(origin)] = by_origin.get(str(origin), 0) + int(n)
        total += int(n)
    return {
        "available": True,
        "total": total,
        "by_status": by_status,
        "by_origin": by_origin,
        "scopes": scope_list,
        "unknown_total": unknown_total,
        "note": "unknown(历史归属不可证)单列，未并入上面的统计",
    }


def observe_premarket(
    engine: Engine, *, symbol: str, day: str, suggestion: dict[str, Any], run_id: str,
    user_id: str | None, completed_at: Any, candidates: list[str],
) -> dict[str, Any] | None:
    """仅接收已通过盘前保存和主体校验的结构化建议；正文完成时间不代表用户阅读时间。"""
    from src.core.trading_calendar import add_trading_days

    direction = {"buy": "long", "sell": "short"}.get(suggestion.get("action"))
    if not direction or not completed_at or not run_id:
        return None
    supporting = [str(suggestion[k]).strip() for k in ("reason", "signal")
                  if isinstance(suggestion.get(k), str) and suggestion[k].strip()]
    risks = suggestion.get("risks")
    counter = [v.strip() for v in risks if isinstance(v, str) and v.strip()] if isinstance(risks, list) else []
    return observe_ai_decision(
        engine, symbol=symbol, trade_date=day, direction=direction, scope=user_scope(user_id) if user_id else SCOPE_SYSTEM,
        supporting=supporting, counter=counter, source="premarket_outlook", signal_kind="ai_premarket",
        reason="盘前 AI 结构化判断（非成交）", algorithm="premarket_outlook.suggestions.v1",
        run_id=run_id, pool_version=pool_fingerprint(candidates), visible_at=completed_at,
        deadline=add_trading_days(day, 1), snapshot={
            "action": suggestion["action"], "horizon_days": 1,
            "triggers": suggestion.get("triggers"), "invalidations": suggestion.get("invalidations"),
        },
    )
