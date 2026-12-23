import PageHeader from '@/components/PageHeader'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { fetchAPI } from '@sida/api'
import { RefreshCw } from 'lucide-react'
import MarketMoodChart from '@/components/MarketMoodChart'
import LadderBoard, { type LadderDay } from '@sida/biz-ui/components/thememood/LadderBoard'
import { usePausedInterval } from '@sida/base-ui'
import { snapshotDay } from '@sida/biz-ui/lib/snapshot-day'
import { safeFixed } from '@/lib/format'
import { MarketPhasePanel } from '@/components/MarketPhasePanel'
import ScanJobButton from '@/components/ScanJobButton'
import ThemeMoodStatus, { parseBoardPhase, type BoardPhase } from '@/components/ThemeMoodStatus'
import {
  AXIS_CELL_W,
  AXIS_PITCH,
  axisDates,
  axisWidth,
  cellColorClass,
  cellTextClass,
  cellsByDate,
  dayLabels,
  fmtScore,
  monthBands,
  scoreTrend,
  type MoodCell,
  type TrendLine,
  type TrendDot,
} from '@/lib/theme-mood'

/** 全市场情绪温度序列(自算口径, 见后端 market_breadth_daily) */
/** 额口径（迁移 257）：涨额占比 / 额价差 / TRIN_额 / 量价差 —— 「钱够不够」 */
type BreadthAmount = {
  up_ratio?: number | null
  up_amount?: number | null
  down_amount?: number | null
  up_amount_ratio?: number | null
  amount_spread?: number | null
  trin_amount?: number | null
  up_volume_ratio?: number | null
  volume_spread?: number | null
}

const pct1 = (v: number | null | undefined) => (typeof v === 'number' ? `${safeFixed(v, 1)}%` : '—')
const fixed3 = (v: number | null | undefined) => (typeof v === 'number' ? safeFixed(v, 3) : '—')
const signed = (v: number | null | undefined) =>
  typeof v === 'number' ? `${v >= 0 ? '+' : ''}${safeFixed(v, 2)}` : '—'
const signedClass = (v: number | null | undefined) =>
  typeof v !== 'number' ? 'text-muted-foreground' : v > 0 ? 'text-stock-up' : v < 0 ? 'text-stock-down' : 'text-muted-foreground'

interface MarketMoodResp {
  reason?: string
  ok: boolean
  items: Array<{ date: string; up: number | null; down: number | null; flat: number | null; symbols: number | null; temperature: number | null } & BreadthAmount>
  latest?: { date: string; up: number | null; down: number | null; flat: number | null; symbols: number | null; temperature: number | null } & BreadthAmount
  temperature_percentile?: number | null
  note?: string
  caliber?: string
}

/**
 * 题材情绪页(2026-09-12, 老板口径): 收盘确认口径的题材×日情绪矩阵。
 * 口径见 docs/research/题材情绪分_设计方案_20260912.md; 数值来自 /api/theme-mood/board 落库读侧。
 */

interface CoreStock {
  symbol: string
  name: string | null
  boards: number | null
  pct: number | null
  score: number
  prob: number | null
}

interface MoodItem {
  block_code: string
  block_name: string | null
  block_type: string | null
  score: number | null
  delta: number | null
  confidence: number | null
  core: boolean
  s1: number | null
  s2: number | null
  s3: number | null
  s4: number | null
  s5: number | null
  limit_up_cnt: number | null
  max_boards: number | null
  core_stocks: CoreStock[]
  cells: MoodCell[]
  /** 轮动(v0.5.81): 窗口内进过每日 Top-K 的痕迹; 退榜题材仍留一行看它怎么退的 */
  top_days?: number
  first_top_date?: string | null
  last_top_date?: string | null
  in_top_today?: boolean
}

interface RotationDay {
  date: string
  new_n: number
  exit_n: number
  new_codes: string[]
  exit_codes: string[]
}

interface LadderResp {
  dates: string[]
  ladder: LadderDay[]
  note?: string
  mode?: 'live' | 'finalized'
  as_of?: string | null
  /** 盘中快照的数据时刻(scan_tick last_ok, HH:MM); 定型后为 null。 */
  live_as_of?: string | null
  stale?: boolean
  degraded?: string | null
  live_day?: LadderDay | null
  note_closing?: string
  stats?: {
    prev_candidates: number
    first: number
    promoted: number
    blown: number
    broken: number
    charging: number
  } | null
}

interface BoardResp {
  trade_date: string | null
  window: number
  count: number
  dates?: string[]
  items: MoodItem[]
  market?: { date: string; score: number | null }[]
  rotation?: RotationDay[]
  rotation_top_k?: number
  /** 2026-10-08 实时契约(后端同步实现, 字段可能缺失 → parseBoardPhase 容错): 板级数据状态。 */
  phase?: string | null
  as_of?: string | null
  settled_at?: string | null
  trading_day?: boolean | null
  note?: string | null
}

