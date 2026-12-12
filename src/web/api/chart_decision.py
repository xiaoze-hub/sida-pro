"""工作台按轮读取同图证据；拒绝客户端提供价位、结果或属主。"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.core import chart_decision, decision_hypothesis as journal
from src.core.permissions import PERM_VIEW_QUOTE
from src.db import session
from src.web.api import klines
from src.web.api._authz import require_perm
from src.web.api.auth import JWT_SECRET_KEY, get_current_user
from src.web.api.chan_snapshot import compute_snapshot_digest
from src.web.models import User

router = APIRouter(prefix="/chart", dependencies=[Depends(require_perm(PERM_VIEW_QUOTE))])


class Chart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    symbol: str = Field(pattern=r"^[0-9]{6}$")
    market: Literal["CN"]
    instrument: Literal["stock"]
    interval: Literal["1d"]
    days: int = Field(ge=1, le=1500)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class Selection(Chart):
    proof: str = Field(pattern=r"^[a-f0-9]{64}$")
    choice: Literal["adopt", "reject", "ignore", "unknown"]
    revision: int = Field(ge=0)


def _read(body: Chart, user: User) -> dict[str, Any]:
    if not user.id or user.role in ("guest", "service") or user.username == "demo":
        raise HTTPException(403, "需要个人账号")
    try:
        frame = klines.get_klines(symbol=body.symbol, market="CN", instrument="stock", interval="1d", days=body.days)
    except Exception:
        raise HTTPException(503, "行情暂不可用") from None
    try:
        if (frame.get("is_index") is not False
                or frame.get("symbol") != body.symbol or frame.get("market") != "CN"
                or frame.get("interval") != "1d" or frame.get("days") != body.days):
            raise ValueError
        digest = compute_snapshot_digest(symbol=body.symbol, market="CN", instrument="stock", interval="1d",
                                         bars=frame["klines"], source=frame.get("source"), today_bar=frame.get("today_bar"))
        if digest != body.digest:
            raise ValueError
        return chart_decision.review(session.get_write_engine(), key=JWT_SECRET_KEY.encode(), uid=user.id, symbol=body.symbol,
                                     digest=digest, bars=frame["klines"], source=str(frame.get("source") or "unknown"), proof=getattr(body, "proof", None),
                                     choice=getattr(body, "choice", None), revision=getattr(body, "revision", None))
    except journal.HypothesisError as exc:
        raise HTTPException(409, str(exc)) from None
    except (KeyError, ValueError, TypeError, AttributeError):
        raise HTTPException(409, "日线快照已变或来源不可核验，请刷新图表") from None
    except Exception:
        raise HTTPException(503, "证据暂不可用") from None


@router.post("/evidence")
def evidence(body: Chart, user: User = Depends(get_current_user)) -> dict[str, Any]:
    return _read(body, user)


@router.post("/choice")
def choose(body: Selection, user: User = Depends(get_current_user)) -> dict[str, Any]:
    return _read(body, user)


@router.post("/explain", dependencies=[Depends(require_perm("use_chat"))])
async def explain(body: Chart, user: User = Depends(get_current_user)) -> dict[str, Any]:
    """模型只选复核角度，句子由同图事实渲染，不信任模型生成的价格或代码。"""
    import asyncio
    import json
    from src.core import copilot_quota, llm_context, model_contract
    from src.harness.trace import finish_copilot_run, start_copilot_run
    from src.web.api.chat import _get_ai_client

    evidence = await asyncio.to_thread(_read, body, user)
    with session.WriteSessionLocal() as db:
        allowed, _, _ = copilot_quota.check(db, user.id)
        if not allowed:
            raise HTTPException(429, "本日参谋额度已用尽")
        copilot_quota.enforce_run_concurrency(db, user)
        client = _get_ai_client(db, user=user)
    trace = start_copilot_run(user_id=user.id, recipe="chart_review", question=f"{body.symbol} 日线反方核验")
    if trace is None:
        await client.client.close()
        raise HTTPException(503, "无法建立核验记录")
    tokens = llm_context.bind_chat(user_id=user.id, run_id=trace.run_id, task="chart_review", reason="user")
    error = "cancelled"
    try:
        p = evidence["prices"]
        ideas = {
            "wick": f"最高到收盘相差 {round(p['high'] - p['close'], 4)} 元。盘中越线也可能回落，不能据此确认突破。",
            "body": f"收盘与开盘之差为 {round(p['close'] - p['open'], 4)} 元。单日实体不能证明次日延续。",
            "range": f"日内高低差 {round(p['high'] - p['low'], 4)} 元。若次日收盘仍在区间内，突破假设不成立。",
        }
        key = (await asyncio.wait_for(client.chat(
            system_prompt="只选一个最值得复核的反方角度。仅返回 wick（高点回落）、body（实体延续）或 range（区间震荡）。",
            user_content=json.dumps(p), temperature=None), 30)).strip()
        if key not in ideas:
            error = "invalid"
            raise HTTPException(502, "解释不可核验，仅展示规则")
        error = ""
        return {"digest": body.digest, "owner": str(user.id), "text": ideas[key], "run_id": trace.run_id}
    except HTTPException:
        raise
    except Exception as exc:
        error = model_contract.category(exc)
        raise HTTPException(502, model_contract.message(exc)) from None
    finally:
        llm_context.unbind(tokens)
        finish_copilot_run(trace, status="error" if error else "ok", error=error or None)
        await client.client.close()
