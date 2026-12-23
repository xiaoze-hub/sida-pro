// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({ fetchAPI: vi.fn() }))
vi.mock('@sida/api', () => ({ fetchAPI: (...a: unknown[]) => mocks.fetchAPI(...a) }))

import ThemeMoodPage from '@/pages/ThemeMood'

const RESP = {
  trade_date: '20260911',
  window: 20,
  count: 2,
  dates: ['20260831', '20260901', '20260910', '20260911'],
  market: [
    { date: '20260831', score: 71.5 },
    { date: '20260901', score: 83.8 },
    { date: '20260910', score: 69.6 },
    { date: '20260911', score: 71.7 },
  ],
  items: [
    {
      block_code: '881101.SH', block_name: '元件', block_type: 'industry', score: 78.2, delta: 4.1,
      confidence: 86, core: true, s1: 80, s2: 75, s3: 82, s4: 70, s5: 60, limit_up_cnt: 9, max_boards: 3,
      core_stocks: [{ symbol: '600001.SH', name: '甲股', boards: 3, pct: 10.0, score: 88.4, prob: 0.62 }],
      cells: [
        { date: '20260831', score: 58.0, limit_up_cnt: 3 },
        { date: '20260901', score: 64.0, limit_up_cnt: 5 },
        { date: '20260910', score: 74.1, limit_up_cnt: 7 },
        { date: '20260911', score: 78.2, limit_up_cnt: 9 },
      ],
    },
    {
      block_code: '880301.SH', block_name: '某概念', block_type: 'concept', score: 61.0, delta: -2.0,
      confidence: 60, core: false, s1: 60, s2: 62, s3: null, s4: 50, s5: 55, limit_up_cnt: 3, max_boards: 2,
      core_stocks: [], cells: [{ date: '20260911', score: 61.0, limit_up_cnt: 3 }],
    },
  ],
}

