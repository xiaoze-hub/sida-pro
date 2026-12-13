import { NoAccessPage } from '@/components/NoAccessPage'
import WorkbenchDestination from '@/components/dashboard/WorkbenchDestination'
import { GithubMark } from '@/components/icons/GithubMark'
import { createContext, useContext, useState, useEffect, useRef, Suspense } from 'react'
import { Routes, Route, NavLink, useLocation, useNavigate, useParams, Navigate } from 'react-router-dom'
import { List, Sun, Moon, PanelLeftClose, PanelLeftOpen, ScrollText, ArrowRight } from 'lucide-react'
import { useTheme } from '@/hooks/use-theme'
import { lazyWithRetry } from '@/lib/lazy-with-retry'
import { useHotkeys } from '@/hooks/use-hotkeys'
import { useI18n } from '@/hooks/useI18n'
import { appApi, fetchAPI, getToken, isAuthenticated } from '@sida/api'
import { useMyPermissions } from '@/hooks/useMyPermissions'
// 2026-08-12 性能优化: 路由懒加载 — 17 个页面原本静态 import 打进单 bundle 1.2MB,
// 点任意路由都要下载/解析整个应用。改为按需加载, 首屏只下载登录页+当前页。
// 2026-10-10 加载韧性: 统一走 lazyWithRetry —— 发版后旧页面点开已被删掉的 chunk(404)
// 自动刷新一次自愈(sessionStorage 防刷新环), 不再要求用户手动刷新。
const DashboardPage = lazyWithRetry(() => import('@/pages/Dashboard'), 'dashboard-page')
const OpportunitiesPage = lazyWithRetry(() => import('@/pages/Opportunities'), 'opportunities-page')
const AuctionPage = lazyWithRetry(() => import('@/pages/Auction'), 'auction-page')
// AI 数智参谋一级工作台(2026-10-18, 设计稿 §8.8/§9): 筹码·共振·量价·盘口·竞价·妖股因子全量穿透
const CopilotGovernancePage = lazyWithRetry(() => import('@/pages/CopilotGovernance'), 'copilot-governance-page')
// 参谋任务列表(2026-10-25): 只读回放每轮问答 —— 状态/问题/配方/工具数/耗时/时间, 点行展开工具步骤
const CopilotRunsPage = lazyWithRetry(() => import('@/pages/copilot/RunsPage'), 'copilot-runs-page')
// 2026-10-25 P2-2.4: 经验库/实验台（只读）
const ExperimentsPage = lazyWithRetry(() => import('@/pages/Experiments'), 'experiments-page')
// 2026-10-25 P2-2.1: Agent 目录（只读）
const AgentCatalogPage = lazyWithRetry(() => import('@/pages/AgentCatalog'), 'agent-catalog-page')
const ToolCatalogPage = lazyWithRetry(() => import('@/pages/copilot/ToolCatalog'), 'tool-catalog-page')
const ProposalsPage = lazyWithRetry(() => import('@/pages/copilot/ProposalsPage'), 'proposals-page')
const ParallelDiagnosisPage = lazyWithRetry(() => import('@/pages/copilot/ParallelDiagnosis'), 'parallel-diagnosis-page')
const CopilotRunDetailPage = lazyWithRetry(() => import('@/pages/copilot/RunDetailPage'), 'copilot-run-detail')
// v0.4.50 后端接入 → v0.4.52 前端补齐(P1-B): 暗盘资金 TOP 榜页面
const MainFundsHubPage = lazyWithRetry(() => import('@/pages/MainFundsHub'), 'main-funds-hub-page')
const MarketMoodHubPage = lazyWithRetry(() => import('@/components/market-mood/MarketMoodHub'), 'market-mood-hub-page')
const MarketFearGreedPage = lazyWithRetry(() => import('@/pages/MarketFearGreed'), 'market-fear-greed-page')
const MarketWatchHubPage = lazyWithRetry(() => import('@/components/market-watch/MarketWatchHub'), 'market-watch-hub-page')
// 连板晋级树(创新 1, 2026-10-24): 盘后复盘三池 + 连板梯队与晋级率(market_replay_daily 消费)
const ReplayTreePage = lazyWithRetry(() => import('@/pages/ReplayTree'), 'replay-tree-page')
const StocksPage = lazyWithRetry(() => import('@/pages/Stocks'), 'stocks-page')
// §4.3: Settings/Agents/DataSources/Help/Audit/Forecast 已不再由 App 直接挂载 —
// 分别由 SettingsHub / System / Quote 三个枢纽页内部懒加载, 避免首屏多拉 6 个 chunk。
// §4.3 补齐(2026-09-01): History/Reports/PaperTrading/PriceAlerts/Notifications/
// ShadowAccount 已由各枢纽页(ReportsHub/ShadowHub/NotificationsHub)内部懒加载,
// App.tsx 不再直接挂载, 避免首屏多拉 6 个 chunk。
const AnalysisDetailPage = lazyWithRetry(() => import('@/pages/AnalysisDetail'), 'analysis-detail-page')
const LoginPage = lazyWithRetry(() => import('@/pages/Login'), 'login-page')
// 个股工作台三合一(Task 2, 2026-09-13): 指数/板块详情页的 lazy 绑定已摘除 ——
// /index/:symbol、/boards/:blockCode 改走 LegacyIndexRedirect。正文已由 Task 7 抽成
// IndexBody(src/pages/workbench) / BoardBody(biz-ui .../workbench) 供工作台复用, 原页已删。
// P1-1 (2026-09-10, 借鉴 OpenTerminal): 板块热力图 treemap 页
const HeatmapPage = lazyWithRetry(() => import('@/pages/Heatmap'), 'heatmap-page')
// 盘面指数(2026-11-03): 八宽基指数涨跌幅 + 四档资金结构 + 宽度
const IndexesPage = lazyWithRetry(() => import('@/pages/Indexes'), 'indexes-page')
// 题材情绪(2026-09-12): 收盘确认口径的题材×日情绪矩阵
const ThemeMoodPage = lazyWithRetry(() => import('@/pages/ThemeMood'), 'theme-mood-page')
// 龙虎榜独立工作区(2026-11-09): 按日看榜 + 选股看买卖席位(archive 只读接口)
const LhbBoardPage = lazyWithRetry(() => import('@/pages/LhbBoard'), 'lhb-board-page')
const NationalTeamPage = lazyWithRetry(() => import('@/pages/NationalTeam'), 'national-team-page')
// 决策时光机(P3b, 2026-12-13): 历史逐日回放, 严格隐藏未来 + 当时可见/回溯修订分标
const DecisionTimeMachinePage = lazyWithRetry(() => import('@/pages/DecisionTimeMachine'), 'decision-time-machine-page')
// 国家队 ETF 看板(2026-11-05): 20 只重点宽基 ETF 分钟成交额 + 市场级净申购
const EtfWatchPage = lazyWithRetry(() => import('@/pages/EtfWatch'), 'etf-watch-page')
const QuoteEntryPage = lazyWithRetry(() => import('@/pages/QuoteEntry'), 'quote-entry-page')
const StockWorkbenchPage = lazyWithRetry(() => import('@/pages/StockWorkbench'), 'stock-workbench-page')
const ProfilePage = lazyWithRetry(() => import('@/pages/Profile'), 'profile-page')
// API Key 控制台(2026-09-16): 个人中心 → 密钥管理 + 智能体一键安装
const ApiKeysPage = lazyWithRetry(() => import('@/pages/ApiKeys'), 'api-keys-page')
// 设计稿 v2.0 §4.3 (2026-09-01): 两个收纳枢纽页
// 个股工作台三合一(Task 2, 2026-09-13): 行情页/盘口页并入 /stocks/:symbol,
// 旧路由 /forecast、/quote、/quote/:symbol、/l2 改走 LegacyForecastRedirect/LegacyL2Redirect。
// 正文已搬入工作台(KlineChart 复用, L2 内容挪至「盘口资金」标签), 原页 Quote.tsx/L2Orderbook.tsx
// 已于 2026-09-13 删除。
const SystemStatusPage = lazyWithRetry(() => import('@/pages/SystemStatus'), 'system-status-page')
const SystemPage = lazyWithRetry(() => import('@/pages/System'), 'system-page')
const SettingsHubPage = lazyWithRetry(() => import('@/pages/SettingsHub'), 'settings-hub-page')
// §4.3 补齐(2026-09-01 下午): 历史并入报告 / 模拟盘并入影子 / 提醒并入通知。
// 这三项属第 1 块, 产物被同步事故冲掉后重建时派活清单漏列, 对照设计稿补做。
const ReportsHubPage = lazyWithRetry(() => import('@/pages/ReportsHub'), 'reports-hub-page')
const ShadowHubPage = lazyWithRetry(() => import('@/pages/ShadowHub'), 'shadow-hub-page')
const NotificationsHubPage = lazyWithRetry(() => import('@/pages/NotificationsHub'), 'notifications-hub-page')
// 开发者文档(任务 2.1, 2026-09-16): /developers 公开可访问(未登录时走独立壳层)
const DevelopersPage = lazyWithRetry(() => import('@/pages/Developers'), 'developers-page')
// 用户协议/隐私政策(合规落地, 2026-09-16): /terms 公开可访问
const TermsPage = lazyWithRetry(() => import('@/pages/Terms'), 'terms-page')
const TiersPage = lazyWithRetry(() => import('@/pages/Tiers'), 'tiers-page')
const FactorICPage = lazyWithRetry(() => import('@/pages/FactorIC'), 'factor-ic-page')   // B9: 因子有效性(IC/样本外/参考值)   // P2-4: 公开档位对比(未登录可看)
// 官网落地页(2026-09-16): 未登录访问 / 时展示(对标 DeepSeek 开放平台风格)
const LandingPage = lazyWithRetry(() => import('@/pages/Landing'), 'landing-page')
// Admin 管理后台(2026-09-16): owner 专属 — 用户/Key/用量/Pro 审核
const AdminPage = lazyWithRetry(() => import('@/pages/Admin'), 'admin-page')
// 商业漏斗与成本(P4a, 2026-12-13): owner 专属 — 渠道归因/漏斗/成本/八项 KPI
const CommercialFunnelPage = lazyWithRetry(() => import('@/pages/CommercialFunnel'), 'commercial-funnel-page')
import LogsModal from '@sida/biz-ui/components/logs-modal'
import NotificationBell from '@sida/biz-ui/components/notification-bell'
import ChatWidget from '@/components/ChatWidget'
import BrowserFullscreenButton from '@/components/BrowserFullscreenButton'
import { AssistantWorkspaceProvider, AssistantPageHost } from '@/components/AssistantWorkspace'
import { AssistantAvatar } from '@/components/AssistantAvatar'
import { SystemStatusProvider } from '@/components/system/SystemStatusProvider'
import { SystemStatusIndicator } from '@/components/system/SystemStatusIndicator'
import { BrandMark } from '@/components/BrandMark'
import SessionPhaseChip, { sessionPhaseOf, type SessionInfo } from '@sida/biz-ui/components/SessionPhaseChip'
import { pushAlert } from '@sida/biz-ui/lib/alert-bus'
import { CapabilityPill } from '@/components/DataCapabilities'
import { getJwtRole, isDemoUser, isGuestUser } from '@/lib/jwt'
import { normalizeType } from '@/lib/workbench-tabs'
// P4a 商业漏斗: 匿名首访归因 + 页面曝光（不记内容/不绑账号，失败静默）。
import { featureOfPath, trackEvent, trackVisit } from '@/lib/telemetry'
import { isNavItemActive } from '@/lib/nav-active'
// P0 共享导航元数据(2026-11-07): 桌面侧栏 / 移动底栏+更多 / 命令面板 / 页签标题 / 老 URL
// 全部从同一份表派生 —— 不再在 App.tsx 手写 navItems/分组/可见性/override 清单。
import {
  LEGACY_ALIASES,
  isNavItemVisible,
  legacyRedirectTarget,
  legacySymbolTarget,
  mobileNavItems,
  spotlightNavItem,
  visibleNavGroups,
  type NavViewer,
} from '@/lib/navigation'
import SourceHeartbeat from '@/components/SourceHeartbeat'
import BrowserNotificationBridge from '@/components/BrowserNotificationBridge'
import AccountMenu from '@/components/AccountMenu'
// 认证守卫(2026-11-08): 抽到 components/auth —— 接身份生命周期(跨标签页换号先封锁再重建)
import RequireAuth from '@/components/auth/RequireAuth'
import { useAuthIdentityGate } from '@/hooks/useAuthIdentityGate'
import CommandPalette from '@/components/CommandPalette'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@sida/base-ui/components/ui/dialog'
import { Button } from '@sida/base-ui/components/ui/button'
import AppErrorBoundary from '@/components/ErrorBoundary'
// 页签式工作台(Tab Shell, 2026-10-15): 内容区顶部页签栏 —— 每个功能页一个页签,
// 独立 ✕ 只关那一个功能页(首页常驻), localStorage 持久化。壳在页面**外层**, 页面内部零改动。
import WorkspaceTabShell from '@/components/WorkspaceTabShell'
import CaliberComparePage from '@/pages/CaliberCompare'
import DecisionLedgerPage from '@/pages/DecisionLedger'
import { reportFrontendError } from '@/lib/error-report'
import { closeOpenDialogs } from '@/lib/dialog-route-guard'
import Disclaimer from '@/components/Disclaimer'
import { onApiFailure } from '@sida/api'

