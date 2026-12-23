// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 分指数恐贪页（2026-12-04）契约钉子：
 *  ① 读数缺失（value=null）必须显示 `--` + 原因，**不得**显示 0；
 *  ② 基准日与来源来自接口（不是浏览器时间），滞后要有提示；
 *  ③ 5 维拆解按接口给的权重与定义渲染，页面不自己算。
 */

const api = vi.hoisted(() => ({ fetchAPI: vi.fn() }))

vi.mock('@sida/api', () => ({ fetchAPI: api.fetchAPI }))

const latest = {
  caliber: '口径：各指数自身日K衍生5维…',
  weights: [
    { key: 'momentum', label: '动量', weight: 0.3 },
    { key: 'volatility', label: '波动率(反)', weight: 0.2 },
    { key: 'trend', label: '趋势', weight: 0.2 },
    { key: 'energy', label: '量能', weight: 0.15 },
    { key: 'bias', label: '乖离', weight: 0.15 },
  ],
  window: 250,
  min_samples: 120,
  as_of: '2026-12-04',
  divergence: { max: 43.4, min: 25.8, spread: 17.6 },
  stale: false,
  items: [
    {
      symbol: '000001', name: '上证指数', short: '上证', as_of: '2026-12-04', lag_days: 0, stale: false,
      close: 3618.69, chg_pct: -1.24, value: 32, regime: '恐惧', components: {}, bars: 420, reason: null,
    },
    {
      symbol: '000688', name: '科创50', short: '科创50', as_of: null, lag_days: null, stale: false,
      close: null, chg_pct: null, value: null, regime: null, components: {}, bars: 0,
      reason: 'index_daily 无该指数日K（未回填或采集未覆盖）',
    },
  ],
}

beforeEach(() => {
  api.fetchAPI.mockImplementation(async (url: string) => {
    if (url.startsWith('/market/fear-greed/latest')) return latest
    if (url.startsWith('/market/fear-greed/series')) {
      const symbol = new URL(`http://x${url}`).searchParams.get('symbol') || ''
      return {
        symbol,
        name: symbol,
        count: 2,
        items: [
          { trade_date: '2026-12-03', value: 30.8, regime: '恐惧', close: 3664 },
          { trade_date: '2026-12-04', value: 32, regime: '恐惧', close: 3618.69 },
        ],
      }
    }
    if (url.startsWith('/market/fear-greed/components')) {
      return {
        symbol: '000001',
        name: '上证指数',
        available: true,
        reason: null,
        latest: { trade_date: '2026-12-04', value: 32, regime: '恐惧' },
        prev: { trade_date: '2026-12-03', value: 30.8, regime: '恐惧' },
        dims: [
          { key: 'momentum', label: '动量', weight: 0.3, definition: '收盘价 60 日涨跌幅', latest: 6, prev: 10.4 },
          { key: 'volatility', label: '波动率(反)', weight: 0.2, definition: '近 20 日日收益标准差', latest: 84, prev: 82.8 },
        ],
      }
    }
    return {}
  })
})

afterEach(() => {
  cleanup()
  api.fetchAPI.mockReset()
})

async function mount() {
  const mod = await import('@/pages/MarketFearGreed')
  const Page = mod.default
  render(<Page />)
  await waitFor(() => expect(api.fetchAPI).toHaveBeenCalled())
}

