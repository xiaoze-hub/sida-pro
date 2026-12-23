// @vitest-environment jsdom
// 暗盘资金 TOP 榜页面 (2026-09-14 走查缺陷修复):
// ① .tck 暗盘对照列全空 → 整列隐藏(不留 20 行恒空列), 有数据时列头明示"仅持仓股";
// ② 金额单位: 榜单字段后端明确是**万元**(main_net_wan/total_amount_wan/tck_dark_net_wan),
//    旧代码用 toWan(= toAmount 元口径)再除 1e4 ⇒ 11.68亿 显示成 "11.68万"(小 1 万倍)。
import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({ darkFundTop: vi.fn() }))

vi.mock('@sida/api', () => ({
  marketScanApi: {
    darkFundTop: (...a: unknown[]) => mocks.darkFundTop(...a),
    refreshDarkFundTop: vi.fn(),
  },
}))
vi.mock('react-router-dom', () => ({ useNavigate: () => vi.fn() }))

import DarkFundTopPage from '@/pages/DarkFundTop'

/** 一行榜单数据; tck 字段不传 = 非持仓股(后端不给该 key) */
function row(over: Record<string, unknown> = {}) {
  return {
    symbol: '600519',
    name: '贵州茅台',
    ths_code: 'USHA600519',
    main_net_wan: 88000,
    main_net_vol: 1234,
    total_amount_wan: 116836.13,
    source: 'thsdk_dde',
    ...over,
  }
}

function snapshot(top: Array<Record<string, unknown>>, over: Record<string, unknown> = {}) {
  return {
    available: true,
    snapshot_date: '2026-09-11',
    market: 'cn',
    updated_at: '2026-09-11 15:31:02',
    universe: 5141,
    computed: 5100,
    generated_at: '2026-09-11T15:31:02',
    top,
    ...over,
  }
}

/**
 * 表头列名列表(role=columnheader)。
 *
 * 2026-09-18: 页面同时渲染**桌面表格**与**移动端卡片列表**(`hidden md:block` / `md:hidden`),
 * jsdom 不套用 CSS ⇒ 同一行文字会命中两次(`getByText` 报 "Found multiple elements")。
 * 故本文件的断言一律 `within(桌面表格)` 收窄; 卡片的渲染由 `dark-fund-top` 走查基线另管。
 */
function headers(): string[] {
  return within(tbl()).getAllByRole('columnheader').map((th) => th.textContent ?? '')
}

/** 桌面表格(唯一带 role=table 的容器) */
function tbl(): HTMLElement {
  return screen.getByRole('table')
}

