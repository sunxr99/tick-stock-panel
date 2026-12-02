import { useCallback, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type KlineRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { klineDailyQueryOptions } from '@/lib/kline'
import { storage } from '@/lib/storage'
import type { WyckoffNode } from '@/lib/wyckoffChart'
import type { WyckoffStateInterval } from '@/lib/api'
import {
  EChartsCandlestick,
  OVERLAY_INDICATORS,
  SUB_CHARTS,
  type ChartMarker,
  type ChartPriceLine,
  type ChartRange,
  type OHLC,
  type VolumeCompareConfig,
} from '@/components/EChartsCandlestick'

const SUB_INFO_H = 16
const SUB_GAP = 4
const DEFAULT_VOLUME_COMPARE: VolumeCompareConfig = { enabled: true, days: 1 }

function normalizeVolumeCompare(config: VolumeCompareConfig): VolumeCompareConfig {
  return {
    enabled: config.enabled !== false,
    days: Math.max(1, Math.min(20, Math.round(Number(config.days) || 1))),
  }
}

interface Props {
  symbol: string
  height?: number
  className?: string
  dateRange?: { start: string; end: string }
  markers?: ChartMarker[]
  wyckoffMarkers?: ChartMarker[]
  wyckoffNodes?: WyckoffNode[]
  wyckoffIntervals?: WyckoffStateInterval[]
  onWyckoffClick?: (node: WyckoffNode) => void
  selectedEventDate?: string
  ranges?: ChartRange[]
  priceLines?: ChartPriceLine[]
  showLimitMarkers?: boolean
  showIndicatorControls?: boolean
  showMarkerToggle?: boolean
  showMA?: boolean
  showInfoBar?: boolean
  visibleBars?: number
  linkedPrice?: number | null
  onDateClick?: (date: string) => void
  onPriceDoubleClick?: (price: number, currentPrice: number) => void
  /** 扩展数据列参数（逗号分隔 config_id.field_name），透传给 klineDaily 接口 */
  extColumns?: string
  /** 日K自动刷新间隔(ms)。undefined = 不轮询(默认)。个股对话框实时刷新时传入, 盘中今日蜡烛随之更新 */
  refetchIntervalMs?: number
  /** 个股详情中按需计算分钟成交量分布。 */
  showVolumeProfileControls?: boolean
  /** 左侧日 K 当前选中的交易日，VP 以此日为截止日。 */
  selectedVpDate?: string | null
  /** 当前应用于右侧副图的 VP 交易日窗口。 */
  volumeProfileDays?: number
  /** 将已应用的 VP 窗口同步给个股详情右侧的成交迁移副图。 */
  onVolumeProfileDaysChange?: (days: number | null) => void
}

function isValidRow(r: any): boolean {
  return r && r.date != null && r.open != null && r.close != null
}

export function toOHLC(rows: KlineRow[]): OHLC[] {
  return rows
    .filter(isValidRow)
    .map(r => ({
      date: typeof r.date === 'string' ? r.date.slice(0, 10) : String(r.date),
      open: Number(r.open),
      high: Number(r.high),
      low: Number(r.low),
      close: Number(r.close),
      volume: Number(r.volume ?? 0),
      ma5: r.ma5 != null ? Number(r.ma5) : null,
      ma10: r.ma10 != null ? Number(r.ma10) : null,
      ma20: r.ma20 != null ? Number(r.ma20) : null,
      ma60: r.ma60 != null ? Number(r.ma60) : null,
      macd_dif: r.macd_dif != null ? Number(r.macd_dif) : null,
      macd_dea: r.macd_dea != null ? Number(r.macd_dea) : null,
      macd_hist: r.macd_hist != null ? Number(r.macd_hist) : null,
      rsi_6: r.rsi_6 != null ? Number(r.rsi_6) : null,
      rsi_14: r.rsi_14 != null ? Number(r.rsi_14) : null,
      rsi_24: r.rsi_24 != null ? Number(r.rsi_24) : null,
      kdj_k: r.kdj_k != null ? Number(r.kdj_k) : null,
      kdj_d: r.kdj_d != null ? Number(r.kdj_d) : null,
      kdj_j: r.kdj_j != null ? Number(r.kdj_j) : null,
      boll_upper: r.boll_upper != null ? Number(r.boll_upper) : null,
      boll_lower: r.boll_lower != null ? Number(r.boll_lower) : null,
    }))
}

function buildLimitUpMarkers(rows: KlineRow[]): ChartMarker[] {
  const markers: ChartMarker[] = []
  for (const r of rows) {
    const date = typeof r.date === 'string' ? r.date.slice(0, 10) : String(r.date)
    if (r.signal_broken_limit_up) {
      markers.push({ date, kind: 'neutral', above: true, color: '#8B5CF6', label: '炸' })
    } else if (r.signal_limit_up) {
      const boards: number = r.consecutive_limit_ups ?? 1
      markers.push({ date, kind: 'buy', above: true, color: '#FACC15', label: boards <= 1 ? '板' : String(boards) })
    }
  }
  return markers
}

export function getDefaultRange(): { start: string; end: string } {
  const now = new Date()
  const end = now.toISOString().slice(0, 10)
  const s = new Date(now)
  s.setMonth(s.getMonth() - 6)
  const start = s.toISOString().slice(0, 10)
  return { start, end }
}

export function StockDailyKChart({
  symbol,
  height = 520,
  className,
  dateRange: externalDateRange,
  markers,
  wyckoffMarkers,
  wyckoffNodes,
  wyckoffIntervals,
  onWyckoffClick,
  selectedEventDate,
  ranges,
  priceLines,
  showLimitMarkers = true,
  showIndicatorControls = true,
  showMarkerToggle = true,
  showMA = true,
  showInfoBar = true,
  visibleBars = 60,
  linkedPrice,
  onDateClick,
  onPriceDoubleClick,
  extColumns,
  refetchIntervalMs,
  showVolumeProfileControls = false,
  selectedVpDate,
  volumeProfileDays = 5,
  onVolumeProfileDaysChange,
}: Props) {
  const [activeIndicators, setActiveIndicators] = useState<string[]>(['vol'])
  const [showMarkers, setShowMarkers] = useState(true)
  const [vpDaysInput, setVpDaysInput] = useState('5')
  const [volumeCompare, setVolumeCompare] = useState<VolumeCompareConfig>(() =>
    normalizeVolumeCompare(storage.stockVolumeCompare.get(DEFAULT_VOLUME_COMPARE)),
  )
  const dateRange = externalDateRange ?? getDefaultRange()

  // 查询配置统一来自 klineDailyQueryOptions, 与 StockPanel 信息条/邻近预取共享同一 cache key (只发一次请求)
  const kline = useQuery({ ...klineDailyQueryOptions(symbol, dateRange, extColumns), enabled: !!symbol, refetchInterval: refetchIntervalMs })

  const rows = useMemo(() => toOHLC(kline.data?.rows ?? []), [kline.data?.rows])
  const vpAsOf = selectedVpDate
    ? rows.some(row => row.date === selectedVpDate) ? selectedVpDate : ''
    : rows.at(-1)?.date ?? ''
  const vp = useQuery({
    queryKey: QK.stockVolumeProfile(symbol, vpAsOf, volumeProfileDays),
    queryFn: () => api.stockVolumeProfile(symbol, vpAsOf, volumeProfileDays),
    enabled: showVolumeProfileControls && !!symbol && !!vpAsOf,
    staleTime: 5 * 60_000,
    retry: false,
  })
  const calculateVp = (days: number) => {
    if (!Number.isInteger(days) || days < 1 || days > 60) return
    setVpDaysInput(String(days))
    onVolumeProfileDaysChange?.(days)
    if (volumeProfileDays === days) void vp.refetch()
  }
  const stockInfo = kline.data?.stock_info
  const limitMarkers = useMemo(() => buildLimitUpMarkers(kline.data?.rows ?? []), [kline.data?.rows])
  const allMarkers = useMemo(() => [
    ...(markers ?? []),
    ...(showLimitMarkers ? limitMarkers : []),
  ], [limitMarkers, markers, showLimitMarkers])

  const toggleIndicator = useCallback((key: string) => {
    setActiveIndicators(prev => prev.includes(key) ? prev.filter(k => k !== key) : [...prev, key])
  }, [])

  const updateVolumeCompare = useCallback((patch: Partial<VolumeCompareConfig>) => {
    setVolumeCompare(prev => {
      const next = normalizeVolumeCompare({ ...prev, ...patch })
      storage.stockVolumeCompare.set(next)
      return next
    })
  }, [])

  const activeSubDefs = activeIndicators
    .map(key => SUB_CHARTS.find(s => s.key === key))
    .filter((d): d is typeof SUB_CHARTS[number] => !!d)
  let subExtraH = 0
  activeSubDefs.forEach(def => { subExtraH += SUB_INFO_H + def.height })
  if (activeSubDefs.length > 0) subExtraH += activeSubDefs.length * SUB_GAP + 14
  const timelineVisible = wyckoffNodes !== undefined
  const chartIndicators = timelineVisible
    ? [...(activeIndicators.includes('vol') ? ['vol'] : []), 'wyckoff', ...activeIndicators.filter(key => key !== 'vol')]
    : activeIndicators
  const chartHeight = height + subExtraH + (timelineVisible ? 190 : 0)

  if (!symbol) return null

  return (
    <div className={className} style={{ minHeight: chartHeight }}>
      {showVolumeProfileControls && (
        <div className="flex flex-wrap items-center gap-1.5 px-1 pb-1 text-[11px]">
          <span className="text-muted">成交量分布</span>
          <span className="text-muted">截至 {vpAsOf || '—'}</span>
          {[5, 10].map(days => (
            <button key={days} type="button" onClick={() => calculateVp(days)}
              className={`rounded px-2 py-1 hover:text-foreground ${volumeProfileDays === days ? 'bg-accent/20 text-accent' : 'bg-elevated text-secondary'}`}
              aria-pressed={volumeProfileDays === days}
              aria-label={`计算 VP${days}`}>
              VP{days}
            </button>
          ))}
          <label className="flex items-center gap-1 text-muted">
            交易日
            <input type="number" min={1} max={60} step={1} value={vpDaysInput}
              onChange={event => {
                const value = event.target.value
                setVpDaysInput(value)
                const days = Number(value)
                if (Number.isInteger(days) && days >= 1 && days <= 60) onVolumeProfileDaysChange?.(days)
              }}
              className="w-14 rounded border border-border bg-base px-1.5 py-0.5 text-foreground" />
          </label>
          <button type="button" onClick={() => calculateVp(Number(vpDaysInput))}
            disabled={!vpAsOf || !Number.isInteger(Number(vpDaysInput)) || Number(vpDaysInput) < 1 || Number(vpDaysInput) > 60 || vp.isFetching}
            className="rounded bg-accent/15 px-2 py-1 text-accent hover:bg-accent/25 disabled:opacity-40">
            {vp.isFetching ? '计算中…' : '计算并显示'}
          </button>
          {volumeProfileDays !== 5 && <button type="button" onClick={() => { setVpDaysInput('5'); onVolumeProfileDaysChange?.(5) }} className="text-muted hover:text-foreground">恢复 VP5</button>}
          {vp.data && <span className="text-muted">VP{vp.data.days} · {vp.data.quality === 'FULL' ? '完整' : vp.data.quality === 'PARTIAL' ? '部分分钟数据' : '不可用'}{vp.data.minute_coverage_ratio != null ? ` · 覆盖 ${Math.min(100, vp.data.minute_coverage_ratio * 100).toFixed(1)}%` : ''}</span>}
          {vp.data && !['FULL', 'PARTIAL'].includes(vp.data.quality) && <span className="text-amber-500">{vp.data.unavailable_reason === 'insufficient_daily_trading_history' ? '日线交易日不足' : vp.data.unavailable_reason === 'missing_as_of_daily_bar' ? '当日日线尚未落库' : '分钟数据不足，无法绘制'}</span>}
          {vp.isError && <span className="text-danger">VP 计算失败：{vp.error instanceof Error ? vp.error.message : '请重试'}</span>}
        </div>
      )}
      {showIndicatorControls && rows.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 whitespace-nowrap px-1 pb-0.5">
          {SUB_CHARTS.filter(ind => ind.key !== 'wyckoff').map(ind => (
            <button
              key={ind.key}
              onClick={() => toggleIndicator(ind.key)}
              className={`px-2 py-0.5 rounded text-[10px] font-mono cursor-pointer transition-colors ${
                activeIndicators.includes(ind.key)
                  ? 'bg-accent/20 text-accent'
                  : 'bg-elevated text-muted hover:text-secondary'
              }`}
            >
              {ind.label}
            </button>
          ))}
          {OVERLAY_INDICATORS.map(ind => (
            <button
              key={ind.key}
              onClick={() => toggleIndicator(ind.key)}
              className={`px-2 py-0.5 rounded text-[10px] font-mono cursor-pointer transition-colors ${
                activeIndicators.includes(ind.key)
                  ? 'bg-accent/20 text-accent'
                  : 'bg-elevated text-muted hover:text-secondary'
              }`}
            >
              {ind.label}
            </button>
          ))}
          {activeIndicators.includes('vol') && (
            <div className="ml-0.5 flex h-5 items-center gap-1.5 border-l border-border/70 pl-2">
              <span className="text-[10px] text-muted">量比</span>
              <button
                type="button"
                role="switch"
                aria-checked={volumeCompare.enabled}
                aria-label="开启量能对比"
                title={volumeCompare.enabled ? '关闭量能对比' : '开启量能对比'}
                onClick={() => updateVolumeCompare({ enabled: !volumeCompare.enabled })}
                className={`relative h-3.5 w-6 shrink-0 rounded-full transition-colors ${
                  volumeCompare.enabled ? 'bg-accent' : 'bg-elevated'
                }`}
              >
                <span className={`absolute left-0 top-0.5 h-2.5 w-2.5 rounded-full bg-white transition-transform ${
                  volumeCompare.enabled ? 'translate-x-3' : 'translate-x-0.5'
                }`} />
              </button>
              <select
                aria-label="量能对比周期"
                value={volumeCompare.days}
                disabled={!volumeCompare.enabled}
                onChange={event => updateVolumeCompare({ days: Number(event.target.value) })}
                className="h-5 rounded border border-border bg-base px-1 text-[10px] text-secondary outline-none disabled:opacity-40"
              >
                {Array.from({ length: 20 }, (_, index) => index + 1).map(days => (
                  <option key={days} value={days}>前{days}日均量</option>
                ))}
              </select>
            </div>
          )}
          {showMarkerToggle && showLimitMarkers && (
            <button
              onClick={() => setShowMarkers(v => !v)}
              className={`ml-auto px-2 py-0.5 rounded text-[10px] font-mono cursor-pointer transition-colors ${
                showMarkers
                  ? 'text-[#FACC15] bg-[#FACC15]/10'
                  : 'bg-elevated text-muted hover:text-secondary'
              }`}
            >
              异动
            </button>
          )}
        </div>
      )}
      {kline.isLoading && <div className="text-sm text-muted py-4">加载中…</div>}
      {kline.isError && <div className="text-sm text-danger py-2">日K加载失败</div>}
      {!kline.isLoading && !kline.isError && (kline.data?.rows?.length ?? 0) > 0 && rows.length === 0 && (
        <div className="text-sm text-danger py-2">数据格式异常，请刷新页面</div>
      )}
      {rows.length > 0 && (
        <EChartsCandlestick
          data={rows}
          markers={[...(showMarkers ? allMarkers : []), ...(wyckoffMarkers ?? [])]}
          ranges={ranges}
          priceLines={priceLines}
          height={chartHeight - 22}
          showMA={showMA}
          showInfoBar={showInfoBar}
          showMarkers
          stockInfo={stockInfo}
          symbol={symbol}
          linkedPrice={linkedPrice}
          onDateClick={onDateClick}
          onPriceDoubleClick={onPriceDoubleClick}
          visibleBars={visibleBars}
          activeIndicators={chartIndicators}
          volumeCompare={volumeCompare}
          wyckoffNodes={wyckoffNodes}
          wyckoffIntervals={wyckoffIntervals}
          onWyckoffClick={onWyckoffClick}
          selectedEventDate={selectedEventDate}
        />
      )}
    </div>
  )
}
