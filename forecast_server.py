#!/usr/bin/env python3
"""A股预测引擎服务 (:8010) — 主入口

拆分后模块:
- forecast_lib/forecast_models.py    模型层(Kronos/Chronos-Bolt/XGBoost/回归)
- forecast_lib/forecast_history.py   历史存储(SQLite)
- forecast_lib/forecast_sentiment.py 情绪面(LLM+公告+板块)
- forecast_lib/forecast_utils.py     工具(任务/推荐)

启动: python3 forecast_server.py (systemd: sida-forecast)
"""
import os
import sys
import io
import json
import time
import logging
import threading
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "forecast_lib"))

import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

# 并发控制(2026-08-10 多用户): 2核跑2个推理, 超出排队
_predict_semaphore = threading.BoundedSemaphore(2)
_backtest_semaphore = threading.BoundedSemaphore(1)  # 回测更重, 单并发
# 预测窗口随上海日期变化。缓存仅在本日且未满 30 分钟时可复用。
_predict_cache: dict[str, tuple[str, float, dict]] = {}
_predict_cache_lock = threading.Lock()
_PREDICT_CACHE_TTL = 1800.0

# 模块导入
from forecast_models import (
    get_predictor, load_kline, kronos_predict,
    xgboost_predict, linreg_predict, chronos_predict, timesfm_predict,
)
from forecast_history import (
    get_stock_name, save_forecast, list_forecasts,
)
from forecast_paths import FORECAST_DB_PATH
from forecast_lib.trading_days import ESTIMATED_YEARS, InvalidTargetDate, TradingCalendarError, prediction_dates
# 模型权重: 按历史回测命中率动态调整(预测质量闭环, 见 forecast_lib/model_weights.py)
try:
    from forecast_lib.model_weights import (
        load_weights, update_weights_after_backtest, last_weights_source,
    )
except ImportError:  # forecast_lib 目录已在 sys.path 的 direct 运行方式
    from model_weights import (
        load_weights, update_weights_after_backtest, last_weights_source,
    )
from forecast_sentiment import (
    _load_llm_config,
)
from forecast_traces import (
    start_run, finalize_run, run_model_with_trace, list_runs_for_symbol, list_model_outputs, list_sentiment_evals,
    save_backtest_result,
    save_prediction_report, get_prediction_report, list_reports_for_symbol,
    list_backtests_for_symbol,
)
from forecast_reports import generate_report, generate_backtest_report, generate_wecom_report
from forecast_utils import (
    _log, _set_status, new_task, build_recommendation,
)

app = FastAPI(title="A股预测引擎", version="0.3.0")

logger = logging.getLogger(__name__)


def _get_owner_shadow_profile() -> dict | None:
    """拉当前 owner 的影子画像(经 8000 GET /api/shadow/profile, 服务 token)。

    预测引擎是独立进程(8010), 不能直查 SIDA DB(users.shadow_profile_json 在
    8000 容器内), 走 HTTP 拿落库画像。响应是统一包装 {code, success, data, message},
    data 即 {profile: {...}|None, saved: bool}。
    任何失败返回 None —— 裁判按无画像运行, 不阻断预测主流程。
    """
    try:
        from sida_client import request_json
        resp = request_json("/api/shadow/profile", timeout=10)
    except Exception as exc:
        logger.warning("获取用户画像失败(裁判按无画像运行): %s", exc)
        return None
    if not isinstance(resp, dict):
        return None
    data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
    profile = data.get("profile") if isinstance(data, dict) else None
    if isinstance(profile, dict) and profile:
        logger.info("AI 裁判注入用户画像: %s", str(profile.get("shadow_id", "?"))[:24])
        return profile
    return None


@app.get("/health")
def health():
    """引擎健康探针。

    ⚠️ **绝不 500**: Kronos 是 5 票模型之一且可缺(源码 `~/Kronos` 未装/加载失败时,
    `/predict` 用其余模型加权), 探针必须如实标注 `kronos_ready=false` + 原因, 而不是把
    "可选模型没装好" 升级成 "引擎挂了"(旧实现 `get_predictor() is not None` 会让
    ModuleNotFoundError 直接 500 → 主服务 `_forecast_engine_probe` 误判 down)。
    """
    kronos_ready = False
    kronos_error = None
    try:
        kronos_ready = get_predictor() is not None
    except HTTPException as e:
        # 模型正在加载中(get_predictor 抛 503)也算"未就绪", 不是引擎故障
        kronos_error = str(getattr(e, "detail", e))[:120]
    except Exception as e:  # noqa: BLE001 - 探针绝不 500
        kronos_error = f"{type(e).__name__}: {e}"[:120]
    body = {
        "status": "ok",
        "kronos_ready": kronos_ready,
        "time": datetime.now().isoformat(),
    }
    if kronos_error:
        body["kronos_error"] = kronos_error
    return body


def _today_cn() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _predict_with_guard(symbol: str, days: int, task_id: str, target_date: str, force: bool):
    """缓存/节流/限流守卫 + 预测主体(GET 与 POST /predict 共用)。"""
    if not symbol.isdigit() or len(symbol) != 6:
        raise HTTPException(400, "symbol 需为 6 位 A 股代码")

    # 结果缓存: 相同 symbol+days 近期结果直接返回(团队 4-5 人看同一批票)
    cache_key = f"{symbol}:{days}:{target_date}"
    with _predict_cache_lock:
        now = time.monotonic()
        today = _today_cn()
        expired = [key for key, (day, deadline, _) in _predict_cache.items()
                   if day != today or deadline <= now]
        for key in expired:
            del _predict_cache[key]
        if not force and cache_key in _predict_cache:
            return _predict_cache[cache_key][2]

    # 预测节流(2026-08-13): 同 symbol 且 target_date 未过期(>=今天)不重复预测
    if not force:
        active = _find_active_prediction(symbol)
        if active is not None:
            raise HTTPException(
                409,
                f"该股票已有未到期预测(target_date={active.get('target_date', '?')}, "
                f"方向={active.get('final_direction') or '?'}, "
                f"创建于 {active.get('created_at', '?')}); "
                f"如需强制重新预测请在请求加 force=true",
            )

    # 信号量限流: 最多 2 个并发推理(2核 CPU), 超出排队等待
    with _predict_semaphore:
        started_on = _today_cn()
        result = _do_predict(symbol, days, task_id, target_date)
        with _predict_cache_lock:
            if started_on == _today_cn():
                _predict_cache[cache_key] = (started_on, time.monotonic() + _PREDICT_CACHE_TTL, result)
        return result


@app.get("/predict")
def predict(symbol: str, days: int = 5, task_id: str = "", target_date: str = "", force: bool = False):
    """多模型预测: Kronos + Chronos-Bolt + XGBoost + 线性回归 加权投票。

    target_date 可选: 预测到该日期为止(自动换算交易日数)。task_id 可选(进度日志)。
    force=True 可跳过"同 symbol 未到期不重复预测"节流, 强制重新预测。

    并发控制(2026-08-10 多用户): 信号量限流(2核跑2个推理, 超出排队)
    + 结果缓存(symbol+基准日, 团队重复查询零重算)。
    + 预测节流(2026-08-13): 同 symbol 已有未到期预测(target_date >= 今天)时
      拒绝重复预测(夜间连发 bug 根因: 002361 一晚 6 连发 22:49→00:30)。
    """
    return _predict_with_guard(symbol, days, task_id, target_date, force)


