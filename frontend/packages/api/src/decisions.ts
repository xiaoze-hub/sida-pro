/**
 * 决策账本 API 客户端(B6 前端 / 设计稿 v3.0 §八「新增能力」)。
 *
 * 后端契约(2026-09-18, v175 `decision_log`):
 *  · `GET /api/decisions/stats?days&min_sample` —— 按信号类型统计 T+1/3/5 命中率。
 *    **样本不足时 `hit_rate` 为 null 且 `insufficient=true`** —— 页面必须显示"样本不足",
 *    不许把 null 当 0 或自己算百分比(诚实口径)。
 *  · `GET /api/decisions/log?kind&limit` —— 信号明细(当时价格 + 证据快照 + 回填状态)。
 *    `ret/hit` 为 null 表示"还没回填"(需要未来的 K 线才算得出来), 不是 0。
 */
import { fetchAPI } from './client'

/** 单个时间档(T+1 / T+3 / T+5)的统计。 */
export interface DecisionHorizon {
  /** 已回填样本数(**只算有真实结果的行**, 未回填不进分母) */
  n: number
  /** 命中率; 样本不足或尚无样本时为 null */
  hit_rate: number | null
  /** true = 不给数字(页面显示"样本不足") */
  insufficient: boolean
  /** 为什么不给(空串=可以给) */
  note: string
}

export interface DecisionStatsRow {
  signal_kind: string
  n_total: number
  horizons: Record<'t1' | 't3' | 't5', DecisionHorizon>
}

export interface DecisionStatsResponse {
  since: string
  min_sample: number
  rows: DecisionStatsRow[]
  note: string
}

/** 一条信号明细。 */
export interface DecisionLogItem {
  signal_kind: string
  symbol: string
  /**
   * 标的名称(2026-10-21 后端新增; **老数据/老后端没有该字段**)。
   * 展示层用 `<StockLabel name={...}>`: 空则回退成只显示代码, 不写占位符。
   */
  name?: string | null
  trade_date: string
  /** 信号产生时的价格(元); **null = 当时没取到价, 不是 0** */
  price_at_signal: number | null
  /** 当时证据快照(JSON 字符串, 便于回放"凭什么出这个信号") */
  context: string
  source: string
  outcomes: Record<'t1' | 't3' | 't5', { ret: number | null; hit: boolean | null }>
  /** 回填时间; null = 尚未回填 */
  filled_at: string | null
}

export interface DecisionLogResponse {
  count: number
  /** 过滤后总行数(供翻页; 旧后端无此字段时回退 count) */
  total?: number
  offset?: number
  limit?: number
  has_more?: boolean
  items: DecisionLogItem[]
  note: string
}

/** 回测单个共振态聚合(可实现口径 close_to_close)。 */
export interface BacktestPhaseAgg {
  count: number
  win_rate: number | null
  profit_ratio: number | null
  avg_gain: number | null
  avg_loss: number | null
  basis?: string
  /** 路径极值(仅统计参考, 不可交易) */
  path_max_gain_avg: number | null
  path_max_loss_avg: number | null
}

export interface DecisionBacktestResponse {
  /** false = 未跑出结果(缺股票池/计算失败), 页面显式标注, 不编造 */
  available: boolean
  error?: string
  params: Record<string, unknown>
  /** 口径标记: 双指标(缺资金维) / 三指标(资金=OHLC对照项) —— 必须透传到 UI */
  basis: string
  sample: { symbols: number; signals: number }
  by_phase?: Record<string, BacktestPhaseAgg>
  /** 官方 2024.10-2025.10 基准(仅对照, 不同口径不可直接比优劣) */
  official?: Record<string, { win_rate: number; pl_ratio: number }>
  generated_at?: string
  note: string
}

/** 入场候选后验一行(horizon×来源)。 */
export interface EntryOutcomeRow {
  horizon_days: number
  source: string
  source_label: string
  total: number
  wins: number
  /** 样本不足(min_sample)时为 null —— 不给小样本算出的百分比 */
  win_rate: number | null
  avg_return_pct: number | null
  insufficient: boolean
  min_sample: number
}

export interface EntryOutcomesResponse {
  window_days: number
  min_sample: number
  available: boolean
  error?: string
  rows: EntryOutcomeRow[]
  total_samples?: number
  note: string
}

