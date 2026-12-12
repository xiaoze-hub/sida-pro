// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * P2b 信号治理段契约：
 *  - 样本不足/回溯切分必须显式标注，不许显示编造数字；
 *  - 生命周期变更必须先发起提案，审批后才改变显示状态；
 *  - 没有设置管理权限时不显示审批/发起按钮（服务端仍会 403）。
 */
const mocks = vi.hoisted(() => ({
  signalGovernance: vi.fn(),
  refreshSignalGovernance: vi.fn(),
  proposeSignalTransition: vi.fn(),
  approveSignalTransition: vi.fn(),
  rejectSignalTransition: vi.fn(),
  permissions: vi.fn(),
}))

vi.mock('@sida/api', () => ({
  decisionsApi: {
    signalGovernance: (...a: unknown[]) => mocks.signalGovernance(...a),
    refreshSignalGovernance: (...a: unknown[]) => mocks.refreshSignalGovernance(...a),
    proposeSignalTransition: (...a: unknown[]) => mocks.proposeSignalTransition(...a),
    approveSignalTransition: (...a: unknown[]) => mocks.approveSignalTransition(...a),
    rejectSignalTransition: (...a: unknown[]) => mocks.rejectSignalTransition(...a),
  },
  getToken: () => 'test-token',
  getMyPermissions: (...a: unknown[]) => mocks.permissions(...a),
}))

import SignalGovernanceSection from '@/components/SignalGovernanceSection'

const BASE = {
  available: true,
  reason: null,
  as_of_date: '20261212',
  params: [
    {
      signal_kind: 'resonance3', version: 2, params_hash: 'a'.repeat(64),
      status: 'frozen', frozen_at: '2026-12-12 18:50:00', frozen_by: 'system:governance_refresh', note: '',
    },
  ],
  oos: [
    {
      metric_kind: 'oos', as_of_date: '20261212', signal_kind: 'resonance3', horizon: 1, arm: 'verified',
      param_version_id: 1, window_start: '20260901', window_end: '20261128', n_days: 60, n_slots: 240,
      n_control_slots: 0, value_pct: 1.2, control_pct: null, delta_pct: 1.2,
      ci: [0.4, 2.0] as [number, number], win_rate: null, control_win_rate: null,
      verdict: 'retrospective', pit_ok: 0, insufficient: 0,
      detail: { reason: '参数版本冻结日 2026-12-12 晚于测试窗起点 2026-09-01', folds: [] },
    },
    {
      metric_kind: 'oos', as_of_date: '20261212', signal_kind: 'gs_cross', horizon: 3, arm: 'verified',
      param_version_id: 2, window_start: '20260901', window_end: '20261128', n_days: 12, n_slots: 30,
      n_control_slots: 0, value_pct: null, control_pct: null, delta_pct: null,
      ci: [null, null] as [number | null, number | null], win_rate: null, control_win_rate: null,
      verdict: 'insufficient', pit_ok: 0, insufficient: 1,
      detail: { reason: '第 2 折 12 日/30 名额不足', folds: [] },
    },
  ],
  drift: [],
  ai_control: [],
  shadow: [],
  lifecycle: {
    states: [
      { subject_key: 'resonance3', state: 'observe', since: '', updated_at: '', updated_by: '', note: '' },
      { subject_key: 'gs_cross', state: 'production', since: '', updated_at: '', updated_by: '', note: '' },
    ],
    proposals: [
      {
        proposal_id: 9, subject_key: 'resonance3', from_state: 'observe', to_state: 'production',
        reason: '影子累计达标', actor_id: 'admin', actor_role: 'owner', created_at: '2026-12-12 19:00:00',
        status: 'pending', decided_by: null, decided_at: null, decision_reason: null,
      },
    ],
    events: [],
  },
  state_labels: { experiment: '实验', observe: '观察', production: '正式', degraded: '降级', paused: '暂停', retired: '淘汰' },
  note: '样本不足一律不给结论。',
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.permissions.mockResolvedValue({ effective: ['manage_settings'] })
  mocks.signalGovernance.mockResolvedValue(BASE)
})

afterEach(() => cleanup())

describe('SignalGovernanceSection', () => {
  it('展示参数版本、样本外口径与回溯/样本不足标签', async () => {
    render(<SignalGovernanceSection />)
    const sec = await screen.findByTestId('signal-governance')
    await waitFor(() => expect(sec.textContent).toContain('v2'))
    expect(sec.textContent).toContain('回溯切分·非PIT')
    expect(sec.textContent).toContain('样本不足')
    expect(sec.textContent).toContain('resonance3')
    expect(sec.textContent).toContain('不会自动改生产权重')
  })

  it('有权限时审批通过会调用后端并刷新', async () => {
    mocks.approveSignalTransition.mockResolvedValue({ status: 'approved' })
    render(<SignalGovernanceSection />)
    const btn = await screen.findByRole('button', { name: '通过' })
    fireEvent.click(btn)
    await waitFor(() => expect(mocks.approveSignalTransition).toHaveBeenCalledWith(9))
    await waitFor(() => expect(mocks.signalGovernance).toHaveBeenCalledTimes(2))
  })

  it('无设置权限时只剩查看，不显示发起/审批按钮', async () => {
    mocks.permissions.mockResolvedValue({ effective: [] })
    render(<SignalGovernanceSection />)
    await screen.findByTestId('signal-governance')
    await waitFor(() => expect(screen.queryByRole('button', { name: '通过' })).toBeNull())
    expect(screen.queryByRole('button', { name: '发起提案' })).toBeNull()
    expect(screen.getByText(/只有查看权限/)).toBeTruthy()
  })

  it('空观测显式说明，不补造数字', async () => {
    mocks.signalGovernance.mockResolvedValue({
      ...BASE, available: false, reason: '治理表未迁移（需 264+）', params: [], oos: [],
      drift: [], ai_control: [], shadow: [],
      lifecycle: { states: [], proposals: [], events: [] },
    })
    render(<SignalGovernanceSection />)
    const sec = await screen.findByTestId('signal-governance')
    await waitFor(() => expect(sec.textContent).toContain('暂无治理观测'))
    expect(sec.textContent).toContain('治理表未迁移')
  })
})