@app.post("/predict")
def predict_post(body: dict):
    """D5(2026-09-09) 编排入口: 8000 经 POST body 推送预测参数与情绪 LLM 配置,
    8010 不再自行回调 8000 取配置(GET /predict 保留给 systemd/手动调用,
    其 LLM 配置走本地 ~/.sida_forecast.env 兜底)。

    body: {symbol, days, task_id, target_date, force, llm_config:{base_url,model,api_key}}
    """
    symbol = str(body.get("symbol") or "")
    try:
        days = int(body.get("days", 5))
    except (TypeError, ValueError):
        raise HTTPException(400, "days 需为整数")
    from forecast_sentiment import set_runtime_llm_config
    set_runtime_llm_config(body.get("llm_config"))
    return _predict_with_guard(
        symbol, days,
        str(body.get("task_id") or ""),
        str(body.get("target_date") or ""),
        bool(body.get("force") or False),
    )


def _find_active_prediction(symbol: str) -> dict | None:
    """查 prediction_runs 里同 symbol 未到期(target_date >= 今天)的最新预测。

    返回最新一条(含 target_date/final_direction/created_at), 无则 None。
    target_date 为空的未完成 run 不算有效预测, 不参与节流。
    """
    import sqlite3 as _sq
    today = _today_cn()
    try:
        _c = _sq.connect(FORECAST_DB_PATH, timeout=5)
        _c.row_factory = _sq.Row
        row = _c.execute(
            "SELECT id, symbol, target_date, final_direction, created_at "
            "FROM prediction_runs "
            "WHERE symbol = ? AND target_date != '' AND target_date >= ? "
            "ORDER BY id DESC LIMIT 1",
            (symbol, today),
        ).fetchone()
        _c.close()
        return dict(row) if row else None
    except Exception:
        return None


