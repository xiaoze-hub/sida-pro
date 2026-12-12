import { useApiQuery } from '@/hooks/useApiQuery'

/** 后端 `market_fact_readiness` 的响应子集（2026-12-12 P0b）。 */
export type MarketFactStatus =
  | 'available'
  | 'missing'
  | 'partial'
  | 'unknown'
  | 'delayed_disclosure'
  | 'stale'

export interface MarketFactItem {
  dataset: string
  label: string
  status: MarketFactStatus
  status_label: string
  reason: string
  decision_allowed: boolean
  trade_date: string | null
  source: string
  caliber: string
  collected_at: string | null
  visible_at: string | null
  coverage: {
    valid: number | null
    expected: number | null
    ratio: number | null
    basis: string
  }
  revision: number | null
  latest_revision: number | null
  disclosure: string
  disclosure_note: string
  failure: Record<string, unknown> | null
  evidence: Record<string, unknown>
}

export interface MarketFactReadinessReport {
  contract: string
  as_of: string
  purpose: string
  target_date: string
  datasets: Record<string, MarketFactItem>
  decision: {
    purpose: string
    allowed: boolean
    required: string[]
    blocking: { dataset: string; status: string; reason: string }[]
    note?: string
  }
}

export type MarketFactPurpose = 'display' | 'market_overview' | 'derivatives' | 'leverage'

/**
 * 行情事实快照就绪（市场级、只读）。60s 轮询，与后端判定同一契约。
 * 请求失败时 `report=null`：调用方必须按「未知」展示，不得回退成「看起来有数据」。
 */
export function useMarketFactReadiness(purpose: MarketFactPurpose = 'market_overview') {
  const query = useApiQuery<MarketFactReadinessReport>(
    ['market-facts-readiness', purpose],
    `/api/market-facts/readiness?purpose=${purpose}`,
    { refetchInterval: 60_000, staleTime: 30_000 },
  )
  return { report: query.data ?? null, loading: query.isLoading, error: query.isError }
}
