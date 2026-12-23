import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { parseAlertPrefill } from '@/lib/price-alert-prefill'
import { Plus, RefreshCw, Play, Trash2, BarChart3, BellRing } from 'lucide-react'
import { fetchAPI, stocksApi, type NotifyChannel } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@sida/base-ui/components/ui/dialog'
import { useToast } from '@sida/base-ui/components/ui/toast'
import PriceAlertFormDialog, { type AlertConditionItem, type PriceAlertFormState, type PriceAlertSubmitPayload } from '@sida/biz-ui/components/price-alert-form-dialog'
import { parseServerTime } from '@/lib/utils'

type RuleOp = 'and' | 'or'

interface StockItem {
  id: number
  symbol: string
  name: string
  market: string
}

interface AlertRule {
  id: number
  stock_id: number
  stock_symbol: string
  stock_name: string
  market: string
  /** 规则挂在共享(历史)自选上: 可显式迁到自己的私有自选, 共享自选才可被其 owner 删除。 */
  stock_shared?: boolean
  name: string
  enabled: boolean
  condition_group: {
    op: RuleOp
    items: AlertConditionItem[]
  }
  market_hours_mode: 'always' | 'trading_only'
  cooldown_minutes: number
  max_triggers_per_day: number
  repeat_mode: 'once' | 'repeat'
  expire_at: string | null
  notify_channel_ids: number[]
  last_trigger_at: string | null
  trigger_count_today: number
  trigger_date: string
}

interface AlertHit {
  id: number
  trigger_time: string
  trigger_snapshot: Record<string, any>
  notify_success: boolean
  notify_error: string
}

const DEFAULT_FORM: PriceAlertFormState = {
  stock_id: 0,
  name: '',
  op: 'and',
  items: [{ type: 'price', op: '>=', value: 0 }],
  market_hours_mode: 'trading_only',
  cooldown_minutes: 30,
  max_triggers_per_day: 3,
  repeat_mode: 'repeat',
  expire_at: '',
  notify_channel_ids: [],
}

