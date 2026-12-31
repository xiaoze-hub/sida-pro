/** 并行诊断接口（工作台·多子 run）。走 fetchAPI，自带 /api 前缀。 */
import { fetchAPI } from '@sida/api'

export interface ParallelChild {
  run_id: string
  recipe_id: string | null
  status: string
  tool_calls: number | null
  elapsed_ms: number | null
  error: string | null
  question: string
  fact_pack_id?: string | null
  as_of?: string | null
  conversation_id?: number | null
  retryable?: boolean
}

export interface ParallelSummary {
  available: boolean
  reason: string
  children: ParallelChild[]
  count: number
  ok: number
  failed: number
  pending?: number
  tool_calls: number
  gaps: string[]
  fact_pack_id?: string | null
  as_of?: string | null
  missing?: string[]
  all_same_as_of?: boolean
}

export interface ParallelState {
  run_id: string
  status: string
  error: string | null
  created_at: string
  summary: ParallelSummary
  retryable?: boolean
  revision?: number
}

interface SubmittedParallel {
  run_id: string
  status: string
  count: number
}

export const submitParallel = (questions: string[], requestId: string) =>
  fetchAPI<SubmittedParallel>('/copilot/parallel', {
    method: 'POST',
    body: JSON.stringify({ items: questions.map(question => ({ question })), request_id: requestId }),
  })

export const retryParallel = (runId: string, revision: number) =>
  fetchAPI<SubmittedParallel>(`/copilot/parallel/${encodeURIComponent(runId)}/retry`, {
    method: 'POST',
    body: JSON.stringify({ revision }),
  })

export const getParallel = (runId: string, signal?: AbortSignal) =>
  fetchAPI<ParallelState>(`/copilot/parallel/${encodeURIComponent(runId)}`, { signal, cacheMode: 'reload' })
