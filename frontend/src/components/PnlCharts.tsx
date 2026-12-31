import { readStockColors, withAlpha } from '@sida/biz-ui/lib/stock-colors'

import { computeDrawdownSeries, maxDrawdownOf, type EquityPoint } from '@/lib/drawdown'
import type { PnlPoint } from '@/lib/trades'

/** B5.1: 净值曲线 → 回撤曲线(从峰值回撤 %, 0 在顶部)。 */
export function DrawdownChart({ data, initialCapital }: { data: EquityPoint[]; initialCapital?: number }) {
  const series = computeDrawdownSeries(data, initialCapital)
  if (series.length < 2) {
    return <div className="h-40 flex items-center justify-center text-muted-foreground text-[14px]">暂无足够数据绘制回撤</div>
  }

  const width = 600
  const height = 140
  const pad = { top: 14, right: 20, bottom: 26, left: 60 }
  const w = width - pad.left - pad.right
  const h = height - pad.top - pad.bottom

  const worst = maxDrawdownOf(series)
  const lowerBound = worst || -1 // 全程没有回撤也需保留轴空间
  const points = series.map((d, i) => ({
    x: pad.left + (i / (series.length - 1)) * w,
    y: pad.top + (d.dd / lowerBound) * h,
    ...d,
  }))
  const pathD = points.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x},${p.y}`).join(' ')
  const areaD = pathD + ` L${points[points.length - 1].x},${pad.top} L${points[0].x},${pad.top} Z`
  const sc = readStockColors()
  const xIndices = [...new Set([0, Math.floor(series.length / 2), series.length - 1])]

  return (
    <svg viewBox={`0 0 ${width} ${height}`} className="w-full h-auto" preserveAspectRatio="xMidYMid meet">
      {[{ v: 0, y: pad.top }, { v: lowerBound, y: pad.top + h }].map((t, i) => (
        <g key={i}>
          <line x1={pad.left} x2={width - pad.right} y1={t.y} y2={t.y} stroke="hsl(var(--border))" strokeWidth={0.5} />
          <text x={pad.left - 6} y={t.y + 4} textAnchor="end" fill="hsl(var(--muted-foreground))" fontSize={12}>
            {`${t.v !== 0 && Math.abs(t.v) < 1 ? t.v : t.v.toFixed(1)}%`}
          </text>
        </g>
      ))}
      <path d={areaD} fill={withAlpha(sc.down, 0.12)} />
      <path d={pathD} fill="none" stroke={sc.down} strokeWidth={2} />
      {xIndices.map(i => (
        <text key={i} x={points[i].x} y={height - 6} textAnchor="middle" fill="hsl(var(--muted-foreground))" fontSize={12}>
          {series[i].date.slice(5)}
        </text>
      ))}
    </svg>
  )
}

/** /metrics 已按平仓日累计，交易明细分页不会影响此曲线。 */
export function RealizedPnlChart({ series }: { series: PnlPoint[] }) {
  if (!series.length) return <p className="text-[14px] text-muted-foreground">暂无平仓记录</p>
  if (series.length === 1) return <p className="text-[14px] text-muted-foreground">仅一个平仓日，下一平仓日可查看走势。</p>
  const width = 600
  const height = 140
  const pad = { top: 14, right: 20, bottom: 26, left: 70 }
  const w = width - pad.left - pad.right
  const h = height - pad.top - pad.bottom
  const values = series.map(s => s.pnl)
  const minV = Math.min(...values, 0)
  const maxV = Math.max(...values, 0)
  const range = (maxV - minV) || 1
  const yOf = (v: number) => pad.top + h - ((v - minV) / range) * h
  const points = series.map((s, i) => ({
    x: pad.left + (i / (series.length - 1)) * w,
    y: yOf(s.pnl),
    ...s,
  }))
  const pathD = points.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x},${p.y}`).join(' ')
  const zeroY = yOf(0)
  const sc = readStockColors()
  const last = values[values.length - 1]
  const colorFor = (pnl: number) => pnl === 0 ? 'hsl(var(--flat-color))' : pnl > 0 ? sc.up : sc.down
  const xIndices = [...new Set([0, Math.floor(series.length / 2), series.length - 1])]

  return (
    <svg role="img" aria-label="累计已实现盈亏走势" viewBox={`0 0 ${width} ${height}`} className="w-full h-auto" preserveAspectRatio="xMidYMid meet">
      <line x1={pad.left} x2={width - pad.right} y1={zeroY} y2={zeroY} stroke="hsl(var(--border))" strokeDasharray="3 3" />
      {[...new Set([maxV, minV])].map(v => (
        <text key={v} x={pad.left - 6} y={yOf(v) + 4} textAnchor="end" fill="hsl(var(--muted-foreground))" fontSize={12}>
          {v}
        </text>
      ))}
      <path d={pathD} fill="none" stroke={colorFor(last)} strokeWidth={2} />
      {points.map((p, i) => (
        <circle key={i} cx={p.x} cy={p.y} r={2} fill={colorFor(p.pnl)}>
          <title>{p.date} · {p.pnl.toFixed(2)} 元</title>
        </circle>
      ))}
      {xIndices.map(i => (
        <text key={i} x={points[i].x} y={height - 6} textAnchor="middle" fill="hsl(var(--muted-foreground))" fontSize={12}>
          {series[i].date.slice(5)}
        </text>
      ))}
    </svg>
  )
}
