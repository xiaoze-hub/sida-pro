import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ChevronDown, Loader2, RefreshCw } from 'lucide-react'
import {
  decisionsApi,
  hypothesisEventLabel,
  hypothesisStatusLabel,
  type EvidenceEvent,
  type HypothesisItem,
  type HypothesisListResponse,
  type HypothesisTimelineResponse,
} from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'

/**
 * 决策账本 · 决策假设（P1a，2026-12-12）。
 *
 * 回答三件账本回答不了的事：
 *  ① 这条判断**第一次什么时候被谁看见**（首次证据 + 真实可见时间）；
 *  ② 之后**改过什么 / 什么时候作废**（只追加的修订/失效事件，不覆盖历史）；
 *  ③ 一条**尚未发生**的判断现在处于什么状态（待证/已确认/已失效/证据不足/已到期），
 *     正反证据各几条、期限是什么。
 *
 * 四条诚实边界（后端同口径，前端只透传）：
 *  ① `visible_state=unknown` → 显「时点未知」，**不拿写库时间冒充首见时间**；
 *  ② `binding_missing` 非空 → 显「缺少: 来源/快照/…」，不假装证据绑定齐全；
 *  ③ 没有证据不能确认/失效（后端会落 `证据不足`），页面不自己判断结论；
 *  ④ `unknown`（历史归属不可证）**单列隔离**，默认只给总数，展开也不并入统计。
 *
 * 本区块自取数、自降级：失败只在本区块提示 + 重试，不带垮页面其他区块。
 */

const STATUS_FILTERS: Array<{ value: string; label: string }> = [
  { value: '', label: '全部' },
  { value: 'open', label: '待证' },
  { value: 'confirmed', label: '已确认' },
  { value: 'invalidated', label: '已失效' },
  { value: 'insufficient', label: '证据不足' },
  { value: 'expired', label: '已到期' },
]

const STATUS_TONE: Record<string, 'neutral' | 'info' | 'success' | 'warning' | 'danger'> = {
  open: 'neutral',
  confirmed: 'success',
  invalidated: 'danger',
  insufficient: 'warning',
  expired: 'neutral',
}

const BINDING_LABEL: Record<string, string> = {
  source: '来源',
  visible_at: '可见时间',
  snapshot: '快照',
  algorithm: '算法',
  actor: '主体',
  run_id: '运行版本',
  pool_version: '候选池版本',
}

const EVENT_TONE: Record<string, 'neutral' | 'info' | 'success' | 'warning' | 'danger'> = {
  first_seen: 'info',
  revised: 'warning',
  support: 'success',
  counter: 'danger',
  confirmed: 'success',
  invalidated: 'danger',
  insufficient: 'warning',
  expired: 'neutral',
}

