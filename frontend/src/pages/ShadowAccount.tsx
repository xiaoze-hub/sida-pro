import PageHeader from '@/components/PageHeader'
import { useState, useEffect, useRef } from 'react'
import { Upload, FileText, Download, TrendingUp, Activity, Target, Shield, AlertTriangle, CheckCircle2, Loader2, RefreshCw, UserRound } from 'lucide-react'
import { fetchAPI } from '@sida/api'
import { Button } from '@sida/base-ui/components/ui/button'
import { formatDateTime } from '@/lib/utils'

/**
 * 市场枚举 → 中文（2026-10-24 L3-D）
 * 后端返回 CN/HK/US，直接 join 出来是 "china_a, HK"，中文页面里读着像没做完。
 */
const MARKET_CN: Record<string, string> = { CN: 'A股', HK: '港股', US: '美股', CHINA_A: 'A股' }
function marketCn(list?: string[] | null): string {
  const names = (list || []).map((m) => MARKET_CN[String(m).toUpperCase()] || m)
  return names.join('、') || '--'
}
import KlineChart from '@sida/biz-ui/components/KlineChart'

/** §6.2: /api/shadow/trades 的成交明细(落库版, 上限见后端 MAX_STORED_TRADES) */
interface ShadowTrade {
  datetime: string
  symbol: string
  name: string | null
  side: 'buy' | 'sell'
  quantity: number | null
  price: number | null
  amount: number | null
  market: string | null
}

interface ShadowTradesResp {
  saved: boolean
  symbols: string[]
  trades: ShadowTrade[]
  total: number
  capped: boolean
  note: string
}

/** 成交明细 → K 线买卖点标记(纯函数, 便于单测)。
 *  只映射方向与文案, **不做日期兜底** —— 非交易日的成交由图表端按"那天没有 K 线"丢弃。 */
export function tradesToMarkers(
  trades: ShadowTrade[],
): Array<{ date: string; side: 'buy' | 'sell'; text: string }> {
  return trades
    .filter((t) => !!t && typeof t.datetime === 'string' && t.datetime.length >= 10)
    .map((t) => {
      const isBuy = t.side === 'buy'
      const px = t.price == null ? '--' : String(t.price)
      const qty = t.quantity == null ? '--' : String(t.quantity)
      return {
        date: t.datetime.slice(0, 10),
        side: isBuy ? ('buy' as const) : ('sell' as const),
        text: `${isBuy ? '买' : '卖'}${px}×${qty}`,
      }
    })
}

interface ShadowResult {
  shadow_id: string
  profile: Record<string, any>
  behavior: Record<string, any> | null
  stats: Record<string, any> | null
  attribution: Record<string, any> | null
  report_html: string
  report_pdf: string | null
}

// 修复(S-5, 2026-08-23): 原 fmt 对字符串数字直接 String(v) 返回, 大数字展示不利.
// 改用 safeMoney 统一处理万/亿口径.
function fmt(v: any, suffix = ''): string {
  if (v === null || v === undefined || v === '') return '--'
  const n = typeof v === 'number' ? v : Number(v)
  if (!Number.isFinite(n)) return '--'
  if (Math.abs(n) >= 10000) return `${(n / 10000).toFixed(2)}万${suffix}`
  if (Math.abs(n) >= 100) return n.toFixed(2) + suffix
  return String(n) + suffix
}

// rules 元素可能是 ShadowRule 对象(含 human_text)或历史字符串, 统一取人话文本。
function ruleLabel(r: any): string {
  if (typeof r === 'string') return r
  return r?.human_text || r?.rule_id || '--'
}

function StatCard({ icon: Icon, label, value, sub, color, hint }: { icon: any; label: string; value: string; sub?: string; color: string; hint?: string }) {
  return (
    <div className="border-l border-border pl-3" title={hint}>
      <div className="flex items-center gap-2 mb-1.5">
        <Icon className={`w-3.5 h-3.5 ${color}`} />
        <span className="text-[12px] text-muted-foreground">{label}</span>
      </div>
      <div className="text-[16px] font-semibold text-foreground">{value}</div>
      {sub && <div className="text-[12px] text-muted-foreground mt-0.5">{sub}</div>}
    </div>
  )
}

