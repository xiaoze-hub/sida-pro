import { useCallback, useEffect, useMemo, useState } from 'react'
import { Loader2, RefreshCw } from 'lucide-react'
import {
  decisionsApi,
  getToken,
  type SignalGovernanceMetric,
  type SignalGovernanceResponse,
} from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import { useMyPermissions } from '@/hooks/useMyPermissions'
import { safeFixed, safePercent } from '@/lib/format'

/**
 * P2b 信号治理（决策账本页内）。
 *
 * 只做「展示 + 人工审批入口」：
 *  - 参数版本只追加；样本外只有参数版本在测试窗之前冻结才算真前向（pit_ok）；
 *  - 影子运行与漂移只是观测，页面不提供「一键生效」；
 *  - 生命周期变更必须「发起提案 → 审批」，服务端校验身份与权限；
 *  - 样本不足一律 `--` + 原因，不在前端自行推算。
 */
const STATE_ORDER = ['experiment', 'observe', 'production', 'degraded', 'paused', 'retired']
const STATE_TONE: Record<string, 'neutral' | 'info' | 'success' | 'warning' | 'danger'> = {
  experiment: 'neutral',
  observe: 'info',
  production: 'success',
  degraded: 'warning',
  paused: 'warning',
  retired: 'danger',
}
const ALLOWED: Record<string, string[]> = {
  experiment: ['observe', 'paused', 'retired'],
  observe: ['experiment', 'production', 'degraded', 'paused', 'retired'],
  production: ['degraded', 'paused', 'retired'],
  degraded: ['observe', 'production', 'paused', 'retired'],
  paused: ['experiment', 'observe', 'production', 'retired'],
  retired: [],
}
const VERDICT: Record<string, { label: string; tone: 'neutral' | 'info' | 'success' | 'warning' | 'danger' }> = {
  insufficient: { label: '样本不足', tone: 'neutral' },
  retrospective: { label: '回溯切分·非PIT', tone: 'warning' },
  oos: { label: '样本外(PIT)', tone: 'success' },
  stable: { label: '稳定', tone: 'neutral' },
  watch: { label: '观察', tone: 'warning' },
  drift: { label: '漂移', tone: 'danger' },
  unknown: { label: '样本不足', tone: 'neutral' },
  available: { label: '可比较', tone: 'info' },
  forward: { label: '前向观察', tone: 'info' },
}

function pct(v: number | null | undefined): string {
  return safePercent(v, 2, true)
}

function ciText(ci: [number | null, number | null] | undefined): string {
  if (!ci || ci[0] === null || ci[1] === null) return '区间不足'
  return `[${safeFixed(ci[0], 2)}, ${safeFixed(ci[1], 2)}]`
}

function Verdict({ value }: { value: string }) {
  const v = VERDICT[value] ?? { label: value, tone: 'neutral' as const }
  return <StatusChip tone={v.tone}>{v.label}</StatusChip>
}

