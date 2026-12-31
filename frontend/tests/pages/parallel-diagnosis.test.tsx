// @vitest-environment jsdom
import { beforeEach, afterEach, describe, it, vi, expect } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import ParallelDiagnosis, { splitQuestions } from '@/pages/copilot/ParallelDiagnosis'

const api = vi.hoisted(() => ({
  getParallel: vi.fn(), submitParallel: vi.fn(), retryParallel: vi.fn(),
}))
vi.mock('@/lib/copilot/parallel', () => api)

const secret = 'HTTP 502 trace_id=private_id request_id=secret'
const partial = {
  run_id: 'p1', status: 'partial', revision: 3, retryable: true, error: secret,
  summary: {
    available: true, reason: secret, count: 2, ok: 1, failed: 1, tool_calls: 3,
    fact_pack_id: 'fp', as_of: '2026-12-31T10:30:00+08:00', all_same_as_of: false,
    missing: ['600111'], gaps: [secret],
    children: [
      { run_id: 'c1', recipe_id: 'chip_analyst', question: '筹码如何', status: 'ok', tool_calls: 3, elapsed_ms: 12000, as_of: '2026-12-31T10:30:00+08:00' },
      { run_id: 'c2', recipe_id: 'risk_judge', question: '风险大吗', status: 'failed', tool_calls: 0, elapsed_ms: 800, error: secret, conversation_id: 9 },
    ],
  },
}
const done = {
  ...partial, status: 'ok', revision: 4, retryable: false,
  summary: {
    ...partial.summary, ok: 2, failed: 0, missing: [], all_same_as_of: true,
    children: partial.summary.children.map(c => ({ ...c, status: 'ok', as_of: partial.summary.as_of })),
  },
}

function mount(path = '/copilot/parallel') {
  return render(<MemoryRouter initialEntries={[path]}><ParallelDiagnosis /></MemoryRouter>)
}
function start() {
  fireEvent.change(screen.getByLabelText(/子问题/), { target: { value: '筹码如何\n风险大吗' } })
  fireEvent.click(screen.getByRole('button', { name: '开始诊断' }))
}

beforeEach(() => {
  vi.resetAllMocks()
  api.submitParallel.mockResolvedValue({ run_id: 'p1', status: 'queued', count: 2 })
  api.getParallel.mockResolvedValue(partial)
})
afterEach(() => { cleanup(); vi.useRealTimers() })

