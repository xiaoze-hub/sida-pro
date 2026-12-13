/**
 * 商业漏斗与成本（P4a, 2026-12-13；owner 专属）。
 *
 * 页面只展示后端 `src/core/commercial_funnel.py` 的真实读数，三条诚实纪律：
 * 1. **样本不足/未知 != 0**：`status=insufficient/no_data/unknown` 一律显示原因，
 *    不把缺数折成 0，也不把「兑换成功」显示成「已付款」。
 * 2. **API 与终端分面**：每个面板都能切 `all / terminal / api`，数字不悄悄混算。
 * 3. **Key 不等于人**：人数与「未绑定密钥调用」分开显示。
 */
import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowLeft, BarChart3, Calculator, FlaskConical, GitBranch, RefreshCw, Tags, Wallet } from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import { fetchAPI } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { Input } from '@sida/base-ui/components/ui/input'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import { useToast } from '@sida/base-ui/components/ui/toast'
import { useApiQuery } from '@/hooks/useApiQuery'
import { safeFixed, safePercent } from '@/lib/format'
import { EmptyState } from '@/components/dev/DevPageLayout'
import {
  DevPageLayout,
  Section,
  InfoCard,
  type SideMenuItem,
} from '@/components/dev/DevPageLayout'

type Surface = 'all' | 'terminal' | 'api'

interface Kpi {
  code: string
  label: string
  unit: string
  numerator: number | null
  denominator: number | null
  value: number | null
  status: string
  hint: string
  evidence?: Record<string, unknown>
}

interface Stage {
  event: string
  label: string
  persons: number
  step_rate: number | null
  status: string
}

interface Overview {
  days: number
  surface: string
  generated_at: string
  funnel: {
    available: boolean
    stages: Stage[]
    overall_rate: number | null
    unbound_key_calls: number
    person_note: string
    payment_note: string
  }
  cost: {
    available: boolean
    totals: {
      calls: number
      tokens_in: number
      tokens_out: number
      cost_cny: number | null
      unpriced_calls: number
      unpriced_ratio: number | null
      pricing_note: string
    }
    rows: {
      person_kind: string
      person_key: string
      user_id: string | null
      channel: string
      surface: string
      feature: string
      task: string
      reason: string
      model: string
      result: string
      calls: number
      tokens_in: number
      tokens_out: number
      cost_cny: number | null
      unpriced_calls: number
    }[]
  }
  plans: {
    available: boolean
    plans: {
      plan_code: string
      name: string
      tier: string
      period_days: number
      price_cny: number | null
      active_accounts: number
      known_cost_cny: number
      unpriced_calls: number
      cost_per_account_cny: number | null
      revenue_status: string
      margin_status: string
      margin_note: string
    }[]
  }
  kpis: Kpi[]
  experiment: {
    available: boolean
    variants: { variant: string; persons: number; first_effective: number; effective_rate: number | null }[]
    status: string
    design_note: string
    note: string
  }
  notes: Record<string, string>
}

const MENU: SideMenuItem[] = [
  { id: 'kpi', label: '八项 KPI', icon: <BarChart3 className="h-3.5 w-3.5" />, anchor: 'sec-kpi' },
  { id: 'funnel', label: '转化漏斗', icon: <GitBranch className="h-3.5 w-3.5" />, anchor: 'sec-funnel' },
  { id: 'cost', label: '成本账本', icon: <Calculator className="h-3.5 w-3.5" />, anchor: 'sec-cost' },
  { id: 'plans', label: '套餐经济性', icon: <Wallet className="h-3.5 w-3.5" />, anchor: 'sec-plans' },
  { id: 'experiment', label: '主力意图实验', icon: <FlaskConical className="h-3.5 w-3.5" />, anchor: 'sec-experiment' },
  { id: 'pricing', label: '定价与套餐维护', icon: <Tags className="h-3.5 w-3.5" />, anchor: 'sec-pricing' },
]

