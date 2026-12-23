import StockPriceAlertPanel from '@sida/biz-ui/components/stock-price-alert-panel'
import { Activity } from 'lucide-react'
import { Badge } from '@sida/base-ui/components/ui/badge'
import { BarChart3 } from 'lucide-react'
import { Bot } from 'lucide-react'
import { Brain } from 'lucide-react'
import { Building2 } from 'lucide-react'
import { Button } from '@sida/base-ui/components/ui/button'
import { ChevronDown } from 'lucide-react'
import { ChevronRight } from 'lucide-react'
import { Newspaper } from 'lucide-react'
import { Pencil } from 'lucide-react'
import { Plus } from 'lucide-react'
import { SuggestionBadge } from '@sida/biz-ui/components/suggestion-badge'
import { Trash2 } from 'lucide-react'
import { dailyPnlDisplayLabel } from './shared'
import { isVendorStamp, quoteStampNote } from '@/lib/position-risk'
import { safeFixed } from '@/lib/format'
import { safeMoneyUnsigned } from '@/lib/format'
import { safeNum } from '@/lib/format'
import { safePrice } from '@/lib/format'
import { summarizeDailyPnlPeriod } from './shared'
import { useStocks } from './context'
import { useBatchCloses } from '@/hooks/useBatchCloses'
import Sparkline from '@sida/biz-ui/components/Sparkline'
import { useMemo } from 'react'
import { useRowNav } from '@sida/biz-ui/hooks/useRowNav'

/**
 * 涨跌色（2026-10-29 缺行情）：`null` = 未知，给中性色 —— 旧写法 `total_pnl >= 0` 在 null 上
 * 会被 JS 判成 true，把"不知道盈亏"染成上涨色。
 */
const pnlToneClass = (v: number | null | undefined): string => {
  const n = safeNum(v)
  if (n === null) return 'text-muted-foreground'
  return n > 0 ? 'text-stock-up' : n < 0 ? 'text-stock-down' : 'text-muted-foreground'
}

/** 百分比符号：0 也带 +（沿用持仓页既有口径），负值由 safeFixed 自带负号。 */
const signOf = (v: number | null | undefined): string => ((safeNum(v) ?? 0) >= 0 ? '+' : '')