describe('并行诊断', () => {
  it('每行一个问题，忽略空行，超过 4 个禁止提交', () => {
    expect(splitQuestions(' a \n\n b\n   ')).toEqual(['a', 'b'])
    mount()
    fireEvent.change(screen.getByLabelText(/子问题/), { target: { value: '1\n2\n3\n4\n5' } })
    expect(screen.getByText(/超出上限/)).toBeTruthy()
    expect((screen.getByRole('button', { name: '开始诊断' }) as HTMLButtonElement).disabled).toBe(true)
    expect(api.submitParallel).not.toHaveBeenCalled()
  })

  it('展示实际配方、部分完成、缺失标的和快照时点，错误明细不写进页面或 title', async () => {
    const { container } = mount()
    start()
    await screen.findByText('部分完成')
    expect(api.submitParallel).toHaveBeenCalledWith(['筹码如何', '风险大吗'], expect.stringMatching(/^[a-f\d-]{36}$/i))
    expect(screen.getByText('筹码分析')).toBeTruthy()
    expect(screen.getByText('风险裁决')).toBeTruthy()
    expect(screen.getByRole('link', { name: '查看回答' }).getAttribute('href')).toBe('/ai-copilot?conversation_id=9')
    expect(screen.getByText(/快照缺失.*600111/)).toBeTruthy()
    expect(screen.getByText(/共享快照已建立.*快照冻结于.*10:30:00.*尚未确认快照一致/)).toBeTruthy()
    expect(screen.getByText(/请新建诊断刷新行情/)).toBeTruthy()
    expect(screen.getAllByRole('link', { name: '查看证据' })[0].getAttribute('href')).toBe('/copilot/runs/c1')
    expect(container.innerHTML).not.toMatch(/HTTP 502|private_id|request_id|trace_id/)
  })

  it('提交回执丢失时保留输入，重试复用同一幂等键', async () => {
    api.submitParallel.mockRejectedValueOnce(new Error(secret))
    mount()
    start()
    await screen.findByText(/尚未确认是否提交成功/)
    expect((screen.getByLabelText(/子问题/) as HTMLTextAreaElement).value).toBe('筹码如何\n风险大吗')
    expect(document.body.innerHTML).not.toContain('private_id')
    fireEvent.click(screen.getByText('重试提交'))
    await screen.findByText('部分完成')
    expect(api.submitParallel.mock.calls[0]).toEqual(api.submitParallel.mock.calls[1])
  })

  it('进度读取中断只重查原任务。重新打开链接也不提交', async () => {
    api.getParallel.mockRejectedValueOnce(new Error(secret))
    mount()
    start()
    await screen.findByText(/进度读取中断/)
    expect(screen.queryByText('开始诊断')).toBeNull()
    fireEvent.click(screen.getByText('恢复查看'))
    await screen.findByText('部分完成')
    expect(api.getParallel).toHaveBeenLastCalledWith('p1', expect.any(AbortSignal))
    cleanup()
    mount('/copilot/parallel?run=p1')
    await screen.findByText('部分完成')
    expect(api.submitParallel).toHaveBeenCalledTimes(1)
    expect(api.retryParallel).not.toHaveBeenCalled()
  })

  it('只重试未完成项，按父任务当前版本防重，成功后停止轮询', async () => {
    mount('/copilot/parallel?run=p1')
    const retry = await screen.findByText('只重试未完成项')
    api.getParallel.mockResolvedValue(done)
    api.retryParallel.mockResolvedValue({ run_id: 'p1', status: 'running', count: 1 })
    fireEvent.click(retry)
    fireEvent.click(retry)
    await screen.findByText('完成 2')
    expect(api.retryParallel).toHaveBeenCalledTimes(1)
    expect(api.retryParallel).toHaveBeenCalledWith('p1', 3)
    expect(screen.queryByText('只重试未完成项')).toBeNull()
    expect(screen.queryByText('每 3 秒刷新')).toBeNull()
    expect(screen.getByText(/已共用同一快照/)).toBeTruthy()
    expect(api.submitParallel).not.toHaveBeenCalled()
  })

  it('重试回执丢失时保留已完成结果，先查询再决定，避免再次写入', async () => {
    api.retryParallel.mockRejectedValue(new Error(secret))
    mount('/copilot/parallel?run=p1')
    fireEvent.click(await screen.findByText('只重试未完成项'))
    await screen.findByText(/请先刷新任务状态/)
    expect(screen.getByText('筹码如何')).toBeTruthy()
    expect(screen.queryByText('只重试未完成项')).toBeNull()
    api.getParallel.mockResolvedValue(done)
    fireEvent.click(screen.getByText('恢复查看'))
    await screen.findByText('完成 2')
    expect(api.retryParallel).toHaveBeenCalledTimes(1)
  })

  it('运行中按时刷新，卸载时中止在途查询并清除下次轮询', async () => {
    vi.useFakeTimers()
    api.getParallel.mockResolvedValue({ ...partial, status: 'running' })
    const page = mount('/copilot/parallel?run=p1')
    await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
    expect(api.getParallel).toHaveBeenCalledTimes(2)
    expect(screen.queryByText('只重试未完成项')).toBeNull()
    page.unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(9000) })
    expect(api.getParallel).toHaveBeenCalledTimes(2)
    expect(api.getParallel.mock.calls[1][1].aborted).toBe(true)
  })

  it('无快照、无时点不自行补当前时间，退回新任务后允许再次提交', async () => {
    api.getParallel.mockResolvedValue({ ...partial, status: 'failed', summary: {
      ...partial.summary, fact_pack_id: null, as_of: null, children: [], missing: [],
    } })
    mount('/copilot/parallel?run=p1')
    await waitFor(() => expect(screen.getByText(/暂无共享快照.*冻结时间未确认/)).toBeTruthy())
    expect(screen.getByText('失败')).toBeTruthy()
    fireEvent.click(screen.getByText('新建诊断'))
    expect(screen.getByLabelText(/子问题/)).toBeTruthy()
  })
})
