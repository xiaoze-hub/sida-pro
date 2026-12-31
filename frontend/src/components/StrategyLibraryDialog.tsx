import { useState, useEffect, useRef } from 'react'
import { Search, BookOpen, AlertCircle, AlertTriangle, CheckCircle2, Loader2, Play, RotateCcw, XCircle } from 'lucide-react'
import { strategiesApi, type StrategyItem, type ApplyResult } from '@sida/api'
import { activeOverrides, displayValue, parseParamInput } from '@/lib/strategy-params'
import { Button } from '@sida/base-ui/components/ui/button'
import { Input } from '@sida/base-ui/components/ui/input'
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from '@sida/base-ui/components/ui/dialog'
import { StockLabel } from '@/components/StockLabel'

const CATEGORY_LABELS: Record<string, string> = {
  value: '价值',
  momentum: '动量',
  reversal: '反转',
  framework: '多因子',
  quality: '质量',
  income: '收益',
}

const BADGE_COLORS: Record<string, string> = {
  价值: 'bg-blue-500/15 text-blue-500 border-blue-500/30',
  资金: 'bg-orange-500/15 text-orange-500 border-orange-500/30',
  突破: 'bg-red-500/15 text-red-600 border-red-500/30',
  反弹: 'bg-purple-500/15 text-purple-500 border-purple-500/30',
  动量: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-500 border-emerald-500/30',
  防御: 'bg-slate-500/15 text-muted-foreground border-slate-500/30',
  多因子: 'bg-amber-500/15 text-amber-700 dark:text-amber-500 border-amber-500/30',
  蓝筹: 'bg-cyan-500/15 text-cyan-500 border-cyan-500/30',
}

function scoreColor(s: number): string {
  if (s >= 75) return 'text-emerald-700 dark:text-emerald-500'
  if (s >= 50) return 'text-amber-700 dark:text-amber-500'
  return 'text-red-600'
}

function scoreBg(s: number): string {
  if (s >= 75) return 'bg-emerald-500/10 border-emerald-500/30'
  if (s >= 50) return 'bg-amber-500/10 border-amber-500/30'
  return 'bg-red-500/10 border-red-500/30'
}

/**
 * 策略库(合并自原独立页面 /strategies, 2026-08-16):
 * 策略列表 + 详情 + 应用到单只股票打分。作为弹窗在机会页打开,
 * 不再单独占一个导航/路由。
 */