function MetricRows({
  rows,
  kind,
  stateLabels,
}: {
  rows: SignalGovernanceMetric[]
  kind: 'oos' | 'drift' | 'ai_control' | 'shadow'
  stateLabels: Record<string, string>
}) {
  if (rows.length === 0) {
    return <p className="mt-2 text-[12px] text-muted-foreground">暂无观测（空即空，不补造）。</p>
  }
  return (
    <div className="mt-2 overflow-x-auto">
      <table className="w-full min-w-[700px] text-left text-[12px]">
        <thead className="text-muted-foreground">
          <tr className="border-b border-border">
            <th className="py-1.5 pr-3 font-medium">信号 / 持有期</th>
            {kind === 'oos' && (
              <>
                <th className="py-1.5 pr-3 font-medium">测试窗</th>
                <th className="py-1.5 pr-3 text-right font-medium">日/名额</th>
                <th className="py-1.5 pr-3 text-right font-medium">样本外增量</th>
              </>
            )}
            {kind === 'drift' && (
              <>
                <th className="py-1.5 pr-3 text-right font-medium">近段均值</th>
                <th className="py-1.5 pr-3 text-right font-medium">前段均值</th>
                <th className="py-1.5 pr-3 text-right font-medium">差值</th>
              </>
            )}
            {kind === 'ai_control' && (
              <>
                <th className="py-1.5 pr-3 text-right font-medium">AI 选中</th>
                <th className="py-1.5 pr-3 text-right font-medium">规则池全量</th>
                <th className="py-1.5 pr-3 text-right font-medium">增量</th>
              </>
            )}
            {kind === 'shadow' && (
              <>
                <th className="py-1.5 pr-3 text-right font-medium">已评估/待成熟</th>
                <th className="py-1.5 pr-3 text-right font-medium">均值收益</th>
                <th className="py-1.5 pr-3 text-right font-medium">胜率</th>
              </>
            )}
            <th className="py-1.5 pr-3 font-medium">结论</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((m) => (
            <tr key={`${m.metric_kind}-${m.signal_kind}-${m.horizon}-${m.arm}`} className="border-b border-border last:border-b-0">
              <td className="py-2 pr-3 align-top">
                <div className="font-medium">{m.signal_kind}</div>
                <div className="text-muted-foreground">T+{m.horizon}</div>
              </td>
              {kind === 'oos' && (
                <>
                  <td className="py-2 pr-3 align-top text-muted-foreground">
                    {m.window_start ?? '--'} ~ {m.window_end ?? '--'}
                    <div>{m.pit_ok ? '版本先冻结' : '版本晚于测试窗'}</div>
                  </td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">
                    {m.n_days}/{m.n_slots}
                  </td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">
                    {m.insufficient ? '--' : pct(m.delta_pct)}
                    <div className="text-[12px] text-muted-foreground">
                      {m.insufficient ? '样本不足' : `95% ${ciText(m.ci)}`}
                    </div>
                  </td>
                </>
              )}
              {kind === 'drift' && (
                <>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">{pct(m.value_pct)}</td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums text-muted-foreground">
                    {pct(m.control_pct)}
                  </td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">{pct(m.delta_pct)}</td>
                </>
              )}
              {kind === 'ai_control' && (
                <>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">{pct(m.value_pct)}</td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums text-muted-foreground">
                    {pct(m.control_pct)}
                  </td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">
                    {m.insufficient ? '--' : pct(m.delta_pct)}
                    <div className="text-[12px] text-muted-foreground">
                      {m.insufficient ? '样本不足' : `95% ${ciText(m.ci)}`}
                    </div>
                  </td>
                </>
              )}
              {kind === 'shadow' && (
                <>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">
                    {m.n_slots}/{m.n_control_slots}
                  </td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">{pct(m.value_pct)}</td>
                  <td className="py-2 pr-3 text-right align-top tabular-nums">
                    {m.win_rate === null || m.win_rate === undefined ? '--' : pct(m.win_rate * 100)}
                  </td>
                </>
              )}
              <td className="py-2 pr-3 align-top">
                <Verdict value={m.verdict} />
                <div className="mt-1 max-w-[260px] text-[12px] text-muted-foreground">
                  {String((m.detail?.reason as string) ?? '') ||
                    (kind === 'ai_control'
                      ? `池外 ${Number(m.detail?.outside_pool ?? 0)} 只仅计数；配对 ${Number(m.detail?.paired_days ?? 0)} 日`
                      : kind === 'shadow'
                        ? `待成熟 ${Number(m.detail?.pending ?? 0)} · 未知 ${Number(m.detail?.unknown ?? 0)}`
                        : '')}
                </div>
                {kind === 'shadow' && m.window_start && (
                  <div className="text-[12px] text-muted-foreground">自 {m.window_start} 起累积</div>
                )}
                {stateLabels[m.signal_kind] && (
                  <div className="text-[12px] text-muted-foreground">治理态 {stateLabels[m.signal_kind]}</div>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export default function SignalGovernanceSection() {
  const [data, setData] = useState<SignalGovernanceResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [subject, setSubject] = useState('')
  const [target, setTarget] = useState('')
  const [reason, setReason] = useState('')

  const { permissions } = useMyPermissions(getToken())
  const canManage = permissions?.has('manage_settings') ?? false

  const load = useCallback(async () => {
    setLoading(true)
    setErr(null)
    try {
      const next = await decisionsApi.signalGovernance()
      setData(next)
    } catch (e) {
      setErr(e instanceof Error ? e.message : '信号治理加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const states = useMemo(() => data?.lifecycle?.states ?? [], [data])
  const stateLabels = useMemo(() => data?.state_labels ?? {}, [data])
  const labels = stateLabels
  const current = useMemo(
    () => Object.fromEntries(states.map((s) => [s.subject_key, s.state])) as Record<string, string>,
    [states],
  )
  const activeSubject = subject || states[0]?.subject_key || ''
  const allowedTargets = useMemo(
    () => (activeSubject ? ALLOWED[current[activeSubject]] ?? [] : []),
    [activeSubject, current],
  )
  const activeTarget = allowedTargets.includes(target) ? target : allowedTargets[0] ?? ''
  const pending = useMemo(
    () => (data?.lifecycle?.proposals ?? []).filter((p) => p.status === 'pending'),
    [data],
  )

  const refresh = async () => {
    setBusy(true)
    setMsg(null)
    try {
      await decisionsApi.refreshSignalGovernance(180)
      await load()
      setMsg('治理观测已刷新（只追加，不改状态与权重）')
    } catch (e) {
      setMsg(e instanceof Error ? e.message : '刷新失败')
    } finally {
      setBusy(false)
    }
  }

  const propose = async () => {
    setBusy(true)
    setMsg(null)
    try {
      const r = await decisionsApi.proposeSignalTransition({
        subject_key: activeSubject,
        to_state: activeTarget,
        reason,
      })
      setMsg(`已发起提案 #${r.proposal_id}：${labels[current[activeSubject]] ?? current[activeSubject]} → ${labels[activeTarget] ?? activeTarget}；需审批后才生效`)
      setReason('')
      await load()
    } catch (e) {
      setMsg(e instanceof Error ? e.message : '发起提案失败')
    } finally {
      setBusy(false)
    }
  }

  const decide = async (id: number, approve: boolean) => {
    setBusy(true)
    setMsg(null)
    try {
      await (approve
        ? decisionsApi.approveSignalTransition(id)
        : decisionsApi.rejectSignalTransition(id))
      setMsg(approve ? `提案 #${id} 已审批通过` : `提案 #${id} 已驳回`)
      await load()
    } catch (e) {
      setMsg(e instanceof Error ? e.message : '审批失败')
    } finally {
      setBusy(false)
    }
  }

  const available = data?.available === true

  return (
    <details className="analysis-section" data-testid="signal-governance" open>
      <summary className="cursor-pointer list-none">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-[16px] font-semibold">信号治理（样本外 · 影子 · 漂移 · 生命周期）</h2>
          <span className="text-[12px] text-muted-foreground">
            {available ? `快照 ${data?.as_of_date ?? '--'}` : '无观测'}
          </span>
        </div>
      </summary>

      <div className="mt-4 border-t border-border pt-4">
        <p className="text-[12px] leading-relaxed text-muted-foreground">
          参数版本只追加不覆盖；滚动样本外只有参数版本在测试窗前冻结才算真前向。影子运行只向前累积观测，
          漂移只给标签，二者都不会自动改生产权重。生命周期变更必须由有权限账号发起并经审批，审计只追加。
          无样本一律不给数字。
        </p>
        {data?.note && <p className="mt-1 text-[12px] text-muted-foreground">{data.note}</p>}

        <div className="mt-2 flex flex-wrap items-center gap-2">
          {canManage && (
            <Button size="sm" variant="outline" disabled={busy || loading} onClick={() => void refresh()}>
              {busy ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : <RefreshCw className="mr-1 h-3 w-3" />}
              刷新治理观测
            </Button>
          )}
          <Button size="sm" variant="ghost" disabled={loading} onClick={() => void load()}>
            重读
          </Button>
          {msg && <span className="text-[12px] text-muted-foreground">{msg}</span>}
        </div>

        {loading && (
          <p className="mt-3 flex items-center gap-2 text-[14px] text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" /> 加载治理数据…
          </p>
        )}
        {!loading && err && <p className="mt-3 text-[14px] text-red-500">信号治理加载失败：{err}</p>}
        {!loading && !err && data && !available && (
          <p className="mt-3 text-[14px] text-muted-foreground">
            暂无治理观测：{data.reason ?? '未生成'}（空即空；交易日 18:50 自动刷新）。
          </p>
        )}

        {available && (
          <div className="mt-4 space-y-6">
            <section>
              <h3 className="text-[14px] font-medium">参数版本冻结</h3>
              {data!.params.length === 0 ? (
                <p className="mt-1 text-[12px] text-muted-foreground">尚无冻结版本。</p>
              ) : (
                <div className="mt-2 overflow-x-auto">
                  <table className="w-full min-w-[560px] text-left text-[12px]">
                    <thead className="text-muted-foreground">
                      <tr className="border-b border-border">
                        <th className="py-1.5 pr-3 font-medium">信号</th>
                        <th className="py-1.5 pr-3 text-right font-medium">版本</th>
                        <th className="py-1.5 pr-3 font-medium">指纹</th>
                        <th className="py-1.5 pr-3 font-medium">冻结时点 / 冻结人</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data!.params.map((p) => (
                        <tr key={`${p.signal_kind}-${p.version}`} className="border-b border-border last:border-b-0">
                          <td className="py-1.5 pr-3 font-medium">{p.signal_kind}</td>
                          <td className="py-1.5 pr-3 text-right tabular-nums">v{p.version}</td>
                          <td className="py-1.5 pr-3 text-muted-foreground">{p.params_hash.slice(0, 12)}…</td>
                          <td className="py-1.5 pr-3 text-muted-foreground">
                            {p.frozen_at} · {p.frozen_by || '--'}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section>
              <h3 className="text-[14px] font-medium">滚动样本外（3 折 × 20 交易日）</h3>
              <MetricRows rows={data!.oos} kind="oos" stateLabels={labels} />
            </section>

            <section>
              <h3 className="text-[14px] font-medium">漂移监测（近 20 日 vs 前 20 日）</h3>
              <MetricRows rows={data!.drift} kind="drift" stateLabels={labels} />
            </section>

            <section>
              <h3 className="text-[14px] font-medium">前向影子运行</h3>
              <MetricRows rows={data!.shadow} kind="shadow" stateLabels={labels} />
            </section>

            <section>
              <h3 className="text-[14px] font-medium">同一候选来源：有无 AI 对照</h3>
              <MetricRows rows={data!.ai_control} kind="ai_control" stateLabels={labels} />
            </section>

            <section>
              <h3 className="text-[14px] font-medium">生命周期与审批审计</h3>
              {states.length === 0 ? (
                <p className="mt-1 text-[12px] text-muted-foreground">尚未登记信号状态。</p>
              ) : (
                <div className="mt-2 flex flex-wrap gap-2">
                  {states
                    .slice()
                    .sort((a, b) => STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state))
                    .map((s) => (
                      <span key={s.subject_key} className="inline-flex items-center gap-2 rounded-md border border-border px-2 py-1 text-[12px]">
                        <span className="font-medium">{s.subject_key}</span>
                        <StatusChip tone={STATE_TONE[s.state] ?? 'neutral'}>
                          {labels[s.state] ?? s.state}
                        </StatusChip>
                      </span>
                    ))}
                </div>
              )}

              {pending.length > 0 && (
                <div className="mt-3">
                  <p className="text-[12px] font-medium">待审批提案</p>
                  <ul className="mt-1 space-y-2">
                    {pending.map((p) => (
                      <li key={p.proposal_id} className="border-t border-border pt-2">
                        <div className="flex flex-wrap items-center gap-2 text-[12px]">
                          <span className="font-medium">#{p.proposal_id}</span>
                          <span>
                            {p.subject_key}：{labels[p.from_state] ?? p.from_state} →{' '}
                            {labels[p.to_state] ?? p.to_state}
                          </span>
                          <span className="text-muted-foreground">发起人 {p.actor_id || '--'} · {p.created_at}</span>
                          {canManage && (
                            <span className="flex gap-1">
                              <Button size="sm" variant="outline" disabled={busy} onClick={() => void decide(p.proposal_id, true)}>
                                通过
                              </Button>
                              <Button size="sm" variant="ghost" disabled={busy} onClick={() => void decide(p.proposal_id, false)}>
                                驳回
                              </Button>
                            </span>
                          )}
                        </div>
                        <p className="mt-1 text-[12px] text-muted-foreground">原因：{p.reason}</p>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {canManage ? (
                <div className="mt-4 border-t border-border pt-3">
                  <p className="text-[12px] font-medium">发起变更（需审批后才生效）</p>
                  <div className="mt-2 flex flex-wrap items-end gap-2">
                    <label className="text-[12px] text-muted-foreground">
                      信号
                      <select
                        className="mt-1 block h-8 rounded-md border border-border bg-s1 px-2 text-[12px]"
                        value={activeSubject}
                        onChange={(e) => setSubject(e.target.value)}
                      >
                        {states.map((s) => (
                          <option key={s.subject_key} value={s.subject_key}>
                            {s.subject_key}（{labels[s.state] ?? s.state}）
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="text-[12px] text-muted-foreground">
                      目标状态
                      <select
                        className="mt-1 block h-8 rounded-md border border-border bg-s1 px-2 text-[12px]"
                        value={activeTarget}
                        onChange={(e) => setTarget(e.target.value)}
                      >
                        {allowedTargets.map((t) => (
                          <option key={t} value={t}>{labels[t] ?? t}</option>
                        ))}
                      </select>
                    </label>
                    <label className="min-w-[240px] flex-1 text-[12px] text-muted-foreground">
                      原因（≥4 字，写清证据）
                      <input
                        className="mt-1 block h-8 w-full rounded-md border border-border bg-s1 px-2 text-[12px]"
                        value={reason}
                        onChange={(e) => setReason(e.target.value)}
                        placeholder="例如：样本外 3 折均为正且影子累计达标"
                      />
                    </label>
                    <Button
                      size="sm"
                      disabled={busy || !activeSubject || !activeTarget || reason.trim().length < 4 || allowedTargets.length === 0}
                      onClick={() => void propose()}
                    >
                      发起提案
                    </Button>
                  </div>
                  {allowedTargets.length === 0 && (
                    <p className="mt-1 text-[12px] text-muted-foreground">当前状态没有可迁移目标（淘汰为终态）。</p>
                  )}
                  {msg && <p className="mt-1 text-[12px] text-muted-foreground">{msg}</p>}
                </div>
              ) : (
                <p className="mt-2 text-[12px] text-muted-foreground">
                  当前账号只有查看权限；变更需 `设置管理` 权限。
                </p>
              )}

              {(data!.lifecycle?.events ?? []).length > 0 && (
                <div className="mt-4">
                  <p className="text-[12px] font-medium">最近审计（只追加）</p>
                  <ul className="mt-1 space-y-1">
                    {data!.lifecycle.events.slice(0, 8).map((e) => (
                      <li key={e.id} className="text-[12px] text-muted-foreground">
                        #{e.id} {e.created_at} · {e.subject_key} · {e.event_type} ·{' '}
                        {e.from_state ?? '—'}→{e.to_state ?? '—'} · {e.actor_id || 'system'}
                        {e.reason ? ` · ${e.reason}` : ''}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </section>
          </div>
        )}
      </div>
    </details>
  )
}
