// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import PaperTradingPage from '../../src/pages/PaperTrading'

const api = vi.hoisted(() => ({
  getMetrics: vi.fn(), listPositions: vi.fn(), listTrades: vi.fn(), toggleAccount: vi.fn(),
  scan: vi.fn(), toast: vi.fn(),
}))
vi.mock('@sida/api', () => ({ paperTradingApi: api }))
vi.mock('@sida/biz-ui/components/KlineChart', () => ({ default: () => null }))
vi.mock('@sida/base-ui/components/ui/toast', () => ({ useToast: () => ({ toast: api.toast }) }))

function metrics(market?: string, enabled = true) {
  return {
    account: {
      market, enabled, total_equity: market === 'HK' ? 1234 : 9876,
      total_pnl: -180, unrealized_pnl: 40, win_rate: 50, total_trades: 22,
      winning_trades: 11, max_drawdown_pct: 2, current_capital: 500,
    },
    equity_curve: [{ date: '2025-01-01', equity: 100 }, { date: '2025-01-22', equity: 80 }],
    realized_pnl_curve: [{ date: '2025-01-01', pnl: -100 }, { date: '2025-01-22', pnl: -180 }],
    strategy_performance: [],
  }
}

function trades(offset: number) {
  return {
    total: 22,
    items: Array.from({ length: offset ? 2 : 20 }, (_, id) => ({
      id: offset + id, stock_symbol: String(600000 + offset + id), stock_market: 'CN',
      closed_at: '2025-01-01T08:00:00+08:00', entry_price: 5, exit_price: 6,
      pnl: offset ? -100 : 1, pnl_pct: 1, holding_days: 3,
    })),
  }
}

function button(name: string | RegExp) {
  return screen.getByRole('button', { name })
}

beforeEach(() => {
  vi.resetAllMocks()
  api.getMetrics.mockImplementation(async (market?: string) => metrics(market))
  api.listPositions.mockResolvedValue([])
  api.listTrades.mockImplementation(async (_limit: number, offset: number) => trades(offset))
})
afterEach(cleanup)

