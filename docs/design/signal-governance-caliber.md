# 信号治理口径（P2b）：参数版本 · 滚动样本外 · 前向影子 · 有无 AI 对照 · 漂移 · 生命周期

- **基线标识**：SIDA-Pro `0.11.75` + `feat/sida1212-p2b`（父分支 `feat/sida1212-p2a` @ `35a5386b`，主分支 `56f7b65d`）。
- **对象路径**：`src/core/signal_governance.py`、`src/core/signal_baseline.py`（新增 `include_daily` / `_daily_pairs`）、
  `src/web/api/signal_governance.py`、`src/web/api/decisions.py`、`src/web/migrations.py`（264–267）、
  `frontend/src/components/SignalGovernanceSection.tsx`、`frontend/src/pages/DecisionLedger.tsx`、
  `frontend/packages/api/src/decisions.ts`、`src/bootstrap/leader_services.py`（沿用 P2a 18:50 注册）。
- **覆盖范围**：审了上述文件、迁移 264–267、隔离 SQLite 与私有 PG/TimescaleDB 用例、
  真浏览器浅/深色与手机宽度下的决策账本页；**没审**：生产 TQ 全市场当日数据下的实际样本外数值、
  历史 ST/限价/排队规则、真实成交（exec 仍是模拟）、真实 AI 报告在窗口内的交集比例（上线后由生产数据体现）。

## 1. 为什么需要这一层

P2a 解决了「信号有没有α（同日同池等额基准）」，但回答不了四件事：

1. 现在跑的是**哪一版参数**，事后能不能证明当时参数没被改过；
2. 表现是**同一批样本上回看**出来的，还是参数冻结后**向前**验出来的；
3. 上新版本前能不能**只看不生效**地跑一段；
4. AI 参与选股到底比「同一候选池不用 AI」好还是差。

P2b 只做**观测与治理留痕**，不做自动生效：

- 系统不会根据漂移/影子/样本外结果自动改信号状态、权重、仓位或风控；
- 生命周期状态只能由有权限账号**发起提案 → 审批**两步变更，事件表只追加；
- 无样本（交易日/名额不足）一律 `insufficient`，数值列 NULL，不给结论。

## 2. 参数版本冻结（迁移 264）

- 键：`(signal_kind, params_hash)`。`params_hash = sha256(canonical(json))`，键排序、去空白。
- 同一参数重复冻结**返回原版本**；参数一变即新 `version`（从 1 递增）。
- `signal_param_version` 在 PG 有 `BEFORE UPDATE OR DELETE` 触发器，SQLite 有同名 `RAISE(ABORT)` 触发器：
  「冻结后不可改」是库级事实。
- 每次治理刷新会按当前代码实际生效参数为每个信号种类记一版（`frozen_by=system:governance_refresh`）。
  这是**运行账**，不是有效性背书；人工也可通过 `POST /api/decisions/signal-governance/param-versions` 显式冻结。

## 3. 滚动样本外（3 折 × 20 交易日）

- 输入：P2a `compute(include_daily=True)` 的逐日配对差（信号日篮子 − 同日同池等额基准），
  只取 `cohort=verified`；缺任一侧的交易日两侧都不计入。
- 切分：尾部 60 个配对交易日切成 3 个连续 20 日测试窗；每折要求 ≥10 日、≥30 名额，否则该折不并入。
- **真样本外的判据**：参数版本冻结日 ≤ 第一个测试窗起点（`pit_ok=1`）→ `verdict=oos`；
  否则 `verdict=retrospective`（回溯切分，页面显示「回溯切分·非PIT」），并在 `detail.reason` 写明冻结日晚于测试窗。
- 增量均值与 95% 区间按交易日聚类 bootstrap；不按信号条数算标准误。
- 因为版本是 2026-12-13 才首次冻结，上线初期所有历史窗口都是 `retrospective`；
  只有随着交易日推进、测试窗整体落在冻结日之后，才会出现 `oos`。这是刻意设计，不是缺陷。

## 4. 前向影子运行（迁移 266）

- 每个交易日 18:50（既有 leader 注册的 `decision-signal-baseline-daily`）在 P2a 刷新之后：
  1. 把当日 `decision_log` 中**严格可见**（`cohort=verified`）的信号按 `(signal_id, horizon)` 幂等登记，
     绑定当日该信号最新冻结参数版本；无冻结版本则不登记（显式计数 `no_version`）。
  2. 评估已成熟而未结算的影子行：读 TQ 前复权日线，使用与 P2a **同一个** `_day_outcome` 结算函数；
     缺所需根且未超护栏 → 保持 `pending`；超护栏 → `unknown` + 原因。绝不填 0。
