// @vitest-environment jsdom
/**
 * 决策假设区块（P1a，2026-12-12）：
 * - 首次可见时间不可证时必须显「时点未知」，不能显示成"刚刚"；
 * - 正反证据分列，状态用中文标签；
 * - 历史未归属只给总数（隔离），不混进列表；
 * - 点开时间线后展示只追加事件的来源/算法/缺失绑定项。
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import DecisionHypothesisSection from '@/components/DecisionHypothesisSection'

const mocks = vi.hoisted(() => ({
  hypotheses: vi.fn(),
  timeline: vi.fn(),
  track: vi.fn(),
}))

vi.mock('@sida/api', () => ({
  decisionsApi: {
    hypotheses: mocks.hypotheses,
    hypothesisTimeline: mocks.timeline,
    trackHypothesis: mocks.track,
  },
  hypothesisStatusLabel: (s: string) =>
    ({ open: '待证', confirmed: '已确认', expired: '已到期' } as Record<string, string>)[s] ?? s,
  hypothesisEventLabel: (s: string) =>
    ({ first_seen: '首次', support: '正证据', counter: '反证据' } as Record<string, string>)[s] ?? s,
}))

afterEach(cleanup)
beforeEach(() => {
  mocks.hypotheses.mockReset()
  mocks.timeline.mockReset()
  mocks.track.mockReset()
})

const item = (over: Record<string, unknown> = {}) => ({
  id: 1,
  hypothesis_key: 'resonance3|002361|20261212',
  scope: 'system',
  origin: 'signal',
  signal_kind: 'resonance3',
  symbol: '002361',
  trade_date: '20261212',
  status: 'open',
  status_reason: '',
  deadline: '2026-12-17',
  supporting: 2,
  counter: 1,
  evidence_count: 3,
  event_count: 4,
  first_seen_at: null,
  first_seen_state: 'unknown',
  last_event_at: null,
  pool_version: 'pool-1212',
  algorithm: 'unit.v1',
  run_id: 'v0.11.69',
  revision: 4,
  is_terminal: false,
  scope_user_id: null,
  ...over,
})

const listPayload = (over: Record<string, unknown> = {}) => ({
  available: true,
  items: [item()],
  total: 1,
  count: 1,
  has_more: false,
  summary: {
    available: true,
    total: 1,
    by_status: { open: 1 },
    by_origin: { signal: 1 },
    scopes: ['system', 'user:u1'],
    unknown_total: 3,
    note: '',
  },
  unknown: { available: true, total: 3, items: [], note: '历史归属不可证，已隔离' },
  scopes: ['system', 'user:u1'],
  note: '',
  ...over,
})

const timelinePayload = {
  available: true,
  hypothesis: item(),
  count: 2,
  append_only: true,
  scope_used: 'system',
  note: '',
  events: [
    {
      id: 1,
      seq: 1,
      event_type: 'first_seen',
      stance: 'neutral',
      reason: '信号首次入账',
      source: 'pipeline',
      actor: 'pipeline:record_signal',
      visible_at: null,
      visible_state: 'unknown',
      as_of: '20261212',
      snapshot: { price_at_signal: 10.5 },
      snapshot_hash: 'abcdef1234567890',
      binding_state: 'partial',
      binding_missing: ['visible_at', 'pool_version'],
      algorithm: 'decision_log.record_signal/v1',
      run_id: 'v0.11.69',
      pool_version: '',
      payload: {},
      recorded_at: '2026-12-12 12:00:00',
    },
    {
      id: 2,
      seq: 2,
      event_type: 'support',
      stance: 'positive',
      reason: '趋势=G信号',
      source: 'unit',
      actor: 'ai:decision_synth',
      visible_at: '2026-12-12T10:31:00+08:00',
      visible_state: 'exact',
      as_of: '20261212',
      snapshot: {},
      snapshot_hash: '',
      binding_state: 'partial',
      binding_missing: ['snapshot'],
      algorithm: 'unit.v1',
      run_id: 'v0.11.69',
      pool_version: 'pool-1212',
      payload: {},
      recorded_at: '2026-12-12 12:01:00',
    },
  ],
}

describe('DecisionHypothesisSection', () => {
  it('首见时间不可证显「时点未知」，正反证据与状态可见', async () => {
    mocks.hypotheses.mockResolvedValue(listPayload())
    render(<DecisionHypothesisSection />)
    expect(await screen.findByText('002361')).toBeTruthy()
    expect(screen.getByText('时点未知')).toBeTruthy()
    expect(screen.getByText('+2')).toBeTruthy()
    expect(screen.getByText('−1')).toBeTruthy()
    expect(screen.getAllByText('待证').length).toBeGreaterThan(0)
    // 历史未归属只给总数，不混进主列表
    expect(screen.getByText(/历史未归属 3/)).toBeTruthy()
  })

  it('点开时间线展示首次/正证据与缺失绑定项', async () => {
    mocks.hypotheses.mockResolvedValue(listPayload())
    mocks.timeline.mockResolvedValue(timelinePayload)
    render(<DecisionHypothesisSection />)
    await screen.findByText('002361')
    fireEvent.click(screen.getByLabelText('展开证据时间线 002361'))
    await waitFor(() => expect(mocks.timeline).toHaveBeenCalledWith('resonance3|002361|20261212', 'system'))
    expect(await screen.findByText('首次')).toBeTruthy()
    expect(screen.getByText('正证据')).toBeTruthy()
    expect(screen.getByText(/证据绑定缺少: 可见时间、候选池版本/)).toBeTruthy()
  })

  it('加入跟踪调用真实接口并提示幂等', async () => {
    mocks.hypotheses.mockResolvedValue(listPayload())
    mocks.track.mockResolvedValue({ available: true, accepted: 1, deduped: 0, hypothesis: item() })
    render(<DecisionHypothesisSection />)
    await screen.findByText('002361')
    fireEvent.click(screen.getByRole('button', { name: '加入跟踪' }))
    await waitFor(() => expect(mocks.track).toHaveBeenCalledWith(expect.objectContaining({ source_revision: 4 })))
    expect(await screen.findByText(/已加入跟踪 002361/)).toBeTruthy()
  })

  it('后到的旧时间线不能覆盖新选择', async () => {
    const next = item({ symbol: '600000', hypothesis_key: 'resonance3|600000|20261212' })
    mocks.hypotheses.mockResolvedValue(listPayload({ items: [item(), next] }))
    let finish!: (value: typeof timelinePayload) => void
    mocks.timeline.mockReturnValueOnce(new Promise((resolve) => { finish = resolve }))
      .mockResolvedValueOnce({ ...timelinePayload, hypothesis: next, events: [{ ...timelinePayload.events[0], reason: '新标的' }] })
    render(<DecisionHypothesisSection />)
    fireEvent.click(await screen.findByLabelText('展开证据时间线 002361'))
    fireEvent.click(screen.getByLabelText('展开证据时间线 600000'))
    await screen.findByText('新标的')
    await act(async () => { finish(timelinePayload) })
    expect(screen.queryByText('信号首次入账')).toBeNull()
    expect(screen.getByText('新标的')).toBeTruthy()
  })

  it('接口失败时只在本区块提示并可重试', async () => {
    mocks.hypotheses.mockRejectedValueOnce(new Error('网络错误'))
    render(<DecisionHypothesisSection />)
    expect(await screen.findByText('网络错误')).toBeTruthy()
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
  })
})
