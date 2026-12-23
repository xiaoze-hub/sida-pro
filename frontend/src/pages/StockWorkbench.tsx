import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { dashboardApi, fetchAPI } from '@sida/api'
import { usePausedInterval, useTabActive } from '@sida/base-ui'
import KlineChart, { type ChanChartSnapshot, type KlineInterval, type KlineRangeStats } from '@sida/biz-ui/components/KlineChart'

type ChartSnapshotKind = ChanChartSnapshot
import HeaderBand from '@sida/biz-ui/components/workbench/HeaderBand'
import { QuoteSymbolPicker } from '@/components/QuoteSymbolPicker'
import { loadQuoteUniverse, preferredQuote, quotePath, rememberQuote } from '@/lib/quote-universe'
import { CopilotCapsule } from '@/components/copilot/CopilotCapsule'
import { MarketFactReadinessStrip } from '@/components/MarketFactReadinessBar'
import { useCopilotBrief } from '@/hooks/useCopilotBrief'
import { DisciplineCoolDownBanner } from '@/components/DisciplineCoolDownBanner'
import { DefenseLineBanner } from '@/components/DefenseLineBanner'
import Fund4Strip, { type Fund4Day } from '@sida/biz-ui/components/Fund4Strip'
import QuickRail from '@sida/biz-ui/components/workbench/QuickRail'
import BoardBody from '@sida/biz-ui/components/workbench/BoardBody'
import IndexBody from '@/pages/workbench/IndexBody'
import PageTabs from '@/components/PageTabs'
import RangeStatsCard from '@/components/RangeStatsCard'
import { intervalToPeriod, periodToInterval } from '@/lib/kline-period'
import { DAY_BUCKETS } from '@sida/biz-ui/lib/fund-bar'
import { currentAccountId } from '@/lib/copilot/annotationLedger'
import { requestAnnotations, revokeAnnotation } from '@/lib/copilot/annotationLink'
import type { AnnotationTarget as AnnotationTargetType } from '@/lib/copilot/serverAnnotations'
import { useWorkbenchAnnotations } from '@/hooks/useWorkbenchAnnotations'
import { AnnotationLinkBar } from '@/components/copilot/AnnotationLinkBar'
import { ChartDecision } from '@/components/ChartDecision'
import {
  buildChartContext,
  publishChartContext,
  publishChanSnapshot,
  unpublishChanSnapshot,
  unpublishChartContext,
  type ChartContext,
} from '@/lib/copilot/chart-context'
import { reportViewOnce } from '@/lib/copilot/viewstate'
import { safePrice } from '@/lib/format'
import { useBackTarget, type NavBackState } from '@/lib/nav-back'
// P4a 商业漏斗: K 线真出数才算首次有效, 并上报行情时滞样本(只发数字)。
import { trackEvent, trackFirstEffective } from '@/lib/telemetry'
// v2.1 §12: 事件图标的数据源健康裁决(不可用 → K线上灰显, 悬停标"数据源不可用")
import { useSourceHealth } from '@/hooks/useSourceHealth'
import { useStockNames } from '@/hooks/useStockNames'
import { stripInternalPrefix } from '@/lib/symbol'
import L2Tab from '@/pages/workbench/tabs/L2Tab'
import SuggestTab from '@/pages/workbench/tabs/SuggestTab'
import FundamentalTab from '@/pages/workbench/tabs/FundamentalTab'
import NewsTab from '@/pages/workbench/tabs/NewsTab'
import ResearchTab from '@/pages/workbench/tabs/ResearchTab'
import ForecastTab from '@/pages/workbench/tabs/ForecastTab'
import {
  normalizeType,
  parseTab,
  WORKBENCH_TABS,
  type WorkbenchTab,
  type WorkbenchType,
} from '@/lib/workbench-tabs'

/**
 * 个股/指数/板块 **三类型唯一详情页**(工作台 v2 三合一, spec §1.2 三带结构)。
 *
 * 三带(自上而下):
 *  带1 `HeaderBand`           —— 名称/现价/涨跌 + 类型三按钮 + 快照行 + 个股建议条(吸顶, 三类型共享);
 *  带2 主图 `KlineChart`(flex-1) + 右栏 `QuickRail`(320px) —— 个股专属(spec §1.3: 指数/板块无右栏);
 *  带3 `TabBar`(`WORKBENCH_TABS` 6 键, ?tab= 深链) + `TabPanel`(选中标签正文, 整宽单层)。
 *
 * 类型切换选择有效标的：指数进入默认指数，个股读取当前账号持仓/关注，板块进入热力图选择。
 * 不把原股票代码直接改 type 冒充指数/板块；切换指数或个股保留页内 tab。
 * 指数/板块在本路由内渲染 `IndexBoardHost`, **不渲染**右栏与 6 标签。
 *
 * **Ruling B**(保证本任务单独可编译/可走查, 后续任务逐一替换):
 *  - `IndexBoardHost` —— Task 7 已换成真实 `IndexBody`/`BoardBody`(正文从 `IndexDetail`/`BoardDetail` 原样搬移);
 *  - `TabPanel`       —— Task 17 已换成 6 个真实标签组件(见下「标签惰性」)。
 *  `TabBar` 是本任务的**正式**产物(6 键 + `?tab=` 深链), 非占位。
 *
 * **标签惰性(Task 17, spec §4.3)**: `TabPanel` 按 `?tab=` **只渲染当前激活的那一个**标签 ——
 * 每个标签内部自带 `InsightProvider`(各自的 `keys`), 挂载才实例化取数 hook ⇒ 切标签 = 惰性取数,
 * 进工作台**不**触发下部接口风暴。六个标签**不得**同时挂载(否则首屏打满全部标签的端点)。
 *
 * **持仓上下文 `hasPosition` + 成本线(P1-2)**: 见 `usePositionContext` —— 页面挂载时取
 * `GET /portfolio/summary`, 按 `market:symbol` 判定当前标的是否在真实持仓里, **并取回其成本价**;
 * `has` 三态(`undefined`=未知/在途/失败, 未知时**不猜** `false`):
 *  ① 带1 建议条评分按非持仓口径 + 显式「持仓态未知」小标注(`HeaderBand positionUnknown`);
 *  ② 基本面标签的**加仓计算器**: 未知时不渲染(与未持仓同处置), 但在标签口径行显式标注未知。
 *  ③ 带2 主图: 有成本价 → 在 K 线上画**持仓成本线**(水平线 + 成本轴标签), 替代原占位卡;
 *     无持仓/取不到成本价 → 不传 `costLines`(一条不画, 不报错)。
 * 未持仓/未知都只是**不渲染**该块, **不产生假数据**。
 *
 * 真数据: 本页只取一件自己消费的数据 —— 持仓汇总(`/portfolio/summary`, 上条); 其余取数全在
 * `HeaderBand`/`QuickRail`/`KlineChart`/`IndexBody`/`BoardBody`/六个标签组件内。
 *
 * **页面级刷新**(Task 7 复审 Finding 1, 控制器裁定): 带1 `HeaderBand` 的刷新按钮除刷自身行情外,
 * 还回调 `onRefresh` → 本页 `refreshKey + 1`。`refreshKey` 的两种用法(遗留⑦ 起分开):
 *  - **个股分支**: 仍作正文子树的 `key` —— `KlineChart`/`QuickRail`/激活标签都是"挂载即取数"且
 *    没有 token 入参, 重挂载是它们唯一的整棵重取数手段;
 *  - **指数/板块分支**: 作 `IndexBody`/`BoardBody` 的 **`refreshToken` prop**(不再是 `key`)——
 *    token 变化只让正文**重跑取数 effect**, 组件不卸载 ⇒ 不重放 `sida-page-enter` 入场动画,
 *    也不丢正文自己的内部 UI 状态。
 * 页面外壳与带1 **不挂 key**(吸顶带不因刷新丢焦点/滚动位置, 也不重发它自己的请求)。
 */

