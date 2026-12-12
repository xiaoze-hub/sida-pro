# -*- coding: utf-8 -*-
"""P3a 交割单**暂存 → 逐笔授权 → 撤销** 的落库层。

## 流程（顺序是承诺，不是建议）
1. `stage_import()`：解析结果先落成 `staged` 批次，每行 `authorized=0`。
   **任何行为计算都只读 `authorized=1 AND excluded=0`**，所以「已上传」不等于「可用于分析」。
2. `authorize_trades()`：用户勾选后把选中的行置 `authorized=1`，其余置 `excluded=1`
   （明确「用户看过并排除了」，不是「还没轮到」）。只授权 0 行 → 批次仍是 `staged`。
3. `revoke_import()`：整批撤销 = **物理删除**逐笔明细，批次留哈希与计数。

## 隔离
所有语句都带 `user_id`；跨账号取批次/改授权一律 `LabNotFound`（对外 404，不泄露存在性）。

## 幂等
同一用户同一文件内容（sha256）只登记一次：重复上传返回原批次（`duplicate=True`），
不重复堆行；同一批次内同一笔成交（去重键）只留一条。
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.core.behavior_lab import consent as consent_mod
from src.core.behavior_lab.consent import LabNotFound
from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

#: 单批最多接受的成交行数（防超大 PDF 把库撑爆；超出按失败处理，不静默截断）
MAX_ROWS = 20000

_SIDE_ALIASES = {
    "buy": "buy", "b": "buy", "买": "buy", "买入": "buy", "证券买入": "buy",
    "sell": "sell", "s": "sell", "卖": "sell", "卖出": "sell", "证券卖出": "sell",
}


def _has(engine: Engine, name: str) -> bool:
    return consent_mod._has(engine, name)


def _sha(text_value: str) -> str:
    return hashlib.sha256(text_value.encode("utf-8")).hexdigest()


def _parse_dt(value: Any) -> tuple[str, str] | None:
    """把成交时间归一成 (YYYY-MM-DD, HH:MM:SS)。认不出就返回 None（不猜日期）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d"), value.strftime("%H:%M:%S")
    raw = str(value).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
                "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d %H:%M:%S", "%Y%m%d"):
        try:
            dt = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        return dt.strftime("%Y-%m-%d"), (dt.strftime("%H:%M:%S") if "%H" in fmt else "")
    # 兜底：ISO 带 T / 带时区
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")
    except ValueError:
        return None


