/**
 * 分指数恐贪（2026-12-04）—— 对标外部「A股情绪与资金看板」的分指数恐贪读数。
 *
 * ## 为什么看
 * 指数自身的日K就能拆出「贵不贵 / 挤不挤 / 冷不冷」：动量、波动、趋势、量能、乖离
 * 各取过去 250 交易日的滚动分位，加权成 0-100。50=中性，越低越恐惧。
 * 它回答的是**当前位置在一年里的极端程度**，不是买卖信号 —— 页面按图表证据呈现，
 * 不堆指标卡，也不给方向结论。
 *
 * ## 口径（与后端 `src/core/index_fg.py` 同源，禁止页面自己改算法）
 * - 5 维权重：动量 30% / 波动率(反) 20% / 趋势 20% / 量能 15% / 乖离 15%；
 * - 每维都是**该指数自己**在过去 250 交易日里的分位；窗口不足 120 日 → 不出数；
 * - 任一维不可得 → 整体不出数（绝不「有 4 维先加权」）；
 * - 数值全部来自 `/api/market/fear-greed/*`，`as_of` 是库里最后一根日K，
 *   滞后超 10 天标「滞后」，页面照实显示，不改数、不外推。
 *
 * ## 交互
 * 读数行点选指数 → 主图与 5 维拆解跟着换；四指数对比始终同屏（共享同一时间轴）。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { RefreshCw } from 'lucide-react'
import { fetchAPI } from '@sida/api'
import PageHeader from '@/components/PageHeader'
import { safeFixed, safePercent } from '@/lib/format'
import { cn } from '@/lib/utils'

type Component = { label: string; weight: number; pct: number | null }
type FgItem = {
  symbol: string
  name: string
  short: string
  as_of: string | null
  lag_days: number | null
  stale: boolean
  close: number | null
  chg_pct: number | null
  value: number | null
  regime: string | null
  components: Record<string, Component>
  bars: number
  reason: string | null
}
type LatestResp = {
  caliber: string
  weights: Array<{ key: string; label: string; weight: number }>
  window: number
  min_samples: number
  as_of: string | null
  items: FgItem[]
  divergence: { max: number; min: number; spread: number } | null
  stale: boolean
}
type SeriesPoint = { trade_date: string; value: number | null; regime: string | null; close?: number | null }
type SeriesResp = { symbol: string; name: string; count: number; items: SeriesPoint[] }
type CompDim = { key: string; label: string; weight: number; definition: string; latest: number | null; prev: number | null }
type LeverageResp = {
  caliber: string
  window: number
  pct_window: number
  as_of?: string
  balance?: number
  chg_n_pct?: number
  value: number | null
  label: string | null
  reason: string | null
  series_points: number
  lag_trading_days?: number | null
  stale?: boolean
}
type CompResp = {
  symbol: string
  name: string
  available: boolean
  reason: string | null
  latest: { trade_date: string; value: number | null; regime: string | null } | null
  prev: { trade_date: string; value: number | null; regime: string | null } | null
  dims: CompDim[]
}

const SERIES_DAYS = 60
/** 参考线分位（恐惧/中性边界/贪婪边界），只作刻度，不是结论。 */
const BAND_LINES = [20, 50, 80] as const

const fmt1 = (v: number | null | undefined) => safeFixed(v, 1)
const fmt2 = (v: number | null | undefined) => safeFixed(v, 2)
const fmtSignedPct = (v: number | null | undefined) => safePercent(v, 2, true)
const fmtDate = (d: string | null | undefined) =>
  d && d.length >= 10 ? d.slice(0, 10).replace(/-/g, '/') : '--'

/** 数据日期统一 YYYY-MM-DD(接口给什么显示什么; 缺则 null, 不拿浏览器时间补) */
const isoDay = (d: string | null | undefined): string | null => {
  const s = typeof d === 'string' ? d.slice(0, 10) : ''
  return /^\d{4}-\d{2}-\d{2}$/.test(s) ? s : null
}

/** 当前北京时间日期(en-CA = YYYY-MM-DD), 只用于「是否非当日」判断, 不用于补数据日期 */
const todayCst = (): string =>
  new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(new Date())

type FgDateState = { text: string; label: string | null }

