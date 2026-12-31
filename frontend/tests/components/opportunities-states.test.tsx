// @vitest-environment jsdom
/**
 * 机会页空态三分(2026-12-23 体检 10):
 *  - 接口失败: 不冒充"筛选为空"/不展示假 0, 提供只读重试(不得触发扫描/计费);
 *  - 尚未取到快照(snapshot_date 为空): 提示生成快照, 不建议放宽条件;
 *  - 正常快照但筛选为空: 才提示放宽条件, 计数 0 是真实结果。
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ScanResult, StrategyItem } from '@sida/api'

const mocks = vi.hoisted(() => ({
  listStrategySignals: vi.fn(),
  listEntryCandidates: vi.fn(),
  listStrategyCatalog: vi.fn(),
  searchOpportunitySectors: vi.fn(),
  getStrategyStats: vi.fn(),
  listEntryCandidateFeedback: vi.fn(),
  refreshStrategySignals: vi.fn(),
  getStrategyRefreshStatus: vi.fn(),
  stocksList: vi.fn(),
  strategiesList: vi.fn(),
  strategiesScan: vi.fn(),
  strategiesApply: vi.fn(),
  tdxAsk: vi.fn(),
  wencaiQuery: vi.fn(),
}))

vi.mock('@sida/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@sida/api')>()
  return {
    ...actual,
    recommendationsApi: {
      ...actual.recommendationsApi,
      listStrategySignals: (...a: unknown[]) => mocks.listStrategySignals(...a),
      listEntryCandidates: (...a: unknown[]) => mocks.listEntryCandidates(...a),
      listStrategyCatalog: (...a: unknown[]) => mocks.listStrategyCatalog(...a),
      searchOpportunitySectors: (...a: unknown[]) => mocks.searchOpportunitySectors(...a),
      getStrategyStats: (...a: unknown[]) => mocks.getStrategyStats(...a),
      listEntryCandidateFeedback: (...a: unknown[]) => mocks.listEntryCandidateFeedback(...a),
      refreshStrategySignals: (...a: unknown[]) => mocks.refreshStrategySignals(...a),
      getStrategyRefreshStatus: (...a: unknown[]) => mocks.getStrategyRefreshStatus(...a),
    },
    stocksApi: {
      ...actual.stocksApi,
      list: (...a: unknown[]) => mocks.stocksList(...a),
    },
    strategiesApi: {
      ...actual.strategiesApi,
      list: (...a: unknown[]) => mocks.strategiesList(...a),
      scan: (...a: unknown[]) => mocks.strategiesScan(...a),
      apply: (...a: unknown[]) => mocks.strategiesApply(...a),
    },
    tdxApi: { ...actual.tdxApi, ask: (...a: unknown[]) => mocks.tdxAsk(...a) },
    wencaiApi: { ...actual.wencaiApi, query: (...a: unknown[]) => mocks.wencaiQuery(...a) },
  }
})

vi.mock('react-router-dom', () => ({ useNavigate: () => vi.fn() }))
vi.mock('@/components/FactorWeightsPanel', () => ({ default: () => null }))
vi.mock('@/components/SignalScoreShareCard', () => ({ default: () => null }))
vi.mock('@/components/motion/LotionScene', () => ({
  LotionScene: ({ label }: { label?: string }) => <span role={label ? 'img' : undefined} aria-label={label} />,
}))
vi.mock('@sida/biz-ui/components/StockHoverPreview', () => ({ default: () => null }))
vi.mock('@sida/biz-ui/components/WencaiPanel', () => ({ default: () => null }))
vi.mock('@sida/biz-ui/components/JbpPoolTable', () => ({ default: () => null }))
vi.mock('@sida/biz-ui/components/CbRadarPanel', () => ({ default: () => null }))
vi.mock('@sida/biz-ui/components/AbnormalMovesCard', () => ({ default: () => null }))

import OpportunitiesPage from '@/pages/Opportunities'

const snap = (snapshot_date: string, items: unknown[] = []) => ({
  snapshot_date,
  count: items.length,
  items,
})

beforeEach(() => {
  localStorage.clear()
  mocks.listStrategySignals.mockReset()
  mocks.listEntryCandidates.mockReset()
  mocks.listEntryCandidates.mockResolvedValue(snap('', []))
  mocks.listStrategyCatalog.mockReset()
  mocks.listStrategyCatalog.mockResolvedValue({ items: [] })
  mocks.searchOpportunitySectors.mockReset()
  mocks.searchOpportunitySectors.mockResolvedValue({ items: [] })
  mocks.getStrategyStats.mockReset()
  mocks.getStrategyStats.mockResolvedValue({})
  mocks.listEntryCandidateFeedback.mockReset()
  mocks.listEntryCandidateFeedback.mockResolvedValue({ count: 0, items: [] })
  mocks.refreshStrategySignals.mockReset()
  mocks.refreshStrategySignals.mockResolvedValue({ queued: false })
  mocks.getStrategyRefreshStatus.mockReset()
  mocks.getStrategyRefreshStatus.mockResolvedValue({ running: false })
  mocks.stocksList.mockReset()
  mocks.stocksList.mockResolvedValue([])
  mocks.strategiesList.mockReset()
  mocks.strategiesList.mockResolvedValue({ items: [] })
  mocks.strategiesScan.mockReset()
  mocks.strategiesScan.mockResolvedValue({ items: [] })
  mocks.strategiesApply.mockReset()
  mocks.tdxAsk.mockReset()
  mocks.tdxAsk.mockResolvedValue({ rows: [] })
  mocks.wencaiQuery.mockReset()
  mocks.wencaiQuery.mockResolvedValue({ available: false, rows: [] })
})

afterEach(() => cleanup())

const unavailable = [
  { id: 'sentiment_adaptive', name: '情绪周期自适应', missing: '情绪匹配度、动量' },
  { id: 'event_catalyst', name: '事件预期差', missing: '事件催化评分' },
  { id: 'dark_flow_tracking', name: '暗盘资金跟随', missing: '暗盘净额、明暗盘背离强度' },
]

const ready: StrategyItem = {
  id: 'volume_breakout', display_name: '放量突破', category: 'momentum', description: '放量突破测试',
  tags: [], ui_badge: '突破', source: '测试', filter: {}, eod_fields: [],
  data_window: 'realtime', available_now: true, unavailable_reason: null,
}

function renderStrategies() {
  mocks.listStrategySignals.mockResolvedValue(snap('2026-12-22'))
  const items = [ready, ...unavailable.map(({ id, name, missing }) => ({
    ...ready, id, display_name: name, available_now: false, description: name,
    unavailable_reason: `当前行情缺少${missing}，暂不能评估。`,
  }))]
  mocks.strategiesList.mockResolvedValue({ items, total: items.length })
  render(<OpportunitiesPage />)
}

async function openStrategyPicker() {
  fireEvent.keyDown(screen.getByRole('tab', { name: '量化策略库' }), { key: 'Enter' })
  const panel = within(await screen.findByRole('tabpanel', { name: '量化策略库' }))
  fireEvent.keyDown(panel.getByText('选择策略'), { key: 'Enter' })
  return panel
}

async function runScan() {
  renderStrategies()
  const panel = await openStrategyPicker()
  fireEvent.keyDown(await screen.findByRole('option', { name: ready.display_name }), { key: 'Enter' })
  fireEvent.click(panel.getByRole('button', { name: '批量选股' }))
  return panel
}

describe('机会页量化策略库', () => {
  // jsdom 缺少 Radix Select 聚焦选项时调用的滚动接口，保留真实下拉框及键盘交互。
  if (!HTMLElement.prototype.scrollIntoView) {
    HTMLElement.prototype.scrollIntoView = vi.fn()
    afterAll(() => { Reflect.deleteProperty(HTMLElement.prototype, 'scrollIntoView') })
  }

  it.each([
    { quoted: 0, warning: '未取得有效行情，无法评估。' },
    { quoted: 8, warning: '缺少必要的策略数据，无法评估。' },
  ])('$warning 原条件重试并完整评估后才报告真实零命中', async ({ quoted, warning }) => {
    const failed: ScanResult = {
      scanned: 8, quoted, evaluated: 0, total: 0, items: [], coverage: 'unavailable',
    }
    mocks.strategiesScan.mockResolvedValueOnce(failed)
      .mockResolvedValueOnce({ ...failed, quoted: 8, evaluated: 8, coverage: 'complete' })
    const panel = await runScan()
    expect(await panel.findByText(warning)).toBeTruthy()
    expect(panel.queryByText(/命中\s*0\s*只|没有股票符合/)).toBeNull()
    fireEvent.click(panel.getByRole('button', { name: '重试扫描' }))
    expect(await panel.findByText(/已完成全部评估，没有股票符合该策略条件/)).toBeTruthy()
    expect(panel.getByText(/有效报价 8 只 · 已评估 8 只 · 命中 0 只/)).toBeTruthy()
    expect(panel.queryByRole('button', { name: '重试扫描' })).toBeNull()
    expect(mocks.strategiesScan).toHaveBeenCalledTimes(2)
    expect(mocks.strategiesScan.mock.calls[0][0]).toMatchObject({ strategy_id: ready.id, universe: 'all' })
    expect(mocks.strategiesScan.mock.calls[1]).toEqual(mocks.strategiesScan.mock.calls[0])
  })

  it('部分覆盖分别列出缺报价与缺字段数量，只显示已评估的命中标的', async () => {
    const partial: ScanResult = {
      scanned: 10, quoted: 7, evaluated: 5, total: 1, coverage: 'partial',
      items: [{
        symbol: '600000', name: '浦发银行', market: 'CN', score: 82.5, score_breakdown: [],
        current_data: { current_price: 10.2 }, missing_fields: [],
      }],
    }
    mocks.strategiesScan.mockResolvedValueOnce(partial)
    const panel = await runScan()
    expect(await panel.findByText(/入池 10 只 · 有效报价 7 只 · 已评估 5 只 · 命中 1 只/)).toBeTruthy()
    expect(panel.getByText(/缺少报价 3 只，字段不全 2 只/)).toBeTruthy()
    expect(panel.queryByText(/已完成全部评估/)).toBeNull()
    expect(panel.getByRole('row', { name: /600000 浦发银行 82\.5/ })).toBeTruthy()
  })

  it('切换股票池后，延迟返回的全市场结果不能覆盖新池的扫描状态', async () => {
    let resolveOld!: (result: ScanResult) => void
    const previous = new Promise<ScanResult>(resolve => { resolveOld = resolve })
    mocks.strategiesScan.mockReturnValueOnce(previous).mockResolvedValueOnce({
      scanned: 2, quoted: 0, evaluated: 0, total: 0, items: [], coverage: 'unavailable',
    })
    const panel = await runScan()
    expect(panel.getByRole('button', { name: /扫描中/ }).hasAttribute('disabled')).toBe(true)
    fireEvent.keyDown(panel.getByText('全市场'), { key: 'Enter' })
    fireEvent.keyDown(await screen.findByRole('option', { name: '自选+种子池' }), { key: 'Enter' })
    fireEvent.click(panel.getByRole('button', { name: '批量选股' }))
    expect(await panel.findByText(/未取得有效行情/)).toBeTruthy()
    expect(mocks.strategiesScan.mock.calls[1][0].universe).toBe('watchlist')
    await act(async () => {
      resolveOld({ scanned: 80, quoted: 80, evaluated: 80, total: 0, items: [], coverage: 'complete' })
      await previous
    })
    expect(panel.getByText(/入池 2 只 · 有效报价 0 只/)).toBeTruthy()
    expect(panel.queryByText(/入池 80 只|命中 0 只/)).toBeNull()
  })

  it('批量选股与共振精筛都禁用三项缺少核心因子的策略', async () => {
    renderStrategies()
    async function checkOptions() {
      const list = within(await screen.findByRole('listbox'))
      for (const { name } of unavailable) {
        const option = await list.findByRole('option', { name: `${name} · 暂不可用` })
        expect(option.getAttribute('aria-disabled')).toBe('true')
      }
      const enabled = list.getByRole('option', { name: ready.display_name })
      expect(enabled.getAttribute('aria-disabled')).not.toBe('true')
      fireEvent.keyDown(enabled, { key: 'Escape' })
    }
    await openStrategyPicker()
    await checkOptions()
    fireEvent.keyDown(screen.getByRole('tab', { name: '选股铁三角共振' }), { key: 'Enter' })
    fireEvent.keyDown(await screen.findByText('不精筛'), { key: 'Enter' })
    await checkOptions()
    expect(mocks.strategiesScan).not.toHaveBeenCalled()
  })

  it.each(unavailable)('$name 仍可查看缺因子原因，填入代码后单股应用保持禁用', async ({ name, missing }) => {
    renderStrategies()
    fireEvent.click(screen.getByRole('button', { name: '策略库' }))
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(name) }))
    const detail = within(await screen.findByRole('dialog', { name: new RegExp(name) }))
    expect(detail.getByText(`当前行情缺少${missing}，暂不能评估。`)).toBeTruthy()
    fireEvent.change(detail.getByPlaceholderText('6位股票代码'), { target: { value: '600000' } })
    const apply = detail.getByRole('button', { name: '应用' })
    expect(apply.hasAttribute('disabled')).toBe(true)
    fireEvent.click(apply)
    expect(mocks.strategiesApply).not.toHaveBeenCalled()
  })
})

describe('机会页空态区分(体检 10)', () => {
  it('接口失败: 展示读取失败与只读重试, 不冒充筛选为空/不放宽条件, 筛选数不展示假 0', async () => {
    mocks.listStrategySignals.mockRejectedValue(new Error('HTTP 503'))
    render(<OpportunitiesPage />)

    expect(await screen.findByText(/机会数据读取失败/)).toBeTruthy()
    expect(screen.getByText(/HTTP 503/)).toBeTruthy()
    expect(screen.queryByText(/暂无满足条件/)).toBeNull()
    expect(screen.queryByText(/放宽条件/)).toBeNull()

    const filterCard = screen.getByTestId('opportunities-filter-result')
    expect(filterCard.textContent).toContain('--')
    expect(filterCard.textContent).not.toMatch(/本次筛选结果\s*0/)
  })

  it('失败后的重试只重新读取快照(GET), 不触发扫描/计费接口', async () => {
    mocks.listStrategySignals.mockRejectedValueOnce(new Error('HTTP 503'))
    mocks.listStrategySignals.mockResolvedValueOnce(snap('2026-12-22', []))
    render(<OpportunitiesPage />)

    const retry = await screen.findByRole('button', { name: /重试读取/ })
    fireEvent.click(retry)

    await waitFor(() => expect(mocks.listStrategySignals).toHaveBeenCalledTimes(2))
    expect(mocks.refreshStrategySignals).not.toHaveBeenCalled()
    expect(await screen.findByText('暂无满足条件的机会')).toBeTruthy()
    expect(screen.queryByText(/机会数据读取失败/)).toBeNull()
  })

  it('尚未取到快照: 提示暂无机会快照(指向刷新生成), 不提示放宽条件, 不算读取失败', async () => {
    mocks.listStrategySignals.mockResolvedValue(snap('', []))
    render(<OpportunitiesPage />)

    expect(await screen.findByText('暂无机会快照')).toBeTruthy()
    expect(screen.queryByText(/机会数据读取失败/)).toBeNull()
    expect(screen.queryByText(/放宽条件/)).toBeNull()
    expect(screen.getByTestId('opportunities-filter-result').textContent).toContain('--')
  })

  it('有快照但筛选为空: 才提示放宽条件, 且显示真实 0', async () => {
    mocks.listStrategySignals.mockResolvedValue(snap('2026-12-22', []))
    render(<OpportunitiesPage />)

    expect(await screen.findByText('暂无满足条件的机会')).toBeTruthy()
    expect(screen.getByText(/可放宽条件/)).toBeTruthy()
    expect(screen.queryByText('暂无机会快照')).toBeNull()
    const filterCard = screen.getByTestId('opportunities-filter-result')
    expect(filterCard.textContent).toContain('0')
    expect(filterCard.textContent).not.toContain('--')
  })
})