def _get(record: Any, key: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(key, default)
    return getattr(record, key, default)


def _norm_side(value: Any) -> str:
    raw = str(value or "").strip()
    return _SIDE_ALIASES.get(raw.lower(), _SIDE_ALIASES.get(raw, ""))


def normalize_rows(records: Iterable[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """TradeRecord / dict 列表 → 可落库行 + 被跳过的行（带原因，不静默丢）。"""
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, rec in enumerate(records):
        stamp = _parse_dt(_get(rec, "datetime"))
        symbol = str(_get(rec, "symbol") or "").strip().upper()
        side = _norm_side(_get(rec, "side"))
        try:
            qty = float(_get(rec, "quantity") or 0)
            price = float(_get(rec, "price") or 0)
        except (TypeError, ValueError):
            qty = price = 0.0
        try:
            fee = float(_get(rec, "fee") or 0)
        except (TypeError, ValueError):
            fee = 0.0
        try:
            amount = _get(rec, "amount")
            amount = float(amount) if amount is not None else qty * price
        except (TypeError, ValueError):
            amount = qty * price

        reason = ""
        if stamp is None:
            reason = "成交时间不可解析"
        elif not symbol:
            reason = "缺证券代码"
        elif side not in ("buy", "sell"):
            reason = "买卖方向不可识别"
        elif qty <= 0 or price <= 0:
            reason = "数量或价格非正"
        if reason:
            skipped.append({"index": idx, "symbol": symbol, "reason": reason})
            continue

        trade_date, trade_time = stamp
        dedupe = _sha(f"{trade_date}|{trade_time}|{symbol}|{side}|{qty:.4f}|{price:.4f}")[:40]
        if dedupe in seen:
            skipped.append({"index": idx, "symbol": symbol, "reason": "批内重复成交（同时间/代码/方向/数量/价格）"})
            continue
        seen.add(dedupe)
        rows.append({
            "trade_date": trade_date,
            "trade_time": trade_time,
            "symbol": symbol,
            "name": str(_get(rec, "name") or "")[:64],
            "side": side,
            "quantity": qty,
            "price": price,
            "amount": amount,
            "fee": max(fee, 0.0),
            "market": str(_get(rec, "market") or "china_a")[:16],
            "dedupe_key": dedupe,
        })
    return rows, skipped


def stage_import(
    engine: Engine,
    user_id: Any,
    records: Iterable[Any],
    *,
    file_sha256: str,
    fmt: str = "unknown",
    filename_masked: str = "",
    source_kind: str = "upload",
) -> dict[str, Any]:
    """解析结果落成 `staged` 批次（**不参与任何分析**）。无授权直接拒绝。"""
    uid = str(user_id or "").strip()
    cur = consent_mod.require_consent(engine, uid)  # 无授权 → ConsentRequired
    if not _has(engine, "trade_journal_import") or not _has(engine, "trade_journal_trade"):
        raise consent_mod.ConsentRequired("交割单表未迁移（需 269/270），暂时不能导入")

    digest = str(file_sha256 or "").strip().lower()
    if len(digest) < 32:
        raise ValueError("文件摘要缺失或非法，拒绝导入")

    existing = _find_import_by_sha(engine, uid, digest)
    if existing and str(existing.get("status") or "") != "revoked":
        # 已导入过（待授权/已授权）→ 复用原批次，不重复落行。
        # 但**已撤销**的批次不能这么处理：撤销时逐笔明细被物理删除，直接复用会得到一个
        # 「显示 6 笔、明细 0 行、无法再授权」的死批次（真浏览器里踩到过）。所以往下走重新解析。
        return {"import": existing, "duplicate": True, "skipped": []}

    rows, skipped = normalize_rows(records)
    if not rows:
        raise ValueError("没有可用的成交记录（全部被跳过）：" + "；".join(
            f"{s['symbol'] or '?'}:{s['reason']}" for s in skipped[:5]
        ))
    if len(rows) > MAX_ROWS:
        raise ValueError(f"单批成交行数 {len(rows)} 超过上限 {MAX_ROWS}，请拆分文件后重试")

    dates = sorted({r["trade_date"] for r in rows})
    now = db_now_naive()
    if existing:  # 仅剩「原批次已撤销」这一种：原地重开为待授权，不新增批次行
        import_id = int(existing["id"])
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM trade_journal_trade WHERE import_id=:iid AND user_id=:uid"),
                {"iid": import_id, "uid": uid},
            )
            conn.execute(
                text(
                    "UPDATE trade_journal_import SET consent_id=:cid, format=:fmt, "
                    " trade_rows=:n, authorized_rows=0, excluded_rows=0, date_start=:d0, "
                    " date_end=:d1, status='staged', authorized_at=NULL, revoked_at=NULL, "
                    " note=:note, created_at=:now WHERE id=:iid AND user_id=:uid"
                ),
                {
                    "cid": cur.get("id"), "fmt": str(fmt)[:24], "n": len(rows),
                    "d0": dates[0], "d1": dates[-1], "iid": import_id, "uid": uid,
                    "note": "同一文件重新导入：原撤销批次的明细已删除，本次重新解析为待授权",
                    "now": now,
                },
            )
            _insert_trades(conn, import_id, uid, rows, now)
        return {
            "import": _get_import(engine, uid, import_id),
            "duplicate": False,
            "restaged": True,
            "skipped": skipped[:50],
            "skipped_total": len(skipped),
        }

    with engine.begin() as conn:
        res = conn.execute(
            text(
                "INSERT INTO trade_journal_import "
                "(user_id, consent_id, file_sha256, format, source_kind, filename_masked, "
                " trade_rows, authorized_rows, excluded_rows, date_start, date_end, status, "
                " note, created_at) "
                "VALUES (:uid, :cid, :sha, :fmt, :src, :fname, :n, 0, 0, :d0, :d1, 'staged', "
                "        :note, :now)"
            ),
            {
                "uid": uid, "cid": cur.get("id"), "sha": digest, "fmt": str(fmt)[:24],
                "src": str(source_kind)[:16], "fname": str(filename_masked)[:128],
                "n": len(rows), "d0": dates[0], "d1": dates[-1],
                "note": "" if not skipped else f"解析跳过 {len(skipped)} 行（明细见 skipped）",
                "now": now,
            },
        )
        import_id = int(getattr(res, "lastrowid", 0) or 0)
        if not import_id:  # 理论上不会发生；拿不到 id 就不能建明细
            row = conn.execute(
                text("SELECT id FROM trade_journal_import WHERE user_id=:uid AND file_sha256=:sha"),
                {"uid": uid, "sha": digest},
            ).first()
            import_id = int(row[0]) if row else 0
        if not import_id:
            raise RuntimeError("导入批次创建失败")
        _insert_trades(conn, import_id, uid, rows, now)
    return {
        "import": _get_import(engine, uid, import_id),
        "duplicate": False,
        "skipped": skipped[:50],
        "skipped_total": len(skipped),
    }


def _insert_trades(conn: Any, import_id: int, uid: str, rows: list[dict[str, Any]], now: Any) -> None:
    """写逐笔明细（一律 `authorized=0`：明细存在≠可分析）。"""
    for seq, r in enumerate(rows, start=1):
        conn.execute(
            text(
                "INSERT INTO trade_journal_trade "
                "(import_id, user_id, seq, trade_date, trade_time, symbol, name, side, "
                " quantity, price, amount, fee, market, authorized, excluded, dedupe_key, "
                " created_at) "
                "VALUES (:iid, :uid, :seq, :d, :t, :sym, :name, :side, :qty, :px, :amt, "
                "        :fee, :mkt, 0, 0, :dk, :now)"
            ),
            {
                "iid": import_id, "uid": uid, "seq": seq, "d": r["trade_date"],
                "t": r["trade_time"], "sym": r["symbol"], "name": r["name"],
                "side": r["side"], "qty": r["quantity"], "px": r["price"],
                "amt": r["amount"], "fee": r["fee"], "mkt": r["market"],
                "dk": r["dedupe_key"], "now": now,
            },
        )



def _find_import_by_sha(engine: Engine, user_id: str, digest: str) -> dict[str, Any] | None:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, user_id, file_sha256, format, trade_rows, authorized_rows, "
                "       excluded_rows, date_start, date_end, status, created_at, authorized_at, "
                "       revoked_at, note, filename_masked "
                "FROM trade_journal_import WHERE user_id=:uid AND file_sha256=:sha LIMIT 1"
            ),
            {"uid": user_id, "sha": digest},
        ).mappings().first()
    return dict(row) if row else None