// 导航清单已移到 src/lib/navigation.ts(单一事实源): 菜单/底栏/命令面板/页签标题/老 URL 共用。
// 这里只保留 shell 层的渲染与路由(见下方 App 组件内的 viewer 派生)。


// ═══ 个股工作台三合一(Task 2, 2026-09-13): 旧行情/盘口/指数/板块路由 → 工作台 ═══
// 行情页(/forecast /quote /quote/:symbol)、盘口页(/l2)、指数详情(/index/:symbol)、
// 板块详情(/boards/:blockCode) 均已并入 /stocks/:symbol; 旧链接一律 redirect, 不断书签/推送。
function LegacyForecastRedirect() {
  const loc = useLocation()
  const p = new URLSearchParams(loc.search)
  const type = normalizeType(p.get('type'))
  const sym = p.get('symbol') || '000001'
  return <Navigate to={`/stocks/${encodeURIComponent(sym)}?type=${type}`} replace />
}
function LegacyQuoteSymbolRedirect() {
  const { symbol = '' } = useParams()
  return <Navigate to={`/stocks/${encodeURIComponent(symbol)}`} replace />
}
function LegacyL2Redirect() {
  const loc = useLocation()
  const sym = new URLSearchParams(loc.search).get('symbol')
  return <Navigate to={sym ? `/stocks/${encodeURIComponent(sym)}?tab=l2` : '/stocks/000001?type=index'} replace />
}
function LegacyIndexRedirect({ type }: { type: 'index' | 'board' }) {
  // 两条来源路由参数名不同: /index/:symbol 给 symbol, /boards/:blockCode 给 blockCode
  const params = useParams()
  const location = useLocation()
  const symbol = params.symbol ?? params.blockCode ?? ''
  // 老链接自带 query(?period= 等)由纯函数合并, 打开不会从周K 掉回日K。
  return <Navigate to={legacySymbolTarget(symbol, type, location.search)} replace />
}