function fmt(iso?: string | null): string {
  if (!iso) return '--'
  const d = parseServerTime(iso)
  if (isNaN(d.getTime())) return '--'
  return d.toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

function conditionText(item: AlertConditionItem): string {
  const TYPE_LABEL: Record<string, string> = {
    price: '价格',
    change_pct: '涨跌幅%',
    turnover: '成交额',
    volume: '成交量',
    volume_ratio: '量比',
  }
  if (item.op === 'between' && Array.isArray(item.value)) {
    return `${TYPE_LABEL[item.type] || item.type} ∈ [${item.value[0]}, ${item.value[1]}]`
  }
  return `${TYPE_LABEL[item.type] || item.type} ${item.op} ${Array.isArray(item.value) ? item.value.join('~') : item.value}`
}

// 渠道名此前直连后端枚举（push / telegram …），界面上直接显示 "push"（2026-10-24 Lane B 修）
const CHANNEL_LABEL: Record<string, string> = {
  push: '系统推送',
  telegram: 'Telegram',
  wecom: '企业微信',
  work_wechat: '企业微信',
  feishu: '飞书',
  dingtalk: '钉钉',
  email: '邮件',
  smtp: '邮件',
  webhook: 'Webhook',
  serverchan: 'Server酱',
}

function channelLabel(c: { name?: string; type?: string }): string {
  const byType = CHANNEL_LABEL[String(c.type || '').toLowerCase()]
  const byName = CHANNEL_LABEL[String(c.name || '').toLowerCase()]
  return byType || byName || c.name || c.type || '未知渠道'
}

export default function PriceAlertsPage() {
  const { toast } = useToast()
  const location = useLocation()
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [rules, setRules] = useState<AlertRule[]>([])
  const [stocks, setStocks] = useState<StockItem[]>([])
  const [channels, setChannels] = useState<NotifyChannel[]>([])
  const [formOpen, setFormOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [editingId, setEditingId] = useState<number | null>(null)
  const [form, setForm] = useState<PriceAlertFormState>(DEFAULT_FORM)
  const [hitsOpen, setHitsOpen] = useState(false)
  const [hitRule, setHitRule] = useState<AlertRule | null>(null)
  const [hits, setHits] = useState<AlertHit[]>([])
  const [hitsState, setHitsState] = useState<'loading' | 'ok' | 'error'>('ok')
  const [hitsError, setHitsError] = useState('')
  const [scanRunning, setScanRunning] = useState(false)
  const listState: 'loading' | 'ok' | 'error' = loading ? 'loading' : loadError ? 'error' : 'ok'
  // 已消费的预填 key（按 search 去重）：同一地址只预填一次，且只有个股意图才会预填
  const prefillKeyRef = useRef('')

  const stockOptions = useMemo(() => stocks, [stocks])

  // 渠道名转中文后再下发给表单弹窗（后端 name 可能是 "push" 这类枚举值）
  const channelOptions = useMemo(
    () => channels.map(c => ({ id: c.id, name: channelLabel(c), enabled: c.enabled, is_default: c.is_default })),
    [channels],
  )

  const load = useCallback(async () => {
    setLoading(true)
    setLoadError('')
    try {
      const [ruleData, stockData, channelData] = await Promise.all([
        fetchAPI<AlertRule[]>('/price-alerts', { cacheMode: 'reload' }),
        stocksApi.list(),
        fetchAPI<NotifyChannel[]>('/channels', { cacheMode: 'reload' }),
      ])
      setRules(ruleData || [])
      setStocks(stockData || [])
      setChannels(channelData || [])
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    if (loading) return
    // 只有携带个股意图（symbol / stock_id）才允许自动预填并弹窗（2026-10-24 Lane B）。
    // 此前用「search 非空」判断 ⇒ 进入 /notifications?tab=alerts 就自动弹「新建提醒规则」，
    // 并预选第一只自选股；切走路由后弹窗留在 portal 里遮住整页（见 dialog-route-guard.ts）。
    const intent = parseAlertPrefill(location.search)
    if (!intent) return
    if (prefillKeyRef.current === location.search) return
    prefillKeyRef.current = location.search

    const openWithStock = async () => {
      let target = stocks.find(s => intent.stockId > 0 ? s.id === intent.stockId : (s.symbol === intent.symbol && s.market === intent.market))
      if (!target && intent.direction === '<') {
        toast(`未找到 ${intent.symbol}，请先添加该股票后再设置支撑破位提醒`, 'error')
        return
      }
      if (!target && intent.symbol) {
        try {
          target = await stocksApi.create({ symbol: intent.symbol, market: intent.market, name: intent.name || intent.symbol })
          if (target) setStocks(prev => prev.some(s => s.id === target!.id) ? prev : [target!, ...prev])
        } catch {
          // ignore and fallback to manual select
        }
      }
      setEditingId(null)
      setForm({
        ...DEFAULT_FORM,
        stock_id: target?.id || stockOptions[0]?.id || 0,
        name: target ? `${target.name} 价格提醒` : (intent.name ? `${intent.name} 价格提醒` : ''),
        ...(intent.direction === '<' && intent.price != null
          ? { items: [{ type: 'price' as const, op: '<' as const, value: intent.price }] }
          : {}),
      })
      setFormOpen(true)
    }
    openWithStock()
  }, [loading, location.search, stockOptions, stocks, toast])

  const openCreate = () => {
    setEditingId(null)
    setForm({
      ...DEFAULT_FORM,
      stock_id: stockOptions[0]?.id || 0,
    })
    setFormOpen(true)
  }

  const openEdit = (r: AlertRule) => {
    setEditingId(r.id)
    setForm({
      stock_id: r.stock_id,
      name: r.name || '',
      op: (r.condition_group?.op || 'and') as RuleOp,
      items: (r.condition_group?.items || [{ type: 'price', op: '>=', value: 0 }]) as AlertConditionItem[],
      market_hours_mode: (r.market_hours_mode || 'trading_only') as any,
      cooldown_minutes: r.cooldown_minutes ?? 30,
      max_triggers_per_day: r.max_triggers_per_day ?? 3,
      repeat_mode: (r.repeat_mode || 'repeat') as any,
      expire_at: r.expire_at ? r.expire_at.slice(0, 16) : '',
      notify_channel_ids: r.notify_channel_ids || [],
    })
    setFormOpen(true)
  }

  const submitForm = async (payloadInput?: PriceAlertSubmitPayload) => {
    const payload = payloadInput || {
      stock_id: form.stock_id,
      name: form.name.trim(),
      condition_group: { op: form.op, items: form.items },
      market_hours_mode: form.market_hours_mode,
      cooldown_minutes: Number(form.cooldown_minutes || 0),
      max_triggers_per_day: Number(form.max_triggers_per_day || 0),
      repeat_mode: form.repeat_mode,
      expire_at: form.expire_at ? new Date(form.expire_at).toISOString() : null,
      notify_channel_ids: form.notify_channel_ids || [],
    }
    if (!payload.stock_id) {
      toast('请选择股票', 'error')
      return
    }
    if (!payload.condition_group?.items?.length) {
      toast('至少添加一个条件', 'error')
      return
    }
    setSaving(true)
    try {
      if (editingId) {
        await fetchAPI(`/price-alerts/${editingId}`, { method: 'PUT', body: JSON.stringify(payload) })
      } else {
        await fetchAPI('/price-alerts', { method: 'POST', body: JSON.stringify(payload) })
      }
      setFormOpen(false)
      await load()
      toast('规则已保存', 'success')
    } catch (e) {
      toast(e instanceof Error ? e.message : '保存失败', 'error')
    } finally {
      setSaving(false)
    }
  }

  const toggleRule = async (r: AlertRule) => {
    try {
      await fetchAPI(`/price-alerts/${r.id}/toggle`, { method: 'POST', body: JSON.stringify({ enabled: !r.enabled }) })
      await load()
    } catch (e) {
      toast(e instanceof Error ? e.message : '切换失败', 'error')
    }
  }

  const removeRule = async (r: AlertRule) => {
    if (!window.confirm(`确认删除规则「${r.name || r.stock_name}」？`)) return
    try {
      await fetchAPI(`/price-alerts/${r.id}`, { method: 'DELETE' })
      await load()
      toast('已删除', 'success')
    } catch (e) {
      toast(e instanceof Error ? e.message : '删除失败', 'error')
    }
  }

  const adoptRule = async (r: AlertRule) => {
    if (!window.confirm(`把提醒「${r.name || r.stock_name}」迁移到你自己的私有自选？\n\n只迁移该规则及其触发历史，不会复制别人的 Agent 绑定，也不会触发任何分析或通知。`)) return
    try {
      await fetchAPI(`/price-alerts/${r.id}/adopt`, { method: 'POST' })
      await load()
      toast('已迁移到你的私有自选', 'success')
    } catch (e) {
      toast(e instanceof Error ? e.message : '迁移失败', 'error')
    }
  }

  const runScan = async () => {
    setScanRunning(true)
    try {
      const res = await fetchAPI<any>('/price-alerts/scan', { method: 'POST' })
      toast(`扫描完成：触发 ${res?.triggered || 0}，跳过 ${res?.skipped || 0}`, 'success')
      await load()
    } catch (e) {
      toast(e instanceof Error ? e.message : '扫描失败', 'error')
    } finally {
      setScanRunning(false)
    }
  }

  const testRule = async (r: AlertRule) => {
    try {
      const res = await fetchAPI<any>(`/price-alerts/${r.id}/test`, { method: 'POST' })
      const st = (res?.items || [])[0]?.status || 'unknown'
      toast(`测试完成：${st}`, 'info')
    } catch (e) {
      toast(e instanceof Error ? e.message : '测试失败', 'error')
    }
  }

  const fetchHits = useCallback(async (r: AlertRule) => {
    setHitsState('loading')
    setHitsError('')
    try {
      const data = await fetchAPI<AlertHit[]>(`/price-alerts/${r.id}/hits?limit=50`)
      setHits(data || [])
      setHitsState('ok')
    } catch (e) {
      setHits([])
      setHitsError(e instanceof Error ? e.message : '加载命中失败')
      setHitsState('error')
    }
  }, [])

  const openHits = async (r: AlertRule) => {
    setHitRule(r)
    setHits([])
    setHitsOpen(true)
    await fetchHits(r)
  }

  return (
    <div className="sida-page-enter">
      <div className="mb-4 md:mb-8">
        <h1 className="text-[20px] md:text-[20px] font-bold text-foreground tracking-tight">价格提醒</h1>
        <p className="text-[12px] md:text-[14px] text-muted-foreground mt-0.5 md:mt-1">到价/量能触发，支持冷却、每日上限与交易时段门禁</p>
      </div>

      <div className="mb-4 flex items-center justify-between gap-2">
        <div className="text-[12px] text-muted-foreground" data-testid="price-alerts-count">
          规则数：{listState === 'ok' ? rules.length : '--'}
        </div>
        <div className="flex items-center gap-2">
          <Button variant="secondary" size="sm" className="h-8" onClick={runScan} disabled={scanRunning}>
            {scanRunning ? <RefreshCw className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
            立即扫描
          </Button>
          <Button size="sm" className="h-8" onClick={openCreate}>
            <Plus className="w-3.5 h-3.5" />
            新建规则
          </Button>
        </div>
      </div>

      {loading ? (
        <div className="flex items-center justify-center py-20" data-testid="price-alerts-loading">
          <span className="w-5 h-5 border-2 border-primary/30 border-t-primary rounded-full animate-spin" />
        </div>
      ) : listState === 'error' && rules.length === 0 ? (
        <div className="rounded-xl border border-destructive/30 bg-destructive/5 p-8 text-center" role="alert" data-testid="price-alerts-error">
          <BellRing className="w-6 h-6 mx-auto text-muted-foreground" />
          <div className="mt-2 text-[14px] text-foreground">价格提醒规则读取失败</div>
          <div className="mt-1 text-[12px] text-muted-foreground">{loadError}</div>
          <Button variant="outline" size="sm" className="mt-3 h-11" data-testid="price-alerts-retry" onClick={() => void load()}>
            <RefreshCw className="w-3.5 h-3.5" />
            重试
          </Button>
        </div>
      ) : rules.length === 0 ? (
        <div className="p-8 text-center" data-testid="price-alerts-empty">
          <BellRing className="w-6 h-6 mx-auto text-muted-foreground" />
          <div className="mt-2 text-[14px] text-foreground">暂无价格提醒规则</div>
          <div className="mt-1 text-[12px] text-muted-foreground">创建规则后，系统会每分钟自动扫描并触发通知</div>
        </div>
      ) : (
        <div className="space-y-3">
          {listState === 'error' && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[12px] text-foreground" role="alert">
              <span>刷新失败（当前展示上次成功读取的规则）：{loadError}</span>
              <Button variant="outline" size="sm" className="h-11" data-testid="price-alerts-retry" onClick={() => void load()}>
                重试
              </Button>
            </div>
          )}
          {rules.map(r => (
            <div key={r.id} className="border-b border-border pb-4">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[14px] font-semibold">{r.name || `${r.stock_name} 提醒`}</span>
                    <span className="text-[12px] px-2 py-0.5 rounded bg-s2 text-muted-foreground">{r.market}:{r.stock_symbol}</span>
                    <span className={`text-[12px] px-2 py-0.5 rounded ${r.enabled ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-500' : 'bg-muted text-muted-foreground'}`}>{r.enabled ? '启用' : '暂停'}</span>
                  </div>
                  <div className="mt-2 text-[12px] text-muted-foreground">
                    {(r.condition_group?.items || []).map(conditionText).join(r.condition_group?.op === 'or' ? ' 或 ' : ' 且 ')}
                  </div>
                  <div className="mt-1 text-[12px] text-muted-foreground">
                    冷却 {r.cooldown_minutes} 分钟 · 日上限 {r.max_triggers_per_day} 次 · 最近触发 {fmt(r.last_trigger_at)}
                  </div>
                </div>
                {/* Desktop: buttons on the right */}
                <div className="hidden md:flex items-center gap-1.5 shrink-0">
                  {r.stock_shared && (
                    <Button variant="secondary" size="sm" className="h-8 px-2.5" onClick={() => adoptRule(r)}>迁到我的自选</Button>
                  )}
                  <Button variant="secondary" size="sm" className="h-8 px-2.5" onClick={() => testRule(r)}>测试</Button>
                  <Button variant="secondary" size="sm" className="h-8 px-2.5" onClick={() => openHits(r)}><BarChart3 className="w-3.5 h-3.5" /></Button>
                  <Button variant="secondary" size="sm" className="h-8 px-2.5" onClick={() => openEdit(r)}>编辑</Button>
                  <Button variant={r.enabled ? 'destructive' : 'default'} size="sm" className="h-8 px-2.5" onClick={() => toggleRule(r)}>{r.enabled ? '停用' : '启用'}</Button>
                  <Button variant="secondary" size="sm" className="h-8 px-2.5" onClick={() => removeRule(r)}><Trash2 className="w-3.5 h-3.5" /></Button>
                </div>
              </div>
              {/* Mobile: buttons at bottom */}
              <div className="flex md:hidden items-center gap-1.5 mt-3 pt-3 border-t border-border">
                {r.stock_shared && (
                  <Button variant="secondary" size="sm" className="h-7 px-2 text-[12px]" onClick={() => adoptRule(r)}>迁到我的自选</Button>
                )}
                <Button variant="secondary" size="sm" className="h-7 px-2 text-[12px]" onClick={() => testRule(r)}>测试</Button>
                <Button variant="secondary" size="sm" className="h-7 px-2 text-[12px]" onClick={() => openHits(r)}><BarChart3 className="w-3 h-3" /></Button>
                <Button variant="secondary" size="sm" className="h-7 px-2 text-[12px]" onClick={() => openEdit(r)}>编辑</Button>
                <div className="flex-1" />
                <Button variant={r.enabled ? 'destructive' : 'default'} size="sm" className="h-7 px-2 text-[12px]" onClick={() => toggleRule(r)}>{r.enabled ? '停用' : '启用'}</Button>
                <Button variant="secondary" size="sm" className="h-7 px-2 text-[12px]" onClick={() => removeRule(r)}><Trash2 className="w-3 h-3" /></Button>
              </div>
            </div>
          ))}
        </div>
      )}

      <PriceAlertFormDialog
        open={formOpen}
        onOpenChange={setFormOpen}
        title={editingId ? '编辑提醒规则' : '新建提醒规则'}
        description="支持价格、涨跌幅、成交额、量比条件，支持 AND / OR 组合"
        stocks={stockOptions}
        channels={channelOptions}
        initial={form}
        submitting={saving}
        submitLabel="保存规则"
        onSubmit={submitForm}
      />

      <Dialog open={hitsOpen} onOpenChange={setHitsOpen}>
        <DialogContent placement="right" className="max-w-3xl overflow-y-auto">
          <DialogHeader>
            <DialogTitle>命中历史</DialogTitle>
            <DialogDescription>{hitRule?.name || '--'}</DialogDescription>
          </DialogHeader>
          <div className="max-h-[60vh] overflow-y-auto scrollbar space-y-2">
            {hitsState === 'loading' ? (
              <div className="py-6 text-center text-[12px] text-muted-foreground" data-testid="price-alerts-hits-loading">读取命中记录中…</div>
            ) : hitsState === 'error' ? (
              <div className="py-6 text-center text-[12px] text-muted-foreground" role="alert" data-testid="price-alerts-hits-error">
                <div>命中记录读取失败：{hitsError}</div>
                <Button variant="outline" size="sm" className="mt-3 h-11" onClick={() => hitRule && void fetchHits(hitRule)}>重试</Button>
              </div>
            ) : hits.length === 0 ? (
              <div className="text-[12px] text-muted-foreground text-center py-6">暂无命中记录</div>
            ) : hits.map(h => (
              <div key={h.id} className="card-surface bg-card rounded p-3">
                <div className="flex items-center justify-between gap-2">
                  <div className="text-[12px] text-muted-foreground">{fmt(h.trigger_time)}</div>
                  <div className={`text-[12px] ${h.notify_success ? 'text-emerald-700' : 'text-rose-600'}`}>
                    {h.notify_success ? '通知成功' : `通知失败 ${h.notify_error || ''}`}
                  </div>
                </div>
                <div className="mt-2 text-[12px] bg-s2 rounded p-2 font-mono overflow-x-auto scrollbar">
                  {JSON.stringify(h.trigger_snapshot || {}, null, 2)}
                </div>
              </div>
            ))}
          </div>
        </DialogContent>
      </Dialog>
    </div>
  )
}
