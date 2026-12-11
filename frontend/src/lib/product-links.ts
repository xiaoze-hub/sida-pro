/** 社区版为 AGPL-3.0；当前 Pro 实例遵循自己的许可与账户权限。 */
export const PROJECT_REPOSITORY = 'https://github.com/xiaoze-hub/sida-pro'
export const COMMUNITY_REPOSITORY = 'https://github.com/xiaoze-hub/Stock-Intelligent-Data-Analytics'
export const COMMUNITY_DEPLOYMENT = `${COMMUNITY_REPOSITORY}#quick-start`
export const COMMUNITY_LICENSE = `${COMMUNITY_REPOSITORY}/blob/main/LICENSE`

/**
 * 开通 Pro / 商务对接微信（2026-12-11）。
 *
 * 渠道规则：支付宝 SkillPay / WorkBuddy 只卖兑换码，商品页不许内嵌联系方式，
 * 所以联系方式只放在**官网/站内**（页脚 + 账户方案页）。站内兑换页读后端
 * `tiers.pro_contact.wechat`（可由 env `PRO_CONTACT_WECHAT` 覆盖），这里给公开页脚兜底。
 */
export const PRO_CONTACT_WECHAT = 'Aisino19645927'
