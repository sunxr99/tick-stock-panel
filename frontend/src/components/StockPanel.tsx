import { useEffect, useState, useCallback, useRef, useMemo } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { X } from 'lucide-react'
import { api, type KlineRow, type FinancialMetricRecord } from '@/lib/api'
import { klineDailyQueryOptions, klineMinuteQueryOptions, klineMinuteRangeQueryOptions, DEFAULT_INTRADAY_DAYS } from '@/lib/kline'
import { StockInfoBar } from '@/components/StockInfoBar'
import { StockDailyKChart, getDefaultRange, toOHLC } from '@/components/StockDailyKChart'
import { StockIntradayChart } from '@/components/StockIntradayChart'
import { financialMetricsQueryOptions, useFinancialMetrics } from '@/lib/useFinancials'
import { useCapabilities } from '@/lib/useSharedQueries'
import type { ChartMarker, ChartPriceLine, ChartRange } from '@/components/EChartsCandlestick'
import {
  loadInfoFields,
  saveInfoFields,
  buildInfoExtColumnsParam,
  type ColumnConfig,
} from '@/lib/stock-info-fields'

interface Props {
  symbol: string
  height?: number
  showIntraday?: boolean
  className?: string
  /** 当用户点击蜡烛选中日期时回调（用于外部自动开启分时图）。 */
  onSelectDate?: (date: string) => void
  /** 外部传入的日期范围 */
  dateRange?: { start: string; end: string }
  markers?: ChartMarker[]
  ranges?: ChartRange[]
  priceLines?: ChartPriceLine[]
  showLimitMarkers?: boolean
  showMarkerToggle?: boolean
  /** 加监控回调 (传入后信息条显示 RadioTower 图标) */
  onMonitor?: () => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 自选操作（传入后信息条显示 Star 图标） */
  inWatchlist?: boolean
  onAddToWatchlist?: (groupId: string | null) => void
  onRemoveFromWatchlist?: () => void
  watchlistPending?: boolean
  /** 分时图自动刷新间隔(ms)。undefined = 不轮询。个股对话框盘中实时刷新时传入。 */
  refetchIntervalMs?: number
  /** 只渲染信息条, 隐藏图表 (用于分时 tab 共享信息条) */
  infoBarOnly?: boolean
  /** 邻近预取目标 (切股导航的左右邻股): 提前拉取其日K/财务/分时缓存, 切换瞬间免 loading */
  prefetchSymbols?: string[]
  /** 多日分时周期 (分时 tab 使用): 预取邻股 klineMinuteRange 时用同一 days, 保证 queryKey 命中 */
  intradayDays?: number
  /** 日K/分时并排时日K图占宽 (默认 1:1; 弹窗内图表信息栏较宽需更多空间时传 flex-[1.4] 之类) */
  dailyKlineFlex?: string
  resizableSplit?: boolean
  showVolumeProfileControls?: boolean
}

export { getDefaultRange }

