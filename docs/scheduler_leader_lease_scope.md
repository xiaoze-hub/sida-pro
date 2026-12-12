# 调度器选主：哪些服务随租约启停、哪些常驻（2026-12-12 P0 补）

- **基线**：`origin/main` @ `13329efd`（VERSION `0.11.69`，2026-12-12）。本文描述的是**该基线上补完
  standby 接手**之后的行为；涉及改动的文件见下。
- **对象路径**：
  - `src/core/scheduler_leader.py`（租约、状态机、standby 重抢、续期/真停）
  - `src/bootstrap/startup.py`（lifespan：常驻服务 + 选主接线）
  - `src/bootstrap/leader_services.py`（从 startup 抽出的"抢到租约才注册"的可重入函数）
  - `src/web/api/health.py`、`src/web/api/market_facts.py`、`src/web/api/system_status.py`（状态投影）
  - 测试：`tests/test_scheduler_leader_standby_takeover.py`、`tests/test_scheduler_leader_health_visibility.py`、
    `tests/test_leader_services_reentry.py`、`tests/test_scheduler_leader_takeover_pg.py`
- **覆盖**：上述 6 个文件里**所有**在本轮被移动或改写的注册块（`if _leader_ok:` 全量 1370 行）逐项归类；
  状态投影 3 处；反例 9 条 + 真 PG/APScheduler 1 条。
  **未覆盖**：前端读取 `/api/health`、`/api/system/status` 的 UI 展示（本轮不动前端）；微信 BOT 内部
  重试/去重逻辑本身（只改"是否启动"）；未在真实 Redis 上跑（选主单测一律假 Redis，见下）；生产部署
  与发版由后续发布卡统一执行。

## 1. 判定口径

判据只有一条：**这段代码是否会产生"对外副作用"（发消息/写业务表/调外部额度）**，且它是否被
`APScheduler` 或长轮询驱动。

- 会 → 必须**随租约启停**（任一时刻只允许一个 worker 执行）。
- 不会（只服务本进程自己的连接/请求）→ 可以常驻，且常驻更正确。

## 2. 随租约启停（`leader_services.start_leader_services`，全进程只注册一次）

| 组件 | 驱动 | 重复执行的后果 |
| --- | --- | --- |
| `AgentScheduler`（`rt.scheduler`）+ 其 40+ 个 `add_job` | APScheduler | 定时 Agent 双跑（LLM 费用翻倍）、通知重复、撮合双份 |
| `PriceAlertScheduler` | APScheduler | 同一条价格提醒推两遍 |
| `PaperTradingScheduler` | APScheduler | 模拟盘撮合双份、持仓/收益被写两次 |
| `ContextMaintenanceScheduler` | APScheduler | 上下文快照/结论重复落库 |
| `ReportScheduler` + 竞价异动 / 情绪周期 / 预缓存 / 分价归档 cron | APScheduler | 报告重复生成+重复推送 |
| `KlineBackfillScheduler` | APScheduler | 重复拉数、上游限流 |
| `TqSentimentScheduler` / `TqFormulaSignalScheduler` | APScheduler | TQ 客户端进程被压死（它只有一个） |
| `MarketBreadthScheduler` / `BoardAnomalyScheduler` / `NationalTeamScheduler` | APScheduler | 同日重复写序列 |
| `DecisionPrecomputeScheduler` / `LayerPrecomputeScheduler` | APScheduler | 重复批算（网络+LLM 成本） |
| `L2TicksScheduler`、封单采样、妖股因子、龙虎榜回填、更多 info、DDE、盘口、分钟 K、快照行情、两融、ETF、信号复盘、决策账本、期货/宽度/情绪自检、口径留痕、跨源标定、题材情绪、连板梯队等挂在 `rt.scheduler` 上的 job | APScheduler | 同上（重复写库/重复推送/重复烧钱） |
| **微信数智分析 BOT**（`wechat_bot_worker` 长轮询） | asyncio 长任务 | 同一条微信消息被两个进程各回一次（用户可见事故） |

## 3. 常驻（`startup._start_resident_services`，每个 worker 都要有）

