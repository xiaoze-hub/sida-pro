import { useCallback, useEffect, useMemo, useState } from 'react'
import { ChevronDown, Loader2, RefreshCw } from 'lucide-react'
import { decisionsApi, type SignalBaselineItem, type SignalBaselineResponse } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { safeFixed, safePercent } from '@/lib/format'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'

/** 系统信号的日配对结果；名单、名额、首见不齐时只展开缺口和市场背景。 */
const COHORT_ORDER = ['verified', 'recorded_same_day', 'unverified'] as const
const COHORT_HINT: Record<string, string> = {
  verified: '系统原版首见可核验。只有冻结名单和名额也一致的交易日，才计算增量。',
  recorded_same_day: '账本同日留痕、但首次可见时刻未证 —— 隔离参考，不并入结论',
  unverified: '历史未验证（归属/可见时点不可证）—— 隔离，仅作背景',
}

function pct(v: number | null | undefined): string {
  return safePercent(v, 2, true)
}

function pp(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '--'
  return `${v > 0 ? '+' : ''}${safeFixed(v, 2)}pp`
}

function toneFor(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v) || v === 0) return 'text-muted-foreground'
  return v > 0 ? 'text-stock-up' : 'text-stock-down'
}

function crossZero(ci: [number | null, number | null] | undefined): boolean {
  if (!ci || ci[0] === null || ci[1] === null) return false
  return ci[0] <= 0 && ci[1] >= 0
}

function ciText(ci: [number | null, number | null] | undefined): string {
  if (!ci || ci[0] === null || ci[1] === null) return '区间不足'
  return `[${safeFixed(ci[0], 2)}, ${safeFixed(ci[1], 2)}]`
}

