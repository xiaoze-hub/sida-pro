// @vitest-environment jsdom
/**
 * P4a 终端遥测口径（2026-12-13）。
 *
 * 钉三件事：
 *  1. 页面 → 功能标识只做粗分类，**不能**把证券代码带进遥测（隐私边界）；
 *  2. 首访渠道是**第一触点**，后续渠道不覆盖（与后端 growth_visit.channel 同义）；
 *  3. anon_id 稳定且格式合法（刷新/换路由不换人，否则漏斗人数会虚高）。
 */
import { beforeEach, describe, expect, it } from 'vitest'
import { getAnonId, featureOfPath, resolveChannel } from '../telemetry'

function setUrl(path: string) {
  window.history.replaceState({}, '', path)
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  setUrl('/')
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
