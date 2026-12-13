import { useCallback, useEffect, useMemo, useState } from 'react'
import { Loader2, Save, ShieldCheck } from 'lucide-react'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import { Button } from '@sida/base-ui/components/ui/button'
import {
  fetchCapabilityAdmin,
  saveCapabilityOverrides,
  type CapabilityAdminResp,
} from '@sida/api'

/**
 * 能力分层面板（P4b, 2026-12-13）—— owner 专属。
 *
 * 只允许调整 review / tracking 类能力（个人复盘、持续跟踪）；
 * 商业权限点（机会/三指标/暗盘/L2/竞价池）目录里 `overridable=false`，
 * 面板只读展示，后端也会拒绝写入 —— 档位调整不能变成偷偷改收费/开通。
 *
 * 默认（无覆盖）与收编前行为完全一致：所有「兼容存量」能力对免费账号继续开放。
 */
export function CapabilityTierSection() {
  const [data, setData] = useState<CapabilityAdminResp | null>(null)
  const [hidden, setHidden] = useState(false)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [draft, setDraft] = useState<Record<string, string>>({})
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')

  const apply = useCallback((d: CapabilityAdminResp) => {
    setData(d)
    setDraft({ ...(d.config?.tier_overrides ?? {}) })
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    setErr('')
    try {
      apply(await fetchCapabilityAdmin())
    } catch (error) {
      const text = error instanceof Error ? error.message : ''
      if (text.includes('403') || text.includes('管理员')) setHidden(true)
      else setErr('能力目录暂时读取失败，请稍后重试。')
    } finally {
      setLoading(false)
    }
  }, [apply])

  useEffect(() => { void load() }, [load])

  const overridable = useMemo(
    () => (data?.capabilities ?? []).filter(row => row.overridable),
    [data],
  )
  const locked = useMemo(
    () => (data?.capabilities ?? []).filter(row => !row.overridable),
    [data],
  )

  async function onSave() {
    if (saving) return
    setSaving(true)
    setMsg('')
    setErr('')
    try {
      // 只提交选择「跟随目录」以外的覆盖；空对象 = 全部回到目录声明口径
      const payload: Record<string, string> = {}
      for (const [code, tier] of Object.entries(draft)) {
        if (tier === 'free' || tier === 'pro') payload[code] = tier
      }
      apply(await saveCapabilityOverrides(payload))
      setMsg('已保存，30 秒内全部节点生效。')
    } catch (error) {
      setErr(error instanceof Error ? `保存失败：${error.message}` : '保存失败，请稍后重试。')
    } finally {
      setSaving(false)
    }
  }

  if (hidden) return null

  return <div className="space-y-5">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h3 className="flex items-center gap-2 text-[16px] font-semibold"><ShieldCheck size={18} />能力分层</h3>
        <p className="mt-2 max-w-3xl text-[14px] leading-7 text-muted-foreground">
          免费层是只读查询；Pro 含持续跟踪、个人复盘与高阶 API。这里只能调整复盘/跟踪类，
          商业权限（机会/三指标/暗盘/L2/竞价池）不可下放。默认口径 = 兼容存量，不回收已有访问。
        </p>
      </div>
      <Button type="button" className="h-11" disabled={saving || loading} onClick={() => void onSave()}>
        {saving ? <Loader2 size={16} className="animate-spin" /> : <Save size={16} />}
        {saving ? '保存中…' : '保存改档'}
      </Button>
    </div>

    {loading && !data && <p role="status" className="flex items-center gap-2 text-[14px] text-muted-foreground"><Loader2 size={16} className="animate-spin" />读取能力目录…</p>}
    {err && <p role="alert" className="text-[14px] text-amber-600">{err}</p>}
    {msg && <p role="status" className="text-[14px] text-emerald-600">{msg}</p>}

    {data && <>
      {data.gaps.length > 0 && <div className="rounded-xl bg-s2 p-4">
        <p className="text-[14px] font-medium">声明与生效的差异（{data.gaps.length} 项，需人工确认是否收紧）</p>
        <ul className="mt-2 space-y-1 text-[12px] leading-5 text-muted-foreground">
          {data.gaps.map(gap => <li key={gap.code}>{gap.name}：{gap.detail}</li>)}
        </ul>
      </div>}

      <div className="overflow-x-auto">
        <table className="w-full min-w-[560px] text-left">
          <thead><tr className="border-b border-border text-[12px] text-muted-foreground">
            <th className="py-2 font-medium">能力</th><th className="py-2 font-medium">目录档位</th>
            <th className="py-2 font-medium">免费账号当前</th><th className="py-2 font-medium">运行时覆盖</th>
          </tr></thead>
          <tbody className="divide-y divide-border">
            {overridable.map(row => {
              const member = row.effective.member
              return <tr key={row.code} className="align-middle">
                <td className="py-3 pr-4"><p className="text-[14px] font-medium">{row.name}</p><p className="mt-1 text-[12px] text-muted-foreground">{row.group} · {row.code}</p></td>
                <td className="py-3 pr-4"><StatusChip tone={row.tier === 'pro' ? 'info' : 'success'}>{row.tier === 'pro' ? 'Pro' : '免费'}</StatusChip></td>
                <td className="py-3 pr-4"><StatusChip tone={member.allowed ? 'success' : 'neutral'}>{member.allowed ? '可用' : '拒绝'}</StatusChip></td>
                <td className="py-3">
                  <label className="sr-only" htmlFor={`cap-${row.code}`}>{row.name} 运行时档位</label>
                  <select id={`cap-${row.code}`} value={draft[row.code] ?? ''} onChange={event => setDraft(prev => ({ ...prev, [row.code]: event.target.value }))}
                    className="h-10 rounded-lg border border-border bg-background px-2 text-[14px] outline-none focus-visible:ring-2 focus-visible:ring-primary">
                    <option value="">跟随目录（{row.tier === 'pro' ? 'Pro' : '免费'}）</option>
                    <option value="free">强制免费</option>
                    <option value="pro">强制 Pro</option>
                  </select>
                </td>
              </tr>
            })}
          </tbody>
        </table>
      </div>

      <div>
        <p className="text-[14px] font-medium">目录锁定、不可运行时改档（含全部商业权限）</p>
        <div className="mt-2 flex flex-wrap gap-2">{locked.map(row => <StatusChip key={row.code} tone="neutral">{row.name} · {row.tier === 'pro' ? 'Pro' : '免费'}</StatusChip>)}</div>
      </div>
      <p className="text-[12px] leading-6 text-muted-foreground">{data.note}</p>
    </>}
  </div>
}
