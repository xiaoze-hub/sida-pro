/**
 * 终端漏斗遥测（P4a, 2026-12-13）。
 *
 * 三条硬边界：
 * 1. **只记行为，不记内容**：只发页面类别、功能标识、事件名、行情数据时滞；
 *    不发自选/持仓/对话/查询串里的证券代码。
 * 2. **匿名优先**：本地随机 anon_id（localStorage），不是用户身份；账号绑定只能由
 *    用户在「个人中心」主动点按钮触发（`bindDevice`），登录本身**不**自动绑定。
 * 3. **失败静默**：遥测永远不能影响业务请求/渲染；网络错误直接丢弃（不重试、不弹窗）。
 *
 * 渠道归因：首访渠道写入 localStorage 的第一触点，后续渠道不覆盖（与后端
 * `growth_visit.channel` 语义一致）；原串照发，归一化在后端做。
 */

const ANON_KEY = 'sida_anon_id'
const CHANNEL_KEY = 'sida_first_channel'
const VISIT_KEY = 'sida_visit_sent'
const ONCE_PREFIX = 'sida_telem_once:'
const QUEUE_LIMIT = 30

export type FunnelEvent =
  | 'exposure'
  | 'first_effective'
  | 'return_visit'
  | 'quota'
  | 'purchase_entry'

interface QueuedEvent {
  event: FunnelEvent
  feature: string
  props?: Record<string, string | number | boolean | null>
}

let queue: QueuedEvent[] = []
let flushTimer: number | undefined
let listenersBound = false

function uuid(): string {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID().replace(/-/g, '')
    }
  } catch {
    /* 降级到下面 */
  }
  const rand = () => Math.random().toString(36).slice(2, 10)
  return `${Date.now().toString(36)}${rand()}${rand()}`
}

export function getAnonId(): string {
  try {
    const existing = localStorage.getItem(ANON_KEY)
    if (existing && /^[A-Za-z0-9_-]{8,64}$/.test(existing)) return existing
    const created = uuid().slice(0, 32)
    localStorage.setItem(ANON_KEY, created)
    return created
  } catch {
    return uuid().slice(0, 32)
  }
}

/** 首访渠道：URL 参数 > 外链 referrer > 直接访问；只写第一触点。 */
export function resolveChannel(): string {
  try {
    const cached = localStorage.getItem(CHANNEL_KEY)
    if (cached) return cached
    const params = new URLSearchParams(window.location.search)
    const raw = (
      params.get('ch') ||
      params.get('channel') ||
      params.get('utm_source') ||
      params.get('ref') ||
      ''
    ).trim()
    let value = raw
    if (!value) {
      const ref = document.referrer || ''
      try {
        const host = ref ? new URL(ref).hostname.replace(/^www\./, '') : ''
        if (host && host !== window.location.hostname.replace(/^www\./, '')) value = host
      } catch {
        /* referrer 非法就当直接访问 */
      }
    }
    value = value ? value.slice(0, 32) : 'direct'
    localStorage.setItem(CHANNEL_KEY, value)
    return value
  } catch {
    return 'unknown'
  }
}

function authHeader(): Record<string, string> {
  try {
    const token = localStorage.getItem('token')
    return token ? { Authorization: `Bearer ${token}` } : {}
  } catch {
    return {}
  }
}

function post(path: string, body: unknown, keepalive = false): void {
  try {
    void fetch(path, {
      method: 'POST',
      credentials: 'include',
      keepalive,
      headers: { 'Content-Type': 'application/json', ...authHeader() },
      body: JSON.stringify(body),
    }).catch(() => undefined)
  } catch {
    /* 遥测失败不影响页面 */
  }
}

/** 每次会话上报一次访问（新开标签页算新会话，同一标签页路由切换不重复计访问）。 */
export function trackVisit(path?: string): void {
  try {
    if (sessionStorage.getItem(VISIT_KEY) === '1') return
    sessionStorage.setItem(VISIT_KEY, '1')
  } catch {
    /* 隐私模式下 sessionStorage 可能不可用，照发一次 */
  }
  post('/api/telemetry/visit', {
    anon_id: getAnonId(),
    channel: resolveChannel(),
    surface: 'terminal',
    path: (path || window.location.pathname || '/').slice(0, 255),
    utm_source: new URLSearchParams(window.location.search).get('utm_source') || '',
    utm_medium: new URLSearchParams(window.location.search).get('utm_medium') || '',
    utm_campaign: new URLSearchParams(window.location.search).get('utm_campaign') || '',
    ref_code: new URLSearchParams(window.location.search).get('ref') || '',
  })
}

function flush(keepalive = false): void {
  if (!queue.length) return
  const events = queue.slice(0, QUEUE_LIMIT)
  queue = queue.slice(QUEUE_LIMIT)
  post('/api/telemetry/events', { anon_id: getAnonId(), events }, keepalive)
}