def _do_predict(symbol: str, days: int = 5, task_id: str = "", target_date: str = ""):
    """(内部) 实际预测主体, 由 predict 限流后调用。"""

    tid = task_id or new_task()
    if tid not in _tasks_placeholder():
        from forecast_utils import _tasks
        with _tasks_lock_placeholder():
            _tasks[tid] = {"status": "pending", "logs": [], "result": None}
    _set_status(tid, "running")
    t0 = time.monotonic()
    try:
        _log(tid, f"开始预测 {symbol}")
        df = load_kline(symbol, days=250)
        _log(tid, f"数据加载完成: {len(df)} 根K线 (baostock 不复权)")
        stock_name = get_stock_name(symbol)
        if stock_name:
            _log(tid, f"股票: {symbol} {stock_name}")
    except HTTPException as e:
        _set_status(tid, "error")
        _log(tid, f"数据加载失败: {e.detail}")
        raise
    except Exception as e:
        _set_status(tid, "error")
        _log(tid, f"数据加载失败: {e}")
        raise HTTPException(502, f"数据获取失败: {e}")

    last_close = float(df["close"].iloc[-1])
    last_date = str(df["timestamp"].iloc[-1].date())

    # 在推理和写入 run 之前确定完整窗口，模型、报告、落库复用同一组交易日。
    try:
        dates = prediction_dates(df["timestamp"].iloc[-1].date(), days, target_date)
    except (TradingCalendarError, ValueError) as exc:
        _set_status(tid, "error")
        _log(tid, f"预测日期不可用：{exc}")
        if isinstance(exc, InvalidTargetDate):
            raise HTTPException(400, str(exc), headers={"X-Forecast-Error": "invalid_target_date"}) from exc
        raise HTTPException(503 if isinstance(exc, TradingCalendarError) else 400, str(exc)) from exc
    days = len(dates)
    pred_dates = [d.isoformat() for d in dates]
    target_date_str = pred_dates[-1]
    calendar_estimated = any(d.year in ESTIMATED_YEARS for d in dates)
    _log(tid, f"预测未来 {days} 个交易日，至 {target_date_str}"
              + ("（含预估交易日历，待交易所公告确认）" if calendar_estimated else ""))

    # 开预测 run (拉链串联后续每步记录; target_date_str 算出来时 finalize_run 再填补)
    run_id = start_run(
        symbol, stock_name, last_close, last_date, "", days, task_id=tid
    ) or 0

    # 模型权重: 按历史回测命中率动态调整(预测质量闭环); 无历史数据时回退默认
    #   XGBoost 0.4 / Kronos 0.25 / Chronos-Bolt 0.25 / 线性回归 0.1
    weights = load_weights()
    w_source = last_weights_source()
    _log(tid, f"模型权重来源: {w_source} → {weights}")

    # Kronos MC
    _log(tid, "Kronos 模型推理中(MC 30 采样,约 20-30s)...")
    kronos = run_model_with_trace(run_id, "kronos", kronos_predict, df, pred_len=days, weight=weights["kronos"], last_close=last_close) if run_id else kronos_predict(df, pred_len=days)
    _log(tid, "Kronos 完成")

    # XGBoost
    _log(tid, "XGBoost 训练预测中...")
    xgb_preds = run_model_with_trace(run_id, "xgboost", xgboost_predict, df, pred_len=days, weight=weights["xgboost"], last_close=last_close) if run_id else xgboost_predict(df, pred_len=days)
    _log(tid, "XGBoost 完成")

    # 线性回归
    _log(tid, "线性回归趋势外推中...")
    reg_preds = run_model_with_trace(run_id, "linear_reg", linreg_predict, df, pred_len=days, weight=weights["linreg"], last_close=last_close) if run_id else linreg_predict(df, pred_len=days)
    _log(tid, "线性回归完成")

    # Chronos-Bolt(第4模型,时序基础模型,替代 Lag-Llama)
    _log(tid, "Chronos-Bolt 推理中(首次加载约10-30s)...")
    chronos = run_model_with_trace(run_id, "chronos", chronos_predict, df, pred_len=days, weight=weights["chronos"], last_close=last_close) if run_id else chronos_predict(df, pred_len=days)
    if chronos:
        _log(tid, "Chronos-Bolt 完成")
    else:
        _log(tid, "Chronos-Bolt 不可用(跳过,用其余模型加权投票)")

    # TimesFM (Google, 最轻量, 2026-08-25 接入替代 Lag-Llama)
    _log(tid, "TimesFM 推理中(Google,首次加载约5-10s)...")
    try:
        timesfm = run_model_with_trace(run_id, "timesfm", timesfm_predict, df, pred_len=days, weight=weights["timesfm"], last_close=last_close) if run_id else timesfm_predict(df, pred_len=days)
    except Exception as e:
        _log(tid, f"TimesFM 异常跳过: {e}")
        timesfm = None
    if timesfm:
        _log(tid, "TimesFM 完成")
    else:
        _log(tid, "TimesFM 不可用(跳过,未安装或推理失败)")

    # 消息情绪面(2026-08-13 用户决策: 独立 LLM 情绪打分停用, 由 AI 裁判接管消息面/情绪判断)
    # fetch_sentiment / llm_sentiment_score 保留在 forecast_sentiment 模块(不删, 供参考/降级),
    # 但主流程不再调用 —— adjustment_pct 恒为 0, 不再参与 final 修正。
    # 若未来要恢复: 取消注释下行, 并把 sentiment["adjustment_pct"] 加回 final。
    # sentiment = fetch_sentiment(symbol, _run_id=run_id)
    sentiment = {
        "events": [],
        "market_sentiment": None,
        "adjustment_pct": 0.0,
        "notes": [],
    }
    adjust_pct = 0.0
    _log(tid, "情绪打分已停用(2026-08-13 用户决策: AI 裁判接管消息面/情绪判断), adjustment_pct=0")

    # 主力资金面(东财口径, 经 SIDA 8000 tdx 接口)
    _log(tid, "拉取主力资金流(sida-tdx)...")
    try:
        from sida_bridge import fetch_capital_flow
        capital_flow = fetch_capital_flow(symbol, days=5)
        if capital_flow:
            _log(tid, f"资金面: {[r['date']+':'+str(round(r['main_net']/1e8,2))+'亿' for r in capital_flow]}")
        else:
            _log(tid, "资金面: 拉取失败, 跳过")
            capital_flow = []
    except Exception as e:
        _log(tid, f"资金面拉取异常: {e}")
        capital_flow = []

    # 龙虎榜(游资信号, 经 marketdata ftshare vendor, 海外可达)
    dragon_tiger = []
    try:
        from marketdata_bridge import get_dragon_tiger
        # 先取全市场龙虎榜(最近交易日), 再判断标的是否上榜
        all_dt = get_dragon_tiger()
        if all_dt:
            sym_norm = symbol.replace(".SZ", "").replace(".SH", "")
            hit = [r for r in all_dt if r.get("symbol", "").replace(".SZ", "").replace(".SH", "") == sym_norm]
            if hit:
                dragon_tiger = hit
                _log(tid, f"龙虎榜命中: {symbol} 上榜, 净买入 {hit[0].get('net_buy', 0)/1e4:.0f}万")
            else:
                total_net = sum((r.get("net_buy") or 0) for r in all_dt)
                dragon_tiger = [{"on_list": False, "market_count": len(all_dt),
                                  "market_net_buy": total_net}]
                _log(tid, f"龙虎榜: 该标的未上榜, 全市场 {len(all_dt)} 只")
    except Exception as e:
        _log(tid, f"龙虎榜拉取异常: {e}")
        dragon_tiger = []


    # sanity clip: 单模型预测偏离基准 >±25% 视为异常, 截断(防模型外推爆炸污染)。
    # 之前 ±40% 形同虚设(linreg 外推 +39.7% 刚好卡在阈值内, 污染投票)。
    def _clip_arr(arr, base, lo=0.75, hi=1.25):
        a = np.array(arr, dtype=float)
        return np.clip(a, base * lo, base * hi)

    # 加权投票: 权重按历史回测命中率动态调整(上面已加载, 预测质量闭环)
    MODEL_WEIGHTS = weights

    votes = []  # [(model_name, np.array 长度=days)]
    # Kronos 仅返回前 2 天(pred_len>2 时被模型截断), 用其均值回填后续天, 保证维度对齐
    if kronos:
        k_med = _clip_arr(kronos["median"], last_close)
        if len(k_med) < days:
            fill = k_med.mean() if len(k_med) else last_close
            k_med = np.concatenate([k_med, np.full(days - len(k_med), fill)])
        votes.append(("kronos", k_med))
    # Chronos-Bolt 9 分位输出, 取中位数路径参与投票
    if chronos:
        c_med = _clip_arr(chronos["median"], last_close)
        if len(c_med) < days:
            fill = c_med.mean() if len(c_med) else last_close
            c_med = np.concatenate([c_med, np.full(days - len(c_med), fill)])
        votes.append(("chronos", c_med))
    # TimesFM 单变量预测 (Google, 最轻量)
    if 'timesfm' in locals() and timesfm:
        t_med = _clip_arr(timesfm["median"], last_close)
        if len(t_med) < days:
            fill = t_med.mean() if len(t_med) else last_close
            t_med = np.concatenate([t_med, np.full(days - len(t_med), fill)])
        votes.append(("timesfm", t_med))
    if xgb_preds:
        votes.append(("xgboost", _clip_arr(xgb_preds, last_close)))
    if reg_preds:
        votes.append(("linreg", _clip_arr(reg_preds, last_close)))
    if not votes:
        _set_status(tid, "error")
        _log(tid, "所有模型预测失败")
        raise HTTPException(502, "所有模型预测失败")

    # 加权平均: 某模型不可用时其余权重按比例归一化(不重算总权重, 直接除可用权重和)
    w_sum = sum(MODEL_WEIGHTS[n] for n, _ in votes)
    if w_sum <= 0:
        w_sum = 1.0
    final = np.zeros(days, dtype=float)
    for n, arr in votes:
        final += np.asarray(arr, dtype=float) * (MODEL_WEIGHTS[n] / w_sum)
    _log(tid, f"加权投票(权重来源:{w_source}): {[(n, round(MODEL_WEIGHTS[n]/w_sum, 2)) for n, _ in votes]}")

    # 情绪修正已停用(2026-08-13 用户决策: AI 裁判接管消息面/情绪判断):
    # adjustment_pct 恒为 0, final 不再乘 (1 + adjustment_pct/100)。
    # 原代码: final = final * (1 + adjust_pct / 100)

    # 单日涨跌停约束(2026-08-13 修复): A股主板单日 ±10%, 预测序列必须物理可行。
    # 之前模型外推(如 linreg +39.7%)导致 T+1 跳变 +13%, 违反涨跌停规则。
    # 做法: 计算序列最大单日步长, 若 >10% 整体压缩(等比缩放), 保证每一步 ≤10%。
    _DAY_LIMIT = 0.10  # 主板涨跌停 ±10%
    changes = np.abs(np.diff(np.concatenate([[last_close], final]))) / last_close
    max_step = float(changes.max()) if len(changes) else 0.0
    if max_step > _DAY_LIMIT:
        # 等比压缩: 把最大单日步长压到 10%, 其余步长同步缩放, 方向保持不变
        scale = _DAY_LIMIT / max_step
        final = last_close + (final - last_close) * scale
        _log(
            tid,
            f"涨跌停约束: 原最大单日步长 {max_step*100:.1f}% > 10%, "
            f"压缩至 {_DAY_LIMIT*100:.0f}% (scale={scale:.2f}), 方向不变",
        )
    else:
        _log(tid, f"涨跌停检查: 最大单日步长 {max_step*100:.1f}% ≤ 10%, 通过")

    # (2026-08-13 用户决策: 不做首日温和化 —— 活跃票涨停是常态,
    #  神剑股份近一年涨停25次, T+1 接近涨停完全合理, 只要不超 ±10% 物理上限即可)

    direction = "up" if final[-1] > last_close else "down" if final[-1] < last_close else "flat"

    # --- AI 裁判层(2026-08-12, B方案): 预测交给 SIDA 对话助手(8000)评估, 可改最终方向 ---
    # 裁判用对话助手的工具(主力意图/资金流/技术面/K线形态)核实盘面后给 verdict;
    # verdict=adjust 且给出方向时强势覆盖 direction; 任何异常按 abstain 处理
    # (维持模型方向, 绝不伪造成"裁判确认过", 2026-09-08 风险方案 0.0), 不阻断主流程。
    # 用户影子画像(B方案, 2026-08-13): 经 8000 GET /api/shadow/profile 拉 owner 画像,
    # 注入裁判 prompt 只影响建议贴合度(短线/潜伏等表达), 不改 verdict/direction。
    try:
        from ai_referee import evaluate_prediction, resolve_referee_model_cfg
        user_profile = _get_owner_shadow_profile()  # 失败返回 None, 裁判照常跑
        # 统一 LLM 配置中心(2026-08-13): referee 场景绑定 > 旧 forecast_llm_*。
        # 0.0: 配置均不可得时 resolve 抛 RefereeConfigUnavailable → 按 abstain 处理,
        # 绝不回落硬编码 agnes。场景绑定解析出 ai_model_id 时,
        # 建会话时传给对话助手(chat.py 优先用它)。
        referee_model_cfg = resolve_referee_model_cfg()
        if referee_model_cfg.get("ai_model_id"):
            _log(tid, f"AI 裁判模型: referee 场景绑定 ai_model_id={referee_model_cfg['ai_model_id']} ({referee_model_cfg.get('model', '')})")
        ai_verdict = evaluate_prediction(
            symbol, stock_name, last_close,
            {
                "kronos": kronos,
                "chronos": chronos,
                "timesfm": timesfm if 'timesfm' in locals() else None,
                "xgboost": xgb_preds,
                "linreg": reg_preds,
            },
            direction,
            round((float(final[-1]) / last_close - 1) * 100, 2),
            user_profile=user_profile,
            model_cfg=referee_model_cfg,
        )
    except Exception as e:
        # 0.0 fail-open→abstain: 裁判不可用绝不伪造成"裁判确认过"(confirm),
        # 维持模型方向并显式标注 abstain。
        _log(tid, f"AI 裁判不可用(按 abstain 处理, 维持模型方向): {e}")
        ai_verdict = {"verdict": "abstain", "direction": None, "reason": f"裁判不可用: {e}"}

    if ai_verdict.get("verdict") == "adjust" and ai_verdict.get("direction") in ("up", "down"):
        old_dir = direction
        direction = ai_verdict["direction"]
        _log(
            tid,
            f"AI 裁判(B方案): 调整方向 {old_dir} → {direction}, "
            f"理由: {str(ai_verdict.get('reason', ''))[:120]}",
        )
    else:
        _log(
            tid,
            f"AI 裁判: {ai_verdict.get('verdict', 'confirm')}(方向维持 {direction}), "
            f"理由: {str(ai_verdict.get('reason', ''))[:120]}",
        )

    # 生成操作建议
    from forecast_utils import calc_capital_score
    capital_score = calc_capital_score(capital_flow, last_close)
    rec = build_recommendation(
        symbol, last_close, final, direction,
        round((float(final[-1]) / last_close - 1) * 100, 2),
        kronos, chronos, sentiment,
        capital_score=capital_score,
    )

    result = {
        "symbol": symbol,
        "stock_name": stock_name,
        "last_close": last_close,
        "last_date": last_date,
        "target_date": target_date_str,
        "pred_dates": pred_dates,
        "calendar_estimated": calendar_estimated,
        "pred_days": days,
        "prediction": [round(float(x), 2) for x in final],
        "direction": direction,
        "expected_pct": round((float(final[-1]) / last_close - 1) * 100, 2),
        "recommendation": rec,
        "models": {
            "kronos": kronos,
            "chronos": chronos,
            "timesfm": timesfm if 'timesfm' in locals() else None,
            "xgboost": xgb_preds,
            "linreg": reg_preds,
        },
        "sentiment": {
            "events": sentiment["events"][:8],
            "market_sentiment": sentiment["market_sentiment"],
            "adjustment_pct": adjust_pct,
            "notes": sentiment["notes"],
        },
        "capital_flow": capital_flow,
        "ai_referee": {
            "verdict": ai_verdict.get("verdict", "confirm"),
            "direction": ai_verdict.get("direction"),
            "reason": ai_verdict.get("reason", ""),
            "elapsed_ms": ai_verdict.get("elapsed_ms"),
        },
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    # 保存历史(供回查列表)
    rec["sentiment_adj"] = adjust_pct
    rec["sentiment_notes"] = json.dumps(sentiment.get("notes", []), ensure_ascii=False)
    rec["capital_flow"] = capital_flow
    rec["dragon_tiger"] = dragon_tiger
    rec["symbol"] = symbol
    rec["stock_name"] = stock_name
    rec["last_close"] = last_close
    rec["last_date"] = last_date
    rec["target_date"] = target_date_str
    rec["pred_days"] = days
    rec["direction"] = direction
    rec["expected_pct"] = result["expected_pct"]
    rec["prediction"] = result["prediction"]
    rec["models"] = result["models"]
    save_forecast(rec)

    # ⑥ 7-finalize: 落最终态到 prediction_runs, 包含 target_date + 4 模型贡献汇总
    if run_id:
        # 测算每个模型的末个预测点, 作为该模型贡献度
        from forecast_models import json as _j  # noqa  单纯 import 校验
        models_summary = {}
        for _name, _pred in [
            ("kronos", kronos), ("xgboost", xgb_preds),
            ("linear_reg", reg_preds), ("chronos", chronos),
        ]:
            try:
                if _pred is None:
                    continue
                if isinstance(_pred, list) and _pred:
                    last = _pred[-1]
                    if isinstance(last, dict):
                        for k in ("close", "mean"):
                            if k in last and last[k] is not None:
                                models_summary[_name] = float(last[k])
                                break
                    elif isinstance(last, (int, float)):
                        models_summary[_name] = float(last)
            except Exception:
                pass
        rec_summary = rec.get("recommendation") or {}
        tprice = float(rec_summary.get("target_price") or 0) or None
        sloss = float(rec_summary.get("stop_loss") or 0) or None
        finalize_run(
            run_id,
            final_direction=direction,
            final_expected_pct=result["expected_pct"],
            final_target_price=tprice,
            final_stop_loss=sloss,
            models_summary=models_summary,
            sentiment_adj_total=adjust_pct,
            capital_score=capital_score,
        )
        # 顺手把 target_date 也补上 (start_run 时还未知)
        import sqlite3 as _sq
        try:
            _c = _sq.connect(FORECAST_DB_PATH)
            _c.execute(
                "UPDATE prediction_runs SET target_date=? WHERE id=? AND target_date=?",
                (target_date_str, run_id, ""),
            )
            _c.commit()
            _c.close()
        except Exception:
            pass

    _log(tid, f"预测完成: {last_close} → {result['prediction'][-1]} ({result['expected_pct']:+.1f}%), 耗时 {result['elapsed_ms']}ms")
    _set_status(tid, "done")
    from forecast_utils import _tasks
    with _tasks_lock_placeholder():
        _tasks[tid]["result"] = result
    return result


def _tasks_placeholder():
    from forecast_utils import _tasks
    return _tasks


def _tasks_lock_placeholder():
    from forecast_utils import _tasks_lock
    return _tasks_lock


@app.get("/predict/status")
def predict_status(task_id: str):
    """查询任务进度与日志。"""
    from forecast_utils import _tasks
    with _tasks_lock_placeholder():
        t = _tasks.get(task_id)
        if not t:
            return {"status": "not_found", "logs": []}
        return {
            "status": t["status"],
            "logs": t["logs"],
            "result": t["result"],
        }


@app.get("/backtest")
def backtest(symbol: str, force_legacy: bool = False):
    """回测(重计算, 限 1 并发防 CPU 打满)。"""
    with _backtest_semaphore:
        return _do_backtest(symbol, force_legacy)


def _do_backtest(symbol: str, force_legacy: bool = False):
    """回测: 用历史预测推算模型 + LLM 修正的准确率, 并与实际行情对照。

    数据源: prediction_runs 表里该 symbol 的所有历史 run + K 线实际数据。
    算指标: 4 个模型各自命中率 / LLM 修正胜率 / 加权汇总命中率。
    退路: 若历史 run < 3 个 或 force_legacy=True, 跑旧 LinearRegression 滚动回测。
    """
    if not symbol.isdigit() or len(symbol) != 6:
        raise HTTPException(400, "symbol 需为 6 位 A 股代码")

    # 1. 先尝试历史 run 回测
    if not force_legacy:
        runs = list_runs_for_symbol(symbol, limit=50)
        # 过滤有完整最终结论的 run
        valid_runs = [r for r in runs if r.get("final_direction") and r.get("last_close") and r.get("target_date")]

        if len(valid_runs) >= 3:
            try:
                df = load_kline(symbol, days=400)
            except Exception as e:
                raise HTTPException(502, f"数据获取失败: {e}")

            # 建 date -> close 索引
            price_idx = {str(df["timestamp"].iloc[i].date()): float(df["close"].iloc[i])
                         for i in range(len(df))}

            # 算每个 run 的最终结果 (拿每个模型的实际 hit)
            samples = []
            model_hits = {}  # model_name -> [hit bool*]
            llm_correct = []
            llm_wrong = []

            for r in valid_runs:
                target_date = r["target_date"]
                if not target_date or target_date not in price_idx:
                    continue
                actual_close = price_idx[target_date]
                base_close = float(r["last_close"])
                actual_dir = "up" if actual_close > base_close else "down" if actual_close < base_close else "flat"
                actual_pct = round((actual_close / base_close - 1) * 100, 2)

                # 4 模型逐个判 hit
                mos = list_model_outputs(r["id"])
                run_models_hit = {}
                for m in mos:
                    if not m.get("model_pred_close") or not m.get("model_pred_direction"):
                        continue
                    pred_close = float(m["model_pred_close"])
                    pred_dir = m["model_pred_direction"]
                    pred_pct = (pred_close / base_close - 1) * 100
                    # hit 定义: 实际方向与预测方向一致
                    hit = (pred_dir == actual_dir) and actual_dir != "flat"
                    run_models_hit[m["model_name"]] = {
                        "pred_close": round(pred_close, 2),
                        "pred_pct": round(pred_pct, 2),
                        "pred_dir": pred_dir,
                        "hit": hit,
                    }
                    model_hits.setdefault(m["model_name"], []).append(hit)

                # LLM 修正胜率: 4 模型投票 vs 加上 LLM 修正后 vs 实际
                evals = list_sentiment_evals(r["id"])
                llm_adj = sum(float(e["adjustment_pct"]) for e in evals)
                base_dir = r["final_direction"]
                # 假设 LLM 修正 0 是 (4 模型投票方向), 修正后是 base_dir
                # 这里只统计: LLM 正向修正 vs 实际; LLM 负向修正 vs 实际
                if llm_adj != 0 and base_dir != actual_dir:
                    # LLM 修正后判错
                    if llm_adj > 0:
                        llm_wrong.append(abs(actual_pct))
                    else:
                        llm_wrong.append(abs(actual_pct))
                samples.append({
                    "run_id": r["id"],
                    "target_date": target_date,
                    "pred_close": actual_close,  # 实际成交价
                    "actual_close": actual_close,
                    "actual_pct": actual_pct,
                    "actual_dir": actual_dir,
                    "final_pred_dir": base_dir,
                    "final_pred_pct": float(r["final_expected_pct"] or 0),
                    "models": run_models_hit,
                    "llm_adj": llm_adj,
                })

            # 聚合
            model_summary = {}
            for name, hits in model_hits.items():
                if not hits:
                    continue
                wins = sum(1 for h in hits if h)
                model_summary[name] = {
                    "samples": len(hits),
                    "hits": wins,
                    "accuracy_pct": round(wins / len(hits) * 100, 1),
                }

            total = len(model_summary.get("kronos", {}).get("hits", 0) and [True]) or 0
            # 聚合整体命中率 (用 4 模型任一命中 OR 加权平均)
            if "kronos" in model_summary:
                total = model_summary["kronos"]["samples"]
                hits = sum(1 for s in samples if any(m.get("hit") for m in s.get("models", {}).values()))

            accuracy = round(hits / total * 100, 1) if total else 0
            llm_win_pct = None
            if llm_correct or llm_wrong:
                llm_win_pct = round(len(llm_correct) / (len(llm_correct) + len(llm_wrong)) * 100, 1)

            # 保存到 backtest_results 表
            save_backtest_result(
                symbol=symbol, window_days=400, horizon_days=5,
                models_tested=len(model_summary),
                direction_accuracy_pct=accuracy,
                llm_adjustment_win_pct=llm_win_pct,
                model_hits=model_summary,
                samples=samples[-10:],
                source="runs",
            )

            # 预测质量闭环: 回测命中率 → 动态权重(写回, 供下次 predict 使用)
            try:
                update_weights_after_backtest(model_summary)
            except Exception as e:  # 权重更新失败不影响回测主流程
                print(f"[forecast] 权重更新失败(不影响回测): {e}", file=sys.stderr)

            return {
                "symbol": symbol,
                "source": "historical_runs",
                "runs_used": len(samples),
                "models": model_summary,
                "direction_hits": hits,
                "direction_accuracy_pct": accuracy,
                "llm_adjustment_win_pct": llm_win_pct,
                "recent_samples": samples[-10:],
            }

    # 2. 退路: 旧 LinearRegression 滚动回测
    try:
        df = load_kline(symbol, days=400)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"数据获取失败: {e}")

    window, horizon = 120, 5
    hits, total = 0, 0
    samples = []
    closes = df["close"].values

    for start in range(window, len(closes) - horizon, 5):
        hist = df.iloc[start - window:start]
        actual_future = closes[start:start + horizon]
        if len(actual_future) < horizon:
            continue
        try:
            from sklearn.linear_model import LinearRegression
            X = np.arange(len(hist)).reshape(-1, 1)
            m = LinearRegression().fit(X, hist["close"].values)
            pred = m.predict([[len(hist) + horizon - 1]])[0]
            actual = actual_future[-1]
            pred_dir = 1 if pred > hist["close"].iloc[-1] else -1
            act_dir = 1 if actual > hist["close"].iloc[-1] else -1
            total += 1
            if pred_dir == act_dir:
                hits += 1
            samples.append({
                "date": str(df["timestamp"].iloc[start - 1].date()),
                "pred_close": round(float(pred), 2),
                "actual_close": round(float(actual), 2),
                "hit": pred_dir == act_dir,
            })
        except Exception:
            continue

    accuracy = round(hits / total * 100, 1) if total else 0
    save_backtest_result(
        symbol=symbol, window_days=window, horizon_days=horizon,
        models_tested=1, direction_accuracy_pct=accuracy,
        llm_adjustment_win_pct=None,
        model_hits={"linear_reg": {"samples": total, "hits": hits, "accuracy_pct": accuracy}},
        samples=samples[-10:], source="legacy",
    )
    return {
        "symbol": symbol,
        "source": "legacy",
        "windows_tested": total,
        "direction_hits": hits,
        "direction_accuracy_pct": accuracy,
        "recent_samples": samples[-10:],
    }


