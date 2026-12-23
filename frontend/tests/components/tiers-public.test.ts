/**
 * P2-4 钉子(前端): 档位页是**公开面** —— 未登录可看、不显示价格、字阶只用公开档位那几档。
 *
 * 由来: 档位对比原来是**没有的**; Profile 的 Pro 升级卡片里则**硬编码**了一串能力清单,
 * 权限一改就变假话。这轮把它换成"后端现读现拼 + 页面只排版"。
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const root = resolve(__dirname, '../..')
const app = readFileSync(resolve(root, 'src/App.tsx'), 'utf-8')
const page = readFileSync(resolve(root, 'src/pages/Tiers.tsx'), 'utf-8')
const profile = readFileSync(resolve(root, 'src/pages/Profile.tsx'), 'utf-8')

/** 去掉注释, 只留会渲染的代码。 */
function stripComments(src: string): string {
  return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')
}

/** 公开面字阶白名单(与 Landing/Developers 一致, ui-rules R10 公开面 ≤7 档) */
const PUBLIC_SIZES = new Set(['12', '14', '16', '20', '28', '36'])

describe('档位页: 公开可访问', () => {
  it('未登录时独立渲染(与 /terms /developers 同款)', () => {
    expect(app).toMatch(/location\.pathname === '\/tiers' && !isAuthenticated\(\)/)
    expect(app).toContain("<Route path=\"/tiers\" element={<TiersPage />} />")
  })

  it('落地页有入口(转化 ≤2 步: 落地页 → 档位页 → 注册/申请)', () => {
    const landing = readFileSync(resolve(root, 'src/pages/Landing.tsx'), 'utf-8')
    expect(landing).toContain('to="/tiers"')
  })
})

describe('档位页: 不显示价格', () => {
  it('页面里没有任何金额图标/价格字段', () => {
    // 只看**会渲染出来的代码**: 注释里写"不写 ￥0"是说明, 不算违规(否则检查会逼着人不解释)
    const code = stripComments(page)
    for (const bad of ['￥', '¥', 'USD', 'usd', 'price', 'Price', '/月', '/年']) {
      expect(code).not.toContain(bad)
    }
  })

  it('价格区由后端 billing_enabled 决定(数据驱动而不是话术)', () => {
    expect(page).toContain('data.billing_enabled')
    expect(page).toContain('内测期不收费')
  })
})

describe('档位页: 数据来源单一', () => {
  it('清单来自 /api/tiers, 不在前端硬编码能力名', () => {
    expect(page).toContain('fetchTiers')
    // 只允许极少量的"话术"句子, 不允许出现权限点级别的硬编码清单
    for (const perm of ['数智决策', '暗盘资金', 'L2资金', '机会页']) {
      expect(page).not.toContain(perm)
    }
  })

  it('Profile 的 Pro 卡片不再硬编码能力清单, 改为指向档位页', () => {
    expect(profile).toContain('to="/tiers"')
    expect(profile).not.toContain('数智决策三指标、暗盘资金')
  })
})

describe('档位页: 公开面字阶', () => {
  it('只用公开档位的那几档', () => {
    const sizes = [...page.matchAll(/text-\[(\d+)px\]/g)].map((m) => m[1])
    const bad = sizes.filter((s) => !PUBLIC_SIZES.has(s))
    expect(bad).toEqual([])
  })

  it('文案不带 markdown 星号', () => {
    expect(page).not.toMatch(/>[^<]{0,80}\*\*/)
  })
})

import { readFileSync as readCss } from 'node:fs'
describe('手机输入、主要触控与助手引导', () => {
  const css = readCss(resolve(root, 'src/index.css'), 'utf-8').split('/* 2026-12-23 手机输入与主要触控')[1]
  it('限制到表单、主触控、搜索与筛选，不覆盖明暗主题或桌面字号；热力标签由画布绘制', () => {
    expect(css).toContain('@media (max-width: 767px)')
    expect(css).toContain(':where(input:not([type=checkbox], [type=radio], [type=range], [type=file], [type=hidden]), select, textarea)')
    expect(css).toContain('font-size: 16px !important')
    expect(css).toContain('[data-shell-main] form')
    expect(css).toContain('font-size: 16px !important')
    expect(css).toContain('min-height: 44px !important')
    expect(css).toContain('min-width: 44px !important')
    expect(css).toContain('height: 44px !important')
    for (const path of ['.login-card', '.analysis-section', "[data-shell-main] form"])
      expect(css).toContain(path)
    expect(css).toContain("[data-testid='heatmap-canvas']")
    expect(css).toContain("[data-testid='lhb-page']")
    expect(css).toContain("[aria-label='复盘任务']")
    expect(css).toContain("[data-testid='caliber-compare-shell'] button")
    expect(css).toContain("[data-testid='heatmap-anomalies'] button")
    expect(css).not.toMatch(/--(background|foreground|s[0-4])\s*:/)
    expect(css).not.toContain('color:')
  })
  it('登录不自动聚焦弹出键盘，主要操作保留触控尺寸', () => {
    const login = readCss(resolve(root, 'src/pages/Login.tsx'), 'utf-8')
    expect(login).not.toMatch(/\bautoFocus\b/)
    expect(login).toContain('min-h-11 flex-1')
    expect(login).toContain('className="w-full"')
    expect(login).toContain('请向管理员申请邀请码')
  })
})