function bindLifecycle(): void {
  if (listenersBound || typeof window === 'undefined') return
  listenersBound = true
  window.addEventListener('pagehide', () => flush(true))
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flush(true)
  })
}

/** 记录漏斗事件（同人同日同事件后端去重，重复调用不会刷量）。 */
export function trackEvent(
  event: FunnelEvent,
  feature: string,
  props?: Record<string, string | number | boolean | null>,
): void {
  try {
    bindLifecycle()
    queue.push({ event, feature: feature.slice(0, 48), props })
    if (queue.length >= QUEUE_LIMIT) {
      flush()
      return
    }
    if (flushTimer === undefined) {
      flushTimer = window.setTimeout(() => {
        flushTimer = undefined
        flush()
      }, 1200)
    }
  } catch {
    /* 静默 */
  }
}

/** 全设备只上报一次的「首次有效」——成功拿到真数据后才调用，不按点击计。 */
export function trackFirstEffective(
  feature: string,
  props?: Record<string, string | number | boolean | null>,
): void {
  try {
    const key = `${ONCE_PREFIX}${feature}`
    if (localStorage.getItem(key) === '1') return
    localStorage.setItem(key, '1')
    trackEvent('first_effective', feature, props)
  } catch {
    trackEvent('first_effective', feature, props)
  }
}

/** 页面路径 → 受控功能标识（只做粗分类，不含证券代码）。 */
export function featureOfPath(path: string): string {
  const p = (path || '/').split('?')[0]
  if (p.startsWith('/stocks/')) return 'chart'
  if (p.startsWith('/chat') || p.startsWith('/copilot')) return 'chat'
  if (p.startsWith('/portfolio')) return 'portfolio'
  if (p.startsWith('/time-machine')) return 'time_machine'
  if (p.startsWith('/dark-flow') || p.startsWith('/main-funds')) return 'main_intent'
  if (p.startsWith('/tiers')) return 'pricing'
  if (p.startsWith('/admin/commercial')) return 'commercial_admin'
  if (p.startsWith('/behavior-lab')) return 'behavior_lab'
  if (p.startsWith('/decisions')) return 'decision'
  if (p.startsWith('/reports')) return 'reports'
  if (p === '/' || p === '') return 'dashboard'
  const seg = p.replace(/^\//, '').split('/')[0]
  return (seg || 'dashboard').slice(0, 48)
}

export type IntentVariant = 'exposed' | 'control'

/** 取主力意图价值实验分组；失败返回 null（页面按 exposed 处理并标「分组未知」）。 */
export async function getIntentVariant(): Promise<IntentVariant | null> {
  try {
    const res = await fetch('/api/telemetry/experiment', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', ...authHeader() },
      body: JSON.stringify({ anon_id: getAnonId(), experiment: 'main_intent_value_v1' }),
    })
    if (!res.ok) return null
    // 响应是统一信封 { code, success, data: { variant } }：读顶层 variant 恒为 undefined，
    // 结果所有人都会被当成「分组未知」并按 exposed 渲染，对照组照样看到解释层 —— 实验形同虚设。
    const json = (await res.json()) as { data?: { variant?: string }; variant?: string }
    const variant = json?.data?.variant ?? json?.variant
    return variant === 'control' ? 'control' : variant === 'exposed' ? 'exposed' : null
  } catch {
    return null
  }
}

/** 用户主动绑定本设备渠道来源（个人中心按钮）。失败返回结构化原因，不抛。 */
export async function bindDevice(): Promise<{ ok: boolean; reason?: string; message?: string }> {
  // 手动点按钮的请求必须有上限：无超时时网络一慢，按钮就永远停在「绑定中…」，
  // 用户既看不到成功也看不到失败，只能刷新页面重来。
  const ctrl = typeof AbortController === 'function' ? new AbortController() : null
  const timer = ctrl ? setTimeout(() => ctrl.abort(), 12000) : undefined
  try {
    const res = await fetch('/api/telemetry/bind', {
      method: 'POST',
      credentials: 'include',
      signal: ctrl ? ctrl.signal : undefined,
      headers: { 'Content-Type': 'application/json', ...authHeader() },
      body: JSON.stringify({ anon_id: getAnonId() }),
    })
    const json = (await res.json().catch(() => ({}))) as {
      ok?: boolean
      data?: { ok?: boolean }
      message?: string
    }
    // 同 getIntentVariant：成功标志在信封的 data 里，读顶层 json.ok 会把成功当失败，
    // 用户点了按钮却看不到「已绑定」，会反复点。
    const ok = json?.data?.ok ?? json?.ok
    if (res.ok && ok) return { ok: true }
    return { ok: false, message: String(json?.message || '绑定失败') }
  } catch (err) {
    const aborted = err instanceof Error && err.name === 'AbortError'
    return { ok: false, message: aborted ? '绑定超时，请稍后再试' : '网络异常，稍后再试' }
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}
