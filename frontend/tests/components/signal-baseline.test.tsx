// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 同池量化对照区块（P2a, 2026-12-12）UI 契约。
 *
 * 真数据纪律：mock 的是网络层（decisionsApi.signalBaseline），组件走真实代码，
 * 不编造后端值、不在前端重算增量。
 *
 * 钉五条：
 *  ① 三档 cohort（严格可见/同日留痕/历史未验证）分开展示，默认落在 verified；
 *  ② verified 无样本 → 明确「暂不结论」，不许拿其它档冒充；
 *  ③ 样本不足行显示 `--`，不显示半成品数字；
 *  ④ 增量与 95% 区间原样透传，区间跨 0 要标注（不能说成有效）；
 *  ⑤ available=false → 显式原因（空即空）。
 */
const mocks = vi.hoisted(() => ({ signalBaseline: vi.fn() }))

vi.mock('@sida/api', () => ({
  decisionsApi: {
    signalBaseline: (...a: unknown[]) => mocks.signalBaseline(...a),
  },
}))

import SignalBaselineSection from '@/components/SignalBaselineSection'

function item(over: Record<string, unknown> = {}) {
  return {
    signal_kind: 'resonance3',
    category: '多指标共振',
    cohort: 'recorded_same_day',
    cohort_label: '同日留痕（可见时刻未证）',
    horizon: 1,
    match: { planned_slots: 42, paired_slots: 40, unverified_days: 1,
      control_entry: 0, control_exit: 0, control_unknown: 2 },
    market_reference: { n_days: 26, gross_avg_ret_pct: 0.16 },
    n_signal: 40,
    n_days: 25,
    insufficient: false,
    note: '',
    cost_bps: 20,
    exec: {
      n: 40,
      win_rate: 0.58,
      avg_ret_pct: 1.8,
      mae_pct: -1.1,
      baseline_win_rate: 0.51,
      baseline_avg_ret_pct: 0.55,
      baseline_mae_pct: -1.3,
      excess_win_pp: 7,
      excess_ret_pct: 1.25,
      excess_mae_pp: 0.2,
      excess_win_ci: [1, 13],
      excess_ret_ci: [0.4, 2.1],
      n_days: 25,
    },
    gross: {
      n: 40,
      win_rate: 0.6,
      avg_ret_pct: 2,
      baseline_win_rate: 0.52,
      baseline_avg_ret_pct: 0.6,
      excess_win_pp: 8,
      excess_ret_pct: 1.4,
      excess_ret_ci: [0.5, 2.2],
      n_days: 25,
    },
    tradability: { untradable_entry: 2, untradable_exit: 1, unknown: 0 },
    strata: [
      { dimension: 'regime', key: 'ferment', label: '发酵', n_rows: 30, n_days: 20, excess_ret_pct: 1.6, insufficient: false },
      { dimension: 'env', key: 'up', label: '大盘上行', n_rows: 25, n_days: 18, excess_ret_pct: null, insufficient: true },
    ],
    ...over,
  }
}

const BASE = {
  available: true,
  as_of_date: '20261212',
  window_days: 180,
  cost_bps: 20,
  baseline_mode: 'frozen_pool_equal_slots_v2',
  universe_size: 5579,
  cohorts: { verified: 0, recorded_same_day: 3, unverified: 2 },
  cohort_labels: {
    verified: '严格可见（首次证据已证）',
    recorded_same_day: '同日留痕（可见时刻未证）',
    unverified: '历史未验证（隔离，不并入结论）',
  },
  items: [item()],
  note: '增量 = 信号 − 同日同池等权基准。',
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.signalBaseline.mockResolvedValue(BASE)
})
afterEach(() => cleanup())