const WINDOWS = [10, 20, 30] as const
const DIMS = ['涨停结构', '题材扩散', '核心强度', '接力反馈', '连续性'] as const
const MARKET_CURVE_H = 46
const DETAIL_CURVE_H = 68
/** 盘中实时轮询周期: phase=live 时 60s 拉一次 board(缓存由后端控制, 这里只负责频率)。 */
const LIVE_POLL_MS = 60_000
/** 非 live 也未定型时的兜底轮询(沿用原 120s board 节奏): pre/closed_pending/未知态。 */
const IDLE_POLL_MS = 120_000
/** 连板梯队盘中 60s 轮询(v0.5.87 既有口径)。 */
const LADDER_POLL_MS = 60_000

/** 轴长度变化时把滚动容器拉回"最新"一端(轮询刷新不打扰用户已滚动的位置)。最新在左 => 滚到 0。 */
function useAutoScrollToLatest(axisLen: number) {
  const ref = useRef<HTMLDivElement | null>(null)
  const lastLen = useRef(0)
  useEffect(() => {
    const el = ref.current
    if (!el || axisLen === 0 || axisLen === lastLen.current) return
    lastLen.current = axisLen
    // 最新在左 -> 回到最左端即"最新"(2026-09-26 顺序调整前这里是 scrollWidth)
    el.scrollLeft = 0
  }, [axisLen])
  return ref
}

/** 走势折线(与矩阵共用列几何): 面积 + 折线 + 逐点圆点, 最新点放大并描边。 */
function TrendChart({ trend, width, height, label, hint, ariaLabel }: {
  trend: TrendLine
  width: number
  height: number
  label?: ReactNode
  hint: (d: TrendDot) => string
  ariaLabel: string
}) {
  return (
    <div className="flex w-max min-w-full items-center gap-1">
      {label ? (
        <span className="sticky left-0 z-10 flex h-full w-[76px] shrink-0 flex-col justify-center bg-background px-1 leading-tight">
          {label}
        </span>
      ) : null}
      <svg width={width} height={height} className="block shrink-0" role="img" aria-label={ariaLabel}>
        {trend.areas.map((d, i) => (
          <path key={`a${i}`} d={d} className="fill-primary/10" />
        ))}
        {trend.lines.map((points, i) => (
          <polyline
            key={`l${i}`}
            points={points}
            className="fill-none stroke-primary"
            strokeWidth={1.6}
            strokeLinejoin="round"
            strokeLinecap="round"
          />
        ))}
        {trend.dots.map((d) => (
          <circle key={d.i} cx={d.x} cy={d.y} r={1.8} className="fill-primary/60">
            <title>{hint(d)}</title>
          </circle>
        ))}
        {trend.last ? (
          <circle cx={trend.last.x} cy={trend.last.y} r={3.2} className="fill-primary stroke-background" strokeWidth={1.5} />
        ) : null}
      </svg>
    </div>
  )
}

interface EtfTrackResp {
  zs_code?: string
  total?: number
  status?: string
  premium_count?: number
  discount_count?: number
  etfs?: Array<{
    code: string
    name: string
    now_price: number
    iopv: number
    premium_rate: number
    market_cap_wan: number
  }>
}