- 影子表只有观测列，没有权重/仓位/风控列；`load_governance` 只读聚合，不存在「一键应用」入口。
- 聚合（kind × horizon）：`n_eval`、`pending`、`unknown`、均值 `exec_ret`、胜率；
  `n_eval < 30` 时 `verdict=insufficient`，数值为 NULL。

## 5. 同候选池「有无 AI」对照（迁移 265，`metric_kind=ai_control`）

- **同一候选来源**：AI 臂 = 系统盘前报告（`analysis_history.agent_name='premarket_outlook'`，
  `user_id IS NULL`，`status='success'`）正文潜伏表解析出的代码；无 AI 臂 = 同日 `signal_snapshots`
  中 `signal_type='ambush_candidate'` 的规则埋伏池全量等权（这是规则漏斗的实际输出，不含 AI 再选）。
- **盘前时点门禁**：复用 `resolve_report_evidence` 的 `preopen` 判定（报告完成 + 采集结束均 < 09:30），
  非盘前或时点不可证的期次整期剔除；同日多版本取最早完成的盘前版本。
- **池内配对**：AI 选出且属于同日规则池的代码进入 AI 臂；规则池全部代码进入无 AI 臂；
  AI 选出池外的只计数（`detail.outside_pool`），**不混入配对**；任一侧缺行情则整日剔除。
- 结算：与 P2a 相同（次日开盘买入、`max(n,2)` 根卖出、扣往返成本、限价未知不假设成交）。
- 聚合：日等权配对差 + 交易日聚类 95% 区间；`slots < 30` 或 `days < 20` → `insufficient`。

## 6. 漂移监测

- 近 20 个配对交易日 vs 前 20 个：`delta = mean(近) − mean(前)`。
- 标签：`stable`（|delta| < 1pp）、`watch`（≥1pp）、`drift`（≥2pp 或方向翻转且 |delta| ≥1pp）、
  `unknown`（任一段不足 10 日或 30 名额）、`insufficient`（总样本不足 40 日）。
- 只是观察标签，**不触发**任何自动降级。降级/暂停必须人工发起提案并审批。

## 7. 生命周期与审批审计（迁移 267）

- 状态：`experiment`（实验）/`observe`（观察）/`production`（正式）/`degraded`（降级）/
  `paused`（暂停）/`retired`（淘汰，终态）。
- 合法迁移矩阵见 `ALLOWED_TRANSITIONS`；非法迁移直接 400。
- 两步变更：
  1. `POST /proposals`（`manage_settings` 权限，服务端身份）写 `propose` 事件；当前状态**不变**；
     同一信号只允许一个待审批提案。
  2. `POST /proposals/{id}/approve|reject`：通过时在同一事务里校验提案基线未过期、更新当前状态、
     追加 `approve` 事件；驳回只追加 `reject` 事件，状态不变。
- `signal_lifecycle_event` 在 PG/SQLite 都有 append-only 触发器；审计里记录了发起人、
  审批人、角色、时间、原因与证据 JSON。
- 初始登记：迁移把既有 6 类系统信号登记为 `observe`，事件写明「初始登记（非审批）」——
  不把历史存量冒充审批后的正式状态。后续出现的信号在刷新时同样按 `observe` 登记。

## 8. 接口与页面

- `GET /api/decisions/signal-governance?as_of=`：所有登录账号可读；返回参数版本、样本外、漂移、
  影子、AI 对照、生命周期当前态 + 最近 50 条提案/审计。
- 写入口全部要求 `manage_settings`（实时从写库判角色），请求体里的身份字段不采信：
  - `POST /signal-governance/refresh?days=`（手动刷新，18:50 之外补跑）；
  - `POST /signal-governance/param-versions`（显式冻结参数版本）；
  - `POST /signal-governance/proposals`、`.../approve`、`.../reject`。
- 页面：决策账本页「信号治理」段（浅/深色、1440/390 宽均可用）；无权限账号只读，
  不显示发起/审批按钮；样本不足、回溯切分、影子待成熟、池外 AI 选股均显式标注。

## 9. 已知边界（不得夸大）

- `exec` 仍是模拟成交：历史 ST、涨跌停价、排队与真实资金占用未知，不能当真实交割单。
- 样本外数值在版本首次冻结前只能是回溯切分；页面会明确区分，不能拿 `retrospective` 当验证通过。
- AI 对照依赖盘前报告正文可解析且时点可证；解析失败/报告缺失的期次直接缺席，不补造。
- 影子样本从上线日起向前累积，短期内必然 `insufficient`；这是正确状态，不是故障。
- 生产 TQ 全市场数据下的实际数值、并发与耗时未在本卡验证（本卡只验证代码路径与隔离库）。
