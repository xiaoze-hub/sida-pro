import { publicDetail } from './public-content'

/** 任务列表、配方目录与并行诊断使用同一套名称。未知配方保留可识别的原始编号。 */
const RECIPE_LABEL: Record<string, string> = {
  parallel: '并行诊断',
  auction_hunter: '竞价猎手',
  chip_analyst: '筹码分析',
  deep_diagnosis: '深度诊断',
  demon_diagnosis: '妖股诊断',
  devil_advocate: '反方质证',
  intraday_analyst: '盘中分析',
  intraday_watcher: '盘中盯盘',
  left_diagnosis: '左侧诊断',
  postmarket_reviewer: '盘后复盘',
  premarket_strategist: '盘前策略',
  risk_judge: '风险裁决',
  theme_leader: '题材龙头',
}

export function recipeLabel(id: string | null | undefined): string {
  const key = publicDetail(id).trim()
  if (!/^[a-z][\w.-]{0,60}$/i.test(key)) return '--'
  return Object.prototype.hasOwnProperty.call(RECIPE_LABEL, key) ? RECIPE_LABEL[key] : key
}
