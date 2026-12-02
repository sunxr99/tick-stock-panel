import type { LineSeriesOption } from 'echarts'
import type { ChartPriceLine } from '@/components/EChartsCandlestick'

/** Date-bounded lines need interior points: ECharts drops a markLine if either endpoint is outside dataZoom. */
export function boundedPriceLineSeries(lines: ChartPriceLine[], dates: string[], textColor: string, labelBackground: string): LineSeriesOption[] {
  return lines.flatMap((line, index) => {
    if (!line.start || !line.end || !Number.isFinite(line.value) || line.start > line.end) return []
    const start = line.start
    const end = line.end
    const values = dates.map(date => date >= start && date <= end ? line.value : null)
    if (!values.some(value => value != null)) return []
    const color = line.color ?? textColor
    return [{
      id: `bounded-price-line-${index}`, name: line.label ?? '', type: 'line',
      xAxisIndex: 0, yAxisIndex: 0, data: values,
      animation: false, silent: true, showSymbol: false, connectNulls: false, z: 6,
      lineStyle: { color, type: 'dashed', width: 1.5, opacity: 0.92 },
      itemStyle: { color }, tooltip: { show: false }, emphasis: { disabled: true },
      endLabel: {
        show: !!line.label, formatter: line.label ?? '', color,
        align: 'right', verticalAlign: 'bottom', distance: 0,
        backgroundColor: labelBackground, borderRadius: 4, padding: [2, 6],
        fontSize: 10, fontFamily: 'JetBrains Mono, monospace',
      },
      labelLayout: { hideOverlap: true },
    }]
  })
}