/** 指数读数的数据日期状态: 缺日期如实说未返回, 非当日标历史(不改数、不外推) */
function fgDateState(it: Pick<FgItem, 'as_of' | 'stale'>, today: string): FgDateState {
  const d = isoDay(it.as_of)
  if (!d) {
    return { text: '未返回日期', label: it.stale ? '数据滞后' : null }
  }
  if (d < today) return { text: `截至 ${d}`, label: '历史（非当日）' }
  return { text: `截至 ${d}`, label: it.stale ? '数据滞后' : null }
}

/** 坐标保留 2 位（不用 toFixed：UI 门禁 R6 要求数字格式化统一走 @/lib/format）。 */
const round2 = (n: number) => String(Math.round(n * 100) / 100)

/** 折线转 SVG 点串；null 值断开成多段（不做插值）。 */
function segments(points: Array<{ x: number; y: number | null }>): string[] {
  const out: string[] = []
  let cur: string[] = []
  for (const p of points) {
    if (p.y === null || Number.isNaN(p.y)) {
      if (cur.length > 1) out.push(cur.join(' '))
      cur = []
      continue
    }
    cur.push(`${round2(p.x)},${round2(p.y)}`)
  }
  if (cur.length > 1) out.push(cur.join(' '))
  return out
}

/**
 * 收盘 + 恐贪双轴折线。左轴价格（灰），右轴 0-100（蓝）；虚线是 20/50/80 分位参考。
 * 归一化到同一 viewBox，不做刻度文字（刻度用下方 HTML 说明），避免缩放后字变形。
 */
function CloseAndFgChart({ series }: { series: SeriesPoint[] }) {
  const H = 168
  const valid = series.filter((p) => p.value !== null)
  if (valid.length === 0) {
    return <p className="text-[14px] text-muted-foreground">近 {SERIES_DAYS} 日无可用读数（分位窗口不足或日K缺失）。</p>
  }
  const n = series.length
  const cVals = series.map((p) => p.close).filter((c): c is number => typeof c === 'number')
  const cMin = cVals.length ? Math.min(...cVals) : 0
  const cMax = cVals.length ? Math.max(...cVals) : 1
  const cSpan = cMax - cMin || 1
  const xOf = (i: number) => (n <= 1 ? 0 : (i / (n - 1)) * 100)
  const fgY = (v: number | null) => (v === null ? null : H - (v / 100) * H)
  const pxY = (c: number | null) => (c === null ? null : H - ((c - cMin) / cSpan) * H)

  const fgPts = series.map((p, i) => ({ x: xOf(i), y: fgY(p.value) }))
  const pxPts = series.map((p, i) => ({ x: xOf(i), y: pxY(p.close ?? null) }))
  const lastIdx = series.reduce((acc, p, i) => (p.value !== null ? i : acc), -1)

  return (
    <div className="space-y-2">
      <div className="flex items-stretch gap-2">
        {/* 左轴：收盘价（对齐主图高度，刻度用 HTML 以免缩放变形） */}
        <div className="flex w-12 shrink-0 flex-col justify-between py-0 text-right font-mono text-xs tabular-nums text-muted-foreground">
          <span>{fmt2(cMax)}</span>
          <span>{fmt2((cMax + cMin) / 2)}</span>
          <span>{fmt2(cMin)}</span>
        </div>
        <svg
          viewBox={`0 0 100 ${H}`}
          className="block min-w-0 flex-1"
          style={{ height: H }}
          preserveAspectRatio="none"
          role="img"
          aria-label={`近 ${n} 个交易日收盘与恐贪读数（双轴）`}
        >
          {BAND_LINES.map((b) => (
            <line
              key={b}
              x1={0}
              y1={H - (b / 100) * H}
              x2={100}
              y2={H - (b / 100) * H}
              className="stroke-border"
              strokeWidth={0.5}
              strokeDasharray="1.5 1.5"
              vectorEffect="non-scaling-stroke"
            />
          ))}
          {segments(pxPts).map((d, i) => (
            <polyline
              key={`p${i}`}
              points={d}
              className="fill-none stroke-muted-foreground"
              strokeWidth={1.2}
              vectorEffect="non-scaling-stroke"
            />
          ))}
          {segments(fgPts).map((d, i) => (
            <polyline
              key={`f${i}`}
              points={d}
              className="fill-none stroke-primary"
              strokeWidth={1.8}
              strokeLinejoin="round"
              strokeLinecap="round"
              vectorEffect="non-scaling-stroke"
            />
          ))}
          {lastIdx >= 0 ? (
            <circle
              cx={xOf(lastIdx)}
              cy={(fgY(series[lastIdx].value) ?? 0) as number}
              r={2.2}
              className="fill-primary stroke-background"
              strokeWidth={1.2}
              vectorEffect="non-scaling-stroke"
            />
          ) : null}
          {/* 逐日悬停：日期 + 恐贪 + 收盘（SVG 里给 title，不引入图表库） */}
          {series.map((p, i) =>
            p.value === null ? null : (
              <rect
                key={`h${i}`}
                x={xOf(i) - (n > 1 ? 50 / (n - 1) : 0)}
                y={0}
                width={n > 1 ? 100 / (n - 1) : 100}
                height={H}
                fill="transparent"
              >
                <title>{`${p.trade_date} ｜ 恐贪 ${fmt1(p.value)}（${p.regime ?? '--'}）｜ 收盘 ${fmt2(p.close)}`}</title>
              </rect>
            ),
          )}
        </svg>
        {/* 右轴：恐贪 0-100（100/50/0 三点与 50 中性虚线、上下边界严格对齐） */}
        <div className="flex w-9 shrink-0 flex-col justify-between text-right font-mono text-xs tabular-nums text-muted-foreground">
          <span>100</span>
          <span>50</span>
          <span>0</span>
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 pl-14 text-xs text-muted-foreground">
        <span className="flex flex-wrap items-center gap-3">
          <span className="flex items-center gap-1">
            <span className="inline-block h-0.5 w-4 bg-primary" />恐贪（右轴 0-100）
          </span>
          <span className="flex items-center gap-1">
            <span className="inline-block h-0.5 w-4 bg-muted-foreground" />收盘（左轴）
          </span>
          <span>虚线 = 20 / 50 / 80 分位参考（恐惧 / 中性 / 贪婪边界）</span>
        </span>
        <span className="font-mono tabular-nums">
          {fmtDate(series[0]?.trade_date)} → {fmtDate(series[n - 1]?.trade_date)} ｜ 收盘区间 {fmt2(cMin)}–{fmt2(cMax)}
        </span>
      </div>
    </div>
  )
}