export default function StrategyLibraryDialog({
  open,
  onOpenChange,
  defaultSymbol = '',
}: {
  open: boolean
  onOpenChange: (o: boolean) => void
  defaultSymbol?: string
}) {
  const [items, setItems] = useState<StrategyItem[]>([])
  const [loading, setLoading] = useState(false)
  const [listFailed, setListFailed] = useState(false)
  const activeRequest = useRef(0)
  const [search, setSearch] = useState('')
  const [categoryFilter, setCategoryFilter] = useState<string>('')
  const [selected, setSelected] = useState<StrategyItem | null>(null)
  const [symbol, setSymbol] = useState(defaultSymbol)
  const [applyResult, setApplyResult] = useState<ApplyResult | null>(null)
  const [applying, setApplying] = useState(false)
  // 用户改过的策略参数(未改的不进这里 → 不发覆盖)
  const [overrides, setOverrides] = useState<Record<string, number>>({})

  const load = async () => {
    setLoading(true)
    setListFailed(false)
    try {
      const res = await strategiesApi.list()
      setItems(res.items)
    } catch {
      setListFailed(true)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (open) {
      setSymbol(defaultSymbol)
      load()
    }
  }, [open, defaultSymbol])

  const filtered = items.filter(it => {
    if (categoryFilter && it.category !== categoryFilter) return false
    if (search) {
      const q = search.toLowerCase()
      return it.display_name.toLowerCase().includes(q) ||
        it.description.toLowerCase().includes(q) ||
        it.tags.some(t => t.toLowerCase().includes(q))
    }
    return true
  })

  const categories = Array.from(new Set(items.map(it => it.category)))

  function resetResult() {
    activeRequest.current++
    setApplying(false)
    setApplyResult(null)
  }

  const doApply = async () => {
    if (!selected || selected.unavailable_reason) return
    const request = ++activeRequest.current
    setApplying(true)
    setApplyResult(null)
    try {
      const res = await strategiesApi.apply({
        strategy_id: selected.id,
        symbol: symbol.trim(),
        market: 'CN',
        overrides: activeOverrides(selected.params, overrides),
      })
      if (request === activeRequest.current) setApplyResult(res)
    } catch {
      if (request !== activeRequest.current) return
      setApplyResult({
        strategy_id: selected.id,
        symbol,
        market: 'CN',
        passed: false,
        evaluated: false,
        score: null,
        score_breakdown: [],
        failed_filters: [],
        missing_fields: [],
        current_data: {},
        error: '暂时无法评估，请检查股票代码后重试。',
      })
    } finally {
      if (request === activeRequest.current) setApplying(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={o => { onOpenChange(o); if (!o) setSelected(null) }}>
      <DialogContent className="max-w-3xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <BookOpen className="w-4 h-4 text-primary" />
            策略库
          </DialogTitle>
          <DialogDescription>
            {loading || listFailed ? '查看选股条件和评分依据' :
              `共 ${items.length} 个策略 · ${items.filter(i => i.available_now).length} 个实时可用`}
          </DialogDescription>
        </DialogHeader>

        {/* 来源声明 */}
        <div className="card-subtle p-3 text-xs text-muted-foreground">
          批量选股使用腾讯行情。缺少必要数据的标的不参与排名。
          <a className="text-primary hover:underline ml-2" href="https://github.com/ZhuLinsen/alphasift" target="_blank" rel="noreferrer">原始项目 ↗</a>
        </div>

        {/* 筛选 */}
        <div className="flex items-center gap-2 flex-wrap">
          <div className="relative flex-1 min-w-[180px]">
            <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-muted-foreground" />
            <Input placeholder="搜索策略 / 标签 / 描述" value={search} onChange={e => setSearch(e.target.value)} className="pl-9" />
          </div>
          <select
            value={categoryFilter}
            onChange={e => setCategoryFilter(e.target.value)}
            className="h-9 rounded-md border border-input bg-background px-3 text-[14px]"
          >
            <option value="">全部分类</option>
            {categories.map(c => (
              <option key={c} value={c}>{CATEGORY_LABELS[c] || c}</option>
            ))}
          </select>
          {!loading && !listFailed && <div className="text-xs text-muted-foreground">{filtered.length} / {items.length}</div>}
        </div>

        {/* 策略卡片 */}
        {loading ? (
          <div className="flex items-center justify-center py-12 text-muted-foreground">
            <Loader2 className="w-5 h-5 animate-spin mr-2" /> 加载中...
          </div>
        ) : (
          listFailed ? <div role="alert">策略列表读取失败 <Button onClick={load}>重试读取策略</Button></div> :
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            {filtered.map(it => {
              const badgeCls = BADGE_COLORS[it.ui_badge] || 'bg-s2 text-foreground border-border'
              return (
                <button
                  key={it.id}
                  onClick={() => { setSelected(it); resetResult(); setOverrides({}) }}
                  className="card-subtle p-4 text-left transition-colors"
                >
                  <div className="flex items-start justify-between gap-2 mb-2">
                    <h3 className="font-semibold text-[14px] flex-1">{it.display_name}</h3>
                    <span className={`text-[12px] px-2 py-0.5 rounded-full border ${badgeCls}`}>
                      {it.ui_badge}
                    </span>
                  </div>
                  <p className="text-xs text-muted-foreground line-clamp-2 min-h-[2.5em]" title={it.description}>
                    {it.description}
                  </p>
                  <div className="flex items-center gap-2 mt-3 flex-wrap">
                    {it.tags.slice(0, 3).map(t => (
                      <span key={t} className="text-[12px] px-1.5 py-0.5 rounded bg-s2 text-muted-foreground">
                        {t}
                      </span>
                    ))}
                  </div>
                  <div className="flex items-center justify-between mt-3 pt-3 border-t border-border">
                    <div className="text-[12px] text-muted-foreground">
                      {it.source}
                    </div>
                    {it.unavailable_reason ? (
                      <span className="text-xs text-muted-foreground">暂不可用</span>
                    ) : it.available_now ? (
                      <span className="text-[12px] text-emerald-700 dark:text-emerald-500 flex items-center gap-1">
                        <CheckCircle2 className="w-3 h-3" /> 实时
                      </span>
                    ) : (
                      <span className="text-[12px] text-yellow-500 flex items-center gap-1">
                        <AlertCircle className="w-3 h-3" /> 需盘后
                      </span>
                    )}
                  </div>
                </button>
              )
            })}
          </div>
        )}

        {/* 策略详情 + 应用 */}
        <Dialog open={!!selected} onOpenChange={o => !o && setSelected(null)}>
          <DialogContent className="max-w-3xl max-h-[90vh] overflow-y-auto">
            {selected && (
              <>
                <DialogHeader>
                  <DialogTitle className="flex items-center gap-2">
                    {selected.display_name}
                    <span className={`text-[12px] px-2 py-0.5 rounded-full border ${BADGE_COLORS[selected.ui_badge] || 'bg-s2'}`}>
                      {selected.ui_badge}
                    </span>
                    {selected.unavailable_reason ? (
                      <span className="text-xs text-muted-foreground">暂不可用</span>
                    ) : selected.available_now ? (
                      <span className="text-[12px] text-emerald-700 dark:text-emerald-500 flex items-center gap-1">
                        <CheckCircle2 className="w-3 h-3" /> 实时可用
                      </span>
                    ) : (
                      <span className="text-[12px] text-yellow-500 flex items-center gap-1">
                        <AlertCircle className="w-3 h-3" /> 需盘后数据
                      </span>
                    )}
                  </DialogTitle>
                  <DialogDescription>{selected.description}</DialogDescription>
                  {selected.unavailable_reason && <p role="status" className="text-[14px] text-muted-foreground">{selected.unavailable_reason}</p>}
                </DialogHeader>

                <div className="mt-4 space-y-4">
                  {/* 硬过滤: 表单由策略自己的 params 描述生成(不再逐策略手写控件) */}
                  <div>
                    <div className="mb-2 flex items-center gap-2">
                      <h4 className="text-xs font-semibold text-muted-foreground">
                        硬过滤条件{selected.params?.length ? '(可调)' : ''}
                      </h4>
                      {Object.keys(overrides).length > 0 && (
                        <button
                          type="button"
                          onClick={() => { setOverrides({}); resetResult() }}
                          className="inline-flex items-center gap-1 text-[12px] text-muted-foreground hover:text-foreground"
                          title="清掉本次覆盖, 回到策略原值"
                        >
                          <RotateCcw className="w-3 h-3" /> 恢复默认({Object.keys(overrides).length})
                        </button>
                      )}
                    </div>
                    {selected.params?.length ? (
                      <div className="grid grid-cols-2 gap-x-3 gap-y-2 md:grid-cols-3">
                        {selected.params.map(p => {
                          const val = displayValue(p, overrides)
                          const changed = p.key in overrides
                          return (
                            <label key={p.key} className="block" title={p.help || p.key}>
                              <span className="flex items-center gap-1 text-[12px] text-muted-foreground">
                                {p.label}
                                {changed && <span className="h-1.5 w-1.5 rounded-full bg-primary" />}
                              </span>
                              <span className="flex items-center gap-1">
                                <Input
                                  type="number"
                                  value={String(val)}
                                  min={p.min}
                                  max={p.max}
                                  step={p.step}
                                  onChange={e => {
                                    const next = parseParamInput(e.target.value, p)
                                    if (next === null) return
                                    resetResult()
                                    setOverrides(o => ({ ...o, [p.key]: next }))
                                  }}
                                  className={`h-7 w-20 text-[12px] font-mono ${changed ? 'border-primary/50' : ''}`}
                                />
                                {p.unit && <span className="text-[12px] text-muted-foreground">{p.unit}</span>}
                              </span>
                            </label>
                          )
                        })}
                      </div>
                    ) : (
                      <div className="flex flex-wrap gap-1.5">
                        {Object.entries(selected.filter || {}).map(([k, v]) => (
                          <span key={k} className="text-[12px] px-2 py-0.5 rounded bg-s2 font-mono">
                            {k}: {String(v)}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>

                  {/* 应用到单只股票 */}
                  <div className="card-subtle p-3">
                    <h4 className="text-xs font-semibold mb-2 flex items-center gap-1">
                      <Play className="w-3 h-3" /> 应用到单只股票
                    </h4>
                    <div className="flex items-center gap-2">
                      <Input
                        value={symbol}
                        onChange={e => { setSymbol(e.target.value); resetResult() }}
                        placeholder="6位股票代码"
                        maxLength={6}
                        className="w-32"
                      />
                      <Button onClick={doApply} disabled={applying || !symbol.trim() || !!selected.unavailable_reason}>
                        {applying ? <Loader2 className="w-4 h-4 animate-spin mr-1" /> : <Play className="w-4 h-4 mr-1" />}
                        应用
                      </Button>
                    </div>
                  </div>

                  {/* 结果 */}
                  {applyResult && (
                    <div className={`card-subtle p-4 ${applyResult.passed ? '' : ''}`}>
                      {applyResult.error ? (
                        <div role="alert" className="text-[14px] flex items-center gap-1.5"><XCircle className="w-4 h-4 shrink-0" />{applyResult.error}</div>
                      ) : !applyResult.evaluated ? (
                        <p role="status" className="text-[14px] text-muted-foreground">未评估，缺少必要数据。{applyResult.missing_fields.join('、')}</p>
                      ) : (
                        <>
                          <div className="flex items-center justify-between mb-3">
                            <div className="flex items-center gap-3">
                              <div className={`text-[20px] font-bold ${applyResult.score == null ? '' : scoreColor(applyResult.score)}`}>
                                {applyResult.score?.toFixed(1) ?? '--'}
                              </div>
                              <div>
                                <div className={`text-[14px] font-medium inline-flex items-center gap-1.5 ${applyResult.passed ? 'text-emerald-700 dark:text-emerald-500' : 'text-amber-700 dark:text-amber-500'}`}>
                                  {applyResult.passed ? <CheckCircle2 className="w-4 h-4" /> : <AlertTriangle className="w-4 h-4" />}
                                  {applyResult.passed ? '通过' : '未通过'}
                                </div>
                                <div className="text-xs text-muted-foreground">
                                  <StockLabel symbol={applyResult.symbol} name={applyResult.name} market={applyResult.market} /> @ {applyResult.market}
                                </div>
                              </div>
                            </div>
                            {applyResult.passed && applyResult.score != null && (
                              <span className={`px-3 py-1.5 rounded-lg text-[14px] font-semibold ${scoreBg(applyResult.score)} ${scoreColor(applyResult.score)}`}>
                                {applyResult.score >= 75 ? '匹配度高' : applyResult.score >= 50 ? '匹配度中等' : '匹配度低'}
                              </span>
                            )}
                          </div>

                          {applyResult.failed_filters.length > 0 && (
                            <div className="mb-3">
                              <div className="text-xs font-semibold text-red-600 mb-1">
                                失败过滤 ({applyResult.failed_filters.length}):
                              </div>
                              <div className="space-y-1">
                                {applyResult.failed_filters.map((f, i) => (
                                  <div key={i} className="text-xs text-muted-foreground">
                                    <code className="text-red-600">{f.field}</code>=<strong>{String(f.actual)}</strong> 需要 {f.required} {String(f.threshold)}
                                  </div>
                                ))}
                              </div>
                            </div>
                          )}

                          {applyResult.score_breakdown.length > 0 && (
                            <div>
                              <div className="text-xs font-semibold mb-1">因子打分:</div>
                              <table className="w-full text-xs">
                                <thead>
                                  <tr className="text-muted-foreground">
                                    <th className="text-left py-1">因子</th>
                                    <th className="text-left py-1">原始值</th>
                                    <th className="text-right py-1">得分</th>
                                    <th className="text-right py-1">权重</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {applyResult.score_breakdown.map((b, i) => (
                                    <tr key={i} className="border-t border-border">
                                      <td className="py-1 font-mono">{b.factor}</td>
                                      <td className="py-1 text-muted-foreground">{String(b.raw)}</td>
                                      <td className={`py-1 text-right font-mono ${scoreColor(b.score)}`}>{b.score.toFixed(1)}</td>
                                      <td className="py-1 text-right text-muted-foreground">{(b.weight * 100).toFixed(0)}%</td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          )}

                          {applyResult.current_data && Object.keys(applyResult.current_data).length > 0 && (
                            <details className="mt-3 text-xs text-muted-foreground">
                              <summary className="cursor-pointer">查看实时数据</summary>
                              <pre className="mt-2 p-2 rounded bg-s2 text-[12px] overflow-x-auto">
{JSON.stringify(applyResult.current_data, null, 2)}
                              </pre>
                            </details>
                          )}
                        </>
                      )}
                    </div>
                  )}
                </div>
              </>
            )}
          </DialogContent>
        </Dialog>
      </DialogContent>
    </Dialog>
  )
}
