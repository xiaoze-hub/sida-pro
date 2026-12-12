// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ChartDecision } from '../ChartDecision'

const request = vi.hoisted(() => vi.fn())
vi.mock('@sida/api', () => ({ fetchAPI: request }))
vi.mock('@/lib/copilot/annotationLedger', () => ({ currentAccountId: () => '1' }))
afterEach(() => { cleanup(); request.mockReset() })
const snapshot = { digest: 'a'.repeat(64), symbol: '002361', days: 120, instrument: 'stock', interval: '1d', market: 'CN' } as const
const view = { ...snapshot, proof: 'p', owner: '1', revision: 0, level: 12, date: '2026-12-11', deadline: '2026-12-14', prices: {close: 11}, choice: 'unknown' }

it('同图才画线，主动选择后读回；换图卸线', async () => {
  const remove = vi.fn()
  const draw = vi.fn(() => remove)
  request.mockResolvedValueOnce(view).mockResolvedValueOnce({ ...view, choice: 'adopt', revision: 1, registered: true })
  const page = render(<ChartDecision owner="1" snapshot={snapshot} draw={draw} />)
  fireEvent.click(await screen.findByRole('button', { name: '采纳' }))
  await waitFor(() => expect(draw).toHaveBeenCalledWith(12))
  expect(request.mock.calls[0][0]).toBe('/decisions/chart/evidence')
  expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ ...snapshot, proof: 'p', choice: 'adopt', revision: 0 })
  expect(await screen.findByText(/已登记/)).toBeTruthy()
  page.unmount()
  expect(remove).toHaveBeenCalled()
})

it.each([{ owner: '2' }, { digest: 'b'.repeat(64) }])('拒绝错配 %o', async mismatch => {
  request.mockResolvedValueOnce({ ...view, ...mismatch, choice: 'adopt', registered: true })
  const draw = vi.fn()
  render(<ChartDecision owner="1" snapshot={snapshot} draw={draw} />)
  expect(await screen.findByText(/快照不匹配/)).toBeTruthy()
  expect(draw).not.toHaveBeenCalledWith(expect.any(Number))
})