/** 单指数 FG 迷你折线：**固定 0-100 纵轴**（四行可直接横向比高低），单色避免误读成涨跌。 */
function FgSpark({
  series,
  label,
  value,
  regime,
  dateNote,
  showAxis,
}: {
  series: SeriesPoint[]
  label: string
  value: number | null
  regime: string | null
  dateNote?: string
  showAxis?: boolean
}) {
  const H = 34
  const n = Math.max(series.length, 2)
  const xOf = (i: number) => (i / (n - 1)) * 100
  const yOf = (v: number | null) => (v === null ? null : H - (v / 100) * H)
  const pts = segments(series.map((p, i) => ({ x: xOf(i), y: yOf(p.value) })))
  const lastIdx = series.reduce((acc, p, i) => (p.value !== null ? i : acc), -1)
  return (
    <div className="flex items-center gap-3 border-b border-border py-1.5 last:border-b-0">
      <span className="flex w-[104px] shrink-0 flex-col text-[14px] leading-tight">
        <span>{label}</span>
        {dateNote ? <span className="text-xs font-normal text-muted-foreground">{dateNote}</span> : null}
      </span>
      <span className="w-6 shrink-0 text-right font-mono text-xs tabular-nums text-muted-foreground">
        {showAxis ? '100' : ''}
      </span>
      <svg viewBox={`0 0 100 ${H}`} className="block h-[34px] min-w-0 flex-1" preserveAspectRatio="none" role="img" aria-label={`${label} 恐贪走势（0-100 固定轴）`}>
        {/* 50 中性参考 */}
        <line x1={0} y1={H / 2} x2={100} y2={H / 2} className="stroke-border" strokeWidth={0.5} strokeDasharray="1.5 1.5" vectorEffect="non-scaling-stroke" />
        {pts.map((d, i) => (
          <polyline key={i} points={d} className="fill-none stroke-primary" strokeWidth={1.4} vectorEffect="non-scaling-stroke" />
        ))}
        {lastIdx >= 0 ? (
          <circle cx={xOf(lastIdx)} cy={(yOf(series[lastIdx].value) ?? 0) as number} r={1.6} className="fill-primary" vectorEffect="non-scaling-stroke" />
        ) : null}
      </svg>
      <span className="w-6 shrink-0 font-mono text-xs tabular-nums text-muted-foreground">{showAxis ? '0' : ''}</span>
      <span className="w-[52px] shrink-0 text-right font-mono text-[14px] tabular-nums">{fmt1(value)}</span>
      <span className="w-[56px] shrink-0 text-right text-xs text-muted-foreground">{regime ?? '--'}</span>
    </div>
  )
}

