import { useEffect, useEffectEvent, useId, useImperativeHandle, useRef, useState, type Ref } from 'react'
import { Crosshair, Maximize, Pause, Play, SkipBack, SkipForward } from 'lucide-react'
import { Button } from '@sida/base-ui/components/ui/button'
import { formatElapsed } from '@/components/copilot/ToolTimeline'
import { publicDetail } from '@/lib/copilot/public-content'
import type { EvidenceStep } from '@/components/copilot/EvidenceCard'
import type { ReplayScene } from './run-replay-scene'

const SCENE_SIZE = 10
const PLAY_INTERVAL_MS = 1000

export interface RunReplayHandle {
  locate: (sequence: number) => void
}

interface Props {
  steps: readonly EvidenceStep[]
  navigationRef?: Ref<RunReplayHandle>
  onStepChange: (sequence: number) => void
}

export default function RunReplay({ steps, onStepChange, navigationRef }: Props) {
  const titleId = useId()
  const stepLabelId = useId()
  const host = useRef<HTMLDivElement>(null)
  const detailTitle = useRef<HTMLHeadingElement>(null)
  const sceneRef = useRef<ReplayScene | null>(null)
  const [sceneStatus, setSceneStatus] = useState<'loading' | 'ready' | 'unavailable'>('loading')
  const [cursor, setIndex] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [focused, setFocused] = useState(false)
  const index = Math.min(cursor, steps.length - 1)
  const step = steps[index]
  const sequence = step?.seq
  const firstFailure = steps.findIndex(item => item.ok === false)
  const nextFailure = steps.findIndex((item, offset) => offset > index && item.ok === false)
  const windowStart = Math.floor(index / SCENE_SIZE) * SCENE_SIZE

  useEffect(() => {
    if (sequence !== undefined) onStepChange(sequence)
  }, [sequence, onStepChange])

  function seek(next: number) {
    setPlaying(false)
    setIndex(Math.min(steps.length - 1, Math.max(0, next)))
  }

  useImperativeHandle(navigationRef, () => ({
    locate(targetSequence) {
      const next = steps.findIndex(item => item.seq === targetSequence)
      if (next < 0) return
      setPlaying(false)
      setIndex(next)
      if (sceneStatus === 'ready') setFocused(true)
      detailTitle.current?.focus()
    },
  }), [sceneStatus, steps])

  const selectCanvasStep = useEffectEvent(seek)
  const syncView = useEffectEvent(() => {
    sceneRef.current?.show(windowStart, index, focused)
  })

  useEffect(() => {
    const container = host.current
    if (!container) return
    let active = true
    let scene: ReplayScene | undefined

    function fallback() {
      if (!active) return
      scene?.dispose()
      sceneRef.current = null
      setFocused(false)
      setSceneStatus('unavailable')
    }

    import('./run-replay-scene').then(({ createReplayScene }) => {
      if (!active) return
      scene = createReplayScene(container, steps, SCENE_SIZE, next => selectCanvasStep(next), fallback)
      sceneRef.current = scene
      syncView()
      setSceneStatus('ready')
    }).catch(fallback)

    return () => {
      active = false
      sceneRef.current = null
      scene?.dispose()
    }
  }, [steps])

  useEffect(() => {
    syncView()
  }, [windowStart, index, focused])

  useEffect(() => {
    if (!playing) return
    const id = window.setTimeout(() => {
      const next = index + 1
      setIndex(next)
      if (next === steps.length - 1) setPlaying(false)
    }, PLAY_INTERVAL_MS)
    return () => window.clearTimeout(id)
  }, [playing, index, steps.length])

  function togglePlayback() {
    if (playing) {
      setPlaying(false)
      return
    }
    if (index === steps.length - 1) setIndex(0)
    setPlaying(true)
  }

  if (!step) return null

  return (
    <section aria-labelledby={titleId} className="card-surface min-w-0 rounded-lg bg-card p-4">
      <div className="mb-4 flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h2 id={titleId} className="text-[16px] font-semibold text-foreground">执行回放</h2>
          <p className="mt-1 text-[12px] text-muted-foreground">按工具调用记录顺序播放。高亮线延伸到当前步骤。播放节奏与实际耗时独立。</p>
        </div>
        {firstFailure >= 0 && (
          <div className="flex flex-wrap gap-1">
            <Button type="button" variant="outline" className="min-h-11" onClick={() => seek(firstFailure)}>定位首个失败</Button>
            {nextFailure > firstFailure && <Button type="button" variant="ghost" className="min-h-11" onClick={() => seek(nextFailure)}>下一个失败</Button>}
          </div>
        )}
      </div>
      <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(240px,0.54fr)]">
        <div className="min-w-0">
          <div hidden={sceneStatus === 'unavailable'} className="relative overflow-hidden rounded-lg bg-s2">
            <div ref={host} className="relative h-[272px] sm:h-[330px]" data-testid="run-replay-scene" aria-hidden="true" />
            {sceneStatus === 'loading' && (
              <p role="status" className="pointer-events-none absolute inset-x-0 top-4 text-center text-[14px] text-muted-foreground">正在加载 3D 视图…</p>
            )}
          </div>
          {sceneStatus === 'unavailable' && (
            <p role="status" className="rounded-md bg-s2 p-3 text-[14px] text-muted-foreground">3D 视图不可用，可继续逐步查看执行记录。</p>
          )}
          {sceneStatus === 'ready' && (
            <div className="mt-2 flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
              <p className="text-[12px] text-muted-foreground">
                拖动旋转 · 滚轮或双指缩放
                {steps.length > SCENE_SIZE && ` · 记录 ${windowStart + 1}–${Math.min(windowStart + SCENE_SIZE, steps.length)}`}
              </p>
              <div className="flex flex-wrap gap-1">
                <Button type="button" variant="ghost" className="min-h-11" onClick={() => setFocused(true)} disabled={focused}>
                  <Crosshair aria-hidden="true" className="h-4 w-4" />聚焦
                </Button>
                <Button type="button" variant="ghost" className="min-h-11" onClick={() => {
                  setFocused(false)
                  sceneRef.current?.reset()
                }}>
                  <Maximize aria-hidden="true" className="h-4 w-4" />全景
                </Button>
              </div>
            </div>
          )}
          <div className="mt-2 border-t border-border pt-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex gap-1">
                <Button type="button" variant="ghost" size="icon" className="min-h-11 min-w-11" aria-label="上一步" onClick={() => seek(index - 1)} disabled={index === 0}>
                  <SkipBack aria-hidden="true" className="h-4 w-4" />
                </Button>
                <Button type="button" variant="outline" className="min-h-11" onClick={togglePlayback} disabled={steps.length < 2}>
                  {playing ? <Pause aria-hidden="true" className="h-4 w-4" /> : <Play aria-hidden="true" className="h-4 w-4" />}
                  {playing ? '暂停' : '播放'}
                </Button>
                <Button type="button" variant="ghost" size="icon" className="min-h-11 min-w-11" aria-label="下一步" onClick={() => seek(index + 1)} disabled={index === steps.length - 1}>
                  <SkipForward aria-hidden="true" className="h-4 w-4" />
                </Button>
              </div>
              <label id={stepLabelId} className="text-[12px] text-muted-foreground" htmlFor={`${stepLabelId}-range`}>
                第 {index + 1} / {steps.length} 条记录
              </label>
            </div>
            <input
              id={`${stepLabelId}-range`}
              type="range"
              className="h-11 w-full accent-primary"
              aria-label="选择执行记录"
              aria-valuetext={`第 ${index + 1} 条，步骤 ${step.seq}，共 ${steps.length} 条`}
              min={0}
              max={steps.length - 1}
              value={index}
              onChange={event => seek(Number(event.target.value))}
              disabled={steps.length < 2}
            />
          </div>
        </div>
        <div className="min-w-0 rounded-lg bg-s2 p-4" data-testid="run-replay-step">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-[12px] font-medium text-muted-foreground" aria-live={playing ? 'off' : 'polite'}>
              步骤 {step.seq} · {step.ok ? '成功' : '失败'}
            </p>
            <p className={step.ok ? 'text-[12px] text-muted-foreground' : 'text-[12px] font-medium text-destructive'}>
              耗时 {step.elapsed_ms == null ? '未记录' : formatElapsed(step.elapsed_ms)}
            </p>
          </div>
          <h3 ref={detailTitle} tabIndex={-1} className="mt-2 break-all font-mono text-[16px] font-semibold text-foreground">{publicDetail(step.tool) || '工具名称未记录'}</h3>
          <dl className="mt-4 space-y-4 border-t border-border pt-3 text-[14px]">
            <div>
              <dt className="font-medium text-foreground">记录参数</dt>
              <dd className="mt-1 max-h-32 overflow-auto whitespace-pre-wrap break-all font-mono text-[12px] text-muted-foreground">
                {publicDetail(step.args).trim() || '未记录参数'}
              </dd>
            </div>
            <div>
              <dt className="font-medium text-foreground">结果摘要</dt>
              <dd className="mt-1 whitespace-pre-wrap break-words text-muted-foreground">
                {!step.ok && step.result_digest ? '未取到' : publicDetail(step.result_digest).trim() || '未记录结果摘要'}
              </dd>
            </div>
          </dl>
        </div>
      </div>
    </section>
  )
}
