# -*- coding: utf-8 -*-
"""P3a 个人行为实验室 API。

## 端点（前缀 `/api/behavior-lab`，权限点 `manage_shadow`，与影子账户同一档）
| 方法 | 路径 | 说明 |
|---|---|---|
| GET    | /consent | 授权状态 + 授权原文 + 历史 |
| POST   | /consent | 登记自愿授权 |
| DELETE | /consent | 撤销授权（**物理删除**逐笔明细） |
| POST   | /imports | 上传交割单 → 解析成**待授权**清单（不参与分析） |
| GET    | /imports | 本人导入批次 |
| GET    | /imports/{id}/trades | 批次逐笔明细（含未授权行，用于逐笔勾选） |
| POST   | /imports/{id}/authorize | 逐笔授权（全选 / 勾选 / 排除） |
| POST   | /imports/{id}/revoke | 撤销整批（物理删除明细） |
| GET/POST | /plans, DELETE /plans/{id} | 事前计划（反事实与「计划外」的唯一依据） |
| POST   | /run | 计算并保存画像 |
| GET    | /latest | 最近一次画像 / 结论 / 提醒 |
| POST   | /reminders/{id}/ack | 标记提醒已读 |

## 硬约束
- 没有现行授权 → 上传/授权/计算一律 403（`ConsentRequired`），**不落任何成交流水**；
- 所有读写按 `user_id` 过滤，跨账号取批次/计划一律 404，不泄露存在性；
- 上传文件只在解析期间落到临时目录，解析完立即删除，不保留原件；
- 不解析 PDF（避免 OCR 猜数字），明确告知改用 CSV/Excel 导出。
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.core.behavior_lab import consent as consent_mod
from src.core.behavior_lab import environment as env_mod
from src.core.behavior_lab import journal as journal_mod
from src.core.behavior_lab import lab as lab_mod
from src.core.behavior_lab import plans as plans_mod
from src.core.behavior_lab.consent import ConsentRequired, LabNotFound
from src.web.api.auth import get_current_user
from src.web.models import User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["behavior-lab"])

_ALLOWED_SUFFIX = {".csv", ".xlsx", ".xls"}
_MAX_UPLOAD_BYTES = 20 * 1024 * 1024


def _write_engine() -> Engine:
    from src.db.session import get_write_engine

    return get_write_engine()


def _read_engine() -> Engine:
    from src.db.session import get_read_engine

    return get_read_engine()


def _uid(user: User) -> str:
    uid = str(getattr(user, "id", "") or "").strip()
    if not uid:
        raise HTTPException(status_code=403, detail="无法确认账号身份，拒绝访问")
    return uid


def _fail(exc: Exception) -> HTTPException:
    if isinstance(exc, ConsentRequired):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, LabNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    logger.warning("行为实验室处理失败: %s", type(exc).__name__)
    return HTTPException(status_code=500, detail="行为实验室处理失败，请查服务日志")


# ── 授权 ──────────────────────────────────────────────────────

@router.get("/consent")
def get_consent(user: User = Depends(get_current_user)):
    return consent_mod.status(_read_engine(), _uid(user))


class ConsentIn(BaseModel):
    agree: bool = Field(False, description="必须显式为 true，否则不登记授权")
    consent_version: str = Field("", max_length=16)


@router.post("/consent")
def grant_consent(payload: ConsentIn, request: Request, user: User = Depends(get_current_user)):
    if not payload.agree:
        raise HTTPException(status_code=400, detail="未勾选同意：不会登记授权，也不会保存任何交割单数据")
    try:
        row = consent_mod.grant_consent(
            _write_engine(), _uid(user),
            source="web",
            ip=(request.client.host if request.client else "") or "",
            ua=request.headers.get("user-agent", ""),
        )
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
    return {"consent": row, "status": consent_mod.status(_read_engine(), _uid(user))}


@router.delete("/consent")
def revoke_consent(user: User = Depends(get_current_user)):
    try:
        return consent_mod.revoke_consent(_write_engine(), _uid(user))
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


# ── 导入（暂存）────────────────────────────────────────────────

def _mask_filename(name: str) -> str:
    """只留扩展名与长度信息，避免把「某某证券-张三-资金账户」写进日志/响应。"""
    suffix = Path(name or "").suffix.lower()
    return f"statement{suffix}" if suffix else "statement"


@router.post("/imports")
def upload_import(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
):
    """上传交割单 → 解析成待授权清单（**不参与任何分析**，需再逐笔授权）。"""
    uid = _uid(user)
    engine = _write_engine()
    try:
        consent_mod.require_consent(engine, uid)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in _ALLOWED_SUFFIX:
        raise HTTPException(
            status_code=400,
            detail=f"不支持 {suffix or '(无扩展名)'}：本期只解析 CSV / Excel 交割单；"
                   "PDF 需要先导出成 CSV，避免用 OCR 猜数字",
        )

    tmpdir = tempfile.mkdtemp(prefix="blab_")
    path = os.path.join(tmpdir, f"upload{suffix}")
    digest = hashlib.sha256()
    total = 0
    try:
        with open(path, "wb") as fh:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=400, detail="文件超过 20MB 上限")
                digest.update(chunk)
                fh.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="文件为空")
        from src.core.shadow_account.parsers import parse_file

        try:
            fmt, records = parse_file(path)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"交割单解析失败：{exc}") from exc
        except Exception as exc:  # noqa: BLE001
            logger.warning("交割单解析异常: %s", type(exc).__name__)
            raise HTTPException(status_code=422, detail="交割单解析失败（格式无法识别），请导出标准 CSV 后重试")

        try:
            staged = journal_mod.stage_import(
                engine, uid, records,
                file_sha256=digest.hexdigest(),
                fmt=str(fmt),
                filename_masked=_mask_filename(file.filename or ""),
                source_kind="upload",
            )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(exc) from exc
    finally:
        # 原件不保留：解析完立刻删临时目录
        shutil.rmtree(tmpdir, ignore_errors=True)

    imp = staged["import"]
    note = "已解析为待授权清单：逐笔勾选后才会进入分析（未授权的行不参与任何计算）"
    if staged.get("restaged"):
        note = ("这份文件此前导入过并已撤销（逐笔明细当时被删除），本次已重新解析为待授权清单，"
                "需要重新逐笔勾选授权")
    return {
        **staged,
        "parsed": len(records),
        "needs_authorize": True,
        "note": note,
        "format": fmt,
        "import_id": imp["id"],
    }


@router.get("/imports")
def list_imports(user: User = Depends(get_current_user)):
    return {"imports": journal_mod.list_imports(_read_engine(), _uid(user))}


@router.get("/imports/{import_id}/trades")
def list_trades(import_id: int, user: User = Depends(get_current_user)):
    try:
        engine = _read_engine()
        imp = journal_mod.get_import(engine, _uid(user), import_id)
        trades = journal_mod.list_trades(engine, _uid(user), import_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
    return {
        "import": imp,
        "trades": trades,
        "total": len(trades),
        "authorized": sum(1 for t in trades if int(t.get("authorized") or 0) == 1),
        "note": "默认全部未勾选；请逐笔确认要参与分析的成交（全选也需显式操作）",
    }


class AuthorizeIn(BaseModel):
    all_rows: bool = Field(False, description="全选（仍需显式传 true）")
    include_seqs: list[int] | None = Field(None, description="勾选的成交序号")
    exclude_seqs: list[int] | None = Field(None, description="在全选基础上排除的序号")


@router.post("/imports/{import_id}/authorize")
def authorize(import_id: int, payload: AuthorizeIn, user: User = Depends(get_current_user)):
    if not payload.all_rows and not payload.include_seqs:
        raise HTTPException(status_code=400, detail="请显式指定要授权的成交（全选 / 勾选序号），不传视为放弃授权")
    try:
        return journal_mod.authorize_trades(
            _write_engine(), _uid(user), import_id,
            include_seqs=payload.include_seqs,
            exclude_seqs=payload.exclude_seqs,
            all_rows=payload.all_rows,
        )
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


@router.post("/imports/{import_id}/revoke")
def revoke_import(import_id: int, user: User = Depends(get_current_user)):
    try:
        return journal_mod.revoke_import(_write_engine(), _uid(user), import_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


# ── 事前计划 ──────────────────────────────────────────────────

class PlanIn(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=16)
    name: str = Field("", max_length=64)
    plan_kind: str = Field("buy", max_length=8)
    entry_low: float | None = None
    entry_high: float | None = None
    stop_loss: float | None = None
    target_price: float | None = None
    max_hold_days: int | None = None
    max_chase_pct: float | None = None
    position_pct: float | None = None
    valid_from: str = Field(..., min_length=8, max_length=10)
    valid_to: str = Field(..., min_length=8, max_length=10)
    note: str = Field("", max_length=2000)


@router.get("/plans")
def list_plans(user: User = Depends(get_current_user)):
    return {"plans": plans_mod.list_plans(_read_engine(), _uid(user))}


@router.post("/plans")
def create_plan(payload: PlanIn, user: User = Depends(get_current_user)):
    try:
        return plans_mod.declare_plan(_write_engine(), _uid(user), payload.model_dump())
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


@router.delete("/plans/{plan_id}")
def delete_plan(plan_id: int, user: User = Depends(get_current_user)):
    try:
        return plans_mod.cancel_plan(_write_engine(), _uid(user), plan_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


# ── 计算 / 读取 ───────────────────────────────────────────────

def _symbol_code(symbol: str) -> str:
    """'600519.SH' / 'sh600519' / '600519' → '600519'（klines 用裸码）。"""
    raw = str(symbol or "").strip().upper()
    if "." in raw:
        raw = raw.split(".", 1)[0]
    if raw[:2] in ("SH", "SZ", "BJ") and raw[2:].isdigit():
        raw = raw[2:]
    return raw


def load_daily_bars(engine: Engine, symbols: list[str], start: str, end: str) -> dict[str, list[dict[str, Any]]]:
    """从 `klines` 取日线（tq + qfq + quality_flag=1 + volume>0），按裸码分桶。

    与收盘就绪度/决策核验同一口径：只用已定型、质量合格、非零量的日线；
    缺数据就返回空桶，调用方据此把判定标 `unknown`（不拿相邻日顶替）。
    """
    codes = sorted({_symbol_code(s) for s in symbols if _symbol_code(s)})
    if not codes:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    since = f"{start} 00:00:00+08:00"
    until = f"{end} 23:59:59+08:00"
    for i in range(0, len(codes), 300):
        chunk = codes[i:i + 300]
        params: dict[str, Any] = {f"s{j}": c for j, c in enumerate(chunk)}
        params.update({"since": since, "until": until})
        placeholders = ", ".join(f":s{j}" for j in range(len(chunk)))
        sql = text(
            "SELECT symbol, ts, open, high, low, close, volume FROM klines "
            "WHERE period='1d' AND adjust='qfq' AND market='CN' AND source='tq' "
            f"AND symbol IN ({placeholders}) AND ts >= :since AND ts <= :until "
            "ORDER BY symbol, ts"
        )
        try:
            with engine.connect() as conn:
                for symbol, ts, op, hi, lo, close, volume in conn.execute(sql, params):
                    day = str(ts)[:10]
                    try:
                        bar = {
                            "date": day, "open": float(op), "high": float(hi),
                            "low": float(lo), "close": float(close), "volume": float(volume or 0),
                        }
                    except (TypeError, ValueError):
                        continue
                    if not (0 < bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]):
                        continue
                    out.setdefault(str(symbol), []).append(bar)
        except Exception as exc:  # noqa: BLE001 —— 读失败=未知，不是空数据
            logger.warning("行为实验室读日线失败: %s", type(exc).__name__)
    return out


class RunIn(BaseModel):
    import_id: int | None = Field(None, description="只算某个批次；空=全部已授权成交")
    index_code: str = Field("000001", max_length=16)


@router.post("/run")
def run_lab(payload: RunIn, user: User = Depends(get_current_user)):
    uid = _uid(user)
    engine = _write_engine()
    try:
        result = lab_mod.run(
            engine, uid,
            import_id=payload.import_id,
            bars_loader=lambda syms, s, e: load_daily_bars(engine, syms, s, e),
            index_code=payload.index_code or env_mod.DEFAULT_INDEX,
        )
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
    if not result.get("available"):
        raise HTTPException(status_code=409, detail=result.get("reason") or "没有可分析的数据")
    # 返回体去掉逐条回合明细里的重复字段，保留展示需要的部分
    return {
        "run_id": result.get("run_id"),
        "profile": result["profile"],
        "findings": result["findings"],
        "reminders": result["reminders"],
        "roundtrips": [
            {
                "symbol": r["symbol"], "buy_date": r["buy_date"], "sell_date": r["sell_date"],
                "quantity": r["quantity"], "buy_price": r["buy_price"],
                "sell_price": r["sell_price"], "net_pnl": r["net_pnl"],
                "pnl_pct": r["pnl_pct"], "hold_days": r["hold_days"],
                "environment": r["environment"],
                "chase": r["chase"], "exit": r["exit"], "defense": r["defense"],
                "plan": r["plan"], "counterfactual": r["counterfactual"],
            }
            for r in result.get("roundtrips") or []
        ],
    }


@router.get("/latest")
def latest(user: User = Depends(get_current_user)):
    try:
        return lab_mod.latest(_read_engine(), _uid(user))
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc


@router.post("/reminders/{reminder_id}/ack")
def ack_reminder(reminder_id: int, user: User = Depends(get_current_user)):
    try:
        return lab_mod.acknowledge_reminder(_write_engine(), _uid(user), reminder_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc) from exc