/** 5 维分位条：实心=最新，竖线=前一交易日。0-100 定宽，不做色彩编码。 */
function DimBar({ dim }: { dim: CompDim }) {
  const cur = dim.latest
  const prev = dim.prev
  return (
    <div className="grid grid-cols-[96px_1fr_52px] items-center gap-2 py-1.5" title={dim.definition}>
      <span className="text-[14px]">
        {dim.label}
        <span className="ml-1 text-xs text-muted-foreground">{Math.round(dim.weight * 100)}%</span>
      </span>
      <div className="relative h-1.5 w-full rounded-sm bg-s2">
        {typeof cur === 'number' ? (
          <div className="absolute inset-y-0 left-0 rounded-sm bg-primary" style={{ width: `${Math.max(0, Math.min(100, cur))}%` }} />
        ) : null}
        {/* 50 中性线：读数低于它=偏恐惧，高于=偏贪婪 */}
        <div className="absolute -top-1 h-3.5 w-px bg-border" style={{ left: '50%' }} />
        {/* 前一日分位的竖线标记 */}
        {typeof prev === 'number' ? (
          <div className="absolute -top-1.5 h-4 w-0.5 bg-foreground" style={{ left: `${Math.max(0, Math.min(100, prev))}%` }} />
        ) : null}
      </div>
      <span className="text-right font-mono text-[14px] tabular-nums">{fmt1(cur)}</span>
    </div>
  )
}

function DimAxis() {
  return (
    <div className="grid grid-cols-[96px_1fr_52px] items-center gap-2 pb-0.5 text-xs text-muted-foreground">
      <span>维度 · 权重</span>
      <span className="flex justify-between font-mono tabular-nums">
        <span>0</span>
        <span>50</span>
        <span>100</span>
      </span>
      <span className="text-right">最新</span>
    </div>
  )
}

type FutItem = {
  date: string
  contract: string
  net_position: number | null
  net_change?: number | null
  net_change_window?: number
  basis_pct: number | null
  annualized_pct: number | null
  days_to_expiry: number | null
  spot_close: number | null
  futures_close: number | null
}
type FutProduct = { product: string; name: string; latest: FutItem | null; items: FutItem[] }
type FuturesResp = { ok: boolean; products: FutProduct[]; stale?: boolean; lag_days?: number | null; caliber?: string }

