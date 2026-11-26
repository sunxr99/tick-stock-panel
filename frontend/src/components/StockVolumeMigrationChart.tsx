import { useEffect, useMemo, useRef } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import { Loader2 } from 'lucide-react'
import { api, type MinuteKlineRow, type MinuteKlineSession } from '@/lib/api'
import { klineMinuteRangeQueryOptions } from '@/lib/kline'
import { QK } from '@/lib/queryKeys'
import { useChartTheme } from '@/lib/theme'

const DEFAULT_WINDOW_DAYS = 5
const PRICE_COLOR = '#3B82F6'
const MEAN_COLOR = '#F59E0B'
const VAH_COLOR = '#EF4444'
const VAL_COLOR = '#22C55E'
const VOLUME_COLOR = 'rgba(59,130,246,0.32)'

interface Props {
  symbol: string
  asOf: string
  selectedDayRows: MinuteKlineRow[]
  days?: number
  showVpDetails?: boolean
  height?: number
}

interface DailyVolumeWeightedPrice {
  date: string
  price: number
  volume: number
}

function buildProfile(sessions: MinuteKlineSession[]) {
  const dailyMeans: DailyVolumeWeightedPrice[] = []
  for (const session of sessions) {
    let weightedPrice = 0
    let totalVolume = 0
    for (const row of session.rows) {
      if (!Number.isFinite(row.low) || !Number.isFinite(row.high) || !Number.isFinite(row.close)
        || row.volume <= 0 || row.high < row.low) continue
      const volume = Number(row.volume)
      if (!Number.isFinite(volume) || volume <= 0) continue
      // 与原热力图的 High–Low 均匀分配假设一致：每根分钟 K 的价格重心取区间中点，按成交量加权。
      weightedPrice += ((row.low + row.high) / 2) * volume
      totalVolume += volume
    }
    if (totalVolume > 0) dailyMeans.push({ date: session.date, price: weightedPrice / totalVolume, volume: totalVolume })
  }
  const totalVolume = dailyMeans.reduce((sum, point) => sum + point.volume, 0)
  const volumeWeightedMean = totalVolume > 0
    ? dailyMeans.reduce((sum, point) => sum + point.price * point.volume, 0) / totalVolume
    : null
  return { dailyMeans, volumeWeightedMean }
}

