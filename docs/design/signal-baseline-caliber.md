# 同池量化对照口径（P2a）

- **基线标识**：`origin/main` @ `56f7b65d`（v0.11.74 发布元数据）；本文描述的是在该基线上新增
  `feat/sida1212-p2a` 之后的实现。
- **审计/盘点对象（完整路径）**：
  - `src/core/signal_baseline.py`（计算主体）
  - `src/core/decision_log.py`（信号账本与回填链，**只读复用**）
  - `src/core/decision_hypothesis.py` + 迁移 261 两张表（首次可见证据）
  - `src/web/migrations.py::_m262_signal_baseline_snapshot`（快照表）
  - `src/web/api/decisions.py`（`/signal-baseline` 两个端点）
  - `src/bootstrap/leader_services.py`（18:50 刷新注册）
  - `frontend/src/components/SignalBaselineSection.tsx` + `frontend/packages/api/src/decisions.ts`
  - `tests/test_signal_baseline.py`、`tests/test_signal_baseline_api.py`、`tests/test_signal_baseline_pg.py`、
    `frontend/tests/components/signal-baseline.test.tsx`
- **覆盖范围（审了哪些 / 没审哪些）**：
  - 覆盖：`decision_log` 中全部 `signal_kind`（分类映射 + 关键词归族 + 未分类兜底）、T+1/3/5、
    `klines`(CN/1d/qfq) 全市场同池聚合、上证 `index_daily` 20 日均线环境、三档可见性 cohort、
    成本/涨跌停/T+1/不可成交/未知计数、交易日聚类区间、迁移 262 在隔离 PG 上的 DDL 与幂等 upsert。
  - **未覆盖**：`signal_snapshots`（`signal_review.py` 的旧对账表）未并入本对照；北交所/新三板与 ST 名称
    不可得导致的涨停幅度误差只做标注未实测校准；盘中实时信号（未收盘）不参与；不做仓位/收益金额口径
    （只算收益率）；不做多市场（港美股）基准；不预测方向。

## 1. 要解决的问题

`decision_log.stats()` 给的是**裸胜率**（T+n 收益 > 0 的占比）。牛市中「随便买」都赚，熊市中
「任何信号」都亏 —— 裸胜率把**大盘 β** 混进了信号贡献。要判断信号有没有增量，必须减去
**同一时间、同一批可交易标的**的无条件收益。

## 2. 四个「同」

| 维度 | 定义 | 代码落点 |
|---|---|---|
| 同日 | 基准只取信号所在交易日，不做「最近 N 日」替代 | `compute()` 逐 `day` 配对 |
| 同池 | `klines` 中 `market='CN' AND period='1d' AND adjust='qfq'`；同一套过滤：缺第 n 根 K 线 / 日历跨度超护栏 / 涨跌停不可成交 同规则 | `_iter_symbol_bars()` + `_day_outcome()` |
| 同额 | 每只标的 1 份名义金额（等权）；**每个交易日一票**：先算当日组均值，再对日取等权平均 | `_excess()` / `_pair()` |
| 同期 | 同一持有期 n ∈ {1,3,5} 个**可用** K 线（不是自然日）；gross 与基准同日同 n；exec 卖出根 `max(n,2)`（T+1） | `_day_outcome()` |

增量 = 信号日均值 − 同日同池基准日均值；配对只保留两侧同日都有值的交易日。

## 3. 两种收益口径（永不混算）

- `gross`：信号日**收盘** → 第 n 根**收盘**。与既有账本 `ret_t1/t3/t5` 同口径，用于对账；
  已知偏乐观（收盘信号不可能在收盘成交）。
- `exec`：**次日开盘**买入 → 卖出根 `max(n, 2)` 收盘卖出，扣往返成本；一字涨停买不进 / 一字跌停卖不出剔除。
  n≥2 时卖出根与 gross 相同；**n=1 时因 A 股 T+1（当日买入不能当日卖出）顺延到买入次一交易日收盘**，
  所以 n=1 的 exec 与 gross 不是同一根，只能各自与同口径基准比。这是决策相关口径。

成本默认（基点 bp = 0.01%）：单边滑点 5 + 单边佣金 2.5，卖出印花税 5 ⇒ 往返
`2×5 + 2×2.5 + 5 = 20bp`。过户费（0.001%）量级过小未计。成本可在 `compute(cost_bps=...)` 覆盖，
写入快照 `cost_bps` 列，页面显示。

## 4. 不可成交 / 未知

