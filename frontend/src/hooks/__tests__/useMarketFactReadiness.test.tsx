// @vitest-environment jsdom
/**
 * 行情事实就绪条取数路径（2026-12-12 P0c 回归）。
 *
 * 线上缺陷：hook 里写 `/api/market-facts/readiness?...`，而 `fetchAPI` 自己会拼
 * `API_BASE='/api'` → 真实请求被拼成两层前缀，生产 404，
 * 就绪条恒为「数据就绪状态读取失败（未知）」。
 *
 * 这里钉住两点：① 传给传输层的是相对 `/api` 的路径（全局只有一次 `/api` 前缀）；
 * ② 载荷能正常解析成 report（不是把 404 当空数据）。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useMarketFactReadiness } from '../useMarketFactReadiness'

const report = {
  contract: 'market-fact-snapshot/v1',
  as_of: '2026-12-12T20:00:00+08:00',
  purpose: 'market_overview',
  target_date: '2026-12-11',
  datasets: {
    daily_k: {
      dataset: 'daily_k',
      label: '日K',
      status: 'available',
      status_label: '可用',
      reason: 'complete',
      decision_allowed: true,
      trade_date: '2026-12-11',
      source: 'tq',
      caliber: 'tq 前复权日线',
      collected_at: null,
      visible_at: null,
      coverage: { valid: 5579, expected: 5579, ratio: 1, basis: '有效根数/分母' },
      revision: 1,
      latest_revision: 1,
      disclosure: 'published',
      disclosure_note: '',
      failure: null,
      evidence: {},
    },
  },
  decision: { purpose: 'market_overview', allowed: true, required: ['daily_k'], blocking: [] },
}

function okResponse(data: unknown): Response {
  return {
    status: 200,
    headers: { get: () => 'application/json' },
    json: async () => ({ code: 0, success: true, data, message: '' }),
    text: async () => JSON.stringify({ code: 0, success: true, data, message: '' }),
  } as unknown as Response
}

function wrapper(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
}

const fetchMock = vi.fn()
const originalFetch = global.fetch

beforeEach(() => {
  fetchMock.mockReset()
  fetchMock.mockResolvedValue(okResponse(report))
  global.fetch = fetchMock as unknown as typeof fetch
})

afterEach(() => {
  global.fetch = originalFetch
})

describe('行情事实就绪条取数路径', () => {
  it('请求路径只带一次 /api 前缀，且载荷解析为 report', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
    const hook = renderHook(() => useMarketFactReadiness('market_overview'), { wrapper: wrapper(client) })

    await waitFor(() => expect(hook.result.current.report).not.toBeNull())

    const url = String(fetchMock.mock.calls[0][0])
    expect(url).toBe('/api/market-facts/readiness?purpose=market_overview')
    expect(url.split('/api').length - 1).toBe(1)
    expect(hook.result.current.error).toBe(false)
    expect(hook.result.current.report?.datasets.daily_k.status).toBe('available')
  })

  it('purpose 透传到查询串（display/leverage 等不得写死）', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
    const hook = renderHook(() => useMarketFactReadiness('leverage'), { wrapper: wrapper(client) })
    await waitFor(() => expect(hook.result.current.report).not.toBeNull())
    expect(String(fetchMock.mock.calls[0][0])).toBe('/api/market-facts/readiness?purpose=leverage')
  })
})
