import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Eye, RefreshCw, Trash2 } from 'lucide-react'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { StockDataTable } from '@/components/stock-table/StockDataTable'
import { StockSymbolButton } from '@/components/stock-table/primitives'
import { api, type WyckoffWatchlistRow } from '@/lib/api'
import { fmtPct, fmtPrice, priceColorClass } from '@/lib/format'
import type { ColumnConfig } from '@/lib/list-columns'
import { QK } from '@/lib/queryKeys'
import { signalCls, watchlistSignal } from '@/lib/stock-table'

type SortField = 'stock_code' | 'current_price' | 'change_pct' | 'initial_signal' | 'latest_signal'
  | 'latest_signal_date' | 'added_date' | 'observed_trading_days' | 'signal_return_pct'

const columns: ColumnConfig[] = [
  { id: 'stock_code', source: { type: 'computed', key: 'stock_code' }, label: '代码/名称', visible: true },
  { id: 'current_price', source: { type: 'computed', key: 'current_price' }, label: '现价', visible: true, align: 'right' },
  { id: 'change_pct', source: { type: 'computed', key: 'change_pct' }, label: '涨跌幅', visible: true, align: 'right' },
  { id: 'initial_signal', source: { type: 'computed', key: 'initial_signal' }, label: '首次信号', visible: true },
  { id: 'latest_signal', source: { type: 'computed', key: 'latest_signal' }, label: '最新信号', visible: true },
  { id: 'latest_signal_date', source: { type: 'computed', key: 'latest_signal_date' }, label: '信号日期', visible: true, align: 'right' },
  { id: 'added_date', source: { type: 'computed', key: 'added_date' }, label: '入池日期', visible: true, align: 'right' },
  { id: 'observed_trading_days', source: { type: 'computed', key: 'observed_trading_days' }, label: '观察交易日', visible: true, align: 'right' },
  { id: 'signal_return_pct', source: { type: 'computed', key: 'signal_return_pct' }, label: '信号后涨跌', visible: true, align: 'right' },
]

const numberCell = 'px-2 py-1.5 text-right num tabular-nums whitespace-nowrap'
const dateCell = `${numberCell} text-secondary`

function signalGroup(signal: string): string {
  if (signal.startsWith('Spring')) return 'Spring'
  if (signal.startsWith('Test')) return 'Test'
  if (signal.startsWith('SOS')) return 'SOS'
  if (signal.startsWith('LPS')) return 'LPS'
  return signal
}