interface ShadowProfileResponse {
  profile: Record<string, any> | null
  saved: boolean
}

export default function ShadowAccountPage() {
  const [result, setResult] = useState<ShadowResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [dragOver, setDragOver] = useState(false)
  // "我的画像": 进页面自动加载已存画像(users.shadow_profile_json 落库版)
  const [myProfile, setMyProfile] = useState<Record<string, any> | null>(null)
  const [profileLoading, setProfileLoading] = useState(true)
  const [profileFailed, setProfileFailed] = useState(false)

  const loadProfile = async () => {
    setProfileFailed(false)
    setProfileLoading(true)
    try {
      const d = await fetchAPI<ShadowProfileResponse>('/shadow/profile', { cacheMode: 'reload' })
      setMyProfile(d?.profile ?? null)
    } catch {
      // 静默失败: 画像区不显示, 不阻断上传功能
      setProfileFailed(true)
    } finally {
      setProfileLoading(false)
    }
  }

  // §6.2「交割单标 K 线」: 成交明细(本人, 落库版) + 选中标的
  const [trades, setTrades] = useState<ShadowTradesResp | null>(null)
  const [tradesLoading, setTradesLoading] = useState(true)
  const [pickSymbol, setPickSymbol] = useState<string>('')

  const uploadArea = useRef<HTMLDivElement>(null)
  const tradesRequest = useRef(0)
  const [tradesFailed, setTradesFailed] = useState(false)
  const loadTrades = async () => {
    const request = ++tradesRequest.current
    setTradesLoading(true)
    setTradesFailed(false)
    try {
      const d = await fetchAPI<ShadowTradesResp>('/shadow/trades', { cacheMode: 'reload' })
      if (request !== tradesRequest.current) return
      if (!Array.isArray(d?.symbols) || !Array.isArray(d.trades) || (!d.symbols.length && d.trades.length)) {
        throw new Error('成交明细格式异常')
      }
      setTrades(d)
      setPickSymbol(cur => d.symbols.includes(cur) ? cur : d.symbols[0] || '')
    } catch {
      // 留下上次可选标的，但不把上次图表当成本次结果。
      if (request === tradesRequest.current) setTradesFailed(true)
    } finally {
      if (request === tradesRequest.current) setTradesLoading(false)
    }
  }

  useEffect(() => { loadProfile() }, [])
  useEffect(() => { loadTrades() }, [])

  /** 当前选中标的的成交 → K 线买卖点标记 */
  const pickedTrades = (trades?.trades || []).filter((t) => t.symbol === pickSymbol)
  const pickedMarkers = tradesToMarkers(pickedTrades)

  const upload = async (file: File) => {
    setLoading(true)
    setError('')
    try {
      const form = new FormData()
      form.append('file', file)
      const d = await fetchAPI<ShadowResult>('/shadow/analyze', {
        method: 'POST',
        body: form,
        timeoutMs: 180000, // 交割单解析+画像可能 60-120s(586笔实测75s), 默认20s不够
      })
      setResult((d as any)?.data ?? d)
      // 分析完成落库后, 刷新"我的画像"区 + 成交明细(§6.2 复盘区跟着换)
      loadProfile()
      void loadTrades()
    } catch (e: any) {
      setError(e?.message || '分析失败，请检查交割单格式')
    } finally {
      setLoading(false)
    }
  }

  // 修复(S-2, 2026-08-23): 旧实现用 document.write 把服务器 HTML 写进新窗口,
  // 新窗口同源 → 可读 parent document.localStorage.token, 形成 XSS→JWT 穿透链路.
  // 改为 blob URL + sandbox iframe: 没有 origin, 没有 storage access, 即便 HTML
  // 含恶意脚本也只能在隔离环境跑, 拿不到 token. 打印/下载按钮在 sandbox 内仍可用.
  const openReportHtml = async () => {
    if (!result) return
    try {
      const token = localStorage.getItem('token') || ''
      const resp = await fetch(result.report_html, { headers: { Authorization: `Bearer ${token}` } })
      const html = await resp.text()
      // 1) 优先 blob URL 路径 — 在新窗口用 sandbox iframe 渲染, 内层 document 完全隔离.
      const blob = new Blob([html], { type: 'text/html;charset=utf-8' })
      const blobUrl = URL.createObjectURL(blob)
      const w = window.open('', '_blank')
      if (!w) {
        // 弹窗被拦截: **不再** window.open(report_html) —— 该 URL 需 Authorization 头,
        // 裸开必 401(KI-010)。改为提示用户允许弹窗, 页面内预览仍可用。
        setError('浏览器拦截了新窗口，请允许弹窗后重试（报告预览仍在本页可用）')
        URL.revokeObjectURL(blobUrl)
        return
      }
      // 2) 在新窗口里写一段最小 HTML, 嵌入 sandbox iframe (不含 allow-same-origin,
      //    保证内层 iframe 拿不到 parent.localStorage / cookies).
      // 安全审计 2026-09-15: 插值做 HTML 实体编码, 防 shadow_id/report_pdf 含引号或标签导致 XSS
      const escapeHtml = (s: string) =>
        s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;').replace(/'/g, '&#39;')
      const safeBlobUrl = escapeHtml(blobUrl)
      const safeShadowId = escapeHtml(String(result.shadow_id ?? ''))
      const safeReportPdf = escapeHtml(result.report_pdf || '#')
      const safeWrapper = `<!doctype html><html><head><meta charset="utf-8"><title>影子账户报告</title>
<style>html,body{margin:0;padding:0;height:100%;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;background:#f7f8fa}
.toolbar{position:fixed;top:0;left:0;right:0;height:40px;background:#fff;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;gap:8px;padding:0 12px;z-index:10;font-size:12px}
.toolbar a{color:#2563eb;text-decoration:none;padding:4px 10px;border-radius:4px;border:1px solid #e5e7eb}
.toolbar a:hover{background:#f3f4f6}
.frame-host{position:absolute;top:40px;left:0;right:0;bottom:0;border:0}
iframe{width:100%;height:100%;border:0}
</style>
</head><body>
<div class="toolbar">
  <span>🔒 隔离沙箱内渲染的报告(不可访问上层存储)</span>
  <a href="${safeBlobUrl}" target="_self" download="shadow-report-${safeShadowId}.html">下载 HTML</a>
  <a href="${safeReportPdf}" target="_blank">下载 PDF</a>
</div>
<iframe class="frame-host" sandbox="allow-scripts" src="${safeBlobUrl}"></iframe>
</body></html>`
      w.document.open()
      w.document.write(safeWrapper)
      w.document.close()
      // blob URL 在父进程保留期间一直有效, 用户关闭子窗口后回收.
      w.addEventListener?.('beforeunload', () => {
        try { URL.revokeObjectURL(blobUrl) } catch { /* ignore */ }
      })
    } catch {
      // KI-010: 不再裸 window.open(需鉴权的 URL) → 必 401。改为明确失败提示。
      setError('报告 HTML 拉取失败，请重试或检查登录态')
    }
  }

  const downloadPdf = async () => {
    if (!result?.report_pdf) return
    try {
      const token = localStorage.getItem('token') || ''
      const resp = await fetch(result.report_pdf, { headers: { Authorization: `Bearer ${token}` } })
      const blob = await resp.blob()
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url; a.download = `${result.shadow_id}.pdf`; a.click()
      URL.revokeObjectURL(url)
    } catch {
      // KI-010: PDF 同样需鉴权, 裸 window.open 401; 走 fetch+blob 主路径, 失败显式报错
      setError('PDF 下载失败，请重试或检查登录态')
    }
  }

  return (
    <div className="page-container sida-page-enter space-y-5">
      <PageHeader title="影子账户" description="上传交易交割单，分析你的真实交易行为、盈利模式与风险习惯。支持同花顺、东财、富途及通用 CSV。" />

      {/* §6.2 交割单标 K 线: 把你的真实成交标在该股 K 线上(买↓红箭头 / 卖↑绿箭头) */}
      <div className="analysis-section">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-[14px] font-semibold text-foreground flex items-center gap-2">
            <TrendingUp className="w-4 h-4 text-primary" /> 交割单复盘 · 标在 K 线上
          </h2>
          {trades && trades.symbols.length > 0 && (
            <select
              value={pickSymbol}
              onChange={(e) => setPickSymbol(e.target.value)}
              className="h-7 rounded border border-border bg-transparent px-2 text-[12px] text-foreground"
              aria-label="选择标的"
            >
              {trades.symbols.map((sm) => (
                <option key={sm} value={sm}>{sm}</option>
              ))}
            </select>
          )}
        </div>

        {tradesLoading ? (
          <div className="text-[12px] text-muted-foreground flex items-center gap-2">
            <Loader2 className="w-3.5 h-3.5 animate-spin" /> 正在读取成交明细...
          </div>
        ) : tradesFailed || !trades ? (
          <div role="alert" className="flex flex-wrap items-center gap-2 text-[14px]">
            成交明细读取失败，暂时无法复盘。
            <Button variant="outline" onClick={() => void loadTrades()}>重试</Button>
          </div>
        ) : trades.symbols.length === 0 ? (
          <div className="flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
            {trades.note || '还没有可复盘的成交明细。'}
            <Button variant="outline" onClick={() => uploadArea.current?.focus()}>前往上传区</Button>
          </div>
        ) : (
          <div className="space-y-2">
            <KlineChart symbol={pickSymbol} market="CN" height={320} initialDays={120} tradeMarkers={pickedMarkers} />
            <div className="text-[12px] text-muted-foreground">
              本标的 {pickedMarkers.length} 笔成交已标在图上（买=红箭头在下 / 卖=绿箭头在上）；
              非交易日的成交不画（那天没有 K 线，不给假定位）。
              {trades.capped && ' 成交明细仅保留最近 400 笔，更早的未展示。'}
            </div>
          </div>
        )}
      </div>

      {/* 我的画像: 进页面自动加载已存画像(users.shadow_profile_json 落库版), 不用重新上传 */}
      <div className="analysis-section">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-[14px] font-semibold text-foreground flex items-center gap-2">
            <UserRound className="w-4 h-4 text-primary" /> 我的画像
          </h2>
          <Button
            size="sm"
            variant="outline"
            className="h-7 text-[12px]"
            onClick={() => document.getElementById('shadow-file-input')?.click()}
          >
            <RefreshCw className="w-3 h-3 mr-1" /> 更新画像
          </Button>
        </div>

        {profileLoading ? (
          /* 加载中: 骨架屏 */
          <div className="space-y-3">
            <div className="h-3.5 w-40 animate-pulse rounded bg-s2" />
            <div className="h-3 w-full animate-pulse rounded bg-s2" />
            <div className="h-3 w-3/4 animate-pulse rounded bg-s2" />
            <div className="grid grid-cols-2 md:grid-cols-5 gap-3 pt-1">
              {[0, 1, 2, 3, 4].map(i => (
                <div key={i} className="h-16 animate-pulse bg-s2" />
              ))}
            </div>
          </div>
        ) : profileFailed ? null : !myProfile ? (
          /* 空态: 无画像, 引导上传 */
          <div className="card-surface flex items-center gap-3 rounded-md bg-s2 px-4 py-3">
            <UserRound className="w-4 h-4 text-muted-foreground shrink-0" />
            <p className="text-[12px] text-muted-foreground">
              暂无已保存的交易画像。
            </p>
          </div>
        ) : (
          /* 已存画像展示 */
          <div className="space-y-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[12px] text-muted-foreground">
                更新时间: {formatDateTime(myProfile.created_at) || '--'}
              </span>
              {Array.isArray(myProfile.date_range) && myProfile.date_range.length >= 2 && (
                <span className="text-[12px] text-muted-foreground">
                  交易区间: {formatDateTime(myProfile.date_range[0])} ~ {formatDateTime(myProfile.date_range[1])}
                </span>
              )}
            </div>
            <p className="text-[12px] leading-relaxed text-foreground whitespace-pre-line">{myProfile.profile_text}</p>
            <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
              <StatCard icon={CheckCircle2} label="盈利回合" value={fmt(myProfile.profitable_roundtrips)} color="text-emerald-700 dark:text-emerald-500" hint="按回合(买入→卖出)统计的盈利回合数" />
              <StatCard icon={Activity} label="总回合" value={fmt(myProfile.total_roundtrips)} color="text-blue-500" hint="已完成回合总数(买入→卖出为一回合)" />
              <StatCard
                icon={Target}
                label="胜率"
                value={(() => {
                  // 修复(M-8, 2026-08-23): 三元保护防除零与字符串数字
                  const total = Number(myProfile.total_roundtrips)
                  const win = Number(myProfile.profitable_roundtrips)
                  if (!Number.isFinite(total) || !Number.isFinite(win) || total === 0) return '--'
                  return `${((win / total) * 100).toFixed(0)}%`
                })()}
                color="text-violet-500"
                hint="胜率 = 盈利回合 / 总回合"
              />
              <StatCard
                icon={TrendingUp}
                label="偏好市场"
                value={marketCn(myProfile.preferred_markets)}
                color="text-amber-500"
                hint="按回合数量占比最高的市场(CN/HK/US)"
              />
              <StatCard
                icon={Activity}
                label="持仓中位(天)"
                value={Array.isArray(myProfile.typical_holding_days) && myProfile.typical_holding_days[0] != null ? fmt(myProfile.typical_holding_days[0]) : '--'}
                color="text-sky-500"
                hint="回合持仓天数的中位数(比平均更抗极端值)"
              />
            </div>
            {myProfile.rules && myProfile.rules.length > 0 && (
              <div className="flex flex-wrap gap-2">
                {myProfile.rules.map((r: any, i: number) => (
                  <span key={typeof r === 'string' ? r : (r?.rule_id || i)} className="inline-flex items-center rounded-full bg-primary/10 px-2.5 py-1 text-[12px] text-primary">{ruleLabel(r)}</span>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* 上传区 */}
      <div
        ref={uploadArea}
        tabIndex={-1}
        className={`border-2 border-dashed rounded-xl p-8 text-center transition-colors cursor-pointer ${
          dragOver ? 'border-primary bg-primary/5' : 'border-border bg-s2 hover:bg-s2'
        }`}
        onDragOver={e => { e.preventDefault(); setDragOver(true) }}
        onDragLeave={() => setDragOver(false)}
        onDrop={e => {
          e.preventDefault(); setDragOver(false)
          const f = e.dataTransfer.files?.[0]
          if (f) upload(f)
        }}
        onClick={() => document.getElementById('shadow-file-input')?.click()}
      >
        <input
          id="shadow-file-input"
          type="file"
          accept=".csv,.xlsx,.xls,.pdf"
          className="hidden"
          onChange={e => { const f = e.target.files?.[0]; if (f) upload(f) }}
        />
        {loading ? (
          <div className="flex flex-col items-center gap-2">
            <Loader2 className="w-8 h-8 text-primary animate-spin" />
            <span className="text-[14px] text-muted-foreground">正在分析交割单，生成行为画像...</span>
          </div>
        ) : (
          <div className="flex flex-col items-center gap-2">
            <Upload className="w-8 h-8 text-muted-foreground" />
            <span className="text-[14px] font-medium text-foreground">点击或拖拽上传交割单</span>
            <span className="text-[12px] text-muted-foreground">支持 .csv / .xlsx / .pdf（同花顺、国投、东财格式自动识别）</span>
          </div>
        )}
      </div>

      {error && (
        <div className="card-surface flex items-center gap-2 rounded-md bg-red-500/10 p-3 text-[12px] text-red-600">
          <AlertTriangle className="w-4 h-4" /> {error}
        </div>
      )}

      {/* 结果展示 */}
      {result && (
        <>
          {/* 行为画像 */}
          {result.profile && (
            <div className="space-y-4">
              <h2 className="text-[14px] font-semibold text-foreground flex items-center gap-2">
                <TrendingUp className="w-4 h-4 text-primary" /> 行为画像
              </h2>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                <StatCard icon={Activity} label="总交易回合" value={fmt(result.profile.total_roundtrips)} color="text-blue-500" />
                <StatCard icon={CheckCircle2} label="盈利回合" value={fmt(result.profile.profitable_roundtrips)} sub={(() => {
                  const total = Number(result.profile.total_roundtrips)
                  const win = Number(result.profile.profitable_roundtrips)
                  if (!Number.isFinite(total) || !Number.isFinite(win) || total === 0) return undefined
                  return `胜率 ${((win / total) * 100).toFixed(0)}%`
                })()} color="text-emerald-700 dark:text-emerald-500" />
                <StatCard icon={Activity} label="平均持有时长" value={fmt(result.profile.typical_holding_days, '天')} color="text-violet-500" />
                <StatCard icon={Target} label="偏好市场" value={marketCn(result.profile.preferred_markets)} color="text-amber-500" />
              </div>
              {result.profile.rules && result.profile.rules.length > 0 && (
                <div className="flex flex-wrap gap-2">
                  {result.profile.rules.map((r: any, i: number) => (
                    <span key={typeof r === 'string' ? r : (r?.rule_id || i)} className="inline-flex items-center rounded-full bg-primary/10 px-2.5 py-1 text-[12px] text-primary">{ruleLabel(r)}</span>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* 行为诊断 */}
          {result.behavior && (
            <div className="space-y-4">
              <h2 className="text-[14px] font-semibold text-foreground flex items-center gap-2">
                <Target className="w-4 h-4 text-primary" /> 行为诊断
              </h2>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                {(Object.entries(result.behavior) as [string, any][]).filter(([k]) => k !== 'error').map(([k, v]) => (
                  <StatCard key={k} icon={Activity} label={k} value={fmt(v)} color="text-amber-500" />
                ))}
              </div>
            </div>
          )}

          {/* 归因结果 */}
          {result.attribution && (
            <div className="space-y-4">
              <h2 className="text-[14px] font-semibold text-foreground flex items-center gap-2">
                <Shield className="w-4 h-4 text-primary" /> 归因分析
              </h2>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                <StatCard icon={TrendingUp} label="影子收益" value={fmt(result.attribution.shadow_total_pnl)} color="text-emerald-700 dark:text-emerald-500" />
                <StatCard icon={Activity} label="实际收益" value={fmt(result.attribution.real_total_pnl)} color="text-blue-500" />
                <StatCard icon={CheckCircle2} label="差值" value={fmt(result.attribution.delta_pnl)} color="text-violet-500" />
                <StatCard icon={Target} label="归因项" value={fmt((result.attribution.attribution || []).length)} color="text-amber-500" />
              </div>
            </div>
          )}

          {/* 报告链接 */}
          <div className="flex flex-wrap gap-2 pt-2">
            <Button size="sm" onClick={openReportHtml}>
              <FileText className="w-3.5 h-3.5 mr-1.5" /> 查看完整报告
            </Button>
            {result.report_pdf && (
              <Button size="sm" variant="secondary" onClick={downloadPdf}>
                <Download className="w-3.5 h-3.5 mr-1.5" /> 下载 PDF
              </Button>
            )}
          </div>
        </>
      )}
    </div>
  )
}