/**
 * §4.3 旧路由重定向: 页面被合并进 Tab 后, 老路由统一跳到新地址的对应页签。
 * 保留旧路径 = 不破坏既有书签 / 推送链接 / 用户习惯(设计稿要求"别回退")。
 */
function LegacyTabRedirect({ to }: { to: string }) {
  const location = useLocation()
  // query 合并规则(保留老链接筛选 / 新地址 ?tab= 优先 / 不留裸 '?')是纯函数, 见 navigation.ts
  return <Navigate to={legacyRedirectTarget(to, location.search)} replace />
}

// 认证守卫已抽到 components/auth/RequireAuth(2026-11-08): 它的 fail-closed 身份生命周期
// 见该文件头注释。这里保留路由/菜单/壳层的渲染。

// 模块权限路由守卫(2026-08-16): 未授权模块直接跳首页。
// 配合后端 403 + 导航过滤, 三层防"未授权模块可见"。
// 安全审计 2026-09-15: myPerms 尚未加载(null)时不再放行(fail-open),
// 改为渲染 loading, 加载完成后再判定 —— 防止权限未就绪期间短暂可见未授权内容。
const PermissionLoadContext = createContext<{ failed: boolean; retry: () => void }>({ failed: false, retry: () => {} })

function PermGuard({ perm, anyOf, myPerms, children }: { perm?: string; anyOf?: readonly string[]; myPerms: Set<string> | null; children: React.ReactNode }) {
  const permissionLoad = useContext(PermissionLoadContext)
  if (!perm && !anyOf?.length) return <>{children}</>
  if (!myPerms) {
    if (permissionLoad.failed) {
      return <div role="alert" className="p-4 text-[14px] text-foreground">
        权限信息暂时无法读取，请检查网络后重试。
        <button type="button" className="ml-2 min-h-9 text-primary" onClick={permissionLoad.retry}>重新读取</button>
      </div>
    }
    return (
      <div className="min-h-[60vh] flex items-center justify-center">
        <span className="w-6 h-6 border-2 border-primary/30 border-t-primary rounded-full animate-spin" />
      </div>
    )
  }
  // 2026-10-27: 原来是静默 <Navigate to="/" replace /> —— 用户点了导航却回到首页,
  // 既不知道发生了什么也不知道怎么拿权限。改为明确的说明 + 一键申请 Pro。
  if (perm && !myPerms.has(perm)) return <NoAccessPage perm={perm} />
  if (anyOf?.length && !anyOf.some((item) => myPerms.has(item))) return <NoAccessPage perm={anyOf[0]} />
  return <>{children}</>
}

/** 懒加载路由的轻量占位(2026-08-12): 纯静态骨架, 不依赖任何懒加载模块 */
function PageFallback() {
  const { t } = useI18n()
  return (
    <div className="w-full h-[60vh] flex items-center justify-center">
      <div className="flex flex-col items-center gap-3 text-muted-foreground">
        <div className="w-6 h-6 border-2 border-primary/30 border-t-primary rounded-full animate-spin" />
        <span className="text-[12px]">{t('common.loading')}</span>
      </div>
    </div>
  )
}

