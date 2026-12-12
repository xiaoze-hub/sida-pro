# 同池量化对照（P2a，signal_baseline/v2）

- 基线：`origin/main@56f7b65d`（v0.11.74）；功能分支 `feat/sida1212-p2a`，计算实现至 `2bbeb033`。
- 对象：`src/core/signal_baseline.py`、`src/core/signal_pool.py`、`src/core/decision_log.py`、`src/core/decision_hypothesis.py`、`src/core/resonance_scan.py`、`src/core/market_scan.py`、`src/core/demon_factors.py`、`src/web/migrations.py`、`src/bootstrap/leader_services.py`、`src/web/api/decisions.py`、`frontend/packages/api/src/decisions.ts`、`frontend/src/pages/DecisionLedger.tsx`、`frontend/src/components/SignalBaselineSection.tsx`。
- 范围：系统信号分类、严格首见、交易日对账、冻结名单、聚合快照及决策账本。未覆盖旧 `signal_snapshots`、个人成交、券商执行、历史逐日限价核证、样本外有效性与生产验收。

## 哪些信号可以比较

账本按 `signal_kind` 分类，先查映射，再按关键词，最后归入未分类。分类不代表具备可比样本。现有冻结入口是系统共振 `resonance3`、GS 交叉 `gs_cross`、妖股因子 `demon_pool`。候选集合是该次扫描的实际范围（含增量批次），不等于全市场。其他类型或没有冻结记录的历史信号只展示覆盖和缺口，不从事后存活行情重建名单。

1. `verified` 只认可系统假设和系统首条事件，要求来源、算法、运行、池版本、首见、摘要、信号日数据及账本内容匹配，时间带时区且落在上海当日收盘后、不在未来。仅日期、个人或未知范围、后续修订版不能抬级。这里验证的是系统留痕，不证明供应商历史数据从未修订。
2. 首见未证但账本同日创建的归 `recorded_same_day`，其余归 `unverified`。两档单列，不产生配对增量。三档不能合并为可信成绩。
3. **首见通过还不够**。迁移 263 的 `signal_candidate_pool` 只追加，保留同日同类首批候选、入选名单、名额 K、时间与版本。核对名单指纹、批次、时刻、全部入选标的和名额；任一不符或剩余不足 K，整日不可核验。不得以个人池或事后行情补位。

## 配对与分母

取行情前，按 `baseline-v2|日期|信号类型|池版本|代码` 的 SHA-256 排序，从未入选成员无放回取 K 只。不同持有期复用同一对照；每只名义金额相同。任一侧缺一只，该日该口径整组不参与，不重抽。`match.planned_slots` 是可核验计划名额，`paired_slots` 是模拟执行两侧均完整的名额。`n_rows` 为原账本行，单侧有行情不等于配对成功。`market_reference` 是行情覆盖范围内的毛收益背景，不参与配对。

每个交易日分别求两组均值，再求日差的等权平均。收益为百分比，胜率增量用百分点。按交易日有放回重采样（默认 1000 次），给出 95% 区间；不按股票行独立抽样。区间不覆盖重新选择对照的变动，也不消除跨日持有期重叠。默认少于 30 个模拟执行配对名额或 20 个配对日不报增量；不能用毛收益天数替代。情绪周期和上证 20 日均线位置、斜率分别分层，各层独立验样本，指数缺日或不足记未知。

## 日线与模拟执行

仅用 TQ 前复权 CN 日线，按上海交易日匹配，收盘前不取当日柱。重复、坏柱、零量、缺交易日或跨度超护栏不顺延，不用零收益替代。账本标记缺锚点或停牌跨期的信号单列为未知。

- `gross`：信号日收盘至第 n 个交易日收盘（n=1、3、5），只用于对账。
- `exec`：次交易日开盘模拟买入，第 `max(n,2)` 个交易日收盘卖出。T+1 不能当天卖出，故 n=1 与毛收益的退出日不同。默认往返 20bp（滑点 5bp × 2、佣金 2.5bp × 2、卖出印花税 5bp），不含过户费与额外市场冲击。按持有收益观察，卖出信号不等于做空。
- MAE：入场至退出期间最低价相对入场开盘价的变化率，逐标的计算后按同一配对日口径聚合，不是组合最大回撤。
- 前复权 OHLC 不能核实历史 ST、除权参考价、涨跌停价或排队成交。开盘等于最高或退出收盘等于最低时，执行记未知；逆向一字另列模拟买不进或卖不出，属于上述未知的子集，不能相加。信号、对照同规则。可模拟不代表实际成交。

## 运行与验证

迁移 262 `signal_baseline_snapshot` 按日期、种类、可见性档和期限唯一。同日写入在一个事务内切换版本，旧分组失效；读取仅认当前算法。选主后注册上海交易日 18:50 任务，晚于计划回填时间不等于数据已齐。错过宽限期可能跳过；登录用户 `GET /api/decisions/signal-baseline` 只读聚合，页面重读不触发计算。管理员可 `POST /api/decisions/signal-baseline/refresh` 重算。

回归：`tests/test_signal_baseline.py`、`tests/test_signal_baseline_api.py`、`tests/test_signal_baseline_pg.py`、`frontend/tests/components/signal-baseline.test.tsx`。PG 用 `SIDA_BASELINE_PRIVATE_PG=1` 启动私有临时实例，另加 `SIDA_BASELINE_TIMESCALE=1` 验 hypertable。事务回退验证新增表撤销且旧账本保留；上线前仍须独立备份和恢复校验，不对生产表做删除式回退。
