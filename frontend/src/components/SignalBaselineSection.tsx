import { useCallback, useEffect, useMemo, useState } from 'react'
import { ChevronDown, Loader2, RefreshCw } from 'lucide-react'
import { decisionsApi, type SignalBaselineItem, type SignalBaselineResponse } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { safeFixed, safePercent } from '@/lib/format'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'

/**
 * 决策账本 · 同池量化对照（P2a，2026-12-12）。
 *
 * 回答一个问题：**信号赚的钱，是不是本来就要涨？**
 * 裸胜率在牛市里人人 70%、熊市里人人 20%，所以这里把每个信号和
 * 「同一天 · 同一个可成交池 · 等权 · 同一持有期」的基准逐日配对，只显示**增量**。
 *
 * 三条诚实边界（后端同口径，前端只透传）：
 *  ① 三档 cohort 分行展示，**永不合并**：严格可见（主结论）/ 同日留痕（可见时刻未证）/
 *     历史未验证（隔离）；没有严格可见样本时明确写「暂不结论」，不拿历史行冒充。
 *  ② 样本不足（信号行 < 30 或配对交易日 < 20）→ 全部显 `--`，不显示半成品数字。
 *  ③ 增量与 95% 区间只取后端值（交易日聚类 bootstrap），前端不自己算、
 *     也不把区间跨 0 的增量说成「有效」；涨跌停不可成交与未知样本单列，不折进均值。
 */