function App() {
  const { mode, setMode, theme, toggleTheme } = useTheme()
  const { t } = useI18n()
  const location = useLocation()
  // P4a 遥测：每次会话首访归因 + 路由级曝光（同一人同一天后端去重）。
  useEffect(() => {
    trackVisit(location.pathname)
    // 只在挂载时归因一次；路由切换不重复计访问
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  useEffect(() => {
    trackEvent('exposure', featureOfPath(location.pathname))
  }, [location.pathname])
  // 身份生命周期(2026-11-08): 跨标签页换号/登出时壳层也要跟着重算 —— `useMyPermissions(getToken())`
  // 与 `getJwtRole()` 都是在本层求值的; 只在 RequireAuth 里订阅的话, 重建出来的侧栏/导航仍带着
  // 上一个账号的权限集。同一账号换发 token 时 userId 不变, 页签与页面状态不受影响。
  const identity = useAuthIdentityGate()
  const [version, setVersion] = useState('')
  const [logsOpen, setLogsOpen] = useState(false)
  const [searchOpen, setSearchOpen] = useState(false)
  /** 429 告警节流: 5 分钟内只留一条(限流是自愈态, 不该按请求数刷屏)。 */
  const last429AlertRef = useRef(0)
  /** 会话消息流接线(2026-09-22): API 失败 → 右栏 AlertLog。
   *  用注册回调(不直接改 api 包) —— 底层包不反向依赖 UI。同一条消息 30s 内只累加计数, 不刷屏。 */
  useEffect(() => {
    onApiFailure((f) => {
      /**
       * 429 限流(2026-10-18): 自愈型瞬时态, 各取数块已用「取数失败（上次成功 …）」标出 stale。
       * 不再按请求数灌 "HTTP 429 ×9" —— 5 分钟最多留一条可解释的告警, 真正需要人看的
       * 5xx/超时不被噪音挤出视野。轮询层已按 Retry-After 指数退避。
       */
      if (f.status === 429) {
        if (Date.now() - last429AlertRef.current < 300_000) return
        last429AlertRef.current = Date.now()
        pushAlert({
          level: 'warn',
          text: '接口限流(429): 已自动退避重试, 数据可能短暂停滞',
          key: 'api:429',
        })
        return
      }
      pushAlert({
        level: f.status >= 500 || f.status === 0 ? 'risk' : 'warn',
        text: `${f.method} ${f.path} 失败: ${f.message}`,
        key: `${f.method}:${f.path}:${f.status}`,
      })
    })
    return () => onApiFailure(null)
  }, [])
  /** 会话态(2026-09-20): 30s 刷新一次足够 —— 时段边界以分钟计, 不需要每秒 */
  const [session, setSession] = useState<SessionInfo>(() => sessionPhaseOf())
  useEffect(() => {
    const t = window.setInterval(() => setSession(sessionPhaseOf()), 30_000)
    return () => window.clearInterval(t)
  }, [])
  /** 焦点模式: 启动时从存储恢复(与命令面板里的开关同一套 key) */
  useEffect(() => {
    try {
      if (localStorage.getItem('sida_focus-mode') === '1') {
        document.documentElement.setAttribute('data-focus-mode', '1')
      }
    } catch {
      /* 隐私模式忽略 */
    }
  }, [])
  // 设计稿 v2.0 §4.2 可折叠侧边栏: 折叠态持久化到 localStorage
  const [standardCollapsed, setSidebarCollapsed] = useState(() => {
    try {
      const saved = localStorage.getItem('sida_sidebar_collapsed')
      if (saved === '1' || saved === '0') return saved === '1'   // 用户显式选择永远优先
      // P0-1(2026-09-18): **没表过态的**用户在行情终端页(个股/指数/板块工作台)默认折叠侧栏 ——
      // 铁律是"K 线是绝对主角(≥80% 屏宽)", 第一屏就该把宽度让给它; 展开一次即被记住。
      // L2-E/G8(2026-10-24): 窄屏(<1180)默认折叠侧栏 —— 此前没有宽度规则,
      // 1280 下"只剩图标"其实是 /stocks/ 那条规则命中(审计 G8 的 1280 描述已按源码更正)。
      if (window.innerWidth < 1180) return true
      return /^\/stocks\//.test(window.location.pathname)
    } catch { return false }
  })
  // 回放工作台独立保留展开选择，不覆盖其他页面的布局偏好。
  const [replayCollapsed, setReplayCollapsed] = useState(true)
  const replayRoute = location.pathname === '/time-machine'
  const sidebarCollapsed = replayRoute ? replayCollapsed : standardCollapsed
  const toggleSidebar = replayRoute ? () => setReplayCollapsed((v) => !v) : () => setSidebarCollapsed((c) => {
    try { localStorage.setItem('sida_sidebar_collapsed', c ? '0' : '1') } catch {}
    return !c
  })
  const [upgradeOpen, setUpgradeOpen] = useState(false)
  const [upgradeInfo, setUpgradeInfo] = useState<{ latest: string; url: string } | null>(null)
  const checkedUpdateRef = useRef(false)
  // 当前用户模块权限(导航过滤: 未授权模块隐藏入口; 拉取失败回退角色判断)
  const { permissions: myPerms, failed: permissionsFailed, retry: retryPermissions } = useMyPermissions(getToken())
  // 共享导航元数据(2026-11-07): 桌面/移动/命令面板/助理工作台共用同一个 viewer 与同一套判定,
  // 不再各自 if(isNavHiddenForXxx) —— 避免"桌面藏了、面板还能点进去"这类分叉。
  const viewer: NavViewer = { perms: myPerms, role: getJwtRole(), guest: isGuestUser() }
  const desktopGroups = visibleNavGroups(viewer)
  const aiEntry = spotlightNavItem(viewer)
  const mobilePrimaryNav = mobileNavItems('primary', viewer)
  const mobileMoreNav = mobileNavItems('more', viewer)
  const repoUrl = 'https://github.com/xiaoze-hub/Stock-Intelligent-Data-Analytics'

  useEffect(() => {
    appApi.version()
      .then(data => setVersion(String(data?.version || '').replace(/^v/i, '')))
      .catch(() => {})
  }, [])

  useEffect(() => {
    if (checkedUpdateRef.current) return
    if (!isAuthenticated()) return
    const current = String(version || '').trim()
    if (!current || current === 'dev') return
    checkedUpdateRef.current = true

    fetchAPI<any>('/settings/update-check')
      .then((res) => {
        const latest = String(res?.latest_version || '').trim()
        const shouldOpen = !!res?.update_available && !!latest
        if (!shouldOpen) return
        const dismissed = localStorage.getItem('sida_upgrade_dismissed_version') || ''
        if (dismissed === latest) return
        setUpgradeInfo({ latest, url: String(res?.release_url || 'https://github.com/xiaoze-hub/Stock-Intelligent-Data-Analytics/releases') })
        setUpgradeOpen(true)
      })
      .catch(() => {})
  }, [version])

  // ===== PC 快捷键(2026-08-12,增量功能,不影响现有交互) =====
  // 仅桌面端(>=768px)生效,移动端自动禁用;登录页不响应
  const navigate = useNavigate()
  const [hotkeysOpen, setHotkeysOpen] = useState(false)
  // 登录页守卫:登录态外不响应快捷键
  const runOnDesktop = (fn: () => void) => () => {
    if (location.pathname === '/login') return
    fn()
  }

  useHotkeys([
    {
      combo: 'mod+k',
      handler: runOnDesktop(() => setSearchOpen(true)),
    },
    { combo: 'mod+,', handler: runOnDesktop(() => navigate('/settings')) },
    // AI 数智参谋(2026-10-18, 设计稿 §9.4): ⌘/Ctrl+J 直达一级工作台
    { combo: 'mod+j', handler: runOnDesktop(() => navigate('/ai-copilot')) },
    // v2.0 §4.4 快捷键导航: g + {key} 序列, 6 主导航全覆盖.
    { sequence: ['g', 'd'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/')) },           // 驾驶舱 Dashboard
    { sequence: ['g', 'p'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/portfolio')) }, // 我的 Portfolio
    { sequence: ['g', 'm'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/quotes')) },  // 行情：当前账号持仓/关注
    { sequence: ['g', 'o'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/opportunities')) }, // 机会 Opportunities
    { sequence: ['g', 'r'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/reports')) },   // 投研 Reports (合并历史)
    { sequence: ['g', 'u'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/settings')) },  // 系统 User settings
    { sequence: ['g', 'n'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/notifications')) }, // 通知 Notifications
    { sequence: ['g', 's'], sequenceTimeout: 1500, handler: runOnDesktop(() => navigate('/shadow')) },    // 我的 shadow account
    { combo: '?', preventDefault: true, handler: runOnDesktop(() => setHotkeysOpen(true)) },
  ])

  // 路由切换统一关掉遗留弹层（2026-10-24, Lane B）：多标签页保活下页面不卸载，
  // 弹窗留在 body portal 里会遮住新页面（实例：提醒规则弹窗 → 切 /admin 仍覆盖整页）。
  useEffect(() => {
    closeOpenDialogs()
  }, [location.pathname, location.search])

  // 登录页面不显示导航
  if (location.pathname === '/login') {
    return (
      <Suspense fallback={<PageFallback />}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
        </Routes>
      </Suspense>
    )
  }

  // /developers 公开可访问(任务 2.1): 未登录时独立渲染(无侧栏/底栏),
  // 已登录时落入下方正常壳层(侧栏「系统」组可见「开发者」入口)。
  if (location.pathname === '/developers' && !isAuthenticated()) {
    return (
      <div className="min-h-screen bg-background">
        <Suspense fallback={<PageFallback />}>
          <Routes>
            <Route path="/developers" element={<DevelopersPage />} />
          </Routes>
        </Suspense>
      </div>
    )
  }

  // /terms 公开可访问(合规, 2026-09-16): 未登录注册/落地页可直接阅读协议
  if (location.pathname === '/terms' && !isAuthenticated()) {
    return (
      <div className="min-h-screen bg-background">
        <Suspense fallback={<PageFallback />}>
          <Routes>
            <Route path="/terms" element={<TermsPage />} />
          </Routes>
        </Suspense>
      </div>
    )
  }

  // /tiers 公开可访问(P2-4, 2026-09-18): 档位对比是**公开面**, 未登录也能看,
  // 转化路径 = 注册(1 步) → 申请 Pro(2 步)。
  if (location.pathname === '/tiers' && !isAuthenticated()) {
    return (
      <div className="min-h-screen bg-background">
        <Suspense fallback={<PageFallback />}>
          <Routes>
            <Route path="/tiers" element={<TiersPage />} />
          </Routes>
        </Suspense>
      </div>
    )
  }

  return (
    <RequireAuth
      identity={identity}
      landing={
        <Suspense fallback={<PageFallback />}>
          <LandingPage />
        </Suspense>
      }
    >
    <PermissionLoadContext.Provider value={{ failed: permissionsFailed, retry: retryPermissions }}>
    <SystemStatusProvider enabled={getJwtRole() === 'owner'}>
    <AssistantWorkspaceProvider enabled={isNavItemVisible({ perm: 'view_quotes' }, viewer)}>
    <div className="min-h-screen relative overflow-x-clip bg-background pb-[calc(4rem+var(--disclaimer-h,0px))] md:pb-[var(--disclaimer-h,0px)]">
      <BrowserNotificationBridge />
      {/* Desktop Sidebar (设计稿 v2.0 §4.2: 6 项主导航可折叠侧边栏, 交易线顶/研究线中/系统沉底) */}
      <aside data-shell-aside className={`fixed inset-y-0 left-0 z-50 hidden md:flex flex-col border-r border-border bg-card transition-[width] duration-200 ${sidebarCollapsed ? 'w-16' : 'w-60'}`}>
        {/* Logo + 折叠按钮 */}
        <div className={`flex items-center gap-2 h-14 border-b border-border shrink-0 ${sidebarCollapsed ? 'justify-center px-0' : 'px-3'}`}>
          <NavLink to="/" className={`${sidebarCollapsed ? 'hidden' : 'flex'} items-center gap-2.5 min-w-0 flex-1`}>
            <div className="w-8 h-8 rounded-xl bg-primary flex items-center justify-center shadow-sm shrink-0">
              <BrandMark className="w-4 h-4 text-primary-foreground" />
            </div>
            {!sidebarCollapsed && (
              <>
                <span className="text-[16px] font-bold text-foreground truncate">数智分析</span>
                {version && <span className="text-[12px] text-muted-foreground font-normal shrink-0">v{version}</span>}
                {isDemoUser() && (
                  <span className="shrink-0 rounded-md bg-amber-500/15 px-1.5 py-0.5 text-[12px] font-medium text-amber-600" title="演示账号为只读浏览模式">演示</span>
                )}
              </>
            )}
          </NavLink>
          <button
            onClick={toggleSidebar}
            className="ui-icon-button"
            aria-label={sidebarCollapsed ? '展开侧边栏' : '折叠侧边栏'}
            title={sidebarCollapsed ? '展开侧边栏' : '折叠侧边栏'}
          >
            {sidebarCollapsed ? <PanelLeftOpen className="w-4 h-4" /> : <PanelLeftClose className="w-4 h-4" />}
          </button>
        </div>

        {/* 6 项主导航 */}
        <nav aria-label="主导航" className="scrollbar flex-1 overflow-y-auto px-3 py-4">
          {/* AI 数智参谋: 独立高亮卡(设计稿 §9.3 方案 A —— 不进分组, 组数仍 6)。
              AI 是产品第一心智, 塞进「机会」组会变成第 4 个子项 = 等于没做入口。 */}
          {(() => {
            const ai = aiEntry
            if (!ai) return null
            const label = t(ai.labelKey)
            const active = isNavItemActive(ai.to, location.pathname)
            return (
              <NavLink
                to={ai.to}
                title={label}
                data-testid="nav-ai-copilot"
                aria-current={active ? 'page' : undefined}
                className={`ai-tool-entry mb-4 flex min-h-16 items-center gap-2.5 rounded-xl px-3 py-3 transition-colors ${
                  sidebarCollapsed ? 'justify-center px-0' : ''
                } ${
                  active
                    ? 'bg-s3 text-foreground hover:bg-s2'
                    : 'bg-card text-foreground hover:bg-s2'
                }`}
              >
                <AssistantAvatar size={sidebarCollapsed ? 32 : 44} />
                {!sidebarCollapsed && (
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[14px] font-semibold">{label}</span>
                    <span className="mt-0.5 block truncate text-[12px] opacity-80">
                      点击开始技术分析
                    </span>
                  </span>
                )}{!sidebarCollapsed && <ArrowRight className="h-4 w-4 shrink-0" aria-hidden="true" />}
              </NavLink>
            )
          })()}
          {desktopGroups.map((group) => {
            const items = group.items
            if (items.length === 0) return null
            return (
              <div key={group.key} className="mb-3 last:mb-0">
                {!sidebarCollapsed && <div className="px-2 pb-1 text-[12px] font-medium tracking-wide text-muted-foreground">{t(group.labelKey)}</div>}
                <div className="space-y-0.5">
                  {items.map(({ to, icon: Icon, labelKey }) => {
                    const isActive = isNavItemActive(to, location.pathname)
                    const label = t(labelKey)
                    return (
                      <NavLink
                        key={to}
                        to={to}
                        title={sidebarCollapsed ? label : undefined}
                        aria-current={isActive ? 'page' : undefined}
                        className={`nav-item ${
                          sidebarCollapsed ? 'justify-center px-0 py-2' : 'px-2.5 py-2'
                        } ${
                          isActive
                            ? 'bg-s3 text-accent-foreground'
                            : 'text-muted-foreground hover:text-foreground hover:bg-accent'
                        }`}
                      >
                        <Icon className={`w-4 h-4 shrink-0 ${isActive ? 'text-primary' : ''}`} />
                        {!sidebarCollapsed && <span className="truncate" title={label}>{label}</span>}
                      </NavLink>
                    )
                  })}
                </div>
              </div>
            )
          })}
        </nav>

        {/* B1 (2026-09-12, 借鉴 TSP): 数据能力常驻一行 —— 降级/缺源要一眼看得见 */}
        <CapabilityPill collapsed={sidebarCollapsed} />

        {/* 底部: GitHub + 日志 + 通知 + 头像 */}
        <div className={`border-t border-border p-2 shrink-0 flex ${sidebarCollapsed ? 'flex-col items-center gap-1' : 'flex-row items-center justify-between'}`}>
          <div data-sidebar-tools className={`flex items-center ${sidebarCollapsed ? 'flex-col gap-1' : 'gap-0.5'}`}>
            <button type="button" onClick={toggleTheme} className="ui-icon-button" aria-label={theme === 'dark' ? '切换浅色模式' : '切换深色模式'} title={theme === 'dark' ? '切换浅色模式' : '切换深色模式'}>
              {theme === 'dark' ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            </button>
            <button
              onClick={() => window.open(repoUrl, '_blank', 'noopener,noreferrer')}
              className="w-8 h-8 rounded-lg flex items-center justify-center text-muted-foreground hover:text-foreground hover:bg-accent transition-colors"
              title="GitHub 项目"
            >
              <GithubMark className="w-4 h-4" />
            </button>
            <button
              onClick={() => setLogsOpen(true)}
              className="w-8 h-8 rounded-lg flex items-center justify-center text-muted-foreground hover:text-foreground hover:bg-accent transition-colors"
              title="查看日志"
            >
              <ScrollText className="w-4 h-4" />
            </button>
            <NotificationBell size="sm" placement="sidebar" />
          </div>
          <AccountMenu
            navItems={[]}
            mode={mode}
            onSetMode={setMode}
            onOpenSelfCheck={() => navigate('/system/status')}
            placement={sidebarCollapsed ? 'right' : 'up'}
          />
        </div>
      </aside>

      {/* Mobile Top Bar */}
      <div data-mobile-header className="sticky top-0 z-50 px-4 pt-[max(0.75rem,env(safe-area-inset-top))] pb-2 md:hidden">
        <header className="card px-4">
          <div className="h-12 flex items-center justify-between">
            <NavLink to="/" className="flex shrink-0 items-center gap-2 group">
              <div className="w-7 h-7 rounded-xl bg-primary flex items-center justify-center shadow-sm">
                <BrandMark className="w-3.5 h-3.5 text-primary-foreground" />
              </div>
              <span className="whitespace-nowrap text-[14px] font-bold text-foreground">数智分析</span>
              {version && <span className="hidden whitespace-nowrap text-[12px] text-muted-foreground font-normal sm:inline">v{version}</span>}
            </NavLink>
            <div className="hidden items-center gap-2 min-[420px]:flex">
              {/* 会话态(2026-09-20): 只允许顶栏极轻指示, 禁止整页染色 */}
              <SessionPhaseChip info={session} />
              <button
                type="button"
                data-focus-chip
                onClick={() => {
                  document.documentElement.setAttribute('data-focus-mode', '0')
                  localStorage.setItem('sida_focus-mode', '0')
                }}
                className="items-center gap-1 rounded border border-border px-1.5 text-[12px] text-muted-foreground"
                title="焦点模式已开启(点击退出)"
              >
                焦点模式
              </button>
            </div>
            <div className="card-surface flex items-center gap-1.5 px-1.5 py-1 rounded-xl bg-s2 ">
              <button
                onClick={() => window.open(repoUrl, '_blank', 'noopener,noreferrer')}
                className="hidden w-8 h-8 rounded-xl items-center sm:flex justify-center text-muted-foreground hover:text-foreground hover:bg-background transition-colors"
                title="GitHub 项目"
              >
                <GithubMark className="w-4 h-4" />
              </button>
              <button
                onClick={() => setLogsOpen(true)}
                className="hidden w-8 h-8 rounded-xl items-center sm:flex justify-center text-muted-foreground hover:text-foreground hover:bg-background transition-colors"
                title="查看日志"
              >
                <ScrollText className="w-4 h-4" />
              </button>
              <BrowserFullscreenButton />
              <NotificationBell size="sm" />
              <AccountMenu
                size="sm"
                navItems={mobileMoreNav.map((n) => ({ to: n.to, icon: n.icon, label: t(n.labelKey) }))}
                mode={mode}
                onSetMode={setMode}
                onOpenSelfCheck={() => navigate('/system/status')}
              />
            </div>
          </div>
        </header>
      </div>

      {/* Mobile Bottom Nav */}
      <nav data-mobile-navigation className="fixed bottom-0 left-0 right-0 z-50 md:hidden bg-card border-t border-border px-2 pb-[env(safe-area-inset-bottom)]">
        <div className="flex items-center justify-around h-14">
          {mobilePrimaryNav.map(({ to, icon: Icon, labelKey }) => {
            const isActive = isNavItemActive(to, location.pathname)
            return (
              <NavLink
                key={to}
                to={to}
                className={`flex flex-col items-center justify-center gap-0.5 px-2 py-1.5 rounded-xl transition-[background-color,color,box-shadow] min-w-[56px] min-h-[44px] ${
                  isActive
                    ? 'text-primary bg-s3'
                    : 'text-muted-foreground hover:bg-s2'
                }`}
              >
                <Icon className="w-5 h-5" />
                <span className="text-[12px] font-medium">{t(labelKey)}</span>
              </NavLink>
            )
          })}
        </div>
      </nav>

      {/* Content */}
      <a href="#workspace-content" className="skip-link">跳到主要内容</a>
      <main id="workspace-content" tabIndex={-1} data-shell-main className={`px-4 md:px-6 py-4 md:py-5 w-full ${sidebarCollapsed ? 'md:pl-20' : 'md:pl-64'}`}>
        {/* 页签式工作台(Tab Shell, 2026-10-15): 内容区**最顶部**是页签栏, 下面才是内容。
            页签集在 Routes **外层**持有 ⇒ 关页签只关那一个功能页, 首页常驻, 永不"全关掉"。
            真 keep-alive(2026-10-15): 每个页签一个常驻面板(同时挂载/隐藏不卸), 见 WorkspaceTabShell。
            `header` 里的壳层(如顶栏源心跳条)只渲染一次, 不随页签复制。 */}
        <WorkspaceTabShell header={
          <div data-workspace-status className="mb-4 grid min-w-0 gap-2 md:grid-cols-[auto_minmax(0,1fr)] md:items-center md:gap-4">
            <div className="flex flex-wrap items-center gap-2">
              <SystemStatusIndicator />
              <SourceHeartbeat />
              {isNavItemVisible({ perm: 'edit_portfolio' }, viewer) && <Button variant="ghost" size="sm" data-testid="quick-portfolio" onClick={() => {
                navigate('/portfolio?view=positions')
                window.dispatchEvent(new Event('sida:portfolio-positions'))
              }}><List className="h-4 w-4" />我的持仓</Button>}
            </div>
            <Disclaimer />
          </div>
        }>
        {/* C1 (2026-09-10): 顶部源心跳条 — 每源质量分色段 + 悬停 EWMA/成功率读数(经 header 传入) */}
        <Suspense fallback={<PageFallback />}>
          <AppErrorBoundary
            onError={(error) =>
              reportFrontendError(`ErrorBoundary: ${error.name}`, error.message, error.stack)
            }
          >
            <Routes>

              <Route path="/" element={<DashboardPage myPerms={myPerms} />} />
              <Route path="/opportunities" element={<PermGuard perm="view_opportunities" myPerms={myPerms}><OpportunitiesPage /></PermGuard>} />
              <Route path="/auction" element={<PermGuard perm="view_opportunities" myPerms={myPerms}><WorkbenchDestination><AuctionPage /></WorkbenchDestination></PermGuard>} />
              {/* AI 数智参谋一级工作台(2026-10-18): 登录 + view_quotes 即可进(与 /stocks/:symbol 同档) */}
              <Route path="/ai-copilot" element={<PermGuard perm="view_quotes" myPerms={myPerms}><WorkbenchDestination><AssistantPageHost /></WorkbenchDestination></PermGuard>} />
              <Route path="/copilot-governance" element={<PermGuard perm="view_quotes" myPerms={myPerms}><CopilotGovernancePage /></PermGuard>} />
              {/* 参谋任务列表(2026-10-25): 只读, 与治理看板同档权限(view_quotes) */}
              <Route path="/copilot/runs" element={<PermGuard perm="view_quotes" myPerms={myPerms}><CopilotRunsPage /></PermGuard>} />
              <Route path="/copilot/experiments" element={<PermGuard perm="view_quotes" myPerms={myPerms}><ExperimentsPage /></PermGuard>} />
              <Route path="/copilot/agents" element={<PermGuard perm="view_quotes" myPerms={myPerms}><AgentCatalogPage /></PermGuard>} />
              <Route path="/copilot/tools" element={<PermGuard perm="view_quotes" myPerms={myPerms}><ToolCatalogPage /></PermGuard>} />
              <Route path="/copilot/proposals" element={<PermGuard perm="view_quotes" myPerms={myPerms}><ProposalsPage /></PermGuard>} />
              <Route path="/copilot/parallel" element={<PermGuard perm="view_quotes" myPerms={myPerms}><ParallelDiagnosisPage /></PermGuard>} />
              {/* 单轮证据卡(2026-10-25): 详情页, 同档权限 */}
              <Route path="/copilot/runs/:runId" element={<PermGuard perm="view_quotes" myPerms={myPerms}><CopilotRunDetailPage /></PermGuard>} />
              {/* v0.4.52 P1-B: 暗盘资金 TOP 榜(thsdk DDE 真实主力资金流; view_dark 权限) */}
              <Route path="/funds" element={<PermGuard anyOf={['view_dark', 'view_forecast']} myPerms={myPerms}><MainFundsHubPage myPerms={myPerms} isOwner={() => getJwtRole() === 'owner'} /></PermGuard>} />
              <Route path="/market-watch" element={<WorkbenchDestination><MarketWatchHubPage myPerms={myPerms} /></WorkbenchDestination>} />
              <Route path="/market-mood" element={<PermGuard perm="view_quotes" myPerms={myPerms}><MarketMoodHubPage myPerms={myPerms} /></PermGuard>} />
              {/* 分指数恐贪(2026-12-04): 独立深链；入口仍在 /market-mood 第三视图 */}
              <Route path="/fear-greed" element={<PermGuard perm="view_quotes" myPerms={myPerms}><MarketFearGreedPage /></PermGuard>} />
              <Route path="/dark-fund-top" element={<PermGuard perm="view_dark" myPerms={myPerms}><LegacyTabRedirect to="/funds?tab=dark" /></PermGuard>} />
              <Route path="/war-report" element={<PermGuard perm="view_forecast" myPerms={myPerms}><LegacyTabRedirect to="/funds?tab=war" /></PermGuard>} />
              {/* 连板晋级树(创新 1, 2026-10-24): 盘后复盘三池, 行情统计非 pro 专属 → view_quotes */}
              <Route path="/replay-tree" element={<PermGuard perm="view_quotes" myPerms={myPerms}><WorkbenchDestination><ReplayTreePage /></WorkbenchDestination></PermGuard>} />
              {/* 龙虎榜独立工作区(2026-11-09): archive 只读, 与行情同档(view_quotes) */}
              <Route path="/lhb" element={<PermGuard perm="view_quotes" myPerms={myPerms}><LhbBoardPage /></PermGuard>} />
              <Route path="/national-team" element={<PermGuard perm="view_quotes" myPerms={myPerms}><NationalTeamPage /></PermGuard>} />
              {/* 个股工作台三合一(Task 2, 2026-09-13): 行情页/盘口页退役 →
                  旧路由 redirect 到 /stocks/:symbol(工作台), 内容并入「盘口资金/预测」等标签 */}
              <Route path="/forecast" element={<LegacyForecastRedirect />} />
              <Route path="/quote" element={<LegacyForecastRedirect />} />
              <Route path="/quote/:symbol" element={<LegacyQuoteSymbolRedirect />} />
              <Route path="/l2" element={<LegacyL2Redirect />} />
              {/* P1-1: 板块热力图(view_heatmap 权限) */}
              <Route path="/heatmap" element={<PermGuard perm="view_heatmap" myPerms={myPerms}><WorkbenchDestination><HeatmapPage mayCreateObservation={Boolean(myPerms?.has('view_quotes'))} /></WorkbenchDestination></PermGuard>} />
              <Route path="/indexes" element={<PermGuard perm="view_quotes" myPerms={myPerms}><IndexesPage /></PermGuard>} />
              {/* 口径对照(2026-09-18): 三套主力资金口径并排, 消歧不合并(pro 档) */}
              <Route path="/caliber-compare" element={<PermGuard perm="view_forecast" myPerms={myPerms}><CaliberComparePage /></PermGuard>} />
              {/* 决策账本(2026-09-18): 登录即可看 —— 后端 /api/decisions/* 也只要求登录 */}
              <Route path="/decision-ledger" element={<WorkbenchDestination><DecisionLedgerPage showResearch={Boolean(myPerms?.has('view_heatmap') && myPerms.has('view_quotes'))} /></WorkbenchDestination>} />
              {/* P3b 决策时光机：与决策账本同一权限档（view_quotes），深链 ?symbol=&as_of=&task= 可分享 */}
              <Route path="/time-machine" element={<PermGuard perm="view_quotes" myPerms={myPerms}><DecisionTimeMachinePage /></PermGuard>} />
              <Route path="/theme-mood" element={<PermGuard perm="view_quotes" myPerms={myPerms}><ThemeMoodPage /></PermGuard>} />
              {/* 个股工作台三合一(Task 2, 2026-09-13): 指数/板块详情并入工作台
                  (同路由内切 ?type=index|board); 正文由 Task 7 抽成 IndexBody/BoardBody */}
              <Route path="/index/:symbol" element={<LegacyIndexRedirect type="index" />} />
              <Route path="/boards/:blockCode" element={<LegacyIndexRedirect type="board" />} />
              <Route path="/portfolio" element={<PermGuard perm="edit_portfolio" myPerms={myPerms}><StocksPage /></PermGuard>} />
              <Route path="/quotes" element={<PermGuard perm="view_quotes" myPerms={myPerms}><QuoteEntryPage /></PermGuard>} />
              <Route path="/stocks/:symbol" element={<PermGuard perm="view_quotes" myPerms={myPerms}><StockWorkbenchPage /></PermGuard>} />
              {/* §4.3: Agent + 数据源 → /system 二级页 */}
              <Route path="/system/status" element={<SystemStatusPage />} />
              <Route path="/system" element={<SystemPage myPerms={myPerms} isOwner={() => getJwtRole() === 'owner'} />} />
              {/* §4.3 补齐: 历史并入报告(投研内"历史Tab"), 都是研究产出。
                  权限粒度对齐原路由: reports Tab=view_reports(Tab级过滤), history 原本无守卫。
                  路由级不再套 PermGuard, 避免只有 history 权限的用户被整页拦住。 */}
              <Route path="/reports" element={<WorkbenchDestination><ReportsHubPage myPerms={myPerms} isOwner={() => getJwtRole() === 'owner'} /></WorkbenchDestination>} />
              {/* §4.3 补齐: 模拟盘并入影子(我的内"模拟Tab"), 都是模拟资金。
                  权限粒度对齐原路由: shadow=manage_shadow / paper=manage_paper_trading,
                  均为 Tab 级过滤 —— 只有模拟盘权限的用户仍能从 /paper-trading 进入。 */}
              <Route path="/shadow" element={<ShadowHubPage myPerms={myPerms} isOwner={() => getJwtRole() === 'owner'} />} />
              {/* §4.3 补齐: 提醒并入通知(通知内"提醒Tab"), 提醒是通知一种 */}
              <Route path="/notifications" element={<NotificationsHubPage myPerms={myPerms} isOwner={() => getJwtRole() === 'owner'} />} />
              <Route path="/profile" element={<ProfilePage />} />
              {/* API Key 控制台(2026-09-16): 个人中心组 */}
              <Route path="/api-keys" element={<ApiKeysPage />} />
              {/* §4.3: 审计 + 帮助 → /settings 页签 */}
              <Route path="/settings" element={<SettingsHubPage myPerms={myPerms} isOwner={() => getJwtRole() === 'owner'} />} />
              {/* 开发者文档: 已登录走正常壳层; 未登录已在上方 early-return 公开渲染 */}
              <Route path="/developers" element={<DevelopersPage />} />
              {/* 用户协议/隐私政策(合规, 2026-09-16): 已登录也可从设置等处回看 */}
              <Route path="/terms" element={<TermsPage />} />
              <Route path="/tiers" element={<TiersPage />} />
              <Route path="/factor-ic" element={<FactorICPage />} />
              <Route path="/etf-watch" element={<EtfWatchPage />} />
              {/* Admin 管理后台(2026-09-16): PermGuard(manage_users) + 后端 require_owner 双重 */}
              <Route path="/admin" element={<PermGuard perm="manage_users" myPerms={myPerms}><AdminPage /></PermGuard>} />
              {/* 商业漏斗与成本(P4a): owner-only 看板, 与 /admin 同一权限点 */}
              <Route path="/admin/commercial" element={<PermGuard perm="manage_users" myPerms={myPerms}><CommercialFunnelPage /></PermGuard>} />
              {/* 安全审计 2026-09-15: /analysis 详情页原本无权限守卫, 补 PermGuard */}
              <Route path="/analysis/:symbol/:date" element={<PermGuard perm="view_reports" myPerms={myPerms}><AnalysisDetailPage /></PermGuard>} />
              {/* 老 URL 兼容(§4.3 收纳 / 个股工作台三合一): 静态别名由 LEGACY_ALIASES 生成,
                  清单在 lib/navigation.ts; 目标路由由 tests/lib/navigation.test.ts 逐一核对。
                  动态别名(/forecast /quote /quote/:symbol /l2 /index/:symbol /boards/:blockCode)
                  需读参数, 仍由上方专用组件处理。 */}
              {LEGACY_ALIASES.filter((a) => a.kind === 'static').map((a) => (
                <Route key={a.from} path={a.from} element={<LegacyTabRedirect to={a.to} />} />
              ))}
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </AppErrorBoundary>

        </Suspense>
        </WorkspaceTabShell>
      </main>
      <ChatWidget />
      <CommandPalette open={searchOpen} onClose={() => setSearchOpen(false)} myPerms={myPerms} />
      <LogsModal open={logsOpen} onOpenChange={setLogsOpen} />
      <Dialog open={upgradeOpen} onOpenChange={setUpgradeOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>发现新版本</DialogTitle>
            <DialogDescription>
              当前版本 v{version}，可升级到 v{upgradeInfo?.latest}。
            </DialogDescription>
          </DialogHeader>
          <div className="text-[12px] text-muted-foreground">
            建议升级以获取最新功能和修复。
          </div>
          <div className="flex items-center justify-end gap-2">
            <Button
              variant="secondary"
              onClick={() => {
                if (upgradeInfo?.latest) localStorage.setItem('sida_upgrade_dismissed_version', upgradeInfo.latest)
                setUpgradeOpen(false)
              }}
            >
              稍后提醒
            </Button>
            <Button
              onClick={() => {
                const url = upgradeInfo?.url || 'https://github.com/xiaoze-hub/Stock-Intelligent-Data-Analytics/releases'
                window.open(url, '_blank', 'noopener,noreferrer')
              }}
            >
              去升级
            </Button>
          </div>
        </DialogContent>
      </Dialog>
      {/* 快捷键帮助(2026-08-12):按 ? 打开 */}
      <Dialog open={hotkeysOpen} onOpenChange={setHotkeysOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>键盘快捷键</DialogTitle>
            <DialogDescription>仅桌面端生效,移动端自动禁用。</DialogDescription>
          </DialogHeader>
          <div className="space-y-2.5 text-[14px]">
            {[
              { desc: '打开日志(搜索占位)', keys: ['⌘/Ctrl', 'K'] },
              { desc: '跳转设置', keys: ['⌘/Ctrl', ','] },
              { desc: '跳转首页', keys: ['G', 'D'] },
              { desc: '跳转持仓', keys: ['G', 'P'] },
              { desc: '显示本帮助', keys: ['?'] },
            ].map(row => (
              <div key={row.desc} className="flex items-center justify-between gap-4">
                <span className="text-muted-foreground">{row.desc}</span>
                <span className="flex items-center gap-1 shrink-0">
                  {row.keys.map(k => (
                    <kbd
                      key={k}
                      className="px-1.5 py-0.5 rounded-md bg-accent border border-border text-[12px] font-medium text-foreground"
                    >
                      {k}
                    </kbd>
                  ))}
                </span>
              </div>
            ))}
          </div>
        </DialogContent>
      </Dialog>
    </div>
    </AssistantWorkspaceProvider>
    </SystemStatusProvider>
    </PermissionLoadContext.Provider>
    </RequireAuth>
  )
}

export default App
