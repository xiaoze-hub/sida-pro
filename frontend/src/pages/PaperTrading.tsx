import { useEffect, useState } from 'react'
import { safeFixed, safeNum, safeThousand } from '@/lib/format'
import { computeEquityAxis } from '@/lib/equity-axis'
import { ChartEmpty } from '@/components/ChartEmpty'
import { DrawdownChart, RealizedPnlChart } from '@/components/PnlCharts'
import KlineChart from '@sida/biz-ui/components/KlineChart'
import { RefreshCw, Power, RotateCcw, X, TrendingUp, TrendingDown, Trophy, BarChart3, Wallet, Play, Bell, SlidersHorizontal } from 'lucide-react'
import {
  paperTradingApi,
  type PaperTradingMetricsResponse,
  type PaperTradingPositionItem,
  type PaperTradingTradeItem,
  type PaperTradingTradesResponse,
  type EquityCurvePoint,
  type NotifyChannelItem,
  type MarketView,
} from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import PageHeader from '@/components/PageHeader'
import { Switch } from '@sida/base-ui/components/ui/switch'
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from '@sida/base-ui/components/ui/dialog'
import { useToast } from '@sida/base-ui/components/ui/toast'
import ErrorBanner from '@/components/ErrorBanner'
import { readStockColors, withAlpha } from '@sida/biz-ui/lib/stock-colors'

const EXIT_REASON_MAP: Record<string, string> = {
  stop_loss: '止损',
  target_price: '止盈',
  signal_reversal: '信号反转',
  manual: '手动平仓',
}

// 修复(S-5, 2026-08-23): 原 toLocaleString 对 null/字符串数字返回 "NaN"; 改 safe 包装.
function formatCurrency(v: unknown) {
  return safeThousand(v, 2)
}

function PnlText({ value, suffix = '' }: { value: unknown; suffix?: string }) {
  const n = safeNum(value)
  const color = n === null ? 'text-muted-foreground' : n > 0 ? 'text-stock-up' : n < 0 ? 'text-stock-down' : 'text-muted-foreground'
  const prefix = n !== null && n > 0 ? '+' : ''
  return <span className={color}>{prefix}{formatCurrency(value)}{suffix}</span>
}

function PnlPctText({ value }: { value: unknown }) {
  const n = safeNum(value)
  const color = n === null ? 'text-muted-foreground' : n > 0 ? 'text-stock-up' : n < 0 ? 'text-stock-down' : 'text-muted-foreground'
  const prefix = n !== null && n > 0 ? '+' : ''
  const txt = n === null ? '--' : `${n.toFixed(2)}%`
  return <span className={color}>{prefix}{txt}</span>
}

