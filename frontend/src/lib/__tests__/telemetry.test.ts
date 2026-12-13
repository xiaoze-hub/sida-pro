// @vitest-environment jsdom
/**
 * P4a 终端遥测口径（2026-12-13）。
 *
 * 钉四件事：
 *  1. 页面 → 功能标识只做粗分类，**不能**把证券代码带进遥测（隐私边界）；
 *  2. 首访渠道是**第一触点**，后续渠道不覆盖（与后端 growth_visit.channel 同义）；
 *  3. anon_id 稳定且格式合法（刷新/换路由不换人，否则漏斗人数会虚高）；
 *  4. 实验分组/绑定结果必须按后端**统一信封**（`{code, success, data}`）解析 ——
 *     读顶层字段恒为 undefined 时，对照组会照旧看到解释层（实验形同虚设）、
 *     绑定成功也会显示成失败（用户反复点）。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { bindDevice, getAnonId, getIntentVariant, featureOfPath, resolveChannel } from '../telemetry'

function setUrl(path: string) {
  window.history.replaceState({}, '', path)
}

function mockFetch(body: unknown, status = 200) {
  const fn = vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    text: async () => JSON.stringify(body),
  })
  vi.stubGlobal('fetch', fn)
  return fn
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  setUrl('/')
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('featureOfPath', () => {
  it('个股路径只给粗分类，不泄露代码', () => {
    expect(featureOfPath('/stocks/600000')).toBe('chart')
    expect(featureOfPath('/stocks/002361?tab=l2')).toBe('chart')
  })

  it('主要页面映射到受控标识', () => {
    expect(featureOfPath('/')).toBe('dashboard')
    expect(featureOfPath('/admin/commercial')).toBe('commercial_admin')
    expect(featureOfPath('/time-machine')).toBe('time_machine')
    expect(featureOfPath('/main-funds')).toBe('main_intent')
  })
})

describe('resolveChannel', () => {
  it('首访渠道是第一触点，后续不覆盖', () => {
    setUrl('/?ch=wechat')
    expect(resolveChannel()).toBe('wechat')
    setUrl('/?ch=search')
    expect(resolveChannel()).toBe('wechat')
  })

  it('无任何来源时标 direct（不是 unknown）', () => {
    setUrl('/')
    expect(resolveChannel()).toBe('direct')
  })
})

describe('getAnonId', () => {
  it('同一浏览器稳定且格式合法', () => {
    const a = getAnonId()
    const b = getAnonId()
    expect(a).toBe(b)
    expect(a).toMatch(/^[A-Za-z0-9_-]{8,64}$/)
  })
})

describe('getIntentVariant（信封解析）', () => {
  it('data.variant=control 必须识别为对照组', async () => {
    mockFetch({ code: 0, success: true, data: { experiment: 'main_intent_value_v1', variant: 'control', persisted: true } })
    await expect(getIntentVariant()).resolves.toBe('control')
  })

  it('data.variant=exposed 识别为实验组', async () => {
    mockFetch({ code: 0, success: true, data: { variant: 'exposed' } })
    await expect(getIntentVariant()).resolves.toBe('exposed')
  })

  it('无法判定时返回 null，不假装 exposed', async () => {
    mockFetch({ code: 0, success: true, data: { variant: 'weird' } })
    await expect(getIntentVariant()).resolves.toBeNull()
  })
})

describe('bindDevice（信封解析）', () => {
  it('data.ok=true 必须算绑定成功', async () => {
    mockFetch({ code: 0, success: true, data: { ok: true, bound: true } })
    await expect(bindDevice()).resolves.toEqual({ ok: true })
  })

  it('403 时把信封 message 原样带给用户', async () => {
    mockFetch({ code: 403, success: false, data: null, message: 'CSRF token 缺失, 请重新登录' }, 403)
    const out = await bindDevice()
    expect(out.ok).toBe(false)
    expect(out.message).toContain('CSRF')
  })

  it('设备已绑定他人时不得报成功', async () => {
    mockFetch({ code: 409, success: false, message: '该设备已绑定其他账号' }, 409)
    await expect(bindDevice()).resolves.toEqual({ ok: false, message: '该设备已绑定其他账号' })
  })

  it('超时不会让按钮永远转圈：返回可读原因', async () => {
    const abort = new Error('aborted')
    abort.name = 'AbortError'
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(abort))
    const out = await bindDevice()
    expect(out.ok).toBe(false)
    expect(out.message).toContain('超时')
  })
})