describe('ThemeMood 页面', () => {
  afterEach(() => cleanup())
  beforeEach(() => { mocks.fetchAPI.mockReset() })

  it.each([
    ['2026-09-01', '截至 2026-09-01 · 历史数据，非今日', true],
    ['20260911', '截至 2026-09-11 · 与题材同日，非实时', true],
    ['20260914', '截至 2026-09-14 · 晚于题材基准日', true],
    ['20260230', '日期未核验', false],
    [undefined, '日期未核验', false],
  ] as const)('宽度单独标日 %s', async (date, note, visible) => {
    mocks.fetchAPI.mockImplementation(async (url: string) => url.includes('breadth-history')
      ? { ok: true, items: [], latest: { date, temperature: 71, up: 2923 } } : RESP)
    render(<ThemeMoodPage />)
    await screen.findAllByText('元件')
    const text = screen.getByTestId('breadth-status').textContent!
    expect(text).toContain(note)
    expect(text.includes('71')).toBe(visible)
    expect(text.includes('2923')).toBe(visible)
  })

  it('宽度失败只重试宽度，并区分无记录', async () => {
    let n = 0
    mocks.fetchAPI.mockImplementation(async (url: string) => {
      if (!url.includes('breadth-history')) return RESP
      if (++n === 1) throw new Error('503')
      return { ok: false, reason: 'no_data', items: [] }
    })
    render(<ThemeMoodPage />)
    await screen.findAllByText('元件')
    expect(screen.getByTestId('breadth-status').textContent).toContain('读取失败')
    fireEvent.click(screen.getByRole('button', { name: '重试宽度' }))
    expect(await screen.findByText(/暂无宽度记录/)).toBeTruthy()
    expect(n).toBe(2)
    expect(mocks.fetchAPI.mock.calls.some(([u]) => u.includes('scan/run'))).toBe(false)
  })

  it('渲染榜单与核心标记', async () => {
    mocks.fetchAPI.mockResolvedValue(RESP)
    render(<ThemeMoodPage />)
    expect((await screen.findAllByText('元件')).length).toBeGreaterThan(0)
    expect(screen.getAllByText('78.2').length).toBeGreaterThan(0)
    expect(screen.getByText('核心')).toBeTruthy()
  })

  it('按 window=20 请求', async () => {
    mocks.fetchAPI.mockResolvedValue(RESP)
    render(<ThemeMoodPage />)
    await screen.findAllByText('元件')
    // 页面同时拉了市场级情绪周期(segments/stats), 只断言榜单那次请求
    const boardCall = mocks.fetchAPI.mock.calls.map((c) => String(c[0])).find((u) => u.includes('/theme-mood/board'))
    expect(boardCall).toContain('window=20')
  })

  it('时间轴: 渲染月份带与日号, 缺该交易日的题材显示空位', async () => {
    mocks.fetchAPI.mockResolvedValue(RESP)
    render(<ThemeMoodPage />)
    await screen.findAllByText('元件')
    expect(screen.getByText('8月')).toBeTruthy()
    expect(screen.getByText('9月')).toBeTruthy()
    expect(screen.getByText('8/31')).toBeTruthy()
    // 轴 = 最新在左(2026-09-26): 最左列(最新)按跨月/首列显示 M/D, 所以是 9/11 而不是 9/1
    expect(screen.getByText('9/11')).toBeTruthy()
    expect(screen.getByText('1')).toBeTruthy()
    // 某概念只有 20260911 一天 → 其余三列渲染 '--' 占位
    expect(screen.getAllByText('--').length).toBeGreaterThanOrEqual(3)
  })

  it('走势曲线: 顶部渲染前20均值曲线并标最新值', async () => {
    mocks.fetchAPI.mockResolvedValue(RESP)
    const { container } = render(<ThemeMoodPage />)
    await screen.findAllByText('元件')
    expect(screen.getByText('情绪走势')).toBeTruthy()
    expect(screen.getByText('71.7')).toBeTruthy()
    // 只数图表 svg(role=img), 排除 lucide 图标里的 polyline/path
    const charts = () => container.querySelectorAll('svg[role="img"]')
    expect(charts()).toHaveLength(1)
    expect(charts()[0].querySelectorAll('polyline')).toHaveLength(1)
    // 轴翻转(最新在左)后 4 个点为镜像序
    expect(charts()[0].querySelector('polyline')?.getAttribute('points')).toBe('19,35 59,40 99,6 139,35.5')
    expect(charts()[0].querySelectorAll('path')).toHaveLength(1)
  })

  it('走势曲线: 点选题材后明细里画出该题材曲线', async () => {
    mocks.fetchAPI.mockResolvedValue(RESP)
    const { container } = render(<ThemeMoodPage />)
    const names = await screen.findAllByText('元件')
    fireEvent.click(names[0].closest('button') as HTMLButtonElement)
    expect(screen.getByText('情绪走势(近 4 个交易日)')).toBeTruthy()
    // 该题材自身曲线(58/64/74.1/78.2 → 最高78.2 最低58.0), 与顶部曲线各占一条折线
    expect(screen.getByText('最高 78.2 · 最低 58.0 · 最新', { exact: false })).toBeTruthy()
    const polys = container.querySelectorAll('svg[role="img"] polyline')
    expect(polys).toHaveLength(2)
    expect(polys[1].getAttribute('points')).toBe('19,6 59,17.4 99,45.4 139,62')
  })

  // 2026-09-14 走查缺陷: 轮动行紧贴日期表头 + 只有 10px 小字 ⇒ 读起来像表头的一部分;
  // 矩阵横向滚动条在暗色主题下是浏览器默认浅色。两者都在此钉住。
  it('轮动行与日期表头分开: 独立容器 + 分隔线/上间距 + 自身口径说明', async () => {
    mocks.fetchAPI.mockResolvedValue(RESP)
    render(<ThemeMoodPage />)
    await screen.findAllByText('元件')

    const row = screen.getByTestId('thememood-rotation-row')
    expect(row.className).toContain('border-t')
    expect(row.className).toContain('mt-2')
    expect(row.className).toContain('pt-1.5')
    expect(row.textContent).toContain('轮动')
    // 标签自身带口径说明(轮动 = 新进/退出数), 不再是"不知道该行是什么"
    expect(row.querySelector('[title*="新进"]')).toBeTruthy()
  })

  it('题材矩阵横向滚动条走主题 token(.scrollbar), 不用浏览器默认浅色', async () => {
    mocks.fetchAPI.mockResolvedValue(RESP)
    const { container } = render(<ThemeMoodPage />)
    await screen.findAllByText('元件')

    const row = screen.getByTestId('thememood-rotation-row')
    // 轮动行与日期表头同在矩阵滚动容器内 → 顺着往上找不到 scrollbar 类就是回归
    const scroller = row.parentElement
    expect(scroller?.className).toContain('scrollbar')
    expect(scroller?.className).toContain('overflow-x-auto')
    // 全页所有横向滚动容器都不该裸着(默认浅色滚动条)
    container.querySelectorAll('.overflow-x-auto').forEach((el) => {
      expect(el.className).toContain('scrollbar')
    })
  })

  it('时间轴加载后默认滚到最新一端(最新在左 => 滚到 0)', async () => {
    const proto = HTMLElement.prototype
    const origW = Object.getOwnPropertyDescriptor(proto, 'scrollWidth')
    const origL = Object.getOwnPropertyDescriptor(proto, 'scrollLeft')
    const writes: number[] = []
    Object.defineProperty(proto, 'scrollWidth', { configurable: true, get: () => 800 })
    Object.defineProperty(proto, 'scrollLeft', {
      configurable: true,
      get: () => writes[writes.length - 1] ?? 0,
      set: (v: number) => {
        writes.push(v)
      },
    })
    try {
      mocks.fetchAPI.mockResolvedValue(RESP)
      render(<ThemeMoodPage />)
      await screen.findAllByText('元件')
      // 2026-09-26: 轴改为最新在左, 故滚到 0(原为 scrollWidth=800)
      expect(writes.length).toBeGreaterThan(0)   // 真的滚过
      expect(Array.from(new Set(writes))).toEqual([0])
    } finally {
      if (origW) Object.defineProperty(proto, 'scrollWidth', origW)
      if (origL) Object.defineProperty(proto, 'scrollLeft', origL)
    }
  })
})

