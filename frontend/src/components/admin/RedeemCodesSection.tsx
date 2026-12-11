/**
 * Admin → Pro 兑换码管理（2026-12-11）。
 *
 * 背景：支付宝 SkillPay / WorkBuddy 只卖代码 —— 付款后发一串兑换码，用户到 `/tiers` 自助兑换。
 * 这里给 owner 三件事：批量生成、看谁兑了、作废没用掉的；外加一个「按用户名人工开通」售后兜底。
 *
 * 权限仍由后端保证（`require_owner`），前端只负责操作与展示。
 */
import { useCallback, useMemo, useState } from 'react'
import { Ban, Copy, Loader2, Plus, RefreshCw, Ticket, UserCheck } from 'lucide-react'
import { createRedeemCodes, grantPro, voidRedeemCode, type RedeemCodeItem } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { Input } from '@sida/base-ui/components/ui/input'
import { Label } from '@sida/base-ui/components/ui/label'
import { useToast } from '@sida/base-ui/components/ui/toast'
import { useApiQuery } from '@/hooks/useApiQuery'
import { Section, EmptyState } from '@/components/dev/DevPageLayout'

const STATUS_TABS = [
  { key: '', label: '全部' },
  { key: 'unused', label: '未使用' },
  { key: 'used', label: '已使用' },
  { key: 'void', label: '已作废' },
] as const

const CHANNEL_OPTIONS = [
  { value: 'manual', label: '人工 / 售后' },
  { value: 'alipay', label: '支付宝 SkillPay' },
  { value: 'workbuddy', label: 'WorkBuddy' },
] as const

const CHANNEL_LABEL: Record<string, string> = Object.fromEntries(
  CHANNEL_OPTIONS.map(o => [o.value, o.label]),
)