function Row({ item }: { item: SignalBaselineItem }) {
  const [open, setOpen] = useState(false)
  const match = item.match
  const isolated = item.cohort !== 'verified' || !match || !match.paired_slots || !item.n_days
  const insufficient = isolated || item.insufficient
  const ex = insufficient ? undefined : item.exec
  const gr = insufficient ? undefined : item.gross
  const ciCross = crossZero(ex?.excess_ret_ci)
  return (
    <>
      <tr className="border-b border-border align-top last:border-b-0">
        <td className="py-2 pr-3">
          <div className="flex items-center gap-2">
            <span className="font-medium">{item.signal_kind}</span>
            <span className="text-[12px] text-muted-foreground">{item.category_label ?? item.category}</span>
          </div>
          <div className="mt-0.5 text-[12px] text-muted-foreground">
            T+{item.horizon} · 账本 {item.n_rows ?? '--'} 行 · 配对交易日 {item.n_days}
          </div>
          <div className="mt-1 text-[12px] text-muted-foreground">
            配对名额 {match?.paired_slots ?? '--'}/{match?.planned_slots ?? '--'}
            {match?.unverified_days ? ` · 不可核验 ${match.unverified_days} 日` : ''}
          </div>
          <div className="mt-1 text-[12px] text-muted-foreground">
            信号未知 {item.tradability.unknown}
            {item.tradability.untradable_entry > 0
              ? ` · 买不进 ${item.tradability.untradable_entry}`
              : ''}
            {item.tradability.untradable_exit > 0
              ? ` · 卖不出 ${item.tradability.untradable_exit}`
              : ''}
            {match && ` · 对照未知 ${match.control_unknown}`}
            {match?.control_entry ? ` · 对照买不进 ${match.control_entry}` : ''}
            {match?.control_exit ? ` · 对照卖不出 ${match.control_exit}` : ''}
          </div>
        </td>
        <td className="py-2 pr-3 text-right tabular-nums">{pct(ex?.avg_ret_pct)}</td>
        <td className="py-2 pr-3 text-right tabular-nums text-muted-foreground">
          {pct(ex?.baseline_avg_ret_pct)}
        </td>
        <td className={`py-2 pr-3 text-right font-medium tabular-nums ${toneFor(ex?.excess_ret_pct)}`}>
          {pct(ex?.excess_ret_pct)}
          <div className="text-[12px] font-normal text-muted-foreground">
            {insufficient ? '样本不足' : `95% ${ciText(ex?.excess_ret_ci)}`}
            {!insufficient && ciCross ? ' · 跨 0' : ''}
          </div>
        </td>
        <td className={`py-2 pr-3 text-right tabular-nums ${toneFor(ex?.excess_win_pp)}`}>
          {pp(ex?.excess_win_pp)}
          <div className="text-[12px] text-muted-foreground">
            {insufficient ? '--' : `95% ${ciText(ex?.excess_win_ci)}`}
          </div>
        </td>
        <td className="py-2 pr-3 text-right tabular-nums text-muted-foreground">
          {pct(ex?.mae_pct)}
          <div className="text-[12px]">基准 {pct(ex?.baseline_mae_pct)}</div>
        </td>
        <td className="py-2 pr-3 text-right">
          <button
            type="button"
            className="inline-flex min-h-8 items-center gap-1 text-[12px] text-muted-foreground hover:text-primary"
            onClick={() => setOpen((v) => !v)}
            aria-expanded={open}
            aria-label={`展开 ${item.signal_kind} T+${item.horizon} 的分层与环境口径`}
          >
            分层
            <ChevronDown className={`h-3 w-3 transition-transform ${open ? 'rotate-180' : ''}`} />
          </button>
        </td>
      </tr>
      {open && (
        <tr className="border-b border-border bg-s1">
          <td colSpan={7} className="px-3 py-3">
            <div className="grid gap-3 md:grid-cols-2">
              <div>
                <p className="text-[12px] font-medium">账本口径（信号日收盘 → 第 n 根收盘）</p>
                <p className="mt-1 text-[12px] text-muted-foreground">
                  信号 {pct(gr?.avg_ret_pct)} ｜ 同日同池 {pct(gr?.baseline_avg_ret_pct)} ｜ 增量{' '}
                  <span className={toneFor(gr?.excess_ret_pct)}>{pct(gr?.excess_ret_pct)}</span> ｜{' '}
                  信号有行情 {item.gross.n ?? '--'} 行 / 配对 {item.gross.n_days ?? '--'} 日
                </p>
                <p className="mt-1 text-[12px] text-muted-foreground">
                  胜率增量 <span className={toneFor(gr?.excess_win_pp)}>{pp(gr?.excess_win_pp)}</span>
                  （信号 {pct(gr?.win_rate == null ? null : gr.win_rate * 100)} vs 基准{' '}
                  {pct(gr?.baseline_win_rate == null ? null : gr.baseline_win_rate * 100)}）
                </p>
              </div>
              <div>
                <p className="text-[12px] font-medium">市场参考（不参与配对）</p>
                <p className="mt-1 text-[12px] text-muted-foreground">
                  市场参考毛收益 {pct(item.market_reference?.gross_avg_ret_pct)} · 有行情 {item.market_reference?.n_days ?? '--'} 日
                </p>
                <p className="mt-2 text-[12px] font-medium">成本口径</p>
                <p className="mt-1 text-[12px] text-muted-foreground">
                  往返成本 {safeFixed(item.cost_bps, 1)}bp（滑点 5bp×2 + 佣金 2.5bp×2 + 卖出印花税
                  5bp 为默认假设）。仅模拟持有收益，GS 买卖点不代表多空策略。
                </p>
              </div>
            </div>
            <div className="mt-3">
              <p className="text-[12px] font-medium">环境分层（同一配对口径，各层单独重算）</p>
              {item.strata.length === 0 ? (
                <p className="mt-1 text-[12px] text-muted-foreground">无可分层样本</p>
              ) : (
                <div className="mt-1 flex flex-wrap gap-2">
                  {item.strata.map((s) => (
                    <StatusChip
                      key={`${s.dimension}-${s.key}`}
                      tone="neutral"
                    >
                      {`${s.dimension === 'regime' ? '情绪' : '大盘'}·${s.label} ${
                        isolated || s.insufficient ? '样本不足' : pct(s.excess_ret_pct)
                      }（${s.n_rows} 行/${s.n_days} 日）`}
                    </StatusChip>
                  ))}
                </div>
              )}
            </div>
            {item.note && <p className="mt-3 text-[12px] text-muted-foreground">{item.note}</p>}
          </td>
        </tr>
      )}
    </>
  )
}