@app.get("/forecast/history")
def history(symbol: str = "", limit: int = 50):
    """历史预测列表(供回查)。"""
    return {"items": list_forecasts(limit=min(limit, 200), symbol=symbol)}


@app.get("/forecast/weights")
def forecast_weights():
    """当前 4 模型投票权重(按历史回测命中率动态调整)。

    供 SIDA 前端预测页展示权重透明度; 同时返回权重来源与
    各模型样本/命中统计, 便于用户判断"该不该信"。
    """
    try:
        from forecast_lib.model_weights import load_weights, last_weights_source
    except ImportError:
        from model_weights import load_weights, last_weights_source
    weights = load_weights()
    stats = {}
    try:
        from forecast_lib.model_weights import _load_pooled_model_stats
    except ImportError:
        from model_weights import _load_pooled_model_stats
    stats = _load_pooled_model_stats()
    return {
        "weights": weights,
        "source": last_weights_source(),
        "model_stats": stats,
        "updated_at": None,  # 由 DB 聚合实时计算, 无固定时间戳
    }


@app.get("/referee/stats")
def referee_stats(symbol: str = ""):
    """AI 裁判介入前后命中率对比(供前端「裁判战绩」卡片消费)。

    口径与实现见 forecast_lib.ai_referee.referee_impact_stats(裁判结论落库在
    prediction_referee_evals, 介入前方向用模型预测价中位数重算, 不用已被裁判
    改过的 final_direction)。

    **永不 500**: 无记录/统计异常一律返回显式 no-data(message 说明原因),
    统计是增量信息, 不能拖垮前端。前端据此如实标注「样本不足/无记录」,
    绝不伪造命中率。
    """
    try:
        try:
            from forecast_lib.ai_referee import referee_impact_stats
        except ImportError:
            from ai_referee import referee_impact_stats
        return referee_impact_stats(symbol)
    except Exception as e:  # noqa: BLE001 - 统计失败绝不 500
        logger.warning("裁判战绩统计失败 symbol=%s: %s", symbol, e)
        return {
            "total": 0,
            "symbol": symbol or "all",
            "message": f"裁判战绩统计不可用: {e}",
        }