/** 信号对账(批次D)单个时间档。 */
export interface SignalHorizonStat {
  n: number
  win_rate: number | null
  avg_pct: number | null
}

export interface SignalHitRateResponse {
  days: number
  by_type: Record<
    string,
    {
      t1: SignalHorizonStat
      t5: SignalHorizonStat
      /** 官方基准对照(resonance; 样本足够时才由后端附带) */
      official_benchmark?: { win_rate: number; pl_ratio: number; note: string }
    }
  >
}

/** 命中率统计(样本不足时不返回数字, 由调用方如实展示)。 */
export function fetchDecisionStats(days = 180, minSample = 30) {
  return fetchAPI<DecisionStatsResponse>(
    `/decisions/stats?days=${days}&min_sample=${minSample}`,
    { cacheMode: 'reload' },
  )
}

/** 信号明细(kind 省略 = 全部类型); 支持 offset/日期过滤分页。 */
export function fetchDecisionLog(
  kind?: string,
  limit = 100,
  offset = 0,
  startDate?: string,
  endDate?: string,
) {
  const q = new URLSearchParams({ limit: String(limit), offset: String(offset) })
  if (kind) q.set('kind', kind)
  if (startDate) q.set('start_date', startDate)
  if (endDate) q.set('end_date', endDate)
  return fetchAPI<DecisionLogResponse>(`/decisions/log?${q.toString()}`, { cacheMode: 'reload' })
}

/**
 * 三指标共振回测(P2-1)。缺股票池/计算失败后端显式 `available=false`(永不 500), 页面须如实标注。
 * 默认 `fundSource` 空 = 双指标(缺资金维) —— 与官方四态不可直接比较, `basis` 标记必须上屏。
 */
export function fetchDecisionBacktest(params: {
  symbols: string
  startDate?: string
  endDate?: string
  holdDays?: number
  successPct?: number
  fundSource?: string
  activityLine?: number
  maxSymbols?: number
}) {
  const q = new URLSearchParams({ symbols: params.symbols })
  if (params.startDate) q.set('start_date', params.startDate)
  if (params.endDate) q.set('end_date', params.endDate)
  if (params.holdDays != null) q.set('hold_days', String(params.holdDays))
  if (params.successPct != null) q.set('success_pct', String(params.successPct))
  if (params.fundSource) q.set('fund_source', params.fundSource)
  if (params.activityLine != null) q.set('activity_line', String(params.activityLine))
  if (params.maxSymbols != null) q.set('max_symbols', String(params.maxSymbols))
  return fetchAPI<DecisionBacktestResponse>(`/decisions/backtest?${q.toString()}`, { cacheMode: 'reload' })
}

/** 入场候选后验(P2-3): 按 horizon×来源给胜率; 样本不足 `insufficient=true`(不给数字)。 */
export function fetchEntryOutcomes(days = 30, minSample = 20) {
  const q = new URLSearchParams({ days: String(days), min_sample: String(minSample) })
  return fetchAPI<EntryOutcomesResponse>(`/decisions/entry-outcomes?${q.toString()}`, { cacheMode: 'reload' })
}

/** 信号对账(批次D): 按信号类型 T+1/T+5 胜率; resonance 附官方基准对照。 */
export function fetchSignalHitRate(signalType?: string, days = 30) {
  const q = new URLSearchParams({ days: String(days) })
  if (signalType) q.set('signal_type', signalType)
  return fetchAPI<SignalHitRateResponse>(`/signals/hit-rate?${q.toString()}`, { cacheMode: 'reload' })
}

/** 自选池信号质量: 单个时间档(与 DecisionHorizon 同口径: 样本不足不给数字)。 */
export interface WatchlistQualityHorizon {
  n: number
  hit_rate: number | null
  insufficient: boolean
  note: string
}

export interface WatchlistQualitySymbolRow {
  symbol: string
  n_total: number
  horizons: Record<'t1' | 't3' | 't5', WatchlistQualityHorizon>
}

export interface WatchlistQualityRegimeBucket {
  regime: string
  label: string
  n_total: number
  horizons: Record<'t1' | 't3' | 't5', WatchlistQualityHorizon>
}