export function StockPanel({
  symbol,
  height = 520,
  showIntraday = true,
  className,
  onSelectDate,
  dateRange: externalDateRange,
  markers,
  ranges,
  priceLines,
  showLimitMarkers = true,
  showMarkerToggle = true,
  onMonitor,
  onPriceDoubleClick,
  inWatchlist,
  onAddToWatchlist,
  onRemoveFromWatchlist,
  watchlistPending,
  refetchIntervalMs,
  infoBarOnly = false,
  prefetchSymbols,
  intradayDays = DEFAULT_INTRADAY_DAYS,
  dailyKlineFlex = 'flex-1',
  resizableSplit = false,
  showVolumeProfileControls = false,
}: Props) {
  const [linkedPrice, setLinkedPrice] = useState<number | null>(null)
  const [selectedDate, setSelectedDate] = useState<string | null>(null)
  const [volumeProfileDays, setVolumeProfileDays] = useState(5)
  const [intradayDismissed, setIntradayDismissed] = useState(false)
  const [dailyWidthPercent, setDailyWidthPercent] = useState(58)
  const splitRef = useRef<HTMLDivElement>(null)
  const dragSplit = (clientX: number) => {
    const bounds = splitRef.current?.getBoundingClientRect()
    if (!bounds) return
    setDailyWidthPercent(Math.max(25, Math.min(75, ((clientX - bounds.left) / bounds.width) * 100)))
  }
  // 信息条指标配置提升到此层：同时供 StockInfoBar 渲染与 StockDailyKChart 请求 ext 数据
  const [fields, setFields] = useState<ColumnConfig[]>(loadInfoFields)
  const extColumns = useMemo(() => buildInfoExtColumnsParam(fields), [fields])

  const handleFieldsChange = useCallback((next: ColumnConfig[]) => {
    setFields(next)
    saveInfoFields(next)
  }, [])

  // 财务指标：仅当信息条配置含可见的财务字段且用户具备财务数据能力 (financial) 时才请求
  // 无能力时跳过请求, 避免后端抛 CapabilityDenied (403) 导致 free/starter 档弹错误提示
  const { data: caps } = useCapabilities()
  const hasFinancialCap = !!caps?.capabilities?.['financial']
  const hasFinanceField = useMemo(
    () => fields.some(f => f.visible && f.source.type === 'builtin'
      && ['eps', 'bps', 'roe', 'pe_ttm', 'pb', 'gross_margin', 'net_margin', 'debt_ratio', 'revenue_yoy', 'net_income_yoy'].includes(f.source.key)),
    [fields],
  )
  const financials = useFinancialMetrics(hasFinanceField && hasFinancialCap ? symbol : undefined)

  const dateRange = externalDateRange ?? getDefaultRange()

  // 日K查询由本组件持有 (与 StockDailyKChart 共享同一 cache key/配置, 只发一次请求)。
  // 信息条直接读 query data: 切股到已预取邻股时首帧即有数据, 配合 StockInfoBar 加载态占位,
  // 弹窗整体高度在切换瞬间不塌陷 (不抖动)。
  const kline = useQuery({ ...klineDailyQueryOptions(symbol, dateRange, extColumns), enabled: !!symbol })
  const rawRows: KlineRow[] = kline.data?.rows ?? []
  // OHLC 视图用于日期选中/昨收价推导 (与图表侧同口径)
  const rows = useMemo(() => toOHLC(rawRows), [rawRows])
  const stockInfo = kline.data?.stock_info
  const name = kline.data?.name
  const wyckoff = useQuery({
    queryKey: ['wyckoff-chart', symbol],
    queryFn: () => api.wyckoffChartData(symbol),
    enabled: !!symbol,
    retry: false,
    staleTime: 60_000,
  })
  const wyckoffOverlay = useMemo(() => {
    const data = wyckoff.data
    if (data?.status !== 'ok') return { markers: [], lines: [] as ChartPriceLine[] }
    const asOf = String(data.as_of ?? '').slice(0, 10)
    const range = data.trading_range
    const rangeWindowLabel = range?.selected_window ? ` · 动态${range.selected_window}日` : ''
    const legacyMarkers: ChartMarker[] = Object.entries(data.triggers ?? {})
      .filter(([, hit]) => !!hit && !!asOf)
      .map(([kind]) => ({
        date: asOf,
        kind: kind === 'sos' ? 'buy' : 'neutral',
        above: kind === 'sos',
        label: kind.toUpperCase(),
        color: kind === 'sos' ? '#f59e0b' : '#a78bfa',
      }))
    const eventLabels: Record<string, string> = {
      SOS_DETECTED: '检测',
      SOS_CONFIRMED: '确认',
      SOS_FAILED: '失败',
      LPS_CANDIDATE: '候选',
      LPS_CLASSIC_CONFIRMED: '确认',
      LPS_SHALLOW_CANDIDATE: '浅候选',
      LPS_SHALLOW_CONFIRMED: '浅确认',
      SPRING_DETECTED: '检测',
      SPRING_CONFIRMED: '确认',
      HARD_INVALIDATION: '失效',
      TEST_REJECTED: '测试拒绝',
      TEST_TIMEOUT: '测试超时',
      NO_FOLLOW_THROUGH: '未跟进',
      OBSERVATION: '观察',
    }
    const eventTypeLabels: Record<string, string> = {
      SOS: 'SOS',
      LPS: 'LPS',
      LPS_SHALLOW: '浅LPS',
      EVR_BULLISH_ABSORPTION: '吸收',
      EVR_BEARISH_DISTRIBUTION: '派发',
    }
    const v2Markers: ChartMarker[] = (data.v2_events ?? [])
      .filter(event => !!event.detected_at)
      .map(event => {
        const typeLabel = eventTypeLabels[event.event_type]
          ?? (event.event_type.startsWith('SPRING') ? 'Spring' : event.event_type)
        const kind = event.event_type === 'SOS' || event.event_type.startsWith('SPRING') || event.event_type.startsWith('LPS')
          ? 'buy'
          : 'neutral'
        return {
          date: String(event.detected_at).slice(0, 10),
          kind,
          above: event.event_type === 'SOS' || event.event_type.startsWith('SPRING'),
          label: `V2 ${typeLabel} ${eventLabels[event.state] ?? event.state}`,
          color: event.event_type === 'SOS' ? '#f59e0b' : event.event_type.startsWith('LPS') ? '#22c55e' : '#a78bfa',
        }
      })
    return {
      markers: [...legacyMarkers, ...v2Markers],
      lines: range ? [
        { value: range.resistance, label: `Wyckoff 阻力${rangeWindowLabel}`, color: '#f97316' },
        { value: range.mid, label: `Wyckoff 中轴${rangeWindowLabel}`, color: '#a78bfa' },
        { value: range.support, label: `Wyckoff 支撑${rangeWindowLabel}`, color: '#22c55e' },
      ] as ChartPriceLine[] : [],
    }
  }, [wyckoff.data])

  const handleDateClick = useCallback((date: string) => {
    setSelectedDate(date)
    setIntradayDismissed(false)
    onSelectDate?.(date)
  }, [onSelectDate])

  // 邻近预取: 对切股导航的左右邻股提前拉取缓存, 切股瞬间免 loading。
  // 日K/分时预取 staleTime 30s 防来回切换重复请求; 成为当前股后 useQuery(staleTime=0) 立即后台刷新,
  // SSE 也只按焦点股精准失效, 实时性不受影响。财务指标与正式查询同 staleTime, 5min 内不重复拉取。
  // prefetchKey 按内容 join: 自选页 navList 随行情 tick 重建但邻股集合通常不变, 避免 effect 每次 tick 重跑。
  const qc = useQueryClient()
  const prefetchKey = prefetchSymbols?.join(',') ?? ''
  // 守卫快速连续切股: 旧链路上异步回来的日K不再级联预取 (避免串股/浪费)
  const prefetchTickRef = useRef('')
  useEffect(() => {
    if (!prefetchKey) return
    prefetchTickRef.current = prefetchKey
    for (const s of prefetchKey.split(',')) {
      if (s === symbol) continue
      if (hasFinanceField && hasFinancialCap) {
        qc.prefetchQuery(financialMetricsQueryOptions(s))
      }
      // 分时 tab 的多日分时 + 最新分时: 切股后分时图也免 loading (与日K并行预取)
      qc.prefetchQuery({ ...klineMinuteRangeQueryOptions(s, intradayDays), staleTime: 30_000 })
      // latest 当日分时同样 live=true: 预取与渲染同读实时源 (历史日期后端忽略 live)
      qc.prefetchQuery({ ...klineMinuteQueryOptions(s, undefined, true), staleTime: 30_000 })
      // 日K用 fetchQuery (返回数据) 以便级联预取分时; 邻股预取失败静默, 不影响切股。
      void qc.fetchQuery({ ...klineDailyQueryOptions(s, dateRange, extColumns), staleTime: 30_000 })
        .then((res) => {
          if (prefetchTickRef.current !== prefetchKey) return
          // 日K到货后级联预取其默认选中日的分时数据: 日K视图并排展示分时图(默认选中最后交易日)。
          const lastDate = res?.rows?.at(-1)?.date
          if (lastDate) {
            const d = String(lastDate).slice(0, 10)
            // 同上 live=true: 该日若为当日即命中实时源 (历史日期后端忽略 live)
            qc.prefetchQuery({ ...klineMinuteQueryOptions(s, d, true), staleTime: 30_000 })
          }
        })
        .catch(() => {})
    }
  }, [prefetchKey, symbol, dateRange, extColumns, hasFinanceField, hasFinancialCap, intradayDays, qc])

  // symbol 变化时重置分时相关状态，避免切股后残留旧日期。
  // 日K信息直接读 query data (切股到已预取邻股首帧即有), 无需清空或门控。
  const prevSymbol = useRef<string | null>(symbol)
  useEffect(() => {
    if (prevSymbol.current === symbol) return
    prevSymbol.current = symbol
    setSelectedDate(null)
    setLinkedPrice(null)
  }, [symbol])

  // 当分时开启、无选中日期时，自动选中最新日期
  useEffect(() => {
    if (showIntraday && !selectedDate && rows.length > 0) {
      setSelectedDate(rows[rows.length - 1].date)
    }
  }, [showIntraday, selectedDate, rows])

  const selectedIdx = selectedDate ? rows.findIndex(r => r.date === selectedDate) : -1
  const prevClose = selectedIdx > 0
    ? rows[selectedIdx - 1].close
    : rows.length >= 2
      ? rows[rows.length - 2].close
      : undefined
  const showSideChart = showIntraday && !!selectedDate && !intradayDismissed
  if (!symbol) return null

  // 财务指标最新一期（metrics 按 period_end 排序，取首项）
  const financialMetrics: FinancialMetricRecord | undefined = financials.data?.data?.[0]

  return (
    <div className={className}>
      <StockInfoBar
        symbol={symbol}
        name={name}
        stockInfo={stockInfo}
        rows={rawRows}
        fields={fields}
        onFieldsChange={handleFieldsChange}
        financialMetrics={financialMetrics}
        onMonitor={onMonitor}
        inWatchlist={inWatchlist}
        onAddToWatchlist={onAddToWatchlist}
        onRemoveFromWatchlist={onRemoveFromWatchlist}
        watchlistPending={watchlistPending}
      />

      {infoBarOnly ? null : (
      <div ref={splitRef} className={resizableSplit ? 'flex flex-col gap-2 sm:flex-row sm:items-start' : 'flex gap-2 items-start'}>
        <div
          className={resizableSplit && showSideChart ? 'min-w-0 shrink-0 max-sm:!w-full' : `${dailyKlineFlex} min-w-0`}
          style={resizableSplit && showSideChart ? { width: `${dailyWidthPercent}%` } : undefined}
        >
        <StockDailyKChart
          symbol={symbol}
          height={height}
          className="w-full"
          dateRange={dateRange}
          markers={[...(markers ?? []), ...wyckoffOverlay.markers]}
          ranges={ranges}
          priceLines={[...(priceLines ?? []), ...wyckoffOverlay.lines]}
          showLimitMarkers={showLimitMarkers}
          showMarkerToggle={showMarkerToggle}
          linkedPrice={linkedPrice}
          onDateClick={handleDateClick}
          onPriceDoubleClick={onPriceDoubleClick}
          visibleBars={showIntraday ? 40 : 60}
          extColumns={extColumns}
          refetchIntervalMs={refetchIntervalMs}
          showVolumeProfileControls={showVolumeProfileControls}
          selectedVpDate={selectedDate}
          volumeProfileDays={volumeProfileDays}
          onVolumeProfileDaysChange={days => setVolumeProfileDays(days ?? 5)}
        />
        </div>

        {showSideChart && resizableSplit && (
          <div role="separator" aria-label="拖动调整日K与分时宽度" aria-orientation="vertical" tabIndex={0}
            aria-valuemin={25} aria-valuemax={75} aria-valuenow={Math.round(dailyWidthPercent)}
            className="hidden w-2 shrink-0 cursor-col-resize rounded bg-border/50 hover:bg-accent/50 touch-none sm:block"
            onPointerDown={event => { event.currentTarget.setPointerCapture(event.pointerId); dragSplit(event.clientX) }}
            onPointerMove={event => { if (event.currentTarget.hasPointerCapture(event.pointerId)) dragSplit(event.clientX) }}
            onPointerUp={event => event.currentTarget.releasePointerCapture(event.pointerId)}
            onKeyDown={event => { if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') { event.preventDefault(); event.stopPropagation(); setDailyWidthPercent(value => Math.max(25, Math.min(75, value + (event.key === 'ArrowRight' ? 2 : -2)))) } }}
            style={{ height }}
          />
        )}
        {showSideChart && (
          <div className={resizableSplit ? 'relative w-full min-w-0 sm:flex-1 sm:border-l sm:border-border sm:pl-3' : 'relative flex-1 min-w-0 border-l border-border pl-3'}>
            <button
              onClick={() => setIntradayDismissed(true)}
              className="absolute -left-1.5 -top-1.5 z-10 flex h-5 w-5 items-center justify-center rounded-full border border-border bg-surface text-muted shadow-sm transition-colors hover:text-foreground hover:bg-elevated"
              title="收起分时图"
              aria-label="收起分时图"
            >
              <X className="h-3 w-3" />
            </button>
            <StockIntradayChart
              symbol={symbol}
              date={selectedDate}
              dailyBar={selectedIdx >= 0 ? rows[selectedIdx] : undefined}
              height={height}
              prevClose={prevClose}
              onPriceHover={setLinkedPrice}
              onPriceDoubleClick={onPriceDoubleClick}
              currentPrice={rows[rows.length - 1]?.close}
              priceLines={priceLines}
              refetchIntervalMs={refetchIntervalMs}
              volumeProfileDays={volumeProfileDays}
              showVpDetails={showVolumeProfileControls}
            />
          </div>
        )}
      </div>
      )}
    </div>
  )
}