@app.get("/forecast/models")
def forecast_models():
    """预测引擎模型清单(设置页展示)。"""
    cfg = _load_llm_config()
    kronos_root = os.path.expanduser("~/Kronos")
    env_path = os.path.expanduser("~/.sida_forecast.env")

    return {
        "models": [
            {"name": "Kronos", "module": "预测主模型", "model_id": "NeoQuasar/Kronos-small",
             "location": kronos_root, "configurable": "本地源码路径(~/Kronos)"},
            {"name": "Chronos-Bolt", "module": "投票模型(时序基础模型)", "model_id": "amazon/chronos-bolt-small",
             "location": "pip 包 chronos-forecasting", "configurable": "HuggingFace 模型(首次自动下载)"},
            {"name": "XGBoost", "module": "投票模型", "model_id": "XGBRegressor(n_estimators=100, depth=3)",
             "location": "pip 包", "configurable": "参数在代码内"},
            {"name": "LLM情绪打分", "module": "公告/新闻语义判断", "model_id": cfg.get("model", "agnes-2.5-flash"),
             "location": cfg.get("base_url", ""), "configurable": "SIDA 设置→预测引擎 LLM（Compose 自动生效）",
             "api_key_set": bool(cfg.get("api_key"))},
            {"name": "SIDA AI", "module": "AI对话/Agent 分析", "model_id": "AIModel 表默认",
             "location": "SIDA 设置→AI 服务商", "configurable": "SIDA 设置页(已有)"},
            {"name": "AI裁判", "module": "预测结果裁判层(可改方向,B方案)", "model_id": "SIDA 对话助手(8000)",
             "location": "forecast_lib/ai_referee.py", "configurable": "自动调用对话助手工具核实盘面"},
        ],
        "config_file": env_path,
        "config_file_exists": os.path.exists(env_path),
        "note": "修改 LLM 情绪打分模型：SIDA 设置→预测引擎 LLM，Compose 部署下保存后自动生效",
    }