export function AccountsSection() {
  const {
    stocks,
    accounts,
    accountsStatus,
    portfolioStatus,
    agents,
    portfolio,
    portfolioRaw,
    expandedAccounts,
    viewTab,
    setAgentDialogStock,
    runningAgents,
    draggingPositionId,
    setDraggingPositionId,
    draggingPositionAccountId,
    setDraggingPositionAccountId,
    positionDragSnapshotRef,
    openDeepAnalysis,
    previewPositionReorder,
    commitPositionReorder,
    loadPriceAlertSummaries,
    openKlineDialog,
    openMinuteDialog,
    openNewsDialog,
    openStockDetail,
    openStockContextMenu,
    toggleAccountExpanded,
    openAccountDialog,
    handleDeleteAccount,
    openPositionDialog,
    handleDeletePosition,
    formatMoney,
    marketBadge,
    formatPrice,
    getPriceAlertSummary,
    getSuggestionForStock,
  } = useStocks()

  // 列表行 sparkline(2026-09-22): 一次批量取"近 20 日收盘"(后端轻量端点, 一次最多 60 只),
  // **不在每行发请求** —— 持仓 73 行逐行拉会把页面拖死。hook 必须在组件顶层(不能进 map 回调)。
  const allSymbols = useMemo(
    () => (portfolio?.accounts ?? []).flatMap((a) => a.positions.map((p) => p.symbol)).filter(Boolean),
    [portfolio],
  )
  const { closes: sparkCloses, sources: sparkSources } = useBatchCloses(allSymbols)

  /**
   * 持仓表键盘协议(2026-09-22): 表格是"账户 → 持仓"两层 map, 没有现成行号 ⇒ 这里拍平一层。
   * 用 `${accountId}:${positionId}` 反查行号, 渲染时直接查表(不再累加偏移, 避免嵌套索引算错)。
   */
  const flatRows = useMemo(
    () =>
      (portfolio?.accounts ?? []).flatMap((a) =>
        a.positions.map((p) => ({ accountId: a.id, positionId: p.id, symbol: p.symbol, market: p.market, name: p.name })),
      ),
    [portfolio],
  )
  const rowIndexByKey = useMemo(() => {
    const m = new Map<string, number>()
    flatRows.forEach((r, i) => m.set(`${r.accountId}:${r.positionId}`, i))
    return m
  }, [flatRows])
  const rowNav = useRowNav({
    count: flatRows.length,
    onEnter: (i) => {
      const r = flatRows[i]
      if (r) openStockDetail(r.symbol, r.market, r.name, true)
    },
  })
  return (
    <>
{/* Accounts & Positions */}
{viewTab === 'positions' && (
  accountsStatus === 'ready' && accounts.length === 0 && portfolioStatus === 'ready' && portfolio?.accounts.length === 0 ? (
    <div className="flex flex-col items-center justify-center py-20">
      <div className="w-14 h-14 rounded-xl bg-primary/10 flex items-center justify-center mb-4">
        <Building2 className="w-6 h-6 text-primary" />
      </div>
      <p className="text-[16px] font-semibold text-foreground">还没有账户</p>
      <p className="text-[14px] text-muted-foreground mt-1.5">点击"添加账户"创建你的第一个交易账户</p>
    </div>
  ) : (
    <div className="space-y-4">
      {portfolio?.accounts.map(account => (
        <div key={account.id} className="border-b border-border">
        {/* Account Header */}
        <div
          className="flex flex-col md:flex-row md:items-center justify-between p-3 md:p-4 cursor-pointer hover:bg-s2 transition-colors gap-2"
          onClick={() => toggleAccountExpanded(account.id)}
        >
          <div className="flex items-center gap-2 md:gap-3">
            {expandedAccounts.has(account.id) ? (
              <ChevronDown className="w-4 h-4 text-muted-foreground" />
            ) : (
              <ChevronRight className="w-4 h-4 text-muted-foreground" />
            )}
            <Building2 className="w-4 h-4 text-primary" />
            <span className="text-[14px] md:text-[16px] font-semibold text-foreground">{account.name}</span>
            {/* 单位是「条持仓」：同一只票在两个账户各算一条，账户行不能冒称「N 只」标的。 */}
            <span className="text-[12px] md:text-[12px] text-muted-foreground">
              {account.positions.length} 条持仓
            </span>
            {account.quotes_coverage && !account.quotes_coverage.complete && account.quotes_coverage.positions_total > 0 && (
              <span
                className="text-[12px] text-role-watch"
                data-testid={`account-coverage-${account.id}`}
                title="该账户合计只覆盖已定价持仓；缺行情的那部分市值没有进来"
              >
                行情 {account.quotes_coverage.positions_priced ?? 0}/{account.quotes_coverage.positions_total} 条
              </span>
            )}
          </div>
          <div className="flex items-center justify-between md:justify-end gap-2 md:gap-6 pl-6 md:pl-0">
            <div className="flex items-center gap-2.5 md:gap-6 min-w-0">
              <div className="text-left md:text-right">
                <div className="whitespace-nowrap text-[12px] md:text-[12px] text-muted-foreground">市值</div>
                <div className="text-[12px] md:text-[14px] font-mono font-medium whitespace-nowrap tabular-nums">{safeMoneyUnsigned(account.total_market_value)}</div>
              </div>
              <div className="text-left md:text-right">
                <div className="whitespace-nowrap text-[12px] md:text-[12px] text-muted-foreground">总盈亏</div>
                {/* 2026-10-29 缺行情: 账户总盈亏可能是 null(未知) —— 不给涨跌色, 渲染 `--`。 */}
                <div className={`text-[12px] md:text-[14px] font-mono font-medium whitespace-nowrap tabular-nums ${pnlToneClass(account.total_pnl)}`}>
                  {formatMoney(account.total_pnl)}
                  <span className="text-[12px] md:text-[12px] ml-1 hidden md:inline">({safeNum(account.total_pnl_pct) === null ? '--' : `${signOf(account.total_pnl_pct)}${safeFixed(account.total_pnl_pct)}%`})</span>
                </div>
                {(account.cost_unknown_positions ?? 0) > 0 && (
                  <div className="text-[12px] text-muted-foreground">
                    仅成本已知持仓；{account.cost_unknown_positions} 条成本未知
                  </div>
                )}
              </div>
              <div className="text-left md:text-right">
                <div
                  className="whitespace-nowrap text-[12px] md:text-[12px] text-muted-foreground"
                  title={dailyPnlDisplayLabel(account)}
                >
                  {dailyPnlDisplayLabel(account, true)}
                </div>
                {/* 2026-10-29 三次复审: 当日盈亏可能是 null(缺现价或昨收) —— `null >= 0` 为 true,
                    旧写法会把「不知道」染成上涨色; 覆盖不足时也要标出来, 不许静默少算。 */}
                <div className={`text-[12px] md:text-[14px] font-mono font-medium whitespace-nowrap tabular-nums ${account.total_daily_pnl == null ? 'text-muted-foreground' : account.total_daily_pnl >= 0 ? 'text-stock-up' : 'text-stock-down'}`}>
                  {formatMoney(account.total_daily_pnl)}
                  {account.daily_pnl_coverage && !account.daily_pnl_coverage.complete && account.daily_pnl_coverage.positions_total > 0 && (
                    <span className="ml-1 text-[12px] text-muted-foreground">
                      ({account.daily_pnl_coverage.positions_observed ?? 0}/{account.daily_pnl_coverage.positions_total} 条)
                    </span>
                  )}
                </div>
              </div>
              <div className="text-left md:text-right hidden sm:block">
                <div className="whitespace-nowrap text-[12px] md:text-[12px] text-muted-foreground">可用</div>
                {/* 2026-10-29 安全修复 8db9088b: 现金 NULL = 未知(未登记), 不是 0 —— 显式写「未知」,
                    不渲染 `0`, 也不让下游拿它算总资产。 */}
                <div
                  className={`text-[12px] md:text-[14px] font-mono whitespace-nowrap tabular-nums ${account.available_funds == null ? 'text-role-watch' : ''}`}
                  title={account.available_funds == null ? '该账户可用资金未登记（未知），总额里不按 0 计' : undefined}
                  data-testid={`account-available-funds-${account.id}`}
                >
                  {account.available_funds == null ? '未知' : safeMoneyUnsigned(account.available_funds)}
                </div>
              </div>
            </div>
            <div className="flex items-center gap-0 md:gap-1 shrink-0" onClick={e => e.stopPropagation()}>
              <Button variant="ghost" size="icon" className="h-7 w-7 md:h-8 md:w-8" onClick={() => openPositionDialog(account.id)}>
                <Plus className="w-3 md:w-3.5 h-3 md:h-3.5" />
              </Button>
              <Button variant="ghost" size="icon" className="h-7 w-7 md:h-8 md:w-8" disabled={accountsStatus !== 'ready' || !accounts.some(a => a.id === account.id)} onClick={() => openAccountDialog(accounts.find(a => a.id === account.id))}>
                <Pencil className="w-3 md:w-3.5 h-3 md:h-3.5" />
              </Button>
              <Button variant="ghost" size="icon" className="h-7 w-7 md:h-8 md:w-8 hover:text-destructive" onClick={() => handleDeleteAccount(account.id)}>
                <Trash2 className="w-3 md:w-3.5 h-3 md:h-3.5" />
              </Button>
            </div>
          </div>
        </div>

        {/* Positions */}
        {expandedAccounts.has(account.id) && (
          <div className="border-t border-border">
            {account.positions.length === 0 ? (
              <div className="flex flex-col items-center gap-2 py-10 px-4">
                <p className="text-[14px] text-muted-foreground">该账户暂无持仓</p>
                <p className="text-[12px] text-muted-foreground">点右上角「+」录入股票与成本，或到「关注」页把自选一键导入</p>
              </div>
            ) : (
              <>
                {/* Desktop Table */}
                <div className="hidden md:block overflow-x-auto">
                  <table className="w-full">
                    <thead>
                      <tr className="border-b border-border bg-s2">
                        <th
                          className="whitespace-nowrap text-left px-4 py-2 text-[12px] font-semibold text-muted-foreground">股票</th>
                        <th
                          className="whitespace-nowrap text-right px-4 py-2 text-[12px] font-semibold text-muted-foreground">现价</th>
                        <th
                          className="whitespace-nowrap text-right px-4 py-2 text-[12px] font-semibold text-muted-foreground">涨跌</th>
                        <th
                          className="whitespace-nowrap text-right px-4 py-2 text-[12px] font-semibold text-muted-foreground">成本</th>
                        <th
                          className="whitespace-nowrap text-right px-4 py-2 text-[12px] font-semibold text-muted-foreground">持仓</th>
                        <th
                          className="whitespace-nowrap text-right px-4 py-2 text-[12px] font-semibold text-muted-foreground">市值</th>
                        <th
                          className="whitespace-nowrap text-right px-4 py-2 text-[12px] font-semibold text-muted-foreground">持仓盈亏</th>
                        <th
                          className="whitespace-nowrap text-right px-4 py-2 text-[12px] font-semibold text-muted-foreground"
                          title={dailyPnlDisplayLabel(account)}
                        >
                          {dailyPnlDisplayLabel(account, true)}
                        </th>
                        <th
                          className="hidden whitespace-nowrap lg:table-cell text-center px-4 py-2 text-[12px] font-semibold text-muted-foreground">风格</th>
                        <th
                          className="hidden whitespace-nowrap lg:table-cell text-left px-4 py-2 text-[12px] font-semibold text-muted-foreground">Agent</th>
                        <th
                          className="whitespace-nowrap text-center px-4 py-2 text-[12px] font-semibold text-muted-foreground">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {account.positions.map((pos, i) => {
                        const stock = stocks.find(s => s.id === pos.stock_id)
                        const badge = marketBadge(pos.market)
                        const isForeign = pos.market === 'HK' || pos.market === 'US'
                        const changeColor = pos.change_pct != null
                          ? (pos.change_pct > 0 ? 'text-stock-up' : pos.change_pct < 0 ? 'text-stock-down' : 'text-muted-foreground')
                          : 'text-muted-foreground'
                        const pnlColor = pos.pnl != null
                          ? (pos.pnl > 0 ? 'text-stock-up' : pos.pnl < 0 ? 'text-stock-down' : 'text-muted-foreground')
                          : 'text-muted-foreground'
                        return (
                          <tr
                            key={pos.id}
                            draggable
                            onContextMenu={(e) => openStockContextMenu(e, { symbol: pos.symbol, name: pos.name, market: pos.market, hasPosition: true })}
                            onDragStart={(e) => {
                              positionDragSnapshotRef.current = portfolioRaw ? JSON.parse(JSON.stringify(portfolioRaw)) : null
                              setDraggingPositionId(pos.id)
                              setDraggingPositionAccountId(account.id)
                              e.dataTransfer.effectAllowed = 'move'
                            }}
                            onDragOver={(e) => {
                              e.preventDefault()
                              e.dataTransfer.dropEffect = 'move'
                              if (draggingPositionId != null && draggingPositionAccountId === account.id) {
                                previewPositionReorder(account.id, draggingPositionId, pos.id)
                              }
                            }}
                            onDrop={(e) => {
                              e.preventDefault()
                              if (draggingPositionId != null && draggingPositionAccountId === account.id) {
                                commitPositionReorder(account.id)
                              }
                              setDraggingPositionId(null)
                              setDraggingPositionAccountId(null)
                              positionDragSnapshotRef.current = null
                            }}
                            onDragEnd={() => {
                              setDraggingPositionId(null)
                              setDraggingPositionAccountId(null)
                              positionDragSnapshotRef.current = null
                            }}
                            // 交互三态(2026-09-20): 可点行统一 hover 亮 + 键盘 focus 左侧 3px ring;
// <tr> 的热区由内容撑(表格行不吃 min-height), 故不加 row-hit
                            data-row-index={rowIndexByKey.get(`${account.id}:${pos.id}`) ?? undefined}
                            onFocus={() => rowNav.setIndex(rowIndexByKey.get(`${account.id}:${pos.id}`) ?? -1)}
                            className={`group row-focusable transition-colors duration-fast hover:bg-s2 ${i > 0 ? 'border-t border-border' : ''} ${draggingPositionId === pos.id ? 'opacity-60' : ''} ${rowNav.index === rowIndexByKey.get(`${account.id}:${pos.id}`) ? 'row-selected' : ''}`}
                          >
                            <td className="px-4 py-2.5">
                              <span className={`text-[12px] px-1 py-0.5 rounded mr-1.5 ${badge.style}`}>{badge.label}</span>
                              <span className="font-mono text-[12px] font-semibold text-foreground">
                                {pos.symbol}
                              </span>
                              {/* 近 20 日走势(40×16): 数据没到/库里没有 ⇒ Sparkline 自己返回 null, 不画假线 */}
                            <Sparkline values={sparkCloses[pos.symbol]} source={sparkSources[pos.symbol]} className="ml-1.5 inline-block align-middle" />
                            <button
                                className="ml-1.5 text-[12px] text-muted-foreground hover:text-primary"
                                onClick={() => openStockDetail(pos.symbol, pos.market, pos.name, true)}
                              >
                                {pos.name}
                              </button>
                              {(() => {
                                const { suggestion, kline } = getSuggestionForStock(pos.symbol, pos.market, true)
                                return (suggestion || kline) ? (
                                  <span className="ml-2">
                                    <SuggestionBadge
                                      suggestion={suggestion}
                                      stockName={pos.name}
                                      stockSymbol={pos.symbol}
                                      kline={kline}
                                      market={pos.market}
                                      hasPosition={true}
                                    />
                                  </span>
                                ) : null
                              })()}
                            </td>
                            <td className={`px-4 py-2.5 text-right font-mono tabular-nums text-[12px] ${changeColor}`}>
                              {pos.current_price != null && Number.isFinite(Number(pos.current_price)) ? <span>{Number(pos.current_price).toFixed(2)}{isForeign ? (pos.market === 'HK' ? ' HKD' : ' USD') : ''}</span> : '—'}
                            </td>
                            <td className={`px-4 py-2.5 text-right font-mono tabular-nums text-[12px] ${changeColor}`}>
                              {pos.change_pct != null && Number.isFinite(Number(pos.change_pct)) ? `${pos.change_pct >= 0 ? '+' : ''}${Number(pos.change_pct).toFixed(2)}%` : '—'}
                            </td>
                            <td className="px-4 py-2.5 text-right font-mono tabular-nums text-[12px] text-muted-foreground">{formatPrice(pos.cost_price)}</td>
                            <td className="px-4 py-2.5 text-right font-mono tabular-nums text-[12px] text-muted-foreground">{pos.quantity}</td>
                            <td className="px-4 py-2.5 text-right font-mono tabular-nums text-[12px] text-muted-foreground">
                              {pos.market_value != null ? (
                                <div className="flex flex-col items-end">
                                  {isForeign ? (
                                    <>
                                      <span>{safeMoneyUnsigned(pos.market_value)} {pos.market === 'HK' ? 'HKD' : 'USD'}</span>
                                      {pos.market_value_cny && <span className="text-[12px] text-muted-foreground">≈{safeMoneyUnsigned(pos.market_value_cny)}</span>}
                                    </>
                                  ) : <span>{safeMoneyUnsigned(pos.market_value)}</span>}
                                </div>
                              ) : '—'}
                            </td>
                            <td className={`px-4 py-2.5 text-right font-mono tabular-nums text-[12px] ${pnlColor}`}>
                              {pos.pnl != null ? (
                                <div className="flex flex-col items-end">
                                  <span>{formatMoney(pos.pnl)}</span>
                                  <span className="text-[12px] opacity-70">{pos.pnl_pct != null && Number.isFinite(Number(pos.pnl_pct)) ? `${pos.pnl_pct >= 0 ? '+' : ''}${Number(pos.pnl_pct).toFixed(2)}%` : ''}{isForeign && ' CNY'}</span>
                                </div>
                              ) : '—'}
                            </td>
                            <td
                              className={`px-4 py-2.5 text-right font-mono tabular-nums text-[12px] ${pos.daily_pnl != null ? (pos.daily_pnl >= 0 ? 'text-stock-up' : 'text-stock-down') : ''}`}
                              title={
                                pos.quote_time
                                  ? isVendorStamp(pos.quote_time_kind)
                                    ? `${quoteStampNote(pos.quote_time_kind)}：${pos.quote_time}`
                                    : `行情时间：${pos.quote_time}`
                                  : pos.quote_date
                                    ? `报价日期：${pos.quote_date}（源只提供日期，未提供成交时刻）`
                                    : undefined
                              }
                            >
                              {pos.daily_pnl != null ? (
                                <div className="flex flex-col items-end">
                                  <span>{formatMoney(pos.daily_pnl)}</span>
                                  <span className="text-[12px] opacity-70">{pos.daily_pnl_pct != null && Number.isFinite(Number(pos.daily_pnl_pct)) ? `${pos.daily_pnl_pct >= 0 ? '+' : ''}${Number(pos.daily_pnl_pct).toFixed(2)}%` : ''}</span>
                                </div>
                              ) : '—'}
                            </td>
                            <td className="hidden lg:table-cell px-4 py-2.5 text-center">
                              {pos.trading_style ? (
                                <span className={`text-[12px] px-1.5 py-0.5 rounded ${pos.trading_style === 'short' ? 'bg-rose-500/10 text-rose-600' : pos.trading_style === 'long' ? 'bg-blue-500/10 text-blue-600' : 'bg-amber-500/10 text-amber-600'}`}>
                                  {pos.trading_style === 'short' ? '短线' : pos.trading_style === 'long' ? '长线' : '波段'}
                                </span>
                              ) : (
                                <span className="text-[12px] text-muted-foreground">-</span>
                              )}
                            </td>
                            <td className="hidden lg:table-cell px-4 py-2.5">
                              {stock && (
                                <button onClick={() => setAgentDialogStock(stock)} className="flex items-center gap-1.5 hover:opacity-70 transition-opacity">
                                  {stock.agents && stock.agents.length > 0 ? (
                                    <div className="flex items-center gap-1.5 flex-wrap">
                                      {stock.agents.map(sa => {
                                        const agent = agents.find(a => a.name === sa.agent_name)
                                        const isRunning = runningAgents[stock.id] === sa.agent_name
                                        return (
                                          <span key={sa.agent_name} className="inline-flex items-center gap-1">
                                            <Badge variant="default" className="text-[12px]">{agent?.display_name || sa.agent_name}</Badge>
                                            {isRunning && (
                                              <span className="inline-flex items-center gap-1 text-[12px] text-amber-600">
                                                <span className="w-3 h-3 border-2 border-current/30 border-t-current rounded-full animate-spin" />
                                                执行中
                                              </span>
                                            )}
                                          </span>
                                        )
                                      })}
                                    </div>
                                  ) : (
                                    <span className="text-[12px] text-muted-foreground flex items-center gap-1"><Bot className="w-3 h-3" /> 未配置</span>
                                  )}
                                </button>
                              )}
                            </td>
                            <td className="px-4 py-2.5 text-center">
                              <div className="flex items-center justify-center gap-1 opacity-0 group-hover:opacity-100 transition-opacity">
                                {(() => { const { suggestion, kline } = getSuggestionForStock(pos.symbol, pos.market, true); return (!suggestion && !kline) ? (
                                  <>
                                  <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openMinuteDialog(pos.symbol, pos.market, pos.name)} title="分时"><Activity className="w-3 h-3" /></Button>
                                  <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openKlineDialog(pos.symbol, pos.market, pos.name, true)} title="K线指标"><BarChart3 className="w-3 h-3" /></Button>
                                  </>
                                ) : null })()}
                                <StockPriceAlertPanel
                                  mode="icon"
                                  stockId={pos.stock_id}
                                  symbol={pos.symbol}
                                  market={pos.market}
                                  stockName={pos.name}
                                  initialTotal={getPriceAlertSummary(pos.symbol, pos.market).total}
                                  initialEnabled={getPriceAlertSummary(pos.symbol, pos.market).enabled}
                                  onChanged={loadPriceAlertSummaries}
                                />
                                <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openNewsDialog(pos.name)} title="相关资讯"><Newspaper className="w-3 h-3" /></Button>
                                <Button variant="ghost" size="icon" className="h-7 w-7 hover:text-primary" title="深度分析(TradingAgents)" onClick={() => openDeepAnalysis(pos.stock_id, pos.symbol, pos.name)}><Brain className="w-3 h-3" /></Button>
                                <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openPositionDialog(account.id, pos)}><Pencil className="w-3 h-3" /></Button>
                                <Button variant="ghost" size="icon" className="h-7 w-7 hover:text-destructive" onClick={() => handleDeletePosition(pos.id)}><Trash2 className="w-3 h-3" /></Button>
                              </div>
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>

                {/* Mobile Cards */}
                <div className="md:hidden divide-y divide-border/30">
                  {account.positions.map(pos => {
                    const stock = stocks.find(s => s.id === pos.stock_id)
                    const badge = marketBadge(pos.market)
                    const changeColor = pos.change_pct != null
                      ? (pos.change_pct > 0 ? 'text-stock-up' : pos.change_pct < 0 ? 'text-stock-down' : 'text-muted-foreground')
                      : 'text-muted-foreground'
                    const pnlColor = pos.pnl != null
                      ? (pos.pnl > 0 ? 'text-stock-up' : pos.pnl < 0 ? 'text-stock-down' : 'text-muted-foreground')
                      : 'text-muted-foreground'
                    return (
                      <div
                        key={pos.id}
                        draggable
                        onContextMenu={(e) => openStockContextMenu(e, { symbol: pos.symbol, name: pos.name, market: pos.market, hasPosition: true })}
                        onDragStart={(e) => {
                          positionDragSnapshotRef.current = portfolioRaw ? JSON.parse(JSON.stringify(portfolioRaw)) : null
                          setDraggingPositionId(pos.id)
                          setDraggingPositionAccountId(account.id)
                          e.dataTransfer.effectAllowed = 'move'
                        }}
                        onDragOver={(e) => {
                          e.preventDefault()
                          e.dataTransfer.dropEffect = 'move'
                          if (draggingPositionId != null && draggingPositionAccountId === account.id) {
                            previewPositionReorder(account.id, draggingPositionId, pos.id)
                          }
                        }}
                        onDrop={(e) => {
                          e.preventDefault()
                          if (draggingPositionId != null && draggingPositionAccountId === account.id) {
                            commitPositionReorder(account.id)
                          }
                          setDraggingPositionId(null)
                          setDraggingPositionAccountId(null)
                          positionDragSnapshotRef.current = null
                        }}
                        onDragEnd={() => {
                          setDraggingPositionId(null)
                          setDraggingPositionAccountId(null)
                          positionDragSnapshotRef.current = null
                        }}
                        className={`px-3 py-2.5 hover:bg-s2 transition-colors ${draggingPositionId === pos.id ? 'opacity-60' : ''}`}
                      >
                        {/* Row 1: Stock info + Current price */}
                        <div className="flex items-center justify-between gap-2 mb-1.5">
                          <div className="flex items-center gap-1.5 min-w-0">
                            <span className={`shrink-0 text-[12px] px-1 py-0.5 rounded ${badge.style}`}>{badge.label}</span>
                            <span className="shrink-0 font-mono text-[12px] font-semibold text-foreground">
                              {pos.symbol}
                            </span>
                            <button
                              className="text-[12px] text-muted-foreground hover:text-primary truncate" title={pos.name}
                              onClick={() => openStockDetail(pos.symbol, pos.market, pos.name, true)}
                            >
                              {pos.name}
                            </button>
                            {pos.trading_style && (
                              <span className={`shrink-0 text-[12px] px-1 py-0.5 rounded ${pos.trading_style === 'short' ? 'bg-rose-500/10 text-rose-600' : pos.trading_style === 'long' ? 'bg-blue-500/10 text-blue-600' : 'bg-amber-500/10 text-amber-600'}`}>
                                {pos.trading_style === 'short' ? '短' : pos.trading_style === 'long' ? '长' : '波'}
                              </span>
                            )}
                          </div>
                          <div className={`font-mono text-[14px] font-medium whitespace-nowrap shrink-0 tabular-nums ${changeColor}`}>
                            {safePrice(pos.current_price) === '--' ? '—' : safePrice(pos.current_price)}
                            {pos.change_pct != null && Number.isFinite(Number(pos.change_pct)) && <span className="text-[12px] ml-1">{pos.change_pct >= 0 ? '+' : ''}{Number(pos.change_pct).toFixed(2)}%</span>}
                          </div>
                        </div>
                        {/* Row 2 (Suggestion badge, dedicated row to avoid wrapping mess) */}
                        {(() => {
                          const { suggestion, kline } = getSuggestionForStock(pos.symbol, pos.market, true)
                          return (suggestion || kline) ? (
                            <div className="mb-1.5">
                              <SuggestionBadge
                                suggestion={suggestion}
                                stockName={pos.name}
                                stockSymbol={pos.symbol}
                                kline={kline}
                                market={pos.market}
                                hasPosition={true}
                              />
                            </div>
                          ) : null
                        })()}
                        {/* Row 3: Stats grid (4 cols, whitespace-nowrap to prevent "万" wrapping) */}
                        <div className="grid grid-cols-4 gap-2 text-[12px]">
                          <div className="min-w-0">
                            <div className="text-[12px] text-muted-foreground">成本</div>
                            <div className="font-mono text-foreground truncate tabular-nums" title={String(pos.cost_price)}>{formatPrice(pos.cost_price)}</div>
                          </div>
                          <div className="min-w-0">
                            <div className="text-[12px] text-muted-foreground">数量</div>
                            <div className="font-mono text-foreground truncate tabular-nums" title={String(pos.quantity)}>{pos.quantity}</div>
                          </div>
                          <div className="min-w-0">
                            <div className="text-[12px] text-muted-foreground">盈亏</div>
                            <div className={`font-mono whitespace-nowrap tabular-nums ${pnlColor}`}>
                              {pos.pnl != null ? `${pos.pnl >= 0 ? '+' : ''}${formatMoney(pos.pnl)}` : '—'}
                            </div>
                            {pos.pnl_pct != null && (
                              <div className={`text-[12px] font-mono tabular-nums ${pnlColor} opacity-80`}>
                                {safeNum(pos.pnl_pct) === null ? '' : `${pos.pnl_pct >= 0 ? '+' : ''}${safeFixed(pos.pnl_pct)}%`}
                              </div>
                            )}
                          </div>
                          <div className="min-w-0">
                            <div className="text-[12px] text-muted-foreground">
                              {dailyPnlDisplayLabel(summarizeDailyPnlPeriod([
                                { period: pos.daily_pnl_period, date: pos.quote_date },
                              ]), true)}
                            </div>
                            <div className={`font-mono whitespace-nowrap tabular-nums ${pos.daily_pnl != null ? (pos.daily_pnl >= 0 ? 'text-stock-up' : 'text-stock-down') : 'text-muted-foreground'}`}>
                              {pos.daily_pnl != null ? `${pos.daily_pnl >= 0 ? '+' : ''}${formatMoney(pos.daily_pnl)}` : '—'}
                            </div>
                          </div>
                        </div>
                        {/* Row 4: Actions */}
                        <div className="flex items-center justify-between mt-1.5 pt-1.5 border-t border-border">
                          <div>
                            {stock && stock.agents && stock.agents.length > 0 ? (
                              <button onClick={() => setAgentDialogStock(stock)} className="flex items-center gap-1">
                                {stock.agents.slice(0, 2).map(sa => {
                                  const agent = agents.find(a => a.name === sa.agent_name)
                                  const isRunning = runningAgents[stock.id] === sa.agent_name
                                  return (
                                    <span key={sa.agent_name} className="inline-flex items-center gap-1">
                                      <Badge variant="secondary" className="text-[12px]">{agent?.display_name || sa.agent_name}</Badge>
                                      {isRunning && (
                                        <span className="inline-flex items-center gap-1 text-[12px] text-amber-600">
                                          <span className="w-3 h-3 border-2 border-current/30 border-t-current rounded-full animate-spin" />
                                          执行中
                                        </span>
                                      )}
                                    </span>
                                  )
                                })}
                              </button>
                            ) : (
                              <button onClick={() => stock && setAgentDialogStock(stock)} className="text-[12px] text-muted-foreground flex items-center gap-1">
                                <Bot className="w-3 h-3" /> Agent
                              </button>
                            )}
                          </div>
                          <div className="flex items-center gap-1">
                            {(() => { const { suggestion, kline } = getSuggestionForStock(pos.symbol, pos.market, true); return (!suggestion && !kline) ? (
                              <>
                              <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openMinuteDialog(pos.symbol, pos.market, pos.name)} title="分时"><Activity className="w-3 h-3" /></Button>
                              <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openKlineDialog(pos.symbol, pos.market, pos.name, true)} title="K线指标"><BarChart3 className="w-3 h-3" /></Button>
                              </>
                            ) : null })()}
                            <StockPriceAlertPanel
                              mode="icon"
                              stockId={pos.stock_id}
                              symbol={pos.symbol}
                              market={pos.market}
                              stockName={pos.name}
                              initialTotal={getPriceAlertSummary(pos.symbol, pos.market).total}
                              initialEnabled={getPriceAlertSummary(pos.symbol, pos.market).enabled}
                              onChanged={loadPriceAlertSummaries}
                            />
                            <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openNewsDialog(pos.name)}><Newspaper className="w-3 h-3" /></Button>
                            <Button variant="ghost" size="icon" className="h-7 w-7 hover:text-primary" title="深度分析(TradingAgents)" onClick={() => openDeepAnalysis(pos.stock_id, pos.symbol, pos.name)}><Brain className="w-3 h-3" /></Button>
                            <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => openPositionDialog(account.id, pos)}><Pencil className="w-3 h-3" /></Button>
                            <Button variant="ghost" size="icon" className="h-7 w-7 hover:text-destructive" onClick={() => handleDeletePosition(pos.id)}><Trash2 className="w-3 h-3" /></Button>
                          </div>
                        </div>
                      </div>
                    )
                  })}
                </div>
              </>
            )}
          </div>
        )}
      </div>
    ))}
  </div>
  )
)}
    </>
  )
}