export interface WatchlistQualitySignal {
  signal_kind: string
  n_total: number
  symbols_count: number
  horizons: Record<'t1' | 't3' | 't5', WatchlistQualityHorizon>
  by_symbol: WatchlistQualitySymbolRow[]
  regime_buckets: WatchlistQualityRegimeBucket[]
  /** 如『该信号仅在发酵期样本足够』; 无定论为空串 */
  regime_note: string
}

export interface WatchlistSignalQualityResponse {
  /** false = 无法隔离/自选为空/查询失败(带 error) */
  available: boolean
  user_id: string
  days: number
  min_sample: number
  symbols_count: number
  signals: WatchlistQualitySignal[]
  error?: string
  note: string
}

/** 自选池专属信号质量(2026-10-11 ②): 按 user_id 隔离的账本聚合, 只陈述实测。 */
export function fetchWatchlistSignalQuality(days = 180, minSample = 30) {
  const q = new URLSearchParams({ days: String(days), min_sample: String(minSample) })
  return fetchAPI<WatchlistSignalQualityResponse>(
    `/decisions/watchlist-signal-quality?${q.toString()}`,
    { cacheMode: 'reload' },
  )
}

/** 同池基准增量(P2a): 现有信号 vs 同日同池等权基准的配对增量。 */
export interface SignalBaselineStratum {
  dimension: 'regime' | 'env'
  key: string
  label: string
  n_rows: number
  n_days: number
  /** 该层内的配对增量(pp/%), 样本不足为 null */
  excess_ret_pct: number | null
  insufficient: boolean
}

export interface SignalBaselineCaliber {
  n?: number
  win_rate: number | null
  avg_ret_pct: number | null
  mae_pct?: number | null
  baseline_win_rate: number | null
  baseline_avg_ret_pct: number | null
  baseline_mae_pct?: number | null
  excess_win_pp: number | null
  excess_ret_pct: number | null
  excess_mae_pp?: number | null
  excess_win_ci?: [number | null, number | null]
  excess_ret_ci?: [number | null, number | null]
  n_days?: number
}

export interface SignalBaselineItem {
  category_label?: string
  n_rows?: number
  match?: {
    planned_slots: number
    paired_slots: number
    unverified_days: number
    control_unknown: number
    control_entry: number
    control_exit: number
  }
  market_reference?: { n_days: number; gross_avg_ret_pct: number | null }
  signal_kind: string
  category: string
  cohort: 'verified' | 'recorded_same_day' | 'unverified' | string
  cohort_label: string
  horizon: number
  n_signal: number
  n_days: number
  insufficient: boolean
  note: string
  cost_bps: number | null
  /** 可执行口径: 次日开盘买入 → 第 n 根收盘卖出, 扣成本, 剔除涨跌停不可成交 */
  exec: SignalBaselineCaliber
  /** 账本口径: 信号日收盘 → 第 n 根收盘 */
  gross: SignalBaselineCaliber
  tradability: { untradable_entry: number; untradable_exit: number; unknown: number }
  strata: SignalBaselineStratum[]
}

export interface SignalBaselineResponse {
  available: boolean
  reason?: string | null
  as_of_date?: string
  window_days?: number | null
  cost_bps?: number | null
  baseline_mode?: string
  universe_size?: number
  cohorts?: Record<string, number>
  cohort_labels?: Record<string, string>
  items: SignalBaselineItem[]
  note?: string
}

/** 同池基准增量快照(只读; 交易日 18:50 刷新)。 */
export function fetchSignalBaseline(asOf?: string) {
  const q = new URLSearchParams()
  if (asOf) q.set('as_of', asOf)
  const qs = q.toString()
  return fetchAPI<SignalBaselineResponse>(`/decisions/signal-baseline${qs ? '?' + qs : ''}`, {
    cacheMode: 'reload',
  })
}

/** 决策阈值只读快照一项(数智决策 P1-3 可配置化)。 */
export interface DecisionThresholdItem {
  key: string
  /** 中文名(生命线/强势线/大牛线) */
  label: string
  /** 当前生效值 */
  value: number
  /** 来源: default=内置默认 / env=环境变量覆盖 */
  source: 'default' | 'env'
  /** 内置默认值(未覆盖时的值) */
  default: number
  /** 覆盖用的环境变量名(如 SIDA_THRESHOLD_STRONG_LINE) */
  env: string
}

export interface DecisionThresholdsResponse {
  items: DecisionThresholdItem[]
  note: string
}

