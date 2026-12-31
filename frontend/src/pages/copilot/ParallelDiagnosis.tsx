import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Loader2, Play, RefreshCw } from 'lucide-react'
import { Button } from '@sida/base-ui/components/ui/button'
import { StatusChip } from '@sida/base-ui/components/ui/status-chip'
import { formatElapsed } from '@/components/copilot/ToolTimeline'
import PageHeader from '@/components/PageHeader'
import { getParallel, retryParallel, submitParallel } from '@/lib/copilot/parallel'
import type { ParallelState } from '@/lib/copilot/parallel'
import { publicDetail } from '@/lib/copilot/public-content'
import { recipeLabel } from '@/lib/copilot/recipe-label'

const MAX_ITEMS = 4
const POLL_MS = 3000
const LABELS: Record<string, string> = {
  queued: '排队中', running: '执行中', ok: '完成', partial: '部分完成',
  failed: '失败', error: '失败', degraded: '部分完成', cancelled: '已取消',
}
const TERMINAL = new Set(['ok', 'partial', 'failed', 'error', 'degraded', 'cancelled'])

export function splitQuestions(raw: string): string[] {
  return raw.split('\n').map(s => s.trim()).filter(Boolean)
}

function makeRequestId(): string {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  // 局域网 HTTP 下 randomUUID 不一定可用。
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  return Array.from(bytes, (b, i) => ([4, 6, 8, 10].includes(i) ? '-' : '') + b.toString(16).padStart(2, '0')).join('')
}