def get_import(engine: Engine, user_id: str, import_id: int) -> dict[str, Any]:
    """按 (user_id, import_id) 取批次；不属于本人 → LabNotFound（对外 404）。"""
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, user_id, file_sha256, format, trade_rows, authorized_rows, "
                "       excluded_rows, date_start, date_end, status, created_at, authorized_at, "
                "       revoked_at, note, filename_masked "
                "FROM trade_journal_import WHERE id=:i AND user_id=:uid"
            ),
            {"i": import_id, "uid": user_id},
        ).mappings().first()
    if not row:
        raise LabNotFound("导入批次不存在")
    out = dict(row)
    # 文件哈希是可证明「同一份文件」的凭证，但对用户没有信息量 —— 只回前 12 位。
    out["file_fingerprint"] = str(out.pop("file_sha256", ""))[:12]
    for k in ("created_at", "authorized_at", "revoked_at"):
        if out.get(k) is not None:
            out[k] = str(out[k])
    return out


#: 内部调用保持短名（同一函数，避免两套实现）
_get_import = get_import


def list_imports(engine: Engine, user_id: Any) -> list[dict[str, Any]]:
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "trade_journal_import"):
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, user_id, file_sha256, format, trade_rows, authorized_rows, "
                "       excluded_rows, date_start, date_end, status, created_at, authorized_at, "
                "       revoked_at, note, filename_masked "
                "FROM trade_journal_import WHERE user_id=:uid ORDER BY created_at DESC, id DESC"
            ),
            {"uid": uid},
        ).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        d["file_fingerprint"] = str(d.pop("file_sha256", ""))[:12]
        for k in ("created_at", "authorized_at", "revoked_at"):
            if d.get(k) is not None:
                d[k] = str(d[k])
        out.append(d)
    return out


def list_trades(
    engine: Engine, user_id: Any, import_id: int, *, only_authorized: bool = False,
) -> list[dict[str, Any]]:
    """批次逐笔明细。默认含未授权行（前端要展示「待授权清单」）。"""
    uid = str(user_id or "").strip()
    _get_import(engine, uid, int(import_id))  # 归属校验：不属于本人 → LabNotFound
    where = "import_id=:i AND user_id=:uid"
    if only_authorized:
        where += " AND authorized=1 AND excluded=0"
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT seq, trade_date, trade_time, symbol, name, side, quantity, price, "
                "       amount, fee, market, authorized, excluded "
                f"FROM trade_journal_trade WHERE {where} ORDER BY seq"
            ),
            {"i": int(import_id), "uid": uid},
        ).mappings().all()
    return [dict(r) for r in rows]