const STATUS_BADGE: Record<string, { text: string; className: string }> = {
  unused: { text: '未使用', className: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400' },
  used: { text: '已使用', className: 'border-border bg-s3 text-muted-foreground' },
  void: { text: '已作废', className: 'border-amber-500/20 bg-amber-500/10 text-amber-400' },
}

export function RedeemCodesSection() {
  const { toast } = useToast()
  const [status, setStatus] = useState<string>('')
  const [count, setCount] = useState('5')
  const [days, setDays] = useState('30')
  const [channel, setChannel] = useState<string>('manual')
  const [note, setNote] = useState('')
  const [creating, setCreating] = useState(false)
  const [lastCodes, setLastCodes] = useState<string[]>([])
  const [actionId, setActionId] = useState<number | null>(null)

  // 人工开通
  const [grantUser, setGrantUser] = useState('')
  const [grantDays, setGrantDays] = useState('30')
  const [grantNote, setGrantNote] = useState('')
  const [granting, setGranting] = useState(false)

  const { data, isLoading, refetch } = useApiQuery<{
    ok: boolean
    items: RedeemCodeItem[]
    summary: { unused: number; used: number; void: number }
  }>(['admin-redeem-codes', status], `/pro/admin/redeem-codes?limit=200${status ? `&status=${status}` : ''}`)

  const items = useMemo(() => data?.items ?? [], [data])
  const summary = data?.summary

  const onCreate = useCallback(async () => {
    setCreating(true)
    try {
      const out = await createRedeemCodes({
        count: Number(count) || 1,
        days: Number(days) || 30,
        channel,
        note: note.trim(),
      })
      setLastCodes(out.codes)
      setNote('')
      toast(`已生成 ${out.count} 个兑换码（${out.days} 天）`, 'success')
      void refetch()
    } catch (e) {
      toast(e instanceof Error ? e.message : '生成失败', 'error')
    } finally {
      setCreating(false)
    }
  }, [count, days, channel, note, refetch, toast])

  const onCopyAll = useCallback(async () => {
    if (!lastCodes.length) return
    try {
      await navigator.clipboard.writeText(lastCodes.join('\n'))
      toast(`已复制 ${lastCodes.length} 个兑换码`, 'success')
    } catch {
      toast('复制失败，请手动选择', 'error')
    }
  }, [lastCodes, toast])

  const onCopyOne = useCallback(
    async (code: string) => {
      try {
        await navigator.clipboard.writeText(code)
        toast('已复制', 'success')
      } catch {
        toast('复制失败，请手动选择', 'error')
      }
    },
    [toast],
  )

  const onVoid = useCallback(
    async (row: RedeemCodeItem) => {
      if (!window.confirm(`作废兑换码 ${row.code}？作废后不能再兑换。`)) return
      setActionId(row.id)
      try {
        await voidRedeemCode(row.id)
        toast('已作废', 'success')
        void refetch()
      } catch (e) {
        toast(e instanceof Error ? e.message : '作废失败', 'error')
      } finally {
        setActionId(null)
      }
    },
    [refetch, toast],
  )

  const onGrant = useCallback(async () => {
    const username = grantUser.trim()
    if (!username) return
    setGranting(true)
    try {
      const out = await grantPro(username, Number(grantDays) || 30, grantNote.trim())
      toast(`已为 ${out.username} 开通 Pro ${out.days} 天，到期 ${out.expires_at?.slice(0, 10) ?? '按后台记录'}`, 'success')
      setGrantUser('')
      setGrantNote('')
    } catch (e) {
      toast(e instanceof Error ? e.message : '开通失败', 'error')
    } finally {
      setGranting(false)
    }
  }, [grantUser, grantDays, grantNote, toast])

  return (
    <Section
      id="sec-redeem"
      title="Pro 兑换码"
      description="渠道只卖代码：批量生成兑换码 → 用户到「账户方案」页兑换开通；作废与人工开通都在这里"
      action={
        <div className="flex items-center gap-2">
          {summary && (
            <span className="text-[12px] text-muted-foreground">
              未用 {summary.unused} · 已用 {summary.used} · 作废 {summary.void}
            </span>
          )}
          <Button size="sm" variant="outline" className="h-8" onClick={() => void refetch()}>
            <RefreshCw className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">刷新</span>
          </Button>
        </div>
      }
    >
      {/* 生成 */}
      <div className="mb-4 grid gap-3 sm:grid-cols-[90px_100px_170px_1fr_auto] sm:items-end">
        <div>
          <Label className="text-[12px]">数量</Label>
          <Input className="h-9" type="number" min={1} max={200} value={count} onChange={e => setCount(e.target.value)} />
        </div>
        <div>
          <Label className="text-[12px]">有效天数</Label>
          <Input className="h-9" type="number" min={1} value={days} onChange={e => setDays(e.target.value)} />
        </div>
        <div>
          <Label className="text-[12px]">渠道</Label>
          <select
            className="h-9 w-full rounded-md border border-border bg-background px-2 text-[14px] text-foreground outline-none focus-visible:ring-2 focus-visible:ring-primary"
            value={channel}
            onChange={e => setChannel(e.target.value)}
          >
            {CHANNEL_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>{o.label}</option>
            ))}
          </select>
        </div>
        <div>
          <Label className="text-[12px]">备注（发给谁 / 订单号，便于对账）</Label>
          <Input className="h-9" value={note} onChange={e => setNote(e.target.value)} placeholder="如：支付宝订单 20261211xxxx" maxLength={255} />
        </div>
        <Button className="h-9" onClick={() => void onCreate()} disabled={creating}>
          {creating ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
          生成
        </Button>
      </div>

      {lastCodes.length > 0 && (
        <div className="card-surface mb-4 rounded-lg bg-s1 px-3 py-2.5">
          <div className="mb-2 flex flex-wrap items-center gap-3">
            <Ticket className="h-4 w-4 text-primary" />
            <span className="text-[12px] text-muted-foreground">刚生成 {lastCodes.length} 个（明文只在这里显示，列表里也能再取）：</span>
            <Button size="sm" variant="ghost" className="h-7" onClick={() => void onCopyAll()}>
              <Copy className="h-3.5 w-3.5" />复制全部
            </Button>
          </div>
          <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all font-mono text-[12px] leading-5 text-foreground">{lastCodes.join('\n')}</pre>
        </div>
      )}

      {/* 状态筛选 */}
      <div className="mb-3 flex flex-wrap gap-1.5">
        {STATUS_TABS.map(tab => (
          <Button
            key={tab.key || 'all'}
            size="sm"
            variant={status === tab.key ? 'default' : 'outline'}
            className="h-7 text-[12px]"
            onClick={() => setStatus(tab.key)}
          >
            {tab.label}
          </Button>
        ))}
      </div>

      {/* 列表 */}
      {isLoading ? (
        <div className="flex items-center gap-2 text-[12px] text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" /> 加载中…
        </div>
      ) : items.length === 0 ? (
        <EmptyState icon={<Ticket className="h-8 w-8" />} title="还没有兑换码" desc="生成一批发给渠道购买的用户" />
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-[12px]">
            <thead>
              <tr className="border-b border-border text-left text-muted-foreground">
                <th className="py-2 pr-4 font-normal">兑换码</th>
                <th className="py-2 pr-4 font-normal">渠道</th>
                <th className="py-2 pr-4 font-normal">天数</th>
                <th className="py-2 pr-4 font-normal">状态</th>
                <th className="py-2 pr-4 font-normal">兑换人</th>
                <th className="py-2 pr-4 font-normal">兑换时间</th>
                <th className="py-2 pr-4 font-normal">备注</th>
                <th className="py-2 font-normal">操作</th>
              </tr>
            </thead>
            <tbody>
              {items.map(row => {
                const badge = STATUS_BADGE[row.status] ?? { text: row.status, className: 'border-border bg-s3 text-muted-foreground' }
                return (
                  <tr key={row.id} className="border-b border-border">
                    <td className="py-2 pr-4 font-mono tracking-wider text-foreground">{row.code}</td>
                    <td className="py-2 pr-4 text-muted-foreground">{CHANNEL_LABEL[row.channel] ?? (row.channel || '—')}</td>
                    <td className="py-2 pr-4 tabular-nums">{row.days}</td>
                    <td className="py-2 pr-4">
                      <span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[12px] ${badge.className}`}>{badge.text}</span>
                    </td>
                    <td className="py-2 pr-4 text-muted-foreground">{row.redeemed_username || '—'}</td>
                    <td className="py-2 pr-4 whitespace-nowrap text-muted-foreground">{row.redeemed_at?.slice(0, 16).replace('T', ' ') || '—'}</td>
                    <td className="max-w-[220px] truncate text-muted-foreground" title={row.note}>{row.note || '—'}</td>
                    <td className="py-2">
                      <div className="flex items-center gap-1">
                        <Button size="sm" variant="ghost" className="h-7" onClick={() => void onCopyOne(row.code)}>
                          <Copy className="h-3.5 w-3.5" />
                        </Button>
                        {row.status === 'unused' && (
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7"
                            disabled={actionId === row.id}
                            onClick={() => void onVoid(row)}
                          >
                            <Ban className="h-3.5 w-3.5" />
                          </Button>
                        )}
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* 人工开通 */}
      <div className="mt-5 border-t border-border pt-4">
        <div className="mb-2 flex items-center gap-2">
          <UserCheck className="h-4 w-4 text-primary" />
          <span className="text-[14px] font-medium text-foreground">人工开通 Pro（售后兜底）</span>
          <span className="text-[12px] text-muted-foreground">按用户名直接开通，不消耗兑换码；有效期从现有到期时间叠加</span>
        </div>
        <div className="grid gap-3 sm:grid-cols-[220px_100px_1fr_auto] sm:items-end">
          <div>
            <Label className="text-[12px]">用户名</Label>
            <Input className="h-9" value={grantUser} onChange={e => setGrantUser(e.target.value)} placeholder="平台用户名" maxLength={64} />
          </div>
          <div>
            <Label className="text-[12px]">天数</Label>
            <Input className="h-9" type="number" min={1} value={grantDays} onChange={e => setGrantDays(e.target.value)} />
          </div>
          <div>
            <Label className="text-[12px]">备注</Label>
            <Input className="h-9" value={grantNote} onChange={e => setGrantNote(e.target.value)} placeholder="如：支付宝订单核对后补偿" maxLength={255} />
          </div>
          <Button className="h-9" disabled={granting || !grantUser.trim()} onClick={() => void onGrant()}>
            {granting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <UserCheck className="h-3.5 w-3.5" />}
            开通
          </Button>
        </div>
      </div>
    </Section>
  )
}