function NewDiagnosis({ onSubmitted }: { onSubmitted: (id: string) => void }) {
  const [raw, setRaw] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [feedback, setFeedback] = useState('')
  const lock = useRef(false)
  const attempt = useRef<{ body: string; key: string } | null>(null)
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const items = splitQuestions(raw)
  const tooMany = items.length > MAX_ITEMS
  const submit = async () => {
    if (lock.current || !items.length || tooMany) return
    lock.current = true
    setSubmitting(true)
    setFeedback('')
    try {
      const body = JSON.stringify(items)
      if (attempt.current?.body !== body) attempt.current = { body, key: makeRequestId() }
      const response = await submitParallel(items, attempt.current.key)
      if (!response.run_id) throw new Error('missing run')
      if (mounted.current) onSubmitted(response.run_id)
    } catch (error) {
      if (!mounted.current) return
      const status = (error as { status?: number } | null)?.status
      setFeedback(status === 429
        ? '当前运行任务较多，请稍后再试。'
        : '尚未确认是否提交成功。请先查看参谋任务，保留原问题重试会复用本次提交。')
    } finally {
      lock.current = false
      if (mounted.current) setSubmitting(false)
    }
  }

  return (
    <section className="card-surface rounded-xl bg-card p-4">
      <label className="block text-[14px] font-medium" htmlFor="parallel-input">子问题（一行一个，最多 {MAX_ITEMS} 个）</label>
      <textarea
        id="parallel-input"
        value={raw}
        disabled={submitting}
        onChange={e => { setRaw(e.target.value); setFeedback('') }}
        rows={5}
        placeholder={'分析 600111 的近期走势\n哪些风险值得跟踪？'}
        className="mt-2 w-full resize-y rounded-lg border border-input bg-s0 px-3 py-2 text-[16px] text-foreground sm:text-[14px]"
      />
      <div className="mt-2 flex flex-wrap items-center gap-3">
        <Button className="min-h-11" onClick={() => void submit()} disabled={submitting || !items.length || tooMany}>
          {submitting ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
          {submitting ? '提交中…' : feedback ? '重试提交' : '开始诊断'}
        </Button>
        <span className="tabular-nums text-[12px] text-muted-foreground">
          {items.length} / {MAX_ITEMS}{tooMany ? ' · 超出上限，请拆成多批' : ''}
        </span>
      </div>
      {feedback && <p role="alert" className="mt-2 text-[14px] text-role-risk">{feedback}</p>}
    </section>
  )
}

function Status({ status }: { status: string }) {
  const tone = status === 'ok' ? 'success' : TERMINAL.has(status) ? 'warning' : 'info'
  return <StatusChip tone={tone}>{Object.prototype.hasOwnProperty.call(LABELS, status) ? LABELS[status] : '未确认'}</StatusChip>
}

function timeLabel(value?: string | null): string | null {
  return value && /^\d{4}-\d{2}-\d{2}(?:[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?)?$/.test(value)
    ? value.replace('T', ' ').replace(/\.\d+/, '') : null
}

function DiagnosisRun({ runId, onNew }: { runId: string; onNew: () => void }) {
  const [state, setState] = useState<ParallelState | null>(null)
  const [problem, setProblem] = useState<'poll' | 'retry' | 'missing' | null>(null)
  const [refresh, setRefresh] = useState(0)
  const [reading, setReading] = useState(true)
  const [retrying, setRetrying] = useState(false)
  const retryLock = useRef(false)
  const summary = state?.summary
  const done = Boolean(state && TERMINAL.has(state.status))
  const reload = () => {
    setProblem(null)
    setReading(true)
    setRefresh(n => n + 1)
  }

  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined
    const read = async () => {
      try {
        const current = await getParallel(runId, controller.signal)
        if (controller.signal.aborted) return
        if (current.run_id !== runId || !current.summary || !Array.isArray(current.summary.children)
          || !Object.prototype.hasOwnProperty.call(LABELS, current.status)) throw new Error('invalid run response')
        setState(current)
        setProblem(null)
        if (!TERMINAL.has(current.status)) timer = window.setTimeout(() => void read(), POLL_MS)
      } catch (error) {
        if (!controller.signal.aborted) setProblem((error as { status?: number } | null)?.status === 404 ? 'missing' : 'poll')
      } finally {
        if (!controller.signal.aborted) setReading(false)
      }
    }
    void read()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [runId, refresh])

  const retry = async () => {
    if (!state?.retryable || state.revision == null || !done || retryLock.current || reading || problem) return
    retryLock.current = true
    setRetrying(true)
    try {
      await retryParallel(runId, state.revision)
      reload()
    } catch {
      // 回包丢失时，先 GET 对账。写操作仍由用户发起，重复的 revision 由服务端去重。
      setProblem('retry')
    } finally {
      retryLock.current = false
      setRetrying(false)
    }
  }

  const asOf = timeLabel(summary?.as_of)
  const missing = summary?.missing ?? []
  const status = state?.status === 'ok' && summary?.failed ? (summary.ok ? 'partial' : 'failed') : state?.status
  return (
    <>
      {problem && (
        <div role="alert" className="flex flex-wrap items-center gap-3 rounded-xl bg-card p-4 text-[14px]">
          <p className="min-w-0 flex-1 basis-56">
            {problem === 'missing' ? '找不到这次诊断，请在参谋任务中核对。'
              : problem === 'retry' ? '暂时无法确认重试结果，请先刷新任务状态。'
                : '进度读取中断，任务可能仍在运行。恢复查看不会重新提交。'}
            {state && ' 以下为上次读取的进度。'}
          </p>
          <Button variant="outline" className="min-h-11" onClick={reload}><RefreshCw className="h-4 w-4" />恢复查看</Button>
        </div>
      )}
      {reading && <p role="status" className="text-[14px] text-muted-foreground">正在读取诊断进度…</p>}
      {summary && status && (
        <>
          <section className="card-surface space-y-3 rounded-xl bg-card p-4">
            <div className="flex flex-wrap items-center gap-3 text-[14px] tabular-nums" aria-live="polite">
              <Status status={status} />
              <span>子任务 {summary.count}</span>
              <span>完成 {summary.ok}</span>
              <span>失败 {summary.failed}</span>
              {summary.pending != null && summary.pending > 0 && <span>待完成 {summary.pending}</span>}
              <span>工具调用 {summary.tool_calls ?? '--'} 次</span>
              {!done && !problem && <span className="text-[12px] text-muted-foreground">每 3 秒刷新</span>}
            </div>
            <p className="text-[12px] text-muted-foreground">
              {summary.fact_pack_id ? '共享快照已建立' : '暂无共享快照'}
              {asOf ? ` · 快照冻结于 ${asOf}` : ' · 冻结时间未确认'}
              {summary.fact_pack_id && summary.all_same_as_of && asOf ? ' · 已共用同一快照' : ' · 尚未确认快照一致'}
            </p>
            {missing.length > 0 && (
              <p className="break-words text-[14px] text-role-risk">
                快照缺失 {missing.length} 个标的 · {missing.map(s => /^[\dA-Z.-]{1,12}$/.test(s) ? s : '代码未确认').join('、')}
                。请新建诊断刷新行情，重试将沿用原快照。
              </p>
            )}
          </section>
          <section className="card-surface divide-y divide-border rounded-xl bg-card px-4">
            {!summary.children.length && <p className="py-4 text-[14px] text-muted-foreground">{done ? '未取得子任务结果' : '正在登记子任务…'}</p>}
            {summary.children.map((child, index) => (
              <article key={child.run_id || index} className="min-w-0 space-y-2 py-4">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h2 className="min-w-0 flex-1 basis-48 break-words text-[16px] font-semibold">{publicDetail(child.question) || `子问题 ${index + 1}`}</h2>
                  <Status status={child.status} />
                </div>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted-foreground">
                  <span>命中配方 · <span className="break-all text-foreground">{recipeLabel(child.recipe_id)}</span></span>
                  <span>工具调用 {child.tool_calls ?? '--'} 次</span>
                  <span>耗时 {child.elapsed_ms == null ? '--' : formatElapsed(child.elapsed_ms)}</span>
                  <span>{timeLabel(child.as_of) ? `快照冻结于 ${timeLabel(child.as_of)}` : '冻结时间未确认'}</span>
                  {child.conversation_id != null && Number.isSafeInteger(child.conversation_id) && child.conversation_id > 0 && (
                    <Link className="inline-flex min-h-11 items-center text-primary" to={`/ai-copilot?conversation_id=${child.conversation_id}`}>查看回答</Link>
                  )}
                  {child.run_id && <Link className="inline-flex min-h-11 items-center text-primary" to={`/copilot/runs/${encodeURIComponent(child.run_id)}`}>查看证据</Link>}
                </div>
              </article>
            ))}
          </section>
        </>
      )}
      {done && state && !problem && !reading && (
        <div className="flex flex-wrap items-center gap-3">
          {state.retryable && state.revision != null && (
            <Button className="min-h-11" onClick={() => void retry()} disabled={retrying}>
              {retrying ? '正在重试…' : '只重试未完成项'}
            </Button>
          )}
          <Button variant="outline" className="min-h-11" onClick={onNew} disabled={retrying}>新建诊断</Button>
        </div>
      )}
    </>
  )
}

export default function ParallelDiagnosis() {
  const [params, setParams] = useSearchParams()
  const runId = params.get('run')
  const select = (id?: string) => {
    const next = new URLSearchParams(params)
    if (id) next.set('run', id)
    else next.delete('run')
    setParams(next)
  }
  return (
    <div className="page-container flex min-w-0 flex-col gap-4">
      <PageHeader title="并行诊断"
        description="每次可提交 1 至 4 个子问题，分别记录执行过程和实际使用的配方。"
        actions={<Button asChild variant="ghost" className="min-h-11"><Link to="/copilot/runs">参谋任务</Link></Button>}
      />
      {runId
        ? <DiagnosisRun key={runId} runId={runId} onNew={() => select()} />
        : <NewDiagnosis onSubmitted={select} />}
    </div>
  )
}
