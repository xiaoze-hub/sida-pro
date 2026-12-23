// @vitest-environment jsdom
/**
 * 通知页三态：加载中/成功空/读取失败必须分开。
 * 失败或加载中时摘要计数一律 `--`，不能显示 0 条或「暂无通知」。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { I18nProvider } from '@/hooks/useI18n'

const fetchAPIMock = vi.fn()
vi.mock('@sida/api', () => ({
  fetchAPI: (...args: unknown[]) => fetchAPIMock(...args),
}))
vi.mock('@/components/SafeMarkdown', () => ({ default: ({ content }: { content: string }) => <div>{content}</div> }))

import NotificationsPage from '@/pages/Notifications'

function renderPage() {
  return render(
    <I18nProvider initialLocale="zh-CN">
      <MemoryRouter>
        <NotificationsPage />
      </MemoryRouter>
    </I18nProvider>,
  )
}

const item = {
  id: 1,
  category: 'system',
  level: 'info',
  title: '测试通知',
  body: '正文',
  link: '',
  source: '系统',
  trace_id: '',
  push_status: 'failed',
  push_error: '推送失败',
  push_channels: [],
  read: false,
  created_at: '2026-12-22 10:00:00',
}

beforeEach(() => {
  fetchAPIMock.mockReset()
})

afterEach(() => {
  cleanup()
})

describe('Notification page states', () => {
  it('加载中：骨架与计数 --，不显示 0 或空态', () => {
    fetchAPIMock.mockImplementation(() => new Promise(() => {}))
    renderPage()
    expect(screen.getByTestId('notifications-loading')).toBeTruthy()
    expect(screen.getByTestId('notifications-list-count').textContent).toBe('--')
    expect(screen.getByTitle('全部').textContent).toContain('--')
    expect(screen.getByTitle('未读').textContent).toContain('--')
    expect(screen.getByTitle('推送失败').textContent).toContain('--')
    expect(screen.queryByText('暂无通知')).toBeNull()
  })

  it('读取失败：错误 + 重试，摘要显示 --，不显示暂无通知或零条', async () => {
    fetchAPIMock.mockRejectedValue(new Error('502 Bad Gateway'))
    renderPage()
    await waitFor(() => {
      expect(screen.getByTestId('notifications-list-count').textContent).toBe('--')
    })
    expect(screen.getByTitle('全部').textContent).toContain('--')
    expect(screen.queryByText('暂无通知')).toBeNull()
    expect(screen.queryByText('0 条')).toBeNull()
    expect(screen.getAllByText('502 Bad Gateway').length).toBeGreaterThan(0)
    const retries = screen.getAllByRole('button', { name: /重试/ })
    expect(retries.length).toBeGreaterThan(0)

    fetchAPIMock.mockResolvedValue({ items: [], unread: 0, configured_channels: [] })
    fireEvent.click(retries[retries.length - 1])
    expect(await screen.findByText('暂无通知')).toBeTruthy()
    expect(screen.getByTestId('notifications-list-count').textContent).toBe('0 条')
  })

  it('成功空：真空态并显示 0 条', async () => {
    fetchAPIMock.mockResolvedValue({ items: [], unread: 0, configured_channels: [] })
    renderPage()
    expect(await screen.findByText('暂无通知')).toBeTruthy()
    expect(screen.getByTestId('notifications-list-count').textContent).toBe('0 条')
    expect(screen.getByTitle('全部').textContent).toContain('0')
  })

  it('成功有数据：摘要为真实计数', async () => {
    fetchAPIMock.mockImplementation((url: string) => {
      if (url === '/notifications?limit=200') {
        return Promise.resolve({ items: [item], unread: 1, configured_channels: [] })
      }
      return Promise.resolve({ ...item, task: null })
    })
    renderPage()
    await waitFor(() => {
      expect(screen.getByTestId('notifications-list-count').textContent).toBe('1 条')
    })
    expect(screen.getByTitle('全部').textContent).toContain('1')
    expect(screen.getByTitle('未读').textContent).toContain('1')
    expect(screen.getByTitle('推送失败').textContent).toContain('1')
  })
})
