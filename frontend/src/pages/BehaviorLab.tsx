import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  ClipboardList,
  FlaskConical,
  Loader2,
  ShieldCheck,
  ShieldOff,
  Upload,
} from 'lucide-react'

import { fetchAPI } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import { safeFixed, safeMoney, safePercent } from '@/lib/format'

/**
 * P3a 个人行为实验室（影子域第三个 Tab）。
 *
 * 口径（不满足就不出数）：
 *  - **无授权不导入**：没有现行授权时上传直接 403，页面先要求阅读并同意条款；
 *  - **逐笔授权**：上传只解析成待授权清单，默认全不勾选，勾了才进分析；
 *  - **撤销即删除**：撤销授权/撤销批次会物理删除逐笔成交，页面二次确认；
 *  - **分环境**：环境 = 前一交易日指数均线档位（开盘前可知），不足 61 根一律「环境未知」；
 *  - **四类行为**（追高/离场/防守位/计划外）与反事实都带证据等级；样本不足只写「样本不足」，
 *    不给数字、不给建议；本页只做复盘，不构成投资建议，也不会自动下单。
 */

interface ConsentStatus {
  granted: boolean
  consent_version: string | null
  granted_at: string | null
  current_version: string
  needs_regrant: boolean
  consent_text: string
  text_snapshot: string | null
  note: string
}

interface ImportRow {
  id: number
  format: string
  trade_rows: number
  authorized_rows: number
  excluded_rows: number
  date_start: string | null
  date_end: string | null
  status: 'staged' | 'authorized' | 'revoked'
  created_at: string | null
  file_fingerprint: string
}

interface TradeRow {
  seq: number
  trade_date: string
  trade_time: string
  symbol: string
  name: string
  side: 'buy' | 'sell'
  quantity: number
  price: number
  fee: number
  authorized: number
  excluded: number
}

interface Finding {
  id?: number
  dimension: string
  environment: string
  severity: string
  evidence_grade: string
  sample_size: number
  effect: number | null
  statement: string
  evidence?: Record<string, any>
}

interface Reminder {
  id: number
  dimension: string
  environment: string
  text: string
  evidence_grade: string
  sample_size: number
  acknowledged_at: string | null
}

interface PlanRow {
  id: number
  symbol: string
  plan_kind: string
  entry_low: number | null
  entry_high: number | null
  stop_loss: number | null
  target_price: number | null
  max_hold_days: number | null
  max_chase_pct: number | null
  valid_from: string
  valid_to: string
  status: string
  declared_date: string
}

interface LatestResp {
  available: boolean
  reason: string
  run_id?: number
  as_of?: string
  counts?: Record<string, number>
  profile?: Record<string, any> | null
  findings?: Finding[]
  reminders?: Reminder[]
}

const DIM_LABEL: Record<string, string> = {
  chase_high: '追高买入',
  exit_early: '早离场（卖飞）',
  defense_breach: '跌穿防守位',
  off_plan: '计划外交易',
}
const ENV_LABEL: Record<string, string> = {
  all: '全环境',
  up: '指数上行',
  range: '指数震荡',
  down: '指数下行',
  unknown: '环境未知',
}
const GRADE: Record<string, { label: string; tone: 'neutral' | 'info' | 'success' | 'warning' | 'danger' }> = {
  insufficient: { label: '样本不足', tone: 'neutral' },
  weak: { label: '观察中', tone: 'warning' },
  adequate: { label: '未见异常', tone: 'info' },
  strong: { label: '证据充分', tone: 'success' },
}
const STATUS_LABEL: Record<string, string> = {
  staged: '待授权',
  authorized: '已授权',
  revoked: '已撤销',
}

/** 后端比例是小数（0.53=53%），展示层统一换算并去掉正号（比例不带方向）。 */
function pct(v: unknown): string {
  const n = typeof v === 'number' ? v : Number(v)
  if (!Number.isFinite(n)) return '--'
  return safePercent(n * 100, 1, false)
}

function Grade({ value }: { value: string }) {
  const g = GRADE[value] ?? { label: value, tone: 'neutral' as const }
  return <StatusChip tone={g.tone}>{g.label}</StatusChip>
}

function Section({
  icon: Icon,
  title,
  desc,
  right,
  children,
}: {
  icon: any
  title: string
  desc?: string
  right?: React.ReactNode
  children: React.ReactNode
}) {
  return (
    <section className="space-y-3">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="flex items-center gap-2 text-[14px] font-semibold text-foreground">
            <Icon className="h-4 w-4 text-primary" /> {title}
          </h2>
          {desc && <p className="mt-1 text-[12px] text-muted-foreground">{desc}</p>}
        </div>
        {right}
      </div>
      {children}
    </section>
  )
}