export default function SignalBaselineSection() {
  const [data, setData] = useState<SignalBaselineResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [cohort, setCohort] = useState<string>('verified')

  const load = useCallback(async () => {
    setLoading(true)
    setErr(null)
    try {
      const next = await decisionsApi.signalBaseline()
      if (!next.available && next.reason?.match(/失败|库异常|缺少冻结/)) throw new Error(next.reason)
      setData(next)
    } catch (e) {
      setErr(e instanceof Error ? e.message : '同池基准加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const available = data?.available === true
  const items = useMemo(
    () => (available ? (data?.items ?? []).filter((it) => it.cohort === cohort) : []),
    [available, data, cohort],
  )
  const cohortCounts = data?.cohorts ?? {}
  const cohortLabel =
    data?.cohort_labels?.[cohort] ??
    { verified: '严格可见', recorded_same_day: '同日留痕', unverified: '历史未验证' }[cohort] ??
    cohort

  return (
    <details className="analysis-section" data-testid="signal-baseline" open>
      <summary className="cursor-pointer list-none">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-[16px] font-semibold">同池量化对照（增量）</h2>
          <span className="text-[12px] text-muted-foreground">
            {available
              ? `快照 ${data?.as_of_date ?? '--'} · 窗口内行情覆盖 ${data?.universe_size ?? '--'} 只 · 成本 ${safeFixed(
                  data?.cost_bps,
                  1,
                )}bp`
              : '同日 · 同池 · 等权 · 同期'}
          </span>
        </div>
      </summary>

      <div className="mt-4 border-t border-border pt-4">
        <p className="text-[12px] leading-relaxed text-muted-foreground">
          TQ 前复权日线 · 同日冻结候选池，按信号名额等额抽取未入选标的。缺一只就不计该组当日收益，不补位。
          每个交易日一票，95% 区间按交易日重采样。次日开盘模拟买入，按 T+1 最早在买入次日收盘卖出，已扣往返成本。
          历史 ST 和涨跌停价未核实；可能排队记未知，其中逆向一字另标模拟买不进或卖不出。样本不足显示 --。
        </p>
        {available && (
          <Button size="sm" variant="ghost" disabled={loading} onClick={() => void load()}>
            <RefreshCw className="mr-1 h-3 w-3" /> 重读快照
          </Button>
        )}

        {loading && (
          <p className="mt-3 flex items-center gap-2 text-[14px] text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> 加载同池基准…
          </p>
        )}

        {!loading && err && (
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <p className="text-[14px] text-red-500">{available ? '快照更新失败，保留上次结果' : '同池基准加载失败'}：{err}</p>
            {!available && <Button size="sm" variant="outline" onClick={() => void load()}>
              <RefreshCw className="mr-1 h-3 w-3" /> 重试
            </Button>}
          </div>
        )}

        {!loading && !err && data && !available && (
          <p className="mt-3 text-[14px] text-muted-foreground">
            暂无快照：{data.reason ?? '未生成'}（空即空，不补造；交易日 18:50 自动刷新）。
          </p>
        )}

        {available && (
          <>
            <div className="mt-3 flex flex-wrap gap-2" role="tablist" aria-label="可见性分档">
              {COHORT_ORDER.map((c) => {
                const n = cohortCounts[c] ?? '--'
                const active = c === cohort
                return (
                  <button
                    key={c}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setCohort(c)}
                    className={`rounded-md border px-3 py-1.5 text-[12px] ${
                      active
                        ? 'border-border bg-s2 font-medium'
                        : 'border-transparent bg-transparent text-muted-foreground hover:bg-s1'
                    }`}
                    title={COHORT_HINT[c]}
                  >
                    {data?.cohort_labels?.[c] ?? c}（{n}）
                  </button>
                )
              })}
            </div>
            <p className="mt-2 text-[12px] text-muted-foreground">{COHORT_HINT[cohort]}</p>

            {items.length === 0 ? (
              <p className="mt-3 text-[14px] text-muted-foreground">
                「{cohortLabel}」档暂无样本
                {cohort === 'verified'
                  ? ' —— 严格可见样本不足时不下结论；可切换「同日留痕 / 历史未验证」查看隔离参考。'
                  : '。'}
              </p>
            ) : (
              <div className="mt-3 overflow-x-auto">
                <table className="w-full min-w-[760px] text-left text-[12px]">
                  <thead className="text-muted-foreground">
                    <tr className="border-b border-border">
                      <th className="py-1.5 pr-3 font-medium">信号 / 持有期</th>
                      <th className="py-1.5 pr-3 text-right font-medium" title="可执行口径, 已扣成本">
                        信号均值
                      </th>
                      <th className="py-1.5 pr-3 text-right font-medium">同日同池基准</th>
                      <th className="py-1.5 pr-3 text-right font-medium" title="信号均值 − 同日同池基准, 单位 %">
                        收益增量
                      </th>
                      <th className="py-1.5 pr-3 text-right font-medium">胜率增量</th>
                      <th className="py-1.5 pr-3 text-right font-medium" title="期内最大不利波动(相对买入价)">
                        最大不利
                      </th>
                      <th className="py-1.5 pr-3 text-right font-medium">分层</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((it) => (
                      <Row key={`${it.cohort}-${it.signal_kind}-${it.horizon}`} item={it} />
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {data?.note && (
              <p className="mt-2 text-[12px] text-muted-foreground">{data.note}</p>
            )}
          </>
        )}
      </div>
    </details>
  )
}
