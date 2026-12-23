import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import { cn } from '@/lib/utils'

import { useMarketFactReadiness, type MarketFactItem, type MarketFactReadinessReport } from '@/hooks/useMarketFactReadiness'

/**
 * 行情事实快照就绪条（2026-12-12 P0b）。
 *
 * 目的：K线/宽度这类「图表下的数据」到底是不是当日、覆盖多少、什么时候可见，必须
 * 在图表旁一行说清；不可用时显式标红，禁止用旧数据冒充当日。
 *
 * 设计约束（AGENTS.md / UI_GUIDELINES）：一行 hairline 条、不套卡片、不压数据；
 * 数字用 12/14px 正文；状态色只用既有语义色。
 */

const TONE: Record<MarketFactItem['status'], 'success' | 'warning' | 'danger' | 'neutral'> = {
  available: 'success',
  partial: 'warning',
  stale: 'warning',
  delayed_disclosure: 'warning',
  missing: 'danger',
  unknown: 'danger',
}

const SHOWN: string[] = ['daily_k', 'breadth', 'index_futures', 'margin', 'etf_shares']

function coverageText(item: MarketFactItem): string {
  const { valid, expected, ratio } = item.coverage
  if (valid === null || expected === null) return ''
  const pct = ratio === null ? '--' : `${Math.round(ratio * 1000) / 10}%`
  return ` ${valid}/${expected}（${pct}）`
}

function tooltip(item: MarketFactItem): string {
  const parts = [
    `${item.label}：${item.status_label}（${item.reason}）`,
    item.trade_date ? `交易日 ${item.trade_date}` : '交易日未知',
    `来源 ${item.source}`,
    `口径 ${item.caliber}`,
    item.collected_at ? `采集 ${item.collected_at}` : '采集时间未知',
    item.visible_at ? `可见 ${item.visible_at}` : '可见时间未知',
    item.revision === null ? '修订未知' : `修订 ${item.revision}/${item.latest_revision ?? '?'}`,
    item.disclosure_note ? `披露 ${item.disclosure_note}` : '',
    `覆盖口径 ${item.coverage.basis || '未提供'}`,
  ]
  return parts.filter(Boolean).join(' · ')
}

export function MarketFactReadinessBarView({
  report,
  loading = false,
  error = false,
  className,
  compact = false,
}: {
  report: MarketFactReadinessReport | null
  loading?: boolean
  error?: boolean
  className?: string
  compact?: boolean
}) {
  if (error || (!loading && !report)) {
    return (
      <div className={cn('flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-border px-1 py-1.5 text-[12px] text-muted-foreground', className)}>
        <StatusChip tone="danger">市场级校验</StatusChip>
        <span>数据就绪状态读取失败（未知）</span>
        <span className="text-muted-foreground">— 不得据此把旧数据当当日数据</span>
      </div>
    )
  }

  const items = report
    ? SHOWN.map((name) => report.datasets[name]).filter((item): item is MarketFactItem => !!item)
    : []
  const decision = report?.decision
  const reasons: Record<string, string> = {
    no_batch_receipt: '未取得批次回执', source_failed: '数据源或批次校验失败',
    no_batch_ledger: '缺少批次记录', stale: '数据滞后',
  }
  const blockedLabel = decision && !decision.allowed
    ? decision.blocking.length
      ? decision.blocking.map((b) => `${b.dataset}（${b.reason}）`).join('、')
      : '无必要依赖'
    : ''

  return (
    <div className={cn('flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-border px-1 py-1.5 text-[12px] text-muted-foreground', className)}>
      <span className="font-medium text-foreground">市场级校验 · 与单票行情分开</span>
      {loading && !report ? <span>读取中…</span> : null}
      {items.map((item) => (
        <span key={item.dataset} className="inline-flex items-center gap-1" title={tooltip(item)}>
          <StatusChip tone={TONE[item.status]}>{item.label}</StatusChip>
          <span className="tabular-nums">
            {item.status_label}
            {compact ? '' : coverageText(item)}
            {!compact && item.trade_date ? ` · ${item.trade_date}` : ''}
          </span>
        </span>
      ))}
      {decision ? (
        decision.allowed ? (
          <span className="text-success">决策准入：市场概览所需数据齐全</span>
        ) : (
          <>
            <span className="text-destructive">决策准入：未放行 · {decision.blocking.map(b => {
              const item = report?.datasets[b.dataset]
              return `${item?.label || '必要数据'}：${reasons[b.reason] ?? item?.status_label ?? '未核验'}`
            }).join('、') || '依赖状态未知'}</span>
            <details className="min-w-0 break-words">
              <summary className="cursor-pointer">校验详情</summary>
              <div>{blockedLabel}</div>
              {decision.blocking.map(b => {
                const item = report?.datasets[b.dataset]
                return item ? <div key={b.dataset}>{tooltip(item)}</div> : null
              })}
            </details>
          </>
        )
      ) : null}
    </div>
  )
}

/** 页面用容器：自己取数，失败按「未知」展示。 */
export function MarketFactReadinessStrip({ className, compact }: { className?: string; compact?: boolean }) {
  const { report, loading, error } = useMarketFactReadiness('market_overview')
  return <MarketFactReadinessBarView report={report} loading={loading} error={error} className={className} compact={compact} />
}
