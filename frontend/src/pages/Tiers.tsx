import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { GithubMark } from '@/components/icons/GithubMark'
import { usePublicSeo } from '@/hooks/use-public-seo'
import { Link } from 'react-router-dom'
import { ArrowRight, ArrowUpRight, Check, Loader2, Server } from 'lucide-react'
import { authApi, applyPro, fetchCapabilities, fetchProApplyStatus, fetchTiers, isAuthenticated, redeemProCode } from '@sida/api'
import type { CapabilitiesMe, CapabilityRow, ProApplyStatus, TierRow, TiersResp } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import PageHeader from '@/components/PageHeader'
import { PublicSiteFrame } from '@/components/public/PublicSiteChrome'
import { PROJECT_REPOSITORY, COMMUNITY_DEPLOYMENT, COMMUNITY_LICENSE, COMMUNITY_REPOSITORY } from '@/lib/product-links'

function GroupItems({ items, otherItems }: { items: string[]; otherItems: Set<string> }) {
  if (items.length === 0) return <p className="text-[12px] leading-6 text-muted-foreground">当前档位未列出此项</p>
  return <ul className="space-y-2">{items.map(item => <li key={item} className="flex items-start gap-2 text-[14px] leading-6"><Check size={16} className={`mt-1 shrink-0 ${otherItems.has(item) ? 'text-muted-foreground' : 'text-primary'}`} /><span>{item}</span></li>)}</ul>
}

// 方案对比四列：能看什么 / 能写什么 / 额度/限制 / 如何开通（其它服务端分组原样附后）。
function TierComparison({ row, otherItems, limits, howto }: { row: TierRow; otherItems: Set<string>; limits: ReactNode; howto: ReactNode }) {
  const itemsOf = (group: string) => row.groups.find(item => item.group === group)?.items ?? []
  const otherGroups = row.groups.filter(item => item.group !== '浏览' && item.group !== '操作')
  return <dl className="mb-5 space-y-5 text-[14px] leading-6">
    <div>
      <dt className="mb-2 font-semibold">能看什么（可查）</dt>
      <dd><GroupItems items={itemsOf('浏览')} otherItems={otherItems} /></dd>
    </div>
    <div>
      <dt className="mb-2 font-semibold">能写什么（可写与操作）</dt>
      <dd><GroupItems items={itemsOf('操作')} otherItems={otherItems} /></dd>
    </div>
    {otherGroups.map(group => <div key={group.group}>
      <dt className="mb-2 font-semibold">{group.group === '管理' ? '管理操作' : group.group}</dt>
      <dd><GroupItems items={group.items} otherItems={otherItems} /></dd>
    </div>)}
    <div>
      <dt className="mb-2 font-semibold">额度/限制</dt>
      <dd className="text-muted-foreground">{limits}</dd>
    </div>
    <div>
      <dt className="mb-2 font-semibold">如何开通</dt>
      <dd className="text-muted-foreground">开通方式：{howto}</dd>
    </div>
  </dl>
}

// 声明档位与当前生效权限分开，保留试用和存量兼容说明。
function CapabilityList({ caps, groups, mine }: { caps: CapabilityRow[]; groups: string[]; mine: CapabilitiesMe | null }) {
  return <div className="space-y-6">{groups.map(group => <div key={group}>
    <h3 className="text-[14px] font-semibold">{group}</h3>
    <ul className="mt-3 divide-y divide-border border-y border-border">
      {caps.filter(cap => cap.group === group).map(cap => {
        const my = mine?.capabilities.find(item => item.code === cap.code)
        const hint = cap.free_allowance ?? (cap.tier === 'free' ? '免费档能力' : '目标档位为 Pro')
        return <li key={cap.code} className="flex flex-wrap items-center justify-between gap-3 py-3">
          <div className="min-w-0">
            <p className="text-[14px] font-medium">{cap.name}</p>
            <p className="mt-1 text-[12px] leading-5 text-muted-foreground">{hint}{cap.legacy_compat ? ' · 当前对免费账号仍开放（兼容存量）' : ''}</p>
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-2">
            {cap.tier === 'free' ? <StatusChip tone="success">免费</StatusChip> : <StatusChip tone="info">Pro</StatusChip>}
            {my && <StatusChip tone={my.allowed === null ? 'neutral' : my.allowed ? 'success' : 'neutral'}>{my.allowed === null ? '按 API Key 档位' : my.allowed ? (my.source === 'trial' && my.trial_remaining !== null ? `试用 · 今日剩 ${my.trial_remaining} 次` : '当前可用') : '未开通'}</StatusChip>}
          </div>
        </li>
      })}
    </ul>
  </div>)}</div>
}

