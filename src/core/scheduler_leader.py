"""调度器选主(2026-08-23 Q1; 2026-09-08 风险方案1.3/A3 改 fail-closed + 租约丢失真停;
2026-12-12 P0 补: standby 可真正接手)。

背景: WEB_WORKERS=2 时每个 worker 的 lifespan 都会启动全部 APScheduler +
微信长轮询 → 定时 Agent 跑两遍(LLM 费用翻倍/通知重复)、撮合双份触发。

机制: Redis 租约 SET NX EX 30, 每 10s 续期; 拿不到租约的 worker 不启调度器。
- SIDA_ENABLE_SCHEDULERS=0 强制不启; =1 强制启动(显式口子, 兼容旧部署)
- SIDA_SCHEDULER_SINGLE_INSTANCE=1 单实例部署显式跳过选主(开发环境口子)
- Redis 不可用 → **fail-closed**: 不启动调度器(旧逻辑"回退全员启动"会让
  所有实例自认 leader, 重复推送/重复写库/重复烧 LLM 钱), 指数退避重试探测,
  Redis 恢复后自动选主
- 租约丢失/续期失败 → scheduler_registry 全部 **pause(真停)**(旧逻辑只打日志,
  调度器跑到进程重启, 选主形同虚设), 重新取得租约后自动 resume

2026-12-12 P0 补(真实事故: 12-11 16:00/17:10 两个 cron 静默跳过):
旧实现只在**进程启动后 40 秒内**尝试一次抢租约, 抢不到就 standby 返回 False,
lifespan 里 `if _leader_ok:` 的上千行注册整块不执行, 而且 standby **没有任何
重抢线程** —— leader 进程退出后 Redis 键 30s 过期也没有 worker 接手, 整个调度
体系停摆且无失败回执。现在:
- `attach_services(start_fn, loop=...)` 由启动编排注入"注册 leader 服务"的可重入
  函数; 抢到租约(启动时或 standby 重抢)**都会**调用它, 且只调用一次生效;
- standby 周期重抢(默认 30s + 0~6s jitter, Redis 故障时指数退避到 120s);
- 服务注册失败 → 状态 `won_but_unregistered` + 释放租约(别占着锁不干活, 让
  别的 worker 有机会接手), 由 /health 如实告警;
- 状态机: init / leader / standby / failed / won_but_unregistered。

红线: **任一时刻只有一个 worker 执行定时任务**。保障来自 Redis `SET NX EX 30`
租约本身(不可能两个进程同时 SET NX 成功) + 抢到后必须注册成功才算 leader +
续期线程只在持有租约时存活; 宁可 fail-closed(没人跑)也不双跑。

红线例外说明: 此处独立裸连 Redis 而不走 biz_cache —— 选主是分布式锁语义
(NX/EX/续期精确控制), 不是业务缓存; biz_cache 的写路径不含 NX 语义。
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import threading
import time

logger = logging.getLogger(__name__)

LOCK_KEY = "sida:scheduler_leader"
TTL_SECONDS = 30
RENEW_INTERVAL = 10
ACQUIRE_RETRY_SECONDS = 40
#: standby 重抢节奏: 30s 一轮 + 0~6s 抖动(避免所有 worker 同一毫秒撞 NX)。
STANDBY_POLL_SECONDS = 30.0
STANDBY_JITTER_SECONDS = 6.0
#: Redis 故障时的退避上限(仍 fail-closed, 只是别把 Redis 打爆)。
STANDBY_BACKOFF_MAX_SECONDS = 120.0
#: 接手时延上界: 租约 TTL(30s, leader 死后最久这么久过期) + 一轮重抢(30s+jitter)。
TAKEOVER_SLA_SECONDS = int(TTL_SECONDS + STANDBY_POLL_SECONDS + STANDBY_JITTER_SECONDS)

#: 状态机取值(供 /health、/api/market-facts/health-layers 如实区分)。
STATE_INIT = "init"
STATE_LEADER = "leader"
STATE_STANDBY = "standby"
STATE_FAILED = "failed"
STATE_WON_UNREGISTERED = "won_but_unregistered"

_lock = threading.RLock()
_acquired: bool = False  # 本 worker 是否持有调度器租约(或单实例口子放行)
_state: str = STATE_INIT

_start_hook = None  # 抢到租约后要执行的"注册 leader 服务"回调(可重入)
_loop: asyncio.AbstractEventLoop | None = None
_registered: bool = False  # start_hook 是否已确认注册成功
_last_error: str | None = None  # 最近一次选主/注册失败原因(供 health 展示)
_owner_note: str = ""  # 最近一次看到的他方持有者(leader=host:pid)
_lease_client = None  # 本进程当前持有租约时的 Redis 客户端(释放用)
_renewal_started: bool = False
#: 服务注册失败后已主动放弃租约: 续期线程必须退出, 不许偷偷把锁抢回来占着不干活。
_lease_abandoned: bool = False
_standby_thread: threading.Thread | None = None
_stop_event = threading.Event()

# 可注入点(测试用假时钟/假 Redis, 生产保持标准库实现)。
_now = time.time


def _wait(seconds: float) -> bool:
    """可被 shutdown 打断的等待; 返回 True 表示收到停止信号。"""
    return _stop_event.wait(seconds)


def leader_state() -> str:
    """init=还没选; leader=本实例持有租约且服务已注册;
    standby=合法让位(别的实例是 leader), 仍在周期重抢;
    failed=选主失败/Redis 不可用(fail-closed, 本进程没跑调度);
    won_but_unregistered=抢到了租约但 leader 服务没注册成功(等于没跑, 要告警)。"""
    return _state


def leader_state_detail() -> dict[str, object]:
    """给 /health 与 health-layers 的结构化状态(不猜、不含连接串)。"""
    with _lock:
        standby_alive = bool(_standby_thread and _standby_thread.is_alive())
        return {
            "state": _state,
            "worker_id": worker_id(),
            "acquired": _acquired,
            "services_registered": _registered,
            "leader_owner": _owner_note or (worker_id() if _acquired else ""),
            "error": _last_error,
            "standby_retry": standby_alive,
            "has_start_hook": _start_hook is not None,
            "ttl_seconds": TTL_SECONDS,
            "renew_interval_seconds": RENEW_INTERVAL,
            "standby_poll_seconds": STANDBY_POLL_SECONDS,
            "takeover_sla_seconds": TAKEOVER_SLA_SECONDS,
        }


def _client():
    import redis

    return redis.Redis.from_url(
        os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _env_on(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() == "1"


def _set_state(state: str, *, error: str | None = None, owner: str = "") -> None:
    global _state, _last_error, _owner_note
    with _lock:
        _state = state
        if error is not None:
            _last_error = error
        if owner:
            _owner_note = owner


def attach_services(start_fn, loop: asyncio.AbstractEventLoop | None = None) -> None:
    """注入"抢到租约后要启动的服务"回调。

    start_fn 必须**可重入**(重复调用不重复注册), 返回 True 表示注册成功。
    所有调度器都是 AsyncIOScheduler, 必须在事件循环线程里 start(), 所以
    standby 线程抢到租约时会通过 `loop.call_soon_threadsafe` 投递回主循环。
    """
    global _start_hook, _loop
    with _lock:
        _start_hook = start_fn
        _loop = loop


def _on_loop_thread() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _run_start_hook() -> bool:
    """真正执行注册回调(必须在事件循环线程, 或测试的同步环境)。"""
    global _registered, _last_error, _lease_abandoned, _acquired
    with _lock:
        hook = _start_hook
    if hook is None:
        _set_state(STATE_WON_UNREGISTERED, error="未注入 leader 服务注册回调")
        logger.error("[选主] 抢到租约但没有注册回调, 本进程不会跑任何定时任务")
        return False
    try:
        ok = hook()
    except Exception as e:  # noqa: BLE001 —— 注册失败也要把状态写实
        ok = False
        err = f"{type(e).__name__}: {e}"
        logger.error("[选主] leader 服务注册抛异常: %s", err, exc_info=True)
    else:
        err = "" if ok else "leader 服务注册返回 False"

    with _lock:
        _registered = bool(ok)
        if ok:
            _last_error = None
            _lease_abandoned = False
        else:
            _last_error = err or "leader 服务注册失败"
    if ok:
        # 曾因租约丢失被 pause 过的调度器, 在这里恢复(首次注册时是空操作)。
        try:
            _resume_all()
        except Exception as e:  # noqa: BLE001
            logger.warning("[选主] resume 调度器失败(不影响 leader 判定): %s", e)
        _set_state(STATE_LEADER)
        logger.info("[选主] 已持有租约并完成 leader 服务注册(唯一执行者)")
        return True

    # 占着锁不干活比没人干活更糟: 释放租约 + 让续期线程退出, 让其它 worker 有机会接手。
    _set_state(STATE_WON_UNREGISTERED, error=_last_error)
    logger.error("[选主] 抢到租约但服务未注册(%s), 释放租约等下一轮", _last_error)
    with _lock:
        _lease_abandoned = True
        _acquired = False
    _release_lease()
    return False


def _invoke_start_hook() -> bool | None:
    """在正确的线程上执行注册回调。

    返回 True=已注册成功, False=注册失败, None=已投递到事件循环(结果稍后由
    `_run_start_hook` 落地, 此时状态是 won_but_unregistered)。
    """
    with _lock:
        loop = _loop
    if loop is not None and loop.is_running() and not _on_loop_thread():
        try:
            loop.call_soon_threadsafe(_run_start_hook)
        except Exception as e:  # noqa: BLE001
            _set_state(STATE_WON_UNREGISTERED, error=f"投递注册回调失败: {e}")
            logger.error("[选主] 投递注册回调到主循环失败: %s", e)
            return False
        return None
    return _run_start_hook()


def _release_lease() -> None:
    """放弃租约(只删自己的; 别人的不碰)。失败不影响状态, 只是尽力而为。"""
    global _lease_client
    r = _lease_client
    if r is None:
        return
    wid = worker_id()
    try:
        cur = r.get(LOCK_KEY)
        owner = cur.decode("utf-8", "replace") if cur else ""
        if owner == wid:
            r.delete(LOCK_KEY)
            logger.warning("[选主] 已释放租约(%s)", wid)
    except Exception as e:  # noqa: BLE001
        logger.warning("[选主] 释放租约失败(等 TTL 自然过期): %s", e)
    finally:
        with _lock:
            _lease_client = None


def _become_leader() -> None:
    global _acquired, _state
    _acquired = True
    _state = STATE_LEADER


def _on_won(r, wid: str, *, note: str, start_services: bool) -> bool:
    """抢到租约后的统一收口: 起续期线程 → 注册服务 → 状态落地。

    返回 True 表示本进程已成为执行者(leader)或已把注册投递到事件循环;
    False 表示注册失败(租约已释放), 调用方应继续下一轮重抢。
    """
    global _acquired, _renewal_started, _lease_client, _owner_note, _state
    with _lock:
        _lease_client = r
        _owner_note = wid
    with _lock:
        has_hook = _start_hook is not None
    if start_services and has_hook:
        _start_renewal(r, wid)
        res = _invoke_start_hook()
        if res is None:
            # 已投递到事件循环: 状态先落 won_but_unregistered, 注册完成后转 leader。
            with _lock:
                _acquired = True
                if _state != STATE_WON_UNREGISTERED:
                    _state = STATE_WON_UNREGISTERED
            return True
        with _lock:
            return bool(_registered)
    # 旧语义(没注入注册回调, 或调用方只要租约): 只标 leader, 起续期。
    _start_renewal(r, wid)
    _become_leader()
    logger.info("[选主] %s", note)
    return True


def try_acquire() -> tuple[bool, str]:
    """决定本 worker 是否启动调度器。返回 (是否启动, 原因说明)。

    抢不到不会就此躺平: 只要注入了注册回调, 会启动 standby 重抢线程(默认 30s
    一轮), 由它负责在 leader 退出后接手。
    """
    global _acquired, _state, _owner_note
    force = (os.getenv("SIDA_ENABLE_SCHEDULERS") or "").strip().lower()
    if force == "0":
        _acquired = False
        _state = STATE_STANDBY
        return False, "SIDA_ENABLE_SCHEDULERS=0"
    if force == "1":
        if _start_hook is not None:
            _invoke_start_hook()
        else:
            _become_leader()
        return True, "SIDA_ENABLE_SCHEDULERS=1 强制启动"
    if _env_on("SIDA_SCHEDULER_SINGLE_INSTANCE"):
        if _start_hook is not None:
            _invoke_start_hook()
        else:
            _become_leader()
        return True, "SIDA_SCHEDULER_SINGLE_INSTANCE=1 单实例跳过选主"

    wid = worker_id()
    deadline = time.time() + ACQUIRE_RETRY_SECONDS
    backoff = 2.0
    last_note = ""
    redis_down = False
    while True:
        redis_down = False
        try:
            r = _client()
            got = r.set(LOCK_KEY, wid, nx=True, ex=TTL_SECONDS)
            if got:
                if _on_won(r, wid, note="Redis 选主成功", start_services=True):
                    return True, "Redis 选主成功"
                # 抢到了但服务没注册起来: 不再在启动窗口里死循环(会重复注册),
                # 交给 standby 重抢线程按节奏再试。
                _start_standby_retry()
                return False, f"选主成功但服务未注册({_last_error})"
            current = r.get(LOCK_KEY)
            current_owner = current.decode("utf-8", "replace") if current else "?"
            if current_owner == wid:
                if _on_won(r, wid, note="Redis 选主续期(reload 重入)", start_services=True):
                    return True, "Redis 选主续期(reload 重入)"
                _start_standby_retry()
                return False, f"续期成功但服务未注册({_last_error})"
            last_note = f"leader={current_owner}"
            if current_owner and current_owner != "?":
                _owner_note = current_owner
            # 锁在别人手里: 继续等最多 40s —— 覆盖 dev reload 场景(旧进程的
            # 残留锁 30s 内自然过期, 新进程可接管); 对方活着则其持续续期,
            # 到期让位(standby, 合法状态)。
        except Exception as e:
            # A3 fail-closed: Redis 不可用绝不自认 leader。
            # (旧逻辑此处直接"回退为本 worker 启动" → 所有实例并发双跑)
            redis_down = True
            logger.error(
                "[选主] Redis 不可用(%s), fail-closed 不启动调度器, 指数退避重试", e,
            )
        if time.time() >= deadline:
            _acquired = False
            _state = STATE_STANDBY if last_note else STATE_FAILED
            _start_standby_retry()
            return False, (f"选主失败({last_note}), 本 worker 让位" if last_note
                           else "Redis 不可用, 保守放弃 leader(fail-closed)")
        if redis_down:
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
        else:
            time.sleep(5)


# ── standby 周期重抢(2026-12-12 P0 补) ─────────────────────────────


def _standby_enabled() -> bool:
    if (os.getenv("SIDA_ENABLE_SCHEDULERS") or "").strip().lower() == "0":
        return False
    if not (os.getenv("SIDA_SCHEDULER_STANDBY_TAKEOVER") or "1").strip() == "1":
        return False
    return _start_hook is not None


def _start_standby_retry() -> threading.Thread | None:
    """启动 standby 重抢线程(幂等: 只启一个)。"""
    global _standby_thread
    if not _standby_enabled():
        return None
    with _lock:
        if _standby_thread is not None and _standby_thread.is_alive():
            return _standby_thread
        t = threading.Thread(
            target=_standby_loop, daemon=True, name="scheduler-leader-standby"
        )
        _standby_thread = t
    t.start()
    logger.warning(
        "[选主] 进入 standby: 每 %ss(±%ss jitter)重抢租约, 接手时延上界 %ss",
        STANDBY_POLL_SECONDS, STANDBY_JITTER_SECONDS, TAKEOVER_SLA_SECONDS,
    )
    return _standby_thread


def _standby_loop() -> None:
    """standby 重抢: 抢到 → 注册服务 → 退出; 抢不到 → 按节奏继续(不注册、不双跑)。"""
    delay = STANDBY_POLL_SECONDS
    fails = 0
    while not _stop_event.is_set():
        sleep_for = delay + random.uniform(0.0, STANDBY_JITTER_SECONDS)
        if _wait(sleep_for):
            return
        if _stop_event.is_set():
            return
        outcome = standby_attempt()
        if outcome == "won":
            logger.warning("[选主] standby 已接手调度器租约, 本 worker 开始执行定时任务")
            return
        if outcome == "error":
            fails += 1
            delay = min(STANDBY_POLL_SECONDS * (2 ** fails), STANDBY_BACKOFF_MAX_SECONDS)
        else:
            fails = 0
            delay = STANDBY_POLL_SECONDS


def _close_quietly(client) -> None:
    """一轮重抢用完就关连接(standby 每 30s 一次, 别把连接池攒成泄漏)。"""
    fn = getattr(client, "close", None)
    if fn is None:
        return
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


def standby_attempt() -> str:
    """重抢一轮。返回 "won" / "busy" / "error"(便于测试逐步断言)。"""
    wid = worker_id()
    r = None
    try:
        r = _client()
        got = r.set(LOCK_KEY, wid, nx=True, ex=TTL_SECONDS)
    except Exception as e:  # noqa: BLE001 —— fail-closed: 抢不到就当没抢到
        _set_state(STATE_FAILED, error=f"Redis 不可用: {type(e).__name__}")
        logger.error("[选主] standby 重抢失败(Redis 不可用, fail-closed): %s", e)
        if r is not None:
            _close_quietly(r)
        return "error"
    if got:
        if _on_won(r, wid, note="standby 重抢成功", start_services=True):
            return "won"  # 连接留给续期线程/释放逻辑, 不关
        _close_quietly(r)
        return "error"
    try:
        cur = r.get(LOCK_KEY)
    except Exception as e:  # noqa: BLE001
        _set_state(STATE_FAILED, error=f"Redis 不可用: {type(e).__name__}")
        _close_quietly(r)
        return "error"
    owner = cur.decode("utf-8", "replace") if cur else ""
    _set_state(STATE_STANDBY, error=None, owner=owner)
    _close_quietly(r)
    return "busy"


def shutdown() -> None:
    """进程退出: 停掉续期/重抢线程(不删租约, 让它 30s 自然过期)。"""
    global _acquired, _renewal_started, _standby_thread
    _stop_event.set()
    with _lock:
        _acquired = False
        _renewal_started = False
        t = _standby_thread
        _standby_thread = None
    if t is not None and t.is_alive():
        t.join(timeout=2.0)


def reset_for_tests() -> None:
    """测试隔离: 清状态与线程(生产不调用)。"""
    global _acquired, _state, _registered, _last_error, _owner_note
    global _lease_client, _renewal_started, _standby_thread, _start_hook, _loop
    global _lease_abandoned
    _stop_event.clear()
    with _lock:
        _acquired = False
        _state = STATE_INIT
        _registered = False
        _last_error = None
        _owner_note = ""
        _lease_client = None
        _renewal_started = False
        _standby_thread = None
        _start_hook = None
        _loop = None
        _lease_abandoned = False


# ── 续期/真停/恢复(风险方案 1.3/A3) ───────────────────────────────


def _pause_all() -> None:
    """真停本实例全部已注册调度器(风险方案1.3: 租约丢失不再"运行至进程重启")。"""
    from src.core import scheduler_registry

    for name, sched in scheduler_registry.get_all().items():
        try:
            if hasattr(sched, "pause"):
                sched.pause()
        except Exception as e:  # noqa: BLE001
            logger.warning("[选主] 暂停调度器 %s 失败: %s", name, e)


def _resume_all() -> None:
    from src.core import scheduler_registry

    for name, sched in scheduler_registry.get_all().items():
        try:
            if hasattr(sched, "resume"):
                sched.resume()
        except Exception as e:  # noqa: BLE001
            logger.warning("[选主] 恢复调度器 %s 失败: %s", name, e)


def _start_renewal(r, wid: str) -> None:
    """续期守护线程: 正常续租; 租约被抢/Redis 不可达 → 真停 + 自动重选。"""
    global _renewal_started
    global _renewal_started
    with _lock:
        if _renewal_started:
            return
        _renewal_started = True

    def loop():
        paused = False
        while not _stop_event.is_set():
            if _wait(RENEW_INTERVAL):
                return
            if _lease_abandoned:
                logger.warning("[选主] 已放弃租约(服务注册失败), 续期线程退出")
                with _lock:
                    _renewal_started = False
                return
            try:
                paused = _renewal_once(r, wid, paused)
            except Exception as e:  # noqa: BLE001 —— 续期线程不能死
                logger.error("[选主] 续期线程异常(继续): %s", e)
            with _lock:
                if not _acquired and not _registered:
                    _renewal_started = False
                    return

    threading.Thread(target=loop, daemon=True, name="scheduler-leader-renewal").start()


def _renewal_once(r, wid: str, paused: bool) -> bool:
    """续期一轮, 返回新的 paused 状态(独立成函数便于测试, 不依赖 10s 线程)。

    - 仍持有租约: 续期, 此前真停过则 resume;
    - 租约被抢/过期: 真停 + 立即 NX 抢回(成功即 resume);
    - Redis 不可达: 保守真停, 恢复后下一轮自动续。
    """
    global _acquired
    if _lease_abandoned:
        # 注册失败已主动释放租约: 这里既不许续期也不许抢回, 状态保持
        # won_but_unregistered(让 /health 继续报 down), 把机会让给别的 worker。
        return True
    try:
        cur = r.get(LOCK_KEY)
        if cur and cur.decode("utf-8", "replace") == wid:
            r.expire(LOCK_KEY, TTL_SECONDS)
            _acquired = True
            if paused:
                logger.warning("[选主] 租约恢复, resume 本实例调度器")
                _resume_all()
            _set_state(STATE_LEADER if (_registered or _start_hook is None)
                       else STATE_WON_UNREGISTERED)
            return False
        owner = cur.decode("utf-8", "replace") if cur else "(键已过期)"
        if not paused:
            logger.error(
                "[选主] 租约丢失(现持有者=%s), 真停本实例全部调度器", owner,
            )
            _pause_all()
        _acquired = False
        _set_state(STATE_STANDBY, owner=owner)
        # 立即尝试抢回: 键已过期且无人接手时本实例续任。
        if r.set(LOCK_KEY, wid, nx=True, ex=TTL_SECONDS):
            logger.warning("[选主] 重新取得租约, resume 本实例调度器")
            _resume_all()
            _acquired = True
            _set_state(STATE_LEADER if (_registered or _start_hook is None)
                       else STATE_WON_UNREGISTERED)
            return False
        return True
    except Exception as e:
        # Redis 不可达: 无法续租 → 租约必然过期, 保守真停。
        _acquired = False
        if not paused:
            logger.error("[选主] 续期失败(%s), 保守暂停本实例全部调度器(真停)", e)
            _pause_all()
        _set_state(STATE_FAILED, error=f"续期失败: {type(e).__name__}")
        return True