/** 工作台当前只服务 A 股口径(CN); 非 CN 标的的 market 由后续路由/参数再议。 */


/**
 * B1 首屏冷启动(2026-10-05): 页面局部 `memo` 包一层 K 线主图。
 *
 * 主图只吃稳定的 `symbol`/`market`/`costLines` 与 `useCallback` 回调(见下方 `costLines`/`setQuery`),
 * 页面其余**无关状态**变更(右栏折叠 `railOpen`、区间统计卡收起 `statsDismissed`、`?tab=` 切换)
 * 不再牵连 K 线主图整棵重渲染 —— 否则它内部依赖 `props.costLines` 等身份的 marker/价格线重绘
 * effect 会反复重跑(每次重画整图标注)。
 *
 * 只在**本页**包(`KlineChart` 是共享件, 它自身读 CSS 变量的渲染语义不动); 右栏 `QuickRail` 的
 * `memo` 收在其自己模块内(本页是唯一调用方), 故 <QuickRail> 的 JSX 形态保持不变。
 */
const MemoKlineChart = memo(KlineChart)

/**
 * 持仓态轮询间隔: 盘中买卖会变, 否则建议条评分/加仓计算器要等整页刷新才更新。
 * 2026-10-18: 60s → 90s —— 持仓变动以"分钟"计, 90s 足够; 配合失败指数退避,
 * 不再出现「刷新一次页面就打满 /portfolio/summary 配额」的 429 噪音。
 */
const POSITION_POLL_MS = 90_000
/** 持仓态失败退避上限(5 分钟): 限流/断网恢复后最多等 5 分钟必重试一次。 */
const POSITION_BACKOFF_MAX_MS = 300_000

/**
 * 持仓上下文(自源 `GET /portfolio/summary`; T19 接真源, P1-2 起再带**成本价**)。
 *
 * 返回两件, 同一次取数产出:
 *  - `has`   三态:`undefined`=**未知**(取数在途/失败/未启用); `true`/`false`=已从真实持仓判定。
 *            调用方**不得**把 `undefined` 当 `false`(那等于断言"未持仓", 对持仓用户是假陈述)。
 *  - `cost`  该标的持仓成本价(元); **无持仓 / 成本价缺失 / 非有限数 / ≤0 → `null`**(禁猜、禁代填 0)。
 *            供 K 线画持仓成本线用 —— `null` 即**不画**, 也**不报错**。
 *
 * 真源: `dashboardApi.portfolioSummary({ include_quotes: false })`(`GET /portfolio/summary`)——
 * 与 `DiscoveryPanel` 判定 `holdingSet` 用的是**同一个接口同一口径**(`accounts[].positions[]` 的
 * `market:symbol`)。不编造: 取数失败即保持 `undefined`/`null`, 由调用方展示「持仓态未知」而不是猜 `false`。
 *
 * **`enabled` 闸门(Finding 3)**: 只有**个股视图**(`type === 'stock'`)才需要持仓态 —— 指数/板块
 * 分支既不渲染右栏/标签/成本线, 也不消费本 hook(见 `StockWorkbench` 的 `type !== 'stock'` 早分支)。
 * 若不闸门, `?type=index`/`?type=board` 会白发一次 `GET /portfolio/summary` 且结果**永不被读**。
 * `enabled=false` 时本 hook **不发请求**且恒为未知/无成本, 与"未启用"同态。个股视图的三态
 * 语义(在册 true / 不在册 false / 在途失败 undefined)**逐字节不变**。
 */
interface PositionContext {
  has: boolean | undefined
  cost: number | null
}