@app.get("/stocks/search")
def stocks_search(q: str = "", limit: int = 10):
    """股票名称/代码搜索(baostock 全市场,主板过滤)。"""
    if not q.strip():
        return {"items": []}
    try:
        import baostock as bs
        lg = bs.login()
        if lg.error_code != "0":
            return {"items": []}
        results = []
        q_lower = q.strip().lower()
        # 当天数据可能未更新(盘中/未收盘时 query_all_stock 返回空),
        # 回退最近 8 天找最近一个有完整列表的交易日。
        for back in range(8):
            day = (datetime.now() - timedelta(days=back)).strftime("%Y-%m-%d")
            rs = bs.query_all_stock(day=day)
            got = 0
            while rs.error_code == "0" and rs.next():
                row = rs.get_row_data()
                if len(row) < 3:
                    continue
                code_full, status, name = row[0], row[1], row[2]
                if status != "1":
                    continue
                got += 1
                code6 = code_full.split(".")[-1]
                # 沪深主板: 沪 600/601/603/605, 深 000/001/002/003
                # (001 段=深市主板新代码段, 如豫能控股 001896; 003 段同为深主板)
                if not code6.startswith(("600", "601", "603", "605", "000", "001", "002", "003")):
                    continue
                if q_lower in name.lower() or q_lower in code6 or q_lower in code_full:
                    results.append({"symbol": code6, "name": name, "market": "sh" if code_full.startswith("sh") else "sz"})
                    if len(results) >= limit:
                        break
            if got > 0:
                # 已找到有完整列表的交易日(即使未匹配满, 不继续用更旧的数据)
                break
        bs.logout()
        return {"items": results}
    except Exception as e:
        return {"items": [], "error": str(e)}


