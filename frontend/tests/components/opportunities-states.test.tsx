// @vitest-environment jsdom
/**
 * 机会页空态三分(2026-12-23 体检 10):
 *  - 接口失败: 不冒充"筛选为空"/不展示假 0, 提供只读重试(不得触发扫描/计费);
 *  - 尚未取到快照(snapshot_date 为空): 提示生成快照, 不建议放宽条件;
 *  - 正常快照但筛选为空: 才提示放宽条件, 计数 0 是真实结果。
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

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
    },
    tdxApi: { ...actual.tdxApi, ask: (...a: unknown[]) => mocks.tdxAsk(...a) },
    wencaiApi: { ...actual.wencaiApi, query: (...a: unknown[]) => mocks.wencaiQuery(...a) },
  }
})

vi.mock('react-router-dom', () => ({ useNavigate: () => vi.fn() }))
vi.mock('@/components/FactorWeightsPanel', () => ({ default: () => null }))
vi.mock('@/components/SignalScoreShareCard', () => ({ default: () => null }))
vi.mock('@/components/StrategyLibraryDialog', () => ({ default: () => null }))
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
  mocks.tdxAsk.mockReset()
  mocks.tdxAsk.mockResolvedValue({ rows: [] })
  mocks.wencaiQuery.mockReset()
  mocks.wencaiQuery.mockResolvedValue({ available: false, rows: [] })
})

afterEach(() => cleanup())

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
