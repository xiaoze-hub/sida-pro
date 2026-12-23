"""盘后扫描 cron 入口(KI-039 第二阶段, 2026-09-09)。

从 `src/web/api/market_scan.py` 下沉: 这两个函数是 **scheduler 入口**(report_scheduler
调用), 不是 HTTP 端点 —— core 不应反向依赖 web。落库走中立层 `src.db`。

- `run_market_scan_job`: 全市场三榜扫描 + 落 market_scan_ranks
- `run_dark_fund_top_job`: 暗盘资金 TOP 扫描 + 落 dark_fund_top_snapshots

两者失败都不抛(返回 {"ok": False, "error": ...}), 不打断调度器。
"""

from __future__ import annotations

import logging
from datetime import datetime

from src.db.models import DarkFundTopSnapshot, MarketScanRank

logger = logging.getLogger(__name__)


def run_market_scan_job() -> dict:
    """盘后 cron 入口(report_scheduler 调用): 扫描 + 落库, 失败不抛。

    与 POST /refresh 同逻辑, 但不用 FastAPI 依赖, 内部自开 DB session。
    """
    # SessionLocal 必须**函数内** import: 用例 monkeypatch `src.db.session.SessionLocal`,
    # 模块级 from-import 会在 import 期就把名字绑死, 补丁打不进去(2026-09-18 回归)。
    from src.core.market_scan import scan
    from src.db.session import SessionLocal

    try:
        result = scan()
    except Exception as e:  # noqa: BLE001
        logger.exception("盘后三榜扫描失败: %s", e)
        return {"ok": False, "error": str(e)}

    snap = datetime.now().strftime("%Y-%m-%d")
    db = SessionLocal()
    try:
        row = (
            db.query(MarketScanRank)
            .filter(
                MarketScanRank.snapshot_date == snap,
                MarketScanRank.stock_market == "CN",
            )
            .first()
        )
        if row:
            row.payload = result
        else:
            db.add(MarketScanRank(snapshot_date=snap, stock_market="CN", payload=result))
        db.commit()
        return {
            "ok": True,
            "universe": result.get("universe"),
            "computed": result.get("computed"),
            "skipped": result.get("skipped"),
            "new_g": len(result.get("new_g_points") or []),
            "dark_top": len(result.get("dark_top") or []),
            "activity_top": len(result.get("activity_top") or []),
        }
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.exception("三榜快照落库失败: %s", e)
        return {"ok": False, "error": f"落库失败: {e}"}
    finally:
        db.close()


def _dark_fund_unavailable_note(status: str, result: dict) -> str:
    universe = int(result.get("universe") or 0)
    computed = int(result.get("computed") or 0)
    batches = result.get("batches")
    empty = result.get("empty_batches")
    failed = result.get("failed_batches")
    if status == "universe_missing":
        detail = result.get("code_list_error") or "code_list_empty"
        return f"股票池未取到（全市场码表为空，原因 {detail}）；本次 0/0 不能解释为市场没有资金流"
    if status == "computed_empty":
        return (f"股票池 {universe} 只，但有效资金流 0 条（{batches} 批：空批 {empty}，异常批 {failed}）；"
                "本次无有效资金榜")
    if status == "partial":
        return (f"扫描覆盖不完整（股票池 {universe} 只 / 有效 {computed} 条 / {batches} 批："
                f"空批 {empty}，异常批 {failed}），不发布排名")
    return "该快照缺少批次覆盖信息，无法确认完整，不展示排名"


def describe_dark_fund_snapshot(
    payload: dict, snapshot_date: str, market: str, updated_at: str | None
) -> dict:
    """Classify stored coverage strictly; only a complete scan may expose ranks."""
    from src.core.dark_fund_scan import coverage_status

    data = payload if isinstance(payload, dict) else {}
    status = coverage_status(data)
    base = {"snapshot_date": snapshot_date, "market": market, "updated_at": updated_at,
            "coverage_status": status, "universe": data.get("universe"),
            "computed": data.get("computed"), "batches": data.get("batches"),
            "empty_batches": data.get("empty_batches"), "failed_batches": data.get("failed_batches"),
            "generated_at": data.get("generated_at")}
    if status == "complete" and isinstance(data.get("top"), list) and data["top"]:
        return {**data, **base, "available": True}
    return {**base, "available": False, "note": _dark_fund_unavailable_note(status, data)}


def run_dark_fund_top_job() -> dict:
    """盘后 cron 入口: 扫描 + 落库(内部自开 session, 失败不抛)。"""
    from src.core.dark_fund_scan import coverage_status, scan_dark_fund_top
    from src.db.session import WriteSessionLocal  # 函数内 import 才吃 monkeypatch；写路径钉写库

    try:
        result = scan_dark_fund_top()
    except Exception as e:  # noqa: BLE001
        logger.error("盘后暗盘资金 TOP 扫描失败 type=%s", type(e).__name__)
        return {"ok": False, "error": f"扫描异常({type(e).__name__})"}
    status = coverage_status(result)
    if status != "complete":
        result["coverage_status"] = status
        note = _dark_fund_unavailable_note(status, result)
        logger.warning("盘后暗盘资金 TOP 不发布 coverage=%s universe=%s computed=%s batches=%s empty=%s failed=%s "
                       "code_list_error=%s", status, result.get("universe"), result.get("computed"),
                       result.get("batches"), result.get("empty_batches"), result.get("failed_batches"),
                       result.get("code_list_error"))
        return {"ok": False, "coverage_status": status, "universe": result.get("universe", 0),
                "computed": result.get("computed", 0), "batches": result.get("batches", 0),
                "empty_batches": result.get("empty_batches", 0), "failed_batches": result.get("failed_batches", 0),
                "error": note, "reason": note}

    snap = datetime.now().strftime("%Y-%m-%d")
    db = WriteSessionLocal()
    try:
        row = (
            db.query(DarkFundTopSnapshot)
            .filter(
                DarkFundTopSnapshot.snapshot_date == snap,
                DarkFundTopSnapshot.stock_market == "CN",
            )
            .first()
        )
        if row:
            row.payload = result
        else:
            db.add(DarkFundTopSnapshot(snapshot_date=snap, stock_market="CN", payload=result))
        db.commit()
        return {
            "ok": True,
            "universe": result.get("universe"),
            "computed": result.get("computed"),
            "top": len(result.get("top") or []),
        }
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.exception("暗盘资金 TOP 快照落库失败: %s", e)
        return {"ok": False, "error": f"落库失败: {e}"}
    finally:
        db.close()  # P0: 异常路径也释放 session, 防泄漏
