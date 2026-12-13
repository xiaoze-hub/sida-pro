/**
 * 能力分层管理（P4b, 2026-12-13）—— owner 面板用的 API 客户端。
 *
 * 后端契约（`src/web/api/capabilities.py`）：
 *  · `GET /capabilities`            我的能力（登录）
 *  · `GET /admin/capabilities`      全量矩阵 + 差异报告 + 当前覆盖（owner）
 *  · `PUT /admin/capabilities`      写运行时覆盖（owner；非法能力码/档位 400）
 *
 * 口径：**只有 review / tracking 类可覆盖**；商业权限点（机会/三指标/暗盘/L2/竞价池）
 * 在目录里 `overridable=false`，面板不画开关，后端也会拒绝。
 */
import { fetchAPI } from './client'

export interface CapabilityMatrixRow {
  code: string
  name: string
  group: string
  kind: string
  tier: string
  access: string
  free_allowance: string | null
  overridable: boolean
  override: string | null
  note: string
  effective: Record<string, { allowed: boolean; source: string; legacy_compat: boolean }>
}

export interface CapabilityGap {
  code: string
  name: string
  kind: string
  detail: string
}

export interface CapabilityAdminResp {
  capabilities: CapabilityMatrixRow[]
  gaps: CapabilityGap[]
  config: { tier_overrides: Record<string, string> }
  groups: string[]
  note: string
}

export function fetchCapabilityAdmin() {
  return fetchAPI<CapabilityAdminResp>('/admin/capabilities')
}

export function saveCapabilityOverrides(overrides: Record<string, string>) {
  return fetchAPI<CapabilityAdminResp & { ok: boolean }>('/admin/capabilities', {
    method: 'PUT',
    body: JSON.stringify({ overrides }),
  })
}
