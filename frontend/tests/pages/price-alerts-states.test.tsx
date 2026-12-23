// @vitest-environment jsdom
/**
 * 价格提醒页三态：加载中/成功空/读取失败必须分开。
 * 失败时显示错误 + 重试；不能继续显示「暂无价格提醒规则」或 0 条摘要。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  fetchAPI: vi.fn(),
  stocksApi: { list: vi.fn() },
}))
vi.mock('@sida/api', () => api)
vi.mock('@sida/biz-ui/components/price-alert-form-dialog', () => ({ default: () => null }))
vi.mock('@sida/base-ui/components/ui/dialog', () => ({
  Dialog: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  DialogContent: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  DialogHeader: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  DialogTitle: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  DialogDescription: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}))

import PriceAlertsPage from '@/pages/PriceAlerts'

function renderPage() {
  return render(
    <MemoryRouter>
      <PriceAlertsPage />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  api.fetchAPI.mockReset()
  api.stocksApi.list.mockReset()
  api.stocksApi.list.mockResolvedValue([])
})

afterEach(() => {
  cleanup()
})

describe('Price alerts page states', () => {
  it('加载中：显示加载态且计数为 --，不显示空规则或 0', () => {
    api.fetchAPI.mockImplementation(() => new Promise(() => {}))
    renderPage()
    expect(screen.getByTestId('price-alerts-loading')).toBeTruthy()
    expect(screen.getByTestId('price-alerts-count').textContent).toContain('--')
    expect(screen.queryByText('暂无价格提醒规则')).toBeNull()
    expect(screen.getByTestId('price-alerts-count').textContent).not.toContain('0')
  })

  it('读取失败：错误 + 重试，不显示暂无规则或零计数；重试恢复真空态', async () => {
    let fail = true
    api.fetchAPI.mockImplementation((url: string) => {
      if (url === '/price-alerts') {
        if (fail) {
          fail = false
          return Promise.reject(new Error('503 Service Unavailable'))
        }
        return Promise.resolve([])
      }
      return Promise.resolve([])
    })
    renderPage()
    const error = await screen.findByTestId('price-alerts-error')
    expect(error.textContent).toContain('503 Service Unavailable')
    expect(screen.getByTestId('price-alerts-count').textContent).toContain('--')
    expect(screen.queryByText('暂无价格提醒规则')).toBeNull()
    expect(screen.queryByText(/规则数：0/)).toBeNull()

    fireEvent.click(screen.getByTestId('price-alerts-retry'))
    const empty = await screen.findByTestId('price-alerts-empty')
    expect(empty.textContent).toContain('暂无价格提醒规则')
    expect(screen.getByTestId('price-alerts-count').textContent).toContain('0')
  })

  it('成功空：真空态且规则数为 0', async () => {
    api.fetchAPI.mockImplementation(() => Promise.resolve([]))
    renderPage()
    const empty = await screen.findByTestId('price-alerts-empty')
    expect(empty.textContent).toContain('暂无价格提醒规则')
    expect(screen.getByTestId('price-alerts-count').textContent).toContain('规则数：0')
  })

  it('成功有数据：显示真实规则数与规则', async () => {
    api.fetchAPI.mockImplementation((url: string) => {
      if (url === '/price-alerts') {
        return Promise.resolve([
          {
            id: 7,
            stock_id: 1,
            stock_symbol: '002361',
            stock_name: '神剑股份',
            market: 'CN',
            name: '神剑股份 价格提醒',
            enabled: true,
            condition_group: { op: 'and', items: [{ type: 'price', op: '>=', value: 10 }] },
            market_hours_mode: 'trading_only',
            cooldown_minutes: 30,
            max_triggers_per_day: 3,
            repeat_mode: 'repeat',
            expire_at: null,
            notify_channel_ids: [],
            last_trigger_at: null,
            trigger_count_today: 0,
            trigger_date: '2026-12-22',
          },
        ])
      }
      return Promise.resolve([])
    })
    renderPage()
    expect(await screen.findByText('神剑股份 价格提醒')).toBeTruthy()
    expect(screen.getByTestId('price-alerts-count').textContent).toContain('规则数：1')
  })
})