describe('SignalBaselineSection · 同池量化对照', () => {
  it('默认落在「严格可见」；无样本时明确暂不结论，不拿历史档冒充', async () => {
    render(<SignalBaselineSection />)
    await waitFor(() => expect(screen.getByText(/暂无样本/)).toBeTruthy())
    expect(screen.getByText(/严格可见样本不足时不下结论/)).toBeTruthy()
    // 三档都在（计数来自后端）
    expect(screen.getByRole('tab', { name: /严格可见（首次证据已证）（0）/ })).toBeTruthy()
    expect(screen.getByRole('tab', { name: /同日留痕（可见时刻未证）（3）/ })).toBeTruthy()
    expect(screen.getByRole('tab', { name: /历史未验证（隔离，不并入结论）（2）/ })).toBeTruthy()
  })

  it('隔离档即使载荷混入数字也不显示严格增量', async () => {
    render(<SignalBaselineSection />)
    fireEvent.click(await screen.findByRole('tab', { name: /同日留痕/ }))
    fireEvent.click(await screen.findByRole('button', { name: /展开 resonance3/ }))
    expect(screen.queryByText('+1.25%')).toBeNull()
    expect(screen.queryByText(/1.60%/)).toBeNull()
    expect(screen.getByText(/信号 -- vs 基准 --/)).toBeTruthy()
    expect(screen.getByText(/市场参考.*0.16%/)).toBeTruthy()
  })

  it('可核验样本显示增量、区间、冻结名额和对照缺失', async () => {
    mocks.signalBaseline.mockResolvedValue({ ...BASE, items: [item({ cohort: 'verified' })] })
    render(<SignalBaselineSection />)
    expect(await screen.findByText(/配对名额 40\/42/)).toBeTruthy()
    expect(screen.getByText(/对照未知 2/)).toBeTruthy()
    await waitFor(() => expect(screen.getByText('resonance3')).toBeTruthy())
    expect(screen.getByText('+1.25%')).toBeTruthy() // 收益增量（后端 1.25%）
    expect(screen.getByText('+7.00pp')).toBeTruthy() // 胜率增量
    expect(screen.getByText(/95% \[0.40, 2.10\]/)).toBeTruthy()
    expect(screen.getByText(/买不进 2/)).toBeTruthy()
    expect(screen.getByText(/卖不出 1/)).toBeTruthy()
  })

  it('区间跨 0 时标注「跨 0」，不暗示增量有效', async () => {
    mocks.signalBaseline.mockResolvedValue({
      ...BASE,
      items: [
        item({
          cohort: 'verified',
          exec: {
            ...item().exec,
            excess_ret_ci: [-0.3, 1.9],
          },
        }),
      ],
    })
    render(<SignalBaselineSection />)
    await waitFor(() => expect(screen.getByText(/跨 0/)).toBeTruthy())
  })

  it('样本不足 → 显示 -- 与说明，不显示数字', async () => {
    mocks.signalBaseline.mockResolvedValue({
      ...BASE,
      items: [
        item({
          insufficient: true,
          n_signal: 3,
          n_days: 2,
          note: '样本不足（可执行信号行 3 < 30 或配对交易日 2 < 20）—— 不给数字、不做结论',
          exec: {
            ...item().exec,
            win_rate: null,
            avg_ret_pct: null,
            mae_pct: null,
            baseline_win_rate: null,
            baseline_avg_ret_pct: null,
            baseline_mae_pct: null,
            excess_win_pp: null,
            excess_ret_pct: null,
            excess_ret_ci: [null, null],
            excess_win_ci: [null, null],
          },
          gross: {
            ...item().gross,
            win_rate: null,
            avg_ret_pct: null,
            baseline_win_rate: null,
            baseline_avg_ret_pct: null,
            excess_win_pp: null,
            excess_ret_pct: null,
          },
        }),
      ],
    })
    render(<SignalBaselineSection />)
    fireEvent.click(await screen.findByRole('tab', { name: /同日留痕/ }))
    await waitFor(() => expect(screen.getAllByText('--').length).toBeGreaterThan(0))
    expect(screen.getAllByText('样本不足').length).toBeGreaterThan(0)
  })

  it('无快照时显式说明原因，不补造数字', async () => {
    mocks.signalBaseline.mockResolvedValue({ available: false, reason: '尚无同池基准快照', items: [] })
    render(<SignalBaselineSection />)
    await waitFor(() => expect(screen.getByText(/暂无快照/)).toBeTruthy())
    expect(screen.getByText(/不补造/)).toBeTruthy()
  })

  it('重读失败保留旧快照并标明状态', async () => {
    mocks.signalBaseline.mockResolvedValueOnce(BASE).mockRejectedValueOnce(new Error('offline'))
    render(<SignalBaselineSection />)
    fireEvent.click(await screen.findByRole('button', { name: /重读快照/ }))
    expect(await screen.findByText(/更新失败.*保留/)).toBeTruthy()
    expect(screen.getByText(/20261212/)).toBeTruthy()
    expect(screen.getByRole('tab', { name: /严格可见/ })).toBeTruthy()
  })
})