const LADDER = {
  dates: ['20260911'],
  ladder: [
    {
      date: '20260911',
      rows: [
        { boards: 1, codes: ['D'], names: ['DD'], tag: '首板', stocks: [{ symbol: 'D', name: 'DD', candle: null }] },
      ],
      blown: [], broken: [],
    },
  ],
  mode: 'finalized', stale: false, degraded: null, live_day: null,
}

describe('ThemeMood 布局(v0.5.85)', () => {
  afterEach(() => { cleanup(); localStorage.clear() })
  beforeEach(() => mocks.fetchAPI.mockReset())

  const mountBoth = async () => {
    mocks.fetchAPI.mockImplementation((url: string) =>
      String(url).includes('/theme-mood/ladder') ? Promise.resolve(LADDER) : Promise.resolve(RESP))
    render(<ThemeMoodPage />)
    await screen.findAllByText('元件')
  }

  it('梯队在题材表之前(打开即见)', async () => {
    await mountBoth()
    const ladder = screen.getByText('连板梯队')
    const board = screen.getByText('题材')
    // ladder 在 board 之前 => board 相对 ladder 是 FOLLOWING
    expect(ladder.compareDocumentPosition(board) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('题材表可折叠且记忆到 localStorage', async () => {
    await mountBoth()
    const collapse = screen.getByRole('button', { name: '折叠题材表' })
    fireEvent.click(collapse)
    expect(localStorage.getItem('tm-board-collapsed')).toBe('1')
    expect(screen.getByRole('button', { name: '展开题材表' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '展开题材表' }))
    expect(localStorage.getItem('tm-board-collapsed')).toBe('0')
  })
})

describe('ThemeMood 盘中实时(v0.5.87)', () => {
  afterEach(() => { cleanup(); localStorage.clear() })
  beforeEach(() => mocks.fetchAPI.mockReset())

  it('live 模式显示盘中角标与收盘撮合提示', async () => {
    const liveLadder = {
      dates: ['20260911'],
      ladder: [],
      mode: 'live',
      live_day: { date: '20260912', rows: [], blown: [], broken: [], provisional: true },
      stale: false,
      degraded: null,
      note_closing: '收盘撮合中, 稍后定型',
    }
    mocks.fetchAPI.mockImplementation((url: string) =>
      String(url).includes('/theme-mood/ladder') ? Promise.resolve(liveLadder) : Promise.resolve(RESP))
    render(<ThemeMoodPage />)
    expect(await screen.findByText('盘中实时(60s)')).toBeTruthy()
    expect(screen.getByText('收盘撮合中, 稍后定型')).toBeTruthy()
    expect(screen.getByText('盘中')).toBeTruthy()  // live_day provisional 角标
  })
})