@app.get("/report/generate")
def report_generate(symbol: str, task_id: str = "", capital_flow=None):
    """生成预测报告 双格式(Dashboard + Detail)。

    要求 /predict 流程完成且任务存到 _tasks 里；如果传 task_id 取对应 result；
    如不传 task_id 则取该 symbol 最近完的一次预测(forecasts 表)。

    capital_flow: 可选, 来自 8000 注入的准确东财口径资金流(优先于 DB 存储)。
    """
    from forecast_utils import _tasks

    result = None
    # 尝试从 _tasks 拿结果
    if task_id:
        with _tasks_lock_placeholder():
            t = _tasks.get(task_id)
            if t and t.get("result"):
                result = t["result"]

    # 如不传 task_id 或 _tasks 无，则取 forecasts 表最新
    if not result:
        rows = list_forecasts(limit=1, symbol=symbol)
        if not rows:
            raise HTTPException(404, f"无 {symbol} 的预测记录，请先调用 /predict")
        data = rows[0]
        # 重建类似 /predict 返回的 result dict
        # DB forecasts 表用独立列存 recommendation/sentiment 字段, 需映射回嵌套结构
        def _coerce_notes(obj):
            if isinstance(obj, list):
                return obj
            if isinstance(obj, str):
                try:
                    v = json.loads(obj)
                    return v if isinstance(v, list) else [str(v)]
                except Exception:
                    return [obj] if obj else []
            return []
        rec = {
            "action": data.get("action", "持有"),
            "confidence": data.get("confidence", "中"),
            "target_price": data.get("target_price"),
            "stop_loss": data.get("stop_loss"),
            "summary": data.get("summary", ""),
        }
        sentiment = {
            "adjustment_pct": data.get("sentiment_adj", 0),
            "market_sentiment": "中性",
            "notes": _coerce_notes(data.get("sentiment_notes", "[]")),
        }
        result = {
            "symbol": data["symbol"],
            "stock_name": data.get("stock_name", ""),
            "last_close": data["last_close"],
            "last_date": data.get("last_date", ""),
            "target_date": data.get("target_date", ""),
            "pred_days": data.get("pred_days", 5),
            "prediction": data.get("prediction", []),
            "direction": data.get("direction", "flat"),
            "expected_pct": data.get("expected_pct", 0),
            "recommendation": rec,
            "models": data.get("models", {}),
            "sentiment": sentiment,
            "capital_flow": capital_flow if capital_flow else _coerce_notes(data.get("capital_flow", "[]")),
            "dragon_tiger": _coerce_notes(data.get("dragon_tiger", "[]")),
            "elapsed_ms": data.get("elapsed_ms", 0),
        }

    # 查对应 run_id(仅取 prediction_runs 最新的 symbol)
    run_id = 0
    runs = list_runs_for_symbol(symbol, limit=1)
    if runs:
        run_id = runs[0].get("id", 0)

    # 四模型完整输出(从 run 的 model_outputs 拿, 补进 result 供企微版展示)
    if run_id and isinstance(result, dict):
        try:
            result["model_outputs"] = list_model_outputs(run_id)
        except Exception:
            result["model_outputs"] = []

    # 取回测数据
    backtest_data = None
    if run_id:
        try:
            backtest_data = _call_backtest_internal(symbol)
        except Exception:
            pass

    # 生成
    if run_id:
        dash, detail = generate_report(run_id, result, backtest_data=backtest_data)
    else:
        # 没有 run 也用 result 兜底
        dash, detail = generate_report(0, result, backtest_data=backtest_data)

    # 保存到 prediction_reports 表
    report_id = save_prediction_report(
        run_id=run_id, symbol=symbol,
        report_kind="prediction",
        dashboard_md=dash, detail_md=detail,
        model_used=result.get("stock_name", ""),
        tokens_used=0,
        status="ok",
    ) or 0

    return {
        "report_id": report_id,
        "symbol": symbol,
        "run_id": run_id,
        "dashboard_md": dash,
        "detail_md": detail,
        "result": result,
        "backtest_data": backtest_data,
    }


@app.get("/report/backtest")
def report_backtest(symbol: str):
    """生成回测报告 双格式(Dashboard + Detail)。

    先调用内部 /backtest 逻辑拿回测数据，再生成报告。
    """
    # 调 backtest 主流程
    try:
        bt_data = _call_backtest_internal(symbol)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"回测失败: {e}")

    # 取 backtest_id(该 symbol 最新一条)
    bts = list_backtests_for_symbol(symbol, limit=1)
    bt_id = bts[0].get("id", 0) if bts else 0

    dash, detail = generate_backtest_report(bt_id, bt_data, symbol)

    return {
        "report_id": 0,
        "backtest_id": bt_id,
        "symbol": symbol,
        "dashboard_md": dash,
        "detail_md": detail,
    }


def _call_backtest_internal(symbol: str) -> dict:
    """复用 /backtest 内部逻辑，返回 dict(不经过 HTTP)。"""
    # 该函数在 backtest() 内已经返回 dict，这里直接调用 backtest(symbol)
    # 防止无限递归，我们走 backtest() 函数本身
    return backtest(symbol)


@app.get("/report/list")
def report_list(symbol: str = "", limit: int = 20):
    """列出某只股票(或全局)预测报告列表。"""
    if symbol:
        rows = list_reports_for_symbol(symbol, limit=limit)
    else:
        # 不带 symbol 时暂未实现全列表(需要 forecast_traces 加函数)
        rows = list_reports_for_symbol(symbol, limit=limit)
    # 精简输出
    result = []
    for r in rows:
        result.append({
            "id": r.get("id"),
            "run_id": r.get("run_id"),
            "symbol": r.get("symbol"),
            "report_kind": r.get("report_kind"),
            "status": r.get("status"),
            "created_at": r.get("created_at"),
            "dashboard_preview": (r.get("dashboard_md") or "")[:100],
        })
    return {"items": result, "total": len(result)}


@app.get("/report/get")
def report_get(report_id: int):
    """获取单条预测报告。"""
    r = get_prediction_report(report_id)
    if not r:
        raise HTTPException(404, f"报告 {report_id} 不存在")
    return r


