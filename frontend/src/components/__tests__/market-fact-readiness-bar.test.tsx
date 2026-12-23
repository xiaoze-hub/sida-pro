// @vitest-environment jsdom
/**
 * 行情事实就绪条（2026-12-12 P0b）：
 * - 可用/缺失必须分别展示，不能把「缺失」当「有数据」；
 * - 决策准入未放行时要写清阻塞数据集；
 * - 接口失败按「未知」展示，不给旧数据留后门。
 */
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { MarketFactReadinessBarView } from '@/components/MarketFactReadinessBar'
import type { MarketFactItem, MarketFactReadinessReport } from '@/hooks/useMarketFactReadiness'

afterEach(cleanup)

const item = (over: Partial<MarketFactItem> = {}): MarketFactItem => ({
  dataset: 'daily_k',
  label: '日K',
  status: 'available',
  status_label: '可用',
  reason: 'complete',
  decision_allowed: true,
  trade_date: '2026-12-11',
  source: 'tq_close_market',
  caliber: 'tq 前复权日线',
  collected_at: '2026-12-11T16:00:00+08:00',
  visible_at: '2026-12-11T16:12:00+08:00',
  coverage: { valid: 5402, expected: 5579, ratio: 0.9683, basis: '有效根数/分母' },
  revision: 2,
  latest_revision: 2,
  disclosure: 'published',
  disclosure_note: 'T+0 收盘后',
  failure: null,
  evidence: {},
  ...over,
})

const report = (over: Partial<MarketFactReadinessReport> = {}): MarketFactReadinessReport => ({
  contract: 'market-fact-snapshot/v1',
  as_of: '2026-12-12T10:00:00+08:00',
  purpose: 'market_overview',
  target_date: '2026-12-11',
  datasets: {
    daily_k: item(),
    breadth: item({ dataset: 'breadth', label: '市场宽度', coverage: { valid: null, expected: null, ratio: null, basis: '' } }),
    index_futures: item({ dataset: 'index_futures', label: '股指期货', coverage: { valid: null, expected: null, ratio: null, basis: '' } }),
    margin: item({ dataset: 'margin', label: '两融余额', status: 'unknown', status_label: '未知', reason: 'no_batch_ledger', decision_allowed: false, coverage: { valid: null, expected: null, ratio: null, basis: '' } }),
    etf_shares: item({ dataset: 'etf_shares', label: 'ETF 份额', status: 'missing', status_label: '缺失', reason: 'dataset_not_collected', decision_allowed: false, coverage: { valid: null, expected: null, ratio: null, basis: '' } }),
  },
  decision: { purpose: 'market_overview', allowed: true, required: ['daily_k', 'breadth'], blocking: [] },
  ...over,
})

describe('MarketFactReadinessBarView', () => {
  it('展示交易日与覆盖，并给出放行结论', () => {
    render(<MarketFactReadinessBarView report={report()} />)
    expect(screen.getByText(/决策准入：市场概览所需数据齐全/)).toBeTruthy()
    expect(screen.getByText(/5402\/5579/)).toBeTruthy()
    expect(screen.getAllByText(/2026-12-11/).length).toBeGreaterThan(0)
  })

  it('日K缺失时明确未放行，不把缺失说成可用', () => {
    const r = report()
    r.datasets.daily_k = item({
      status: 'missing', status_label: '缺失', reason: 'no_batch_receipt',
      decision_allowed: false, trade_date: '2026-12-11',
      coverage: { valid: null, expected: null, ratio: null, basis: '' },
    })
    r.decision = {
      purpose: 'market_overview', allowed: false, required: ['daily_k', 'breadth'],
      blocking: [{ dataset: 'daily_k', status: 'missing', reason: 'no_batch_receipt' }],
    }
    render(<MarketFactReadinessBarView report={r} />)
    expect(screen.getByText(/未放行/)).toBeTruthy()
    expect(screen.getByText(/daily_k（no_batch_receipt）/).closest('details')?.open).toBe(false)
    expect(screen.getByText(/市场级校验/)).toBeTruthy()
    expect(screen.getByText(/未取得批次回执/)).toBeTruthy()
    expect(screen.getAllByText(/^缺失/).length).toBeGreaterThan(0)
  })

  it('接口失败展示未知，不展示任何可用状态', () => {
    render(<MarketFactReadinessBarView report={null} error />)
    expect(screen.getByText(/读取失败（未知）/)).toBeTruthy()
    expect(screen.queryByText(/决策准入：市场概览所需数据齐全/)).toBeNull()
    expect(screen.queryByText(/可用/)).toBeNull()
  })
})
