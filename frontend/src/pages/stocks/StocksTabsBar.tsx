
import { useStocks } from './context'

export function StocksTabsBar() {
  const {
    viewTab,
    setViewTab,
    accounts,
    accountsStatus,
    portfolioStatus,
    watchlistStatus,
    positionsCount,
    watchlistCount,
  } = useStocks()
  return (
    <>
{/* Tabs: Positions / Watchlist */}
<div className="mb-4 flex flex-wrap items-center gap-3">
  <div className="inline-flex items-center gap-1 p-1 rounded-md bg-s2">
    <button
      onClick={() => setViewTab('positions')}
      className={`px-3 py-1.5 rounded-md text-[12px] transition-colors ${
        viewTab === 'positions'
          ? 'bg-background text-foreground shadow-sm'
          : 'text-muted-foreground hover:text-foreground'
      }`}
    >
      持仓 <span className="ml-1 font-mono text-[12px] text-muted-foreground">{positionsCount ?? '--'}{portfolioStatus === 'loading' && ' 读取中'}</span>
    </button>
    <button
      onClick={() => setViewTab('watchlist')}
      className={`px-3 py-1.5 rounded-md text-[12px] transition-colors ${
        viewTab === 'watchlist'
          ? 'bg-background text-foreground shadow-sm'
          : 'text-muted-foreground hover:text-foreground'
      }`}
    >
      关注 <span className="ml-1 font-mono text-[12px] text-muted-foreground">{watchlistCount ?? '--'}{watchlistStatus === 'loading' && ' 读取中'}</span>
    </button>
  </div>
  <span className="text-[12px] tabular-nums text-muted-foreground">
    账户 {accountsStatus === 'ready' ? accounts.length : '--'}{accountsStatus === 'loading' && ' 读取中'}
  </span>
</div>
    </>
  )
}