const COHORT_ORDER = ['verified', 'recorded_same_day', 'unverified'] as const
const COHORT_HINT: Record<string, string> = {
  verified: '有首次可见证据且不晚于信号日 —— 唯一可作为结论的样本',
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
  return v > 0 ? 'text-emerald-600' : 'text-red-500'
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
  const insufficient = item.insufficient
  const ex = item.exec
  const gr = item.gross
  const ciCross = crossZero(ex.excess_ret_ci)
  return (
    <>
      <tr className="border-b border-border align-top last:border-b-0">
        <td className="py-2 pr-3">
          <div className="flex items-center gap-2">
            <span className="font-medium">{item.signal_kind}</span>
            <span className="text-[12px] text-muted-foreground">{item.category}</span>
          </div>
          <div className="mt-0.5 text-[12px] text-muted-foreground">
            T+{item.horizon} · 可执行样本 {item.n_signal} · 配对交易日 {item.n_days}
            {item.tradability.untradable_entry > 0
              ? ` · 买不进 ${item.tradability.untradable_entry}`
              : ''}
            {item.tradability.untradable_exit > 0
              ? ` · 卖不出 ${item.tradability.untradable_exit}`
              : ''}
            {item.tradability.unknown > 0 ? ` · 未知 ${item.tradability.unknown}` : ''}
          </div>
        </td>
        <td className="py-2 pr-3 text-right tabular-nums">{pct(ex.avg_ret_pct)}</td>
        <td className="py-2 pr-3 text-right tabular-nums text-muted-foreground">
          {pct(ex.baseline_avg_ret_pct)}
        </td>
        <td className={`py-2 pr-3 text-right font-medium tabular-nums ${toneFor(ex.excess_ret_pct)}`}>
          {pct(ex.excess_ret_pct)}
          <div className="text-[12px] font-normal text-muted-foreground">
            {insufficient ? '样本不足' : `95% ${ciText(ex.excess_ret_ci)}`}
            {!insufficient && ciCross ? ' · 跨 0' : ''}
          </div>
        </td>
        <td className={`py-2 pr-3 text-right tabular-nums ${toneFor(ex.excess_win_pp)}`}>
          {pp(ex.excess_win_pp)}
          <div className="text-[12px] text-muted-foreground">
            {insufficient ? '--' : `95% ${ciText(ex.excess_win_ci)}`}
          </div>
        </td>
        <td className="py-2 pr-3 text-right tabular-nums text-muted-foreground">
          {pct(ex.mae_pct)}
          <div className="text-[12px]">基准 {pct(ex.baseline_mae_pct)}</div>
        </td>
        <td className="py-2 pr-3 text-right">
          <button
            type="button"
            className="inline-flex items-center gap-1 text-[12px] text-muted-foreground hover:text-primary"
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
                  信号 {pct(gr.avg_ret_pct)} ｜ 同日同池 {pct(gr.baseline_avg_ret_pct)} ｜ 增量{' '}
                  <span className={toneFor(gr.excess_ret_pct)}>{pct(gr.excess_ret_pct)}</span> ｜{' '}
                  {gr.n} 行{gr.n_days ? ` / ${gr.n_days} 日` : ''}
                </p>
                <p className="mt-1 text-[12px] text-muted-foreground">
                  胜率增量 <span className={toneFor(gr.excess_win_pp)}>{pp(gr.excess_win_pp)}</span>
                  （信号 {pct((gr.win_rate ?? 0) * 100)} vs 基准{' '}
                  {pct((gr.baseline_win_rate ?? 0) * 100)}）
                </p>
              </div>
              <div>
                <p className="text-[12px] font-medium">成本口径</p>
                <p className="mt-1 text-[12px] text-muted-foreground">
                  往返成本 {safeFixed(item.cost_bps, 1)}bp（滑点 5bp×2 + 佣金 2.5bp×2 + 卖出印花税
                  5bp）；exec 已扣成本并剔除一字涨停买不进 / 一字跌停卖不出。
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
                      tone={s.insufficient ? 'neutral' : (s.excess_ret_pct ?? 0) > 0 ? 'success' : 'danger'}
                    >
                      {`${s.dimension === 'regime' ? '情绪' : '大盘'}·${s.label} ${
                        s.insufficient ? '样本不足' : pct(s.excess_ret_pct)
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
      setData(await decisionsApi.signalBaseline())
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
              ? `快照 ${data?.as_of_date ?? '--'} · 池 ${data?.universe_size ?? 0} 只 · 成本 ${safeFixed(
                  data?.cost_bps,
                  1,
                )}bp`
              : '同日 · 同池 · 等权 · 同期'}
          </span>
        </div>
      </summary>

      <div className="mt-4 border-t border-border pt-4">
        <p className="text-[12px] leading-relaxed text-muted-foreground">
          增量 = 信号日均值 − <strong>同一天、同一个可成交池、等权、同一持有期</strong>的基准日均值；
          每个交易日一票（先日均再日间平均）。95% 区间按<strong>交易日聚类</strong> bootstrap 得出，
          不是按样本条数算的标准误。exec 口径为「次日开盘买入 → 卖出根 max(n,2) 收盘卖出」：n=1 因
          A 股 T+1 当日买入不能当日卖出，顺延到次一交易日收盘（与 gross 不同根）；已扣往返成本并
          剔除一字涨停买不进 / 一字跌停卖不出。样本不足一律显示 <code>--</code>。
        </p>

        {loading && (
          <p className="mt-3 flex items-center gap-2 text-[14px] text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> 加载同池基准…
          </p>
        )}

        {!loading && err && (
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <p className="text-[14px] text-red-500">同池基准加载失败：{err}</p>
            <Button size="sm" variant="outline" onClick={() => void load()}>
              <RefreshCw className="mr-1 h-3 w-3" /> 重试
            </Button>
          </div>
        )}

        {!loading && !err && data && !available && (
          <p className="mt-3 text-[14px] text-muted-foreground">
            暂无快照：{data.reason ?? '未生成'}（空即空，不补造；交易日 18:50 自动刷新）。
          </p>
        )}

        {!loading && !err && available && (
          <>
            <div className="mt-3 flex flex-wrap gap-2" role="tablist" aria-label="可见性分档">
              {COHORT_ORDER.map((c) => {
                const n = cohortCounts[c] ?? 0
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
                <table className="w-full text-left text-[12px]">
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