/** 决策阈值只读快照(当前生效值 + 来源); 无写入口。 */
export function fetchDecisionThresholds() {
  return fetchAPI<DecisionThresholdsResponse>('/decisions/thresholds', { cacheMode: 'reload' })
}

/**
 * 盘前分析账(2026-11-11): `GET /api/decisions/premarket?days&max_rows`。
 *
 * 把盘前报告里「事件驱动前瞻(双轨制)·潜伏表」解析成结构化行, 挂**真实**信号与事后表现。
 * 诚实边界(前端只透传):
 *  · `parsed=false` = 该期报告里解析不到潜伏表 → **不补标的**, 页面明说;
 *  · `signals.demon` / `signals.price` 为 null = 该项取不到数据 → 页面显示「无数据」, **不补 0**;
 *  · `outcome.t0/t1/t3` 为 null = 该交易日无 K 线(停牌/休市) → `--`, 不推算;
 *  · `stop_breached` 只在止损列写了具体价位(`stop_price != null`)时才有意义, 且是**收盘价**口径。
 */
export interface PremarketDemonSignal {
  /** 股性因子分(0~100); null = 取不到 */
  score: number | null
  grade: string | null
  /** 近期封板次数 */
  n_sealed: number | null
  max_streak: number | null
  /** 参与度描述文本 */
  participation: string | null
  /** 因子快照日; null = 无有效快照日(该行不会被展示) */
  factor_date: string | null
}

export interface PremarketPriceSignal {
  /** 盘前口径: 报告日**之前**最后一个交易日的收盘价, 不是报告日收盘 */
  close: number | null
  /** close 对应的真实交易日(YYYY-MM-DD); 页面必须展示, 别让人以为是报告日收盘 */
  close_date: string | null
  /** 当日涨跌(%) */
  pct: number | null
  limit_up_streak: number | null
  /** 20 日涨跌(%); 不足 21 根收盘 → null(不拿短窗口冒充) */
  pct_20d: number | null
  /** 距 20 日最高(%) —— 负数=在最高点下方; 不足 21 根收盘 → null */
  from_20d_high: number | null
  /** 口径/缺数原因(如「盘前口径: 截至 X 收盘」/「20日指标需≥21根收盘」) */
  note: string | null
}

export interface PremarketOutcome {
  /** 当日涨跌(%) / T+1 / T+3 —— 收盘价口径; null = 无 K 线, 不推算 */
  t0: number | null
  t1: number | null
  t3: number | null
  /** 收盘价是否跌破止损价; null = 止损没写具体价位(条件式, 无法判定) */
  stop_breached: boolean | null
  note: string | null
}

export interface PremarketRow {
  code: string
  name: string
  /** 弱化小标签(如「妖股先锋·极妖」) */
  tags: string[]
  event: string
  sector: string
  logic: string
  strength: string
  /** 埋伏方式(回调埋伏 / 首板回踩…) */
  method: string
  /** 批次(首批1/3…) */
  batch: string
  /** 止损原文 */
  stop: string
  /** 止损原文里能解析出的**具体价位**; null = 条件式(跌破10日线之类), 不能算是否触及 */
  stop_price: number | null
  target: string
  falsify: string
  signals: {
    demon: PremarketDemonSignal | null
    price: PremarketPriceSignal | null
    /** 股性因子为什么不可用(无生成时冻结凭证 / 快照日无法证明盘前可见) */
    demon_note: string | null
    /**
     * 历史未验证快照(2026-11-12 审计): 报告自己存了冻结快照, 但证明不了盘前可得。
     * 只作历史展示、**不纳入成绩**; 与 `demon`(可验证盘前信号) 严格分开, 不得冒充盘前。
     */
    demon_historical?: PremarketDemonSignal | null
  }
  outcome: PremarketOutcome
}

