/**
 * 档位对比 API 客户端(P2-4, 2026-09-18)。
 *
 * 后端契约:
 *  · `GET  /tiers`(完整路径 `/api/tiers`) —— **公开**(无需登录); 内容由后端从权限定义现读现拼,
 *                                前端**不许**硬编码权限清单(会漂移)。
 *  · `POST /pro/apply`(完整路径 `/api/pro/apply`) —— 提交 Pro 申请(需登录; 同一用户仅一条 pending)。
 *  · `GET  /pro/apply/status`(完整路径) —— 查自己的申请状态。
 *
 * ⚠️ **路径不带 `/api` 前缀**: `fetchAPI` 的 baseURL 已经是 `…/api`, 再写 `/api/xxx` 会变成
 * `/api/api/xxx` → 404(**生产实测踩过**: 页面因此一直显示"档位信息暂时取不到")。
 *
 * 诚实口径: 内测期不收费 → 响应里**没有**价格字段(`billing_enabled: false`),
 * 页面因此不能也不该显示任何金额。
 */
import { fetchAPI } from './client'

export interface TierGroup {
  group: string
  items: string[]
}

export interface TierRow {
  key: string
  label: string
  groups: TierGroup[]
  /** 该档位权限点总数(后端给, 前端不自己数) */
  count: number
}

export interface TierLimits {
  watchlist_max: number
  alert_max: number
  trial_daily_limit: number
}

/** 购买/开通 Pro 的对接方式（2026-12-11：渠道只卖兑换码，联系方式只放官网/站内） */
export interface ProContact {
  wechat: string
  purchase_note: string
}

/** 能力分层（P4b）：一个可对外声明的产品能力。 */
export interface CapabilityRow {
  code: string
  name: string
  /** 查询 / 持续跟踪 / 个人复盘 / 决策与资金 / API 接口 */
  group: string
  kind: string
  /** 目标档位：free | pro */
  tier: string
  /** 免费账号额度说明（null = 免费层无此能力） */
  free_allowance: string | null
  /** 声明 Pro 但当前对免费账号仍开放（兼容存量，页面如实标注） */
  legacy_compat: boolean
}

/** 当前账号逐项能力（GET /capabilities，需登录）。 */
export interface MyCapability {
  code: string
  name: string
  group: string
  tier: string
  /** null = 该能力按 API Key 档位判定，与登录身份无关（不谎报未开通） */
  allowed: boolean | null
  /** role / trial / legacy_compat / legacy_quota / override_* / api_key_tier / denied */
  source: string
  trial_remaining: number | null
  legacy_compat: boolean
  note: string
}

export interface CapabilitiesMe {
  role: string
  groups: string[]
  capabilities: MyCapability[]
}

export interface TiersResp {
  tiers: TierRow[]
  capabilities?: CapabilityRow[]
  capability_groups?: string[]
  capabilities_note?: string
  pro_contact?: ProContact
  /** 免费档运行时可调上限的**实时值**; 读不到时为 null(页面如实说明, 不编数字) */
  member_limits: TierLimits | null
  /** 内测期恒为 false —— 有价格字段才是 True, 页面据此决定是否显示价格区 */
  billing_enabled: boolean
  note: string
  apply_endpoint: string
  limits_note: string
  demo_note: string
}

export interface ProApplication {
  id: number
  username: string
  reason: string
  /** pending / approved / rejected(后端原样给) */
  status: string
  created_at: string | null
  reviewed_at: string | null
  review_note: string
}

/** 与后端 `GET /api/pro/apply/status` 一致: 返回**最近一条**申请(可能为 null)。 */
export interface ProApplyStatus {
  role: string
  application: ProApplication | null
  has_application: boolean
}

export function fetchTiers() {
  return fetchAPI<TiersResp>('/tiers')
}

/** 我的能力（需登录）：每项能不能用、为什么，与后端同一套判定。 */
export function fetchCapabilities() {
  return fetchAPI<CapabilitiesMe>('/capabilities')
}

export function applyPro(reason = '', contact = '') {
  return fetchAPI<{ id?: number; status?: string }>('/pro/apply', {
    method: 'POST',
    body: JSON.stringify({ reason, contact }),
  })
}

export function fetchProApplyStatus() {
  return fetchAPI<ProApplyStatus>('/pro/apply/status')
}

/** 兑换渠道买的 Pro 兑换码（需登录；后端 `POST /api/pro/redeem`）。 */
export function redeemProCode(code: string) {
  return fetchAPI<{ ok: boolean; days: number; expires_at: string | null; keys_upgraded: number }>(
    '/pro/redeem',
    { method: 'POST', body: JSON.stringify({ code }) },
  )
}

/** 兑换码条目（owner 后台）。 */
export interface RedeemCodeItem {
  id: number
  code: string
  channel: string
  days: number
  /** unused / used / void */
  status: string
  note: string
  created_by: string
  created_at: string | null
  redeemed_username: string
  redeemed_at: string | null
}

export interface RedeemCodeListResp {
  ok: boolean
  items: RedeemCodeItem[]
  summary: { unused: number; used: number; void: number }
}

/** owner：按状态拉兑换码（status 为空=全部）。 */
export function fetchRedeemCodes(status = '', limit = 200) {
  const qs = new URLSearchParams()
  if (status) qs.set('status', status)
  qs.set('limit', String(limit))
  return fetchAPI<RedeemCodeListResp>(`/pro/admin/redeem-codes?${qs.toString()}`)
}

/** owner：批量生成兑换码（明文只在这里返回一次）。 */
export function createRedeemCodes(payload: { count: number; days: number; channel?: string; note?: string }) {
  return fetchAPI<{ ok: boolean; count: number; days: number; channel: string; codes: string[] }>(
    '/pro/admin/redeem-codes',
    { method: 'POST', body: JSON.stringify(payload) },
  )
}

/** owner：作废未使用的兑换码。 */
export function voidRedeemCode(id: number) {
  return fetchAPI<{ ok: boolean; id: number; code?: string; status: string }>(
    `/pro/admin/redeem-codes/${id}/void`,
    { method: 'POST' },
  )
}

/** owner：按用户名人工开通 Pro（售后兜底）。 */
export function grantPro(username: string, days: number, note = '') {
  return fetchAPI<{ ok: boolean; username: string; days: number; expires_at: string | null; keys_upgraded: number }>(
    '/pro/admin/grant',
    { method: 'POST', body: JSON.stringify({ username, days, note }) },
  )
}
