/**
 * 行情事实就绪条 —— 真实浏览器 fixture（只连本机 vite，不出网）。
 *
 * 用途：浅色/深色 + 手机宽度下检查真实组件的可读性与状态色；
 * 同时渲染「齐全」「未放行」「接口失败」三种状态，防止只验 happy path。
 */
import { createElement } from 'react'
import { createRoot } from 'react-dom/client'

import '@/index.css'
import { MarketFactReadinessBarView } from '@/components/MarketFactReadinessBar'
import type { MarketFactItem, MarketFactReadinessReport } from '@/hooks/useMarketFactReadiness'

const qs = new URLSearchParams(location.search)
const theme = qs.get('theme') === 'dark' ? 'dark' : 'light'
document.documentElement.classList.toggle('dark', theme === 'dark')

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

const ready: MarketFactReadinessReport = {
  contract: 'market-fact-snapshot/v1',
  as_of: '2026-12-12T10:00:00+08:00',
  purpose: 'market_overview',
  target_date: '2026-12-11',
  datasets: {
    daily_k: item(),
    breadth: item({ dataset: 'breadth', label: '市场宽度', coverage: { valid: 5578, expected: 5578, ratio: 1, basis: '家数自洽' } }),
    index_futures: item({ dataset: 'index_futures', label: '股指期货', coverage: { valid: 3, expected: 3, ratio: 1, basis: 'IH/IC/IM' } }),
    margin: item({ dataset: 'margin', label: '两融余额', status: 'unknown', status_label: '未知', reason: 'no_batch_ledger', decision_allowed: false, coverage: { valid: null, expected: null, ratio: null, basis: '' } }),
    etf_shares: item({ dataset: 'etf_shares', label: 'ETF 份额', status: 'missing', status_label: '缺失', reason: 'dataset_not_collected', decision_allowed: false, coverage: { valid: null, expected: null, ratio: null, basis: '' } }),
  },
  decision: { purpose: 'market_overview', allowed: true, required: ['daily_k', 'breadth'], blocking: [] },
}

const blocked: MarketFactReadinessReport = {
  ...ready,
  datasets: {
    ...ready.datasets,
    daily_k: item({
      status: 'missing', status_label: '缺失', reason: 'no_batch_receipt',
      decision_allowed: false, trade_date: '2026-12-11',
      coverage: { valid: null, expected: null, ratio: null, basis: '' },
    }),
  },
  decision: {
    purpose: 'market_overview',
    allowed: false,
    required: ['daily_k', 'breadth'],
    blocking: [{ dataset: 'daily_k', status: 'missing', reason: 'no_batch_receipt' }],
  },
}

const root = createRoot(document.getElementById('root') as HTMLElement)
root.render(
  createElement('div', { className: 'text-[14px]' }, [
    createElement('div', { key: 'a', className: 'label' }, `浅/深色 = ${theme} · 齐全（放行）`),
    createElement(MarketFactReadinessBarView, { key: 'b', report: ready, compact: true }),
    createElement('div', { key: 'c', className: 'label' }, '日K 缺失（未放行）'),
    createElement(MarketFactReadinessBarView, { key: 'd', report: blocked }),
    createElement('div', { key: 'e', className: 'label' }, '接口失败（未知）'),
    createElement(MarketFactReadinessBarView, { key: 'f', report: null, error: true }),
  ]),
)
