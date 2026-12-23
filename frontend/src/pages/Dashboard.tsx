import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import SafeMarkdown from '@/components/SafeMarkdown'
// 反AI模板 P2:精简图标导入 — 段落头去"每节一图标"惯性, 只保留要紧事/体检两个扫描区的图标
import { Clock3, RefreshCw, AlertTriangle, ShieldAlert, Share2, ChevronRight, SlidersHorizontal } from 'lucide-react'
import {
  dashboardApi,
  portfolioApi,
  recommendationsApi,
  homeApi,
  stocksApi,
  premarketApi,
  type DashboardMarketIndex,
  type DashboardMarketCapitalFlow,
  type DashboardMarketStatus,
  type DashboardMonitorStock,
  type DashboardOverviewResponse,
  type PortfolioDiagnostics,
  type PortfolioBenchmark,
  type StrategySignalItem,
  type AlertHitToday,
  type PortfolioTodo,
  type PremarketTodayResponse,
  type CuratedItem,
  type AttributionItem,
  type PortfolioAiReview,
  type MarketAnomalyItem,
  fetchAPI,
} from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { usePausedInterval } from '@sida/base-ui'
import { Skeleton } from '@/components/Skeleton'
import { Onboarding } from '@sida/biz-ui/components/onboarding'
import KpiBand, { usePhaseLabel, useMainlineTop1 } from '@sida/biz-ui/components/KpiBand'
import MarketPhaseCard from '@sida/biz-ui/components/MarketPhaseCard'
import MarketMainlineCard from '@sida/biz-ui/components/MarketMainlineCard'
import { mainlineSourceLine } from '@sida/biz-ui/lib/mainline-meta'
import BreadthDistributionChart from '@sida/biz-ui/components/dashboard/BreadthDistributionChart'
import SentimentGauge from '@sida/biz-ui/components/dashboard/SentimentGauge'
import FlowHistoryChart from '@sida/biz-ui/components/dashboard/FlowHistoryChart'
import ResonancePanel from '@sida/biz-ui/components/dashboard/ResonancePanel'
import ScanJobButton from '@/components/ScanJobButton'
import DiscoveryPanel from '@/components/DiscoveryPanel'
import SkeletonRows from '@/components/SkeletonRows'
import Sparkline from '@/components/Sparkline'
import AnimatedNumber from '@sida/biz-ui/components/AnimatedNumber'
import FlashValue from '@sida/biz-ui/components/FlashValue'
import SectionHeader from '@sida/biz-ui/components/SectionHeader'
import ErrorBanner from '@/components/ErrorBanner'
import MarketStatusPills from '@/components/MarketStatusPills'
import MarketSessionWorkbench from '@/components/dashboard/MarketSessionWorkbench'
import PageHeader from '@/components/PageHeader'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import DashboardCustomizer from '@/components/DashboardCustomizer'
import CollapsibleSection from '@/components/dashboard/CollapsibleSection'
import IndexTrendBand from '@/components/dashboard/IndexTrendBand'
import MarketBroadcast from '@/components/dashboard/MarketBroadcast'
import { readCollapsed } from '@/lib/dashboard-collapse'
import {
  isHidden,
  loadLayout,
  moveModule,
  orderIndex,
  resetLayout,
  saveLayout,
  toggleModule,
  type DashboardLayout,
  type DashboardModuleId,
} from '@/lib/dashboard-layout'
import BenchChart from '@/components/BenchChart'
import BenchmarkShareCard from '@/components/BenchmarkShareCard'
import DiagnosticsShareCard from '@/components/DiagnosticsShareCard'
import DigestShareCard from '@/components/DigestShareCard'
import StockContextMenu, { type StockContextMenuState, type StockContextTarget } from '@/components/StockContextMenu'
import { useI18n } from '@/hooks/useI18n'
import Stat from '@sida/biz-ui/components/Stat'
import { navBackState } from '@/lib/nav-back'
import CaliberBadge, { caliberOf } from '@sida/biz-ui/components/CaliberBadge'
import {
  AGENDA_LIMIT,
  HOME_INDEX_LIMIT,
  agendaSnapshotKey,
  buildAgendaCandidates,
  buildAgendaFeed,
  flowSourceLabel,
  flowSourceParts,
  formatSealRate,
  mainlineLeaderName,
  opportunityBaselineDate,
  opportunityPlanIssue,
  snapshotClock,
  splitPremarketPlans,
  type AgendaCandidate,
  type AgendaRow,
} from '@/lib/dashboard-home-audit'

/** 安全 toFixed: 处理 string / null / undefined / 非有限数, 一律返回 fallback。
 *  修复 2026-08-21: Dashboard 报 TypeError: c.price.toFixed is not a function
 *  真因 = 后端 PG 数值类型(DECIMAL) 经 psycopg2 → JSON 后变成字符串,
 *  前端直接 .toFixed() 报 TypeError, AppErrorBoundary 兜底 → "页面遇到了问题"。
 */