export function StockVolumeMigrationChart({ symbol, asOf, selectedDayRows, days = DEFAULT_WINDOW_DAYS, showVpDetails = false, height = 188 }: Props) {
  const query = useQuery({
    ...klineMinuteRangeQueryOptions(symbol, days, asOf),
    enabled: !!symbol && !!asOf,
  })
  const requiresVp = showVpDetails && query.data?.asset_type === 'stock'
  const vpQuery = useQuery({
    queryKey: QK.stockVolumeProfile(symbol, asOf, days),
    queryFn: () => api.stockVolumeProfile(symbol, asOf, days),
    enabled: !!symbol && !!asOf && requiresVp,
    staleTime: 5 * 60_000,
    retry: false,
  })
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)
  const theme = useChartTheme()

  const sessions = useMemo(() => {
    if (!query.data) return []
    const windowStart = requiresVp ? vpQuery.data?.requested_start : null
    if (requiresVp && (!windowStart || vpQuery.data?.unavailable_reason === 'missing_as_of_daily_bar')) return []
    const byDate = new Map((query.data?.sessions ?? []).map(session => [session.date, session]))
    if (!requiresVp && selectedDayRows.length > 0) {
      const existing = byDate.get(asOf)
      byDate.set(asOf, { date: asOf, prev_close: existing?.prev_close ?? null, rows: selectedDayRows })
    }
    return Array.from(byDate.values())
      .filter(session => session.date <= asOf && (!windowStart || session.date >= windowStart))
      .sort((a, b) => a.date.localeCompare(b.date))
      .slice(-days)
  }, [asOf, days, query.data, requiresVp, selectedDayRows, vpQuery.data?.requested_start, vpQuery.data?.unavailable_reason])

  const profile = useMemo(() => buildProfile(sessions), [sessions])
  const vpResult = requiresVp ? vpQuery.data : undefined

  const option = useMemo<EChartsOption | null>(() => {
    if (!profile || profile.dailyMeans.length === 0) return null
    const dateLabels = profile.dailyMeans.map(point => point.date.slice(5))
    const vah = vpResult?.vah != null && Number.isFinite(vpResult.vah) ? vpResult.vah : null
    const val = vpResult?.val != null && Number.isFinite(vpResult.val) ? vpResult.val : null
    const prices = [...profile.dailyMeans.map(point => point.price), ...(vah == null ? [] : [vah]), ...(val == null ? [] : [val])]
    const priceMin = Math.min(...prices)
    const priceMax = Math.max(...prices)
    const axisPadding = Math.max(0.01, (priceMax - priceMin) * 0.08)
    const referenceLines = [
      ...(profile.volumeWeightedMean == null ? [] : [{
        yAxis: profile.volumeWeightedMean,
        lineStyle: { color: MEAN_COLOR, type: 'dashed' as const, width: 1.5 },
        label: { show: true, formatter: `窗口均价 ${profile.volumeWeightedMean.toFixed(2)}`, color: MEAN_COLOR, fontSize: 9, position: 'insideStartTop' as const },
      }]),
      ...(vah == null ? [] : [{
        yAxis: vah,
        lineStyle: { color: VAH_COLOR, type: 'dashed' as const, width: 1.5 },
        label: { show: true, formatter: `VAH ${vah.toFixed(2)}`, color: VAH_COLOR, fontSize: 9, position: 'insideEndTop' as const },
      }]),
      ...(val == null ? [] : [{
        yAxis: val,
        lineStyle: { color: VAL_COLOR, type: 'dashed' as const, width: 1.5 },
        label: { show: true, formatter: `VAL ${val.toFixed(2)}`, color: VAL_COLOR, fontSize: 9, position: 'insideEndBottom' as const },
      }]),
    ]
    return {
      animation: false,
      backgroundColor: 'transparent',
      grid: [
        { left: 54, right: 18, top: 10, height: '51%' },
        { left: 54, right: 18, bottom: 23, height: '20%' },
      ],
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'line' },
        backgroundColor: theme.tooltipBg,
        borderColor: theme.tooltipBorder,
        textStyle: { color: theme.tooltipText, fontSize: 11 },
        formatter: (params: any) => {
          const first = Array.isArray(params) ? params[0] : params
          const point = profile.dailyMeans[first?.dataIndex]
          if (!point) return ''
          return `${point.date}<br/>成交量加权价：${point.price.toFixed(3)}<br/>当日成交量：${point.volume.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}<br/><span style="color:${MEAN_COLOR}">窗口加权均价：${profile.volumeWeightedMean?.toFixed(3) ?? '—'}</span>`
        },
      },
      xAxis: [
        { type: 'category', gridIndex: 0, data: dateLabels, axisLabel: { show: false }, axisLine: { lineStyle: { color: theme.border } }, axisTick: { show: false }, splitLine: { show: false } },
        { type: 'category', gridIndex: 1, data: dateLabels, axisLine: { lineStyle: { color: theme.border } }, axisTick: { show: false }, axisLabel: { color: theme.text, fontSize: 10, interval: Math.max(0, Math.ceil(dateLabels.length / 8) - 1) } },
      ],
      yAxis: [
        { type: 'value', gridIndex: 0, scale: true, min: priceMin - axisPadding, max: priceMax + axisPadding, axisLabel: { color: theme.text, fontSize: 10, formatter: (value: number) => value.toFixed(2) }, axisLine: { show: false }, axisTick: { show: false }, splitLine: { lineStyle: { color: theme.grid } } },
        { type: 'value', gridIndex: 1, axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false }, splitLine: { show: false } },
      ],
      series: [
        {
          name: '每日成交量加权价',
          type: 'line',
          xAxisIndex: 0,
          yAxisIndex: 0,
          data: profile.dailyMeans.map(point => point.price),
          symbol: 'circle',
          symbolSize: 5,
          lineStyle: { color: PRICE_COLOR, width: 2 },
          itemStyle: { color: PRICE_COLOR, borderColor: theme.tooltipBg, borderWidth: 1 },
          z: 4,
          markLine: {
            silent: true,
            symbol: 'none',
            data: referenceLines,
          },
        },
        {
          name: '当日成交量',
          type: 'bar',
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: profile.dailyMeans.map(point => point.volume),
          itemStyle: { color: VOLUME_COLOR, borderRadius: [2, 2, 0, 0] },
          barMaxWidth: 22,
        },
      ],
    }
  }, [profile, theme, vpResult])

  useEffect(() => {
    if (!containerRef.current || !option) return
    if (chartRef.current && chartRef.current.getDom() !== containerRef.current) {
      chartRef.current.dispose()
      chartRef.current = null
    }
    const chart = chartRef.current ?? echarts.init(containerRef.current)
    chartRef.current = chart
    chart.setOption(option, true)
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(containerRef.current)
    return () => observer.disconnect()
  }, [option])

  useEffect(() => () => {
    chartRef.current?.dispose()
    chartRef.current = null
  }, [])

  if (query.data?.asset_type === 'index') return null

  const latestMean = profile?.dailyMeans.at(-1)
  return (
    <section className="mt-2 rounded border border-border/70 bg-surface/70 px-2 pt-1.5 pb-1">
      <div className="flex min-h-5 flex-wrap items-center justify-between gap-x-2 gap-y-1 px-1 text-[10px] text-muted">
        <span className="font-medium text-secondary">截至 {asOf} · 近 {profile?.dailyMeans.length ?? sessions.length}/{days} 日成交重心</span>
        <span className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
          <span className="inline-flex items-center gap-1"><i className="h-px w-3 bg-blue-500" />逐日成交量加权价</span>
          <span className="inline-flex items-center gap-1"><i className="h-px w-3 border-t border-dashed border-amber-400" />窗口加权均价</span>
          {vpResult?.vah != null && <span className="inline-flex items-center gap-1"><i className="h-px w-3 border-t border-dashed border-red-500" />VAH</span>}
          {vpResult?.val != null && <span className="inline-flex items-center gap-1"><i className="h-px w-3 border-t border-dashed border-green-500" />VAL</span>}
          <span className="inline-flex items-center gap-1"><i className="h-2 w-2 rounded-sm bg-blue-500/40" />日成交量</span>
          {latestMean && <span>最新 {latestMean.price.toFixed(2)}</span>}
          {profile?.volumeWeightedMean != null && <span>窗口均价 {profile.volumeWeightedMean.toFixed(2)}</span>}
        </span>
      </div>
      <div className="relative" style={{ height }}>
        {(query.isLoading || (requiresVp && vpQuery.isLoading)) && sessions.length === 0 ? (
          <div className="flex h-full items-center justify-center gap-2 text-xs text-muted">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />正在加载指定日期的成交分布…
          </div>
        ) : !profile || profile.dailyMeans.length === 0 ? (
          <div className="flex h-full items-center justify-center text-xs text-muted">
            {query.isError || vpQuery.isError ? '成交分布加载失败' : requiresVp && !vpResult?.requested_start ? '该日期的 VP 窗口不可用' : '此窗口暂无分钟数据'}
          </div>
        ) : (
          <div ref={containerRef} className="h-full w-full" />
        )}
      </div>
      {requiresVp && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-border/60 px-1 py-1 text-[10px] text-secondary">
          {vpQuery.isLoading && <span>VP{days} 计算中…</span>}
          {vpQuery.isError && <span className="text-danger">VP{days} 计算失败</span>}
          {vpResult && (
            <>
              <span>VP{days} · {vpResult.quality === 'FULL' ? '完整' : vpResult.quality === 'PARTIAL' ? '部分分钟数据' : '不可用'}</span>
              {vpResult.requested_start && <span>窗口 {vpResult.requested_start} ～ {vpResult.as_of}</span>}
              {vpResult.poc != null && <span>POC {vpResult.poc.toFixed(2)}</span>}
              {vpResult.vah != null && <span>VAH {vpResult.vah.toFixed(2)}</span>}
              {vpResult.val != null && <span>VAL {vpResult.val.toFixed(2)}</span>}
              {vpResult.minute_coverage_ratio != null && <span>分钟覆盖 {(Math.min(1, vpResult.minute_coverage_ratio) * 100).toFixed(1)}%</span>}
              {vpResult.unavailable_reason && <span className="text-amber-500">{vpResult.unavailable_reason === 'insufficient_daily_trading_history' ? '日线交易日不足' : vpResult.unavailable_reason === 'missing_as_of_daily_bar' ? '截止日日线尚未落库' : '分钟数据不足'}</span>}
            </>
          )}
        </div>
      )}
      <div className="px-1 text-[9px] text-muted/80">价格按每根分钟 K 的 High–Low 中点估算，并以该分钟成交量加权；非逐笔 VWAP。柱形为每日成交量。</div>
    </section>
  )
}