| 组件 | 为什么常驻 |
| --- | --- |
| `rt._kline_oneoff_loop` | 请求线程里的一次性回填（加自选后 60s 补 K 线）要靠它跨线程调度；standby worker 也得能服务自己的请求 |
| WS Hub `attach_event_loop` + `install_pubsub_listener` | 推送是**按进程**投递给连在本 worker 上的浏览器；只有 leader 装 = standby 上的客户端收不到任何实时消息。每个客户端只连一个 worker，**多 worker 各装一份不会重复推送** |
| `close_watchdog`（收盘数据看门狗） | 只读主库判定当日是否收齐并告警，幂等、不写业务数据；它的存在意义正是"调度器整体没跑时仍然告警" |
| 启动期的认证初始化 / 种子 / 数据源对账 / 股票列表缓存刷新 | 每个 worker 各自需要，幂等 |

## 4. 状态机与可见性（`leader_state()`）

| 状态 | 含义 | `/api/health` scheduler 段 | 允许执行定时任务 |
| --- | --- | --- | --- |
| `init` | 还没选主（启动中/初始化失败） | `down`（翻 overall） | 否 |
| `leader` | 持租约 + 服务已注册 + 调度器在跑 | `ok`（≥2 个调度器在跑） / `degraded`（租约在手但没起来，翻 overall） | 是 |
| `standby` | 合法让位，正在周期重抢 | **`standby`（不是 ok）**，note 写明租约持有者与重抢状态 | 否 |
| `failed` | 选主失败 / Redis 不可用（fail-closed） | `down`（翻 overall） | 否 |
| `won_but_unregistered` | 抢到租约但 leader 服务注册失败（等于没跑） | `down`（翻 overall），note 带失败原因 | 否 |

`/api/market-facts/health-layers` 的 `service.checks.scheduler_leader` 同口径：`leader→ok`、
`standby→standby`（服务层整体 `degraded`，不阻塞决策层）、`failed/won_but_unregistered→down`。
Prometheus 组件指标 `sida_health_component_status{component="scheduler_leader"}` 只在能判定的状态打点：
`leader`→1，`failed`/`won_but_unregistered`→0，`standby` 不打点（合法让位不该触发
`SidaSchedulerLeaderDown`）。

## 5. 接手时延与"不重复推送"

- 租约 `SET NX EX 30`，续期 10s；standby 每 30s + 0~6s jitter 重抢（Redis 故障时退避到 120s）。
- 上界：`TTL 30s + 30s + 6s = 66s`（`TAKEOVER_SLA_SECONDS`，`/health` 直接回显该值）。
  实测（假时钟，见 `test_standby_takes_over_within_sla`）：35.3s；真 PG + 真 APScheduler
  （TTL 缩到 2s，见 `test_scheduler_leader_takeover_pg.py`）：2.16s。
- 为什么不会重复推送：
  1. `SET NX` 不可能两个进程同时成功 → 同一时刻只有一个 leader；
  2. 抢到租约后必须**注册成功**才算 leader，注册失败立即释放租约（`won_but_unregistered`），
     不会出现"两个都在跑"或"占着锁没人跑"；
  3. 切换只做 `pause()`/`resume()`，不补跑历史触发（APScheduler 新建的 cron 不回填错过的时点），
     所以接手时不会把交接窗口内的任务重放一遍；
  4. 通知侧还有 `NotifyPolicy` 的 dedupe TTL 兜底。

## 6. 运维口子（环境变量）

| 变量 | 作用 |
| --- | --- |
| `SIDA_ENABLE_SCHEDULERS=1` | 强制本进程当 leader（旧部署兼容；**多 worker 时会造成双跑，只在单实例用**） |
| `SIDA_ENABLE_SCHEDULERS=0` | 强制不启调度、也不进选主 |
| `SIDA_SCHEDULER_SINGLE_INSTANCE=1` | 单实例部署跳过 Redis 选主 |
| `SIDA_SCHEDULER_STANDBY_TAKEOVER=0` | 关掉 standby 周期重抢（**只在排障时临时用：关掉后 leader 死掉没人接手**，默认开） |