function safeNum(v: unknown): number | null {
  if (v == null) return null
  const n = typeof v === 'number' ? v : Number(v)
  return isFinite(n) ? n : null
}
function safeFixed(v: unknown, digits = 2, fallback = '--'): string {
  const n = safeNum(v)
  if (n == null) return fallback
  return n.toFixed(digits)
}
function safeFlow(v: unknown, digits = 1): string {
  const n = safeNum(v)
  if (n == null) return '--'
  return `${n >= 0 ? '+' : ''}${n.toFixed(digits)}亿`
}
function pct(v?: number | null, digits = 2): string {
  if (v == null || !isFinite(v)) return '--'
  return `${v > 0 ? '+' : ''}${v.toFixed(digits)}%`
}
function moveColor(v?: number | null): string {
  // 2026-08-23 U2: 收敛到 stock.up/down token(红涨绿跌, 暗色对比度统一控制)
  if (v == null) return 'text-muted-foreground'
  return v > 0 ? 'text-stock-up' : v < 0 ? 'text-stock-down' : 'text-muted-foreground'
}
/** 涨跌着色 chip 的背景+文字类;null/平盘 → 灰底。红涨绿跌(A股口径)。 */
function pctChipCls(v?: number | null): string {
  if (v == null) return 'bg-accent text-muted-foreground'
  if (v > 0) return 'bg-stock-up/10 text-stock-up'
  if (v < 0) return 'bg-stock-down/10 text-stock-down'
  return 'bg-accent text-muted-foreground'
}
/** 归一化后端列表响应:可能直接是数组,也可能是 {items:[...]} / {data:[...]},取不到返回空数组。 */
function pickList<T>(v: unknown, key: string): T[] {
  if (Array.isArray(v)) return v as T[]
  if (v && typeof v === 'object') {
    const o = v as Record<string, unknown>
    if (Array.isArray(o[key])) return o[key] as T[]
    if (Array.isArray(o.data)) return o.data as T[]
  }
  return []
}
/** 去掉常见 markdown 标记,供简报摘要行取纯文本用。 */
const WEEKDAY_LABEL = ['日', '一', '二', '三', '四', '五', '六']
function formatHeaderTime(d: Date): string {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${y}-${m}-${day} 周${WEEKDAY_LABEL[d.getDay()]} · ${hh}:${mm} 已刷新`
}
/** 盘前分析逐票预案动作码 → 展示文案(action 是后端枚举码, 未知码原样透出, 不吞) */
const PLAN_ACTION_LABEL: Record<string, string> = {
  watch: '关注',
  hold: '持有',
  alert: '预警',
  avoid: '回避',
}

/** 盘前分析是否有可展示内容(空态判定: 无标题/摘要/主线/预案才算「尚未生成」) */
function hasPremarketContent(d: PremarketTodayResponse): boolean {
  return !!(d.title || d.summary || d.structured?.mainlines?.length || d.structured?.plans?.length)
}

const ALERT_LABEL: Record<string, string> = {
  surge: 'alerts.surge',
  plunge: 'alerts.plunge',
  high_volume: 'alerts.high_volume',
  breakout: 'alerts.breakout',
  breakdown: 'alerts.breakdown',
  limit_up: 'alerts.limit_up',
  limit_down: 'alerts.limit_down',
}

const FEED_BADGE: Record<string, { labelKey: string; cls: string }> = {
  alert: { labelKey: 'dashboard.feed.alert', cls: 'bg-stock-up/15 text-stock-up' },
  holding: { labelKey: 'dashboard.feed.holding', cls: 'bg-stock-down/15 text-stock-down' },
  watch: { labelKey: 'dashboard.feed.watch', cls: 'bg-accent text-muted-foreground' },
  risk: { labelKey: 'dashboard.feed.risk', cls: 'bg-amber-500/15 text-amber-500' },
  opportunity: { labelKey: 'dashboard.feed.opportunity', cls: 'bg-primary/10 text-primary' },
}

// 市场分布 stacked 条配色:CN 用品牌色,US/HK 用差异化色区分
const MARKET_BAR_CLS: Record<string, string> = {
  CN: 'bg-primary',
  US: 'bg-emerald-500',
  HK: 'bg-orange-500',
}

// ── perf(2026-10-02) 首屏渲染缓存 ──────────────────────────────────────────────
// 首页父组件状态极多(30s 轮询 / 数据源错误横幅 / 看板定制 / 分享弹窗 / 右键菜单 ...),
// 任一变更都会重渲染整棵树。下列区块各自带取数 + 画布/重列表, 入参只来自自己的数据(或空),
// 与父组件的无关状态无关 —— 用 memo 钉住, 无关变更时不重渲染(照 404c2d5 深度分析页 memo LayerKline)。
// 注: KpiBand 依赖的 `phase` 对象已在 usePhaseLabel 内 useMemo 稳定, 否则 memo 恒失效。
const KpiBandMemo = memo(KpiBand)
const MarketPhaseCardMemo = memo(MarketPhaseCard)
const MarketMainlineCardMemo = memo(MarketMainlineCard)
const BreadthDistributionChartMemo = memo(BreadthDistributionChart)
const FlowHistoryChartMemo = memo(FlowHistoryChart)
const ResonancePanelMemo = memo(ResonancePanel)
const DiscoveryPanelMemo = memo(DiscoveryPanel)

/** perf(2026-10-02): 慢车道(基准/归因, 分钟级)错峰延迟 —— 让首屏关键请求先占住后端单 worker
 *  的队列/浏览器连接池。见 load() 内「错峰」注释。 */
const SLOW_LANE_DELAY_MS = 1200

export default function DashboardPage({ myPerms }: { myPerms?: Set<string> | null } = {}) {
  const navigate = useNavigate()
  const { t } = useI18n()
  const [loading, setLoading] = useState(true)
  const [indices, setIndices] = useState<DashboardMarketIndex[]>([])
  const [scan, setScan] = useState<DashboardMonitorStock[]>([])
  const [overview, setOverview] = useState<DashboardOverviewResponse | null>(null)
  const [diag, setDiag] = useState<PortfolioDiagnostics | null>(null)
  // 请求态(2026-11-08): 失败 ≠ 空数据。缺了这三态, 一次超时就会被渲染成
  // "今日暂无明显异动 ✓ / 未见明显风险" —— 把"没取到"说成"没有"。
  const [scanState, setScanState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [overviewState, setOverviewState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [diagState, setDiagState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [alertsState, setAlertsState] = useState<'loading' | 'ready' | 'error'>('loading')
  const [bench, setBench] = useState<PortfolioBenchmark | null>(null)
  const [benchState, setBenchState] = useState<'loading' | 'ready' | 'empty' | 'error'>('loading')
  const [oppFallback, setOppFallback] = useState<StrategySignalItem[]>([])
  const [alertHits, setAlertHits] = useState<AlertHitToday[]>([])
  const [todos, setTodos] = useState<PortfolioTodo[]>([])
  const [attribution, setAttribution] = useState<AttributionItem[]>([])
  const [aiReview, setAiReview] = useState<PortfolioAiReview | null>(null)
  const [aiReviewLoading, setAiReviewLoading] = useState(false)
  // 自选股集合(用于判断盘前标的是否已在自选)
  const [watchSymbols, setWatchSymbols] = useState<Set<string>>(new Set())
  void watchSymbols // v0.4.7: 简报移除后暂无读值场景, setter 仍用于快捷加自选
  const [marketStatus, setMarketStatus] = useState<DashboardMarketStatus[]>([])
  const [marketStatusStale, setMarketStatusStale] = useState(false)
  // 盘前/盘后分析(入口扶正 2026-10-23): 首页速览改挂今日分析, 底稿归档留在 /reports
  // 独立非阻塞加载: 首屏(loading 翻 false)之后才取数, 绝不与首帧请求抢连接/队列
  const [premarket, setPremarket] = useState<PremarketTodayResponse | null>(null)
  const [premarketState, setPremarketState] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle')
  // 空态「立即分析」触发中(防连点; run 成功后立即重取今日记录)
  const [premarketRunning, setPremarketRunning] = useState(false)
  // 大盘资金流(同花顺源,东财 502 替代)
  const [marketFlow, setMarketFlow] = useState<DashboardMarketCapitalFlow | null>(null)
  // 异动池(东财) / 热榜(同花顺):独立加载,任一失败静默,不影响首页其他内容
  const [anomalies, setAnomalies] = useState<MarketAnomalyItem[]>([])
  const [anomaliesLoading, setAnomaliesLoading] = useState(true)
  /** 异动池是否已取过（展开才取数；取过之后刷新才会跟着更新） */
  const anomaliesLoadedRef = useRef(false)
  const [refreshedAt, setRefreshedAt] = useState<Date | null>(null)
  // 2026-08-17: 数据源失败显式标识 — 收集 {source, message},横幅展示具体哪个源挂了
  const [sourceErrors, setSourceErrors] = useState<Array<{ id: number; source: string; message: string; retry?: () => void }>>([])
  // 2026-08-17: pushError 加 retry 参数(闭环修正 v0.2.60 回归 — ErrorBanner 重试按钮之前永不渲染)
  const pushError = (source: string, message: string, retry?: () => void) => {
    setSourceErrors(prev => {
      // 2026-08-17 v0.2.64 (B 报告 P1-5): 同一 source 已存在则合并更新 message + retry (避免横幅风暴)
      const existing = prev.find(p => p.source === source)
      if (existing) {
        return prev.map(p =>
          p.source === source
            ? { ...p, message: message.slice(0, 200), ...(retry ? { retry } : {}) }
            : p
        )
      }
      // 新 source — 加 id (B 报告 P1-6)
      return [...prev, { id: Date.now() + Math.random(), source, message: message.slice(0, 200), ...(retry ? { retry } : {}) }].slice(-8)
    })
  }
  // 分享卡开关:成绩单(基准)/ 组合体检 / 每日 digest
  const [shareBench, setShareBench] = useState(false)
  const [shareDiag, setShareDiag] = useState(false)
  const [shareDigest, setShareDigest] = useState(false)
  // A1 看板轻量定制(2026-09-10): 模块显隐/分区排序, 偏好 localStorage 持久化
  const [layout, setLayout] = useState<DashboardLayout>(() => loadLayout())
  const [anomaliesCollapsed, setAnomaliesCollapsed] = useState(() => readCollapsed('anomalies'))
  const [customizerOpen, setCustomizerOpen] = useState(false)
  const updateLayout = useCallback((updater: (l: DashboardLayout) => DashboardLayout) => {
    setLayout(prev => {
      const next = updater(prev)
      saveLayout(next)
      return next
    })
  }, [])
  const toggleModuleById = useCallback((id: DashboardModuleId) => updateLayout(l => toggleModule(l, id)), [updateLayout])
  const moveModuleById = useCallback((id: DashboardModuleId, dir: -1 | 1) => updateLayout(l => moveModule(l, id, dir)), [updateLayout])
  const resetModules = useCallback(() => updateLayout(() => resetLayout()), [updateLayout])
  const shown = (id: DashboardModuleId) => !isHidden(layout, id)
  // 修复 2026-08-21: 默认关闭 Onboarding(原默认 true → 换浏览器/清缓存后用户被强制挡整页无法点击)
  // 改由头部"新手引导"按钮主动触发, localStorage 标志仍用于标记"已看过"以避免重复打扰
  const [showOnboarding, setShowOnboarding] = useState(false)
  // 首屏分层(2026-10-24 重排): 不再用「一个按钮放/收全部」。
  // 收起时要藏的是**数字堆**(异动池列表 / 资金流明细 / 重复的 KPI 带),
  // 不是结论的支撑(情绪阶段、主线、共振、涨跌分布)—— 那几个必须常显, 否则用户读完
  // 一句话还得再点两次才知道"为什么"。每块独立折叠, 见 components/dashboard/CollapsibleSection。
  const openOnboarding = useCallback(() => setShowOnboarding(true), [])

  // 慢车道:基准/归因(拉全持仓 K 线,分钟级);独立可重试,失败/为空各有明确状态
  // P1(audit-20260915): Promise.allSettled 回调需 alive 守卫(仿下方 curate 模式), 卸载后不再 setState
  const benchAliveRef = useRef(true)
  /** perf(2026-10-02): 慢车道错峰定时器(卸载/重复 load 时清理) */
  const benchTimerRef = useRef<number | null>(null)
  /** perf(2026-10-02): load 并发序号 —— 丢弃过期响应(竞态守卫, 见 load 内注释) */
  const loadSeqRef = useRef(0)
  useEffect(() => {
    benchAliveRef.current = true
    return () => {
      benchAliveRef.current = false
      if (benchTimerRef.current !== null) {
        window.clearTimeout(benchTimerRef.current)
        benchTimerRef.current = null
      }
    }
  }, [])
  /** 展开异动池时才取数（首屏不为折叠块付 3.5s 的并发代价） */
  const loadAnomalies = useCallback(() => {
    if (anomaliesLoadedRef.current) return
    anomaliesLoadedRef.current = true
    setAnomaliesLoading(true)
    dashboardApi
      .anomalies({ limit: 10 })
      .then((r) => setAnomalies(pickList<MarketAnomalyItem>(r, 'items').slice(0, 10)))
      .catch((err) => {
        setAnomalies([])
        pushError(t('dashboard.errorSources.anomalies'), err?.message || t('common.serviceUnavailable'), loadAnomalies)
      })
      .finally(() => setAnomaliesLoading(false))
  }, [t])

  // 用户把这块持久化成"展开"了 → 挂载后补一次（不能因为默认折叠就永远不取）
  useEffect(() => {
    if (!readCollapsed('anomalies', true)) loadAnomalies()
  }, [loadAnomalies])

  const loadBench = useCallback(() => {
    setBenchState('loading')
    Promise.allSettled([portfolioApi.benchmark({ days: 60 }), portfolioApi.attribution(60)]).then(([bn, at]) => {
      if (!benchAliveRef.current) return
      if (bn.status === 'fulfilled') {
        setBench(bn.value)
        setBenchState(!bn.value?.empty && (bn.value?.curve?.length ?? 0) >= 2 ? 'ready' : 'empty')
      } else {
        setBenchState('error')
      }
      if (at.status === 'fulfilled') setAttribution(at.value.items || [])
    })
  }, [])

  const load = useCallback(async (opts?: { skipBench?: boolean }) => {
    // perf(2026-10-02) 竞态守卫: 手动刷新/错误重试/30s 轮询可能重叠(此前无序号, 先发后到的
    // 旧响应会覆盖新数据 —— 例如刷新后旧 overview 又把列表打回旧值)。每次 load 取一个序号,
    // 落地前校验; 过期的响应一律丢弃(含错误横幅, 不产生幽灵报错)。
    const seq = ++loadSeqRef.current
    const stale = () => seq !== loadSeqRef.current
    setLoading(true)
    setSourceErrors([])  // 清空上次错误
    // 指数 pills:独立加载不阻塞首屏(spark 冷启动可能 ~1s,数据到了自然浮现)
    dashboardApi.indices().then((v) => { if (!stale()) setIndices(v) }).catch((err) => { if (!stale()) pushError(t('dashboard.errorSources.indices'), err?.message || t('common.serviceUnavailable'), load) })
    // 大盘资金流(同花顺源):独立加载,失败聚合到全局横幅
    dashboardApi.marketCapitalFlow().then((v) => { if (!stale()) setMarketFlow(v) }).catch((err) => { if (!stale()) pushError(t('dashboard.errorSources.fundflow'), err?.message || t('common.serviceUnavailable'), load) })
    // 异动池(东财):**默认折叠, 展开才取数**(2026-10-24 性能实测)。
    // 实测该接口冷启动 3545ms, 是首页 32 个并发请求里最慢的三个之一;
    // 而它默认是收起的 —— 为看不见的列表付 3.5s 的并发与主线程代价毫无道理。
    // 已经取过一次之后, 刷新仍会更新(不要变成"刷新不生效")。
    if (anomaliesLoadedRef.current) {
      setAnomaliesLoading(true)
      dashboardApi
        .anomalies({ limit: 10 })
        .then((r) => { if (!stale()) setAnomalies(pickList<MarketAnomalyItem>(r, 'items').slice(0, 10)) })
        .catch((err) => {
          if (stale()) return
          setAnomalies([])
          pushError(t('dashboard.errorSources.anomalies'), err?.message || t('common.serviceUnavailable'), load)
        })
        .finally(() => { if (!stale()) setAnomaliesLoading(false) })
    }
    // 快车道:DB/轻量查询,先让首屏(要紧事/体检分布)尽快出来
    const [sc, ov, dg, ht, td, ms] = await Promise.allSettled([
      dashboardApi.intradayScan(),
      dashboardApi.overview({ market: 'ALL', action_limit: 6, risk_limit: 6 }),
      portfolioApi.diagnostics(),
      homeApi.alertHitsToday(),
      homeApi.todos(),
      dashboardApi.marketStatus(),
    ])
    if (stale()) return  // 已被更新的一轮 load 取代 → 丢弃本轮全部结果
    if (sc.status === 'fulfilled') { setScan(sc.value.stocks || []); setScanState('ready') } else setScanState('error')
    if (ov.status === 'fulfilled') { setOverview(ov.value); setOverviewState('ready') } else setOverviewState('error')
    if (dg.status === 'fulfilled') { setDiag(dg.value); setDiagState('ready') } else setDiagState('error')
    if (ht.status === 'fulfilled') { setAlertHits(ht.value); setAlertsState('ready') } else setAlertsState('error')
    if (td.status === 'fulfilled') setTodos(td.value.todos || [])
    setMarketStatusStale(ms.status === 'rejected')
    if (ms.status === 'fulfilled') setMarketStatus(ms.value)
    if ([sc, ov, dg, ht, td, ms].some((r) => r.status === 'rejected')) {
      // 2026-08-17: 显示具体哪个接口失败(快车道 6 个接口任意失败)
      const failed = [sc, ov, dg, ht, td, ms]
        .map((r, i) => ({ r, name: [t('dashboard.errorSources.scan'), t('dashboard.errorSources.overview'), t('dashboard.errorSources.diagnostics'), t('dashboard.errorSources.alertHits'), t('dashboard.errorSources.todos'), t('dashboard.errorSources.marketStatus')][i] }))
        .filter(x => x.r.status === 'rejected')
      failed.forEach(({ name, r }) => pushError(name, (r as PromiseRejectedResult).reason?.message || t('common.serviceUnavailable'), load))
    }
    setLoading(false) // 首屏不再等基准/归因(要拉全持仓 K 线)
    setRefreshedAt(new Date())

    // 机会兜底:overview 无机会时再取(不挡首屏)
    if (ov.status !== 'fulfilled' || !ov.value.action_center?.opportunities?.length) {
      recommendationsApi
        .listStrategySignals({ status: 'active', limit: 5 })
        .then((r) => { if (!stale()) setOppFallback(r.items || []) })
        .catch((err) => { if (!stale()) pushError(t('dashboard.errorSources.oppFallback'), err?.message || t('common.serviceUnavailable'), load) })
    }

    // 慢车道:基准/归因需拉全持仓 K 线(分钟级),独立加载,就绪后回填超额/归因。
    // 30s 自动刷新跳过(避免每分钟级重请求 + 图表反复"计算中"),仅首载/手动刷新触发
    //
    // perf(2026-10-02) 错峰: 后端单个 worker 串行处理首屏 ~18 个请求, 分钟级的慢车道若与
    // 关键画布(市场温度 /market/phase、涨跌分布)同刻挤入队列, 会直接把画布的 settle 拖到十几秒
    // (B1 走查: 冷态 14.3s 才稳)。这里把慢车道推迟到首屏请求之后(1.2s 宏任务)再起 ——
    // 不改变它自身语义(仍是独立的 loading/ready/empty/error 占位), 只是不再抢首屏的连接/队列。
    if (!opts?.skipBench) {
      if (benchTimerRef.current !== null) window.clearTimeout(benchTimerRef.current)
      benchTimerRef.current = window.setTimeout(() => {
        benchTimerRef.current = null
        if (benchAliveRef.current) loadBench()
      }, SLOW_LANE_DELAY_MS)
    }


    // 自选股列表(判断盘前标的是否已加自选)
    stocksApi.list().then((rows) => {
      if (stale()) return
      setWatchSymbols(new Set((rows || []).map((s) => `${s.market}:${s.symbol}`)))
    }).catch((err) => { if (!stale()) pushError(t('dashboard.errorSources.watchlist'), err?.message || t('common.serviceUnavailable'), load) })
  }, [loadBench, t])

  // 盘前标的快捷加入自选
  const addToWatchlist = useCallback(async (symbol: string, name: string, market: string) => {
    try {
      const row = await stocksApi.create({ symbol, name, market })
      if (row?.id) {
        setWatchSymbols((prev) => new Set(prev).add(`${market}:${symbol}`))
      }
    } catch {
      // 已存在等错误静默
    }
  }, [])

  useEffect(() => {
    load()
    // 修复 2026-08-21: 不再自动弹 Onboarding(避免遮罩拦截点击)
    // 仅在用户主动点击"新手引导"按钮时打开
    // 历史兼容: 已看过的用户(localStorage 标志存在)依然不会被打扰
  }, [load])

  // 盘前/盘后分析(入口扶正 2026-10-23): 首屏 settle(loading 翻 false)之后**独立**取一次,
  // 与快车道/慢车道解耦 —— 失败只显式落本卡错误态, 不进全局错误横幅, 不阻塞首帧。
  const premarketFiredRef = useRef(false)
  const loadPremarket = useCallback(() => {
    setPremarketState('loading')
    premarketApi
      .getToday({ cacheMode: 'reload' })
      .then((d) => {
        setPremarket(d)
        setPremarketState('ready')
      })
      .catch(() => {
        setPremarket(null)
        setPremarketState('error') // 显式「加载失败」, 不伪造空态
      })
  }, [])
  useEffect(() => {
    if (loading || premarketFiredRef.current) return
    premarketFiredRef.current = true
    loadPremarket()
  }, [loading, loadPremarket])
  // 空态「立即分析」: 入队成功后立即重取今日记录(生成是异步的, 重取仍为空就留空态+生成中)
  const runPremarketNow = useCallback(async () => {
    if (premarketRunning) return
    setPremarketRunning(true)
    try {
      await premarketApi.run()
      premarketFiredRef.current = true
      await loadPremarket()
    } catch {
      // 入队失败: 保持空态可重试(按钮不禁用), 不回滚已展示内容
    } finally {
      setPremarketRunning(false)
    }
  }, [premarketRunning, loadPremarket])

  const autoRefreshBusy = useRef(false)
  const autoRefreshTick = useCallback(() => {
    if (document.visibilityState !== 'visible' || autoRefreshBusy.current) return
    autoRefreshBusy.current = true
    load({ skipBench: true }).finally(() => {
      autoRefreshBusy.current = false
    })
  }, [load])
  // 30s 自动刷新: 页面可见才轮询(浏览器切后台由下方 visibilitychange 暂停);
  // 页签 keep-alive(2026-10-15): 走 `usePausedInterval` ⇒ **隐藏页签停表**, 回前台补一次。
  // 原 setInterval 无首拉 ⇒ `immediate:false`(不额外补首屏请求)。
  usePausedInterval(autoRefreshTick, 30_000, { immediate: false })
  useEffect(() => {
    const onVisibility = () => {
      if (document.visibilityState === 'visible') autoRefreshTick()
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [autoRefreshTick])

  const handleOnboardingComplete = () => {
    localStorage.setItem('sida_onboarding_completed', 'true')
    setShowOnboarding(false)
  }

  // 异动池/热榜等数据源返回 SH/SZ/BJ(交易所代码),行情接口统一按 A股 CN 处理
  const normalizeMarket = useCallback((m: string) => (['SH', 'SZ', 'BJ'].includes((m || '').toUpperCase()) ? 'CN' : m || 'CN'), [])

  // 工作台③(2026-09-13): 模态降级 → 点击跳个股工作台 /stocks/:symbol
  const openStock = useCallback((symbol: string, _market: string, _name = '', _hasPosition = false) => {
    if (symbol) navigate(`/stocks/${encodeURIComponent(symbol)}`, { state: navBackState('/', '首页') })
  }, [navigate])

  // ========== PC 右键菜单 ==========
  const [stockCtxMenu, setStockCtxMenu] = useState<StockContextMenuState | null>(null)

  const openStockContextMenu = useCallback((e: React.MouseEvent, stock: StockContextTarget) => {
    e.preventDefault()
    e.stopPropagation()
    setStockCtxMenu({ x: e.clientX, y: e.clientY, stock: { ...stock, market: normalizeMarket(stock.market) } })
  }, [normalizeMarket])

  const addToWatchlistFromMenu = useCallback((stock: StockContextTarget) => {
    void addToWatchlist(stock.symbol, stock.name || stock.symbol, stock.market || 'CN')
  }, [addToWatchlist])

  const viewDetailFromMenu = useCallback((stock: StockContextTarget) => {
    openStock(stock.symbol, stock.market || 'CN', stock.name || stock.symbol, stock.hasPosition)
  }, [openStock])

  const paperTradeFromMenu = useCallback(() => {
    // §4.3 补齐(2026-09-01): 模拟盘并入影子, 指向 /shadow?tab=paper
    navigate('/shadow?tab=paper')
  }, [navigate])

  const runAiReview = async () => {
    setAiReviewLoading(true)
    try {
      setAiReview(await portfolioApi.aiReview())
    } catch (e) {
      setAiReview({ content: e instanceof Error ? `AI 体检失败: ${e.message}` : 'AI 体检失败' })
    } finally {
      setAiReviewLoading(false)
    }
  }

  // 今日要紧事:持仓异动 + 触发的盯盘信号(有 AI 建议/告警优先)
  const urgent = useMemo(() => {
    const items = (scan || []).filter((s) => s.has_position || s.alert_type || s.suggestion?.should_alert)
    const weight = (s: DashboardMonitorStock) =>
      (s.suggestion?.should_alert ? 1000 : 0) + (s.has_position ? 500 : 0) + Math.abs(s.change_pct || 0)
    return items.sort((a, b) => weight(b) - weight(a)).slice(0, AGENDA_LIMIT)
  }, [scan])

  const opportunities = useMemo(() => {
    const list = overview?.action_center?.opportunities?.length ? overview.action_center.opportunities : oppFallback
    return list.slice(0, 5)
  }, [overview, oppFallback])

  /** 机会精选里的标的 —— 用于把"要紧事"里的重复条目让位给机会模块(机会本身不动) */
  const opportunitySymbols = useMemo(
    () => new Set(opportunities.map((o) => `${(o.stock_market || 'CN').toUpperCase()}:${o.stock_symbol}`)),
    [opportunities],
  )

  // 今日必读候选(多源) → 交 AI 策展(失败兜底原序)
  //
  // 2026-11-08(home-audit-ui): 生产上真出现过"股票与 AI 说明错配"。根因不是提示词, 是
  // **序号归属**: `/dashboard/curate` 回的是 `{index, why}`, index 指向"发送时"的候选数组;
  // 而页面按"回来时"的数组下标取人 —— 30s 轮询/刷新让候选变了, 说明就挂到别人头上。
  // 现在: ①候选先定稿(去重/去与机会精选重复/缺标识丢弃, 见 lib/dashboard-home-audit);
  //       ②响应只在"快照指纹一致 + 序号合法 + 未点名别的标的"时才采用, 否则整份作废,
  //         按原始顺序 + 原始信号展示 —— 最坏是少一句 AI 摘要, 绝不是张冠李戴。
  const rawAgenda = useMemo<AgendaCandidate[]>(() => {
    const out: AgendaCandidate[] = []
    for (const h of alertHits) {
      out.push({ type: 'alert', symbol: h.symbol, name: h.name || h.symbol, market: h.market, signal: `触发提醒 ${h.rule_name}` })
    }
    for (const s of urgent) {
      out.push({
        type: s.has_position ? 'holding' : 'watch',
        symbol: s.symbol,
        name: s.name,
        market: s.market,
        change_pct: s.change_pct,
        signal: s.suggestion?.signal || (s.alert_type ? (ALERT_LABEL[s.alert_type] ? t(`dashboard.${ALERT_LABEL[s.alert_type]}`) : s.alert_type) : ''),
      })
    }
    for (const a of diag?.alerts || []) out.push({ type: 'risk', name: '组合风险', market: '', signal: a })
    for (const o of opportunities.slice(0, 3)) {
      out.push({ type: 'opportunity', symbol: o.stock_symbol, name: o.stock_name || o.stock_symbol, market: o.stock_market, signal: o.signal || o.reason || o.action_label || '' })
    }
    return out
  }, [alertHits, urgent, diag, opportunities, t])

  const agenda = useMemo(
    () => buildAgendaCandidates(rawAgenda, opportunitySymbols),
    [rawAgenda, opportunitySymbols],
  )
  const candidates = agenda.candidates
  const candKey = useMemo(() => agendaSnapshotKey(candidates), [candidates])

  /** AI 策展结果 + 它所对应的候选快照指纹(指纹不符 = 说明属于旧候选, 不可用) */
  const [curatedState, setCuratedState] = useState<{ key: string; items: CuratedItem[] | null } | null>(null)
  const curateSeqRef = useRef(0)
  /** 请求用的候选快照。effect 只认指纹: 30s 轮询会重算候选数组, 内容没变就不该再打一次 AI。 */
  const agendaRef = useRef<AgendaCandidate[]>(candidates)
  agendaRef.current = candidates

  useEffect(() => {
    const snapshot = agendaRef.current
    if (snapshot.length === 0) {
      curateSeqRef.current += 1 // 作废在途响应
      setCuratedState(null)
      return
    }
    const seq = ++curateSeqRef.current
    let alive = true
    const key = candKey
    dashboardApi
      .curate(snapshot)
      .then((r) => {
        // 乱序守卫: 只认最后一次请求的响应(后发先至的旧响应不得落地)
        if (!alive || seq !== curateSeqRef.current) return
        setCuratedState({ key, items: Array.isArray(r?.items) ? r.items : null })
      })
      .catch(() => {
        if (!alive || seq !== curateSeqRef.current) return
        setCuratedState({ key, items: null }) // 失败: 明确无说明, 走原始信号
      })
    return () => {
      alive = false
    }
    // 只认候选指纹(snapshot 走 ref): 数组引用每次 load 都变, 放进 deps 会重复请求 AI
  }, [candKey])

  const agendaFeed = useMemo(
    () =>
      buildAgendaFeed({
        snapshot: candidates,
        curated: curatedState?.items ?? null,
        responseForSnapshot: curatedState?.key ?? null,
        currentSnapshot: candKey,
      }),
    [candidates, curatedState, candKey],
  )
  const feed: AgendaRow[] = agendaFeed.rows
  const agendaRequestFailed = scanState === 'error' || alertsState === 'error'

  const today = useMemo(() => {
    const d = new Date()
    const mm = String(d.getMonth() + 1).padStart(2, '0')
    const dd = String(d.getDate()).padStart(2, '0')
    return `${d.getFullYear()}-${mm}-${dd}`
  }, [])
  const hasHoldings = (diag?.position_count ?? 0) > 0
  const benchReady = bench && !bench.empty && bench.excess_return != null
  const hasWatchlist = (overview?.kpis?.watchlist_count ?? 0) > 0

  // 市场分布 stacked 条的分段(占比降序,过滤掉 0 占比)
  const marketSegs = useMemo(() => {
    if (!diag || diag.total_market_value <= 0) return []
    return Object.entries(diag.by_market)
      .map(([market, value]) => ({ market, pct: (value / diag.total_market_value) * 100 }))
      .filter((s) => s.pct > 0.05)
      .sort((a, b) => b.pct - a.pct)
  }, [diag])

  // 领涨/拖累双向条的归一基准(取全量 attribution 里最大贡献绝对值,双向对称)
  const attributionMaxAbs = useMemo(() => {
    if (attribution.length === 0) return 0
    return Math.max(...attribution.map((a) => Math.abs(a.contribution_pct)), 0.01)
  }, [attribution])

  // perf(2026-10-02): ResonancePanel 的 actions 元素此前每次渲染都新建 → memo 恒失效(入参引用变)。
  // 固定引用后, 无关状态变更不再重渲染共振区。
  const resonanceScanAction = useMemo(
    () => <ScanJobButton path="/resonance/scan/run" title={t('dashboard.resonanceScan')} />,
    [t],
  )

  // v0.4.6 KPI 带: 情绪周期标签 + 主线 Top1(轻量拉取, 与下方完整卡错峰复用缓存)
  const phaseKpi = usePhaseLabel()
  const mainlineKpi = useMainlineTop1()
  /** 龙头名(真实嵌套 leader.name; 兼容旧扁平字段) —— 取不到 = null, 表头不渲染 */
  const mainlineLeader = mainlineLeaderName(mainlineKpi.top)
  /** 资金流三指标各自的上游(可能不同源) —— 逐个标注, 不合并成一句 */
  const flowParts = useMemo(() => flowSourceParts(marketFlow), [marketFlow])
  /** 机会精选基准日: 全一致才给日期, 缺失/不一致都如实标出(不挑一个冒充) */
  const picksBaseline = useMemo(
    () => opportunityBaselineDate(opportunities.map((o) => ({ snapshot_date: o.snapshot_date }))),
    [opportunities],
  )
  /** 持仓成本缺失条数(计入持仓数但不计入投入成本, 后端诚实分列) */
  const unpricedPositions = Number(overview?.kpis?.unpriced_positions ?? overview?.portfolio?.unpriced_positions ?? 0) || 0
  /** 组合风险项(overview.action_center.risk_items —— 此前首页从未接线) */
  const riskItems = overview?.action_center?.risk_items ?? []
  /** 盘前预案: 拆出可执行(有标的+有动作)与不可执行, 后者明示条数而不是渲染成空行 */
  const premarketPlans = useMemo(() => splitPremarketPlans(premarket?.structured?.plans), [premarket])


  return (
    <div className="page-container sida-page-enter pb-10">
      <PageHeader
        title={t('dashboard.subtitle')}
        actions={<>
          <Button onClick={() => load()} disabled={loading} size="sm" variant="ghost">
            <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />{t('common.refresh')}
          </Button>
          <Button onClick={openOnboarding} size="sm" variant="ghost">{t('dashboard.onboarding')}</Button>
          <Button onClick={() => setCustomizerOpen(true)} size="sm" variant="ghost" title={t('dashboard.customize')}>
            <SlidersHorizontal className="mr-1.5 h-3.5 w-3.5" />{t('dashboard.customize')}
          </Button>
        </>}
        metadata={<>
          {refreshedAt && <StatusChip><Clock3 className="h-3 w-3" aria-hidden="true" />{formatHeaderTime(refreshedAt)}</StatusChip>}
          <MarketStatusPills items={marketStatus} />
        </>}
      />

      {/* P0-2 收尾(2026-09-18): 首屏「结论行」—— 一行读完市场状态(情绪阶段/涨跌家数/成交/主力净流入/口径)。
          为什么: 首页此前是"一堆碎片各自成块", 首屏读完说不出结论; 密度实测 784 也偏低。
          数据**全部取自本页已有 state**(phaseKpi / marketFlow), 不新增请求; 缺数一律 `--`, 不用 0 顶。 */}
      <div
        data-testid="market-conclusion"
        className="card-surface mb-4 rounded-xl bg-card p-4"
      >
        {/* 2026-10-24: 右侧曾整片留白(14% 屏高只放 6 个数字) → 挂大盘分时走势带。
            左列宽度自适应, 右列 280–380; 窄屏(<lg)堆叠, 走势带落到数字下方。
            分时数据独立请求, 不阻塞结论句渲染(首页冷启动结论可见已 2.7s, 不能再压)。 */}
        <div className="grid gap-3 lg:grid-cols-[1fr_minmax(280px,380px)] lg:items-start">
        <div className="min-w-0">
        {/* 结论句（阶段与资金分源）(2026-10-24 L2-A): 首屏先给一句非数字结论 —— 此前 8 个数字并排, 读完说不出结论。
            只用本页已有 state, 缺数如实写「未知/尚未识别」, 不用 0 顶。 */}
        <p className="text-[16px] font-medium leading-snug text-foreground">
          {phaseKpi.loading && !phaseKpi.label
            ? '正在取市场状态…'
            : `市场情绪 ${phaseKpi.label ?? '未知'}，${
                marketFlow?.up_count != null && marketFlow?.down_count != null
                  ? (marketFlow.up_count >= marketFlow.down_count ? '红盘占优' : '绿盘占优')
                  : '涨跌家数未取到'
              }，主线在${mainlineKpi.top?.name ?? (mainlineKpi.loading ? '识别中' : '尚未识别')}`}
          {phaseKpi.unavailableNote ? <span className="ml-1 text-[12px] text-muted-foreground">（{phaseKpi.unavailableNote}）</span> : null}
        </p>
        {/* 3 个结论数字: 涨停 / 涨跌 / 主线强度(无强度则主线名) */}
        <div className="mt-2 grid grid-cols-3 gap-3">
          <div>
            <div className="text-[12px] text-muted-foreground">涨停</div>
            <div className="font-num text-[20px] font-semibold tabular-nums text-stock-up">{phaseKpi.limitUp ?? '--'}</div>
          </div>
          <div>
            <div className="text-[12px] text-muted-foreground">涨 / 跌</div>
            <div className="font-num text-[20px] font-semibold tabular-nums">
              <span className="text-stock-up">{marketFlow?.up_count ?? '--'}</span>
              <span className="mx-1 text-muted-foreground">/</span>
              <span className="text-stock-down">{marketFlow?.down_count ?? '--'}</span>
            </div>
          </div>
          <div className="min-w-0">
            <div className="text-[12px] text-muted-foreground">主线 Top1</div>
            <div className="truncate font-num text-[20px] font-semibold tabular-nums text-foreground">
              {mainlineKpi.top?.name ?? (mainlineKpi.loading ? '…' : '--')}
            </div>
          </div>
        </div>
        {/* 细项降为第二行小字: 封板率 / 成交 / 主力净流入 / 口径 */}
        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-border pt-2 text-[12px] text-muted-foreground">
          {/* 2026-11-08: seal_rate 是**比例**(0.62 = 62%), 原实现直接 toFixed(0)+'%' → 显示 1%。
              归一化在 lib 层(formatSealRate), 缺值仍写 '--' 不写 0%。 */}
          <span>封板率 <b className="font-mono text-foreground">{formatSealRate(phaseKpi.sealRate)}</b></span>
          <span>成交 <b className="font-mono text-foreground">{marketFlow?.total_amount == null ? '--' : `${safeFixed(marketFlow?.total_amount, 0)}亿`}</b></span>
          <span>主力净流入 <b className={`font-mono ${marketFlow?.total_main_flow == null ? 'text-muted-foreground' : marketFlow?.total_main_flow >= 0 ? 'text-stock-up' : 'text-stock-down'}`}>{safeFlow(marketFlow?.total_main_flow)}</b></span>
          <span className="ml-auto">
            <CaliberBadge caliber={caliberOf(marketFlow?.caliber)} label={marketFlow?.caliber_label || undefined} />
          </span>
        </div>
        {/* 分源日期与口径(2026-11-08 audit): 上面 4 个数字来自 2 个不同源(阶段快照 / 大盘资金流),
            原来并排却不标来源与日期 → 读者会当成同一时刻同一口径。这里逐源写清:
            有日期写日期, 没有就明写"未提供/时点未知" —— 绝不拿"今天"或另一源的时间顶上。 */}
        <div
          data-testid="conclusion-sources"
          className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-muted-foreground"
        >
          <span title="情绪阶段/涨停家数来自 /market/phase 的日频阶段快照">
            情绪·涨停 <b className="font-normal text-foreground">阶段池</b> · {phaseKpi.tradeDate ?? '日期未核验'}
            {phaseKpi.error && ' · 刷新失败'}
            {phaseKpi.label === '修复' && ' · 兜底分类，不代表转强'}
          </span>
          <span title="涨跌家数/成交额/主力净流入来自大盘资金流接口; 三者可能各自回落不同上游, 故逐个标注">
            主力 <b className="font-normal text-foreground">{flowParts.main}</b>
            {' · '}成交 <b className="font-normal text-foreground">{flowParts.amount}</b>
            {' · '}涨跌 <b className="font-normal text-foreground">{flowParts.breadth}</b>
            {' · '}
            {marketFlow?.timestamp
              ? `快照 ${snapshotClock(marketFlow.timestamp) ?? '时点无法解析'}`
              : '快照时点未知'}
            {marketFlow?.degraded ? ' · 资金字段降级(仅涨跌家数可用)' : ''}
            {marketFlow?.stale ? ' · 滞后快照' : ''}
          </span>
          <span title="主线 Top1 来自 /market/mainline(涨停池聚合, 日频刷新的 SWR 缓存); 日期为涨停池数据日, 非本次拉取时间">
            主线 <b className="font-normal text-foreground">/market/mainline</b> ·{' '}
            {mainlineSourceLine({
              asOf: mainlineKpi.asOf,
              stale: mainlineKpi.stale,
              ageS: mainlineKpi.ageS,
              loading: mainlineKpi.loading,
            })}
          </span>
        </div>
        <div className="mt-2 border-t border-border pt-2">
          <MarketBroadcast />
        </div>
        </div>
        <IndexTrendBand />
        </div>
      </div>

      {/* 核心接口失败横幅:失败≠空态,给出重试入口 */}
      {/* 2026-08-17: 数据源失败显式标识 — ErrorBanner 组件,展示具体哪个源挂了 */}
      <ErrorBanner errors={sourceErrors} onDismiss={(id) => setSourceErrors(prev => prev.filter(e => e.id !== id))} retryAll={load} />

      <MarketSessionWorkbench clock={marketStatus.find(item => item.code === 'CN')?.workbench}
        stale={marketStatusStale} myPerms={myPerms} />

      {/* A1 看板定制: main 区(全宽纵列) flex 容器 — style.order 实现分区内排序 */}
      <div className="flex flex-col gap-4">
      {/* 指数走势 pills */}
      {shown('indices') && (
      <div style={{ order: orderIndex(layout, 'indices') }} className="grid grid-cols-2 gap-2.5 md:grid-cols-3 lg:grid-cols-6">
        {loading && indices.length === 0
          ? Array.from({ length: HOME_INDEX_LIMIT }).map((_, i) => (
              <div key={i} className="p-2.5">
                <Skeleton className="h-2.5 w-16" />
                <Skeleton className="mt-1.5 h-4 w-14" />
                <Skeleton className="mt-2 h-6 w-full" />
              </div>
            ))
          : indices.slice(0, HOME_INDEX_LIMIT).map((ix) => (
          <button
            key={`${ix.market}:${ix.symbol}`}
            data-testid="index-pill"
            onClick={() => navigate(`/index/${ix.symbol}`)}
            className="relative rounded-md border border-border p-2.5 text-left hover:border-primary/40 transition-colors cursor-pointer min-h-[44px] bg-card"
          >
            <div className="flex items-start justify-between gap-1">
              <div className="min-w-0">
                <Stat
                  label={ix.name}
                  value={<AnimatedNumber value={ix.current_price} format={(v) => safeFixed(v, 2)} />}
                  className="[&>div:nth-child(2)]:text-[20px]"
                />
              </div>
              <FlashValue value={ix.change_pct}>
                {/* L2-A 第3步: 证据层每卡只留 1 个数字(点位) + 方向箭头。
                    涨跌幅数值移入 title, 不再和点位并排抢首屏注意力。 */}
                {/* 2026-10-24: 只有箭头时「涨了多少」要悬停才知道 —— 恢复数值。
                    箭头留作方向（色盲友好），百分比给量级。 */}
                <span
                  className={`shrink-0 rounded px-1 py-0.5 font-num tabular-nums text-[12px] ${pctChipCls(ix.change_pct)}`}
                  title={ix.change_pct != null ? `${pct(ix.change_pct)}（值在同名指数页）` : '无数据'}
                >
                  {ix.change_pct == null
                    ? '—'
                    : `${ix.change_pct > 0 ? '▲' : ix.change_pct < 0 ? '▼' : '→'} ${pct(ix.change_pct)}`}
                </span>
              </FlashValue>
            </div>
            {ix.spark && ix.spark.length >= 2 && (
              <div className="mt-1.5">
                {/* 2026-09-04 存在感: 面积渐变(此前纯1.5px细线深色底看不清趋势) */}
                <Sparkline data={ix.spark} height={26} className={moveColor(ix.change_pct)} fill="currentColor" />
              </div>
            )}
          </button>
        ))}
      </div>
      )}

      {/* KPI 带与结论行 6 个数字完全重复(涨跌/净流入/成交/情绪/主线/涨停跌停),
          默认收起但**保留模块**(看板定制里仍可开), 表头写明重复关系, 不让人以为丢了数据。 */}
      {shown('kpi') && (
      <div style={{ order: orderIndex(layout, 'kpi') }} className="min-w-0">
      <CollapsibleSection
        id="kpi"
        header={
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <h2 className="text-[14px] font-semibold">{t('dashboard.kpiBand')}</h2>
            <span className="text-[12px] text-muted-foreground">
              与上方结论行同源同值（涨停 / 涨跌 / 净流入 / 成交），需要横向对照时展开
            </span>
          </div>
        }
      >
      <KpiBandMemo
        upCount={marketFlow?.up_count ?? null}
        downCount={marketFlow?.down_count ?? null}
        mainFlowYi={marketFlow?.total_main_flow ?? null}
        amountYi={marketFlow?.total_amount ?? null}
        phase={phaseKpi}
        mainlineTop1={mainlineKpi.top}
        mainlineLoading={mainlineKpi.loading}
        mainlineError={mainlineKpi.error}
      />
      </CollapsibleSection>
      </div>
      )}

      {/* 市场全景: 情绪周期 6 阶段 / 主线识别 / 市场温度。
          三张卡本身是**直方图 + 刻度**(实测 13 个数字), 属于「证据」不是「结论」;
          但它们的结论(哪个阶段、主线是谁)必须常显 —— 所以放进表头, 卡体折叠。 */}
      {shown('overview') && (
      <div id="market-phase-anchor" data-testid="market-panorama" style={{ order: orderIndex(layout, 'overview') }} className="min-w-0">
        <CollapsibleSection
          id="overview"
          presentation="group"
          header={
            <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
              <h2 className="text-[14px] font-semibold">市场全景</h2>
              <span className="text-[12px] text-foreground">
                情绪 <b className="font-medium">{phaseKpi.label ?? (phaseKpi.loading ? '识别中' : '未知')}</b>
              </span>
              <span className="text-[12px] text-foreground">
                主线 <b className="font-medium">{mainlineKpi.top?.name ?? (mainlineKpi.loading ? '识别中' : '尚未识别')}</b>
                {/* 2026-11-08: /market/mainline 的龙头是**嵌套对象** `leader:{code,name,days,amount}`,
                    原代码读扁平 `leader_name`(接口从未返回) → 表头永远没有龙头。
                    这里按真实结构接线(helper 兼容旧字段), 取不到就不渲染, 不编造。 */}
                {mainlineLeader ? (
                  <span className="ml-1 text-[12px] text-muted-foreground">龙头 {mainlineLeader}</span>
                ) : null}
              </span>
              <span className="text-[12px] text-muted-foreground">展开看阶段分布 / 强度对比 / 温度刻度</span>
            </div>
          }
        >
          <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-3">
            <div className="analysis-section min-w-0"><MarketPhaseCardMemo /></div>
            <div className="analysis-section min-w-0"><MarketMainlineCardMemo /></div>
            {/* v0.4.7: 市场温度仪表盘(数据复用 phase 接口) */}
            <div className="analysis-section min-w-0"><PhaseGaugeCard /></div>
          </div>
        </CollapsibleSection>
      </div>
      )}

      {/* 大盘资金流(东财两市主力净流入, 对齐同花顺APP) */}
      {/* 反AI模板 P2:次要列表区去卡片化 — 去掉盒子, 顶部 1px hairline + 留白, 标题/指标直排 */}
      {shown('fundflow') && marketFlow && (
        <div style={{ order: orderIndex(layout, 'fundflow') }} className="min-w-0">
          <CollapsibleSection
            id="fundflow"
            header={
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
                <h2 className="text-[14px] font-semibold">{t('dashboard.fundflow')}</h2>
                {/* 折叠态也要能读到方向与量级：主力净流入直接进表头 */}
                <b
                  className={`font-mono text-[14px] font-semibold ${marketFlow.total_main_flow == null
                    ? 'text-muted-foreground'
                    : marketFlow.total_main_flow >= 0
                      ? 'text-stock-up'
                      : 'text-stock-down'}`}
                >
                  {safeFlow(marketFlow.total_main_flow)}
                </b>
                <span className="text-[12px] text-muted-foreground">
                  {t('dashboard.amount')} {marketFlow?.total_amount == null ? '--' : `${safeFixed(marketFlow?.total_amount, 0)}亿`}
                </span>
                <span className="text-[12px] text-muted-foreground">
                  {t('dashboard.up')} <b className="font-mono text-stock-up">{marketFlow.up_count ?? '--'}</b>
                  {' / '}
                  {t('dashboard.down')} <b className="font-mono text-stock-down">{marketFlow.down_count ?? '--'}</b>
                </span>
                <span className="text-[12px] text-muted-foreground">
                  {t('dashboard.sh')} {safeFixed(marketFlow.sh_flow, 1)}亿 · {t('dashboard.sz')} {safeFixed(marketFlow.sz_flow, 1)}亿
                </span>
                {/* 2026-11-08: 来源与时点必须来自**响应本身**, 不能写死一句"东财·两市主力"
                    (库内快照/同花顺降级时那句话就是错的)。缺 timestamp → 明写"时点未知"。 */}
                <span
                  data-testid="flow-snapshot"
                  className="text-[12px] text-muted-foreground"
                  title="来源与快照时点取自本次响应字段(source/timestamp); 时点缺失时不做任何推断"
                >
                  {flowSourceLabel(marketFlow.source)}
                  {' · '}
                  {marketFlow.timestamp
                    ? `快照 ${snapshotClock(marketFlow.timestamp) ?? '时点无法解析'}`
                    : '快照时点未知'}
                  {marketFlow.degraded ? ' · 资金字段降级(仅涨跌家数)' : ''}
                </span>
                <span
                  className="cursor-help text-[12px] text-muted-foreground underline decoration-dotted underline-offset-2"
                  title={marketFlow.caliber_label || t('dashboard.caliberHint')}
                >
                  {t('dashboard.caliberLabel')}
                </span>
                {marketFlow.stale && (
                  <span className="text-[12px] text-amber-600" title={t('dashboard.staleHint')}>
                    · {t('dashboard.stale')}{marketFlow.stale_age_sec != null ? t('dashboard.staleMin', { n: Math.max(1, Math.round(marketFlow.stale_age_sec / 60)) }) : ''}
                  </span>
                )}
              </div>
            }
          >
          {/* v0.4.7: 日内主力净流入面积图(30s 快照序列) */}
          <FlowHistoryChartMemo />

          {/* 板块资金明细: 流入榜 / 流出榜 */}
          {(marketFlow.inflow_boards?.length || marketFlow.outflow_boards?.length) ? (
            <div className="mt-2 grid grid-cols-1 md:grid-cols-2 gap-3">
              {marketFlow.inflow_boards?.length ? (
                <div>
                  <div className="mb-1 text-[12px] font-semibold text-stock-up">{t('dashboard.inflowBoards')}</div>
                  <div className="space-y-0.5">
                    {(() => {
                      const maxIn = Math.max(...(marketFlow.inflow_boards?.map(x => x.net_inflow) || [1]), 0.01)
                      return marketFlow.inflow_boards.map((b, bi) => (
                        <div key={b.name} className="relative flex justify-between overflow-hidden rounded text-[12px]">
                          {/* 2026-09-05 质感: 纯色10% → 左实右虚渐变，有“水位感” */}
                          <div className="absolute inset-y-0 left-0 bg-gradient-to-r from-stock-up/25 to-stock-up/5 transition-all duration-500" style={{ width: `${Math.min(100, (b.net_inflow / maxIn) * 100)}%`, transitionDelay: `${bi * 60}ms` }} />
                          <span className="relative z-10 truncate px-1 text-muted-foreground" title={b.name}>{b.name}</span>
                          <span className="relative z-10 font-mono tabular-nums text-stock-up">+{safeFixed(b.net_inflow, 1)}亿</span>
                        </div>
                      ))
                    })()}
                  </div>
                </div>
              ) : null}
              {marketFlow.outflow_boards?.length ? (
                <div>
                  <div className="mb-1 text-[12px] font-semibold text-stock-down">{t('dashboard.outflowBoards')}</div>
                  <div className="space-y-0.5">
                    {(() => {
                      const maxOut = Math.max(...(marketFlow.outflow_boards?.map(x => Math.abs(x.net_inflow)) || [1]), 0.01)
                      return marketFlow.outflow_boards.map((b, bi) => (
                        <div key={b.name} className="relative flex justify-between overflow-hidden rounded text-[12px]">
                          <div className="absolute inset-y-0 left-0 bg-gradient-to-r from-stock-down/25 to-stock-down/5 transition-all duration-500" style={{ width: `${Math.min(100, (Math.abs(b.net_inflow) / maxOut) * 100)}%`, transitionDelay: `${bi * 60}ms` }} />
                          <span className="relative z-10 truncate px-1 text-muted-foreground" title={b.name}>{b.name}</span>
                          <span className="relative z-10 font-mono tabular-nums text-stock-down">{safeFixed(b.net_inflow, 1)}亿</span>
                        </div>
                      ))
                    })()}
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
          </CollapsibleSection>
        </div>
      )}
      {/* 三指标共振(2026-09-11 数智决策升级 B): 盘后全市场扫描落库结果 */}
      {shown('resonance') && (
        <div style={{ order: orderIndex(layout, 'resonance') }} className="analysis-section">
          <ResonancePanelMemo actions={resonanceScanAction} />
        </div>
      )}
      </div>{/* /A1 main 区 */}

      {/* 异动池(东财) | 热榜(同花顺):并排双列,移动端堆叠;独立加载,任一失败静默不影响首页 */}
      {/* 反AI模板 P2:异动/热榜同为列表感区块, 去卡片化 — 与大盘资金流一致 hairline 分隔 */}
      {(shown('anomalies') || shown('breadth')) && <div data-testid="dashboard-duo" className={`mt-5 grid grid-cols-1 items-start gap-4 ${!anomaliesCollapsed && shown('anomalies') && shown('breadth') ? 'md:grid-cols-2' : ''}`}>
        {/* 异动池(东财) — v0.4.7 与涨跌分布并排 */}
        {shown('anomalies') && (
        <div style={{ order: orderIndex(layout, 'anomalies') }}>
          <CollapsibleSection
            id="anomalies"
            onCollapsedChange={setAnomaliesCollapsed}
            onExpand={loadAnomalies}
            header={
              <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                <h2 className="text-[14px] font-semibold">{t('dashboard.anomalies')}</h2>
                <span className="font-mono text-[12px] text-foreground">
                  {anomaliesLoading && anomalies.length === 0 ? '…' : `${anomalies.length} 只`}
                </span>
                <span className="text-[12px] text-muted-foreground">{t('dashboard.anomaliesSource')}</span>
              </div>
            }
          >
          {anomaliesLoading && anomalies.length === 0 ? (
            <div className="space-y-2 py-1">
              {Array.from({ length: 5 }).map((_, i) => (
                <Skeleton key={i} className="h-10 w-full" />
              ))}
            </div>
          ) : anomalies.length === 0 ? (
            <div className="py-6 text-center text-[12px] text-muted-foreground">{t('dashboard.noAnomalies')}</div>
          ) : (
            <div className="divide-y divide-border/40">
              {anomalies.map((a, i) => {
                const sym = a.symbol || a.code || ''
                const dev = a.deviation ?? a.deviation_pct ?? null
                const days = a.deviation_days ?? a.days
                const rule = a.rule || a.reason || ''
                return (
                  <button
                    key={`${sym}-${i}`}
                    type="button"
                    onClick={() => sym && openStock(sym, a.market || 'CN', a.name || '')}
                    onContextMenu={(e) => {
                      if (!sym) return
                      openStockContextMenu(e, { symbol: sym, name: a.name || sym, market: a.market || 'CN', hasPosition: false })
                    }}
                    className="flex w-full items-center gap-2.5 py-1.5 text-left transition-colors hover:bg-s2 min-h-[44px]"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-[14px] font-medium" title={a.name || sym || '--'}>{a.name || sym || '--'}</span>
                        <span className="shrink-0 font-mono text-[12px] text-muted-foreground">{sym}</span>
                        {a.is_today && (
                          <span className="shrink-0 rounded bg-amber-500/15 px-1 text-[12px] text-amber-500">{t('dashboard.todayTag')}</span>
                        )}
                      </div>
                      {rule && <div className="truncate text-[12px] text-muted-foreground" title={rule}>{rule}</div>}
                    </div>
                    {dev != null && (
                      <span className="shrink-0 text-[12px] text-muted-foreground">
                        {t('dashboard.deviation')} {pct(dev)}
                        {days ? ` · ${t('dashboard.days', { n: days })}` : ''}
                      </span>
                    )}
                    <span className={`shrink-0 rounded px-1.5 py-0.5 font-mono text-[12px] ${pctChipCls(a.change_pct)}`}>
                      {a.change_pct != null ? pct(a.change_pct) : '--'}
                    </span>
                  </button>
                )
              })}
            </div>
          )}
          </CollapsibleSection>
        </div>
        )}

        {/* v0.4.7: 全市场涨跌分布(双向柱) */}
        {shown('breadth') && (
        <div style={{ order: orderIndex(layout, 'breadth') }} className="analysis-section">
          <SectionHeader title={t('dashboard.breadth')} action={<span className="text-[12px] text-muted-foreground">{t('dashboard.breadthScope')}</span>} />
          <BreadthDistributionChartMemo />
        </div>
        )}
      </div>}
      {/* 热榜已移除(v0.4.7): 与发现页重复 */}

      {/* 主体:PC 工作台 3 列(要紧事3 | 体检6 | 机会3);次级 2 列(简报6 | 机会发现6)。1280px 以下回退 7/5-5/7 两行布局 */}
      {/* 反AI模板 P2:上方列表区已去卡片化, 工作台卡片区补 mt-3 维持呼吸感 */}
      <div className="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-12">
        {/* 今日要紧事(左列,窄) */}
        {shown('agenda') && (
        <div data-testid="agenda-panel" style={{ order: orderIndex(layout, 'agenda') }} className="analysis-section lg:col-span-7 xl:col-span-3">
          <SectionHeader
            title="今日要紧事"
            action={
              <>
                <span className="hidden text-[12px] text-muted-foreground xl:inline">你的持仓/自选里今天该关注的</span>
                {feed.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setShareDigest(true)}
                    className="inline-flex items-center gap-1 text-[12px] text-muted-foreground transition-colors hover:text-primary"
                    title="生成今日盯盘分享图"
                  >
                    <Share2 className="h-3.5 w-3.5" />
                    分享图
                  </button>
                )}
              </>
            }
          />
          {loading && candidates.length === 0 ? (
            /* 首次加载骨架(扫描完成后替换为真实列表) */
            <SkeletonRows rows={6} />
          ) : candidates.length === 0 ? (
            /* 2026-11-08: 请求失败 ≠ 今天没事。原来只要数组为空就写"今日暂无明显异动 ✓",
               一次 502 就变成给人吃定心丸的假空态。失败必须显式说明并可重试。 */
            agendaRequestFailed ? (
              <div data-testid="agenda-request-failed" className="py-5 text-center">
                <div className="text-[12px] text-amber-600 dark:text-amber-500">
                  扫描请求失败 · 不代表今天没有事件
                </div>
                <button
                  type="button"
                  onClick={() => load()}
                  className="mt-2 rounded border border-border px-3 py-1 text-[12px] text-primary transition-colors hover:bg-accent"
                >
                  重试
                </button>
              </div>
            ) : todos.length > 0 ? (
              <div className="space-y-1.5 py-1">
                <div className="text-[12px] text-muted-foreground">今日暂无异动/触发 ✓ · 待办:</div>
                {todos.map((t, i) => (
                  <div
                    key={i}
                    className={`flex items-center gap-2 py-1 text-[12px] ${t.symbol ? 'cursor-pointer hover:bg-s2' : ''}`}
                    onClick={() => t.symbol && openStock(t.symbol, t.market || 'CN', '')}
                    onContextMenu={(e) => {
                      if (!t.symbol) return
                      openStockContextMenu(e, { symbol: t.symbol, name: t.symbol, market: t.market || 'CN', hasPosition: false })
                    }}
                  >
                    <span className="shrink-0 rounded bg-amber-500/15 px-1 text-[12px] text-amber-500">
                      {t.type === 'no_alert' ? '加提醒' : '将到期'}
                    </span>
                    <span className="truncate" title={t.message}>{t.message}</span>
                  </div>
                ))}
              </div>
            ) : (
              <div className="py-6 text-center text-[12px] text-muted-foreground">今日暂无明显异动或触发信号 ✓</div>
            )
          ) : (
            <div data-testid="agenda-feed" className="divide-y divide-border/40">
              {/* fail closed 要可见: AI 说明被作废时明说一句, 而不是悄悄换成原始信号让人以为 AI 没跑 */}
              {agendaFeed.mode === 'raw' && curatedState?.items ? (
                <div data-testid="agenda-ai-fallback" className="pt-1 text-[12px] text-muted-foreground">
                  AI 排序未采用；以下为原始事件与信号。
                </div>
              ) : agendaFeed.mode === 'ai' ? (
                <div data-testid="agenda-ai-limited" className="pt-1 text-[12px] text-muted-foreground">
                  AI 用于排序，逐股 AI 解释暂不可用；以下展示原始信号。
                </div>
              ) : null}
              {feed.map((it, i) => {
                const badge = FEED_BADGE[it.type] || { labelKey: '', cls: 'bg-accent text-muted-foreground' }
                return (
                  <div
                    key={`${it.type}:${it.symbol || it.name || ''}:${i}`}
                    data-testid="agenda-row"
                    className={`flex items-center gap-3 py-2 min-h-[44px] ${it.symbol ? 'cursor-pointer hover:bg-s2' : ''}`}
                    onClick={() => it.symbol && openStock(it.symbol, it.market || 'CN', it.name || '')}
                    onContextMenu={(e) => {
                      if (!it.symbol) return
                      openStockContextMenu(e, {
                        symbol: it.symbol,
                        name: it.name || it.symbol,
                        market: it.market || 'CN',
                        hasPosition: it.type === 'holding',
                      })
                    }}
                  >
                    <span className={`shrink-0 rounded px-1 text-[12px] ${badge.cls}`}>{badge.labelKey ? t(badge.labelKey) : it.type}</span>
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-[14px] font-medium" title={it.name || it.symbol}>{it.name || it.symbol}</div>
                      {it.why && <div className="truncate text-[12px] text-muted-foreground" title={it.why}>{it.why}</div>}
                    </div>
                    <span className={`shrink-0 rounded px-1.5 py-0.5 font-mono text-[12px] ${pctChipCls(it.change_pct)}`}>
                      {it.change_pct != null ? pct(it.change_pct) : '--'}
                    </span>
                  </div>
                )
              })}
            </div>
          )}
        </div>
        )}

        {/* 组合体检(中列,宽) */}
        {shown('portfolio') && (
        <div style={{ order: orderIndex(layout, 'portfolio') }} className="analysis-section lg:col-span-5 xl:col-span-6">
          <div className="mb-2 flex items-center gap-2">
            <ShieldAlert className="h-4 w-4 text-primary" />
            <h2 className="text-[14px] font-semibold">组合体检</h2>
            {(benchReady || hasHoldings) && (
              /* v0.4.7: 两个分享入口合并为一个下拉, 减少头部按钮拥挤 */
              <details className="relative ml-auto">
                <summary className="inline-flex cursor-pointer list-none items-center gap-1 text-[12px] text-muted-foreground transition-colors hover:text-primary">
                  <Share2 className="h-3.5 w-3.5" />
                  分享 ▾
                </summary>
                <div className="absolute right-0 z-20 mt-1 w-28 rounded-md border border-border bg-card py-1 ">
                  {benchReady && (
                    <button
                      type="button"
                      onClick={(e) => { setShareBench(true); (e.currentTarget.closest('details') as HTMLDetailsElement).open = false }}
                      className="block w-full px-3 py-1.5 text-left text-[12px] hover:bg-s2"
                    >
                      成绩单图
                    </button>
                  )}
                  {hasHoldings && (
                    <button
                      type="button"
                      onClick={(e) => { setShareDiag(true); (e.currentTarget.closest('details') as HTMLDetailsElement).open = false }}
                      className="block w-full px-3 py-1.5 text-left text-[12px] hover:bg-s2"
                    >
                      体检图
                    </button>
                  )}
                </div>
              </details>
            )}
          </div>
          {diagState === 'error' && !diag ? (
            /* 2026-11-08: 诊断接口失败原来被渲染成"暂无持仓" —— 把故障说成"你没持仓", 最坏的一种假空态 */
            <div data-testid="portfolio-request-failed" className="py-5 text-center">
              <div className="text-[12px] text-amber-600 dark:text-amber-500">持仓诊断请求失败 · 不代表没有持仓</div>
              <button
                type="button"
                onClick={() => load()}
                className="mt-2 rounded border border-border px-3 py-1 text-[12px] text-primary transition-colors hover:bg-accent"
              >
                重试
              </button>
            </div>
          ) : loading && !diag ? (
            /* 首次加载骨架 */
            <SkeletonRows rows={4} />
          ) : !hasHoldings ? (
            <div className="flex flex-col items-center gap-2 py-5 text-center">
              <div className="text-[12px] text-muted-foreground">{loading ? '加载中…' : '暂无持仓'}</div>
              {!loading && (
                <Button variant="outline" size="sm" className="h-7 text-[12px]" onClick={() => navigate('/portfolio')}>
                  去添加持仓
                </Button>
              )}
            </div>
          ) : (
            <div data-testid="portfolio-body" className="space-y-3 text-[12px]">
              {/* 图例行:色块 + 我的组合/基准收益 + 超额 chip */}
              <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
                <div className="flex items-center gap-3">
                  <span className="flex items-center gap-1.5">
                    <span className="h-[3px] w-3.5 rounded-full bg-primary" />
                    <span className="text-muted-foreground">我的组合 {benchReady ? pct(bench!.portfolio_return) : ''}</span>
                  </span>
                  <span className="flex items-center gap-1.5">
                    <span className="h-0 w-3.5 border-t-[1.5px] border-dashed border-muted-foreground/70" />
                    <span className="text-muted-foreground">
                      {bench?.benchmark_label || '沪深300'} {benchReady ? pct(bench!.benchmark_return) : ''}
                    </span>
                  </span>
                </div>
                {benchReady && (
                  <span className={`rounded px-1.5 py-0.5 font-mono ${pctChipCls(bench!.excess_return)}`}>
                    超额 {pct(bench!.excess_return)}
                  </span>
                )}
              </div>

              {/* 净值 vs 基准双线图:loading/ready/empty/error 四态,不再永远"计算中" */}
              {benchState === 'ready' && bench?.curve && bench.curve.length >= 2 ? (
                <BenchChart curve={bench.curve} />
              ) : (
                <div className="flex h-[150px] flex-col items-center justify-center gap-2 border border-dashed border-border text-[12px] text-muted-foreground">
                  {benchState === 'loading' && <span>基准对比计算中…(需拉全部持仓 K 线,约 1 分钟)</span>}
                  {benchState === 'empty' && <span>{bench?.reason || '数据不足,暂无法计算基准对比'}</span>}
                  {benchState === 'error' && (
                    <>
                      <span>基准对比加载失败(超时或网络异常)</span>
                      <button
                        type="button"
                        onClick={loadBench}
                        className="rounded border border-border px-2.5 py-1 text-[12px] text-primary hover:bg-s2"
                      >
                        重试
                      </button>
                    </>
                  )}
                </div>
              )}

              <div className="flex justify-between">
                <span className="text-muted-foreground">持仓 {diag!.position_count} 只 · 最大单仓</span>
                <span className={`font-mono ${diag!.max_weight >= 0.4 ? 'text-amber-500' : ''}`}>
                  {(diag!.max_weight * 100).toFixed(0)}%
                </span>
              </div>

              {/* 市场分布:stacked 单条 */}
              {marketSegs.length > 0 && (
                <div>
                  <div className="flex h-2 overflow-hidden rounded-full bg-s2">
                    {marketSegs.map((seg, i) => (
                      <div
                        key={seg.market}
                        className={`h-full ${MARKET_BAR_CLS[seg.market] || 'bg-muted-foreground/50'}`}
                        style={{ width: `${seg.pct}%`, marginRight: i < marketSegs.length - 1 ? 2 : 0 }}
                      />
                    ))}
                  </div>
                  <div className="mt-1 text-[12px] text-muted-foreground">
                    {marketSegs.map((seg) => `${seg.market} ${seg.pct.toFixed(0)}%`).join(' · ')}
                  </div>
                </div>
              )}

              {/* 领涨/拖累:双向条 */}
              {attribution.length > 1 &&
                [
                  { label: '领涨', item: attribution[0] },
                  { label: '拖累', item: attribution[attribution.length - 1] },
                ].map(({ label, item }) => {
                  const w = Math.min(50, (Math.abs(item.contribution_pct) / attributionMaxAbs) * 50)
                  const positive = item.contribution_pct >= 0
                  return (
                    <div key={label} className="flex items-center gap-2">
                      <span className="w-8 shrink-0 text-[12px] text-muted-foreground">{label}</span>
                      <div className="relative h-1.5 flex-1 rounded-full bg-s2">
                        <div className="absolute inset-y-0 left-1/2 w-px bg-border" />
                        <div
                          className={`absolute inset-y-0 rounded-full ${positive ? 'bg-stock-up' : 'bg-stock-down'}`}
                          style={
                            positive
                              ? { left: '50%', width: `${w}%` }
                              : { right: '50%', width: `${w}%` }
                          }
                        />
                      </div>
                      <span className="w-28 shrink-0 truncate text-right text-[12px]" title={[item.name, pct(item.contribution_pct)].filter(Boolean).join(' ')}>
                        {item.name} <span className={`font-mono ${moveColor(item.contribution_pct)}`}>{pct(item.contribution_pct)}</span>
                      </span>
                    </div>
                  )
                })}

              {/* 成本缺失(2026-11-08): 后端把脏/缺失成本单列 unpriced_positions ——
                  这些持仓计入持仓数但**不计入**投入成本, 不说明就会让人把缺值看成 0。 */}
              {unpricedPositions > 0 ? (
                <div data-testid="portfolio-unpriced" className="text-[12px] text-amber-600 dark:text-amber-500">
                  成本待补全: {unpricedPositions} 只持仓缺成本价, 未计入投入成本(占比与盈亏会被低估)
                </div>
              ) : null}

              {diag!.alerts.length > 0 ? (
                <div className="space-y-1 pt-1">
                  {diag!.alerts.map((a, i) => (
                    <div key={i} className="flex items-start gap-1 text-[12px] text-amber-500">
                      <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
                      <span>{a}</span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="pt-1 text-[12px] text-muted-foreground">集中度/分布: 未触发告警阈值</div>
              )}

              {/* 风险项(overview.action_center.risk_items): 首页此前**完全没接线**, 后端算好的
                  个股风险在首页不可见。失败时明说失败 —— 没拿到 ≠ 没有风险。 */}
              <div data-testid="portfolio-risk-items" className="space-y-1">
                {overviewState === 'error' ? (
                  <div className="text-[12px] text-amber-600 dark:text-amber-500">风险项请求失败 · 不代表没有风险</div>
                ) : riskItems.length > 0 ? (
                  <>
                    <div className="text-[12px] text-muted-foreground">风险项 {riskItems.length}</div>
                    {riskItems.slice(0, 4).map((r) => {
                      const flags = (r.risk_flags || []).filter(Boolean).join(' · ')
                      return (
                        <div
                          key={`${r.stock_market}:${r.stock_symbol}:${r.id}`}
                          className="flex items-start gap-1 text-[12px] text-amber-500"
                        >
                          <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />
                          <span
                            className="min-w-0 flex-1 truncate"
                            title={[r.stock_name || r.stock_symbol, r.risk_level_label, flags].filter(Boolean).join(' · ')}
                          >
                            {r.stock_name || r.stock_symbol}
                            {r.risk_level_label ? ` · ${r.risk_level_label}` : ''}
                            {flags ? ` · ${flags}` : ''}
                          </span>
                        </div>
                      )
                    })}
                  </>
                ) : null}
              </div>
              <button
                type="button"
                onClick={runAiReview}
                disabled={aiReviewLoading}
                className="mt-1 w-full rounded border border-border py-1 text-[12px] text-primary hover:bg-s2 disabled:opacity-60"
              >
                {aiReviewLoading ? 'AI 体检中…' : 'AI 体检报告'}
              </button>
              {aiReview?.content && (
                <div className="prose prose-sm dark:prose-invert mt-1 max-w-none break-words text-[12px] [&_p]:my-1 [&_ul]:my-1">
                  <SafeMarkdown>{aiReview.content}</SafeMarkdown>
                </div>
              )}
            </div>
          )}
        </div>
        )}

        {/* 机会精选(右列,窄) */}
        {shown('picks') && (
        <div data-testid="picks-panel" style={{ order: orderIndex(layout, 'picks') }} className="analysis-section lg:col-span-5 xl:col-span-3">
          {/* 反AI模板 P2:机会非高频扫描区, 去掉图标 — 只给要紧事/体检保留扫描区的图标 */}
          <SectionHeader
            title="机会精选"
            action={
              <button
                type="button"
                className="text-[12px] text-muted-foreground hover:text-foreground"
                onClick={() => navigate('/opportunities')}
              >
                进入机会页
              </button>
            }
          />
          {/* 2026-11-08 audit: 机会是**某个交易日**的快照, 不标基准日就是在拿旧信号当今天用。
              日期缺失 / 多日期混排都如实写, 不挑一个冒充。 */}
          {opportunities.length > 0 ? (
            picksBaseline.kind === 'ok' ? (
              <div data-testid="picks-baseline" className="pb-1 text-[12px] text-muted-foreground">
                基准日 {picksBaseline.date}
              </div>
            ) : (
              <div data-testid="picks-baseline" className="pb-1 text-[12px] text-amber-600 dark:text-amber-500">
                {picksBaseline.kind === 'mixed'
                  ? `基准日不一致（${picksBaseline.dates.join(' / ')}）`
                  : '基准日缺失（后端未返回 snapshot_date）'}
              </div>
            )
          ) : null}
          {opportunities.length === 0 ? (
            overviewState === 'error' ? (
              <div data-testid="picks-request-failed" className="py-6 text-center text-[12px] text-amber-600 dark:text-amber-500">
                机会请求失败 · 不代表没有活跃机会
              </div>
            ) : (
              <div className="py-6 text-center text-[12px] text-muted-foreground">{loading ? '加载中…' : '暂无活跃机会信号'}</div>
            )
          ) : (
            <div className="divide-y divide-border/40">
              {opportunities.slice(0, 3).map((o) => {
                const planIssue = opportunityPlanIssue(o)
                return (
                  <div
                    key={`${o.stock_market}:${o.stock_symbol}`}
                    className="flex cursor-pointer items-center gap-2 py-2 hover:bg-s2"
                    onClick={() => openStock(o.stock_symbol, o.stock_market, o.stock_name || o.stock_symbol)}
                    onContextMenu={(e) =>
                      openStockContextMenu(e, {
                        symbol: o.stock_symbol,
                        name: o.stock_name || o.stock_symbol,
                        market: o.stock_market || 'CN',
                        hasPosition: false,
                      })
                    }
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-[14px] font-medium" title={o.stock_name || o.stock_symbol}>{o.stock_name || o.stock_symbol}</span>
                        {o.action_label && <span className="rounded bg-primary/10 px-1 text-[12px] text-primary">{o.action_label}</span>}
                        {planIssue && (
                          <span
                            className="shrink-0 rounded bg-amber-500/15 px-1 text-[12px] text-amber-500"
                            title={planIssue}
                          >
                            计划无效
                          </span>
                        )}
                      </div>
                      {(o.signal || o.reason) && <div className="truncate text-[12px] text-muted-foreground" title={o.signal || o.reason}>{o.signal || o.reason}</div>}
                    </div>
                    <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground" />
                  </div>
                )
              })}
            </div>
          )}
        </div>
        )}

{/* 盘前/盘后分析(入口扶正 2026-10-23, 替代「最新报告」): 今日分析速览, 底稿归档在 /reports。
    独立非阻塞取数(首屏 settle 后), 失败显式错误态, 过期数据显式标注基准日 —— 不静默、不伪造空态 */}
        {shown('reports') && (
        <div style={{ order: orderIndex(layout, 'reports') }} className="analysis-section lg:col-span-5 xl:col-span-3">
          <SectionHeader
            title="盘前 / 盘后分析"
            action={
              <>
                <button
                  type="button"
                  data-testid="dashboard-premarket-copilot"
                  onClick={() => navigate('/ai-copilot?agent=premarket_strategist')}
                  className="mr-2 text-[12px] text-muted-foreground transition-colors hover:text-primary"
                >
                  问参谋
                </button>
                <button
                  type="button"
                  data-testid="dashboard-premarket-all"
                  onClick={() => navigate('/reports')}
                  className="shrink-0 text-[12px] text-muted-foreground transition-colors hover:text-primary"
                >
                  全部 →
                </button>
              </>
            }
          />
          {premarketState === 'idle' || premarketState === 'loading' ? (
            <SkeletonRows rows={3} />
          ) : premarketState === 'error' ? (
            <div data-testid="premarket-card-error" className="py-4 text-center text-[12px] text-destructive">
              盘前分析加载失败
            </div>
          ) : premarket && !premarket.empty && hasPremarketContent(premarket) ? (
            <div className="divide-y divide-border/40">
              <div>
                <div className="flex items-center gap-2">
                  <span className="min-w-0 truncate text-[14px] font-medium" title={premarket.title || '今日盘前分析'}>
                    {premarket.title || '今日盘前分析'}
                  </span>
                  {premarket.is_stale && (
                    <span
                      data-testid="premarket-stale-badge"
                      className="shrink-0 rounded bg-accent px-1.5 text-[12px] tabular-nums text-muted-foreground"
                    >
                      基准日 {premarket.date}（非今日）
                    </span>
                  )}
                  {/* 2026-11-08: 有内容却没日期 = 不知道这份预案是哪天的 —— 明写"缺失", 不默认今天 */}
                  {!premarket.date && (
                    <span
                      data-testid="premarket-date-missing"
                      className="shrink-0 rounded bg-amber-500/10 px-1.5 text-[12px] text-amber-600 dark:text-amber-500"
                    >
                      基准日缺失（不确定是否为今日）
                    </span>
                  )}
                </div>
                {premarket.structured?.gate?.score || premarket.structured?.gate?.position_cap ? (
                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                    {premarket.structured?.gate?.score ? (
                      <span className="rounded bg-primary/10 px-1.5 py-0.5 text-[12px] text-primary">
                        环境门禁 {premarket.structured.gate.score}
                      </span>
                    ) : null}
                    {premarket.structured?.gate?.position_cap ? (
                      <span className="rounded bg-accent px-1.5 py-0.5 text-[12px] tabular-nums text-muted-foreground">
                        仓位上限 {premarket.structured.gate.position_cap}
                      </span>
                    ) : null}
                  </div>
                ) : null}
                {premarket.structured?.mainlines && premarket.structured.mainlines.length > 0 ? (
                  <div className="mt-1.5 flex flex-wrap gap-1.5">
                    {premarket.structured.mainlines.slice(0, 4).map((ml, i) => (
                      <span key={ml.name || `mainline-${i}`} className="rounded bg-accent px-1.5 py-0.5 text-[12px] text-muted-foreground">
                        {ml.name}
                        {ml.strength ? <span className="tabular-nums"> · {ml.strength}</span> : null}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>
              {premarketPlans.valid.length > 0 || premarketPlans.invalid > 0 ? (
                <div>
                  {premarketPlans.valid.slice(0, 3).map((p, i) => (
                    <div key={p.symbol || `plan-${i}`} className="flex items-center gap-2 py-1.5">
                      <span className="shrink-0 font-mono text-[12px] tabular-nums text-muted-foreground">{p.symbol}</span>
                      <span className="min-w-0 flex-1 truncate text-[12px]" title={p.name || p.symbol}>
                        {p.name || p.symbol}
                      </span>
                      <span className="shrink-0 text-[12px] text-primary">{PLAN_ACTION_LABEL[p.action || ''] || p.action || '动作未提供'}</span>
                      {(!p.symbol && !p.name || !p.action) && <span className="text-[12px] text-amber-600 dark:text-amber-500">预案信息不完整</span>}
                      {p.trigger || p.stop ? (
                        <span className="shrink-0 text-[12px] tabular-nums text-muted-foreground">
                          {p.trigger ? `触发 ${p.trigger}` : ''}
                          {p.trigger && p.stop ? ' / ' : ''}
                          {p.stop ? `止损 ${p.stop}` : ''}
                        </span>
                      ) : null}
                    </div>
                  ))}
                  {premarketPlans.invalid > 0 ? (
                    <div data-testid="premarket-plan-invalid" className="pt-1 text-[12px] text-amber-600 dark:text-amber-500">
                      {premarketPlans.invalid} 条预案缺标的或动作, 无法执行 → 已略过
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>
          ) : (
            <div className="py-4 text-center">
              <div className="text-[12px] text-muted-foreground">今日盘前分析尚未生成</div>
              <button
                type="button"
                data-testid="premarket-run-now"
                disabled={premarketRunning}
                onClick={() => void runPremarketNow()}
                className="mt-2 rounded border border-border px-3 py-1 text-[12px] text-primary transition-colors hover:bg-accent disabled:cursor-not-allowed disabled:opacity-60"
              >
                {premarketRunning ? '生成中…' : '▶ 立即分析'}
              </button>
            </div>
          )}
        </div>
        )}

                {/* 简报已移除(v0.4.7): 与报告中心重复, 入口保留在最新报告卡 */}

{/* 机会发现(次级,右;1280px 以下整行) */}
        {shown('discover') && (
        <div style={{ order: orderIndex(layout, 'discover') }} className="lg:col-span-12 xl:col-span-6">
          <DiscoveryPanelMemo monitorStocks={scan} onOpenStock={openStock} />
        </div>
        )}
      </div>



      {/* A1: 看板定制对话框(显隐 + 分区排序 + 重置) */}
      <DashboardCustomizer
        open={customizerOpen}
        onOpenChange={setCustomizerOpen}
        layout={layout}
        onToggle={toggleModuleById}
        onMove={moveModuleById}
        onReset={resetModules}
      />

      {/* 分享卡:模拟盘成绩单(vs 基准) */}
      {shareBench && bench && (
        <BenchmarkShareCard open={shareBench} onClose={() => setShareBench(false)} bench={bench} />
      )}

      {/* 分享卡:组合体检(脱敏,无金额) */}
      {shareDiag && diag && (
        <DiagnosticsShareCard
          open={shareDiag}
          onClose={() => setShareDiag(false)}
          diag={diag}
          excessReturn={benchReady ? bench!.excess_return : null}
          benchmarkLabel={bench?.benchmark_label}
        />
      )}

      {/* 分享卡:今日盯盘 digest */}
      <DigestShareCard
        open={shareDigest}
        onClose={() => setShareDigest(false)}
        date={today}
        items={feed.map((it) => ({
          type: it.type,
          name: it.name,
          symbol: it.symbol,
          why: it.why,
          change_pct: it.change_pct ?? null,
        }))}
      />

      {/* PC 右键菜单 */}
      <StockContextMenu
        menu={stockCtxMenu}
        onClose={() => setStockCtxMenu(null)}
        onAddWatchlist={addToWatchlistFromMenu}
        onViewDetail={viewDetailFromMenu}
        onPaperTrade={paperTradeFromMenu}
      />

      <Onboarding open={showOnboarding} onComplete={handleOnboardingComplete} hasStocks={hasWatchlist} />
    </div>
  )
}


/** v0.4.7: 市场温度卡 — 拉 /market/phase 喂 SentimentGauge(30s 轮询)
 *
 *  2026-09-14 首页走查 ③④: 原实现 catch 静默 + phaseData 恒 null → 永久显示
 *  "阶段数据同步中…"(本地编造的原因, 后端并未在同步), 右列始终是 140px 假占位,
 *  同排 3 列网格的行高由市场主线 Top-N 决定 → 卡下方留下大块死白。
 *  现按三态渲染且各态都占满一个仪表盘高度(154px), 行高不再被塌陷的占位拖垮:
 *   - loading      = 真正在拉取(仅首次, 30s 轮询不闪)
 *   - ready        = 仪表盘(轮询失败时保留旧值 + 显式标注"本次刷新失败")
 *   - unavailable  = 后端 available:false, note 原文透传(如"尚未同步阶段数据…")
 *   - error        = 拉取失败, 显式失败文案 + 重试
 */
type PhaseGaugeData = { phase: string; label: string; max_height: number | null; promo_rate: number | null; seal_rate: number | null }
type PhaseGaugeResp = { available: boolean; current: PhaseGaugeData | null; note?: string | null }
type PhaseGaugeState =
  | { kind: 'loading' }
  | { kind: 'ready'; data: PhaseGaugeData; refreshError: string }
  | { kind: 'unavailable'; note: string }
  | { kind: 'error'; message: string }
/** 仪表盘与各态占位共用高度: 空/失败态也占满一格, 不留死白也不跳版 */
const GAUGE_BOX_CLS = 'flex h-[154px] items-center justify-center px-3 text-center text-[12px] text-muted-foreground'

/** 市场温度卡 —— 自带 /market/phase 取数 + canvas。
 *
 *  perf(2026-10-02): memo 化。它无 props, 但此前每次父组件(首页)状态变更都会跟着重渲染 ——
 *  首页 30s 轮询、数据源错误横幅、看板定制、分享弹窗等无关状态的任何一次变更, 都会把这块
 *  画布区块连同 154px 占位重画一遍。memo 后仅自身 30s 定时器/重试驱动刷新。
 *
 *  导出供单测覆盖三态(失败不得渲染成"无数据"/不得常驻"同步中") */
function PhaseGaugeCardInner() {
  const [state, setState] = useState<PhaseGaugeState>({ kind: 'loading' })
  const aliveRef = useRef(true)

  const load = useCallback(async () => {
    try {
      const res = await fetchAPI<PhaseGaugeResp>('/market/phase', { timeoutMs: 30000 })
      if (!aliveRef.current) return
      if (res?.available && res.current) {
        setState({ kind: 'ready', data: res.current, refreshError: '' })
      } else {
        // 后端自己的说明原文, 不在前端编造"同步中"之类原因
        setState({ kind: 'unavailable', note: res?.note || '阶段数据源暂无数据' })
      }
    } catch (e) {
      if (!aliveRef.current) return
      const msg = e instanceof Error ? e.message : '加载失败'
      // 已拿到过数据 → 保留旧值并显式标注本次刷新失败; 从未拿到 → 显式失败态(不伪装成无数据)
      setState((prev) => (prev.kind === 'ready' ? { ...prev, refreshError: msg } : { kind: 'error', message: msg }))
    }
  }, [])

  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
    }
  }, [])
  // 30s 轮询: 隐藏页签停表, 回前台补一次(keep-alive 成本闸门, 2026-10-15)。
  usePausedInterval(() => void load(), 30000, { deps: [load] })

  return (
    <div className="min-w-0">
      <div className="mb-1 flex items-baseline gap-2">
        <h2 className="text-[14px] font-semibold">市场温度</h2>
        <span className="text-[12px] text-muted-foreground">高度×15 + 晋级率×40 + 封板率×45（缺项不计算）</span>
      </div>
      {state.kind === 'ready' ? (
        <>
          {state.refreshError && (
            <div className="mb-1 text-[12px] text-amber-600 dark:text-amber-500">
              本次刷新失败: {state.refreshError} — 仍展示上次成功数据
            </div>
          )}
          <SentimentGauge
            phase={state.data.phase}
            metrics={{ max_height: state.data.max_height, promo_rate: state.data.promo_rate, seal_rate: state.data.seal_rate }}
          />
        </>
      ) : state.kind === 'loading' ? (
        <div className={GAUGE_BOX_CLS}>阶段数据加载中…</div>
      ) : state.kind === 'error' ? (
        <div className={`${GAUGE_BOX_CLS} flex-col gap-2`}>
          <span>市场温度加载失败: {state.message}</span>
          <button
            type="button"
            onClick={() => void load()}
            className="rounded border border-border px-2.5 py-1 text-[12px] text-primary hover:bg-s2"
          >
            重试
          </button>
        </div>
      ) : (
        <div className={GAUGE_BOX_CLS}>市场温度暂不可用: {state.note}</div>
      )}
    </div>
  )
}

export const PhaseGaugeCard = memo(PhaseGaugeCardInner)
