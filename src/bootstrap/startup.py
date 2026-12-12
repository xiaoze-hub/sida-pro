"""应用 lifespan: 启动门禁 → init_db → 自检 → 种子 → 调度器编排(原 server.py 搬移)。

W3.2/D1: 调度器全局实例统一写在 src.bootstrap.runtime 命名空间(rt.*),
server.py shim 经 PEP 562 转发, health 深检等读到的仍是 live 值。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from src.bootstrap import runtime as rt
from src.bootstrap.agents import seed_agents
from src.bootstrap.datasources import (
    reconcile_data_sources,
    seed_sample_stocks,
    seed_strategies,
)
from src.bootstrap.env import setup_logging, setup_playwright, setup_proxy, setup_ssl
from src.web.database import SessionLocal, init_db

logger = logging.getLogger("server")


@asynccontextmanager
async def lifespan(app):
    """应用生命周期: 初始化 + 启动调度器"""
    # 0.4② (2026-09-08) 方言门禁 fail-stop: 丢 SIDA_DB_URL 曾静默回退 SQLite 跑 4 天。
    # 必须在 init_db 之前把关 —— 配置不明确直接终止启动, 而不是带病起服务。
    from src.core.startup_check import check_db_dialect_explicit

    _gate_ok, _gate_msg = check_db_dialect_explicit()
    if not _gate_ok:
        logger.error("[启动门禁] %s", _gate_msg)
        raise RuntimeError(f"启动门禁未通过: {_gate_msg}")
    # 热修 2026-08-14: SIGCHLD 置 SIG_IGN, 让内核自动回收子进程(healthcheck 超时 fork 的 python
    # 子进程变僵尸堆积 87+ 个的根因; 容器 PID1 默认不 reap)。
    import signal
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    except Exception:
        pass
    init_db()
    # 2026-10-25 P0-0.1: 接管上个进程遗留的中断 run（心跳超时的活跃态）。
    # 不自动重跑 —— 只改状态为 failed 并写明"可重试"，重试由用户点（重跑会烧额度，
    # 且用户可能已经看到半截答案）。失败不阻断启动：这是收尸，不是启动前提。
    try:
        from src.core.copilot_runtime import reap_stale_runs
        from src.db.session import SessionLocal

        _reap_db = SessionLocal()
        try:
            _reaped = reap_stale_runs(_reap_db)
            if _reaped:
                logger.warning("[启动] 接管 %d 个中断的参谋 run: %s", len(_reaped), _reaped[:5])
        finally:
            _reap_db.close()
    except Exception:
        logger.warning("[启动] 接管中断 run 失败(跳过, 不阻断启动)", exc_info=True)
    # 2026-12-12 P0 补: report_scheduler 等调度器实例现在由
    # src.bootstrap.leader_services 在抢到租约后创建/关闭(rt.* 命名空间),
    # lifespan 不再自己持有局部变量。
    # 启动配置自检(2026-08-21): fail-fast 告警, 不阻断启动
    try:
        from src.core.startup_check import run_startup_checks

        run_startup_checks()
    except Exception:
        logger.warning("启动自检异常(跳过, 不阻断启动)", exc_info=True)
    # 2026-08-18: 主动连 Redis (之前只在 close() 路径释放,健康检查报 down)
    try:
        from src.web.cache.redis_client import redis_client as _rc
        await _rc.connect()
    except Exception as e:
        logger.warning(f"[Redis] 启动连接失败,降级运行: {e}")
    # 2026-08-22: biz_cache 是懒连接(首次 set/get 时才连),无需显式预热;
    # 但这里主动触发一次连接,让 /health 的 biz_cache.redis 字段在启动后即为 ok/down
    try:
        from src.web.cache.biz_cache import biz_cache as _bc
        _bc._ensure_redis()
    except Exception as e:
        logger.warning(f"[biz-cache] 启动预热失败(懒连接兜底): {e}")
    setup_logging()
    setup_proxy()  # 设置进程 env 代理(HTTP_PROXY/NO_PROXY);所有 httpx(trust_env=True)据此走代理
    setup_ssl()
    setup_playwright()

    # APM(P1 稳定性 2026-09-18): 挂 httpx + DB 引擎耗时追踪。低开销, 失败静默。
    try:
        from src.core.apm import install_all
        from src.db.session import read_engine, write_engine

        engines = [write_engine]
        if read_engine is not write_engine:
            engines.append(read_engine)
        install_all(engines)
    except Exception as _apm_e:  # noqa: BLE001
        logger.debug(f"APM 初始化失败(忽略): {_apm_e}")

    # 从环境变量初始化认证（Docker 部署用）
    from src.web.api.auth import init_auth_from_env

    db = SessionLocal()
    try:
        if init_auth_from_env(db):
            logger.info("已从环境变量初始化认证账号")
    finally:
        db.close()

    seed_agents()
    try:
        db = SessionLocal()
        try:
            reconcile_data_sources(db)
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"数据源对账失败,跳过(不阻断启动): {e}")
    seed_strategies()
    seed_sample_stocks()

    # 启动时回填历史 TradingAgents 决策到建议池(stock_suggestions)
    # 早期 TA 运行没写建议池,这次启动一次性补齐,让「AI 建议」面板能看到。
    # 幂等:已存在不重复写;每次启动重跑代价极低(只查最近 7 天 + dedupe)。
    try:
        from src.agents.tradingagents.backfill import backfill_tradingagents_suggestions
        backfill_tradingagents_suggestions(days=7)
    except Exception as e:
        logger.warning(f"TradingAgents 建议回填失败,跳过: {e}")

    # 后台刷新股票列表缓存
    import threading
    from src.collectors.stock_list import get_stock_list, refresh_stock_list

    def refresh_stock_cache():
        stocks = get_stock_list()
        if not stocks or len([s for s in stocks if s["market"] == "CN"]) == 0:
            logger.info("股票列表缓存为空或缺少 A 股，后台刷新中...")
            refresh_stock_list()

    threading.Thread(target=refresh_stock_cache, daemon=True).start()

    # 收盘数据看门狗(2026-12-12 P0): 不依赖选主/调度器存活。调度器整体没跑时
    # 仍会按主库读数判定当日是否收齐并告警, 避免"接口 200 但数据是前一天的"静默。
    try:
        from src.core.close_watchdog import start_in_thread as _start_close_watchdog

        _start_close_watchdog()
    except Exception as e:
        logger.warning(f"收盘看门狗启动失败: {e}")
    # ── 常驻服务(不随租约启停; 每个 worker 都该有, 且与"定时任务唯一"无关) ──
    _start_resident_services(app)

    # 调度器选主(2026-08-23 Q1; 2026-12-12 P0 补: standby 可接手)
    # 拿不到租约不再"整块跳过就完了": 注册成可重入回调, standby 周期重抢,
    # 抢到后由 scheduler_leader 投递回本事件循环执行注册(只有一个 worker 会跑)。
    from src.bootstrap import leader_services as _leader_services
    from src.core import scheduler_leader as _sl

    _sl.attach_services(
        lambda: _leader_services.start_leader_services(app),
        loop=asyncio.get_running_loop(),
    )
    _leader_ok, _leader_why = _sl.try_acquire()
    if not _leader_ok:
        logger.info(
            "[选主] 本 worker 暂不启动调度器/微信BOT: %s (已进入 standby 周期重抢, state=%s)",
            _leader_why,
            _sl.leader_state(),
        )
    yield
    # 2026-08-17 v0.2.65: Redis 客户端关闭
    try:
        from src.web.cache.redis_client import redis_client as _redis_close
        await _redis_close.close()
    except Exception:
        pass
    # 先停 leader 侧调度器(含微信 BOT), 再停选主线程
    _leader_services.stop_leader_services(app)
    try:
        _sl.shutdown()
    except Exception:  # noqa: BLE001
        logger.warning("[选主] 停选主线程失败", exc_info=True)
    # v0.4.36 P0 派活 1: WS Hub 解绑 loop
    try:
        from src.web.notifications.ws_hub import attach_event_loop
        attach_event_loop(None)
    except Exception:
        pass


def _start_resident_services(app) -> None:
    """常驻服务: 每个 worker 都必须有, 与"定时任务唯一"无关。

    - `rt._kline_oneoff_loop`: 请求线程(如加自选后的 60s 回填)跨线程调度要用它,
      standby worker 也得有, 否则它的请求路径永远排不上一次性回填。
    - WS Hub 绑定 + Redis pubsub 监听: 推送是**按进程**投递给连在本 worker 上的
      客户端, 不是定时任务; 只有 leader 装会让 standby 上的浏览器收不到任何实时推送。
      多 worker 各装一份不会重复推送(每个客户端只连一个 worker)。
    收盘看门狗 `close_watchdog` 仍留在 lifespan 里(它本来就在选主之前启动)。
    """
    rt._kline_oneoff_loop = asyncio.get_running_loop()  # 跨线程调度用
    try:
        from src.web.notifications.ws_hub import attach_event_loop, install_pubsub_listener

        attach_event_loop(rt._kline_oneoff_loop)
        install_pubsub_listener()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[WS-Hub] 启动绑定失败(降级运行): {e}")