function fmtReturn(value: number | null): string {
  if (value == null) return '—'
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`
}

function SignalTag({ label }: { label: string }) {
  if (!label) return <span className="text-muted">—</span>
  return <span className={`inline-block px-1.5 py-px rounded text-[10px] font-medium leading-tight whitespace-nowrap ${signalCls(watchlistSignal(label))}`}>{label}</span>
}

export function WyckoffWatchlist() {
  const qc = useQueryClient()
  const [filter, setFilter] = useState('all')
  const [sortField, setSortField] = useState<SortField>('latest_signal_date')
  const [ascending, setAscending] = useState(false)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [preview, setPreview] = useState<WyckoffWatchlistRow | null>(null)
  const query = useQuery({ queryKey: QK.wyckoffWatchlist, queryFn: api.wyckoffWatchlist, refetchInterval: 300_000 })
  const remove = useMutation({
    mutationFn: api.wyckoffWatchlistRemove,
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.wyckoffWatchlist }),
  })
  const rows = useMemo(() => {
    const source = (query.data?.rows ?? []).filter(row => filter === 'all' || signalGroup(row.latest_signal) === filter)
    return [...source].sort((left, right) => {
      const a = left[sortField]
      const b = right[sortField]
      const order = typeof a === 'number' && typeof b === 'number'
        ? a - b : String(a ?? '').localeCompare(String(b ?? ''))
      return ascending ? order : -order
    })
  }, [query.data?.rows, filter, sortField, ascending])
  const navList = rows.map(row => ({ symbol: row.stock_code, name: row.stock_name }))

  function selectSort(field: SortField) {
    if (field === sortField) setAscending(value => !value)
    else { setSortField(field); setAscending(false) }
  }

  function renderCell(row: WyckoffWatchlistRow, col: ColumnConfig) {
    switch (col.id) {
      case 'stock_code':
        return <td className="px-1.5 py-1.5"><StockSymbolButton symbol={row.stock_code} name={row.stock_name} onClick={() => setPreview(row)} /></td>
      case 'current_price':
        return <td className={`${numberCell} ${priceColorClass(row.change_pct)}`}>{fmtPrice(row.current_price)}</td>
      case 'change_pct':
        return <td className={`${numberCell} ${priceColorClass(row.change_pct)}`}>{fmtPct(row.change_pct)}</td>
      case 'initial_signal':
        return <td className="px-2 py-1.5"><SignalTag label={row.initial_signal} /></td>
      case 'latest_signal':
        return <td className="px-2 py-1.5"><SignalTag label={row.latest_signal} /></td>
      case 'latest_signal_date':
        return <td className={dateCell}>{row.latest_signal_date || '—'}</td>
      case 'added_date':
        return <td className={dateCell}>{row.added_date || '—'}</td>
      case 'observed_trading_days':
        return <td className={numberCell}>{row.observed_trading_days ?? '—'}</td>
      case 'signal_return_pct':
        return <td className={`${numberCell} ${priceColorClass(row.signal_return_pct)}`}>{fmtReturn(row.signal_return_pct)}</td>
      default:
        return <td className="px-2 py-1.5 text-muted">—</td>
    }
  }

  function renderActions(row: WyckoffWatchlistRow) {
    const isExpanded = expanded === row.stock_code
    return (
      <td className="px-2 py-1.5 text-right">
        <div className="flex items-center justify-end gap-1.5 whitespace-nowrap">
          <span className="mr-1 text-xs text-secondary">{row.last_check_date === query.data?.as_of ? '观察中' : '待复查'}</span>
          <button type="button" title="查看最新检测" aria-label={`查看 ${row.stock_code} 最新检测`} aria-expanded={isExpanded}
            onClick={() => setExpanded(isExpanded ? null : row.stock_code)}
            className={`inline-flex items-center justify-center w-5 h-5 rounded transition-colors ${isExpanded ? 'text-accent bg-accent/10' : 'text-muted hover:text-accent hover:bg-accent/10'}`}>
            <Eye size={15} />
          </button>
          <button type="button" title="移出观察池" aria-label={`移出 ${row.stock_code}`} disabled={remove.isPending}
            onClick={() => { if (window.confirm(`移出 ${row.stock_name || row.stock_code}？同一历史事件不会再次入池。`)) remove.mutate(row.stock_code) }}
            className="inline-flex items-center justify-center w-5 h-5 rounded text-muted hover:text-danger hover:bg-danger/10 transition-colors disabled:opacity-40">
            <Trash2 size={15} />
          </button>
        </div>
        {isExpanded && <div className="mt-2 text-left text-xs text-secondary whitespace-normal min-w-[190px]">
          最近检测：{row.last_check_date || '—'}<br />
          {row.latest_detection?.length ? row.latest_detection.map(event => `${event.event_type} · ${event.state}`).join('；') : '当日无新事件'}
          {row.latest_active_event && <div className="mt-1">当前事件：{row.latest_active_event.event_type} · {row.latest_active_event.state}<br />{row.latest_active_event.reason}</div>}
        </div>}
      </td>
    )
  }

  return (
    <div className="p-4 md:p-6 space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-foreground">Wyckoff 观察池</h1>
          <p className="text-sm text-muted mt-1">持续跟踪历史有效信号；观察池不会改变正式选股结果。</p>
        </div>
        <button type="button" onClick={() => query.refetch()} className="inline-flex items-center gap-2 rounded-lg border border-border px-3 py-2 text-sm text-secondary hover:text-foreground">
          <RefreshCw size={15} />刷新
        </button>
      </div>
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <label className="text-secondary">最新信号
          <select aria-label="最新信号筛选" value={filter} onChange={event => setFilter(event.target.value)} className="ml-2 rounded-lg border border-border bg-surface px-2 py-1.5 text-foreground">
            {['all', 'Spring', 'Test', 'SOS', 'LPS'].map(value => <option key={value} value={value}>{value === 'all' ? '全部' : value}</option>)}
          </select>
        </label>
        <span className="text-muted">{rows.length} 只 · 行情日期 {query.data?.as_of ?? '—'}</span>
      </div>
      {remove.isError && <p role="alert" className="text-sm text-danger">移出失败，请稍后重试。</p>}
      {query.isLoading ? <div className="text-sm text-muted py-10 text-center">加载观察池…</div>
        : query.isError ? <div className="text-sm text-danger py-10 text-center">观察池读取失败，请重试。</div>
          : rows.length === 0 ? <div className="rounded-xl border border-border bg-surface p-10 text-center text-sm text-muted">暂无观察股票。运行最新交易日 Wyckoff 策略后，有效信号会自动入池。</div>
            : <StockDataTable
              columns={columns}
              rows={rows}
              rowKey={(row: WyckoffWatchlistRow) => row.stock_code}
              rowClassName={(row: WyckoffWatchlistRow) => `border-t border-border hover:bg-elevated/50 ${preview?.stock_code === row.stock_code || expanded === row.stock_code ? 'bg-accent/10 hover:bg-accent/15' : ''}`}
              headerSticky
              minWidth={1100}
              sort={{ key: sortField, dir: ascending ? 'asc' : 'desc' }}
              onSortToggle={field => selectSort(field as SortField)}
              renderCell={renderCell}
              extraHeader="状态 / 操作"
              renderExtraCol={renderActions}
            />}
      {preview && <StockPreviewDialog symbol={preview.stock_code} name={preview.stock_name} onClose={() => setPreview(null)} navList={navList} onNavigate={(symbol) => setPreview(rows.find(row => row.stock_code === symbol) ?? null)} />}
    </div>
  )
}