/** 紧凑日期 20261212 → 2026-12-12；不是 8 位数字就原样显示（不猜）。 */
function compactDay(v: string | null | undefined): string {
  const s = String(v ?? '').trim()
  if (s.length === 8 && /^\d{8}$/.test(s)) return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6)}`
  return s || '--'
}

/** 首次可见时间：null/unknown 一律「时点未知」，并说明不是「刚刚」。 */
function visibleText(item: HypothesisItem): { text: string; title: string } {
  if (item.first_seen_state === 'unknown' || !item.first_seen_at) {
    return {
      text: '时点未知',
      title: '首次可见时间不可证（历史/补录或未提供），没有拿写库时间冒充',
    }
  }
  if (item.first_seen_state === 'date_only') {
    return { text: `${item.first_seen_at}（仅日期）`, title: '只能证到日期，证不到具体时刻' }
  }
  return { text: item.first_seen_at, title: '首次可见时间（真实观察时刻）' }
}

function bindingMissingLabel(missing: string[] | undefined): string {
  if (!missing || missing.length === 0) return ''
  return missing.map((m) => BINDING_LABEL[m] ?? m).join('、')
}

function StatusChipFor({ status }: { status: string }) {
  return (
    <StatusChip tone={STATUS_TONE[status] ?? 'neutral'}>
      {hypothesisStatusLabel(status)}
    </StatusChip>
  )
}

function EvidenceBalance({ item }: { item: HypothesisItem }) {
  return (
    <span className="font-mono text-[12px]" title="正证据 / 反证据（事件条数，不含首次/修订/确认等元事件）">
      <span className={item.supporting > 0 ? 'text-stock-up' : 'text-muted-foreground'}>
        +{item.supporting}
      </span>
      <span className="mx-1 text-muted-foreground">/</span>
      <span className={item.counter > 0 ? 'text-stock-down' : 'text-muted-foreground'}>
        −{item.counter}
      </span>
    </span>
  )
}

function Timeline({ tl }: { tl: HypothesisTimelineResponse }) {
  if (!tl.available) {
    return <p className="text-[12px] text-muted-foreground">{tl.note || '证据日志未就绪'}</p>
  }
  if (!tl.hypothesis) {
    return <p className="text-[12px] text-muted-foreground">{tl.note || '未找到该假设'}</p>
  }
  if (!tl.events.length) {
    return <p className="text-[12px] text-muted-foreground">该假设还没有证据事件</p>
  }
  return (
    <ol className="mt-2 space-y-2" data-testid="hypothesis-timeline">
      {tl.events.map((ev: EvidenceEvent) => {
        const missing = bindingMissingLabel(ev.binding_missing)
        return (
          <li key={ev.id} className="border-t border-border pt-2 first:border-t-0 first:pt-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-[12px] text-muted-foreground">#{ev.seq}</span>
              <StatusChip tone={EVENT_TONE[ev.event_type] ?? 'neutral'}>
                {hypothesisEventLabel(ev.event_type)}
              </StatusChip>
              <span className="text-[12px]">
                {ev.visible_state === 'unknown' || !ev.visible_at ? (
                  <span className="text-muted-foreground" title="首次/该次可见时间不可证">
                    时点未知
                  </span>
                ) : (
                  <span className="font-mono">{ev.visible_at}</span>
                )}
              </span>
              <span className="text-[12px] text-muted-foreground">来源: {ev.source || '未提供'}</span>
              {ev.as_of ? (
                <span className="font-mono text-[12px] text-muted-foreground">
                  基准日 {compactDay(ev.as_of)}
                </span>
              ) : null}
            </div>
            {ev.reason ? (
              <p className="mt-1 text-[12px] leading-relaxed">{ev.reason}</p>
            ) : null}
            <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-[12px] text-muted-foreground">
              <span>主体: {ev.actor || '未提供'}</span>
              <span>算法: {ev.algorithm || '未提供'}</span>
              <span className="break-all">运行: {ev.run_id || '未提供'}</span>
              <span className="break-all">候选池: {ev.pool_version || '未提供'}</span>
              {missing ? <span className="text-role-opp">证据绑定缺少: {missing}</span> : null}
            </div>
            {ev.snapshot && Object.keys(ev.snapshot).length ? (
              <details className="mt-1">
                <summary className="cursor-pointer text-[12px] text-muted-foreground">
                  证据快照（{ev.snapshot_hash ? ev.snapshot_hash.slice(0, 12) : '无哈希'}）
                </summary>
                <pre className="mt-1 overflow-x-auto whitespace-pre-wrap break-words text-[12px] text-muted-foreground">
                  {JSON.stringify(ev.snapshot, null, 2)}
                </pre>
              </details>
            ) : (
              <p className="mt-1 text-[12px] text-muted-foreground">证据快照: 未提供（不可回放）</p>
            )}
          </li>
        )
      })}
    </ol>
  )
}

function HypothesisTable({
  items,
  selected,
  onSelect,
  onTrack,
  trackingKey,
}: {
  items: HypothesisItem[]
  selected: string | null
  onSelect: (item: HypothesisItem) => void
  onTrack: (item: HypothesisItem) => void
  trackingKey: string | null
}) {
  return (
    <div className="mt-2 overflow-x-auto">
      <table className="w-full text-left text-[12px]">
        <thead className="text-muted-foreground">
          <tr className="border-b border-border">
            <th className="py-1.5 pr-3 font-medium">标的 / 类型</th>
            <th className="py-1.5 pr-3 font-medium">状态</th>
            <th className="py-1.5 pr-3 font-medium" title="正证据 / 反证据">证据</th>
            <th className="py-1.5 pr-3 font-medium">首次可见</th>
            <th className="py-1.5 pr-3 font-medium">期限</th>
            <th className="py-1.5 pr-3 font-medium">运行 / 候选池</th>
            <th className="py-1.5 font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          {items.map((item) => {
            const vis = visibleText(item)
            const key = `${item.hypothesis_key}::${item.scope}`
            const isSelected = selected === key
            return (
              <tr key={key} className="border-b border-border align-top last:border-b-0">
                <td className="py-2 pr-3">
                  <button
                    type="button"
                    className="text-left hover:text-primary"
                    onClick={() => onSelect(item)}
                    aria-expanded={isSelected}
                    aria-label={`查看 ${item.symbol} 的假设与证据时间线`}
                  >
                    <span className="font-mono">{item.symbol}</span>
                    <span className="ml-2 text-muted-foreground">
                      {item.signal_kind}
                      {item.origin === 'ai' ? ' · AI' : item.origin === 'rule' ? ' · 规则' : ''}
                      {item.scope.startsWith('user:') ? ' · 本人跟踪' : ''}
                    </span>
                  </button>
                </td>
                <td className="py-2 pr-3" title={item.status_reason || undefined}>
                  <StatusChipFor status={item.status} />
                </td>
                <td className="py-2 pr-3"><EvidenceBalance item={item} /></td>
                <td className="py-2 pr-3" title={vis.title}>
                  <span className={item.first_seen_state === 'unknown' ? 'text-muted-foreground' : ''}>
                    {vis.text}
                  </span>
                </td>
                <td className="py-2 pr-3 font-mono">
                  {item.deadline ? item.deadline : <span className="text-muted-foreground">无期限</span>}
                </td>
                <td className="py-2 pr-3 text-muted-foreground">
                  <span title={item.run_id}>{item.run_id?.slice(0, 12) || '未提供'}</span>
                  {' / '}
                  <span title={item.pool_version}>{item.pool_version?.slice(0, 12) || '未提供'}</span>
                </td>
                <td className="py-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onSelect(item)}
                      aria-label={`展开证据时间线 ${item.symbol}`}
                    >
                      {isSelected ? '收起' : '时间线'}
                    </Button>
                    {item.scope === 'system' ? (
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={trackingKey === key}
                        onClick={() => onTrack(item)}
                      >
                        {trackingKey === key ? '跟踪中…' : '加入跟踪'}
                      </Button>
                    ) : null}
                  </div>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export default function DecisionHypothesisSection() {
  const [data, setData] = useState<HypothesisListResponse | null>(null)
  const [status, setStatus] = useState('')
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [selected, setSelected] = useState<string | null>(null)
  const [timeline, setTimeline] = useState<HypothesisTimelineResponse | null>(null)
  const [tlLoading, setTlLoading] = useState(false)
  const [trackingKey, setTrackingKey] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const timelineRequest = useRef(0)
  const listRequest = useRef(0)
  const [showUnknown, setShowUnknown] = useState(false)

  const load = useCallback(
    async (st = status, includeUnknown = showUnknown) => {
      const request = ++listRequest.current
      setLoading(true)
      setErr(null)
      try {
        const result = await decisionsApi.hypotheses({ status: st || undefined, includeUnknown, limit: 100 })
        if (request === listRequest.current) setData(result)
      } catch (e) {
        if (request === listRequest.current) setErr(e instanceof Error ? e.message : '决策假设加载失败')
      } finally {
        if (request === listRequest.current) setLoading(false)
      }
    },
    [status, showUnknown],
  )

  useEffect(() => {
    void load()
    // 只在挂载时取一次；筛选/展开走显式交互
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const summary = data?.summary
  const chips = useMemo(() => {
    const by = summary?.by_status ?? {}
    return STATUS_FILTERS.filter((f) => f.value).map((f) => ({
      ...f,
      n: by[f.value] ?? 0,
    }))
  }, [summary])

  const pick = async (item: HypothesisItem) => {
    const key = `${item.hypothesis_key}::${item.scope}`
    const request = ++timelineRequest.current
    if (selected === key) {
      setSelected(null)
      setTimeline(null)
      return
    }
    setSelected(key)
    setTimeline(null)
    setTlLoading(true)
    try {
      const tl = await decisionsApi.hypothesisTimeline(item.hypothesis_key, item.scope)
      if (request === timelineRequest.current) setTimeline(tl)
    } catch (e) {
      if (request !== timelineRequest.current) return
      setTimeline({
        available: false,
        hypothesis: null,
        events: [],
        note: e instanceof Error ? e.message : '证据时间线加载失败',
      })
    } finally {
      if (request === timelineRequest.current) setTlLoading(false)
    }
  }

  const track = async (item: HypothesisItem) => {
    const key = `${item.hypothesis_key}::${item.scope}`
    setTrackingKey(key)
    setNotice(null)
    try {
      const out = await decisionsApi.trackHypothesis({
        signal_kind: item.signal_kind,
        source_revision: item.revision,
        symbol: item.symbol,
        trade_date: item.trade_date,
        deadline: item.deadline ?? undefined,
        reason: '页面加入跟踪',
      })
      setNotice(
        out.deduped
          ? `已在跟踪 ${item.symbol}（重复点击不重复记账）`
          : `已加入跟踪 ${item.symbol}（本人 scope，独立于系统账本）`,
      )
      await load()
    } catch (e) {
      setNotice(e instanceof Error ? e.message : '加入跟踪失败')
    } finally {
      setTrackingKey(null)
    }
  }

  const selectedItem = useMemo(() => {
    if (!selected || !data) return null
    return data.items.find((it) => `${it.hypothesis_key}::${it.scope}` === selected) ?? null
  }, [selected, data])

  return (
    <section className="analysis-section" data-testid="decision-hypotheses">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-[16px] font-semibold">决策假设（首次证据 · 只追加）</h2>
          <p className="mt-0.5 text-[12px] text-muted-foreground">
            每条判断保留首次可见时间、修订与失效证据；正反证据分列，没有证据不能确认/失效。
            历史归属不可证的行单列隔离，不并入本人或系统统计。
          </p>
        </div>
        <Button
          variant="ghost"
          size="sm"
          onClick={() => void load()}
          disabled={loading}
          aria-label="刷新决策假设"
        >
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
          <span className="ml-1">刷新</span>
        </Button>
      </div>

      {err ? (
        <div className="mt-3 flex flex-wrap items-center gap-3 text-[12px] text-role-opp">
          <span>{err}</span>
          <Button variant="outline" size="sm" onClick={() => void load()}>重试</Button>
        </div>
      ) : null}

      {data && !data.available ? (
        <p className="mt-3 text-[12px] text-muted-foreground">
          {data.note || '证据日志未建表（迁移 261 未跑）'}
        </p>
      ) : null}

      {summary ? (
        <div className="mt-3 flex flex-wrap items-center gap-2" data-testid="hypothesis-summary">
          {chips.map((c) => (
            <StatusChip key={c.value} tone={STATUS_TONE[c.value] ?? 'neutral'}>
              {c.label} {c.n}
            </StatusChip>
          ))}
          <StatusChip tone="warning" className="ml-1">
            历史未归属 {summary.unknown_total}（隔离）
          </StatusChip>
        </div>
      ) : null}

      <div className="mt-3 flex flex-wrap items-center gap-2" role="group" aria-label="按状态筛选决策假设">
        {STATUS_FILTERS.map((f) => (
          <Button
            key={f.value || 'all'}
            variant={status === f.value ? 'outline' : 'ghost'}
            size="sm"
            aria-pressed={status === f.value}
            onClick={() => {
              setStatus(f.value)
              setSelected(null)
              setTimeline(null)
              void load(f.value)
            }}
          >
            {f.label}
          </Button>
        ))}
      </div>

      {notice ? <p className="mt-2 text-[12px] text-muted-foreground">{notice}</p> : null}

      {loading && !data ? (
        <p className="mt-3 flex items-center gap-2 text-[12px] text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" /> 正在加载决策假设…
        </p>
      ) : null}

      {data && data.items.length === 0 && !loading ? (
        <p className="mt-3 text-[12px] text-muted-foreground">
          暂无符合条件的假设（不是“没有证据”的替代结论，只是当前筛选下没有记录）。
        </p>
      ) : null}

      {data && data.items.length > 0 ? (
        <HypothesisTable
          items={data.items}
          selected={selected}
          onSelect={(it) => void pick(it)}
          onTrack={(it) => void track(it)}
          trackingKey={trackingKey}
        />
      ) : null}

      {selectedItem ? (
        <div className="mt-3 border-t border-border pt-3" data-testid="hypothesis-detail">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[14px] font-medium">
              {selectedItem.symbol} · {selectedItem.signal_kind}
            </span>
            <StatusChipFor status={selectedItem.status} />
            <EvidenceBalance item={selectedItem} />
            <span className="text-[12px] text-muted-foreground">
              修订 {selectedItem.revision} 次 · 事件 {selectedItem.event_count} 条
            </span>
            {selectedItem.status_reason ? (
              <span className="text-[12px] text-muted-foreground">状态说明: {selectedItem.status_reason}</span>
            ) : null}
          </div>
          {tlLoading ? (
            <p className="mt-2 flex items-center gap-2 text-[12px] text-muted-foreground">
              <Loader2 className="h-3.5 w-3.5 animate-spin" /> 正在加载证据时间线…
            </p>
          ) : timeline ? (
            <Timeline tl={timeline} />
          ) : null}
        </div>
      ) : null}

      {/* 历史未知隔离：默认只给总数；展开才取明细，且不并入上面的列表/统计。
          注意：这里**不控制** details 的 open（受控 open 会和原生 toggle 互相打架，
          导致点了又自动收回）；展开态只用于触发 include_unknown=true 的数据加载。 */}
      <details
        className="mt-4"
        onToggle={(e) => {
          const open = (e.currentTarget as HTMLDetailsElement).open
          setShowUnknown(open)
          if (open) void load(status, true)
        }}
      >
        <summary className="cursor-pointer select-none text-[12px] text-muted-foreground hover:text-foreground">
          历史未归属的证据（隔离，不计入任何账号/系统统计）· {data?.unknown.total ?? 0} 条
          <ChevronDown className="ml-1 inline h-3 w-3" />
        </summary>
        <p className="mt-2 text-[12px] text-muted-foreground">
          {data?.unknown.note ||
            '历史归属不可证的行单独隔离展示，不并入本人或系统统计，也不作为个人成绩。'}
        </p>
        {showUnknown && data?.unknown.items.length ? (
          <ul className="mt-2 space-y-1 text-[12px]">
            {data.unknown.items.map((it) => (
              <li key={`${it.hypothesis_key}::${it.scope}`} className="border-t border-border pt-1 first:border-t-0 first:pt-0">
                <span className="font-mono">{it.symbol}</span>
                <span className="ml-2 text-muted-foreground">{it.signal_kind} · {compactDay(it.trade_date)}</span>
                <span className="ml-2">{hypothesisStatusLabel(it.status)}</span>
                <span className="ml-2 text-muted-foreground">首次可见: {visibleText(it).text}</span>
              </li>
            ))}
          </ul>
        ) : null}
      </details>
    </section>
  )
}
