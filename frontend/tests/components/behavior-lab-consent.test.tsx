// @vitest-environment jsdom
/**
 * P3a 行为实验室页面 · 授权门禁与诚实空态（2026-12-13）。
 *
 * 钉三件事：
 *  ① **未授权不显示任何导入入口** —— 页面只给条款 + 勾选 + 登记授权；
 *  ② 已授权才出现「选择文件」，并且默认提示「上传后仍需逐笔勾选」；
 *  ③ 运行结果里样本不足只写「样本不足」，没有提醒时明确写「没有达到提醒门槛」，
 *     不出现「建议买入/卖出」这类越界文案。
 */
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ fetchAPI: vi.fn() }))
vi.mock('@sida/api', () => ({ fetchAPI: api.fetchAPI }))

import BehaviorLabPage from '@/pages/BehaviorLab'

const NOT_GRANTED = {
  granted: false,
  consent_version: null,
  granted_at: null,
  current_version: 'v1',
  needs_regrant: false,
  consent_text: '我自愿授权「数智分析 Pro」在本账号内解析并分析我上传的交割单。\n1) 逐笔授权。',
  text_snapshot: null,
  note: '尚未授权',
}

const GRANTED = {
  ...NOT_GRANTED,
  granted: true,
  consent_version: 'v1',
  granted_at: '2026-12-13 10:00:00',
}

function route(handlers: Record<string, any>) {
  api.fetchAPI.mockImplementation((url: string) => {
    for (const [key, value] of Object.entries(handlers)) {
      if (url.startsWith(key)) return Promise.resolve(value)
    }
    return Promise.reject(new Error(`unexpected ${url}`))
  })
}

beforeEach(() => {
  api.fetchAPI.mockReset()
})

afterEach(() => {
  cleanup()
})

describe('BehaviorLab 授权门禁', () => {
  it('未授权时只显示条款与登记授权，不出现任何导入入口', async () => {
    route({
      '/behavior-lab/consent': NOT_GRANTED,
      '/behavior-lab/latest': { available: false, reason: '尚未运行行为实验室' },
    })
    render(<BehaviorLabPage />)

    expect(await screen.findByText(/我自愿授权/)).toBeTruthy()
    expect(screen.getByRole('button', { name: '登记授权' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /选择文件/ })).toBeNull()
    expect(screen.queryByText(/上传交割单 → 逐笔授权/)).toBeNull()
    expect(screen.getByText(/没有授权就不会解析任何真实交割单/)).toBeTruthy()
  })

  it('已授权后出现导入入口，并提示逐笔勾选', async () => {
    route({
      '/behavior-lab/consent': GRANTED,
      '/behavior-lab/imports': { imports: [] },
      '/behavior-lab/plans': { plans: [] },
      '/behavior-lab/latest': { available: false, reason: '尚未运行行为实验室' },
    })
    render(<BehaviorLabPage />)

    await waitFor(() => expect(screen.getByText(/已授权 v1/)).toBeTruthy())
    expect(await screen.findByRole('button', { name: /选择文件/ })).toBeTruthy()
    expect(screen.getByText(/PDF 请先导出 CSV/)).toBeTruthy()
    expect(screen.getByText(/还没有导入记录/)).toBeTruthy()
  })
})

describe('BehaviorLab 结果诚实口径', () => {
  it('样本不足显示「样本不足」，无提醒时明确说明未达门槛', async () => {
    route({
      '/behavior-lab/consent': GRANTED,
      '/behavior-lab/imports': { imports: [] },
      '/behavior-lab/plans': { plans: [] },
      '/behavior-lab/latest': {
        available: true,
        reason: '',
        run_id: 3,
        as_of: '2026-12-13',
        counts: { trades: 2, roundtrips: 1, env_unknown: 1 },
        profile: {
          profile_text: '本次用 1 个已平仓回合做画像。',
          bars_error: '日线为空（未回填或非交易日）',
          by_environment: {
            all: {
              roundtrips: 1,
              win_rate: null,
              net_pnl: { mean: null },
              hold_days_median: null,
              chase: { rate: null },
              early_exit: { rate: null },
              plan: { off_plan_rate: 1 },
            },
          },
          counterfactual: {
            net_pnl_total: 95,
            fee_total: 11,
            slippage_est_total: 1.1,
            capital_yuan_days: 4000,
            opportunity_n: 0,
            rule_deltas: {},
            flags: {},
            note: '滑点为估算',
          },
        },
        findings: [
          {
            dimension: 'chase_high',
            environment: 'all',
            severity: 'info',
            evidence_grade: 'insufficient',
            sample_size: 1,
            effect: null,
            statement: '全环境：追高买入 样本不足（1 < 10 个已平仓回合），不给比例、不做提醒。',
            evidence: { wilson_lower: null },
          },
        ],
        reminders: [],
      },
    })
    render(<BehaviorLabPage />)

    // 表格里的证据等级 chip 与结论文案都含「样本不足」：确认至少两处都在，且没有数字冒充
    expect((await screen.findAllByText(/样本不足/)).length).toBeGreaterThanOrEqual(2)
    expect(screen.getByText(/没有达到提醒门槛的结论/)).toBeTruthy()
    expect(screen.getByText(/未做多重比较校正/)).toBeTruthy()
    expect(screen.getByText(/不显示买卖建议、不自动下单/)).toBeTruthy()
    expect(screen.queryByText(/建议买入/)).toBeNull()
  })
})