export default function MarketFearGreedPage() {
  const [latest, setLatest] = useState<LatestResp | null>(null)
  const [seriesMap, setSeriesMap] = useState<Record<string, SeriesResp>>({})
  const [selected, setSelected] = useState<string>('000001')
  const [comp, setComp] = useState<CompResp | null>(null)
  const [lev, setLev] = useState<LeverageResp | null>(null)
  const [fut, setFut] = useState<FuturesResp | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setErr(null)
    try {
      const head = await fetchAPI<LatestResp>('/market/fear-greed/latest', { cacheMode: false })
      setLatest(head)
      const symbols = head.items.map((i) => i.symbol)
      const series = await Promise.all(
        symbols.map((s) =>
          fetchAPI<SeriesResp>(`/market/fear-greed/series?symbol=${s}&days=${SERIES_DAYS}`, { cacheMode: false }).catch(
            () => ({ symbol: s, name: s, count: 0, items: [] }) as SeriesResp,
          ),
        ),
      )
      const next: Record<string, SeriesResp> = {}
      series.forEach((r) => {
        next[r.symbol] = r
      })
      setSeriesMap(next)
      if (symbols.length && !symbols.includes(selected)) setSelected(symbols[0])
      // 杠杆资金激进度（两融）：与恐贪彼此独立，取不到不影响主读数
      setLev(await fetchAPI<LeverageResp>('/market/fear-greed/leverage', { cacheMode: false }).catch(() => null))
      // 股指期货净持仓+贴水：中金所盘后排名 + 新浪期货价，缺数据不影响恐贪主读数
      setFut(await fetchAPI<FuturesResp>('/market/fear-greed/futures?days=60', { cacheMode: false }).catch(() => null))
    } catch (e) {
      setErr(e instanceof Error ? e.message : '请求失败')
    } finally {
      setLoading(false)
    }
  }, [selected])

  useEffect(() => {
    void load()
    // 只在挂载时拉一次：selected 变化由下面单独请求拆解数据
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    let alive = true
    fetchAPI<CompResp>(`/market/fear-greed/components?symbol=${selected}`, { cacheMode: false })
      .then((r) => {
        if (alive) setComp(r)
      })
      .catch(() => {
        if (alive) setComp(null)
      })
    return () => {
      alive = false
    }
  }, [selected])

  const item = useMemo(() => latest?.items.find((i) => i.symbol === selected) ?? null, [latest, selected])
  const series = seriesMap[selected]?.items ?? []
  const today = todayCst()
  const selectedDate = item ? fgDateState(item, today) : null
  const itemDateNote = (it: FgItem) => {
    const ds = fgDateState(it, today)
    return ds.label === '历史（非当日）' ? `${ds.text} · 历史` : ds.text
  }

  return (
    <div className="page-container space-y-4">
      <PageHeader
        title="分指数恐贪"
        description="四只宽基指数的情绪读数：各自日K衍生 5 维，按过去 250 交易日滚动分位加权成 0-100。50=中性，越低越恐惧。仅供参考，不构成投资建议。"
        metadata={
          <>
            <span>基准日·{fmtDate(latest?.as_of)}</span>
            <span>窗口·{latest?.window ?? 250} 交易日</span>
            <span>来源·指数日K落库（index_daily）</span>
            {latest?.stale ? <span className="text-stock-down">数据滞后，非当日</span> : null}
          </>
        }
        actions={
          <button
            type="button"
            onClick={() => void load()}
            disabled={loading}
            className="inline-flex items-center gap-1.5 rounded-md bg-s2 px-2.5 py-1.5 text-[14px] text-foreground hover:bg-s3 disabled:opacity-60"
          >
            <RefreshCw className={cn('h-4 w-4', loading && 'animate-spin')} aria-hidden />
            {loading ? '刷新中…' : '刷新'}
          </button>
        }
      />

      {err ? (
        <p className="text-[14px] text-stock-down">
          读取失败：{err}
          <button type="button" className="ml-2 underline" onClick={() => void load()}>
            重试
          </button>
        </p>
      ) : null}

      {/* 读数行：一屏看四只，选中淡底，无描边 */}
      <section className="border-y border-border">
        <div className="grid grid-cols-2 md:grid-cols-4 md:divide-x divide-border">
          {(latest?.items ?? []).map((it) => {
            const active = it.symbol === selected
            const ds = fgDateState(it, today)
            return (
              <button
                key={it.symbol}
                type="button"
                onClick={() => setSelected(it.symbol)}
                aria-pressed={active}
                className={cn(
                  'flex flex-col items-start gap-0.5 px-3 py-3 text-left transition-colors',
                  active ? 'bg-s3' : 'hover:bg-s2',
                )}
              >
                <span className="text-xs text-muted-foreground" data-testid={`fg-item-date-${it.symbol}`}>
                  <span>{it.short}</span> · {ds.text}
                </span>
                {ds.label ? (
                  <span
                    className="text-xs text-amber-600 dark:text-amber-500"
                    data-testid={`fg-item-state-${it.symbol}`}
                  >
                    {ds.label}
                  </span>
                ) : null}
                <span className="font-mono text-[20px] leading-tight tabular-nums">{fmt1(it.value)}</span>
                <span className="text-xs text-muted-foreground">{it.regime ?? '无数据'}</span>
                <span className="font-mono text-xs tabular-nums text-muted-foreground">
                  {fmt2(it.close)}
                  {it.chg_pct === null ? '' : ` ${fmtSignedPct(it.chg_pct)}`}
                </span>
              </button>
            )
          })}
          {(latest?.items ?? []).length === 0 && !loading ? (
            <p className="col-span-full px-3 py-4 text-[14px] text-muted-foreground">接口未返回指数读数。</p>
          ) : null}
        </div>
      </section>

      {latest?.divergence ? (
        <p className="text-[14px] text-muted-foreground">
          强弱分化：最强 {fmt1(latest.divergence.max)} / 最弱 {fmt1(latest.divergence.min)}，极差{' '}
          <span className="font-mono tabular-nums text-foreground">{fmt1(latest.divergence.spread)}</span>
          （分位读数差，不是涨跌幅）。
        </p>
      ) : null}

      {/* 杠杆资金激进度（两融，T+1 披露） */}
      <section className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b border-border pb-3">
        <h2 className="text-[16px]">杠杆资金激进度</h2>
        <span className="font-mono text-[20px] leading-none tabular-nums">{fmt1(lev?.value)}</span>
        <span className="text-[14px] text-muted-foreground">{lev?.label ?? (lev?.reason ? '无数据' : '--')}</span>
        {typeof lev?.chg_n_pct === 'number' ? (
          <span className="font-mono text-[14px] tabular-nums text-muted-foreground">
            近 {lev.window} 日两融余额 {lev.chg_n_pct >= 0 ? '+' : ''}
            {safeFixed(lev.chg_n_pct, 2)}%
          </span>
        ) : null}
        {lev?.as_of ? (
          <span className="text-xs text-muted-foreground">
            基准日·{fmtDate(lev.as_of)}（两融 T+1 披露
            {typeof lev.lag_trading_days === 'number' ? `，滞后 ${lev.lag_trading_days} 个交易日` : ''}）
          </span>
        ) : null}
        {lev?.stale ? <span className="text-xs text-stock-down">序列已停更，读数非当前</span> : null}
        <span className="w-full text-xs text-muted-foreground">
          {lev?.reason ?? `口径：两融余额 ${lev?.window ?? 20} 交易日变化率，取过去 ${lev?.pct_window ?? 250} 个交易日变化率的分位（0-100）。`}
        </span>
      </section>

      {/* 股指期货 IH/IC/IM：前20会员净持仓 + 年化贴水（2026-12-10） */}
      <section className="flex flex-wrap items-baseline gap-x-5 gap-y-1 border-b border-border pb-3">
        <h2 className="text-[16px]">股指期货</h2>
        {fut?.products?.length ? (
          fut.products.map((p) => {
            const it = p.latest
            return (
              <span key={p.product} className="flex items-baseline gap-x-2 text-[14px]">
                <b className="text-foreground">{p.product}</b>
                <span className="text-muted-foreground">{p.name}</span>
                {it ? (
                  <>
                    <span>
                      净持仓{' '}
                      <b className="font-mono tabular-nums text-foreground">
                        {it.net_position == null ? '—' : it.net_position}
                      </b>
                      <span className="text-muted-foreground">手</span>
                    </span>
                    {typeof it.net_change === 'number' ? (
                      <span className={`font-mono tabular-nums ${it.net_change > 0 ? 'text-stock-up' : it.net_change < 0 ? 'text-stock-down' : 'text-muted-foreground'}`}>
                        {it.net_change > 0 ? '+' : ''}
                        {it.net_change}
                        <span className="text-muted-foreground">/{it.net_change_window ?? 20}日</span>
                      </span>
                    ) : null}
                    <span>
                      贴水{' '}
                      <b className="font-mono tabular-nums text-foreground">
                        {it.basis_pct == null ? '—' : `${safeFixed(it.basis_pct, 2)}%`}
                      </b>
                      {it.annualized_pct != null ? (
                        <span className="text-muted-foreground">（年化 {safeFixed(it.annualized_pct, 1)}%）</span>
                      ) : null}
                    </span>
                    <span className="text-muted-foreground">
                      {it.contract}
                      {it.days_to_expiry != null ? ` · 距到期 ${it.days_to_expiry} 天` : ''}
                    </span>
                  </>
                ) : (
                  <span className="text-muted-foreground">无数据</span>
                )}
              </span>
            )
          })
        ) : (
          <span className="text-[14px] text-muted-foreground">无数据（中金所排名盘后发布，尚未采集）</span>
        )}
        {fut?.stale ? <span className="text-xs text-stock-down">数据已停更（滞后 {fut.lag_days ?? '—'} 天）</span> : null}
        <span className="w-full text-xs text-muted-foreground">
          {fut?.caliber ??
            '净持仓=中金所前20会员 Σ持买单量−Σ持卖单量（当月合约，手；正=多头净持仓）；贴水=(现货−期货)/现货×100，正=贴水；年化=贴水×365/到期天数。'}
        </span>
      </section>

      {/* 主图 + 5 维拆解：左图右值，窄屏堆叠 */}
      <section className="grid gap-4 border-b border-border pb-4 lg:grid-cols-[1fr_320px]">
        <div className="min-w-0 space-y-2">
          <h2 className="text-[16px]">
            {item?.short ?? '--'} · 收盘与恐贪
            <span className="ml-2 text-xs font-normal text-muted-foreground">近 {SERIES_DAYS} 个交易日</span>
            {selectedDate ? (
              <span
                className={cn(
                  'ml-2 text-xs font-normal',
                  selectedDate.label ? 'text-amber-600 dark:text-amber-500' : 'text-muted-foreground',
                )}
                data-testid="fg-chart-date"
              >
                {selectedDate.text}
                {selectedDate.label ? ` · ${selectedDate.label}` : ''}
              </span>
            ) : null}
          </h2>
          {item?.reason ? <p className="text-[14px] text-muted-foreground">{item.reason}</p> : null}
          <CloseAndFgChart series={series} />
        </div>
        <div className="min-w-0 space-y-1">
          <h2 className="text-[16px]">
            5 维分位
            <span className="ml-2 text-xs font-normal text-muted-foreground">实心=最新，竖线=前一日</span>
          </h2>
          {(comp?.dims ?? []).length === 0 ? (
            <p className="text-[14px] text-muted-foreground">{comp?.reason ?? '拆解数据未返回。'}</p>
          ) : (
            <>
              <DimAxis />
              {(comp?.dims ?? []).map((d) => <DimBar key={d.key} dim={d} />)}
            </>
          )}
          {comp?.latest ? (
            <p className="pt-1 text-xs text-muted-foreground">
              最新 {fmtDate(comp.latest.trade_date)} · {fmt1(comp.latest.value)}（{comp.latest.regime ?? '--'}）
              {comp.prev ? ` ｜ 前一日 ${fmtDate(comp.prev.trade_date)} · ${fmt1(comp.prev.value)}` : ''}
            </p>
          ) : null}
        </div>
      </section>

      {/* 四指数对比：同轴多行，单色 */}
      <section className="space-y-1 border-b border-border pb-4">
        <h2 className="text-[16px]">
          四指数对比
          <span className="ml-2 text-xs font-normal text-muted-foreground">同一时间轴（近 {SERIES_DAYS} 日），虚线=50 中性</span>
        </h2>
        {(latest?.items ?? []).map((it, i) => (
          <FgSpark
            key={it.symbol}
            series={seriesMap[it.symbol]?.items ?? []}
            label={it.short}
            value={it.value}
            regime={it.regime}
            dateNote={itemDateNote(it)}
            showAxis={i === 0}
          />
        ))}
      </section>

      <section className="space-y-1 text-xs text-muted-foreground">
        <p>{latest?.caliber ?? '口径加载中…'}</p>
        <p>
          权重：{(latest?.weights ?? []).map((w) => `${w.label}${Math.round(w.weight * 100)}%`).join(' / ') || '--'}；
          窗口不足 {latest?.min_samples ?? 120} 个交易日不出数（显示 --），不补 0、不沿用前值。
        </p>
        {(latest?.items ?? [])
          .filter((i) => i.reason)
          .map((i) => (
            <p key={i.symbol}>
              {i.short}：{i.reason}
            </p>
          ))}
      </section>
    </div>
  )
}