describe('MarketFearGreed 分指数恐贪页', () => {
  it('无数据指数显示 -- 与原因，不显示 0', async () => {
    await mount()
    const nodes = await screen.findAllByText('科创50')
    const block = nodes.map((n) => n.closest('button')).find(Boolean) as HTMLElement
    expect(block).toBeTruthy()
    expect(block.textContent).toContain('--')
    expect(block.textContent).toContain('无数据')
    expect(block.textContent).not.toContain('0.0')
  })

  it('基准日取接口 as_of，不是浏览器时间', async () => {
    await mount()
    await waitFor(() => expect(screen.getByText(/基准日·2026\/12\/04/)).toBeTruthy())
  })

  it('渲染接口给的维度名与权重，不自己算', async () => {
    await mount()
    await waitFor(() => expect(screen.getByText('波动率(反)')).toBeTruthy())
    expect(screen.getByText('动量')).toBeTruthy()
    expect(screen.getAllByText('30%').length).toBeGreaterThan(0)
  })

  it('口径说明来自接口', async () => {
    await mount()
    await waitFor(() => expect(screen.getByText(latest.caliber)).toBeTruthy())
  })

  it('每个指数读数可见数据日期: 当日不标历史, 非当日标历史, 缺日期如实说未返回日期', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-23T10:00:00+08:00'))
    const item = (over: Record<string, unknown>) => ({
      symbol: '000001', name: '上证指数', short: '上证', as_of: null, lag_days: null, stale: false,
      close: 3600, chg_pct: 0.5, value: 55, regime: '中性', components: {}, bars: 250, reason: null,
      ...over,
    })
    const items = [
      item({ symbol: '000001', short: '上证', as_of: '2026-12-23' }),
      item({ symbol: '000300', short: '沪深300', as_of: '2026-12-04', value: 40 }),
      item({ symbol: '000688', short: '科创50', as_of: null, value: null, regime: null, reason: '无日K' }),
    ]
    api.fetchAPI.mockImplementation(async (url: string) => {
      if (url.startsWith('/market/fear-greed/latest')) return { ...latest, as_of: '2026-12-23', items }
      if (url.startsWith('/market/fear-greed/series')) {
        const symbol = new URL(`http://x${url}`).searchParams.get('symbol') || ''
        return { symbol, name: symbol, count: 1, items: [{ trade_date: '2026-12-23', value: 50, regime: '中性', close: 3600 }] }
      }
      if (url.startsWith('/market/fear-greed/components')) {
        return { symbol: '000001', name: '上证指数', available: true, reason: null, latest: null, prev: null, dims: [] }
      }
      return {}
    })
    try {
      await mount()
      await waitFor(() => expect(screen.getByTestId('fg-item-date-000001').textContent).toContain('截至 2026-12-23'))
      expect(screen.getByTestId('fg-item-date-000001').textContent).toContain('上证')
      expect(screen.queryByTestId('fg-item-state-000001')).toBeNull()
      expect(screen.getByTestId('fg-item-date-000300').textContent).toContain('截至 2026-12-04')
      expect(screen.getByTestId('fg-item-state-000300').textContent).toContain('历史')
      expect(screen.getByTestId('fg-item-date-000688').textContent).toContain('未返回日期')
      // 主图标题也跟随当前选中指数的数据日期与过期状态
      expect(screen.getByTestId('fg-chart-date').textContent).toContain('截至 2026-12-23')
    } finally {
      vi.useRealTimers()
    }
  })

  it('选中非当日的指数时主图标题标历史提示, 不外推成当日', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-23T10:00:00+08:00'))
    api.fetchAPI.mockImplementation(async (url: string) => {
      if (url.startsWith('/market/fear-greed/latest')) {
        return {
          ...latest,
          as_of: '2026-12-04',
          items: [{ ...latest.items[0], as_of: '2026-12-04' }],
        }
      }
      if (url.startsWith('/market/fear-greed/series')) {
        return { symbol: '000001', name: '上证指数', count: 1, items: [] }
      }
      if (url.startsWith('/market/fear-greed/components')) {
        return { symbol: '000001', name: '上证指数', available: true, reason: null, latest: null, prev: null, dims: [] }
      }
      return {}
    })
    try {
      await mount()
      await waitFor(() => expect(screen.getByTestId('fg-chart-date').textContent).toContain('截至 2026-12-04'))
      expect(screen.getByTestId('fg-chart-date').textContent).toContain('历史')
      expect(screen.getByTestId('fg-item-state-000001').textContent).toContain('历史')
    } finally {
      vi.useRealTimers()
    }
  })
})