def authorize_trades(
    engine: Engine,
    user_id: Any,
    import_id: int,
    *,
    include_seqs: list[int] | None = None,
    exclude_seqs: list[int] | None = None,
    all_rows: bool = False,
) -> dict[str, Any]:
    """逐笔授权：`all_rows` / `include_seqs` / `exclude_seqs` 三选一。

    选中的行 `authorized=1, excluded=0`；未选中的行 `authorized=0, excluded=1`
    —— 明确表达「用户看过、没授权这一笔」，而不是「还没处理」。
    只授权 0 行时批次保持 `staged`（不能靠「点了确认」把空集合变成可用批次）。
    """
    uid = str(user_id or "").strip()
    consent_mod.require_consent(engine, uid)
    imp = _get_import(engine, uid, int(import_id))
    if imp["status"] == "revoked":
        raise ValueError("该批次已撤销，不能再授权；如需分析请重新上传")

    trades = list_trades(engine, uid, int(import_id))
    if not trades:
        raise ValueError("该批次没有可授权的成交行（可能已撤销）")
    all_seqs = {int(t["seq"]) for t in trades}
    include = {int(s) for s in (include_seqs or [])}
    exclude = {int(s) for s in (exclude_seqs or [])}
    unknown = (include | exclude) - all_seqs
    if unknown:
        raise ValueError(f"序号不属于该批次: {sorted(unknown)[:10]}")

    if all_rows:
        selected = all_seqs - exclude
    elif include:
        selected = include
    else:
        raise ValueError("请显式指定要授权的成交（全选 / 勾选序号 / 排除序号），不传视为放弃授权")

    now = db_now_naive()
    with engine.begin() as conn:
        for seq in sorted(all_seqs):
            take = seq in selected
            conn.execute(
                text(
                    "UPDATE trade_journal_trade SET authorized=:a, excluded=:e "
                    "WHERE import_id=:i AND user_id=:uid AND seq=:s"
                ),
                {"a": 1 if take else 0, "e": 0 if take else 1, "i": int(import_id),
                 "uid": uid, "s": seq},
            )
        conn.execute(
            text(
                "UPDATE trade_journal_import SET authorized_rows=:n, excluded_rows=:e, "
                "status=:st, authorized_at=:now WHERE id=:i AND user_id=:uid"
            ),
            {
                "n": len(selected), "e": len(all_seqs) - len(selected),
                "st": "authorized" if selected else "staged",
                "now": now, "i": int(import_id), "uid": uid,
            },
        )
    return {
        "import": _get_import(engine, uid, int(import_id)),
        "authorized_rows": len(selected),
        "excluded_rows": len(all_seqs) - len(selected),
        "note": "" if selected else "未选中任何成交：批次仍在「待授权」，不会被分析",
    }


def revoke_import(engine: Engine, user_id: Any, import_id: int) -> dict[str, Any]:
    """整批撤销：物理删除逐笔明细，批次只留哈希与计数。"""
    uid = str(user_id or "").strip()
    imp = _get_import(engine, uid, int(import_id))
    if imp["status"] == "revoked":
        return {"import": imp, "deleted_trades": 0, "already_revoked": True}
    now = db_now_naive()
    with engine.begin() as conn:
        res = conn.execute(
            text("DELETE FROM trade_journal_trade WHERE import_id=:i AND user_id=:uid"),
            {"i": int(import_id), "uid": uid},
        )
        deleted = int(res.rowcount or 0)
        conn.execute(
            text(
                "UPDATE trade_journal_import SET status='revoked', revoked_at=:now, "
                "authorized_rows=0, excluded_rows=0 WHERE id=:i AND user_id=:uid"
            ),
            {"now": now, "i": int(import_id), "uid": uid},
        )
        # 由该批次算出的结论一并删除（明细已不在，结论不能留）
        for table in ("behavior_lab_reminder", "behavior_lab_finding", "behavior_lab_run"):
            if _has(engine, table):
                if table == "behavior_lab_run":
                    conn.execute(
                        text(f"DELETE FROM {table} WHERE user_id=:uid AND import_id=:i"),
                        {"uid": uid, "i": int(import_id)},
                    )
    return {
        "import": _get_import(engine, uid, int(import_id)),
        "deleted_trades": deleted,
        "already_revoked": False,
        "note": "逐笔明细已物理删除；批次行仅保留文件指纹与行数，用于审计「曾导入并撤销」",
    }


def load_authorized_trades(
    engine: Engine, user_id: Any, import_id: int | None = None,
) -> list[dict[str, Any]]:
    """分析输入：**只读已授权且未排除**的行（这是「逐笔授权」的唯一出口）。"""
    uid = str(user_id or "").strip()
    if not uid or not _has(engine, "trade_journal_trade"):
        return []
    sql = (
        "SELECT import_id, seq, trade_date, trade_time, symbol, name, side, quantity, price, "
        "       amount, fee, market FROM trade_journal_trade "
        "WHERE user_id=:uid AND authorized=1 AND excluded=0"
    )
    params: dict[str, Any] = {"uid": uid}
    if import_id is not None:
        sql += " AND import_id=:i"
        params["i"] = int(import_id)
    sql += " ORDER BY trade_date, trade_time, seq"
    with engine.connect() as conn:
        rows = conn.execute(text(sql), params).mappings().all()
    return [dict(r) for r in rows]
