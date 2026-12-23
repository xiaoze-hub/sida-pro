/**
 * 资金面文案(zh-CN / en-US): 资金净额只陈述净流向, 不推断吸筹/派发。
 * 口径红线: 主力意图判定需另列依据/反例/置信度, 资金榜图例不得暗示交易意图。
 */
import { describe, expect, it } from 'vitest'
import zhCN from '@/locales/zh-CN'
import enUS from '@/locales/en-US'

describe('资金面图例只说明净流向，不推断吸筹派发', () => {
  it('暗盘资金榜 / 战报图例无 吸筹/派发', () => {
    for (const legend of [zhCN.darkFundTop.footerLegend, zhCN.warReport.footerLegend]) {
      expect(legend).not.toMatch(/吸筹|派发/)
      expect(legend).toContain('净流入')
      expect(legend).toContain('净流出')
    }
  })

  it('战报方向与榜单标题只陈述净流入/净流出', () => {
    for (const key of ['topInflow', 'topOutflow', 'directionInflow', 'directionOutflow'] as const) {
      expect(zhCN.warReport[key]).not.toMatch(/吸筹|派发/)
    }
    expect(zhCN.warReport.directionInflow).toContain('净流入')
    expect(zhCN.warReport.directionOutflow).toContain('净流出')
    expect(enUS.warReport.topInflow).not.toMatch(/accumul|distribut/i)
    expect(enUS.warReport.directionInflow).not.toMatch(/accumul|distribut/i)
    expect(enUS.warReport.directionOutflow).not.toMatch(/accumul|distribut/i)
  })
})
