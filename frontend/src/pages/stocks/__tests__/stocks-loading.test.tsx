// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import StocksPage from '../../Stocks'

const api = vi.hoisted(() => ({ read: vi.fn() }))
vi.mock('@sida/api', async importOriginal => ({
  ...await importOriginal<typeof import('@sida/api')>(),
  fetchAPI: api.read,
}))
vi.mock('@/realtime/useQuoteStream', () => ({ useQuoteStream: vi.fn() }))
vi.mock('@/hooks/useBatchCloses', () => ({ useBatchCloses: () => ({ closes: {}, sources: {} }) }))
vi.mock('@sida/base-ui/components/ui/toast', () => ({ useToast: () => ({ toast: vi.fn() }) }))

const summary = '/portfolio/summary?include_quotes=false'
const empty = { accounts: [], total: {} }
function openPage(read: (path: string) => unknown) {
  api.read.mockImplementation(async (path: string) => read(path))
  render(<MemoryRouter><StocksPage /></MemoryRouter>)
}
const count = (name: string) => screen.getByRole('button', { name: new RegExp(`^${name} `) }).textContent
beforeEach(() => { localStorage.clear(); api.read.mockReset() })
afterEach(cleanup)

it('持仓慢响应不是零仓；账户和关注已确认为空时各显示零', async () => {
  let resolve!: (value: unknown) => void
  const pending = new Promise(done => { resolve = done })
  openPage(path => path === summary ? pending : [])
  await screen.findByRole('button', { name: /^关注 0/ })
  expect(count('持仓')).toContain('--')
  expect(screen.getByText(/账户 0/)).toBeTruthy()
  expect(screen.queryByText('还没有账户')).toBeNull()
  await act(async () => resolve(empty))
  expect(count('持仓')).toContain('0')
  expect(screen.getByText('还没有账户')).toBeTruthy()
})

it('持仓和关注失败不显示假零、筛选数或空态；分别重试不清除另一项错误', async () => {
  let failed = true
  openPage(path => {
    if (failed && (path === summary || path === '/stocks')) throw new Error('503')
    return path === summary ? empty : []
  })
  await screen.findByRole('alert')
  expect(count('持仓')).toContain('--')
  expect(count('关注')).toContain('--')
  fireEvent.click(screen.getByRole('button', { name: /^关注 / }))
  expect(screen.queryByText('还没有添加关注股票')).toBeNull()
  expect(screen.queryByText(/全部.*\(0\)/)).toBeNull()
  failed = false
  fireEvent.click(screen.getAllByRole('button', { name: '重试' })[0])
  await waitFor(() => expect(screen.getAllByRole('button', { name: '重试' })).toHaveLength(1))
  expect([count('持仓'), count('关注')].filter(text => text?.includes('--'))).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: '重试' }))
  await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
  expect(count('持仓')).toContain('0')
  expect(count('关注')).toContain('0')
  expect(screen.getByText('还没有添加关注股票')).toBeTruthy()
})

it('账户限流不能被持仓成功清空，也不诱导创建账户', async () => {
  openPage(path => {
    if (path === '/accounts') throw new Error('HTTP 429')
    return path === summary ? empty : []
  })
  await screen.findByRole('button', { name: /^持仓 0/ })
  expect(screen.getByRole('alert').textContent).toContain('账户')
  expect(screen.getByText(/账户 --/)).toBeTruthy()
  expect(screen.queryByText('还没有账户')).toBeNull()
  expect(count('关注')).toContain('0')
})