function usePositionContext(symbol: string, market: string, enabled: boolean): PositionContext {
  const [ctx, setCtx] = useState<PositionContext>({ has: undefined, cost: null })
  // 迟到响应守卫(原 effect 内闭包 `alive` → ref); 请求序号另防"上一只票的响应落到新标的上"。
  const aliveRef = useRef(true)
  const seqRef = useRef(0)
  /** 连续失败次数 → 指数退避; 成功一次即清零。 */
  const failStreakRef = useRef(0)
  /** 退避窗口截止时刻: 轮询 tick 到点也先看它, 窗口内不发请求(429/断网不刷屏)。 */
  const blockedUntilRef = useRef(0)
  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
    }
  }, [])
  // 换标的/关闸门先回到"未知/无成本", 避免把上一只票(或已离开的个股视图)的成本线画到当前标的上。
  useEffect(() => {
    seqRef.current += 1 // 作废在途响应(换标的/关闸门)
    failStreakRef.current = 0
    blockedUntilRef.current = 0
    setCtx({ has: undefined, cost: null })
  }, [symbol, market, enabled])

  const load = useCallback(async () => {
    // `enabled=false`(指数/板块)⇒ **不发** /portfolio/summary, 恒为未知(结果本就无人消费)。
    if (!enabled || !symbol) return
    // 退避窗口内静默跳过: 429/超时连续失败时不再每一拍都撞上游。
    if (Date.now() < blockedUntilRef.current) return
    const want = `${market}:${symbol}`
    const seq = ++seqRef.current
    try {
      const r = await dashboardApi.portfolioSummary({ include_quotes: false })
      if (!aliveRef.current || seq !== seqRef.current) return
      const hit = (r?.accounts || [])
        .flatMap((acc) => acc.positions || [])
        .find((p) => `${p.market}:${p.symbol}` === want)
      // 成本价仅在**有限正数**时采用; 缺失(接口未给/NaN/Infinity/0)一律 null —— 不代填 0, 不画错线。
      const cost =
        hit && typeof hit.cost_price === 'number' && Number.isFinite(hit.cost_price) && hit.cost_price > 0
          ? hit.cost_price
          : null
      setCtx({ has: !!hit, cost })
      failStreakRef.current = 0
      blockedUntilRef.current = 0
    } catch (e) {
      /**
       * 失败**保留上次值**(stale-on-error); 首次即失败则仍为 `undefined`/`null`。
       * 429 按后端 `Retry-After` 起退避, 其它可重试错误(超时/网络/5xx)按 2^n 翻倍;
       * 4xx 业务错误(权限/参数)不退避 —— 重试同一请求不会有不同结果。
       */
      const { status, retryAfterMs } = e as { status?: number; retryAfterMs?: number }
      const retryable = status === 429 || status === 0 || status === undefined || status >= 500
      if (!retryable) return
      failStreakRef.current += 1
      const base = Math.min(
        POSITION_POLL_MS * 2 ** (failStreakRef.current - 1),
        POSITION_BACKOFF_MAX_MS,
      )
      const jitter = base * 0.2 * (Math.random() * 2 - 1)
      const wait = Math.max(base + jitter, retryAfterMs ?? 0)
      blockedUntilRef.current = Date.now() + Math.min(wait, POSITION_BACKOFF_MAX_MS)
    }
  }, [symbol, market, enabled])

  // 盘中持仓会变(买入/卖出) ⇒ 轮询刷新, 否则评分/加仓计算器/成本线要等整页刷新才更新。
  // 页签 keep-alive(2026-10-15): 隐藏页签停表, 回前台补一次(usePausedInterval);
  // 指数/板块(enabled=false / 无 symbol)⇒ delayMs<=0 停用。
  usePausedInterval(() => void load(), enabled && symbol ? POSITION_POLL_MS : 0, {
    deps: [symbol, market, enabled],
  })
  return ctx
}

/**
 * 指数/板块正文宿主(Task 7 换成真实正文)。
 * `type === 'index'` 走指数正文(`IndexBody`, 取数/渲染来自 `IndexDetailPage`);
 * `type === 'board'` 走板块正文(`BoardBody`, 来自 `BoardDetailPage`; 同路由内切, spec §1.3)。
 * 两组件均按 spec §1.3 去掉了旧页骨架(返回/标题/刷新 —— 头部并入带1 `HeaderBand`; 旧页各自的
 * 「刷新」按钮改由带1 的 `onRefresh` 统一广播, 见头注「页面级刷新」, 正文仍能手动更新)。
 *
 * **`refreshToken`(v0.6.0 遗留⑦)**: 页面把 `refreshKey` 作为 **prop** 传进正文, 而不再挂
 * `key={refreshKey}` —— 换 key 会卸载并重建整棵子树, 于是每次点刷新都重放正文根节点的
 * `sida-page-enter` 入场动画(视觉"闪一下"), 还会丢掉正文自己的内部 UI 状态(如已展开的块)。
 * 正文把 token 放进取数 effect 的依赖 ⇒ token 变化**只重跑取数**, 组件实例与 DOM 节点都不动。
 */
function IndexBoardHost({
  type,
  symbol,
  refreshToken,
  initialInterval,
  onIntervalChange,
  openStock,
}: {
  type: WorkbenchType
  symbol: string
  refreshToken?: number
  initialInterval?: KlineInterval
  onIntervalChange?: (interval: KlineInterval) => void
  openStock?: (symbol: string) => void
}) {
  return type === 'index' ? (
    <IndexBody
      symbol={symbol}
      refreshToken={refreshToken}
      initialInterval={initialInterval}
      onIntervalChange={onIntervalChange}
    />
  ) : (
    <BoardBody code={symbol} refreshToken={refreshToken} openStock={openStock} />
  )
}

/**
 * 带3 标签栏: `WORKBENCH_TABS` 六键(设计稿 §4.3), 复用通用件 `PageTabs`(既有视觉语言,
 * 不引新样式), 点击写 `?tab=` 深链。本组件是本任务的正式产物, Task 17 不动它。
 */
function TabBar({ value, onChange }: { value: WorkbenchTab; onChange: (t: WorkbenchTab) => void }) {
  return (
    <PageTabs
      tabs={WORKBENCH_TABS.map((t) => ({ key: t.id, label: t.label }))}
      value={value}
      // 点击回传的是普通 string → 用 Task 1 的 parseTab 收敛回联合类型(非法值落 'l2')
      onChange={(key) => onChange(parseTab(key))}
      className="m-0"
    />
  )
}

/**
 * 带3 正文: 按 `?tab=` **只渲染当前激活的那一个**真实标签(Task 17)。
 *
 * 为什么是 `switch`(而不是六个都渲染 + CSS 隐藏): 每个标签自带 `InsightProvider`(各自 `keys`),
 * 取数 hook 在**挂载**时实例化 ⇒ 只渲染激活项才等价于"切标签才惰性取数"(spec §4.3)。
 * 六个同时挂载会在进工作台首屏把六组端点一次打满 —— 本任务的核心约束。
 * `switch` 覆盖联合类型全部六值后 TS 收敛为 `never`(下面 `neverTab` 的穷尽性守卫),
 * 将来 `WorkbenchTab` 加键时 `tsc -b` 会在此处报错, 逼人补分支(不静默漏渲染)。
 *
 * 市场随所选标的保留；CN 专属指标由子组件门控，持仓上下文按市场与代码匹配。
 * `ResearchTab` 另收可选 `stockName`, 本页无名称来源(带1 自己取)故不传 —— 其兜底链会回退到
 * symbol 匹配, 不编造名称。`ForecastTab` 不消费 `symbol`/`market`(签名同形, 只为统一接线)。
 */