const STATUS_LABEL: Record<string, string> = {
  ok: '达标',
  partial: '部分',
  insufficient: '样本不足',
  no_data: '无数据',
  unknown: '未知',
}
const STATUS_TONE: Record<string, 'success' | 'warning' | 'danger' | 'info' | 'neutral'> = {
  ok: 'success',
  partial: 'warning',
  insufficient: 'warning',
  no_data: 'neutral',
  unknown: 'warning',
}

export function formatKpiValue(kpi: Kpi): string {
  if (kpi.value === null || kpi.value === undefined) return '--'
  if (kpi.unit === 'ratio') return safePercent(kpi.value * 100, 1, false)
  if (kpi.unit === 'seconds') return `${safeFixed(kpi.value, 1)} 秒`
  if (kpi.unit === 'pp') return `${safeFixed(kpi.value, 2)} pp`
  if (kpi.unit === 'cny_per_effective') return `¥${safeFixed(kpi.value, 4)}`
  return safeFixed(kpi.value, 2)
}

export default function CommercialFunnel() {
  const { toast } = useToast()
  const qc = useQueryClient()
  const [days, setDays] = useState(30)
  const [surface, setSurface] = useState<Surface>('all')
  const [refreshing, setRefreshing] = useState(false)

  const path = useMemo(
    () => `/admin/commercial/overview?days=${days}&surface=${surface}`,
    [days, surface],
  )
  const { data, isLoading, error } = useApiQuery<Overview>(
    ['admin-commercial-overview', days, surface],
    path,
    { refetchInterval: 60_000 },
  )

  async function refresh() {
    setRefreshing(true)
    try {
      const out = await fetchAPI<{ ok?: boolean; reason?: string }>(
        `/admin/commercial/refresh?days=${days}`,
        { method: 'POST' },
      )
      if (out?.ok) {
        toast('已重建派生事件、成本账本与今日 KPI 快照', 'success')
      } else {
        toast(`刷新失败：${out?.reason || '未知原因'}`, 'error')
      }
      await qc.invalidateQueries({ queryKey: ['admin-commercial-overview'] })
    } catch (e) {
      toast(e instanceof Error ? e.message : '刷新失败', 'error')
    } finally {
      setRefreshing(false)
    }
  }

  const headerExtra = (
    <div className="flex flex-wrap items-center gap-2">
      <div className="flex items-center gap-1 rounded-lg bg-s2 p-1">
        {(['all', 'terminal', 'api'] as Surface[]).map(s => (
          <button
            key={s}
            type="button"
            onClick={() => setSurface(s)}
            className={`rounded px-2 py-1 text-[12px] ${surface === s ? 'bg-s3 font-semibold text-foreground' : 'text-muted-foreground'}`}
          >
            {s === 'all' ? '全部' : s === 'terminal' ? '终端' : 'API'}
          </button>
        ))}
      </div>
      <select
        value={days}
        onChange={e => setDays(Number(e.target.value))}
        className="h-8 rounded-lg border border-input bg-card px-2 text-[12px]"
        aria-label="统计窗口"
      >
        <option value={7}>近 7 天</option>
        <option value={30}>近 30 天</option>
        <option value={90}>近 90 天</option>
      </select>
      <Button variant="secondary" size="sm" className="h-8 text-[12px]" disabled={refreshing} onClick={() => void refresh()}>
        <RefreshCw className={`mr-1 h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
        {refreshing ? '重建中…' : '重建汇总'}
      </Button>
      <Link to="/admin" className="text-[12px] text-muted-foreground underline-offset-4 hover:underline">
        <ArrowLeft className="mr-1 inline h-3.5 w-3.5" />返回管理后台
      </Link>
    </div>
  )

  if (isLoading) {
    return <div className="page-container py-16 text-center text-[14px] text-muted-foreground">加载中…</div>
  }
  if (error || !data) {
    return (
      <div className="page-container py-16">
        <EmptyState title="商业看板加载失败" description={error instanceof Error ? error.message : '请稍后重试'} />
      </div>
    )
  }

  return (
    <DevPageLayout
      title="商业漏斗与成本"
      subtitle="渠道归因、转化漏斗、成本账本与八项 KPI。样本不足一律显示原因，不补 0；付费状态未知不推断。"
      badge={`owner · 近 ${days} 天 · ${{ all: '全部', terminal: '终端', api: 'API' }[surface]}`}
      menu={MENU}
      headerExtra={headerExtra}
    >
      <Section id="sec-kpi" title="八项 KPI" description="每项都带分子/分母与状态；insufficient = 样本不足，不是 0。">
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {data.kpis.map(kpi => (
            <InfoCard key={kpi.code}>
              <div className="flex items-start justify-between gap-2">
                <span className="text-[12px] text-muted-foreground">{kpi.label}</span>
                <StatusChip tone={STATUS_TONE[kpi.status] ?? 'neutral'}>
                  {STATUS_LABEL[kpi.status] ?? kpi.status}
                </StatusChip>
              </div>
              <div className="mt-2 text-[20px] font-semibold text-foreground">{formatKpiValue(kpi)}</div>
              <div className="mt-1 text-[12px] text-muted-foreground">
                分子 {kpi.numerator === null ? '--' : safeFixed(kpi.numerator, 2)} / 分母{' '}
                {kpi.denominator === null ? '--' : safeFixed(kpi.denominator, 0)}
              </div>
              <p className="mt-2 text-[12px] leading-relaxed text-muted-foreground">{kpi.hint}</p>
            </InfoCard>
          ))}
        </div>
      </Section>

      <Section id="sec-funnel" title="转化漏斗" description="曝光 → 首次有效 → 回访 → 额度 → 购买入口 → 兑换/续费（按人数，同日同人去重）。">
        <InfoCard>
          <div className="space-y-2">
            {data.funnel.stages.map(s => (
              <div key={s.event} className="flex items-center gap-3">
                <span className="w-24 shrink-0 text-[12px] text-muted-foreground">{s.label}</span>
                <div className="h-2 flex-1 overflow-hidden rounded bg-s2">
                  <div
                    className="h-full rounded bg-primary/70"
                    style={{ width: `${Math.min(100, (s.persons / Math.max(1, data.funnel.stages[0]?.persons || 1)) * 100)}%` }}
                  />
                </div>
                <span className="w-16 shrink-0 text-right text-[14px] font-semibold">{s.persons} 人</span>
                <span className="w-20 shrink-0 text-right text-[12px] text-muted-foreground">
                  {s.step_rate === null ? '—' : safePercent(s.step_rate * 100, 1, false)}
                </span>
                {s.status !== 'ok' && (
                  <StatusChip tone="neutral">{STATUS_LABEL[s.status] ?? s.status}</StatusChip>
                )}
              </div>
            ))}
          </div>
          <div className="mt-4 grid gap-2 text-[12px] text-muted-foreground sm:grid-cols-2">
            <p>首次有效 / 曝光：{data.funnel.overall_rate === null ? '--（曝光为 0）' : safePercent(data.funnel.overall_rate * 100, 1, false)}</p>
            <p>未绑定账号的密钥调用：{data.funnel.unbound_key_calls} 次（不计入人数）</p>
            <p className="sm:col-span-2">{data.funnel.person_note}</p>
            <p className="sm:col-span-2">{data.funnel.payment_note}</p>
          </div>
        </InfoCard>
      </Section>

      <Section id="sec-cost" title="成本账本" description="按 人/渠道/功能/任务/原因/模型/结果 汇总；未定价用量单独计数。">
        <InfoCard>
          <div className="grid gap-3 sm:grid-cols-4">
            <div><div className="text-[12px] text-muted-foreground">调用次数</div><div className="text-[16px] font-semibold">{data.cost.totals.calls}</div></div>
            <div><div className="text-[12px] text-muted-foreground">已定价成本</div><div className="text-[16px] font-semibold">{data.cost.totals.cost_cny === null ? '未知' : `¥${safeFixed(data.cost.totals.cost_cny, 4)}`}</div></div>
            <div><div className="text-[12px] text-muted-foreground">未定价调用</div><div className="text-[16px] font-semibold">{data.cost.totals.unpriced_calls}</div></div>
            <div><div className="text-[12px] text-muted-foreground">未定价占比</div><div className="text-[16px] font-semibold">{data.cost.totals.unpriced_ratio === null ? '--' : safePercent(data.cost.totals.unpriced_ratio * 100, 1, false)}</div></div>
          </div>
          <p className="mt-2 text-[12px] text-muted-foreground">{data.cost.totals.pricing_note}</p>
          <div className="mt-3 overflow-x-auto">
            <table className="w-full min-w-[860px] text-left text-[12px]">
              <thead className="text-muted-foreground">
                <tr className="border-b border-border">
                  <th className="py-1.5 pr-2">主体</th><th className="py-1.5 pr-2">渠道</th><th className="py-1.5 pr-2">面</th>
                  <th className="py-1.5 pr-2">功能</th><th className="py-1.5 pr-2">任务</th><th className="py-1.5 pr-2">原因</th>
                  <th className="py-1.5 pr-2">模型</th><th className="py-1.5 pr-2">结果</th>
                  <th className="py-1.5 pr-2 text-right">调用</th><th className="py-1.5 pr-2 text-right">成本</th>
                  <th className="py-1.5 text-right">未定价</th>
                </tr>
              </thead>
              <tbody>
                {data.cost.rows.length === 0 && (
                  <tr><td colSpan={11} className="py-6 text-center text-muted-foreground">窗口内没有用量记录。</td></tr>
                )}
                {data.cost.rows.map((r, i) => (
                  <tr key={`${r.person_key}-${r.feature}-${r.model}-${i}`} className="border-b border-border">
                    <td className="py-1.5 pr-2">{r.user_id ? `账号 ${r.user_id.slice(0, 8)}…` : r.person_kind === 'key' ? `密钥 ${r.person_key.replace('key:', '')}` : '系统'}</td>
                    <td className="py-1.5 pr-2">{r.channel || '--'}</td>
                    <td className="py-1.5 pr-2">{r.surface}</td>
                    <td className="py-1.5 pr-2">{r.feature}</td>
                    <td className="py-1.5 pr-2">{r.task}</td>
                    <td className="py-1.5 pr-2">{r.reason}</td>
                    <td className="py-1.5 pr-2">{r.model}</td>
                    <td className="py-1.5 pr-2">{r.result}</td>
                    <td className="py-1.5 pr-2 text-right">{r.calls}</td>
                    <td className="py-1.5 pr-2 text-right">{r.cost_cny === null ? '未定价' : `¥${safeFixed(r.cost_cny, 4)}`}</td>
                    <td className="py-1.5 text-right">{r.unpriced_calls || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </InfoCard>
      </Section>

      <Section id="sec-plans" title="套餐经济性" description="收入与毛利恒为未知：站外只卖兑换码，没有支付对账数据。">
        <InfoCard>
          <table className="w-full min-w-[760px] text-left text-[12px]">
            <thead className="text-muted-foreground">
              <tr className="border-b border-border">
                <th className="py-1.5 pr-2">套餐</th><th className="py-1.5 pr-2">档</th><th className="py-1.5 pr-2">周期</th>
                <th className="py-1.5 pr-2">标价</th><th className="py-1.5 pr-2 text-right">活跃账号</th>
                <th className="py-1.5 pr-2 text-right">已知成本</th><th className="py-1.5 pr-2 text-right">人均成本</th>
                <th className="py-1.5 text-right">收入 / 毛利</th>
              </tr>
            </thead>
            <tbody>
              {data.plans.plans.length === 0 && (
                <tr><td colSpan={8} className="py-6 text-center text-muted-foreground">尚未维护套餐目录（价格可留空 = 未定价）。</td></tr>
              )}
              {data.plans.plans.map(p => (
                <tr key={p.plan_code} className="border-b border-border">
                  <td className="py-1.5 pr-2">{p.name}</td>
                  <td className="py-1.5 pr-2">{p.tier}</td>
                  <td className="py-1.5 pr-2">{p.period_days} 天</td>
                  <td className="py-1.5 pr-2">{p.price_cny === null ? '未定价' : `¥${safeFixed(p.price_cny, 2)}`}</td>
                  <td className="py-1.5 pr-2 text-right">{p.active_accounts}</td>
                  <td className="py-1.5 pr-2 text-right">¥{safeFixed(p.known_cost_cny, 4)}</td>
                  <td className="py-1.5 pr-2 text-right">{p.cost_per_account_cny === null ? '--' : `¥${safeFixed(p.cost_per_account_cny, 4)}`}</td>
                  <td className="py-1.5 text-right">
                    <StatusChip tone="warning">未知</StatusChip>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="mt-2 text-[12px] text-muted-foreground">{data.plans.plans[0]?.margin_note || '兑换成功不代表已付款。'}</p>
        </InfoCard>
      </Section>

      <Section id="sec-experiment" title="主力意图价值实验" description="对照组仅隐藏解释层（口诀 + 咨询 AI），原始数值照常展示。">
        <InfoCard>
          <div className="grid gap-3 sm:grid-cols-2">
            {data.experiment.variants.map(v => (
              <div key={v.variant} className="rounded-lg bg-s2 p-3">
                <div className="flex items-center justify-between">
                  <span className="text-[14px] font-medium">{v.variant === 'control' ? '对照组' : v.variant === 'exposed' ? '实验组' : v.variant}</span>
                  <StatusChip tone="info">{v.persons} 人</StatusChip>
                </div>
                <div className="mt-2 text-[12px] text-muted-foreground">
                  首次有效 {v.first_effective} 人 ·{' '}
                  {data.experiment.status === 'ok' && v.effective_rate !== null
                    ? `转化 ${safePercent(v.effective_rate * 100, 1, false)}`
                    : '样本 < 30/组，不比较转化率'}
                </div>
              </div>
            ))}
          </div>
          <p className="mt-3 text-[12px] leading-relaxed text-muted-foreground">{data.experiment.design_note}</p>
          <p className="mt-1 text-[12px] text-muted-foreground">{data.experiment.note}</p>
        </InfoCard>
      </Section>

      <Section id="sec-pricing" title="定价与套餐维护" description="模型单价与套餐目录；留空 = 未定价，不会按 0 元计算。">
        <PricingEditor onSaved={() => { void qc.invalidateQueries({ queryKey: ['admin-commercial-overview'] }) }} />
        <PlanEditor onSaved={() => { void qc.invalidateQueries({ queryKey: ['admin-commercial-overview'] }) }} />
      </Section>
    </DevPageLayout>
  )
}

function PricingEditor({ onSaved }: { onSaved: () => void }) {
  const { toast } = useToast()
  const [pattern, setPattern] = useState('')
  const [pin, setPin] = useState('')
  const [pout, setPout] = useState('')
  const [busy, setBusy] = useState(false)
  const { data } = useApiQuery<{ prices: { model_pattern: string; input_per_mtok: number | null; output_per_mtok: number | null; is_active: boolean }[] }>(
    ['admin-commercial-pricing'], '/admin/commercial/pricing',
  )

  async function save() {
    if (!pattern.trim()) { toast('请填写模型标识（支持 `deepseek*` 通配）', 'error'); return }
    setBusy(true)
    try {
      await fetchAPI('/admin/commercial/pricing', {
        method: 'PUT',
        body: JSON.stringify({
          model_pattern: pattern.trim(),
          input_per_mtok: pin === '' ? null : Number(pin),
          output_per_mtok: pout === '' ? null : Number(pout),
          currency: 'CNY',
          is_active: true,
        }),
      })
      toast('单价已保存；执行「重建汇总」后进入账本', 'success')
      onSaved()
    } catch (e) {
      toast(e instanceof Error ? e.message : '保存失败', 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <InfoCard className="mb-3">
      <div className="mb-2 text-[14px] font-medium">模型单价（每百万 token，CNY）</div>
      <div className="grid gap-2 sm:grid-cols-4">
        <Input value={pattern} onChange={e => setPattern(e.target.value)} placeholder="模型标识，如 deepseek*" className="h-9" />
        <Input value={pin} onChange={e => setPin(e.target.value)} placeholder="输入 元/M" inputMode="decimal" className="h-9" />
        <Input value={pout} onChange={e => setPout(e.target.value)} placeholder="输出 元/M" inputMode="decimal" className="h-9" />
        <Button size="sm" className="h-9 text-[12px]" disabled={busy} onClick={() => void save()}>
          {busy ? '保存中…' : '保存单价'}
        </Button>
      </div>
      <div className="mt-2 space-y-1 text-[12px] text-muted-foreground">
        {(data?.prices || []).map(p => (
          <div key={p.model_pattern}>
            {p.model_pattern}：输入 {p.input_per_mtok === null ? '未定价' : safeFixed(p.input_per_mtok, 4)} / 输出 {p.output_per_mtok === null ? '未定价' : safeFixed(p.output_per_mtok, 4)} 元/M
            {!p.is_active && '（已停用）'}
          </div>
        ))}
        {(data?.prices || []).length === 0 && <div>当前没有任何定价行 → 全部用量按未定价计量。</div>}
      </div>
    </InfoCard>
  )
}

function PlanEditor({ onSaved }: { onSaved: () => void }) {
  const { toast } = useToast()
  const [code, setCode] = useState('')
  const [name, setName] = useState('')
  const [tier, setTier] = useState('pro')
  const [periodDays, setPeriodDays] = useState('30')
  const [price, setPrice] = useState('')
  const [busy, setBusy] = useState(false)

  async function save() {
    if (!code.trim() || !name.trim()) { toast('请填写套餐编码与名称', 'error'); return }
    setBusy(true)
    try {
      await fetchAPI('/admin/commercial/plans', {
        method: 'PUT',
        body: JSON.stringify({
          plan_code: code.trim(),
          name: name.trim(),
          tier,
          period_days: Number(periodDays) || 30,
          price_cny: price === '' ? null : Number(price),
          currency: 'CNY',
          active: true,
        }),
      })
      toast('套餐已保存（价格留空 = 未定价）', 'success')
      onSaved()
    } catch (e) {
      toast(e instanceof Error ? e.message : '保存失败', 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <InfoCard>
      <div className="mb-2 text-[14px] font-medium">套餐目录</div>
      <div className="grid gap-2 sm:grid-cols-6">
        <Input value={code} onChange={e => setCode(e.target.value)} placeholder="编码 pro_month" className="h-9" />
        <Input value={name} onChange={e => setName(e.target.value)} placeholder="名称 Pro 月卡" className="h-9" />
        <select value={tier} onChange={e => setTier(e.target.value)} className="h-9 rounded-lg border border-input bg-card px-2 text-[12px]">
          <option value="pro">pro</option><option value="member">member</option><option value="trial">trial</option><option value="free">free</option>
        </select>
        <Input value={periodDays} onChange={e => setPeriodDays(e.target.value)} placeholder="30 天" inputMode="numeric" className="h-9" />
        <Input value={price} onChange={e => setPrice(e.target.value)} placeholder="价格（可留空）" inputMode="decimal" className="h-9" />
        <Button size="sm" className="h-9 text-[12px]" disabled={busy} onClick={() => void save()}>
          {busy ? '保存中…' : '保存套餐'}
        </Button>
      </div>
      <p className="mt-2 text-[12px] text-muted-foreground">
        标价只用于展示；实际付款以支付渠道对账为准，本页不推断「已付款」。
      </p>
    </InfoCard>
  )
}