- `untradable_entry`：次日一根 `open == high == low` 且 `open ≥ 涨停价 − 0.011`（分位四舍五入容差）。
- `untradable_exit`：卖出根（`max(n,2)` 根）`open == high == low` 且 `open ≤ 跌停价 + 0.011`。
- 涨跌停幅度：创业板/科创板 20%、北交所 30%、其余主板 10%（`limit_rules`，显式 `is_st=False`）。
  **ST 名称不可得 ⇒ 其 5% 封板会被低估为「未涨停」**，页面/返回值已注明，属「未知」而非「已证可成交」。
- `unknown`（收益全 `None`、**绝不当 0**）包含：池内完全没有该标的 K 线（`no_symbol_bars`）、
  信号日无 K 线（`no_anchor`）、缺所需第 n 根（`no_exit_bar`）、日历跨度超护栏（`stale`/`span_guard`）、
  账本 `outcome_state='suspended_gap'`（**与 `decision_log.stats()` 同口径剔除**，并在 `note` 里报剔除行数）。
  任何一条都不静默丢行。

## 5. 不确定性：按交易日聚类

同一天几十只票共享同一波大盘与题材冲击，**按样本条数算标准误会把 n 虚高几十倍**。因此：

- 先算每个交易日的配对差 Δd = 信号日均值 − 同日池均值；
- 对 Δd 序列做有放回 bootstrap（默认 1000 次，种子 = `sha256(kind|cohort|horizon|field|as_of)` 前 12 位），
  取 2.5% / 97.5% 分位为 95% 区间；
- 配对交易日 < `MIN_DAYS`（20）或信号行 < `MIN_SAMPLE`（30）⇒ 指标与区间一律 `None`，
  只报样本量与原因。

页面在区间跨 0 时显式标注「跨 0」，不把不显著说成有效。

## 6. 严格可见性与历史隔离（三档，永不合并）

| cohort | 判定 | 用途 |
|---|---|---|
| `verified` | `decision_hypothesis.first_seen_at` 可识别且**不晚于信号日**，`first_seen_state ∈ {exact, date_only}` | **唯一主结论** |
| `recorded_same_day` | 无首次可见证据，但账本 `created_at` 与信号日同天 | 隔离参考（「同日留痕，可见时刻未证」） |
| `unverified` | 其余（含归属不可证的历史行） | 隔离，不并入任何结论 |

首次可见**晚于**信号日 ⇒ 属事后才看见（前视），一律不算 `verified`。
三档在 `signal_baseline_snapshot` 里是**不同的行**（唯一键含 `cohort`），任何读取路径都不可能合并。

## 7. 环境分层

- `regime`：账本 `regime` 列（冰点/修复/发酵/高潮/退潮/unknown），逐层重算配对增量；
- `env`：`index_daily`(code=000001, CN) 收盘 vs 20 日均线 + 20 日均线斜率 ⇒ up/down/range；
  指数历史不足或缺失 ⇒ `unknown`（不猜）。
- 分层同样要求该层样本行 ≥ 30 且配对交易日 ≥ 20，否则 `insufficient=true`、增量 `None`。

## 8. 落库与调度

- 表：`signal_baseline_snapshot`（迁移 262），唯一键 `(as_of_date, signal_kind, cohort, horizon)`，
  `UPDATE → INSERT` 幂等（同快照日重跑只更新，不堆行）。
- 调度：交易日 **18:50**（`decision-signal-baseline-daily`），在决策回填 18:35 与假设到期扫描 18:40
  之后，保证当日 K 线与 T+n 回填已就绪；非交易日跳过；`daily_job` 永不抛异常。
- 手动：`POST /api/decisions/signal-baseline/refresh`（管理员）。
- 读取：`GET /api/decisions/signal-baseline`（登录用户；只读快照，不现算全市场）。

## 9. 已知边界（不要当成能力）

1. 基准是**等权全池**，不是市值加权/指数基准；指数对比是环境分层，不是基准本身。
2. `gross` 口径收盘买入不可执行，只用于与既有账本对账。
3. ST 名称缺失导致其涨停幅度按非 ST 计算（见 §4）。
4. 停牌跨期用**日历护栏**近似（不是交易日历精确跨度）；超护栏样本记 `stale` 并剔除。
5. 只算收益率，不算资金曲线、仓位与冲击成本（大资金滑点会高于 5bp 假设）。
6. 严格可见样本需要 `decision_hypothesis` 有首次证据；历史存量行不会自动变成 `verified`。
7. `exec` 的 n=1 因 T+1 顺延一根，与 `gross` 的 n=1 不是同一退出根；跨口径直接比较会混入一天行情，
   页面/接口分别展示，不合并成单一「超额收益」。