/** 盘前时点证据: 这一期报告的信号到底用了哪天的数据。 */
export interface PremarketPit {
  /** 价格截断上界: 只用 trade_date < price_before 的收盘 */
  price_before: string
  /** 实际用到的真实收盘日(可多只) */
  price_close_dates: string[]
  /** 股性因子时点上界 */
  demon_before: string
  /** true = 该期有可验证的生成时冻结因子快照(采样时点在盘前) */
  demon_evidence: boolean
  /** 冻结快照的采样时点(带时区 ISO); null = 无凭证/不可验证 */
  demon_frozen_at: string | null
  /** 无凭证/不可用的原因 */
  demon_reason: string | null
  /** 冻结快照里最大快照日 */
  demon_asof: string | null
  /** 凭证的可核验来源描述(表/选择器/过滤); null = 无 */
  demon_source: string | null
  /** 追加式凭证的同日条数(重跑只增不减) */
  evidence_rows: number
  /**
   * 这一期绑定的是哪一次运行(2026-11-12 P0)。同日可能有系统版/本人版/多次重跑,
   * 只有与正文 `run_trace_id` 相同、归属也相同的凭证才参与对账; null = 旧记录未绑定。
   */
  run_trace_id?: string | null
  /** 正文归属: user=本人, system=系统调度(user_id NULL) */
  record_scope?: 'user' | 'system' | null
  /** 与本期绑定的凭证条数(0 = 无凭证可对账, 不按日期回退) */
  evidence_matched?: number
  /** 凭证来源: appended=追加式凭证表, raw_data=该报告自己 raw_data 的冻结副本 */
  evidence_source_kind?: 'appended' | 'raw_data' | null
  /** 为什么没法绑定/为什么按 unknown(给运维复核用) */
  binding_reason?: string | null
  /** 整份报告生成完成时刻(带时区); null = 不可证明 */
  report_completed_at?: string | null
  /** 数据采集结束时刻(带时区); null = 不可证明 */
  collection_finished_at?: string | null
  /** 报告级盘前门槛的判定说明(09:30 边界/自相矛盾等) */
  gate_reason?: string | null
  /** 同日其它版本(系统/本人/重跑), 只供复核, 不参与本期对账 */
  candidates?: {
    record_id: number | null
    run_trace_id: string | null
    scope: 'user' | 'system' | null
    preopen: boolean | null
    report_completed_at: string | null
    generated_at: string | null
  }[]
  /** true=已证明盘前; false=盘后重跑; null=旧记录时点不可证明 */
  preopen: boolean | null
  /** 真实采样完成时刻(带时区 ISO); null = 时点不可证明 */
  generated_at: string | null
  /** 有可用股性因子的行数 / 不可用行数 */
  demon_available: number
  demon_unavailable: number
  /** 历史未验证快照的行数(展示但明确不纳入成绩; 0 = 无) */
  demon_unverified?: number
  /** 历史未验证的原因说明 */
  demon_unverified_reason?: string | null
}

export interface PremarketItem {
  /** 报告交易日 YYYY-MM-DD */
  date: string
  record_id: number | null
  /** 这一期绑定的运行 trace(与凭证严格相等); null = 旧记录未绑定 */
  run_trace_id?: string | null
  /** 正文归属(user/system) */
  record_scope?: 'user' | 'system' | null
  title: string
  quality: 'ok' | 'suspect'
  /** false = 该期报告未解析到潜伏表(rows 必为空, 不补标的) */
  parsed: boolean
  row_count: number
  /** 该期能否作为「当日盘前候选」对账(只有 preopen=true 才行) */
  premarket_eligible: boolean
  /** 盘前/非盘前/不可证明 */
  preopen: boolean | null
  /** 真实采样完成时刻(带时区 ISO); null = 时点不可证明 */
  generated_at: string | null
  /** 整份报告生成完成时刻(带时区); null = 不可证明。盘前门槛看这个 + 采集结束时刻 */
  report_completed_at?: string | null
  /** 数据采集结束时刻(带时区) */
  collection_finished_at?: string | null
  /** 盘前/事后时点证据 */
  pit: PremarketPit
  summary: {
    rows: number
    /** 当日有 K 线的行数 / 其中上涨行数 */
    t0_scored: number
    t0_up: number
    t1_scored: number
    t1_up: number
  }
  rows: PremarketRow[]
}

export interface PremarketLedgerResponse {
  /** false = 最近 N 期没有成功的盘前分析记录(页面明说「暂无」, 不用空表冒充) */
  available: boolean
  days: number
  as_of: string
  items: PremarketItem[]
  note: string
  error?: string
}