// 账户能力、额度和申请状态均来自本实例；社区部署版有独立许可与功能边界。
export default function Tiers() {
  usePublicSeo('/tiers')
  const [data, setData] = useState<TiersResp | null>(null)
  const [err, setErr] = useState('')
  const [loading, setLoading] = useState(true)
  const [loggedIn] = useState(() => isAuthenticated())
  const [registration, setRegistration] = useState<'open' | 'closed' | 'invite' | 'unknown' | 'loading'>('loading')
  useEffect(() => {
    if (loggedIn) return
    let active = true
    authApi.status().then(result => {
      if (active) setRegistration(result.register_mode ?? 'unknown')
    }).catch(() => { if (active) setRegistration('unknown') })
    return () => { active = false }
  }, [loggedIn])
  const [status, setStatus] = useState<ProApplyStatus | null>(null)
  const [statusLoading, setStatusLoading] = useState(loggedIn)
  const [statusError, setStatusError] = useState(false)
  const [applying, setApplying] = useState(false)
  const [submitted, setSubmitted] = useState(false)
  const [msg, setMsg] = useState('')
  const [redeemCode, setRedeemCode] = useState('')
  const [redeemBusy, setRedeemBusy] = useState(false)
  const [redeemMsg, setRedeemMsg] = useState('')
  const [copied, setCopied] = useState(false)
  // 我的能力（登录后读取；失败不阻塞档位展示，也不编造「可用」）
  const [mine, setMine] = useState<CapabilitiesMe | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setErr('')
    try { setData(await fetchTiers()) }
    catch { setErr('账户方案暂时无法读取，请稍后重试。') }
    finally { setLoading(false) }
  }, [])
  const loadStatus = useCallback(async () => {
    setStatusLoading(true)
    setStatusError(false)
    try { setStatus(await fetchProApplyStatus()) }
    catch { setStatusError(true) }
    finally { setStatusLoading(false) }
  }, [])
  useEffect(() => { void load(); if (loggedIn) void loadStatus() }, [load, loadStatus, loggedIn])
  useEffect(() => {
    if (!loggedIn) { setMine(null); return }
    let alive = true
    fetchCapabilities().then(out => { if (alive) setMine(out) }).catch(() => { if (alive) setMine(null) })
    return () => { alive = false }
  }, [loggedIn])

  async function onApply() {
    if (applying) return
    setApplying(true)
    setMsg('')
    try {
      await applyPro('来自账户方案页申请')
      setSubmitted(true)
      setMsg('申请已提交，等待管理员审核。')
      // 提交成功后即使刷新失败，也保留已提交状态，避免误报失败和重复申请。
      try { setStatus(await fetchProApplyStatus()) } catch { /* 下次打开页面再读取最新状态 */ }
    } catch (error) { setMsg(error instanceof Error ? `提交失败：${error.message}` : '提交失败，请稍后再试。') }
    finally { setApplying(false) }
  }

  async function onRedeem() {
    const code = redeemCode.trim()
    if (!code || redeemBusy) return
    setRedeemBusy(true)
    setRedeemMsg('')
    try {
      const out = await redeemProCode(code)
      setRedeemMsg(`兑换成功：Pro 已开通 ${out.days} 天，到期 ${out.expires_at?.slice(0, 10) ?? '按后台记录'}。`)
      setRedeemCode('')
      try { setStatus(await fetchProApplyStatus()) } catch { /* 下次打开页面再读 */ }
    } catch (error) {
      setRedeemMsg(error instanceof Error ? `兑换失败：${error.message}` : '兑换失败，请稍后再试。')
    } finally { setRedeemBusy(false) }
  }

  async function copyWechat() {
    const wx = data?.pro_contact?.wechat
    if (!wx) return
    try { await navigator.clipboard.writeText(wx); setCopied(true); window.setTimeout(() => setCopied(false), 1600) } catch { /* 复制失败时用户可手选文本 */ }
  }

  const free = data?.tiers.find(tier => tier.key === 'member')
  const pro = data?.tiers.find(tier => tier.key === 'pro')
  const freeItems = new Set((free?.groups ?? []).flatMap(group => group.items))
  const proItems = new Set((pro?.groups ?? []).flatMap(group => group.items))
  const approved = status?.application?.status === 'approved' || ['pro', 'owner', 'admin'].includes(status?.role ?? '')
  const pending = submitted || status?.application?.status === 'pending'
  const canRegister = registration === 'open' || registration === 'invite'
  const freeAction = loggedIn || canRegister ? (
    <Button asChild variant="outline" className="h-11">
      <Link to={loggedIn ? '/' : '/login?mode=register'}>
        {loggedIn ? '返回工作台' : registration === 'invite' ? '已有邀请码，去注册' : '注册免费账户'}
        <ArrowRight size={16} />
      </Link>
    </Button>
  ) : <Button asChild variant="outline" className="h-11"><Link to="/login">前往登录</Link></Button>
  const proAction = !loggedIn ? <Button asChild className="h-11"><Link to="/login">登录后申请 Pro<ArrowRight size={16} /></Link></Button>
    : statusLoading ? <span className="flex min-h-11 items-center gap-2 text-[14px] text-muted-foreground"><Loader2 size={16} className="animate-spin" />读取账户状态…</span>
    : statusError ? <Button variant="outline" className="h-11" onClick={() => void loadStatus()}>重试读取账户状态</Button>
    : approved ? <StatusChip tone="success"><Check size={14} />已开通 Pro</StatusChip>
    : <Button className="h-11" disabled={applying || pending} onClick={onApply}>{applying && <Loader2 size={16} className="animate-spin" />}{applying ? '提交中…' : pending ? '申请审核中' : status?.application?.status === 'rejected' ? '重新申请 Pro' : '申请 Pro'}{!applying && !pending && <ArrowRight size={16} />}</Button>

  return <PublicSiteFrame enabled={!loggedIn}>
    <main className={loggedIn ? 'page-container space-y-8' : 'mx-auto max-w-7xl space-y-10 px-5 py-10 sm:px-8 sm:py-12'}>
      {loggedIn ? <PageHeader title="账户方案" description="选择当前实例的账户权限，或了解社区版自行部署。" /> : <header className="max-w-3xl">
        <p className="mb-4 text-[12px] font-medium tracking-widest text-primary">账户与部署</p>
        <h1 className="whitespace-nowrap text-balance text-[28px] font-semibold leading-tight tracking-tight sm:text-[36px]">选择账户方案</h1>
        <p className="mt-4 text-[16px] leading-8 text-muted-foreground">{registration === 'invite' ? '本实例采用邀请制。请先向管理员申请邀请码，再注册免费账户。'
            : registration === 'open' ? '本实例开放注册，可直接注册免费账户。'
              : registration === 'closed' ? '本实例暂停注册，已有账户可登录。'
                : registration === 'loading' ? '正在读取注册方式…' : '注册方式暂未取得，请在登录页确认或咨询管理员。'}</p>
      </header>}

      <section aria-labelledby="community-title" className="grid items-center gap-6 rounded-xl bg-card p-6 sm:p-8 lg:grid-cols-[minmax(0,1fr)_auto]">
        <div className="min-w-0"><div className="mb-3 flex flex-wrap items-center gap-2"><GithubMark size={20} /><h2 id="community-title" className="text-[20px] font-semibold">社区开源版 · 免费自行部署</h2><StatusChip>AGPL-3.0</StatusChip></div>
          <p className="max-w-2xl text-[14px] leading-7 text-muted-foreground">源码公开，按仓库说明安装并配置数据源与模型。社区版功能和发布节奏以仓库为准；当前实例的账户权限与用量上限由本实例管理员管理。</p>
          <a className="mt-3 inline-flex min-h-11 max-w-full items-center gap-2 break-all text-[12px] text-muted-foreground hover:text-foreground" href={COMMUNITY_REPOSITORY} target="_blank" rel="noopener noreferrer">xiaoze-hub/Stock-Intelligent-Data-Analytics<ArrowUpRight size={14} className="shrink-0" /></a>
        </div>
        <div className="flex flex-wrap gap-2 lg:flex-col"><Button asChild variant="outline" className="h-11"><a href={COMMUNITY_REPOSITORY} target="_blank" rel="noopener noreferrer"><GithubMark size={16} />查看开源仓库<ArrowUpRight size={16} /></a></Button><Button asChild variant="ghost" className="h-11"><a href={COMMUNITY_DEPLOYMENT} target="_blank" rel="noopener noreferrer"><Server size={16} />部署说明<ArrowUpRight size={16} /></a></Button></div>
      </section>

      <section aria-labelledby="account-plans-title" className="space-y-5">
        <div className="flex flex-wrap items-end justify-between gap-3"><div><h2 id="account-plans-title" className="text-[20px] font-semibold">当前实例的账户方案</h2><p className="mt-2 text-[14px] leading-7 text-muted-foreground">能力清单与额度读取当前实例配置，开源部署与线上账户分别管理。</p></div>{data && !data.billing_enabled && <StatusChip tone="info">内测期不收费</StatusChip>}</div>
        {loading && !data && <div role="status" className="grid gap-5 md:grid-cols-2">{['免费账户', 'Pro 账户'].map(label => <div key={label} className="min-h-48 rounded-xl bg-card p-6"><p className="text-[20px] font-semibold">{label}</p><p className="mt-6 flex items-center gap-2 text-[14px] text-muted-foreground"><Loader2 size={16} className="animate-spin" />正在读取方案信息…</p></div>)}</div>}
        {err && <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-card p-5"><p className="text-[14px] text-muted-foreground">{err}</p><Button variant="outline" className="h-11" onClick={() => void load()}>重新读取方案</Button></div>}
        {data && <>
          {data.note && <p className="text-[14px] text-muted-foreground">{data.note}</p>}
          <div className="grid items-start gap-5 md:grid-cols-2">{[free, pro].map((tier, index) => tier && <article key={tier.key} className="rounded-xl bg-card p-6 sm:p-8">
            <div className="mb-5 flex items-start justify-between gap-3"><div><h3 className="text-[20px] font-semibold">{tier.label}</h3><p className="mt-2 text-[14px] text-muted-foreground">{index === 0 ? '从基础研究开始' : '需要更多分析能力时申请'}</p></div><StatusChip>{tier.count} 项能力</StatusChip></div>
            <TierComparison
              row={tier}
              otherItems={index === 0 ? proItems : freeItems}
              limits={index === 0
                ? (data.member_limits
                    ? '免费账户并非只读：上方「能写什么」列出的持仓/自选维护、AI 对话等操作同样按实际授权开放；自选、预警和试用上限见下方免费账户当前额度。'
                    : '免费账户并非只读：上方「能写什么」列出的操作同样按实际授权开放；额度暂未提供，以管理员配置为准。')
                : '本页未提供 Pro 额度，请向管理员确认。'}
              howto={index === 1 ? '登录后申请，管理员审核通过后开通；也可使用 Pro 兑换码。'
                : !loggedIn && registration === 'invite' ? '向管理员申请邀请码，凭码注册。'
                  : !loggedIn && registration === 'closed' ? '暂停注册' : '按本实例的注册方式开通。'}
            />
            <div className="mb-6 flex min-h-11 flex-wrap items-center gap-2">{index === 0 ? freeAction : proAction}</div>
          </article>)}</div>
          {!free && !pro && <p className="rounded-xl bg-card p-5 text-[14px] text-muted-foreground">当前实例尚未提供可展示的账户方案。</p>}
          {msg && <p role="status" className="text-[14px] text-muted-foreground">{msg}</p>}
          <div className="rounded-xl bg-card p-6"><h3 className="text-[16px] font-semibold">免费账户当前额度</h3>{data.member_limits ? <dl className="mt-5 grid grid-cols-1 gap-5 sm:grid-cols-3">{[
            ['自选股', data.member_limits.watchlist_max, '只'], ['价格预警', data.member_limits.alert_max, '条'], ['每日试用', data.member_limits.trial_daily_limit, '次'],
          ].map(([label, value, unit]) => <div key={label}><dt className="text-[12px] text-muted-foreground">{label}</dt><dd className="mt-2 text-[28px] font-semibold tabular-nums">{value}<span className="ml-2 text-[14px] font-normal text-muted-foreground">{unit}</span></dd></div>)}</dl> : <p className="mt-3 text-[14px] text-muted-foreground">额度暂未提供，以管理员配置为准。</p>}<p className="mt-4 text-[12px] leading-6 text-muted-foreground">{data.limits_note}</p></div>
          {data.capabilities && data.capabilities.length > 0 && <div className="rounded-xl bg-card p-6">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h3 className="text-[16px] font-semibold">能力分层</h3>
                <p className="mt-2 max-w-2xl text-[14px] leading-7 text-muted-foreground">这里列出能力的目标档位。可查和可写范围见上方账户权限，试用与兼容存量按各项说明执行。登录后以当前账户的实际授权为准。</p>
              </div>
              {mine && <StatusChip tone={mine.role === 'pro' || mine.role === 'owner' ? 'success' : 'info'}>{mine.role === 'pro' || mine.role === 'owner' ? 'Pro 已开通' : '免费账户'}</StatusChip>}
            </div>
            <div className="mt-6"><CapabilityList caps={data.capabilities} groups={data.capability_groups ?? []} mine={mine} /></div>
          </div>}
          <div className="rounded-xl bg-card p-6">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h3 className="text-[16px] font-semibold">购买与兑换</h3>
                <p className="mt-2 max-w-2xl text-[14px] leading-7 text-muted-foreground">{data.pro_contact?.purchase_note ?? '购买兑换码后在本页兑换即可开通 Pro。'}</p>
              </div>
              <StatusChip tone="info">AI 数据接口 · 渠道购买</StatusChip>
            </div>
            <p className="mt-3 text-[12px] leading-6 text-muted-foreground">购买渠道：支付宝 SkillPay / WorkBuddy（价格与订阅方式以渠道页面为准）。付款后拿到兑换码，回本页兑换即可。</p>
            {data.pro_contact?.wechat && <div className="mt-5 flex flex-wrap items-center gap-3 border-t border-border pt-5">
              <span className="text-[14px] text-muted-foreground">咨询 / 人工开通（微信）</span>
              <span className="font-mono text-[16px] font-semibold tracking-wide">{data.pro_contact.wechat}</span>
              <Button type="button" variant="outline" className="h-11" onClick={() => void copyWechat()}>{copied ? '已复制' : '复制微信号'}</Button>
            </div>}
            <div className="mt-5 border-t border-border pt-5">
              <label htmlFor="pro-redeem" className="text-[14px] text-muted-foreground">已有兑换码</label>
              <div className="mt-2 flex flex-wrap gap-3">
                <input id="pro-redeem" value={redeemCode} onChange={event => setRedeemCode(event.target.value)} disabled={!loggedIn || redeemBusy} placeholder="SIDA-XXXXX-XXXXX" className="h-11 min-w-0 flex-1 rounded-lg border border-border bg-background px-3 font-mono text-[14px] tracking-wide outline-none focus-visible:ring-2 focus-visible:ring-primary disabled:opacity-60" />
                <Button type="button" className="h-11" disabled={!loggedIn || redeemBusy || !redeemCode.trim()} onClick={() => void onRedeem()}>{redeemBusy ? '兑换中…' : '兑换开通 Pro'}</Button>
              </div>
              {!loggedIn && <p className="mt-2 text-[12px] text-muted-foreground">兑换需要先登录（<Link to="/login" className="underline">去登录</Link>）。</p>}
              {redeemMsg && <p role="status" className="mt-2 text-[14px] text-muted-foreground">{redeemMsg}</p>}
            </div>
          </div>
          {data.demo_note && <p className="text-[12px] leading-6 text-muted-foreground">{data.demo_note}</p>}
        </>}
      </section>
      <section className="flex flex-wrap items-center justify-between gap-5 rounded-xl bg-s2 p-6"><div><h2 className="text-[16px] font-semibold">准备接入自己的工具？</h2><p className="mt-2 text-[14px] leading-7 text-muted-foreground">查看 API 鉴权、实时目录与调用说明。社区版使用与修改请遵循仓库许可。</p></div><div className="flex flex-wrap gap-3"><Button asChild variant="outline" className="h-11"><Link to="/developers">开发者文档<ArrowRight size={16} /></Link></Button><Button asChild variant="ghost" className="h-11"><a href={PROJECT_REPOSITORY} target="_blank" rel="noopener noreferrer"><GithubMark size={16} />Pro 项目仓库<ArrowUpRight size={16} /></a></Button><Button asChild variant="ghost" className="h-11"><a href={COMMUNITY_LICENSE} target="_blank" rel="noopener noreferrer">开源许可<ArrowUpRight size={16} /></a></Button></div></section>
    </main>
  </PublicSiteFrame>
}