function TabPanel({
  tab,
  symbol,
  hasPosition,
  market: MARKET,
}: {
  market: string
  tab: WorkbenchTab
  symbol: string
  hasPosition: boolean | undefined
}) {
  switch (tab) {
    case 'l2':
      return <L2Tab symbol={symbol} market={MARKET} hasPosition={hasPosition} />
    case 'suggest':
      return <SuggestTab symbol={symbol} market={MARKET} hasPosition={hasPosition} />
    case 'fundamental':
      return <FundamentalTab symbol={symbol} market={MARKET} hasPosition={hasPosition} />
    case 'news':
      return <NewsTab symbol={symbol} market={MARKET} hasPosition={hasPosition} />
    case 'research':
      return <ResearchTab symbol={symbol} market={MARKET} hasPosition={hasPosition} />
    case 'forecast':
      return <ForecastTab symbol={symbol} market={MARKET} />
  }
  const neverTab: never = tab
  return <div className="mt-3 text-[12px] text-muted-foreground">未知标签: {neverTab}</div>
}

export default function StockWorkbench() {
  const { symbol: rawSymbol = '' } = useParams()
  // P0(2026-10-18 审计 F19): 路由里可能带内部前缀(竞价表点进来是 /stocks/USHT603922),
  // 不剥掉则整页显示与所有 API 调用都用这个脏代码(页面右上是 `USZA002361`)。
  const symbol = stripInternalPrefix(rawSymbol)
  const [sp, setSp] = useSearchParams()
  const type = normalizeType(sp.get('type'))
  const route = useLocation()
  const archiveAt = Date.parse(sp.get('archiveAt') ?? '')
  const archiveReturn = (route.state as NavBackState | null)?.navBack?.path.startsWith('/heatmap?view=archive&')
    ? route.state as NavBackState : undefined
  const MARKET = ['CN', 'HK', 'US'].includes(sp.get('market') ?? '') ? sp.get('market')! : 'CN'
  const navigate = useNavigate()
  const active = useTabActive()
  useEffect(() => { if (active && type === 'stock' && symbol) rememberQuote({ symbol, market: MARKET }) }, [active, type, symbol, MARKET])
  const tab = parseTab(sp.get('tab'))
  /**
   * 页面级刷新计数器(Finding 1; 用法自遗留⑦ 起**分成两种**, 详见文件头注「页面级刷新」):
   *  - **个股分支**: 仍作正文子树的 `key` → 自增即重挂载, 主图/右栏/激活标签在挂载副作用里重新取数;
   *  - **指数/板块分支**: 作 `IndexBody`/`BoardBody` 的 **`refreshToken` prop**(不再是 `key`)
   *    → 只重跑正文的取数 effect, 组件不卸载(不重放入场动画、不丢正文内部状态)。
   */
  const [refreshKey, setRefreshKey] = useState(0)
  /**
   * 四档资金结构（2026-10-24 新增；数据源 `exday_daily`，口径 `tdx_exday4`）。
   * 只个股取、只在 `refreshKey` 变化时重取 —— 四档是**日频**数据，盘中不会变，
   * 不该跟着行情推送高频刷新。`fund4 === null` 表示在途（组件据此显示加载态，
   * 而不是先画一个「无数据」再翻转，避免误读成真的没有）。
   */
  const [fund4, setFund4] = useState<{ days: Fund4Day[]; hint?: string } | null>(null)
  useEffect(() => {
    if (type !== 'stock' || MARKET !== 'CN' || !symbol) {
      setFund4(null)
      return
    }
    let cancelled = false
    setFund4(null)
    fetchAPI<{ items?: Fund4Day[]; hint?: string }>(
      `/market-data/fund-structure/${encodeURIComponent(symbol)}?days=20`,
    )
      .then((r) => {
        if (cancelled) return
        setFund4({ days: Array.isArray(r?.items) ? r.items : [], hint: r?.hint })
      })
      .catch(() => {
        if (!cancelled) setFund4({ days: [], hint: '四档资金结构取数失败（后端异常），非「无数据」' })
      })
    return () => {
      cancelled = true
    }
  }, [type, symbol, MARKET, refreshKey])
  /**
   * 持仓上下文(T19 真源; P1-2 起兼带成本价): `has===undefined` = 未知(在途/失败), 见 `usePositionContext`。
   * 未持仓只是**不渲染**持仓专属块, **不编造**数据; 未知时由带1/标签处显式标注(不猜 `false`)。
   * **闸门(Finding 3)**: 只有个股视图才取 —— 指数/板块(`type !== 'stock'`)不消费, 不该白发一次
   * `GET /portfolio/summary`(见 `usePositionContext` 的 `enabled`)。
   */
  const position = usePositionContext(symbol, MARKET, type === 'stock')
  const hasPosition = position.has
  /**
   * 标的名兜底(2026-10-21, 用户反馈「只给代码看不出是哪只票」): 带1 顶行原本是 `quote?.name || symbol`,
   * 行情快照在途/取不到 name 时就退化成裸代码。这里批量补一次名字传给 `HeaderBand.nameHint`。
   * **只对个股取**: 指数/板块代码(000001/880xxx)与个股同号, 拿个股名字贴上去就是错名称。
   */
  const stockNames = useStockNames(type === 'stock' && MARKET === 'CN' ? [symbol] : [])
  const nameHint = stockNames[symbol]
  /**
   * 持仓成本线(P1-2): 有成本价才画到 K 线上(水平线, 跟随该股成本价)。**无持仓 / 取不到成本价 ⇒ 不传**
   * (`undefined`), `KlineChart` 据此**一条不画**, 也**不报错** —— 禁猜、禁默认值(铁律: 数据缺失不编造)。
   * title 只作轴标签用 `safePrice` 格式化(避免裸 toFixed 撞 R6 门禁)。
   */
  // 派生数据 memo(B1 首屏冷启动 2026-10-05): 只在**成本价真正变化**时换引用。持仓 60s 轮询
  // 每拍都会 set 一个新的 `position` 对象, 但 cost 不变时本数组引用不变 ⇒ `MemoKlineChart`
  // 不因无关重渲染重跑主图重绘 effect(costLines 在它的依赖里)。
  const costLines = useMemo(
    () =>
      position.cost != null
        ? [{ price: position.cost, title: `成本 ${safePrice(position.cost)}` }]
        : undefined,
    [position.cost],
  )

  /** 返回入口(2026-09-20 用户报"从持仓进行情页没有返回按钮"): 必须在任何 early return **之前**
   *  调用(hooks 顺序固定) —— 所以放在这里, 不放渲染前。 */
  const back = useBackTarget()

  /**
   * 设计稿 v2.1 §10.2①: K 线周期落在 URL(`?period=d1`), 刷新/分享不丢。
   * 解析不出(缺失/非法/`intra` 分时) → `undefined` → 图表用自身默认周期(不假装支持)。
   */
  const periodFromUrl = periodToInterval(sp.get('period'))
  // 图表会将不可用的分钟 K 降级为日 K；下游标注/参谋必须看到同一周期。
  const displayedPeriod = periodFromUrl && !DAY_BUCKETS.includes(periodFromUrl) ? '1d' : periodFromUrl

  /**
   * 参谋结论价位线叠加（2026-10-28 P2 四收口）。
   *
   * **唯一通道**：`lib/copilot/annotationLink` 按精确目标（账号+个股+代码+市场+周期）
   * 读 `GET /copilot/annotations`，核对属主/确认动作/目标后写进 `annotationLedger`；
   * 本页只从账本读**当前 key** 的快照，再交给 `KlineChart.supportPressure`。
   *
   * 复审驳回后这里补的三件事：
   *  - 图表的 `aiNotes` 自取自画通道已删除（它画全部行 ⇒ 重复 + 未确认上图）；
   *  - 换标的/换周期时账本 key 立即变化，快照同步变空 ⇒ 旧价线与提示立刻消失，
   *    不需等新请求（迟到的旧响应由账本序号丢弃）；
   *  - 不可画的目标（未登录/指数/000001 这类指数个股同号）直接给出原因，不发请求。
   */
  const annotationPeriod = displayedPeriod ?? '1d'
  const annotationOwner = currentAccountId() ?? ''
  const annotationTarget = useMemo<AnnotationTargetType | null>(
    () =>
      type === 'stock' && symbol
        ? {
            owner: annotationOwner,
            instrument: 'stock' as const,
            symbol,
            market: MARKET,
            period: annotationPeriod,
          }
        : null,
    [type, symbol, MARKET, annotationPeriod, annotationOwner],
  )
  const annotationLink = useWorkbenchAnnotations(annotationTarget)
  const annotationSnapshot = annotationLink.snapshot
  /** 交给主图的价位线：只用当前目标快照里的服务端行；空态一条不传。 */
  const copilotPriceLines = annotationLink.priceLines


  /**
   * 页面即上下文（P1, 2026-10-20）：把「正在看哪只票、什么周期、哪个页面」推给参谋。
   * 只上报视图、不改任何业务状态；失败静默（参谋那边只是少了锚点）。
   */
  useEffect(() => {
    if (!symbol) return
    reportViewOnce(
      {
        page: 'kline',
        symbol,
        market: type === 'stock' ? 'CN' : type,
        instrument: type === 'stock' ? 'stock' : type === 'index' ? 'index' : undefined,
        period: displayedPeriod ?? undefined,
      },
      `wb:${symbol}:${displayedPeriod ?? '-'}:${type}`,
    )
  }, [symbol, displayedPeriod, type])

  /**
   * 设计稿 v2.1 §10.2④: 区间统计(拖拽选段/缩放后, 资金面板顶部那一行)。
   * 统计由 `KlineChart` 算好回调上来(它同时持有 K线/资金柱/事件), 本页只决定渲染位置与收起。
   */
  const [rangeStats, setRangeStats] = useState<KlineRangeStats | null>(null)
  const [reviewLevel, setReviewLevel] = useState<number | null>(null)
  const [chartSnapshot, setChartSnapshot] = useState<ChartSnapshotKind | null>(null)
  /**
   * 图表上下文（P2, 2026-10-29）：换标的/换周期/换类型时先**丢掉上一张图的区间读数**。
   * `KlineChart` 的 `onRangeStats` 只在新视窗算完才回调；不清空的话，切到新周期的那一瞬间
   * 旧读数还挂在那里 —— 用户屏幕上已经是周线，参谋却被告知「日线 58 根」。
   */
  useEffect(() => {
    setRangeStats(null)
  }, [symbol, type, MARKET, periodFromUrl])
  /**
   * P4a 商业漏斗：K 线真出数（`rangeStats` 非空）才算「首次有效」与行情时滞样本。
   * 时滞 = 现在 − 区间末根 K 线日期（秒），只上报数字，不带证券代码/价格。
   */
  useEffect(() => {
    if (type !== 'stock' || !rangeStats?.to) return
    const last = new Date(`${rangeStats.to}T00:00:00+08:00`).getTime()
    if (!Number.isFinite(last)) return
    const lagS = Math.max(0, Math.round((Date.now() - last) / 1000))
    trackEvent('exposure', 'chart', { lag_s: lagS })
    trackFirstEffective('chart', { lag_s: lagS })
  }, [type, rangeStats?.to])
  /**
   * 发布「当前这张图」给参谋（`lib/copilot/chart-context` 仓库）。
   *
   * 全部字段都来自页面**真的显示着**的东西：
   *  - 代码/类型/市场：路由与 `?type=`/`?market=`；
   *  - 周期：只认 `?period=`（URL 没写 = 用户没选，`buildChartContext` 就不会写）；
   *  - 可视区间：`KlineChart.onRangeStats` 的真实读数（`rangeStats`）；
   *  - 价位：服务端已确认的标注行（`annotationSnapshot.lines`，与图上画线同源）。
   * 身份不可证（未登录/类型不是个股）→ `buildChartContext` 返回 null，一条都不发布。
   *
   * 只在**个股视图 + 当前页签可见**时发布；依赖变化（含卸载）先撤掉旧 key，
   * 所以换标的/离开页面后旧上下文立刻失效，不会残留给下一次入口。
   */
  const chartContext = useMemo<ChartContext | null>(() => {
    if (type !== 'stock') return null
    return buildChartContext({
      owner: annotationOwner,
      symbol,
      instrument: 'stock',
      market: MARKET,
      period: periodFromUrl && !DAY_BUCKETS.includes(periodFromUrl) ? 'd1' : sp.get('period'),
      range: rangeStats,
      levels: annotationSnapshot.lines,
    })
  }, [type, symbol, MARKET, annotationOwner, sp, periodFromUrl, rangeStats, annotationSnapshot.lines])
  useEffect(() => {
    if (!chartContext || !active) return
    const key = publishChartContext(chartContext)
    return () => unpublishChartContext(key)
  }, [chartContext, active])

  /**
   * 「本轮同图快照」发布端（2026-11-17）：把 `KlineChart.onChanSnapshotChange` 交回来的
   * **那一份**已落图快照（`symbol/market/instrument/interval/days/digest`）放进
   * `lib/copilot/chart-context` 的按轮仓库，供参谋每轮发送时现取。
   *
   * 三条纪律（多一条都不写）：
   *  1. **owner 现取**：`currentAccountId()` 在这一刻读，不用渲染时的闭包值 ——
   *     换号后旧图不得挂到新账号名下（读侧还会再比一次）。
   *  2. **标的对得上**：组件广播的 `symbol` 必须还是本页当前那张图（路由已切走时，
   *     旧图的迟到广播一律丢；`symbolRef` 存的是最新路由值，不是闭包值）。
   *  3. **一张图一条**：每次广播先撤上一条（组件回调 null 也走这条路），
   *     换股/换周期/卸载/页面隐藏都通过同一个 `dropChanSnapshot` 清场。
   *
   * 这里**不**发起任何请求、不写 state、不落 localStorage —— 只是内存里的一条当前值。
   */
  const chanKeyRef = useRef<string | null>(null)
  const symbolRef = useRef(symbol)
  symbolRef.current = symbol
  const dropChanSnapshot = useCallback(() => {
    if (chanKeyRef.current) {
      unpublishChanSnapshot(chanKeyRef.current)
      chanKeyRef.current = null
    }
  }, [])
  const drawReview = useCallback((level: number | null) => {
    setReviewLevel(level)
    return () => setReviewLevel(null)
  }, [])
  const handleChanSnapshot = useCallback(
    (snap: ChanChartSnapshot | null) => {
      // 先撤上一条：组件说"没图了"，上一份就必须当场失效（不许留着被下一轮捡走）
      dropChanSnapshot()
      if (!snap) return
      const owner = currentAccountId()
      if (!owner) return
      setChartSnapshot(snap)
      // 迟到广播（路由已切到别的票）不挂：宁可这一轮不带，也不把旧图说成当前的
      if (snap.symbol !== symbolRef.current) return
      chanKeyRef.current = publishChanSnapshot({
        owner,
        symbol: snap.symbol,
        market: snap.market,
        instrument: snap.instrument,
        interval: snap.interval,
        days: snap.days,
        digest: snap.digest,
      })
    },
    [dropChanSnapshot],
  )
  /** 换标的 / 换市场 / 换账号 → 立即撤下（图表重绘会重新广播新的那张）。 */
  useEffect(() => {
    dropChanSnapshot()
    return dropChanSnapshot
  }, [symbol, MARKET, annotationOwner, dropChanSnapshot])
  /**
   * 页面隐藏（切标签/最小化/锁屏）→ 立即撤下。
   *
   * 隐藏期间图表可能被浏览器节流、用户也可能在别的标签页换了票；重新可见时本页无法证明
   * "屏幕上还是那份快照"（组件只在值变化时广播，不会因为重新可见再发一次），所以按
   * 保守口径处理：这一份作废，等下一次真实的图变化（换股/换周期/新数据）再带上。
   */
  useEffect(() => {
    if (typeof document === 'undefined') return
    const onVisibility = () => {
      if (document.visibilityState !== 'visible') dropChanSnapshot()
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => document.removeEventListener('visibilitychange', onVisibility)
  }, [dropChanSnapshot])
  // §12: 数据源健康(60s 轮询; 失败/未知一律按不可用 → 灰显, 不假装有数据)
  const { isReady: sourceReady, reasonOf: sourceReason } = useSourceHealth()
  const [statsDismissed, setStatsDismissed] = useState(false)
  /** P0-1(2026-09-18): 右栏可折叠 —— 默认折叠, 把屏宽让给 K 线(铁律: K线是绝对主角, ≥80% 屏宽)。
   *  用户显式点过就记住他的选择(与侧边栏同一个套路), 不跟用户较劲。 */
  const [railOpen, setRailOpen] = useState(() => {
    try { return localStorage.getItem('sida_workbench_rail') === '1' } catch { return false }
  })
  const toggleRail = useCallback(
    () =>
      setRailOpen((v) => {
        try { localStorage.setItem('sida_workbench_rail', v ? '0' : '1') } catch { /* 隐私模式忽略 */ }
        return !v
      }),
    [],
  )

  /** 写单个 query(保留其它键, 如 ?type / ?tab / ?period 并存), 不跳页。
   *  引用**恒定**(`useCallback([])` + 走 ref 取最新 setter): react-router 的 `setSearchParams`
   *  在部分版本每次渲染换身份, 直接进依赖会让 `handleIntervalChange` 等跟着变 ⇒ 击穿主图 memo。
   *  用 ref 解耦后, 传给主图/带1/标签栏的回调跨渲染恒同一引用(配合 MemoKlineChart)。 */
  const setSpRef = useRef(setSp)
  setSpRef.current = setSp
  const setQuery = useCallback(
    (key: 'type' | 'tab' | 'period', value: string) =>
      setSpRef.current((prev) => ({ ...Object.fromEntries(prev), [key]: value })),
    [],
  )
  // 分发的稳定回调(B1 首屏冷启动 2026-10-05): 全部 `useCallback` 固定身份, 避免无关重渲染。
  const handleTypeChange = useCallback(async (target: WorkbenchType) => {
    if (target === type) return
    if (target === 'index') { navigate(`/stocks/000001?type=index&tab=${tab}`); return }
    if (target === 'board') { navigate('/heatmap'); return }
    const universe = await loadQuoteUniverse()
    const choice = preferredQuote(universe)
    navigate(`${choice ? quotePath(choice) : '/stocks/000001?type=stock&market=CN'}&tab=${tab}`)
  }, [type, tab, navigate])
  const handleGotoTab = useCallback((t: WorkbenchTab) => setQuery('tab', t), [setQuery])
  const handleIntervalChange = useCallback(
    (i: KlineInterval) => setQuery('period', intervalToPeriod(i)),
    [setQuery],
  )
  const handleRefresh = useCallback(() => setRefreshKey((k) => k + 1), [])
  const handleRangeStats = useCallback((s: KlineRangeStats | null) => {
    setRangeStats(s)
    // 新区间 = 新读数: 之前手动收起过的卡在区间变化后重新出现
    if (s) setStatsDismissed(false)
  }, [])

  // The workbench owns the brief; chart refresh remounts only the toolbar button.
  const { data: toolbarBrief } = useCopilotBrief(symbol, MARKET, { enabled: active && type === 'stock', timeoutMs: 15000 })
  const copilotToolbar = useMemo(
    () => <CopilotCapsule symbol={symbol} market={MARKET} presentation="inline" compact toolbarBrief={toolbarBrief} />,
    [symbol, MARKET, toolbarBrief],
  )

  if (!symbol) return <div className="p-4 text-[12px] text-muted-foreground">缺少代码</div>

  return (
    <div className="page-container min-w-0 space-y-1" data-testid="workbench-top-stack">
      {/* 带1: 顶部信息带(吸顶, 三类型共享)。**不挂 key** —— 刷新时它自己只重取自身行情(tick), 不重挂载 */}
      {Number.isFinite(archiveAt) && (
        /* 历史时点声明默认折叠为一行摘要, 不占主图上方高度; 原文保留可展开 */
        <details className="my-1 text-[12px] text-muted-foreground" data-testid="workbench-archive-note">
          <summary className="cursor-pointer py-0.5">
            历史研究时点 {new Date(archiveAt).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })}（北京时间）
          </summary>
          <p className="mt-1">
            历史研究时点 {new Date(archiveAt).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })}（北京时间）。
            本页显示当前行情与成分信息。
          </p>
        </details>
      )}
      <HeaderBand
        symbol={symbol}
        market={MARKET}
        type={type}
        nameHint={type === 'stock' ? nameHint : undefined}
        hasPosition={hasPosition === true}
        positionUnknown={hasPosition === undefined}
        onTypeChange={handleTypeChange}
        onGotoTab={handleGotoTab}
        onRefresh={handleRefresh}
        back={back}
        symbolPicker={<QuoteSymbolPicker symbol={symbol} market={MARKET} type={type} defaultIndex={sp.get('default') === '1'} compact />}
      />

      {/* 行情事实快照就绪（2026-12-12 P0b）：交易日/覆盖/可见时间/决策准入，一行 hairline；属准入状态不折叠 */}
      <MarketFactReadinessStrip className="mt-1" compact />

      {/* 市场退潮/冰点期冷静期警示条 (个股视图专属) */}
      {type === 'stock' ? <DisciplineCoolDownBanner /> : null}

      {/* 持仓标的硬防线击穿预警条 (持仓股专属) */}
      {type === 'stock' && hasPosition ? (
        <DefenseLineBanner symbol={symbol} cost={position.cost} hasPosition={hasPosition} />
      ) : null}

      {type !== 'stock' ? (
        /* 指数/板块: 只留带1 + 正文(spec §1.3 —— 无右栏/无 6 标签/无建议条)。
           遗留⑦: **不再**挂 `key={refreshKey}`(那会重挂载 ⇒ 重放入场动画 + 丢正文内部状态),
           改为把 `refreshKey` 当 `refreshToken` prop 传下去 —— 正文据此重跑取数 effect。
           `mt-3`: 与个股分支的带1↔带2 间距对齐(Finding 2)。 */
        <div className="card-surface mt-3 rounded-lg bg-card p-2 shadow-sm">
          <IndexBoardHost
            type={type}
            symbol={symbol}
            refreshToken={refreshKey}
            initialInterval={periodFromUrl}
            onIntervalChange={handleIntervalChange}
            openStock={archiveReturn && Number.isFinite(archiveAt) ? code => navigate(
              `/stocks/${encodeURIComponent(code)}?${new URLSearchParams({ archiveAt: new Date(archiveAt).toISOString() })}`,
              { state: archiveReturn },
            ) : undefined}
          />
        </div>
      ) : (
        /* 个股分支**保留** `key={refreshKey}`: `KlineChart`/`QuickRail`/六个标签都没有
           `refreshToken` 这类入参(各自"挂载即取数"), 重挂载是它们唯一的整棵重取数手段;
           给它们逐个加 token 属跨组件改造, 不在本批范围(见 tranche-4 报告 concern)。 */
        <div key={refreshKey} className="space-y-2">
          {/* ── 【舱 2：主力博弈主战场 Kline Arena】 ────────────────────────
              W1(2026-10-23 走查 P0): K 线**不许卡片包裹**。原先 `section`(圆角+边框+`bg-card`
              +`shadow-sm`+`p-2.5`) 与内层 `div`(边框+`bg-background`+`p-2`)**双层**包着图表,
              横向吃掉 40px(外 10+10+边框 1+1、内 8+8+边框 1+1), 纵向同样 40px —— 直接违反
              「去卡片化 + K 线 ≥80% 屏宽」。现改为**单层顶部 hairline** 作区域划分(只 `border-t`,
              不占横向宽度、不加卡片底与阴影; `shadow-float` 全站仅限框选即问浮条)。
              内层保留 `min-w-0 flex-1`(承重: 没有 `min-w-0`, 图表 canvas 会撑破与右栏并排的 flex 行),
              但去掉边框/底色/内边距 ⇒ 图表直接占满列宽。右栏挤压逻辑(`w-[320px]`/`w-12` + `gap-3`)不变。 */}
          <section
            className="border-t border-border pt-1"
            aria-label="行情主图"
            data-testid="workbench-chart-arena"
          >
            {/* 服务端标注状态带(2026-10-28; 2026-10-29 加撤销): 图上每条价位线都要能说清
                "哪来的、能不能撤"。撤销必须用户二次确认（组件内展开确认条），
                真正的删行与读回由 `revokeAnnotation` 负责 —— 这里只交标注 id。
                空态/无事时不占位(组件内部 return null)。 */}
            <AnnotationLinkBar
              snapshot={annotationSnapshot}
              onRetry={() => {
                if (annotationTarget) void requestAnnotations(annotationTarget)
              }}
              onRevoke={(annotationId) => {
                void revokeAnnotation(annotationId)
              }}
            />
            <div className="flex flex-col items-stretch gap-4 xl:flex-row">
              <div className="min-w-0 flex-1">
                <MemoKlineChart
                  symbol={symbol}
                  market={MARKET}
                  instrument="stock"
                  /* §10.2①: 周期以 URL 为准; URL 无/非法 → 图表默认 '1d' */
                  initialInterval={periodFromUrl ?? '1d'}
                  initialDays={120}
                  height={420}
                  toolbarEnd={copilotToolbar}
                  /* P1-2: 持仓成本线 —— 该股在真实持仓里且有正成本价时才传(画水平线 + 成本轴标签);
                     无持仓/取不到成本价时 undefined ⇒ 一条不画, 不报错(禁猜/禁默认值)。 */
                  costLines={costLines}
                  reviewLevel={type === 'stock' ? reviewLevel : null}
                  /* 参谋罗盘与关键点位画线叠加 */
                  supportPressure={copilotPriceLines}
                  /* 纯时间点标注（2026-10-29）: 只有日期没有价位的已确认标注 → 该日 K 线 marker。
                     能不能画上去取决于"该日有没有 K 线"，所以把图表的真实结果回报进账本
                     （onAnnotationMarkersDrawn），状态带据此说"已上图"还是"该日无 K 线未上图"。 */
                  annotationMarkers={annotationLink.annotationMarkers}
                  onAnnotationMarkersDrawn={annotationLink.reportMarkerRender}
                  /* §10.2①: 用户切周期 → 写 ?period=, 链接可分享/刷新不丢 */
                  onIntervalChange={handleIntervalChange}
                  /* §10.2④: 可视区间统计回调(月/周/日/分钟级都同一口径) */
                  onRangeStats={handleRangeStats}
                  /* 2026-11-17: 缠论快照对外广播 —— 只把「K 线真的落图且摘要可校验」的那一份
                     交给参谋（按轮发送，不写会话）。组件在切标的/失败/卸载时回调 null。 */
                  onChanSnapshotChange={handleChanSnapshot}
                  /* §12: 数据源不可用的事件图标灰显(+悬停说明原因), 不隐藏也不装作有数据 */
                  sourceReady={sourceReady}
                  sourceReason={sourceReason}
                  /* 2026-09-23 修: 个股分支漏迁 enableMinute —— 用户报"分时图不显示了"。
                     IndexBody 在 P2(09-18) 由 InteractiveKline 迁到 KlineChart 时**保留**了
                     enableMinute(见其内注释), 个股分支当时没跟着迁 ⇒ 个股页连「分时」按钮都不渲染。
                     分时数据源本身是好的(后端 /quotes/minute 实测 603629 返回 267 点)。 */
                  enableMinute
                />
                <ChartDecision
                  owner={annotationOwner}
                  snapshot={type === 'stock' && MARKET === 'CN' && chartSnapshot
                    ? { digest: chartSnapshot.digest, symbol: chartSnapshot.symbol, market: 'CN', instrument: 'stock', interval: '1d', days: chartSnapshot.days }
                    : null}
                  draw={drawReview}
                />
              </div>
              {railOpen ? (
                <div className="card flex w-full shrink-0 flex-col gap-3 p-4 xl:w-[300px]">
                  <div className="flex items-center justify-between pb-1 border-b border-border">
                    <span className="text-[12px] font-medium text-foreground">盘面速览对账</span>
                    <button
                      type="button"
                      onClick={toggleRail}
                      title="收起速览栏(把宽度还给 K 线)"
                      aria-label="收起速览栏"
                      data-testid="rail-toggle"
                      className="ui-icon-button"
                    >
                      <ChevronRight className="h-3 w-3" />
                    </button>
                  </div>
                  {/* §10.2④: 区间统计(资金面板顶部那一行) */}
                  {rangeStats && !statsDismissed && (
                    <RangeStatsCard stats={rangeStats} onClear={() => setStatsDismissed(true)} />
                  )}
                  <div className="scrollbar max-h-[420px] overflow-y-auto">
                    <QuickRail symbol={symbol} market={MARKET} />
                  </div>
                </div>
              ) : (
                /* 折叠态: 56px 图标条。只留"展开"入口 —— 速览内容原样保留在展开态, 不删功能。 */
                <div className="card flex w-full shrink-0 flex-row items-center gap-2 px-3 py-2 xl:w-12 xl:flex-col xl:px-0">
                  <button
                    type="button"
                    onClick={toggleRail}
                    title="展开速览栏"
                    aria-label="展开速览栏"
                    data-testid="rail-toggle"
                    className="ui-icon-button"
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                  </button>
                  <span className="[writing-mode:vertical-rl] text-[12px] tracking-wide text-muted-foreground">
                    速览
                  </span>
                </div>
              )}
            </div>
          </section>

          {/* 四档资金结构（exday_daily / tdx_exday4）：单日四档看不清趋势，
              20 日条带才看得到「特大单连续几天在跑」。不包卡片，只一条 hairline。 */}
          {fund4 ? (
            <Fund4Strip days={fund4.days} hint={fund4.hint} />
          ) : (
            <Fund4Strip days={[]} loading />
          )}

          {/* ── 【舱 3：微观盘口与决策支持 Deep Deck】 ────────────────────── */}
          <section className="card-surface rounded-lg bg-card p-3 shadow-sm">
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3 border-b border-border pb-3">
              <div className="flex items-center gap-2">
                <span className="h-3.5 w-1 rounded-full bg-primary" />
                <span className="text-[12px] font-semibold text-foreground">深度量化与盘口证据</span>
              </div>
              <TabBar value={tab} onChange={handleGotoTab} />
            </div>
            <TabPanel tab={tab} symbol={symbol} market={MARKET} hasPosition={hasPosition} />
          </section>
        </div>
      )}


    </div>
  )
}