def _push_to_wecom_via_hermes(text: str, event_type: str = "forecast_report") -> dict:
    """通过 Hermes webhook 中转推送文本到企微。

    容器内访问 172.17.0.1:8644 (localhost 指容器自己)。
    secret 从 /hermes/webhook_subscriptions.json 的 sida-notify.secret 读取。
    wecom adapter 期望 payload 含 title + body 字段。
    返回 {"ok": bool, "message": str}。
    """
    import hmac
    import hashlib
    import json as _json

    # 读取 secret
    secret = ""
    for cand in [
        os.path.expanduser("~/.hermes/webhook_subscriptions.json"),
        "/hermes/webhook_subscriptions.json",
    ]:
        try:
            with open(cand) as f:
                subs = _json.load(f)
            secret = (subs.get("sida-notify") or {}).get("secret", "")
            if secret:
                break
        except Exception:
            continue
    if not secret:
        return {"ok": False, "message": "未找到 sida-notify webhook secret"}

    # 拆 text 为 title(首行) + body(剩余)
    _lines = (text or "").split("\n", 1)
    title = _lines[0].strip()
    body_text = _lines[1].strip() if len(_lines) > 1 else ""

    payload = _json.dumps({
        "event_type": event_type,
        "title": title,
        "body": body_text,
    }, ensure_ascii=False)
    sig = "sha256=" + hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    url = "http://172.17.0.1:8644/webhooks/sida-notify"
    try:
        import urllib.request
        req = urllib.request.Request(
            url,
            data=payload.encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": sig,
                "X-GitHub-Event": event_type,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8")
            ok = resp.status == 200
            return {"ok": ok, "message": body if not ok else "delivered"}
    except Exception as e:
        return {"ok": False, "message": f"推送失败: {e}"}


def _wecom_friendly_md(md: str, max_len: int = 3500) -> str:
    """把完整 markdown 报告转成企微友好的纯文本。

    企微 markdown 不支持表格语法(| col |)、<details> 折叠、HTML 标签,
    且单条消息上限 4096 字节。这里去掉这些不兼容元素, 保留标题/列表/加粗,
    并截断到安全长度。
    """
    import re
    lines = (md or "").split("\n")
    out = []
    for ln in lines:
        s = ln.strip()
        # 跳过表格分隔行 (|---|---|) 和表头/表格数据行 (含 | 列分隔)
        if re.match(r"^\|[\s:|-]+\|$", s):
            continue
        if s.startswith("|") and s.endswith("|") and s.count("|") >= 2:
            # 把表格行转成可读列表: 去掉首尾 | 和列间 |
            cells = [c.strip() for c in s.strip("|").split("|")]
            out.append("· " + " / ".join(cells))
            continue
        # 跳过 HTML / 折叠块标签
        if s.startswith("<") and s.endswith(">"):
            continue
        # 折叠摘要块 <details>...<summary> 标题 </summary>内容</details> 已在上行被去,
        # 这里把 <summary>xxx</summary> 转成小标题
        m = re.match(r"<summary>(.*?)</summary>", s)
        if m:
            out.append(f"**{m.group(1)}**")
            continue
        out.append(ln)
    text = "\n".join(out).strip()
    # 截断(按字符, 企微限制 4096 字节, 中文 3 字节/字, 留余量)
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "\n…(报告较长, 完整版见 SIDA)"
    return text


@app.post("/report/push")
def report_push(body: dict):
    """推送报告到企微(通过 Hermes webhook 中转)。

    重新生成企微专用版(手机友好排版), 而非复用 detail_md。

    body: {kind: "prediction"|"backtest", symbol, dashboard_md, detail_md}
    """
    kind = body.get("kind", "prediction")
    symbol = body.get("symbol", "")

    try:
        if kind == "backtest":
            # 回测报告: 用 detail_md 兜底转企微友好版
            detail_md = body.get("detail_md", "")
            dashboard_md = body.get("dashboard_md", "")
            title_line = (dashboard_md or "").split("\n", 1)[0].replace("#", "").strip()
            body_text = _wecom_friendly_md(detail_md) if detail_md else _wecom_friendly_md(dashboard_md)
            push_text = f"{title_line}\n\n{body_text}" if body_text else (title_line or "")
        else:
            # 预测报告: 重新生成企微专用版(逐行四模型 + emoji 分段)
            cf_payload = body.get("capital_flow")
            gen = report_generate(symbol, capital_flow=cf_payload)
            wecom_md = generate_wecom_report(gen.get("result", {}), gen.get("backtest_data"))
            push_text = wecom_md
    except Exception as e:
        # 兜底: 用传入的 detail_md 转友好版
        detail_md = body.get("detail_md", "")
        dashboard_md = body.get("dashboard_md", "")
        title_line = (dashboard_md or "").split("\n", 1)[0].replace("#", "").strip()
        body_text = _wecom_friendly_md(detail_md) if detail_md else _wecom_friendly_md(dashboard_md)
        push_text = f"{title_line}\n\n{body_text}" if body_text else (title_line or "")
        _log("report_push fallback: " + str(e))

    result = _push_to_wecom_via_hermes(push_text, event_type=f"forecast_{kind}_report")
    return result


@app.get("/forecast/card")
def forecast_card(symbol: str, task_id: str = ""):
    """生成预测结果图片卡片(PNG,可下载)。"""
    rows = list_forecasts(limit=1, symbol=symbol)
    from forecast_utils import _tasks
    if task_id:
        with _tasks_lock_placeholder():
            t = _tasks.get(task_id)
            if t and t.get("result"):
                return Response(
                    content=_render_card(t["result"]).getvalue(),
                    media_type="image/png",
                    headers={"Content-Disposition": f'inline; filename="forecast_{symbol}.png"'},
                )
    if not rows:
        raise HTTPException(404, f"无 {symbol} 的预测记录,先执行预测")
    data = rows[0]
    render = {
        "symbol": data["symbol"],
        "stock_name": data.get("stock_name", ""),
        "last_close": data["last_close"],
        "last_date": data["last_date"],
        "prediction": data["prediction"],
        "direction": data["direction"],
        "expected_pct": data["expected_pct"],
        "recommendation": {
            "action": data.get("action", ""),
            "confidence": data.get("confidence", ""),
            "summary": data.get("summary", ""),
            "target_price": data.get("target_price"),
            "stop_loss": data.get("stop_loss"),
        },
    }
    return Response(
        content=_render_card(render).getvalue(),
        media_type="image/png",
        headers={"Content-Disposition": f'inline; filename="forecast_{symbol}.png"'},
    )


def _render_card(data: dict) -> io.BytesIO:
    """用 matplotlib 渲染预测卡片。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.font_manager as fm

    for fp in ["/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
               "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
               "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"]:
        if os.path.exists(fp):
            fm.fontManager.addfont(fp)
            plt.rcParams["font.family"] = fm.FontProperties(fname=fp).get_name()
            break
    plt.rcParams["axes.unicode_minus"] = False

    fig, ax = plt.subplots(figsize=(7, 9), dpi=130)
    fig.patch.set_facecolor("#0d1117")
    ax.set_facecolor("#0d1117")

    symbol = data["symbol"]
    last = data["last_close"]
    preds = data["prediction"]
    direction = data.get("direction", "up")
    exp = data.get("expected_pct", 0)
    rec = data.get("recommendation", {})
    color = "#f85149" if direction == "up" else "#3fb950" if direction == "down" else "#8b949e"
    dir_cn = {"up": "看多", "down": "看空", "flat": "横盘"}.get(direction, direction)

    name = data.get("stock_name", "") or ""
    title = f"A股预测 · {symbol}" + (f" · {name}" if name else "")
    ax.text(0.5, 0.96, title, ha="center", color="#e6edf3",
            fontsize=18, fontweight="bold", transform=ax.transAxes)
    ax.text(0.5, 0.92, f"基准 {last:.2f} ({data.get('last_date', '')}) → {dir_cn} {exp:+.1f}%",
            ha="center", color=color, fontsize=13, transform=ax.transAxes)

    xs = list(range(len(preds)))
    ax.plot(xs, preds, color=color, linewidth=2.5, marker="o", markersize=6)
    ax.axhline(last, color="#8b949e", linestyle="--", linewidth=1, alpha=0.6)
    ax.text(len(preds) - 1, last, f" 基准 {last:.2f}", color="#8b949e", fontsize=10, va="center")
    ax.set_xlabel("T+N 日", color="#8b949e")
    ax.set_ylabel("预测价格", color="#8b949e")
    ax.tick_params(colors="#8b949e")
    for spine in ax.spines.values():
        spine.set_color("#30363d")
    ax.grid(True, alpha=0.2, color="#30363d")

    action = rec.get("action", "")
    conf = rec.get("confidence", "")
    target = rec.get("target_price")
    stop = rec.get("stop_loss")
    ax.text(0.02, 0.05, f"操作建议: {action}", color="#e6edf3", fontsize=14,
            fontweight="bold", transform=ax.transAxes)
    ax.text(0.02, 0.015, f"置信度: {conf}  目标: {target}  止损参考: {stop}",
            color="#8b949e", fontsize=11, transform=ax.transAxes)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


if __name__ == "__main__":
    import uvicorn
    # P1-4 (2026-08-23 审计): 默认绑 127.0.0.1; compose 网络内由 8000 经
    # FORECAST_ENGINE_URL=http://forecast:8010 访问, 不需要主机网卡直接可达。
    # 主机裸跑想暴露可显式 FORECAST_HOST=0.0.0.0。
    _host = os.environ.get("FORECAST_HOST", "127.0.0.1")
    # 可选鉴权: 设了 FORECAST_API_KEY 后所有非 /health 请求需要 bearer 等于该值
    # (内部服务默认放过避免打断 systemd 静态 token / curl probe)。
    _api_key = os.environ.get("FORECAST_API_KEY", "").strip()
    if _api_key:
        # 全局中间件: 除 /health 外校验 Authorization: Bearer <key>
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.requests import Request as _Req

        class _ForecastBearerGuard(BaseHTTPMiddleware):
            async def dispatch(self, _request: _Req, call_next):
                if _request.url.path == "/health":
                    return await call_next(_request)
                auth = _request.headers.get("authorization", "")
                if not auth.lower().startswith("bearer ") or auth[7:].strip() != _api_key:
                    from starlette.responses import JSONResponse
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "unauthorized"},
                    )
                return await call_next(_request)

        app.add_middleware(_ForecastBearerGuard)
        print("[forecast] FORECAST_API_KEY 已设置, 非 /health 请求需 bearer 鉴权", file=sys.stderr)
    uvicorn.run(app, host=_host, port=8010)