/** 盘前分析账: 最近 N 期潜伏表 + 真实信号 + 事后对账。 */
export function fetchPremarketLedger(days = 5, maxRows = 30) {
  const q = new URLSearchParams({ days: String(days), max_rows: String(maxRows) })
  return fetchAPI<PremarketLedgerResponse>(`/decisions/premarket?${q.toString()}`, { cacheMode: 'reload' })
}

/** ── P1a 决策假设 + 只追加证据(P1a, 2026-12-12) ──────────────────────────
 *
 * 后端契约(迁移 261):
 *  · `GET /api/decisions/hypotheses`：system + 本人 scope 的最新态；`unknown`(历史归属不可证)
 *    **单列隔离**，默认只给总数，`include_unknown=true` 才展开；永远不并入 summary。
 *  · `GET /api/decisions/hypotheses/timeline`：单条假设的只追加证据事件。
 *  · `POST /api/decisions/hypotheses/track`：本人加入跟踪(写 user:<id>)。
 *  · `POST /api/decisions/hypotheses/ai`：AI/参谋登记假设(正反证据必须分开给)。
 *
 * 诚实口径：`visible_state=unknown` 表示首次可见时间不可证(不是"刚看到")；
 * `binding_missing` 列出缺失的来源/快照/算法/运行/候选池版本；没有证据不能确认/失效。
 */
export type HypothesisStatus = 'open' | 'confirmed' | 'invalidated' | 'insufficient' | 'expired'
export type VisibleState = 'exact' | 'date_only' | 'unknown'

export interface HypothesisItem {
  id: number
  hypothesis_key: string
  /** system / user:<id> / unknown */
  scope: string
  /** signal / ai */
  origin: string
  signal_kind: string
  symbol: string
  trade_date: string
  status: HypothesisStatus | string
  status_reason: string
  /** 期限(ISO 日期)；null = 无期限(不能标到期) */
  deadline: string | null
  supporting: number
  counter: number
  evidence_count: number
  event_count: number
  /** 首次可见时间；null = 不可证(不许拿写库时间代替) */
  first_seen_at: string | null
  first_seen_state: VisibleState | string
  last_event_at: string | null
  pool_version: string
  algorithm: string
  run_id: string
  revision: number
  is_terminal: boolean
  scope_user_id: string | null
}

export interface EvidenceEvent {
  id: number
  seq: number
  event_type: string
  /** positive / negative / neutral / unknown */
  stance: string
  reason: string
  source: string
  actor: string
  visible_at: string | null
  visible_state: VisibleState | string
  /** 证据基准日(交易/数据日，紧凑 YYYYMMDD) */
  as_of: string | null
  snapshot: Record<string, unknown>
  snapshot_hash: string
  binding_state: 'complete' | 'partial' | 'unknown' | string
  binding_missing: string[]
  algorithm: string
  run_id: string
  pool_version: string
  payload: Record<string, unknown>
  recorded_at: string
}

export interface HypothesisSummary {
  available: boolean
  total: number
  by_status: Record<string, number>
  by_origin: Record<string, number>
  scopes: string[]
  /** 历史未归属的数量(隔离，不计入 total) */
  unknown_total: number
  note: string
}

export interface HypothesisListResponse {
  available: boolean
  items: HypothesisItem[]
  total: number
  count: number
  limit?: number
  offset?: number
  has_more?: boolean
  summary: HypothesisSummary
  unknown: { available: boolean; total: number; items: HypothesisItem[]; note: string }
  scopes: string[]
  note: string
}

export interface HypothesisTimelineResponse {
  available: boolean
  hypothesis: HypothesisItem | null
  events: EvidenceEvent[]
  count?: number
  append_only?: boolean
  scope_used?: string | null
  note: string
}

export function fetchHypotheses(params: {
  status?: string
  kind?: string
  symbol?: string
  includeUnknown?: boolean
  limit?: number
  offset?: number
} = {}) {
  const q = new URLSearchParams()
  if (params.status) q.set('status', params.status)
  if (params.kind) q.set('kind', params.kind)
  if (params.symbol) q.set('symbol', params.symbol)
  if (params.includeUnknown) q.set('include_unknown', 'true')
  q.set('limit', String(params.limit ?? 100))
  q.set('offset', String(params.offset ?? 0))
  return fetchAPI<HypothesisListResponse>(`/decisions/hypotheses?${q.toString()}`, { cacheMode: 'reload' })
}

