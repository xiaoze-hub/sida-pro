import { useCallback, useEffect, useRef, useState } from 'react'
import { fetchAPI } from '@sida/api'
import { safeFixed } from '@/lib/format'

type Snapshot = { digest: string; symbol: string; days: number; instrument: 'stock'; interval: '1d'; market: 'CN' }
type View = Snapshot & {
  proof: string; owner: string; revision: number; level: number; date: string; deadline: string
  prices: { close: number }; choice: string; registered: boolean
  source: string
  previous: null | { date: string; level: number; close: number; choice: string; deadline: string; status: string; reason: string; changed: boolean; close_delta: number }
}
type Saved = View & { choice: string; registered: boolean }
const CHOICES = ['adopt', 'reject', 'ignore', 'unknown'] as const
const LABEL: Record<string, string> = { adopt: '采纳', reject: '拒绝', ignore: '忽略', unknown: '未知' }
const STATUS: Record<string, string> = { open: '待核验', confirmed: '已确认', invalidated: '已失效', expired: '已到期', insufficient: '证据不足' }

/** 同图证据：事实（源/数据日/阈值）直出；选择与解释都要等真正落库后才说。 */
export function ChartDecision({ owner, snapshot, draw }: { owner: string; snapshot: Snapshot | null; draw: (level: number | null) => () => void }) {
  const [view, setView] = useState<Saved | null>(null)
  const [state, setState] = useState('')
  const [text, setText] = useState('')
  const [pending, setPending] = useState('')
  const busy = useRef(false)
  const seq = useRef(0)

  const load = useCallback(async (action: 'evidence' | 'choice', extra?: object) => {
    if (!owner || !snapshot) return
    const turn = ++seq.current
    try {
      const body = snapshot
      const data = await fetchAPI<View>(`/decisions/chart/${action}`, { method: 'POST', body: JSON.stringify({ ...body, ...extra }) })
      if (turn !== seq.current) return
      if (data.digest !== snapshot.digest || data.owner !== owner) { setView(null); setState('快照不匹配（账号或图已变），未上图'); return }
      setView(data); setState('')
    } catch (e) {
      if (turn === seq.current) setState(e instanceof Error ? e.message : '证据暂不可用')
    }
  }, [owner, snapshot])

  const choose = useCallback(async (choice: string) => {
    if (!view || busy.current || !view.registered && view.revision !== 0) return
    busy.current = true; setPending(choice)
    try { await load('choice', { choice, revision: view.revision, proof: view.proof }) } finally { busy.current = false; setPending('') }
  }, [view, load])

  const explain = useCallback(async () => {
    if (!view || busy.current || !snapshot) return
    busy.current = true; setPending('explain')
    try {
      const r = await fetchAPI<{ text: string }>('/decisions/chart/explain', { method: 'POST', body: JSON.stringify({ ...snapshot, proof: view.proof }) })
      setText(r.text); setState('')
    } catch (e) {
      setState(e instanceof Error ? e.message : '解释暂不可用')
    } finally { busy.current = false; setPending('') }
  }, [view, snapshot])

  useEffect(() => { void load('evidence') }, [load])
  useEffect(() => () => { seq.current++ }, [])
  useEffect(() => { if (view) return draw(view.level); return draw(null) }, [view, draw])

  if (!snapshot) return <p className="text-[12px] text-muted-foreground">该图不具备可核验的日线快照（仅股票日 K）</p>
  return (
    <section className="text-[12px]" aria-label="同图决策">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-semibold text-foreground">图上决策</span>
        {view ? (
          <>
            <span className="text-muted-foreground">{view.date} 收盘 <span className="tabular-nums text-foreground">{safeFixed(view.prices.close)}</span></span>
            <span className="text-muted-foreground">来源 {view.source === 'unknown' ? '未声明' : view.source}</span>
            <span className="text-muted-foreground">{view.deadline} 收盘 &gt; <span className="tabular-nums text-foreground">{safeFixed(view.level)}</span> 为突破（非成交）</span>
          </>
        ) : <span className="text-muted-foreground">{state || '读取中'}</span>}
        {view && Date.parse(view.date) < Date.now() - 5 * 864e5 ? <span className="text-amber-600">历史未验证</span> : null}
      </div>
      {view ? (
        <>
          <div className="mt-1 flex flex-wrap items-center gap-1">
            {CHOICES.map(c => (
              <button key={c} type="button" disabled={busy.current} onClick={() => void choose(c)}
                className={`row-hit rounded px-2 py-0.5 text-[12px] ${view.choice === c ? 'bg-s2 font-semibold text-foreground' : 'text-muted-foreground'}`}>
                {pending === c ? '提交中…' : LABEL[c]}
              </button>
            ))}
            <button type="button" onClick={() => void explain()} disabled={busy.current}
              className="row-hit ml-auto rounded px-2 py-0.5 text-[12px] text-muted-foreground">
              {pending === 'explain' ? '分析中…' : '反方复核'}
            </button>
          </div>
          <p className="mt-1 text-muted-foreground">
            当前：{LABEL[view.choice]} · {view.registered ? '已登记（选择不是成交）' : '未登记'}
            {view.previous ? ` · 较 ${view.previous.date} 阈值 ${view.previous.level === view.level ? '未变' : '已变'}，` +
              `收盘差 ${safeFixed(view.previous.close_delta)}，${view.previous.changed ? '证据已换' : '证据未变'}，` +
              `${STATUS[view.previous.status] || view.previous.status}` : ''}
          </p>
          {text ? <p className="mt-1 text-muted-foreground">{text}</p> : null}
        </>
      ) : null}
      {state && view ? <p className="mt-1 text-amber-600">{state}</p> : null}
    </section>
  )
}