function EquityChart({ data }: { data: EquityCurvePoint[] }) {
  if (data.length < 2) {
    // 2026-09-18 UI 走查 B2: 无数据时把图表容器压到 132px, 并说明"怎么才能有数据"
    return (
      <ChartEmpty
        title="暂无足够数据绘制曲线"
        description="完成一笔模拟交易(或等待持仓产生净值)后, 这里会画出与基准的对比曲线"
      />
    )
  }

  const width = 600
  const height = 180
  const pad = { top: 20, right: 20, bottom: 30, left: 60 }
  const w = width - pad.left - pad.right
  const h = height - pad.top - pad.bottom

  const values = data.map(d => d.equity)
  // Y 轴定义域（2026-10-24 Lane C）：0 收益时 min==max 会把 5 个刻度压成同一串「100.0万」，
  // 改由 computeEquityAxis 对称撑开并保证 ≥2 个不同刻度（见 src/lib/equity-axis.ts）。
  const axis = computeEquityAxis(values, 4)
  const range = axis.max - axis.min || 1

  const points = data.map((d, i) => {
    const x = pad.left + (i / (data.length - 1)) * w
    const y = pad.top + h - ((d.equity - axis.min) / range) * h
    return { x, y, ...d }
  })

  const pathD = points.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x},${p.y}`).join(' ')
  const areaD = pathD + ` L${points[points.length - 1].x},${pad.top + h} L${points[0].x},${pad.top + h} Z`

  // 0 收益（首尾相等）是「没赚没亏」，不是「上涨」 —— 不许画成红色（Lane C 要求）
  const delta = values[values.length - 1] - values[0]
  const isFlat = Math.abs(delta) < 1e-9
  // 涨跌色统一取 --stock-up/--stock-down 令牌 (红涨绿跌, A股口径)
  const sc = readStockColors()
  const strokeColor = isFlat ? 'hsl(var(--flat-color))' : (delta > 0 ? sc.up : sc.down)
  const fillColor = isFlat
    ? 'hsl(var(--flat-color) / 0.10)'
    : withAlpha(delta > 0 ? sc.up : sc.down, 0.1)

  // Y axis ticks：label 由 computeEquityAxis 统一格式化，组件不再自己 toFixed
  const yTicks = 4
  const yLabels = axis.ticks.map((t, i) => ({ v: t.value, label: t.label, y: pad.top + h - (i / yTicks) * h }))

  // X axis labels (show first, middle, last)
  const xIndices = [...new Set([0, Math.floor(data.length / 2), data.length - 1])]
  const xLabels = xIndices.map(i => ({ label: data[i].date.slice(5), x: points[i].x }))

  return (
    <svg viewBox={`0 0 ${width} ${height}`} className="w-full h-auto" preserveAspectRatio="xMidYMid meet">
      {/* Grid lines */}
      {yLabels.map((t, i) => (
        <g key={i}>
          <line x1={pad.left} x2={width - pad.right} y1={t.y} y2={t.y} stroke="hsl(var(--border))" strokeWidth={0.5} />
          <text x={pad.left - 6} y={t.y + 4} textAnchor="end" fill="hsl(var(--muted-foreground))" fontSize={12}>
            {t.label}
          </text>
        </g>
      ))}
      {/* Area */}
      <path d={areaD} fill={fillColor} />
      {/* Line */}
      <path d={pathD} fill="none" stroke={strokeColor} strokeWidth={2} />
      {/* X labels */}
      {xLabels.map((l, i) => (
        <text key={i} x={l.x} y={height - 6} textAnchor="middle" fill="hsl(var(--muted-foreground))" fontSize={12}>
          {l.label}
        </text>
      ))}
    </svg>
  )
}

const tradesPageSize = 20
const markets = { ALL: '全部', CN: 'A股', HK: '港股', US: '美股' }

type Snapshot = {
  metrics: PaperTradingMetricsResponse
  positions: PaperTradingPositionItem[]
}

export default function PaperTradingPage() {
  const { toast } = useToast()
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
  const [revision, setRevision] = useState(0)
  const [settled, setSettled] = useState(-1)
  const loading = revision !== settled
  const [loadFailed, setLoadFailed] = useState(false)
  const account = snapshot?.metrics.account
  const positions = snapshot?.positions ?? []
  const equityCurve = snapshot?.metrics.equity_curve ?? []
  const realizedCurve = snapshot?.metrics.realized_pnl_curve
  const latestPnl = realizedCurve?.[realizedCurve.length - 1]
  const strategyPerf = snapshot?.metrics.strategy_performance ?? []
  const [tradeData, setTradeData] = useState<PaperTradingTradesResponse | 'error' | null>(null)
  const [tradeRetry, setTradeRetry] = useState(0)
  const trades = tradeData && tradeData !== 'error' ? tradeData.items : []
  const tradesTotal = tradeData && tradeData !== 'error' ? tradeData.total : account?.total_trades
  const [klineTrade, setKlineTrade] = useState<PaperTradingTradeItem | null>(null)
  const [toggling, setToggling] = useState(false)
  const [scanning, setScanning] = useState(false)
  const [tradesPage, setTradesPage] = useState(0)

  // 市场视图（分段单选，切换即按该市场口径刷新统计）
  const [marketView, setMarketView] = useState<MarketView>('ALL')

  // 资金配置
  const [configOpen, setConfigOpen] = useState(false)
  const [cfgTotal, setCfgTotal] = useState('')
  const [cfgRatios, setCfgRatios] = useState<{ CN: string; HK: string; US: string }>({ CN: '', HK: '', US: '' })
  const [cfgSaving, setCfgSaving] = useState(false)

  // 通知设置
  const [tradesOpen, setTradesOpen] = useState(false)
  const [notifyOpen, setNotifyOpen] = useState(false)
  const [notifyEnabled, setNotifyEnabled] = useState(false)
  const [notifyRealtime, setNotifyRealtime] = useState(true)
  const [notifyPremarket, setNotifyPremarket] = useState(true)
  const [notifySummary, setNotifySummary] = useState(true)
  const [notifyChannels, setNotifyChannels] = useState<NotifyChannelItem[]>([])
  const [selectedChannelIds, setSelectedChannelIds] = useState<Set<number>>(new Set())
  const [notifySaving, setNotifySaving] = useState(false)
  const [notifyTesting, setNotifyTesting] = useState(false)

  // 写操作可能在切换市场后才结束。只触发重读，由当前视图决定请求范围。
  const loadData = () => setRevision(v => v + 1)
  const mkt = marketView === 'ALL' ? undefined : marketView
  useEffect(() => {
    let active = true
    Promise.all([paperTradingApi.getMetrics(mkt), paperTradingApi.listPositions('open', mkt)])
      .then(([metrics, rows]) => {
        if (!active) return
        if (!metrics.account || metrics.account.market !== mkt || !Array.isArray(rows)
          || (mkt && rows.some(p => p.stock_market !== mkt))) {
          throw new Error('模拟盘数据与当前市场不一致')
        }
        setSnapshot({ metrics, positions: rows })
        setLoadFailed(false)
      })
      .catch(() => { if (active) setLoadFailed(true) })
      .finally(() => { if (active) setSettled(revision) })
    return () => { active = false }
  }, [mkt, revision])

  const changeMarket = (next: MarketView) => {
    if (next === marketView) return
    setMarketView(next)
    setSnapshot(null)
    setLoadFailed(false)
    setTradesOpen(false)
    setTradeData(null)
    setTradesPage(0)
    setKlineTrade(null)
    loadData()
  }

  // 明细只在打开时读取，翻页失败保留账户指标，重试也不重跑汇总。
  useEffect(() => {
    if (!tradesOpen) return
    let active = true
    paperTradingApi.listTrades(tradesPageSize, tradesPage * tradesPageSize, mkt)
      .then(data => {
        if (!active) return
        if (!Array.isArray(data.items) || (mkt && data.items.some(t => t.stock_market !== mkt))) {
          throw new Error('模拟盘明细与当前市场不一致')
        }
        if (tradesPage > 0 && tradesPage * tradesPageSize >= data.total) {
          setTradesPage(0)
          return
        }
        setTradeData(data)
      })
      .catch(() => { if (active) setTradeData('error') })
    return () => { active = false }
  }, [mkt, tradesOpen, tradesPage, tradeRetry])

  const handleToggle = async () => {
    if (!account || toggling) return
    setToggling(true)
    try {
      const res = await paperTradingApi.toggleAccount(!account.enabled)
      // 返回的是全账户汇总，只采用启停状态，再按当前选中的市场读取。
      setSnapshot(prev => {
        if (!prev?.metrics.account) return prev
        return { ...prev, metrics: { ...prev.metrics, account: { ...prev.metrics.account, enabled: res.enabled } } }
      })
      loadData()
      toast(res.enabled ? '模拟盘已启动' : '模拟盘已暂停', 'success')
    } catch {
      toast('操作失败', 'error')
    } finally {
      setToggling(false)
    }
  }

  const handleReset = async () => {
    if (!confirm('确定重置模拟盘？所有持仓和交易记录将被清空。')) return
    try {
      await paperTradingApi.resetAccount()
      toast('模拟盘已重置', 'success')
      setSnapshot(null)
      loadData()
    } catch {
      toast('重置失败', 'error')
    }
  }

  const handleScan = async () => {
    setScanning(true)
    try {
      const res = await paperTradingApi.scan()
      if (res.status === 'ok') {
        toast(`全账户扫描完成，建仓 ${res.opened} 笔，平仓 ${res.closed} 笔`, 'success')
      } else {
        toast(res.status === 'disabled' ? '没有启用的模拟盘账户，本次未扫描' : '模拟盘扫描失败', 'error')
      }
      loadData()
    } catch {
      toast('扫描失败', 'error')
    } finally {
      setScanning(false)
    }
  }

  const handleClosePosition = async (id: number) => {
    try {
      await paperTradingApi.closePosition(id)
      toast('平仓成功', 'success')
      loadData()
    } catch {
      toast('平仓失败', 'error')
    }
  }

  const handleOpenConfig = async () => {
    setConfigOpen(true)
    try {
      // 以"全部"口径取总资金与各市场比例
      const acc = await paperTradingApi.getAccount()
      setCfgTotal(String(Math.round(acc.initial_capital)))
      const a = acc.market_allocations || {}
      setCfgRatios({
        CN: String(Math.round((a.CN ?? 0) * 100)),
        HK: String(Math.round((a.HK ?? 0) * 100)),
        US: String(Math.round((a.US ?? 0) * 100)),
      })
    } catch {
      toast('加载配置失败', 'error')
    }
  }

  const handleSaveConfig = async () => {
    const total = Number(cfgTotal)
    const cn = Number(cfgRatios.CN) || 0
    const hk = Number(cfgRatios.HK) || 0
    const us = Number(cfgRatios.US) || 0
    if (!(total > 0)) {
      toast('总资金需大于 0', 'error')
      return
    }
    if (cn + hk + us > 100) {
      toast('比例合计不能超过 100%', 'error')
      return
    }
    setCfgSaving(true)
    try {
      await paperTradingApi.updateSettings({
        initial_capital: total,
        market_allocations: { CN: cn / 100, HK: hk / 100, US: us / 100 },
      })
      toast('资金配置已保存', 'success')
      setConfigOpen(false)
      loadData()
    } catch {
      toast('保存失败', 'error')
    } finally {
      setCfgSaving(false)
    }
  }

  const loadNotifySettings = async () => {
    try {
      const data = await paperTradingApi.getNotifySettings()
      const s = data.settings
      setNotifyEnabled(s.pt_notify_enabled === 'true')
      setNotifyRealtime(s.pt_notify_realtime === 'true')
      setNotifyPremarket(s.pt_notify_premarket === 'true')
      setNotifySummary(s.pt_notify_summary === 'true')
      setNotifyChannels(data.channels)
      const ids = s.pt_notify_channel_ids
        ? new Set(s.pt_notify_channel_ids.split(',').map(Number).filter(Boolean))
        : new Set<number>()
      setSelectedChannelIds(ids)
    } catch {
      toast('加载通知配置失败', 'error')
    }
  }

  const handleOpenNotify = async () => {
    setNotifyOpen(true)
    await loadNotifySettings()
  }

  const handleSaveNotify = async () => {
    setNotifySaving(true)
    try {
      await paperTradingApi.updateNotifySettings({
        pt_notify_enabled: notifyEnabled ? 'true' : 'false',
        pt_notify_channel_ids: Array.from(selectedChannelIds).join(','),
        pt_notify_realtime: notifyRealtime ? 'true' : 'false',
        pt_notify_premarket: notifyPremarket ? 'true' : 'false',
        pt_notify_summary: notifySummary ? 'true' : 'false',
      })
      toast('通知配置已保存', 'success')
      setNotifyOpen(false)
    } catch {
      toast('保存失败', 'error')
    } finally {
      setNotifySaving(false)
    }
  }

  const handleTestNotify = async () => {
    setNotifyTesting(true)
    try {
      await paperTradingApi.testNotify()
      toast('测试通知已发送', 'success')
    } catch {
      toast('测试通知发送失败', 'error')
    } finally {
      setNotifyTesting(false)
    }
  }

  const toggleChannel = (id: number) => {
    setSelectedChannelIds(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const totalPages = tradesTotal == null ? null : Math.ceil(tradesTotal / tradesPageSize)
  const totalPnl = account ? account.total_pnl + account.unrealized_pnl : null
  const ratioSum = (Number(cfgRatios.CN) || 0) + (Number(cfgRatios.HK) || 0) + (Number(cfgRatios.US) || 0)

  return (
    <div className="page-container sida-page-enter space-y-5">
      <PageHeader
        title="模拟盘"
        description={account && <StatusChip tone={account.enabled ? 'success' : 'neutral'}>{account.enabled ? '运行中' : '已暂停'}</StatusChip>}
        actions={<>
          {account && account.total_trades > 0 && (
            <Button variant="outline" size="sm" onClick={() => setTradesOpen(true)}>
              <BarChart3 className="w-3.5 h-3.5" />
              平仓记录 ({account.total_trades})
            </Button>
          )}
          <Button variant="outline" size="sm" aria-label="通知" onClick={handleOpenNotify}>
            <Bell className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">通知</span>
          </Button>
          <Button variant="outline" size="sm" onClick={handleScan} disabled={scanning}>
            <Play className="w-3.5 h-3.5" />
            {scanning ? '扫描中…' : '立即扫描'}
          </Button>
          <Button variant="outline" size="sm" aria-label="刷新" onClick={loadData} disabled={loading}>
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            <span className="hidden sm:inline">刷新</span>
          </Button>
          {account && (
            <Button variant="outline" size="sm" onClick={handleToggle} disabled={loading || toggling || loadFailed}>
              <Power className="w-3.5 h-3.5" />
              {account.enabled ? '暂停' : '启动'}
            </Button>
          )}
          <Button variant="outline" size="sm" aria-label="重置模拟盘" className="text-destructive hover:text-destructive" onClick={handleReset} disabled={!account || loading || loadFailed}>
            <RotateCcw className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">重置</span>
          </Button>
        </>}
      />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div role="group" aria-label="交易市场" className="flex flex-wrap items-center gap-1">
          {(['ALL', 'CN', 'HK', 'US'] as const).map(m => {
            const ratio = m !== 'ALL' ? account?.market_allocations?.[m] : undefined
            return (
              <Button
                key={m}
                variant="ghost"
                size="sm"
                aria-label={markets[m]}
                aria-pressed={marketView === m}
                onClick={() => changeMarket(m)}
                className={marketView === m ? 'bg-s3 font-semibold' : 'text-muted-foreground'}
              >
                {markets[m]}{ratio != null ? ` ${Math.round(ratio * 100)}%` : ''}
              </Button>
            )
          })}
        </div>
        <Button variant="outline" size="sm" aria-label="资金配置" onClick={handleOpenConfig}>
          <SlidersHorizontal className="w-3.5 h-3.5" />
          <span className="hidden sm:inline">资金配置</span>
        </Button>
      </div>
      {loading && <p role="status" className="text-[14px] text-muted-foreground">{account ? '正在刷新' : '正在读取'}{markets[marketView]}模拟盘…</p>}
      {!loading && loadFailed && (
        <ErrorBanner errors={[{
          source: markets[marketView] + '模拟盘',
          message: account ? '刷新失败，当前显示上次成功读取的数据' : '读取失败，请重试',
          retry: loadData,
        }]} />
      )}
      {account && <>

      {/* Summary Cards */}
        <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
          <div className="border-l border-border pl-3">
            <div className="flex items-center gap-1.5 text-muted-foreground text-xs mb-1" title="账户总权益 = 可用资金 + 持仓市值">
              <Wallet className="w-3.5 h-3.5" />
              总资产
            </div>
            <div className="text-xl font-bold font-num tabular-nums">{formatCurrency(account.total_equity)}</div>
          </div>
          <div className="border-l border-border pl-3">
            <div className="flex items-center gap-1.5 text-muted-foreground text-xs mb-1" title="总收益 = 已实现盈亏 + 持仓浮动盈亏(相对初始资金)">
              {totalPnl != null && (totalPnl >= 0 ? <TrendingUp className="w-3.5 h-3.5" /> : <TrendingDown className="w-3.5 h-3.5" />)}
              总收益
            </div>
            <div className="text-[16px] font-bold"><PnlText value={totalPnl} /></div>
          </div>
          <div className="border-l border-border pl-3">
            <div className="flex items-center gap-1.5 text-muted-foreground text-xs mb-1" title="胜率 = 盈利平仓笔数 / 已平仓笔数">
              <Trophy className="w-3.5 h-3.5" />
              胜率
            </div>
            <div className="text-[16px] font-bold">{account.total_trades > 0 ? `${safeFixed(account.win_rate, 1)}%` : '--'}</div>
            <div className="text-xs text-muted-foreground">{account.total_trades > 0 ? `${account.winning_trades}/${account.total_trades} 笔` : '暂无平仓样本'}</div>
          </div>
          <div className="border-l border-border pl-3">
            <div className="flex items-center gap-1.5 text-muted-foreground text-xs mb-1" title="权益曲线自峰值起算的最大回撤幅度(%), 越深代表风险越大">
              <BarChart3 className="w-3.5 h-3.5" />
              最大回撤
            </div>
            <div className="text-[16px] font-bold text-emerald-500">{safeFixed(account.max_drawdown_pct)}%</div>
          </div>
          <div className="border-l border-border pl-3">
            <div className="flex items-center gap-1.5 text-muted-foreground text-xs mb-1" title="当前可用于开新仓的现金">
              <Wallet className="w-3.5 h-3.5" />
              可用资金
            </div>
            <div className="text-[16px] font-bold">{formatCurrency(account.current_capital)}</div>
          </div>
        </div>
      {/* Equity Curve */}
      <div className="analysis-section">
        <h2 className="text-[14px] font-semibold mb-3">收益曲线</h2>
        <EquityChart data={equityCurve} />
      </div>

      {/* Drawdown Curve (B5.1) */}
      <div className="analysis-section">
        <h2 className="text-[14px] font-semibold mb-3">
          回撤曲线
          <span className="ml-2 text-xs font-normal text-muted-foreground">从峰值回撤(%), 越深风险越大</span>
        </h2>
        <DrawdownChart data={equityCurve} initialCapital={account.initial_capital} />
      </div>

      {/* Realized PnL (B5.2) */}
      <div className="analysis-section">
        <h2 className="flex flex-wrap items-baseline gap-2 text-[16px] font-semibold mb-3">
          已实现盈亏
          <span className="text-xs font-normal text-muted-foreground">{markets[marketView]} · 按平仓日累计（元）</span>
          {latestPnl && (
            <span className="ml-auto text-[14px] tabular-nums">
              <span className="mr-2 text-xs font-normal text-muted-foreground">截至 {latestPnl.date}</span>
              <PnlText value={latestPnl.pnl} />
            </span>
          )}
        </h2>
        {realizedCurve ? <RealizedPnlChart series={realizedCurve} /> : (
          <p className="text-[14px] text-muted-foreground">平仓历史数据不完整，无法展示累计盈亏。</p>
        )}
      </div>

      {/* Strategy Performance */}
      {strategyPerf.length > 0 && (
        <div className="analysis-section">
          <h2 className="text-[14px] font-semibold mb-3">策略绩效</h2>
          <div className="overflow-x-auto">
            <table className="w-full text-[14px]">
              <thead>
                <tr className="border-b border-border text-muted-foreground text-xs">
                  <th className="text-left py-2 pr-3">策略</th>
                  <th className="text-right py-2 px-2" title="该策略已平仓的交易笔数">已平仓</th>
                  <th className="text-right py-2 px-2" title="该策略盈利平仓笔数占已平仓的比例">胜率</th>
                  <th className="text-right py-2 px-2" title="该策略已平仓累计盈亏(元)">已实现盈亏</th>
                  <th className="text-right py-2 px-2" title="每笔平仓交易的平均收益率(%)">平均盈亏%</th>
                  <th className="text-right py-2 px-2" title="已平仓交易的平均持有天数(按交易日计)">平均持仓天数</th>
                  <th className="text-right py-2 px-2" title="该策略当前仍持有的笔数">持仓中</th>
                  <th className="text-right py-2 pl-2" title="持仓中标的的浮动盈亏(元, 按最新价估算)">浮动盈亏</th>
                </tr>
              </thead>
              <tbody>
                {strategyPerf.map(s => (
                  <tr key={s.strategy_code} className="border-b border-border hover:bg-s2">
                    <td className="py-2 pr-3 font-medium">{s.strategy_code}</td>
                    <td className="text-right py-2 px-2">{s.total_trades}</td>
                    <td className="text-right py-2 px-2">
                      {s.total_trades > 0 ? (
                        <span className={s.win_rate >= 50 ? 'text-rose-500' : s.win_rate > 0 ? 'text-amber-500' : 'text-muted-foreground'}>
                          {safeFixed(s.win_rate, 1)}%
                        </span>
                      ) : '-'}
                    </td>
                    <td className="text-right py-2 px-2"><PnlText value={s.total_pnl} /></td>
                    <td className="text-right py-2 px-2">{s.total_trades > 0 ? <PnlPctText value={s.avg_pnl_pct} /> : '--'}</td>
                    <td className="text-right py-2 px-2">{s.total_trades > 0 ? `${s.avg_holding_days}天` : '-'}</td>
                    <td className="text-right py-2 px-2">{s.open_positions > 0 ? s.open_positions : '-'}</td>
                    <td className="text-right py-2 pl-2">
                      {s.open_positions > 0 ? <PnlText value={s.unrealized_pnl} /> : '-'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Open Positions */}
      <div className="analysis-section">
        <h2 className="text-[14px] font-semibold mb-3">当前持仓 ({positions.length})</h2>
        {positions.length === 0 ? (
          <div className="text-center text-muted-foreground text-[14px] py-8">暂无持仓</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-[14px]">
              <thead>
                <tr className="border-b border-border text-muted-foreground text-xs">
                  <th className="text-left py-2 pr-3">股票</th>
                  <th className="text-right py-2 px-2">入场价</th>
                  <th className="text-right py-2 px-2">现价</th>
                  <th className="text-right py-2 px-2">浮动盈亏</th>
                  <th className="text-right py-2 px-2">止损</th>
                  <th className="text-right py-2 px-2">止盈</th>
                  <th className="text-left py-2 px-2">策略</th>
                  <th className="text-right py-2 px-2">持仓天数</th>
                  <th className="text-right py-2 pl-2">操作</th>
                </tr>
              </thead>
              <tbody>
                {positions.map(p => (
                  <tr key={p.id} className="border-b border-border hover:bg-s2">
                    <td className="py-2 pr-3">
                      <div className="font-medium">{p.stock_name || p.stock_symbol}</div>
                      <div className="text-xs text-muted-foreground">{p.stock_symbol} · {p.stock_market}</div>
                    </td>
                    <td className="text-right py-2 px-2">{safeFixed(p.entry_price)}</td>
                    <td className="text-right py-2 px-2">{safeFixed(p.current_price, 2, '-')}</td>
                    <td className="text-right py-2 px-2">
                      <PnlText value={p.unrealized_pnl} />
                      <div className="text-xs"><PnlPctText value={p.unrealized_pnl_pct} /></div>
                    </td>
                    <td className="text-right py-2 px-2">{safeFixed(p.stop_loss, 2, '-')}</td>
                    <td className="text-right py-2 px-2">{safeFixed(p.target_price, 2, '-')}</td>
                    <td className="py-2 px-2 text-xs text-muted-foreground">{p.strategy_code || '-'}</td>
                    <td className="text-right py-2 px-2">{p.holding_days}天</td>
                    <td className="text-right py-2 pl-2">
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-7 px-2 text-destructive hover:text-destructive"
                        disabled={loading || loadFailed}
                        onClick={() => handleClosePosition(p.id)}
                      >
                        <X className="w-3.5 h-3.5 mr-0.5" />
                        平仓
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      </>}
      {/* Trade History Dialog */}
      <Dialog open={tradesOpen} onOpenChange={open => {
        setTradesOpen(open)
        if (!open) {
          setTradeData(null)
          setTradesPage(0)
        }
      }}>
        <DialogContent placement="right" className="max-w-4xl">
          <DialogHeader>
            <DialogTitle>已平仓记录 ({tradesTotal ?? '--'})</DialogTitle>
            <DialogDescription>{markets[marketView]} · 历史交易详情</DialogDescription>
          </DialogHeader>
          {tradeData === null ? (
            <p role="status">正在读取平仓记录…</p>
          ) : tradeData === 'error' ? (
            <ErrorBanner errors={[{
              source: '平仓记录', message: '读取失败，请重试',
              retry: () => { setTradeData(null); setTradeRetry(v => v + 1) },
            }]} />
          ) : trades.length === 0 ? (
            <div className="text-center text-muted-foreground text-[14px] py-8">暂无交易记录</div>
          ) : (
            <>
              <div className="overflow-x-auto">
                <table className="w-full text-[14px]">
                  <thead>
                    <tr className="border-b border-border text-muted-foreground text-xs">
                      <th className="text-left py-2 pr-3">股票</th>
                      <th className="text-right py-2 px-2">入场价</th>
                      <th className="text-right py-2 px-2">出场价</th>
                      <th className="text-right py-2 px-2">盈亏</th>
                      <th className="text-right py-2 px-2">盈亏%</th>
                      <th className="text-left py-2 px-2">出场原因</th>
                      <th className="text-left py-2 px-2">策略</th>
                      <th className="text-right py-2 px-2">持仓天数</th>
                      <th className="text-right py-2 pl-2">平仓时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {trades.map(t => (
                      <tr key={t.id} className="border-b border-border hover:bg-s2">
                        <td className="py-2 pr-3">
                          <div className="font-medium">{t.stock_name || t.stock_symbol}</div>
                          <div className="text-xs text-muted-foreground">{t.stock_symbol} · {t.stock_market}</div>
                        </td>
                        <td className="text-right py-2 px-2">{safeFixed(t.entry_price)}</td>
                        <td className="text-right py-2 px-2">{safeFixed(t.exit_price)}</td>
                        <td className="text-right py-2 px-2"><PnlText value={t.pnl} /></td>
                        <td className="text-right py-2 px-2"><PnlPctText value={t.pnl_pct} /></td>
                        <td className="py-2 px-2 text-xs">{EXIT_REASON_MAP[t.exit_reason] || t.exit_reason}</td>
                        <td className="py-2 px-2 text-xs text-muted-foreground">{t.strategy_code || '-'}</td>
                        <td className="text-right py-2 px-2">{t.holding_days}天</td>
                        <td className="text-right py-2 pl-2 text-xs text-muted-foreground">{t.closed_at?.slice(0, 10) || '-'}</td>
                        <td className="text-right py-2 pl-2">
                          <Button variant="outline" size="sm" onClick={() => setKlineTrade(t)}>K线</Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {totalPages != null && totalPages > 1 && (
                <div className="flex items-center justify-center gap-2 mt-3">
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={tradesPage === 0}
                    onClick={() => { setTradeData(null); setTradesPage(p => Math.max(0, p - 1)) }}
                  >
                    上一页
                  </Button>
                  <span className="text-xs text-muted-foreground">
                    {tradesPage + 1} / {totalPages}
                  </span>
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={tradesPage >= totalPages - 1}
                    onClick={() => { setTradeData(null); setTradesPage(p => p + 1) }}
                  >
                    下一页
                  </Button>
                </div>
              )}
            </>
          )}
        </DialogContent>
      </Dialog>

      {/* 资金配置对话框 */}
      <Dialog open={configOpen} onOpenChange={setConfigOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>资金配置</DialogTitle>
            <DialogDescription>设置总资金与各市场投资比例，比例为 0 则不投入该市场（已有持仓不受影响，仅停止新建仓）</DialogDescription>
          </DialogHeader>

          <div className="space-y-4">
            <div>
              <div className="text-[14px] font-medium mb-1">总资金</div>
              <input
                type="number"
                value={cfgTotal}
                onChange={e => setCfgTotal(e.target.value)}
                className="w-full h-9 px-3 rounded-md border border-border bg-background text-[14px]"
                placeholder="如 1000000"
              />
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between text-[14px] font-medium">
                <span>各市场投资比例</span>
                <span className={`text-xs ${ratioSum > 100 ? 'text-destructive' : 'text-muted-foreground'}`}>
                  合计 {ratioSum}%{ratioSum > 100 ? '（超过 100%）' : ''}
                </span>
              </div>
              {(['CN', 'HK', 'US'] as const).map(m => {
                const label = m === 'CN' ? 'A股' : m === 'HK' ? '港股' : '美股'
                const pct = Number(cfgRatios[m]) || 0
                const amount = ((Number(cfgTotal) || 0) * pct) / 100
                return (
                  <div key={m} className="flex items-center gap-3">
                    <span className="w-12 text-[14px]">{label}</span>
                    <input
                      type="number"
                      min={0}
                      max={100}
                      value={cfgRatios[m]}
                      onChange={e => setCfgRatios(prev => ({ ...prev, [m]: e.target.value }))}
                      className="w-20 h-9 px-2 rounded-md border border-border bg-background text-[14px] text-right"
                    />
                    <span className="text-[14px] text-muted-foreground">%</span>
                    <span className="text-xs text-muted-foreground ml-auto">≈ {formatCurrency(amount)}</span>
                  </div>
                )
              })}
              <div className="text-xs text-muted-foreground">合计可小于 100%，余下为闲置不投入的资金。</div>
            </div>

            <div className="flex items-center gap-2 pt-1">
              <Button size="sm" onClick={handleSaveConfig} disabled={cfgSaving || ratioSum > 100}>
                {cfgSaving ? '保存中...' : '保存'}
              </Button>
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* 跟单通知设置对话框 */}
      <Dialog open={notifyOpen} onOpenChange={setNotifyOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>跟单通知设置</DialogTitle>
            <DialogDescription>配置模拟盘交易通知，实时跟踪建仓/平仓动作</DialogDescription>
          </DialogHeader>

          <div className="space-y-5">
            {/* 总开关 */}
            <div className="flex items-center justify-between">
              <div>
                <div className="text-[14px] font-medium">启用通知</div>
                <div className="text-xs text-muted-foreground">开启后将通过所选渠道推送交易通知</div>
              </div>
              <Switch checked={notifyEnabled} onCheckedChange={setNotifyEnabled} />
            </div>

            {notifyEnabled && (
              <>
                {/* 通知渠道选择 */}
                <div>
                  <div className="text-[14px] font-medium mb-2">通知渠道</div>
                  {notifyChannels.length === 0 ? (
                    <div className="text-xs text-muted-foreground">暂无可用渠道，请先在设置中配置通知渠道</div>
                  ) : (
                    <div className="flex flex-wrap gap-2">
                      {notifyChannels.map(ch => (
                        <button
                          key={ch.id}
                          onClick={() => toggleChannel(ch.id)}
                          className={`px-2.5 py-1 rounded-md text-xs font-medium transition-[background-color,color,box-shadow] ${
                            selectedChannelIds.has(ch.id)
                              ? 'bg-primary/10 text-primary ring-1 ring-primary/20'
                              : 'bg-s2 text-muted-foreground'
                          }`}
                        >
                          {ch.name}
                        </button>
                      ))}
                    </div>
                  )}
                  {selectedChannelIds.size === 0 && notifyChannels.length > 0 && (
                    <div className="text-xs text-muted-foreground mt-1">未选择渠道时将使用默认渠道</div>
                  )}
                </div>

                {/* 通知模式 */}
                <div className="space-y-3">
                  <div className="text-[14px] font-medium">通知模式</div>
                  <div className="flex items-center justify-between">
                    <div>
                      <div className="text-[14px]">实时交易信号</div>
                      <div className="text-xs text-muted-foreground">建仓/平仓时立即推送</div>
                    </div>
                    <Switch checked={notifyRealtime} onCheckedChange={setNotifyRealtime} />
                  </div>
                  <div className="flex items-center justify-between">
                    <div>
                      <div className="text-[14px]">盘前计划</div>
                      <div className="text-xs text-muted-foreground">每天 09:00 推送当日候选列表</div>
                    </div>
                    <Switch checked={notifyPremarket} onCheckedChange={setNotifyPremarket} />
                  </div>
                  <div className="flex items-center justify-between">
                    <div>
                      <div className="text-[14px]">日终摘要</div>
                      <div className="text-xs text-muted-foreground">每天 15:30 推送当日操作汇总</div>
                    </div>
                    <Switch checked={notifySummary} onCheckedChange={setNotifySummary} />
                  </div>
                </div>
              </>
            )}

            {/* 操作按钮 */}
            <div className="flex items-center gap-2 pt-2">
              <Button size="sm" onClick={handleSaveNotify} disabled={notifySaving}>
                {notifySaving ? '保存中...' : '保存'}
              </Button>
              {notifyEnabled && (
                <Button variant="outline" size="sm" onClick={handleTestNotify} disabled={notifyTesting}>
                  {notifyTesting ? '发送中...' : '测试通知'}
                </Button>
              )}
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* B5.2: 成交点叠加到 K 线(my_trade 标记) */}
      <Dialog open={!!klineTrade} onOpenChange={(open) => { if (!open) setKlineTrade(null) }}>
        <DialogContent className="max-w-5xl">
          <DialogHeader>
            <DialogTitle>{klineTrade ? `${klineTrade.stock_name || klineTrade.stock_symbol} 成交点` : '成交点'}</DialogTitle>
            <DialogDescription>K 线上的「我的买卖点」标记 = 本次模拟成交的买入/卖出</DialogDescription>
          </DialogHeader>
          {/* P2(2026-09-18): IK → KlineChart。买卖点改用 KC 既有的 `tradeMarkers`
              (§6.2 交割单标 K 线那套语义: side=buy/sell + text), 与交割单复盘保持同一套标记语言。 */}
          {klineTrade && (
            <KlineChart
              symbol={klineTrade.stock_symbol}
              market={klineTrade.stock_market}
              enableMinute
              tradeMarkers={[
                ...(klineTrade.opened_at
                  ? [
                      {
                        date: klineTrade.opened_at.slice(0, 10),
                        side: 'buy' as const,
                        text: `买入 ¥${safeFixed(klineTrade.entry_price)}`,
                      },
                    ]
                  : []),
                ...(klineTrade.closed_at
                  ? [
                      {
                        date: klineTrade.closed_at.slice(0, 10),
                        side: 'sell' as const,
                        text: `卖出 ¥${safeFixed(klineTrade.exit_price)}（${EXIT_REASON_MAP[klineTrade.exit_reason] || klineTrade.exit_reason}）`,
                      },
                    ]
                  : []),
              ]}
            />
          )}
        </DialogContent>
      </Dialog>
    </div>
  )
}