export function fetchHypothesisTimeline(key: string, scope?: string, limit = 500) {
  const q = new URLSearchParams({ key, limit: String(limit) })
  if (scope) q.set('scope', scope)
  return fetchAPI<HypothesisTimelineResponse>(`/decisions/hypotheses/timeline?${q.toString()}`, {
    cacheMode: 'reload',
  })
}

/** 用户选择：把一条判断加入本人跟踪(user:<id> 首次证据)。 */
export function trackHypothesis(payload: {
  source_revision?: number
  signal_kind: string
  symbol: string
  trade_date?: string
  deadline?: string
  reason?: string
}) {
  return fetchAPI<{
    available: boolean
    accepted: number
    deduped: number
    hypothesis: HypothesisItem | null
  }>('/decisions/hypotheses/track', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

/** AI 接入：登记假设 + 正反证据(至少一条证据，否则后端 400)。 */
export function registerAiHypothesis(payload: {
  symbol: string
  trade_date?: string
  direction: 'long' | 'short'
  supporting: string[]
  counter: string[]
  reason?: string
  deadline?: string
  snapshot?: Record<string, unknown>
  algorithm?: string
  run_id?: string
  pool_version?: string
}) {
  return fetchAPI<{
    available: boolean
    accepted: number
    deduped: number
    hypothesis: HypothesisItem | null
  }>('/decisions/hypotheses/ai', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export const HYPOTHESIS_STATUS_LABEL: Record<string, string> = {
  open: '待证',
  confirmed: '已确认',
  invalidated: '已失效',
  insufficient: '证据不足',
  expired: '已到期',
}

export const HYPOTHESIS_EVENT_LABEL: Record<string, string> = {
  first_seen: '首次',
  revised: '修订',
  support: '正证据',
  counter: '反证据',
  confirmed: '确认',
  invalidated: '失效',
  insufficient: '证据不足',
  expired: '到期',
}

export function hypothesisStatusLabel(status: string): string {
  return HYPOTHESIS_STATUS_LABEL[status] ?? status
}

export function hypothesisEventLabel(event: string): string {
  return HYPOTHESIS_EVENT_LABEL[event] ?? event
}

/** 信号类型的中文名(后端用机器名, 页面给人看)。 */

export const SIGNAL_KIND_LABEL: Record<string, string> = {
  resonance3: '三指标共振',
  gs_buy: 'GS 买点',
  gs_sell: 'GS 卖点',
  auction_pool: '竞价池',
}

export function kindLabel(kind: string): string {
  return SIGNAL_KIND_LABEL[kind] ?? kind
}

/** P2b 信号治理: 参数版本(只追加, 冻结后库级不可改)。 */
export interface SignalParamVersion {
  signal_kind: string
  version: number
  params_hash: string
  status: string
  frozen_at: string
  frozen_by: string
  note: string
  params_json?: string
}

/** P2b 治理观测一行(样本外/漂移/影子/AI 对照共用)。 */
export interface SignalGovernanceMetric {
  metric_kind: 'oos' | 'drift' | 'ai_control' | 'shadow' | string
  as_of_date: string
  signal_kind: string
  horizon: number
  arm: string
  param_version_id: number | null
  window_start: string | null
  window_end: string | null
  n_days: number
  n_slots: number
  n_control_slots: number
  value_pct: number | null
  control_pct: number | null
  delta_pct: number | null
  ci: [number | null, number | null]
  win_rate: number | null
  control_win_rate: number | null
  verdict: string
  pit_ok: boolean | number
  insufficient: boolean | number
  detail: Record<string, unknown>
}

export interface SignalLifecycleState {
  subject_key: string
  state: string
  since: string
  updated_at: string
  updated_by: string
  note: string
}

export interface SignalLifecycleProposal {
  proposal_id: number
  subject_key: string
  from_state: string
  to_state: string
  reason: string
  actor_id: string
  actor_role: string
  created_at: string
  status: 'pending' | 'approved' | 'rejected' | string
  decided_by: string | null
  decided_at: string | null
  decision_reason: string | null
}

export interface SignalLifecycleEvent {
  id: number
  subject_key: string
  event_type: 'propose' | 'approve' | 'reject' | 'seed' | string
  from_state: string | null
  to_state: string | null
  proposal_id: number | null
  reason: string
  actor_id: string
  actor_role: string
  created_at: string
}

export interface SignalGovernanceResponse {
  available: boolean
  reason?: string | null
  as_of_date?: string | null
  params: SignalParamVersion[]
  oos: SignalGovernanceMetric[]
  drift: SignalGovernanceMetric[]
  ai_control: SignalGovernanceMetric[]
  shadow: SignalGovernanceMetric[]
  lifecycle: {
    states: SignalLifecycleState[]
    proposals: SignalLifecycleProposal[]
    events: SignalLifecycleEvent[]
  }
  state_labels?: Record<string, string>
  note?: string
}

export function fetchSignalGovernance(asOf?: string) {
  const q = new URLSearchParams()
  if (asOf) q.set('as_of', asOf)
  const qs = q.toString()
  return fetchAPI<SignalGovernanceResponse>(`/decisions/signal-governance${qs ? '?' + qs : ''}`, {
    cacheMode: 'reload',
  })
}

export function refreshSignalGovernance(days = 180) {
  return fetchAPI<Record<string, unknown>>(`/decisions/signal-governance/refresh?days=${days}`, {
    method: 'POST',
  })
}

export function freezeSignalParamVersion(payload: {
  signal_kind: string
  params?: Record<string, unknown>
  note?: string
}) {
  return fetchAPI<SignalParamVersion>('/decisions/signal-governance/param-versions', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function proposeSignalTransition(payload: {
  subject_key: string
  to_state: string
  reason: string
  evidence?: Record<string, unknown>
}) {
  return fetchAPI<{ proposal_id: number; subject_key: string; from_state: string; to_state: string; status: string }>(
    '/decisions/signal-governance/proposals',
    { method: 'POST', body: JSON.stringify(payload) },
  )
}

export function decideSignalTransition(proposalId: number, approve: boolean, reason = '') {
  return fetchAPI<Record<string, unknown>>(
    `/decisions/signal-governance/proposals/${proposalId}/${approve ? 'approve' : 'reject'}`,
    { method: 'POST', body: JSON.stringify({ reason }) },
  )
}

/** 对象式导出(与本包既有风格一致: `xxxApi.get(...)`) */
export const decisionsApi = {
  stats: (days = 180, minSample = 30) => fetchDecisionStats(days, minSample),
  log: (kind?: string, limit = 100, offset = 0, startDate?: string, endDate?: string) =>
    fetchDecisionLog(kind, limit, offset, startDate, endDate),
  backtest: (params: Parameters<typeof fetchDecisionBacktest>[0]) => fetchDecisionBacktest(params),
  entryOutcomes: (days = 30, minSample = 20) => fetchEntryOutcomes(days, minSample),
  thresholds: () => fetchDecisionThresholds(),
  watchlistQuality: (days = 180, minSample = 30) => fetchWatchlistSignalQuality(days, minSample),
  /** P2a: 同池基准增量(同日同池等权 + 交易日聚类区间 + 成本/涨跌停口径) */
  signalBaseline: (asOf?: string) => fetchSignalBaseline(asOf),
  /** P2b: 信号治理(参数版本/样本外/漂移/影子/AI 对照/生命周期) */
  signalGovernance: (asOf?: string) => fetchSignalGovernance(asOf),
  refreshSignalGovernance: (days = 180) => refreshSignalGovernance(days),
  freezeSignalParamVersion,
  proposeSignalTransition,
  approveSignalTransition: (id: number, reason = '') => decideSignalTransition(id, true, reason),
  rejectSignalTransition: (id: number, reason = '') => decideSignalTransition(id, false, reason),
  /** 盘前分析账(潜伏表 + 真实信号 + 事后对账) */
  premarket: (days = 5, maxRows = 30) => fetchPremarketLedger(days, maxRows),
  /** P1a: 决策假设(最新态 + 只追加证据) */
  hypotheses: (params: Parameters<typeof fetchHypotheses>[0] = {}) => fetchHypotheses(params),
  hypothesisTimeline: (key: string, scope?: string, limit = 500) =>
    fetchHypothesisTimeline(key, scope, limit),
  trackHypothesis,
  registerAiHypothesis,
}

/** 信号对账(批次D)对象式导出。 */
export const signalsReviewApi = {
  hitRate: (signalType?: string, days = 30) => fetchSignalHitRate(signalType, days),
}