export default function BehaviorLabPage() {
  const [consent, setConsent] = useState<ConsentStatus | null>(null)
  const [agree, setAgree] = useState(false)
  const [imports, setImports] = useState<ImportRow[]>([])
  const [activeImport, setActiveImport] = useState<ImportRow | null>(null)
  const [trades, setTrades] = useState<TradeRow[]>([])
  const [picked, setPicked] = useState<Set<number>>(new Set())
  const [plans, setPlans] = useState<PlanRow[]>([])
  const [latest, setLatest] = useState<LatestResp | null>(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const fileRef = useRef<HTMLInputElement>(null)
  const [planForm, setPlanForm] = useState({
    symbol: '',
    entry_low: '',
    entry_high: '',
    stop_loss: '',
    target_price: '',
    max_hold_days: '',
    max_chase_pct: '',
    valid_from: '',
    valid_to: '',
  })

  const granted = !!consent?.granted

  const loadConsent = useCallback(async () => {
    try {
      const d = await fetchAPI<ConsentStatus>('/behavior-lab/consent', { cacheMode: 'reload' })
      setConsent(d)
    } catch (e: any) {
      setError(e?.message || '授权状态读取失败')
    }
  }, [])

  const loadImports = useCallback(async () => {
    try {
      const d = await fetchAPI<{ imports: ImportRow[] }>('/behavior-lab/imports', {
        cacheMode: 'reload',
      })
      setImports(d?.imports ?? [])
    } catch {
      /* 列表失败不阻断主流程，页面会显示空态 */
    }
  }, [])

  const loadPlans = useCallback(async () => {
    try {
      const d = await fetchAPI<{ plans: PlanRow[] }>('/behavior-lab/plans', { cacheMode: 'reload' })
      setPlans(d?.plans ?? [])
    } catch {
      /* 同上 */
    }
  }, [])

  const loadLatest = useCallback(async () => {
    try {
      const d = await fetchAPI<LatestResp>('/behavior-lab/latest', { cacheMode: 'reload' })
      setLatest(d)
    } catch {
      setLatest({ available: false, reason: '尚未运行行为实验室' })
    }
  }, [])

  useEffect(() => {
    void loadConsent()
    void loadLatest()
  }, [loadConsent, loadLatest])

  useEffect(() => {
    if (!granted) return
    void loadImports()
    void loadPlans()
  }, [granted, loadImports, loadPlans])

  const openImport = async (row: ImportRow) => {
    setError('')
    setActiveImport(row)
    setPicked(new Set())
    try {
      const d = await fetchAPI<{ trades: TradeRow[] }>(
        `/behavior-lab/imports/${row.id}/trades`,
        { cacheMode: 'reload' },
      )
      setTrades(d?.trades ?? [])
    } catch (e: any) {
      setTrades([])
      setError(e?.message || '读取逐笔明细失败')
    }
  }

  const grant = async () => {
    if (!agree) {
      setError('请先阅读并勾选同意，再登记授权')
      return
    }
    setBusy('grant')
    setError('')
    try {
      await fetchAPI('/behavior-lab/consent', { method: 'POST', body: JSON.stringify({ agree: true }) })
      await loadConsent()
      setNotice('授权已登记：现在可以上传交割单，上传后仍需逐笔勾选才进入分析。')
    } catch (e: any) {
      setError(e?.message || '授权登记失败')
    } finally {
      setBusy('')
    }
  }

  const revokeConsent = async () => {
    if (!window.confirm('撤销授权会物理删除已导入的逐笔成交与实验室结论，确定继续？')) return
    setBusy('revoke')
    setError('')
    try {
      const d = await fetchAPI<any>('/behavior-lab/consent', { method: 'DELETE' })
      await loadConsent()
      setImports([])
      setTrades([])
      setActiveImport(null)
      setLatest({ available: false, reason: '授权已撤销，逐笔明细已删除' })
      setNotice(`已撤销：删除逐笔成交 ${d?.purged_trades ?? 0} 行，失效运行 ${d?.invalidated_runs ?? 0} 次。`)
    } catch (e: any) {
      setError(e?.message || '撤销失败')
    } finally {
      setBusy('')
    }
  }

  const upload = async (file: File) => {
    setBusy('upload')
    setError('')
    setNotice('')
    try {
      const form = new FormData()
      form.append('file', file)
      const d = await fetchAPI<any>('/behavior-lab/imports', {
        method: 'POST',
        body: form,
        timeoutMs: 120000,
      })
      await loadImports()
      if (d?.import) await openImport(d.import as ImportRow)
      setNotice(
        d?.duplicate
          ? '这份文件之前已导入过，直接打开原批次（不重复落行）。'
          : d?.restaged
            ? '这份文件此前导入过并已撤销（明细当时被删除），本次已重新解析为待授权，请重新逐笔勾选。'
            : `已解析 ${d?.parsed ?? 0} 笔：先逐笔勾选要参与分析的成交，再运行实验室。`,
      )
    } catch (e: any) {
      setError(e?.message || '上传失败')
    } finally {
      setBusy('')
      if (fileRef.current) fileRef.current.value = ''
    }
  }

  const authorize = async () => {
    if (!activeImport) return
    if (picked.size === 0) {
      setError('请至少勾选一笔成交：不勾选等于不授权，实验室不会拿未授权数据算')
      return
    }
    setBusy('authorize')
    setError('')
    try {
      const d = await fetchAPI<any>(`/behavior-lab/imports/${activeImport.id}/authorize`, {
        method: 'POST',
        body: JSON.stringify({ include_seqs: Array.from(picked) }),
      })
      await loadImports()
      await openImport(d?.import ?? activeImport)
      setNotice(`已授权 ${d?.authorized_rows ?? 0} 笔，排除 ${d?.excluded_rows ?? 0} 笔。`)
    } catch (e: any) {
      setError(e?.message || '授权失败')
    } finally {
      setBusy('')
    }
  }

  const revokeImport = async () => {
    if (!activeImport) return
    if (!window.confirm('撤销该批次会物理删除它的逐笔成交明细，确定继续？')) return
    setBusy('revoke-import')
    setError('')
    try {
      const d = await fetchAPI<any>(`/behavior-lab/imports/${activeImport.id}/revoke`, {
        method: 'POST',
      })
      await loadImports()
      setActiveImport(null)
      setTrades([])
      setNotice(`已删除该批次逐笔成交 ${d?.deleted_trades ?? 0} 行。`)
    } catch (e: any) {
      setError(e?.message || '撤销批次失败')
    } finally {
      setBusy('')
    }
  }

  const runLab = async () => {
    setBusy('run')
    setError('')
    try {
      await fetchAPI<any>('/behavior-lab/run', {
        method: 'POST',
        body: JSON.stringify({ import_id: activeImport?.id ?? null }),
        timeoutMs: 120000,
      })
      await loadLatest()
      setNotice('实验室已运行：结论与提醒按「证据等级」展示，样本不足的维度不会给数字。')
    } catch (e: any) {
      setError(e?.message || '运行失败')
    } finally {
      setBusy('')
    }
  }

  const ack = async (id: number) => {
    try {
      await fetchAPI(`/behavior-lab/reminders/${id}/ack`, { method: 'POST' })
      await loadLatest()
    } catch (e: any) {
      setError(e?.message || '标记已读失败')
    }
  }

  const createPlan = async () => {
    setError('')
    const payload: Record<string, any> = {
      symbol: planForm.symbol.trim().toUpperCase(),
      plan_kind: 'buy',
      valid_from: planForm.valid_from,
      valid_to: planForm.valid_to,
    }
    for (const key of ['entry_low', 'entry_high', 'stop_loss', 'target_price', 'max_chase_pct'] as const) {
      if (planForm[key] !== '') payload[key] = Number(planForm[key])
    }
    if (planForm.max_hold_days !== '') payload.max_hold_days = Number(planForm.max_hold_days)
    setBusy('plan')
    try {
      await fetchAPI('/behavior-lab/plans', { method: 'POST', body: JSON.stringify(payload) })
      await loadPlans()
      setPlanForm({
        symbol: '',
        entry_low: '',
        entry_high: '',
        stop_loss: '',
        target_price: '',
        max_hold_days: '',
        max_chase_pct: '',
        valid_from: '',
        valid_to: '',
      })
      setNotice('计划已登记：只有登记日不晚于成交日的计划，才会被当作事前规则。')
    } catch (e: any) {
      setError(e?.message || '计划登记失败（检查防守位是否低于买区、目标位是否高于买区）')
    } finally {
      setBusy('')
    }
  }

  const cancelPlan = async (id: number) => {
    try {
      await fetchAPI(`/behavior-lab/plans/${id}`, { method: 'DELETE' })
      await loadPlans()
    } catch (e: any) {
      setError(e?.message || '撤销计划失败')
    }
  }

  const profile = latest?.profile
  const findings = latest?.findings ?? []
  const reminders = latest?.reminders ?? []
  const byEnv = useMemo(
    () => (profile?.by_environment ?? {}) as Record<string, any>,
    [profile],
  )
  const cf = (profile?.counterfactual ?? {}) as Record<string, any>
  const envRows = useMemo(() => Object.keys(byEnv), [byEnv])
  const unread = reminders.filter((r) => !r.acknowledged_at)

  return (
    <div className="page-container sida-page-enter space-y-6">
      <Section
        icon={granted ? ShieldCheck : ShieldOff}
        title="交割单授权（自愿 · 逐笔 · 可撤销）"
        desc="没有授权就不会解析任何真实交割单；授权只用于本账号的行为复盘，不外发、不下单。"
        right={
          granted ? (
            <Button size="sm" variant="outline" onClick={revokeConsent} disabled={busy === 'revoke'}>
              {busy === 'revoke' ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : null}
              撤销授权
            </Button>
          ) : null
        }
      >
        {!consent ? (
          <p className="text-[12px] text-muted-foreground">读取中…</p>
        ) : granted ? (
          <div className="space-y-2 rounded-lg bg-s1 p-3">
            <div className="flex flex-wrap items-center gap-2 text-[12px]">
              <StatusChip tone="success">已授权 {consent.consent_version}</StatusChip>
              <span className="text-muted-foreground">授权时间 {consent.granted_at || '--'}</span>
              {consent.needs_regrant && (
                <StatusChip tone="warning">条款已更新（{consent.current_version}），建议重新授权</StatusChip>
              )}
            </div>
            <p className="text-[12px] text-muted-foreground">
              撤销会物理删除逐笔成交明细与由它算出的结论，只保留「曾导入 / 已撤销」的指纹与计数。
            </p>
          </div>
        ) : (
          <div className="space-y-3">
            <div className="whitespace-pre-line rounded-lg bg-s2 p-3 text-[12px] leading-relaxed text-foreground">
              {consent.consent_text}
            </div>
            <label className="flex items-center gap-2 text-[12px] text-foreground">
              <input type="checkbox" checked={agree} onChange={(e) => setAgree(e.target.checked)} />
              我已阅读并同意上述条款，自愿授权分析我上传的交割单
            </label>
            <Button size="sm" onClick={grant} disabled={busy === 'grant' || !agree}>
              {busy === 'grant' ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : null}
              登记授权
            </Button>
          </div>
        )}
      </Section>

      {granted && (
        <Section
          icon={Upload}
          title="上传交割单 → 逐笔授权"
          desc="支持 CSV / Excel（同花顺、东财、富途、通用 CSV）。PDF 请先导出 CSV：不做 OCR 猜数字。"
          right={
            <div className="flex items-center gap-2">
              <input
                ref={fileRef}
                type="file"
                accept=".csv,.xlsx,.xls"
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0]
                  if (f) void upload(f)
                }}
              />
              <Button size="sm" onClick={() => fileRef.current?.click()} disabled={busy === 'upload'}>
                {busy === 'upload' ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : null}
                选择文件
              </Button>
            </div>
          }
        >
          {imports.length === 0 ? (
            <p className="text-[12px] text-muted-foreground">还没有导入记录。</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[680px] text-left text-[12px]">
                <thead className="text-muted-foreground">
                  <tr className="border-b border-border">
                    <th className="py-1.5 pr-3 font-medium">批次</th>
                    <th className="py-1.5 pr-3 font-medium">区间</th>
                    <th className="py-1.5 pr-3 text-right font-medium">笔数</th>
                    <th className="py-1.5 pr-3 text-right font-medium">已授权</th>
                    <th className="py-1.5 pr-3 font-medium">状态</th>
                    <th className="py-1.5 pr-3 font-medium">文件指纹</th>
                    <th className="py-1.5 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {imports.map((row) => (
                    <tr key={row.id} className="border-b border-border last:border-0">
                      <td className="py-1.5 pr-3">#{row.id}</td>
                      <td className="py-1.5 pr-3 text-muted-foreground">
                        {row.date_start || '--'} ~ {row.date_end || '--'}
                      </td>
                      <td className="py-1.5 pr-3 text-right">{row.trade_rows}</td>
                      <td className="py-1.5 pr-3 text-right">{row.authorized_rows}</td>
                      <td className="py-1.5 pr-3">
                        <StatusChip
                          tone={
                            row.status === 'authorized'
                              ? 'success'
                              : row.status === 'revoked'
                                ? 'danger'
                                : 'warning'
                          }
                        >
                          {STATUS_LABEL[row.status] ?? row.status}
                        </StatusChip>
                      </td>
                      <td className="py-1.5 pr-3 text-muted-foreground">{row.file_fingerprint}</td>
                      <td className="py-1.5 text-right">
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => void openImport(row)}
                          disabled={row.status === 'revoked'}
                        >
                          逐笔授权
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {activeImport && (
            <div className="space-y-2 rounded-lg bg-s1 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="text-[12px] text-foreground">
                  批次 #{activeImport.id} 共 {activeImport.trade_rows} 笔；默认全不勾选，勾选 {picked.size} 笔
                </div>
                <div className="flex items-center gap-2">
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setPicked(new Set(trades.map((t) => t.seq)))}
                    disabled={activeImport.status === 'revoked'}
                  >
                    全选
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setPicked(new Set())}>
                    清空
                  </Button>
                  <Button size="sm" onClick={authorize} disabled={busy === 'authorize' || picked.size === 0}>
                    {busy === 'authorize' ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : null}
                    授权所选
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={revokeImport}
                    disabled={busy === 'revoke-import' || activeImport.status === 'revoked'}
                  >
                    撤销批次
                  </Button>
                </div>
              </div>
              <div className="max-h-[320px] overflow-auto">
                <table className="w-full min-w-[720px] text-left text-[12px]">
                  <thead className="text-muted-foreground">
                    <tr className="border-b border-border">
                      <th className="py-1.5 pr-2 font-medium">选</th>
                      <th className="py-1.5 pr-3 font-medium">时间</th>
                      <th className="py-1.5 pr-3 font-medium">代码</th>
                      <th className="py-1.5 pr-3 font-medium">方向</th>
                      <th className="py-1.5 pr-3 text-right font-medium">数量</th>
                      <th className="py-1.5 pr-3 text-right font-medium">价格</th>
                      <th className="py-1.5 font-medium">状态</th>
                    </tr>
                  </thead>
                  <tbody>
                    {trades.map((t) => (
                      <tr key={t.seq} className="border-b border-border last:border-0">
                        <td className="py-1 pr-2">
                          <input
                            type="checkbox"
                            checked={picked.has(t.seq)}
                            onChange={(e) => {
                              const next = new Set(picked)
                              if (e.target.checked) next.add(t.seq)
                              else next.delete(t.seq)
                              setPicked(next)
                            }}
                          />
                        </td>
                        <td className="py-1 pr-3 text-muted-foreground">
                          {t.trade_date} {t.trade_time}
                        </td>
                        <td className="py-1 pr-3">{t.symbol}</td>
                        <td className={`py-1 pr-3 ${t.side === 'buy' ? 'text-emerald-600' : 'text-red-500'}`}>
                          {t.side === 'buy' ? '买入' : '卖出'}
                        </td>
                        <td className="py-1 pr-3 text-right">{safeFixed(t.quantity, 0)}</td>
                        <td className="py-1 pr-3 text-right">{safeFixed(t.price, 3)}</td>
                        <td className="py-1">
                          {t.authorized ? (
                            <StatusChip tone="success">已授权</StatusChip>
                          ) : t.excluded ? (
                            <StatusChip tone="neutral">已排除</StatusChip>
                          ) : (
                            <StatusChip tone="warning">未授权</StatusChip>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </Section>
      )}

      {granted && (
        <Section
          icon={ClipboardList}
          title="事前计划（反事实与「计划外」的唯一依据）"
          desc="计划必须在成交前登记才算事前规则；登记日晚于成交日的会被标「事后登记」，不参与反事实。"
        >
          <div className="grid gap-2 rounded-lg bg-s1 p-3 sm:grid-cols-2 lg:grid-cols-4">
            {(
              [
                ['symbol', '证券代码'],
                ['valid_from', '有效期起 YYYY-MM-DD'],
                ['valid_to', '有效期止'],
                ['entry_low', '买入区下沿'],
                ['entry_high', '买入区上沿'],
                ['stop_loss', '防守位（低于买区）'],
                ['target_price', '目标位（高于买区）'],
                ['max_hold_days', '持有上限（交易日）'],
                ['max_chase_pct', '允许追高（%）'],
              ] as const
            ).map(([key, label]) => (
              <label key={key} className="flex flex-col gap-1 text-[12px] text-muted-foreground">
                {label}
                <input
                  className="h-8 rounded border border-border bg-transparent px-2 text-[12px] text-foreground"
                  value={(planForm as any)[key]}
                  onChange={(e) => setPlanForm({ ...planForm, [key]: e.target.value })}
                />
              </label>
            ))}
            <div className="flex items-end">
              <Button size="sm" onClick={createPlan} disabled={busy === 'plan'}>
                {busy === 'plan' ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : null}
                登记计划
              </Button>
            </div>
          </div>

          {plans.length === 0 ? (
            <p className="text-[12px] text-muted-foreground">
              还没有事前计划：此时「计划外交易」会把所有成交都算作计划外，防守位也只能用默认回撤口径。
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[760px] text-left text-[12px]">
                <thead className="text-muted-foreground">
                  <tr className="border-b border-border">
                    <th className="py-1.5 pr-3 font-medium">代码</th>
                    <th className="py-1.5 pr-3 font-medium">有效期</th>
                    <th className="py-1.5 pr-3 text-right font-medium">买区</th>
                    <th className="py-1.5 pr-3 text-right font-medium">防守位</th>
                    <th className="py-1.5 pr-3 text-right font-medium">目标位</th>
                    <th className="py-1.5 pr-3 text-right font-medium">持有上限</th>
                    <th className="py-1.5 pr-3 font-medium">登记日</th>
                    <th className="py-1.5 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {plans.map((p) => (
                    <tr key={p.id} className="border-b border-border last:border-0">
                      <td className="py-1.5 pr-3">{p.symbol}</td>
                      <td className="py-1.5 pr-3 text-muted-foreground">
                        {p.valid_from} ~ {p.valid_to}
                      </td>
                      <td className="py-1.5 pr-3 text-right">
                        {safeFixed(p.entry_low, 2)} ~ {safeFixed(p.entry_high, 2)}
                      </td>
                      <td className="py-1.5 pr-3 text-right">{safeFixed(p.stop_loss, 2)}</td>
                      <td className="py-1.5 pr-3 text-right">{safeFixed(p.target_price, 2)}</td>
                      <td className="py-1.5 pr-3 text-right">
                        {p.max_hold_days == null ? '--' : `${p.max_hold_days} 天`}
                      </td>
                      <td className="py-1.5 pr-3 text-muted-foreground">{p.declared_date}</td>
                      <td className="py-1.5 text-right">
                        <Button size="sm" variant="ghost" onClick={() => void cancelPlan(p.id)}>
                          撤销
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Section>
      )}

      {granted && (
        <Section
          icon={FlaskConical}
          title="运行实验室"
          desc="只用已授权成交；环境按前一交易日指数均线定档；比例类结论都带样本量与 95% 下界。"
          right={
            <Button size="sm" onClick={runLab} disabled={busy === 'run'}>
              {busy === 'run' ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : null}
              运行
            </Button>
          }
        >
          {!latest?.available || !profile ? (
            <p className="text-[12px] text-muted-foreground">
              {latest?.reason || '还没有运行结果：先授权成交（或登记事前计划），再点「运行」。'}
            </p>
          ) : (
            <div className="space-y-4">
              <div className="rounded-lg bg-s1 p-3">
                <div className="flex flex-wrap items-center gap-3 text-[12px] text-muted-foreground">
                  <span>运行 #{latest.run_id}</span>
                  <span>基准日 {latest.as_of}</span>
                  <span>已授权成交 {latest.counts?.trades ?? 0} 笔</span>
                  <span>已平仓回合 {latest.counts?.roundtrips ?? 0} 个</span>
                  <span>环境未知 {latest.counts?.env_unknown ?? 0} 个</span>
                </div>
                <p className="mt-2 text-[12px] leading-relaxed text-foreground">
                  {profile.profile_text || '--'}
                </p>
                {profile.bars_error && (
                  <p className="mt-1 flex items-center gap-1 text-[12px] text-amber-600">
                    <AlertTriangle className="h-3.5 w-3.5" /> {profile.bars_error}
                  </p>
                )}
                {!!(profile.leftovers?.open_lots?.length || profile.leftovers?.orphan_sells?.length) && (
                  <p className="mt-1 text-[12px] text-muted-foreground">
                    未配对：未平仓买入 {profile.leftovers?.open_lots?.length ?? 0} 笔 / 无对应买入的卖出{' '}
                    {profile.leftovers?.orphan_sells?.length ?? 0} 笔 —— 不计入回合，也不当成 0 盈亏。
                  </p>
                )}
              </div>

              <div>
                <h3 className="mb-1 text-[12px] font-medium text-foreground">按环境分层</h3>
                {envRows.length === 0 ? (
                  <p className="text-[12px] text-muted-foreground">没有可分层的数据（环境全部未知）。</p>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full min-w-[720px] text-left text-[12px]">
                      <thead className="text-muted-foreground">
                        <tr className="border-b border-border">
                          <th className="py-1.5 pr-3 font-medium">环境</th>
                          <th className="py-1.5 pr-3 text-right font-medium">回合</th>
                          <th className="py-1.5 pr-3 text-right font-medium">胜率</th>
                          <th className="py-1.5 pr-3 text-right font-medium">平均净盈亏</th>
                          <th className="py-1.5 pr-3 text-right font-medium">持有中位数</th>
                          <th className="py-1.5 pr-3 text-right font-medium">追高占比</th>
                          <th className="py-1.5 pr-3 text-right font-medium">早离场占比</th>
                          <th className="py-1.5 text-right font-medium">计划外占比</th>
                        </tr>
                      </thead>
                      <tbody>
                        {envRows.map((env) => {
                          const a = byEnv[env] ?? {}
                          return (
                            <tr key={env} className="border-b border-border last:border-0">
                              <td className="py-1.5 pr-3">{ENV_LABEL[env] ?? env}</td>
                              <td className="py-1.5 pr-3 text-right">{a.roundtrips ?? 0}</td>
                              <td className="py-1.5 pr-3 text-right">{pct(a.win_rate)}</td>
                              <td className="py-1.5 pr-3 text-right">{safeMoney(a.net_pnl?.mean)}</td>
                              <td className="py-1.5 pr-3 text-right">
                                {a.hold_days_median == null ? '--' : `${a.hold_days_median} 天`}
                              </td>
                              <td className="py-1.5 pr-3 text-right">{pct(a.chase?.rate)}</td>
                              <td className="py-1.5 pr-3 text-right">{pct(a.early_exit?.rate)}</td>
                              <td className="py-1.5 text-right">{pct(a.plan?.off_plan_rate)}</td>
                            </tr>
                          )
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              <div>
                <h3 className="mb-1 text-[12px] font-medium text-foreground">四类行为（维度 × 环境，带证据等级）</h3>
                <div className="overflow-x-auto">
                  <table className="w-full min-w-[760px] text-left text-[12px]">
                    <thead className="text-muted-foreground">
                      <tr className="border-b border-border">
                        <th className="py-1.5 pr-3 font-medium">维度</th>
                        <th className="py-1.5 pr-3 font-medium">环境</th>
                        <th className="py-1.5 pr-3 text-right font-medium">样本</th>
                        <th className="py-1.5 pr-3 text-right font-medium">比例</th>
                        <th className="py-1.5 pr-3 text-right font-medium">95% 下界</th>
                        <th className="py-1.5 pr-3 font-medium">证据</th>
                        <th className="py-1.5 font-medium">说明</th>
                      </tr>
                    </thead>
                    <tbody>
                      {findings.map((f) => (
                        <tr key={`${f.dimension}-${f.environment}`} className="border-b border-border last:border-0">
                          <td className="py-1.5 pr-3">{DIM_LABEL[f.dimension] ?? f.dimension}</td>
                          <td className="py-1.5 pr-3 text-muted-foreground">
                            {ENV_LABEL[f.environment] ?? f.environment}
                          </td>
                          <td className="py-1.5 pr-3 text-right">{f.sample_size}</td>
                          <td className="py-1.5 pr-3 text-right">{pct(f.effect)}</td>
                          <td className="py-1.5 pr-3 text-right">
                            {pct(f.evidence?.wilson_lower)}
                          </td>
                          <td className="py-1.5 pr-3">
                            <Grade value={f.evidence_grade} />
                          </td>
                          <td className="py-1.5 text-muted-foreground">{f.statement}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <p className="mt-1 text-[12px] text-muted-foreground">
                  未做多重比较校正：同时看多个维度时，偶发「看起来显著」的概率会上升。
                </p>
              </div>

              <div>
                <h3 className="mb-1 text-[12px] font-medium text-foreground">反事实复盘</h3>
                <div className="grid gap-2 rounded-lg bg-s1 p-3 text-[12px] sm:grid-cols-2 lg:grid-cols-4">
                  <div>
                    <div className="text-muted-foreground">实际净盈亏合计</div>
                    <div className="text-[16px] font-semibold">{safeMoney(cf.net_pnl_total)}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">费用合计</div>
                    <div className="text-[16px] font-semibold">{safeMoney(cf.fee_total)}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">滑点估算（单边 5bps）</div>
                    <div className="text-[16px] font-semibold">{safeMoney(cf.slippage_est_total)}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">资金占用（元·日）</div>
                    <div className="text-[16px] font-semibold">{safeMoney(cf.capital_yuan_days)}</div>
                  </div>
                  <div>
                    <div className="text-muted-foreground">
                      同期指数机会成本（{cf.opportunity_n ?? 0} 笔可算）
                    </div>
                    <div className="text-[16px] font-semibold">
                      {cf.opportunity_pnl_total == null ? '--' : safeMoney(cf.opportunity_pnl_total)}
                    </div>
                  </div>
                </div>
                {Object.keys(cf.rule_deltas ?? {}).length > 0 && (
                  <div className="mt-2 overflow-x-auto">
                    <table className="w-full min-w-[600px] text-left text-[12px]">
                      <thead className="text-muted-foreground">
                        <tr className="border-b border-border">
                          <th className="py-1.5 pr-3 font-medium">对照规则</th>
                          <th className="py-1.5 pr-3 text-right font-medium">可算条数</th>
                          <th className="py-1.5 pr-3 text-right font-medium">触发条数</th>
                          <th className="py-1.5 text-right font-medium">对照差均值</th>
                        </tr>
                      </thead>
                      <tbody>
                        {Object.entries(cf.rule_deltas).map(([rule, slot]: [string, any]) => (
                          <tr key={rule} className="border-b border-border last:border-0">
                            <td className="py-1.5 pr-3">{rule}</td>
                            <td className="py-1.5 pr-3 text-right">{slot.n_available ?? 0}</td>
                            <td className="py-1.5 pr-3 text-right">{slot.n_triggered ?? 0}</td>
                            <td className="py-1.5 text-right">{safeMoney(slot.delta_mean)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                {Object.keys(cf.flags ?? {}).length > 0 && (
                  <p className="mt-1 text-[12px] text-muted-foreground">
                    成交限制标记：
                    {Object.entries(cf.flags).map(([k, v]) => `${k}×${v}`).join('，')}
                    （T+1/涨跌停/缺日线只表示「这个反事实不一定能成交」，不是买卖建议）
                  </p>
                )}
                <p className="mt-1 text-[12px] text-muted-foreground">{cf.note}</p>
              </div>

              <div>
                <h3 className="mb-1 flex items-center gap-2 text-[12px] font-medium text-foreground">
                  <CheckCircle2 className="h-3.5 w-3.5 text-primary" /> 行为提醒
                  {unread.length > 0 && <StatusChip tone="warning">{unread.length} 条未读</StatusChip>}
                </h3>
                {reminders.length === 0 ? (
                  <p className="text-[12px] text-muted-foreground">
                    本次没有达到提醒门槛的结论（样本不足或未达阈值时不会生成提醒）。
                  </p>
                ) : (
                  <ul className="space-y-1">
                    {reminders.map((r) => (
                      <li
                        key={r.id}
                        className="flex flex-wrap items-start justify-between gap-2 rounded-lg bg-s1 px-3 py-2 text-[12px]"
                      >
                        <div className="flex-1">
                          <div className="flex items-center gap-2">
                            <Grade value={r.evidence_grade} />
                            <span className="text-muted-foreground">样本 {r.sample_size}</span>
                            {r.acknowledged_at && <StatusChip tone="neutral">已读</StatusChip>}
                          </div>
                          <p className="mt-1 leading-relaxed text-foreground">{r.text}</p>
                        </div>
                        {!r.acknowledged_at && (
                          <Button size="sm" variant="ghost" onClick={() => void ack(r.id)}>
                            标记已读
                          </Button>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <p className="text-[12px] text-muted-foreground">
                本页只做复盘：不显示买卖建议、不自动下单、不把观察当成交。
              </p>
            </div>
          )}
        </Section>
      )}

      {notice && <p className="text-[12px] text-emerald-600">{notice}</p>}
      {error && (
        <p className="flex items-center gap-1 text-[12px] text-red-500">
          <AlertTriangle className="h-3.5 w-3.5" /> {error}
        </p>
      )}
    </div>
  )
}