describe('DarkFundTop 暗盘资金 TOP 榜', () => {
  afterEach(() => cleanup())
  beforeEach(() => mocks.darkFundTop.mockReset())

  it('全部行都没有 .tck 数据 → 整列隐藏, 页脚说明列被隐藏(不留恒空列)', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([row(), row({ symbol: '000001', name: '平安银行' })]))
    render(<DarkFundTopPage />)
    await screen.findAllByText('贵州茅台')

    expect(headers().some((h) => h.includes('tck 暗盘对照'))).toBe(false)
    expect(screen.getByText(/该列已隐藏/)).toBeTruthy()
    expect(screen.getByText(/都不是持仓股/)).toBeTruthy()
  })

  it('有持仓股数据 → 列出现且列头明示口径范围(信息不丢)', async () => {
    mocks.darkFundTop.mockResolvedValue(
      snapshot([row({ tck_dark_net_wan: 15000 }), row({ symbol: '000001', name: '平安银行' })]),
    )
    render(<DarkFundTopPage />)
    await screen.findAllByText('贵州茅台')

    const tckHeader = headers().find((h) => h.includes('tck 暗盘对照'))
    expect(tckHeader).toBeTruthy()
    expect(tckHeader).toContain('仅持仓股')
    // 持仓股那行按万元口径 → 1.50亿; 非持仓股那行显式 '--', 不编造
    expect(within(tbl()).getByText('+1.50亿')).toBeTruthy()
    expect(within(tbl()).getByText('--')).toBeTruthy()
  })

  it('金额按万元口径渲染: 11.68亿 不能被显示成 "11.68万"', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([row()]))
    render(<DarkFundTopPage />)
    await screen.findAllByText('贵州茅台')

    // 主力净流入(有方向) → 带符号
    expect(within(tbl()).getByText('+8.80亿')).toBeTruthy()
    // 总成交额(规模量) → 不带 '+', 且量级是亿
    expect(within(tbl()).getByText('11.68亿')).toBeTruthy()
    expect(screen.queryByText('+11.68亿')).toBeNull()
    expect(screen.queryByText('8.80万')).toBeNull()
    expect(screen.queryByText('11.68万')).toBeNull()
  })

  it('总成交额缺失(上游 int32 哨兵/无数据) → 显式 --, 不塌成 0', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([row({ total_amount_wan: null })]))
    render(<DarkFundTopPage />)
    await screen.findAllByText('贵州茅台')

    expect(within(tbl()).getByText('--')).toBeTruthy()
    expect(screen.queryByText('0.00万')).toBeNull()
  })

  it('主力净量是字符串脏数(PG DECIMAL)时不崩', async () => {
    mocks.darkFundTop.mockResolvedValue(
      snapshot([row({ main_net_vol: '1234.0' as unknown as number, name: '脏数股' })]),
    )
    render(<DarkFundTopPage />)
    await screen.findAllByText('脏数股')

    // P0(2026-10-18 审计 F17): 净量改为 2 位小数, 不再 0 位舍入
    expect(within(tbl()).getByText('1234.00')).toBeTruthy()
  })

  it('主力净量 0.4661 显示 0.47, 不被 0 位舍入吞成 0', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([row({ main_net_vol: 0.4661, name: '缩影股' })]))
    render(<DarkFundTopPage />)
    await screen.findAllByText('缩影股')

    expect(within(tbl()).getByText('0.47')).toBeTruthy()
    expect(within(tbl()).queryByText('0')).toBeNull()
  })

  it('旧快照只有 main_net_ratio(已弃用别名)时仍能渲染, 不塌成 --', async () => {
    // 历史落库快照用的是旧字段名; 前端必须回落读取 ratio, 否则老快照该列整列变 '-'
    const legacy = row()
    delete (legacy as Record<string, unknown>).main_net_vol
    mocks.darkFundTop.mockResolvedValue(
      snapshot([{ ...legacy, main_net_ratio: 4321, name: '老快照股' }]),
    )
    render(<DarkFundTopPage />)
    await screen.findAllByText('老快照股')

    expect(within(tbl()).getByText('4321.00')).toBeTruthy()
  })

  // P0(2026-10-24 设计走查): 口径错标 —— 本页数据源写死 `thsdk_dde`(同花顺 DDE 主力净流入),
  // 徽章却声明 eastmoney4(东财四档)。两口径不可换算, 属口径红线违反。
  it('服务端口径徽章 = ths(同花顺), 不得再出现 eastmoney4; 原始 source 文本保留', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([row()]))
    const { container } = render(<DarkFundTopPage />)
    await screen.findAllByText('贵州茅台')

    const badges = Array.from(container.querySelectorAll('[data-caliber]'))
    expect(badges.length).toBeGreaterThan(0)
    for (const b of badges) expect(b.getAttribute('data-caliber')).not.toBe('eastmoney4')
    // 同花顺口径(与 thsdk_dde 一致)
    expect(container.querySelector('[data-caliber="ths"]')).not.toBeNull()
    // 修口径不等于删来源: 页面仍如实显示 thsdk_dde
    expect(screen.getAllByText('thsdk_dde').length).toBeGreaterThan(0)
  })

  it('无有效覆盖(股票池 0 / 计算 0 / TOP 空) → 标明数据不可用, 保留真实计数/日期/来源, 不展示排名/方向图例/持仓解释', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([], { universe: 0, computed: 0 }))
    const { container } = render(<DarkFundTopPage />)

    expect(await screen.findByText(/数据不可用/)).toBeTruthy()
    // 保留真实计数/日期/来源(不藏数据)
    const meta = screen.getByTestId('dark-fund-top-meta').textContent ?? ''
    expect(meta).toContain('2026-09-11')
    expect(meta).toContain('thsdk_dde')
    expect(meta).toMatch(/股票池\s*0/)
    expect(meta).toMatch(/实际计算\s*0/)
    // 无有效覆盖: 不展示排名表、方向(吸筹/派发)图例、持仓股解释
    expect(screen.queryByRole('table')).toBeNull()
    expect(container.textContent).not.toMatch(/吸筹|派发/)
    expect(container.textContent).not.toMatch(/持仓股/)
    expect(screen.queryByText(/该列已隐藏/)).toBeNull()
  })

  it('股票池未取到 与 有效池计算失败 分态提示(不混成同一句)', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([], { universe: 0, computed: 0 }))
    const first = render(<DarkFundTopPage />)
    expect(await screen.findByText(/股票池未取到/)).toBeTruthy()
    expect(first.container.textContent).not.toContain('计算失败')
    cleanup()

    mocks.darkFundTop.mockResolvedValue(snapshot([], { universe: 5141, computed: 0 }))
    const second = render(<DarkFundTopPage />)
    expect(await screen.findByText(/计算失败/)).toBeTruthy()
    expect(second.container.textContent).toContain('数据不可用')
    expect(second.container.textContent).not.toContain('股票池未取到')
  })

  it('有效计算成功但空榜 → 不当作失败/数据不可用, 保留计数日期来源', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([], { universe: 5226, computed: 2945 }))
    const { container } = render(<DarkFundTopPage />)

    expect(await screen.findByText(/有效计算完成/)).toBeTruthy()
    expect(container.textContent).not.toMatch(/数据不可用|失败/)
    expect(screen.queryByRole('table')).toBeNull()
    const meta = screen.getByTestId('dark-fund-top-meta').textContent ?? ''
    expect(meta).toContain('2026-09-11')
    expect(meta).toContain('thsdk_dde')
    expect(meta).toMatch(/股票池\s*5226/)
    expect(meta).toMatch(/实际计算\s*2945/)
  })

  it('正常有榜的图例只陈述净流入/净流出, 不写吸筹/派发', async () => {
    mocks.darkFundTop.mockResolvedValue(snapshot([row()]))
    const { container } = render(<DarkFundTopPage />)
    await screen.findAllByText('贵州茅台')

    expect(container.textContent).toContain('主力净流入')
    expect(container.textContent).toContain('主力净流出')
    expect(container.textContent).not.toMatch(/吸筹|派发/)
  })
})
