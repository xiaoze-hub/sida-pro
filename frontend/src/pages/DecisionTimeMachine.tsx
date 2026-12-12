import { useCallback, useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import { CalendarClock, ChevronLeft, ChevronRight, Loader2, Pause, Play, Search } from 'lucide-react'
import { useSearchParams } from 'react-router-dom'

import { fetchAPI } from '@sida/api'
import KlineChart from '@sida/biz-ui/components/KlineChart'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import PageHeader from '@/components/PageHeader'
import { safeFixed, safeInt, safePercent } from '@/lib/format'

/**
 * P3b 决策时光机 —— 历史逐日回放终端（2026-12-13）。
 *
 * 口径（页面只显示后端给的事实，不在这里重算）：
 *  - **严格隐藏未来**：`/api/time-machine/frame` 只返回可见时间 ≤ 回放日的行，未来行只给计数；
 *    主图 `/klines/{symbol}?as_of=` 同样截断，且不再自取任何"最新态"图层（未来函数）。
 *  - **当时可见 vs 回溯修订**：每行带 `state`（pit/recorded/current_state）与 `revised`；
 *    `recorded` = 只有写库时间可证，不等于当时一定可见；`current_state` = 持仓/观察池当前态，非 PIT。
 *  - **缺数据不补 0**：`available=false` + `missing_reason` 原样展示。
 *  - 四任务（看市场/找机会/管持仓/做复盘）切换的是**图层优先级与清单**，不是四套数据。
 *  - 本页只做复盘，不构成投资建议，不自动下单。
 */

type LayerItem = {
  id: string
  date: string
  at: string | null
  state: 'pit' | 'recorded' | 'current_state' | 'unknown'
  revised: boolean
  revised_at?: string | null
  label: string
  detail: string
  source: string
  caliber: string
  pit?: boolean
  kind?: string
  values?: Record<string, number | null>
  pnl_pct?: number | null
  cost_price?: number | null
}

type Layer = {
  pillar: string
  label: string
  priority: number
  available: boolean
  missing_reason: string
  items: LayerItem[]
  count: number
  pit_count: number
  recorded_count: number
  unknown_count: number
  hidden_future: number
  unprovable: number
  visible_policy: string
  note: string
  has_as_of_row?: boolean
  caveats?: string[]
  journal?: {
    available: boolean
    net_quantity: number | null
    buy_quantity: number | null
    sell_quantity: number | null
    trades: number
    reason: string
  }
  watchlist?: Array<{ symbol: string; name: string }>
  revision_check?: {
    checked: boolean
    as_of_close: number | null
    then_visible_close: number | null
    diff_pct: number | null
    changed: boolean | null
    note: string
  }
  bars?: Array<{ date: string; close: number | null }>
  future_bars?: number
}

type Alert = { id: string; level: 'risk' | 'warn' | 'info'; kind: string; text: string; evidence: Record<string, unknown> }
type ChecklistItem = { text: string; status: 'ok' | 'warn' | 'unknown'; detail: string }
type Task = { id: string; title: string; question: string; layers: string[]; layer_order: string[]; checklist: ChecklistItem[] }

type Frame = {
  version: string
  symbol: string
  code: string
  market: string
  as_of: string
  cutoff: string
  generated_at: string
  layers: Record<string, Layer>
  layer_order: string[]
  hidden_total: number
  unprovable_total: number
  alerts: Alert[]
  tasks: Task[]
  market_context: {
    available: boolean
    index: null | { date: string; name: string; close: number | null; prev_close: number | null; pct: number | null; ma5: number | null; ma20: number | null; bars_used: number }
    breadth: null | { date: string; limit_up: number; broken: number; break_rate_pct: number | null; max_streak: number; phase: string | null; source: string; caliber: string }
    notes: string[]
  }
  honesty: Record<string, string>
}

type Calendar = { symbol: string; days: string[]; count: number; first: string | null; last: string | null; basis: string; today: string }

type Marker = { date: string; label: string; tone: 'neutral'; source: string }

const DEFAULT_TASK = 'market'

function stateChip(state: string, revised: boolean) {
  if (revised) return <StatusChip tone="warning">回溯修订</StatusChip>
  if (state === 'pit') return <StatusChip tone="success">当时可见</StatusChip>
  if (state === 'recorded') return <StatusChip tone="neutral">写库可证</StatusChip>
  if (state === 'current_state') return <StatusChip tone="warning">当前态·非PIT</StatusChip>
  return <StatusChip tone="neutral">可见性未知</StatusChip>
}

function statusDot(status: string) {
  const cls =
    status === 'ok' ? 'bg-success' : status === 'warn' ? 'bg-role-opp' : 'bg-muted-foreground'
  return <span className={`mt-1.5 inline-block h-1.5 w-1.5 shrink-0 rounded-full ${cls}`} aria-hidden />
}

function layerShortLabel(pillar: string) {
  return { quote: '行情', signal: '信号', plan: '计划', event: '事件', capital: '资金', ai: 'AI', position: '持仓' }[pillar] || pillar
}

/** 每个图层最多取最近 6 条进图，避免一屏几十个记号把 K 线压住（K 线是主角）。 */
function buildMarkers(frame: Frame, task: Task): Marker[] {
  const out: Marker[] = []
  const seen = new Set<string>()
  const pillars = (task.layer_order.length ? task.layer_order : frame.layer_order).filter((p) => p !== 'quote')
  for (const pillar of pillars) {
    const layer = frame.layers[pillar]
    if (!layer) continue
    for (const item of layer.items.slice(-6)) {
      let text = ''
      if (pillar === 'signal') text = `信·${item.label}`.slice(0, 24)
      else if (pillar === 'plan') text = `计划·${item.label}`.slice(0, 24)
      else if (pillar === 'event') text = `事·${item.label}`.slice(0, 24)
      else if (pillar === 'ai') text = `AI·${item.label}`.slice(0, 24)
      else if (pillar === 'capital') {
        const net = item.values?.net_inflow
        text = net == null ? '资金·无数据' : `资金·${net > 0 ? '+' : ''}${safeInt(net / 10000)}万`
      } else if (pillar === 'position') text = `持仓·${item.label}`.slice(0, 24)
      if (!text) continue
      const key = `${item.date}|${text}`
      if (seen.has(key)) continue
      seen.add(key)
      out.push({ date: item.date, label: text, tone: 'neutral', source: item.source })
    }
  }
  return out.slice(-24)
}

export default function DecisionTimeMachinePage() {
  const [params, setParams] = useSearchParams()
  const symbol = (params.get('symbol') || '').trim()
  const asOf = (params.get('as_of') || '').trim()
  const taskId = params.get('task') || DEFAULT_TASK

  const [symbolInput, setSymbolInput] = useState(symbol)
  const [calendar, setCalendar] = useState<Calendar | null>(null)
  const [frame, setFrame] = useState<Frame | null>(null)
  const [state, setState] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle')
  const [message, setMessage] = useState('')
  const [playing, setPlaying] = useState(false)

  const patch = useCallback(
    (next: Record<string, string | null>) => {
      const merged = new URLSearchParams(params)
      for (const [k, v] of Object.entries(next)) {
        if (v === null || v === '') merged.delete(k)
        else merged.set(k, v)
      }
      setParams(merged, { replace: true })
    },
    [params, setParams],
  )

  // 日历：换标的就重取；没有 as_of 时默认落到最新一个已落库交易日
  useEffect(() => {
    if (!symbol) {
      setCalendar(null)
      return
    }
    let alive = true
    fetchAPI<Calendar>(`/time-machine/calendar?symbol=${encodeURIComponent(symbol)}&days=400`)
      .then((c) => {
        if (!alive) return
        setCalendar(c)
        if (!asOf && c.last) patch({ as_of: c.last })
      })
      .catch((e) => {
        if (!alive) return
        setCalendar(null)
        setMessage(e instanceof Error ? e.message : '回放日历读取失败')
      })
    return () => {
      alive = false
    }
  }, [symbol, asOf, patch])

  // 单帧
  useEffect(() => {
    if (!symbol || !asOf) {
      setFrame(null)
      setState('idle')
      return
    }
    let alive = true
    setState('loading')
    setMessage('')
    fetchAPI<Frame>(
      `/time-machine/frame?symbol=${encodeURIComponent(symbol)}&as_of=${encodeURIComponent(asOf)}&lookback=120&include_backfilled=1`,
    )
      .then((f) => {
        if (!alive) return
        setFrame(f)
        setState('ready')
      })
      .catch((e) => {
        if (!alive) return
        setFrame(null)
        setState('error')
        setMessage(e instanceof Error ? e.message : '回放帧装配失败')
      })
    return () => {
      alive = false
    }
  }, [symbol, asOf])

  const days = useMemo(() => calendar?.days || [], [calendar])
  const idx = days.indexOf(asOf)
  const canPrev = idx > 0
  const canNext = idx >= 0 && idx < days.length - 1

  const step = useCallback(
    (delta: number) => {
      if (idx < 0) return
      const next = days[idx + delta]
      if (next) patch({ as_of: next })
    },
    [days, idx, patch],
  )

  // 连播：只在有下一日时前进，到头自动停（不循环，避免把"未来又回到过去"混淆）
  useEffect(() => {
    if (!playing) return
    if (!canNext) {
      setPlaying(false)
      return
    }
    const t = window.setTimeout(() => step(1), 1400)
    return () => window.clearTimeout(t)
  }, [playing, canNext, step])

  const task: Task | undefined = useMemo(
    () => frame?.tasks.find((t) => t.id === taskId) || frame?.tasks[0],
    [frame, taskId],
  )

  const markers = useMemo(() => (frame && task ? buildMarkers(frame, task) : []), [frame, task])

  const costLines = useMemo(() => {
    const items = frame?.layers.position?.items || []
    return items
      .filter((i) => typeof i.cost_price === 'number' && i.cost_price > 0)
      .map((i) => ({ price: Number(i.cost_price), title: '当前成本(非PIT)' }))
  }, [frame])

  const onSubmit = (e: FormEvent) => {
    e.preventDefault()
    const next = symbolInput.trim().toUpperCase()
    if (!next) return
    patch({ symbol: next, as_of: null })
  }

  const orderedLayers = useMemo(() => {
    if (!frame) return []
    const order = task?.layer_order?.length ? task.layer_order : frame.layer_order
    const rank = new Map(order.map((p, i) => [p, i]))
    return [...Object.values(frame.layers)].sort(
      (a, b) => (rank.get(a.pillar) ?? 99) - (rank.get(b.pillar) ?? 99) || a.priority - b.priority,
    )
  }, [frame, task])

  return (
    <div className="mx-auto flex w-full max-w-[1600px] flex-col gap-3 px-1 py-3 md:px-2">
      <PageHeader
        title="决策时光机"
        description="回放某一天收盘时屏幕上真实可见的证据：未来已隐藏，回溯修订单独标注。四任务共用同一条时间轴。"
        metadata={
          frame ? (
            <>
              <StatusChip tone="neutral">回放日 {frame.as_of}</StatusChip>
              <StatusChip tone="neutral">截点 {frame.cutoff}</StatusChip>
              <StatusChip tone={frame.hidden_total > 0 ? 'warning' : 'neutral'}>
                隐藏未来 {frame.hidden_total} 条
              </StatusChip>
              <StatusChip tone={frame.unprovable_total > 0 ? 'warning' : 'neutral'}>
                可见性不可证 {frame.unprovable_total} 条
              </StatusChip>
              <span className="text-[12px] text-muted-foreground">装配于 {frame.generated_at}</span>
            </>
          ) : null
        }
        actions={
          <>
            <Button variant="ghost" size="sm" onClick={() => step(-1)} disabled={!canPrev} title="上一交易日">
              <ChevronLeft className="h-4 w-4" />
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setPlaying((p) => !p)}
              disabled={!days.length}
              title={playing ? '暂停' : '逐日播放'}
            >
              {playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
            </Button>
            <Button variant="ghost" size="sm" onClick={() => step(1)} disabled={!canNext} title="下一交易日">
              <ChevronRight className="h-4 w-4" />
            </Button>
          </>
        }
      />

      {/* 控制条：标的 + 日期。深链可直接分享 ?symbol=&as_of=&task= */}
      <form onSubmit={onSubmit} className="flex flex-wrap items-center gap-2 border-y border-border py-2">
        <label className="flex items-center gap-1.5 text-[12px] text-muted-foreground">
          标的
          <input
            value={symbolInput}
            onChange={(e) => setSymbolInput(e.target.value)}
            placeholder="600000"
            inputMode="numeric"
            className="h-8 w-28 rounded-md border border-border bg-background px-2 text-[12px] text-foreground"
            aria-label="标的代码"
          />
        </label>
        <Button type="submit" variant="secondary" size="sm">
          <Search className="mr-1 h-3.5 w-3.5" /> 载入
        </Button>
        <label className="flex items-center gap-1.5 text-[12px] text-muted-foreground">
          回放日
          <select
            value={asOf}
            onChange={(e) => patch({ as_of: e.target.value })}
            className="h-8 max-w-[180px] rounded-md border border-border bg-background px-2 text-[12px] text-foreground"
            aria-label="回放日"
            disabled={!days.length}
          >
            {!days.length && <option value="">暂无交易日</option>}
            {[...days].reverse().map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </label>
        {calendar && (
          <span className="text-[12px] text-muted-foreground">
            已落库 {calendar.count} 个交易日（{calendar.first} ~ {calendar.last}）· {calendar.basis}
          </span>
        )}
      </form>

      {!symbol && (
        <div className="flex min-h-[200px] flex-col items-center justify-center gap-2 border-y border-border py-10 text-[12px] text-muted-foreground">
          <CalendarClock className="h-5 w-5" />
          输入标的代码开始回放（示例 600000）。回放只读已落库日线，不联网补造历史。
        </div>
      )}

      {symbol && (
        <>
          {/* 主画布：K 线 ≥80% 屏宽（独占整行，无侧栏卡片压图） */}
          <section className="w-full md:-mr-8" aria-label="回放 K 线主画布">
            <KlineChart
              symbol={symbol}
              market="CN"
              asOf={asOf || undefined}
              height={540}
              initialDays={120}
              initialInterval="1d"
              layersVisible={{
                pattern: false,
                wyckoff: false,
                scenario: false,
                trendLine: false,
                niuxiong: false,
                explain: false,
                chan: false,
                annotation: false,
              }}
              gsSignals={[]}
              fundFlow={[]}
              events={[]}
              supportPressure={[]}
              activitySeries={[]}
              replayMarkers={markers}
              costLines={costLines}
            />
            <p className="mt-1 text-[12px] text-muted-foreground">
              图上只画回放帧里的证据记号（信号/计划/事件/资金/AI），不画任何"最新态"图层；
              记号只落在该日期真有日线的柱子上，周末/停牌不贴邻柱。
            </p>
          </section>

          {state === 'loading' && (
            <div className="flex items-center gap-2 border-y border-border py-3 text-[12px] text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" /> 正在装配 {asOf} 的回放帧…
            </div>
          )}
          {state === 'error' && (
            <div className="border-y border-destructive/40 py-3 text-[12px] text-destructive">
              回放帧读取失败：{message || '未知原因'}（未用其它来源猜测替代）
            </div>
          )}

          {frame && state === 'ready' && (
            <>
              {/* 市场上下文（看市场任务的第一屏事实） */}
              <section className="flex w-full flex-wrap items-center gap-x-5 gap-y-1 border-y border-border py-2 text-[12px]">
                <span className="text-muted-foreground">市场</span>
                {frame.market_context.index ? (
                  <span>
                    上证 {safeFixed(frame.market_context.index.close)} · 涨跌 {safePercent(frame.market_context.index.pct)} · MA5{' '}
                    {safeFixed(frame.market_context.index.ma5)} / MA20 {safeFixed(frame.market_context.index.ma20)}
                  </span>
                ) : (
                  <span className="text-muted-foreground">指数：无数据</span>
                )}
                {frame.market_context.breadth ? (
                  <span>
                    涨停 {safeInt(frame.market_context.breadth.limit_up)} / 炸板 {safeInt(frame.market_context.breadth.broken)} / 炸板率{' '}
                    {safePercent(frame.market_context.breadth.break_rate_pct)}（东财池口径，不含北交所）
                  </span>
                ) : (
                  <span className="text-muted-foreground">涨停宽度：无当日三池快照（不补 0）</span>
                )}
                <span className="text-muted-foreground">
                  资金快照 {frame.layers.capital?.has_as_of_row ? '有当日行' : '当日无行'}（TQ L2 口径，非逐笔方向）
                </span>
                {frame.market_context.notes.map((n) => (
                  <span key={n} className="text-[12px] text-muted-foreground">
                    {n}
                  </span>
                ))}
              </section>

              {/* 四任务 */}
              <nav className="flex flex-wrap items-center gap-1" aria-label="复盘任务">
                {frame.tasks.map((t) => (
                  <button
                    key={t.id}
                    type="button"
                    onClick={() => patch({ task: t.id })}
                    className={`rounded-md px-2.5 py-1 text-[12px] ${
                      t.id === task?.id ? 'bg-s3 text-foreground' : 'text-muted-foreground hover:bg-s2'
                    }`}
                    aria-pressed={t.id === task?.id}
                  >
                    {t.title}
                  </button>
                ))}
                {task && <span className="ml-2 text-[12px] text-muted-foreground">{task.question}</span>}
              </nav>

              {task && (
                <section className="grid w-full grid-cols-1 gap-x-6 gap-y-1 border-y border-border py-2 sm:grid-cols-2 xl:grid-cols-4">
                  {task.checklist.map((c) => (
                    <div key={c.text} className="flex gap-2 py-0.5 text-[12px]">
                      {statusDot(c.status)}
                      <div className="min-w-0">
                        <div className="truncate text-foreground">{c.text}</div>
                        <div className="text-[12px] text-muted-foreground">{c.detail}</div>
                      </div>
                    </div>
                  ))}
                </section>
              )}

              {/* 变化提醒 */}
              <section className="w-full border-b border-border pb-2">
                <h2 className="py-1 text-[14px] font-semibold">变化提醒（{frame.alerts.length}）</h2>
                {frame.alerts.length === 0 ? (
                  <p className="text-[12px] text-muted-foreground">回放日没有触发阈值的变化。</p>
                ) : (
                  <ul className="flex flex-col gap-1">
                    {frame.alerts.map((a) => (
                      <li key={a.id} className="flex items-start gap-2 text-[12px]">
                        <StatusChip tone={a.level === 'risk' ? 'danger' : a.level === 'warn' ? 'warning' : 'neutral'}>
                          {a.level === 'risk' ? '风险' : a.level === 'warn' ? '提醒' : '说明'}
                        </StatusChip>
                        <span className="min-w-0">{a.text}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              {/* 图层（按任务优先级排序，K 线永远第一） */}
              <section className="flex w-full flex-col">
                {orderedLayers.map((layer) => (
                  <article key={layer.pillar} className="border-b border-border py-2">
                    <header className="flex flex-wrap items-center gap-2 text-[12px]">
                      <span className="font-semibold">
                        {layerShortLabel(layer.pillar)} · {layer.label}
                      </span>
                      <span className="text-[12px] text-muted-foreground">优先级 {layer.priority}</span>
                      <StatusChip tone={layer.available ? 'neutral' : 'warning'}>
                        {layer.available ? `${layer.count} 条` : '无数据'}
                      </StatusChip>
                      <span className="text-[12px] text-muted-foreground">
                        当时可见 {layer.pit_count} · 写库可证 {layer.recorded_count} · 隐藏未来 {layer.hidden_future} ·
                        不可证 {layer.unprovable}
                      </span>
                    </header>
                    <p className="mt-0.5 text-[12px] text-muted-foreground">口径：{layer.visible_policy || '—'}</p>

                    {layer.pillar === 'capital' && layer.note && (
                      <p className="text-[12px] text-role-opp">{layer.note}</p>
                    )}
                    {layer.pillar === 'quote' && layer.revision_check && (
                      <p className={`text-[12px] ${layer.revision_check.changed ? 'text-role-opp' : 'text-muted-foreground'}`}>
                        价格口径：{layer.revision_check.note}
                      </p>
                    )}
                    {layer.pillar === 'position' && layer.journal && (
                      <p className="text-[12px] text-muted-foreground">
                        PIT 持仓（已授权交割单）：{layer.journal.reason}
                        {layer.journal.available
                          ? ` · 净 ${safeInt(layer.journal.net_quantity)} 股（买 ${safeInt(layer.journal.buy_quantity)} / 卖 ${safeInt(layer.journal.sell_quantity)}）`
                          : ''}
                      </p>
                    )}

                    {!layer.available ? (
                      <p className="py-1 text-[12px] text-muted-foreground">{layer.missing_reason || '无数据'}</p>
                    ) : (
                      <div className="mt-1 overflow-x-auto">
                        <table className="w-full min-w-[640px] border-collapse text-[12px]">
                          <thead>
                            <tr className="text-left text-[12px] text-muted-foreground">
                              <th className="py-1 pr-2 font-normal">日期</th>
                              <th className="py-1 pr-2 font-normal">内容</th>
                              <th className="py-1 pr-2 font-normal">说明</th>
                              <th className="py-1 pr-2 font-normal">可见性</th>
                              <th className="py-1 pr-2 font-normal">来源</th>
                            </tr>
                          </thead>
                          <tbody>
                            {layer.items.slice(-12).map((item) => (
                              <tr key={item.id} className="border-t border-border align-top">
                                <td className="whitespace-nowrap py-1 pr-2 tabular-nums">{item.date}</td>
                                <td className="max-w-[220px] py-1 pr-2">{item.label}</td>
                                <td className="max-w-[420px] py-1 pr-2 text-muted-foreground">{item.detail}</td>
                                <td className="whitespace-nowrap py-1 pr-2">{stateChip(item.state, item.revised)}</td>
                                <td className="max-w-[160px] py-1 pr-2 text-[12px] text-muted-foreground">{item.source}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                        {layer.items.length > 12 && (
                          <p className="pt-1 text-[12px] text-muted-foreground">
                            仅显示最近 12 条（本层共 {layer.items.length} 条）；更早的行不进图也不改写。
                          </p>
                        )}
                      </div>
                    )}
                    {layer.pillar === 'position' &&
                      (layer.watchlist?.length || layer.caveats?.length) && (
                        <div className="mt-1 flex flex-col gap-0.5 text-[12px] text-role-opp">
                          {layer.watchlist?.map((w) => (
                            <span key={w.symbol}>
                              观察池（当前态）：{w.name} {w.symbol}
                            </span>
                          ))}
                          {layer.caveats?.map((c) => <span key={c}>{c}</span>)}
                        </div>
                      )}
                  </article>
                ))}
              </section>

              {/* 诚实边界（原样来自后端） */}
              <footer className="w-full border-t border-border pt-2 text-[12px] text-muted-foreground">
                {Object.values(frame.honesty).filter(Boolean).map((line) => (
                  <p key={line}>{line}</p>
                ))}
                <p>本页只做历史复盘，不构成投资建议，不自动下单；缺数据一律写"无数据"，不以 0 或推断代替。</p>
              </footer>
            </>
          )}
        </>
      )}
    </div>
  )
}