export default function ThemeMoodPage() {
  const [windowDays, setWindowDays] = useState<number>(20)
  const [resp, setResp] = useState<BoardResp | null>(null)
  const [ladder, setLadder] = useState<LadderResp | null>(null)
  const [active, setActive] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  // 通达信官方 ETF 折溢价与国家队护盘信号
  const [etfTrack, setEtfTrack] = useState<EtfTrackResp | null>(null)
  useEffect(() => {
    let alive = true
    fetchAPI<EtfTrackResp>('/tdx/etf-track?zs_code=000300.SH')
      .then((r) => { if (alive) setEtfTrack(r) })
      .catch(() => { if (alive) setEtfTrack(null) })
    return () => { alive = false }
  }, [reloadKey])
  // 全市场情绪温度曲线(2026-09-25): 自算口径, 见后端 /api/market-breadth/history
  const [mood, setMood] = useState<MarketMoodResp | null>(null)
  const [breadthKey, refreshBreadth] = useState(0)
  const breadthDay = snapshotDay(mood?.latest?.date)
  const boardDay = snapshotDay(resp?.trade_date)
  const breadthNote = !boardDay ? '题材基准日未核验，非实时'
    : breadthDay === boardDay ? '与题材同日，非实时'
    : breadthDay && breadthDay < boardDay ? '历史数据，非今日行情'
    : '晚于题材基准日，请分开查看'
  useEffect(() => {
    let alive = true
    setMood(null)
    fetchAPI<MarketMoodResp>(`/market-data/breadth-history?days=${windowDays}`, { cacheMode: 'reload' })
      .then((r) => { if (alive) setMood(r) })
      .catch(() => { if (alive) setMood({ ok: false, items: [] }) })
    return () => { alive = false }
  }, [windowDays, reloadKey, breadthKey])
  const [showAllRows, setShowAllRows] = useState(false)
  // P1-1(2026-09-18): 右侧题材列表默认只给**主线 12 条**(分层第一层)。
  // 实测该列原先一次渲染 516 行且逐行画 1px 分隔线 → hairline 526、密度 9680, 是典型"表格墙"。
  const [showAllThemes, setShowAllThemes] = useState(false)
  const [boardCollapsed, setBoardCollapsed] = useState(
    () => localStorage.getItem('tm-board-collapsed') === '1',
  )

  // ── 数据状态 + 盘中实时轮询状态(2026-10-08)───────────────────────────────
  const [boardPhase, setBoardPhase] = useState<BoardPhase>('unknown')
  const [liveError, setLiveError] = useState<string | null>(null)
  const [manualRefreshing, setManualRefreshing] = useState(false)
  /** board 请求序号: 只有**最新**一次请求的响应能落地(竞态守卫 —— 旧/慢响应不覆盖新的)。 */
  const boardSeq = useRef(0)
  /** 轮询调度读 ref(不读 state): loadBoard 一回来就能决定下一拍节奏, 不必等 re-render。 */
  const phaseRef = useRef<BoardPhase>('unknown')

  /** 拉一次 board。失败保留旧数据, 且只把"失败"记一次(liveError), 不弹错误风暴。 */
  const loadBoard = useCallback(async () => {
    const seq = ++boardSeq.current
    try {
      const res = await fetchAPI<BoardResp>(`/theme-mood/board?window=${windowDays}&top=15`, { cacheMode: 'reload' })
      if (seq !== boardSeq.current) return   // 已有更新的请求发出 → 丢弃本响应
      setResp(res)
      const ph = parseBoardPhase(res)
      phaseRef.current = ph
      setBoardPhase(ph)
      setLiveError(null)
    } catch (e) {
      if (seq !== boardSeq.current) return
      setLiveError(e instanceof Error ? e.message : '刷新失败')
    }
  }, [windowDays])

  const loadLadder = useCallback(async () => {
    try {
      const lad = await fetchAPI<LadderResp>(`/theme-mood/ladder?window=${windowDays}`, { cacheMode: 'reload' })
      setLadder(lad)
    } catch {
      /* 保留旧数据 */
    }
  }, [windowDays])

  /** 手动刷新(状态条按钮): 立即重拉 board + ladder, 期间展示 loading 态。 */
  const manualRefresh = useCallback(async () => {
    setManualRefreshing(true)
    refreshBreadth(k => k + 1)
    try {
      await Promise.all([loadBoard(), loadLadder()])
    } finally {
      setManualRefreshing(false)
    }
  }, [loadBoard, loadLadder])

  // 连板梯队(v0.5.87): 挂载拉一次 + 60s 轮询; live_day/stale/note_closing 由 /ladder 带出。
  // 页签 keep-alive(2026-10-15): 走 `usePausedInterval` —— 隐藏页签**停表**(不发请求), 回前台补一次。
  usePausedInterval(() => void loadLadder(), LADDER_POLL_MS, { deps: [loadLadder, reloadKey] })

  // 题材 board 实时轮询(2026-10-08): phase=live 每 60s; final 停止; 页面隐藏暂停(回前台立即补一次)。
  // 非 live/未定型沿用 120s 兜底节奏; 切窗口/手动刷新(含 ScanJobButton 的 reloadKey)会重挂本 effect。
  // 请求频率之外不缓存 —— 缓存口径由后端控制(每次都 cacheMode:'reload' 向服务端要真值)。
  useEffect(() => {
    let alive = true
    let timer: number | undefined
    const sleep = (ms: number) => new Promise<void>((resolve) => { timer = window.setTimeout(resolve, ms) })
    const onVisibility = () => {
      // 从后台回到前台: 立即补拉一次, 不等下一个周期。
      if (alive && typeof document !== 'undefined' && !document.hidden) void loadBoard()
    }
    const run = async () => {
      await loadBoard()
      while (alive) {
        if (phaseRef.current === 'final') return               // 收盘定型 → 停止轮询
        const wait = phaseRef.current === 'live' ? LIVE_POLL_MS : IDLE_POLL_MS
        await sleep(wait)
        if (!alive) return
        if (typeof document !== 'undefined' && document.hidden) continue   // 页面隐藏 → 暂停本次拉取
        await loadBoard()
      }
    }
    void run()
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility)
    return () => {
      alive = false
      if (timer !== undefined) window.clearTimeout(timer)
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [loadBoard, reloadKey])

  const items = resp?.items ?? []
  const rotationByDate = useMemo(
    () => new Map((resp?.rotation ?? []).map((r) => [r.date, r])),
    [resp],
  )
  const visibleItems = showAllRows ? items : items.slice(0, 15)
  /** 右列可见题材(默认主线 12 条; 展开后才是全量) */
  const visibleThemes = showAllThemes ? items : items.slice(0, 12)
  const axis = axisDates(resp?.dates, items[0]?.cells ?? [], windowDays)
  const bands = monthBands(axis)
  const labels = dayLabels(axis)
  // 轴已改为最新在左(见 lib/theme-mood.axisDates), 故最新日取 index 0
  const latestDate = axis.length ? axis[0] : null
  const detail = items.find((it) => it.block_code === active) ?? null
  const dims = detail ? [detail.s1, detail.s2, detail.s3, detail.s4, detail.s5] : []
  const axisW = axisWidth(axis.length)

  // 走势曲线: 顶部=强势题材(当日情绪分前20均值, 后端 market), 明细=选中题材自身情绪分。
  const marketByDate = new Map((resp?.market ?? []).map((m) => [m.date, m.score]))
  const marketTrend = axis.length ? scoreTrend(axis.map((d) => marketByDate.get(d) ?? null), { height: MARKET_CURVE_H }) : null
  const detailCells = detail ? cellsByDate(detail.cells) : null
  const detailTrend =
    detail && axis.length ? scoreTrend(axis.map((d) => detailCells?.get(d)?.score ?? null), { height: DETAIL_CURVE_H }) : null

  // 时间轴默认对齐"最新"一端; 仅轴长度变化(首次加载/切窗口)时回滚, 轮询刷新不动用户的滚动位置。

  // 轴改成"最新在左"后, trend.last 是**最旧**那端(空间上最右), 不能再拿它当标量标签。
  // 绘制本身仍按轴顺序(最左 = 最新), 高亮点用 trend.last 是对的。
  const newestMarketScore = axis.length ? (marketByDate.get(axis[0]) ?? null) : null
  const newestDetailScore = detail && axis.length ? (detailCells?.get(axis[0])?.score ?? null) : null
  const scrollRef = useAutoScrollToLatest(axis.length)
  const detailScrollRef = useAutoScrollToLatest(axis.length)

  return (
    <div className="page-container sida-page-enter">
      <PageHeader title="题材情绪"
        metadata={<>
          <StatusChip>收盘确认口径</StatusChip>
          <ThemeMoodStatus phase={boardPhase} as_of={resp?.as_of} settled_at={resp?.settled_at} trading_day={resp?.trading_day} note={resp?.note} />
          <StatusChip>基准日 {resp?.trade_date ?? '无数据'}</StatusChip>
          {liveError && <StatusChip tone="warning" title={liveError}>轮询失败，自动重试中</StatusChip>}
        </>}
        actions={<>
          <ScanJobButton path="/theme-mood/scan/run" onDone={() => setReloadKey(k => k + 1)} />
          <Button variant="outline" size="sm" onClick={() => void manualRefresh()} disabled={manualRefreshing} title="立即拉取最新题材情绪（盘中每 60 秒自动刷新）">
            <RefreshCw className={`h-4 w-4 ${manualRefreshing ? 'animate-spin' : ''}`} />{manualRefreshing ? '刷新中…' : '刷新'}
          </Button>
          <div className="flex gap-1 rounded-lg bg-s2 p-1" role="group" aria-label="历史窗口">
            {WINDOWS.map(w => <Button key={w} variant={windowDays === w ? 'default' : 'ghost'} size="sm" aria-pressed={windowDays === w} onClick={() => setWindowDays(w)}>{w}日</Button>)}
          </div>
        </>}
      />

      {mood?.ok && mood.latest && breadthDay ? (
        <div data-testid="breadth-status" className="analysis-section mb-5">
          <div className="mb-2 flex flex-wrap items-baseline gap-2">
            <span className="text-[12px] text-foreground">全市场情绪温度</span>
            <StatusChip tone={breadthDay === boardDay ? 'neutral' : 'warning'}>截至 {breadthDay} · {breadthNote}</StatusChip>
            <span className="font-mono text-[12px] font-medium text-primary">{mood.latest?.temperature ?? '—'}</span>
            <span className="text-[12px] text-muted-foreground">
              近 {mood.items?.length ?? 0} 日分位 {typeof mood.temperature_percentile === 'number' ? `${mood.temperature_percentile}%` : '—'}
            </span>
            <span className="ml-auto font-mono text-[12px] text-muted-foreground">
              涨 {mood.latest?.up ?? '—'} / 跌 {mood.latest?.down ?? '—'} / 平 {mood.latest?.flat ?? '—'}（{mood.latest?.symbols ?? '—'} 只有效）
            </span>
          </div>
          {mood.latest && (mood.latest.up_amount_ratio != null || mood.latest.trin_amount != null) ? (
            <div className="mb-1.5 flex flex-wrap items-baseline gap-x-4 gap-y-1 text-[12px] text-muted-foreground">
              <span className="text-foreground">额口径</span>
              <span>涨家占比 <b className="font-mono text-foreground">{pct1(mood.latest.up_ratio)}</b></span>
              <span>涨额占比 <b className="font-mono text-foreground">{pct1(mood.latest.up_amount_ratio)}</b></span>
              <span>
                额价差{' '}
                <b className={`font-mono ${signedClass(mood.latest.amount_spread)}`}>{signed(mood.latest.amount_spread)}pp</b>
              </span>
              <span>TRIN_额 <b className="font-mono text-foreground">{fixed3(mood.latest.trin_amount)}</b></span>
              <span>
                量价差{' '}
                <b className={`font-mono ${signedClass(mood.latest.volume_spread)}`}>{signed(mood.latest.volume_spread)}pp</b>
              </span>
              <span>（额价差&gt;0 = 钱强于票；TRIN_额&lt;1 = 资金强于宽度）</span>
            </div>
          ) : null}
          <MarketMoodChart
            data={(mood.items ?? []).map((i) => i.temperature).filter((v): v is number => typeof v === 'number')}
            width={1000}
            height={56}
            ariaLabel={`全市场情绪温度曲线, 截至 ${breadthDay}, 温度 ${mood.latest?.temperature ?? '—'}`}
          />
          <div className="mt-0.5 text-[12px] text-muted-foreground">
            {mood.caliber ? `口径：${mood.caliber}` : ''}{mood.note ? ` · ${mood.note}` : ''}
          </div>
        </div>
      ) : (
        <div data-testid="breadth-status" role="status" className="mb-3 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
          <span>全市场情绪温度 · {!mood ? '读取中…' : mood.reason === 'no_data' || (mood.ok && !mood.latest)
            ? '暂无宽度记录' : !mood.ok ? '读取失败' : '日期未核验，暂不展示'}</span>
          {mood && <Button variant="outline" size="sm" onClick={() => refreshBreadth(k => k + 1)}>重试宽度</Button>}
        </div>
      )}

      <div className="mb-3">
        <MarketPhasePanel />
      </div>

      {/* 通达信 300ETF IOPV 折溢价护盘雷达 (国家队抄底与流动性异动) */}
      {etfTrack ? (
        <div className="card-surface mb-3 flex flex-wrap items-center justify-between gap-2 rounded bg-card px-3 py-1.5 text-[12px]">
          <div className="flex items-center gap-2">
            <span className="font-medium text-foreground">沪深300 ETF 护盘雷达:</span>
            <span className="rounded bg-primary/10 px-1.5 py-0.5 text-[12px] font-semibold text-primary">
              {etfTrack.status || '平价运行'}
            </span>
            <span className="text-[12px] text-muted-foreground">
              共跟踪 {etfTrack.total ?? 0} 只 ETF · 溢价 {etfTrack.premium_count ?? 0} 只 / 折价 {etfTrack.discount_count ?? 0} 只
            </span>
          </div>
          {etfTrack.etfs && etfTrack.etfs.length > 0 ? (
            <div className="flex items-center gap-3 font-mono text-[12px]">
              {etfTrack.etfs.slice(0, 3).map((e) => (
                <span key={e.code} className="flex items-center gap-1">
                  <span className="text-muted-foreground">{e.name.replace('沪深300ETF', '')}:</span>
                  <span className={e.premium_rate > 0.05 ? 'text-red-500 font-medium' : e.premium_rate < -0.05 ? 'text-green-500 font-medium' : 'text-foreground'}>
                    {e.premium_rate > 0 ? `+${safeFixed(e.premium_rate, 2)}%` : `${safeFixed(e.premium_rate, 2)}%`}
                  </span>
                </span>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      <LadderBoard
        ladder={ladder?.ladder ?? []}
        liveDay={ladder?.live_day ?? null}
        mode={ladder?.mode ?? 'finalized'}
        stale={ladder?.stale ?? false}
        lastOk={ladder?.live_as_of ?? null}
        noteClosing={ladder?.note_closing ?? null}
        stats={ladder?.stats ?? null}
        asOf={ladder?.as_of ?? null}
        liveAsOf={ladder?.live_as_of ?? null}
      />

      <button
        type="button"
        onClick={() =>
          setBoardCollapsed((v) => {
            const n = !v
            localStorage.setItem('tm-board-collapsed', n ? '1' : '0')
            return n
          })
        }
        aria-expanded={!boardCollapsed}
        className="my-4 min-h-10 rounded-lg bg-s2 px-3 text-[14px] text-muted-foreground hover:text-foreground"
      >
        {boardCollapsed ? '展开题材表' : '折叠题材表'}
      </button>

      {/* 走查 2026-09-18: 折叠只收**左侧题材列表**, 右侧题材×日期矩阵保持可见(原先整块 hidden) */}
      <div className="flex flex-col items-start gap-5 xl:flex-row">
        {/* B3(2026-09-18): 这个题材列表是全市场板块(数百行), 没有限高时把整页撑到
            16456px(≈18 屏, 实测) —— 矩阵也被 flex 拉伸成同高。改为**列内滚动 + 粘性**:
            页面回到 2 屏左右, 列表自己滚。 */}
        <div
          className={`analysis-section w-full shrink-0 xl:sticky xl:top-2 xl:max-h-[calc(100vh-160px)] xl:w-[420px] xl:overflow-y-auto ${
            boardCollapsed ? 'hidden xl:hidden' : ''
          }`}
        >
          <div className="sticky top-0 z-10 mb-1 grid grid-cols-[1fr_56px_56px_44px] gap-1 bg-card px-2 py-2 text-[12px] text-muted-foreground">
            <span>题材</span>
            <span className="text-right">情绪分</span>
            <span className="text-right">日变化</span>
            <span className="text-right">置信</span>
          </div>
          {/* 留白分隔取代逐行 1px 线(设计稿 v3.0 §七 6.3): 行线由 516 条降到 0 条, 层级交给分组与间距 */}
          <div className="overflow-hidden rounded-lg">
            {visibleThemes.map((it) => (
              <button
                key={it.block_code}
                type="button"
                onClick={() => setActive(it.block_code)}
                className={`grid w-full grid-cols-[1fr_56px_56px_44px] items-center gap-1 px-2 py-2 text-left text-[12px] hover:bg-s2 ${
                  active === it.block_code ? 'bg-s2' : ''
                }`}
              >
                <span className="truncate" title={it.block_name || it.block_code}>
                  {it.block_name || it.block_code}
                  {it.core ? <span className="ml-1 rounded bg-stock-up/15 px-1 text-[12px] text-stock-up">核心</span> : null}
                </span>
                <span className={`text-right font-mono ${cellTextClass(it.score)}`}>{fmtScore(it.score)}</span>
                <span
                  className={`text-right font-mono text-[12px] ${
                    (it.delta ?? 0) >= 0 ? 'text-stock-up' : 'text-stock-down'
                  }`}
                >
                  {it.delta == null ? '--' : `${it.delta > 0 ? '+' : ''}${fmtScore(it.delta)}`}
                </span>
                <span className="text-right font-mono text-[12px] text-muted-foreground">{it.confidence ?? '--'}</span>
              </button>
            ))}
            {resp && resp.items.length === 0 ? (
              <div className="py-6 text-center text-[12px] text-muted-foreground">暂无题材情绪数据(等待盘后扫描)</div>
            ) : null}
            {items.length > 12 ? (
              <button
                type="button"
                onClick={() => setShowAllThemes((v) => !v)}
                className="w-full px-2 py-1.5 text-[12px] text-muted-foreground hover:text-foreground"
              >
                {showAllThemes ? '收起(只看主线 12 条)' : `展开全部 ${items.length} 条题材`}
              </button>
            ) : null}
          </div>
        </div>

        <div className="min-w-0 w-full flex-1">
          <div className="analysis-section">
            <div className="mb-3 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
              <span>题材 × 日期(近 {windowDays} 个交易日 · 色块=情绪分)</span>
              {latestDate ? <span>最新 {latestDate}</span> : null}
              <span className="text-[12px]">曲线=当日前 20 均值</span>
              <span className="flex flex-wrap items-center gap-2 text-[12px] xl:ml-auto">
                色阶
                {/* 2026-10-24 L3-A: 图例与 lib/theme-mood.ts 的 cellColorClass 对齐 ——
                    此前少一档 null(无数据, bg-s2), 读者会以为"灰=最低分"。 */}
                {[
                  ['走弱 <50', 'bg-stock-down/20'],
                  ['震荡 50-70', 'bg-s2'],
                  ['走强 ≥70', 'bg-stock-up/30'],
                  ['无数据', 'bg-s2'],
                ].map(([label, cls]) => (
                  <span key={label} className="flex items-center gap-0.5">
                    <span className={`inline-block h-2.5 w-3.5 rounded-sm ${cls}`} />
                    {label}
                  </span>
                ))}
              </span>
            </div>
            {/* 横向滚动条跟随暗色主题(2026-09-14 走查: 矩阵默认浅色滚动条在暗底上刺眼)。
                .scrollbar 是 index.css 里的 token 化工具类(scrollbar-color: muted-foreground/0.35)。 */}
            <div ref={scrollRef} className="scrollbar overflow-x-auto pb-1">
              <div className="flex w-max min-w-full items-end gap-1">
                <span className="sticky left-0 z-10 w-[76px] shrink-0 bg-card" />
                <div className="flex gap-0.5">
                  {bands.map((b) => (
                    <span
                      key={b.key}
                      className="border-b border-border pb-0.5 text-center text-[12px] font-medium leading-4 text-foreground"
                      style={{ width: b.count * AXIS_PITCH - (AXIS_PITCH - AXIS_CELL_W) }}
                    >
                      {b.label}
                    </span>
                  ))}
                </div>
              </div>
              <div className="mb-1 flex w-max min-w-full items-center gap-1">
                <span className="sticky left-0 z-10 w-[76px] shrink-0 bg-card text-[12px] leading-4 text-foreground">
                  日期
                </span>
                <div className="flex gap-0.5">
                  {axis.map((d, i) => (
                    <span
                      key={d}
                      title={`${d}${i === axis.length - 1 ? ' · 最新收盘' : ''}`}
                      className={`w-[38px] shrink-0 text-center text-[12px] leading-4 ${
                        i === axis.length - 1 ? 'font-semibold text-primary' : 'text-foreground'
                      }`}
                    >
                      {labels[i]}
                    </span>
                  ))}
                </div>
              </div>
              {/* 轮动行(2026-09-14 走查: 原先紧贴日期表头、只有 10px 小字, 读起来像表头的一部分)。
                  加分隔线 + 上间距, 标签升到 11px 并补 title 说明自身口径。 */}
              <div
                data-testid="thememood-rotation-row"
                className="mb-1 mt-2 flex w-max min-w-full items-center gap-1 border-t border-border pt-1.5"
              >
                <span
                  title={`轮动: 每日新进 / 退出 Top${resp?.rotation_top_k ?? 10} 的题材数(绿色 = 新进, 划线 = 退出)`}
                  className="sticky left-0 z-10 w-[76px] shrink-0 bg-card text-[12px] leading-4 text-muted-foreground"
                >
                  轮动
                </span>
                <div className="flex gap-0.5">
                  {axis.map((d) => {
                    const r = rotationByDate.get(d)
                    const entered = r?.new_n ?? 0
                    const exited = r?.exit_n ?? 0
                    return (
                      <span
                        key={d}
                        title={r
                          ? `${d} 新进 Top${resp?.rotation_top_k ?? 10}: ${r.new_codes.join('、') || '无'}\n退榜: ${r.exit_codes.join('、') || '无'}`
                          : d}
                        className="w-[38px] shrink-0 text-center text-[12px] leading-4 text-foreground"
                      >
                        {entered || exited ? (
                          <>
                            {entered ? <span className="text-primary">+{entered}</span> : null}
                            {entered && exited ? ' ' : null}
                            {exited ? <span className="text-muted-foreground line-through">−{exited}</span> : null}
                          </>
                        ) : '·'}
                      </span>
                    )
                  })}
                </div>
              </div>
              {marketTrend ? (
                <div
                  className="mb-1 border-b border-border pb-1"
                  title="情绪走势 = 当日情绪分前 20 名题材的均值(领先端), 不是全市场均值"
                >
                  <TrendChart
                    trend={marketTrend}
                    width={axisW}
                    height={MARKET_CURVE_H}
                    ariaLabel={`强势题材情绪走势, 最新 ${fmtScore(newestMarketScore)}`}
                    hint={(d) => `${axis[d.i]} · 前20均值 ${fmtScore(d.score)}`}
                    label={
                      <>
                        <span className="text-[12px] text-foreground">情绪走势</span>
                        <span className="font-mono text-[12px] font-medium text-primary">{fmtScore(newestMarketScore)}</span>
                      </>
                    }
                  />
                </div>
              ) : null}
              <div className="space-y-0.5">
                {visibleItems.map((it) => {
                  const byDate = cellsByDate(it.cells)
                  const faded = it.in_top_today === false && (it.top_days ?? 0) > 0
                  const fresh = it.first_top_date != null && it.first_top_date === latestDate
                  return (
                    <button
                      key={it.block_code}
                      type="button"
                      onClick={() => setActive(it.block_code)}
                      className={`group flex w-max min-w-full items-center gap-1 rounded ${
                        active === it.block_code ? 'bg-s2' : 'hover:bg-s2'
                      }`}
                    >
                      <span
                        title={
                          `${it.block_name || it.block_code}`
                          + (it.top_days ? `\n窗口内在榜 ${it.top_days} 天(${it.first_top_date} ~ ${it.last_top_date})` : '')
                        }
                        className={`sticky left-0 z-10 w-[76px] shrink-0 truncate bg-background px-1 text-left text-[12px] ${
                          active === it.block_code ? 'font-semibold text-primary' : faded ? 'text-muted-foreground' : ''
                        }`}
                      >
                        {fresh ? <span className="mr-0.5 text-primary">新</span> : null}
                        {faded ? <span className="mr-0.5 text-muted-foreground">退</span> : null}
                        {it.block_name || it.block_code}
                      </span>
                      <div className="flex gap-0.5">
                        {axis.map((d, i) => {
                          const c = byDate.get(d)
                          return (
                            <span
                              key={d}
                              title={`${it.block_name || it.block_code} · ${d} · 情绪分 ${fmtScore(c?.score)} · 涨停 ${c?.limit_up_cnt ?? 0}`}
                              className={`flex h-[22px] w-[38px] shrink-0 items-center justify-center rounded text-[12px] ${cellColorClass(
                                c?.score,
                              )} ${cellTextClass(c?.score)} ${
                                i === axis.length - 1 ? 'ring-1 ring-inset ring-primary/50' : ''
                              }`}
                            >
                              {c?.score == null ? '--' : Math.round(c.score)}
                            </span>
                          )
                        })}
                      </div>
                    </button>
                  )
                })}
              </div>
              {items.length > 15 ? (
                <button
                  type="button"
                  onClick={() => setShowAllRows((v) => !v)}
                  className="mt-1 w-full rounded border border-border py-1 text-center text-[12px] text-muted-foreground hover:bg-s2"
                >
                  {showAllRows ? '收起' : `展开其余 ${items.length - 15} 行(含窗口内退榜题材)`}
                </button>
              ) : null}
            </div>
          </div>

          {detail ? (
            <div className="analysis-section mt-5 text-[12px]">
              <div className="mb-2 flex items-center gap-2">
                <span className="font-semibold">{detail.block_name || detail.block_code}</span>
                <span className="text-[12px] text-muted-foreground">
                  {detail.block_type === 'industry' ? '行业' : '概念'} · {detail.block_code}
                </span>
                <span className="ml-auto text-[12px] text-muted-foreground">历史分位/连续性使用当期成分回看</span>
              </div>
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
                {DIMS.map((label, i) => (
                  <div key={label} className="rounded bg-s2 p-2">
                    <div className="text-[12px] text-muted-foreground">{label}</div>
                    <div className={`font-mono text-[14px] ${cellTextClass(dims[i])}`}>{fmtScore(dims[i])}</div>
                  </div>
                ))}
              </div>
              {detailTrend ? (
                <div className="mt-3">
                  <div className="mb-1 flex items-baseline gap-2 text-[12px]">
                    <span className="text-foreground">情绪走势(近 {axis.length} 个交易日)</span>
                    <span className="ml-auto text-muted-foreground">
                      最高 {fmtScore(detailTrend.hi)} · 最低 {fmtScore(detailTrend.lo)} · 最新{' '}
                      <span className="font-mono text-foreground">{fmtScore(newestDetailScore)}</span>
                    </span>
                  </div>
                  <div ref={detailScrollRef} className="scrollbar overflow-x-auto pb-1">
                    <TrendChart
                      trend={detailTrend}
                      width={axisW}
                      height={DETAIL_CURVE_H}
                      ariaLabel={`${detail.block_name || detail.block_code} 情绪走势, 最新 ${fmtScore(newestDetailScore)}`}
                      hint={(d) => `${axis[d.i]} · 情绪分 ${fmtScore(d.score)}`}
                    />
                  </div>
                </div>
              ) : null}
              {detail.core_stocks.length > 0 ? (
                <div className="mt-2 flex flex-wrap gap-2">
                  {detail.core_stocks.slice(0, 2).map((s) => (
                    <span key={s.symbol} className="rounded bg-s2 px-2 py-1 text-[12px]">
                      {s.name || s.symbol} · {s.boards ?? '--'}板 · 核心分 {fmtScore(s.score)}
                      {s.prob != null ? ` · 连续概率 ${Math.round(s.prob * 100)}%` : ''}
                    </span>
                  ))}
                </div>
              ) : null}
            </div>
          ) : (
            <div className="analysis-section mt-5 text-center text-[14px] text-muted-foreground">
              点击左侧题材查看五维明细与核心股
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
