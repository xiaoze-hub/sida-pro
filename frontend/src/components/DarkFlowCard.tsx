import { useEffect, useState } from "react"
import { getIntentVariant, trackEvent, trackFirstEffective, type IntentVariant } from "@/lib/telemetry"

type DarkFlowData = {
  main_intent: string
  main_net: number
  dark_net: number
  outer_pct: number
  inner_pct: number
  mnemonic: { name: string; direction: string; text: string } | null
  divergence: boolean
}

export default function DarkFlowCard({ symbol }: { symbol: string }) {
  const [data, setData] = useState<DarkFlowData | null>(null)
  const [loading, setLoading] = useState(true)
  // P4a 主力意图价值实验：对照组只隐藏「解释层」（口诀 + 咨询 AI 入口），
  // 原始主力意图数值与内外盘照常展示 —— 信号与数据完全一致，实验只影响叙述。
  const [variant, setVariant] = useState<IntentVariant | null>(null)
  const [variantKnown, setVariantKnown] = useState(false)

  useEffect(() => {
    let cancelled = false
    getIntentVariant()
      .then(v => {
        if (cancelled) return
        setVariant(v)
        setVariantKnown(v !== null)
      })
      .catch(() => {
        if (!cancelled) setVariantKnown(false)
      })
    return () => { cancelled = true }
  }, [])

  useEffect(() => {
    let cancelled = false
    async function load() {
      try {
        const token = localStorage.getItem("token") || ""
        // P1(audit-20260915): symbol 必须 URL 编码, 防特殊字符截断查询
        const res = await fetch(`/api/dark-flow?symbol=${encodeURIComponent(symbol)}`, {
          headers: token ? { Authorization: `Bearer ${token}` } : {},
        })
        const j = await res.json()
        if (!cancelled && j?.code === 0) setData(j.data)
      } catch {}
      if (!cancelled) setLoading(false)
    }
    load()
    return () => { cancelled = true }
  }, [symbol])

  // 曝光/首次有效只在真的拿到主力意图数据后上报（不按请求数刷量）。
  useEffect(() => {
    if (!data?.main_intent) return
    const props = { variant: variant ?? 'unknown' }
    trackEvent('exposure', 'main_intent', props)
    trackFirstEffective('main_intent', props)
  }, [data?.main_intent, variant])

  if (loading) return <div className="card-surface rounded-lg p-3 animate-pulse h-24 bg-s2" />
  if (!data) return <div className="card-surface bg-card rounded-lg p-3 text-[14px] text-muted-foreground">暂无暗盘数据</div>

  const outer = data.outer_pct ?? 0
  const inner = data.inner_pct ?? 0
  const showNarrative = variant !== 'control'

  return (
    <div className="card-surface rounded-lg bg-card p-3 space-y-2">
      <div className="flex items-center justify-between">
        <span className="text-[14px] font-medium">主力意图</span>
        <span className="text-[14px] font-semibold">{data.main_intent || "--"}</span>
      </div>
      <div className="flex items-center gap-2 text-xs">
        <span className="text-stock-up">外盘 {outer.toFixed(1)}%</span>
        <div className="flex-1 h-1.5 rounded bg-muted overflow-hidden flex">
          <div className="bg-stock-up h-full" style={{ width: `${outer}%` }} />
          <div className="bg-stock-down h-full" style={{ width: `${inner}%` }} />
        </div>
        <span className="text-stock-down">内盘 {inner.toFixed(1)}%</span>
      </div>
      {showNarrative && data.mnemonic && (
        <div className="text-xs rounded bg-s2 px-2 py-1">
          <span className="font-medium">{data.mnemonic.name}</span>
          <span className="text-muted-foreground"> · {data.mnemonic.direction}</span>
          <span className="ml-1 text-muted-foreground">{data.mnemonic.text}</span>
        </div>
      )}
      {!variantKnown && (
        <div className="text-[12px] text-muted-foreground">解释层分组未知，按完整内容展示。</div>
      )}
      {!showNarrative && variantKnown && (
        <div className="text-[12px] rounded bg-s2 px-2 py-1 text-muted-foreground">
          价值实验对照组：仅显示原始数值（口诀解释与咨询入口本组不展示，信号与数据相同）。
        </div>
      )}
      {showNarrative && data.divergence && (
        <div className="card-surface rounded bg-amber-50 dark:bg-amber-950/30 px-2 py-1.5 flex items-center justify-between">
          <span className="text-xs text-amber-700 dark:text-amber-400">⚠️ 内外盘与主力意图背离</span>
          <button
            className="text-xs px-2 py-1 rounded bg-amber-500 text-white hover:bg-amber-600"
            onClick={() => {
              const q = `主力意图显示${data.main_intent}，但内外盘外${outer.toFixed(0)}%内${inner.toFixed(0)}%与之背离，怎么理解？`
              window.dispatchEvent(new CustomEvent("sida:ask-ai", { detail: { question: q, symbol } }))
            }}
          >
            咨询AI助手
          </button>
        </div>
      )}
    </div>
  )
}