describe('模拟盘账户与平仓明细', () => {
  it('首个平仓日低于本金时，回撤曲线能反映首日亏损', async () => {
    const data = metrics()
    api.getMetrics.mockResolvedValueOnce({
      ...data,
      account: { ...data.account, initial_capital: 100000, max_drawdown_pct: 0.2 },
      equity_curve: [{ date: '2025-01-01', equity: 99800 }, { date: '2025-01-02', equity: 99820 }],
    })
    render(<PaperTradingPage />)
    expect(await screen.findByText('-0.2%')).toBeTruthy()
    expect(screen.getByText('0.20%')).toBeTruthy()
  })

  it('累计值取自全量曲线，明细翻页和失败重试不触发汇总查询', async () => {
    render(<PaperTradingPage />)
    await screen.findByText('-180.00')
    expect(screen.getByText('-140.00')).toBeTruthy()
    expect(api.listTrades).not.toHaveBeenCalled()
    fireEvent.click(button(/平仓记录/))
    await screen.findByText('600000')
    api.listTrades.mockRejectedValueOnce(new Error('offline'))
    fireEvent.click(button('下一页'))
    await screen.findByText('读取失败，请重试')
    expect(screen.queryByText('暂无交易记录')).toBeNull()
    fireEvent.click(button('重试'))
    await screen.findByText('600020')
    expect(api.listTrades).toHaveBeenLastCalledWith(20, 20, undefined)
    expect(api.getMetrics).toHaveBeenCalledTimes(1)
    expect(screen.getByText('-180.00')).toBeTruthy()
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    fireEvent.click(button('A股'))
    await screen.findByText('A股 · 按平仓日累计（元）')
    fireEvent.click(button(/平仓记录/))
    await screen.findByText('600000')
    expect(api.listTrades).toHaveBeenLastCalledWith(20, 0, 'CN')
  })

  it('切换市场立即隐藏旧数，忽略乱序响应，启停全账户回包不覆盖港股', async () => {
    render(<PaperTradingPage />)
    await screen.findByText('9,876.00')
    let finish!: (value: ReturnType<typeof metrics>) => void
    api.getMetrics.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    fireEvent.click(button('A股'))
    expect(screen.queryByText('9,876.00')).toBeNull()
    fireEvent.click(button('港股'))
    await screen.findByText('1,234.00')
    await act(async () => { finish(metrics('CN')) })
    expect(screen.queryByText('9,876.00')).toBeNull()
    api.toggleAccount.mockResolvedValue(metrics(undefined, false).account)
    api.getMetrics.mockResolvedValueOnce(metrics('HK', false))
    fireEvent.click(button('暂停'))
    await screen.findByText('已暂停')
    await waitFor(() => expect(api.getMetrics).toHaveBeenLastCalledWith('HK'))
    expect(api.listPositions).toHaveBeenLastCalledWith('open', 'HK')
    expect(button('港股').getAttribute('aria-pressed')).toBe('true')
    expect(screen.getByText('1,234.00')).toBeTruthy()
    expect(screen.queryByText('9,876.00')).toBeNull()
  })

  it('首屏失败无假零，刷新失败保留同市场快照，切换后拒绝错误市场响应', async () => {
    api.getMetrics.mockRejectedValueOnce(new Error('offline'))
    render(<PaperTradingPage />)
    await screen.findByText('读取失败，请重试')
    expect(screen.queryByText('暂无持仓')).toBeNull()
    expect(screen.queryByText('暂无平仓记录')).toBeNull()
    fireEvent.click(button('重试'))
    await screen.findByText('9,876.00')
    api.listPositions.mockRejectedValueOnce(new Error('offline'))
    fireEvent.click(button('刷新'))
    await screen.findByText(/当前显示上次成功读取的数据/)
    expect(screen.getByText('9,876.00')).toBeTruthy()
    api.getMetrics.mockResolvedValueOnce(metrics('US'))
    fireEvent.click(button('港股'))
    await screen.findByText('读取失败，请重试')
    expect(screen.queryByText('9,876.00')).toBeNull()
    fireEvent.click(button('重试'))
    await screen.findByText('1,234.00')
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('完整空集、缺失日期与仅一个平仓日分别展示', async () => {
    const data = metrics()
    api.getMetrics.mockResolvedValueOnce({
      ...data, account: { ...data.account, total_trades: 0, winning_trades: 0, win_rate: 0 },
      realized_pnl_curve: [],
    })
    render(<PaperTradingPage />)
    await screen.findByText('暂无平仓记录')
    expect(screen.getByText('暂无平仓样本')).toBeTruthy()
    api.getMetrics.mockResolvedValueOnce({ ...data, realized_pnl_curve: null })
    fireEvent.click(button('刷新'))
    await screen.findByText(/平仓历史数据不完整/)
    api.getMetrics.mockResolvedValueOnce({ ...data, realized_pnl_curve: data.realized_pnl_curve.slice(1) })
    fireEvent.click(button('刷新'))
    await screen.findByText(/仅一个平仓日/)
    expect(within(screen.getByRole('heading', { name: /已实现盈亏/ })).getByText('-180.00')).toBeTruthy()
  })

  it('扫描停用或失败不报建仓、平仓各零笔成功', async () => {
    render(<PaperTradingPage />)
    await screen.findByText('9,876.00')
    api.scan.mockResolvedValueOnce({ status: 'disabled' }).mockResolvedValueOnce({ status: 'error' })
    fireEvent.click(button('立即扫描'))
    await waitFor(() => expect(api.toast).toHaveBeenCalledWith(expect.stringContaining('未扫描'), 'error'))
    fireEvent.click(button('立即扫描'))
    await waitFor(() => expect(api.toast).toHaveBeenCalledWith('模拟盘扫描失败', 'error'))
    expect(api.toast).not.toHaveBeenCalledWith(expect.anything(), 'success')
  })
})
